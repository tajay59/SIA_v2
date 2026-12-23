"""FastAPI dependencies for authentication, roles and ownership (API README §3).

Usage:
    @router.get("/requests/{id}")
    async def get_request(id: str, me: Principal = Depends(require_roles("user", "staff", "admin"))):
        req = await repo.get(id)
        ensure_visible(me, owner_id=req.requester_id, org_id=req.org_id, same_org=True)
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace

from fastapi import Request

from .auth import Directory, Principal, Role, TokenVerifier, check_csrf, extract_tokens
from .errors import ProblemError, forbidden, not_found, unauthorized

log = logging.getLogger("cimh.authz")


def _verifier(request: Request) -> TokenVerifier:
    verifier: TokenVerifier | None = getattr(request.app.state, "token_verifier", None)
    if verifier is None:
        raise ProblemError(503, "DEPENDENCY_UNAVAILABLE", "Token verifier not configured")
    return verifier


async def _first_valid(verifier: TokenVerifier, tokens: list[str]) -> Principal:
    """The first token that verifies. Only a 401 moves on (a stray cookie of the same name, see `cookie_values`);
    anything else (503: revocation check down) stops. None valid: the first token's error (ours, e.g. TOKEN_EXPIRED,
    so the client still refreshes)."""
    first: ProblemError | None = None
    for token in tokens:
        try:
            return await verifier.verify(token)
        except ProblemError as exc:
            if exc.status != 401:
                raise
            first = first or exc
    raise first or unauthorized()


async def _with_email(request: Request, principal: Principal) -> Principal:
    """Add the caller's email from the accounts directory (`create_app(directory=...)`): the token has none.

    It names people in audit entries and decides `require_requester`. A lookup that fails does not fail the
    request: the email stays empty with `email_known` False, and only `require_requester` refuses then.
    """
    directory: Directory | None = getattr(request.app.state, "directory", None)
    if directory is None or principal.role == "service":
        return principal
    try:
        account = await directory(principal.sub)
    except Exception as exc:
        log.warning("accounts directory did not answer (%s)", type(exc).__name__)
        return principal
    return replace(principal, email=str((account or {}).get("email") or ""), email_known=True)


async def _token_principal(request: Request) -> Principal | None:
    """The verified token's principal, or None without a token. No role or MFA rules: building block only."""
    tokens, from_cookie = extract_tokens(request)
    if not tokens:
        return None
    principal = await _first_valid(_verifier(request), tokens)
    if from_cookie:
        check_csrf(request)
    principal = await _with_email(request, principal)
    request.state.principal = principal
    return principal


async def optional_principal(request: Request) -> Principal | None:
    """Public endpoints that show more to signed-in callers (e.g. the catalogue's staff view).

    Same rules as every other user endpoint (pen test 2026-11): service tokens are refused, and an admin
    without MFA gets 403 MFA_REQUIRED instead of the staff view. No token: anonymous (None).
    """
    principal = await _token_principal(request)
    if principal is None:
        return None
    if principal.role == "service":
        raise forbidden("Service tokens cannot call user endpoints")
    if principal.is_admin and not principal.mfa:
        raise forbidden("Set up multi-factor sign-in first", code="MFA_REQUIRED")
    return principal


async def authenticated_principal(request: Request) -> Principal:
    """Any valid token, including an admin who has not set up MFA yet.

    Use ONLY on the endpoints needed to finish MFA setup (/auth/mfa/*, GET /me, /auth/logout).
    """
    principal = await _token_principal(request)
    if principal is None:
        raise unauthorized()
    if principal.role == "service":
        # Service tokens are for /internal/* (require_service) only, never user endpoints.
        raise forbidden("Service tokens cannot call user endpoints")
    return principal


async def require_admin_mfa_setup(request: Request) -> Principal:
    """Admin, MFA not required yet: only for /auth/mfa/setup and /auth/mfa/confirm."""
    principal = await authenticated_principal(request)
    if principal.role != "admin":
        raise forbidden("Only admins use multi-factor sign-in")
    return principal


async def current_principal(request: Request) -> Principal:
    """Any valid token. Admin tokens without MFA (TR-AUTH-9) are refused with MFA_REQUIRED."""
    principal = await authenticated_principal(request)
    if principal.is_admin and not principal.mfa:
        raise forbidden("Set up multi-factor sign-in first", code="MFA_REQUIRED")
    return principal


def require_roles(*roles: Role) -> Callable[[Request], Awaitable[Principal]]:
    allowed = frozenset(roles)
    if not allowed:
        raise ValueError("require_roles needs at least one role")

    async def dependency(request: Request) -> Principal:
        principal = await _token_principal(request)
        if principal is None:
            raise unauthorized()
        if principal.role not in allowed:
            raise forbidden(f"Requires role: {', '.join(sorted(allowed))}")
        if principal.is_admin and not principal.mfa:
            raise forbidden("Set up multi-factor sign-in first", code="MFA_REQUIRED")
        return principal

    return dependency


require_staff = require_roles("staff", "admin")
require_admin = require_roles("admin")
require_service = require_roles("service")


def require_scope(scope: str) -> Callable[[Request], Awaitable[Principal]]:
    """Internal endpoints: a service token whose `scope` holds `scope` (least privilege, pen test 2026-11).

    `require_service` alone admits every service; use this so a compromised service reaches only what it needs.
    The caller's name plays no part: the sign-in service decides which client holds which scope
    (`cimh_common.clients.CLIENT_SCOPES` lists them).
    """
    if not scope:
        raise ValueError("require_scope needs a scope")
    base = require_roles("service")

    async def dependency(request: Request) -> Principal:
        principal = await base(request)
        if scope not in principal.scopes:
            raise forbidden("This service may not call this endpoint")
        return principal

    return dependency


async def require_requester(request: Request) -> Principal:
    """Cart and request-submission endpoints: role `user`, not a @cimh.edu.bb account.

    The email comes from the accounts directory. If it could not be read the rule cannot be applied, and the
    answer is 503, not a guess.
    """
    principal = await require_roles("user")(request)
    if not principal.email_known:
        raise ProblemError(503, "DEPENDENCY_UNAVAILABLE", "Account lookup unavailable; try again shortly")
    if principal.is_cimh:
        raise forbidden("CIMH accounts cannot request items", code="CIMH_CANNOT_REQUEST")
    return principal


def can_see(principal: Principal, *, owner_id: str | None, org_id: str | None = None, same_org: bool = False) -> bool:
    """Staff/admin see everything; users see their own, plus same-org if `same_org`."""
    if principal.is_staff:
        return True
    if owner_id is not None and owner_id == principal.sub:
        return True
    return bool(same_org and org_id and principal.org_id and org_id == principal.org_id)


def ensure_visible(
    principal: Principal, *, owner_id: str | None, org_id: str | None = None, same_org: bool = False
) -> None:
    """Raise 404 (not 403) so callers can't learn that hidden data exists."""
    if not can_see(principal, owner_id=owner_id, org_id=org_id, same_org=same_org):
        raise not_found()


def ensure_can_act(principal: Principal, *, owner_id: str | None, org_id: str | None = None) -> None:
    """Only the requester or an admin may act; same-org users can see but get 403 here."""
    if principal.is_admin or (owner_id is not None and owner_id == principal.sub):
        return
    if can_see(principal, owner_id=owner_id, org_id=org_id, same_org=True):
        raise forbidden("Only the requester or an admin can do this")
    raise not_found()
