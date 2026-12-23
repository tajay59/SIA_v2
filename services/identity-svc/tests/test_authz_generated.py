"""Generated authz tests from tests/authz/matrix.yaml (TEST_STRATEGY §5), negative cases.

Auth runs before body validation, so 401/403 can be checked with dummy path ids and no body.
Allowed-role (2xx) and hidden (404) cases are covered by the functional tests with real data.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
import yaml

from identity_svc.main import BASE

from .conftest import Ctx

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tools" / "authz"))
from authz_cases import Case, cases_for, endpoints_for

SPEC = yaml.safe_load(
    (Path(__file__).resolve().parents[3] / "docs" / "api" / "identity.openapi.yaml").read_text(encoding="utf-8")
)
# Not served in this mode (404, test_suite_directory.py); their cases run in test_suite_contract.py.
SUITE_ONLY = {
    f"{method.upper()} {BASE}{path}"
    for path, item in SPEC["paths"].items()
    for method, op in item.items()
    if isinstance(op, dict) and op.get("x-auth-mode") == "suite"
}
CASES = [
    c
    for ep, row in endpoints_for(BASE).items()
    for c in cases_for(ep, row)
    if c.expect in (401, 403) and c.actor in ("anonymous", "user", "staff", "service") and ep not in SUITE_ONLY
]


def headers_for(ctx: Ctx, actor: str) -> dict[str, str]:
    if actor == "anonymous":
        return {}
    if actor == "service":
        return ctx.service_bearer("order")
    email = {"user": "u@met.bb", "staff": "s@cimh.edu.bb"}[actor]
    ctx.seed_account(email, role=actor)
    return ctx.bearer(email)


def test_generated_cases_exist() -> None:
    assert len(CASES) > 40


@pytest.mark.req("TR-AUTH-5")
@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_negative_authz(ctx: Ctx, case: Case) -> None:
    method, path = case.endpoint.split(" ", 1)
    path = re.sub(r"\{[^}]+\}", "X", path)
    r = ctx.client.request(method, path, headers={**headers_for(ctx, case.actor), "If-Match": "1"})
    assert r.status_code == case.expect, f"{case.id}: got {r.status_code} {r.text[:200]}"
