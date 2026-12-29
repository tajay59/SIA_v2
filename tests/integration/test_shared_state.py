"""Integration: idempotency keys and leader locks in MongoDB (`SHARED_STATE=mongo`) on a real replica set.

Each "process" is its own client (own connection pool), as two replicas on two hosts would be. What the unit
tests' mock cannot show: real `_id` races between connections, the strict validators accepting what the code
writes, the TTL index as the server reports it, and the server's sweep removing documents that have run out.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from cimh_common.errors import ProblemError
from cimh_common.idempotency import MongoIdempotencyStore, fingerprint
from cimh_common.locks import MongoLock

pytestmark = pytest.mark.integration

T0 = datetime(2026, 11, 1, tzinfo=UTC)


def _run(stack: Any, body: Any) -> Any:
    """`body(db_a, db_b)`: the same database through two clients."""
    from pymongo import AsyncMongoClient

    async def go() -> Any:
        a: Any = AsyncMongoClient(stack.mongo_url, tz_aware=True)
        b: Any = AsyncMongoClient(stack.mongo_url, tz_aware=True)
        name = f"itest_shared_{uuid.uuid4().hex[:8]}"
        try:
            return await body(a[name], b[name])
        finally:
            await a.drop_database(name)
            await a.close()
            await b.close()

    return asyncio.run(go())


async def _declare(db: Any) -> None:
    """What the services do at start-up: validators (strict) and indexes, from their own schemas."""
    from inventory_svc.store import Store as InventoryStore
    from order_svc.store import Store as OrderStore

    await InventoryStore(db).ensure_indexes()
    await OrderStore(db).ensure_indexes()


def test_collections_are_declared_with_validator_and_ttl_index(stack: Any) -> None:
    async def body(db: Any, _other: Any) -> None:
        from pymongo.errors import WriteError

        await _declare(db)
        await _declare(db)  # every start-up
        names = ["idempotency_inventory", "locks_inventory", "idempotency_order", "locks_order"]
        assert set(names) <= set(await db.list_collection_names())
        for name in names:
            info = await db[name].index_information()
            assert info["expiresAt_1"]["expireAfterSeconds"] == 0, name
            options = (await (await db.list_collections(filter={"name": name})).to_list())[0]["options"]
            assert options["validationLevel"] == "strict", name
            with pytest.raises(WriteError):  # a document that could never be cleared away is refused
                await db[name].insert_one({"_id": "x"})

    _run(stack, body)


def test_same_key_on_the_second_process_replays_and_concurrent_calls_run_once(stack: Any) -> None:
    async def body(db_a: Any, db_b: Any) -> None:
        await _declare(db_a)
        a = MongoIdempotencyStore(db_a["idempotency_inventory"], prefix="inv:idem")
        b = MongoIdempotencyStore(db_b["idempotency_inventory"], prefix="inv:idem")
        runs: dict[str, int] = {}

        def op(key: str) -> Any:
            async def call() -> dict[str, Any]:
                runs[key] = runs.get(key, 0) + 1
                return {"key": key, "at": T0, "run": runs[key]}

            return call

        async def race(key: str, stores: tuple[MongoIdempotencyStore, ...]) -> list[Any]:
            """The same new key at every store at once. The call that runs holds until all the others have their answer:
            with a fixed pause, a database that is slow for a moment lets one ask after the end, and it rightly gets the
            stored answer instead of a refusal."""
            answered = 0
            others_done = asyncio.Event()

            async def hold() -> dict[str, Any]:
                runs[key] = runs.get(key, 0) + 1
                async with asyncio.timeout(10):  # a second run of the call would wait for ever
                    await others_done.wait()
                return {"key": key, "at": T0, "run": runs[key]}

            async def ask(store: MongoIdempotencyStore) -> Any:
                nonlocal answered
                try:
                    return await store.run(scope="USR1:stow", key=key, fingerprint="fp", call=hold)
                except ProblemError:
                    answered += 1
                    if answered == len(stores) - 1:
                        others_done.set()
                    raise

            return await asyncio.gather(*(ask(s) for s in stores), return_exceptions=True)

        first = await a.run(scope="USR1:stow", key="K1", fingerprint="fp", call=op("K1"))
        replay = await b.run(scope="USR1:stow", key="K1", fingerprint="fp", call=op("K1"))
        assert runs["K1"] == 1
        assert first["run"] == 1
        assert replay == {"key": "K1", "at": str(T0), "run": 1}  # the stored answer, as the Redis store gives it
        with pytest.raises(ProblemError) as reused:
            await b.run(scope="USR1:stow", key="K1", fingerprint="other", call=op("K1"))
        assert reused.value.code == "IDEMPOTENCY_KEY_REUSED"

        # A refused request (4xx) is stored and replayed; a failed one (5xx) is not.
        async def refused() -> Any:
            runs["bad"] = runs.get("bad", 0) + 1
            raise ProblemError(409, "UNIT_NOT_STOWED", "Not on a shelf")

        for store in (a, b):
            with pytest.raises(ProblemError) as exc:
                await store.run(scope="USR1:pick", key="K2", fingerprint="fp", call=refused)
            assert exc.value.code == "UNIT_NOT_STOWED"
        assert runs["bad"] == 1

        async def down() -> Any:
            raise ProblemError(503, "DOWN", "Try again")

        with pytest.raises(ProblemError):
            await a.run(scope="USR1:stow", key="K3", fingerprint="fp", call=down)
        assert (await b.run(scope="USR1:stow", key="K3", fingerprint="fp", call=op("K3")))["run"] == 1

        # Both processes get the same new key at once, several rounds: exactly one runs it each time.
        for rnd in range(10):
            key = f"race-{rnd}"
            results = await race(key, (a, b, a, b))
            assert runs[key] == 1, results
            lost = [r for r in results if isinstance(r, ProblemError)]
            assert len(lost) == 3, results
            assert {r.code for r in lost} == {"IDEMPOTENCY_IN_PROGRESS"}
            assert (await b.run(scope="USR1:stow", key=key, fingerprint="fp", call=op(key)))["run"] == 1

    _run(stack, body)


def test_a_scan_retried_against_a_second_process_replays_the_stored_answer(stack: Any) -> None:
    """The item's exit criterion with the real service code: a stow sent to one process, retried on another."""
    from cimh_common.auth import Principal
    from inventory_svc.service import InventoryService
    from inventory_svc.store import Store

    class Places:
        async def list(self, **filters: Any) -> list[dict[str, Any]]:
            b = filters.get("barcode") or ""
            return [{"kind": "shelf", "barcode": b, "number": 1, "site": "SITE1", "location": "LOC1", "active": True}]

        async def put(self, place: dict[str, Any]) -> dict[str, Any]:
            return place

        async def products(self, ids: list[str]) -> list[dict[str, Any]]:
            return []

    staff = Principal(sub="USRSTAFF", role="staff")

    async def body(db_a: Any, db_b: Any) -> None:
        pid = "MET" + "e" * 32
        await Store(db_a).ensure_indexes()
        await db_a.stock.insert_one({"id": pid, "productName": "Gauge", "threshold": 0, "active": True, "outbox": []})
        units = [f"{pid}_{i:08x}" for i in range(2)]
        unit = {"product": pid, "stowed": False, "picked": False, "shelf": None, "images": []}
        await db_a.storage.insert_many([{"barcode": c, **unit, "createdAt": T0, "updatedAt": T0} for c in units])
        request = {"unit": units[0], "shelf": "SHEL1"}

        def process(db: Any) -> Any:
            service = InventoryService(Store(db), Places())
            store = MongoIdempotencyStore(db["idempotency_inventory"], prefix="inv:idem")

            async def stow(key: str) -> Any:
                return await store.run(
                    scope=f"{staff.sub}:stow",
                    key=key,
                    fingerprint=fingerprint(request),
                    call=lambda: service.stow(staff, request["unit"], request["shelf"], "c"),
                )

            return stow

        one, two = process(db_a), process(db_b)
        first = await one("K1")
        # Someone picks the unit in between: a second run of the stow would now put it back on the shelf.
        await db_a.storage.update_one({"barcode": units[0]}, {"$set": {"stowed": False, "shelf": None}})
        replay = await two("K1")
        assert replay == json_round_trip(first)
        assert await db_b.history.count_documents({"id": units[0], "operation": "stow"}) == 1
        assert (await db_b.storage.find_one({"barcode": units[0]}))["stowed"] is False  # not applied twice
        assert await db_b["idempotency_inventory"].count_documents({}) == 1

    _run(stack, body)


