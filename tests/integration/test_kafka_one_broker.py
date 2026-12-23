"""Integration: the event path on ONE broker (replication factor 1, 3 partitions) that enforces ACLs.

The broker here is shaped like a shared single broker: topics made by `deploy/kafka/create-topics.sh` with
REPLICATION=1, PARTITIONS=3, RETRY_PARTITIONS=1, MIN_ISR=1; SCRAM-SHA-512 users; an authorizer that allows
nothing without an ACL; each user holds topic permissions and `Read` on the groups that START with a prefix.
Nobody holds the cluster-level `IdempotentWrite` permission.

    pytest -m integration --no-cov tests/integration/test_kafka_one_broker.py

`ITEST_KAFKA_IMAGE` picks another broker image (default: the version the compose files run).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("testcontainers")
from testcontainers.core.container import DockerContainer

from cimh_common.consume_loop import producer_options, run_service_consumer
from cimh_common.consumer import IdempotentConsumer
from cimh_common.outbox import OutboxRelay, new_event, outbox_push, topic_by_prefix

pytestmark = pytest.mark.integration

IMAGE = os.environ.get("ITEST_KAFKA_IMAGE", "apache/kafka:3.9.0")
BIN = "/opt/kafka/bin"
TOPIC = "order.events"
PREFIX = "itest-"  # KAFKA_GROUP_PREFIX on this broker
RELAY, CONSUMER, NOBODY = "itest-relay", "itest-order", "itest-nobody"
MAIN_TOPICS = [
    "identity.user.events",
    "catalog.product.events",
    "inventory.stock.events",
    "order.events",
    "document.events",
    "media.jobs",
    "media.results",
    "audit.events",
]


@dataclass
class Broker:
    admin: str  # plain listener, super user: the tests' own reads and writes
    sasl: str  # the listener the services would use: SCRAM + ACLs
    secret: str
    described: str  # `kafka-topics.sh --describe`
    acls: str  # `kafka-acls.sh --list`

    def security(self, user: str) -> dict[str, Any]:
        """What `kafka_security` gives, without TLS (the test broker has no certificate)."""
        return {
            "security_protocol": "SASL_PLAINTEXT",
            "sasl_mechanism": "SCRAM-SHA-512",
            "sasl_plain_username": user,
            "sasl_plain_password": self.secret,
        }


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _until_ready(container: DockerContainer, argv: list[str], seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if container.exec(argv).exit_code == 0:
            return
        time.sleep(1)
    out, err = container.get_logs()
    raise TimeoutError(f"broker not ready after {seconds}s: {(out + err).decode(errors='replace')[-3000:]}")


def _exec(container: DockerContainer, *argv: str) -> str:
    code, out = container.exec(list(argv))
    text = out.decode(errors="replace") if isinstance(out, bytes) else str(out)
    assert code == 0, f"{argv[:3]} failed ({code}): {text[-2000:]}"
    return text


@pytest.fixture(scope="module")
def broker() -> Iterator[Broker]:
    admin_port, sasl_port = _free_port(), _free_port()
    c = (
        DockerContainer(IMAGE)
        .with_bind_ports(admin_port, admin_port)
        .with_bind_ports(sasl_port, sasl_port)
        .with_env("KAFKA_NODE_ID", "1")
        .with_env("KAFKA_PROCESS_ROLES", "broker,controller")
        .with_env("KAFKA_LISTENERS", f"ADMIN://:{admin_port},CLIENT://:{sasl_port},CONTROLLER://:9093")
        .with_env("KAFKA_ADVERTISED_LISTENERS", f"ADMIN://localhost:{admin_port},CLIENT://localhost:{sasl_port}")
        .with_env("KAFKA_LISTENER_SECURITY_PROTOCOL_MAP", "ADMIN:PLAINTEXT,CLIENT:SASL_PLAINTEXT,CONTROLLER:PLAINTEXT")
        .with_env("KAFKA_INTER_BROKER_LISTENER_NAME", "ADMIN")
        .with_env("KAFKA_CONTROLLER_LISTENER_NAMES", "CONTROLLER")
        .with_env("KAFKA_CONTROLLER_QUORUM_VOTERS", "1@localhost:9093")
        .with_env("KAFKA_SASL_ENABLED_MECHANISMS", "SCRAM-SHA-512")
        .with_env(
            "KAFKA_LISTENER_NAME_CLIENT_SCRAM___SHA___512_SASL_JAAS_CONFIG",
            "org.apache.kafka.common.security.scram.ScramLoginModule required;",
        )
        .with_env("KAFKA_AUTHORIZER_CLASS_NAME", "org.apache.kafka.metadata.authorizer.StandardAuthorizer")
        .with_env("KAFKA_SUPER_USERS", "User:ANONYMOUS")  # the plain listeners (admin, controller)
        .with_env("KAFKA_ALLOW_EVERYONE_IF_NO_ACL_FOUND", "false")
        .with_env("KAFKA_AUTO_CREATE_TOPICS_ENABLE", "false")
        .with_env("KAFKA_DEFAULT_REPLICATION_FACTOR", "1")
        .with_env("KAFKA_MIN_INSYNC_REPLICAS", "1")
        .with_env("KAFKA_OFFSETS_TOPIC_REPLICATION_FACTOR", "1")
        .with_env("KAFKA_TRANSACTION_STATE_LOG_REPLICATION_FACTOR", "1")
        .with_env("KAFKA_TRANSACTION_STATE_LOG_MIN_ISR", "1")
        .with_env("KAFKA_GROUP_INITIAL_REBALANCE_DELAY_MS", "0")
        .with_env("KAFKA_HEAP_OPTS", "-Xms256m -Xmx384m")
    )
    c.start()
    try:
        at = f"localhost:{admin_port}"
        _until_ready(c, [f"{BIN}/kafka-topics.sh", "--bootstrap-server", at, "--list"], 180)

        # 1. The repo's own topic script, with the single-broker settings.
        script = (Path(__file__).parents[2] / "deploy" / "kafka" / "create-topics.sh").read_text(encoding="utf-8")
        settings = [f"BOOTSTRAP={at}", "REPLICATION=1", "PARTITIONS=3", "RETRY_PARTITIONS=1", "MIN_ISR=1"]
        _exec(c, "env", *settings, "bash", "-c", script)

        # 2. Users and ACLs: what a relay and a consuming service get, and a user with nothing.
        secret = uuid.uuid4().hex
        acl = f"{BIN}/kafka-acls.sh --bootstrap-server {at} --add --force"
        steps = [
            f"{BIN}/kafka-configs.sh --bootstrap-server {at} --alter --entity-type users --entity-name {user}"
            f" --add-config 'SCRAM-SHA-512=[password={secret}]'"
            for user in (RELAY, CONSUMER, NOBODY)
        ] + [
            f"{acl} --allow-principal User:{RELAY} --operation Write --operation Describe --topic {TOPIC}",
            f"{acl} --allow-principal User:{CONSUMER} --operation Read --operation Describe"
            f" --topic {TOPIC} --topic {TOPIC}.retry",
            f"{acl} --allow-principal User:{CONSUMER} --operation Write --operation Describe"
            f" --topic {TOPIC}.retry --topic {TOPIC}.dlq",
            f"{acl} --allow-principal User:{CONSUMER} --operation Read --group {CONSUMER}"
            " --resource-pattern-type prefixed",
        ]
        _exec(c, "bash", "-c", "set -e\n" + "\n".join(steps))
        described = _exec(c, f"{BIN}/kafka-topics.sh", "--bootstrap-server", at, "--describe")
        acls = _exec(c, f"{BIN}/kafka-acls.sh", "--bootstrap-server", at, "--list")
        yield Broker(admin=at, sasl=f"localhost:{sasl_port}", secret=secret, described=described, acls=acls)
    finally:
        c.stop()


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


async def _read_until(bootstrap: str, topic: str, enough: Any, wait_s: float = 60.0) -> list[Any]:
    """Every record of `topic` from the start, read on the admin listener until `enough(records)`."""
    from aiokafka import AIOKafkaConsumer

    consumer = AIOKafkaConsumer(topic, bootstrap_servers=bootstrap, group_id=None, auto_offset_reset="earliest")
    await consumer.start()
    out: list[Any] = []
    try:
        deadline = asyncio.get_running_loop().time() + wait_s
        while not enough(out) and asyncio.get_running_loop().time() < deadline:
            for records in (await consumer.getmany(timeout_ms=500)).values():
                out.extend(records)
    finally:
        await consumer.stop()
    return out


async def _wait(condition: Any, seconds: float, what: str) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.25)


def _payload(record: Any) -> dict[str, Any]:
    """Payload of an event record; empty for anything else the other tests wrote to the topic."""
    try:
        body = json.loads(record.value)
    except ValueError:
        return {}
    if not isinstance(body, dict) or not isinstance(body.get("payload"), dict):
        return {}
    return {**body["payload"], "eventId": body.get("eventId")}


# ------------------------------------------------------------------ topic shape


def test_topic_script_makes_the_single_broker_shape(broker: Broker) -> None:
    shape = {
        m.group(1): (int(m.group(2)), int(m.group(3)), m.group(4))
        for m in re.finditer(
            r"Topic: (\S+)\s.*?PartitionCount: (\d+)\s+ReplicationFactor: (\d+)\s+Configs: (\S*)", broker.described
        )
    }
    for topic in MAIN_TOPICS:
        assert shape[topic][:2] == (3, 1), topic
        assert shape[f"{topic}.retry"][:2] == (1, 1), topic
        assert shape[f"{topic}.dlq"][:2] == (1, 1), topic
    assert all("min.insync.replicas=1" in cfg for t, (_, _, cfg) in shape.items() if not t.startswith("__"))
    assert "cleanup.policy=compact" in shape["identity.user.events"][2]
    assert "retention.ms=604800000" in shape["order.events"][2]


def test_nobody_holds_a_cluster_permission(broker: Broker) -> None:
    assert "resourceType=TOPIC" in broker.acls  # the listing is not empty
    assert "resourceType=CLUSTER" not in broker.acls
    assert "IDEMPOTENT_WRITE" not in broker.acls


# ------------------------------------------------------------------ relay -> topic -> consumer


@pytest.mark.parametrize("idempotence", ["true", "false"])
def test_relay_to_consumer_keeps_order_per_key(stack: Any, broker: Broker, idempotence: str) -> None:
    """Outbox -> relay (as the relay's user) -> 3 partitions -> consumer loops (as the service's user, in a
    prefixed group), with the relay's producer idempotent and not."""
    run = uuid.uuid4().hex[:8]
    keys = [f"ORD{run}{i:02d}" for i in range(12)]

    def event(key: str, seq: int) -> Any:
        return new_event("order.step", {"run": run, "key": key, "seq": seq}, correlation_id="itest", actor_id="t")

    async def scenario() -> tuple[list[tuple[str, int]], list[Any], int]:
        import redis.asyncio as aioredis
        from aiokafka import AIOKafkaProducer
        from pymongo import AsyncMongoClient

        coll = AsyncMongoClient(stack.mongo_url, tz_aware=True)[f"itest_{run}"]["requests"]
        await coll.insert_many(
            [{"id": k, "outbox": [event(k, n).model_dump(mode="python") for n in range(5)]} for k in keys]
        )
        relay_producer = AIOKafkaProducer(
            bootstrap_servers=broker.sasl,
            **producer_options({"KAFKA_IDEMPOTENCE": idempotence}, idempotent=True),
            **broker.security(RELAY),
        )
        await asyncio.wait_for(relay_producer.start(), 30)
        relay = OutboxRelay(coll, relay_producer, topic_by_prefix({"order.": TOPIC}))
        sent = await asyncio.wait_for(relay.sweep(), 60)
        for k in keys:  # a later change of each entity
            await coll.update_one({"id": k}, outbox_push(event(k, 5)))
        sent += await asyncio.wait_for(relay.sweep(), 60)
        assert await coll.count_documents({"outbox.0": {"$exists": True}}) == 0, "outboxes drained"

        seen: list[tuple[str, int]] = []

        async def handle(evt: Any) -> None:
            if evt.payload.get("run") == run:
                seen.append((evt.payload["key"], evt.payload["seq"]))

        redis = aioredis.from_url(stack.redis_url)
        retry_producer = AIOKafkaProducer(
            bootstrap_servers=broker.sasl, **producer_options({}, idempotent=False), **broker.security(CONSUMER)
        )
        await asyncio.wait_for(retry_producer.start(), 30)
        stop = asyncio.Event()
        handler = IdempotentConsumer(f"order-{run}", handle, redis, retry_producer)
        task = asyncio.create_task(
            run_service_consumer(
                group="order",
                group_prefix=PREFIX,
                topics=[TOPIC],
                handler=handler,
                bootstrap=broker.sasl,
                security=broker.security(CONSUMER),
                stop=stop,
            )
        )
        try:
            await _wait(lambda: len(seen) >= 6 * len(keys) or task.done(), 120, "the consumer to see every event")
            # The same record written again (a producer retry after a lost answer), then a new event behind it.
            records = await _read_until(
                broker.admin, TOPIC, lambda rs: sum(_payload(r).get("run") == run for r in rs) >= 72
            )
            first = next(r for r in records if _payload(r).get("key") == keys[0])  # same partition as the new event
            await relay_producer.send_and_wait(TOPIC, first.value, key=first.key)
            last = event(keys[0], 6)
            await relay_producer.send_and_wait(TOPIC, last.envelope().model_dump_json().encode(), key=keys[0].encode())
            await _wait(lambda: (keys[0], 6) in seen or task.done(), 60, "the event behind the duplicate")
        finally:
            stop.set()
            await asyncio.wait_for(task, 30)
            await relay_producer.stop()
            await retry_producer.stop()
            await redis.aclose()
        return seen, [r for r in records if _payload(r).get("run") == run], sent

    seen, records, sent = _run(scenario())
    assert sent == 6 * len(keys)
    # On the topic: each key in one partition, in the order of its outbox; the keys spread over partitions.
    partitions: dict[str, set[int]] = {}
    for r in records:
        partitions.setdefault(_payload(r)["key"], set()).add(r.partition)
    assert all(len(p) == 1 for p in partitions.values())
    assert len(set().union(*partitions.values())) > 1
    for k in keys:
        on_topic = [_payload(r)["seq"] for r in records if _payload(r)["key"] == k]
        assert on_topic == [0, 1, 2, 3, 4, 5], k
    # At the handler: every event once (the duplicate was dropped by its event id), in order per key.
    assert len(seen) == len(set(seen)) == 6 * len(keys) + 1
    for k in keys:
        assert [s for key, s in seen if key == k][:6] == [0, 1, 2, 3, 4, 5], k


