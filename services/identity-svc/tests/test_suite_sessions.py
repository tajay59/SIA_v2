"""`AUTH_MODE=suite`: the gateway's session check (`GET /internal/session`, its `/_session`): who gets a token,
the Origin and CSRF rules for writes, and the refresh under a per-session lease across two processes."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from identity_svc import sessions as sessions_module
from identity_svc.main import BASE
from identity_svc.security import Envelope
from identity_svc.session_api import APP_HEADER, METHOD_HEADER, SESSION_COOKIES, STATE_HEADER, TOKEN_HEADER

from .suite_ctx import ORIGINS, SuiteCtx, person, suite  # noqa: F401
from .suite_provider import claims_of

# ------------------------------------------------------------------------------------------- who gets what


def test_a_visitor_gets_no_token_and_no_error(suite: SuiteCtx) -> None:  # noqa: F811
    for method in ("GET", "POST"):
        r = suite.gateway("shop", method)
        assert r.status_code == 204
        assert r.headers[STATE_HEADER] == "none"
        assert TOKEN_HEADER not in r.headers
        assert r.headers["cache-control"] == "no-store"


def test_a_session_gets_its_access_token(suite: SuiteCtx) -> None:  # noqa: F811
    ada = suite.provider.add(person())
    suite.sign_in("shop")
    r = suite.gateway("shop")
    assert r.status_code == 204
    assert r.content == b""
    assert r.headers[STATE_HEADER] == "active"
    assert r.headers["cache-control"] == "no-store"
    scheme, token = r.headers[TOKEN_HEADER].split(" ")
    assert scheme == "Bearer"
    assert claims_of(token)["sub"] == ada.sub
    assert suite.provider.refresh_count() == 0


def test_a_session_sealed_with_another_data_key_asks_to_sign_in_again(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    service = suite.app.state.sessions
    ours, service.env = service.env, Envelope(None)
    r = suite.gateway("shop")
    assert (r.status_code, r.json()["code"]) == (401, "SESSION_ENDED")
    service.env = ours  # it was this process that had the wrong key: the session is still there
    assert suite.gateway("shop").status_code == 204


def test_the_gateway_must_say_which_app(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    browser = suite.browser("shop")
    assert browser.get(suite.url("/internal/session")).status_code == 400
    assert browser.get(suite.url("/internal/session"), headers={APP_HEADER: "mars"}).status_code == 400


def test_an_unknown_handle_is_401(suite: SuiteCtx) -> None:  # noqa: F811
    r = suite.browser("shop", new=True).get(
        suite.url("/internal/session"),
        headers={APP_HEADER: "shop", METHOD_HEADER: "GET", "Cookie": f"{SESSION_COOKIES['shop']}=nothing-real"},
    )
    assert r.status_code == 401
    assert r.json()["code"] == "SESSION_ENDED"
    assert r.headers[STATE_HEADER] == "ended"
    assert TOKEN_HEADER not in r.headers


def test_a_stray_cookie_of_the_same_name_does_not_hide_the_session(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    name = SESSION_COOKIES["shop"]
    r = suite.browser("shop", new=True).get(
        suite.url("/internal/session"),
        headers={APP_HEADER: "shop", METHOD_HEADER: "GET", "Cookie": f"{name}=stray; {name}={suite.handle('shop')}"},
    )
    assert r.status_code == 204
    assert r.headers[STATE_HEADER] == "active"


def test_a_session_past_its_end_is_401_and_removed(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    past = datetime.now(UTC) - timedelta(seconds=1)
    suite.run(suite.db["sessions"].update_many({}, {"$set": {"expiresAt": past}}))
    assert suite.gateway("shop").status_code == 401
    assert suite.docs() == []
    assert suite.provider.refresh_count() == 0


def test_a_web_session_handle_is_not_a_bearer_token(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    r = suite.browser("shop", new=True).get(
        suite.url("/internal/session"),
        headers={APP_HEADER: "shop", METHOD_HEADER: "POST", "Authorization": f"Bearer {suite.handle('shop')}"},
    )
    assert r.status_code == 401


def test_a_native_apps_handle_comes_as_bearer_without_origin_or_csrf(suite: SuiteCtx) -> None:  # noqa: F811
    """The seam for the mobile sign-in: a session of kind `mobile` answers to its handle sent as a bearer."""
    suite.sign_in("sia", person(roles={"sia": ["storekeeper"]}))
    suite.run(suite.db["sessions"].update_many({}, {"$set": {"kind": "mobile"}}))
    handle = suite.handle("sia")
    headers = {APP_HEADER: "sia", METHOD_HEADER: "POST", "Authorization": f"Bearer {handle}"}
    r = suite.browser("sia", new=True).get(suite.url("/internal/session"), headers=headers)
    assert r.status_code == 204
    assert claims_of(r.headers[TOKEN_HEADER].removeprefix("Bearer "))["aud"] == "sia"
    # ... and not to the same handle in a cookie.
    assert suite.gateway("sia").status_code == 401


# ------------------------------------------------------------------------------------------- writes


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_a_write_needs_the_apps_origin_and_the_csrf_token(suite: SuiteCtx, method: str) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    good = suite.write_headers("shop")
    assert suite.gateway("shop", method, **good).status_code == 204
    refused: list[dict[str, Any]] = [
        {},
        {"Origin": good["Origin"]},
        {"X-CSRF-Token": good["X-CSRF-Token"]},
        {**good, "Origin": "https://evil.test"},
        {**good, "Origin": ORIGINS["sia"]},
        {**good, "Origin": "null"},
        {**good, "Origin": good["Origin"] + "."},
        {**good, "X-CSRF-Token": "x" * 32},
        {**good, "X-CSRF-Token": "caf\u00e9".encode()},
    ]
    for headers in refused:
        r = suite.gateway("shop", method, **headers)
        assert r.status_code == 403, headers
        assert r.json()["code"] == "CSRF_FAILED"
        assert TOKEN_HEADER not in r.headers
    assert len(suite.docs()) == 1  # a refused write does not end the session


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
def test_a_read_needs_neither(suite: SuiteCtx, method: str) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    assert suite.gateway("shop", method).status_code == 204
    assert suite.gateway("shop", method.lower()).status_code == 204


def test_without_the_method_header_the_request_is_treated_as_a_write(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    assert suite.gateway("shop", None).status_code == 403
    assert suite.gateway("shop", None, **suite.write_headers("shop")).status_code == 204
    assert suite.gateway("shop", "post").status_code == 403
    assert suite.gateway("shop", "BREW").status_code == 204  # only the writing methods are checked


# ------------------------------------------------------------------------------------------- refresh


def test_no_refresh_while_the_token_has_more_than_a_minute(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    token = suite.token("shop")
    suite.expire_access(61)
    assert suite.token("shop") == token
    assert suite.provider.refresh_count() == 0
    suite.expire_access(59)
    assert suite.token("shop") != token
    assert suite.provider.refresh_count() == 1
    (doc,) = suite.docs()
    assert doc["version"] == 2
    assert "lease" not in doc
    assert doc["expiresAt"] - doc["createdAt"] == timedelta(days=7, minutes=-5)  # a refresh does not extend the session


def test_a_refused_refresh_ends_the_session_in_both_apps(suite: SuiteCtx) -> None:  # noqa: F811
    both = suite.provider.add(person(roles={"stores": ["client"], "sia": ["storekeeper"]}))
    suite.sign_in("shop")
    suite.sign_in("sia")
    assert len(suite.docs()) == 2
    both.active = False  # disabled at the sign-in service
    suite.expire_access(0, app="shop")
    r = suite.gateway("shop")
    assert r.status_code == 401
    assert r.json()["code"] == "SESSION_ENDED"
    assert suite.docs() == []
    assert suite.gateway("sia").status_code == 401


def test_a_refresh_token_seen_twice_ends_the_session(suite: SuiteCtx) -> None:  # noqa: F811
    """The stand-in has no grace window: had two refreshes gone out, the second would end the family."""
    suite.sign_in("shop", person())
    (doc,) = suite.docs()
    suite.expire_access(0)
    suite.token("shop")
    # Put the session back as it was before the refresh: its refresh token is now a rotated one.
    suite.run(suite.db["sessions"].update_one({"id": doc["id"]}, {"$set": {"tokens": doc["tokens"]}}))
    suite.expire_access(0)
    assert suite.gateway("shop").status_code == 401
    assert suite.docs() == []


def test_provider_down_with_a_token_still_good_gives_that_token(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    token = suite.token("shop")
    suite.expire_access(30)
    suite.provider.down = True
    assert suite.token("shop") == token
    (doc,) = suite.docs()
    assert "lease" not in doc  # released for the next call
    suite.provider.down = False
    assert suite.token("shop") != token


def test_provider_down_with_the_token_expired_is_503_and_keeps_the_session(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    suite.expire_access(-5)
    suite.provider.down = True
    r = suite.gateway("shop")
    assert r.status_code == 503
    assert r.json()["code"] == "DEPENDENCY_UNAVAILABLE"
    assert r.headers["retry-after"] == "5"
    assert len(suite.docs()) == 1
    suite.provider.down = False
    assert suite.gateway("shop").status_code == 204


@pytest.mark.parametrize("error", [(401, "invalid_client"), (400, "invalid_request"), (400, "unauthorized_client")])
def test_only_invalid_grant_ends_a_session(suite: SuiteCtx, error: tuple[int, str]) -> None:  # noqa: F811
    """A wrong client secret is this deployment's fault: nobody is signed out for it."""
    suite.sign_in("shop", person())
    suite.expire_access(-5)
    suite.provider.token_error = error
    assert suite.gateway("shop").status_code == 503
    assert len(suite.docs()) == 1
    suite.provider.token_error = None
    assert suite.gateway("shop").status_code == 204


