"""`files_to_gridfs.py` without a database server: the loader on the in-memory bucket (the real driver is covered
by `tests/integration/test_files_gridfs.py`)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "migrate"))
import files_to_gridfs

from cimh_common.blobs import GridBlobs
from cimh_common.testing import AsyncMongoMock, FakeGridBucket


def tree(media: Path) -> None:
    def write(rel: str, data: bytes) -> None:
        (media / rel).parent.mkdir(parents=True, exist_ok=True)
        (media / rel).write_bytes(data)

    write("public/products/MET1/IMG1.webp", b"picture")
    write("protected/orders/ORD1/FILA.pdf", b"%PDF-1.4 invoice")
    meta = {"id": "FILA", "requestId": "ORD1", "kind": "invoice", "name": "ORD1.pdf"}
    write("protected/meta/FILA.json", json.dumps(meta).encode())
    write("protected/meta/broken.json", b"{not json")
    write("quarantine/FILQ.bin", b"held")
    write("quarantine/FILQ.json", json.dumps({"id": "FILQ", "signature": "Test"}).encode())
    write("incoming/waiting.jpg", b"original")


def test_load_is_rerunnable_and_a_dry_run_writes_nothing(tmp_path: Path) -> None:
    tree(tmp_path)
    public, protected = FakeGridBucket(), FakeGridBucket()
    metas = AsyncMongoMock()["files_meta"]

    async def run(dry: bool = False) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = await files_to_gridfs.load(
            tmp_path, public=GridBlobs(public), protected=GridBlobs(protected), metas=metas, dry=dry
        )
        return out

    async def go() -> None:
        planned = await run(dry=True)
        assert planned["public"]["loaded"] == 1
        assert planned["protected"]["loaded"] == 1
        assert public.docs == {}
        assert protected.docs == {}
        assert await metas.count_documents({}) == 0

        first = await run()
        assert first["public"] == {"loaded": 1, "replaced": 0, "same": 0, "bad_name": 0}
        assert first["protected"] == {"loaded": 1, "replaced": 0, "same": 0, "bad_name": 0}
        assert first["quarantine"]["loaded"] == 1
        assert first["meta"] == {"written": 1, "unreadable": 1}
        assert first["incoming"] == {"not_loaded": 1}
        assert public.filenames() == ["products/MET1/IMG1.webp"]
        assert protected.filenames() == ["orders/ORD1/FILA.pdf", "quarantine/FILQ.bin"]  # no sidecar in the bucket
        record: Any = await metas.find_one({"id": "FILA"})
        assert record["requestId"] == "ORD1"

        # A flag set since the load stays; unchanged bytes are skipped; changed bytes replace the stored file.
        await metas.update_one({"id": "FILA"}, {"$set": {"deleted": True}})
        (tmp_path / "public/products/MET1/IMG1.webp").write_bytes(b"new picture")
        again = await run()
        assert again["public"]["replaced"] == 1
        assert again["protected"]["same"] == 1
        assert again["quarantine"]["same"] == 1
        assert len(public.docs) == 1
        assert await GridBlobs(public).read("products/MET1/IMG1.webp") == b"new picture"
        record = await metas.find_one({"id": "FILA"})
        assert record["deleted"] is True

    asyncio.run(go())


def test_main_refuses_a_missing_folder(tmp_path: Path) -> None:
    assert files_to_gridfs.main([str(tmp_path / "nowhere")]) == 2
    assert files_to_gridfs.main([str(tmp_path), "--db"]) == 2
