"""TR-API-6 across replicas that do not share a Redis (`SHARED_STATE=mongo`): a scan retried against a second
process replays the stored answer. Two apps share the database and each has its own Redis."""

from __future__ import annotations

from collections.abc import Iterator

import fakeredis.aioredis
import pytest
from fastapi.testclient import TestClient

from cimh_common.idempotency import IdempotencyStore, MongoIdempotencyStore
from cimh_common.testing import AsyncMongoMock
from inventory_svc.config import Settings
from inventory_svc.main import build_app

from .conftest import STAFF, STAFF2, Ctx, MemoryPlaces, verifier

PID = "MET0123456789abcdef0123456789abcdef"


@pytest.fixture
def two(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Ctx, Ctx]]:
    monkeypatch.setenv("SHARED_STATE", "mongo")
    db, places = AsyncMongoMock(), MemoryPlaces()
    apps = [
        build_app(
            Settings(),
            db=db,
            redis=fakeredis.aioredis.FakeRedis(),  # one per process: nothing is shared through Redis
            token_verifier=verifier(),
            places=places,
            configure_logs=False,
        )
        for _ in range(2)
    ]
    with TestClient(apps[0]) as a, TestClient(apps[1]) as b:
        yield Ctx(a, db, places), Ctx(b, db, places)


@pytest.mark.req("TR-API-6")
def test_a_scan_retried_against_the_second_process_replays_the_answer(two: tuple[Ctx, Ctx]) -> None:
    a, b = two
    assert isinstance(a.client.app.state.idempotency, MongoIdempotencyStore)  # type: ignore[attr-defined]
    a.product(PID, "Tipping bucket rain gauge")
    shelves, units = a.shelves(2), a.labels(PID, 3)

    first = a.scan("stow", {"unit": units[0], "shelf": shelves[0]}, key="K1")
    assert first.status_code == 200, first.text
    b.scan("pick", {"unit": units[0], "reason": "x"})
    replay = b.scan("stow", {"unit": units[0], "shelf": shelves[0]}, key="K1")  # the retry lands on the other one
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert [h["operation"] for h in a.history(units[0])] == ["stow", "pick"]  # not stowed a second time

    reused = b.scan("stow", {"unit": units[1], "shelf": shelves[0]}, key="K1")
    assert reused.status_code == 422
    assert reused.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert b.scan("stow", {"unit": units[1], "shelf": shelves[0]}, headers=STAFF2, key="K1").status_code == 200

    # A refused scan is replayed too, even after the state changed so that it would now succeed.
    bad = a.scan("pick", {"unit": units[2], "reason": "x"}, key="K2")
    assert bad.status_code == 409
    a.scan("stow", {"unit": units[2], "shelf": shelves[0]})
    again = b.scan("pick", {"unit": units[2], "reason": "x"}, key="K2")
    assert (again.status_code, again.json()["code"]) == (409, bad.json()["code"])

    keys = a.run(a.db["idempotency_inventory"].find({}).to_list())
    assert len(keys) == 5  # every scan above that carried a key, once each
    assert all(k["_id"].startswith("inv:idem:") for k in keys)


def test_default_keeps_the_keys_in_redis(ctx: Ctx) -> None:
    assert type(ctx.client.app.state.idempotency) is IdempotencyStore  # type: ignore[attr-defined]
    ctx.product(PID)
    shelves, units = ctx.shelves(1), ctx.labels(PID, 1)
    assert ctx.scan("stow", {"unit": units[0], "shelf": shelves[0]}, headers=STAFF, key="K1").status_code == 200
    assert ctx.run(ctx.db["idempotency_inventory"].count_documents({})) == 0
