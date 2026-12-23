from __future__ import annotations

import time
from typing import Any

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

from cimh_common.app import create_app
from cimh_common.auth import JwksCache, Principal, TokenVerifier
from cimh_common.authz import (
    can_see,
    current_principal,
    ensure_can_act,
    ensure_visible,
    require_admin,
    require_requester,
    require_staff,
)
from cimh_common.errors import ProblemError

from .conftest import Keys


def make_client(verifier: TokenVerifier, directory: Any = None) -> TestClient:
    app = create_app("test-svc", token_verifier=verifier, directory=directory, configure_logs=False)

    @app.get("/me")
    async def me(p: Principal = Depends(current_principal)) -> dict[str, str]:
        return {"sub": p.sub, "role": p.role}

    @app.post("/me")
    async def me_post(p: Principal = Depends(current_principal)) -> dict[str, str]:
        return {"sub": p.sub}

    @app.get("/staff")
    async def staff(p: Principal = Depends(require_staff)) -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/admin")
    async def admin(p: Principal = Depends(require_admin)) -> dict[str, str]:
        return {"ok": "yes"}

    @app.post("/cart")
    async def cart(p: Principal = Depends(require_requester)) -> dict[str, str]:
        return {"ok": "yes"}

    return TestClient(app)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_anonymous_is_401_problem(verifier: TokenVerifier) -> None:
    r = make_client(verifier).get("/me")
    assert r.status_code == 401
    assert r.headers["content-type"].startswith("application/problem+json")
    body = r.json()
    assert body["status"] == 401
    assert body["traceId"] == r.headers["X-Trace-Id"]


def test_valid_bearer(verifier: TokenVerifier, keys: Keys) -> None:
    r = make_client(verifier).get("/me", headers=bearer(keys.token("USR9", "staff")))
    assert r.status_code == 200
    assert r.json() == {"sub": "USR9", "role": "staff"}


@pytest.mark.parametrize(
    ("path", "role", "status"),
    [
        ("/staff", "user", 403),
        ("/staff", "staff", 200),
        ("/staff", "admin", 200),
        ("/admin", "staff", 403),
        ("/admin", "admin", 200),
        ("/cart", "staff", 403),
    ],
)
def test_role_matrix(verifier: TokenVerifier, keys: Keys, path: str, role: str, status: int) -> None:
    client = make_client(verifier)
    method = client.post if path == "/cart" else client.get
    assert method(path, headers=bearer(keys.token(role=role))).status_code == status


def test_member_user_can_request(verifier: TokenVerifier, keys: Keys) -> None:
    token = keys.token("USR3", "user", email="m@member.example")
    r = make_client(verifier, keys.directory).post("/cart", headers=bearer(token))
    assert r.status_code == 200


def test_cimh_user_cannot_request(verifier: TokenVerifier, keys: Keys) -> None:
    # The email comes from the accounts directory, never from the token.
    token = keys.token("USR4", "user", email="someone@cimh.edu.bb")
    r = make_client(verifier, keys.directory).post("/cart", headers=bearer(token))
    assert r.status_code == 403
    assert r.json()["code"] == "CIMH_CANNOT_REQUEST"


def test_request_is_refused_when_the_email_cannot_be_read(verifier: TokenVerifier, keys: Keys) -> None:
    async def down(account_id: str) -> dict[str, Any] | None:
        raise RuntimeError("directory down")

    token = keys.token("USR3", "user", email="m@member.example")
    for directory in (None, down):
        client = make_client(verifier, directory)
        assert client.post("/cart", headers=bearer(token)).status_code == 503
        assert client.get("/me", headers=bearer(token)).status_code == 200  # only the request rule needs it


def test_expired_token(verifier: TokenVerifier, keys: Keys) -> None:
    old = int(time.time()) - 3600
    token = keys.token(iat=old, exp=old + 60)
    r = make_client(verifier).get("/me", headers=bearer(token))
    assert r.status_code == 401
    assert r.json()["code"] == "TOKEN_EXPIRED"


