"""`AUTH_MODE=suite`: decisions on sign-ups (`registrations.py`) against a stand-in for the sign-in service."""

from __future__ import annotations

import inspect
import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from jsonschema import Draft202012Validator
from pymongo.errors import PyMongoError

from identity_svc.main import BASE
from identity_svc.registrations import APPS, ROLES
from identity_svc.suite_api import REGISTRATIONS_APPROVE, SuiteApi

from .suite_ctx import SuiteCtx, person
from .suite_registrations import CONTRACT, StandInRegistrations

ADMIN = "22222222-2222-4222-8222-222222222222"
NEW = "33333333-3333-4333-8333-333333333333"
OTHER = "44444444-4444-4444-8444-444444444444"
ORG = "55555555-5555-4555-8555-555555555555"
API = Path(__file__).resolve().parents[3] / "docs" / "api"
SPEC: dict[str, Any] = yaml.safe_load((API / "identity.openapi.yaml").read_text(encoding="utf-8"))
PROBLEM: dict[str, Any] = yaml.safe_load((API / "common.yaml").read_text(encoding="utf-8"))["components"]["schemas"][
    "Problem"
]


class Desk:
    """An administrator at SIA's list of sign-ups."""

    def __init__(self) -> None:
        self.signin = StandInRegistrations({ADMIN})
        self.ctx = SuiteCtx(internal=self.signin)
        self.db = self.ctx.db

    def bearer(self, role: str = "admin", sub: str = ADMIN) -> dict[str, str]:
        return {"Authorization": "Bearer " + self.ctx.provider.mint.token(role, sub)}

    def list(self, **kw: Any) -> Any:
        return self.ctx.browser("sia", new=True).get(self.ctx.url("/admin/registrations"), headers=self.bearer(**kw))

    def decide(self, what: str, body: dict[str, Any], who: str = NEW, **kw: Any) -> Any:
        r = self.ctx.browser("sia", new=True).post(
            self.ctx.url(f"/admin/registrations/{who}/{what}"), headers=self.bearer(**kw), json=body
        )
        if r.status_code >= 400:
            assert r.headers["content-type"] == "application/problem+json"
            schema = {k: v for k, v in PROBLEM.items() if k != "example"}
            Draft202012Validator(schema).validate(r.json())
        return r

    def org(self, org_id: str = ORG, name: str = "Met Office", **fields: Any) -> None:
        now = datetime.now(UTC)
        doc = {"id": org_id, "name": name, "nameKey": name.lower(), "country": "BB", "active": True, "aliases": [],
               "emailDomains": [], "createdAt": now, "updatedAt": now, "version": 1, **fields}  # fmt: skip
        self.ctx.run(self.db["organisations"].insert_one(doc))

    def orgs(self) -> dict[str, dict[str, Any]]:
        return {o["id"]: o for o in self.ctx.docs("organisations")}

    def sent(self) -> list[tuple[str, dict[str, Any]]]:
        return self.signin.calls


@pytest.fixture
def desk(monkeypatch: pytest.MonkeyPatch) -> Iterator[Desk]:
    monkeypatch.setenv("AUTH_MODE", "suite")
    d = Desk()
    d.signin.add(NEW)
    d.signin.organisations[ORG] = "Met Office"
    d.ctx.run(d.db["organisations"].create_index("nameKey", unique=True))
    yield d
    d.ctx.loop.close()


def answer_schema(path: str, method: str) -> dict[str, Any]:
    schema = SPEC["paths"][path][method]["responses"]["200"]["content"]["application/json"]["schema"]
    return {**schema, "components": {"schemas": SPEC["components"]["schemas"]}}


# ------------------------------------------------------------------------------------------- the list


