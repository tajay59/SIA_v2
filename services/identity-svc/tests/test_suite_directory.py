"""`AUTH_MODE=suite`: the directory entry and the organisation record written at sign-in, the routes each
mode serves, and what the service needs to start."""

from __future__ import annotations

import base64
import os
from datetime import UTC, datetime
from typing import Any

import pytest

from identity_svc.config import Settings
from identity_svc.main import build_app
from identity_svc.sessions import Directory, split_name

from .conftest import Ctx
from .suite_ctx import SuiteCtx, person, suite  # noqa: F401
from .suite_provider import make_secret
from .test_suite_signin import sign_in_error

SUB = "11111111-1111-4111-8111-111111111111"

# ------------------------------------------------------------------------------------------- directory


def account(suite: SuiteCtx, sub: str = SUB) -> dict[str, Any]:  # noqa: F811
    (doc,) = suite.docs("accounts", {"id": sub})
    return doc


def test_first_sign_in_creates_the_entry_keyed_by_sub(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person(name="Ada  Mary Example", email="Ada@Example.org", org_id="org-9"))
    acc = account(suite)
    assert acc["id"] == SUB
    assert acc["email"] == "ada@example.org"
    assert (acc["firstname"], acc["lastname"]) == ("Ada Mary", "Example")
    assert acc["role"] == "user"
    assert acc["status"] == "ACTIVE"
    assert acc["isCimh"] is False
    assert acc["organisationId"] == "org-9"
    assert acc["suite"] == {"roles": {"stores": ["client"]}, "emailVerified": True}
    assert acc["version"] == 1
    assert acc["outbox"] == []
    assert "passwordHash" not in acc


@pytest.mark.parametrize(
    ("roles", "app", "role"),
    [
        ({"stores": ["client"]}, "shop", "user"),
        ({"sia": ["storekeeper"]}, "sia", "staff"),
        ({"sia": ["sales_staff", "inventory_manager"]}, "sia", "staff"),
        ({"sia": ["sia_admin"]}, "sia", "admin"),
        ({"sia": ["storekeeper", "sia_admin"]}, "sia", "admin"),
    ],
)
def test_role_map(suite: SuiteCtx, roles: dict[str, list[str]], app: str, role: str) -> None:  # noqa: F811
    assert suite.sign_in(app, person(roles=roles, email="p@cimh.edu.bb")).status_code == 302
    acc = account(suite)
    assert acc["role"] == role
    assert acc["isCimh"] is True
    # The role the services derive from the token is the same one.
    me = suite.browser(app, new=True).get(suite.url("/me"), headers={"Authorization": f"Bearer {suite.token(app)}"})
    assert me.status_code == 200
    assert me.json()["role"] == role


def test_one_person_two_apps_keeps_the_higher_role(suite: SuiteCtx) -> None:  # noqa: F811
    """Staff who also use SHOP hold a role per app. The directory has one role: staff stays staff after a
    sign-in to SHOP."""
    suite.provider.add(person(roles={"stores": ["client"], "sia": ["storekeeper"]}))
    suite.sign_in("sia")
    assert account(suite)["role"] == "staff"
    suite.sign_in("shop")
    acc = account(suite)
    assert acc["role"] == "staff"
    assert acc["suite"]["roles"] == {"sia": ["storekeeper"], "stores": ["client"]}
    assert len(suite.docs("accounts")) == 1


def test_a_later_sign_in_brings_name_email_org_and_role_up_to_date(suite: SuiteCtx) -> None:  # noqa: F811
    ada = suite.provider.add(person(roles={"sia": ["storekeeper"]}))
    suite.sign_in("sia")
    # What this application keeps itself.
    own = {"department": "Hydrology", "addresses": [{"line1": "1 Husbands"}], "defaults": {"site": "A"}}
    suite.run(suite.db["accounts"].update_one({"id": SUB}, {"$set": own}))
    ada.name, ada.email, ada.org_id, ada.roles = "Ada Lovelace", "ada.l@example.org", "org-2", {"sia": ["sia_admin"]}
    suite.sign_in("sia")
    acc = account(suite)
    assert (acc["firstname"], acc["lastname"], acc["email"]) == ("Ada", "Lovelace", "ada.l@example.org")
    assert acc["organisationId"] == "org-2"
    assert acc["role"] == "admin"
    assert acc["version"] == 2
    for key, value in own.items():
        assert acc[key] == value
    assert {o["id"] for o in suite.docs("organisations")} == {"org-1", "org-2"}


def test_a_sign_in_that_changes_nothing_writes_nothing(suite: SuiteCtx) -> None:  # noqa: F811
    suite.provider.add(person())
    suite.sign_in("shop")
    before = account(suite)
    suite.sign_in("shop")
    assert account(suite) == before


