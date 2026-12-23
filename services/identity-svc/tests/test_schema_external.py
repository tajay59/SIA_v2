"""`MONGO_SCHEMA=external`: identity-svc builds nothing in the database; it checks what the schema step built and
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
from identity_svc.config import Settings
from identity_svc.dbschema import SCHEMA
from identity_svc.main import BASE, build_app
from identity_svc.schemas import SCHEMAS


def make_app(db: Any) -> Any:
    settings = Settings(service_secrets={"order": "o-secret"}, cookie_secure=True)
    return build_app(settings, db=db, redis=fakeredis.aioredis.FakeRedis(), configure_logs=False)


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
    assert {"accounts", "temp", "organisations", "auditlog", "locks_identity"} <= set(declared.collections)
    assert all(declared.indexes[name] for name in SCHEMAS)  # every collection has at least one index


def test_self_mode_builds_the_schema_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MONGO_SCHEMA", raising=False)
    db = SchemaMock()
    with TestClient(make_app(db)) as client:
        assert client.get("/health/ready").status_code == 200
    assert "create accounts" in db.commands
    assert asyncio.run(db[schema_step.SCHEMA_COLLECTION].find_one({})) is None  # the record is the step's


def test_external_mode_starts_on_the_steps_schema_and_changes_nothing(external: None) -> None:
    db = stepped()
    built = list(db.commands)
    assert asyncio.run(schema_step.apply(db, SCHEMA)).changes == []  # a second run finds nothing to do
    with TestClient(make_app(db)) as client:
        assert client.get("/health/ready").status_code == 200
        assert client.get(BASE + "/.well-known/jwks.json").status_code == 200
    assert db.commands == built  # no create, collMod, createIndexes or dropIndexes from the service


def test_external_mode_refuses_to_start_before_the_step_has_run(external: None) -> None:
    db = SchemaMock()
    assert "identity: the schema step has not run" in refusal(db)
    assert db.commands == []


def test_external_mode_refuses_a_validator_the_step_did_not_apply(
    external: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = stepped()
    monkeypatch.setitem(SCHEMAS, "accounts", document({"id": ID, "addedLater": ID}))
    assert "validators of accounts" in refusal(db)


def test_external_mode_refuses_when_an_index_is_missing(external: None) -> None:
    db = stepped()
    asyncio.run(db["accounts"].drop_index("email_1"))
    assert "index accounts.email_1 is missing" in refusal(db)
