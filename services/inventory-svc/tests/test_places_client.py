"""catalog-svc places client: service token from identity (cached), filters, errors -> 503."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from cimh_common.errors import ProblemError
from cimh_common.testing import GRANT_PATH, service_tokens
from inventory_svc.places import CatalogPlaces


def test_list_and_put_with_a_cached_service_token() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.url.path == GRANT_PATH:
            assert b"grant_type=client_credentials" in request.read()
            return httpx.Response(200, json={"access_token": "T", "expires_in": 300})
        assert request.headers["Authorization"] == "Bearer T"
        if request.method == "GET":
            assert dict(request.url.params) == {"kind": "shelf", "barcode": "SHEL1"}
            return httpx.Response(200, json={"items": [{"kind": "shelf", "barcode": "SHEL1"}]})
        return httpx.Response(200, json=json.loads(request.read()))

    transport = httpx.MockTransport(handler)
    places = CatalogPlaces("http://catalog:8000/", service_tokens(transport, "inventory"), transport=transport)

    async def run() -> None:
        assert await places.list(kind="shelf", barcode="SHEL1") == [{"kind": "shelf", "barcode": "SHEL1"}]
        assert (await places.put({"kind": "site", "barcode": "SITE1"}))["barcode"] == "SITE1"

    asyncio.run(run())
    assert calls == [
        "POST /token",
        "GET /api/catalog/v1/internal/places",
        "PUT /api/catalog/v1/internal/places",
    ]


def test_catalog_failure_is_a_503() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == GRANT_PATH:
            return httpx.Response(200, json={"access_token": "T"})
        return httpx.Response(500)

    transport = httpx.MockTransport(handler)
    places = CatalogPlaces("http://catalog:8000", service_tokens(transport, "inventory"), transport=transport)
    with pytest.raises(ProblemError) as err:
        asyncio.run(places.list(kind="site"))
    assert err.value.status == 503
    assert err.value.code == "DEPENDENCY_UNAVAILABLE"


def test_product_summaries() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == GRANT_PATH:
            return httpx.Response(200, json={"access_token": "T"})
        assert request.url.path == "/api/catalog/v1/internal/products/summaries"
        assert json.loads(request.read()) == {"ids": ["P1"]}
        return httpx.Response(200, json={"items": [{"id": "P1", "name": "Gauge"}]})

    transport = httpx.MockTransport(handler)
    client = CatalogPlaces("http://catalog:8000", service_tokens(transport, "inventory"), transport=transport)
    assert asyncio.run(client.products(["P1"])) == [{"id": "P1", "name": "Gauge"}]
