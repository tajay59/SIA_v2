"""What catalog-svc needs in the database, for the schema step (`cimh_common.schema_step`). The collections,
validators and indexes are not listed here: the step reads them from `Store.ensure_indexes`. The `xuser` view
is declared here (at start-up in `self` mode it is `Store.ensure_view`, from the same pipeline)."""

from __future__ import annotations

from typing import Any

from cimh_common.schema_step import ServiceSchema, View

from .store import XUSER_PIPELINE, Store


async def _ensure(db: Any) -> None:
    await Store(db).ensure_indexes()


SCHEMA = ServiceSchema("catalog", _ensure, views={"xuser": View("product", XUSER_PIPELINE)})
