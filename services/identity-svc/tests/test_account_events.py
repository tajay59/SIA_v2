"""The consumer of the sign-in service's audit topic (`account_events.py`), against a stand-in for the broker."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from pymongo.errors import AutoReconnect, WriteError

from cimh_common.testing import AsyncMongoMock
from identity_svc import account_events
from identity_svc.account_events import GROUP, MAX_ATTEMPTS, Hint, consume_events, parse
from identity_svc.account_sync import AccountSync
from identity_svc.suite_api import SuiteUnavailable

from .suite_ctx import SuiteCtx, person, suite  # noqa: F401
from .suite_provider import claims_of
from .test_account_sync import OTHER, SUB, World, suite_env, world  # noqa: F401

pytest.importorskip("aiokafka")
from aiokafka.errors import CommitFailedError, IllegalStateError
from aiokafka.structs import TopicPartition

ADMIN = "22222222-2222-4222-8222-222222222222"
EVENT = "99999999-9999-4999-8999-999999999999"


def event(action: str = "user.disable", target: Any = SUB, **over: Any) -> bytes:
    data = {
        "action": action,
        "result": "success",
        "actor": ADMIN,
        "target": target,
        "client_ip": "192.0.2.7",
        "request_id": "r1",
        "details": {"before": {"status": "active"}, "after": {"status": "disabled"}, "email": "a***@example.org"},
    }
    body = {"event_id": EVENT, "type": "audit.recorded", "occurred_at": "2026-12-23T12:00:00Z", "data": data}
    return json.dumps({**body, **over}).encode()


class FakeKafka:
    """One consumer on a topic: position, `seek` and commits as the broker keeps them. Stops at the end."""

    def __init__(self, stop: asyncio.Event, *partitions: list[Any]) -> None:
        self.logs = {TopicPartition("audit", i): log for i, log in enumerate(partitions)}
        self.position = dict.fromkeys(self.logs, 0)
        self.committed: dict[Any, int] = {}
        self.stop = stop
        self.polls = 0
        self.commit_error: Exception | None = None
        self.seek_error: Exception | None = None

    async def getmany(self, *, timeout_ms: int, max_records: int) -> dict[Any, list[Any]]:
        assert max_records == 1
        self.polls += 1
        for tp, log in self.logs.items():
            at = self.position[tp]
            if at < len(log):
                self.position[tp] = at + 1
                return {tp: [SimpleNamespace(offset=at, value=log[at])]}
        self.stop.set()
        return {}

    def seek(self, tp: Any, offset: int) -> None:
        if self.seek_error:
            raise self.seek_error
        self.position[tp] = offset

    async def commit(self, offsets: dict[Any, int]) -> None:
        if self.commit_error:
            raise self.commit_error
        self.committed.update(offsets)


def consume(world: World, *partitions: list[Any], pause: Any = None, **errors: Any) -> tuple[FakeKafka, list[float]]:  # noqa: F811
    waits: list[float] = []

    async def record_wait(seconds: float) -> None:
        waits.append(seconds)
        if pause is not None:
            pause(len(waits), kafka)

    async def run() -> None:
        await asyncio.wait_for(consume_events(kafka, world.sync, stop, pause=record_wait), 10)

    stop = asyncio.Event()
    kafka = FakeKafka(stop, *partitions)
    for name, exc in errors.items():
        setattr(kafka, name, exc)
    world.suite.run(run())
    return kafka, waits


TP = TopicPartition("audit", 0)


def test_what_counts_as_a_hint() -> None:
    assert parse(event()) == Hint(EVENT, "user.disable", SUB)
    assert parse(event(event_id="ada@example.org")) == Hint("-", "user.disable", SUB)


POISON: list[Any] = [
    None,
    b"",
    b"\xff\xfe",
    b"not json",
    b"[" * 200_000,
    b"[]",
    b'"text"',
    b'{"type":"audit.recorded"}',
    b'{"type":"audit.recorded","data":[]}',
    event(type="something.else"),
    event(action="login.lockout"),
    event(action="org.delete"),
    event(target=None),
    event(target={"id": SUB}),
    event(target="ada@example.org"),
    event(target=OTHER),
]


def test_poison_and_irrelevant_records_are_passed_over(
    world: World,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    world.api.people[SUB] = False
    with caplog.at_level(logging.DEBUG):
        kafka, waits = consume(world, [*POISON, event()])
    assert waits == []
    assert kafka.committed == {TP: len(POISON) + 1}
    assert world.api.asked == [SUB, SUB]  # only the last one; asked again after the change
    assert world.events() == ["user.suspended"]


def test_repeated_events_publish_once(world: World) -> None:  # noqa: F811
    world.api.people[SUB] = False
    consume(world, [event(), event(), event(event_id=str(uuid.uuid4()))])
    assert world.events() == ["user.suspended"]


def test_the_order_of_events_does_not_matter(world: World) -> None:  # noqa: F811
    """Disabled by one admin, enabled by another: the two events arrive the wrong way round. The account is
    active, whichever comes last."""
    consume(world, [event("user.enable"), event("user.disable")])
    assert world.account()["status"] == "ACTIVE"
    assert world.events() == []
    assert len(world.suite.docs()) == 1


def test_an_outage_holds_the_event_and_waits_longer_each_time(world: World) -> None:  # noqa: F811
    world.api.people[SUB] = SuiteUnavailable()

    def back(n: int, kafka: FakeKafka) -> None:
        assert kafka.committed == {}
        if n == 8:  # longer than MAX_ATTEMPTS: an outage has no such limit
            world.api.people[SUB] = False

    kafka, waits = consume(world, [event(), b"x"], pause=back)
    assert waits == [1, 2, 4, 8, 16, 30, 30, 30]
    assert kafka.polls == 11  # polled again each time, so the group keeps this member
    assert kafka.committed == {TP: 2}
    assert world.events() == ["user.suspended"]


def test_stopping_during_an_outage_commits_nothing(world: World) -> None:  # noqa: F811
    world.api.people[SUB] = SuiteUnavailable()
    kafka, _ = consume(world, [event()], pause=lambda n, k: k.stop.set())
    assert kafka.committed == {}


def test_the_wait_ends_when_the_process_is_told_to_stop(world: World) -> None:  # noqa: F811
    world.api.people[SUB] = SuiteUnavailable()

    async def run() -> FakeKafka:
        stop = asyncio.Event()
        kafka = FakeKafka(stop, [event()])
        asyncio.get_running_loop().call_later(0.05, stop.set)
        await asyncio.wait_for(consume_events(kafka, world.sync, stop), 0.9)  # the first wait would be 1 s
        return kafka

    assert world.suite.run(run()).committed == {}


def test_the_database_away_holds_the_event_too(world: World, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    real = world.sync.check
    monkeypatch.setattr(world.sync, "check", failing(AutoReconnect("primary gone")))
    kafka, waits = consume(world, [event()], pause=lambda n, _: n == 7 and setattr(world.sync, "check", real))
    assert len(waits) == 7
    assert kafka.committed == {TP: 1}


def failing(exc: Exception, only: str | None = None, otherwise: Any = None) -> Any:
    async def check(sub: str) -> Any:
        if only is None or sub == only:
            raise exc
        return await otherwise(sub)

    return check


def test_one_entry_that_cannot_be_written_does_not_stop_the_others(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two partitions in turn: the other one's successes must not start the count again."""
    world.suite.sign_in("sia", person(OTHER, email="b@example.org", roles={"sia": ["storekeeper"]}))
    world.api.people[OTHER] = False
    bad = WriteError("Document failed validation: ada@example.org")
    monkeypatch.setattr(world.sync, "check", failing(bad, SUB, world.sync.check))
    kafka, waits = consume(world, [event()], [event(target=OTHER)])
    assert len(waits) == MAX_ATTEMPTS - 1
    assert kafka.committed == {TP: 1, TopicPartition("audit", 1): 1}
    assert world.events(OTHER) == ["user.suspended"]
    assert "passed over" in caplog.text


