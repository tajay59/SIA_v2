"""The service's own token source comes from its settings: SERVICE_TOKEN_URL (never derived from IDENTITY_URL),
SERVICE_SECRET and the client id `stores-document`; without them the service does not start."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from cimh_common.clients import CLIENT_SCOPES
from document_svc.clients import HttpOrders
from document_svc.config import Settings
from document_svc.main import build_app

from .conftest import FakeClamd, MemoryPublisher, verifier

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
    assert tokens.client_id == "stores-document"
    assert set(tokens.scope.split()) == CLIENT_SCOPES["stores-document"]


def app(root: Path, **kw: Any) -> Any:
    return build_app(
        Settings(data_dir=str(root), **kw),
        token_verifier=verifier(),
        publisher=MemoryPublisher(),
        scanner=FakeClamd(),
        configure_logs=False,
    )


def test_the_order_client_gets_the_token_source_from_settings(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    configured(env)
    built = app(tmp_path, identity_url="http://identity:8000", order_url="http://order:8000")
    orders = built.state.documents.orders
    assert isinstance(orders, HttpOrders)
    check(orders.tokens)
    assert built.state.directory is not None  # emails come through the same client


def test_missing_settings_are_named(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="SERVICE_TOKEN_URL and SERVICE_SECRET"):
        app(tmp_path, identity_url="http://identity:8000", order_url="http://order:8000")
