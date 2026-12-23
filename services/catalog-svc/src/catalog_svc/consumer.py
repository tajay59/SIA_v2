"""catalog-consumer: keeps catalog copies in step with other services (TAD §4.2).

    python -m catalog_svc.consumer

  inventory.stock.events  stock.changed     -> product.inStock / stockCount (display only)
  media.results           image.processed   -> product.images[] + product.image_added
                                              (target announcement -> the announcement image's status)
Other event types on these topics are ignored. Delivery is at-least-once; both handlers are idempotent.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
from typing import Any

from cimh_common.outbox import EventEnvelope
from cimh_common.redis_client import redis_client

from .announcements import AnnouncementService
from .service import CatalogService
from .store import Store

log = logging.getLogger("catalog.consumer")
TOPICS = ["inventory.stock.events", "media.results"]


def make_handler(service: CatalogService, announcements: AnnouncementService | None = None) -> Any:
    async def handle(event: EventEnvelope) -> None:
        p = event.payload
        if event.type == "image.processed" and p.get("target") == "announcement":
            if not isinstance(p.get("jobId"), str):
                raise ValueError(f"image.processed {event.eventId} lacks jobId")  # -> DLQ
            if p.get("ok") and not (isinstance(p.get("fileId"), str) and isinstance(p.get("url"), str)):
                raise ValueError(f"image.processed {event.eventId} lacks fileId/url")
            if not p.get("ok"):
                log.warning("announcement image failed", extra={"jobId": p["jobId"], "error": p.get("error")})
            await (announcements or AnnouncementService(service.store)).image_processed(p)
            return
        if event.type == "stock.changed":
            if not isinstance(p.get("productId"), str) or not isinstance(p.get("available"), int):
                raise ValueError(f"stock.changed {event.eventId} lacks productId/available")  # -> DLQ
            await service.stock_changed(p, event.occurredAt)
        elif event.type == "image.processed":
            if not isinstance(p.get("productId"), str):
                raise ValueError(f"image.processed {event.eventId} lacks productId")
            if p.get("ok") and not (isinstance(p.get("fileId"), str) and isinstance(p.get("url"), str)):
                raise ValueError(f"image.processed {event.eventId} lacks fileId/url")
            if not p.get("ok"):
                log.warning("image processing failed", extra={"productId": p["productId"], "error": p.get("error")})
            await service.image_processed(p, event.correlationId or event.eventId)

    return handle


async def main() -> None:
    from aiokafka import AIOKafkaProducer
    from pymongo import AsyncMongoClient

    from cimh_common.consume_loop import kafka_security, producer_options, run_service_consumer
    from cimh_common.consumer import IdempotentConsumer
    from cimh_common.logging import configure_logging
    from cimh_common.schema_step import check_at_start
    from cimh_common.settings import env_secret

    configure_logging("catalog-consumer", os.environ.get("LOG_LEVEL", "INFO"))
    db: Any = AsyncMongoClient(env_secret("MONGO_URL"), tz_aware=True)[os.environ.get("MONGO_DB", "inventory")]
    await check_at_start(db, "catalog")  # MONGO_SCHEMA=external: refuse to start on a mismatch
    redis: Any = redis_client(env_secret("REDIS_URL"))
    security = kafka_security(dict(os.environ))
    bootstrap = os.environ["KAFKA_BOOTSTRAP"]
    producer = AIOKafkaProducer(
        bootstrap_servers=bootstrap, **producer_options(os.environ, idempotent=False), **security
    )
    await producer.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    handler = IdempotentConsumer("catalog", make_handler(CatalogService(Store(db))), redis, producer)
    try:
        await run_service_consumer(
            group="catalog", topics=TOPICS, handler=handler, bootstrap=bootstrap, security=security, stop=stop
        )
    finally:
        await producer.stop()


if __name__ == "__main__":
    asyncio.run(main())
