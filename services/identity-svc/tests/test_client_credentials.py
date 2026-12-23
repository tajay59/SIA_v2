"""The stand-in token endpoint (`AUTH_MODE=own`): OAuth client credentials in the sign-in service's shape."""

from __future__ import annotations

import asyncio
import base64

import httpx
import jwt
import pytest

from cimh_common.clients import (
    ACCOUNTS_READ,
    CLIENT_SCOPES,
    CODES_CLAIM,
    STOCK_RESERVE,
    ServiceTokens,
    TokenUnavailable,
)

from .conftest import GOOD_PW, Ctx

TOKEN = "/internal/token"
GRANT = {"grant_type": "client_credentials"}


def claims_of(token: str) -> dict[str, object]:
    return dict(jwt.decode(token, options={"verify_signature": False}))


def test_token_for_all_the_clients_scopes(ctx: Ctx) -> None:
    r = ctx.client_token("order")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert set(body) == {"access_token", "token_type", "expires_in", "scope"}
    assert (body["token_type"], body["expires_in"]) == ("Bearer", 900)
    assert set(body["scope"].split()) == CLIENT_SCOPES["stores-order"]

    claims = claims_of(body["access_token"])
    assert set(claims) == {"iss", "sub", "aud", "roles", "scope", "jti", "iat", "exp"}  # no sid, no org, no email
    assert (claims["sub"], claims["aud"], claims["roles"]) == ("stores-order", "stores-svc", ["service"])
    assert claims["scope"] == body["scope"]
    assert int(str(claims["exp"])) - int(str(claims["iat"])) == 900
    header = jwt.get_unverified_header(body["access_token"])
    assert (header["alg"], header["typ"]) == ("ES256", "at+jwt")

    p = asyncio.run(ctx.app.state.token_verifier.verify(body["access_token"]))
    assert (p.role, p.sub, p.client_id) == ("service", "svc:order", "stores-order")
    assert p.scopes == CLIENT_SCOPES["stores-order"]


def test_a_narrower_scope_can_be_asked_for(ctx: Ctx) -> None:
    r = ctx.client_token("notification", scope=CODES_CLAIM, audience="stores-svc")
    assert r.status_code == 200
    assert r.json()["scope"] == CODES_CLAIM
    assert claims_of(r.json()["access_token"])["scope"] == CODES_CLAIM
    # That token reads codes but not accounts, though the client holds both scopes.
    headers = {"Authorization": "Bearer " + r.json()["access_token"]}
    assert ctx.client.get(ctx.url("/internal/accounts/USRX"), headers=headers).status_code == 403
    assert ctx.client.get(ctx.url("/internal/codes/TMPX"), headers=headers).status_code == 404


def test_credentials_in_the_form_work_too(ctx: Ctx) -> None:
    form = {**GRANT, "client_id": "stores-order", "client_secret": "o-secret", "scope": ACCOUNTS_READ}
    r = ctx.client.post(ctx.url(TOKEN), data=form)
    assert r.status_code == 200
    assert r.json()["scope"] == ACCOUNTS_READ


def refused(r: object, status: int, error: str) -> None:
    assert r.status_code == status, r.text  # type: ignore[attr-defined]
    assert r.json()["error"] == error  # type: ignore[attr-defined]
    assert r.headers["cache-control"] == "no-store"  # type: ignore[attr-defined]


def test_wrong_secret_and_unknown_clients(ctx: Ctx) -> None:
    r = ctx.client_token("order", "wrong")
    refused(r, 401, "invalid_client")
    assert r.headers["www-authenticate"].startswith("Basic")
    refused(ctx.client_token("order", ""), 401, "invalid_client")
    refused(ctx.client_token("order", "n-secret"), 401, "invalid_client")  # another client's secret
    refused(ctx.client_token("catalog", "x"), 401, "invalid_client")  # a known client with no secret configured
    refused(ctx.client_token("media", "x"), 401, "invalid_client")  # not a client at all
    # The old names are not client ids, and no credentials at all is the same answer.
    refused(ctx.client.post(ctx.url(TOKEN), data=GRANT, auth=("order", "o-secret")), 401, "invalid_client")
    refused(ctx.client.post(ctx.url(TOKEN), data=GRANT, auth=("svc:order", "o-secret")), 401, "invalid_client")
    refused(ctx.client.post(ctx.url(TOKEN), data=GRANT), 401, "invalid_client")


