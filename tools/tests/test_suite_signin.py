"""The stand-in sign-in service (tools/suite/signin.py): on its own, and with identity-svc in `AUTH_MODE=suite`
as its client over ASGI, which is what shows that identity-svc accepts everything it serves."""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
import yaml
from fastapi.testclient import TestClient

from cimh_common.testing import AsyncMongoMock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "suite"))
import signin  # noqa: E402  (scripts beside the packages, found by the line above)
from mobile_journey import Journey  # noqa: E402

CONTRACT: dict[str, Any] = yaml.safe_load(
    (ROOT / "services/identity-svc/tests/suite_registrations_contract.yaml").read_text(encoding="utf-8")
)
CLIENTS = ("stores", "sia", "stores-identity", "stores-catalog", "stores-order", "stores-document")
SHOP, SIA = "http://localhost:18101", "http://localhost:18103"
ISSUER = "http://localhost:18200"
API = "/api/identity/v1"
BACKCHANNEL = f"{SHOP}{API}/auth/backchannel-logout"


@pytest.fixture
def config() -> signin.Config:
    return signin.Config(secrets={c: secrets.token_urlsafe(16) for c in CLIENTS}, backchannel_urls=(BACKCHANNEL,))


@pytest.fixture
def site(config: signin.Config) -> TestClient:
    app = signin.build_app(config, backchannel_transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    return TestClient(app, base_url=config.issuer, follow_redirects=False)


VERIFIER = "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


def query(app: str = "stores", **over: str) -> dict[str, str]:
    base = {"stores": SHOP, "sia": SIA}[app]
    return {
        "client_id": app,
        "redirect_uri": base + signin.CALLBACK,
        "response_type": "code",
        "scope": "openid profile email",
        "state": "the-state",
        "nonce": "the-nonce",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        **over,
    }


def back(r: Any) -> dict[str, str]:
    assert r.status_code == 303, r.text
    return {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}


def tokens(site: TestClient, config: signin.Config, app: str, person: str) -> dict[str, Any]:
    code = back(site.post("/authorize", data={**query(app), "person": person}))["code"]
    r = exchange(site, config, app, code)
    assert r.status_code == 200, r.text
    return dict(r.json())


def exchange(site: TestClient, config: signin.Config, app: str, code: str, verifier: str = VERIFIER) -> Any:
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": query(app)["redirect_uri"]}
    return site.post("/token", data={**form, "code_verifier": verifier}, auth=(app, config.secrets[app]))


def renew(site: TestClient, config: signin.Config, app: str, token: str) -> Any:
    form = {"grant_type": "refresh_token", "refresh_token": token}
    return site.post("/token", data=form, auth=(app, config.secrets[app]))


def claims(token: str) -> dict[str, Any]:
    return dict(jwt.decode(token, options={"verify_signature": False}))


def grant(site: TestClient, config: signin.Config, client: str, **form: str) -> Any:
    form = {"grant_type": "client_credentials", **form}
    return site.post("/token", data=form, auth=(client, config.secrets[client]))


# ------------------------------------------------------------------------------------------ the page


def test_the_page_offers_every_person_with_a_label(site: TestClient) -> None:
    r = site.get("/authorize", params=query())
    assert r.status_code == 200
    for name in ("Cass Client", "Sam Staff", "Ada Admin", "Dee Disabled", "Pia Pending", "Nora Noaccess"):
        assert f'aria-label="Sign in as {name}"' in r.text
    assert 'name="state" value="the-state"' in r.text
    assert "form-action" not in r.headers["content-security-policy"]  # it would stop the redirect back


def test_the_page_escapes_what_it_shows(site: TestClient) -> None:
    site.post("/test/people", json={"name": "<b>Eve</b>", "email": "eve@example.org"})
    r = site.get("/authorize", params=query(state='"><script>x</script>'))
    assert "<script>" not in r.text
    assert "<b>Eve" not in r.text


@pytest.mark.parametrize("bad", [{"client_id": "other"}, {"redirect_uri": "http://evil.example/cb"}, {"person": "x"}])
def test_nothing_is_sent_back_to_an_unknown_client_or_address(site: TestClient, bad: dict[str, str]) -> None:
    r = site.post("/authorize", data={**query(), "person": "client", **bad})
    assert r.status_code == 400
    assert "location" not in r.headers


@pytest.mark.parametrize("bad", [{"code_challenge_method": "plain"}, {"response_type": "token"}, {"scope": "email"}])
def test_a_wrong_request_goes_back_as_an_error(site: TestClient, bad: dict[str, str]) -> None:
    answer = back(site.get("/authorize", params=query(**bad)))
    assert answer["error"] in ("invalid_request", "unsupported_response_type", "invalid_scope")
    assert answer["state"] == "the-state"


@pytest.mark.parametrize(
    ("app", "person", "allowed"),
    [
        ("stores", "client", True),
        ("sia", "client", False),
        ("sia", "staff", True),
        ("stores", "staff", False),
        ("sia", "admin", True),
        ("stores", "noaccess", False),
        ("stores", "disabled", False),
        ("stores", "pending", False),
    ],
)
def test_who_may_sign_in_where(site: TestClient, app: str, person: str, allowed: bool) -> None:
    answer = back(site.post("/authorize", data={**query(app), "person": person}))
    assert ("code" in answer) is allowed
    assert answer.get("error") == (None if allowed else "access_denied")
    assert answer["iss"] == signin.Config(secrets={}).issuer


def test_cancel(site: TestClient) -> None:
    assert back(site.post("/authorize", data={**query(), "cancel": "1"}))["error"] == "access_denied"


# ------------------------------------------------------------------------------------------ tokens


def test_a_code_works_once_and_only_with_its_verifier(site: TestClient, config: signin.Config) -> None:
    code = back(site.post("/authorize", data={**query(), "person": "client"}))["code"]
    assert exchange(site, config, "stores", code, "w" * 50).json() == {"error": "invalid_grant"}
    assert exchange(site, config, "stores", code).status_code == 400  # used up by the wrong try
    body = tokens(site, config, "stores", "client")
    access, ident = claims(body["access_token"]), claims(body["id_token"])
    assert (access["aud"], access["roles"], ident["aud"], ident["nonce"]) == (
        "stores",
        ["client"],
        "stores",
        "the-nonce",
    )
    assert access["sub"] == ident["sub"] == signin.stable_id("cass.client@example.org")
    assert access["sid"] == ident["sid"]


def test_a_second_app_joins_the_session_of_the_same_browser_only(site: TestClient, config: signin.Config) -> None:
    both = {"stores": ["client"], "sia": ["storekeeper"]}
    site.post("/test/people", json={"name": "Bo Both", "key": "both", "roles": both})
    first = claims(tokens(site, config, "stores", "both")["access_token"])["sid"]
    assert claims(tokens(site, config, "sia", "both")["access_token"])["sid"] == first
    site.cookies.clear()
    assert claims(tokens(site, config, "sia", "both")["access_token"])["sid"] != first


def test_refresh_rotates_and_a_replay_ends_the_session(site: TestClient, config: signin.Config) -> None:
    old = tokens(site, config, "stores", "client")["refresh_token"]
    assert renew(site, config, "sia", old).status_code == 400  # another client's
    new = renew(site, config, "stores", old).json()["refresh_token"]
    assert renew(site, config, "stores", old).json() == {"error": "invalid_grant"}
    assert renew(site, config, "stores", new).status_code == 400


def test_new_roles_and_a_disabled_account_show_at_the_next_refresh(site: TestClient, config: signin.Config) -> None:
    token = tokens(site, config, "sia", "staff")["refresh_token"]
    site.post("/test/people/staff/roles", json={"roles": {"sia": ["sia_admin"]}})
    body = renew(site, config, "sia", token).json()
    assert claims(body["access_token"])["roles"] == ["sia_admin"]
    r = site.post("/test/people/staff/disable", json={"backchannel": False})
    assert (r.json()["status"], r.json()["backchannel"]) == ("disabled", [])
    assert renew(site, config, "sia", body["refresh_token"]).status_code == 400


def test_client_credentials(site: TestClient, config: signin.Config) -> None:
    body = grant(site, config, "stores-order", scope="accounts:read stock:reserve", audience="stores-svc").json()
    got = claims(body["access_token"])
    assert (got["sub"], got["aud"], got["roles"]) == ("stores-order", "stores-svc", ["service"])
    assert body["scope"] == got["scope"] == "accounts:read stock:reserve"
    assert claims(grant(site, config, "stores-identity").json()["access_token"])["aud"] == "auth"
    assert grant(site, config, "stores-order", scope="users:read").json() == {"error": "invalid_scope"}
    assert grant(site, config, "stores-order", audience="auth").json() == {"error": "invalid_target"}
    assert grant(site, config, "stores").json() == {"error": "unauthorized_client"}
    r = site.post("/token", data={"grant_type": "client_credentials"}, auth=("stores-order", "wrong"))
    assert (r.status_code, r.json()) == (401, {"error": "invalid_client"})
    assert site.post("/token", data={"grant_type": "client_credentials"}).status_code == 401


def test_lifetimes_can_be_set(site: TestClient, config: signin.Config) -> None:
    site.post("/test/settings", json={"access_ttl": 30, "service_ttl": 5})
    assert tokens(site, config, "stores", "client")["expires_in"] == 30
    assert grant(site, config, "stores-order").json()["expires_in"] == 5
    assert site.post("/test/settings", json={"access_ttl": 0}).status_code == 422


# ------------------------------------------------------------------------------------------ the internal API


def internal(site: TestClient, config: signin.Config) -> dict[str, str]:
    return {"Authorization": "Bearer " + grant(site, config, "stores-identity").json()["access_token"]}


def test_the_internal_api_needs_its_own_service_token(site: TestClient, config: signin.Config) -> None:
    path = "/internal/users/" + signin.stable_id("cass.client@example.org")
    assert site.get(path).status_code == 401
    other = grant(site, config, "stores-order").json()["access_token"]
    assert site.get(path, headers={"Authorization": f"Bearer {other}"}).status_code == 401
    narrow = grant(site, config, "stores-identity", scope="registrations:approve").json()["access_token"]
    assert site.get(path, headers={"Authorization": f"Bearer {narrow}"}).status_code == 403
    body = site.get(path, headers=internal(site, config)).json()
    assert (body["given_name"], body["family_name"], body["organisation"]) == ("Cass", "Client", "Example Met Office")
    assert site.get("/internal/users/" + signin.stable_id("x"), headers=internal(site, config)).status_code == 404


def test_registrations_have_the_shape_of_the_contract(site: TestClient, config: signin.Config) -> None:
    auth, admin = internal(site, config), signin.stable_id("ada.admin@example.org")
    path = CONTRACT["list"]["path"]
    r = site.get(path, params={"approver": admin, "app": ["stores", "sia"]}, headers=auth)
    [entry] = r.json()["registrations"]
    assert set(entry) == set(CONTRACT["list"]["registration"])
    assert all(entry[k] is not None for k, rule in CONTRACT["list"]["registration"].items() if not rule["nullable"])
    assert {app: sorted(names) for app, names in signin.MAY_GIVE.items()} == CONTRACT["roles"]
    client = signin.stable_id("cass.client@example.org")
    assert site.get(path, params={"approver": client}, headers=auth).status_code == 403
    assert site.get(path, params={"approver": admin, "app": "sia"}, headers=auth).json() == {"registrations": []}

    approve = CONTRACT["approve"]["path"].format(user_id=entry["user_id"])
    good = {"approver": admin, "roles": {"stores": ["client"]}, "new_org": {"name": "Pending Bureau"}}
    for bad in ({"roles": {"sia": ["sia_admin"]}}, {"org_id": "x"}, {"new_org": {"name": " "}}, {"roles": {}}):
        assert site.post(approve, json={**good, **bad}, headers=auth).status_code == 422, bad
    clash = {**good, "new_org": {"name": "example met office"}}
    assert site.post(approve, json=clash, headers=auth).status_code == 409
    done = site.post(approve, json=good, headers=auth)
    assert (done.status_code, set(done.json())) == (200, set(CONTRACT["approve"]["answer"]))
    assert site.post(approve, json=good, headers=auth).status_code == 404
    assert "code" in back(site.post("/authorize", data={**query(), "person": "pending"}))

    late = site.post("/test/registrations", json={"name": "Lee Late", "app": "sia"}).json()["id"]
    reject = CONTRACT["reject"]["path"].format(user_id=late)
    assert site.post(reject, json={"approver": admin, "reason": "x" * 501}, headers=auth).status_code == 422
    r = site.post(reject, json={"approver": admin, "reason": "Not known"}, headers=auth)
    assert r.json() == {"user_id": late, "status": "rejected"}
    assert [d["what"] for d in site.get("/test/state").json()["decisions"]] == ["approve", "reject"]


def test_signing_up_on_the_page(site: TestClient) -> None:
    form = {"name": "Nia New", "email": "nia@example.net", "organisation": "Bay Office", "client_id": "stores"}
    assert site.post("/signup", data=form).status_code == 200
    assert "nia@example.net" in [p["email"] for p in site.get("/test/state").json()["waiting"]]
    assert site.post("/signup", data=form).status_code == 409
    assert site.post("/signup", data={**form, "email": "none"}).status_code == 422


def test_a_logout_token_goes_to_the_first_address_that_takes_it(config: signin.Config) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "gone":
            raise httpx.ConnectError("no", request=request)
        return httpx.Response(200)

    urls = ("http://gone/x", "http://one/x", "http://two/x")
    several = signin.Config(secrets=config.secrets, backchannel_urls=urls)
    app = signin.build_app(several, backchannel_transport=httpx.MockTransport(answer))
    site = TestClient(app, base_url=several.issuer, follow_redirects=False)
    tokens(site, several, "stores", "client")
    r = site.post("/test/people/client/logout", json={"by": "sub"}).json()
    assert (r["ended"], [b["status"] for b in r["backchannel"]]) == (1, [None, 200])


@pytest.mark.parametrize(
    ("path", "body", "status"),
    [
        ("people/nobody/disable", {}, 404),
        ("people", {"name": "Cass Client"}, 409),
        ("people", {"name": ""}, 422),
        ("people", {"name": "A B", "role": "x"}, 422),
        ("people/client/logout", {"by": "name"}, 422),
        ("registrations", {"name": "A B", "app": "x"}, 422),
    ],
)
def test_controls_say_what_is_wrong(site: TestClient, path: str, body: dict[str, Any], status: int) -> None:
    assert site.post(f"/test/{path}", json=body).status_code == status


def test_settings_come_from_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNIN_SECRETS_DIR", str(tmp_path))
    with pytest.raises(SystemExit, match="stores, sia"):
        signin.Config.from_env()
    for name in CLIENTS:
        (tmp_path / name).write_text(name * 2 + "\n", encoding="utf-8")
    monkeypatch.setenv("SIGNIN_BACKCHANNEL_URLS", "http://a/x, http://b/x")
    got = signin.Config.from_env()
    assert got.secrets["stores-order"] == "stores-orderstores-order"
    assert got.origins["sia"] == (SIA, "http://localhost:18113")
    assert got.backchannel_urls == ("http://a/x", "http://b/x")


# ------------------------------------------------------------------------------------------ with identity-svc


class Suite:
    """identity-svc in suite mode with the stand-in as its sign-in service, and the stand-in's calls back."""

    def __init__(self, config: signin.Config) -> None:
        from identity_svc.config import OidcClient, Settings
        from identity_svc.main import build_app

        later: dict[str, Any] = {}

        async def to_identity(scope: Any, receive: Any, send: Any) -> None:
            await later["app"](scope, receive, send)

        self.signin = signin.build_app(config, backchannel_transport=httpx.ASGITransport(app=to_identity))
        callback = f"{API}/auth/callback"
        origins = (("shop", "stores", SHOP), ("sia", "sia", SIA))
        settings = Settings(
            issuer=config.issuer,
            cookie_secure=False,
            data_key_b64=base64.b64encode(os.urandom(32)).decode(),
            oidc_clients={a: OidcClient(a, c, c, config.secrets[c], o, o + callback) for a, c, o in origins},
            mobile_app_link=f"https://sia.test{signin.CALLBACK}",
            suite_api_urls=(config.issuer,),
            service_token_urls=(f"{config.issuer}/token",),
            service_client_secret=config.secrets["stores-identity"],
        )
        self.identity = later["app"] = build_app(
            settings,
            db=AsyncMongoMock(),
            provider_transport=httpx.ASGITransport(app=self.signin),
            configure_logs=False,
        )
        self.site = TestClient(self.signin, base_url=config.issuer, follow_redirects=False)

    def sign_in(self, app: str, person: str) -> tuple[TestClient, str]:
        """A new browser signs in; it, and where it ends."""
        browser = TestClient(self.identity, base_url=SHOP if app == "shop" else SIA, follow_redirects=False)
        started = browser.get(f"{API}/auth/login", params={"app": app, "returnTo": "/back"})
        asked = {k: v[0] for k, v in parse_qs(urlsplit(started.headers["location"]).query).items()}
        assert self.site.get("/authorize", params=asked).status_code == 200
        r = self.site.post("/authorize", data={**asked, "person": person})
        self.site.cookies.clear()
        return browser, str(browser.get(r.headers["location"]).headers["location"])

    @staticmethod
    def check(browser: TestClient, app: str) -> Any:
        headers = {"X-Session-App": app, "X-Original-Method": "GET"}
        return browser.get(f"{API}/internal/session", headers=headers)

    def bearer(self, browser: TestClient, app: str) -> dict[str, str]:
        r = self.check(browser, app)
        assert r.status_code == 204, r.text
        return {"Authorization": r.headers["X-Session-Authorization"]}


@pytest.fixture
def suite(config: signin.Config, monkeypatch: pytest.MonkeyPatch) -> Suite:
    monkeypatch.setenv("AUTH_MODE", "suite")
    return Suite(config)


def test_identity_signs_a_person_in_and_reads_their_profile(suite: Suite) -> None:
    browser, landed = suite.sign_in("shop", "client")
    assert landed == f"{SHOP}/back"
    me = browser.get(f"{API}/me", headers=suite.bearer(browser, "shop")).json()
    assert (me["email"], me["role"], me["country"]) == ("cass.client@example.org", "user", "BB")
    assert (me["organisationName"], me["profileUnavailable"]) == ("Example Met Office", False)


@pytest.mark.parametrize(
    ("app", "person", "error"),
    [
        ("sia", "client", "access_denied"),
        ("shop", "noaccess", "access_denied"),
        ("shop", "disabled", "access_denied"),
        ("shop", "unknownrole", "no_access"),
        ("sia", "unknownrole", "no_access"),
    ],
)
def test_identity_says_why_a_person_may_not_in(suite: Suite, app: str, person: str, error: str) -> None:
    assert suite.sign_in(app, person)[1].endswith(f"/login?error={error}")


def test_identity_decides_on_sign_ups_through_it(suite: Suite) -> None:
    browser, _ = suite.sign_in("sia", "admin")
    auth = suite.bearer(browser, "sia")
    [waiting] = browser.get(f"{API}/admin/registrations", headers=auth).json()["items"]
    assert (waiting["firstname"], waiting["app"], waiting["organisationText"]) == ("Pia", "stores", "Pending Bureau")
    body = {"newOrganisationName": "Pending Bureau", "role": "user"}
    r = browser.post(f"{API}/admin/registrations/{waiting['id']}/approve", json=body, headers=auth)
    assert r.status_code == 200, r.text
    customer, landed = suite.sign_in("shop", "pending")
    assert landed == f"{SHOP}/back"
    me = customer.get(f"{API}/me", headers=suite.bearer(customer, "shop")).json()
    assert (me["role"], me["organisationName"]) == ("user", "Pending Bureau")
    late = suite.site.post("/test/registrations", json={"name": "Lee Late", "app": "sia"}).json()["id"]
    reason = {"reason": "Not known here"}
    r = browser.post(f"{API}/admin/registrations/{late}/reject", json=reason, headers=auth)
    assert r.json() == {"id": late, "status": "REJECTED"}


@pytest.mark.parametrize("by", ["sid", "sub"])
def test_a_back_channel_logout_ends_the_session_at_identity(suite: Suite, by: str) -> None:
    browser, _ = suite.sign_in("shop", "client")
    r = suite.site.post("/test/people/client/logout", json={"by": by}).json()
    assert [b["status"] for b in r["backchannel"]] == [200]
    assert suite.check(browser, "shop").status_code == 401


def test_a_disabled_person_loses_access_at_the_next_refresh(suite: Suite) -> None:
    suite.site.post("/test/settings", json={"access_ttl": 30})
    browser, _ = suite.sign_in("sia", "staff")
    assert suite.check(browser, "sia").status_code == 204  # refreshed: under a minute left
    suite.site.post("/test/people/staff/disable", json={"backchannel": False})
    assert suite.check(browser, "sia").status_code == 401


def test_signing_out_leads_to_its_page_and_ends_the_session_there(suite: Suite) -> None:
    browser, _ = suite.sign_in("shop", "client")
    headers = {"Origin": SHOP, "X-CSRF-Token": str(browser.cookies.get("csrf_token"))}
    target = browser.post(f"{API}/auth/logout", headers=headers).json()["redirectTo"]
    [session] = suite.site.get("/test/state").json()["sessions"]
    r = suite.site.get(target, headers={"Cookie": f"{signin.COOKIE}={session['sid']}"})
    assert (r.status_code, "You are signed out" in r.text) == (200, True)
    assert f'href="{SHOP}/"' in r.text
    assert suite.site.get("/test/state").json()["sessions"] == []


# ------------------------------------------------------------------------------------------ SIA Mobile's journey


def phone(suite: Suite) -> httpx.Client:
    """A client that reaches both services, with the gateway's session check in front of the API."""

    def answer(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        headers = {k: v for k, v in request.headers.items() if k in ("authorization", "cookie", "content-type")}
        if url.startswith(ISSUER):
            r = suite.site.request(request.method, url, content=request.content, headers=headers)
        else:
            browser = TestClient(suite.identity, base_url=SIA, follow_redirects=False)
            if not request.url.path.startswith(f"{API}/auth/"):
                asked = {**headers, "X-Session-App": "sia", "X-Original-Method": request.method}
                r = browser.get(f"{API}/internal/session", headers=asked)
                if r.status_code != 204:
                    return httpx.Response(r.status_code, content=r.content)
                headers = {"authorization": r.headers["X-Session-Authorization"]}
            r = browser.request(request.method, url, content=request.content, headers=headers)
        return httpx.Response(r.status_code, headers=r.headers.multi_items(), content=r.content)

    return httpx.Client(transport=httpx.MockTransport(answer))


def test_the_mobile_journey_passes(suite: Suite, capsys: pytest.CaptureFixture[str]) -> None:
    assert Journey(phone(suite), SIA, ISSUER).run() == 0, capsys.readouterr().out
    out = capsys.readouterr().out
    assert "ok    the handle is dead" in out
    assert "FAIL  " not in out


def test_the_mobile_journey_fails_loudly(suite: Suite, capsys: pytest.CaptureFixture[str]) -> None:
    assert Journey(phone(suite), SIA, ISSUER, "client").run() == 1
    assert "FAIL  it carries a code: access_denied" in capsys.readouterr().out


# ------------------------------------------------------------------------- what the browser journeys ask


CUSTOMER = {"stores": ["client"]}


def new_person(suite: Suite, email: str, **more: Any) -> str:
    r = suite.site.post("/test/people", json={"name": "Same Name", "email": email, **more})
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


def test_two_people_and_two_sign_ups_may_share_a_name(suite: Suite) -> None:
    ids = {new_person(suite, f"{n}@example.org", roles=CUSTOMER) for n in "ab"}
    for n in "cd":
        r = suite.site.post("/test/registrations", json={"name": "Same Name", "email": f"{n}@example.net"})
        assert r.status_code == 201, r.text
        ids.add(r.json()["id"])
    assert len(ids) == 4


def test_roles_that_are_unknown_or_missing(suite: Suite) -> None:
    unknown = new_person(suite, "u@example.org", roles={"stores": ["visitor"], "sia": ["visitor"]})
    assert suite.sign_in("sia", unknown)[1].endswith("/login?error=no_access")
    nothing = new_person(suite, "n@example.org", roles={})
    assert suite.sign_in("shop", nothing)[1].endswith("/login?error=access_denied")


def test_the_details_given_for_a_person_reach_their_profile(suite: Suite) -> None:
    given = {"department": "Forecasting", "phone": "+1 246 555 0100", "country": "BB"}
    who = new_person(suite, "p@example.org", roles=CUSTOMER, organisation="Example Met Office", **given)
    browser, _ = suite.sign_in("shop", who)
    me = browser.get(f"{API}/me", headers=suite.bearer(browser, "shop")).json()
    assert {k: me[k] for k in given} == given
    assert (me["firstname"], me["organisationName"]) == ("Same", "Example Met Office")


def test_a_sign_up_stays_on_the_page_and_out_of_the_apps(suite: Suite) -> None:
    body = {"name": "Toni Waiting", "email": "t@example.net", "app": "stores", "organisation": "", "country": "BB"}
    r = suite.site.post("/test/registrations", json=body)
    assert r.status_code == 201, r.text
    who = r.json()["id"]

    def refused() -> None:
        assert f'name="person" value="{who}"' in suite.site.get("/authorize", params=query()).text
        assert suite.sign_in("shop", who)[1].endswith("/login?error=access_denied")

    refused()
    browser, _ = suite.sign_in("sia", "admin")
    auth = suite.bearer(browser, "sia")
    reason = {"reason": "Not a member organisation"}
    assert browser.post(f"{API}/admin/registrations/{who}/reject", json=reason, headers=auth).status_code == 200
    refused()


@pytest.mark.parametrize("control", ["logout", "disable"])
def test_controls_with_an_empty_body_end_the_session_and_say_so(suite: Suite, control: str) -> None:
    who = new_person(suite, "e@example.org", roles=CUSTOMER)
    browser, _ = suite.sign_in("shop", who)
    r = suite.site.post(f"/test/people/{who}/{control}", json={}).json()
    assert r["backchannel"][-1]["status"] == 200
    assert control == "disable" or r["ended"] == 1
    assert suite.check(browser, "shop").status_code == 401
