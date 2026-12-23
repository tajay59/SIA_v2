"""Processed images in the file store (`cimh_common.blobs`).

`FILE_STORE=local` (default): the volume, and the gateway serves `/media/…` straight from it. `FILE_STORE=gridfs`:
the public GridFS bucket, and this service answers `GET /media/…` itself (`router`, added only in that mode) so
the gateway can proxy and cache it. The addresses stored on products and announcements are the same in both.
"""

from __future__ import annotations

import re

from fastapi import APIRouter, Request, Response

from cimh_common.blobs import BlobStore, http_date
from cimh_common.errors import ProblemError

# What media-worker writes, and nothing else: products/<productId>/<fileId>[@800|@320].webp and
# announcements/<fileId>[@800|@320].webp.
_SEGMENT = r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}"
MEDIA_NAME = re.compile(rf"^(products/{_SEGMENT}|announcements)/{_SEGMENT}(@[0-9]{{2,4}})?\.webp$")
# File names are unique and never rewritten with other bytes: browsers and the gateway cache may keep them.
CACHE = "public, max-age=31536000, immutable"

router = APIRouter()


async def drop_renditions(public: BlobStore, folder: str, file_id: str) -> None:
    """Remove `<folder>/<fileId>.webp` and its sizes (`<fileId>@800.webp`, …)."""
    try:
        names = await public.names(f"{folder}/{file_id}")
    except ValueError:  # not a name the store could hold
        return
    for name in names:
        if name.endswith(".webp"):
            await public.delete(name)


def _matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    return header.strip() == "*" or etag in {t.strip().removeprefix("W/") for t in header.split(",")}


@router.api_route("/media/{name:path}", methods=["GET", "HEAD"], include_in_schema=False)
async def media(name: str, request: Request) -> Response:
    """A public image: no sign-in, as when the gateway reads it from the volume."""
    public: BlobStore = request.app.state.public
    info = await public.info(name) if MEDIA_NAME.match(name) and ".." not in name else None
    if info is None:
        raise ProblemError(404, "NOT_FOUND", "No such file")
    etag = f'"{info.etag}"'
    headers = {
        "Cache-Control": CACHE,
        "X-Content-Type-Options": "nosniff",
        "ETag": etag,
        "Last-Modified": http_date(info.modified),
    }
    if _matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    if request.method == "HEAD":
        return Response(media_type="image/webp", headers=headers | {"Content-Length": str(info.length)})
    data = await public.read(name)
    if data is None:  # removed between the two reads
        raise ProblemError(404, "NOT_FOUND", "No such file")
    return Response(content=data, media_type="image/webp", headers=headers)
