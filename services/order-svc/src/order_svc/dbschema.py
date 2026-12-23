"""What order-svc needs in the database, for the schema step (`cimh_common.schema_step`). The collections,
validators and indexes are not listed here: the step reads them from `Store.ensure_indexes`.

The data upgrades are the ones `main.py` runs at start in `self` mode, in the same order. `customer_names` is
not among them: it asks the identity service about each customer, and that service does not run while the
step does. It stays a background task of order-svc in both modes (it reads and updates `orders`, which needs
no schema right, and it tries again at every start)."""

from __future__ import annotations

from typing import Any

from cimh_common.schema_step import ServiceSchema

from . import upgrade
from .store import Store


async def _ensure(db: Any) -> None:
    await Store(db).ensure_indexes()


async def _view_and_sign(db: Any) -> int:
    return int((await upgrade.view_and_sign(db["orders"]))["linesRenamed"])


async def _shipments(db: Any) -> int:
    return await upgrade.shipments(db["orders"])


async def _name_keys(db: Any) -> int:
    return await upgrade.name_keys(db["orders"])


async def _invoices(db: Any) -> int:
    return int((await upgrade.invoices(db["orders"]))["recordsMade"])


SCHEMA = ServiceSchema(
    "order",
    _ensure,
    upgrades={
        "view_and_sign": _view_and_sign,
        "shipments": _shipments,
        "name_keys": _name_keys,
        "invoices": _invoices,
    },
)
