"""`AUTH_MODE=suite`: SIA Mobile's sign-in (`mobile.py`): start, the return to the app's link, the exchange of the
one-time code, the handle as Bearer, and the phone's sign-out."""

from __future__ import annotations

import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from cimh_common.testing import AsyncMongoMock
from identity_svc.config import _app_link
from identity_svc.main import BASE
from identity_svc.mobile import s256
from identity_svc.session_api import APP_HEADER, METHOD_HEADER, SESSION_COOKIES, TOKEN_HEADER

from .suite_ctx import APP_LINK, ORIGINS, SuiteCtx, person, suite  # noqa: F401
from .suite_provider import ISSUER, claims_of
from .test_suite_signin import query

STAFF = {"sia": ["storekeeper"]}


class Phone:
    """The app on a phone: its verifier and state, and the phone's browser."""

    def __init__(self, ctx: SuiteCtx) -> None:
        self.ctx = ctx
        self.verifier = secrets.token_urlsafe(64)
        self.state = secrets.token_urlsafe(24)
        self.browser = ctx.browser("sia", new=True)

    def start(self, **override: str) -> Any:
        params = {"code_challenge": s256(self.verifier), "code_challenge_method": "S256", "state": self.state}
        return self.browser.get(self.ctx.url("/auth/mobile/start"), params={**params, **override})

    def back(self) -> str:
        """Sign in in the browser; the address the browser is sent to at the end."""
        started = self.start()
        assert started.status_code == 302, started.text
        done = self.browser.get(self.ctx.provider.authorize(started.headers["location"]))
        assert done.status_code == 302, done.text
        assert SESSION_COOKIES["sia"] + "=" not in done.headers.get("set-cookie", "")
        return str(done.headers["location"])

    def exchange(self, code: str, verifier: str | None = None, ctx: SuiteCtx | None = None) -> Any:
        app = (ctx or self.ctx).browser("sia", new=True)
        return app.post(BASE + "/auth/mobile/exchange", json={"code": code, "codeVerifier": verifier or self.verifier})

    def sign_in(self) -> str:
        r = self.exchange(query(self.back())["code"])
        assert r.status_code == 200, r.text
        return str(r.json()["sessionHandle"])


def check(ctx: SuiteCtx, handle: str, app: str = "sia") -> Any:
    """The gateway's question about a write from the phone."""
    headers = {APP_HEADER: app, METHOD_HEADER: "POST", "Authorization": f"Bearer {handle}"}
    return ctx.browser(app, new=True).get(ctx.url("/internal/session"), headers=headers)


def assert_refused(r: Any) -> None:
    assert r.status_code == 400, r.text
    assert r.json()["code"] == "SIGNIN_FAILED"


@pytest.fixture
def phone(suite: SuiteCtx) -> Phone:  # noqa: F811
    suite.provider.add(person(roles=STAFF))
    return Phone(suite)


def test_journey_start_link_exchange_call_sign_out(phone: Phone) -> None:
    ctx = phone.ctx
    link = phone.back()
    assert link.startswith(APP_LINK + "?")
    assert set(query(link)) == {"code", "state"}
    assert query(link)["state"] == phone.state
    r = phone.exchange(query(link)["code"])
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    assert "set-cookie" not in r.headers
    handle = r.json()["sessionHandle"]
    (doc,) = ctx.docs()
    assert (doc["app"], doc["kind"]) == ("sia", "mobile")
    # Seven days from the sign-in, as for a browser, and not from the exchange.
    assert doc["expiresAt"] - doc["createdAt"] == timedelta(seconds=ctx.settings.session_ttl)
    expires = datetime.fromisoformat(r.json()["expiresAt"])
    assert abs((expires - doc["expiresAt"]).total_seconds()) < 0.01

    answer = check(ctx, handle)
    assert answer.status_code == 204
    claims = claims_of(answer.headers[TOKEN_HEADER].removeprefix("Bearer "))
    assert (claims["aud"], claims["roles"]) == ("sia", ["storekeeper"])

    out = ctx.browser("sia", new=True).post(ctx.url("/auth/mobile/sign-out"), json={"sessionHandle": handle})
    assert out.json() == {"redirectTo": f"{ISSUER}/logout?client_id=sia"}
    assert ctx.docs() == []
    assert check(ctx, handle).status_code == 401
    again = ctx.browser("sia", new=True).post(ctx.url("/auth/mobile/sign-out"), json={"sessionHandle": handle})
    assert again.status_code == 200


