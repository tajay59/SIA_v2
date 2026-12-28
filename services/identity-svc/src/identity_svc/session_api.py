"""HTTP layer of the session service (`AUTH_MODE=suite`); the logic is in `sessions.py`.

    GET  /auth/login?app=shop|sia[&returnTo=/path]   302 to the suite's sign-in service
    GET  /auth/callback                              302 back into the app, with the session cookie (or to
                                                     SIA Mobile's link, for a sign-in it started: mobile_api.py)
    POST /auth/logout                                (in api.py: one route, two modes) -> `suite_logout`
    POST /auth/backchannel-logout                    the sign-in service ends sessions (signed logout token)
    GET  /internal/session                           the gateway's `auth_request` (its `/_session`)

None of these exist in `AUTH_MODE=own` (404).

Cookies. One host-only session cookie per app (`stores_session`, `sia_session`: ports do not separate cookies,
so two apps on one host name need two names), `HttpOnly`, `SameSite=Lax`, `Secure` unless `COOKIE_SECURE=false`,
path `/api`. Beside it the readable `csrf_token` cookie the web apps already echo in `X-CSRF-Token`.

`/internal/session` is called by the gateway only, for every API request, with the request's own headers and:

    X-Session-App: shop | sia          which app's gateway port this is (required)
    X-Original-Method: <method>        the method of the request being checked (missing = treated as a write)

It answers 204 with `X-Session-Authorization: Bearer <access token>` for the gateway to send upstream as
`Authorization`; 204 without that header for a visitor (no cookie); 401 when the cookie names no live session;
403 when a write does not come from the app's own origin with the CSRF token; 503 when the access token has
expired and the sign-in service cannot be reached. The path is under `/internal/`, which the edge refuses from
outside: answering it to a browser would hand the token to page scripts.
"""

from __future__ import annotations

import hmac
import logging
import secrets
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from cimh_common.auth import CSRF_COOKIE, CSRF_HEADER, UNSAFE_METHODS, auth_mode, check_csrf, cookie_values
from cimh_common.errors import ProblemError, not_found, unauthorized

from .config import APPS
from .mobile import MobileSignIn
from .sessions import InvalidLogoutToken, ProviderUnavailable, SessionEnded, SessionService, SignInError

log = logging.getLogger("identity.sessions")

SESSION_COOKIES = {"shop": "stores_session", "sia": "sia_session"}
BINDER_COOKIES = {"shop": "stores_signin", "sia": "sia_signin"}
SESSION_COOKIE_PATH = "/api"
CALLBACK_PATH = "/api/identity/v1/auth/callback"
APP_HEADER = "X-Session-App"
METHOD_HEADER = "X-Original-Method"
TOKEN_HEADER = "X-Session-Authorization"  # noqa: S105  # nosec B105  (a header name)
STATE_HEADER = "X-Session-State"
SIGNIN_ERROR_PATH = "/login"
MAX_CANDIDATES = 4
MAX_LOGOUT_BODY = 16 * 1024
NO_STORE = {"Cache-Control": "no-store"}


def suite_mode_only() -> None:
    """The session service exists in `AUTH_MODE=suite` only."""
    if auth_mode() != "suite":
        raise not_found()


def sessions(request: Request) -> SessionService:
    s: SessionService = request.app.state.sessions
    return s


def _cookie_flags(request: Request) -> dict[str, Any]:
    # Host-only on purpose: no Domain, whatever COOKIE_DOMAIN says for the own-mode cookies.
    return {"secure": request.app.state.settings.cookie_secure, "samesite": "lax"}


def set_session_cookies(resp: Response, request: Request, app: str, handle: str) -> None:
    flags = _cookie_flags(request)
    max_age = request.app.state.settings.session_ttl
    resp.set_cookie(SESSION_COOKIES[app], handle, max_age=max_age, httponly=True, path=SESSION_COOKIE_PATH, **flags)
    # Double-submit CSRF token: readable by the app's scripts, echoed in X-CSRF-Token.
    resp.set_cookie(CSRF_COOKIE, secrets.token_urlsafe(24), max_age=max_age, httponly=False, path="/", **flags)


