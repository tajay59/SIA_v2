"""catalog-svc with `FILE_STORE=gridfs`: originals go to the incoming bucket, deletes reach the public bucket, and
the service answers `/media/…` itself (for the gateway to proxy and cache).

`FakeGridBucket` here; MongoDB in tests/integration. The existing image tests that do not look at the volume run
again on this module's `ctx` (see `_reuse`).
"""

from __future__ import annotations

import asyncio
import inspect
import io
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from catalog_svc.config import Settings
from catalog_svc.consumer import make_handler
from catalog_svc.main import build_app
from cimh_common.blobs import GridBlobs
from cimh_common.outbox import EventEnvelope
from cimh_common.testing import AsyncMongoMock, FakeGridBucket

from . import test_announcements, test_images
from .conftest import ADMIN, MINT, STAFF, USER, Ctx, lookup, verifier

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


class GridCtx(Ctx):
    def __init__(self, tmp_path: Path) -> None:
        self.incoming, self.public = FakeGridBucket(), FakeGridBucket()
        self.db = AsyncMongoMock()
        self.settings = Settings(media_root=str(tmp_path), file_store="gridfs")
        self.app = build_app(
            self.settings,
            db=self.db,
            token_verifier=verifier(),
            directory=MINT.directory,
            lookup_account=lookup,
            configure_logs=False,
            create_view=False,
            incoming=GridBlobs(self.incoming),
            public=GridBlobs(self.public),
        )
        self.client = TestClient(self.app)
        self.loop = asyncio.new_event_loop()
        self.media = tmp_path

    def put_public(self, name: str, data: bytes = b"x") -> None:
        self.run(GridBlobs(self.public).put(name, data, content_type="image/webp"))


@pytest.fixture
def ctx(tmp_path: Path) -> Iterator[GridCtx]:
    """Shadows conftest's volume fixture for this module: the same app with its files in (fake) GridFS buckets."""
    c = GridCtx(tmp_path)
    with c.client:
        yield c
    c.loop.close()
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]  # nothing ever touches the volume


_VOLUME_ONLY = ("ctx.media", "tmp_path", "Path(")


def _reuse(module: ModuleType, only: str) -> list[str]:
    taken = []
    for name, fn in vars(module).items():
        if not (name.startswith("test_") and inspect.isfunction(fn) and "ctx" in inspect.signature(fn).parameters):
            continue
        source = inspect.getsource(fn)
        if only not in source or any(marker in source for marker in _VOLUME_ONLY):
            continue
        globals()[name] = fn
        taken.append(name)
    return taken


REUSED = _reuse(test_images, "") + _reuse(test_announcements, "image")


def test_the_reused_tests_are_really_here() -> None:
    assert "test_processed_images_are_attached_once_and_the_first_is_primary" in REUSED
    assert len(REUSED) >= 3, REUSED


# ---------------------------------------------------------------- uploads


