"""The service's own token source comes from its settings: SERVICE_TOKEN_URL (never derived from IDENTITY_URL),
SERVICE_SECRET and the client id `stores-order`; without them the service does not start."""

from __future__ import annotations

from typing import Any

import fakeredis.aioredis
import pytest

from cimh_common.clients import CLIENT_SCOPES
from cimh_common.testing import AsyncMongoMock
from order_svc.clients import HttpDeps
from order_svc.config import Settings
from order_svc.main import build_app

from .conftest import verifier

URLS: dict[str, Any] = {
    "catalog_url": "http://catalog:8000",
    "identity_url": "http://identity:8000",
    "inventory_url": "http://inventory:8000",
}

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
    assert tokens.client_id == "stores-order"
    assert set(tokens.scope.split()) == CLIENT_SCOPES["stores-order"]


def app(**kw: Any) -> Any:
    return build_app(
        Settings(**kw),
        db=AsyncMongoMock(),
        redis=fakeredis.aioredis.FakeRedis(),
        token_verifier=verifier(),
        configure_logs=False,
    )


def test_the_http_clients_get_the_token_source_from_settings(env: pytest.MonkeyPatch) -> None:
    configured(env)
    deps = app(**URLS).state.orders.deps
    assert isinstance(deps, HttpDeps)
    check(deps.tokens)


def test_missing_settings_are_named(env: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="SERVICE_TOKEN_URL and SERVICE_SECRET"):
        app(**URLS)
    env.setenv("SERVICE_SECRET", "from-the-environment")  # the secret alone is not enough: no URL is guessed
    with pytest.raises(RuntimeError, match="SERVICE_TOKEN_URL"):
        app(**URLS)
