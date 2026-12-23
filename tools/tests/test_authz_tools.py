from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "authz"))
from authz_cases import MODES, all_cases, cases_for, load
from build_matrix import DEFAULT_SPECS, build, infer
from check_matrix import compare_modes, validate

EVERYONE = {"anonymous", "user", "staff", "admin", "service"}


def test_public_endpoint_cases() -> None:
    cases = cases_for("GET /x", {"roles": ["anonymous", "user", "staff", "admin"], "ownership": "public"})
    assert [(c.actor, c.expect) for c in cases] == [("anonymous", "2xx")]


def test_staff_endpoint_cases() -> None:
    got = {(c.actor, c.expect) for c in cases_for("GET /x", {"roles": ["staff", "admin"], "ownership": "staff"})}
    assert got == {("anonymous", 401), ("user", 403), ("service", 403), ("staff", "2xx"), ("admin", "2xx")}


def test_scoped_endpoint_has_hidden_case_and_cimh() -> None:
    row = {"roles": ["user"], "ownership": "self", "cimh_forbidden": True}
    cases = cases_for("POST /cart", row)
    assert any(c.actor == "user" and c.target == "other" and c.expect == 404 for c in cases)
    cimh = [c for c in cases if c.actor == "cimh_user"]
    assert cimh[0].expect == 403
    assert cimh[0].code == "CIMH_CANNOT_REQUEST"


def test_infer_rules() -> None:
    assert infer("inventory", "/units", {"summary": "x"})["roles"] == ["staff", "admin"]
    assert infer("identity", "/x", {"security": [], "summary": "y"})["ownership"] == "public"
    assert infer("identity", "/internal/t", {"summary": "z"})["roles"] == ["service"]
    assert infer("identity", "/a", {"summary": "Approve (admin)"})["roles"] == ["admin"]
    assert infer("orders", "/r", {"summary": "Accept (requester or admin) - X"})["ownership"] == "requester"
    assert infer("orders", "/r", {"summary": "Mystery"}).get("review") is True


def test_validate_flags_problems() -> None:
    bad = {"endpoints": {"GET /a": {"roles": ["wizard"], "ownership": "nope", "review": True}}}
    errors = validate(bad, allow_review=False)
    assert len(errors) == 3


def test_repo_matrix_is_clean() -> None:
    m = load()
    assert validate(m, allow_review=False) == []
    assert len(all_cases(m)) > len(m["endpoints"])


def test_an_operation_of_one_mode_is_hidden_from_everyone_in_the_other() -> None:
    row = {"roles": ["admin"], "ownership": "admin", "mode": "suite"}
    hidden = cases_for("GET /x", row, "own")
    assert {c.actor for c in hidden} == EVERYONE
    assert {(c.expect, c.mode) for c in hidden} == {(404, "own")}
    served = {(c.actor, c.expect) for c in cases_for("GET /x", row, "suite")}
    assert {("anonymous", 401), ("user", 403), ("staff", 403), ("admin", "2xx")} <= served


def test_a_row_without_a_mode_holds_in_both() -> None:
    row = {"roles": ["staff", "admin"], "ownership": "staff"}
    own, suite = (cases_for("GET /x", row, mode) for mode in MODES)
    assert [(c.actor, c.target, c.expect) for c in own] == [(c.actor, c.target, c.expect) for c in suite]
    assert {c.id for c in own}.isdisjoint(c.id for c in suite)


def test_a_cookie_based_operation_refuses_every_token_in_suite_mode() -> None:
    row = {"roles": ["user"], "ownership": "self", "suite_auth": "session-cookie"}
    suite = cases_for("POST /x", row, "suite")
    assert {c.actor for c in suite} == EVERYONE
    assert {(c.expect, c.code) for c in suite} == {(403, "CSRF_FAILED")}
    assert ("anonymous", 401) in {(c.actor, c.expect) for c in cases_for("POST /x", row)}


def test_the_matrix_says_the_same_about_modes_as_the_contract() -> None:
    m = load()
    assert compare_modes(m, DEFAULT_SPECS) == []
    assert {row.get("mode") for row in m["endpoints"].values()} == {None, "own", "suite"}
    ep = next(ep for ep, row in m["endpoints"].items() if row.get("mode") == "suite")
    changed = {**m, "endpoints": {**m["endpoints"], ep: {**m["endpoints"][ep], "mode": "own"}}}
    assert len(compare_modes(changed, DEFAULT_SPECS)) == 1
    # The generator puts it right and leaves what was reviewed by hand alone.
    assert build(DEFAULT_SPECS, changed)["endpoints"] == m["endpoints"]


def test_validate_flags_a_bad_mode() -> None:
    rows = {
        "GET /a": {"roles": ["user"], "ownership": "self", "mode": "both"},
        "GET /b": {"roles": ["user"], "ownership": "self", "suite_auth": "token"},
    }
    assert len(validate({"endpoints": rows}, allow_review=False)) == 2
