"""document-consumer: renders PDFs from order events (TAD §4.5).

    python -m document_svc.consumer

  order.quoted / order.quote_revised                  -> agreement (the page the customer signs: "view and sign")
                            with CIMH lines            -> cimh_quote
                            (both for the event's quote version; skipped if staff revised again meanwhile)
  order.shipment_recorded   CIMH parcel, ship-to outside Barbados -> commercial_invoice for its lines (customs)
  order.delivered           PAID -> invoice, PROBONO -> probono_invoice
An invoice / commercial invoice is made only when the request has none of that kind yet (one per kind; staff
build, change and void them in SIA), and is recorded with order-svc as the current one (source AUTO).
Each produces document.generated, which order-svc attaches to the request and notification-svc may mail.
Delivery is at-least-once; the file id comes from the event id, so a redelivery rewrites the same file.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
from typing import Any

from cimh_common.clients import tokens_from_env
from cimh_common.outbox import EventEnvelope
from cimh_common.redis_client import redis_client

from .service import DocumentService

log = logging.getLogger("document.consumer")
TOPICS = ["order.events"]
HOME_COUNTRY = "BB"


def make_handler(service: DocumentService) -> Any:
    async def handle(event: EventEnvelope) -> None:
        p, t = event.payload, event.type
        rid = p.get("orderId")
        # order.agreement_requested (choose and sign, before 2026-11-17) is no longer produced; a stray one is ignored.
        if t not in ("order.quoted", "order.quote_revised", "order.shipment_recorded", "order.delivered"):
            return
        if not isinstance(rid, str):
            raise ValueError(f"{t} {event.eventId} lacks orderId")  # -> DLQ
        if t in ("order.quoted", "order.quote_revised"):
            version = p.get("quoteVersion")
            version = version if isinstance(version, int) else None
            await service.generate("agreement", rid, event, quote_version=version)
            ids = p.get("cimhLineIds")
            if ids is None:  # an event written before 2026-11-17: read the CIMH lines from the request
                req = await service.orders.request(rid)
                ids = [x["lineId"] for x in ((req or {}).get("cimhQuote") or {}).get("lines") or []]
            if ids:
                await service.generate("cimh_quote", rid, event, quote_version=version, line_ids=list(ids))
        elif t == "order.shipment_recorded":
            if p.get("source") != "CIMH":
                return  # suppliers ship direct with their own customs papers
            req = await service.orders.request(rid)
            country = ((req or {}).get("shipTo") or {}).get("country")
            if req and country and country != HOME_COUNTRY:
                await service.generate_invoice("commercial_invoice", rid, event, shipment_id=p.get("shipmentId"))
        elif p.get("orderType") == "PROBONO":
            await service.generate("probono_invoice", rid, event)
        else:
            await service.generate_invoice("invoice", rid, event)

    return handle


async def main() -> None:

    from cimh_common.blobs import GRIDFS, file_store_mode, mongo_db
    from cimh_common.consume_loop import kafka_security, producer_options, run_service_consumer
    from cimh_common.consumer import IdempotentConsumer
    from cimh_common.logging import configure_logging
    from cimh_common.settings import env_secret

    from .clients import HttpOrders, KafkaPublisher
    from .config import Settings
    from .files import NoScanner, open_file_store

    configure_logging("document-consumer", os.environ.get("LOG_LEVEL", "INFO"))
    s = Settings.from_env()
    redis: Any = redis_client(env_secret("REDIS_URL"))
    security = kafka_security(dict(os.environ))
    bootstrap = os.environ["KAFKA_BOOTSTRAP"]
    idempotent = producer_options(os.environ, idempotent=True)["enable_idempotence"]
    publisher = KafkaPublisher(bootstrap, security, idempotent=idempotent)
    await publisher.start()
    tokens = tokens_from_env("document")
    if not (s.identity_url and s.order_url and tokens):
        raise RuntimeError("IDENTITY_URL, ORDER_URL, SERVICE_TOKEN_URL and SERVICE_SECRET are required")
    orders = HttpOrders(identity_url=s.identity_url, order_url=s.order_url, tokens=tokens)
    db = mongo_db(s.mongo_url, s.db_name) if file_store_mode(s.file_store) == GRIDFS else None
    files = open_file_store(s.file_store, root=s.data_dir, db=db)
    await files.ensure()
    service = DocumentService(files, orders, publisher, NoScanner())  # renders only; no uploads
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    handler = IdempotentConsumer("document", make_handler(service), redis, publisher._producer)
    try:
        await run_service_consumer(
            group="document", topics=TOPICS, handler=handler, bootstrap=bootstrap, security=security, stop=stop
        )
    finally:
        await publisher.stop()


if __name__ == "__main__":
    asyncio.run(main())
