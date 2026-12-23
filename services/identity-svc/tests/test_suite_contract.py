"""`AUTH_MODE=suite` against the contract and the authz matrix.

- The generated negative authz cases (TEST_STRATEGY §5) with tokens of the suite's sign-in service, for every
  operation this mode serves; the operations of the other mode are 404 for everyone.
- Schemathesis over every identity operation on the suite-mode app: no 5xx, and every answer is one the
  contract documents (the operations of the other mode answer 404).
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from identity_svc.main import BASE

from .suite_ctx import SuiteCtx

schemathesis = pytest.importorskip("schemathesis")
from hypothesis import HealthCheck, settings  # noqa: E402
from schemathesis import checks  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tools" / "authz"))
from authz_cases import Case, service_cases  # noqa: E402

CONTRACT = Path(__file__).resolve().parents[3] / "docs" / "api" / "identity.openapi.yaml"
SPEC: dict[str, Any] = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))


def operations(mode: str) -> set[str]:
    """Matrix keys (`METHOD /api/identity/v1/path`) of the operations marked `x-auth-mode: <mode>`."""
    return {
        f"{method.upper()} {BASE}{path}"
        for path, item in SPEC["paths"].items()
        for method, op in item.items()
        if isinstance(op, dict) and op.get("x-auth-mode") == mode
    }


OWN_ONLY = operations("own")
SUITE_ONLY = operations("suite")


def _build() -> SuiteCtx:
    before = os.environ.get("AUTH_MODE")
    os.environ["AUTH_MODE"] = "suite"
    try:
        return SuiteCtx()
    finally:
        if before is None:
            del os.environ["AUTH_MODE"]
        else:
            os.environ["AUTH_MODE"] = before


CTX = _build()


@pytest.fixture(autouse=True)
def _suite_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "suite")


def test_the_contract_marks_each_mode() -> None:
    assert len(OWN_ONLY) == 23
    assert {f"GET {BASE}/auth/login", f"GET {BASE}/auth/callback"} <= SUITE_ONLY
    assert {f"POST {BASE}/auth/backchannel-logout", f"GET {BASE}/internal/session"} <= SUITE_ONLY
    assert f"GET {BASE}/admin/registrations" in SUITE_ONLY
    assert {f"GET {BASE}/auth/mobile/start", f"POST {BASE}/auth/mobile/exchange"} <= SUITE_ONLY
    assert len(SUITE_ONLY) == 10
    # An operation of one mode says what the other mode answers.
    for path, item in SPEC["paths"].items():
        for method, op in item.items():
            if isinstance(op, dict) and "x-auth-mode" in op:
                assert "404" in op["responses"], f"{method} {path}"


# ------------------------------------------------------------------------------------------- authz matrix

CASES = [c for c in service_cases(BASE, ("suite",)) if c.negative]


def headers_for(actor: str) -> dict[str, str]:
    if actor == "anonymous":
        return {}
    mint = CTX.provider.mint
    token = mint.token("service", "svc:order") if actor == "service" else mint.token(actor, f"sub-{actor}")
    return {"Authorization": f"Bearer {token}"}


def test_generated_cases_exist() -> None:
    assert len([c for c in CASES if c.expect != 404]) > 25
    hidden = [c for c in CASES if c.expect == 404]
    assert {c.endpoint for c in hidden} == OWN_ONLY
    assert len(hidden) == 23 * 5


@pytest.mark.req("TR-AUTH-5")
@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_negative_authz_with_the_sign_in_services_tokens(case: Case) -> None:
    method, path = case.endpoint.split(" ", 1)
    path = re.sub(r"\{[^}]+\}", "X", path)
    r = CTX.browser("shop", new=True).request(method, path, headers={**headers_for(case.actor), "If-Match": "1"})
    assert r.status_code == case.expect, f"{case.id}: got {r.status_code} {r.text[:200]}"
    if case.code:
        assert r.json()["code"] == case.code


# ------------------------------------------------------------------------------------------- schemathesis

schema = schemathesis.openapi.from_path(CONTRACT)
schema.app = CTX.app
_ERR = "./common.yaml#/components/responses/"


def _apply_implicit_responses(raw: dict[str, Any]) -> None:
    """API README §4 "Implicit responses" (the same list as test_contract_schemathesis.py)."""
    for item in raw["paths"].values():
        for method, op in item.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            extra = {"400": "BadRequest", "429": "TooManyRequests", "503": "Unavailable"}
            if op.get("security", raw.get("security")):
                extra.update({"401": "Unauthorized", "403": "Forbidden"})
            if op.get("requestBody") or op.get("parameters") or item.get("parameters"):
                extra["422"] = "Unprocessable"
            if any(str(p.get("$ref", "")).endswith("/IfMatch") for p in op.get("parameters", [])):
                extra["428"] = "PreconditionRequired"
            responses = op.setdefault("responses", {})
            for status, name in extra.items():
                responses.setdefault(status, {"$ref": _ERR + name})


_apply_implicit_responses(schema.raw_schema)

CHECKS = [
    checks.not_a_server_error,
    checks.status_code_conformance,
    checks.content_type_conformance,
    checks.response_schema_conformance,
    checks.response_headers_conformance,
    checks.negative_data_rejection,
    checks.ignored_auth,
]


@schema.parametrize()
@settings(max_examples=15, deadline=None, suppress_health_check=list(HealthCheck))
def test_identity_api_conforms_in_suite_mode(case: schemathesis.Case) -> None:
    # Redirects are answers here (to the sign-in service, or back into the app), not something to follow.
    case.call_and_validate(checks=CHECKS, allow_redirects=False)
