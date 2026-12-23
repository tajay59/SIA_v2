"""Service-to-service: the client-credentials token source and the scope check on internal endpoints."""

from __future__ import annotations

import asyncio
import base64
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from cimh_common import clients
from cimh_common.app import create_app
from cimh_common.auth import Principal, TokenVerifier, service_actor_id
from cimh_common.authz import require_scope
from cimh_common.clients import (
    ACCOUNTS_READ,
    CLIENT_SCOPES,
    FEES_READ,
    PLACES_WRITE,
    SCOPES,
    STOCK_RESERVE,
    ServiceTokens,
    TokenUnavailable,
    client_id_for,
    tokens_from_env,
)

from .conftest import Keys

TOKEN_URL = "http://signin.test/token"
API_URL = "http://catalog.test/api/catalog/v1/internal/fees"


class Issuer:
    """A token endpoint and one API behind a MockTransport. `tokens` are handed out in order."""

    def __init__(self, *, expires_in: int = 900, api_status: list[int] | None = None) -> None:
        self.expires_in = expires_in
        self.token_requests: list[httpx.Request] = []
        self.api_tokens: list[str] = []
        self.api_status = api_status or []
        self.token_status = 200
        self.token_body: Any = None
        self.fail_hosts: set[str] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host in self.fail_hosts:
            raise httpx.ConnectError("down", request=request)
        if request.url.path.endswith("/token"):
            self.token_requests.append(request)
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_client"})
            body = self.token_body or {
                "access_token": f"T{len(self.token_requests)}",
                "token_type": "Bearer",
                "expires_in": self.expires_in,
            }
            return httpx.Response(200, json=body)
        self.api_tokens.append(request.headers["authorization"])
        status = self.api_status.pop(0) if self.api_status else 200
        return httpx.Response(status, json={"ok": status == 200})

    def tokens(self, clock: Any = None, **kw: Any) -> ServiceTokens:
        kw.setdefault("client_id", "stores-order")
        kw.setdefault("client_secret", "s3cr3t")
        kw.setdefault("scopes", CLIENT_SCOPES["stores-order"])
        extra = {"clock": clock} if clock else {}
        return ServiceTokens(kw.pop("urls", TOKEN_URL), transport=httpx.MockTransport(self.handler), **extra, **kw)

    async def call(self, tokens: ServiceTokens) -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.handler)) as client:
            return await tokens.request(client, "GET", API_URL, headers={"X-Correlation-Id": "c1"})


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_the_table_is_least_privilege_and_names_only_known_scopes() -> None:
    assert set().union(*CLIENT_SCOPES.values()) == SCOPES  # every scope has a caller, none is invented
    assert set(CLIENT_SCOPES) == {
        client_id_for(n) for n in ("catalog", "document", "inventory", "notification", "order")
    }
    assert CLIENT_SCOPES["stores-catalog"] == {ACCOUNTS_READ}
    assert STOCK_RESERVE not in CLIENT_SCOPES["stores-inventory"]
    assert PLACES_WRITE not in CLIENT_SCOPES["stores-order"]
    assert all(" " not in s and s for s in SCOPES)


def test_token_request_is_a_client_credentials_grant() -> None:
    issuer = Issuer()
    tokens = issuer.tokens()
    assert asyncio.run(tokens.token()) == "T1"
    request = issuer.token_requests[0]
    assert request.method == "POST"
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
    assert form == {
        "grant_type": "client_credentials",
        "scope": " ".join(sorted(CLIENT_SCOPES["stores-order"])),
        "audience": "stores-svc",
    }
    scheme, value = request.headers["authorization"].split(" ")
    assert scheme == "Basic"
    assert base64.b64decode(value).decode() == "stores-order:s3cr3t"  # the secret is never in the body


def test_client_credentials_are_form_encoded_before_basic() -> None:
    issuer = Issuer()
    asyncio.run(issuer.tokens(client_id="stores order", client_secret="p+s%:w d").token())
    value = issuer.token_requests[0].headers["authorization"].split(" ")[1]
    assert base64.b64decode(value).decode() == "stores+order:p%2Bs%25%3Aw+d"  # RFC 6749 §2.3.1


def test_no_audience_parameter_when_configured_off() -> None:
    issuer = Issuer()
    asyncio.run(issuer.tokens(audience=None).token())
    assert "audience" not in parse_qs(issuer.token_requests[0].content.decode())


def test_token_is_cached_until_shortly_before_expiry() -> None:
    issuer, clock = Issuer(expires_in=900), Clock()
    tokens = issuer.tokens(clock)

    async def run() -> None:
        assert await tokens.token() == "T1"
        clock.now += 839  # 61 s left: still the same token
        assert await tokens.token() == "T1"
        assert (await tokens.headers()) == {"Authorization": "Bearer T1"}
        clock.now += 2  # inside the 60 s margin: a new one
        assert await tokens.token() == "T2"

    asyncio.run(run())
    assert len(issuer.token_requests) == 2


