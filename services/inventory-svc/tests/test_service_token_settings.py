"""The service's own token source comes from its settings: SERVICE_TOKEN_URL (never derived from IDENTITY_URL),
SERVICE_SECRET and the client id `stores-inventory`; without them the service does not start."""

from __future__ import annotations

from typing import Any

import fakeredis.aioredis
import pytest

from cimh_common.clients import CLIENT_SCOPES
from cimh_common.testing import AsyncMongoMock
from inventory_svc.config import Settings
from inventory_svc.documents import DocumentLabels
from inventory_svc.main import build_app
from inventory_svc.places import CatalogPlaces

from .conftest import verifier

ENV = ("SERVICE_TOKEN_URL", "SERVICE_SECRET", "SERVICE_SECRET_FILE", "SERVICE_CLIENT_ID", "SERVICE_SCOPES")


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ENV:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def configured(env: pytest.MonkeyPatch) -> None:
    env.setenv("SERVICE_TOKEN_URL", "https://signin.example/token")
    env.setenv("SERVICE_SECRET", "from-the-environment")


def check(tokens: Any) -> None:
    assert tokens.urls == ["https://signin.example/token"]
    assert tokens.client_id == "stores-inventory"
    assert set(tokens.scope.split()) == CLIENT_SCOPES["stores-inventory"]


def app(**kw: Any) -> Any:
    return build_app(
        Settings(**kw),
        db=AsyncMongoMock(),
        redis=fakeredis.aioredis.FakeRedis(),
        token_verifier=verifier(),
        configure_logs=False,
    )


def test_both_clients_share_one_token_source(env: pytest.MonkeyPatch) -> None:
    configured(env)
    service = app(catalog_url="http://catalog:8000", document_url="http://document:8000").state.inventory
    assert isinstance(service.places, CatalogPlaces)
    assert isinstance(service.label_pdfs, DocumentLabels)
    check(service.places.tokens)
    assert service.label_pdfs.tokens is service.places.tokens


def test_missing_settings_are_named(env: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="SERVICE_TOKEN_URL and SERVICE_SECRET"):
        app(catalog_url="http://catalog:8000")
    env.setenv("SERVICE_SECRET", "from-the-environment")  # the secret alone is not enough: no URL is guessed
    with pytest.raises(RuntimeError, match="SERVICE_TOKEN_URL"):
        app(catalog_url="http://catalog:8000", identity_url="http://identity:8000")