def test_the_list_shows_who_waits_oldest_first(desk: Desk) -> None:
    desk.signin.add(
        OTHER,
        email="old@met.example",
        name="Olu van Dam",
        given_name="Olu",
        family_name="van Dam",
        requested_org="Met Office",
        country="BB",
        department="Climate",
        phone="+1 246",
        signup_client="sia",
        created_at="2026-12-19T10:00:00Z",
    )
    r = desk.list()
    assert r.status_code == 200, r.text
    assert r.json()["items"] == [
        {
            "id": OTHER,
            "firstname": "Olu",
            "lastname": "van Dam",
            "email": "old@met.example",
            "organisationText": "Met Office",
            "country": "BB",
            "department": "Climate",
            "phone": "+1 246",
            "app": "sia",
            "createdAt": "2026-12-19T10:00:00Z",
        },
        {
            "id": NEW,
            "firstname": "Nia",
            "lastname": "New",
            "email": "new@met.example",
            "organisationText": None,
            "country": None,
            "department": None,
            "phone": None,
            "app": "stores",
            "createdAt": "2026-12-20T10:00:00Z",
        },
    ]
    Draft202012Validator(answer_schema("/admin/registrations", "get")).validate(r.json())
    assert desk.sent() == [("list", {"approver": [ADMIN], "app": ["stores", "sia"]})]


def test_the_list_asks_by_the_configured_client_ids_and_takes_an_unknown_date(desk: Desk) -> None:
    clients = desk.ctx.app.state.identity.s.oidc_clients
    clients["shop"], before = replace(clients["shop"], client_id="shop-web"), clients["shop"]
    try:
        desk.signin.add(NEW, signup_client="shop-web", created_at=None)
        (item,) = desk.list().json()["items"]
    finally:
        clients["shop"] = before
    assert (item["app"], item["createdAt"]) == ("stores", None)
    assert desk.sent() == [("list", {"approver": [ADMIN], "app": ["shop-web", "sia"]})]


def test_the_list_when_the_sign_in_service_says_no_or_nothing(desk: Desk) -> None:
    r = desk.list(sub=OTHER)
    assert (r.status_code, r.json()["code"]) == (403, "APPROVER_NOT_ALLOWED")
    assert r.json()["detail"] == "You may not decide on sign-ups."
    for answer in (httpx.Response(500), httpx.Response(422, json={"detail": "x"})):
        desk.signin.answer = answer
        r = desk.list()
        assert (r.status_code, r.json()["code"]) == (503, "DEPENDENCY_UNAVAILABLE")


def test_only_an_administrator_and_only_with_the_api_configured(desk: Desk) -> None:
    assert desk.list(role="staff").status_code == 403
    assert desk.decide("approve", {"role": "user", "organisationId": ORG}, role="staff").status_code == 403
    assert desk.sent() == []
    desk.ctx.app.state.suite_api = None
    assert desk.list().status_code == 503


# ------------------------------------------------------------------------------------------- approve


@pytest.mark.parametrize(
    ("role", "roles"),
    [
        ("user", {"stores": ["client"]}),
        ("staff", {"sia": ["inventory_manager", "sales_staff", "storekeeper"]}),
    ],
)
def test_approve_with_an_organisation_on_record(desk: Desk, role: str, roles: dict[str, list[str]]) -> None:
    desk.org()
    r = desk.decide("approve", {"organisationId": ORG, "role": role})
    assert r.status_code == 200, r.text
    assert r.json() == {"id": NEW, "status": "ACTIVE", "organisationId": ORG}
    Draft202012Validator(answer_schema("/admin/registrations/{registrationId}/approve", "post")).validate(r.json())
    assert desk.sent() == [("approve", {"approver": ADMIN, "org_id": ORG, "roles": roles})]
    assert desk.orgs()[ORG]["version"] == 1
    assert desk.list().json()["items"] == []


@pytest.mark.parametrize(
    "body",
    [
        {"organisationId": ORG, "role": "user", "approver": OTHER},
        {"organisationId": ORG, "role": "admin"},
        {"organisationId": ORG, "role": "sia_admin"},
        {"organisationId": ORG, "role": "user", "roles": {"sia": ["sia_admin"]}},
        {"organisationId": ORG},
        {"role": "user"},
        {"role": "user", "newOrganisationName": "   "},
        {"role": "user", "organisationId": ORG, "newOrganisationName": "Another"},
        {"role": "user", "newOrganisationName": "x" * 201},
    ],
)
def test_approve_refuses_other_bodies_before_any_call(desk: Desk, body: dict[str, Any]) -> None:
    desk.org()
    r = desk.decide("approve", body)
    assert (r.status_code, r.json()["code"]) == (422, "VALIDATION_FAILED")
    assert desk.sent() == []


