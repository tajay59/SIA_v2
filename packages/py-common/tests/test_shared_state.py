"""Idempotency keys and leader locks on MongoDB (`SHARED_STATE=mongo`): the same behaviour as the Redis ones.

Two store or lock objects on one collection stand in for two processes on two hosts. What the mock cannot show
(real unique-index races, the TTL sweep) is in `tests/integration/test_shared_state.py`.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import fakeredis.aioredis
import pytest

from cimh_common.errors import ProblemError
from cimh_common.idempotency import PENDING_SECONDS, TTL_SECONDS, IdempotencyStore, MongoIdempotencyStore
from cimh_common.locks import MongoLock, RedisLock
from cimh_common.shared_state import (
    IDEMPOTENCY_SCHEMA,
    LOCK_SCHEMA,
    backend,
    ensure_ttl_indexes,
    idempotency_collection,
    idempotency_store,
    lock_factory,
    locks_collection,
)
from cimh_common.testing import AsyncMongoMock

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def tick(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class Calls:
    """The operation behind the key: counts its runs and answers what it is told to."""

    def __init__(self, result: Any = None, error: BaseException | None = None) -> None:
        self.count = 0
        self.result = result if result is not None else {"unit": "U1", "at": T0, "n": 1}
        self.error = error

    async def __call__(self) -> Any:
        self.count += 1
        if self.error is not None:
            raise self.error
        return self.result


def two_stores(clock: Clock | None = None) -> tuple[Any, MongoIdempotencyStore, MongoIdempotencyStore]:
    coll = AsyncMongoMock()["idempotency_test"]
    c = clock or Clock()
    return coll, MongoIdempotencyStore(coll, prefix="t", clock=c), MongoIdempotencyStore(coll, prefix="t", clock=c)


def test_setting_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SHARED_STATE", raising=False)
    assert backend() == "redis"  # the default: dev, CI and staging are unchanged
    monkeypatch.setenv("SHARED_STATE", "Mongo")
    assert backend() == "mongo"
    assert backend("redis") == "redis"
    with pytest.raises(ValueError, match="SHARED_STATE"):
        backend("memcached")
    assert idempotency_collection("order") == "idempotency_order"
    assert locks_collection("order") == "locks_order"
    for schema in (IDEMPOTENCY_SCHEMA, LOCK_SCHEMA):
        assert {"_id", "expiresAt"} <= set(schema["required"])


def test_factories_follow_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    db, redis = AsyncMongoMock(), fakeredis.aioredis.FakeRedis()
    monkeypatch.delenv("SHARED_STATE", raising=False)
    store = idempotency_store("inventory", redis=redis, db=db, prefix="inv:idem")
    assert type(store) is IdempotencyStore
    assert store.redis is redis
    assert type(lock_factory("order", db=db, redis=redis)("ord:jobs", 500)) is RedisLock
    monkeypatch.setenv("REDIS_URL", "redis://localhost:1/0")  # opened lazily: nothing connects here
    opened = lock_factory("order", db=db)("ord:jobs", 500)
    assert type(opened) is RedisLock
    assert opened.ttl_ms == 500

    monkeypatch.setenv("SHARED_STATE", "mongo")
    monkeypatch.delenv("REDIS_URL")  # relays and job runners need no Redis in this mode
    mongo_store = idempotency_store("inventory", redis=redis, db=db, prefix="inv:idem")
    assert isinstance(mongo_store, MongoIdempotencyStore)
    assert mongo_store.coll.name == "idempotency_inventory"
    assert mongo_store.prefix == "inv:idem"
    lock = lock_factory("order", db=db)("ord:jobs", 900_000)
    assert isinstance(lock, MongoLock)
    assert (lock.coll.name, lock.key, lock.ttl_ms) == ("locks_order", "lock:ord:jobs", 900_000)


def test_ttl_indexes_are_declared() -> None:
    async def run() -> dict[str, Any]:
        db = AsyncMongoMock()
        await ensure_ttl_indexes(db, ["idempotency_x", "locks_x"])
        await ensure_ttl_indexes(db, ["idempotency_x", "locks_x"])  # start-up runs it every time
        return {n: db[n]._c.index_information() for n in ("idempotency_x", "locks_x")}

    for info in asyncio.run(run()).values():
        assert info["expiresAt_1"]["expireAfterSeconds"] == 0


def test_a_retry_on_the_other_process_replays_the_stored_answer() -> None:
    async def run() -> None:
        coll, a, b = two_stores()
        call = Calls()
        first = await a.run(scope="USR1:stow", key="K1", fingerprint="fp1", call=call)
        replay = await b.run(scope="USR1:stow", key="K1", fingerprint="fp1", call=call)
        assert call.count == 1
        assert first == call.result
        # The stored answer is the JSON text the Redis store keeps: a date comes back as its string.
        assert replay == {"unit": "U1", "at": str(T0), "n": 1}
        doc = await coll.find_one({})
        assert set(doc) == {"_id", "data", "expiresAt"}
        assert doc["_id"].startswith("t:")
        assert doc["expiresAt"] == T0 + timedelta(seconds=TTL_SECONDS)

        with pytest.raises(ProblemError) as reused:
            await b.run(scope="USR1:stow", key="K1", fingerprint="other", call=call)
        assert (reused.value.status, reused.value.code) == (422, "IDEMPOTENCY_KEY_REUSED")
        # Keys are scoped by caller and operation.
        await b.run(scope="USR2:stow", key="K1", fingerprint="fp1", call=call)
        assert call.count == 2

    asyncio.run(run())


def test_same_answers_as_the_redis_store() -> None:
    """Both stores, the same sequence: first call, replay, client error replayed, reuse."""

    async def sequence(store: IdempotencyStore) -> list[Any]:
        out: list[Any] = []
        ok = Calls({"when": T0, "items": [1, 2], "nested": {"a.b": None}})
        out.append(await store.run(scope="s", key="k", fingerprint="f", call=ok))
        out.append(await store.run(scope="s", key="k", fingerprint="f", call=ok))
        bad = Calls(error=ProblemError(409, "UNIT_NOT_STOWED", "Not on a shelf", errors=[{"field": "unit"}]))
        for _ in range(2):
            with pytest.raises(ProblemError) as exc:
                await store.run(scope="s", key="k2", fingerprint="f", call=bad)
            out.append((exc.value.status, exc.value.code, exc.value.detail, exc.value.errors))
        with pytest.raises(ProblemError) as exc:
            await store.run(scope="s", key="k", fingerprint="g", call=ok)
        out.append((exc.value.status, exc.value.code))
        out.append((ok.count, bad.count))
        return out

    async def run() -> tuple[list[Any], list[Any]]:
        redis = await sequence(IdempotencyStore(fakeredis.aioredis.FakeRedis(), prefix="t"))
        mongo = await sequence(MongoIdempotencyStore(AsyncMongoMock()["idempotency_test"], prefix="t"))
        return redis, mongo

    redis, mongo = asyncio.run(run())
    assert mongo == redis
    assert mongo[-1] == (1, 1)


def test_a_repeat_while_the_first_is_running_is_refused_until_the_claim_runs_out() -> None:
    async def run() -> None:
        clock = Clock()
        _coll, a, b = two_stores(clock)
        started, finish = asyncio.Event(), asyncio.Event()
        runs = 0

        async def slow() -> dict[str, int]:
            nonlocal runs
            runs += 1
            started.set()
            await finish.wait()
            return {"run": runs}

        first = asyncio.create_task(a.run(scope="s", key="k", fingerprint="f", call=slow))
        await started.wait()
        with pytest.raises(ProblemError) as busy:
            await b.run(scope="s", key="k", fingerprint="f", call=Calls())
        assert (busy.value.status, busy.value.code) == (409, "IDEMPOTENCY_IN_PROGRESS")
        clock.tick(PENDING_SECONDS - 1)
        with pytest.raises(ProblemError):
            await b.run(scope="s", key="k", fingerprint="f", call=Calls())
        # The first process died mid-call: after the pending time the other one takes the key over.
        clock.tick(1)
        took_over = Calls({"by": "b"})
        assert await b.run(scope="s", key="k", fingerprint="f", call=took_over) == {"by": "b"}
        assert took_over.count == 1
        finish.set()
        await first

    asyncio.run(run())


def test_concurrent_same_key_runs_once() -> None:
    async def run() -> None:
        _coll, a, b = two_stores()
        call = Calls()

        async def slow() -> Any:
            await asyncio.sleep(0.01)
            return await call()

        results = await asyncio.gather(
            *(s.run(scope="s", key="k", fingerprint="f", call=slow) for s in (a, b, a, b)), return_exceptions=True
        )
        assert call.count == 1
        refused = [r for r in results if isinstance(r, ProblemError)]
        assert len(refused) == 3
        assert {r.code for r in refused} == {"IDEMPOTENCY_IN_PROGRESS"}

    asyncio.run(run())


def test_server_errors_and_crashes_are_not_stored() -> None:
    async def run() -> None:
        coll, a, b = two_stores()
        for error in (ProblemError(503, "DOWN", "Try again"), RuntimeError("boom"), asyncio.CancelledError()):
            failing = Calls(error=error)
            with pytest.raises(type(error)):
                await a.run(scope="s", key="k", fingerprint="f", call=failing)
            assert await coll.count_documents({}) == 0
        ok = Calls()
        await b.run(scope="s", key="k", fingerprint="f", call=ok)  # the client's retry runs for real
        assert ok.count == 1

    asyncio.run(run())


def test_stored_answers_end_after_the_ttl_and_a_long_call_still_stores() -> None:
    async def run() -> None:
        clock = Clock()
        coll, a, b = two_stores(clock)
        call = Calls()

        async def long_call() -> Any:
            clock.tick(PENDING_SECONDS + 5)  # the claim runs out, and the server's sweep removes it
            await coll.delete_many({})
            return await call()

        await a.run(scope="s", key="k", fingerprint="f", call=long_call)
        await b.run(scope="s", key="k", fingerprint="f", call=call)  # stored all the same (upsert): a replay
        assert call.count == 1
        clock.tick(TTL_SECONDS)  # past 24 h the document is still there until the sweep, but counts as gone
        assert await coll.count_documents({}) == 1
        await b.run(scope="s", key="k", fingerprint="f", call=call)
        assert call.count == 2

    asyncio.run(run())


def test_a_claim_lost_between_the_claim_and_the_read() -> None:
    """The document runs out after the claim was refused and before it is read: claim again; if another caller
    is faster, theirs is the request in progress."""

    class Racy(MongoIdempotencyStore):
        def __init__(self, coll: Any, claims: list[bool]) -> None:
            super().__init__(coll)
            self.claims = claims

        async def _claim(self, doc_id: str, fp: str) -> bool:
            return self.claims.pop(0)

    async def run() -> None:
        coll = AsyncMongoMock()["idempotency_test"]
        call = Calls()
        assert await Racy(coll, [False, True]).run(scope="s", key="k", fingerprint="f", call=call) == call.result
        with pytest.raises(ProblemError) as busy:
            await Racy(coll, [False, False]).run(scope="s", key="k2", fingerprint="f", call=call)
        assert busy.value.code == "IDEMPOTENCY_IN_PROGRESS"
        assert call.count == 1

    asyncio.run(run())


def test_lock_is_exclusive_and_token_safe() -> None:
    """The sequence the Redis lock passes in the integration tests, and against fakeredis here."""

    async def sequence(a: Any, b: Any) -> list[bool]:
        res = [await a.acquire(), await b.acquire(), await b.extend(), await b.release(), await a.extend()]
        res += [await a.acquire()]  # the holder itself is refused too: the job runners rely on it
        res += [await a.release(), await a.release(), await b.acquire()]
        return res

    async def run() -> tuple[list[bool], list[bool]]:
        r = fakeredis.aioredis.FakeRedis()
        coll = AsyncMongoMock()["locks_test"]
        return (
            await sequence(RedisLock(r, "x", ttl_ms=2000), RedisLock(r, "x", ttl_ms=2000)),
            await sequence(MongoLock(coll, "x", ttl_ms=2000), MongoLock(coll, "x", ttl_ms=2000)),
        )

    redis, mongo = asyncio.run(run())
    assert redis == [True, False, False, False, True, False, True, False, True]
    assert mongo == redis


def test_lock_runs_out_and_is_taken_over() -> None:
    async def run() -> None:
        clock = Clock()
        coll = AsyncMongoMock()["locks_test"]
        a = MongoLock(coll, "relay", ttl_ms=15_000, clock=clock)
        b = MongoLock(coll, "relay", ttl_ms=15_000, clock=clock)
        other = MongoLock(coll, "jobs", ttl_ms=15_000, clock=clock)
        assert await a.acquire()
        assert await other.acquire()  # another name is another lock
        clock.tick(10)
        assert await a.extend()  # now held until T0 + 25 s
        clock.tick(14.9)
        assert not await b.acquire()
        clock.tick(0.1)
        # Run out, though the document is still there: the holder has lost it and the other takes it over.
        assert await coll.count_documents({"_id": "lock:relay"}) == 1
        assert not await a.extend()
        assert not await a.release()
        assert await b.acquire()
        assert not await a.acquire()
        doc = await coll.find_one({"_id": "lock:relay"})
        assert doc == {"_id": "lock:relay", "token": b.token, "expiresAt": clock.now + timedelta(seconds=15)}
        assert await b.release()
        assert await coll.count_documents({"_id": "lock:relay"}) == 0
        assert await a.acquire()

    asyncio.run(run())