def test_malformed_basic_credentials(ctx: Ctx) -> None:
    for value in (
        "Basic !!!",
        "Basic " + base64.b64encode(b"no-colon").decode(),
        "Basic " + base64.b64encode(b"\xff\xfe:x").decode(),
    ):
        r = ctx.client.post(ctx.url(TOKEN), data=GRANT, headers={"Authorization": value})
        refused(r, 401, "invalid_client")


def test_a_scope_the_client_does_not_hold_is_refused(ctx: Ctx) -> None:
    refused(ctx.client_token("order", scope=CODES_CLAIM), 400, "invalid_scope")
    refused(ctx.client_token("order", scope=f"{ACCOUNTS_READ} {CODES_CLAIM}"), 400, "invalid_scope")
    refused(ctx.client_token("notification", scope=STOCK_RESERVE), 400, "invalid_scope")
    refused(ctx.client_token("order", scope="no-such-scope"), 400, "invalid_scope")


def test_only_the_services_audience(ctx: Ctx) -> None:
    for audience in ("sia", "stores", "auth"):
        refused(ctx.client_token("order", audience=audience), 400, "invalid_target")


def test_other_grants_and_bad_requests(ctx: Ctx) -> None:
    auth = ("stores-order", "o-secret")
    url = ctx.url(TOKEN)
    refused(ctx.client.post(url, data={"grant_type": "password"}, auth=auth), 400, "unsupported_grant_type")
    refused(ctx.client.post(url, data={"grant_type": "refresh_token"}, auth=auth), 400, "unsupported_grant_type")
    refused(ctx.client.post(url, data={"scope": ACCOUNTS_READ}, auth=auth), 400, "invalid_request")
    refused(ctx.client.post(url, auth=auth), 400, "invalid_request")  # no body
    refused(ctx.client.post(url, json={"grant_type": "client_credentials"}, auth=auth), 400, "invalid_request")
    refused(ctx.client.post(url, content=b"\xff\xfe=1", auth=auth), 400, "invalid_request")
    repeated = b"grant_type=client_credentials&grant_type=client_credentials"
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    refused(ctx.client.post(url, content=repeated, auth=auth, headers=form), 400, "invalid_request")
    huge = b"grant_type=client_credentials&scope=" + b"a" * 9000
    refused(ctx.client.post(url, content=huge, auth=auth, headers=form), 400, "invalid_request")


def test_the_old_endpoint_is_gone(ctx: Ctx) -> None:
    r = ctx.client.post(ctx.url("/internal/service-token"), json={"service": "order", "secret": "o-secret"})
    assert r.status_code == 404


def test_internal_endpoints_check_the_scope(ctx: Ctx) -> None:
    ctx.seed_account("u@met.bb")
    acc = ctx.account("u@met.bb")
    accounts = ctx.url(f"/internal/accounts/{acc['id']}")
    codes = ctx.url("/internal/codes/TMPX")
    order, notification = ctx.service_bearer("order"), ctx.service_bearer("notification")
    assert ctx.client.get(accounts, headers=order).status_code == 200
    assert ctx.client.get(accounts, headers=notification).status_code == 200
    assert ctx.client.get(codes, headers=order).status_code == 403  # order holds no codes:claim
    assert ctx.client.get(codes, headers=notification).status_code == 404  # allowed; no such code
    # A person's token never reaches them, nor does no token.
    assert ctx.client.get(accounts, headers=ctx.bearer("u@met.bb")).status_code == 403
    assert ctx.client.get(codes, headers=ctx.bearer("u@met.bb")).status_code == 403
    assert ctx.client.get(accounts).status_code == 401


