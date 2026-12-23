"""Integration: `FILE_STORE=gridfs` on a real MongoDB (the unit tests run on an in-memory bucket).

- the blob-store contract on the driver's own `AsyncGridFSBucket`, a file larger than one chunk, replace without
  leftovers, two writers of one name;
- document-svc: upload -> download byte for byte, byte ranges across chunks, the permission check before any
  byte, soft delete, quarantine, metadata in `files_meta` under its strict validator, a redelivered event;
- catalog-svc -> media-worker -> `/media/…`: an original through the incoming bucket to served WebP files;
- the migration loaders (`files_to_gridfs.py`, `backfill_file_meta.py --gridfs`), and that document-svc then
  serves what they loaded.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import io
import json
import os
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
CHUNK = 261_120  # the driver's default chunk size (255 KiB)
# The standard anti-virus test file (not a virus), split so no scanner on a developer PC minds this source file.
EICAR = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$" + b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


def _db_name() -> str:
    return f"itest_files_{uuid.uuid4().hex[:8]}"


def _sync(mongo_url: str, name: str) -> Any:
    from pymongo import MongoClient

    return MongoClient(mongo_url, tz_aware=True)[name]


def _tool(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / "migrate" / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pdf(text: str = "Signed agreement") -> bytes:
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, invariant=True)
    c.drawString(72, 760, text)
    c.save()
    return buf.getvalue()


def _noise_png(side: int = 1100) -> bytes:
    """A PNG that cannot be compressed: several GridFS chunks after document-svc re-encodes it."""
    from PIL import Image

    out = io.BytesIO()
    Image.frombytes("RGB", (side, side), os.urandom(side * side * 3)).save(out, "PNG")
    return out.getvalue()


# ---------------------------------------------------------------- the store itself


def test_blob_contract_chunks_and_replace_on_real_gridfs(mongo_url: str) -> None:
    from pymongo import AsyncMongoClient

    from cimh_common.blobs import ensure_bucket_indexes, open_blobs
    from cimh_common.testing import blob_store_contract

    name = _db_name()
    big = os.urandom(3 * CHUNK + 12_345)

    async def go() -> None:
        client: Any = AsyncMongoClient(mongo_url, tz_aware=True)
        db = client[name]
        await ensure_bucket_indexes(db, "protected")
        store = open_blobs("gridfs", "protected", db=db)
        await blob_store_contract(store)

        await store.put("orders/BIG/large.bin", big, content_type="application/octet-stream")
        assert await store.read("orders/BIG/large.bin") == big
        across = b"".join([p async for p in store.stream("orders/BIG/large.bin", CHUNK - 10, 2 * CHUNK + 9)])
        assert across == big[CHUNK - 10 : 2 * CHUNK + 10]
        tail = b"".join([p async for p in store.stream("orders/BIG/large.bin", len(big) - 5)])
        assert tail == big[-5:]
        info = await store.info("orders/BIG/large.bin")
        assert info is not None
        assert (info.length, info.etag) == (len(big), hashlib.sha256(big).hexdigest())
        assert info.content_type == "application/octet-stream"

        # Two writers of one name at the same moment: a complete file is always there, and the next write
        # leaves exactly one.
        await asyncio.gather(store.put("orders/R/x.pdf", b"one" * 1000), store.put("orders/R/x.pdf", b"two" * 1000))
        assert await store.read("orders/R/x.pdf") in (b"one" * 1000, b"two" * 1000)
        await store.put("orders/R/x.pdf", b"three")
        assert await store.read("orders/R/x.pdf") == b"three"
        await client.close()

    asyncio.run(go())

    db = _sync(mongo_url, name)
    files, chunks = db["files_protected.files"], db["files_protected.chunks"]
    large = files.find_one({"filename": "orders/BIG/large.bin"})
    assert large["length"] == len(big)
    assert large["chunkSize"] == CHUNK
    assert chunks.count_documents({"files_id": large["_id"]}) == 4  # 3 full chunks + the rest
    assert files.count_documents({"filename": "orders/R/x.pdf"}) == 1
    # No chunk is left without its file (replaced and deleted files took theirs along).
    assert set(chunks.distinct("files_id")) == set(files.distinct("_id"))
    # The indexes made at start-up are the driver's own: it added none on its first upload.
    assert sorted(files.index_information()) == ["_id_", "filename_1_uploadDate_1"]
    assert sorted(chunks.index_information()) == ["_id_", "files_id_1_n_1"]
    assert chunks.index_information()["files_id_1_n_1"]["unique"] is True
    # The driver's own (sync) bucket reads what the store wrote: plain GridFS, nothing private.
    from gridfs import GridFSBucket

    assert (
        GridFSBucket(db, bucket_name="files_protected").open_download_stream_by_name("orders/BIG/large.bin").read()
        == big
    )


# ---------------------------------------------------------------- document-svc


class _Orders:
    """order-svc's answers: USRUSER owns ORD1, staff may see everything, anyone else nothing."""

    def __init__(self) -> None:
        self.attached: list[dict[str, Any]] = []
        self.request_doc: dict[str, Any] | None = None

    async def access(self, rid: str, user: str) -> dict[str, Any] | None:
        if rid != "ORD1":
            return None
        mine = user in ("USRUSER", "USRSTAFF")
        return {"allowed": mine, "canAct": user == "USRUSER", "status": "QUOTED", "type": "PAID", "quoteVersion": 1}

    async def attach(self, rid: str, file: dict[str, Any]) -> None:
        json.dumps(file)  # what the HTTP client does: a database id in here would fail
        self.attached.append(file)

    async def request(self, rid: str) -> dict[str, Any] | None:
        return self.request_doc