def test_a_short_lived_token_is_used_for_half_its_life() -> None:
    issuer, clock = Issuer(expires_in=40), Clock()
    tokens = issuer.tokens(clock)

    async def run() -> None:
        await tokens.token()
        clock.now += 19
        assert await tokens.token() == "T1"
        clock.now += 2
        assert await tokens.token() == "T2"

    asyncio.run(run())


def test_concurrent_callers_fetch_one_token() -> None:
    issuer = Issuer()
    tokens = issuer.tokens()

    async def run() -> list[str]:
        return list(await asyncio.gather(*(tokens.token() for _ in range(8))))

    assert set(asyncio.run(run())) == {"T1"}
    assert len(issuer.token_requests) == 1


def test_request_sends_the_token_and_keeps_the_callers_headers() -> None:
    issuer = Issuer()
    tokens = issuer.tokens()

    async def run() -> httpx.Response:
        await issuer.call(tokens)
        return await issuer.call(tokens)

    r = asyncio.run(run())
    assert r.status_code == 200
    assert r.request.headers["x-correlation-id"] == "c1"
    assert issuer.api_tokens == ["Bearer T1", "Bearer T1"]
    assert len(issuer.token_requests) == 1


def test_a_401_gets_one_retry_with_a_new_token() -> None:
    issuer = Issuer(api_status=[401])
    tokens = issuer.tokens()
    r = asyncio.run(issuer.call(tokens))
    assert r.status_code == 200
    assert issuer.api_tokens == ["Bearer T1", "Bearer T2"]
    assert asyncio.run(tokens.token()) == "T2"  # the new token is the cached one


def test_a_second_401_is_returned_not_retried_again() -> None:
    issuer = Issuer(api_status=[401, 401, 401])
    r = asyncio.run(issuer.call(issuer.tokens()))
    assert r.status_code == 401
    assert len(issuer.api_tokens) == 2
    assert len(issuer.token_requests) == 2


def test_a_403_is_not_retried() -> None:
    issuer = Issuer(api_status=[403])
    r = asyncio.run(issuer.call(issuer.tokens()))
    assert r.status_code == 403
    assert len(issuer.token_requests) == 1


def test_forget_only_drops_the_named_token() -> None:
    issuer = Issuer()
    tokens = issuer.tokens()

    async def run() -> None:
        await tokens.token()
        tokens.forget("an older token")
        assert await tokens.token() == "T1"
        tokens.forget()
        assert await tokens.token() == "T2"

    asyncio.run(run())


def test_refused_client_is_an_http_error_and_no_other_url_is_tried() -> None:
    issuer = Issuer()
    issuer.token_status = 401
    tokens = issuer.tokens(urls="http://one.test/token, http://two.test/token")
    with pytest.raises(TokenUnavailable, match="refused client stores-order: 401 invalid_client") as e:
        asyncio.run(tokens.token())
    assert isinstance(e.value, httpx.HTTPError)  # callers map it to 503 like any failed call
    assert "s3cr3t" not in str(e.value)
    assert len(issuer.token_requests) == 1


def test_second_url_when_the_first_is_down_or_failing() -> None:
    issuer = Issuer()
    issuer.fail_hosts = {"one.test"}
    tokens = issuer.tokens(urls=["http://one.test/token", "http://two.test/token"])
    assert asyncio.run(tokens.token()) == "T1"
    assert issuer.token_requests[0].url.host == "two.test"


def test_no_endpoint_answers() -> None:
    issuer = Issuer()
    issuer.fail_hosts = {"signin.test"}
    with pytest.raises(TokenUnavailable, match="no token endpoint answered"):
        asyncio.run(issuer.tokens().token())
    issuer.fail_hosts = set()
    issuer.token_status = 503
    with pytest.raises(TokenUnavailable):
        asyncio.run(issuer.tokens().token())


@pytest.mark.parametrize("body", [{"token_type": "Bearer"}, {"access_token": ""}, {"access_token": 5}, ["x"]])
def test_malformed_token_answer(body: Any) -> None:
    issuer = Issuer()
    issuer.token_body = body
    with pytest.raises(TokenUnavailable):
        asyncio.run(issuer.tokens().token())


def test_constructor_refuses_missing_settings() -> None:
    with pytest.raises(ValueError, match="token URL"):
        ServiceTokens(" , ", client_id="stores-order", client_secret="x", scopes=[])
    with pytest.raises(ValueError, match="client id"):
        ServiceTokens(TOKEN_URL, client_id="stores-order", client_secret="", scopes=[])


