"""The file store interface (`cimh_common.blobs`): the volume and GridFS behave the same.

The GridFS store runs here on `FakeGridBucket` (the driver refuses a mongomock database); the same contract runs
on a real bucket in `tests/integration/test_files_gridfs.py`.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
from pathlib import Path
from typing import Any

import pytest

from cimh_common.blobs import (
    GridBlobs,
    LocalBlobs,
    ensure_bucket_indexes,
    file_store_mode,
    mongo_db,
    open_blobs,
    parse_range,
    safe_name,
)
from cimh_common.testing import AsyncMongoMock, FakeGridBucket, blob_store_contract


def test_the_volume_keeps_the_contract(tmp_path: Path) -> None:
    store = LocalBlobs(tmp_path / "protected")
    asyncio.run(blob_store_contract(store))
    assert (tmp_path / "protected" / "labels" / "l.pdf").read_bytes() == b"l"  # the layout the gateway reads
    assert not list(tmp_path.rglob("*.part"))


def test_gridfs_keeps_the_contract() -> None:
    bucket = FakeGridBucket()
    asyncio.run(blob_store_contract(GridBlobs(bucket)))
    # One stored file per name: replaced uploads are gone, not kept as revisions.
    assert bucket.filenames() == ["labels/l.pdf", "orders/R1/b@800.webp", "orders/R10/c.pdf"]


def test_gridfs_records_type_hash_and_metadata() -> None:
    async def go() -> None:
        bucket = FakeGridBucket()
        store = GridBlobs(bucket)
        await store.put("quarantine/F1.bin", b"abc", content_type="application/pdf", metadata={"why": "test"})
        info = await store.info("quarantine/F1.bin")
        assert info is not None
        assert info.content_type == "application/pdf"
        assert info.metadata["why"] == "test"
        # The validator is the content hash: the same bytes give the same one on every host.
        assert info.etag == hashlib.sha256(b"abc").hexdigest()
        # A copy left by another writer (two uploads of one name at the same moment) goes with the next write.
        await bucket.upload_from_stream("quarantine/F1.bin", io.BytesIO(b"stray"))
        assert len(bucket.docs) == 2
        assert await store.read("quarantine/F1.bin") == b"stray"  # the newest wins
        await store.put("quarantine/F1.bin", b"final")
        assert [d["data"] for d in bucket.docs.values()] == [b"final"]
        assert await store.delete("quarantine/F1.bin") is True
        assert bucket.docs == {}

    asyncio.run(go())


def test_gridfs_delete_tolerates_a_file_removed_meanwhile() -> None:
    async def go() -> None:
        bucket = FakeGridBucket()
        store = GridBlobs(bucket)
        await store.put("a.bin", b"1")
        real_delete = bucket.delete

        async def racing_delete(file_id: Any) -> None:
            await real_delete(file_id)
            await real_delete(file_id)  # someone else removed it first: NoFile

        bucket.delete = racing_delete  # type: ignore[method-assign]
        assert await store.delete("a.bin") is True
        await bucket.upload_from_stream("b.bin", io.BytesIO(b"old"))
        await store.put("b.bin", b"new")
        assert await store.read("b.bin") == b"new"

    asyncio.run(go())


def test_modes_and_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FILE_STORE", raising=False)
    assert file_store_mode() == "local"
    monkeypatch.setenv("FILE_STORE", " GridFS ")
    assert file_store_mode() == "gridfs"
    assert file_store_mode("local") == "local"
    with pytest.raises(ValueError, match="FILE_STORE"):
        file_store_mode("s3")

    local = open_blobs("local", "incoming", root=tmp_path)
    assert isinstance(local, LocalBlobs)
    assert local.base == tmp_path / "incoming"
    with pytest.raises(RuntimeError, match="data directory"):
        open_blobs("local", "incoming")
    with pytest.raises(RuntimeError, match="MONGO_URL"):
        open_blobs("gridfs", "public")
    with pytest.raises(ValueError, match="area"):
        open_blobs("local", "elsewhere", root=tmp_path)
    with pytest.raises(RuntimeError, match="MONGO_URL"):
        mongo_db(None, "inventory")
    # A real handle builds without connecting; the bucket is named after the area.
    db = mongo_db("mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=1", "inventory")
    grid = open_blobs("gridfs", "public", db=db)
    assert isinstance(grid, GridBlobs)
    assert grid.bucket._bucket_name == "files_public"


def test_bucket_indexes_are_the_drivers_own() -> None:
    db = AsyncMongoMock()
    asyncio.run(ensure_bucket_indexes(db, "protected"))
    files = db["files_protected.files"]._c.index_information()
    chunks = db["files_protected.chunks"]._c.index_information()
    assert files["filename_1_uploadDate_1"]["key"] == [("filename", 1), ("uploadDate", 1)]
    assert chunks["files_id_1_n_1"]["key"] == [("files_id", 1), ("n", 1)]
    assert chunks["files_id_1_n_1"]["unique"] is True


def test_volume_details(tmp_path: Path) -> None:
    async def go() -> None:
        store = LocalBlobs(tmp_path / "public")
        assert await store.ready() is True  # the area folder appears with the first file
        assert await store.names("products/P1/") == []
        await store.put("products/P1/IMG1.webp", b"1")
        assert await store.info("products/P1") is None  # a folder is not a file
        assert await store.read("products/P1") is None
        assert [p async for p in store.stream("products/P1")] == []
        assert await store.names("") == ["products/P1/IMG1.webp"]
        assert await LocalBlobs(tmp_path / "nowhere" / "deeper").ready() is False

    asyncio.run(go())


@pytest.mark.parametrize("name", ["a.pdf", "orders/ORD-1_x/FIL1.pdf", "products/P.1/IMG1@800.webp"])
def test_plain_names_pass(name: str) -> None:
    assert safe_name(name) == name


@pytest.mark.parametrize("name", ["..", "a/..", "a/./b", "/a", "a/", "a b", "a\\b", "", "x" * 301, "a/.b", "é.pdf"])
def test_other_names_are_refused(name: str) -> None:
    with pytest.raises(ValueError, match="bad file name"):
        safe_name(name)


@pytest.mark.parametrize(
    ("header", "want"),
    [
        (None, None),
        ("", None),
        ("items=0-5", None),
        ("bytes=0-99", (0, 99)),
        ("bytes=100-", (100, 999)),
        ("bytes=990-5000", (990, 999)),
        ("bytes=-100", (900, 999)),
        ("bytes=-5000", (0, 999)),
        ("BYTES=5-5", (5, 5)),
        ("bytes=0-1,5-9", None),  # several ranges: the whole file
        ("bytes=abc-", None),
        ("bytes=5", None),
        ("bytes=1000-", False),
        ("bytes=10-5", False),
        ("bytes=-0", False),
    ],
)
def test_range_headers(header: str | None, want: Any) -> None:
    assert parse_range(header, 1000) == want


def test_a_range_of_an_empty_file_cannot_be_met() -> None:
    assert parse_range("bytes=-5", 0) is False
    assert parse_range("bytes=0-", 0) is False
