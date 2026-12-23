"""document-svc with `FILE_STORE=gridfs`: bytes in the protected bucket, metadata in `files_meta`, downloads
streamed by the service after its permission check.

The bucket here is `FakeGridBucket` and the collection a mongomock one; `tests/integration/test_files_gridfs.py`
runs the same flows on MongoDB. Every existing test of this service that does not look at the volume or at
`X-Accel-Redirect` also runs here unchanged (see `_reuse`), on the `ctx` fixture below.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cimh_common.blobs import GridBlobs
from cimh_common.outbox import EventEnvelope
from cimh_common.testing import AsyncMongoMock, FakeGridBucket
from document_svc.config import Settings
from document_svc.consumer import make_handler
from document_svc.files import FileStore, GridFileStore, open_file_store
from document_svc.main import build_app

from . import test_files, test_generated, test_invoices
from .conftest import (
    EICAR,
    INVENTORY,
    MINT,
    OTHER,
    PDF,
    PEER,
    STAFF,
    USER,
    Ctx,
    FakeClamd,
    MemoryOrders,
    MemoryPublisher,
    request_doc,
    verifier,
)


@dataclass
class GridCtx(Ctx):
    db: AsyncMongoMock
    bucket: FakeGridBucket

    def meta(self, fid: str) -> dict[str, Any] | None:
        out: dict[str, Any] | None = asyncio.run(self.db["files_meta"].find_one({"id": fid}))
        return out

    def stored(self, name: str) -> bytes | None:
        return next((d["data"] for d in self.bucket.docs.values() if d["filename"] == name), None)


@pytest.fixture
def ctx(tmp_path: Path) -> Iterator[GridCtx]:
    """Shadows the volume fixture of conftest.py for this module: the same app on the GridFS file store."""
    orders = MemoryOrders(requests={"ORD1": request_doc("ORD1")})
    publisher, scanner = MemoryPublisher(), FakeClamd()
    db, bucket = AsyncMongoMock(), FakeGridBucket()
    app = build_app(
        Settings(data_dir=str(tmp_path / "unused"), file_store="gridfs"),
        token_verifier=verifier(),
        directory=MINT.directory,
        orders=orders,
        publisher=publisher,
        scanner=scanner,
        files=GridFileStore(db, GridBlobs(bucket)),
        configure_logs=False,
    )
    with TestClient(app) as client:
        yield GridCtx(client, orders, publisher, scanner, tmp_path, db, bucket)
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]  # nothing ever touches the volume


# ---------------------------------------------------------------- the existing tests, in this mode

_VOLUME_ONLY = ("ctx.root", "tmp_path", "x-accel-redirect", "_pdfs(")


def _reuse(module: ModuleType) -> list[str]:
    """Put the module's tests that take `ctx` and look only at the API into this module, so pytest runs them
    again on the fixture above (their parametrize marks come along)."""
    taken = []
    for name, fn in vars(module).items():
        if not (name.startswith("test_") and inspect.isfunction(fn) and "ctx" in inspect.signature(fn).parameters):
            continue
        source = inspect.getsource(fn)
        if any(marker in source for marker in _VOLUME_ONLY):
            continue
        globals()[name] = fn
        taken.append(name)
    return taken


REUSED = _reuse(test_files) + _reuse(test_generated) + _reuse(test_invoices)


def test_the_reused_tests_are_really_here() -> None:
    assert len(REUSED) >= 35, REUSED
    assert {"test_who_may_upload", "test_access_is_rechecked_on_every_download", "test_customers_cannot_delete",
            "test_customers_cannot_open_change_or_void"} <= set(REUSED)  # fmt: skip


# ---------------------------------------------------------------- upload, metadata, download


def _upload(ctx: GridCtx, **kw: Any) -> dict[str, Any]:
    r = ctx.upload("ORD1", **kw)
    assert r.status_code == 201, r.text
    return dict(r.json())


def test_upload_stores_bytes_in_the_bucket_and_metadata_in_the_collection(ctx: GridCtx) -> None:
    f = _upload(ctx)
    assert ctx.stored(f"orders/ORD1/{f['id']}.pdf") == PDF
    meta = ctx.meta(f["id"])
    assert meta is not None
    meta.pop("_id")
    assert meta == {**f, "generated": False}  # exactly the sidecar's fields (API answer + `generated`)
    assert isinstance(meta["uploadedAt"], str)
    # The answer, the event and what order-svc is told carry no database id.
    assert "_id" not in f
    assert "_id" not in ctx.orders.attached[0][1]
    assert "_id" not in ctx.publisher.sent[0][2].payload
    assert ctx.bucket.filenames() == [f"orders/ORD1/{f['id']}.pdf"]


def test_download_streams_the_bytes_with_the_same_headers(ctx: GridCtx) -> None:
    f = _upload(ctx, name="Signed copy é.pdf")
    r = ctx.client.get(ctx.url(f"/files/{f['id']}"), headers=USER)
    assert r.status_code == 200
    assert r.content == PDF
    assert "x-accel-redirect" not in r.headers
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-length"] == str(len(PDF))
    assert r.headers["cache-control"] == "private, no-store"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-disposition"].startswith('inline; filename="Signed copy _.pdf"')
    assert r.headers["accept-ranges"] == "bytes"
    assert r.headers["etag"] == f'"{f["sha256"]}"'
    assert "last-modified" in r.headers
    r = ctx.client.get(ctx.url(f"/files/{f['id']}"), headers=USER, params={"disposition": "attachment"})
    assert r.headers["content-disposition"].startswith("attachment;")


@pytest.mark.req("D3")
@pytest.mark.parametrize(("who", "status"), [(USER, 200), (PEER, 200), (STAFF, 200), (OTHER, 404), (None, 401)])
def test_bytes_only_after_the_permission_check(ctx: GridCtx, who: dict[str, str] | None, status: int) -> None:
    f = _upload(ctx)
    r = ctx.client.get(ctx.url(f"/files/{f['id']}"), headers=who or {})
    assert r.status_code == status
    assert (r.content == PDF) is (status == 200)
    assert b"%PDF" not in r.content or status == 200


def test_byte_ranges(ctx: GridCtx) -> None:
    f = _upload(ctx)
    url, n = ctx.url(f"/files/{f['id']}"), len(PDF)

    def get(rng: str, **extra: str) -> Any:
        return ctx.client.get(url, headers={**USER, "Range": rng, **extra})

    r = get("bytes=0-9")
    assert r.status_code == 206
    assert r.content == PDF[:10]
    assert r.headers["content-range"] == f"bytes 0-9/{n}"
    assert r.headers["content-length"] == "10"
    assert r.headers["content-type"] == "application/pdf"
    assert get("bytes=100-").content == PDF[100:]
    r = get("bytes=-7")
    assert r.content == PDF[-7:]
    assert r.headers["content-range"] == f"bytes {n - 7}-{n - 1}/{n}"
    assert get(f"bytes={n - 1}-{n + 500}").content == PDF[-1:]
    r = get(f"bytes={n}-")
    assert r.status_code == 416
    assert r.headers["content-range"] == f"bytes */{n}"
    assert r.content == b""
    r = get("bytes=0-1,5-6")  # several ranges: the whole file
    assert (r.status_code, r.content) == (200, PDF)
    # If-Range: the range only for the copy the client already has part of.
    assert get("bytes=0-9", **{"If-Range": f'"{f["sha256"]}"'}).status_code == 206
    r = get("bytes=0-9", **{"If-Range": '"another"'})
    assert (r.status_code, r.content) == (200, PDF)
    # A range request is checked like any other.
    assert ctx.client.get(url, headers={**OTHER, "Range": "bytes=0-9"}).status_code == 404


def test_a_record_without_its_bytes_is_404(ctx: GridCtx) -> None:
    f = _upload(ctx)
    ctx.bucket.docs.clear()
    r = ctx.client.get(ctx.url(f"/files/{f['id']}"), headers=STAFF)
    assert r.status_code == 404
    assert b"%PDF" not in r.content


def test_soft_delete_flags_the_record_and_keeps_the_bytes(ctx: GridCtx) -> None:
    f = _upload(ctx)
    r = ctx.client.request("DELETE", ctx.url(f"/files/{f['id']}"), headers=STAFF, json={"reason": "wrong file"})
    assert r.status_code == 204
    assert ctx.client.get(ctx.url(f"/files/{f['id']}"), headers=STAFF).status_code == 404
    meta = ctx.meta(f["id"])
    assert meta is not None
    assert meta["deleted"] is True
    assert meta["deletedReason"] == "wrong file"
    assert meta["deletedBy"]["id"] == "USRSTAFF"
    assert ctx.stored(f"orders/ORD1/{f['id']}.pdf") == PDF


@pytest.mark.req("TR-SEC-6")
def test_infected_upload_goes_to_quarantine_and_has_no_record(ctx: GridCtx) -> None:
    r = ctx.upload("ORD1", data=EICAR + b" trailing", name="invoice.pdf")
    assert r.status_code == 422
    assert r.json()["code"] == "FILE_INFECTED"
    (doc,) = ctx.bucket.docs.values()
    assert doc["filename"].startswith("quarantine/FIL")
    assert doc["filename"].endswith(".bin")
    assert doc["data"] == EICAR + b" trailing"
    info = doc["metadata"]["quarantine"]
    assert info["signature"] == "Eicar-Test-Signature"
    assert (info["requestId"], info["by"], info["name"]) == ("ORD1", "USRUSER", "invoice.pdf")
    fid = info["id"]
    assert ctx.meta(fid) is None  # no record: nothing can ever serve it
    assert ctx.client.get(ctx.url(f"/files/{fid}"), headers=STAFF).status_code == 404
    assert ctx.orders.attached == []
    assert ctx.publisher.types("audit.events") == ["audit.recorded"]


def test_kafka_down_removes_bytes_and_record(ctx: GridCtx) -> None:
    ctx.publisher.down = True
    assert ctx.upload("ORD1").status_code == 503
    assert ctx.bucket.docs == {}
    assert asyncio.run(ctx.db["files_meta"].count_documents({})) == 0


def test_labels_have_no_request_and_are_staff_only(ctx: GridCtx) -> None:
    body = {"productId": "MET0123", "productName": "Rain gauge", "barcodes": ["MET0123_0000000a"]}
    r = ctx.client.post(ctx.url("/internal/labels"), headers=INVENTORY, json=body)
    assert r.status_code == 201, r.text
    fid = r.json()["id"]
    stored = ctx.stored(f"labels/{fid}.pdf")
    assert stored is not None
    assert stored.startswith(b"%PDF")
    assert ctx.client.get(ctx.url(f"/files/{fid}"), headers=STAFF).content == stored
    assert ctx.client.get(ctx.url(f"/files/{fid}"), headers=USER).status_code == 404
    meta = ctx.meta(fid)
    assert meta is not None
    assert meta["requestId"] is None


# ---------------------------------------------------------------- generated documents and invoices


def _quoted(event_id: str = "EVT00000000000000000000000001") -> EventEnvelope:
    payload = {"orderId": "ORD1", "quoteVersion": 1, "cimhLineIds": ["L1"]}
    return EventEnvelope(eventId=event_id, type="order.quoted", payload=payload, correlationId="c1", actorId="USRSTAFF")


def test_a_redelivered_event_leaves_one_file_per_document(ctx: GridCtx) -> None:
    handle = make_handler(ctx.client.app.state.documents)  # type: ignore[attr-defined]
    asyncio.run(handle(_quoted()))
    first = dict(ctx.bucket.docs)
    assert len(first) == 2  # agreement + CIMH quote
    asyncio.run(handle(_quoted()))
    assert sorted(d["filename"] for d in ctx.bucket.docs.values()) == sorted(d["filename"] for d in first.values())
    assert asyncio.run(ctx.db["files_meta"].count_documents({})) == 2
    fid = ctx.publisher.sent[0][2].payload["fileId"]
    assert ctx.client.get(ctx.url(f"/files/{fid}"), headers=USER).content.startswith(b"%PDF")


def _invoice(number: str = "INV-1") -> dict[str, Any]:
    return {"kind": "invoice", "number": number, "date": "2026-12-01",
            "lines": [{"lineId": "L1", "description": "Rain gauge", "qty": 2, "unitPrice": "150.00"}]}  # fmt: skip


def test_replaced_and_voided_invoices_are_staff_only(ctx: GridCtx) -> None:
    ctx.orders.requests["ORD1"]["status"] = "DELIVERED"
    url = ctx.url("/requests/ORD1/invoices")
    first = ctx.client.post(url, headers=STAFF, json=_invoice()).json()
    assert ctx.client.get(ctx.url(f"/files/{first['id']}"), headers=USER).status_code == 200
    r = ctx.client.put(f"{url}/invoice", headers={**STAFF, "If-Match": "1"}, json=_invoice("INV-2"))
    assert r.status_code == 200, r.text
    second = r.json()
    old = ctx.meta(first["id"])
    assert old is not None
    assert (old["replaced"], old["replacedBy"]) == (True, second["id"])
    assert ctx.client.get(ctx.url(f"/files/{first['id']}"), headers=USER).status_code == 404
    assert ctx.client.get(ctx.url(f"/files/{first['id']}"), headers=STAFF).status_code == 200
    r = ctx.client.request(
        "DELETE", f"{url}/invoice", headers={**STAFF, "If-Match": "2"}, json={"reason": "wrong customer"}
    )
    assert r.status_code == 204, r.text
    gone = ctx.meta(second["id"])
    assert gone is not None
    assert gone["voided"] is True
    assert ctx.client.get(ctx.url(f"/files/{second['id']}"), headers=USER).status_code == 404
    assert ctx.client.get(ctx.url(f"/files/{second['id']}"), headers=STAFF).status_code == 200
    assert len(ctx.bucket.docs) == 2  # both PDFs kept for staff


def test_a_refused_invoice_leaves_nothing_behind(ctx: GridCtx) -> None:
    url = ctx.url("/requests/ORD1/invoices")
    assert ctx.client.post(url, headers=STAFF, json=_invoice()).status_code == 201
    assert ctx.client.post(url, headers=STAFF, json=_invoice("INV-9")).status_code == 409  # one per kind
    assert len(ctx.bucket.docs) == 1
    assert asyncio.run(ctx.db["files_meta"].count_documents({})) == 1


# ---------------------------------------------------------------- wiring


def test_start_up_makes_the_collection_indexes_and_readiness_names_the_store(ctx: GridCtx) -> None:
    info = ctx.db["files_meta"]._c.index_information()
    assert info["id_1"]["unique"] is True
    assert "requestId_1" in info
    assert "files_id_1_n_1" in ctx.db["files_protected.chunks"]._c.index_information()
    r = ctx.client.get("/health/ready")
    assert r.status_code == 200
    assert set(r.json()["checks"]) == {"files", "scanner"}


def test_the_store_is_chosen_by_the_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert isinstance(open_file_store("local", root=tmp_path), FileStore)
    with pytest.raises(RuntimeError, match="MONGO_URL"):
        open_file_store("gridfs", root=tmp_path)
    with pytest.raises(ValueError, match="FILE_STORE"):
        open_file_store("nfs", root=tmp_path)
    from cimh_common.blobs import mongo_db

    store = open_file_store("gridfs", root=tmp_path, db=mongo_db("mongodb://127.0.0.1:1/", "inventory"))
    assert isinstance(store, GridFileStore)
    assert store.rel_path({"id": "FIL1", "mime": "application/pdf", "requestId": "ORD1"}) == (
        "protected/orders/ORD1/FIL1.pdf"
    )

    for name in ("FILE_STORE", "MONGO_URL", "MONGO_URL_FILE", "MONGO_DB"):
        monkeypatch.delenv(name, raising=False)
    assert Settings.from_env().file_store == "local"
    monkeypatch.setenv("FILE_STORE", "gridfs")
    monkeypatch.setenv("MONGO_DB", "stores")
    s = Settings.from_env()
    assert (s.file_store, s.mongo_url, s.db_name) == ("gridfs", None, "stores")
    with pytest.raises(RuntimeError, match="MONGO_URL"):  # asked for the database without saying where it is
        build_app(s, token_verifier=verifier(), orders=MemoryOrders(), publisher=MemoryPublisher(),
                  scanner=FakeClamd(), configure_logs=False)  # fmt: skip
