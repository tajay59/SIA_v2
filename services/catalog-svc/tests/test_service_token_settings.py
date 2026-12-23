"""The service's own token source comes from its settings: SERVICE_TOKEN_URL (never derived from IDENTITY_URL),
SERVICE_SECRET and the client id `stores-catalog`; without them it makes no account lookups (as before with no
secret)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from catalog_svc.config import Settings
from catalog_svc.main import build_app
from cimh_common.clients import CLIENT_SCOPES
from cimh_common.testing import AsyncMongoMock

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
    assert tokens.client_id == "stores-catalog"
    assert set(tokens.scope.split()) == CLIENT_SCOPES["stores-catalog"]


def app(root: Path, **kw: Any) -> Any:
    return build_app(
        Settings(media_root=str(root), **kw),
        db=AsyncMongoMock(),
        token_verifier=verifier(),
        configure_logs=False,
        create_view=False,
    )


def test_the_identity_client_gets_the_token_source_from_settings(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    configured(env)
    built = app(tmp_path, identity_url="http://identity:8000")
    lookup = built.state.catalog.lookup_account
    assert lookup is not None
    check(lookup.__self__.tokens)
    assert built.state.directory is not None


def test_without_them_there_are_no_account_lookups(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    built = app(tmp_path, identity_url="http://identity:8000")
    assert built.state.catalog.lookup_account is None
    env.setenv("SERVICE_SECRET", "from-the-environment")  # the secret alone is not enough: no URL is guessed
    assert app(tmp_path, identity_url="http://identity:8000").state.catalog.lookup_account is None