class _Publisher:
    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def publish(self, topic: str, key: str, event: Any) -> None:
        event.model_dump_json()
        self.sent.append(event)


class _Scanner:
    async def scan(self, data: bytes) -> str | None:
        return "Eicar-Test-Signature" if data.startswith(EICAR) else None

    async def ready(self) -> bool:
        return True


def _document_app(mongo_url: str, name: str, tmp_path: Path) -> tuple[Any, Any, _Orders, _Publisher]:
    from cimh_common.testing import TokenMint
    from document_svc.config import Settings
    from document_svc.main import build_app

    mint = TokenMint()
    orders, publisher = _Orders(), _Publisher()
    app = build_app(  # the real wiring: FILE_STORE=gridfs + MONGO_URL, nothing injected for the files
        Settings(file_store="gridfs", mongo_url=mongo_url, db_name=name, data_dir=str(tmp_path / "unused")),
        token_verifier=mint.verifier(),
        directory=mint.directory,
        orders=orders,
        publisher=publisher,
        scanner=_Scanner(),
        configure_logs=False,
    )
    return app, mint, orders, publisher


def test_document_svc_upload_download_delete_quarantine_on_real_gridfs(mongo_url: str, tmp_path: Path) -> None:
    name = _db_name()
    app, mint, orders, _ = _document_app(mongo_url, name, tmp_path)
    user = mint.bearer("user", "USRUSER", email="u@met.bb")
    other = mint.bearer("user", "USROTHER", email="o@else.org")
    staff = mint.bearer("staff", "USRSTAFF", email="s@cimh.edu.bb")
    base = "/api/documents/v1"
    db = _sync(mongo_url, name)
    pdf, png = _pdf(), _noise_png()

    def upload(data: bytes, filename: str, headers: dict[str, str], kind: str = "signed_agreement") -> Any:
        return client.post(
            f"{base}/files", headers=headers, data={"requestId": "ORD1", "kind": kind}, files={"file": (filename, data)}
        )

    with TestClient(app) as client:
        assert client.get("/health/ready").status_code == 200
        r = upload(pdf, "signed.pdf", user)
        assert r.status_code == 201, r.text
        small = r.json()
        got = client.get(f"{base}/files/{small['id']}", headers=user)
        assert (got.status_code, got.content) == (200, pdf)
        assert got.headers["etag"] == f'"{small["sha256"]}"'
        assert got.headers["cache-control"] == "private, no-store"
        assert "x-accel-redirect" not in got.headers
        # No byte before the permission check, for whole files and ranges alike.
        for headers in (other, {}, {**other, "Range": "bytes=0-9"}):
            refused = client.get(f"{base}/files/{small['id']}", headers=headers)
            assert refused.status_code in (401, 404)
            assert b"%PDF" not in refused.content

        # A file of several chunks: byte for byte, and ranges that cross chunk boundaries.
        r = upload(png, "scan.png", staff, kind="upload")
        assert r.status_code == 201, r.text
        large = r.json()
        assert large["size"] > 3 * CHUNK
        whole = client.get(f"{base}/files/{large['id']}", headers=staff)
        assert whole.status_code == 200
        assert len(whole.content) == large["size"]
        assert hashlib.sha256(whole.content).hexdigest() == large["sha256"]
        part = client.get(
            f"{base}/files/{large['id']}", headers={**staff, "Range": f"bytes={CHUNK - 100}-{2 * CHUNK + 99}"}
        )
        assert part.status_code == 206
        assert part.content == whole.content[CHUNK - 100 : 2 * CHUNK + 100]
        assert part.headers["content-range"] == f"bytes {CHUNK - 100}-{2 * CHUNK + 99}/{large['size']}"
        last = client.get(f"{base}/files/{large['id']}", headers={**staff, "Range": "bytes=-1000"})
        assert (last.status_code, last.content) == (206, whole.content[-1000:])
        beyond = client.get(f"{base}/files/{large['id']}", headers={**staff, "Range": f"bytes={large['size']}-"})
        assert beyond.status_code == 416

        # Soft delete: gone for everyone, record flagged, bytes kept.
        r = client.request("DELETE", f"{base}/files/{small['id']}", headers=staff, json={"reason": "wrong file"})
        assert r.status_code == 204, r.text
        assert client.get(f"{base}/files/{small['id']}", headers=staff).status_code == 404

        # An infected upload: quarantined, never recorded, never served.
        r = upload(EICAR, "invoice.pdf", user)
        assert (r.status_code, r.json()["code"]) == (422, "FILE_INFECTED")

    # What is in the database (read with the plain sync driver).
    metas = {m["id"]: m for m in db["files_meta"].find({})}
    assert set(metas) == {small["id"], large["id"]}
    assert metas[small["id"]]["deleted"] is True
    assert metas[small["id"]]["deletedReason"] == "wrong file"
    assert {k: metas[large["id"]].get(k) for k in large} == large  # absent = null in the API answer
    assert metas[large["id"]]["generated"] is False
    files = {f["filename"]: f for f in db["files_protected.files"].find({})}
    assert f"orders/ORD1/{small['id']}.pdf" in files  # bytes kept after the soft delete
    assert (
        db["files_protected.chunks"].count_documents({"files_id": files[f"orders/ORD1/{large['id']}.png"]["_id"]}) >= 4
    )
    (quarantined,) = [n for n in files if n.startswith("quarantine/")]
    info = files[quarantined]["metadata"]["quarantine"]
    assert info["signature"] == "Eicar-Test-Signature"
    assert info["id"] not in metas
    assert len(files) == 3
    assert len(orders.attached) == 2
    # The validator is on the collection, strict, and refuses a record without its fields.
    from pymongo.errors import WriteError

    options = db.list_collections(filter={"name": "files_meta"}).next()["options"]
    assert options["validationLevel"] == "strict"
    assert "sha256" in options["validator"]["$jsonSchema"]["required"]
    with pytest.raises(WriteError):
        db["files_meta"].insert_one({"id": "FILbroken"})
    assert db["files_meta"].index_information()["id_1"]["unique"] is True


