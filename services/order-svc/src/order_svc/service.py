"""order-svc business rules (PRD O1-O15; BSD §5.10; API orders.openapi.yaml; TAD §7.2).

Every status change is ONE conditional update on (id, status, version): the new status, its history entry
and the outbox events commit together, and a concurrent change makes the second writer fail with 409.
Stock is never touched here: inventory-svc reserves and releases on our events and reports back with
stock.* events (consumer.py); picks go through inventory's internal pick endpoint.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from cimh_common.auth import Principal
from cimh_common.authz import can_see, ensure_can_act
from cimh_common.errors import ProblemError, conflict, forbidden, not_found
from cimh_common.outbox import OutboxEvent, new_event
from cimh_common.paging import clamp_limit, decode_cursor, encode_cursor

from . import domain as d
from .clients import Deps
from .store import Store, now

PUBLIC_LINE = ("lineId", "productId", "product", "qty", "cimhAvailable", "supplier", "picked")


# ---------------------------------------------------------------- small helpers


def iso(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return str(value.astimezone(UTC).isoformat().replace("+00:00", "Z"))
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def aware(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def actor(p: Principal) -> dict[str, str]:
    name = str(p.claims.get("name") or p.email or p.sub)
    return {"id": p.sub, "name": name, "role": p.role}


SYSTEM = {"id": "system", "name": "System", "role": "service"}


# Only what `summary()` reads (lists): order documents carry history, quotes, files and the outbox.
SUMMARY_PROJECTION = {k: 1 for k in (
    "id", "type", "status", "customer", "customerName", "organisationId", "organisationName", "currency",
    "lines.product.name", "quoteExpiresAt", "submittedAt", "createdAt", "updatedAt", "statusAt", "payment",
    "files.kind", "files.deleted", "agreement.total", "total", "version", "invoices.invoice.total",
)}  # fmt: skip
UNPAID = {"type": "PAID", "status": "DELIVERED", "payment.paidAt": None}
# Staff work counts (SIA drawer, dashboard, desk tabs): key -> filter.
WORK_COUNTS = {
    "new": {"status": "SUBMITTED"},
    "quoting": {"status": "QUOTING"},
    "quoted": {"status": "QUOTED"},
    "verify": {"status": "ACCEPTED"},
    "fulfil": {"status": {"$in": ["APPROVED", "PICKING", "PURCHASING"]}},
    "paymentDue": UNPAID,
}


def payment_status(doc: dict[str, Any]) -> str | None:
    """A delivered paid request needs paying: DUE until the customer sends a proof of payment, then PROOF_SENT;
    PAID once staff mark it paid (with or without a proof)."""
    if doc.get("type") != "PAID" or doc.get("status") != "DELIVERED":
        return None
    if (doc.get("payment") or {}).get("paidAt"):  # staff marked it paid
        return "PAID"
    sent = any(f.get("kind") == "payment_proof" and not f.get("deleted") for f in doc.get("files") or [])
    return "PROOF_SENT" if sent else "DUE"


def amount_due(doc: dict[str, Any]) -> str | None:
    """What a delivered paid request owes: the current invoice's total once staff have one with lines (owner,
    2026-11-24), else the signed agreement's total (a migrated request: its legacy total).
    None when nothing above zero is on record (the invoice says it)."""
    if payment_status(doc) is None:
        return None
    ag = doc.get("agreement") or {}
    inv = (doc.get("invoices") or {}).get("invoice") or {}
    if inv.get("total") is not None:
        return d.money_str(inv["total"])
    for value in (ag.get("total"), doc.get("total")):
        try:
            if value is not None and Decimal(str(value)) > 0:
                return d.money_str(value)
        except (ArithmeticError, ValueError):
            continue
    return None


# ---------------------------------------------------------------- invoices (plan 2026-11-24-invoice-crud)

INVOICE_KINDS = ("invoice", "commercial_invoice")
INVOICE_SOURCES = ("STAFF", "AUTO", "LEGACY")


def invoice_number_key(kind: str, number: str) -> str:
    """`invoiceNumbers` entry: kind + the number lower-cased with spaces collapsed ("invoice:2026-014")."""
    return f"{kind}:{' '.join(str(number).split()).lower()}"


def bump_number(last: str) -> str | None:
    """The number after `last`: its last group of digits + 1, zero-padded to the same width ("2026-014" ->
    "2026-015", "INV9" -> "INV10"). None when it has no digits (staff type one)."""
    m = re.search(r"(\d+)(\D*)$", last)
    if not m:
        return None
    digits = m.group(1)
    return last[: m.start(1)] + str(int(digits) + 1).zfill(len(digits)) + m.group(2)


def invoice_total(rec: dict[str, Any]) -> Decimal:
    """As the PDF prints it: sum of qty x unit price, plus fees and shipping, less the discount."""
    sub = sum((d.money(x["unitPrice"]) * int(x["qty"]) for x in rec.get("lines") or []), Decimal("0"))
    return sub + d.money(rec.get("fees") or 0) + d.money(rec.get("shipping") or 0) - d.money(rec.get("discount") or 0)


def invoice_view(rec: dict[str, Any], staff: bool, *, locked: bool) -> dict[str, Any]:
    """The current invoice of one kind. Customers: which PDF it is (number, revision, date). Staff: everything the
    builder needs to reopen it, its earlier copies and whether it is locked (the request is marked paid)."""
    out: dict[str, Any] = {
        "number": rec.get("number"),
        "rev": int(rec.get("rev") or 1),
        "fileId": rec.get("fileId"),
        "date": iso(rec.get("date")),
        "total": d.money_str(rec.get("total")),
    }
    if not staff:
        return out
    lines = rec.get("lines")
    out |= {
        "source": rec.get("source") or "LEGACY",
        "locked": locked,
        "lines": None
        if lines is None
        else [
            {
                "lineId": x.get("lineId"),
                "description": x["description"],
                "qty": int(x["qty"]),
                "unitPrice": d.money_str(x["unitPrice"]),
            }
            for x in lines
        ],
        "fees": d.money_str(rec.get("fees")),
        "discount": d.money_str(rec.get("discount")),
        "shipping": d.money_str(rec.get("shipping")),
        "createdAt": iso(rec.get("createdAt")),
        "updatedAt": iso(rec.get("updatedAt")),
        "revisions": [
            {
                "rev": r.get("rev"),
                "fileId": r.get("fileId"),
                "number": r.get("number"),
                "total": d.money_str(r.get("total")),
                "by": r.get("by"),
                "at": iso(r.get("at")),
            }
            for r in rec.get("revisions") or []
        ],
    }
    return out


# ---------------------------------------------------------------- erasure (user.deleted)

DELETED = "[deleted]"
# Where an Actor {id, name, role} can sit in a request (queried by id; replaced by walking the document).
ACTOR_PATHS = (
    "history.by.id",
    "acceptance.by.id",
    "decline.by.id",
    "cancellation.by.id",
    "agreement.verified.by.id",
    "agreement.rejections.by.id",
    "quotes.sentBy.id",
    "quoteDraft.savedBy.id",
    "purchaseOrders.placedBy.id",
    "invoices.invoice.revisions.by.id",
    "invoices.commercial_invoice.revisions.by.id",
    "invoicesVoided.voided.by.id",
)
CONTACT_FIELDS = ("firstname", "lastname", "email", "tel", "attention")
OPEN_CANCELLABLE = {(t, src) for (t, src, dst) in d.TRANSITIONS if dst == "CANCELLED"}


def _scrub_actors(value: Any, user_id: str) -> Any:
    """Copy of `value` with the person's name replaced in every Actor that carries their id."""
    if isinstance(value, dict):
        out = {k: _scrub_actors(v, user_id) for k, v in value.items()}
        if out.get("id") == user_id and "name" in out:
            out["name"] = DELETED
        return out
    if isinstance(value, list):
        return [_scrub_actors(v, user_id) for v in value]
    return value


def _forget_update(doc: dict[str, Any], user_id: str) -> dict[str, Any] | None:
    """The update that forgets `user_id` in one request, or None when nothing is left to change."""
    sets: dict[str, Any] = {}
    push: dict[str, Any] = {}
    for key in (
        "history",
        "acceptance",
        "decline",
        "cancellation",
        "agreement",
        "quotes",
        "quoteDraft",
        "purchaseOrders",
        "invoices",
        "invoicesVoided",
    ):
        if key in doc and (scrubbed := _scrub_actors(doc[key], user_id)) != doc[key]:
            sets[key] = scrubbed
    if doc.get("customer") == user_id:
        snap = {"firstname": DELETED, "lastname": DELETED, "email": DELETED}
        if doc.get("customerSnapshot") != snap:
            sets["customerSnapshot"] = snap
        if doc.get("customerName") not in (None, DELETED):
            sets["customerName"] = DELETED
            sets["nameKeys"] = d.name_keys(doc.get("organisationName"))
        if doc.get("notes") and doc["notes"] != DELETED:
            sets["notes"] = DELETED
        ship = doc.get("shipTo")
        if isinstance(ship, dict):
            # Ship-to is personal (BSD §8): everything but the country (kept for customs) goes.
            new_ship = {k: (v if k == "country" or v is None else DELETED) for k, v in ship.items()}
            if new_ship != ship:
                sets["shipTo"] = new_ship
        bill = doc.get("billTo")
        if isinstance(bill, dict):
            # Billing stays a financial record: the address is kept, the person's contact details go.
            new_bill = {k: (DELETED if k in CONTACT_FIELDS and v is not None else v) for k, v in bill.items()}
            if new_bill != bill:
                sets["billTo"] = new_bill
        if isinstance(doc.get("acceptance"), dict) and "ip" in doc["acceptance"]:
            base = sets.get("acceptance", doc["acceptance"])
            sets["acceptance"] = {k: v for k, v in base.items() if k != "ip"}  # the IP is personal data
        if (doc["type"], doc["status"]) in OPEN_CANCELLABLE:
            t = now()
            reason = "Account deleted"
            history = sets.get("history", doc.get("history") or [])
            sets |= {
                "status": "CANCELLED",
                "statusAt": t,
                "cancellation": {"by": SYSTEM, "at": t, "reason": reason, "auto": True},
                "history": [
                    *history,
                    {"from": doc["status"], "to": "CANCELLED", "by": SYSTEM, "at": t, "reason": reason},
                ],
            }
            payload = {"orderId": doc["id"], "customer": user_id, "reason": reason, "auto": True}
            push["outbox"] = new_event("order.cancelled", payload, correlation_id=doc["id"]).model_dump(mode="python")
    if not sets and not push:
        return None
    update: dict[str, Any] = {"$set": sets | {"updatedAt": now()}, "$inc": {"version": 1}}
    if push:
        update["$push"] = push
    return update


def invalid(field_name: str, message: str, code: str = "VALIDATION_FAILED") -> ProblemError:
    return ProblemError(422, code, message, errors=[{"field": field_name, "message": message}])


def illegal(src: str, action: str) -> ProblemError:
    return conflict("ORDER_ILLEGAL_TRANSITION", f"'{action}' is not allowed while the request is {src}")


def snapshot(product: dict[str, Any]) -> dict[str, Any]:
    images = [i for i in product.get("images") or [] if isinstance(i, dict)]
    primary = next((i for i in images if i.get("primary")), images[0] if images else None)
    return {
        "name": product.get("name") or product.get("id") or "",
        "make": product.get("make"),
        "modelname": product.get("modelname"),
        "modelnumber": product.get("modelnumber"),
        "type": product.get("type") or "MISC",
        "probono": bool(product.get("probono")),
        "image": (primary or {}).get("url"),
    }


