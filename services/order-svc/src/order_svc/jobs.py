"""Scheduled jobs of order-svc.

    python -m order_svc.jobs            # loop: one leader (leader lock) runs every JOBS_INTERVAL_SECONDS
    python -m order_svc.jobs --once     # run every job once and exit (ops, tests)

Jobs:
  expire_quotes   QUOTED past the quote's 30-day validity -> CANCELLED (auto); `order.expired` is published
                  (inventory releases the CIMH stock held for the quote since it was sent).
  remind_quotes   live quotes expiring within QUOTE_REMINDER_DAYS (3) -> `order.quote_expiring` once per expiry date
                  (notification-svc emails the customer).
  purge_carts     carts untouched for 180 days are emptied (business rule).
Both are idempotent and bounded per run.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
from typing import Any

from .service import OrderService

log = logging.getLogger("order.jobs")


async def run_all(service: OrderService) -> dict[str, int]:
    days = int(os.environ.get("QUOTE_REMINDER_DAYS", "3"))
    return {
        "expired": await service.expire_quotes(),
        "reminded": await service.remind_quotes(days),
        "cartsEmptied": await service.purge_carts(),
    }


async def main(once: bool = False) -> None:
    from pymongo import AsyncMongoClient

    from cimh_common.logging import configure_logging
    from cimh_common.schema_step import check_at_start
    from cimh_common.settings import env_secret
    from cimh_common.shared_state import lock_factory

    from .store import Store

    configure_logging("order-jobs", os.environ.get("LOG_LEVEL", "INFO"))
    db: Any = AsyncMongoClient(env_secret("MONGO_URL"), tz_aware=True)[os.environ.get("MONGO_DB", "inventory")]
    await check_at_start(db, "order")  # MONGO_SCHEMA=external: refuse to start on a mismatch
    service = OrderService(Store(db), deps=None)  # type: ignore[arg-type]  # jobs make no HTTP calls
    if once:
        log.info("jobs done", extra=await run_all(service))
        return
    interval = float(os.environ.get("JOBS_INTERVAL_SECONDS", "900"))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    lock = lock_factory("order", db=db)("ord:jobs", int(interval * 1000))
    while not stop.is_set():
        if await lock.acquire():
            try:
                log.info("jobs done", extra=await run_all(service))
            except Exception:
                log.exception("jobs failed")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    asyncio.run(main(ap.parse_args().once))