def clear_session_cookies(resp: Response, request: Request, app: str) -> None:
    flags = _cookie_flags(request)
    resp.delete_cookie(SESSION_COOKIES[app], path=SESSION_COOKIE_PATH, httponly=True, **flags)
    resp.delete_cookie(CSRF_COOKIE, path="/", **flags)


def set_binder_cookie(resp: Response, request: Request, app: str, binder: str) -> None:
    """Ties a sign-in to the browser that started it; read back at the callback only."""
    max_age = request.app.state.settings.signin_state_ttl
    flags = _cookie_flags(request)
    resp.set_cookie(BINDER_COOKIES[app], binder, max_age=max_age, httponly=True, path=CALLBACK_PATH, **flags)


def _origin_ok(request: Request, app: str) -> bool:
    return request.headers.get("origin", "") == sessions(request).client(app).origin


router = APIRouter(dependencies=[Depends(suite_mode_only)])


@router.get("/auth/login", tags=["auth"], status_code=302, response_class=RedirectResponse)
async def start_sign_in(
    request: Request,
    app: Literal["shop", "sia"],
    returnTo: Annotated[str | None, Query(max_length=512)] = None,
) -> Response:
    url, binder = await sessions(request).begin(app, returnTo)
    resp = RedirectResponse(url, status_code=302, headers=NO_STORE)
    set_binder_cookie(resp, request, app, binder)
    return resp


@router.get("/auth/callback", tags=["auth"], status_code=302, response_class=RedirectResponse)
async def finish_sign_in(request: Request) -> Response:
    svc = sessions(request)
    params: dict[str, str] = {}
    for key, value in request.query_params.multi_items():
        if key in params:  # a repeated parameter is not something the sign-in service sends
            raise ProblemError(400, "SIGNIN_FAILED", "Sign-in could not be completed; start again")
        params[key] = value
    binders = [v for name in BINDER_COOKIES.values() for v in cookie_values(request, name)[:MAX_CANDIDATES]]
    mobile: MobileSignIn | None = request.app.state.mobile
    phone = await mobile.pending(params.get("state")) if mobile else None
    try:
        done = await svc.complete(params, binders)
    except SignInError as exc:
        log.info("sign-in not completed: %s", exc.detail)
        if exc.app is None:
            # Not a round trip this service started for this browser: there is no app to go back to.
            raise ProblemError(400, "SIGNIN_FAILED", "Sign-in could not be completed; start again") from exc
        if mobile and phone:
            target = mobile.link(phone, error=exc.code)
        else:
            target = f"{svc.client(exc.app).origin}{SIGNIN_ERROR_PATH}?{urlencode({'error': exc.code})}"
        resp = RedirectResponse(target, status_code=302, headers=NO_STORE)
        resp.delete_cookie(BINDER_COOKIES[exc.app], path=CALLBACK_PATH, httponly=True, **_cookie_flags(request))
        return resp
    if mobile and phone:  # no cookie: the browser only carried the sign-in, the session is the phone app's
        resp = RedirectResponse(await mobile.issue_code(done, phone), status_code=302, headers=NO_STORE)
    else:
        resp = RedirectResponse(svc.client(done.app).origin + done.return_to, status_code=302, headers=NO_STORE)
        set_session_cookies(resp, request, done.app, done.handle)
    resp.delete_cookie(BINDER_COOKIES[done.app], path=CALLBACK_PATH, httponly=True, **_cookie_flags(request))
    return resp


async def suite_logout(request: Request) -> Response:
    """`POST /auth/logout` in suite mode: end the sessions of both apps that came from this browser's sign-in,
    then tell the app where to send the browser to sign out of the sign-in service too."""
    svc = sessions(request)
    origin = request.headers.get("origin", "")
    app = next((a for a in APPS if svc.client(a).origin == origin), None)
    if app is None:
        raise ProblemError(403, "CSRF_FAILED", "Sign-out must come from the application itself")
    handles = cookie_values(request, SESSION_COOKIES[app])[:MAX_CANDIDATES]
    if handles:
        check_csrf(request)
    for handle in handles:
        await svc.end_sign_in(handle, app)
    resp = JSONResponse({"redirectTo": await svc.provider.end_session_url(svc.client(app))}, headers=NO_STORE)
    clear_session_cookies(resp, request, app)
    return resp