def test_redelivered_event_writes_one_file_on_real_gridfs(mongo_url: str, tmp_path: Path) -> None:
    from cimh_common.outbox import EventEnvelope
    from document_svc.consumer import make_handler
    from document_svc.files import open_file_store
    from document_svc.service import DocumentService

    name = _db_name()
    orders, publisher = _Orders(), _Publisher()
    orders.request_doc = {
        "id": "ORD1", "type": "PROBONO", "status": "DELIVERED", "customer": "USRUSER", "customerName": "Una User",
        "organisationName": "Met Office", "currency": "BBD", "shipments": [],
        "lines": [{"lineId": "L1", "productId": "MET1", "product": {"name": "Rain gauge"}, "qty": 2,
                   "source": "CIMH", "supplier": None}],
        "shipTo": {"line1": "Husbands", "city": "St James", "country": "BB", "firstname": "Una", "lastname": "User"},
    }  # fmt: skip
    event = EventEnvelope(
        type="order.delivered", payload={"orderId": "ORD1", "orderType": "PROBONO"}, correlationId="c1", actorId="U1"
    )

    async def go() -> None:
        from pymongo import AsyncMongoClient

        client: Any = AsyncMongoClient(mongo_url, tz_aware=True)
        store = open_file_store("gridfs", root=tmp_path, db=client[name])
        await store.ensure()
        handle = make_handler(DocumentService(store, orders, publisher, _Scanner()))  # type: ignore[arg-type]
        await handle(event)
        await handle(event)
        await client.close()

    asyncio.run(go())
    db = _sync(mongo_url, name)
    assert db["files_protected.files"].count_documents({}) == 1
    assert db["files_meta"].count_documents({}) == 1
    assert len({e.payload["fileId"] for e in publisher.sent}) == 1
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


