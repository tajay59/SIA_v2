"""`AUTH_MODE=suite`: signing out (the browser's own logout, and the sign-in service's back-channel logout)."""

from __future__ import annotations

import time
from typing import Any

import pytest

from cimh_common.testing import TokenMint
from identity_svc.session_api import SESSION_COOKIES

from .suite_ctx import ORIGINS, SuiteCtx, person, suite  # noqa: F401
from .suite_provider import BACKCHANNEL_EVENT, ISSUER, claims_of
from .test_suite_signin import set_cookies

# ------------------------------------------------------------------------------------------- /auth/logout


def test_logout_ends_the_session_and_points_at_the_sign_in_services_logout(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    r = suite.browser("shop").post(suite.url("/auth/logout"), headers=suite.write_headers("shop"))
    assert r.status_code == 200, r.text
    assert r.json() == {"redirectTo": f"{ISSUER}/logout?client_id=stores"}
    assert r.headers["cache-control"] == "no-store"
    cleared = set_cookies(r)
    for name in (SESSION_COOKIES["shop"], "csrf_token"):
        assert "Max-Age=0" in cleared[name]
    assert "Path=/api" in cleared[SESSION_COOKIES["shop"]]
    assert suite.docs() == []
    assert suite.gateway("shop").status_code == 204  # a visitor again: the cookie is gone
    assert suite.gateway("shop").headers["x-session-state"] == "none"


def test_logout_of_one_app_ends_the_other_of_the_same_sign_in(suite: SuiteCtx) -> None:  # noqa: F811
    """The sign-in service cannot do it once its own session is over: it says "signed out", without a notice."""
    suite.provider.add(person(roles={"stores": ["client"], "sia": ["sia_admin"]}))
    suite.sign_in("shop")
    suite.sign_in("sia")
    r = suite.browser("sia").post(suite.url("/auth/logout"), headers=suite.write_headers("sia"))
    assert r.json() == {"redirectTo": f"{ISSUER}/logout?client_id=sia"}
    assert suite.docs() == []
    assert suite.gateway("shop").status_code == 401


def test_logout_leaves_the_same_person_in_another_browser(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    (mine,) = suite.docs()
    suite.run(
        suite.db["sessions"].insert_one({**mine, "_id": "SES-other", "handleHash": "other", "sid": "another-sign-in"})
    )
    suite.browser("shop").post(suite.url("/auth/logout"), headers=suite.write_headers("shop"))
    assert [d["sid"] for d in suite.docs()] == ["another-sign-in"]


def test_logout_needs_the_apps_origin_and_the_csrf_token(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    good = suite.write_headers("shop")
    browser = suite.browser("shop")
    refused: list[dict[str, str]] = [
        {},
        {"X-CSRF-Token": good["X-CSRF-Token"]},
        {**good, "Origin": "https://evil.test"},
        {"Origin": good["Origin"]},
        {"Origin": good["Origin"], "X-CSRF-Token": "wrong"},
        {**good, "Origin": ORIGINS["sia"]},  # SIA's origin: no SIA session in this jar, so nothing to end ...
    ]
    for headers in refused[:-1]:
        r = browser.post(suite.url("/auth/logout"), headers=headers)
        assert r.status_code == 403, headers
        assert r.json()["code"] == "CSRF_FAILED"
    assert browser.post(suite.url("/auth/logout"), headers=refused[-1]).status_code == 200
    assert len(suite.docs()) == 1  # ... and SHOP's session is untouched


def test_logout_without_a_session_still_answers(suite: SuiteCtx) -> None:  # noqa: F811
    r = suite.browser("shop", new=True).post(suite.url("/auth/logout"), headers={"Origin": ORIGINS["shop"]})
    assert r.status_code == 200
    assert r.json()["redirectTo"].startswith(f"{ISSUER}/logout?")


def test_logout_without_an_end_session_page_goes_back_to_the_app(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    real = suite.provider.discovery
    suite.provider.discovery = lambda: {k: v for k, v in real().items() if k != "end_session_endpoint"}  # type: ignore[method-assign]
    suite.sessions.provider._doc = None
    r = suite.browser("shop").post(suite.url("/auth/logout"), headers=suite.write_headers("shop"))
    assert r.json() == {"redirectTo": ORIGINS["shop"] + "/"}


# ---------------------------------------------------------------------------------- back-channel logout


def backchannel(suite: SuiteCtx, token: str | None, **data: Any) -> Any:  # noqa: F811
    body = dict(data)
    if token is not None:
        body["logout_token"] = token
    return suite.browser("shop", new=True).post(suite.url("/auth/backchannel-logout"), data=body)


def two_apps(suite: SuiteCtx) -> str:  # noqa: F811
    """Signed in to SHOP and SIA from one session at the sign-in service; its `sid`."""
    suite.provider.add(person(roles={"stores": ["client"], "sia": ["storekeeper"]}))
    suite.sign_in("shop")
    suite.sign_in("sia")
    return str(claims_of(suite.token("shop"))["sid"])


def test_backchannel_logout_by_sid_ends_that_sign_in_everywhere(suite: SuiteCtx) -> None:  # noqa: F811
    sid = two_apps(suite)
    other = suite.browser("shop", new=True)
    suite.sign_in("shop", person("33333333-3333-4333-8333-333333333333", email="b@example.org"), browser=other)
    assert len(suite.docs()) == 3
    r = backchannel(suite, suite.provider.logout_token("sia", sid=sid))  # sent to one client, ends both apps
    assert r.status_code == 200
    assert r.content == b""
    assert r.headers["cache-control"] == "no-store"
    assert suite.gateway("shop").status_code == 401
    assert suite.gateway("sia").status_code == 401
    assert suite.gateway("shop", browser=other).status_code == 204  # someone else's session is not touched
    assert len(suite.docs()) == 1


def test_backchannel_logout_by_sub_alone_ends_all_of_that_persons_sessions(suite: SuiteCtx) -> None:  # noqa: F811
    two_apps(suite)
    ada = suite.provider.person
    assert ada is not None
    assert backchannel(suite, suite.provider.logout_token("stores", sub=ada.sub)).status_code == 200
    assert suite.docs() == []


def test_backchannel_logout_with_sid_and_sub_goes_by_the_sid(suite: SuiteCtx) -> None:  # noqa: F811
    sid = two_apps(suite)
    ada = suite.provider.person
    assert ada is not None
    assert backchannel(suite, suite.provider.logout_token("stores", sid="another-sid", sub=ada.sub)).status_code == 200
    assert len(suite.docs()) == 2  # that sign-in is not held here; this person's other sign-in stays
    assert backchannel(suite, suite.provider.logout_token("stores", sid=sid, sub=ada.sub)).status_code == 200
    assert suite.docs() == []


def test_backchannel_logout_for_an_unknown_session_is_accepted(suite: SuiteCtx) -> None:  # noqa: F811
    """The sender retries anything but success; a session already gone is success."""
    two_apps(suite)
    token = suite.provider.logout_token("stores", sid="sid-nobody")
    assert backchannel(suite, token).status_code == 200
    assert backchannel(suite, token).status_code == 200
    assert len(suite.docs()) == 2


def invalid_logout_tokens(suite: SuiteCtx, sid: str) -> dict[str, str]:  # noqa: F811
    p = suite.provider
    now = int(time.time())
    stranger = TokenMint(issuer=ISSUER)  # another key under the same kid
    body = claims_of(p.logout_token("stores", sid=sid))
    ada = p.person
    assert ada is not None
    return {
        "an access token": suite.token("shop"),
        "typ at+jwt": p.logout_token("stores", sid=sid, typ="at+jwt"),
        "typ JWT (an ID token's)": p.logout_token("stores", sid=sid, typ="JWT"),
        "with a nonce": p.logout_token("stores", sid=sid, nonce="n"),
        "no events": p.logout_token("stores", sid=sid, events=None),
        "another event": p.logout_token("stores", sid=sid, events={"http://example.org/other": {}}),
        "event not an object": p.logout_token("stores", sid=sid, events={BACKCHANNEL_EVENT: 1}),
        "for another client": p.logout_token("mars", sid=sid),
        "from another issuer": p.logout_token("stores", sid=sid, iss="https://other.test"),
        "expired": p.logout_token("stores", sid=sid, iat=now - 600, exp=now - 300),
        "no exp": p.logout_token("stores", sid=sid, exp=None),
        "no iat": p.logout_token("stores", sid=sid, iat=None),
        "neither sid nor sub": p.logout_token("stores"),
        "sid not a string": p.mint.sign({**body, "sid": 7, "sub": ada.sub}, typ="logout+jwt"),
        "signed by someone else": stranger.sign(body, typ="logout+jwt"),
        "unknown kid": p.mint.sign(body, typ="logout+jwt", kid="k-unknown"),
        "not a token": "abc.def.ghi",
        "empty": "",
    }


def test_backchannel_logout_refuses_tokens_that_are_not_valid_logout_tokens(suite: SuiteCtx) -> None:  # noqa: F811
    sid = two_apps(suite)
    for label, token in invalid_logout_tokens(suite, sid).items():
        r = backchannel(suite, token)
        assert r.status_code == 400, label
        assert r.json()["error"] == "invalid_request", label
        assert r.headers["cache-control"] == "no-store"
    assert len(suite.docs()) == 2
    # The body itself.
    assert backchannel(suite, None).status_code == 400
    assert backchannel(suite, None, other="x").status_code == 400
    browser = suite.browser("shop", new=True)
    good = suite.provider.logout_token("stores", sid=sid)
    twice = browser.post(
        suite.url("/auth/backchannel-logout"),
        content=f"logout_token={good}&logout_token={good}",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert twice.status_code == 400
    big = browser.post(suite.url("/auth/backchannel-logout"), content=b"logout_token=" + b"a" * 20000)
    assert big.status_code == 400
    assert len(suite.docs()) == 2


def test_backchannel_logout_needs_no_cookie_origin_or_csrf(suite: SuiteCtx) -> None:  # noqa: F811
    """It comes from a server: the signed token is its only credential."""
    sid = two_apps(suite)
    r = suite.browser("shop", new=True).post(
        suite.url("/auth/backchannel-logout"),
        data={"logout_token": suite.provider.logout_token("stores", sid=sid)},
        headers={"Origin": "https://anywhere.test"},
    )
    assert r.status_code == 200
    assert suite.docs() == []


def test_backchannel_logout_when_the_keys_cannot_be_fetched_asks_for_a_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "suite")
    ctx = SuiteCtx()  # a process that has not fetched the signing keys yet
    try:
        ctx.provider.down = True
        r = backchannel(ctx, ctx.provider.logout_token("stores", sid="s"))
        assert r.status_code == 503
        assert r.headers["retry-after"] == "5"
    finally:
        ctx.loop.close()
