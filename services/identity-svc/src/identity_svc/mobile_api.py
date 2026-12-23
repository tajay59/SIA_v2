"""HTTP layer of the SIA Mobile sign-in (`mobile.py`). 404 unless `AUTH_MODE=suite` and `MOBILE_APP_LINK` is set.

    GET  /auth/mobile/start      302 to the suite's sign-in service (opened in the phone's browser)
    GET  /auth/callback          (in session_api.py: one redirect URI) 302 to the app's link with a one-time code
    POST /auth/mobile/exchange   code + PKCE verifier -> the session handle
    POST /auth/mobile/sign-out   ends the phone's session

The handle comes back to these routes in the body, not in `Authorization`: the gateway drops that header on every
`/auth/` route.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from cimh_common.errors import not_found

from .mobile import APP, MobileSignIn
from .session_api import NO_STORE, set_binder_cookie, suite_mode_only


def mobile(request: Request) -> MobileSignIn:
    m: MobileSignIn | None = request.app.state.mobile
    if m is None:
        raise not_found()
    return m


class ExchangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(pattern=r"^[A-Za-z0-9_-]{20,128}$")
    codeVerifier: str = Field(pattern=r"^[A-Za-z0-9._~-]{43,128}$")  # RFC 7636 §4.1


class SignOutIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sessionHandle: str = Field(pattern=r"^[A-Za-z0-9_-]{20,128}$")


router = APIRouter(dependencies=[Depends(suite_mode_only)])


@router.get("/auth/mobile/start", tags=["auth"], status_code=302, response_class=RedirectResponse)
async def start_mobile_sign_in(
    request: Request,
    code_challenge: Annotated[str, Query(pattern=r"^[A-Za-z0-9_-]{43}$")],
    code_challenge_method: Literal["S256"],
    state: Annotated[str, Query(pattern=r"^[A-Za-z0-9_-]{16,128}$")],
    m: MobileSignIn = Depends(mobile),
) -> Response:
    url, binder = await m.begin(code_challenge, state)
    resp = RedirectResponse(url, status_code=302, headers=NO_STORE)
    set_binder_cookie(resp, request, APP, binder)
    return resp


@router.post("/auth/mobile/exchange", tags=["auth"])
async def exchange_mobile_code(body: ExchangeIn, m: MobileSignIn = Depends(mobile)) -> JSONResponse:
    done = await m.exchange(body.code, body.codeVerifier)
    content: dict[str, Any] = {
        "sessionHandle": done.handle,
        "expiresAt": done.expires_at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    }
    return JSONResponse(content, headers=NO_STORE)


@router.post("/auth/mobile/sign-out", tags=["auth"])
async def sign_out_mobile(body: SignOutIn, m: MobileSignIn = Depends(mobile)) -> JSONResponse:
    return JSONResponse({"redirectTo": await m.sign_out(body.sessionHandle)}, headers=NO_STORE)
