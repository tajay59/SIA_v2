"""HTTP layer for identity-svc: docs/api/identity.openapi.yaml is the contract."""

from __future__ import annotations

import base64
import binascii
import secrets
from datetime import datetime
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs, unquote_plus

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, EmailStr, Field

from cimh_common.auth import CSRF_COOKIE, Principal, auth_mode, check_csrf, cookie_values
from cimh_common.authz import (
    authenticated_principal,
    current_principal,
    require_admin,
    require_admin_mfa_setup,
    require_scope,
    require_staff,
)
from cimh_common.clients import ACCOUNTS_READ, CODES_CLAIM
from cimh_common.errors import ProblemError, not_found, unauthorized

from .service import ClientCredentialsError, IdentityService, account_view
from .session_api import suite_logout
from .suite_profile import own_only
from .tokens import IssuedTokens

Role = Literal["user", "staff", "admin"]
Status = Literal["PENDING_VERIFICATION", "PENDING_APPROVAL", "ACTIVE", "REJECTED", "EXPIRED", "SUSPENDED"]
Code = Annotated[str, Field(pattern=r"^\d{6}$")]
Country = Annotated[str, Field(pattern=r"^[A-Z]{2}$")]
Password = Annotated[str, Field(min_length=12, max_length=256)]

ACCESS_COOKIE_PATH = "/api"
REFRESH_COOKIE_PATH = "/api/identity/v1/auth"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RegisterIn(Strict):
    firstname: str = Field(max_length=100, min_length=1)
    lastname: str = Field(max_length=100, min_length=1)
    email: EmailStr
    password: Password
    organisationText: str | None = Field(default=None, max_length=200)
    department: str | None = Field(default=None, max_length=100)
    country: Country
    phone: str | None = Field(default=None, max_length=40)


class VerifyIn(Strict):
    email: EmailStr
    code: Code


class EmailIn(Strict):
    email: EmailStr


class LoginIn(Strict):
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)
    totp: Code | None = None
    client: Literal["web", "mobile"] = "web"


class RefreshIn(Strict):
    refreshToken: str | None = None


class ResetIn(Strict):
    email: EmailStr
    code: Code
    newPassword: Password


class TotpIn(Strict):
    totp: Code


class Address(Strict):
    line1: str = Field(max_length=200)
    line2: str | None = Field(default=None, max_length=200)
    city: str = Field(max_length=100)
    parish: str | None = Field(default=None, max_length=100)
    country: Country
    zip: str | None = Field(default=None, max_length=20)
    organisation: str | None = Field(default=None, max_length=200)
    attention: str | None = Field(default=None, max_length=200)
    firstname: str = Field(max_length=100)
    lastname: str = Field(max_length=100)
    email: EmailStr
    tel: str | None = Field(default=None, max_length=40)


class MePatch(Strict):
    firstname: str | None = Field(default=None, max_length=100, min_length=1)
    lastname: str | None = Field(default=None, max_length=100, min_length=1)
    phone: str | None = Field(default=None, max_length=40)
    department: str | None = None
    country: Country | None = None
    addresses: list[Address] | None = Field(default=None, max_length=10)
    image: str | None = None


class EmailChangeIn(Strict):
    newEmail: EmailStr
    password: str


class ErasureRequestIn(Strict):
    # `AUTH_MODE=own`: the password confirms. `suite`: this application sees no password, so the account's
    # email does. The mode decides which one is required (422 when it is missing).
    password: str | None = Field(default=None, min_length=1, max_length=256)
    email: str | None = Field(default=None, min_length=1, max_length=320)


class EraseIn(Strict):
    reason: str = Field(min_length=3, max_length=500)
    # The email of the account to erase, typed by the admin: required in `AUTH_MODE=suite`.
    email: str | None = Field(default=None, min_length=1, max_length=320)


class PasswordChangeIn(Strict):
    currentPassword: str
    newPassword: Password


class ApproveIn(Strict):
    organisationId: str
    role: Role | None = None


class ReasonIn(Strict):
    reason: str = Field(min_length=3, max_length=500)


class Decision(Strict):
    accountId: str
    version: int = Field(ge=1, lt=2**31)
    decision: Literal["approve", "deny"]
    organisationId: str | None = None
    role: Role | None = None
    reason: str | None = Field(default=None, max_length=500)


class BulkIn(Strict):
    decisions: list[Decision] = Field(max_length=100)