def test_a_refresh_does_not_extend_the_session(phone: Phone) -> None:
    handle = phone.sign_in()
    (before,) = phone.ctx.docs()
    phone.ctx.expire_access(0)
    assert check(phone.ctx, handle).status_code == 204
    assert phone.ctx.provider.refresh_count() == 1
    (after,) = phone.ctx.docs()
    assert after["expiresAt"] == before["expiresAt"]


def test_code_and_handle_are_stored_only_as_hashes(phone: Phone) -> None:
    code = query(phone.back())["code"]
    assert code not in repr(phone.ctx.docs("mobile_codes"))
    assert code not in repr(phone.ctx.docs())
    handle = phone.exchange(code).json()["sessionHandle"]
    assert handle not in repr(phone.ctx.docs())
    assert phone.ctx.docs("mobile_codes") == []


def test_the_link_comes_only_from_the_setting(phone: Phone) -> None:
    started = phone.start(
        redirect_uri="https://evil.test/x", returnTo="https://evil.test", app_link="https://evil.test"
    )
    back = phone.browser.get(phone.ctx.provider.authorize(started.headers["location"]) + "&app_link=https://evil.test")
    assert back.headers["location"].startswith(APP_LINK + "?")
    assert "evil" not in back.headers["location"]


def test_a_code_works_once(phone: Phone) -> None:
    code = query(phone.back())["code"]
    handle = phone.exchange(code).json()["sessionHandle"]
    assert_refused(phone.exchange(code))
    assert check(phone.ctx, handle).status_code == 204  # the first one's session is untouched


def test_a_wrong_verifier_uses_the_code_up_and_ends_the_session(phone: Phone) -> None:
    code = query(phone.back())["code"]
    assert_refused(phone.exchange(code, secrets.token_urlsafe(64)))
    assert phone.ctx.docs() == []
    assert_refused(phone.exchange(code))


def test_an_expired_code_is_refused(phone: Phone) -> None:
    code = query(phone.back())["code"]
    (doc,) = phone.ctx.docs("mobile_codes")
    assert doc["expiresAt"] - doc["createdAt"] == timedelta(seconds=60)
    past = datetime.now(UTC) - timedelta(seconds=1)
    phone.ctx.run(phone.ctx.db["mobile_codes"].update_many({}, {"$set": {"expiresAt": past}}))
    assert_refused(phone.exchange(code))
    assert phone.ctx.docs() == []


def test_a_code_never_exchanged_leaves_a_session_that_ends_with_it(phone: Phone) -> None:
    phone.back()
    (session,) = phone.ctx.docs()
    assert session["expiresAt"] - session["createdAt"] == timedelta(seconds=60)


def test_signing_out_at_the_sign_in_service_before_the_exchange(phone: Phone) -> None:
    code = query(phone.back())["code"]
    phone.ctx.run(phone.ctx.sessions.end_by_subject(phone.ctx.docs()[0]["sub"], reason="account"))
    assert_refused(phone.exchange(code))


def test_unknown_code(phone: Phone) -> None:
    assert_refused(phone.exchange(secrets.token_urlsafe(32)))


class _SlowRead:
    """`mobile_codes` for one process, whose reads all finish before any delete: the worst interleaving."""

    def __init__(self, coll: Any, barrier: asyncio.Barrier) -> None:
        self._c, self._barrier = coll, barrier

    async def find_one(self, *a: Any) -> Any:
        doc = await self._c.find_one(*a)
        await self._barrier.wait()
        return doc

    def __getattr__(self, name: str) -> Any:
        return getattr(self._c, name)


