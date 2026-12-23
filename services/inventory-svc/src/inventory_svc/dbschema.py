"""What inventory-svc needs in the database, for the schema step (`cimh_common.schema_step`). The collections,
validators and indexes are not listed here: the step reads them from `Store.ensure_indexes`."""

from __future__ import annotations

from typing import Any

from cimh_common.schema_step import ServiceSchema

from .store import Store


async def _ensure(db: Any) -> None:
    await Store(db).ensure_indexes()


SCHEMA = ServiceSchema("inventory", _ensure)