def orderable(product: dict[str, Any] | None) -> bool:
    return bool(product and product.get("active", True) and (product.get("sellable") or product.get("probono")))


def _event(etype: str, doc: dict[str, Any], payload: dict[str, Any], p: Principal | None, cid: str) -> OutboxEvent:
    return new_event(etype, payload, correlation_id=cid or doc["id"], actor_id=p.sub if p else None)


def _move(
    etype: str, doc: dict[str, Any], src: str, dst: str, p: Principal | None, cid: str, reason: str | None = None
) -> OutboxEvent:
    payload: dict[str, Any] = {"orderId": doc["id"], "orderType": doc["type"], "customer": doc["customer"]}
    payload |= {"from": src, "to": dst, "reason": reason}
    return _event(etype, doc, payload, p, cid)


def _lines_payload(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "lineId": ln["lineId"],
            "productId": ln["productId"],
            "qty": ln["qty"],
            "source": d.line_source(ln),
            "supplier": ln.get("supplier"),
        }
        for ln in lines
    ]


# Statuses where a recorded shipment can still be corrected (tracking typo, a late link).
SHIPMENT_EDITABLE = ("PURCHASING", "PICKING", "SHIPPED", "DELIVERED")


@dataclass
class Change:
    """What one action does to a request (besides the status move, version and history)."""

    set: dict[str, Any] = field(default_factory=dict)
    events: list[OutboxEvent] = field(default_factory=list)
    reason: str | None = None
    chain: list[str] = field(default_factory=list)  # further statuses in the same step (DECLINED -> CANCELLED)


Build = Callable[[dict[str, Any], str], Awaitable[Change]]


