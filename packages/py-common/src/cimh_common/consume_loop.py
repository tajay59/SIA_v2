"""Run an `IdempotentConsumer` against Kafka (TAD §5.4 retry topics then DLQ).

Two loops per service: the main topics, and their `.retry` topics. A retry message carries a not-before
time; the retry loop waits for it before handling (blocking only the retry loop, never the main topics).
Offsets are committed after each message is handled, so a crash redelivers at most the current message,
and the idempotent consumer skips it if it was already applied.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import ssl
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from .consumer import IdempotentConsumer, Message, Outcome

log = logging.getLogger("cimh.consume")


def to_message(record: Any) -> Message:
    return Message(topic=record.topic, value=record.value, key=record.key, headers=list(record.headers or []))


async def consume(
    kafka: Any,
    handler: IdempotentConsumer,
    stop: asyncio.Event,
    *,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    clock: Callable[[], float] = time.time,
) -> None:
    """Handle records from a started aiokafka consumer until `stop` is set."""

    async def wait_or_stop(seconds: float) -> None:
        # Waiting for a retry's not-before time must not delay shutdown.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=seconds)

    pause = sleep or wait_or_stop
    from aiokafka.structs import TopicPartition  # local: py-common doesn't require aiokafka for unit tests

    while not stop.is_set():
        batches = await kafka.getmany(timeout_ms=1000)
        for tp, records in batches.items():
            for record in records:
                msg = to_message(record)
                outcome = await handler.handle(msg)
                while outcome == Outcome.DELAYED and not stop.is_set():
                    await pause(max(0.0, min(30.0, handler.not_before(msg) - clock())))
                    outcome = await handler.handle(msg)
                if stop.is_set() and outcome == Outcome.DELAYED:
                    return  # not committed: redelivered after restart
                await kafka.commit({TopicPartition(tp.topic, tp.partition): record.offset + 1})


SASL_MECHANISMS = ("SCRAM-SHA-512", "SCRAM-SHA-256", "PLAIN")
_TRUE, _FALSE = ("true", "1", "yes", "on"), ("false", "0", "no", "off")


def kafka_security(env: Mapping[str, str]) -> dict[str, Any]:
    """SASL over TLS from KAFKA_SASL_USER, KAFKA_SASL_PASSWORD_FILE, KAFKA_CA_FILE (TR-SEC-7).

    KAFKA_SASL_MECHANISM picks the mechanism (default SCRAM-SHA-512). The transport is always TLS: with
    KAFKA_CA_FILE the broker certificate must chain to that CA, without it to the system's trust store.
    No KAFKA_SASL_USER means a plain connection (dev, CI, staging-lite)."""
    user = env.get("KAFKA_SASL_USER")
    if not user:
        return {}
    mechanism = env.get("KAFKA_SASL_MECHANISM") or SASL_MECHANISMS[0]
    if mechanism not in SASL_MECHANISMS:
        raise ValueError(f"KAFKA_SASL_MECHANISM must be one of {', '.join(SASL_MECHANISMS)}, not {mechanism!r}")
    pw_file = env.get("KAFKA_SASL_PASSWORD_FILE")
    if not pw_file:
        raise ValueError("KAFKA_SASL_PASSWORD_FILE is required when KAFKA_SASL_USER is set")
    with open(pw_file, encoding="utf-8") as fh:
        password = fh.read().strip()
    ca = env.get("KAFKA_CA_FILE")
    return {
        "security_protocol": "SASL_SSL",
        "sasl_mechanism": mechanism,
        "sasl_plain_username": user,
        "sasl_plain_password": password,
        "ssl_context": ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context(),
    }


def producer_options(env: Mapping[str, str], *, idempotent: bool) -> dict[str, Any]:
    """`acks` and idempotence for a producer. KAFKA_IDEMPOTENCE (true/false) overrides `idempotent`, which is
    the producer's own default: on for the outbox relays and document-svc, off for the consumers' retry/DLQ
    producers and media-worker.

    `acks` is always "all": the broker answers once every in-sync replica has the record, so with one broker
    (replication factor 1, `min.insync.replicas=1`) that is the leader's own write.

    Idempotence on: the broker drops a batch it already has when the producer retries after a lost answer.
    It needs the broker to let the user start a producer id (any topic `Write` permission since Kafka 3.0,
    the cluster's `IdempotentWrite` before). Off: delivery is at least once, a retry can write a record twice,
    and order per partition still holds (one request per broker in flight, a failed batch goes back to the
    front). Duplicates are safe either way: every consumer drops a repeated `eventId` (`IdempotentConsumer`),
    and the relay could already publish twice (it removes an outbox entry after the send)."""
    raw = (env.get("KAFKA_IDEMPOTENCE") or "").strip().lower()
    if raw and raw not in _TRUE + _FALSE:
        raise ValueError(f"KAFKA_IDEMPOTENCE must be true or false, not {raw!r}")
    return {"acks": "all", "enable_idempotence": raw in _TRUE if raw else idempotent}


def group_ids(group: str, prefix: str = "") -> tuple[str, str]:
    """Kafka group ids of a service's main and retry loops. `prefix` (KAFKA_GROUP_PREFIX) goes in front of
    both, for a broker that grants `Read` on groups by a name prefix. It does not touch the `processed:` keys
    in Redis, which keep the service's own name (`IdempotentConsumer.group`)."""
    return f"{prefix}{group}", f"{prefix}{group}.retry"


async def run_service_consumer(
    *,
    group: str,
    topics: list[str],
    handler: IdempotentConsumer,
    bootstrap: str,
    security: dict[str, Any],
    stop: asyncio.Event,
    start_at: str = "earliest",
    group_prefix: str | None = None,
) -> None:
    """Start the main and retry loops for `topics` and run them until `stop`.

    `start_at` applies only when the group has no committed offset yet (first deploy): "earliest" replays the
    retained history (state-building consumers), "latest" starts from now (notification-svc: never re-send old
    emails). `group_prefix` defaults to KAFKA_GROUP_PREFIX (empty: the group ids are `group` and
    `group.retry`, as before)."""
    from aiokafka import AIOKafkaConsumer

    main_group, retry_group = group_ids(
        group, os.environ.get("KAFKA_GROUP_PREFIX", "") if group_prefix is None else group_prefix
    )

    def make(subscribed: list[str], group_id: str, reset: str = "earliest") -> Any:
        return AIOKafkaConsumer(
            *subscribed,
            bootstrap_servers=bootstrap,
            group_id=group_id,
            enable_auto_commit=False,
            auto_offset_reset=reset,
            client_id=f"{group_id}-consumer",
            **security,
        )

    # Separate groups: one group with two different subscriptions keeps rebalancing (and stalls both).
    # `<group>.retry` is still covered by the service's prefixed group ACL (deploy/kafka/setup.sh).
    main_c = make(topics, main_group, start_at)
    retry_c = make([f"{t}.retry" for t in topics], retry_group)
    await main_c.start()
    await retry_c.start()
    try:
        await asyncio.gather(consume(main_c, handler, stop), consume(retry_c, handler, stop))
    finally:
        for c in (main_c, retry_c):
            with contextlib.suppress(Exception):
                await c.stop()