def test_wrong_signing_key_rejected(verifier: TokenVerifier) -> None:
    other = Keys()  # same kid, different key
    r = make_client(verifier).get("/me", headers=bearer(other.token()))
    assert r.status_code == 401


def test_wrong_audience_rejected(verifier: TokenVerifier, keys: Keys) -> None:
    r = make_client(verifier).get("/me", headers=bearer(keys.token(aud="other")))
    assert r.status_code == 401


def test_hs256_token_rejected(verifier: TokenVerifier) -> None:
    import jwt

    token = jwt.encode({"sub": "x", "roles": ["sia_admin"]}, "secret-secret-secret-secret-32by", algorithm="HS256")
    r = make_client(verifier).get("/me", headers=bearer(token))
    assert r.status_code == 401


def test_revoked_token(verifier: TokenVerifier, keys: Keys, revoked: set[str]) -> None:
    token = keys.token("USR4", jti="J-REVOKED")
    revoked.add("J-REVOKED")
    assert make_client(verifier).get("/me", headers=bearer(token)).status_code == 401


def test_revoked_session(verifier: TokenVerifier, keys: Keys, revoked: set[str]) -> None:
    token = keys.token("USR4", sid="S1")
    revoked.add("S1")
    assert make_client(verifier).get("/me", headers=bearer(token)).status_code == 401


def test_revocation_store_down_fails_closed(keys: Keys) -> None:
    async def broken(jti: str, sid: str | None) -> bool:
        raise ConnectionError("redis down")

    v = keys.verifier(is_revoked=broken)
    r = make_client(v).get("/me", headers=bearer(keys.token()))
    assert r.status_code == 503


def test_cookie_auth_requires_csrf_on_writes(verifier: TokenVerifier, keys: Keys) -> None:
    client = make_client(verifier)
    client.cookies.set("access_token", keys.token())
    assert client.get("/me").status_code == 200  # reads need no CSRF
    assert client.post("/me").status_code == 403
    client.cookies.set("csrf_token", "abc")
    assert client.post("/me", headers={"X-CSRF-Token": "wrong"}).status_code == 403
    assert client.post("/me", headers={"X-CSRF-Token": "abc"}).status_code == 200


def test_suite_mode_reads_no_token_cookie(verifier: TokenVerifier, keys: Keys, monkeypatch: pytest.MonkeyPatch) -> None:
    # There the gateway sends the header; a cookie of that name is somebody else's, even with a valid token in it.
    monkeypatch.setenv("AUTH_MODE", "suite")
    client = make_client(verifier)
    client.cookies.set("access_token", keys.token())
    client.cookies.set("csrf_token", "abc")
    assert client.get("/me").status_code == 401
    assert client.post("/me", headers={"X-CSRF-Token": "abc"}).status_code == 401
    assert client.get("/me", headers={"Authorization": f"Bearer {keys.token()}"}).status_code == 200


def _raw_cookies(*pairs: tuple[str, str]) -> dict[str, str]:
    """A Cookie header with repeated names, as a browser sends it (httpx's jar would merge them)."""
    return {"cookie": "; ".join(f"{k}={v}" for k, v in pairs)}


def test_a_stray_access_cookie_does_not_replace_ours(verifier: TokenVerifier, keys: Keys) -> None:
    # Dev 2026-11-18: another localhost app's access_token on "/" came after ours ("/api"); request.cookies kept
    # the stray one, so sign-in worked and every call was 401. The browser sends ours first; either order works.
    client = make_client(verifier)
    ours = keys.token()
    for pairs in (
        (("access_token", ours), ("access_token", "stale.token.value")),
        (("access_token", "stale.token.value"), ("access_token", ours)),
    ):
        assert client.get("/me", headers=_raw_cookies(*pairs)).status_code == 200
    # None valid: the first one's error (ours expired → the client refreshes), never the stray's.
    old = int(time.time()) - 3600
    expired = keys.token(iat=old, exp=old + 60)
    r = client.get("/me", headers=_raw_cookies(("access_token", expired), ("access_token", "junk")))
    assert r.status_code == 401
    assert r.json()["code"] == "TOKEN_EXPIRED"