def json_round_trip(value: Any) -> Any:
    import json

    return json.loads(json.dumps(value, default=str))


def test_lock_between_two_processes(stack: Any) -> None:
    async def body(db_a: Any, db_b: Any) -> None:
        await _declare(db_a)
        name = f"itest:{uuid.uuid4().hex[:6]}"
        a = MongoLock(db_a["locks_order"], name, ttl_ms=2000)
        b = MongoLock(db_b["locks_order"], name, ttl_ms=2000)
        # The sequence the Redis lock passes in test_platform.
        res = [await a.acquire(), await b.acquire(), await b.extend(), await b.release(), await a.extend()]
        res += [await a.release(), await b.acquire()]
        assert res == [True, False, False, False, True, True, True]
        assert not await a.acquire()
        assert await b.release()

        # Both ask at once, several rounds: one leader.
        for _ in range(10):
            won = await asyncio.gather(a.acquire(), b.acquire())
            assert sorted(won) == [False, True]
            assert await (a if won[0] else b).release()

        # A holder that stops extending loses the lock when it runs out, well before the server's sweep.
        short_a = MongoLock(db_a["locks_order"], name + ":short", ttl_ms=700)
        short_b = MongoLock(db_b["locks_order"], name + ":short", ttl_ms=700)
        assert await short_a.acquire()
        assert not await short_b.acquire()
        await asyncio.sleep(0.9)
        assert await db_b["locks_order"].count_documents({"_id": short_a.key}) == 1  # still stored
        assert not await short_a.extend()
        assert await short_b.acquire()
        assert not await short_a.acquire()
        assert not await short_a.release()  # not its lock any more
        assert await short_b.extend()
        assert await short_b.release()

    _run(stack, body)