class RoleIn(Strict):
    role: Role


class OrgIn(Strict):
    name: str = Field(min_length=1, max_length=200)
    country: Country
    type: Literal["met_service", "hydro_service", "government", "academic", "other"] | None = None
    emailDomains: list[str] | None = None
    aliases: list[str] | None = None
    active: bool | None = None


class MergeIn(Strict):
    targetId: str


# ---------------------------------------------------------------- helpers


def svc(request: Request) -> IdentityService:
    s: IdentityService = request.app.state.identity
    return s


def cid(request: Request) -> str:
    return str(getattr(request.state, "trace_id", "") or "none")


def client_ip(request: Request) -> str | None:
    # nginx sets X-Real-IP; it is the only hop in front of services.
    return request.headers.get("x-real-ip") or (request.client.host if request.client else None)


def if_match(value: str | None) -> int:
    if not value:
        raise ProblemError(428, "PRECONDITION_REQUIRED", "If-Match header with the current version is required")
    try:
        version = int(value.strip().removeprefix("W/").strip('"'))
    except ValueError as exc:
        raise ProblemError(400, None, "If-Match must be a version number") from exc
    if not 0 <= version < 2**31:  # MongoDB stores int64; larger values were a 500
        raise ProblemError(400, None, "If-Match must be a version number")
    return version


def with_etag(body: dict[str, Any], status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers={"ETag": f'"{body.get("version", 1)}"'})


async def with_profile(request: Request, view: dict[str, Any]) -> dict[str, Any]:
    """The account view with country, department and phone read from the sign-in service (`AUTH_MODE=suite`);
    unchanged in own mode, where they are on the entry."""
    profiles = request.app.state.suite_profiles
    return view if profiles is None else dict(await profiles.fill(view))


def _set_session_cookies(resp: Response, request: Request, tokens: IssuedTokens) -> None:
    s = request.app.state.settings
    common: dict[str, Any] = {"secure": s.cookie_secure, "samesite": "lax", "domain": s.cookie_domain}
    resp.set_cookie(
        "access_token", tokens.access_token, max_age=tokens.expires_in, httponly=True, path=ACCESS_COOKIE_PATH, **common
    )
    resp.set_cookie(
        "refresh_token", tokens.refresh_token, max_age=s.refresh_ttl, httponly=True, path=REFRESH_COOKIE_PATH, **common
    )
    # Double-submit CSRF token: readable by JS, echoed in X-CSRF-Token.
    resp.set_cookie(CSRF_COOKIE, secrets.token_urlsafe(24), max_age=s.refresh_ttl, httponly=False, path="/", **common)


def _clear_cookies(resp: Response, request: Request) -> None:
    s = request.app.state.settings
    for name, path in (
        ("access_token", ACCESS_COOKIE_PATH),
        ("refresh_token", REFRESH_COOKIE_PATH),
        (CSRF_COOKIE, "/"),
    ):
        resp.delete_cookie(name, path=path, domain=s.cookie_domain, secure=s.cookie_secure, samesite="lax")


async def _login_response(request: Request, acc: dict[str, Any], tokens: IssuedTokens, mobile: bool) -> JSONResponse:
    s = svc(request)
    view = account_view(acc, staff_view=False, org_name=await s._org_name(acc.get("organisationId")))
    body: dict[str, Any] = {"account": view, "expiresIn": tokens.expires_in}
    if mobile:
        body.update(accessToken=tokens.access_token, refreshToken=tokens.refresh_token)
    resp = JSONResponse(body)
    if not mobile:
        _set_session_cookies(resp, request, tokens)
    return resp


IfMatch = Annotated[str | None, Header(alias="If-Match")]
Limit = Annotated[int | None, Query(ge=1, le=100)]

# Internal endpoints: the scope a service token needs (least privilege, pen test 2026-11).
MAY_READ_ACCOUNTS = require_scope(ACCOUNTS_READ)
MAY_CLAIM_CODES = require_scope(CODES_CLAIM)


def own_mode_only() -> None:
    """Parts of the stand-in for the suite's sign-in service: they exist in `AUTH_MODE=own` only."""
    if auth_mode() != "own":
        raise not_found()


async def own_principal(request: Request) -> Principal | None:
    """The token's owner where the caller holds a token (`AUTH_MODE=own`). In suite mode the route that asks
    works from the session cookie instead, and there is no principal to read."""
    if auth_mode() != "own":
        return None
    return await authenticated_principal(request)


