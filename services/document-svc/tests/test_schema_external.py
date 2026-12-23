"""`FILE_STORE=gridfs` with `MONGO_SCHEMA=external`: document-svc builds nothing in the database, it checks what the
schema step built. (Rights on a real MongoDB: `tests/integration/test_schema_step.py`.)"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from cimh_common import schema_step
from cimh_common.blobs import GridBlobs
from cimh_common.schema_step import SchemaMismatch
from cimh_common.testing import FakeGridBucket, SchemaMock
from document_svc.dbschema import SCHEMA
from document_svc.files import GridFileStore


def store(db: SchemaMock) -> GridFileStore:
    return GridFileStore(db, GridBlobs(FakeGridBucket()))


def test_the_step_declares_the_records_and_the_protected_bucket() -> None:
    assert schema_step.load("document") is SCHEMA
    declared = asyncio.run(schema_step.declare(SCHEMA))
    assert set(declared.collections) == {"files_meta", "files_protected.files", "files_protected.chunks"}
    assert set(declared.validators) == {"files_meta"}
    assert {i.name for i in declared.indexes["files_meta"]} == {"id_1", "requestId_1"}


def test_self_mode_builds_them_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MONGO_SCHEMA", raising=False)
    db = SchemaMock()
    asyncio.run(store(db).ensure())
    assert "create files_meta" in db.commands
    assert "createIndexes files_protected.chunks.files_id_1_n_1" in db.commands


def test_external_mode_checks_and_changes_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MONGO_SCHEMA", "external")
    db = SchemaMock()
    with pytest.raises(SchemaMismatch, match="document: the schema step has not run"):
        asyncio.run(store(db).ensure())
    assert db.commands == []
    asyncio.run(schema_step.apply(db, SCHEMA))
    built = list(db.commands)
    asyncio.run(store(db).ensure())
    assert db.commands == built