def test_the_server_clears_away_what_has_run_out(stack: Any) -> None:
    """The TTL index really removes documents. The sweep runs every 60 s by default; the test asks for 1 s."""
    from pymongo import MongoClient

    admin: Any = MongoClient(stack.mongo_url).admin
    before = admin.command({"getParameter": 1, "ttlMonitorSleepSecs": 1})["ttlMonitorSleepSecs"]
    admin.command({"setParameter": 1, "ttlMonitorSleepSecs": 1})

    async def body(db: Any, _other: Any) -> None:
        await _declare(db)
        now = datetime.now(UTC)
        keys, locks = db["idempotency_order"], db["locks_order"]
        await keys.insert_one({"_id": "ord:idem:old", "data": "{}", "expiresAt": now - timedelta(seconds=5)})
        await keys.insert_one({"_id": "ord:idem:new", "data": "{}", "expiresAt": now + timedelta(hours=1)})
        await locks.insert_one({"_id": "lock:old", "token": "t", "expiresAt": now - timedelta(seconds=5)})
        await locks.insert_one({"_id": "lock:new", "token": "t", "expiresAt": now + timedelta(hours=1)})
        deadline = asyncio.get_running_loop().time() + 90
        while asyncio.get_running_loop().time() < deadline:
            if await keys.count_documents({}) == 1 and await locks.count_documents({}) == 1:
                break
            await asyncio.sleep(0.5)
        assert [d["_id"] async for d in keys.find({})] == ["ord:idem:new"]
        assert [d["_id"] async for d in locks.find({})] == ["lock:new"]

    try:
        _run(stack, body)
    finally:
        admin.command({"setParameter": 1, "ttlMonitorSleepSecs": before})
        admin.client.close()
