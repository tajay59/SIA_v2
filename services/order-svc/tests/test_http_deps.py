"""order-svc's HTTP calls (HttpDeps) carry its client-credentials token: one token for all three services,
the caller's own headers kept, a new token after a 401, failures as 503."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from typing import Any

import httpx
import pytest

from cimh_common.errors import ProblemError
from cimh_common.testing import GRANT_PATH, service_tokens
from order_svc.clients import HttpDeps


class Fake:
    def __init__(self, answers: dict[tuple[str, str], tuple[int, Any]]) -> None:
        self.answers = answers
        self.seen: list[httpx.Request] = []
        self.grants: list[bytes] = []
        self.reject_first = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == GRANT_PATH:
            self.grants.append(request.read())
            return httpx.Response(200, json={"access_token": f"T{len(self.grants)}", "expires_in": 900})
        self.seen.append(request)
        if self.reject_first and len(self.seen) == 1:
            return httpx.Response(401, json={"code": "TOKEN_EXPIRED"})
        status, body = self.answers.get((request.method, request.url.path), (404, {"code": "NOT_FOUND"}))
        return httpx.Response(status, json=body)


def deps(fake: Fake) -> HttpDeps:
    transport = httpx.MockTransport(fake)
    return HttpDeps(
        identity_url="http://identity:8000",
        catalog_url="http://catalog:8000",
        inventory_url="http://inventory:8000",
        tokens=service_tokens(transport, "order"),
        transport=transport,
    )


ANSWERS: dict[tuple[str, str], tuple[int, Any]] = {
    ("POST", "/api/catalog/v1/internal/products/summaries"): (200, {"items": [{"id": "P1"}]}),
    ("GET", "/api/catalog/v1/internal/fees"): (200, {"types": [{"name": "admin", "fee": "25.00"}]}),
    ("POST", "/api/inventory/v1/internal/availability"): (200, {"lines": [{"productId": "P1", "available": True}]}),
    ("POST", "/api/inventory/v1/internal/picks"): (200, {"unit": "P1_00000001"}),
    ("GET", "/api/identity/v1/internal/accounts/USR1"): (200, {"id": "USR1", "email": "u@met.bb"}),
}


def test_every_call_uses_the_one_cached_token() -> None:
    fake = Fake(ANSWERS)
    d = deps(fake)

    async def go() -> None:
        assert await d.products(["P1"]) == [{"id": "P1"}]
        assert await d.admin_fee() == Decimal("25.00")
        assert await d.availability([{"productId": "P1", "qty": 1}], "ORD1") == [{"productId": "P1", "available": True}]
        assert await d.pick("P1_00000001", "ORD1", "USRSTAFF", "key-0001") == {"unit": "P1_00000001"}
        assert await d.account("USR1") == {"id": "USR1", "email": "u@met.bb"}
        assert await d.account("USRNOPE") is None

    asyncio.run(go())
    assert len(fake.grants) == 1
    # It asks for exactly the scopes of the calls above.
    assert b"scope=accounts%3Aread+fees%3Aread+products%3Aread+stock%3Areserve" in fake.grants[0]
    assert {r.headers["authorization"] for r in fake.seen} == {"Bearer T1"}
    pick = next(r for r in fake.seen if r.url.path.endswith("/picks"))
    assert pick.headers["idempotency-key"] == "key-0001"
    assert json.loads(pick.content) == {"unit": "P1_00000001", "orderId": "ORD1", "pickedBy": "USRSTAFF"}


def test_a_401_is_retried_once_with_a_new_token() -> None:
    fake = Fake(ANSWERS)
    fake.reject_first = True
    assert asyncio.run(deps(fake).admin_fee()) == Decimal("25.00")
    assert [r.headers["authorization"] for r in fake.seen] == ["Bearer T1", "Bearer T2"]


def test_no_token_is_a_503() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid_client"})

    transport = httpx.MockTransport(refuse)
    d = HttpDeps(
        identity_url="http://identity:8000",
        catalog_url="http://catalog:8000",
        inventory_url="http://inventory:8000",
        tokens=service_tokens(transport, "order"),
        transport=transport,
    )
    with pytest.raises(ProblemError) as err:
        asyncio.run(d.admin_fee())
    assert (err.value.status, err.value.code) == (503, "DEPENDENCY_UNAVAILABLE")


def test_inventory_refusals_are_passed_on_and_other_failures_are_503() -> None:
    fake = Fake({
        ("POST", "/api/inventory/v1/internal/picks"): (409, {"code": "UNIT_NOT_RESERVED", "detail": "Not reserved"}),
        ("GET", "/api/catalog/v1/internal/fees"): (403, {"code": "FORBIDDEN"}),
    })  # fmt: skip
    d = deps(fake)
    with pytest.raises(ProblemError) as err:
        asyncio.run(d.pick("P1_00000001", "ORD1", "USRSTAFF", "key-0001"))
    assert (err.value.status, err.value.code) == (409, "UNIT_NOT_RESERVED")
    with pytest.raises(ProblemError) as err:
        asyncio.run(d.admin_fee())  # a missing scope would look like this: the call fails, nothing is guessed
    assert err.value.status == 503
