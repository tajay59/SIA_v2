"""media-worker with `FILE_STORE=gridfs`: the original comes from the incoming bucket, the three WebP files go to
the public bucket under the names the volume uses. `FakeGridBucket` here; MongoDB in tests/integration."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from cimh_common.blobs import GridBlobs
from cimh_common.outbox import new_event
from cimh_common.testing import FakeGridBucket
from media_worker.imaging import render, size_of
from media_worker.worker import MediaWorker, Settings


class Producer:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_and_wait(self, topic: str, value: bytes, key: bytes | None = None) -> None:
        self.sent.append(json.loads(value)["payload"])


def jpeg(size: tuple[int, int] = (2400, 1200)) -> bytes:
    out = io.BytesIO()
    exif = Image.Exif()
    exif[0x010F] = "SecretCam"
    Image.new("RGB", size, (200, 30, 30)).save(out, "JPEG", exif=exif)
    return out.getvalue()


def job(source: str, **payload: Any) -> Any:
    body = {"jobId": "JOBABC123", "productId": "MET0001", "sourcePath": source, "removeBackground": False}
    return new_event("image.process", {**body, **payload}, correlation_id="corr-1")


class Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.incoming, self.public, self.producer = FakeGridBucket(), FakeGridBucket(), Producer()
        self.volume = tmp_path
        self.worker = MediaWorker(
            Settings(media_root=tmp_path, file_store="gridfs"),
            self.producer,
            incoming=GridBlobs(self.incoming),
            public=GridBlobs(self.public),
        )

    def put(self, name: str, data: bytes) -> None:
        asyncio.run(GridBlobs(self.incoming).put(name, data))

    def run(self, event: Any) -> dict[str, Any]:
        asyncio.run(self.worker.handle(event))
        return self.producer.sent[-1]


def test_round_trip_incoming_to_public_renditions(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.put("a1b2c3d4e5f6.jpg", jpeg())
    result = rig.run(job("incoming/a1b2c3d4e5f6.jpg"))
    assert result == {
        "jobId": "JOBABC123", "productId": "MET0001", "ok": True, "fileId": "IMGABC123",
        "url": "/media/products/MET0001/IMGABC123.webp", "w": 1600, "h": 800,
    }  # fmt: skip
    assert rig.incoming.docs == {}  # the original is gone
    assert rig.public.filenames() == [
        "products/MET0001/IMGABC123.webp",
        "products/MET0001/IMGABC123@320.webp",
        "products/MET0001/IMGABC123@800.webp",
    ]
    by_name = {d["filename"]: d for d in rig.public.docs.values()}
    main = by_name["products/MET0001/IMGABC123.webp"]
    assert size_of(main["data"]) == (1600, 800)
    assert size_of(by_name["products/MET0001/IMGABC123@320.webp"]["data"]) == (320, 160)
    assert main["metadata"]["contentType"] == "image/webp"
    assert b"SecretCam" not in main["data"]
    assert not list(tmp_path.rglob("*"))  # nothing on the volume

    # Redelivered after success: the same answer, and still three files.
    assert rig.run(job("incoming/a1b2c3d4e5f6.jpg")) == result
    assert len(rig.public.docs) == 3
    # Redelivered while the original is still there (the result was not acknowledged): rewritten, not doubled.
    rig.put("a1b2c3d4e5f6.jpg", jpeg())
    assert rig.run(job("incoming/a1b2c3d4e5f6.jpg")) == result
    assert len(rig.public.docs) == 3


def test_announcement_pictures_and_bad_files(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.put("abcdef123456.png", jpeg((1200, 600)))
    result = rig.run(job("incoming/abcdef123456.png", target="announcement", productId=None))
    assert result["url"] == "/media/announcements/IMGABC123.webp"
    assert all(n.startswith("announcements/IMGABC123") for n in rig.public.filenames())

    rig.put("badbadbad1.jpg", b"\xff\xd8\xff garbage")
    result = rig.run(job("incoming/badbadbad1.jpg", jobId="JOBBAD1"))
    assert result["ok"] is False
    assert result["error"].startswith("not a usable image")
    assert rig.incoming.docs == {}
    assert rig.run(job("incoming/missing12345.jpg", jobId="JOBGONE"))["error"] == "source file missing"
    assert rig.run(job("public/products/x.webp"))["error"] == "invalid source path"
    assert len(rig.public.docs) == 3


def test_a_product_id_that_is_not_a_plain_name_goes_to_the_dlq(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.put("a1b2c3d4e5f6.jpg", jpeg())
    with pytest.raises(ValueError, match="bad file name"):
        asyncio.run(rig.worker.handle(job("incoming/a1b2c3d4e5f6.jpg", productId="..")))
    assert rig.public.docs == {}


def test_render_gives_the_files_process_writes(tmp_path: Path) -> None:
    from media_worker.imaging import process

    data = jpeg((1000, 500))
    (tmp_path / "in.jpg").write_bytes(data)
    on_disk = process(tmp_path / "in.jpg", tmp_path / "out", "IMG1", remove_background=False, remover=None)
    in_memory = render(data, remove_background=False, remover=None)
    assert (in_memory.width, in_memory.height) == (on_disk.width, on_disk.height) == (1000, 500)
    assert sorted(in_memory.files) == ["", "@320", "@800"]
    for suffix, blob in in_memory.files.items():
        assert (tmp_path / "out" / f"IMG1{suffix}.webp").read_bytes() == blob


def test_settings_read_the_store_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("FILE_STORE", "MONGO_URL", "MONGO_URL_FILE", "MONGO_DB"):
        monkeypatch.delenv(name, raising=False)
    s = Settings.from_env()
    assert (s.file_store, s.mongo_url, s.db_name) == ("local", None, "inventory")
    monkeypatch.setenv("FILE_STORE", "gridfs")
    monkeypatch.setenv("MONGO_DB", "stores")
    s = Settings.from_env()
    assert (s.file_store, s.db_name) == ("gridfs", "stores")
    monkeypatch.setenv("FILE_STORE", "tape")
    with pytest.raises(ValueError, match="FILE_STORE"):
        Settings.from_env()