OWN_ONLY = [Depends(own_mode_only)]

router = APIRouter()

# ---------------------------------------------------------------- auth
# Registration, codes, the password login, refresh, passwords and MFA are the stand-in for the suite's sign-in
# service: with AUTH_MODE=suite that service does them and these routes answer 404 (OWN_ONLY).


@router.post("/auth/register", status_code=202, tags=["auth"], dependencies=OWN_ONLY)
async def register(body: RegisterIn, request: Request) -> Response:
    await svc(request).register(body.model_dump(), cid(request))
    return Response(status_code=202)


@router.post("/auth/verify", tags=["auth"], dependencies=OWN_ONLY)
async def verify(body: VerifyIn, request: Request) -> dict[str, str]:
    return {"status": await svc(request).verify(body.email, body.code, cid(request))}


@router.post("/auth/verify/resend", status_code=202, tags=["auth"], dependencies=OWN_ONLY)
async def resend(body: EmailIn, request: Request) -> Response:
    try:
        await svc(request).resend_verification(body.email, cid(request))
    except ProblemError as e:
        if e.status != 429:
            raise
        raise
    return Response(status_code=202)


@router.post("/auth/login", tags=["auth"], dependencies=OWN_ONLY)
async def login(body: LoginIn, request: Request) -> JSONResponse:
    acc, tokens = await svc(request).login(body.email, body.password, body.totp, client_ip(request), cid(request))
    return await _login_response(request, acc, tokens, body.client == "mobile")


@router.post("/auth/refresh", tags=["auth"], dependencies=OWN_ONLY)
async def refresh(request: Request, body: RefreshIn | None = None) -> JSONResponse:
    mobile = bool(body and body.refreshToken)
    # First refresh_token cookie = ours (most specific path; a stray one elsewhere on the host comes later).
    cookies = cookie_values(request, "refresh_token")
    token = body.refreshToken if body and body.refreshToken else (cookies[0] if cookies else None)
    if not token:
        raise unauthorized("No refresh token")
    if not mobile:
        check_csrf(request)
    acc, tokens = await svc(request).refresh(token)
    return await _login_response(request, acc, tokens, mobile)


@router.post("/auth/logout", status_code=204, tags=["auth"], responses={200: {"description": "suite mode"}})
async def logout(request: Request, me: Principal | None = Depends(own_principal)) -> Response:
    if me is None:
        return await suite_logout(request)
    await svc(request).logout(me)
    resp = Response(status_code=204)
    _clear_cookies(resp, request)
    return resp


@router.post("/auth/password/forgot", status_code=202, tags=["auth"], dependencies=OWN_ONLY)
async def forgot(body: EmailIn, request: Request) -> Response:
    await svc(request).forgot_password(body.email, cid(request))
    return Response(status_code=202)


@router.post("/auth/password/reset", status_code=204, tags=["auth"], dependencies=OWN_ONLY)
async def reset(body: ResetIn, request: Request) -> Response:
    await svc(request).reset_password(body.email, body.code, body.newPassword, cid(request))
    return Response(status_code=204)


@router.post("/auth/mfa/setup", tags=["auth"], dependencies=OWN_ONLY)
async def mfa_setup(request: Request, me: Principal = Depends(require_admin_mfa_setup)) -> dict[str, str]:
    return {"otpauthUri": await svc(request).mfa_setup(me)}


@router.post("/auth/mfa/confirm", status_code=204, tags=["auth"], dependencies=OWN_ONLY)
async def mfa_confirm(body: TotpIn, request: Request, me: Principal = Depends(require_admin_mfa_setup)) -> Response:
    await svc(request).mfa_confirm(me, body.totp, cid(request))
    return Response(status_code=204)


@router.get("/.well-known/jwks.json", tags=["auth"], dependencies=OWN_ONLY)
async def jwks(request: Request) -> JSONResponse:
    return JSONResponse(request.app.state.keys.jwks(), headers={"Cache-Control": "public, max-age=600"})


# ---------------------------------------------------------------- me


@router.get("/me", tags=["me"])
async def get_me(request: Request, me: Principal = Depends(authenticated_principal)) -> JSONResponse:
    return with_etag(await with_profile(request, await svc(request).me(me)))


