"""Suite mode (`NOTIFY_MODE=suite`): this service routes, the suite's mail service renders and sends.

Routing stays here: who gets which mail, the 48-hour age limit, the staff email lists, no mail to an account
Stores has suspended or erased. For each mail one event goes to the `notify.outbound` topic:

    {event_id, type: "<category>.<template>", recipients: [<account id>], template, data, priority}

- `event_id` is a UUIDv5 of the source event id, the route (event type and template) and the recipient, so a
  retry or a replay writes the same id and the mail service drops it as a duplicate. That id is the dedupe of
  this mode: no per-recipient Redis mark is written.
- A recipient is an account id of the suite's sign-in service (a UUID), never an address: the mail service
  looks the address up. One event for each recipient. An id that is not a UUID is not published.
- `data` holds exactly the keys of the template (`TEMPLATES`; checked against
  `tests/suite_mail_contract.yaml`), every key every time, display-ready, and no email address.
- The seven account routes send nothing: the suite's sign-in service sends its own mails.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, Protocol

from cimh_common.outbox import EventEnvelope

from .clients import Settings, Unavailable
from .handlers import CARRIERS, _date

log = logging.getLogger("notification.router")

CUSTOMER = "customer"
PRIORITY = "normal"  # every Stores mail waits for the end of the person's quiet hours
REMOVED = "[email address removed]"

# Sign-up, verification, password, email change, approval: sent by the suite's sign-in service itself.
ACCOUNT_ROUTES = frozenset(
    {
        "user.registered",
        "user.password_reset_requested",
        "user.email_change_requested",
        "user.verified",
        "user.approval_pending",
        "user.approved",
        "user.rejected",
    }
)

_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "urn:cimh-stores:notification:outbound")
_ADDRESS = re.compile(r"[^\s@<>()\"']+@[^\s@<>()\"']+\.[A-Za-z]{2,}")
_UUID = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.IGNORECASE)


@dataclass(frozen=True)
class Template:
    category: str
    audience: str  # CUSTOMER, or "staff:<email list>"
    keys: frozenset[str]


def _t(category: str, audience: str, *keys: str) -> Template:
    return Template(category, audience, frozenset(keys))


_SHIPMENT = ("request_id", "parcel_items", "supplier", "carrier", "tracking", "tracking_url", "link")
_INVOICE = ("request_id", "commercial", "number", "revision", "link")

# Template -> category, audience and `data` keys. Mirrors the mail service's contract.
TEMPLATES: dict[str, Template] = {
    "stores_erasure_requested": _t("account", "staff:registration", "name", "link"),
    "stores_request_submitted": _t("orders", "staff:order", "request_id", "pro_bono", "item_count", "link"),
    "stores_quote_ready": _t("orders", CUSTOMER, "request_id", "total", "valid_until", "link"),
    "stores_quote_revised": _t("orders", CUSTOMER, "request_id", "quote_version", "total", "valid_until", "link"),
    "stores_quote_expiring": _t("orders", CUSTOMER, "request_id", "valid_until", "link"),
    "stores_quote_expired": _t("orders", CUSTOMER, "request_id", "link"),
    "stores_agreement_rejected": _t("orders", CUSTOMER, "request_id", "reason", "link"),
    "stores_shipment_sent": _t("orders", CUSTOMER, *_SHIPMENT),
    "stores_shipment_updated": _t("orders", CUSTOMER, *_SHIPMENT),
    "stores_request_delivered": _t("orders", CUSTOMER, "request_id", "pro_bono", "link"),
    "stores_probono_rejected": _t("orders", CUSTOMER, "request_id", "reason", "link"),
    "stores_request_cancelled": _t("orders", CUSTOMER, "request_id", "reason", "link"),
    "stores_request_cancelled_staff": _t("orders", "staff:cancellation", "request_id", "reason", "link"),
    "stores_quote_declined": _t("orders", "staff:cancellation", "request_id", "reason", "link"),
    "stores_signed_agreement_received": _t("orders", "staff:order", "request_id", "link"),
    "stores_payment_proof_received": _t("orders", "staff:order", "request_id", "link"),
    "stores_invoice_ready": _t("invoices", CUSTOMER, *_INVOICE),
    "stores_invoice_created_staff": _t("invoices", "staff:invoice", *_INVOICE),
    "stores_invoice_generated_staff": _t("invoices", "staff:invoice", "request_id", "link"),
    "stores_stock_low": _t("alerts", "staff:lowStock", "product_id", "available", "threshold", "link"),
    "stores_reservation_failed": _t("alerts", "staff:order", "request_id", "short_lines", "link"),
}


def outbound_id(source_event_id: str, route: str, template: str, recipient: str) -> uuid.UUID:
    """The same id for the same mail to the same person, whenever it is computed."""
    return uuid.uuid5(_NAMESPACE, f"{source_event_id}|{route}|{template}|{recipient.lower()}")


def account_uuid(value: Any) -> str | None:
    """The canonical form of an account id of the suite's sign-in service, or None when it is not one."""
    if not isinstance(value, str) or not _UUID.match(value):
        return None
    return str(uuid.UUID(value))