@pytest.mark.parametrize("fields", [None, {"active": False}, {"mergedInto": "x"}])
def test_an_organisation_that_cannot_be_used_is_refused_before_any_call(
    desk: Desk, fields: dict[str, Any] | None
) -> None:
    if fields is not None:
        desk.org(**fields)
    r = desk.decide("approve", {"organisationId": ORG, "role": "user"})
    assert r.status_code == 422
    assert r.json()["errors"][0]["field"] == "organisationId"
    assert desk.sent() == []


def test_a_new_organisation_goes_on_record_with_its_name(desk: Desk) -> None:
    r = desk.decide("approve", {"newOrganisationName": "  Hydro Agency ", "role": "user"})
    assert r.status_code == 200, r.text
    org_id = r.json()["organisationId"]
    assert desk.sent()[0][1]["new_org"] == {"name": "Hydro Agency"}
    org = desk.orgs()[org_id]
    assert (org["name"], org["nameKey"], org["nameKnown"]) == ("Hydro Agency", "hydro agency", True)
    # The record is one the next approval can use.
    desk.signin.add(OTHER)
    assert desk.decide("approve", {"organisationId": org_id, "role": "user"}, OTHER).status_code == 200


def test_a_person_who_signed_in_first_left_a_placeholder_that_gets_the_name(desk: Desk) -> None:
    desk.signin.answer = httpx.Response(200, json={"user_id": NEW, "status": "active", "org_id": "org-9"})
    desk.ctx.sign_in("shop", person(org_id="org-9"))
    assert desk.orgs()["org-9"]["nameKnown"] is False
    assert desk.decide("approve", {"newOrganisationName": "Hydro", "role": "user"}).status_code == 200
    org = desk.orgs()["org-9"]
    assert (org["name"], org["nameKnown"], org["version"]) == ("Hydro", True, 2)


def test_a_record_that_has_a_name_keeps_it(desk: Desk) -> None:
    desk.org()
    desk.signin.answer = httpx.Response(200, json={"user_id": NEW, "status": "active", "org_id": ORG})
    assert desk.decide("approve", {"newOrganisationName": "Hydro", "role": "user"}).status_code == 200
    assert desk.orgs()[ORG]["name"] == "Met Office"


def test_a_name_that_is_on_record_here_under_another_id_does_not_undo_the_approval(desk: Desk) -> None:
    desk.org("old", "Hydro Agency")
    r = desk.decide("approve", {"newOrganisationName": "HYDRO agency", "role": "user"})
    assert r.status_code == 200
    org_id = r.json()["organisationId"]
    org = desk.orgs()[org_id]
    assert (org["name"], org["nameKnown"], org["nameKey"]) == ("HYDRO agency", True, f"suite:{org_id}")
    assert desk.orgs()["old"]["version"] == 1


def test_what_fails_after_a_decision_does_not_make_it_look_failed(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_: Any, **__: Any) -> None:
        raise PyMongoError("down")

    monkeypatch.setattr("identity_svc.sessions.Directory.ensure_organisation", broken)
    monkeypatch.setattr(desk.ctx.app.state.identity.store, "record_audit", broken)
    r = desk.decide("approve", {"newOrganisationName": "Hydro", "role": "user"})
    assert (r.status_code, r.json()["status"]) == (200, "ACTIVE")
    desk.signin.add(OTHER)
    assert desk.decide("reject", {"reason": "Not known"}, OTHER).status_code == 200


# ------------------------------------------------------------------------------------------- reject


def test_reject_sends_the_reason(desk: Desk) -> None:
    r = desk.decide("reject", {"reason": " Not known to us "})
    assert r.json() == {"id": NEW, "status": "REJECTED"}
    Draft202012Validator(answer_schema("/admin/registrations/{registrationId}/reject", "post")).validate(r.json())
    assert desk.sent() == [("reject", {"approver": ADMIN, "reason": "Not known to us"})]


@pytest.mark.parametrize("body", [{}, {"reason": "x"}, {"reason": "    "}, {"reason": "Not known", "approver": OTHER}])
def test_reject_refuses_other_bodies_before_any_call(desk: Desk, body: dict[str, Any]) -> None:
    assert desk.decide("reject", body).status_code == 422
    assert desk.sent() == []


