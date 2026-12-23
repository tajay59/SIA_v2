"""Generated authz tests from tests/authz/matrix.yaml (TEST_STRATEGY §5), negative cases.

Auth runs before body validation, so 401/403 can be checked with dummy path ids and no body.
Allowed-role (2xx) and hidden (404) cases are covered by the functional tests with real data. An operation of the
other sign-in mode is 404 for everyone. `AUTH_MODE=suite` has the same tests in test_suite_contract.py.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

from identity_svc.main import BASE

from .conftest import Ctx

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tools" / "authz"))
from authz_cases import Case, service_cases

CASES = [c for c in service_cases(BASE, ("own",)) if c.negative]


def headers_for(ctx: Ctx, actor: str) -> dict[str, str]:
    if actor == "anonymous":
        return {}
    if actor == "service":
        return ctx.service_bearer("order")
    if actor == "admin":
        return ctx.admin()[1]
    email = {"user": "u@met.bb", "staff": "s@cimh.edu.bb"}[actor]
    ctx.seed_account(email, role=actor)
    return ctx.bearer(email)


def test_generated_cases_exist() -> None:
    assert len([c for c in CASES if c.expect != 404]) > 40
    # Every operation that only suite mode serves, for every kind of caller.
    assert len([c for c in CASES if c.expect == 404]) == 10 * 5


@pytest.mark.req("TR-AUTH-5")
@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_negative_authz(ctx: Ctx, case: Case) -> None:
    method, path = case.endpoint.split(" ", 1)
    path = re.sub(r"\{[^}]+\}", "X", path)
    r = ctx.client.request(method, path, headers={**headers_for(ctx, case.actor), "If-Match": "1"})
    assert r.status_code == case.expect, f"{case.id}: got {r.status_code} {r.text[:200]}"
