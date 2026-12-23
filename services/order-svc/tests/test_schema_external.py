"""`MONGO_SCHEMA=external`: order-svc builds nothing in the database; it checks what the schema step built and
refuses to start on a mismatch. (`SchemaMock` enforces no privilege: the split of rights is proven on a real
MongoDB in `tests/integration/test_schema_step.py`.)"""

from __future__ import annotations

import asyncio
from typing import Any

import fakeredis.aioredis
import pytest
from fastapi.testclient import TestClient

from cimh_common import schema_step
from cimh_common.schema_step import SchemaMismatch
from cimh_common.testing import SchemaMock
from cimh_common.validation import ID, document
from order_svc.config import Settings
from order_svc.dbschema import SCHEMA
from order_svc.main import BASE, build_app
from order_svc.schemas import SCHEMAS

from .conftest import MINT, USER, MemoryDeps, verifier


def make_app(db: Any) -> Any:
    return build_app(
        Settings(),
        db=db,
        redis=fakeredis.aioredis.FakeRedis(),
        token_verifier=verifier(),
        directory=MINT.directory,
        deps=MemoryDeps(),
        configure_logs=False,
    )


@pytest.fixture
def external(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MONGO_SCHEMA", "external")


def stepped() -> SchemaMock:
    db = SchemaMock()
    asyncio.run(schema_step.apply(db, SCHEMA))
    return db


def refusal(db: SchemaMock) -> str:
    with pytest.raises(SchemaMismatch) as exc, TestClient(make_app(db)):
        pass
    return str(exc.value)


def test_the_step_takes_its_list_from_the_store() -> None:
    declared = asyncio.run(schema_step.declare(SCHEMA))
    assert set(SCHEMAS) <= set(declared.collections)
    assert set(declared.validators) == set(SCHEMAS)
    assert {"orders", "idempotency_order", "locks_order"} <= set(declared.collections)
    assert all(declared.indexes[name] for name in SCHEMAS)  # every collection has at least one index


def test_self_mode_builds_the_schema_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MONGO_SCHEMA", raising=False)
    db = SchemaMock()
    with TestClient(make_app(db)) as client:
        assert client.get("/health/ready").status_code == 200
    assert "create orders" in db.commands
    assert asyncio.run(db[schema_step.SCHEMA_COLLECTION].find_one({})) is None  # the record is the step's


def test_external_mode_starts_on_the_steps_schema_and_changes_nothing(external: None) -> None:
    db = stepped()
    built = list(db.commands)
    assert asyncio.run(schema_step.apply(db, SCHEMA)).changes == []  # a second run finds nothing to do
    with TestClient(make_app(db)) as client:
        assert client.get("/health/ready").status_code == 200
        assert client.get(BASE + "/requests", headers=USER).status_code == 200
    assert db.commands == built  # no create, collMod, createIndexes or dropIndexes from the service


def test_external_mode_refuses_to_start_before_the_step_has_run(external: None) -> None:
    db = SchemaMock()
    assert "order: the schema step has not run" in refusal(db)
    assert db.commands == []


def test_external_mode_refuses_a_validator_the_step_did_not_apply(
    external: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = stepped()
    monkeypatch.setitem(SCHEMAS, "orders", document({"id": ID, "addedLater": ID}))
    assert "validators of orders" in refusal(db)


def test_external_mode_refuses_when_an_index_is_missing(external: None) -> None:
    db = stepped()
    asyncio.run(db["orders"].drop_index("cartOf_1"))
    assert "index orders.cartOf_1 is missing" in refusal(db)


def old_request(rid: str) -> dict[str, Any]:
    """A request written before `nameKeys` existed: the name-keys upgrade fills it."""
    return {"id": rid, "status": "SUBMITTED", "customer": "USRUSER", "customerName": "Una User", "namesChecked": True}


def test_the_step_runs_the_upgrades_and_the_service_no_longer_does(external: None) -> None:
    db = SchemaMock()
    asyncio.run(db["orders"].insert_one(old_request("REQ1")))
    first = asyncio.run(schema_step.apply(db, SCHEMA))
    assert "upgrade name_keys: 1 documents changed" in first.changes
    assert asyncio.run(db["orders"].find_one({"id": "REQ1"}))["nameKeys"] == ["una user"]
    second = asyncio.run(schema_step.apply(db, SCHEMA))
    assert second.changes == []
    assert list(SCHEMA.upgrades) == ["view_and_sign", "shipments", "name_keys", "invoices"]

    asyncio.run(db["orders"].insert_one(old_request("REQ2")))
    with TestClient(make_app(db)) as client:
        assert client.get("/health/ready").status_code == 200
    assert "nameKeys" not in asyncio.run(db["orders"].find_one({"id": "REQ2"}))


def test_external_mode_refuses_when_an_upgrade_was_not_run(external: None, monkeypatch: pytest.MonkeyPatch) -> None:
    db = stepped()

    async def later(_db: Any) -> int:
        return 0

    monkeypatch.setitem(SCHEMA.upgrades, "later", later)
    assert "upgrade later not run" in refusal(db)