class OrderService:
    def __init__(self, store: Store, deps: Deps, *, quote_valid_days: int = 30) -> None:
        self.store = store
        self.deps = deps
        self.quote_days = quote_valid_days

    # ================================================================== cart (O1, O12, O13)

    @staticmethod
    def _new_cart(customer: str, t: datetime) -> dict[str, Any]:
        return {
            "id": "CRT" + uuid.uuid4().hex,
            "cartOf": customer,
            "type": None,
            "lines": [],
            "createdAt": t,
            "history": [],
            "outbox": [],
        }

    async def _cart(self, p: Principal) -> dict[str, Any]:
        t = now()
        doc: dict[str, Any] | None = await self.store.orders.find_one_and_update(
            {"customer": p.sub, "status": d.CART},
            {"$setOnInsert": self._new_cart(p.sub, t) | {"version": 1, "updatedAt": t}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:  # upsert with ReturnDocument.AFTER always returns the cart
            raise RuntimeError("cart upsert returned nothing")
        if doc.get("blocked"):
            # Defence in depth: suspension already revokes every session (identity), so this only
            # matters if a token somehow outlives it. Set/cleared by the consumer (user.suspended/reactivated).
            raise forbidden("This account is suspended", code="ACCOUNT_SUSPENDED")
        return doc

    async def set_cart_blocked(self, customer: str, blocked: bool) -> None:
        """user.suspended -> block the cart (created if missing, so the block holds); user.reactivated -> unblock.
        The version bump makes any cart save that read the cart before the block fail with VERSION_CONFLICT."""
        t = now()
        if blocked:
            await self.store.orders.update_one(
                {"customer": customer, "status": d.CART},
                {
                    "$set": {"blocked": True, "updatedAt": t},
                    "$inc": {"version": 1},
                    "$setOnInsert": self._new_cart(customer, t),
                },
                upsert=True,
            )
        else:
            await self.store.orders.update_one(
                {"customer": customer, "status": d.CART, "blocked": True},
                {"$unset": {"blocked": ""}, "$set": {"updatedAt": t}, "$inc": {"version": 1}},
            )

    async def cart(self, p: Principal) -> dict[str, Any]:
        doc = await self._cart(p)
        ids = [ln["productId"] for ln in doc["lines"]]
        live: dict[str, dict[str, Any]] | None = None
        if ids:
            try:
                live = {x["id"]: x for x in await self.deps.products(ids)}
            except ProblemError:
                live = None  # show the stored snapshot; availability unknown while catalog is down
        return self.cart_view(doc, live)

    @staticmethod
    def cart_view(
        doc: dict[str, Any], live: dict[str, dict[str, Any]] | None = None, *, partial: bool = False
    ) -> dict[str, Any]:
        """`live` = catalogue products by id.

        `partial`: only the lines in `live` were looked up; leave the rest unmarked.
        """
        lines = []
        for ln in doc["lines"]:
            item: dict[str, Any] = {"productId": ln["productId"], "qty": ln["qty"], "product": ln["product"]}
            if live is not None and not (partial and ln["productId"] not in live):
                prod = live.get(ln["productId"])
                item["available"] = orderable(prod)
                if prod:
                    item["product"] = snapshot(prod)
            lines.append(item)
        return {
            "version": int(doc["version"]),
            "lines": lines,
            "hasPaidLines": any(not ln["product"]["probono"] for ln in lines),
            "hasProbonoLines": any(ln["product"]["probono"] for ln in lines),
            "updatedAt": iso(doc.get("updatedAt")),
        }

    async def _product(self, product_id: str) -> dict[str, Any]:
        found = await self.deps.products([product_id])
        prod = found[0] if found else None
        if prod is None or prod.get("deleted"):
            raise not_found("No product with this id")
        if not orderable(prod):
            raise invalid("productId", "This product can't be requested", "PRODUCT_UNAVAILABLE")
        return prod

    @staticmethod
    def _check_limit(prod: dict[str, Any], qty: int) -> None:
        cap = prod.get("probonoMaxPerRequest")
        if prod.get("probono") and isinstance(cap, int) and qty > cap:
            raise invalid("qty", f"At most {cap} per request for this Pro Bono item", "PROBONO_LIMIT_EXCEEDED")

    async def _save_cart(self, doc: dict[str, Any], lines: list[dict[str, Any]]) -> dict[str, Any]:
        res = await self.store.orders.find_one_and_update(
            {"_id": doc["_id"], "version": doc["version"]},
            {"$set": {"lines": lines, "updatedAt": now()}, "$inc": {"version": 1}},
            return_document=ReturnDocument.AFTER,
        )
        if res is None:
            raise conflict("VERSION_CONFLICT", "Your cart changed in another window; reload it")
        out: dict[str, Any] = res
        return out

    async def set_line(self, p: Principal, product_id: str, qty: int) -> dict[str, Any]:
        prod = await self._product(product_id)
        self._check_limit(prod, qty)
        doc = await self._cart(p)
        lines = [dict(ln) for ln in doc["lines"]]
        for ln in lines:
            if ln["productId"] == product_id:
                ln["qty"], ln["product"] = qty, snapshot(prod)
                break
        else:
            if len(lines) >= 200:
                raise invalid("productId", "A cart holds at most 200 products")
            lines.append({"productId": product_id, "qty": qty, "product": snapshot(prod), "addedAt": now()})
        return self.cart_view(await self._save_cart(doc, lines), {product_id: prod}, partial=True)

    async def remove_line(self, p: Principal, product_id: str) -> dict[str, Any]:
        doc = await self._cart(p)
        lines = [ln for ln in doc["lines"] if ln["productId"] != product_id]
        if len(lines) != len(doc["lines"]):
            doc = await self._save_cart(doc, lines)
        return self.cart_view(doc)

    async def empty_cart(self, p: Principal) -> None:
        doc = await self._cart(p)
        if doc["lines"]:
            await self._save_cart(doc, [])

    # ================================================================== submission (O2, O3, O14)

    async def submit(self, p: Principal, body: dict[str, Any], cid: str) -> list[dict[str, Any]]:
        cart = await self._cart(p)
        if not cart["lines"]:
            raise invalid("cart", "Your cart is empty")
        live = {x["id"]: x for x in await self.deps.products([ln["productId"] for ln in cart["lines"]])}
        paid: list[dict[str, Any]] = []
        probono: list[dict[str, Any]] = []
        for ln in cart["lines"]:
            prod = live.get(ln["productId"])
            if not orderable(prod) or prod is None:
                msg = f"{ln['product']['name']} can no longer be requested; remove it from your cart"
                raise invalid(ln["productId"], msg, "PRODUCT_UNAVAILABLE")
            self._check_limit(prod, ln["qty"])
            (probono if prod.get("probono") else paid).append({**ln, "product": snapshot(prod)})

        account = await self.deps.account(p.sub) or {}
        first, last = account.get("firstname") or "", account.get("lastname") or ""
        customer_name = f"{first} {last}".strip() or p.email or p.sub
        t = now()
        groups = [(d.PAID, paid), (d.PROBONO, probono)]
        ids = {kind: "ORD" + uuid.uuid4().hex for kind, lines in groups if lines}
        docs = []
        for kind, lines in groups:
            if not lines:
                continue
            rid = ids[kind]
            sibling = next((v for k, v in ids.items() if k != kind), None)
            req_lines = [
                {
                    "lineId": f"L{i}",
                    "productId": ln["productId"],
                    "product": ln["product"],
                    "qty": ln["qty"],
                    "cimhAvailable": None,
                    "source": None,
                    "supplier": None,
                    "reservation": None,
                    "picked": [],
                }
                for i, ln in enumerate(lines, 1)
            ]
            doc: dict[str, Any] = {
                "id": rid,
                "type": kind,
                "status": "SUBMITTED",
                "customer": p.sub,
                "customerSnapshot": {"firstname": first, "lastname": last, "email": account.get("email") or p.email},
                "customerName": customer_name,
                "organisationId": account.get("organisationId", p.org_id),
                "organisationName": account.get("organisationName"),
                "nameKeys": d.name_keys(customer_name, account.get("organisationName")),
                "lines": req_lines,
                "currency": "BBD" if kind == d.PAID else None,  # every new quote is in BBD (owner, 2026-11-16)
                "shipTo": body["shipTo"],
                "billTo": body.get("billTo") or body["shipTo"],
                "notes": body.get("notes"),
                "splitFrom": sibling,
                "version": 1,
                "createdAt": t,
                "updatedAt": t,
                "submittedAt": t,
                "statusAt": t,
                "history": [{"from": None, "to": "SUBMITTED", "by": actor(p), "at": t, "reason": None}],
                "files": [],
                "quotes": [],
            }
            payload = {"orderId": rid, "type": kind, "customer": p.sub, "organisationId": doc["organisationId"]}
            payload |= {"currency": doc["currency"], "lines": _lines_payload(req_lines), "splitFrom": sibling}
            doc["outbox"] = [_event("order.submitted", doc, payload, p, cid).model_dump(mode="python")]
            docs.append(doc)

        async def tx(s: Any) -> None:
            res = await self.store.orders.update_one(
                {"_id": cart["_id"], "version": cart["version"]},
                {"$set": {"lines": [], "updatedAt": t}, "$inc": {"version": 1}},
                session=s,
            )
            if res.matched_count != 1:
                raise conflict("VERSION_CONFLICT", "Your cart changed while submitting; review it and try again")
            await self.store.orders.insert_many(docs, session=s)

        await self.store.transaction(tx)
        return [self.view(doc, p) for doc in docs]

    # ================================================================== reading (O4)

    async def get(self, p: Principal, rid: str) -> dict[str, Any]:
        return self.view(await self._visible(p, rid), p)

    async def _load(self, rid: str) -> dict[str, Any]:
        doc: dict[str, Any] | None = await self.store.orders.find_one({"id": rid, "status": {"$ne": d.CART}})
        if doc is None:
            raise not_found("No request with this id")
        return doc

    async def _visible(self, p: Principal, rid: str) -> dict[str, Any]:
        doc = await self._load(rid)
        if not can_see(p, owner_id=doc["customer"], org_id=doc.get("organisationId"), same_org=True):
            raise not_found("No request with this id")
        return doc

    async def list_requests(
        self, p: Principal, q: dict[str, Any], cursor: str | None, limit: int | None
    ) -> tuple[list[dict[str, Any]], str | None]:
        n = clamp_limit(limit)
        scope = q.get("scope") or "mine"
        filt: dict[str, Any] = {"status": {"$in": q["status"]} if q.get("status") else {"$ne": d.CART}}
        if p.is_staff:
            if q.get("organisationId"):
                filt["organisationId"] = q["organisationId"]
        else:
            if scope == "all":
                raise forbidden("Only staff can list all requests")
            if q.get("organisationId"):
                raise forbidden("Only staff can filter by organisation")
            if scope == "organisation":
                filt["organisationId"] = p.org_id or "\0none"
            else:
                filt["customer"] = p.sub
        if q.get("customer"):
            filt["customer"] = q["customer"] if p.is_staff or scope == "organisation" else p.sub
            if not p.is_staff and scope != "organisation" and q["customer"] != p.sub:
                filt["customer"] = "\0none"
        if q.get("type"):
            filt["type"] = q["type"]
        if q.get("payment") == "due":  # delivered paid requests with no proof of payment yet
            filt["type"] = "PAID"
            filt["status"] = "DELIVERED"
            filt["files"] = {"$not": {"$elemMatch": {"kind": "payment_proof", "deleted": {"$ne": True}}}}
            filt["payment.paidAt"] = None
        elif q.get("payment") == "outstanding":  # staff Open tab: the statuses asked for + delivered paid not yet paid
            unpaid = {"type": "PAID", "status": "DELIVERED", "payment.paidAt": None}
            filt["$and"] = [{"$or": [{"status": filt.pop("status")}, unpaid]}]
        elif q.get("payment") == "settled":  # staff Closed tab: leave out delivered paid requests not yet paid
            filt["$nor"] = [{"type": "PAID", "status": "DELIVERED", "payment.paidAt": None}]
        elif q.get("payment") == "unpaid":  # staff: delivered paid requests not marked paid (with or without a proof)
            filt["type"] = "PAID"
            filt["status"] = "DELIVERED"
            filt["payment.paidAt"] = None
        if q.get("year"):
            y = int(q["year"])
            filt["submittedAt"] = {"$gte": datetime(y, 1, 1, tzinfo=UTC), "$lt": datetime(y + 1, 1, 1, tzinfo=UTC)}
        if q.get("q") and p.is_staff:
            # Prefix match, each branch on an index: ids as typed and as `ORD` + lower-case hex, names via the
            # lower-cased `nameKeys` (a case-insensitive regex can't use an index).
            text = q["q"].strip()
            ids = {text, "ORD" + text[3:].lower() if text[:3].lower() == "ord" else text.lower()}
            filt["$or"] = [{"id": {"$regex": "^" + re.escape(i)}} for i in sorted(ids)]
            filt["$or"].append({"nameKeys": {"$regex": "^" + re.escape(text.lower())}})
        sort = q.get("sort") or "newest"
        field_, desc = {
            "newest": ("submittedAt", True),
            "oldest": ("submittedAt", False),
            "recent": ("statusAt", True),  # latest status change first (SIA desk)
        }.get(sort, ("statusAt", False))
        if cursor:
            value, cid_ = decode_cursor(cursor)
            if isinstance(value, str) and value and field_ != "id":
                value = datetime.fromisoformat(value)
            op = "$lt" if desc else "$gt"
            after = {"$or": [{field_: {op: value}}, {field_: value, "id": {op: cid_}}]}
            filt = {"$and": [filt, after]}
        direction = -1 if desc else 1
        docs = (
            await self.store.orders.find(filt, SUMMARY_PROJECTION)
            .sort([(field_, direction), ("id", direction)])
            .limit(n + 1)
            .to_list()
        )
        nxt = None
        if len(docs) > n:
            docs = docs[:n]
            last = docs[-1]
            nxt = encode_cursor(aware(last.get(field_)), last["id"])
        return [self.summary(x) for x in docs], nxt

    async def work_counts(self, p: Principal) -> dict[str, int]:
        """Exact counts for the staff desk tabs, one indexed count per tab (replaced six capped list calls)."""
        if not p.is_staff:
            raise forbidden("Only staff can count requests")
        keys = list(WORK_COUNTS)
        counts = await asyncio.gather(*(self.store.orders.count_documents(WORK_COUNTS[k]) for k in keys))
        return dict(zip(keys, counts, strict=True))

    # ================================================================== views

    @staticmethod
    def summary(doc: dict[str, Any]) -> dict[str, Any]:
        since = aware(doc.get("statusAt")) or aware(doc.get("updatedAt")) or now()
        names = (ln["product"].get("name") for ln in doc.get("lines") or [] if ln.get("product"))
        return {
            "id": doc["id"],
            "type": doc["type"],
            "status": doc["status"],
            "customer": doc["customer"],
            "customerName": doc.get("customerName") or doc["customer"],
            "organisationId": doc.get("organisationId"),
            "organisationName": doc.get("organisationName"),
            "currency": doc.get("currency"),
            "lineCount": len(doc.get("lines") or []),
            "firstItemName": next(names, None),
            "quoteExpiresAt": iso(doc.get("quoteExpiresAt")) if doc["status"] in d.QUOTE_LIVE else None,
            "submittedAt": iso(doc.get("submittedAt")) or iso(doc.get("createdAt")) or "",
            "updatedAt": iso(doc.get("updatedAt")),
            "waitingDays": max(0, (now() - since).days),
            "paymentStatus": payment_status(doc),
            "amountDue": amount_due(doc),
            "paidAt": iso((doc.get("payment") or {}).get("paidAt")),
            "version": int(doc.get("version") or 1),
        }

    def view(self, doc: dict[str, Any], p: Principal) -> dict[str, Any]:
        staff = p.is_staff
        out = self.summary(doc)
        lines = []
        for ln in doc.get("lines") or []:
            item = {k: ln.get(k) for k in PUBLIC_LINE}
            item["source"] = d.line_source(ln)
            item["picked"] = [
                {"barcode": x.get("barcode"), "pickedBy": x.get("pickedby"), "pickedDate": iso(x.get("pickeddate"))}
                for x in ln.get("picked") or []
            ]
            res = ln.get("reservation")
            item["reservation"] = (
                {"status": res.get("status", "NONE"), **({"units": res.get("units", [])} if staff else {})}
                if isinstance(res, dict)
                else None
            )
            lines.append(item)
        quotes = []
        for qt in doc.get("quotes") or []:
            item = {
                "id": qt["id"],
                "version": qt["version"],
                # Customers see the supplier too: they hold the supplier's own quote (owner, 2026-11-17).
                "supplier": qt.get("supplier"),
                "lines": [
                    {
                        "lineId": x["lineId"],
                        "unitPrice": d.money_str(x["unitPrice"]),
                        "total": d.money_str(x["total"]),
                        "sourceUnitPrice": d.money_str(x.get("sourceUnitPrice")),
                    }
                    for x in qt["lines"]
                ],
                "total": d.money_str(qt["total"]),
                "shippingEstimate": d.money_str(qt.get("shippingEstimate")),
                "sourceShippingEstimate": d.money_str(qt.get("sourceShippingEstimate")),
                "sourceCurrency": qt.get("sourceCurrency"),
                "exchangeRate": qt.get("exchangeRate"),
                "fileIds": list(qt.get("fileIds") or []),
                "expiresAt": iso(qt["expiresAt"]),
                "sentAt": iso(qt.get("sentAt")),
            }
            quotes.append(item)
        cq = doc.get("cimhQuote")
        cimh = None
        if cq:
            cimh = {
                "version": cq["version"],
                "exchangeRate": str(cq["exchangeRate"]) if cq.get("exchangeRate") is not None else None,
                "lines": [],
                "total": d.money_str(cq["total"]),
                "shippingEstimate": d.money_str(cq.get("shippingEstimate")),
                "fileId": cq.get("fileId"),
            }
            for x in cq["lines"]:
                row = {
                    "lineId": x["lineId"],
                    "unitPrice": d.money_str(x["unitPrice"]),
                    "total": d.money_str(x["total"]),
                }
                if staff:
                    row["unitCostBBD"] = d.money_str(x.get("unitCostBBD"))
                cimh["lines"].append(row)
        ag = doc.get("agreement")
        agreement = None
        if ag:
            agreement = {
                "quoteVersion": ag["quoteVersion"],
                "total": d.money_str(ag["total"]),
                "fileId": ag.get("fileId"),
                "signedFileId": ag.get("signedFileId"),
                "verified": self._who(ag.get("verified")),
                "rejections": [{"reason": r.get("reason"), "at": iso(r.get("at"))} for r in ag.get("rejections") or []],
            }
        acc = doc.get("acceptance")
        out |= {
            "lines": lines,
            "shipTo": doc.get("shipTo"),
            "billTo": doc.get("billTo"),
            "notes": doc.get("notes"),
            "splitFrom": doc.get("splitFrom"),
            "quotes": quotes,
            "cimhQuote": cimh,
            "adminFee": d.money_str(doc.get("adminFee")),
            "acceptance": {
                "quoteVersion": acc["quoteVersion"],
                "signedAgreementFileId": acc["agreementFileId"],
                "by": acc["by"],
                "at": iso(acc["at"]),
            }
            if acc
            else None,
            "agreement": agreement,
            "decline": self._who(doc.get("decline")),
            "approval": self._who(doc.get("approval")),
            "rejection": self._who(doc.get("rejection")),
            "shipments": [self._shipment(s, staff) for s in doc.get("shipments") or []],
            "invoice": {"number": doc["invoice"].get("number"), "date": iso(doc["invoice"].get("date"))}
            if doc.get("invoice")
            else None,
            # Replaced and voided invoice PDFs leave the list (staff reach them through `invoices` revisions).
            "files": [
                self._file(f)
                for f in doc.get("files") or []
                if not (f.get("deleted") or f.get("replaced") or f.get("voided"))
            ],
            "invoices": {
                k: invoice_view(rec, staff, locked=payment_status(doc) == "PAID")
                for k, rec in (doc.get("invoices") or {}).items()
                if k in INVOICE_KINDS and isinstance(rec, dict)
            },
            "cancellation": self._who(doc.get("cancellation")),
            "history": [
                {"from": h.get("from"), "to": h["to"], "by": h["by"], "at": iso(h["at"]), "reason": h.get("reason")}
                for h in doc.get("history") or []
            ],
            "allowedActions": self.allowed_actions(doc, p),
        }
        if staff:
            out["voidedInvoices"] = [
                {
                    "kind": v.get("kind"),
                    "number": v.get("number"),
                    "rev": v.get("rev"),
                    "fileId": v.get("fileId"),
                    "total": d.money_str(v.get("total")),
                    "voided": self._who(v.get("voided")),
                }
                for v in doc.get("invoicesVoided") or []
            ]
            out["purchaseOrders"] = [
                {**po, "placedAt": iso(po.get("placedAt"))} for po in doc.get("purchaseOrders") or []
            ]
            draft = doc.get("quoteDraft")
            if draft:
                out["quoteDraft"] = {
                    "supplierQuotes": [
                        {
                            "supplier": s["supplier"],
                            "currency": s.get("currency") or "BBD",
                            "exchangeRate": s.get("exchangeRate"),
                            "shippingEstimate": d.money_str(s.get("shippingEstimate")),
                            "fileIds": s.get("fileIds", []),
                            "lines": [
                                {"lineId": x["lineId"], "unitPrice": d.money_str(x["unitPrice"])} for x in s["lines"]
                            ],
                        }
                        for s in draft.get("supplierQuotes", [])
                    ],
                    "cimh": {
                        "lineIds": list(draft["cimh"].get("lineIds") or []),
                        "exchangeRate": draft["cimh"].get("exchangeRate"),
                        "shippingEstimate": d.money_str(draft["cimh"].get("shippingEstimate")),
                    }
                    if draft.get("cimh")
                    else None,
                    "savedAt": iso(draft.get("savedAt")),
                }
        return out

    @staticmethod
    def _shipment(s: dict[str, Any], staff: bool) -> dict[str, Any]:
        out = {
            "id": s["id"],
            "source": s.get("source"),
            "supplier": s.get("supplier"),
            "lineIds": list(s.get("lineIds") or []),
            "carrier": s["carrier"],
            "carrierName": s.get("carrierName"),
            "tracking": s.get("tracking"),
            "trackingUrl": d.tracking_url(s["carrier"], s.get("tracking"), s.get("trackingLink")),
            "note": s.get("note"),
            "date": iso(s.get("date")),
            "at": iso(s.get("at")),
        }
        if staff:
            out["cost"] = d.money_str(s.get("cost"))
            out["trackingLink"] = s.get("trackingLink")
            out["by"] = s.get("by")
        return out

    @staticmethod
    def _who(v: Any) -> dict[str, Any] | None:
        if not isinstance(v, dict):
            return None
        return {k: (iso(x) if k == "at" else x) for k, x in v.items()}

    @staticmethod
    def _file(f: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": f["id"],
            "kind": f["kind"],
            "name": f.get("name") or f["id"],
            "mime": f.get("mime") or "application/octet-stream",
            "size": int(f.get("size") or 0),
            "quoteVersion": f.get("quoteVersion"),
            "uploadedAt": iso(f.get("uploadedAt")),
            "url": f"/api/documents/v1/files/{f['id']}",
        }

    def allowed_actions(self, doc: dict[str, Any], p: Principal) -> list[str]:
        t, st = doc["type"], doc["status"]
        requester = p.sub == doc["customer"] or p.is_admin
        out: list[str] = []
        if requester and t == d.PAID and st == "QUOTED":
            out += ["accept", "decline"]  # view and sign, or cancel
        who = d.who_may(t, st, "CANCELLED")
        if who and who != "system" and (p.is_staff or (who == "any" and requester)):
            out.append("cancel")
        if p.is_staff:
            if t == d.PAID:
                out += {
                    "SUBMITTED": ["start-quoting"],
                    "QUOTING": ["quote-draft", "send-quote"],
                    "QUOTED": ["quote-draft", "send-quote"],
                    "ACCEPTED": ["reject-agreement", "purchase-orders"],
                    "PURCHASING": ["ship"] if self._unshipped(doc) else [],
                    "SHIPPED": ["deliver"],
                }.get(st, [])
                if st == "PURCHASING" and self._pickable(doc):
                    out.insert(0, "pick")
            else:
                out += {
                    "SUBMITTED": ["approve", "reject"],
                    "APPROVED": ["pick"],
                    "PICKING": ["pick", "ship"],
                    "SHIPPED": ["deliver"],
                }.get(st, [])
            if doc.get("shipments") and st in SHIPMENT_EDITABLE:
                out.append("edit-shipment")
            if payment_status(doc) in ("DUE", "PROOF_SENT"):
                out.append("mark-paid")
        return out

    @staticmethod
    def _unshipped(doc: dict[str, Any]) -> list[str]:
        done = {x for s in doc.get("shipments") or [] for x in s.get("lineIds") or []}
        return [ln["lineId"] for ln in doc.get("lines") or [] if ln["lineId"] not in done]

    @staticmethod
    def _pickable(doc: dict[str, Any]) -> list[dict[str, Any]]:
        return [ln for ln in doc.get("lines") or [] if doc["type"] == d.PROBONO or d.line_source(ln) == d.CIMH]

    # ================================================================== transitions

    async def _act(
        self, p: Principal, rid: str, version: int, action: str, build: Build, *, who_check: bool = True
    ) -> dict[str, Any]:
        doc = await self._visible(p, rid)
        if action in ("accept", "decline") or (action == "cancel" and not p.is_staff):
            ensure_can_act(p, owner_id=doc["customer"], org_id=doc.get("organisationId"))
        if int(doc.get("version") or 1) != version:
            raise conflict("VERSION_CONFLICT", "The request changed meanwhile; reload it")
        src = doc["status"]
        moves = d.sources(doc["type"], action)
        if src not in moves:
            raise illegal(src, action)
        dst = moves[src]
        who = d.who_may(doc["type"], src, dst) or "staff"
        if who_check and who == "staff" and not p.is_staff:
            raise forbidden("Only staff can do this now")
        change = await build(doc, dst)
        t = now()
        steps = [dst, *change.chain]
        hist, prev = [], src
        for s in steps:
            if s != prev or action == "send-quote":
                hist.append({"from": prev, "to": s, "by": actor(p), "at": t, "reason": change.reason})
            prev = s
        final = steps[-1]
        update: dict[str, Any] = {
            "$set": {"status": final, "updatedAt": t, **({"statusAt": t} if final != src else {}), **change.set},
            "$inc": {"version": 1},
        }
        push: dict[str, Any] = {}
        if hist:
            push["history"] = {"$each": hist}
        if change.events:
            push["outbox"] = {"$each": [e.model_dump(mode="python") for e in change.events]}
        if push:
            update["$push"] = push
        res = await self.store.orders.find_one_and_update(
            {"id": rid, "status": src, "version": version}, update, return_document=ReturnDocument.AFTER
        )
        if res is None:
            raise conflict("VERSION_CONFLICT", "The request changed meanwhile; reload it")
        return self.view(res, p)

    # ---------------------------------------------------------------- paid: quoting (O5, O5a, O7, O15)

    async def start_quoting(self, p: Principal, rid: str, version: int, cid: str) -> dict[str, Any]:
        async def build(doc: dict[str, Any], dst: str) -> Change:
            ask = [{"lineId": ln["lineId"], "productId": ln["productId"], "qty": ln["qty"]} for ln in doc["lines"]]
            avail = {x["lineId"]: bool(x.get("fullQuantity")) for x in await self.deps.availability(ask)}
            lines = [{**ln, "cimhAvailable": avail.get(ln["lineId"], False)} for ln in doc["lines"]]
            return Change(
                set={"lines": lines}, events=[_move("order.quoting_started", doc, doc["status"], dst, p, cid)]
            )

        return await self._act(p, rid, version, "start-quoting", build)

    async def save_draft(self, p: Principal, rid: str, version: int, body: dict[str, Any]) -> dict[str, Any]:
        doc = await self._load(rid)
        if int(doc.get("version") or 1) != version:
            raise conflict("VERSION_CONFLICT", "The request changed meanwhile; reload it")
        if doc["type"] != d.PAID or doc["status"] not in ("QUOTING", "QUOTED"):
            raise illegal(doc["status"], "quote-draft")
        by_id = {ln["lineId"]: ln for ln in doc["lines"]}
        placed: dict[str, str] = {}  # lineId -> the supplier pricing it: a line comes from ONE place (2026-11-17)
        quotes = []
        for i, sq in enumerate(body.get("supplierQuotes") or []):
            rows = []
            for x in sq["lines"]:
                if x["lineId"] not in by_id:
                    raise invalid(f"supplierQuotes[{i}]", f"Unknown line {x['lineId']}")
                if x["lineId"] in placed:
                    name = by_id[x["lineId"]]["product"]["name"]
                    raise invalid(
                        f"supplierQuotes[{i}]",
                        f"{name} is already priced by {placed[x['lineId']]}; a line comes from one supplier",
                        "LINE_SOURCE_CONFLICT",
                    )
                placed[x["lineId"]] = sq["supplier"]
                rows.append({"lineId": x["lineId"], "unitPrice": d.to_db(d.money(x["unitPrice"]))})
            cur_s = sq.get("currency") or "BBD"
            rate_s = sq.get("exchangeRate") if cur_s == "USD" else None
            if rate_s is not None:
                try:
                    d.rate(rate_s)
                except ValueError:
                    raise invalid(
                        f"supplierQuotes[{i}].exchangeRate",
                        "The exchange rate must be more than 0",
                        "EXCHANGE_RATE_REQUIRED",
                    ) from None
            ship = sq.get("shippingEstimate")
            quotes.append(
                {
                    "supplier": sq["supplier"],
                    "currency": cur_s,
                    "exchangeRate": rate_s,
                    "lines": rows,
                    "fileIds": list(sq.get("fileIds") or []),
                    "shippingEstimate": d.to_db(d.money(ship)) if ship is not None else None,
                }
            )
        cimh = body.get("cimh")
        if cimh:
            for lid in cimh.get("lineIds") or []:
                if not by_id.get(lid, {}).get("cimhAvailable"):
                    raise invalid("cimh.lineIds", f"Line {lid} is not fully in CIMH stock")
                if lid in placed:
                    name = by_id[lid]["product"]["name"]
                    raise invalid(
                        "cimh.lineIds",
                        f"{name} is priced by {placed[lid]}; a line comes from CIMH stock or a supplier, not both",
                        "LINE_SOURCE_CONFLICT",
                    )
            ship = cimh.get("shippingEstimate")
            cimh = {
                "lineIds": list(dict.fromkeys(cimh.get("lineIds") or [])),
                "exchangeRate": cimh.get("exchangeRate"),
                "shippingEstimate": d.to_db(d.money(ship)) if ship is not None else None,
            }
        draft = {"supplierQuotes": quotes, "cimh": cimh, "savedBy": actor(p), "savedAt": now()}
        res = await self.store.orders.find_one_and_update(
            {"id": rid, "version": version, "status": doc["status"]},
            {"$set": {"quoteDraft": draft, "updatedAt": now()}, "$inc": {"version": 1}},
            return_document=ReturnDocument.AFTER,
        )
        if res is None:
            raise conflict("VERSION_CONFLICT", "The request changed meanwhile; reload it")
        return self.view(res, p)

    async def send_quote(self, p: Principal, rid: str, version: int, cid: str) -> dict[str, Any]:
        """Fix the source of every line, price it, and make the agreement the customer signs ("view and sign")."""

        async def build(doc: dict[str, Any], dst: str) -> Change:
            fields, payload = await self._compose_quote(doc, p)
            qv = fields["quoteVersion"]
            src = doc["status"]
            reason = None if src == "QUOTING" else f"quote version {qv}"
            if src == "QUOTING":
                event = _event("order.quoted", doc, payload, p, cid)
            else:
                event = _event("order.quote_revised", doc, payload | {"from": src, "to": dst, "reason": reason}, p, cid)
            return Change(set=fields, events=[event], reason=reason)

        return await self._act(p, rid, version, "send-quote", build)

    async def quote_preview(self, rid: str) -> dict[str, Any]:
        """The staff view of the request as Send quote would leave it, without saving anything: document-svc draws
        the agreement preview from it. Same checks as send-quote (422 / 409 when the draft can't be sent yet)."""
        doc = await self._load(rid)
        moves = d.sources(doc["type"], "send-quote") if doc["type"] == d.PAID else {}
        if doc["status"] not in moves:
            raise illegal(doc["status"], "send-quote")
        who = Principal(sub="svc:document", role="staff")
        fields, _ = await self._compose_quote(doc, who)
        return self.view({**doc, **fields, "status": moves[doc["status"]]}, who)

    async def _compose_quote(self, doc: dict[str, Any], p: Principal) -> tuple[dict[str, Any], dict[str, Any]]:
        """Price the draft as the next quote version: the fields send-quote sets and its event payload."""
        draft = doc.get("quoteDraft") or {}
        cur = doc["currency"] or "BBD"
        by_id = {ln["lineId"]: ln for ln in doc["lines"]}
        # A supplier quote without lines (a supplier that was not chosen) is not part of the quote; its files stay.
        priced = [sq for sq in draft.get("supplierQuotes") or [] if sq.get("lines")]
        supplier_of = {x["lineId"]: sq["supplier"] for sq in priced for x in sq["lines"]}
        cimh_cfg = draft.get("cimh") or {}
        cimh_ids = [x for x in dict.fromkeys(cimh_cfg.get("lineIds") or []) if x in by_id]
        both = [x for x in cimh_ids if x in supplier_of]
        if both:
            name = by_id[both[0]]["product"]["name"]
            raise invalid(
                "lines",
                f"{name} is priced from CIMH stock and by {supplier_of[both[0]]}; keep one",
                "LINE_SOURCE_CONFLICT",
            )
        missing = [ln for ln in doc["lines"] if ln["lineId"] not in supplier_of and ln["lineId"] not in cimh_ids]
        if missing:
            names = ", ".join(ln["product"]["name"] for ln in missing)
            raise invalid("lines", f"No source or price yet for {names}", "QUOTE_INCOMPLETE")
        for i, sq in enumerate(priced):
            if sq.get("shippingEstimate") is None:
                raise invalid(
                    f"supplierQuotes[{i}].shippingEstimate",
                    f"Enter the estimated shipping from {sq['supplier']} (0.00 if there is none)",
                    "SHIPPING_ESTIMATE_REQUIRED",
                )
        if cimh_ids and cimh_cfg.get("shippingEstimate") is None:
            raise invalid(
                "cimh.shippingEstimate",
                "Enter the estimated shipping for the items from CIMH stock (0.00 if there is none)",
                "SHIPPING_ESTIMATE_REQUIRED",
            )
        if cimh_ids:
            # The signed agreement promises these units, so check they are still there (units this request
            # already holds count: a revision keeps its own reservation).
            ask = [{"lineId": x, "productId": by_id[x]["productId"], "qty": by_id[x]["qty"]} for x in cimh_ids]
            short = [x for x in await self.deps.availability(ask, doc["id"]) if not x.get("fullQuantity")]
            if short:
                ln = by_id[short[0]["lineId"]]
                raise conflict(
                    "CIMH_STOCK_SHORT",
                    f"Only {short[0].get('available', 0)} of {ln['qty']} {ln['product']['name']} are in stock "
                    "now; quote it from a supplier",
                )
        fee_bbd = await self.deps.admin_fee()
        raw_rate = cimh_cfg.get("exchangeRate")
        try:
            ex = d.rate(raw_rate) if raw_rate else None
        except ValueError:  # "0" passes the draft pattern; refuse it here instead of failing with a 500
            raise invalid(
                "cimh.exchangeRate", "The exchange rate must be more than 0", "EXCHANGE_RATE_REQUIRED"
            ) from None
        if cur == "USD" and ex is None and (cimh_ids or fee_bbd > 0):
            raise invalid("cimh.exchangeRate", "Enter the BBD-per-USD exchange rate", "EXCHANGE_RATE_REQUIRED")
        t = now()
        qv = int(doc.get("quoteVersion") or 0) + 1
        expires = t + timedelta(days=self.quote_days)
        qty = {ln["lineId"]: ln["qty"] for ln in doc["lines"]}
        total = Decimal("0")
        quotes: list[dict[str, Any]] = []
        shipping: list[dict[str, Any]] = []  # estimated shipping per source, in the request currency
        for i, sq in enumerate(priced):
            # A USD supplier quote on a BBD request is converted line by line (unit price first, then qty), and
            # its shipping at the same rate. Legacy USD requests keep the old rule: prices are already in USD.
            src_cur = sq.get("currency") or "BBD"
            convert = cur == "BBD" and src_cur == "USD"
            sq_rate = None
            if convert:
                try:
                    sq_rate = d.rate(sq.get("exchangeRate")) if sq.get("exchangeRate") else None
                except ValueError:
                    sq_rate = None
                if sq_rate is None:
                    raise invalid(
                        f"supplierQuotes[{i}].exchangeRate",
                        f"Enter the BBD-per-USD exchange rate for {sq['supplier']}",
                        "EXCHANGE_RATE_REQUIRED",
                    )
            rows, sq_total = [], Decimal("0")
            for x in sq["lines"]:
                src = d.money(x["unitPrice"])
                unit = d.usd_to_bbd(src, sq_rate) if sq_rate is not None else src
                line_total = d.money(unit * qty[x["lineId"]])
                sq_total += line_total
                row = {"lineId": x["lineId"], "unitPrice": d.to_db(unit), "total": d.to_db(line_total)}
                if convert:
                    row["sourceUnitPrice"] = d.to_db(src)
                rows.append(row)
            ship_src = d.money(sq["shippingEstimate"])
            ship = d.usd_to_bbd(ship_src, sq_rate) if sq_rate is not None else ship_src
            total += sq_total + ship
            shipping.append({"source": d.SUPPLIER, "supplier": sq["supplier"], "amount": ship})
            quotes.append(
                {
                    "id": "QTE" + uuid.uuid4().hex,
                    "version": qv,
                    "supplier": sq["supplier"],
                    "sourceCurrency": src_cur if convert else None,
                    "exchangeRate": str(sq_rate) if sq_rate is not None else None,
                    "lines": rows,
                    "total": d.to_db(sq_total),
                    "shippingEstimate": d.to_db(ship),
                    "sourceShippingEstimate": d.to_db(ship_src) if convert else None,
                    "fileIds": sq.get("fileIds", []),
                    "expiresAt": expires,
                    "sentAt": t,
                    "sentBy": actor(p),
                }
            )
        cimh_quote = None
        if cimh_ids:
            prods = {x["id"]: x for x in await self.deps.products([by_id[x]["productId"] for x in cimh_ids])}
            rows, cq_total = [], Decimal("0")
            for ln in doc["lines"]:
                if ln["lineId"] not in cimh_ids:
                    continue
                cost = (prods.get(ln["productId"]) or {}).get("cost")
                if cost in (None, ""):
                    raise invalid(ln["lineId"], f"{ln['product']['name']} has no catalogue cost", "QUOTE_INCOMPLETE")
                unit = d.convert_bbd(d.money(cost), cur, ex)
                line_total = d.money(unit * ln["qty"])
                cq_total += line_total
                rows.append(
                    {
                        "lineId": ln["lineId"],
                        "unitCostBBD": d.to_db(d.money(cost)),
                        "unitPrice": d.to_db(unit),
                        "total": d.to_db(line_total),
                    }
                )
            ship = d.convert_bbd(d.money(cimh_cfg["shippingEstimate"]), cur, ex)
            total += cq_total + ship
            shipping.append({"source": d.CIMH, "supplier": None, "amount": ship})
            cimh_quote = {
                "version": qv,
                "exchangeRate": str(ex) if ex is not None else None,
                "lines": rows,
                "total": d.to_db(cq_total),
                "shippingEstimate": d.to_db(ship),
                "fileId": None,
            }
        fee = d.convert_bbd(fee_bbd, cur, ex) if fee_bbd > 0 else Decimal("0")
        total += fee
        lines = []
        for ln in doc["lines"]:
            base = {k: v for k, v in ln.items() if k != "choice"}
            if ln["lineId"] in cimh_ids:
                # Inventory reserves CIMH lines on this event (D2). A line that stays CIMH keeps a reservation
                # it already has (an unchanged revision is a no-op for inventory); others wait for stock.reserved.
                held = ln.get("reservation") if d.line_source(ln) == d.CIMH else None
                keep = isinstance(held, dict) and held.get("status") == "RESERVED"
                res = held if keep else {"status": "NONE", "units": []}
                lines.append({**base, "source": d.CIMH, "supplier": None, "reservation": res})
            else:
                supplier = supplier_of[ln["lineId"]]
                lines.append({**base, "source": d.SUPPLIER, "supplier": supplier, "reservation": None})
        old = doc.get("agreement") or {}
        agreement = {
            "quoteVersion": qv,
            "total": d.to_db(total),
            "fileId": None,
            "signedFileId": None,
            "verified": None,
            "rejections": old.get("rejections", []),
            "requestedAt": t,
        }
        payload: dict[str, Any] = {
            "orderId": doc["id"],
            "orderType": doc["type"],
            "customer": doc["customer"],
            "quoteVersion": qv,
            "expiresAt": iso(expires),
            "currency": cur,
            "total": d.money_str(total),
            "lines": _lines_payload(lines),
            "shippingEstimates": [{**s, "amount": d.money_str(s["amount"])} for s in shipping],
            "cimhLineIds": cimh_ids,
        }
        fields = {
            "quoteVersion": qv,
            "quoteExpiresAt": expires,
            "cimhQuote": cimh_quote,
            "adminFee": d.to_db(fee),
            "quotes": [*doc.get("quotes", []), *quotes],
            "lines": lines,
            "agreement": agreement,
            "acceptance": None,
        }
        return fields, payload

    # ---------------------------------------------------------------- paid: view and sign (O6, O6a)

    def _quote_live(self, doc: dict[str, Any], quote_version: int) -> None:
        if quote_version != int(doc.get("quoteVersion") or 0):
            raise conflict("QUOTE_OUTDATED", "The quote was revised; download and sign the latest agreement")
        exp = aware(doc.get("quoteExpiresAt"))
        if exp is not None and exp < now():
            raise conflict("QUOTE_EXPIRED", "This quote has expired")

    async def accept(
        self, p: Principal, rid: str, version: int, body: dict[str, Any], ip: str | None, cid: str
    ) -> dict[str, Any]:
        """The customer uploaded the signed agreement of the current quote version: the commitment to pay."""

        async def build(doc: dict[str, Any], dst: str) -> Change:
            qv = int(doc.get("quoteVersion") or 0)
            ag = doc.get("agreement") or {}
            if body["quoteVersion"] != qv or ag.get("quoteVersion") != qv:
                raise conflict("QUOTE_OUTDATED", "The quote was revised; download and sign the latest agreement")
            self._quote_live(doc, qv)
            fid = body["signedAgreementFileId"]
            signed = next(
                (
                    f
                    for f in doc.get("files") or []
                    if f["id"] == fid and f["kind"] == "signed_agreement" and not f.get("deleted")
                ),
                None,
            )
            if signed is None:
                raise invalid("signedAgreementFileId", "Upload the signed agreement first", "AGREEMENT_REQUIRED")
            if fid in {r.get("fileId") for r in ag.get("rejections") or []}:
                raise invalid(
                    "signedAgreementFileId", "CIMH could not accept this signed copy; upload a new one",
                    "AGREEMENT_REQUIRED",
                )  # fmt: skip
            # document-svc stamps the quote version on the upload; older files fall back to the upload time.
            made_for = signed.get("quoteVersion")
            sent, uploaded = aware(ag.get("requestedAt")), aware(signed.get("uploadedAt"))
            stale = made_for != qv if made_for is not None else bool(sent and uploaded and uploaded < sent)
            if stale:
                raise conflict(
                    "QUOTE_OUTDATED",
                    "This signed copy is for an earlier version of the quote; sign the latest agreement",
                )
            lines = [
                {**ln, "reservation": {"status": "NONE", "units": []}}
                if d.line_source(ln) == d.CIMH and not isinstance(ln.get("reservation"), dict)
                else ln
                for ln in doc["lines"]
            ]
            acceptance = {"quoteVersion": qv, "agreementFileId": fid, "by": actor(p), "at": now(), "ip": ip}
            payload = {"orderId": doc["id"], "customer": doc["customer"], "quoteVersion": qv,
                       "lines": _lines_payload(lines)}  # fmt: skip
            return Change(
                set={"lines": lines, "acceptance": acceptance, "agreement.signedFileId": fid},
                events=[_event("order.accepted", doc, payload, p, cid)],
            )

        return await self._act(p, rid, version, "accept", build)

    async def reject_agreement(self, p: Principal, rid: str, version: int, reason: str, cid: str) -> dict[str, Any]:
        """Back to QUOTED: the quote (and the stock held for it) stays; the customer uploads a correct copy."""

        async def build(doc: dict[str, Any], dst: str) -> Change:
            t = now()
            ag = dict(doc.get("agreement") or {})
            rejection = {"by": actor(p), "at": t, "reason": reason, "fileId": ag.get("signedFileId")}
            ag["rejections"] = [*ag.get("rejections", []), rejection]
            ag |= {"signedFileId": None, "verified": None}
            floor = t + timedelta(days=d.RESIGN_DAYS)
            exp = aware(doc.get("quoteExpiresAt"))
            return Change(
                set={"agreement": ag, "acceptance": None, "quoteExpiresAt": max(exp, floor) if exp else floor},
                events=[_move("order.agreement_rejected", doc, doc["status"], dst, p, cid, reason)],
                reason=reason,
            )

        return await self._act(p, rid, version, "reject-agreement", build)

    async def decline(self, p: Principal, rid: str, version: int, reason: str, cid: str) -> dict[str, Any]:
        async def build(doc: dict[str, Any], dst: str) -> Change:
            who = {"by": actor(p), "at": now(), "reason": reason}
            return Change(
                set={"decline": who, "cancellation": {**who, "auto": False}},
                events=[_move("order.declined", doc, doc["status"], dst, p, cid, reason)],
                reason=reason,
                chain=["CANCELLED"],
            )

        return await self._act(p, rid, version, "decline", build)

    async def cancel(self, p: Principal, rid: str, version: int, reason: str, cid: str) -> dict[str, Any]:
        async def build(doc: dict[str, Any], dst: str) -> Change:
            payload = {"orderId": doc["id"], "customer": doc["customer"], "reason": reason, "auto": False}
            return Change(
                set={"cancellation": {"by": actor(p), "at": now(), "reason": reason, "auto": False}},
                events=[_event("order.cancelled", doc, payload, p, cid)],
                reason=reason,
            )

        return await self._act(p, rid, version, "cancel", build)

    async def purchase_orders(
        self, p: Principal, rid: str, version: int, body: dict[str, Any], cid: str
    ) -> dict[str, Any]:
        async def build(doc: dict[str, Any], dst: str) -> Change:
            if body.get("agreementVerified") is not True:
                raise invalid("agreementVerified", "Verify the signed agreement first", "AGREEMENT_NOT_VERIFIED")
            supplier_lines = {ln["lineId"] for ln in doc["lines"] if d.line_source(ln) == d.SUPPLIER}
            covered: set[str] = set()
            t = now()
            pos = []
            for i, po in enumerate(body["purchaseOrders"]):
                bad = [x for x in po["lineIds"] if x not in supplier_lines]
                if bad:
                    raise invalid(f"purchaseOrders[{i}]", f"Not supplier lines: {', '.join(bad)}")
                covered |= set(po["lineIds"])
                pos.append({**po, "placedAt": t, "placedBy": actor(p)})
            if supplier_lines - covered:
                missing = ", ".join(sorted(supplier_lines - covered))
                raise invalid("purchaseOrders", f"No purchase order for {missing}")
            return Change(
                set={"purchaseOrders": pos, "agreement.verified": {"by": actor(p), "at": t}},
                events=[_move("order.purchasing", doc, doc["status"], dst, p, cid)],
            )

        return await self._act(p, rid, version, "purchase", build)

    # ---------------------------------------------------------------- Pro Bono (O12-O14)

    async def approve(self, p: Principal, rid: str, version: int, cid: str) -> dict[str, Any]:
        async def build(doc: dict[str, Any], dst: str) -> Change:
            lines = [{**ln, "reservation": {"status": "NONE", "units": []}} for ln in doc["lines"]]
            payload = {"orderId": doc["id"], "lines": _lines_payload(lines)}
            return Change(
                set={"lines": lines, "approval": {"by": actor(p), "at": now()}},
                events=[_event("order.probono_approved", doc, payload, p, cid)],
            )

        return await self._act(p, rid, version, "approve", build)

    async def reject(self, p: Principal, rid: str, version: int, reason: str, cid: str) -> dict[str, Any]:
        async def build(doc: dict[str, Any], dst: str) -> Change:
            return Change(
                set={"rejection": {"by": actor(p), "at": now(), "reason": reason}},
                events=[_move("order.probono_rejected", doc, doc["status"], dst, p, cid, reason)],
                reason=reason,
            )

        return await self._act(p, rid, version, "reject", build)

    # ---------------------------------------------------------------- fulfilment (O9-O11)

    async def pick(self, p: Principal, rid: str, line_id: str, unit: str, key: str, cid: str) -> dict[str, Any]:
        doc = await self._load(rid)
        st = doc["status"]
        if not (
            (doc["type"] == d.PAID and st == "PURCHASING")
            or (doc["type"] == d.PROBONO and st in ("APPROVED", "PICKING"))
        ):
            raise illegal(st, "pick")
        idx = next((i for i, ln in enumerate(doc["lines"]) if ln["lineId"] == line_id), None)
        if idx is None:
            raise invalid("lineId", f"Unknown line {line_id}")
        line = doc["lines"][idx]
        if doc["type"] == d.PAID and d.line_source(line) != d.CIMH:
            raise conflict("LINE_NOT_PICKABLE", "Supplier items ship direct to the customer; nothing to pick")
        picked = line.get("picked") or []
        if any(x.get("barcode") == unit for x in picked):
            return self.view(doc, p)  # repeated scan of the same unit
        if len(picked) >= line["qty"]:
            raise conflict("LINE_FULLY_PICKED", "Every unit of this line is already picked")
        if "_" in unit and not unit.startswith(line["productId"] + "_"):
            raise conflict("UNIT_WRONG_PRODUCT", f"This unit is not a {line['product']['name']}")
        await self.deps.pick(unit, rid, p.sub, key)
        t = now()
        update: dict[str, Any] = {
            "$push": {f"lines.{idx}.picked": {"barcode": unit, "pickedby": p.sub, "pickeddate": t}},
            "$set": {"updatedAt": t},
            "$inc": {"version": 1},
        }
        if st == "APPROVED":
            update["$set"] |= {"status": "PICKING", "statusAt": t}
            update["$push"]["history"] = {"from": "APPROVED", "to": "PICKING", "by": actor(p), "at": t, "reason": None}
        res = await self.store.orders.find_one_and_update(
            {"id": rid, "status": st}, update, return_document=ReturnDocument.AFTER
        )
        if res is None:  # status moved meanwhile (e.g. first pick raced): record the pick anyway
            update["$set"] = {k: v for k, v in update["$set"].items() if k not in ("status", "statusAt")}
            update["$push"].pop("history", None)
            res = await self.store.orders.find_one_and_update({"id": rid}, update, return_document=ReturnDocument.AFTER)
        return self.view(res, p)

    async def record_shipment(
        self, p: Principal, rid: str, version: int, body: dict[str, Any], cid: str
    ) -> dict[str, Any]:
        """One parcel: CIMH stock (or Pro Bono) picked lines, or one supplier's lines shipped direct (plan D5).

        Covering the last unshipped line moves the request to SHIPPED in the same conditional update."""
        doc = await self._load(rid)
        st, typ = doc["status"], doc["type"]
        if not ((typ == d.PAID and st == "PURCHASING") or (typ == d.PROBONO and st == "PICKING")):
            raise illegal(st, "ship")
        if int(doc.get("version") or 1) != version:
            raise conflict("VERSION_CONFLICT", "The request changed meanwhile; reload it")
        by_id = {ln["lineId"]: ln for ln in doc["lines"]}
        ids = list(dict.fromkeys(body["lineIds"]))
        unknown = [x for x in ids if x not in by_id]
        if unknown:
            raise invalid("lineIds", f"Unknown lines: {', '.join(unknown)}")
        open_ids = set(self._unshipped(doc))
        done = [x for x in ids if x not in open_ids]
        if done:
            raise conflict("LINE_ALREADY_SHIPPED", f"Already in a shipment: {', '.join(done)}")
        source = body["source"]
        supplier = (body.get("supplier") or "").strip() or None
        if typ == d.PROBONO and source != d.CIMH:
            raise invalid("source", "Pro Bono items ship from CIMH stock")
        if source == d.SUPPLIER and not supplier:
            raise invalid("supplier", "Name the supplier that shipped these items")
        for x in ids:
            ln = by_id[x]
            src = d.CIMH if typ == d.PROBONO else d.line_source(ln)
            if src != source or (source == d.SUPPLIER and ln.get("supplier") != supplier):
                where = "CIMH stock" if source == d.CIMH else supplier
                raise invalid("lineIds", f"{ln['product']['name']} does not come from {where}", "LINE_SOURCE_MISMATCH")
        if source == d.CIMH:
            short = [x for x in ids if len(by_id[x].get("picked") or []) < by_id[x]["qty"]]
            if short:
                raise conflict("PICKING_INCOMPLETE", f"Pick every unit first ({', '.join(short)})")
        else:
            ordered = {x for po in doc.get("purchaseOrders") or [] for x in po.get("lineIds") or []}
            missing = [x for x in ids if x not in ordered]
            if missing:
                raise conflict("NO_PURCHASE_ORDER", f"No purchase order for {', '.join(missing)}")
        fields = self._shipment_fields(body)
        t = now()
        shipment = {
            "id": "SHP" + uuid.uuid4().hex[:24],
            "source": source,
            "supplier": supplier if source == d.SUPPLIER else None,
            "lineIds": ids,
            **fields,
            "by": actor(p),
            "at": t,
        }
        notify = body.get("notifyCustomer", True)
        events = [_event("order.shipment_recorded", doc, self._shipment_payload(doc, shipment, notify), p, cid)]
        if not open_ids - set(ids):

            async def build(cur: dict[str, Any], dst: str) -> Change:
                payload = {"orderId": cur["id"], "orderType": cur["type"], "customer": cur["customer"],
                           "shipments": len(cur.get("shipments") or []) + 1}  # fmt: skip
                return Change(
                    set={"shipments": [*(cur.get("shipments") or []), shipment]},
                    events=[*events, _event("order.shipped", cur, payload, p, cid)],
                )

            return await self._act(p, rid, version, "ship", build)
        return await self._patch(p, doc, version, {"$push": {"shipments": shipment}}, events)

    async def update_shipment(
        self, p: Principal, rid: str, sid: str, version: int, body: dict[str, Any], cid: str
    ) -> dict[str, Any]:
        """Fix a recorded shipment (carrier, tracking, link, date, cost, note); optionally tell the customer again."""
        doc = await self._load(rid)
        if doc["status"] not in SHIPMENT_EDITABLE:
            raise illegal(doc["status"], "edit-shipment")
        if int(doc.get("version") or 1) != version:
            raise conflict("VERSION_CONFLICT", "The request changed meanwhile; reload it")
        idx = next((i for i, s in enumerate(doc.get("shipments") or []) if s["id"] == sid), None)
        if idx is None:
            raise not_found("No shipment with this id")
        old = doc["shipments"][idx]
        merged = {k: old.get(k) for k in ("carrier", "carrierName", "tracking", "trackingLink", "date", "cost", "note")}
        merged |= {k: v for k, v in body.items() if k != "notifyCustomer"}
        if body.get("cost") is None and old.get("cost") is not None:
            merged["cost"] = d.money_str(old["cost"])
        fields = self._shipment_fields(merged)
        shipment = {**old, **fields, "updatedBy": actor(p), "updatedAt": now()}
        notify = bool(body.get("notifyCustomer", False))
        events = [_event("order.shipment_updated", doc, self._shipment_payload(doc, shipment, notify), p, cid)]
        return await self._patch(p, doc, version, {"$set": {f"shipments.{idx}": shipment}}, events)

    @staticmethod
    def _shipment_fields(body: dict[str, Any]) -> dict[str, Any]:
        carrier = body["carrier"]
        tracking = (body.get("tracking") or "").strip() or None
        name = (body.get("carrierName") or "").strip() or None
        link = (body.get("trackingLink") or "").strip() or None
        if carrier != "HAND" and not tracking:
            raise invalid("tracking", "Enter the tracking number", "TRACKING_REQUIRED")
        if carrier == "OTHER":
            if not name:
                raise invalid("carrierName", "Name the carrier")
            if not link or not link.startswith("https://") or len(link) > 500:
                raise invalid("trackingLink", "Paste the carrier's tracking link (https://…)", "TRACKING_URL_INVALID")
        cost = body.get("cost")
        return {
            "carrier": carrier,
            "carrierName": name if carrier == "OTHER" else None,
            "tracking": tracking,
            "trackingLink": link if carrier == "OTHER" else None,
            "date": body["date"],
            "cost": d.to_db(d.money(cost)) if cost not in (None, "") else None,
            "note": body.get("note"),
        }

    @staticmethod
    def _shipment_payload(doc: dict[str, Any], s: dict[str, Any], notify: bool) -> dict[str, Any]:
        return {
            "orderId": doc["id"],
            "orderType": doc["type"],
            "customer": doc["customer"],
            "shipmentId": s["id"],
            "source": s.get("source"),
            "supplier": s.get("supplier"),
            "lineIds": s["lineIds"],
            "items": [
                {"lineId": ln["lineId"], "name": ln["product"]["name"], "qty": ln["qty"]}
                for ln in doc["lines"]
                if ln["lineId"] in s["lineIds"]
            ],
            "carrier": s["carrier"],
            "carrierName": s.get("carrierName"),
            "tracking": s.get("tracking"),
            "trackingUrl": d.tracking_url(s["carrier"], s.get("tracking"), s.get("trackingLink")),
            "notifyCustomer": notify,
        }

    async def _patch(
        self, p: Principal, doc: dict[str, Any], version: int, update: dict[str, Any], events: list[OutboxEvent]
    ) -> dict[str, Any]:
        """A change without a status move: same conditional update (id, status, version) as `_act`."""
        t = now()
        update = {**update, "$inc": {"version": 1}}
        update["$set"] = {**update.get("$set", {}), "updatedAt": t}
        if events:
            push = dict(update.get("$push", {}))
            push["outbox"] = {"$each": [e.model_dump(mode="python") for e in events]}
            update["$push"] = push
        res = await self.store.orders.find_one_and_update(
            {"id": doc["id"], "status": doc["status"], "version": version}, update, return_document=ReturnDocument.AFTER
        )
        if res is None:
            raise conflict("VERSION_CONFLICT", "The request changed meanwhile; reload it")
        return self.view(res, p)

    async def mark_paid(self, p: Principal, rid: str, version: int, body: dict[str, Any]) -> dict[str, Any]:
        """Staff record that a delivered paid request has been paid (owner, 2026-11-23). No status move: the request
        stays DELIVERED; its payment status becomes PAID and it leaves the customer's Payment required list."""
        doc = await self._load(rid)
        if payment_status(doc) not in ("DUE", "PROOF_SENT"):
            if payment_status(doc) == "PAID":
                raise conflict("ALREADY_PAID", "This request is already marked paid")
            raise illegal(doc["status"], "mark-paid")
        if int(doc.get("version") or 1) != version:
            raise conflict("VERSION_CONFLICT", "The request changed meanwhile; reload it")
        payment = {"paidAt": body.get("paidAt") or now(), "by": actor(p), "note": body.get("note"), "markedAt": now()}
        return await self._patch(p, doc, version, {"$set": {"payment": payment}}, [])

    async def deliver(self, p: Principal, rid: str, version: int, body: dict[str, Any], cid: str) -> dict[str, Any]:
        async def build(doc: dict[str, Any], dst: str) -> Change:
            at = body.get("deliveredAt") or now()
            fields: dict[str, Any] = {"deliveredAt": at}
            if body.get("invoiceNumber"):
                fields["invoice"] = {"number": body["invoiceNumber"], "date": at}
            return Change(set=fields, events=[_move("order.delivered", doc, doc["status"], dst, p, cid)])

        return await self._act(p, rid, version, "deliver", build)

    # ================================================================== internal (document-svc) and events

    async def access(self, rid: str, user: str) -> dict[str, Any]:
        """document-svc: may this customer see the request's files (allowed), act on it (canAct), and in what state?

        The role in the accounts directory gives no rights here: document-svc knows staff by their token and reads
        only the state from this answer for them."""
        doc = await self.store.orders.find_one(
            {"id": rid, "status": {"$ne": d.CART}},
            {"customer": 1, "organisationId": 1, "status": 1, "type": 1, "quoteVersion": 1},
        )
        if doc is None:
            raise not_found("No request with this id")
        out: dict[str, Any] = {"allowed": False, "canAct": False, "status": doc["status"], "type": doc.get("type"),
                               "quoteVersion": doc.get("quoteVersion")}  # fmt: skip
        acc = await self.deps.account(user)
        if not acc or acc.get("status") not in (None, "ACTIVE"):
            return out
        if doc["customer"] == user:
            out["allowed"] = out["canAct"] = True
            return out
        org = doc.get("organisationId")
        out["allowed"] = bool(org and acc.get("organisationId") == org)
        return out

    async def internal_get(self, rid: str) -> dict[str, Any]:
        """document-svc renders PDFs from the staff view of the request."""
        return self.view(await self._load(rid), Principal(sub="svc:document", role="staff"))

    async def file_deleted(self, rid: str, fid: str, reason: str | None) -> bool:
        res = await self.store.orders.update_one(
            {"id": rid, "files": {"$elemMatch": {"id": fid, "deleted": {"$ne": True}}}},
            {"$set": {"files.$.deleted": True, "files.$.deletedReason": reason}},
        )
        return bool(res.modified_count)

    async def attach_file(self, rid: str, f: dict[str, Any]) -> bool:
        """Idempotent: a file id is attached once. No version bump (a PDF arriving must not break If-Match)."""
        entry = {k: f.get(k) for k in ("id", "kind", "name", "mime", "size", "sha256", "quoteVersion")}
        entry["uploadedAt"] = aware(f.get("uploadedAt")) or now()
        qv = f.get("quoteVersion")
        extra: dict[str, Any] = {}
        filt: dict[str, Any] = {"id": rid, "status": {"$ne": d.CART}, "files.id": {"$ne": f["id"]}}
        # A generated agreement / CIMH quote becomes the current one only for its own quote version: a PDF that
        # arrives late for a revised quote is kept as a file but never offered for signing.
        if f["kind"] == "agreement":
            extra["agreement.fileId"] = f["id"]
            filt["agreement"] = {"$ne": None}
            if qv is not None:
                filt["agreement.quoteVersion"] = qv
        elif f["kind"] == "cimh_quote":
            extra["cimhQuote.fileId"] = f["id"]
            filt["cimhQuote"] = {"$ne": None}
            if qv is not None:
                filt["cimhQuote.version"] = qv
        res = await self.store.orders.update_one(filt, {"$push": {"files": entry}, "$set": extra})
        if res.matched_count == 0 and extra:  # no agreement/quote to point at: still keep the file
            res = await self.store.orders.update_one(
                {"id": rid, "status": {"$ne": d.CART}, "files.id": {"$ne": f["id"]}}, {"$push": {"files": entry}}
            )
        return bool(res.modified_count)

    # ------------------------------------------------------------------ invoices (document-svc renders, we record)

    async def record_invoice(self, rid: str, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        """document-svc, after rendering a PDF: make it the request's current invoice of `kind` (one per kind).

        `rev` None = a new invoice (409 INVOICE_EXISTS when one is current); otherwise the revision it replaces
        (409 VERSION_CONFLICT when another save came first; 409 INVOICE_LOCKED once the request is marked paid).
        A number used by another invoice of the same kind, voided ones included, is 409 INVOICE_NUMBER_TAKEN. The
        record changes in one conditional update; attaching the new PDF and marking the old one replaced follow
        (both idempotent).
        The request `version` is not bumped (a PDF arriving must not break If-Match)."""
        doc = await self._load(rid)
        cur = (doc.get("invoices") or {}).get(kind)
        expect = body.get("rev")
        label = "commercial invoice" if kind == "commercial_invoice" else "invoice"
        if expect is None and cur is not None:
            raise conflict("INVOICE_EXISTS", f"This request already has a {label}; open it to change it")
        if expect is not None:
            if cur is None:
                raise not_found(f"This request has no {label}")
            if int(cur.get("rev") or 1) != expect:
                raise conflict("VERSION_CONFLICT", f"The {label} changed meanwhile; reload it")
            if payment_status(doc) == "PAID":
                raise conflict("INVOICE_LOCKED", f"The request is marked paid; the {label} can no longer change")
        number = " ".join(str(body["number"]).split())
        key = invoice_number_key(kind, number)
        own = invoice_number_key(kind, cur["number"]) if cur and cur.get("number") else None
        if key != own:
            taken = key in (doc.get("invoiceNumbers") or []) or await self.store.orders.find_one(
                {"invoiceNumbers": key, "id": {"$ne": rid}}, {"_id": 1}
            )
            if taken:
                raise conflict("INVOICE_NUMBER_TAKEN", f"Number {number} is already used by another {label}")
        t = now()
        f = body["file"]
        rev = 1 if cur is None else int(cur.get("rev") or 1) + 1
        lines = [
            {
                "lineId": x.get("lineId"),
                "description": x["description"],
                "qty": int(x["qty"]),
                "unitPrice": d.to_db(d.money(x["unitPrice"])),
            }
            for x in body["lines"]
        ]
        total = invoice_total(body)
        when = body["date"]
        if isinstance(when, str):
            when = datetime.fromisoformat(when)
        if isinstance(when, datetime) and when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        rec = {
            "number": number,
            "rev": rev,
            "fileId": f["id"],
            "date": when,
            "lines": lines,
            "fees": d.to_db(d.money(body.get("fees") or 0)),
            "discount": d.to_db(d.money(body.get("discount") or 0)),
            "shipping": d.to_db(d.money(body.get("shipping") or 0)),
            "total": d.to_db(total),
            # Once staff save over an automatic one, it is theirs.
            "source": (body.get("source") or "STAFF") if cur is None else "STAFF",
            "createdAt": (cur or {}).get("createdAt") or t,
            "updatedAt": t,
            "revisions": [
                *((cur or {}).get("revisions") or []),
                {"rev": rev, "fileId": f["id"], "number": number, "total": d.to_db(total), "by": body["by"], "at": t},
            ],
        }
        filt: dict[str, Any] = {"id": rid, "status": {"$ne": d.CART}}
        if cur is None:
            filt[f"invoices.{kind}"] = {"$exists": False}
        else:
            filt[f"invoices.{kind}.rev"] = int(cur.get("rev") or 1)
        update = {"$set": {f"invoices.{kind}": rec, "updatedAt": t}, "$addToSet": {"invoiceNumbers": key}}
        try:
            res = await self.store.orders.update_one(filt, update)
        except DuplicateKeyError as exc:  # the same number, saved on another request a moment ago
            raise conflict("INVOICE_NUMBER_TAKEN", f"Number {number} is already used by another {label}") from exc
        if res.matched_count == 0:
            if cur is None:
                raise conflict("INVOICE_EXISTS", f"This request already has a {label}; open it to change it")
            raise conflict("VERSION_CONFLICT", f"The {label} changed meanwhile; reload it")
        await self.attach_file(rid, f)
        old = (cur or {}).get("fileId")
        if old and old != f["id"]:
            await self.store.orders.update_one({"id": rid, "files.id": old}, {"$set": {"files.$.replaced": True}})
        return {
            "invoice": invoice_view(rec, True, locked=payment_status(doc) == "PAID"),
            "replacedFileId": old if old != f["id"] else None,
        }

    async def void_invoice(self, rid: str, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        """Withdraw the current invoice of `kind`: it moves to `invoicesVoided` (its number stays taken) and its
        PDF leaves the request's files. Once the request is marked paid only an administrator may (403)."""
        doc = await self._load(rid)
        cur = (doc.get("invoices") or {}).get(kind)
        label = "commercial invoice" if kind == "commercial_invoice" else "invoice"
        if cur is None:
            raise not_found(f"This request has no {label}")
        if int(cur.get("rev") or 1) != body["rev"]:
            raise conflict("VERSION_CONFLICT", f"The {label} changed meanwhile; reload it")
        if payment_status(doc) == "PAID" and not body.get("admin"):
            raise forbidden(f"The request is marked paid: only an administrator can void the {label}")
        t = now()
        voided = {**cur, "kind": kind, "voided": {"by": body["by"], "at": t, "reason": body["reason"]}}
        res = await self.store.orders.update_one(
            {"id": rid, f"invoices.{kind}.rev": int(cur.get("rev") or 1)},
            {"$unset": {f"invoices.{kind}": ""}, "$push": {"invoicesVoided": voided}, "$set": {"updatedAt": t}},
        )
        if res.matched_count == 0:
            raise conflict("VERSION_CONFLICT", f"The {label} changed meanwhile; reload it")
        if cur.get("fileId"):
            await self.store.orders.update_one(
                {"id": rid, "files.id": cur["fileId"]}, {"$set": {"files.$.voided": True}}
            )
        return {"voidedFileId": cur.get("fileId"), "number": cur.get("number"), "rev": cur.get("rev")}

    async def next_invoice_number(self, kind: str) -> str | None:
        """The builder's suggestion: the most recent invoice number of `kind` + 1 (skipping any already taken)."""
        field_name = f"invoices.{kind}.createdAt"
        cursor = self.store.orders.find({field_name: {"$exists": True}}, {f"invoices.{kind}.number": 1})
        latest = await cursor.sort(field_name, -1).limit(1).to_list(1)
        number = ((latest[0].get("invoices") or {}).get(kind) or {}).get("number") if latest else None
        for _ in range(50):
            if not number or not (number := bump_number(number)):
                return None
            if not await self.store.orders.find_one({"invoiceNumbers": invoice_number_key(kind, number)}, {"_id": 1}):
                return number
        return None

    async def stock_reserved(self, payload: dict[str, Any]) -> bool:
        doc = await self.store.orders.find_one({"id": payload["orderId"]})
        if doc is None:
            return False
        units = {x["lineId"]: list(x.get("units") or []) for x in payload["lines"]}
        lines = [
            {**ln, "reservation": {"status": "RESERVED", "units": units[ln["lineId"]]}} if ln["lineId"] in units else ln
            for ln in doc["lines"]
        ]
        await self.store.orders.update_one({"_id": doc["_id"]}, {"$set": {"lines": lines}})
        return True

    async def stock_reservation_failed(self, payload: dict[str, Any]) -> bool:
        doc = await self.store.orders.find_one({"id": payload["orderId"]})
        if doc is None:
            return False
        short = {x["lineId"] for x in payload["lines"]}
        lines = []
        for ln in doc["lines"]:
            if isinstance(ln.get("reservation"), dict):
                status = "FAILED" if ln["lineId"] in short else "NONE"
                ln = {**ln, "reservation": {"status": status, "units": []}}
            lines.append(ln)
        await self.store.orders.update_one({"_id": doc["_id"]}, {"$set": {"lines": lines}})
        return True

    async def stock_released(self, payload: dict[str, Any]) -> bool:
        doc = await self.store.orders.find_one({"id": payload["orderId"]})
        if doc is None:
            return False
        lines = [
            {**ln, "reservation": {**ln["reservation"], "status": "RELEASED"}}
            if isinstance(ln.get("reservation"), dict) and ln["reservation"].get("status") == "RESERVED"
            else ln
            for ln in doc["lines"]
        ]
        await self.store.orders.update_one({"_id": doc["_id"]}, {"$set": {"lines": lines}})
        return True

    # ================================================================== jobs

    async def expire_quotes(self, batch: int = 200) -> int:
        """QUOTED past the quote expiry -> CANCELLED (auto), order.expired published (inventory releases the stock
        held for the quote)."""
        t = now()
        docs = (
            await self.store.orders.find({"status": {"$in": list(d.QUOTE_LIVE)}, "quoteExpiresAt": {"$lt": t}})
            .limit(batch)
            .to_list()
        )
        n = 0
        for doc in docs:
            src = doc["status"]
            reason = "Quote expired"
            event = _move("order.expired", doc, src, "CANCELLED", None, doc["id"], reason)
            res = await self.store.orders.update_one(
                {"_id": doc["_id"], "status": src, "version": doc["version"]},
                {
                    "$set": {
                        "status": "CANCELLED",
                        "updatedAt": t,
                        "statusAt": t,
                        "cancellation": {"by": SYSTEM, "at": t, "reason": reason, "auto": True},
                    },
                    "$inc": {"version": 1},
                    "$push": {
                        "history": {"from": src, "to": "CANCELLED", "by": SYSTEM, "at": t, "reason": reason},
                        "outbox": event.model_dump(mode="python"),
                    },
                },
            )
            n += res.modified_count
        return n

    async def remind_quotes(self, days: int = 3, batch: int = 200) -> int:
        """Live quotes expiring within `days` -> order.quote_expiring, once per expiry date (a revised quote with a
        new expiry gets its own reminder)."""
        t = now()
        docs = (
            await self.store.orders.find(
                {"status": {"$in": list(d.QUOTE_LIVE)}, "quoteExpiresAt": {"$gt": t, "$lte": t + timedelta(days=days)}}
            )
            .limit(batch)
            .to_list()
        )
        n = 0
        for doc in docs:
            exp = aware(doc["quoteExpiresAt"])
            if aware(doc.get("quoteReminderFor")) == exp:
                continue
            version = max((q.get("version", 0) for q in doc.get("quotes") or []), default=0)
            payload = {"orderId": doc["id"], "customer": doc["customer"], "quoteVersion": version,
                       "expiresAt": iso(exp)}  # fmt: skip
            event = new_event("order.quote_expiring", payload, correlation_id=doc["id"])
            res = await self.store.orders.update_one(
                {"_id": doc["_id"], "status": doc["status"], "version": doc["version"]},
                {"$set": {"quoteReminderFor": exp}, "$push": {"outbox": event.model_dump(mode="python")}},
            )
            n += res.modified_count
        return n

    async def forget_person(self, user_id: str) -> int:
        """user.deleted (90-day purge or admin erasure, BSD §8): the person's open requests are cancelled
        (order.cancelled, auto; inventory releases what was held), personal data in their requests becomes
        "[deleted]" (financial fields stay), their name is removed wherever they acted, and their cart is deleted.
        Idempotent: a redelivery finds nothing left to change. Returns the number of requests changed."""
        await self.store.orders.delete_many({"customer": user_id, "status": d.CART})
        filt = {"status": {"$ne": d.CART}, "$or": [{"customer": user_id}] + [{p: user_id} for p in ACTOR_PATHS]}
        changed = 0
        async for doc in self.store.orders.find(filt):
            for _ in range(3):  # a concurrent staff edit bumps version: reload and retry
                update = _forget_update(doc, user_id)
                if update is None:
                    break
                res = await self.store.orders.update_one({"_id": doc["_id"], "version": doc["version"]}, update)
                if res.modified_count:
                    changed += 1
                    break
                reloaded = await self.store.orders.find_one({"_id": doc["_id"]})
                if reloaded is None:
                    break
                doc = reloaded
            else:
                raise RuntimeError(f"request {doc['id']} kept changing while forgetting a person")  # -> retry topic
        return changed

    async def purge_carts(self, days: int = 180, batch: int = 500) -> int:
        """Carts untouched for `days` are emptied (business rule)."""
        cutoff = now() - timedelta(days=days)
        res = await self.store.orders.update_many(
            {"status": d.CART, "updatedAt": {"$lt": cutoff}, "lines.0": {"$exists": True}},
            {"$set": {"lines": [], "updatedAt": now()}, "$inc": {"version": 1}},
        )
        return int(res.modified_count)
