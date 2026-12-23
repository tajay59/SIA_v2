"""notification-consumer: every email (TAD §4.6, APD §7).

    python -m notification_svc.consumer

Consumes identity.user.events, order.events, document.events, inventory.stock.events (group `notification`).
Dedupe by eventId (IdempotentConsumer) plus a per-recipient sent mark (handlers.py): each email goes out once per
event. A failed send (SMTP or a dependency down) raises, so the event goes to the retry topic and, after the
last retry, to the DLQ (alert). Codes are claimed from identity once and never logged.

NOTIFY_MODE=suite: the same topics and routing, but each mail becomes one event on NOTIFY_TOPIC for the suite's
mail service (router.py). The event id is the same on every retry, so no per-recipient mark is kept.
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

from .clients import HttpDirectory, Settings, SmtpMailer
from .handlers import Notifier
from .router import Handles, KafkaPublisher, SuiteRouter

log = logging.getLogger("notification.consumer")
TOPICS = ["identity.user.events", "order.events", "document.events", "inventory.stock.events"]


def make_target(s: Settings, redis: Any, producer: Any, directory: HttpDirectory | None = None) -> Handles:
    """Who handles the events: the SMTP sender (default) or the router for the suite's mail service."""
    directory = directory or HttpDirectory(s, redis)
    if s.notify_mode == "suite":
        return SuiteRouter(s, directory, KafkaPublisher(producer, s.notify_topic))
    return Notifier(s, directory, SmtpMailer(s), redis)


def make_handler(notifier: Handles) -> Any:
    async def handle(event: EventEnvelope) -> None:
        await notifier.handle(event)

    return handle


async def main() -> None:
    from aiokafka import AIOKafkaProducer

    from cimh_common.clients import tokens_from_env
    from cimh_common.consume_loop import kafka_security, producer_options, run_service_consumer
    from cimh_common.consumer import IdempotentConsumer
    from cimh_common.logging import configure_logging
    from cimh_common.settings import env_secret

    configure_logging("notification-consumer", os.environ.get("LOG_LEVEL", "INFO"))
    s = Settings.from_env()
    tokens = tokens_from_env("notification")
    if tokens is None:
        raise RuntimeError("SERVICE_TOKEN_URL and SERVICE_SECRET are required (codes, accounts, email lists)")
    redis: Any = redis_client(env_secret("REDIS_URL"))
    security = kafka_security(dict(os.environ))
    bootstrap = os.environ["KAFKA_BOOTSTRAP"]
    producer = AIOKafkaProducer(
        bootstrap_servers=bootstrap, **producer_options(os.environ, idempotent=False), **security
    )
    await producer.start()
    notifier = make_target(s, redis, producer, HttpDirectory(s, redis, tokens=tokens))
    log.info("notify mode %s", s.notify_mode)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    handler = IdempotentConsumer("notification", make_handler(notifier), redis, producer)
    try:
        await run_service_consumer(
            group="notification",
            topics=TOPICS,
            handler=handler,
            bootstrap=bootstrap,
            security=security,
            stop=stop,
            start_at="latest",  # a new group must not mail the retained history
        )
    finally:
        await producer.stop()


if __name__ == "__main__":
    asyncio.run(main())
