"""Generated authz tests for hello-svc from tests/authz/matrix.yaml (TEST_STRATEGY §5).

Every service copies this pattern: parametrize over `service_cases` for its base path (both sign-in modes) and
supply own/other resources through fixtures.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cimh_common.testing import TokenMint
from hello_svc.main import build_app

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tools" / "authz"))
from authz_cases import Case, service_cases

MINT = TokenMint()
CASES = service_cases("/api/hello/v1")


def _headers(actor: str) -> dict[str, str]:
    if actor == "anonymous":
        return {}
    role = "user" if actor == "cimh_user" else actor
    return MINT.bearer(role, "USR1")


@pytest.fixture(autouse=True)
def _mode(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The service runs in the sign-in mode of the case (set before `ctx` builds it)."""
    if "case" in request.fixturenames:
        monkeypatch.setenv("AUTH_MODE", request.getfixturevalue("case").mode)


@pytest.fixture(scope="module")
def client() -> TestClient:
    return TestClient(build_app(token_verifier=MINT.verifier(), readiness_checks={}, configure_logs=False))


def test_cases_were_generated() -> None:
    assert len(CASES) >= 9


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_authz(client: TestClient, case: Case) -> None:
    method, path = case.endpoint.split(" ", 1)
    r = client.request(method, path, headers=_headers(case.actor))
    if case.expect == "2xx":
        assert 200 <= r.status_code < 300, r.text
    else:
        assert r.status_code == case.expect, r.text
    if case.code:
        assert r.json().get("code") == case.code