def test_a_rebalance_during_the_work_is_survived(world: World) -> None:  # noqa: F811
    world.api.people[SUB] = False
    kafka, _ = consume(world, [event(), event()], commit_error=CommitFailedError())
    assert kafka.committed == {}
    assert world.events() == ["user.suspended"]
    world.api.people[SUB] = SuiteUnavailable()
    kafka, waits = consume(world, [event()], seek_error=IllegalStateError())
    assert (kafka.committed, len(waits)) == ({}, 1)


def test_two_processes_with_the_same_event_publish_once(world: World) -> None:  # noqa: F811
    world.api.people[SUB] = False
    second = AccountSync(world.suite.sessions, world.api)  # type: ignore[arg-type]

    async def run() -> None:
        both = [(s, asyncio.Event()) for s in (world.sync, second)]
        await asyncio.gather(*(consume_events(FakeKafka(stop, [event()]), s, stop) for s, stop in both))

    world.suite.run(run())
    assert world.events() == ["user.suspended"]


def test_changed_roles_reach_the_next_call_without_a_sign_out(suite: SuiteCtx) -> None:  # noqa: F811
    w = World(suite)
    ada = suite.provider.add(person(roles={"stores": ["client"], "sia": ["storekeeper"]}))
    suite.sign_in("sia")
    ada.roles["sia"] = ["sia_admin"]
    consume(w, [event("user.access")])
    assert claims_of(suite.token("sia"))["roles"] == ["sia_admin"]
    assert w.account()["role"] == "admin"
    assert w.events() == []