@router.patch("/me", tags=["me"])
async def patch_me(
    body: MePatch, request: Request, version: IfMatch = None, me: Principal = Depends(current_principal)
) -> JSONResponse:
    fields = body.model_dump(exclude_unset=True, mode="json")
    if not fields:
        raise ProblemError(422, "VALIDATION_FAILED", "Nothing to update")
    if auth_mode() == "suite" and (refused := own_only(fields)):
        raise ProblemError(422, "VALIDATION_FAILED", errors=refused)
    for required in ("firstname", "lastname"):
        if required in fields and fields[required] is None:
            raise ProblemError(422, "VALIDATION_FAILED", errors=[{"field": required, "message": "cannot be empty"}])
    updated = await svc(request).update_me(me, if_match(version), fields, cid(request))
    return with_etag(await with_profile(request, updated))


@router.post("/me/email", status_code=202, tags=["me"], dependencies=OWN_ONLY)
async def change_email(body: EmailChangeIn, request: Request, me: Principal = Depends(current_principal)) -> Response:
    await svc(request).request_email_change(me, body.newEmail, body.password, cid(request))
    return Response(status_code=202)


@router.post("/me/password", status_code=204, tags=["me"], dependencies=OWN_ONLY)
async def change_password(
    body: PasswordChangeIn, request: Request, me: Principal = Depends(current_principal)
) -> Response:
    await svc(request).change_password(me, body.currentPassword, body.newPassword, cid(request))
    return Response(status_code=204)


def export_response(body: dict[str, Any], filename: str) -> JSONResponse:
    return JSONResponse(
        body,
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    )


@router.get("/me/export", tags=["me"])
async def export_me(request: Request, me: Principal = Depends(current_principal)) -> JSONResponse:
    body = await svc(request).export_data(me.sub, by=me, for_admin=False, cid=cid(request))
    return export_response(body, f"cimh-my-data-{body['generatedAt'][:10]}.json")


@router.post("/me/erasure-request", status_code=202, tags=["me"])
async def erasure_request(
    body: ErasureRequestIn, request: Request, me: Principal = Depends(current_principal)
) -> Response:
    await svc(request).request_erasure(me, body.password, body.email, cid(request))
    return Response(status_code=202)


# ---------------------------------------------------------------- admin accounts
# With AUTH_MODE=suite, sign-ups are decided through /admin/registrations (registrations.py).


@router.get("/admin/accounts", tags=["admin-accounts"])
async def list_accounts(
    request: Request,
    status: Status | None = None,
    role: Role | None = None,
    organisationId: str | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    erasureRequested: bool | None = None,
    cursor: str | None = None,
    limit: Limit = None,
    me: Principal = Depends(require_staff),
) -> dict[str, Any]:
    filters = {"status": status, "role": role, "organisationId": organisationId, "q": q}
    items, nxt = await svc(request).list_accounts({**filters, "erasureRequested": erasureRequested}, cursor, limit)
    return {"items": items, "nextCursor": nxt}


@router.get("/admin/accounts/{accountId}", tags=["admin-accounts"])
async def get_account(accountId: str, request: Request, me: Principal = Depends(require_staff)) -> JSONResponse:
    return with_etag(await with_profile(request, await svc(request).get_account(accountId)))


@router.post("/admin/accounts/bulk-decision", status_code=207, tags=["admin-accounts"], dependencies=OWN_ONLY)
async def bulk(body: BulkIn, request: Request, me: Principal = Depends(require_admin)) -> JSONResponse:
    results = await svc(request).bulk_decision(me, [d.model_dump() for d in body.decisions], cid(request))
    return JSONResponse({"results": results}, status_code=207)


@router.post("/admin/accounts/{accountId}/approve", tags=["admin-accounts"], dependencies=OWN_ONLY)
async def approve(
    accountId: str, body: ApproveIn, request: Request, version: IfMatch = None, me: Principal = Depends(require_admin)
) -> JSONResponse:
    return with_etag(
        await svc(request).approve(me, accountId, if_match(version), body.organisationId, body.role, cid(request))
    )


@router.post("/admin/accounts/{accountId}/deny", tags=["admin-accounts"], dependencies=OWN_ONLY)
async def deny(
    accountId: str, body: ReasonIn, request: Request, version: IfMatch = None, me: Principal = Depends(require_admin)
) -> JSONResponse:
    return with_etag(await svc(request).deny(me, accountId, if_match(version), body.reason, cid(request)))


