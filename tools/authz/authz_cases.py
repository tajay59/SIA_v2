"""Turn the authz matrix into concrete test cases (TEST_STRATEGY §5).

For each endpoint:
  1. anonymous -> 401 (or 2xx if public)
  2. each authenticated role not allowed -> 403
  3. allowed role on another user's / organisation's resource -> 404 (hidden)
  4. allowed role on own resource -> 2xx
  5. @cimh.edu.bb user on cart/request endpoints -> 403 CIMH_CANNOT_REQUEST

The rules hold in both sign-in modes (`AUTH_MODE`), with two exceptions a row can state:
  - `mode: own` or `mode: suite`: the operation exists in that mode only; in the other one every caller, whatever
    their role, gets 404. It repeats `x-auth-mode` in the OpenAPI file (check_matrix.py compares them).
  - `suite_auth: session-cookie`: in suite mode the operation works from the browser's session cookie and never
    from a token, so a call without that cookie and the app's own `Origin` is 403 CSRF_FAILED for everyone.

Services use `cases_for(...)` with pytest.mark.parametrize and supply fixtures that create
"own" and "other" resources; this module only decides who should get which status.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

import yaml

MATRIX = Path(__file__).resolve().parents[2] / "tests" / "authz" / "matrix.yaml"
Mode = Literal["own", "suite"]
MODES: tuple[Mode, ...] = ("own", "suite")
SESSION_COOKIE = "session-cookie"
AUTH_ROLES = ("user", "staff", "admin", "service")
SCOPED = {"self", "same_org", "requester"}


@dataclass(frozen=True)
class Case:
    endpoint: str
    actor: str  # anonymous | user | staff | admin | service | cimh_user
    target: str  # own | other | none
    expect: int | str  # status, or "2xx"
    code: str | None = None
    mode: Mode = "own"

    @property
    def id(self) -> str:
        suffix = " (suite)" if self.mode == "suite" else ""
        return f"{self.endpoint} [{self.actor}/{self.target}]{suffix}"

    @property
    def negative(self) -> bool:
        """A refusal that needs no data: no token, the wrong role, or an operation of the other mode."""
        return self.expect in (401, 403) or (self.expect == 404 and self.target == "none")


def load(path: Path = MATRIX) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data


def cases_for(endpoint: str, row: dict[str, Any], mode: Mode = "own") -> list[Case]:
    """The cases of one row for a deployment in `mode`."""
    everyone = ("anonymous", *AUTH_ROLES)
    if row.get("mode", mode) != mode:
        return [Case(endpoint, actor, "none", 404, mode=mode) for actor in everyone]
    if mode == "suite" and row.get("suite_auth") == SESSION_COOKIE:
        return [Case(endpoint, actor, "none", 403, "CSRF_FAILED", mode) for actor in everyone]
    return [replace(c, mode=mode) for c in _role_cases(endpoint, row)]


def _role_cases(endpoint: str, row: dict[str, Any]) -> list[Case]:
    roles = set(row["roles"])
    ownership = row["ownership"]
    out: list[Case] = []
    public = ownership == "public"

    out.append(Case(endpoint, "anonymous", "none", "2xx" if public else 401))
    for role in AUTH_ROLES:
        if public:
            continue
        if role not in roles:
            out.append(Case(endpoint, role, "none", 403))
            continue
        if ownership in SCOPED and role == "user":
            out.append(Case(endpoint, role, "own", "2xx"))
            out.append(Case(endpoint, role, "other", 404))
        else:
            out.append(Case(endpoint, role, "own" if ownership in SCOPED else "none", "2xx"))
    if row.get("cimh_forbidden"):
        out.append(Case(endpoint, "cimh_user", "none", 403, "CIMH_CANNOT_REQUEST"))
    return out


def all_cases(matrix: dict[str, Any] | None = None, modes: Sequence[Mode] = ("own",)) -> list[Case]:
    m = matrix or load()
    return [c for mode in modes for ep, row in m["endpoints"].items() for c in cases_for(ep, row, mode)]


def service_cases(service_base: str, modes: Sequence[Mode] = MODES) -> list[Case]:
    """Every case of one service's operations, in each of `modes`."""
    return [c for mode in modes for ep, row in endpoints_for(service_base).items() for c in cases_for(ep, row, mode)]


def endpoints_for(service_base: str, matrix: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    m = matrix or load()
    return {ep: row for ep, row in m["endpoints"].items() if ep.split(" ", 1)[1].startswith(service_base)}