def test_nothing_personal_is_logged(world: World, caplog: pytest.LogCaptureFixture) -> None:  # noqa: F811
    world.api.people[SUB] = SuiteUnavailable()
    with caplog.at_level(logging.DEBUG):
        consume(
            world,
            [*POISON, event(), event("user.access"), event(event_id="ada@example.org")],
            pause=lambda n, _: n == 2 and world.api.people.update({SUB: False}),
        )
    ours = [r for r in caplog.records if r.name.startswith("identity")]
    assert {getattr(r, "eventId", None) for r in ours} == {EVENT, "-"}
    assert {getattr(r, "action", None) for r in ours} == {"user.disable", "user.access"}
    said = " ".join(str(vars(r)) for r in caplog.records)
    for secret in (SUB, OTHER, ADMIN, "192.0.2.7", "@example.org", "Ada"):
        assert secret not in said


# ---------------------------------------------------------------------------------------------- the process


def test_the_process_reads_one_topic_in_its_own_group_and_writes_none(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite_env(monkeypatch)
    monkeypatch.setenv("MONGO_URL", "mongodb://unused")
    monkeypatch.setenv("KAFKA_BOOTSTRAP", "k:9092")
    monkeypatch.setenv("KAFKA_GROUP_PREFIX", "stores-")
    made: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    ran: list[str] = []

    class Consumer:
        def __init__(self, *topics: str, **options: Any) -> None:
            made.append((topics, options))

        async def start(self) -> None:
            ran.append("start")

        async def stop(self) -> None:
            ran.append("stop")

    async def nothing(*_: Any) -> bool:
        return True

    def no_producer(*_: Any, **__: Any) -> None:
        raise AssertionError("this process must not be able to publish")

    monkeypatch.setattr("aiokafka.AIOKafkaConsumer", Consumer)
    monkeypatch.setattr("aiokafka.AIOKafkaProducer", no_producer)
    monkeypatch.setattr("pymongo.AsyncMongoClient", lambda *a, **kw: {"inventory": AsyncMongoMock()})
    monkeypatch.setattr("cimh_common.schema_step.check_at_start", nothing)
    monkeypatch.setattr("cimh_common.logging.configure_logging", lambda *a: None)
    monkeypatch.setattr(account_events, "consume_events", nothing)
    asyncio.run(account_events.main())
    monkeypatch.setenv("ACCOUNT_EVENTS_TOPIC", "other.audit")
    asyncio.run(account_events.main())
    assert [topics for topics, _ in made] == [("audit",), ("other.audit",)]
    options = made[0][1]
    assert options["group_id"] == "stores-" + GROUP
    assert options["enable_auto_commit"] is False
    assert options["auto_offset_reset"] == "earliest"
    assert ran == ["start", "stop"] * 2
    monkeypatch.setenv("AUTH_MODE", "own")
    with pytest.raises(RuntimeError, match="AUTH_MODE=suite"):
        asyncio.run(account_events.main())
