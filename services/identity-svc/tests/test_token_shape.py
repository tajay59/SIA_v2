"""The stand-in issues tokens of the sign-in service's shape, so CI tests the production token check."""

from __future__ import annotations

import asyncio

import jwt
import pytest

from cimh_common.auth import TokenVerifier
from identity_svc.config import Settings
from identity_svc.main import build_app
from identity_svc.security import new_totp_secret, totp_now
from identity_svc.tokens import app_for, roles_for

from .conftest import GOOD_PW, Ctx

# What the sign-in service puts in a person's access token, and nothing else. A claim outside this list would
# let code pass here on something production never sends.
PERSON_CLAIMS = {"iss", "sub", "aud", "roles", "org_id", "sid", "jti", "iat", "exp"}
SERVICE_CLAIMS = {"iss", "sub", "aud", "roles", "scope", "jti", "iat", "exp"}


def claims_of(token: str) -> dict[str, object]:
    out: dict[str, object] = jwt.decode(token, options={"verify_signature": False})
    return out


@pytest.mark.parametrize(
    ("role", "aud", "roles"),
    [("user", "stores", ["client"]), ("staff", "sia", ["storekeeper"])],
)
def test_person_token_has_exactly_the_production_claims(ctx: Ctx, role: str, aud: str, roles: list[str]) -> None:
    ctx.seed_account("p@met.bb", role=role, org="ORG7")
    token = ctx.login("p@met.bb")["accessToken"]
    claims = claims_of(token)
    assert set(claims) == PERSON_CLAIMS
    assert (claims["aud"], claims["roles"], claims["org_id"]) == (aud, roles, "ORG7")
    header = jwt.get_unverified_header(token)
    assert (header["alg"], header["typ"]) == ("ES256", "at+jwt")
    assert header["kid"] == ctx.app.state.keys.kid


def test_admin_token_and_the_one_extra_claim(ctx: Ctx) -> None:
    # MFA done: exactly the production claims, as an SIA admin.
    _, headers = ctx.admin()
    claims = claims_of(headers["Authorization"].removeprefix("Bearer "))
    assert set(claims) == PERSON_CLAIMS
    assert (claims["aud"], claims["roles"]) == ("sia", ["sia_admin"])
    # MFA not set up yet: the stand-in says so with `mfa: false`, and that blocks everything but the setup.
    ctx.seed_account("new-admin@cimh.edu.bb", role="admin")
    token = ctx.login("new-admin@cimh.edu.bb")["accessToken"]
    claims = claims_of(token)
    assert set(claims) == PERSON_CLAIMS | {"mfa"}
    assert claims["mfa"] is False
    h = {"Authorization": f"Bearer {token}"}
    assert ctx.client.get(ctx.url("/admin/accounts"), headers=h).json()["code"] == "MFA_REQUIRED"
    assert ctx.client.get(ctx.url("/me"), headers=h).status_code == 200


def test_the_issued_tokens_pass_the_shared_check(ctx: Ctx) -> None:
    verifier: TokenVerifier = ctx.app.state.token_verifier
    secret = new_totp_secret()
    ctx.seed_account("u@met.bb", org="ORG1")
    ctx.seed_account("s@cimh.edu.bb", role="staff")
    ctx.seed_account("a@cimh.edu.bb", role="admin", mfa_secret=secret)
    for email, role, kw in (
        ("u@met.bb", "user", {}),
        ("s@cimh.edu.bb", "staff", {}),
        ("a@cimh.edu.bb", "admin", {"totp": totp_now(secret)}),
    ):
        p = asyncio.run(verifier.verify(ctx.login(email, **kw)["accessToken"]))
        assert (p.role, p.sub) == (role, ctx.account(email)["id"])
    assert asyncio.run(verifier.verify(ctx.login("u@met.bb")["accessToken"])).org_id == "ORG1"


def test_service_token_shape(ctx: Ctx) -> None:
    r = ctx.client_token("order")
    assert r.status_code == 200
    token = r.json()["access_token"]
    claims = claims_of(token)
    assert set(claims) == SERVICE_CLAIMS
    assert (claims["sub"], claims["aud"], claims["roles"]) == ("stores-order", "stores-svc", ["service"])
    p = asyncio.run(ctx.app.state.token_verifier.verify(token))
    assert (p.role, p.sub) == ("service", "svc:order")
    # Never a person: user endpoints refuse it.
    assert ctx.client.get(ctx.url("/me"), headers={"Authorization": f"Bearer {token}"}).status_code == 403


def test_refresh_keeps_the_app_and_follows_a_role_change(ctx: Ctx) -> None:
    ctx.seed_account("s@cimh.edu.bb", role="staff")
    first = ctx.login("s@cimh.edu.bb")
    r = ctx.client.post(ctx.url("/auth/refresh"), json={"refreshToken": first["refreshToken"]})
    assert r.status_code == 200, r.text
    claims = claims_of(r.json()["accessToken"])
    assert (claims["aud"], claims["roles"]) == ("sia", ["storekeeper"])
    assert claims["sid"] == claims_of(first["accessToken"])["sid"]


def test_role_names_per_app() -> None:
    assert [app_for(r) for r in ("user", "staff", "admin")] == ["stores", "sia", "sia"]
    # SHOP is open to every account as a customer; SIA only to staff and admins.
    assert [roles_for(r, "stores") for r in ("user", "staff", "admin")] == [["client"]] * 3
    assert roles_for("staff", "sia") == ["storekeeper"]
    assert roles_for("admin", "sia") == ["sia_admin"]
    assert roles_for("user", "sia") == []
    assert roles_for("admin", "mars") == []


def test_the_own_login_runs_only_where_the_deployment_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(mongo_url="mongodb://127.0.0.1:1", redis_url="redis://127.0.0.1:1/0")
    monkeypatch.delenv("AUTH_MODE", raising=False)
    with pytest.raises(RuntimeError, match="AUTH_MODE must be set"):
        build_app(settings, configure_logs=False)
    # `suite` never starts on the stand-in's settings: it needs the data key and its own clients (the session
    # service; test_suite_*.py).
    monkeypatch.setenv("AUTH_MODE", "suite")
    with pytest.raises(RuntimeError, match="AUTH_MODE=suite"):
        build_app(settings, configure_logs=False)


def test_login_still_needs_the_password(ctx: Ctx) -> None:
    ctx.seed_account("u@met.bb")
    r = ctx.client.post(ctx.url("/auth/login"), json={"email": "u@met.bb", "password": GOOD_PW + "x"})
    assert r.status_code == 401