def test_the_stand_in_exists_in_own_mode_only(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx.seed_account("u@met.bb")
    account = ctx.url(f"/internal/accounts/{ctx.account('u@met.bb')['id']}")
    order, notification = ctx.service_bearer("order"), ctx.service_bearer("notification")
    monkeypatch.setenv("AUTH_MODE", "suite")
    assert ctx.client_token("order").status_code == 404
    # 404 before the scope check: order (no codes:claim) is not told 403, there is no such endpoint.
    assert ctx.client.get(ctx.url("/internal/codes/TMPX"), headers=order).status_code == 404
    assert ctx.client.get(ctx.url("/internal/codes/TMPX"), headers=notification).status_code == 404
    # The accounts directory is not part of the stand-in: it stays.
    assert ctx.client.get(account, headers=notification).status_code == 200
    monkeypatch.setenv("AUTH_MODE", "own")
    assert ctx.client_token("order").status_code == 200


def test_a_service_token_is_never_a_person(ctx: Ctx) -> None:
    headers = ctx.service_bearer("order")
    assert ctx.client.get(ctx.url("/me"), headers=headers).status_code == 403
    assert ctx.client.get(ctx.url("/admin/accounts"), headers=headers).status_code == 403
    # And a person's password is not a client secret.
    ctx.seed_account("p@met.bb")
    r = ctx.client.post(ctx.url(TOKEN), data=GRANT, auth=("p@met.bb", GOOD_PW))
    refused(r, 401, "invalid_client")


# ---------------------------------------------------------------- the real client against the stand-in


def through(ctx: Ctx) -> httpx.MockTransport:
    """An httpx transport that hands every request to this identity-svc app, bytes and headers unchanged."""

    def forward(request: httpx.Request) -> httpx.Response:
        r = ctx.client.request(request.method, str(request.url), content=request.content, headers=request.headers)
        return httpx.Response(r.status_code, headers={"content-type": r.headers["content-type"]}, content=r.content)

    return httpx.MockTransport(forward)


def service_tokens(ctx: Ctx, service: str, secret: str, **kw: object) -> ServiceTokens:
    kw.setdefault("scopes", CLIENT_SCOPES[f"stores-{service}"])
    return ServiceTokens(
        "https://testserver" + ctx.url(TOKEN),
        client_id=f"stores-{service}",
        client_secret=secret,
        transport=through(ctx),
        **kw,  # type: ignore[arg-type]
    )


def test_py_commons_client_gets_a_token_here_and_calls_with_it(ctx: Ctx) -> None:
    ctx.seed_account("u@met.bb")
    account = "https://testserver" + ctx.url(f"/internal/accounts/{ctx.account('u@met.bb')['id']}")
    code = "https://testserver" + ctx.url("/internal/codes/TMPX")

    async def go(tokens: ServiceTokens) -> tuple[int, int]:
        async with httpx.AsyncClient(transport=through(ctx)) as client:
            a = await tokens.request(client, "GET", account)
            c = await tokens.request(client, "GET", code)
            return a.status_code, c.status_code

    # order: holds accounts:read, not codes:claim. notification: both (the code does not exist: 404).
    assert asyncio.run(go(service_tokens(ctx, "order", "o-secret"))) == (200, 403)
    assert asyncio.run(go(service_tokens(ctx, "notification", "n-secret"))) == (200, 404)
    # A narrower request gives a narrower token.
    assert asyncio.run(go(service_tokens(ctx, "notification", "n-secret", scopes=[CODES_CLAIM]))) == (403, 404)


def test_py_commons_client_is_refused_with_a_wrong_secret_or_scope(ctx: Ctx) -> None:
    with pytest.raises(TokenUnavailable, match="401 invalid_client"):
        asyncio.run(service_tokens(ctx, "order", "wrong").token())
    with pytest.raises(TokenUnavailable, match="400 invalid_scope"):
        asyncio.run(service_tokens(ctx, "order", "o-secret", scopes=[CODES_CLAIM]).token())
    with pytest.raises(TokenUnavailable, match="400 invalid_target"):
        asyncio.run(service_tokens(ctx, "order", "o-secret", audience="sia").token())


def test_a_secret_with_reserved_characters_round_trips() -> None:
    import fakeredis.aioredis
    from fastapi.testclient import TestClient

    from cimh_common.testing import AsyncMongoMock
    from identity_svc.config import Settings
    from identity_svc.main import build_app

    odd = "p+s%:w d/é"
    ctx = Ctx()
    app = build_app(
        Settings(service_secrets={"order": odd}, cookie_secure=True),
        db=AsyncMongoMock(),
        redis=fakeredis.aioredis.FakeRedis(),
        configure_logs=False,
    )
    ctx.app, ctx.client = app, TestClient(app, base_url="https://testserver")
    assert asyncio.run(service_tokens(ctx, "order", odd).token())