def without_addresses(value: Any) -> Any:
    """`data` with every email address taken out of its strings (a reason or a name typed by a person)."""
    if isinstance(value, str):
        return _ADDRESS.sub(REMOVED, value)
    if isinstance(value, dict):
        return {k: without_addresses(v) for k, v in value.items()}
    if isinstance(value, list):
        return [without_addresses(v) for v in value]
    return value


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _shown(value: Any) -> Any:
    """A number stays a number; a missing value is sent empty, never null."""
    return "" if value is None else value


@dataclass(frozen=True)
class Draft:
    """One kind of mail an event calls for, before its recipients are known."""

    template: str
    data: dict[str, Any]

    def __post_init__(self) -> None:
        keys = TEMPLATES[self.template].keys
        if set(self.data) != keys:
            # A programming error: the mail service would fail to render it. Fail here, where it is seen.
            raise ValueError(f"{self.template}: data keys {sorted(self.data)} are not {sorted(keys)}")


class Accounts(Protocol):
    async def account(self, account_id: str) -> dict[str, Any] | None: ...
    async def staff_accounts(self, name: str) -> list[str]: ...


class Publisher(Protocol):
    async def publish(self, event: dict[str, Any]) -> None: ...


class KafkaPublisher:
    """Writes the event as plain JSON, keyed by the recipient, and waits for the broker's answer."""

    def __init__(self, producer: Any, topic: str) -> None:
        self.producer, self.topic = producer, topic

    async def publish(self, event: dict[str, Any]) -> None:
        value = json.dumps(event, separators=(",", ":"), ensure_ascii=False).encode()
        key = str(event["recipients"][0]).encode()
        try:
            await self.producer.send_and_wait(self.topic, value=value, key=key)
        except Exception as exc:  # any producer failure: the source event is retried, the id stays the same
            raise Unavailable(f"kafka {self.topic}: {type(exc).__name__}") from exc