def test_two_processes_one_exchange(phone: Phone) -> None:
    a = phone.ctx
    b = SuiteCtx(db=a.db, provider=a.provider, secrets=a.secrets, data_key_b64=a.settings.data_key_b64)
    code = query(phone.back())["code"]

    async def call(ctx: SuiteCtx) -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ctx.app), base_url=ORIGINS["sia"]) as client:
            body = {"code": code, "codeVerifier": phone.verifier}
            return await client.post(BASE + "/auth/mobile/exchange", json=body)

    async def run() -> list[httpx.Response]:
        barrier = asyncio.Barrier(2)
        for ctx in (a, b):
            ctx.app.state.mobile.codes = _SlowRead(ctx.db["mobile_codes"], barrier)
        return list(await asyncio.wait_for(asyncio.gather(call(a), call(b)), 10))

    results = asyncio.run(run())
    b.loop.close()
    assert sorted(r.status_code for r in results) == [200, 400]
    (won,) = [r for r in results if r.status_code == 200]
    assert check(a, won.json()["sessionHandle"]).status_code == 204


@pytest.mark.parametrize(
    "bad",
    [
        {"code_challenge_method": "plain"},
        {"code_challenge": "short"},
        {"code_challenge": "a" * 42 + "="},
        {"state": "short"},
        {"state": "x" * 20 + "&code=1"},
    ],
)
def test_start_refuses_what_is_not_pkce_s256(phone: Phone, bad: dict[str, str]) -> None:
    assert phone.start(**bad).status_code == 422
    assert phone.ctx.docs("signin_states") == []


def test_kinds_do_not_mix(phone: Phone) -> None:
    ctx = phone.ctx
    handle = phone.sign_in()
    # The phone's handle in the web app's cookie: no session, and the web sign-out does not reach it.
    cookie = {
        "Cookie": f"{SESSION_COOKIES['sia']}={handle}; csrf_token=t",
        "X-CSRF-Token": "t",
        "Origin": ORIGINS["sia"],
    }
    assert ctx.gateway("sia", browser=ctx.browser("sia", new=True), **cookie).status_code == 401
    assert ctx.browser("sia", new=True).post(ctx.url("/auth/logout"), headers=cookie).status_code == 200
    assert check(ctx, handle).status_code == 204
    # ... nor is it a session of SHOP.
    assert check(ctx, handle, "shop").status_code == 401
    # The web app's handle as Bearer: no session, and the phone's sign-out does not reach it.
    ctx.sign_in("sia")
    web = ctx.handle("sia")
    assert check(ctx, web).status_code == 401
    ctx.browser("sia", new=True).post(ctx.url("/auth/mobile/sign-out"), json={"sessionHandle": web})
    assert ctx.gateway("sia").status_code == 204


def test_a_failed_sign_in_goes_back_to_the_app(phone: Phone) -> None:
    phone.ctx.provider.add(person(roles={"stores": ["client"]}))
    link = phone.back()
    assert link.startswith(APP_LINK + "?")
    assert query(link) == {"error": "access_denied", "state": phone.state}
    assert phone.ctx.docs() == []


def test_the_return_must_come_from_the_browser_that_started(phone: Phone) -> None:
    back = phone.ctx.provider.authorize(phone.start().headers["location"])
    assert_refused(phone.ctx.browser("sia", new=True).get(back))
    assert phone.ctx.docs("mobile_codes") == []


def test_without_the_setting_there_is_no_mobile_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "suite")
    ctx = SuiteCtx(db=AsyncMongoMock(), mobile_app_link=None)
    phone = Phone(ctx)
    assert phone.start().status_code == 404
    assert phone.exchange("c" * 43).status_code == 404
    r = ctx.browser("sia", new=True).post(ctx.url("/auth/mobile/sign-out"), json={"sessionHandle": "h" * 43})
    assert r.status_code == 404
    assert ctx.sign_in("sia", person(roles=STAFF)).headers["location"] == ORIGINS["sia"] + "/"
    ctx.loop.close()


def test_the_setting_must_be_a_plain_https_address() -> None:
    assert _app_link(None) is None
    assert _app_link(" ") is None
    assert _app_link(f" {APP_LINK} ") == APP_LINK
    for bad in (
        "http://sia.test/app/signed-in",
        "https://sia.test",
        "https://sia.test/",
        "https://sia.test/x?y=1",
        "https://sia.test/x#y",
        "https://user@sia.test/x",
        "bb.edu.cimh.sia://signed-in",
    ):
        with pytest.raises(RuntimeError):
            _app_link(bad)
