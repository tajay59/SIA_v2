"""M08 for `FILE_STORE=gridfs`: a media tree -> the GridFS buckets and the `files_meta` collection.

Usage:  MONGO_URL=... python tools/migrate/files_to_gridfs.py <media-dir> [--db inventory] [--dry-run]
        (or MONGO_URL_FILE=<path to a secret file>)

<media-dir> is the `media/` folder written by files_to_v2.py, or a whole file volume (the same layout), which
moves an installation from the volume to GridFS:

    public/**                     -> bucket files_public      (`products/<productId>/<fileId>.webp`, …)
    protected/orders|labels/**    -> bucket files_protected   (`orders/<orderId>/<fileId>.<ext>`, …)
    protected/meta/<fileId>.json  -> collection files_meta    (one document per file, upserted by id)
    quarantine/<fileId>.bin+.json -> bucket files_protected   (`quarantine/<fileId>.bin`, details as metadata)
    incoming/**                   -> not loaded (originals waiting for media-worker: upload them again)

Run it again as often as needed: a file already stored with the same bytes is skipped, changed bytes replace the
stored file, and a metadata record keeps flags set since (deleted, replaced, voided). Scan the files for malware
BEFORE loading (load_files_prod.sh does). Prints counts only, never names or ids.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages/py-common/src"))
from cimh_common.blobs import GRIDFS, BlobStore, mongo_db, open_blobs
from cimh_common.settings import read_secret

META = "files_meta"


def _read(path: Path) -> bytes:
    return path.read_bytes()


async def _put(store: BlobStore, name: str, path: Path, stats: dict[str, int], dry: bool, **kw: Any) -> None:
    data = _read(path)
    try:
        info = await store.info(name)
    except ValueError:
        stats["bad_name"] += 1
        return
    if info is not None and info.etag == hashlib.sha256(data).hexdigest():
        stats["same"] += 1
        return
    if not dry:
        await store.put(name, data, **kw)
    stats["loaded" if info is None else "replaced"] += 1


def _files(folder: Path) -> list[Path]:
    return sorted(p for p in folder.rglob("*") if p.is_file()) if folder.is_dir() else []


async def load(
    media: Path, *, public: BlobStore, protected: BlobStore, metas: Any, dry: bool = False
) -> dict[str, dict[str, int]]:
    """Load the tree; returns counts per kind. `metas` is the (async) `files_meta` collection."""

    def counts() -> dict[str, int]:
        return dict.fromkeys(("loaded", "replaced", "same", "bad_name"), 0)

    out = {"public": counts(), "protected": counts(), "quarantine": counts()}
    out["meta"] = dict.fromkeys(("written", "unreadable"), 0)
    out["incoming"] = {"not_loaded": len(_files(media / "incoming"))}

    for path in _files(media / "public"):
        name = path.relative_to(media / "public").as_posix()
        kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        await _put(public, name, path, out["public"], dry, content_type=kind)

    for path in _files(media / "protected"):
        name = path.relative_to(media / "protected").as_posix()
        if name.startswith("meta/") or name.endswith(".part"):
            continue
        kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        await _put(protected, name, path, out["protected"], dry, content_type=kind)

    for path in _files(media / "protected" / "meta"):
        try:
            meta = json.loads(path.read_bytes())
            fid = meta["id"]
        except (ValueError, KeyError, TypeError):
            out["meta"]["unreadable"] += 1
            continue
        if not dry:
            await metas.update_one({"id": fid}, {"$set": meta}, upsert=True)
        out["meta"]["written"] += 1

    for path in _files(media / "quarantine"):
        if path.suffix != ".bin":
            continue
        details: dict[str, Any] = {}
        side = path.with_suffix(".json")
        if side.is_file():
            try:
                details = json.loads(side.read_bytes())
            except ValueError:
                details = {}
        await _put(protected, f"quarantine/{path.name}", path, out["quarantine"], dry, metadata={"quarantine": details})
    return out


def main(argv: list[str]) -> int:
    argv = list(argv)
    db_name = "inventory"
    if "--db" in argv:
        at = argv.index("--db")
        if at + 1 >= len(argv):
            print(__doc__, file=sys.stderr)
            return 2
        db_name = argv[at + 1]
        del argv[at : at + 2]
    args = [a for a in argv if not a.startswith("--")]
    if len(args) != 1 or not Path(args[0]).is_dir():
        print(__doc__, file=sys.stderr)
        return 2
    db = mongo_db(read_secret("MONGO_URL"), db_name)
    dry = "--dry-run" in argv
    result = asyncio.run(
        load(
            Path(args[0]),
            public=open_blobs(GRIDFS, "public", db=db),
            protected=open_blobs(GRIDFS, "protected", db=db),
            metas=db[META],
            dry=dry,
        )
    )
    print(("dry run: " if dry else "") + json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