# ------------------------------------------------------------------ retry topic and DLQ


def test_retry_topic_then_dlq_through_the_consumer_loops(stack: Any, broker: Broker) -> None:
    run = uuid.uuid4().hex[:8]

    async def scenario() -> tuple[dict[str, int], list[Any], list[Any], dict[str, str]]:
        import redis.asyncio as aioredis
        from aiokafka import AIOKafkaProducer

        events = {
            name: new_event(f"order.{name}", {"run": run, "name": name}, correlation_id="itest", actor_id="t")
            for name in ("flaky", "poison", "after")
        }
        ids = {name: e.eventId for name, e in events.items()}
        calls: dict[str, int] = dict.fromkeys(events, 0)

        async def handle(evt: Any) -> None:
            if evt.payload.get("run") != run:
                return
            name = evt.payload["name"]
            calls[name] += 1
            if name == "poison" or (name == "flaky" and calls[name] == 1):
                raise RuntimeError(f"{name} fails")

        writer = AIOKafkaProducer(bootstrap_servers=broker.sasl, **broker.security(RELAY))
        await asyncio.wait_for(writer.start(), 30)
        for name, key in (("flaky", "K1"), ("poison", "K2"), ("after", "K2")):
            value = events[name].envelope().model_dump_json().encode()
            await writer.send_and_wait(TOPIC, value, key=f"{key}{run}".encode())
        await writer.stop()

        redis = aioredis.from_url(stack.redis_url)
        retry_producer = AIOKafkaProducer(
            bootstrap_servers=broker.sasl, **producer_options({}, idempotent=False), **broker.security(CONSUMER)
        )
        await asyncio.wait_for(retry_producer.start(), 30)
        stop = asyncio.Event()
        handler = IdempotentConsumer(f"order-{run}", handle, redis, retry_producer, retry_delays=(1, 1))
        task = asyncio.create_task(
            run_service_consumer(
                group="order",
                group_prefix=PREFIX,
                topics=[TOPIC],
                handler=handler,
                bootstrap=broker.sasl,
                security=broker.security(CONSUMER),
                stop=stop,
            )
        )

        def mine(records: list[Any], name: str) -> list[Any]:
            return [r for r in records if _payload(r).get("eventId") == ids[name]]

        try:
            dlq = await _read_until(broker.admin, f"{TOPIC}.dlq", lambda rs: bool(mine(rs, "poison")), 120)
            await _wait(lambda: (calls["flaky"] >= 2 and calls["after"] >= 1) or task.done(), 60, "flaky and after")
        finally:
            stop.set()
            await asyncio.wait_for(task, 30)
            await retry_producer.stop()
            await redis.aclose()
        retries = await _read_until(broker.admin, f"{TOPIC}.retry", lambda rs: len(mine(rs, "poison")) >= 2, 30)
        return calls, mine(dlq, "poison"), mine(retries, "poison") + mine(retries, "flaky"), ids

    calls, dlq, retries, ids = _run(scenario())
    assert calls == {"flaky": 2, "poison": 3, "after": 1}  # after was not held up behind poison
    assert len(dlq) == 1
    headers = dict(dlq[0].headers)
    assert headers["x-attempt"] == b"3"
    assert headers["x-original-topic"] == TOPIC.encode()
    assert dlq[0].key.startswith(b"K2")
    attempts = sorted((json.loads(r.value)["eventId"], dict(r.headers)["x-attempt"]) for r in retries)
    assert attempts == sorted([(ids["poison"], b"1"), (ids["poison"], b"2"), (ids["flaky"], b"1")])


