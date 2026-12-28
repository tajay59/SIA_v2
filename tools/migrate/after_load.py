"""Bring loaded requests up to the release: order-svc's data upgrades, with order-svc's own login (CUTOVER.md §5).

    MONGO_URL_FILE=<file> python after_load.py            in the order service's image (load_rs0.sh after)

Run it after `load_rs0.py load`, and again after the files are attached. The upgrades are part of the schema step, but
that step does them only when it is really run: its look (`--check`), which is what the APP kit goes by, compares the
schema and does not see that new documents came in. Without them staff cannot search migrated requests by name
(`nameKeys`), and a migrated invoice is not the request's current invoice (`invoices`). They only read and update
`orders`, so stores-order may run them. A second run changes nothing. Prints counts only.
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Any


async def upgrade(db: Any, say: Any = print) -> int:
    from order_svc.dbschema import SCHEMA

    total = 0
    for name, run in SCHEMA.upgrades.items():
        changed = int(await run(db))
        say(f"{name:<16}{changed:>6} request(s) changed")
        total += changed
    say("nothing to change" if not total else f"{total} change(s); run it again: it must say nothing to change")
    return total


async def main() -> int:
    from pymongo import AsyncMongoClient

    from cimh_common.schema_step import check_at_start
    from cimh_common.settings import env_secret

    client: Any = AsyncMongoClient(env_secret("MONGO_URL"), tz_aware=True)
    try:
        db = client[os.environ.get("MONGO_DB", "inventory")]
        await check_at_start(db, "order")  # MONGO_SCHEMA=external: stop when the schema is another version's
        await upgrade(db)
    finally:
        await client.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
