"""File bytes behind one interface, with two homes chosen by `FILE_STORE`:

- `local` (default; dev, CI, staging-lite): the file volume, laid out as it always was
  (`<root>/incoming/…`, `<root>/public/…`, `<root>/protected/…`).
- `gridfs`: MongoDB GridFS, one bucket per area (`files_incoming`, `files_public`, `files_protected`), so every
  host sees the same files and the database backup covers them.

A blob's name is its path below the area (`products/<productId>/<fileId>.webp`, `orders/<requestId>/<fileId>.pdf`);
both homes use the same names. `put` replaces: a name holds one file, as `os.replace` gives on the volume (GridFS
alone would keep every upload of a name as a revision).
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path
from typing import Any, BinaryIO, Protocol

from gridfs.errors import NoFile

LOCAL, GRIDFS = "local", "gridfs"
AREAS = ("incoming", "public", "protected")
BUCKETS = {"incoming": "files_incoming", "public": "files_public", "protected": "files_protected"}
STREAM_CHUNK = 256 * 1024
_NAME = re.compile(r"^[A-Za-z0-9_@-][A-Za-z0-9._@-]*(/[A-Za-z0-9_@-][A-Za-z0-9._@-]*)*$")


def file_store_mode(value: str | None = None) -> str:
    """`FILE_STORE` as a checked value; anything but the two known homes stops the process at start-up."""
    mode = (value if value is not None else os.environ.get("FILE_STORE") or LOCAL).strip().lower()
    if mode not in (LOCAL, GRIDFS):
        raise ValueError(f"FILE_STORE must be {LOCAL} or {GRIDFS}, not {mode!r}")
    return mode


def safe_name(name: str) -> str:
    """Plain path segments only: no `..`, no leading dot or slash, no backslash (never a way out of the area)."""
    if not isinstance(name, str) or len(name) > 300 or not _NAME.match(name):
        raise ValueError("bad file name")
    return name


@dataclass(frozen=True)
class BlobInfo:
    name: str
    length: int
    etag: str  # changes when the bytes change; quoted by the HTTP layer
    modified: datetime
    content_type: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class BlobStore(Protocol):
    async def put(
        self, name: str, data: bytes, *, content_type: str | None = None, metadata: dict[str, Any] | None = None
    ) -> None: ...

    async def read(self, name: str) -> bytes | None: ...

    async def info(self, name: str) -> BlobInfo | None: ...

    def stream(self, name: str, start: int = 0, end: int | None = None) -> AsyncIterator[bytes]:
        """Bytes `start`..`end` (inclusive; None = to the end), in pieces. Nothing when the name is unknown."""
        ...

    async def delete(self, name: str) -> bool: ...

    async def names(self, prefix: str) -> list[str]: ...

    async def ready(self) -> bool: ...


# ---------------------------------------------------------------- the volume


class LocalBlobs:
    """One area of the file volume (`<root>/<area>/<name>`)."""

    def __init__(self, base: str | Path) -> None:
        self.base = Path(base)

    def path(self, name: str) -> Path:
        return self.base / safe_name(name)

    async def put(
        self, name: str, data: bytes, *, content_type: str | None = None, metadata: dict[str, Any] | None = None
    ) -> None:
        self._write(self.path(name), data)

    @staticmethod
    def _write(path: Path, data: bytes) -> None:
        """Whole or not at all: written beside the target, then moved over it."""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".part")
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    def _open(self, name: str) -> BinaryIO | None:
        """The file, or None when there is none. A file that exists but cannot be read is an error, not a miss."""
        path = self.path(name)
        if not path.is_file():
            return None
        try:
            return open(path, "rb")
        except FileNotFoundError:  # removed a moment ago
            return None

    async def read(self, name: str) -> bytes | None:
        fh = self._open(name)
        if fh is None:
            return None
        with fh:
            return fh.read()

    async def info(self, name: str) -> BlobInfo | None:
        path = self.path(name)
        try:
            st = path.stat()
        except FileNotFoundError:
            return None
        if not path.is_file():
            return None
        return BlobInfo(
            name=name,
            length=st.st_size,
            etag=f"{st.st_mtime_ns:x}-{st.st_size:x}",
            modified=datetime.fromtimestamp(st.st_mtime, UTC),
        )

    async def stream(self, name: str, start: int = 0, end: int | None = None) -> AsyncIterator[bytes]:
        fh = self._open(name)
        if fh is None:
            return
        try:
            fh.seek(start)
            left = None if end is None else end - start + 1
            while left is None or left > 0:
                piece = fh.read(STREAM_CHUNK if left is None else min(STREAM_CHUNK, left))
                if not piece:
                    break
                if left is not None:
                    left -= len(piece)
                yield piece
        finally:
            fh.close()

    async def delete(self, name: str) -> bool:
        try:
            self.path(name).unlink()
        except FileNotFoundError:
            return False
        return True

    async def names(self, prefix: str) -> list[str]:
        """Names that start with `prefix` (a folder plus the start of a file name)."""
        folder, _, start = prefix.rpartition("/")
        root = self.base / safe_name(folder) if folder else self.base
        if not root.is_dir():
            return []
        lead = f"{folder}/" if folder else ""
        return sorted(
            lead + p.relative_to(root).as_posix()
            for p in root.rglob("*")
            if p.is_file() and p.relative_to(root).as_posix().startswith(start) and not p.name.endswith(".part")
        )

    async def ready(self) -> bool:
        return self.base.is_dir() or self.base.parent.is_dir()


# ---------------------------------------------------------------- GridFS


class GridBlobs:
    """One GridFS bucket (`AsyncGridFSBucket`, or anything with the same few methods)."""

    def __init__(self, bucket: Any) -> None:
        self.bucket = bucket

    async def _revisions(self, name: str) -> list[Any]:
        """Files documents of `name`, newest first."""
        cursor = self.bucket.find({"filename": name}).sort([("uploadDate", -1), ("_id", -1)])
        return [g async for g in cursor]

    async def put(
        self, name: str, data: bytes, *, content_type: str | None = None, metadata: dict[str, Any] | None = None
    ) -> None:
        safe_name(name)
        meta = dict(metadata or {})
        meta["sha256"] = hashlib.sha256(data).hexdigest()
        if content_type:
            meta["contentType"] = content_type
        earlier = [g._id for g in await self._revisions(name)]
        await self.bucket.upload_from_stream(name, io.BytesIO(data), metadata=meta)
        # The new file is complete before the earlier ones go, so a reader never finds the name empty. Only what
        # was there before this upload is removed: two writers of one name can never delete each other's file.
        for old in earlier:
            with contextlib.suppress(NoFile):
                await self.bucket.delete(old)

    async def _latest(self, name: str) -> Any | None:
        found = await self._revisions(safe_name(name))
        return found[0] if found else None

    async def read(self, name: str) -> bytes | None:
        out = await self._latest(name)
        if out is None:
            return None
        data: bytes = await out.read()
        return data

    async def info(self, name: str) -> BlobInfo | None:
        out = await self._latest(name)
        if out is None:
            return None
        meta = dict(out.metadata or {})
        modified = out.upload_date
        # The driver gives its own UTC object (or none): callers get the standard library's.
        modified = modified.replace(tzinfo=UTC) if modified.tzinfo is None else modified.astimezone(UTC)
        return BlobInfo(
            name=name,
            length=int(out.length),
            etag=str(meta.get("sha256") or out._id),
            modified=modified,
            content_type=meta.get("contentType"),
            metadata=meta,
        )

    async def stream(self, name: str, start: int = 0, end: int | None = None) -> AsyncIterator[bytes]:
        out = await self._latest(name)
        if out is None:
            return
        last = int(out.length) - 1 if end is None else min(end, int(out.length) - 1)
        left = last - start + 1
        if left <= 0:
            return
        await out.seek(start)
        while left > 0:
            piece = await out.read(min(STREAM_CHUNK, left))
            if not piece:
                break
            left -= len(piece)
            yield piece

    async def delete(self, name: str) -> bool:
        found = await self._revisions(safe_name(name))
        for g in found:
            with contextlib.suppress(NoFile):
                await self.bucket.delete(g._id)
        return bool(found)

    async def names(self, prefix: str) -> list[str]:
        query = {"filename": {"$regex": "^" + re.escape(prefix)}}
        return sorted({g.filename async for g in self.bucket.find(query)})

    async def ready(self) -> bool:
        # A read on the files collection: answers False (through the health check) when the database is away.
        async for _ in self.bucket.find({"filename": ""}).limit(1):
            break
        return True


def grid_bucket(db: Any, area: str) -> Any:
    from gridfs import AsyncGridFSBucket

    return AsyncGridFSBucket(db, bucket_name=BUCKETS[area])


async def ensure_bucket_indexes(db: Any, area: str) -> None:
    """The two indexes of a GridFS bucket, as the driver would make them on its first upload (it then finds them
    and creates nothing). Called at start-up by the process that writes the bucket."""
    name = BUCKETS[area]
    await db[f"{name}.files"].create_index([("filename", 1), ("uploadDate", 1)])
    await db[f"{name}.chunks"].create_index([("files_id", 1), ("n", 1)], unique=True)


def open_blobs(mode: str, area: str, *, root: str | Path | None = None, db: Any = None) -> BlobStore:
    """The store of one area (`incoming`, `public`, `protected`) in the chosen home."""
    if area not in AREAS:
        raise ValueError(f"unknown file area {area!r}")
    if file_store_mode(mode) == GRIDFS:
        if db is None:
            raise RuntimeError("FILE_STORE=gridfs needs MONGO_URL")
        return GridBlobs(grid_bucket(db, area))
    if root is None:
        raise RuntimeError("FILE_STORE=local needs the data directory")
    return LocalBlobs(Path(root) / area)


def mongo_db(url: str | None, name: str) -> Any:
    """The database handle the file store uses (services that keep no other data in MongoDB)."""
    from pymongo import AsyncMongoClient

    if not url:
        raise RuntimeError("FILE_STORE=gridfs needs MONGO_URL")
    return AsyncMongoClient(url, tz_aware=True)[name]


# ---------------------------------------------------------------- HTTP helpers


def http_date(when: datetime) -> str:
    """`Last-Modified` text (RFC 9110) for any aware datetime."""
    return format_datetime(when.astimezone(UTC), usegmt=True)


def parse_range(header: str | None, length: int) -> tuple[int, int] | bool | None:
    """One `bytes=` range as (first, last). None = no usable Range header (send everything; several ranges are
    answered whole, which RFC 9110 allows). False = the range cannot be met (416)."""
    if not header or not header.strip().lower().startswith("bytes="):
        return None
    spec = header.strip()[6:]
    if "," in spec:
        return None
    first, sep, last = spec.strip().partition("-")
    if not sep:
        return None
    try:
        if first == "":
            n = int(last)
            if n <= 0:
                return False
            return (max(0, length - n), length - 1) if length else False
        a = int(first)
        b = int(last) if last else length - 1
    except ValueError:
        return None
    if a < 0 or a >= length or b < a:
        return False
    return a, min(b, length - 1)
