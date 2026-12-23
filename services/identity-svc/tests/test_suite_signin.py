"""`AUTH_MODE=suite`: signing in through the suite's sign-in service (authorization code + PKCE), the cookies,
what is kept at rest, and the journey from sign-in to a back-channel logout."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from identity_svc.session_api import BINDER_COOKIES, SESSION_COOKIES, STATE_HEADER, TOKEN_HEADER

from .suite_ctx import ORIGINS, SuiteCtx, person, suite  # noqa: F401
from .suite_provider import ISSUER, Person, claims_of


def query(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def set_cookies(resp: Any) -> dict[str, str]:
    """Set-Cookie headers by cookie name."""
    return {h.split("=", 1)[0]: h for h in resp.headers.get_list("set-cookie")}


# ------------------------------------------------------------------------------------------------- journey


@pytest.mark.req("TR-AUTH-1")
def test_journey_sign_in_call_refresh_backchannel_logout(suite: SuiteCtx) -> None:  # noqa: F811
    ada = suite.provider.add(person(name="Ada Mary Example", email="Ada@Example.org"))
    back = suite.sign_in("shop")
    assert back.status_code == 302
    assert back.headers["location"] == ORIGINS["shop"] + "/"

    # An API call: the gateway asks for the token, then sends the call on with it.
    token = suite.token("shop")
    assert claims_of(token)["aud"] == "stores"
    assert claims_of(token)["sub"] == ada.sub
    me = suite.browser("shop", new=True).get(suite.url("/me"), headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200, me.text
    assert me.json()["id"] == ada.sub
    assert me.json()["email"] == "ada@example.org"
    assert (me.json()["firstname"], me.json()["lastname"]) == ("Ada Mary", "Example")

    # The token is about to expire: the next call gets a new one, from one refresh.
    suite.expire_access(30)
    fresh = suite.token("shop")
    assert fresh != token
    assert suite.provider.refresh_count() == 1
    assert suite.token("shop") == fresh
    assert suite.provider.refresh_count() == 1

    # The sign-in service ends the session.
    sid = claims_of(fresh)["sid"]
    out = suite.browser("shop", new=True).post(
        suite.url("/auth/backchannel-logout"), data={"logout_token": suite.provider.logout_token("stores", sid=sid)}
    )
    assert out.status_code == 200
    assert out.headers["cache-control"] == "no-store"
    ended = suite.gateway("shop")
    assert ended.status_code == 401
    assert ended.json()["code"] == "SESSION_ENDED"
    assert ended.headers[STATE_HEADER] == "ended"
    assert TOKEN_HEADER not in ended.headers
    assert suite.docs() == []


# ----------------------------------------------------------------------------------------- the redirect out


def test_login_redirects_with_pkce_state_nonce_and_the_apps_client(suite: SuiteCtx) -> None:  # noqa: F811
    seen: dict[str, dict[str, str]] = {}
    for app, client_id in (("shop", "stores"), ("sia", "sia")):
        r = suite.start(app)
        assert r.status_code == 302
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["location"].startswith(f"{ISSUER}/authorize?")
        q = seen[app] = query(r.headers["location"])
        assert q["client_id"] == client_id
        assert q["response_type"] == "code"
        assert q["redirect_uri"] == ORIGINS[app] + suite.url("/auth/callback")
        assert q["code_challenge_method"] == "S256"
        assert len(q["code_challenge"]) == 43
        assert q["scope"].split() == ["openid", "profile", "email"]
        assert len(q["state"]) >= 43
        assert len(q["nonce"]) >= 43
        binder = set_cookies(r)[BINDER_COOKIES[app]]
        assert "HttpOnly" in binder
        assert "Secure" in binder
        assert "SameSite=lax" in binder
        assert f"Path={suite.url('/auth/callback')}" in binder
        assert "Domain" not in binder
    assert seen["shop"]["state"] != seen["sia"]["state"]
    assert seen["shop"]["nonce"] != seen["sia"]["nonce"]


def test_login_needs_a_known_app(suite: SuiteCtx) -> None:  # noqa: F811
    assert suite.browser().get(suite.url("/auth/login")).status_code == 422
    assert suite.browser().get(suite.url("/auth/login"), params={"app": "mars"}).status_code == 422


def test_state_nonce_and_verifier_are_not_stored_in_clear(suite: SuiteCtx) -> None:  # noqa: F811
    r = suite.start("shop")
    q = query(r.headers["location"])
    (doc,) = suite.docs("signin_states")
    text = repr(doc)
    assert doc["_id"] == hashlib.sha256(q["state"].encode()).hexdigest()
    assert q["state"] not in text
    assert q["nonce"] not in text
    assert str(suite.browser().cookies.get(BINDER_COOKIES["shop"])) not in text
    verifier = suite.sessions.env.open(doc["verifier"], doc["_id"])
    assert verifier not in text
    assert len(verifier) >= 43


@pytest.mark.parametrize(
    "asked",
    ["https://evil.test/", "//evil.test/", "/\\evil.test", "evil", "/a\\b", "/x\ny", "/" + "a" * 600],
)
def test_return_to_is_only_ever_a_path_of_the_app(suite: SuiteCtx, asked: str) -> None:  # noqa: F811
    suite.provider.add(person())
    browser = suite.browser()
    started = browser.get(suite.url("/auth/login"), params={"app": "shop", "returnTo": asked})
    if started.status_code == 422:  # longer than the parameter allows
        return
    back = browser.get(suite.provider.authorize(started.headers["location"]))
    assert back.headers["location"] == ORIGINS["shop"] + "/"


def test_return_to_a_path_is_kept(suite: SuiteCtx) -> None:  # noqa: F811
    suite.provider.add(person())
    browser = suite.browser()
    started = browser.get(suite.url("/auth/login"), params={"app": "shop", "returnTo": "/requests/R1?task=sign"})
    back = browser.get(suite.provider.authorize(started.headers["location"]))
    assert back.headers["location"] == ORIGINS["shop"] + "/requests/R1?task=sign"


# ------------------------------------------------------------------------------------------- the cookies


def test_session_and_csrf_cookie_flags(suite: SuiteCtx) -> None:  # noqa: F811
    back = suite.sign_in("shop", person())
    cookies = set_cookies(back)
    session = cookies[SESSION_COOKIES["shop"]]
    assert "HttpOnly" in session
    assert "Secure" in session
    assert "SameSite=lax" in session
    assert "Path=/api;" in session + ";"
    assert "Domain" not in session
    assert f"Max-Age={7 * 24 * 3600 - 300}" in session
    csrf = cookies["csrf_token"]
    assert "HttpOnly" not in csrf
    assert "Secure" in csrf
    assert "SameSite=lax" in csrf
    assert "Path=/;" in csrf + ";"
    # The sign-in binder has done its work.
    assert 'stores_signin=""' in cookies[BINDER_COOKIES["shop"]]
    assert "Max-Age=0" in cookies[BINDER_COOKIES["shop"]]
    assert back.headers["cache-control"] == "no-store"
    # No token of the sign-in service ever goes to the browser.
    assert "access_token" not in cookies
    assert "refresh_token" not in cookies
    assert all("eyJ" not in c for c in cookies.values())


def test_cookie_is_not_secure_only_where_the_deployment_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "suite")
    ctx = SuiteCtx(cookie_secure=False, cookie_domain="example.org")
    try:
        cookies = set_cookies(ctx.sign_in("shop", person()))
        session = cookies[SESSION_COOKIES["shop"]]
        assert "Secure" not in session
        assert "HttpOnly" in session
        assert "Domain" not in session  # host-only even when the own-mode cookies have a domain
    finally:
        ctx.loop.close()


# --------------------------------------------------------------------------------------------- at rest


def test_tokens_are_sealed_and_the_handle_is_stored_only_as_a_hash(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    handle, token = suite.handle("shop"), suite.token("shop")
    (doc,) = suite.docs()
    text = repr(doc)
    assert doc["handleHash"] == hashlib.sha256(handle.encode()).hexdigest()
    assert handle not in text
    assert token not in text
    assert "eyJ" not in text
    opened = suite.sessions._open(doc)
    assert opened["access"] == token
    assert opened["refresh"] in suite.provider.refresh_tokens
    assert opened["refresh"] not in text
    # Sealed for this session only: another session's id does not open it.
    with pytest.raises(Exception):  # noqa: B017, PT011  (cryptography's InvalidTag)
        suite.sessions.env.open(doc["tokens"], "SES-other")
    assert doc["expiresAt"] - doc["createdAt"] == timedelta(days=7, minutes=-5)
    assert doc["app"] == "shop"
    assert doc["kind"] == "web"
    assert doc["version"] == 1


# ------------------------------------------------------------------------------- the way back, refused


def sign_in_error(resp: Any, app: str = "shop") -> str:
    assert resp.status_code == 302, resp.text
    assert resp.headers["location"].startswith(ORIGINS[app] + "/login?error=")
    return query(resp.headers["location"])["error"]


def refused_outright(resp: Any) -> None:
    assert resp.status_code == 400
    assert resp.json()["code"] == "SIGNIN_FAILED"
    assert "set-cookie" not in resp.headers


def test_unknown_state_is_refused(suite: SuiteCtx) -> None:  # noqa: F811
    suite.provider.add(person())
    back = suite.provider.authorize(suite.start().headers["location"])
    q = query(back)
    refused_outright(suite.browser().get(suite.url("/auth/callback"), params={**q, "state": "x" * 43}))
    refused_outright(suite.browser().get(suite.url("/auth/callback"), params={"code": q["code"]}))
    assert suite.docs() == []


def test_a_state_works_once(suite: SuiteCtx) -> None:  # noqa: F811
    suite.provider.add(person())
    back = suite.provider.authorize(suite.start().headers["location"])
    assert suite.browser().get(back).status_code == 302
    refused_outright(suite.browser().get(back))
    assert len(suite.docs()) == 1


def test_state_from_another_browser_is_refused(suite: SuiteCtx) -> None:  # noqa: F811
    """Login CSRF: an attacker's own code and state, opened in the victim's browser."""
    suite.provider.add(person())
    attacker = suite.browser("shop", new=True)
    back = suite.provider.authorize(suite.start(browser=attacker).headers["location"])
    victim = suite.browser("shop", new=True)
    refused_outright(victim.get(back))
    # ... also when the victim had started a sign-in of their own.
    suite.start(browser=victim)
    back = suite.provider.authorize(suite.start(browser=attacker).headers["location"])
    refused_outright(victim.get(back))
    assert suite.docs() == []


def test_expired_state_is_refused(suite: SuiteCtx) -> None:  # noqa: F811
    suite.provider.add(person())
    back = suite.provider.authorize(suite.start().headers["location"])
    past = datetime.now(UTC) - timedelta(seconds=1)
    suite.run(suite.db["signin_states"].update_many({}, {"$set": {"expiresAt": past}}))
    refused_outright(suite.browser().get(back))


def test_repeated_parameters_are_refused(suite: SuiteCtx) -> None:  # noqa: F811
    suite.provider.add(person())
    back = suite.provider.authorize(suite.start().headers["location"])
    refused_outright(suite.browser().get(back + "&state=" + query(back)["state"]))


def test_answer_naming_another_issuer_is_refused(suite: SuiteCtx) -> None:  # noqa: F811
    suite.provider.add(person())
    back = suite.provider.authorize(suite.start().headers["location"])
    resp = suite.browser().get(back.replace("iss=https%3A%2F%2Fsignin.test", "iss=https%3A%2F%2Fother.test"))
    assert sign_in_error(resp) == "signin_failed"
    assert suite.docs() == []


def test_answer_without_iss_is_accepted(suite: SuiteCtx) -> None:  # noqa: F811
    suite.provider.omit_iss = True
    assert suite.sign_in("shop", person()).headers["location"] == ORIGINS["shop"] + "/"


def test_nonce_mismatch_is_refused(suite: SuiteCtx) -> None:  # noqa: F811
    suite.provider.tamper = {"nonce": "n" * 43}
    assert sign_in_error(suite.sign_in("shop", person())) == "signin_failed"
    suite.provider.tamper = {"nonce": None}
    assert sign_in_error(suite.sign_in("shop")) == "signin_failed"
    assert suite.docs() == []


def test_pkce_mismatch_is_refused(suite: SuiteCtx) -> None:  # noqa: F811
    """The verifier sent with the code is not the one the challenge was made from: the provider refuses the
    code, and nobody is signed in."""
    suite.provider.add(person())
    back = suite.provider.authorize(suite.start().headers["location"])
    (doc,) = suite.docs("signin_states")
    other = suite.sessions.env.seal("v" * 86, doc["_id"])
    suite.run(suite.db["signin_states"].update_one({"_id": doc["_id"]}, {"$set": {"verifier": other}}))
    assert sign_in_error(suite.browser().get(back)) == "signin_failed"
    assert suite.docs() == []
    assert suite.provider.grants == ["authorization_code"]


def test_code_for_another_client_is_refused(suite: SuiteCtx) -> None:  # noqa: F811
    """A code issued to SIA's client, brought to SHOP's callback with SHOP's state."""
    suite.provider.add(person(roles={"stores": ["client"], "sia": ["storekeeper"]}))
    sia_back = suite.provider.authorize(suite.start("sia").headers["location"])
    shop_back = suite.provider.authorize(suite.start("shop").headers["location"])
    mixed = suite.browser("shop").get(
        suite.url("/auth/callback"), params={**query(shop_back), "code": query(sia_back)["code"]}
    )
    assert sign_in_error(mixed) == "signin_failed"
    assert suite.docs() == []


