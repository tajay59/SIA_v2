"""Bytes on the volume, type sniffing, image re-encoding and the virus scanner.

Layout (BSD §2):
    protected/orders/<orderId>/<fileId>.<ext>   uploads and generated PDFs
    protected/labels/<fileId>.pdf               unit-label batches
    protected/meta/<fileId>.json                metadata sidecar (document-svc owns no collection)
    quarantine/<fileId>.bin (+ .json)           infected uploads; never served, kept for staff to inspect

`FILE_STORE=gridfs` keeps the same files in MongoDB instead (`GridFileStore`): the bytes in the protected GridFS
bucket, the metadata in the `files_meta` collection.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import struct
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Protocol

from PIL import Image

from cimh_common.blobs import GRIDFS, BlobInfo, BlobStore, file_store_mode, open_blobs
from cimh_common.schema_step import check_at_start

from .dbschema import ensure_files

EXT = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
# A picture needs far more memory while it is read and written again than its file has bytes. `mem_limit` in
# deploy/compose.suite.yml has room for MAX_PICTURE_BYTES beside the service itself: change both together.
MAX_PIXELS = 40_000_000  # as in media-worker
MAX_PICTURE_BYTES = 250 * 2**20
_ID = re.compile(r"^FIL[0-9A-Za-z]{10,40}$")
_REQ = re.compile(r"^[0-9A-Za-z_-]{1,64}$")


def sniff(data: bytes) -> str | None:
    """MIME type from the content (magic bytes), never from the name or the client's Content-Type."""
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def pdf_pages(data: bytes) -> int:
    """Pages in a PDF, or 0 when it cannot be read (a file that only starts like a PDF draws nothing)."""
    from pypdf import PdfReader

    try:
        return len(PdfReader(io.BytesIO(data)).pages)
    except Exception:
        return 0


class ImageTooLarge(ValueError):
    pass


def pixel_limit(mime: str, mode: str) -> int:
    """Pixels allowed for this kind of picture, by the memory one pixel takes in `reencode` (measured 2026-12-28)."""
    if mime == "image/webp":
        per_pixel = 21 if mode == "RGB" else 26  # its decoder holds several copies
    elif mime == "image/jpeg" and mode not in ("RGB", "L"):
        per_pixel = 8  # converted: two copies
    else:
        per_pixel = 4
    return min(MAX_PIXELS, MAX_PICTURE_BYTES // per_pixel)


def reencode(data: bytes, mime: str) -> bytes:
    """Decode and re-encode an image: drops EXIF/GPS and anything appended to it. Raises on a bad image."""
    with Image.open(io.BytesIO(data)) as src:
        limit = pixel_limit(mime, src.mode)
        if src.width * src.height > limit:  # known from the header, before anything is decoded
            raise ImageTooLarge(f"{src.width} x {src.height} pixels; the limit is {limit // 10**6} million")
        src.load()
        out = io.BytesIO()
        fmt = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}[mime]
        im: Image.Image = src.convert("RGB") if fmt == "JPEG" and src.mode not in ("RGB", "L") else src
        if fmt == "PNG":
            im.save(out, format=fmt)
        elif fmt == "WEBP":
            im.save(out, format=fmt, quality=90, method=0)  # the default method takes far more memory and time
        else:
            im.save(out, format=fmt, quality=90)
        return out.getvalue()


def safe_name(name: str | None, ext: str) -> str:
    base = Path((name or "").replace("\\", "/")).name
    base = re.sub(r"[^\w .()-]", "_", base).strip(" .")[:120] or "file"
    stem = base.rsplit(".", 1)[0] if "." in base else base
    return f"{stem}.{ext}"


def valid_file_id(fid: str) -> bool:
    return bool(_ID.match(fid))


def _rel_path(meta: dict[str, Any]) -> str:
    ext = EXT.get(meta["mime"], "bin")
    if meta.get("requestId"):
        if not _REQ.match(meta["requestId"]):
            raise ValueError("bad request id")
        return f"protected/orders/{meta['requestId']}/{meta['id']}.{ext}"
    return f"protected/labels/{meta['id']}.{ext}"


class FileStore:
    """`FILE_STORE=local` (default): bytes and metadata sidecars on the file volume."""

    streams = False  # the gateway reads the bytes from the volume (X-Accel-Redirect), or SERVE_DIRECT in dev

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def rel_path(self, meta: dict[str, Any]) -> str:
        return _rel_path(meta)

    def _meta_path(self, fid: str) -> Path:
        return self.root / "protected" / "meta" / f"{fid}.json"

    @staticmethod
    def _atomic(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".part")
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    async def ensure(self) -> None:
        """Nothing to prepare on the volume."""

    async def ready(self) -> bool:
        return (self.root / "protected").is_dir() or self.root.is_dir()

    async def save(self, meta: dict[str, Any], data: bytes) -> None:
        """Bytes first, then the sidecar: a file is visible only once both are complete."""
        self._atomic(self.root / self.rel_path(meta), data)
        await self.write_meta(meta)

    async def write_meta(self, meta: dict[str, Any]) -> None:
        self._atomic(self._meta_path(meta["id"]), json.dumps(meta, default=str).encode())

    async def meta(self, fid: str) -> dict[str, Any] | None:
        if not valid_file_id(fid):
            return None
        try:
            out: dict[str, Any] = json.loads(self._meta_path(fid).read_bytes())
        except (FileNotFoundError, ValueError):
            return None
        return out

    async def remove(self, meta: dict[str, Any]) -> None:
        for p in (self.root / self.rel_path(meta), self._meta_path(meta["id"])):
            p.unlink(missing_ok=True)

    async def quarantine(self, fid: str, data: bytes, info: dict[str, Any]) -> None:
        q = self.root / "quarantine"
        self._atomic(q / f"{fid}.bin", data)
        self._atomic(q / f"{fid}.json", json.dumps(info, default=str).encode())


