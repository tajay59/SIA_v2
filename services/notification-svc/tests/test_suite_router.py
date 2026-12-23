"""NOTIFY_MODE=suite: each mail is one event for the suite's mail service, checked against its contract.

`suite_mail_contract.yaml` mirrors the mail service's contract (template -> type, audience, data keys). A route
that would send a template name, a type or a key set the mail service does not know fails here.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import fakeredis.aioredis
import httpx
import pytest
import yaml
from jsonschema import Draft202012Validator

from cimh_common.consumer import envelope_bytes
from cimh_common.outbox import EventEnvelope
from notification_svc.clients import HttpDirectory, Settings, Unavailable
from notification_svc.consumer import make_target
from notification_svc.handlers import Notifier
from notification_svc.router import (
    ACCOUNT_ROUTES,
    REMOVED,
    TEMPLATES,
    Draft,
    KafkaPublisher,
    SuiteRouter,
    account_uuid,
    outbound_id,
)
from notification_svc.templates import Rendered

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SCHEMAS = ROOT / "packages" / "event-schemas" / "schemas"
CONTRACT: dict[str, dict[str, Any]] = yaml.safe_load((HERE / "suite_mail_contract.yaml").read_text(encoding="utf-8"))[
    "templates"
]
OUTBOUND_SCHEMA = yaml.safe_load((ROOT / "docs" / "api" / "events.asyncapi.yaml").read_text(encoding="utf-8"))[
    "components"
]["schemas"]["SuiteMail"]
SHOP, SIA = "https://store.test", "https://sia.test"
ADDRESS = re.compile(r"[^\s@<>()\"']+@[^\s@<>()\"']+\.[A-Za-z]{2,}")


def _id(n: int) -> str:
    return str(uuid.UUID(int=(n << 64) | (4 << 76) | (8 << 60) | n))


CUSTOMER, SUSPENDED = _id(1), _id(2)
ADMIN1, ADMIN2, ORDERS, FINANCE, STORES = _id(11), _id(12), _id(13), _id(14), _id(15)
STAFF = {
    "registration": [ADMIN1, ADMIN2],
    "order": [ORDERS],
    "invoice": [FINANCE],
    "cancellation": [ORDERS],
    "lowStock": [STORES],
}
MAIL_OF = {CUSTOMER: "una@met.bb", SUSPENDED: "gone@met.bb"} | {
    i: f"staff{n}@cimh.edu.bb" for n, i in enumerate([ADMIN1, ADMIN2, ORDERS, FINANCE, STORES])
}


@dataclass
class FakeAccounts:
    """Both directories in one: account ids for the router, addresses for the SMTP path (the parity test)."""

    staff: dict[str, list[str]] = field(default_factory=lambda: {k: list(v) for k, v in STAFF.items()})
    statuses: dict[str, str | None] = field(default_factory=lambda: {CUSTOMER: "ACTIVE", SUSPENDED: "SUSPENDED"})
    with_email: bool = False
    claimed: list[str] = field(default_factory=list)
    forgotten: list[str] = field(default_factory=list)

    async def account(self, account_id: str) -> dict[str, Any] | None:
        if account_id not in self.statuses:
            return None
        acc: dict[str, Any] = {"id": account_id, "firstname": "Una", "status": self.statuses[account_id]}
        if self.with_email:
            acc["email"] = MAIL_OF.get(account_id, "someone@met.bb")
        return acc

    async def staff_accounts(self, name: str) -> list[str]:
        return list(self.staff[name])

    async def staff_list(self, name: str) -> list[str]:
        return [MAIL_OF[i] for i in self.staff[name]]

    async def claim_code(self, code_ref: str) -> str | None:
        self.claimed.append(code_ref)
        return "123456"

    async def forget_code(self, code_ref: str) -> None:
        self.forgotten.append(code_ref)


@dataclass
class FakePublisher:
    events: list[dict[str, Any]] = field(default_factory=list)
    fail_after: int | None = None

    async def publish(self, event: dict[str, Any]) -> None:
        if self.fail_after is not None and len(self.events) >= self.fail_after:
            raise Unavailable("kafka down")
        self.events.append(json.loads(json.dumps(event)))  # what would be on the wire


@dataclass
class FakeMailer:
    sent: list[Rendered] = field(default_factory=list)

    async def send(self, message: Rendered, message_id: str) -> None:
        self.sent.append(message)


Env = tuple[SuiteRouter, FakePublisher, FakeAccounts]


@pytest.fixture
def env() -> Env:
    publisher, accounts = FakePublisher(), FakeAccounts()
    return (
        SuiteRouter(Settings(shop_url=SHOP, sia_url=SIA, notify_mode="suite"), accounts, publisher),
        publisher,
        accounts,
    )


def ev(etype: str, payload: dict[str, Any], event_id: str | None = None) -> EventEnvelope:
    e = EventEnvelope(type=etype, correlationId="c1", payload=payload)
    if event_id:
        e = e.model_copy(update={"eventId": event_id})
    index = json.loads((SCHEMAS / "index.json").read_text(encoding="utf-8"))
    schema = json.loads((SCHEMAS / index[etype]).read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(json.loads(envelope_bytes(e)))  # only real event shapes
    return e


def run(r: Any, e: EventEnvelope) -> int:
    return int(asyncio.run(r.handle(e)))


def user(**kw: Any) -> dict[str, Any]:
    return {
        "userId": CUSTOMER,
        "email": "una@met.bb",
        "firstname": "Una",
        "lastname": "User",
        "role": "user",
        "status": "ACTIVE",
        "isCimh": False,
        "organisationId": None,
        **kw,
    }


ORDER = {"orderId": "ORD9", "customer": CUSTOMER}
MOVE = {**ORDER, "orderType": "PAID", "from": "X", "to": "Y"}
QUOTED = {**ORDER, "quoteVersion": 1, "expiresAt": "2026-12-08T00:00:00Z", "currency": "BBD", "total": "560.00",
          "lines": []}  # fmt: skip
FILE = {"orderId": "ORD9", "name": "f.pdf", "mime": "application/pdf", "size": 1, "sha256": "0"}
PARCEL = {**ORDER, "shipmentId": "SHP1", "lineIds": ["L2"], "source": "SUPPLIER", "supplier": "Vaisala",
          "items": [{"lineId": "L2", "name": "Anemometer", "qty": 2}], "carrier": "FEDEX", "tracking": "7777",
          "trackingUrl": "https://www.fedex.com/fedextrack/?trknbr=7777", "notifyCustomer": True}  # fmt: skip


def built(kind: str, customer: bool, staff: bool, **kw: Any) -> dict[str, Any]:
    return {**FILE, "fileId": f"FIL{kind}{customer}{staff}", "kind": kind, "customer": CUSTOMER, "number": "0080926",
            "notify": {"customer": customer, "staff": staff}, **kw}  # fmt: skip


# (event type, payload, the mails it calls for: (template, recipients, data))
CASES: list[tuple[str, dict[str, Any], list[tuple[str, list[str], dict[str, Any]]]]] = [
    (
        "user.erasure_requested",
        user(requestedAt="2026-11-08T00:00:00Z"),
        [
            (
                "stores_erasure_requested",
                STAFF["registration"],
                {"name": "Una User", "link": f"{SIA}/admin/accounts/{CUSTOMER}"},
            )
        ],
    ),
    (
        "order.submitted",
        {**ORDER, "type": "PROBONO", "lines": [{"lineId": "L1", "productId": "MET1", "qty": 2}]},
        [
            (
                "stores_request_submitted",
                STAFF["order"],
                {"request_id": "ORD9", "pro_bono": True, "item_count": 1, "link": f"{SIA}/requests/ORD9"},
            )
        ],
    ),
    (
        "order.quoted",
        {**QUOTED},
        [
            (
                "stores_quote_ready",
                [CUSTOMER],
                {
                    "request_id": "ORD9",
                    "total": "BBD 560.00",
                    "valid_until": "08 December 2026",
                    "link": f"{SHOP}/requests/ORD9/agreement",
                },
            )
        ],
    ),
    (
        "order.quoted",
        {**QUOTED, "total": "12.50", "currency": "USD"},
        [
            (
                "stores_quote_ready",
                [CUSTOMER],
                {
                    "request_id": "ORD9",
                    "total": "USD 12.50",
                    "valid_until": "08 December 2026",
                    "link": f"{SHOP}/requests/ORD9/agreement",
                },
            )
        ],
    ),
    (
        "order.quote_revised",
        {**QUOTED, **MOVE, "quoteVersion": 2, "reason": "quote version 2"},
        [
            (
                "stores_quote_revised",
                [CUSTOMER],
                {
                    "request_id": "ORD9",
                    "quote_version": 2,
                    "total": "BBD 560.00",
                    "valid_until": "08 December 2026",
                    "link": f"{SHOP}/requests/ORD9/agreement",
                },
            )
        ],
    ),
    (
        "order.quote_expiring",
        {**ORDER, "quoteVersion": 1, "expiresAt": "2026-12-08T00:00:00Z"},
        [
            (
                "stores_quote_expiring",
                [CUSTOMER],
                {
                    "request_id": "ORD9",
                    "valid_until": "08 December 2026",
                    "link": f"{SHOP}/requests/ORD9/agreement?task=send",
                },
            )
        ],
    ),
    (
        "order.expired",
        MOVE,
        [("stores_quote_expired", [CUSTOMER], {"request_id": "ORD9", "link": f"{SHOP}/requests/ORD9"})],
    ),
    (
        "order.agreement_rejected",
        {**MOVE, "reason": "Not signed"},
        [
            (
                "stores_agreement_rejected",
                [CUSTOMER],
                {"request_id": "ORD9", "reason": "Not signed", "link": f"{SHOP}/requests/ORD9/agreement?task=send"},
            )
        ],
    ),
    (
        "order.shipment_recorded",
        PARCEL,
        [
            (
                "stores_shipment_sent",
                [CUSTOMER],
                {
                    "request_id": "ORD9",
                    "parcel_items": [{"name": "Anemometer", "quantity": 2}],
                    "supplier": "Vaisala",
                    "carrier": "FedEx",
                    "tracking": "7777",
                    "tracking_url": "https://www.fedex.com/fedextrack/?trknbr=7777",
                    "link": f"{SHOP}/requests/ORD9",
                },
            )
        ],
    ),
    (  # the least an event can hold: every key is still sent, empty
        "order.shipment_recorded",
        {**ORDER, "shipmentId": "SHP2", "lineIds": ["L1"], "carrier": "HAND"},
        [
            (
                "stores_shipment_sent",
                [CUSTOMER],
                {
                    "request_id": "ORD9",
                    "parcel_items": [],
                    "supplier": "",
                    "carrier": "Hand delivery",
                    "tracking": "",
                    "tracking_url": "",
                    "link": f"{SHOP}/requests/ORD9",
                },
            )
        ],
    ),
    (
        "order.shipment_updated",
        {
            **PARCEL,
            "source": "CIMH",
            "supplier": None,
            "carrier": "OTHER",
            "carrierName": "Island Couriers",
            "trackingUrl": None,
        },
        [
            (
                "stores_shipment_updated",
                [CUSTOMER],
                {
                    "request_id": "ORD9",
                    "parcel_items": [{"name": "Anemometer", "quantity": 2}],
                    "supplier": "",
                    "carrier": "Island Couriers",
                    "tracking": "7777",
                    "tracking_url": "",
                    "link": f"{SHOP}/requests/ORD9",
                },
            )
        ],
    ),
    (
        "order.delivered",
        MOVE,
        [
            (
                "stores_request_delivered",
                [CUSTOMER],
                {"request_id": "ORD9", "pro_bono": False, "link": f"{SHOP}/requests/ORD9"},
            )
        ],
    ),
    (
        "order.delivered",
        {**MOVE, "orderType": "PROBONO"},
        [
            (
                "stores_request_delivered",
                [CUSTOMER],
                {"request_id": "ORD9", "pro_bono": True, "link": f"{SHOP}/requests/ORD9"},
            )
        ],
    ),
    (
        "order.probono_rejected",
        {**MOVE, "orderType": "PROBONO", "reason": "Limit"},
        [
            (
                "stores_probono_rejected",
                [CUSTOMER],
                {"request_id": "ORD9", "reason": "Limit", "link": f"{SHOP}/requests/ORD9"},
            )
        ],
    ),
    (
        "order.cancelled",
        {**ORDER, "reason": "No longer needed", "auto": False},
        [
            (
                "stores_request_cancelled",
                [CUSTOMER],
                {"request_id": "ORD9", "reason": "No longer needed", "link": f"{SHOP}/requests/ORD9"},
            ),
            (
                "stores_request_cancelled_staff",
                STAFF["cancellation"],
                {"request_id": "ORD9", "reason": "No longer needed", "link": f"{SIA}/requests/ORD9"},
            ),
        ],
    ),
    (
        "order.declined",
        {**MOVE, "reason": "Too expensive"},
        [
            (
                "stores_quote_declined",
                STAFF["cancellation"],
                {"request_id": "ORD9", "reason": "Too expensive", "link": f"{SIA}/requests/ORD9"},
            )
        ],
    ),
    (
        "document.uploaded",
        {**FILE, "fileId": "FIL3", "kind": "signed_agreement"},
        [("stores_signed_agreement_received", STAFF["order"], {"request_id": "ORD9", "link": f"{SIA}/requests/ORD9"})],
    ),
    (
        "document.uploaded",
        {**FILE, "fileId": "FIL4", "kind": "payment_proof"},
        [("stores_payment_proof_received", STAFF["order"], {"request_id": "ORD9", "link": f"{SIA}/requests/ORD9"})],
    ),
    (
        "document.generated",
        built("invoice", True, True),
        [
            (
                "stores_invoice_ready",
                [CUSTOMER],
                {
                    "request_id": "ORD9",
                    "commercial": False,
                    "number": "0080926",
                    "revision": 1,
                    "link": f"{SHOP}/requests/ORD9",
                },
            ),
            (
                "stores_invoice_created_staff",
                STAFF["invoice"],
                {
                    "request_id": "ORD9",
                    "commercial": False,
                    "number": "0080926",
                    "revision": 1,
                    "link": f"{SIA}/requests/ORD9",
                },
            ),
        ],
    ),
    (
        "document.generated",
        built("commercial_invoice", True, False, rev=3),
        [
            (
                "stores_invoice_ready",
                [CUSTOMER],
                {
                    "request_id": "ORD9",
                    "commercial": True,
                    "number": "0080926",
                    "revision": 3,
                    "link": f"{SHOP}/requests/ORD9",
                },
            )
        ],
    ),
    (
        "document.generated",
        {k: v for k, v in built("commercial_invoice", False, True).items() if k != "number"},
        [
            (
                "stores_invoice_created_staff",
                STAFF["invoice"],
                {"request_id": "ORD9", "commercial": True, "number": "", "revision": 1, "link": f"{SIA}/requests/ORD9"},
            )
        ],
    ),
    ("document.generated", built("invoice", False, False), []),
    (
        "document.generated",
        {**FILE, "fileId": "FIL2", "kind": "invoice"},
        [("stores_invoice_generated_staff", STAFF["invoice"], {"request_id": "ORD9", "link": f"{SIA}/requests/ORD9"})],
    ),
    (
        "document.generated",
        {**FILE, "fileId": "FIL5", "kind": "probono_invoice"},
        [("stores_invoice_generated_staff", STAFF["invoice"], {"request_id": "ORD9", "link": f"{SIA}/requests/ORD9"})],
    ),
    (
        "stock.low",
        {"productId": "MET1", "available": 0, "threshold": 2},
        [
            (
                "stores_stock_low",
                STAFF["lowStock"],
                {"product_id": "MET1", "available": 0, "threshold": 2, "link": f"{SIA}/reports/stock"},
            )
        ],
    ),
    (
        "stock.reservation_failed",
        {"orderId": "ORD9", "lines": [{"lineId": "L1", "requested": 2, "available": 0}]},
        [
            (
                "stores_reservation_failed",
                STAFF["order"],
                {
                    "request_id": "ORD9",
                    "short_lines": [{"line_id": "L1", "available": 0, "requested": 2}],
                    "link": f"{SIA}/requests/ORD9/quote",
                },
            )
        ],
    ),
    # Branches that send nothing, in either mode.
    (
        "order.shipment_recorded",
        {**ORDER, "shipmentId": "S", "lineIds": [], "carrier": "HAND", "notifyCustomer": False},
        [],
    ),
    ("order.shipment_updated", {**ORDER, "shipmentId": "S", "lineIds": [], "carrier": "DHL"}, []),
    ("order.shipped", {**ORDER, "shipments": 2}, []),
    ("order.quoted", {**QUOTED, "customer": SUSPENDED}, []),
    ("order.delivered", {**MOVE, "customer": _id(99)}, []),  # erased: the directory does not know the account
    (
        "document.generated",
        {**FILE, "fileId": "FIL1", "customer": CUSTOMER, "kind": "agreement", "quoteVersion": 1},
        [],
    ),
    ("document.generated", {**FILE, "fileId": "FIL6", "kind": "commercial_invoice"}, []),
    ("document.generated", {**FILE, "fileId": "FIL7", "kind": "labels"}, []),
    ("stock.changed", {"productId": "MET1", "available": 3, "reserved": 0}, []),
    ("order.accepted", {**ORDER, "quoteVersion": 1, "lines": []}, []),
]
IDS = [f"{c[0]}-{i}" for i, c in enumerate(CASES)]

TYPE_OK = {
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "integer or string": lambda v: isinstance(v, int | str) and not isinstance(v, bool),
    "list": lambda v: isinstance(v, list),
}


def addresses_in(value: Any) -> list[str]:
    if isinstance(value, str):
        return ADDRESS.findall(value)
    if isinstance(value, dict):
        return [a for k, v in value.items() for a in (*addresses_in(k), *addresses_in(v))]
    if isinstance(value, list):
        return [a for v in value for a in addresses_in(v)]
    return []


def has_none(value: Any) -> bool:
    if isinstance(value, dict):
        return any(has_none(v) for v in value.values())
    if isinstance(value, list):
        return any(has_none(v) for v in value)
    return value is None


def check_against_contract(event: dict[str, Any]) -> None:
    """What the mail service needs to accept and render the event."""
    Draft202012Validator(OUTBOUND_SCHEMA).validate(event)
    assert set(event) == {"event_id", "type", "recipients", "template", "data", "priority"}  # no channels, no org
    assert uuid.UUID(event["event_id"]).version == 5
    spec = CONTRACT[event["template"]]  # KeyError = a template the mail service does not hold
    assert event["type"] == spec["type"]
    assert event["priority"] == spec["priority"]
    [recipient] = event["recipients"]
    assert account_uuid(recipient) == recipient  # a canonical UUID, so never read as a role name
    data = event["data"]
    assert set(data) == set(spec["data"]), event["template"]
    assert not has_none(data)
    assert addresses_in(data) == []
    for key, rule in spec["data"].items():
        value = data[key]
        assert TYPE_OK[rule["type"]](value), (event["template"], key, value)
        if rule["required"]:
            assert value != "", (event["template"], key)
        for item in value if rule["type"] == "list" else []:
            assert set(item) == set(rule["items"]), (event["template"], key)
            for k, t in rule["items"].items():
                assert TYPE_OK[t](item[k]), (event["template"], key, k)
                assert item[k] != "", (event["template"], key, k)


# ---------------------------------------------------------------- the contract file and the router's table


def test_the_router_knows_exactly_the_templates_of_the_contract() -> None:
    assert set(TEMPLATES) == set(CONTRACT)
    assert len(CONTRACT) == 21
    for name, t in TEMPLATES.items():
        spec = CONTRACT[name]
        assert spec["type"] == f"{t.category}.{name}", name
        assert spec["audience"] == t.audience, name
        assert set(spec["data"]) == t.keys, name
        assert spec["priority"] == "normal"
        # A key named after a dict method would be read as the method by the mail service's templates.
        assert not {k for k in spec["data"] if hasattr({}, k)}, name


def test_routes_are_the_17_that_still_mail() -> None:
    assert len(ACCOUNT_ROUTES) == 7
    assert len(SuiteRouter.ROUTES) == 17
    assert set(SuiteRouter.ROUTES) | ACCOUNT_ROUTES == set(Notifier.ROUTES)  # every SMTP route is one or the other
    assert not set(SuiteRouter.ROUTES) & ACCOUNT_ROUTES


def test_a_draft_with_the_wrong_keys_is_refused() -> None:
    with pytest.raises(ValueError, match="stores_quote_expired"):
        Draft("stores_quote_expired", {"request_id": "ORD9"})
    with pytest.raises(ValueError, match="stores_quote_expired"):
        Draft("stores_quote_expired", {"request_id": "ORD9", "link": "x", "extra": 1})


def test_every_template_is_produced_by_some_case() -> None:
    assert {t for _, _, mails in CASES for t, _, _ in mails} == set(CONTRACT)


# ---------------------------------------------------------------- every route


@pytest.mark.parametrize(("etype", "payload", "mails"), CASES, ids=IDS)
def test_each_route_writes_exactly_its_events(
    env: Env, etype: str, payload: dict[str, Any], mails: list[tuple[str, list[str], dict[str, Any]]]
) -> None:
    router, publisher, _ = env
    e = ev(etype, payload)
    expected = [(template, to, data) for template, recipients, data in mails for to in recipients]
    assert run(router, e) == len(expected)
    assert [(x["template"], x["recipients"][0], x["data"]) for x in publisher.events] == expected
    for x in publisher.events:
        check_against_contract(x)
        assert x["event_id"] == str(outbound_id(e.eventId, etype, x["template"], x["recipients"][0]))
    ids = [x["event_id"] for x in publisher.events]
    assert len(set(ids)) == len(ids)  # different for each recipient and each template
    # A replay of the same source event writes the same ids again: the mail service drops them as duplicates.
    assert run(router, e) == len(expected)
    assert [x["event_id"] for x in publisher.events[len(ids) :]] == ids
    # Another source event is another mail.
    other = FakePublisher()
    run(SuiteRouter(router.s, router.accounts, other), ev(etype, payload))
    assert not set(ids) & {x["event_id"] for x in other.events}


@pytest.mark.parametrize(("etype", "payload", "mails"), CASES, ids=IDS)
def test_both_modes_mail_the_same_people(
    etype: str, payload: dict[str, Any], mails: list[tuple[str, list[str], dict[str, Any]]]
) -> None:
    """The branch conditions live twice (handlers.py, router.py): the same event must reach the same people."""
    accounts, mailer, publisher = FakeAccounts(with_email=True), FakeMailer(), FakePublisher()
    s = Settings(shop_url=SHOP, sia_url=SIA)
    e = ev(etype, payload)
    smtp = Notifier(s, accounts, mailer, fakeredis.aioredis.FakeRedis())  # type: ignore[arg-type]
    assert run(SuiteRouter(s, accounts, publisher), e) == run(smtp, e)
    assert sorted(MAIL_OF[x["recipients"][0]] for x in publisher.events) == sorted(m.to for m in mailer.sent)


ACCOUNT_CASES = [
    ("user.registered", user(status="PENDING_VERIFICATION", codeRef="TMP1")),
    ("user.password_reset_requested", user(codeRef="TMP1")),
    ("user.email_change_requested", user(codeRef="TMP1", newEmail="new@met.bb")),
    ("user.verified", user(status="PENDING_APPROVAL")),
    ("user.approval_pending", user(status="PENDING_APPROVAL", waitingSince="2026-11-01T00:00:00Z")),
    ("user.approved", user()),
    ("user.rejected", user(status="REJECTED", reason="Unknown organisation")),
]


def test_the_account_cases_cover_the_seven_routes() -> None:
    assert {c[0] for c in ACCOUNT_CASES} == ACCOUNT_ROUTES


@pytest.mark.parametrize(("etype", "payload"), ACCOUNT_CASES, ids=[c[0] for c in ACCOUNT_CASES])
def test_account_routes_write_nothing_and_claim_no_code(etype: str, payload: dict[str, Any]) -> None:
    calls: list[str] = []
    transport = httpx.MockTransport(lambda request: calls.append(request.url.path) or httpx.Response(500))
    s = Settings(
        shop_url=SHOP,
        sia_url=SIA,
        notify_mode="suite",
        service_secret="s",
        service_token_url="http://signin:8000/token",
    )
    redis, producer = fakeredis.aioredis.FakeRedis(), FakeProducer()
    target = make_target(s, redis, producer, HttpDirectory(s, redis, transport=transport))
    assert isinstance(target, SuiteRouter)
    assert run(target, ev(etype, payload)) == 0
    assert producer.sent == []
    assert calls == []  # no code claimed, no account or list read
    assert asyncio.run(redis.keys("*")) == []  # no ntf:code:* / ntf:sent:* mark


def test_smtp_mode_still_sends_the_account_mails() -> None:
    accounts, mailer = FakeAccounts(with_email=True), FakeMailer()
    smtp = Notifier(Settings(shop_url=SHOP, sia_url=SIA), accounts, mailer, fakeredis.aioredis.FakeRedis())  # type: ignore[arg-type]
    assert run(smtp, ev("user.registered", user(status="PENDING_VERIFICATION", codeRef="TMP1"))) == 1
    assert accounts.claimed == ["TMP1"]


# ---------------------------------------------------------------- ids and recipients


def test_the_id_depends_on_event_route_template_and_recipient() -> None:
    base = outbound_id("EVT1", "order.cancelled", "stores_request_cancelled", CUSTOMER)
    assert base == outbound_id("EVT1", "order.cancelled", "stores_request_cancelled", CUSTOMER.upper())
    assert base.version == 5
    others = {
        outbound_id("EVT2", "order.cancelled", "stores_request_cancelled", CUSTOMER),
        outbound_id("EVT1", "order.declined", "stores_request_cancelled", CUSTOMER),
        outbound_id("EVT1", "order.cancelled", "stores_request_cancelled_staff", CUSTOMER),
        outbound_id("EVT1", "order.cancelled", "stores_request_cancelled", ORDERS),
    }
    assert len(others) == 4
    assert base not in others


def test_a_staff_member_who_is_also_the_customer_gets_both_mails(env: Env) -> None:
    router, publisher, accounts = env
    accounts.staff["cancellation"] = [CUSTOMER]
    assert run(router, ev("order.cancelled", {**ORDER, "reason": "", "auto": False})) == 2
    assert [x["recipients"] for x in publisher.events] == [[CUSTOMER], [CUSTOMER]]
    assert publisher.events[0]["event_id"] != publisher.events[1]["event_id"]  # or the second would be dropped
    for x in publisher.events:
        check_against_contract(x)
        assert x["data"]["reason"] == ""  # sent empty, not left out


def test_a_retry_after_a_partial_failure_repeats_the_same_ids(env: Env) -> None:
    router, publisher, _ = env
    e = ev("user.erasure_requested", user())  # two staff members
    publisher.fail_after = 1
    with pytest.raises(Unavailable):
        run(router, e)  # -> retry topic
    publisher.fail_after = None
    assert run(router, e) == 2
    assert [x["recipients"][0] for x in publisher.events] == [ADMIN1, ADMIN1, ADMIN2]
    assert publisher.events[0]["event_id"] == publisher.events[1]["event_id"]


def test_an_id_that_is_not_a_uuid_is_never_published(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    router, publisher, accounts = env
    accounts.staff["order"] = ["USRSTAFF", ORDERS.upper(), ORDERS, "orders@cimh.edu.bb"]
    accounts.statuses["USRUSER"] = "ACTIVE"
    with caplog.at_level("ERROR", logger="notification.router"):
        assert run(router, ev("order.submitted", {**ORDER, "type": "PAID", "lines": []})) == 1
        assert run(router, ev("order.delivered", {**MOVE, "customer": "USRUSER"})) == 0
    assert [x["recipients"] for x in publisher.events] == [[ORDERS]]  # canonical, once
    assert caplog.text.count("not an account id") == 3
    assert "orders@cimh.edu.bb" not in caplog.text
    assert "USRSTAFF" not in caplog.text


def test_account_uuid() -> None:
    assert account_uuid(CUSTOMER.upper()) == CUSTOMER
    for bad in ("USRUSER", "", None, 7, "sia:storekeeper", "group:stores", CUSTOMER.replace("-", "")):
        assert account_uuid(bad) is None


def test_an_empty_staff_list_writes_nothing_and_says_so(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    router, publisher, accounts = env
    accounts.staff["lowStock"] = []
    with caplog.at_level("WARNING", logger="notification.router"):
        assert run(router, ev("stock.low", {"productId": "MET1", "available": 1, "threshold": 2})) == 0
    assert publisher.events == []
    assert "'lowStock' is empty" in caplog.text


def test_the_customer_needs_no_address_in_the_directory(env: Env) -> None:
    router, publisher, accounts = env
    assert "email" not in (asyncio.run(accounts.account(CUSTOMER)) or {})
    accounts.statuses[CUSTOMER] = None  # a directory that gives no status: mailed, as in the SMTP path
    assert run(router, ev("order.delivered", MOVE)) == 1
    assert publisher.events[0]["recipients"] == [CUSTOMER]


def test_a_quote_with_no_total_sends_the_key_empty() -> None:
    assert SuiteRouter._total({"currency": "USD"}) == ""
    assert SuiteRouter._total({"total": "5.00", "currency": None}) == "BBD 5.00"


def test_old_events_are_not_mailed(env: Env) -> None:
    router, publisher, _ = env
    e = ev("order.delivered", MOVE).model_copy(update={"occurredAt": datetime.now(UTC) - timedelta(days=3)})
    assert run(router, e) == 0
    assert publisher.events == []


# ---------------------------------------------------------------- no address in data


def test_the_erasure_mail_carries_no_address(env: Env) -> None:
    router, publisher, _ = env
    e = ev("user.erasure_requested", user(email="una@met.bb", firstname="Una", lastname="una@met.bb"))
    assert run(router, e) == 2
    for x in publisher.events:
        assert "una@met.bb" not in json.dumps(x)
        assert x["data"] == {"name": f"Una {REMOVED}", "link": f"{SIA}/admin/accounts/{CUSTOMER}"}
        check_against_contract(x)


def test_an_address_typed_into_free_text_is_taken_out(env: Env) -> None:
    router, publisher, _ = env
    run(router, ev("order.agreement_rejected", {**MOVE, "reason": "Unsigned. Write to desk@cimh.edu.bb\nThanks"}))
    box = {**PARCEL, "supplier": "Vaisala <sales@vaisala.test>",
           "items": [{"lineId": "L2", "name": "Probe (ask a.b@c.org)", "qty": 1}]}  # fmt: skip
    run(router, ev("order.shipment_recorded", box))
    assert publisher.events[0]["data"]["reason"] == f"Unsigned. Write to {REMOVED}\nThanks"
    assert publisher.events[1]["data"]["supplier"] == f"Vaisala <{REMOVED}>"
    assert publisher.events[1]["data"]["parcel_items"] == [{"name": f"Probe (ask {REMOVED})", "quantity": 1}]
    for x in publisher.events:
        check_against_contract(x)


# ---------------------------------------------------------------- settings, wiring, Kafka, directory


@dataclass
class FakeProducer:
    sent: list[tuple[str, bytes, bytes]] = field(default_factory=list)
    error: Exception | None = None

    async def send_and_wait(self, topic: str, *, value: bytes, key: bytes) -> None:
        if self.error:
            raise self.error
        self.sent.append((topic, value, key))


@pytest.mark.parametrize(("value", "mode"), [(None, "smtp"), ("", "smtp"), ("smtp", "smtp"), (" Suite ", "suite")])
def test_notify_mode_setting(monkeypatch: pytest.MonkeyPatch, value: str | None, mode: str) -> None:
    monkeypatch.delenv("NOTIFY_MODE", raising=False)
    monkeypatch.delenv("NOTIFY_TOPIC", raising=False)
    if value is not None:
        monkeypatch.setenv("NOTIFY_MODE", value)
    s = Settings.from_env()
    assert (s.notify_mode, s.notify_topic) == (mode, "notify.outbound")


def test_an_unknown_notify_mode_stops_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOTIFY_MODE", "both")
    with pytest.raises(ValueError, match="NOTIFY_MODE"):
        Settings.from_env()


def test_the_mode_picks_who_handles_the_events() -> None:
    redis, producer = fakeredis.aioredis.FakeRedis(), FakeProducer()
    assert Settings().notify_mode == "smtp"
    assert isinstance(
        make_target(Settings(service_secret="s", service_token_url="http://signin:8000/token"), redis, producer),
        Notifier,
    )
    target = make_target(
        Settings(
            notify_mode="suite", notify_topic="t.out", service_secret="s", service_token_url="http://signin:8000/token"
        ),
        redis,
        producer,
    )
    assert isinstance(target, SuiteRouter)
    assert isinstance(target.publisher, KafkaPublisher)
    assert target.publisher.topic == "t.out"


def test_the_event_goes_to_kafka_as_plain_json_keyed_by_the_recipient() -> None:
    producer = FakeProducer()
    event = {"event_id": str(outbound_id("E", "r", "t", CUSTOMER)), "recipients": [CUSTOMER], "data": {"name": "Zoë"}}
    asyncio.run(KafkaPublisher(producer, "notify.outbound").publish(event))
    [(topic, value, key)] = producer.sent
    assert (topic, key) == ("notify.outbound", CUSTOMER.encode())
    assert json.loads(value) == event
    producer.error = RuntimeError("broker gone: secret detail")
    with pytest.raises(Unavailable, match=r"^kafka notify\.outbound: RuntimeError$"):
        asyncio.run(KafkaPublisher(producer, "notify.outbound").publish(event))


def test_staff_lists_are_read_as_account_ids_from_the_same_cache() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/service-token"):
            return httpx.Response(200, json={"token": "t", "expiresIn": 300})
        members = [
            {"accountId": ORDERS, "email": "o@cimh.edu.bb"},
            {"accountId": ADMIN1, "email": "a@cimh.edu.bb"},
            {"accountId": ORDERS, "email": "o@cimh.edu.bb"},
            {"email": "old-entry@cimh.edu.bb"},
        ]
        if request.url.path == "/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 300})
        return httpx.Response(200, json={"order": members, "invoice": []})

    s = Settings(service_secret="s", service_token_url="http://signin:8000/token")
    d = HttpDirectory(s, fakeredis.aioredis.FakeRedis(), transport=httpx.MockTransport(handler))

    async def go() -> None:
        assert await d.staff_accounts("order") == sorted([ORDERS, ADMIN1])
        assert await d.staff_accounts("invoice") == []
        assert await d.staff_accounts("lowStock") == []
        assert await d.staff_list("order") == ["a@cimh.edu.bb", "o@cimh.edu.bb", "old-entry@cimh.edu.bb"]

    asyncio.run(go())
    assert calls.count("/api/catalog/v1/internal/email-lists") == 1
