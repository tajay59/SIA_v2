"""`SHARED_STATE=mongo`: order-svc keeps its idempotency keys in its own collection instead of Redis."""

from __future__ import annotations

import pytest

from cimh_common.idempotency import MongoIdempotencyStore

from .conftest import ADDRESS, USER, Ctx


@pytest.fixture
def mongo_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHARED_STATE", "mongo")


@pytest.mark.req("TR-API-6")
def test_submit_replays_from_the_collection(mongo_state: None, ctx: Ctx) -> None:
    assert isinstance(ctx.client.app.state.idempotency, MongoIdempotencyStore)  # type: ignore[attr-defined]
    ctx.cart_add("MET1")
    h = {**USER, "Idempotency-Key": "k-1"}
    body = {"shipTo": ADDRESS, "currency": "BBD"}
    a = ctx.client.post(ctx.url("/requests"), headers=h, json=body)
    b = ctx.client.post(ctx.url("/requests"), headers=h, json=body)
    assert a.status_code == b.status_code == 201
    assert a.json() == b.json()
    assert ctx.run(ctx.db["orders"].count_documents({"status": "SUBMITTED"})) == 1
    keys = ctx.run(ctx.db["idempotency_order"].find({}).to_list())
    assert [k["_id"].split(":")[:2] for k in keys] == [["ord", "idem"]]