# ------------------------------------------------------------------ permissions


def test_group_without_the_prefix_is_refused(stack: Any, broker: Broker) -> None:
    """The service's user may only read groups that start with the prefix: today's bare group id fails."""
    from aiokafka.errors import GroupAuthorizationFailedError

    async def scenario() -> None:
        stop = asyncio.Event()
        await asyncio.wait_for(
            run_service_consumer(
                group="order",
                group_prefix="",
                topics=[TOPIC],
                handler=None,  # type: ignore[arg-type]  # refused before any record is read
                bootstrap=broker.sasl,
                security=broker.security(CONSUMER),
                stop=stop,
            ),
            60,
        )

    with pytest.raises(GroupAuthorizationFailedError):
        _run(scenario())


def test_idempotent_producer_without_the_cluster_permission(broker: Broker) -> None:
    """`Write` on one topic is enough for an idempotent producer; a user with no `Write` at all is refused."""
    from aiokafka import AIOKafkaProducer
    from aiokafka.errors import (
        ClusterAuthorizationFailedError,
        TopicAuthorizationFailedError,
        TransactionalIdAuthorizationFailed,
    )

    async def send(user: str, topic: str, *, idempotent: bool) -> Any:
        producer = AIOKafkaProducer(
            bootstrap_servers=broker.sasl,
            **producer_options({}, idempotent=idempotent),
            request_timeout_ms=10_000,
            **broker.security(user),
        )
        try:
            await asyncio.wait_for(producer.start(), 30)
            return await asyncio.wait_for(producer.send_and_wait(topic, b"{}", key=b"k"), 30)
        finally:
            await producer.stop()

    for idempotent in (True, False):
        meta = _run(send(RELAY, TOPIC, idempotent=idempotent))
        assert meta.offset >= 0
    refused = (ClusterAuthorizationFailedError, TopicAuthorizationFailedError, TransactionalIdAuthorizationFailed)
    with pytest.raises(refused):
        _run(send(NOBODY, TOPIC, idempotent=True))
    with pytest.raises(TopicAuthorizationFailedError):
        _run(send(NOBODY, TOPIC, idempotent=False))
    with pytest.raises(TopicAuthorizationFailedError):  # the relay's user, on a topic it may not write
        _run(send(RELAY, "catalog.product.events", idempotent=True))


# ------------------------------------------------------------------ acks


def test_acks_all_is_answered_by_the_one_broker(broker: Broker) -> None:
    """`acks=all` with replication factor 1 and `min.insync.replicas=1`: the leader's own write is the answer,
    for every partition, and what was acknowledged can be read back."""
    from aiokafka import AIOKafkaProducer

    marker = uuid.uuid4().hex.encode()

    async def scenario() -> tuple[list[Any], list[Any]]:
        producer = AIOKafkaProducer(bootstrap_servers=broker.sasl, acks="all", **broker.security(RELAY))
        await asyncio.wait_for(producer.start(), 30)
        try:
            sends = [producer.send_and_wait(TOPIC, marker, key=b"k", partition=p) for p in range(3)]
            metas = await asyncio.wait_for(asyncio.gather(*sends), 30)
        finally:
            await producer.stop()
        records = await _read_until(broker.admin, TOPIC, lambda rs: sum(r.value == marker for r in rs) >= 3)
        return list(metas), [r for r in records if r.value == marker]

    metas, records = _run(scenario())
    assert sorted(m.partition for m in metas) == [0, 1, 2]
    assert sorted((r.partition, r.offset) for r in records) == sorted((m.partition, m.offset) for m in metas)