# ---------------------------------------------------------------- catalog-svc -> media-worker -> /media/


def test_image_from_upload_to_served_renditions_on_real_gridfs(mongo_url: str, tmp_path: Path) -> None:
    from PIL import Image
    from pymongo import AsyncMongoClient

    from catalog_svc.config import Settings
    from catalog_svc.main import build_app
    from cimh_common.blobs import open_blobs
    from cimh_common.outbox import EventEnvelope
    from cimh_common.testing import TokenMint
    from media_worker.worker import MediaWorker
    from media_worker.worker import Settings as WorkerSettings

    name = _db_name()
    mint = TokenMint()
    staff = mint.bearer("staff", "USRS", email="s@cimh.edu.bb")
    app = build_app(  # the real wiring: buckets opened from FILE_STORE + the service's own database
        Settings(file_store="gridfs", media_root=str(tmp_path / "unused")),
        db=AsyncMongoClient(mongo_url, tz_aware=True)[name],
        token_verifier=mint.verifier(),
        directory=mint.directory,
        configure_logs=False,
    )
    photo = io.BytesIO()
    Image.new("RGB", (2000, 1000), (20, 120, 200)).save(photo, "JPEG")
    results: list[dict[str, Any]] = []

    class Producer:
        async def send_and_wait(self, topic: str, value: bytes, key: bytes | None = None) -> None:
            results.append(json.loads(value)["payload"])

    async def work(job: dict[str, Any]) -> None:
        client: Any = AsyncMongoClient(mongo_url, tz_aware=True)
        db = client[name]
        worker = MediaWorker(
            WorkerSettings(media_root=tmp_path / "unused", file_store="gridfs"),
            Producer(),
            incoming=open_blobs("gridfs", "incoming", db=db),
            public=open_blobs("gridfs", "public", db=db),
        )
        event = EventEnvelope.model_validate({k: job[k] for k in EventEnvelope.model_fields if k in job})
        await worker.handle(event)
        await worker.handle(event)  # redelivered
        await client.close()

    db = _sync(mongo_url, name)
    with TestClient(app) as client:
        body = {"name": "Rain gauge", "type": "MET", "department": "Met", "sellable": True, "probono": False,
                "threshold": 0}  # fmt: skip
        pid = client.post("/api/catalog/v1/products", headers=staff, json=body).json()["id"]
        r = client.post(
            f"/api/catalog/v1/products/{pid}/images", headers=staff, files=[("files", ("a.jpg", photo.getvalue()))]
        )
        assert r.status_code == 202, r.text
        job = next(e for e in db["product"].find_one({"id": pid})["outbox"] if e["type"] == "image.process")
        source = job["payload"]["sourcePath"]
        assert db["files_incoming.files"].count_documents({"filename": source.removeprefix("incoming/")}) == 1

        asyncio.run(work(job))
        assert [r["ok"] for r in results] == [True, True]
        assert results[0] == results[1]
        assert db["files_incoming.files"].count_documents({}) == 0  # the original is gone
        assert db["files_public.files"].count_documents({}) == 3  # and the redelivery doubled nothing

        url = results[0]["url"]
        assert url == f"/media/products/{pid}/{results[0]['fileId']}.webp"
        served = client.get(url)  # anonymous
        assert served.status_code == 200
        assert served.headers["content-type"] == "image/webp"
        assert served.headers["cache-control"] == "public, max-age=31536000, immutable"
        with Image.open(io.BytesIO(served.content)) as im:
            assert (im.format, im.size) == ("WEBP", (1600, 800))
        assert client.get(url, headers={"If-None-Match": served.headers["etag"]}).status_code == 304
        small = client.get(url.replace(".webp", "@320.webp"))
        with Image.open(io.BytesIO(small.content)) as im:
            assert im.size == (320, 160)
        assert client.get(url.replace(".webp", "@999.webp")).status_code == 404
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