@pytest.mark.parametrize(
    "tamper",
    [{"aud": "sia"}, {"iss": "https://other.test"}, {"exp": 1}, {"sub": "someone-else"}, {"azp": "sia"}, {"sub": None}],
    ids=["aud", "iss", "exp", "sub", "azp", "no-sub"],
)
def test_id_token_that_does_not_fit_is_refused(suite: SuiteCtx, tamper: dict[str, Any]) -> None:  # noqa: F811
    suite.provider.tamper = tamper
    assert sign_in_error(suite.sign_in("shop", person())) == "signin_failed"
    assert suite.docs() == []
    assert suite.docs("accounts") == []


def test_provider_error_goes_back_to_the_app(suite: SuiteCtx) -> None:  # noqa: F811
    resp = suite.sign_in("sia", person(roles={"stores": ["client"]}))  # no role in SIA: no code
    assert sign_in_error(resp, "sia") == "access_denied"
    assert BINDER_COOKIES["sia"] in set_cookies(resp)
    assert SESSION_COOKIES["sia"] not in set_cookies(resp)


def test_roles_this_application_does_not_know_give_no_session(suite: SuiteCtx) -> None:  # noqa: F811
    resp = suite.sign_in("sia", person(roles={"sia": ["mars_viewer"]}))
    assert sign_in_error(resp, "sia") == "no_access"
    assert suite.docs() == []
    assert suite.docs("accounts") == []