def test_product_upload_goes_to_the_incoming_bucket(ctx: GridCtx) -> None:
    p = ctx.create()
    files = [("files", ("a.jpg", JPEG, "image/jpeg")), ("files", ("b.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32, "x"))]
    r = ctx.client.post(ctx.url(f"/products/{p['id']}/images"), headers=STAFF, files=files)
    assert r.status_code == 202, r.text
    events = [e for e in ctx.product(p["id"])["outbox"] if e["type"] == "image.process"]
    # The job names the original as before; media-worker finds it in the bucket under the file name.
    sources = [e["payload"]["sourcePath"] for e in events]
    assert all(s.startswith("incoming/") for s in sources)
    assert sorted(ctx.incoming.filenames()) == sorted(s.removeprefix("incoming/") for s in sources)
    assert sorted(Path(n).suffix for n in ctx.incoming.filenames()) == [".jpg", ".png"]


def test_a_refused_upload_leaves_nothing_in_the_bucket(ctx: GridCtx) -> None:
    p = ctx.create()
    url = ctx.url(f"/products/{p['id']}/images")
    files = [("files", ("a.jpg", JPEG, "image/jpeg")), ("files", ("evil.jpg", b"<?php echo 1;", "image/jpeg"))]
    assert ctx.client.post(url, headers=STAFF, files=files).status_code == 422  # the first was already written
    assert ctx.client.post(url, headers=USER, files=files[:1]).status_code == 403
    assert ctx.incoming.docs == {}


def test_deleting_an_image_removes_its_files_from_the_public_bucket(ctx: GridCtx) -> None:
    p = ctx.create()
    test_images.processed(ctx, p["id"], "IMG1")
    test_images.processed(ctx, p["id"], "IMG2")
    for name in ("IMG1.webp", "IMG1@320.webp", "IMG2.webp", "IMG2@800.webp", "IMG2@320.webp"):
        ctx.put_public(f"products/{p['id']}/{name}")
    ctx.put_public("products/OTHER/IMG2.webp")
    assert ctx.client.delete(ctx.url(f"/products/{p['id']}/images/IMG2"), headers=STAFF).status_code == 204
    assert sorted(ctx.public.filenames()) == sorted(
        ["products/OTHER/IMG2.webp", f"products/{p['id']}/IMG1.webp", f"products/{p['id']}/IMG1@320.webp"]
    )


def test_announcement_upload_and_the_sweep_of_unused_pictures(ctx: GridCtx) -> None:
    from datetime import UTC, datetime, timedelta

    used = test_announcements.upload(ctx).json()["fileId"]
    unused = test_announcements.upload(ctx).json()["fileId"]
    assert len(ctx.incoming.docs) == 2
    job = [e for e in ctx.misc("announcements")["outbox"] if e["type"] == "image.process"][-1]
    assert job["payload"]["sourcePath"].removeprefix("incoming/") in ctx.incoming.filenames()
    for fid in (used, unused):
        test_announcements.finish(ctx, fid)
        for suffix in ("", "@800", "@320"):
            ctx.put_public(f"announcements/{fid}{suffix}.webp")
    test_announcements.make(ctx, picture={"fileId": used})
    old = datetime.now(UTC) - timedelta(days=3)
    ctx.run(
        ctx.db["misc"].update_one(
            {"id": "announcements"}, {"$set": {f"images.{used}.createdAt": old, f"images.{unused}.createdAt": old}}
        )
    )
    assert test_announcements.upload(ctx).status_code == 202  # the next upload sweeps
    names = ctx.public.filenames()
    assert len(names) == 3
    assert all(n.startswith(f"announcements/{used}") for n in names)


# ---------------------------------------------------------------- /media/ (the gateway proxies and caches it)


def test_public_images_are_served_without_sign_in_and_cacheable(ctx: GridCtx) -> None:
    ctx.put_public("products/MET0001/IMG1@800.webp", b"RIFFxxxxWEBPimage")
    r = ctx.client.get("/media/products/MET0001/IMG1@800.webp")  # no token
    assert r.status_code == 200
    assert r.content == b"RIFFxxxxWEBPimage"
    assert r.headers["content-type"] == "image/webp"
    assert r.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-length"] == "17"
    assert "last-modified" in r.headers
    assert "set-cookie" not in r.headers
    etag = r.headers["etag"]
    assert etag.startswith('"')
    assert etag.endswith('"')

    again = ctx.client.get("/media/products/MET0001/IMG1@800.webp", headers={"If-None-Match": etag})
    assert (again.status_code, again.content) == (304, b"")
    assert again.headers["etag"] == etag
    assert again.headers["cache-control"] == "public, max-age=31536000, immutable"
    weak = ctx.client.get("/media/products/MET0001/IMG1@800.webp", headers={"If-None-Match": f'"x", W/{etag}'})
    assert weak.status_code == 304
    assert ctx.client.get("/media/products/MET0001/IMG1@800.webp", headers={"If-None-Match": "*"}).status_code == 304
    stale = ctx.client.get("/media/products/MET0001/IMG1@800.webp", headers={"If-None-Match": '"old"'})
    assert stale.status_code == 200

    head = ctx.client.head("/media/products/MET0001/IMG1@800.webp")
    assert (head.status_code, head.content) == (200, b"")
    assert head.headers["content-length"] == "17"
    assert head.headers["etag"] == etag

    ctx.put_public("announcements/IMGA1.webp", b"banner")
    assert ctx.client.get("/media/announcements/IMGA1.webp").content == b"banner"


@pytest.mark.parametrize(
    "path",
    [
        "/media/products/MET0001/NOPE.webp",
        "/media/products/MET0001/secret.pdf",
        "/media/incoming/a1b2c3d4.jpg",
        "/media/products/MET0001/deeper/IMG1.webp",
        "/media/products/IMG1.webp",
        "/media/other/IMG1.webp",
        "/media/products/..%2F..%2Fx/IMG1.webp",
        "/media/products/.hidden/IMG1.webp",
        "/media/",
    ],
)
def test_only_processed_images_are_reachable(ctx: GridCtx, path: str) -> None:
    for name in ("products/MET0001/secret.pdf", "products/MET0001/deeper/IMG1.webp", "other/IMG1.webp"):
        ctx.put_public(name)
    ctx.run(GridBlobs(ctx.incoming).put("a1b2c3d4.jpg", b"original"))
    r = ctx.client.get(path)
    assert r.status_code == 404
    assert "immutable" not in r.headers.get("cache-control", "")  # a miss must not be cached for a year


def test_media_route_exists_only_in_gridfs_mode_and_stays_out_of_the_api_document(ctx: GridCtx, tmp_path: Path) -> None:
    assert not [p for p in ctx.app.openapi()["paths"] if p.startswith("/media")]
    local = Ctx(tmp_path / "volume")
    with local.client:
        (tmp_path / "volume" / "public" / "products" / "P1").mkdir(parents=True)
        (tmp_path / "volume" / "public" / "products" / "P1" / "IMG1.webp").write_bytes(b"x")
        assert local.client.get("/media/products/P1/IMG1.webp").status_code == 404  # the gateway serves the volume
    local.loop.close()
    for f in (tmp_path / "volume").rglob("*.webp"):
        f.unlink()


def test_an_image_removed_between_the_two_reads_is_404(ctx: GridCtx, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx.put_public("products/MET0001/IMG1.webp")

    async def gone(name: str) -> None:
        return None

    monkeypatch.setattr(ctx.app.state.public, "read", gone)
    assert ctx.client.get("/media/products/MET0001/IMG1.webp").status_code == 404


def test_start_up_prepares_the_incoming_bucket_and_env_chooses_the_store(
    ctx: GridCtx, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "files_id_1_n_1" in ctx.db["files_incoming.chunks"]._c.index_information()
    monkeypatch.delenv("FILE_STORE", raising=False)
    assert Settings.from_env().file_store == "local"
    monkeypatch.setenv("FILE_STORE", "gridfs")
    assert Settings.from_env().file_store == "gridfs"


# ---------------------------------------------------------------- with media-worker: upload -> worker -> /media/


def test_upload_to_served_image_with_the_real_worker(ctx: GridCtx) -> None:
    import json

    from media_worker.worker import MediaWorker
    from media_worker.worker import Settings as WorkerSettings

    class Producer:
        def __init__(self) -> None:
            self.results: list[EventEnvelope] = []

        async def send_and_wait(self, topic: str, value: bytes, key: bytes | None = None) -> None:
            self.results.append(EventEnvelope.model_validate(json.loads(value)))

    photo = io.BytesIO()
    Image.new("RGB", (900, 600), (20, 120, 200)).save(photo, "JPEG")
    p = ctx.create()
    r = ctx.client.post(
        ctx.url(f"/products/{p['id']}/images"), headers=STAFF, files=[("files", ("a.jpg", photo.getvalue(), "x"))]
    )
    assert r.status_code == 202, r.text
    job = next(e for e in ctx.product(p["id"])["outbox"] if e["type"] == "image.process")

    producer = Producer()
    worker = MediaWorker(
        WorkerSettings(media_root=Path("unused"), file_store="gridfs"),
        producer,
        incoming=GridBlobs(ctx.incoming),
        public=GridBlobs(ctx.public),
    )
    envelope = {k: job[k] for k in EventEnvelope.model_fields if k in job}
    asyncio.run(worker.handle(EventEnvelope.model_validate(envelope)))
    assert ctx.incoming.docs == {}
    ctx.run(make_handler(ctx.app.state.catalog)(producer.results[0]))

    image = ctx.client.get(ctx.url(f"/products/{p['id']}"), headers=ADMIN).json()["images"][0]
    assert image["url"] == f"/media/products/{p['id']}/{image['fileId']}.webp"
    served = ctx.client.get(image["url"])
    assert served.status_code == 200
    with Image.open(io.BytesIO(served.content)) as im:
        assert (im.format, im.size) == ("WEBP", (900, 600))
    assert ctx.client.get(image["url"].replace(".webp", "@320.webp")).status_code == 200
    # Deleting the image removes every size; the address answers 404 from then on.
    assert ctx.client.delete(ctx.url(f"/products/{p['id']}/images/{image['fileId']}"), headers=STAFF).status_code == 204
    assert ctx.public.docs == {}
    assert ctx.client.get(image["url"]).status_code == 404