@router.post("/admin/accounts/{accountId}/suspend", tags=["admin-accounts"], dependencies=OWN_ONLY)
async def suspend(
    accountId: str, body: ReasonIn, request: Request, version: IfMatch = None, me: Principal = Depends(require_admin)
) -> JSONResponse:
    return with_etag(await svc(request).suspend(me, accountId, if_match(version), body.reason, cid(request)))


@router.post("/admin/accounts/{accountId}/mfa/reset", tags=["admin-accounts"], dependencies=OWN_ONLY)
async def reset_mfa(
    accountId: str, body: ReasonIn, request: Request, version: IfMatch = None, me: Principal = Depends(require_admin)
) -> JSONResponse:
    return with_etag(await svc(request).reset_mfa(me, accountId, if_match(version), body.reason, cid(request)))


@router.post("/admin/accounts/{accountId}/reactivate", tags=["admin-accounts"], dependencies=OWN_ONLY)
async def reactivate(
    accountId: str, request: Request, version: IfMatch = None, me: Principal = Depends(require_admin)
) -> JSONResponse:
    return with_etag(await svc(request).reactivate(me, accountId, if_match(version), cid(request)))


@router.get("/admin/accounts/{accountId}/export", tags=["admin-accounts"])
async def export_account(accountId: str, request: Request, me: Principal = Depends(require_admin)) -> JSONResponse:
    body = await svc(request).export_data(accountId, by=me, for_admin=True, cid=cid(request))
    return export_response(body, f"cimh-data-{accountId}-{body['generatedAt'][:10]}.json")


@router.post("/admin/accounts/{accountId}/erase", status_code=204, tags=["admin-accounts"])
async def erase(
    accountId: str, body: EraseIn, request: Request, version: IfMatch = None, me: Principal = Depends(require_admin)
) -> Response:
    await svc(request).erase(me, accountId, if_match(version), body.reason, cid(request), body.email)
    return Response(status_code=204)


@router.put("/admin/accounts/{accountId}/role", tags=["admin-accounts"], dependencies=OWN_ONLY)
async def change_role(
    accountId: str, body: RoleIn, request: Request, version: IfMatch = None, me: Principal = Depends(require_admin)
) -> JSONResponse:
    return with_etag(await svc(request).change_role(me, accountId, if_match(version), body.role, cid(request)))


# ---------------------------------------------------------------- organisations


@router.get("/organisations", tags=["organisations"])
async def list_orgs(
    request: Request,
    q: Annotated[str | None, Query(max_length=100)] = None,
    emailDomain: str | None = None,
    cursor: str | None = None,
    limit: Limit = None,
    me: Principal = Depends(require_staff),
) -> dict[str, Any]:
    items, nxt = await svc(request).list_orgs(q, emailDomain, cursor, limit)
    return {"items": items, "nextCursor": nxt}


@router.post("/organisations", status_code=201, tags=["organisations"], dependencies=OWN_ONLY)
async def create_org(body: OrgIn, request: Request, me: Principal = Depends(require_admin)) -> JSONResponse:
    return with_etag(await svc(request).create_org(me, body.model_dump(exclude_none=True), cid(request)), 201)


@router.get("/organisations/{organisationId}", tags=["organisations"])
async def get_org(organisationId: str, request: Request, me: Principal = Depends(current_principal)) -> JSONResponse:
    return with_etag(await svc(request).get_org(me, organisationId))


@router.patch("/organisations/{organisationId}", tags=["organisations"])
async def patch_org(
    organisationId: str, body: OrgIn, request: Request, version: IfMatch = None, me: Principal = Depends(require_admin)
) -> JSONResponse:
    fields = body.model_dump(exclude_unset=True)
    return with_etag(await svc(request).update_org(me, organisationId, if_match(version), fields, cid(request)))


@router.post("/organisations/{organisationId}/merge", tags=["organisations"], dependencies=OWN_ONLY)
async def merge_org(
    organisationId: str, body: MergeIn, request: Request, me: Principal = Depends(require_admin)
) -> JSONResponse:
    return with_etag(await svc(request).merge_org(me, organisationId, body.targetId, cid(request)))


# ---------------------------------------------------------------- audit