LOGOUT_TOKEN_BODY = {
    "required": True,
    "content": {
        "application/x-www-form-urlencoded": {
            "schema": {
                "type": "object",
                "required": ["logout_token"],
                "properties": {"logout_token": {"type": "string"}},
            }
        }
    },
}


def _logout_refused(description: str, status: int = 400) -> JSONResponse:
    # OpenID Connect Back-Channel Logout 1.0 §2.8: 400 with an OAuth-style body; never cached.
    return JSONResponse({"error": "invalid_request", "error_description": description}, status, headers=NO_STORE)


@router.post("/auth/backchannel-logout", tags=["auth"], openapi_extra={"requestBody": LOGOUT_TOKEN_BODY})
async def backchannel_logout(request: Request) -> Response:
    raw = await request.body()
    if len(raw) > MAX_LOGOUT_BODY:
        return _logout_refused("Request too large")
    try:
        fields = parse_qs(raw.decode(), keep_blank_values=True, strict_parsing=bool(raw), max_num_fields=10)
    except ValueError:
        return _logout_refused("The body must be form-encoded")
    tokens = fields.get("logout_token", [])
    if len(tokens) != 1 or not tokens[0]:
        return _logout_refused("logout_token is required, once")
    try:
        await sessions(request).backchannel_logout(tokens[0])
    except InvalidLogoutToken:
        return _logout_refused("The logout token is not valid")
    except ProviderUnavailable:
        # The token could not be checked (no signing keys): the sender retries.
        return JSONResponse({"error": "temporarily_unavailable"}, 503, headers={**NO_STORE, "Retry-After": "5"})
    return Response(status_code=200, headers=NO_STORE)


def _bearer_handle(request: Request) -> str | None:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    return value.strip() or None if scheme.lower() == "bearer" else None


@router.get("/internal/session", tags=["internal"], status_code=204)
async def session_for_gateway(request: Request) -> Response:
    svc = sessions(request)
    app = request.headers.get(APP_HEADER, "").strip().lower()
    if app not in APPS:
        raise ProblemError(400, None, f"{APP_HEADER} must be shop or sia")
    # A session handle sent as a bearer token is a native app's (it holds no cookie, so there is nothing for
    # another site to ride on, and no Origin or CSRF check). Only a session made for such a client answers to it.
    bearer = _bearer_handle(request)
    handles = [bearer] if bearer else cookie_values(request, SESSION_COOKIES[app])[:MAX_CANDIDATES]
    if not handles:
        return Response(status_code=204, headers={**NO_STORE, STATE_HEADER: "none"})
    kind = "mobile" if bearer else "web"
    # A write that rides on the cookie is checked before anything is looked up (one read per call below).
    if not bearer and request.headers.get(METHOD_HEADER, "POST").upper() in UNSAFE_METHODS:
        if not _origin_ok(request, app):
            raise ProblemError(403, "CSRF_FAILED", "The request does not come from the application")
        _check_csrf_header(request)
    token: str | None = None
    for handle in handles:
        try:
            token = await svc.access_token(handle, app, kind=kind)
        except SessionEnded:
            continue
        break
    if token is None:
        problem = unauthorized("The session has ended; sign in again", code="SESSION_ENDED")
        problem.headers = {**NO_STORE, STATE_HEADER: "ended"}
        raise problem
    return Response(status_code=204, headers={**NO_STORE, STATE_HEADER: "active", TOKEN_HEADER: f"Bearer {token}"})


def _check_csrf_header(request: Request) -> None:
    """py-common's double-submit check, for the method of the request the gateway is asking about."""
    header = request.headers.get(CSRF_HEADER, "").encode()
    cookies = cookie_values(request, CSRF_COOKIE)[:MAX_CANDIDATES]
    if not header or not any(hmac.compare_digest(c.encode(), header) for c in cookies):
        raise ProblemError(403, "CSRF_FAILED", "Missing or invalid CSRF token")
