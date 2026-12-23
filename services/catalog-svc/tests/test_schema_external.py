"""`MONGO_SCHEMA=external`: catalog-svc builds nothing in the database; it checks what the schema step built and
refuses to start on a mismatch. (`SchemaMock` enforces no privilege: the split of rights is proven on a real
MongoDB in `tests/integration/test_schema_step.py`.)"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi.testclient import TestClient

from catalog_svc.config import Settings
from catalog_svc.dbschema import SCHEMA
from catalog_svc.main import BASE, build_app, build_push_app
from catalog_svc.schemas import SCHEMAS
from catalog_svc.store import XUSER_PIPELINE
from cimh_common import schema_step
from cimh_common.schema_step import SchemaMismatch
from cimh_common.testing import SchemaMock
from cimh_common.validation import ID, document

from .conftest import verifier


def make_app(db: Any) -> Any:
    # `create_view` is left at its default (True): in external mode the service must not reach it.
    return build_app(Settings(media_root="unused"), db=db, token_verifier=verifier(), configure_logs=False)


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
    assert {"product", "misc", "announcements", "locks_catalog"} <= set(declared.collections)
    # The file buckets are declared whatever FILE_STORE says; GridFS documents get no validator.
    buckets = {f"files_{area}.{part}" for area in ("incoming", "public") for part in ("files", "chunks")}
    assert buckets <= set(declared.collections)
    assert all(declared.indexes[name] for name in SCHEMAS)  # every collection has at least one index


def test_self_mode_builds_the_schema_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MONGO_SCHEMA", raising=False)
    db = SchemaMock()
    with TestClient(make_app(db)) as client:
        assert client.get("/health/ready").status_code == 200
    assert "create product" in db.commands
    assert asyncio.run(db[schema_step.SCHEMA_COLLECTION].find_one({})) is None  # the record is the step's


def test_external_mode_starts_on_the_steps_schema_and_changes_nothing(external: None) -> None:
    db = stepped()
    built = list(db.commands)
    assert asyncio.run(schema_step.apply(db, SCHEMA)).changes == []  # a second run finds nothing to do
    with TestClient(make_app(db)) as client:
        assert client.get("/health/ready").status_code == 200
        assert client.get(BASE + "/products").status_code == 200
    assert db.commands == built  # no create, collMod, createIndexes or dropIndexes from the service


def test_external_mode_refuses_to_start_before_the_step_has_run(external: None) -> None:
    db = SchemaMock()
    assert "catalog: the schema step has not run" in refusal(db)
    assert db.commands == []


def test_external_mode_refuses_a_validator_the_step_did_not_apply(
    external: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = stepped()
    monkeypatch.setitem(SCHEMAS, "product", document({"id": ID, "addedLater": ID}))
    assert "validators of product" in refusal(db)


def test_external_mode_refuses_when_an_index_is_missing(external: None) -> None:
    db = stepped()
    asyncio.run(db["product"].drop_index("product_text"))
    assert "index product.product_text is missing" in refusal(db)


def test_the_step_creates_the_view_the_service_reads() -> None:
    db = stepped()
    assert db.collections["xuser"]["type"] == "view"
    assert db.collections["xuser"]["options"] == {"viewOn": "product", "pipeline": XUSER_PIPELINE}


def test_the_push_app_checks_too(external: None) -> None:
    with (
        pytest.raises(SchemaMismatch, match="has not run"),
        TestClient(
            build_push_app(
                Settings(media_root="unused"), db=SchemaMock(), token_verifier=verifier(), configure_logs=False
            )
        ),
    ):
        pass