META_COLLECTION = "files_meta"


class GridFileStore:
    """`FILE_STORE=gridfs`: bytes in the protected GridFS bucket, metadata in the `files_meta` collection (one
    document per file, the fields the sidecar had). Same names as on the volume, without the `protected/` folder:

        orders/<orderId>/<fileId>.<ext>    uploads and generated PDFs
        labels/<fileId>.pdf                unit-label batches
        quarantine/<fileId>.bin            infected uploads, their details as the file's GridFS metadata

    A file is served only through its `files_meta` record; a quarantined upload has none, so it can never be
    downloaded. The service streams the bytes itself after its permission check.
    """

    streams = True

    def __init__(self, db: Any, blobs: BlobStore | None = None) -> None:
        self.db = db
        self.blobs: BlobStore = blobs if blobs is not None else open_blobs(GRIDFS, "protected", db=db)
        self.metas = db[META_COLLECTION]

    def rel_path(self, meta: dict[str, Any]) -> str:
        return _rel_path(meta)

    def _name(self, meta: dict[str, Any]) -> str:
        return self.rel_path(meta).removeprefix("protected/")

    async def ensure(self) -> None:
        """The collections and indexes; with `MONGO_SCHEMA=external` only the check that the schema step built them."""
        if not await check_at_start(self.db, "document"):
            await ensure_files(self.db)

    async def ready(self) -> bool:
        res = await self.db.command("ping")
        return bool(res.get("ok"))

    async def save(self, meta: dict[str, Any], data: bytes) -> None:
        """Bytes first, then the record: a file is visible only once both are complete."""
        await self.blobs.put(self._name(meta), data, content_type=meta.get("mime"))
        await self.write_meta(meta)

    async def write_meta(self, meta: dict[str, Any]) -> None:
        # A copy goes to the driver, so the caller's dict (sent on in events and to order-svc) gains no `_id`.
        doc = json.loads(json.dumps(meta, default=str))  # exactly what the sidecar held
        await self.metas.update_one({"id": meta["id"]}, {"$set": doc}, upsert=True)

    async def meta(self, fid: str) -> dict[str, Any] | None:
        if not valid_file_id(fid):
            return None
        out: dict[str, Any] | None = await self.metas.find_one({"id": fid}, {"_id": 0})
        return out

    async def remove(self, meta: dict[str, Any]) -> None:
        await self.blobs.delete(self._name(meta))
        await self.metas.delete_one({"id": meta["id"]})

    async def quarantine(self, fid: str, data: bytes, info: dict[str, Any]) -> None:
        details = json.loads(json.dumps(info, default=str))
        await self.blobs.put(f"quarantine/{fid}.bin", data, metadata={"quarantine": details})

    async def info(self, meta: dict[str, Any]) -> BlobInfo | None:
        return await self.blobs.info(self._name(meta))

    def stream(self, meta: dict[str, Any], start: int = 0, end: int | None = None) -> AsyncIterator[bytes]:
        return self.blobs.stream(self._name(meta), start, end)


def open_file_store(mode: str, *, root: str | Path, db: Any = None) -> FileStore | GridFileStore:
    if file_store_mode(mode) == GRIDFS:
        if db is None:
            raise RuntimeError("FILE_STORE=gridfs needs MONGO_URL")
        return GridFileStore(db)
    return FileStore(root)


# ---------------------------------------------------------------- virus scanning (TR-SEC-6)


class ScannerDown(Exception):
    pass


class Scanner(Protocol):
    async def scan(self, data: bytes) -> str | None:
        """Signature name if infected, None if clean. Raises ScannerDown if it can't tell."""
        ...

    async def ready(self) -> bool: ...


class NoScanner:
    """SCAN_ENABLED=false (staging-lite only)."""

    async def scan(self, data: bytes) -> str | None:
        return None

    async def ready(self) -> bool:
        return True


class ClamdScanner:
    """clamd INSTREAM over TCP: <len:uint32 BE><chunk>... <0:uint32> -> "stream: OK" | "stream: <sig> FOUND"."""

    def __init__(self, host: str, port: int, timeout: float = 30.0, chunk: int = 64 * 1024) -> None:
        self.host, self.port, self.timeout, self.chunk = host, port, timeout, chunk

    async def _talk(self, payload: list[bytes]) -> bytes:
        try:
            async with asyncio.timeout(self.timeout):
                reader, writer = await asyncio.open_connection(self.host, self.port)
                try:
                    for part in payload:
                        writer.write(part)
                    await writer.drain()
                    return await reader.read()
                finally:
                    writer.close()
        except (OSError, TimeoutError) as exc:
            raise ScannerDown(str(exc)) from exc

    async def scan(self, data: bytes) -> str | None:
        parts = [b"zINSTREAM\0"]
        for i in range(0, len(data), self.chunk):
            piece = data[i : i + self.chunk]
            parts += [struct.pack(">I", len(piece)), piece]
        parts.append(struct.pack(">I", 0))
        reply = (await self._talk(parts)).rstrip(b"\0").decode(errors="replace").strip()
        if reply.endswith("OK"):
            return None
        if reply.endswith("FOUND"):
            return reply.split(":", 1)[-1].removesuffix("FOUND").strip() or "unknown"
        raise ScannerDown(f"clamd: {reply[:200]}")  # e.g. size limit exceeded: never store unscanned

    async def ready(self) -> bool:
        try:
            return (await self._talk([b"zPING\0"])).rstrip(b"\0").strip() == b"PONG"
        except ScannerDown:
            return False