# ---------------------------------------------------------------- the migration loaders


def test_loaders_fill_gridfs_and_document_svc_serves_the_result(mongo_url: str, tmp_path: Path) -> None:
    from pymongo import AsyncMongoClient

    from cimh_common.blobs import open_blobs

    loader, backfill = _tool("files_to_gridfs"), _tool("backfill_file_meta")
    name = _db_name()
    media = tmp_path / "media"
    pdf, other_pdf = _pdf("Legacy invoice"), _pdf("Legacy upload")
    fid, bare = "FIL" + "A" * 24, "FIL" + "B" * 24

    def write(rel: str, data: bytes) -> None:
        (media / rel).parent.mkdir(parents=True, exist_ok=True)
        (media / rel).write_bytes(data)

    write("public/products/MET1/IMG1.webp", b"webp-main")
    write("public/products/MET1/IMG1@320.webp", b"webp-small")
    write(f"protected/orders/ORD1/{fid}.pdf", pdf)
    write(f"protected/orders/ORD1/{bare}.pdf", other_pdf)  # loaded before sidecars existed: no metadata
    meta = {"id": fid, "requestId": "ORD1", "kind": "invoice", "name": "ORD1.pdf", "mime": "application/pdf",
            "size": len(pdf), "sha256": hashlib.sha256(pdf).hexdigest(), "generated": True,
            "uploadedBy": {"id": "svc:migrate", "name": "Legacy migration", "role": "system"},
            "uploadedAt": "2026-11-08T00:00:00+00:00"}  # fmt: skip
    write(f"protected/meta/{fid}.json", json.dumps(meta).encode())
    write("protected/meta/broken.json", b"{not json")
    write("quarantine/FILQ1.bin", b"held")
    write("quarantine/FILQ1.json", json.dumps({"id": "FILQ1", "signature": "Test"}).encode())
    write("incoming/a1b2c3d4.jpg", b"waiting")

    async def run(dry: bool = False) -> dict[str, dict[str, int]]:
        client: Any = AsyncMongoClient(mongo_url, tz_aware=True)
        db = client[name]
        out: dict[str, dict[str, int]] = await loader.load(
            media,
            public=open_blobs("gridfs", "public", db=db),
            protected=open_blobs("gridfs", "protected", db=db),
            metas=db["files_meta"],
            dry=dry,
        )
        await client.close()
        return out

    db = _sync(mongo_url, name)
    counted = asyncio.run(run(dry=True))
    assert counted["public"]["loaded"] == 2
    assert db.list_collection_names() == []  # a dry run writes nothing

    first = asyncio.run(run())
    assert first["public"] == {"loaded": 2, "replaced": 0, "same": 0, "bad_name": 0}
    assert first["protected"] == {"loaded": 2, "replaced": 0, "same": 0, "bad_name": 0}
    assert first["quarantine"]["loaded"] == 1
    assert first["meta"] == {"written": 1, "unreadable": 1}
    assert first["incoming"] == {"not_loaded": 1}

    # A flag set since the load survives a re-run; unchanged files are skipped; changed bytes replace.
    db["files_meta"].update_one({"id": fid}, {"$set": {"voided": True}})
    write("public/products/MET1/IMG1@320.webp", b"webp-small-v2")
    second = asyncio.run(run())
    assert second["public"] == {"loaded": 0, "replaced": 1, "same": 1, "bad_name": 0}
    assert second["protected"]["same"] == 2
    assert second["quarantine"]["same"] == 1
    assert db["files_meta"].find_one({"id": fid})["voided"] is True
    assert db["files_public.files"].count_documents({}) == 2
    assert db["files_protected.files"].count_documents({}) == 3
    assert db["files_protected.files"].find_one({"filename": "quarantine/FILQ1.bin"})["metadata"]["quarantine"] == {
        "id": "FILQ1", "signature": "Test",
    }  # fmt: skip
    assert db["files_incoming.files"].count_documents({}) == 0

    # The file without a sidecar gets its record from the order's file list (backfill_file_meta.py --gridfs).
    entry = {"id": bare, "kind": "upload", "name": "letter.pdf", "mime": "application/pdf", "size": len(other_pdf),
             "sha256": hashlib.sha256(other_pdf).hexdigest(), "path": f"protected/orders/ORD1/{bare}.pdf",
             "uploadedBy": None, "uploadedAt": {"$date": "2026-11-08T00:00:00Z"}}  # fmt: skip
    missing = {**entry, "id": "FIL" + "C" * 24, "path": "protected/orders/ORD1/nothing.pdf"}
    known = {**entry, "id": fid}
    lines = [json.dumps({"id": "ORD1", "files": [entry, missing, known]}), ""]

    async def fill(dry: bool) -> dict[str, int]:
        client: Any = AsyncMongoClient(mongo_url, tz_aware=True)
        d = client[name]
        out: dict[str, int] = await backfill.gridfs(
            lines, d["files_meta"], open_blobs("gridfs", "protected", db=d), dry
        )
        await client.close()
        return out

    assert asyncio.run(fill(True)) == {"written": 1, "exists": 1, "no_file": 1}
    assert db["files_meta"].count_documents({}) == 1
    assert asyncio.run(fill(False)) == {"written": 1, "exists": 1, "no_file": 1}
    assert asyncio.run(fill(False)) == {"written": 0, "exists": 2, "no_file": 1}
    assert db["files_meta"].find_one({"id": bare})["generated"] is False

    # document-svc (strict validator applied over the loaded records) serves both loaded files.
    app, mint, _, _ = _document_app(mongo_url, name, tmp_path)
    staff = mint.bearer("staff", "USRSTAFF", email="s@cimh.edu.bb")
    user = mint.bearer("user", "USRUSER", email="u@met.bb")
    with TestClient(app) as client:
        assert client.get(f"/api/documents/v1/files/{bare}", headers=user).content == other_pdf
        assert client.get(f"/api/documents/v1/files/{fid}", headers=staff).content == pdf
        assert client.get(f"/api/documents/v1/files/{fid}", headers=user).status_code == 404  # voided: staff only
        assert client.get("/api/documents/v1/files/FILQ1", headers=staff).status_code == 404