def test_a_stray_csrf_cookie_does_not_break_writes(verifier: TokenVerifier, keys: Keys) -> None:
    client = make_client(verifier)
    pairs = (("access_token", keys.token()), ("csrf_token", "ours"), ("csrf_token", "stray"))
    assert client.post("/me", headers=_raw_cookies(*pairs) | {"X-CSRF-Token": "ours"}).status_code == 200
    assert client.post("/me", headers=_raw_cookies(*pairs) | {"X-CSRF-Token": "stray"}).status_code == 200
    assert client.post("/me", headers=_raw_cookies(*pairs) | {"X-CSRF-Token": "other"}).status_code == 403
    assert client.post("/me", headers=_raw_cookies(*pairs)).status_code == 403


def test_bearer_writes_need_no_csrf(verifier: TokenVerifier, keys: Keys) -> None:
    assert make_client(verifier).post("/me", headers=bearer(keys.token())).status_code == 200


def test_jwks_refetch_on_rotation(keys: Keys) -> None:
    import asyncio

    calls = 0
    current = {"keys": []}  # type: dict[str, Any]

    async def fetch() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return current

    now = [1000.0]
    cache = JwksCache(fetch, clock=lambda: now[0])
    with pytest.raises(ProblemError):
        asyncio.run(cache.get(keys.kid))
    current = keys.jwks()
    now[0] += 11  # past the 10 s refetch guard
    assert asyncio.run(cache.get(keys.kid)) is not None
    assert calls == 2


def test_jwks_calls_that_arrive_together_wait_for_one_fetch(keys: Keys) -> None:
    """A fresh process, then a new signing key: only the first call fetches, and none of the others is refused."""
    import asyncio

    calls = 0
    old, new = {"keys": [{**keys.jwks()["keys"][0], "kid": "old"}]}, keys.jwks()
    current = old
    now = [1000.0]

    async def fetch() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return current

    async def main() -> None:
        nonlocal current
        cache = JwksCache(fetch, clock=lambda: now[0])
        assert None not in await asyncio.gather(*(cache.get("old") for _ in range(5)))
        assert calls == 1
        current = new
        now[0] += 11  # past the 10 s refetch guard
        assert None not in await asyncio.gather(*(cache.get(keys.kid) for _ in range(5)))
        assert calls == 2
        forged = await asyncio.gather(*(cache.get("forged") for _ in range(5)), return_exceptions=True)
        assert [e.status for e in forged if isinstance(e, ProblemError)] == [401] * 5
        assert calls == 2

    asyncio.run(main())


def test_jwks_a_cached_key_does_not_wait_for_a_slow_issuer(keys: Keys) -> None:
    import asyncio

    now, answer = [1000.0], asyncio.Event()
    answer.set()

    async def fetch() -> dict[str, Any]:
        await answer.wait()
        return keys.jwks()

    async def main() -> None:
        cache = JwksCache(fetch, ttl=600, clock=lambda: now[0])
        await cache.get(keys.kid)
        now[0] += 601  # stale: the next call fetches, and the issuer hangs
        answer.clear()
        first = asyncio.create_task(cache.get(keys.kid))
        await asyncio.sleep(0)
        assert await asyncio.wait_for(cache.get(keys.kid), 1) is not None
        assert not first.done()
        answer.set()
        assert await first is not None

    asyncio.run(main())


# ---- ownership rules (pure functions) ----

USER = Principal(sub="USR1", role="user", org_id="ORG1")
SAME_ORG = Principal(sub="USR2", role="user", org_id="ORG1")
OTHER_ORG = Principal(sub="USR3", role="user", org_id="ORG2")
STAFF = Principal(sub="USR4", role="staff")
ADMIN = Principal(sub="USR5", role="admin")


def test_can_see_rules() -> None:
    kw = {"owner_id": "USR1", "org_id": "ORG1"}
    assert can_see(USER, **kw)
    assert not can_see(SAME_ORG, **kw)
    assert can_see(SAME_ORG, same_org=True, **kw)
    assert not can_see(OTHER_ORG, same_org=True, **kw)
    assert can_see(STAFF, **kw)
    assert can_see(ADMIN, **kw)