class SuiteRouter:
    def __init__(self, s: Settings, accounts: Accounts, publisher: Publisher) -> None:
        self.s, self.accounts, self.publisher = s, accounts, publisher

    # ------------------------------------------------------------------ plumbing

    async def handle(self, event: EventEnvelope) -> int:
        """Write one outbound event for each mail this event calls for; returns how many were written."""
        if event.type in ACCOUNT_ROUTES:
            return 0  # before anything else: no one-time code is claimed here
        build = self.ROUTES.get(event.type)
        if build is None:
            return 0
        age = datetime.now(UTC) - event.occurredAt
        if age > timedelta(hours=self.s.max_event_age_hours):
            log.warning("event too old to email", extra={"type": event.type, "eventId": event.eventId})
            return 0
        written = 0
        for draft in build(self, event):
            template = TEMPLATES[draft.template]
            data = without_addresses(draft.data)
            for recipient in await self.recipients(template.audience, event):
                await self.publisher.publish(
                    {
                        "event_id": str(outbound_id(event.eventId, event.type, draft.template, recipient)),
                        "type": f"{template.category}.{draft.template}",
                        "recipients": [recipient],
                        "template": draft.template,
                        "data": data,
                        "priority": PRIORITY,
                    }
                )
                written += 1
        log.info("mail events written", extra={"type": event.type, "eventId": event.eventId, "sent": written})
        return written

    async def recipients(self, audience: str, event: EventEnvelope) -> list[str]:
        if audience == CUSTOMER:
            account_id = event.payload.get("customer")
            if not account_id:
                return []
            acc = await self.accounts.account(account_id)
            if not acc or acc.get("status") not in ("ACTIVE", None):
                return []  # suspended, erased or gone: no mail
            ids = [account_id]
        else:
            name = audience.removeprefix("staff:")
            ids = await self.accounts.staff_accounts(name)
            if not ids:
                log.warning("staff email list %r is empty: nothing sent for %s", name, event.type)
        out: list[str] = []
        for raw in ids:
            canonical = account_uuid(raw)
            if canonical is None:
                # The mail service would read it as a role name and reach nobody. Never an address in the log.
                log.error(
                    "recipient is not an account id of the sign-in service: not sent",
                    extra={"type": event.type, "eventId": event.eventId, "audience": audience},
                )
            elif canonical not in out:
                out.append(canonical)
        return out

    def shop(self, path: str) -> str:
        return self.s.shop_url + path

    def sia(self, path: str) -> str:
        return self.s.sia_url + path

    # ------------------------------------------------------------------ routes

    def erasure_requested(self, e: EventEnvelope) -> list[Draft]:
        p = e.payload
        name = f"{p.get('firstname') or ''} {p.get('lastname') or ''}".strip()
        # No address here: staff see it on the account page the link opens.
        return [Draft("stores_erasure_requested", {"name": name, "link": self.sia(f"/admin/accounts/{p['userId']}")})]

    def submitted(self, e: EventEnvelope) -> list[Draft]:
        p = e.payload
        return [
            Draft(
                "stores_request_submitted",
                {
                    "request_id": p["orderId"],
                    "pro_bono": p.get("type") == "PROBONO",
                    "item_count": len(p.get("lines") or []),
                    "link": self.sia(f"/requests/{p['orderId']}"),
                },
            )
        ]

    @staticmethod
    def _total(p: dict[str, Any]) -> str:
        return f"{p.get('currency') or 'BBD'} {p['total']}" if p.get("total") else ""

    def quoted(self, e: EventEnvelope) -> list[Draft]:
        p = e.payload
        return [
            Draft(
                "stores_quote_ready",
                {
                    "request_id": p["orderId"],
                    "total": self._total(p),
                    "valid_until": _date(p.get("expiresAt")),
                    "link": self.shop(f"/requests/{p['orderId']}/agreement"),
                },
            )
        ]

    def quote_revised(self, e: EventEnvelope) -> list[Draft]:
        p = e.payload
        return [
            Draft(
                "stores_quote_revised",
                {
                    "request_id": p["orderId"],
                    "quote_version": _shown(p.get("quoteVersion")),
                    "total": self._total(p),
                    "valid_until": _date(p.get("expiresAt")),
                    "link": self.shop(f"/requests/{p['orderId']}/agreement"),
                },
            )
        ]

    def quote_expiring(self, e: EventEnvelope) -> list[Draft]:
        p = e.payload
        return [
            Draft(
                "stores_quote_expiring",
                {
                    "request_id": p["orderId"],
                    "valid_until": _date(p.get("expiresAt")),
                    "link": self.shop(f"/requests/{p['orderId']}/agreement?task=send"),
                },
            )
        ]

    def expired(self, e: EventEnvelope) -> list[Draft]:
        rid = e.payload["orderId"]
        return [Draft("stores_quote_expired", {"request_id": rid, "link": self.shop(f"/requests/{rid}")})]

    def _reason(self, template: str, e: EventEnvelope, link: str) -> Draft:
        p = e.payload
        return Draft(template, {"request_id": p["orderId"], "reason": _text(p.get("reason")), "link": link})

    def agreement_rejected(self, e: EventEnvelope) -> list[Draft]:
        link = self.shop(f"/requests/{e.payload['orderId']}/agreement?task=send")
        return [self._reason("stores_agreement_rejected", e, link)]

    def shipment(self, e: EventEnvelope) -> list[Draft]:
        """One mail per parcel. order.shipment_updated mails only when staff ask; order.shipped is not mailed."""
        p = e.payload
        updated = e.type == "order.shipment_updated"
        if p.get("notifyCustomer") is False or (updated and not p.get("notifyCustomer")):
            return []
        direct = p.get("source") == "SUPPLIER" and p.get("supplier")
        return [
            Draft(
                "stores_shipment_updated" if updated else "stores_shipment_sent",
                {
                    "request_id": p["orderId"],
                    "parcel_items": [
                        {"name": _text(x.get("name")), "quantity": _shown(x.get("qty"))} for x in p.get("items") or []
                    ],
                    "supplier": _text(p["supplier"]) if direct else "",
                    "carrier": _text(p.get("carrierName") or CARRIERS.get(p.get("carrier") or "", p.get("carrier"))),
                    "tracking": _text(p.get("tracking")),
                    "tracking_url": _text(p.get("trackingUrl")),
                    "link": self.shop(f"/requests/{p['orderId']}"),
                },
            )
        ]

    def delivered(self, e: EventEnvelope) -> list[Draft]:
        p = e.payload
        return [
            Draft(
                "stores_request_delivered",
                {
                    "request_id": p["orderId"],
                    "pro_bono": p.get("orderType") == "PROBONO",
                    "link": self.shop(f"/requests/{p['orderId']}"),
                },
            )
        ]

    def probono_rejected(self, e: EventEnvelope) -> list[Draft]:
        return [self._reason("stores_probono_rejected", e, self.shop(f"/requests/{e.payload['orderId']}"))]

    def cancelled(self, e: EventEnvelope) -> list[Draft]:
        rid = e.payload["orderId"]
        return [
            self._reason("stores_request_cancelled", e, self.shop(f"/requests/{rid}")),
            self._reason("stores_request_cancelled_staff", e, self.sia(f"/requests/{rid}")),
        ]

    def declined(self, e: EventEnvelope) -> list[Draft]:
        return [self._reason("stores_quote_declined", e, self.sia(f"/requests/{e.payload['orderId']}"))]

    def document(self, e: EventEnvelope) -> list[Draft]:
        """The same branches as the SMTP path (handlers.py); a generated agreement sends nothing."""
        p = e.payload
        rid, kind = p["orderId"], p.get("kind")
        staff_link, shop_link = self.sia(f"/requests/{rid}"), self.shop(f"/requests/{rid}")
        if e.type == "document.uploaded" and kind == "signed_agreement":
            return [Draft("stores_signed_agreement_received", {"request_id": rid, "link": staff_link})]
        if e.type == "document.uploaded" and kind == "payment_proof":
            return [Draft("stores_payment_proof_received", {"request_id": rid, "link": staff_link})]
        notify = p.get("notify")
        if e.type == "document.generated" and isinstance(notify, dict) and kind in ("invoice", "commercial_invoice"):
            invoice = {
                "request_id": rid,
                "commercial": kind == "commercial_invoice",
                "number": _text(p.get("number")),
                "revision": p["rev"] if isinstance(p.get("rev"), int) else 1,
            }
            out: list[Draft] = []
            if notify.get("customer"):
                out.append(Draft("stores_invoice_ready", {**invoice, "link": shop_link}))
            if notify.get("staff"):
                out.append(Draft("stores_invoice_created_staff", {**invoice, "link": staff_link}))
            return out
        if e.type == "document.generated" and kind in ("invoice", "probono_invoice"):
            return [Draft("stores_invoice_generated_staff", {"request_id": rid, "link": staff_link})]
        return []

    def stock_low(self, e: EventEnvelope) -> list[Draft]:
        p = e.payload
        return [
            Draft(
                "stores_stock_low",
                {
                    "product_id": p["productId"],
                    "available": _shown(p.get("available")),
                    "threshold": _shown(p.get("threshold")),
                    "link": self.sia("/reports/stock"),
                },
            )
        ]

    def reservation_failed(self, e: EventEnvelope) -> list[Draft]:
        p = e.payload
        return [
            Draft(
                "stores_reservation_failed",
                {
                    "request_id": p["orderId"],
                    "short_lines": [
                        {
                            "line_id": _text(x.get("lineId")),
                            "available": _shown(x.get("available")),
                            "requested": _shown(x.get("requested")),
                        }
                        for x in p.get("lines") or []
                    ],
                    "link": self.sia(f"/requests/{p['orderId']}/quote"),
                },
            )
        ]

    ROUTES: ClassVar[dict[str, Callable[[SuiteRouter, EventEnvelope], list[Draft]]]] = {}


SuiteRouter.ROUTES = {
    "user.erasure_requested": SuiteRouter.erasure_requested,
    "order.submitted": SuiteRouter.submitted,
    "order.quoted": SuiteRouter.quoted,
    "order.quote_revised": SuiteRouter.quote_revised,
    "order.quote_expiring": SuiteRouter.quote_expiring,
    "order.expired": SuiteRouter.expired,
    "order.agreement_rejected": SuiteRouter.agreement_rejected,
    "order.shipment_recorded": SuiteRouter.shipment,
    "order.shipment_updated": SuiteRouter.shipment,
    "order.delivered": SuiteRouter.delivered,
    "order.probono_rejected": SuiteRouter.probono_rejected,
    "order.cancelled": SuiteRouter.cancelled,
    "order.declined": SuiteRouter.declined,
    "document.generated": SuiteRouter.document,
    "document.uploaded": SuiteRouter.document,
    "stock.low": SuiteRouter.stock_low,
    "stock.reservation_failed": SuiteRouter.reservation_failed,
}


class Handles(Protocol):
    def handle(self, event: EventEnvelope) -> Awaitable[int]: ...