@router.get("/audit", tags=["audit"])
async def audit(
    request: Request,
    entityType: str | None = None,
    entityId: str | None = None,
    actorId: str | None = None,
    action: str | None = None,
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: datetime | None = None,
    cursor: str | None = None,
    limit: Limit = None,
    me: Principal = Depends(require_admin),
) -> dict[str, Any]:
    items, nxt = await svc(request).list_audit(
        {"entityType": entityType, "entityId": entityId, "actorId": actorId, "action": action, "from": from_, "to": to},
        cursor,
        limit,
    )
    return {"items": items, "nextCursor": nxt}


# ---------------------------------------------------------------- internal (not routed by nginx)


MAX_TOKEN_REQUEST_BYTES = 8 * 1024
# The token type name of RFC 6750, not a credential.
TOKEN_TYPE = "Bearer"  # noqa: S105  # nosec B105
TOKEN_REQUEST_BODY = {
    "required": True,
    "content": {
        "application/x-www-form-urlencoded": {
            "schema": {
                "type": "object",
                "required": ["grant_type"],
                "properties": {
                    "grant_type": {"type": "string", "enum": ["client_credentials"]},
                    "scope": {"type": "string"},
                    "audience": {"type": "string"},
                    "client_id": {"type": "string"},
                    "client_secret": {"type": "string"},
                },
            }
        }
    },
}


def _oauth_error(exc: ClientCredentialsError) -> JSONResponse:
    headers = {"Cache-Control": "no-store"}
    if exc.status == 401:
        headers["WWW-Authenticate"] = 'Basic realm="stores-svc"'
    return JSONResponse(
        {"error": exc.error, "error_description": exc.description}, status_code=exc.status, headers=headers
    )


def _client_credentials(request: Request, form: dict[str, str]) -> tuple[str, str]:
    """The client's id and secret: HTTP Basic (what the sign-in service's clients use), else the form fields."""
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "basic":
        try:
            client_id, sep, secret = base64.b64decode(value.strip(), validate=True).decode().partition(":")
        except (binascii.Error, ValueError) as exc:
            raise ClientCredentialsError(401, "invalid_client", "Malformed client credentials") from exc
        if not sep:
            raise ClientCredentialsError(401, "invalid_client", "Malformed client credentials")
        return unquote_plus(client_id), unquote_plus(secret)
    return form.get("client_id", ""), form.get("client_secret", "")


@router.post(
    "/internal/token",
    tags=["internal"],
    dependencies=OWN_ONLY,
    openapi_extra={"requestBody": TOKEN_REQUEST_BODY},
)
async def token(request: Request) -> JSONResponse:
    """OAuth client-credentials grant, as the suite's sign-in service offers it (stand-in: `AUTH_MODE=own`)."""
    try:
        raw = await request.body()
        if len(raw) > MAX_TOKEN_REQUEST_BYTES:
            raise ClientCredentialsError(400, "invalid_request", "Request too large")
        try:
            fields = parse_qs(raw.decode(), keep_blank_values=True, strict_parsing=bool(raw), max_num_fields=20)
        except ValueError as exc:
            raise ClientCredentialsError(400, "invalid_request", "The body must be form-encoded") from exc
        if any(len(v) != 1 for v in fields.values()):
            raise ClientCredentialsError(400, "invalid_request", "A parameter is repeated")
        form = {k: v[0] for k, v in fields.items()}
        if not form.get("grant_type"):
            raise ClientCredentialsError(400, "invalid_request", "grant_type is required")
        if form["grant_type"] != "client_credentials":
            raise ClientCredentialsError(400, "unsupported_grant_type", "Only client_credentials is offered here")
        client_id, secret = _client_credentials(request, form)
        access_token, ttl, scope = await svc(request).client_credentials_token(
            client_id, secret, form.get("scope"), form.get("audience")
        )
    except ClientCredentialsError as exc:
        return _oauth_error(exc)
    return JSONResponse(
        {"access_token": access_token, "token_type": TOKEN_TYPE, "expires_in": ttl, "scope": scope},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/internal/accounts/{accountId}", tags=["internal"])
async def internal_account(
    accountId: str, request: Request, me: Principal = Depends(MAY_READ_ACCOUNTS)
) -> dict[str, Any]:
    return await svc(request).internal_account(accountId)


@router.get("/internal/codes/{codeRef}", tags=["internal"], dependencies=OWN_ONLY)
async def internal_code(codeRef: str, request: Request, me: Principal = Depends(MAY_CLAIM_CODES)) -> dict[str, Any]:
    """One-time codes exist only while identity-svc signs people in itself (`AUTH_MODE=own`)."""
    return await svc(request).claim_code(me, codeRef)