def test_no_org_never_matches() -> None:
    a = Principal(sub="A", role="user", org_id=None)
    assert not can_see(a, owner_id="B", org_id=None, same_org=True)


def test_hidden_is_404() -> None:
    with pytest.raises(ProblemError) as e:
        ensure_visible(OTHER_ORG, owner_id="USR1", org_id="ORG1", same_org=True)
    assert e.value.status == 404


def test_act_rules() -> None:
    ensure_can_act(USER, owner_id="USR1", org_id="ORG1")
    ensure_can_act(ADMIN, owner_id="USR1", org_id="ORG1")
    with pytest.raises(ProblemError) as same:
        ensure_can_act(SAME_ORG, owner_id="USR1", org_id="ORG1")
    assert same.value.status == 403
    with pytest.raises(ProblemError) as other:
        ensure_can_act(OTHER_ORG, owner_id="USR1", org_id="ORG1")
    assert other.value.status == 404
    with pytest.raises(ProblemError) as staff:
        ensure_can_act(STAFF, owner_id="USR1", org_id="ORG1")
    assert staff.value.status == 403


def test_admin_without_mfa_is_refused_except_setup(verifier: TokenVerifier, keys: Keys) -> None:
    from cimh_common.authz import authenticated_principal

    app = create_app("t", token_verifier=verifier, configure_logs=False)

    @app.get("/x")
    async def x(p: Principal = Depends(current_principal)) -> dict[str, str]:
        return {"ok": "1"}

    @app.get("/setup")
    async def setup(p: Principal = Depends(authenticated_principal)) -> dict[str, str]:
        return {"ok": "1"}

    c = TestClient(app)
    no_mfa = bearer(keys.token("USR9", "admin", mfa=False))
    r = c.get("/x", headers=no_mfa)
    assert r.status_code == 403
    assert r.json()["code"] == "MFA_REQUIRED"
    assert c.get("/setup", headers=no_mfa).status_code == 200
    assert c.get("/x", headers=bearer(keys.token("USR9", "admin"))).status_code == 200
    assert c.get("/x", headers=bearer(keys.token("USR8", "staff", mfa=False))).status_code == 200


def test_public_endpoints_apply_the_same_token_rules(verifier: TokenVerifier, keys: Keys) -> None:
    """Pen test 2026-11: an admin without MFA must not get the staff view of a public endpoint, and service
    tokens are refused there too. Anonymous callers and normal tokens still work."""
    from cimh_common.authz import optional_principal

    app = create_app("t", token_verifier=verifier, configure_logs=False)

    @app.get("/catalogue")
    async def catalogue(p: Principal | None = Depends(optional_principal)) -> dict[str, str]:
        return {"view": "staff" if p and p.is_staff else "public"}

    c = TestClient(app)
    assert c.get("/catalogue").json() == {"view": "public"}
    assert c.get("/catalogue", headers=bearer(keys.token("USR1", "user"))).json() == {"view": "public"}
    assert c.get("/catalogue", headers=bearer(keys.token("USR2", "staff"))).json() == {"view": "staff"}
    assert c.get("/catalogue", headers=bearer(keys.token("USR3", "admin"))).json() == {"view": "staff"}
    r = c.get("/catalogue", headers=bearer(keys.token("USR4", "admin", mfa=False)))
    assert r.status_code == 403
    assert r.json()["code"] == "MFA_REQUIRED"
    assert c.get("/catalogue", headers=bearer(keys.token("svc:order", "service"))).status_code == 403


def test_csrf_with_non_ascii_values_is_403_not_500(verifier: TokenVerifier, keys: Keys) -> None:
    c = make_client(verifier)
    token = keys.token("USR1", "user")
    c.cookies.set("access_token", token)
    c.cookies.set("csrf_token", "abc")
    r = c.post("/me", headers={"X-CSRF-Token": "abé".encode("latin-1")})  # raw header bytes, as a client may send
    assert r.status_code == 403
    assert r.json()["code"] == "CSRF_FAILED"