def test_provider_down_at_login_and_at_the_exchange(suite: SuiteCtx) -> None:  # noqa: F811
    suite.provider.add(person())
    suite.provider.down = True
    r = suite.start()
    assert r.status_code == 503
    assert r.json()["code"] == "DEPENDENCY_UNAVAILABLE"
    suite.provider.down = False
    back = suite.provider.authorize(suite.start().headers["location"])
    suite.provider.down = True
    assert sign_in_error(suite.browser().get(back)) == "unavailable"
    assert suite.docs() == []


def test_two_apps_two_sessions_in_one_browser_jar(suite: SuiteCtx) -> None:  # noqa: F811
    """SHOP and SIA can share a host name (ports do not separate cookies): the cookies have different names,
    and each session answers only for its own app."""
    both = Person(sub="22222222-2222-4222-8222-222222222222", roles={"stores": ["client"], "sia": ["sia_admin"]})
    suite.sign_in("shop", both)
    suite.sign_in("sia", both)
    assert claims_of(suite.token("shop"))["aud"] == "stores"
    assert claims_of(suite.token("sia"))["roles"] == ["sia_admin"]
    # SHOP's handle under SIA's cookie name is no session.
    crossed = suite.browser("sia", new=True).get(
        suite.url("/internal/session"),
        headers={"X-Session-App": "sia", "X-Original-Method": "GET", "Cookie": f"sia_session={suite.handle('shop')}"},
    )
    assert crossed.status_code == 401