def test_an_entry_that_was_not_active_becomes_active(suite: SuiteCtx) -> None:  # noqa: F811
    """The sign-in service decides who may sign in; an imported entry in another state follows it."""
    suite.provider.add(person())
    suite.sign_in("shop")
    suite.run(suite.db["accounts"].update_one({"id": SUB}, {"$set": {"status": "SUSPENDED"}}))
    suite.sign_in("shop")
    acc = account(suite)
    assert acc["status"] == "ACTIVE"
    assert acc["statusHistory"][-1]["from"] == "SUSPENDED"
    assert acc["statusHistory"][-1]["to"] == "ACTIVE"


def test_another_entry_with_the_same_email_refuses_the_sign_in(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    twin = person("44444444-4444-4444-8444-444444444444")  # same email, another account
    resp = suite.sign_in("shop", twin, browser=suite.browser("shop", new=True))
    assert sign_in_error(resp) == "account_conflict"
    assert len(suite.docs("accounts")) == 1
    assert len(suite.docs()) == 1


def test_changing_to_an_email_another_entry_holds_refuses_the_sign_in(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    other = suite.provider.add(person("44444444-4444-4444-8444-444444444444", email="b@example.org"))
    jar = suite.browser("shop", new=True)
    assert suite.sign_in("shop", browser=jar).status_code == 302
    # Indexes are not built in this fixture; this is the one the collision runs into.
    suite.run(suite.db["accounts"].create_index("email", unique=True))
    other.email = "ada@example.org"
    assert sign_in_error(suite.sign_in("shop", browser=jar)) == "account_conflict"


def test_an_erased_entry_is_not_filled_again(suite: SuiteCtx) -> None:  # noqa: F811
    suite.provider.add(person())
    suite.sign_in("shop")
    suite.run(suite.db["accounts"].update_one({"id": SUB}, {"$set": {"deletedAt": datetime.now(UTC), "email": "x"}}))
    assert sign_in_error(suite.sign_in("shop", browser=suite.browser("shop", new=True))) == "no_access"
    assert account(suite)["email"] == "x"


def test_no_email_from_the_sign_in_service_is_refused(suite: SuiteCtx) -> None:  # noqa: F811
    suite.provider.tamper = {"email": None}
    assert sign_in_error(suite.sign_in("shop", person())) == "signin_failed"
    assert suite.docs("accounts") == []


@pytest.mark.parametrize(
    ("name", "expected"),
    [("Ada Example", ("Ada", "Example")), ("Ada", ("Ada", "")), ("", ("", "")), ("  A  B  C ", ("A B", "C"))],
)
def test_split_name(name: str, expected: tuple[str, str]) -> None:
    assert split_name(name) == expected


# ------------------------------------------------------------------------------------------- organisations


def test_first_sight_of_an_organisation_creates_its_record(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person(org_id="org-7"))
    (org,) = suite.docs("organisations")
    assert org["id"] == "org-7"
    assert org["nameKnown"] is False
    assert org["nameKey"] == "suite:org-7"
    assert org["active"] is True
    assert org["version"] == 1
    # A second organisation's placeholder does not clash with the first (nameKey is unique).
    suite.run(suite.db["organisations"].create_index("nameKey", unique=True))
    suite.sign_in("shop", person("44444444-4444-4444-8444-444444444444", email="b@example.org", org_id="org-8"))
    assert {o["nameKey"] for o in suite.docs("organisations")} == {"suite:org-7", "suite:org-8"}


def test_an_organisation_already_on_record_is_not_changed(suite: SuiteCtx) -> None:  # noqa: F811
    record = {"id": "org-7", "name": "Met Office", "nameKey": "met office", "country": "BB", "active": True,
              "aliases": [], "emailDomains": ["met.bb"], "version": 4}  # fmt: skip
    suite.run(suite.db["organisations"].insert_one(dict(record)))
    suite.sign_in("shop", person(org_id="org-7"))
    (org,) = suite.docs("organisations")
    assert {k: org[k] for k in record} == record
    # ... and its name shows on the person's profile.
    me = suite.browser("shop", new=True).get(suite.url("/me"), headers={"Authorization": f"Bearer {suite.token()}"})
    assert me.json()["organisationName"] == "Met Office"


def test_no_org_id_no_record(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person(org_id=None))
    assert suite.docs("organisations") == []
    assert account(suite)["organisationId"] is None


def test_a_refresh_that_shows_new_roles_updates_the_directory(suite: SuiteCtx) -> None:  # noqa: F811
    ada = suite.provider.add(person(roles={"sia": ["storekeeper"]}))
    suite.sign_in("sia")
    ada.roles, ada.org_id = {"sia": ["sia_admin"]}, "org-3"
    suite.expire_access(0)
    suite.token("sia")
    acc = account(suite)
    assert acc["role"] == "admin"
    assert acc["organisationId"] == "org-3"
    assert acc["suite"]["roles"] == {"sia": ["sia_admin"]}
    (session,) = suite.docs()
    assert session["roles"] == ["sia_admin"]
    assert session["orgId"] == "org-3"


def test_role_of_ignores_roles_of_other_applications() -> None:
    assert Directory.role_of({"mars": ["mars_viewer"], "stores": ["client"]}) == "user"
    assert Directory.role_of({"stores-svc": ["service"]}) is None
    assert Directory.role_of({}) is None


# ------------------------------------------------------------------------------------------- other services


def test_other_services_read_the_entry_and_admins_see_it(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    service = {"Authorization": "Bearer " + suite.provider.mint.token("service", "svc:order")}
    r = suite.browser("shop", new=True).get(suite.url(f"/internal/accounts/{SUB}"), headers=service)
    assert r.status_code == 200, r.text
    assert r.json()["email"] == "ada@example.org"
    admin = {"Authorization": "Bearer " + suite.provider.mint.token("admin", "ADM1")}
    listed = suite.browser("sia", new=True).get(suite.url("/admin/accounts"), headers=admin)
    assert [a["id"] for a in listed.json()["items"]] == [SUB]


def test_erasing_an_account_ends_its_sessions(suite: SuiteCtx) -> None:  # noqa: F811
    suite.provider.add(person(roles={"stores": ["client"], "sia": ["storekeeper"]}))
    suite.sign_in("shop")
    suite.sign_in("sia")
    admin = {"Authorization": "Bearer " + suite.provider.mint.token("admin", "ADM1"), "If-Match": "2"}
    r = suite.browser("sia", new=True).post(
        suite.url(f"/admin/accounts/{SUB}/erase"),
        json={"reason": "asked for it", "email": "ada@example.org"},
        headers=admin,
    )
    assert r.status_code == 204, r.text
    assert suite.docs() == []
    assert suite.gateway("shop").status_code == 401


# ------------------------------------------------------------------------------------------- the two modes

OWN_ONLY = [
    ("POST", "/auth/register"),
    ("POST", "/auth/verify"),
    ("POST", "/auth/verify/resend"),
    ("POST", "/auth/login"),
    ("POST", "/auth/refresh"),
    ("POST", "/auth/password/forgot"),
    ("POST", "/auth/password/reset"),
    ("POST", "/auth/mfa/setup"),
    ("POST", "/auth/mfa/confirm"),
    ("GET", "/.well-known/jwks.json"),
    ("POST", "/me/email"),
    ("POST", "/me/password"),
    ("POST", "/admin/accounts/bulk-decision"),
    ("POST", "/admin/accounts/X/approve"),
    ("POST", "/admin/accounts/X/deny"),
    ("POST", "/organisations"),
    ("POST", "/organisations/X/merge"),
    ("POST", "/admin/accounts/X/suspend"),
    ("POST", "/admin/accounts/X/reactivate"),
    ("POST", "/admin/accounts/X/mfa/reset"),
    ("PUT", "/admin/accounts/X/role"),
    ("POST", "/internal/token"),
    ("GET", "/internal/codes/X"),
]
SUITE_ONLY = [
    ("GET", "/auth/login?app=shop"),
    ("GET", "/auth/callback?state=x&code=y"),
    ("POST", "/auth/backchannel-logout"),
    ("GET", "/internal/session"),
    ("GET", "/admin/registrations"),
    ("POST", "/admin/registrations/X/approve"),
    ("POST", "/admin/registrations/X/reject"),
]


@pytest.mark.parametrize(("method", "path"), OWN_ONLY)
def test_the_stand_ins_routes_are_gone_in_suite_mode(suite: SuiteCtx, method: str, path: str) -> None:  # noqa: F811
    """Also with a valid admin token: these are not refused, they do not exist."""
    admin = {"Authorization": "Bearer " + suite.provider.mint.token("admin", "ADM1")}
    for headers in ({}, admin):
        r = suite.browser("shop", new=True).request(method, suite.url(path), headers=headers, json={})
        assert r.status_code == 404, r.text


@pytest.mark.parametrize(("method", "path"), SUITE_ONLY)
def test_the_session_routes_do_not_exist_in_own_mode(ctx: Ctx, method: str, path: str) -> None:
    r = ctx.client.request(method, ctx.url(path), headers={"X-Session-App": "shop"}, follow_redirects=False)
    assert r.status_code == 404, r.text


def test_own_mode_logout_is_unchanged(ctx: Ctx) -> None:
    assert ctx.client.post(ctx.url("/auth/logout")).status_code == 401
    ctx.seed_account("u@met.bb")
    headers = ctx.bearer("u@met.bb")
    r = ctx.client.post(ctx.url("/auth/logout"), headers=headers)
    assert r.status_code == 204
    assert r.content == b""
    assert ctx.client.get(ctx.url("/me"), headers=headers).status_code == 401  # revoked, as before


def test_a_token_of_another_issuer_or_a_stand_in_token_is_refused_in_suite_mode(suite: SuiteCtx) -> None:  # noqa: F811
    from cimh_common.testing import TokenMint

    forged = {"Authorization": "Bearer " + TokenMint(issuer="https://signin.test").token("admin", "ADM1")}
    assert suite.browser("sia", new=True).get(suite.url("/admin/accounts"), headers=forged).status_code == 401


# ------------------------------------------------------------------------------------------- start-up


def suite_env(monkeypatch: pytest.MonkeyPatch, **changes: str | None) -> None:
    env: dict[str, str | None] = {
        "AUTH_MODE": "suite",
        "JWT_ISSUER": "https://signin.test",
        "DATA_KEY": base64.b64encode(os.urandom(32)).decode(),
        "MONGO_URL": "mongodb://127.0.0.1:1",
        "OIDC_CLIENT_SECRET_SHOP": make_secret("shop"),
        "OIDC_CLIENT_SECRET_SIA": make_secret("sia"),
        "APP_ORIGIN_SHOP": "https://shop.test",
        "APP_ORIGIN_SIA": "https://sia.test/",
        "SUITE_API_URL": "http://a.test, http://b.test",
        "SERVICE_TOKEN_URL": "https://signin.test/token",
        "SERVICE_SECRET": make_secret("svc"),
        **changes,
    }
    for name in ("JWT_PRIVATE_KEY", "JWT_PRIVATE_KEY_FILE", "REDIS_URL", "ALLOW_EPHEMERAL_KEYS", "JWKS_URL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


def test_suite_mode_starts_without_a_signing_key_or_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    suite_env(monkeypatch, OIDC_CLIENT_ID_SIA="sia-staff", JWKS_URL="http://a.test/jwks.json, http://b.test/jwks.json")
    settings = Settings.from_env()
    shop, sia = settings.oidc_clients["shop"], settings.oidc_clients["sia"]
    assert (shop.client_id, shop.audience, shop.origin) == ("stores", "stores", "https://shop.test")
    assert shop.redirect_uri == "https://shop.test/api/identity/v1/auth/callback"
    assert (sia.client_id, sia.audience, sia.origin) == ("sia-staff", "sia", "https://sia.test")
    assert settings.oidc_jwks_urls == ("http://a.test/jwks.json", "http://b.test/jwks.json")
    assert settings.private_key_pem is None
    app = build_app(settings, configure_logs=False)
    assert app.state.keys is None
    assert app.state.sessions is not None
    assert settings.service_client_id == "stores-identity"
    assert app.state.suite_api.urls == ["http://a.test", "http://b.test"]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"DATA_KEY": None}, "DATA_KEY"),
        ({"DATA_KEY": None, "ALLOW_EPHEMERAL_KEYS": "true"}, "DATA_KEY"),
        ({"OIDC_CLIENT_SECRET_SIA": None}, "OIDC_CLIENT_SECRET_SIA"),
        ({"APP_ORIGIN_SHOP": None}, "APP_ORIGIN_SHOP"),
        ({"SUITE_API_URL": None}, "SUITE_API_URL"),
        ({"SERVICE_TOKEN_URL": None}, "SERVICE_TOKEN_URL"),
        ({"SERVICE_SECRET": None}, "SERVICE_SECRET"),
        ({"APP_ORIGIN_SHOP": "shop.test"}, "APP_ORIGIN_SHOP must be an origin"),
        ({"APP_ORIGIN_SHOP": "https://shop.test/app"}, "APP_ORIGIN_SHOP must be an origin"),
    ],
)
def test_suite_mode_refuses_to_start_half_configured(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, str | None], message: str
) -> None:
    suite_env(monkeypatch, **changes)
    with pytest.raises(RuntimeError, match=message):
        Settings.from_env()


def test_a_discovery_document_for_another_issuer_is_not_used(suite: SuiteCtx) -> None:  # noqa: F811
    real = suite.provider.discovery
    suite.provider.discovery = lambda: {**real(), "issuer": "https://other.test"}  # type: ignore[method-assign]
    assert suite.start().status_code == 503
    suite.provider.discovery = lambda: {k: v for k, v in real().items() if k != "token_endpoint"}  # type: ignore[method-assign]
    assert suite.start().status_code == 503
    suite.provider.discovery = real  # type: ignore[method-assign]
    assert suite.start().status_code == 302