def test_tokens_from_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    for name in ("SERVICE_TOKEN_URL", "SERVICE_SECRET", "SERVICE_SECRET_FILE", "SERVICE_CLIENT_ID", "SERVICE_SCOPES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("SERVICE_TOKEN_AUDIENCE", raising=False)
    assert tokens_from_env("order") is None
    monkeypatch.setenv("SERVICE_TOKEN_URL", "http://a.test/token,http://b.test/token")
    assert tokens_from_env("order") is None  # no secret
    secret = tmp_path / "secret"
    secret.write_text("from-a-file\n", encoding="utf-8")
    monkeypatch.setenv("SERVICE_SECRET_FILE", str(secret))
    tokens = tokens_from_env("order")
    assert tokens is not None
    assert tokens.urls == ["http://a.test/token", "http://b.test/token"]
    assert (tokens.client_id, tokens.audience) == ("stores-order", "stores-svc")
    assert set(tokens.scope.split()) == CLIENT_SCOPES["stores-order"]

    monkeypatch.setenv("SERVICE_CLIENT_ID", "another-client")
    monkeypatch.setenv("SERVICE_SCOPES", "fees:read accounts:read")
    monkeypatch.setenv("SERVICE_TOKEN_AUDIENCE", "")
    tokens = tokens_from_env("order")
    assert tokens is not None
    assert (tokens.client_id, tokens.scope, tokens.audience) == ("another-client", "accounts:read fees:read", None)


# ---------------------------------------------------------------- the check on internal endpoints


MAY_READ_FEES = require_scope(FEES_READ)


def app_with(keys: Keys, verifier: TokenVerifier) -> FastAPI:
    app = create_app("t", token_verifier=verifier, configure_logs=False)

    @app.get("/internal/fees")
    async def fees(me: Principal = Depends(MAY_READ_FEES)) -> dict[str, Any]:
        return {"sub": me.sub, "client": me.client_id, "scopes": sorted(me.scopes)}

    return app


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_scope_allows_and_denies(keys: Keys, verifier: TokenVerifier) -> None:
    c = TestClient(app_with(keys, verifier))
    ok = c.get("/internal/fees", headers=bearer(keys.token("svc:order", "service")))
    assert ok.status_code == 200
    assert ok.json() == {"sub": "svc:order", "client": "stores-order", "scopes": sorted(CLIENT_SCOPES["stores-order"])}
    # Another service: a valid service token without the scope.
    assert c.get("/internal/fees", headers=bearer(keys.token("svc:inventory", "service"))).status_code == 403
    # The scope decides, not the name: order's name without the scope is refused, any client with it is admitted.
    assert c.get("/internal/fees", headers=bearer(keys.token("svc:order", "service", scope=""))).status_code == 403
    other = c.get("/internal/fees", headers=bearer(keys.token("billing-export", "service", scope="x fees:read")))
    assert other.status_code == 200
    assert other.json()["sub"] == "svc:billing-export"
    # A longer scope name that only contains the wanted one is not it.
    assert c.get("/internal/fees", headers=bearer(keys.token("c", "service", scope="fees:reader"))).status_code == 403


def test_people_never_pass_a_scope_check(keys: Keys, verifier: TokenVerifier) -> None:
    c = TestClient(app_with(keys, verifier))
    assert c.get("/internal/fees").status_code == 401
    for role in ("user", "staff", "admin"):
        # Even with a `scope` claim on the token: a person's audience never gives the service role.
        r = c.get("/internal/fees", headers=bearer(keys.token("USR1", role, scope=FEES_READ)))
        assert r.status_code == 403


def test_service_token_scope_claim(keys: Keys, verifier: TokenVerifier) -> None:
    async def verify(token: str) -> Principal:
        return await verifier.verify(token)

    claims = keys.claims("service", "svc:order")
    assert claims["sub"] == "stores-order"
    del claims["scope"]  # no scope claim: a service that may call nothing
    p = asyncio.run(verify(keys.sign(claims)))
    assert (p.role, p.sub, p.client_id, p.scopes) == ("service", "svc:order", "stores-order", frozenset())
    claims["scope"] = ["fees:read"]  # a list is not the sign-in service's shape
    from cimh_common.errors import ProblemError

    with pytest.raises(ProblemError) as e:
        asyncio.run(verify(keys.sign(claims)))
    assert e.value.status == 401
    person = asyncio.run(verify(keys.token("USR1", "user", scope="fees:read")))
    assert (person.scopes, person.client_id) == (frozenset(), None)


def test_service_actor_id() -> None:
    assert service_actor_id("stores-order") == "svc:order"
    assert service_actor_id("mms") == "svc:mms"


def test_require_scope_needs_a_scope() -> None:
    with pytest.raises(ValueError, match="scope"):
        require_scope("")
    assert clients.EXPIRY_MARGIN_SECONDS == 60