def test_an_answer_that_is_no_token_is_treated_as_an_outage(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    suite.expire_access(-5)
    real = suite.provider.access_token
    suite.provider.access_token = lambda *a, **kw: "not-a-jwt"  # type: ignore[method-assign]
    assert suite.gateway("shop").status_code == 503
    assert len(suite.docs()) == 1
    suite.provider.access_token = real  # type: ignore[method-assign]


def test_token_urls_are_tried_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Server-to-server calls can name the sign-in service's first and second address."""
    monkeypatch.setenv("AUTH_MODE", "suite")
    ctx = SuiteCtx(oidc_token_urls=("https://first.test/token", "https://signin.test/token"), oidc_timeout=1.0)
    real = ctx.provider._handle
    asked: list[str] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        asked.append(f"{request.url.host}{request.url.path}")
        if request.url.host == "first.test":
            raise httpx.ConnectError("down", request=request)
        return await real(request)

    ctx.sessions.provider._transport = httpx.MockTransport(handle)
    try:
        assert ctx.sign_in("shop", person()).status_code == 302
        at = asked.index("first.test/token")
        assert asked[at + 1] == "signin.test/token"
        ctx.expire_access(0)
        ctx.token("shop")
        assert ctx.provider.refresh_count() == 1
        assert asked[-2:] == ["first.test/token", "signin.test/token"]
    finally:
        ctx.loop.close()


# ------------------------------------------------------------------------------- the lease, two processes


class TwoProcesses:
    """Two identity-svc apps (two hosts) on one database, one sign-in service, one signed-in browser."""

    def __init__(self) -> None:
        self.a = SuiteCtx()
        self.b = SuiteCtx(
            db=self.a.db, provider=self.a.provider, secrets=self.a.secrets, data_key_b64=self.a.settings.data_key_b64
        )
        self.provider = self.a.provider

    def close(self) -> None:
        self.a.loop.close()
        self.b.loop.close()

    def client(self, ctx: SuiteCtx) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=ctx.app), base_url=ORIGINS["shop"])

    async def call(self, ctx: SuiteCtx, handle: str) -> httpx.Response:
        async with self.client(ctx) as client:
            return await client.get(
                BASE + "/internal/session",
                headers={APP_HEADER: "shop", METHOD_HEADER: "GET", "Cookie": f"{SESSION_COOKIES['shop']}={handle}"},
            )


