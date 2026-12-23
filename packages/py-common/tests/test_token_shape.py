"""The token check against the production token shape: ES256, `at+jwt`, `aud` + `roles` -> role."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from cimh_common import auth
from cimh_common.auth import JwksCache, Principal, TokenVerifier, auth_mode, build_verifier, http_jwks_fetcher, role_for
from cimh_common.errors import ProblemError

from .conftest import ISSUER, Keys


def verify(verifier: TokenVerifier, token: str) -> Principal:
    return asyncio.run(verifier.verify(token))


def refused(verifier: TokenVerifier, token: str) -> ProblemError:
    with pytest.raises(ProblemError) as e:
        verify(verifier, token)
    return e.value


@pytest.mark.parametrize(
    ("aud", "roles", "role"),
    [
        ("stores", ["client"], "user"),
        ("sia", ["sia_admin"], "admin"),
        ("sia", ["storekeeper", "sia_admin"], "admin"),
        ("sia", ["sales_staff"], "staff"),
        ("sia", ["storekeeper"], "staff"),
        ("sia", ["inventory_manager"], "staff"),
        ("stores-svc", ["service"], "service"),
        # No access: a role of the other app, no role, another app's audience.
        ("stores", ["storekeeper"], None),
        ("stores", ["sia_admin"], None),
        ("stores", [], None),
        ("sia", ["client"], None),
        ("sia", [], None),
        ("mars", ["mars_viewer"], None),
        # A service token is exactly ["service"] on the services' audience, never on an app's.
        ("stores", ["service"], None),
        ("sia", ["service"], None),
        ("stores-svc", ["service", "sia_admin"], None),
        ("stores-svc", ["sia_admin"], None),
        ("stores-svc", ["client"], None),
    ],
)
def test_role_map(aud: str, roles: list[str], role: str | None) -> None:
    assert role_for(aud, roles) == role


def test_principal_from_a_person_token(verifier: TokenVerifier, keys: Keys) -> None:
    p = verify(verifier, keys.token("USR7", "staff", org="ORG9", sid="S7", jti="J7"))
    assert (p.sub, p.role, p.org_id, p.session_id, p.jti) == ("USR7", "staff", "ORG9", "S7", "J7")
    assert (p.audience, p.roles) == ("sia", ("storekeeper",))
    assert p.mfa is True  # no claim: the sign-in service has already demanded the second factor


def test_no_email_or_single_role_is_read_from_the_token(verifier: TokenVerifier, keys: Keys) -> None:
    # A claim the old shape had must not be honoured: `role: admin` on a customer's token changes nothing.
    claims = keys.claims("user", "USR1") | {"role": "admin", "email": "a@cimh.edu.bb"}
    p = verify(verifier, keys.sign(claims))
    assert p.role == "user"
    assert (p.email, p.email_known, p.is_cimh) == ("", False, False)


def test_a_token_whose_roles_give_nothing_here_is_refused(verifier: TokenVerifier, keys: Keys) -> None:
    for extra in ({"roles": []}, {"roles": ["storekeeper"]}, {"roles": "client"}, {"roles": [1]}):
        assert refused(verifier, keys.token("USR1", "user", **extra)).status == 401
    no_roles = keys.claims("user", "USR1")
    del no_roles["roles"]
    assert refused(verifier, keys.sign(no_roles)).status == 401


def test_a_service_client_on_an_app_audience_is_not_a_service(verifier: TokenVerifier, keys: Keys) -> None:
    assert refused(verifier, keys.token("stores-order", "service", aud="stores")).status == 401
    assert verify(verifier, keys.token("svc:order", "service")).role == "service"


def test_two_audiences_in_one_token_are_refused(verifier: TokenVerifier, keys: Keys) -> None:
    assert refused(verifier, keys.token("USR1", "user", aud=["stores", "stores-svc"])).status == 401


def test_another_apps_audience_is_refused(verifier: TokenVerifier, keys: Keys) -> None:
    assert refused(verifier, keys.token("USR1", "user", aud="mars")).status == 401


def test_only_access_tokens_are_accepted(verifier: TokenVerifier, keys: Keys) -> None:
    claims = keys.claims("admin", "USR5")
    assert verify(verifier, keys.sign(claims)).role == "admin"
    assert verify(verifier, keys.sign(claims, typ="application/at+jwt")).role == "admin"
    for typ in ("JWT", "logout+jwt", ""):
        assert refused(verifier, keys.sign(claims, typ=typ)).status == 401


def test_required_claims(verifier: TokenVerifier, keys: Keys) -> None:
    for name in ("iss", "aud", "exp", "iat", "sub", "jti"):
        claims = keys.claims("user", "USR1")
        del claims[name]
        assert refused(verifier, keys.sign(claims)).status == 401, name


def test_wrong_issuer_is_refused(verifier: TokenVerifier, keys: Keys) -> None:
    assert refused(verifier, keys.token("USR1", "user", iss="https://elsewhere.test")).status == 401


def test_an_eddsa_token_is_refused(verifier: TokenVerifier, keys: Keys) -> None:
    # The algorithm before this change. Even with a kid the verifier knows, it is not accepted.
    old = jwt.encode(
        keys.claims("admin", "USR5"), Ed25519PrivateKey.generate(), algorithm="EdDSA", headers={"kid": keys.kid}
    )
    assert refused(verifier, old).status == 401


def test_a_token_without_kid_is_refused(verifier: TokenVerifier, keys: Keys) -> None:
    token = jwt.encode(keys.claims("user"), keys.private, algorithm="ES256", headers={"typ": "at+jwt"})
    assert refused(verifier, token).status == 401


def test_mfa_false_still_blocks(verifier: TokenVerifier, keys: Keys) -> None:
    assert verify(verifier, keys.token("USR5", "admin", mfa=False)).mfa is False
    assert verify(verifier, keys.token("USR5", "admin")).mfa is True


# ---- JWKS ----


def test_jwks_keeps_only_public_p256_signing_keys(keys: Keys) -> None:
    good = keys.jwks()["keys"][0]
    from jwt.algorithms import ECAlgorithm, OKPAlgorithm

    private = {**ECAlgorithm.to_jwk(keys.private, as_dict=True), "kid": "leaked"}
    okp = {**OKPAlgorithm.to_jwk(Ed25519PrivateKey.generate().public_key(), as_dict=True), "kid": "old"}
    doc = {"keys": [good, private, okp, {**good, "kid": "enc", "use": "enc"}, {**good, "kid": ""}, "junk"]}
    assert list(auth._parse_keys(doc)) == [keys.kid]


def test_jwks_failure_keeps_the_last_good_keys(keys: Keys) -> None:
    now = [1000.0]
    state = {"up": True, "calls": 0}

    async def fetch() -> dict[str, Any]:
        state["calls"] += 1
        if not state["up"]:
            raise ConnectionError("issuer down")
        return keys.jwks()

    cache = JwksCache(fetch, clock=lambda: now[0])
    assert asyncio.run(cache.get(keys.kid)) is not None
    state["up"] = False
    now[0] += 601  # the cache is stale and the issuer does not answer
    assert asyncio.run(cache.get(keys.kid)) is not None
    assert state["calls"] == 2
    now[0] += 5  # inside the 10 s guard: no new attempt
    assert asyncio.run(cache.get(keys.kid)) is not None
    assert state["calls"] == 2


def test_no_keys_at_all_is_503_not_401() -> None:
    async def fetch() -> dict[str, Any]:
        raise ConnectionError("issuer down")

    with pytest.raises(ProblemError) as e:
        asyncio.run(JwksCache(fetch).get("k1"))
    assert e.value.status == 503


def test_unknown_kid_refetches_at_most_every_ten_seconds(keys: Keys) -> None:
    now = [1000.0]
    calls = 0

    async def fetch() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return keys.jwks()

    cache = JwksCache(fetch, clock=lambda: now[0])
    asyncio.run(cache.get(keys.kid))
    for _ in range(5):
        with pytest.raises(ProblemError):
            asyncio.run(cache.get("forged"))
    assert calls == 1
    now[0] += 11
    with pytest.raises(ProblemError):
        asyncio.run(cache.get("forged"))
    assert calls == 2


def _transport(answers: dict[str, Any], seen: list[str]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        answer = answers[str(request.url)]
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer[0], json=answer[1])

    return httpx.MockTransport(handler)


def test_jwks_comes_from_the_first_url_that_answers(keys: Keys, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    answers: dict[str, Any] = {
        "http://one.test/jwks.json": httpx.ConnectError("down"),
        "http://two.test/jwks.json": (200, keys.jwks()),
    }
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=_transport(answers, seen), **kw))
    fetch = http_jwks_fetcher("http://one.test/jwks.json, http://two.test/jwks.json")
    assert asyncio.run(fetch()) == keys.jwks()
    assert seen == ["http://one.test/jwks.json", "http://two.test/jwks.json"]
    # The first answers: the second is not asked.
    seen.clear()
    answers["http://one.test/jwks.json"] = (200, keys.jwks())
    asyncio.run(fetch())
    assert seen == ["http://one.test/jwks.json"]
    # A 500 and a document that is no JWKS both count as no answer.
    answers["http://one.test/jwks.json"] = (500, {})
    answers["http://two.test/jwks.json"] = (200, {"not": "a jwks"})
    with pytest.raises(RuntimeError):
        asyncio.run(fetch())


def test_jwks_fetcher_needs_a_url() -> None:
    with pytest.raises(ValueError, match="at least one URL"):
        http_jwks_fetcher(" , ")


# ---- AUTH_MODE ----


def test_auth_mode_has_no_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AUTH_MODE", raising=False)
    with pytest.raises(RuntimeError, match="AUTH_MODE"):
        auth_mode()
    monkeypatch.setenv("AUTH_MODE", "production")
    with pytest.raises(RuntimeError, match="AUTH_MODE"):
        auth_mode()
    monkeypatch.setenv("AUTH_MODE", " Own ")
    assert auth_mode() == "own"
    monkeypatch.setenv("AUTH_MODE", "suite")
    assert auth_mode() == "suite"


class _Redis:
    def __init__(self) -> None:
        self.asked: list[tuple[str, ...]] = []

    async def exists(self, *keys: str) -> int:
        self.asked.append(keys)
        return 0


def test_the_revocation_list_is_read_in_own_mode_only(keys: Keys, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetch() -> dict[str, Any]:
        return keys.jwks()

    monkeypatch.setattr(auth, "http_jwks_fetcher", lambda urls: fetch)
    token = keys.token("USR1", "user", jti="J1", sid="S1", exp=int(time.time()) + 60)
    for mode, asked in (("own", [("revoked:jti:J1", "revoked:session:S1")]), ("suite", [])):
        monkeypatch.setenv("AUTH_MODE", mode)
        redis = _Redis()
        assert verify(build_verifier("http://x.test/jwks", issuer=ISSUER, redis=redis), token).sub == "USR1"
        assert redis.asked == asked
    monkeypatch.setenv("AUTH_MODE", "suite")
    assert verify(build_verifier("http://x.test/jwks", issuer=ISSUER), token).sub == "USR1"