# ------------------------------------------------------------------------------------------- no


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (403, "APPROVER_NOT_ALLOWED"),
        (404, "REGISTRATION_NOT_PENDING"),
        (409, "DUPLICATE"),
        (422, "VALIDATION_FAILED"),
    ],
)
@pytest.mark.parametrize("sentence", ["", "Its own sentence."])
def test_a_refusal_is_passed_on_as_a_problem(desk: Desk, status: int, code: str, sentence: str) -> None:
    desk.org()
    desk.signin.answer = httpx.Response(status, json={"detail": sentence} if sentence else {})
    r = desk.decide("approve", {"organisationId": ORG, "role": "user"})
    assert (r.status_code, r.json()["code"]) == (status, code)
    assert r.json()["detail"] == sentence if sentence else r.json()["detail"]
    assert desk.ctx.docs("auditlog") == []


def test_the_real_refusals(desk: Desk) -> None:
    assert desk.decide("reject", {"reason": "Not known"}, sub=OTHER).status_code == 403
    assert desk.decide("reject", {"reason": "Not known"}, OTHER).status_code == 404
    assert desk.decide("reject", {"reason": "Not known"}, "not-an-id").status_code == 404
    assert desk.decide("approve", {"newOrganisationName": "met office", "role": "user"}).status_code == 409


@pytest.mark.parametrize("what", ["approve", "reject"])
def test_a_lost_answer_says_that_the_decision_may_stand(desk: Desk, what: str) -> None:
    body = {"reason": "Not known"} if what == "reject" else {"newOrganisationName": "Hydro", "role": "user"}
    desk.signin.lose_answer = True
    r = desk.decide(what, body)
    assert (r.status_code, r.json()["code"]) == (503, "DECISION_UNCONFIRMED")
    assert "may or may not have been made" in r.json()["detail"]
    assert len(desk.sent()) == 1  # not sent again
    assert desk.ctx.docs("auditlog") == []
    desk.signin.lose_answer = False
    assert desk.decide(what, body).json()["code"] == "REGISTRATION_NOT_PENDING"


# ------------------------------------------------------------------------------------------- audit


def test_each_decision_is_audited_with_ids_only(desk: Desk) -> None:
    desk.ctx.sign_in("sia", person(ADMIN, name="Bo Boss", email="boss@cimh.example", roles={"sia": ["sia_admin"]}))
    desk.signin.add(OTHER)
    org_id = desk.decide("approve", {"newOrganisationName": "Hydro", "role": "staff"}).json()["organisationId"]
    desk.decide("reject", {"reason": "Nia is not known"}, OTHER)
    actor = {"id": ADMIN, "name": ADMIN, "role": "admin"}
    approved, rejected = desk.ctx.docs("auditlog")
    assert (approved["action"], approved["entity"]) == ("account.approved", {"type": "account", "id": NEW})
    assert approved["to"] == {"organisationId": org_id, "role": "staff"}
    assert (rejected["action"], rejected["entity"]) == ("account.rejected", {"type": "account", "id": OTHER})
    assert approved["actor"] == rejected["actor"] == actor
    text = json.dumps([approved, rejected], default=str)
    for personal in ("@", "Nia", "Boss", "Hydro", "known"):
        assert personal not in text


# ------------------------------------------------------------------------------------------- the mirror


def test_the_client_uses_the_mirrored_contract() -> None:
    assert CONTRACT["scope"] == REGISTRATIONS_APPROVE
    assert {a: sorted(CONTRACT["roles"][a]) for a in APPS} == {
        a: sorted({n for given in ROLES.values() for n in given.get(a, ())}) for a in APPS
    }
    assert "sia_admin" not in str(ROLES)
    reason = SPEC["components"]["schemas"]["ReasonBody"]["properties"]["reason"]
    assert reason["maxLength"] == CONTRACT["reject"]["body"]["reason_max"]
    # The view reads no field the mirror does not have.
    from identity_svc import registrations

    source = inspect.getsource(registrations.registration_view)
    fields = set(CONTRACT["list"]["registration"])
    assert {f for f in fields if f'"{f}"' in source} == fields
    assert source.count('r.get("') + source.count('r["') == len(fields) + 1  # signup_client is read twice
    assert set(inspect.signature(SuiteApi.approve).parameters) >= {"approver", "roles", "org_id", "new_org"}
    assert SPEC["servers"][0]["url"] == BASE