@pytest.fixture
def two(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("AUTH_MODE", "suite")
    t = TwoProcesses()
    yield t
    t.close()


def token_of(resp: httpx.Response) -> str:
    assert resp.status_code == 204, resp.text
    return str(resp.headers[TOKEN_HEADER]).removeprefix("Bearer ")


@pytest.mark.req("TR-AUTH-1")
def test_two_processes_one_refresh(two: TwoProcesses) -> None:
    """Both hosts get a call for the same session as its token runs out. Exactly one of them refreshes at the
    sign-in service; the other waits and hands out the same new token."""
    two.a.sign_in("shop", person())
    handle = two.a.handle("shop")
    old = two.a.token("shop")
    two.a.expire_access(5)  # less than the wait floor: the second caller must wait, not reuse the old token

    async def run() -> tuple[str, str]:
        two.provider.refresh_gate = asyncio.Event()
        two.provider.refresh_started = asyncio.Event()
        first = asyncio.create_task(two.call(two.a, handle))
        await asyncio.wait_for(two.provider.refresh_started.wait(), 5)  # process A holds the lease, mid-refresh
        second = asyncio.create_task(two.call(two.b, handle))
        await asyncio.sleep(0.5)
        assert not first.done()
        assert not second.done()  # process B is waiting for A, not refreshing
        assert two.provider.refresh_count() == 1
        two.provider.refresh_gate.set()
        return token_of(await first), token_of(await second)

    got_a, got_b = asyncio.run(run())
    assert got_a == got_b
    assert got_a != old
    assert two.provider.refresh_count() == 1
    (doc,) = two.a.docs()
    assert doc["version"] == 2
    assert "lease" not in doc
    # The session lives on, on either host.
    assert two.b.gateway("shop", browser=two.a.browser("shop")).status_code == 204
    assert two.provider.refresh_count() == 1


def test_many_calls_at_once_on_both_processes_one_refresh(two: TwoProcesses) -> None:
    two.a.sign_in("shop", person())
    handle = two.a.handle("shop")
    two.a.expire_access(3)

    async def run() -> list[str]:
        two.provider.refresh_gate = asyncio.Event()
        two.provider.refresh_started = asyncio.Event()
        calls = [asyncio.create_task(two.call(ctx, handle)) for ctx in (two.a, two.b) * 5]
        await asyncio.wait_for(two.provider.refresh_started.wait(), 5)
        await asyncio.sleep(0.3)
        two.provider.refresh_gate.set()
        return [token_of(r) for r in await asyncio.gather(*calls)]

    tokens = asyncio.run(run())
    assert len(set(tokens)) == 1
    assert two.provider.refresh_count() == 1


def test_a_caller_does_not_wait_while_the_old_token_is_still_good(two: TwoProcesses) -> None:
    two.a.sign_in("shop", person())
    handle = two.a.handle("shop")
    old = two.a.token("shop")
    two.a.expire_access(40)  # under a minute (refresh), over ten seconds (no need to wait)

    async def run() -> tuple[str, str]:
        two.provider.refresh_gate = asyncio.Event()
        two.provider.refresh_started = asyncio.Event()
        first = asyncio.create_task(two.call(two.a, handle))
        await asyncio.wait_for(two.provider.refresh_started.wait(), 5)
        second = token_of(await asyncio.wait_for(two.call(two.b, handle), 5))  # answered while A is still out
        two.provider.refresh_gate.set()
        return token_of(await first), second

    new, during = asyncio.run(run())
    assert during == old
    assert new != old
    assert two.provider.refresh_count() == 1


def test_a_lease_left_by_a_dead_process_is_taken_over(two: TwoProcesses) -> None:
    two.a.sign_in("shop", person())
    past = datetime.now(UTC) - timedelta(seconds=1)
    two.a.expire_access(0)
    two.a.run(two.a.db["sessions"].update_many({}, {"$set": {"lease": {"owner": "gone", "until": past}}}))
    assert two.b.gateway("shop", browser=two.a.browser("shop")).status_code == 204
    assert two.provider.refresh_count() == 1
    (doc,) = two.a.docs()
    assert "lease" not in doc


def test_waiting_for_a_refresh_that_never_finishes_is_503_not_401(
    two: TwoProcesses, monkeypatch: pytest.MonkeyPatch
) -> None:
    two.a.sign_in("shop", person())
    two.a.expire_access(0)
    held = datetime.now(UTC) + timedelta(seconds=60)
    two.a.run(two.a.db["sessions"].update_many({}, {"$set": {"lease": {"owner": "other", "until": held}}}))
    monkeypatch.setattr(sessions_module, "WAIT_MARGIN_SECONDS", 0.3 - two.b.settings.session_lease_seconds)
    r = two.b.gateway("shop", browser=two.a.browser("shop"))
    assert r.status_code == 503
    assert two.provider.refresh_count() == 0
    assert len(two.a.docs()) == 1


def test_signing_out_during_a_refresh_does_not_hand_out_the_new_token(two: TwoProcesses) -> None:
    two.a.sign_in("shop", person())
    handle = two.a.handle("shop")
    two.a.expire_access(0)

    async def run() -> httpx.Response:
        two.provider.refresh_gate = asyncio.Event()
        two.provider.refresh_started = asyncio.Event()
        first = asyncio.create_task(two.call(two.a, handle))
        await asyncio.wait_for(two.provider.refresh_started.wait(), 5)
        await two.b.sessions.end(handle, "shop")
        two.provider.refresh_gate.set()
        return await first

    assert asyncio.run(run()).status_code == 401
    assert two.a.docs() == []


def test_a_caller_that_goes_away_mid_refresh_does_not_lose_the_rotation(two: TwoProcesses) -> None:
    """The request behind a refresh is dropped after the sign-in service has rotated the token. The new tokens
    are saved all the same; otherwise the next refresh would present the old one and end the session."""
    two.a.sign_in("shop", person())
    handle = two.a.handle("shop")
    two.a.expire_access(0)

    async def run() -> str:
        two.provider.refresh_gate = asyncio.Event()
        two.provider.refresh_started = asyncio.Event()
        first = asyncio.create_task(two.a.sessions.access_token(handle, "shop"))
        await asyncio.wait_for(two.provider.refresh_started.wait(), 5)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        two.provider.refresh_gate.set()
        return str(await asyncio.wait_for(two.b.sessions.access_token(handle, "shop"), 5))

    token = asyncio.run(run())
    assert two.provider.refresh_count() == 1
    (doc,) = two.a.docs()
    assert doc["version"] == 2
    assert "lease" not in doc
    assert two.a.sessions._open(doc)["access"] == token


def test_the_holder_saves_only_while_it_holds_the_lease(two: TwoProcesses) -> None:
    """If the lease was lost (it cannot be, while the provider call is bounded below the lease time), the
    holder's save matches nothing: it never overwrites what the next holder wrote."""
    two.a.sign_in("shop", person())
    handle = two.a.handle("shop")
    two.a.expire_access(0)

    async def run() -> httpx.Response:
        two.provider.refresh_gate = asyncio.Event()
        two.provider.refresh_started = asyncio.Event()
        first = asyncio.create_task(two.call(two.a, handle))
        await asyncio.wait_for(two.provider.refresh_started.wait(), 5)
        await two.a.db["sessions"].update_many({}, {"$set": {"lease.owner": "taken-over", "tokens": "theirs"}})
        two.provider.refresh_gate.set()
        return await first

    assert asyncio.run(run()).status_code == 204
    (doc,) = two.a.docs()
    assert doc["tokens"] == "theirs"
    assert doc["version"] == 1


def test_start_up_refuses_a_lease_shorter_than_the_provider_calls() -> None:
    from .suite_ctx import suite_settings
    from .suite_provider import make_secret

    secrets = {"shop": make_secret("shop"), "sia": make_secret("sia")}
    with pytest.raises(RuntimeError, match="session_lease_seconds"):
        suite_settings(secrets, session_lease_seconds=5, oidc_timeout=4.0).require_suite()
    with pytest.raises(RuntimeError, match="session_lease_seconds"):
        suite_settings(secrets, oidc_token_urls=tuple(f"https://{n}.test/token" for n in "abcde")).require_suite()
