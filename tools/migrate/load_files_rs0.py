"""Load the migrated files into the suite's shared replica set, after the data (docs/runbooks/CUTOVER.md, G10).

    python load_files_rs0.py prepare <dir> --data <v2>          on the PC: checks every file, writes the manifest
    python load_files_rs0.py scan    <dir>                      every order file through ClamAV; the load asks for it
    python load_files_rs0.py dry-run <dir>  [logins]            counts only, writes nothing
    python load_files_rs0.py load    <dir>  [logins]            loads; run it again after a break and it goes on
    python load_files_rs0.py verify  <dir>  [logins]            records, links and bytes against each other
    python load_files_rs0.py undo    <dir>  [logins] [--write]  takes out exactly what `load` put in

<dir> holds the output of `files_to_v2.py`: `media/` and `apply.js`. This file does for the shared database what
`files_to_gridfs.py` and `apply.js` do for the stand-alone one; both of those take one login for everything, and there
no login may write all of it. `apply.js` is read as a list, never run. `verify` and `undo` need only
`files-manifest.json`, which holds ids, sizes and hashes, but no file names and no other personal data.

LOGINS. Four that exist already, each for what its service owns: stores-media (pictures, bucket `files_public`),
stores-document (order files, bucket `files_protected`, and their records, `files_meta`), stores-order (the links on
`orders`), stores-catalog (the links on `product`; it may also read and remove pictures, not write them). So only the
first stage of the load needs stores-media: where its string is not at hand, `load --only-pictures` can run on the host
that has it, and everything else runs without it.

ORDER. Bytes, then records, then links, and each stage begins only when the one before is complete for every file.
Inside a file the pieces go first and the file's own document last. A break leaves things nobody can see or open:
pieces without a file, files without a record, records without a link. All files of a request are linked in one write,
so order-svc's invoice upgrade (after_load.py) never sees half of them.

Everything the loader writes has an `_id` made from the load, as in load_rs0.py, whose exit codes these are as well.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import struct
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import bson
from bson import json_util
from bson.codec_options import CodecOptions
from bson.objectid import ObjectId

sys.path.insert(0, str(Path(__file__).resolve().parent))
import load_rs0 as lr
from load_rs0 import BROKEN, DATABASE, DIFFERENT, IN_USE, INPUT, OK, Say, Stop, Unsure, sha

FORMAT = "stores-files-load-1"
MANIFEST = "files-manifest.json"
SCANNED = "files-scan.json"
LOGINS = ("media", "document", "order", "catalog")
SCHEMAS = ("document", "order", "catalog")  # the schema step's records that must be there
BUCKET = {"public": "files_public", "protected": "files_protected"}
PIECE = 255 * 1024  # what the driver uses
MB = 1024 * 1024
# As document-svc names what it stores (document_svc/files.py; test_load_files_rs0.py compares the two).
EXT = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
SUFFIXES = {"pdf": (".pdf",), "jpg": (".jpg", ".jpeg"), "png": (".png",), "webp": (".webp",)}
SIZES = ("", "@800", "@320")
LINK_FIELDS = ("id", "kind", "name", "mime", "size", "sha256", "path", "uploadedBy", "uploadedAt")
RECORD_FIELDS = (*(f for f in LINK_FIELDS if f != "path"), "requestId", "generated")
GENERATED = ("invoice", "probono_invoice")
# The two kinds order-svc's upgrade turns into a request's current invoice (order_svc.service.INVOICE_KINDS).
INVOICE_KINDS = ("invoice", "commercial_invoice")
PLAIN: CodecOptions[dict[str, Any]] = CodecOptions(tz_aware=False)


def some(lines: list[str], most: int = 10) -> list[str]:
    return lines if len(lines) <= most else [*lines[:most], f"and {len(lines) - most} more"]


def pick(doc: dict[str, Any], fields: Iterable[str]) -> dict[str, Any]:
    return {k: doc[k] for k in fields if k in doc}


def digest(doc: Any) -> str:
    return sha(bson.encode({"v": doc}, codec_options=PLAIN))


def stored_name(record: dict[str, Any]) -> str:
    """The name in the protected bucket under which document-svc looks for a record's bytes."""
    ext = EXT.get(record.get("mime", ""), "bin")
    folder = f"orders/{record['requestId']}" if record.get("requestId") else "labels"
    return f"{folder}/{record['id']}.{ext}"


# ------------------------------------------------------------------------------------------------ the manifest
@dataclass
class File:
    """One stored file: a size of a picture, or an order file."""

    area: str
    name: str  # in the bucket
    source: str  # below <dir>/media
    mime: str
    size: int
    sha256: str
    first: int = 0  # number of its first piece within the load's bucket

    @property
    def pieces(self) -> int:
        return (self.size + PIECE - 1) // PIECE


@dataclass
class Link:
    """The files of one request or the pictures of one product, attached in one write."""

    target: str  # requestId or productId
    ids: list[str]
    hashes: list[str]  # of each entry, in the order they are attached
    records: list[str]  # of each files_meta record (empty for pictures)
    had: bool = True  # the converted document has the (empty) list already


@dataclass
class Manifest:
    load_id: str
    data_load: str
    at: str
    schema: dict[str, str]
    keep: bool  # files of other types are stored as they are
    files: list[File]
    orders: list[Link]
    products: list[Link]
    left_out: list[str]

    def prefix(self, collection: str) -> bytes:
        return lr.id_prefix(collection, self.load_id, datetime.fromisoformat(self.at))

    def of(self, area: str) -> list[File]:
        return [f for f in self.files if f.area == area]

    @property
    def order_ids(self) -> list[str]:
        return [i for x in self.orders for i in x.ids]

    @property
    def size(self) -> int:
        return sum(f.size for f in self.files)

    def write(self, path: Path) -> None:
        path.write_text(json.dumps({"format": FORMAT, **asdict(self)}, indent=1) + "\n", encoding="utf-8", newline="\n")

    @classmethod
    def read(cls, src: Path) -> Manifest:
        path = src / MANIFEST
        if not path.is_file():
            raise Stop(INPUT, f"no {MANIFEST} in this folder: run `prepare` first (on the PC)")
        d = json.loads(path.read_text(encoding="utf-8"))
        if d.pop("format", None) != FORMAT:
            raise Stop(INPUT, f"{MANIFEST} is not of the format {FORMAT}")
        d["files"] = [File(**f) for f in d["files"]]
        d["orders"], d["products"] = ([Link(**x) for x in d[k]] for k in ("orders", "products"))
        m = cls(**d)
        if m.load_id != load_id_of(m):
            raise Stop(INPUT, f"{MANIFEST} is damaged: its parts do not give its load id")
        return m


def load_id_of(m: Manifest) -> str:
    parts = [m.data_load, m.at, [asdict(f) for f in m.files], [asdict(x) for x in (*m.orders, *m.products)]]
    return sha(json.dumps(parts).encode())[:16]


# --------------------------------------------------------------------------------------------- prepare (offline)
def read_updates(src: Path) -> list[dict[str, Any]]:
    """The list inside apply.js: a JavaScript text holding extended JSON. Nothing of it is run."""
    path = src / "apply.js"
    if not path.is_file() or not (src / "media").is_dir():
        raise Stop(INPUT, "media/ or apply.js is missing: is this the output of files_to_v2.py?")
    found = re.search(r"EJSON\.parse\((\".*\")\);\n", path.read_text(encoding="utf-8"))
    if not found:
        raise Stop(INPUT, "apply.js does not hold the list files_to_v2.py writes")
    options = json_util.CANONICAL_JSON_OPTIONS.with_options(tz_aware=False, tzinfo=None)
    return list(json_util.loads(json.loads(found.group(1)), json_options=options))


def sniff(data: bytes) -> str | None:
    """The type by content, as document-svc's `sniff`; the name counts for nothing."""
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def readable(path: Path, mime: str) -> bool:
    """Whether it opens to the end. Needs Pillow and pypdf, which only `prepare` uses."""
    import logging

    if mime == "application/pdf":
        from pypdf import PdfReader

        logging.getLogger("pypdf").setLevel(logging.CRITICAL)
        try:
            pages = PdfReader(path).pages
            for page in pages:
                page.get_contents()
            return len(pages) > 0
        except Exception:
            return False
    from PIL import Image

    try:
        with Image.open(path) as im:
            im.load()
        return True
    except Exception:
        return False


def source_of(src: Path, rel: str) -> Path:
    path = (src / "media" / rel).resolve()
    if not path.is_relative_to((src / "media").resolve()):
        raise Stop(INPUT, "apply.js names a file outside media/")
    return path


def entry_of(e: dict[str, Any], request: str, mime: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """(the entry on the request, the files_meta record) for one file of apply.js, with the type its content has."""
    name = str(e["name"])
    ext = EXT.get(mime)
    if ext and not name.lower().endswith(SUFFIXES[ext]):  # a picture called .pdf: the viewer goes by the name
        name = f"{name.rsplit('.', 1)[0] if '.' in name else name}.{ext}"
    link = {**e, "name": name, "mime": mime}
    link["path"] = "protected/" + stored_name({"id": e["id"], "requestId": request, "mime": mime})
    link = pick(link, LINK_FIELDS)
    record = {
        **pick(link, RECORD_FIELDS),
        "uploadedAt": e["uploadedAt"].replace(tzinfo=UTC).isoformat(),
        "requestId": request,
        "generated": e["kind"] in GENERATED,
    }
    return link, record


def built(src: Path, m: Manifest) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """The entries of every request and product and the records, made again from apply.js: names are not in the
    manifest. Compared with its hashes, so what is written is what `prepare` checked."""
    mime = {f.name.split("/")[-1].split(".")[0]: f.mime for f in m.of("protected")}
    links: dict[str, list[dict[str, Any]]] = {}
    records: dict[str, dict[str, Any]] = {}
    for u in read_updates(src):
        target = u["q"]["id"]
        if u["c"] == "product":
            links[target] = u["u"]["$set"]["images"]
        elif u["u"]["$push"]["files"]["id"] in mime:
            e = u["u"]["$push"]["files"]
            link, records[e["id"]] = entry_of(e, target, mime[e["id"]])
            links.setdefault(target, []).append(link)
    same = all([digest(e) for e in links.get(x.target, [])] == x.hashes for x in (*m.orders, *m.products))
    if not same or any(digest(records.get(i)) != h for x in m.orders for i, h in zip(x.ids, x.records, strict=True)):
        raise Stop(INPUT, "apply.js is not the file the manifest was made from; nothing was written")
    return links, [records[i] for i in m.order_ids]


def prepare(
    src: Path, data: Path, *, leave_out: bool = False, keep: bool = False, max_mb: int = 20, say: Say = print
) -> Manifest:
    """Check every file against what files_to_v2.py wrote down, its content and the release's rules. The same files
    give the same manifest, byte for byte."""
    (src / MANIFEST).unlink(missing_ok=True)
    loaded = lr.Manifest.read(data)
    converted = {
        name: {d["id"]: d for d in json_util.loads((data / f"{name}.json").read_text(encoding="utf-8"))}
        for name in ("orders", "product")
    }
    files: list[File] = []
    orders: dict[str, Link] = {}
    products: list[Link] = []
    wrong: list[str] = []  # the folder is not whole: nothing can be decided about it
    refused: list[str] = []  # a person decides
    notes = 0
    first = {"public": 0, "protected": 0}
    seen: set[str] = set()

    def add(area: str, name: str, rel: str, mime: str, body: bytes) -> None:
        f = File(area, name, rel, mime, len(body), sha(body), first[area])
        first[area] += f.pieces
        files.append(f)

    for u in read_updates(src):
        target = u["q"]["id"]
        if target not in converted["orders" if u["c"] == "orders" else "product"]:
            wrong.append(f"{target}: not in the converted data given with --data")
            continue
        if u["c"] == "product":
            images = u["u"]["$set"]["images"]
            for image in images:
                for size in SIZES:
                    rel = f"public/products/{target}/{image['fileId']}{size}.webp"
                    path = source_of(src, rel)
                    body = path.read_bytes() if path.is_file() else b""
                    if sniff(body) != "image/webp" or not readable(path, "image/webp"):
                        wrong.append(f"{target}: picture {image['fileId']}{size} is missing or damaged in media/")
                        continue
                    add("public", rel.removeprefix("public/"), rel, "image/webp", body)
            had = "images" in converted["product"][target]
            products.append(Link(target, [i["fileId"] for i in images], [digest(i) for i in images], [], had))
            continue
        e = u["u"]["$push"]["files"]
        fid = e["id"]
        path = source_of(src, e["path"])
        if fid in seen:
            wrong.append(f"{target}: file {fid} is listed twice")
            continue
        seen.add(fid)
        if not path.is_file() or path.stat().st_size != e["size"] or sha(path.read_bytes()) != e["sha256"]:
            wrong.append(f"{target}: file {fid} in media/ is not the one files_to_v2.py wrote")
            continue
        body = path.read_bytes()
        mime = sniff(body)
        if len(body) > max_mb * MB:
            refused.append(f"{target}: file {fid}: {len(body) / MB:.1f} MB, over the limit of {max_mb} MB")
            continue
        if mime is None and not (keep and body):
            what = "empty" if not body else f"not a PDF, JPEG, PNG or WebP by its content (named {path.suffix or '-'})"
            refused.append(f"{target}: file {fid}: {what}")
            continue
        if mime is not None and not readable(path, mime):
            refused.append(f"{target}: file {fid}: {mime}, but it does not open: damaged, or locked with a password")
            continue
        mime = mime or "application/octet-stream"
        notes += mime != e["mime"]
        link, record = entry_of(e, target, mime)
        add("protected", stored_name(record), e["path"], mime, body)
        had = "files" in converted["orders"][target]
        x = orders.setdefault(target, Link(target, [], [], [], had))
        x.ids.append(fid)
        x.hashes.append(digest(link))
        x.records.append(digest(record))
    if wrong:
        raise Stop(INPUT, "media/ is not whole: run files_to_v2.py again; no manifest was written", wrong)
    if refused and not leave_out:
        raise Stop(
            DIFFERENT,
            f"{len(refused)} file(s) need a decision; no manifest was written",
            [
                *refused,
                "put a good copy in the legacy folder and convert again, or --leave-out: not loaded, not linked",
            ],
        )
    m = Manifest("", loaded.load_id, loaded.converted_at, file_schemas(), keep, files, [*orders.values()], products, [])
    m.load_id, m.left_out = load_id_of(m), refused
    m.write(src / MANIFEST)
    for line in refused:
        say(f"LEFT OUT {line}")
    if notes:
        say(f"{notes} file(s) get the type their content has, not the one their name says")
    return m


def file_schemas() -> dict[str, str]:
    import asyncio

    lr.declared_by_the_code()  # puts this checkout's packages on the path
    from cimh_common import schema_step

    return {s: asyncio.run(schema_step.declare(schema_step.load(s))).fingerprint() for s in SCHEMAS}


# --------------------------------------------------------------------------------------------------- the scan
def clamd(host: str, port: int, body: bytes, timeout: float = 60.0) -> str:
    """clamd's answer to one INSTREAM, as document-svc asks it."""
    with socket.create_connection((host, port), timeout=timeout) as s:
        s.sendall(b"zINSTREAM\0")
        for i in range(0, len(body), 65536):
            piece = body[i : i + 65536]
            s.sendall(struct.pack(">I", len(piece)) + piece)
        s.sendall(struct.pack(">I", 0))
        answer = b""
        while part := s.recv(4096):
            answer += part
    return answer.rstrip(b"\0").decode(errors="replace").strip()


def scan(src: Path, m: Manifest, host: str, port: int, say: Say = print) -> int:
    """Legacy uploads never went through ClamAV. Pictures are left out: files_to_v2.py drew them again."""
    (src / SCANNED).unlink(missing_ok=True)
    bad: list[str] = []
    for f in m.of("protected"):
        body = body_of(src, f)
        try:
            answer = clamd(host, port, body)
        except OSError as exc:
            raise Stop(BROKEN, f"ClamAV does not answer ({type(exc).__name__}); nothing counts as scanned") from None
        if answer.endswith("FOUND"):
            bad.append(f"{f.name}: {answer.split(':', 1)[-1].removesuffix('FOUND').strip()}")
        elif not answer.endswith("OK"):
            raise Stop(BROKEN, f"{f.name}: ClamAV gave no verdict; nothing counts as scanned")
    if bad:
        raise Stop(DIFFERENT, f"{len(bad)} infected file(s): take them out of the legacy folder, convert again", bad)
    done = {"loadId": m.load_id, "files": len(m.of("protected")), "infected": 0}
    (src / SCANNED).write_text(json.dumps(done) + "\n", encoding="utf-8", newline="\n")
    say(f"clamav: {done['files']} file(s) scanned, 0 infected")
    return OK


def body_of(src: Path, f: File) -> bytes:
    path = source_of(src, f.source)
    body = path.read_bytes() if path.is_file() else b""
    if len(body) != f.size or sha(body) != f.sha256:
        raise Stop(INPUT, f"{f.name}: the file in media/ is not the one `prepare` checked")
    return body


# ------------------------------------------------------------------------------------------------ the database
class Database(lr.Database):
    """Five plain calls, each with the login that may do it; errors as in load_rs0.Database."""

    def check_member(self) -> None:
        for login, client in self.clients.items():
            hello = self._do(f"login {login}", lambda c=client: c.admin.command("hello"))
            if hello.get("setName") != self.replica_set:
                raise Stop(DATABASE, f"login {login}: this is not a member of the replica set {self.replica_set}")
            self._do(f"login {login}", lambda login=login: self._coll(login, "stores_schema").find_one({}, {"_id": 1}))

    def _plain(self, login: str, collection: str) -> Any:
        return self._coll(login, collection).with_options(codec_options=PLAIN)

    def find(self, login: str, collection: str, flt: dict[str, Any], fields: Any = None) -> list[dict[str, Any]]:
        coll = self._plain(login, collection)
        return list(self._do(collection, lambda: list(coll.find(flt, fields).sort("_id", 1))))

    def put(self, login: str, collection: str, docs: list[dict[str, Any]]) -> None:
        coll = self._plain(login, collection)
        self._do(collection, lambda: coll.insert_many(docs, ordered=True))

    def change(self, login: str, collection: str, flt: dict[str, Any], update: dict[str, Any]) -> int:
        coll = self._plain(login, collection)
        return int(self._do(collection, lambda: coll.update_one(flt, update)).matched_count)

    def take(self, login: str, collection: str, flt: dict[str, Any]) -> int:
        coll = self._plain(login, collection)
        return int(self._do(collection, lambda: coll.delete_many(flt)).deleted_count)


def own_ids(m: Manifest, collection: str) -> dict[str, Any]:
    prefix = m.prefix(collection)
    return {"$gte": lr.oid(prefix, 0), "$lte": lr.oid(prefix, lr.MAX_POSITION - 1)}


def file_docs(m: Manifest, area: str) -> dict[ObjectId, dict[str, Any]]:
    """The bucket's documents of this load, by id: the fields the driver writes, `metadata` as GridBlobs has it."""
    prefix = m.prefix(f"{BUCKET[area]}.files")
    at = datetime.fromisoformat(m.at).astimezone(UTC).replace(tzinfo=None, microsecond=0)
    return {
        lr.oid(prefix, n): {
            "_id": lr.oid(prefix, n),
            "filename": f.name,
            "metadata": {"sha256": f.sha256, "contentType": f.mime},
            "chunkSize": PIECE,
            "length": f.size,
            "uploadDate": at,
        }
        for n, f in enumerate(m.of(area))
    }


def piece_docs(m: Manifest, f: File, file_id: ObjectId, body: bytes, there: set[int]) -> list[dict[str, Any]]:
    prefix = m.prefix(f"{BUCKET[f.area]}.chunks")
    return [
        {"_id": lr.oid(prefix, f.first + n), "files_id": file_id, "n": n, "data": body[n * PIECE : (n + 1) * PIECE]}
        for n in range(f.pieces)
        if n not in there
    ]


# ------------------------------------------------------------------------------------------------ looking
@dataclass
class State:
    """What is there of the load, and what else is."""

    files: dict[str, set[ObjectId]] = field(default_factory=dict)  # area -> own files that are complete
    records: set[str] = field(default_factory=set)
    linked: set[str] = field(default_factory=set)  # targets whose entries are all there
    changed: list[str] = field(default_factory=list)  # own things that are no longer as loaded
    others: list[str] = field(default_factory=list)
    absent: list[str] = field(default_factory=list)  # requests and products that are not in the database
    invoices: list[str] = field(default_factory=list)  # requests whose invoice record names one of our files


def reader(db: Any) -> str:
    """Pictures are read with stores-catalog; on a host that has only stores-media, with that."""
    return "catalog" if "catalog" in db.clients else "media"


def look_at_files(db: Any, m: Manifest, area: str, st: State) -> None:
    login = reader(db) if area == "public" else "document"
    want = file_docs(m, area)
    found = db.find(login, f"{BUCKET[area]}.files", {})
    st.files[area] = set()
    strangers = 0
    for d in found:
        if d["_id"] not in want:
            strangers += 1
        elif d == want[d["_id"]]:
            st.files[area].add(d["_id"])
        else:
            st.changed.append(f"{BUCKET[area]}: {want[d['_id']]['filename']}")
    if strangers:
        st.others.append(f"{BUCKET[area]}: {strangers} file(s)")


def look_at_links(db: Any, m: Manifest, st: State) -> None:
    prefix = m.prefix("files_meta")
    want = {
        i: (n, h) for n, (i, h) in enumerate((i, h) for x in m.orders for i, h in zip(x.ids, x.records, strict=True))
    }
    strangers = 0
    for d in db.find("document", "files_meta", {}):
        n, h = want.get(d["id"], (-1, ""))
        if n < 0 or d["_id"] != lr.oid(prefix, n):
            strangers += 1
        elif digest(pick(d, RECORD_FIELDS)) == h and set(d) == {"_id", *RECORD_FIELDS}:
            st.records.add(d["id"])
        else:
            st.changed.append(f"files_meta: {d['id']}")
    if strangers:
        st.others.append(f"files_meta: {strangers} record(s)")
    for login, name, key, links in (
        ("order", "orders", "files", m.orders),
        ("catalog", "product", "images", m.products),
    ):
        fields = {"id": 1, key: 1, **({"invoices": 1} if key == "files" else {})}
        docs = {d["id"]: d for d in db.find(login, name, {}, fields)}
        ours = {x.target: x for x in links}
        used = 0
        for target, d in docs.items():
            x = ours.get(target)
            entries = [e for e in d.get(key) or [] if isinstance(e, dict)]
            mine = [e for e in entries if x and (e.get("id") or e.get("fileId")) in x.ids]
            used += len(entries) > len(mine)
            if x and mine:
                # `replaced` is what the invoice upgrade puts on the older of two invoices.
                plain = [{k: v for k, v in e.items() if k != "replaced"} for e in mine]
                if [digest(e) for e in plain] == x.hashes:
                    st.linked.add(target)
                else:
                    st.changed.append(f"{name}: {target}")
            if x and any(rec.get("fileId") in x.ids for rec in (d.get("invoices") or {}).values() if rec):
                st.invoices.append(target)
        if used:
            st.others.append(f"{name}: {used} with {'files' if key == 'files' else 'pictures'} of others")
        st.absent += [f"{name}: {t}" for t in ours if t not in docs]


def look(db: Any, m: Manifest, *, pictures: bool = True, rest: bool = True) -> State:
    st = State()
    if pictures:
        look_at_files(db, m, "public", st)
    if rest:
        look_at_files(db, m, "protected", st)
        look_at_links(db, m, st)
    return st


def table(m: Manifest, st: State) -> list[str]:
    rows = [(f"{BUCKET[a]}", len(m.of(a)), len(ids)) for a, ids in st.files.items()]
    if "protected" in st.files:
        rows += [
            ("files_meta", len(m.order_ids), len(st.records)),
            ("orders", len(m.orders), len(st.linked & {x.target for x in m.orders})),
            ("product", len(m.products), len(st.linked & {x.target for x in m.products})),
        ]
    return [f"{'':<18}{'to load':>9}{'there':>8}", *(f"{n:<18}{w:>9}{t:>8}" for n, w, t in rows)]


def missing_in(m: Manifest, st: State) -> int:
    """How many files, records and links are not there at all."""
    want = sum(len(m.of(area)) for area in st.files)
    if "protected" in st.files:
        want += len(m.order_ids) + len(m.orders) + len(m.products)
    return want - sum(map(len, st.files.values())) - len(st.records) - len(st.linked) - len(st.changed)


# ------------------------------------------------------------------------------------------------ the commands
def check_schema(db: Any, m: Manifest) -> None:
    lines = []
    for service, want in m.schema.items():
        login = service if service in db.clients else next(iter(db.clients))  # each login may read all of them
        have = (db.find(login, "stores_schema", {"_id": service}) or [{}])[0]
        if have.get("fingerprint") != want:
            lines.append(f"{service}: {'another version' if have else 'no record, the schema step has not run'}")
        elif have.get("validation") != "strict":
            lines.append(f"{service}: the validators are {have.get('validation')}, not strict")
    if lines:
        raise Stop(DATABASE, "the schema step must run first, for this release", lines)


def load(
    db: Any,
    src: Path,
    m: Manifest,
    *,
    write: bool,
    only_pictures: bool = False,
    batch_bytes: int = 4 * MB,
    tries: int = 6,
    wait: float = 5.0,
    say: Say = print,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    wrote = [0]  # confirmed writes: while there are new ones, the count of tries starts again
    left, last, first_look = tries, 0, True
    links: dict[str, list[dict[str, Any]]] = {}
    records: list[dict[str, Any]] = []
    while True:
        try:
            db.check_member()
            check_schema(db, m)
            st = look(db, m, rest=not only_pictures)
            if first_look:
                for line in table(m, st):
                    say(line)
            if not missing_in(m, st) and not st.changed:
                if first_look:
                    say(f"files {m.load_id}: complete already, nothing to do ({len(m.files)} files)")
                    return OK
                break
            reasons = [f"not of this load: {x}" for x in st.others] + [f"changed since: {x}" for x in st.changed]
            if st.absent:
                raise Stop(
                    IN_USE, "load the data first (load_rs0.py)", some([f"not in the database: {x}" for x in st.absent])
                )
            if reasons:
                raise Stop(IN_USE, "these collections are in use or not as the load left them; stopped", some(reasons))
            if first_look:
                _before_the_first_write(db, src, m, st, write, only_pictures, say)
                if not write:
                    return OK
                if not only_pictures:
                    links, records = built(src, m)
                first_look = False
            _write_missing(db, src, m, st, links, records, batch_bytes, wrote, say)
        except Unsure as exc:
            if not write:
                raise
            left = tries if wrote[0] > last else left - 1
            last = wrote[0]
            if left <= 0:
                raise Stop(
                    BROKEN,
                    f"broken off: {exc}",
                    ["no request and no product points to a file that is not whole: run the same command again"],
                ) from None
            say(f"{exc}; waiting {wait:g} s, then looking what is there")
            sleep(wait)
    say("reading everything back")
    return verify(db, m, only_pictures=only_pictures, checked=True, say=say)


def _before_the_first_write(
    db: Any, src: Path, m: Manifest, st: State, write: bool, only_pictures: bool, say: Say
) -> None:
    missing = [
        f for area, ids in st.files.items() for f, i in zip(m.of(area), file_docs(m, area), strict=True) if i not in ids
    ]
    if "media" not in db.clients and any(f.area == "public" for f in missing):
        raise Stop(
            INPUT,
            "the pictures are not all there, and only stores-media may write them",
            ["give its connection string too, or run `load --only-pictures` first on the host that has it"],
        )
    if not only_pictures and m.of("protected"):
        path = src / SCANNED
        done = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        if done.get("loadId") != m.load_id or done.get("infected") != 0:
            message = "these order files have not been through ClamAV: run `scan` first"
            if write:
                raise Stop(INPUT, message)
            say("note: " + message)
    for f in missing:  # everything is read and compared before the first write
        body_of(src, f)
    if not write:
        size = sum(f.size for f in missing)
        say(f"dry run: would write {len(missing)} file(s), {size / 1e6:.1f} MB; nothing was written")
    elif missing and len(missing) < len(m.files):
        say(f"going on: {len(m.files) - len(missing)} of {len(m.files)} files are there")


def _write_missing(
    db: Any,
    src: Path,
    m: Manifest,
    st: State,
    links: dict[str, list[dict[str, Any]]],
    records: list[dict[str, Any]],
    batch_bytes: int,
    wrote: list[int],
    say: Say,
) -> None:
    def put(login: str, collection: str, docs: list[dict[str, Any]]) -> None:
        db.put(login, collection, docs)
        wrote[0] += 1

    for area, there in st.files.items():
        login = "media" if area == "public" else "document"
        chunks, n_files = f"{BUCKET[area]}.chunks", 0
        for f, (file_id, doc) in zip(m.of(area), file_docs(m, area).items(), strict=True):
            if file_id in there:
                continue
            have = {c["n"] for c in db.find(login, chunks, {"files_id": file_id}, {"n": 1})}
            pieces = piece_docs(m, f, file_id, body_of(src, f), have)
            step = max(1, batch_bytes // PIECE)
            for i in range(0, len(pieces), step):
                put(login, chunks, pieces[i : i + step])
            put(login, f"{BUCKET[area]}.files", [doc])
            n_files += 1
        say(f"{BUCKET[area]:<18}{n_files:>9} written")
    if "protected" not in st.files:
        return
    prefix = m.prefix("files_meta")
    todo = [{"_id": lr.oid(prefix, n), **r} for n, r in enumerate(records) if r["id"] not in st.records]
    for i in range(0, len(todo), 200):
        put("document", "files_meta", todo[i : i + 200])
    say(f"{'files_meta':<18}{len(todo):>9} written")
    for x in m.orders:
        if x.target in st.linked:
            continue
        flt = {"id": x.target, "files.id": {"$nin": x.ids}}
        if not db.change("order", "orders", flt, {"$push": {"files": {"$each": links[x.target]}}}):
            raise Unsure(f"orders: {x.target} is not as it was a moment ago")
        wrote[0] += 1
    for x in m.products:
        if x.target in st.linked:
            continue
        flt = {"id": x.target, "$or": [{"images": {"$exists": False}}, {"images": []}]}
        if not db.change("catalog", "product", flt, {"$set": {"images": links[x.target]}}):
            raise Unsure(f"product: {x.target} is not as it was a moment ago")
        wrote[0] += 1
    say(f"{'links':<18}{sum(x.target not in st.linked for x in (*m.orders, *m.products)):>9} written")


def verify(
    db: Any,
    m: Manifest,
    *,
    in_use: bool = False,
    only_pictures: bool = False,
    checked: bool = False,
    say: Say = print,
) -> int:
    """Every link has its record, every record its file, every file its bytes, and no file is without a record. Files
    of others are looked at too (a record or a link without its file is wrong whoever made it)."""
    if not checked:
        db.check_member()
    st = look(db, m, rest=not only_pictures)
    problems = [f"{gone} file(s), record(s) or link(s) are missing"] if (gone := missing_in(m, st)) else []
    since = [f"changed since the load: {x}" for x in st.changed] + [f"not of this load: {x}" for x in st.others]
    if not in_use:
        problems += since
    names: dict[str, dict[str, int]] = {}
    for area in st.files:
        login = reader(db) if area == "public" else "document"
        docs = db.find(login, f"{BUCKET[area]}.files", {})
        names[area] = {d["filename"]: d["length"] for d in docs}
        for d in docs:
            if read_back(db, login, f"{BUCKET[area]}.chunks", d["_id"]) != (
                d["length"],
                (d.get("metadata") or {}).get("sha256"),
            ):
                problems.append(f"{BUCKET[area]}: {d['filename']}: the bytes are not the ones that were stored")
        known = {d["_id"] for d in docs}
        owners = {c["files_id"] for c in db.find(login, f"{BUCKET[area]}.chunks", {}, {"files_id": 1})}
        if owners - known:
            problems.append(f"{BUCKET[area]}: pieces of {len(owners - known)} file(s) that are not there")
    if not only_pictures:
        problems += _against_each_other(db, names)
    for line in table(m, st):
        say(line)
    for p in some(problems, 50):
        say(f"WRONG {p}")
    if in_use and since:
        say(f"note: in use: {len(st.changed)} of the load changed, {'; '.join(st.others) or 'nothing of others'}")
    say(f"files {m.load_id}: {len(m.files)} files, {m.size / 1e6:.1f} MB, {len(problems)} problem(s)")
    return DIFFERENT if problems else OK


def read_back(db: Any, login: str, chunks: str, file_id: Any, step: int = 16) -> tuple[int, str]:
    """(length, SHA-256) of a file's pieces as they are read back, 4 MB at a time: the container has 160 MB."""
    h, length, n = hashlib.sha256(), 0, 0
    while True:
        part = db.find(login, chunks, {"files_id": file_id, "n": {"$gte": n, "$lt": n + step}})
        for c in sorted(part, key=lambda c: int(c["n"])):
            if c["n"] != n:
                return length, "a piece is missing"
            h.update(c["data"])
            length, n = length + len(c["data"]), n + 1
        if len(part) < step:
            return length, h.hexdigest()


def _against_each_other(db: Any, names: dict[str, dict[str, int]]) -> Iterator[str]:
    records = {d["id"]: d for d in db.find("document", "files_meta", {})}
    stored = {stored_name(r): r["size"] for r in records.values()}
    for name, size in stored.items():
        if names["protected"].get(name) != size:
            yield f"files_meta: the record of {name} has no file of its length"
    for name in names["protected"]:
        if name not in stored and not name.startswith("quarantine/"):  # infected uploads have none on purpose
            yield f"files_protected: {name} has no record"
    linked = set()
    for d in db.find("order", "orders", {}, {"id": 1, "files": 1, "invoices": 1}):
        for f in d.get("files") or []:
            linked.add(f["id"])
            r = records.get(f["id"])
            if (
                r is None
                or r.get("requestId") != d["id"]
                or (r["sha256"], r["size"]) != (f.get("sha256"), f.get("size"))
            ):
                yield f"orders: {d['id']}: file {f['id']} has no record that fits"
        for rec in (d.get("invoices") or {}).values():
            if rec and rec.get("fileId") and rec["fileId"] not in records:
                yield f"orders: {d['id']}: its invoice record names a file that is not there"
    for r in records.values():
        if r.get("requestId") and r["id"] not in linked:
            yield f"files_meta: {r['id']}: no request lists it"
    shown = set()
    for d in db.find("catalog", "product", {}, {"id": 1, "images": 1}):
        for i in d.get("images") or []:
            for size in SIZES:
                name = f"products/{d['id']}/{i['fileId']}{size}.webp"
                shown.add(name)
                if name not in names["public"]:
                    yield f"product: {d['id']}: picture {i['fileId']}{size} is not there"
    for name in names["public"]:
        if name.startswith("products/") and name not in shown:
            yield f"files_public: {name}: no product shows it"


def undo(db: Any, m: Manifest, *, write: bool, also_changed: bool = False, say: Say = print) -> int:
    """Links first, then records, files and their pieces: at no moment does something point to a file that is gone."""
    db.check_member()
    st = look(db, m)
    for line in table(m, st):
        say(line)
    plan, issued = _requests_back(db, m)
    if issued:
        raise Stop(
            IN_USE,
            "staff have worked on invoices made from these files; nothing was removed",
            some([f"orders: {t}" for t in issued]),
        )
    if st.changed and not also_changed:
        raise Stop(
            IN_USE,
            "files of this load were changed since; nothing was removed",
            [*some(st.changed), "--also-changed removes them too"],
        )
    if not write:
        say(f"dry run: would take {len(plan)} request(s) back; add --write to do it")
        return OK
    for flt, update in plan:
        if not db.change("order", "orders", flt, update):
            raise Stop(IN_USE, "a request changed while this ran; stopped there, run it again")
    for x in m.products:
        for d in db.find("catalog", "product", {"id": x.target}, {"images": 1}):
            keep = [i for i in d.get("images") or [] if i.get("fileId") not in x.ids]
            if keep == (d.get("images") or []):
                continue
            back = {"$set": {"images": keep}} if keep or x.had else {"$unset": {"images": ""}}
            if not db.change("catalog", "product", {"_id": d["_id"], "images": d["images"]}, back):
                raise Stop(IN_USE, "a product changed while this ran; stopped there, run it again")
    gone = db.take("document", "files_meta", {"_id": own_ids(m, "files_meta")})
    say(f"{'files_meta':<22}{gone:>9} removed")
    for area, login in (("protected", "document"), ("public", "catalog")):
        for part in ("files", "chunks"):
            name = f"{BUCKET[area]}.{part}"
            say(f"{name:<22}{db.take(login, name, {'_id': own_ids(m, name)}):>9} removed")
    after = look(db, m)
    left = [*after.linked, *after.records, *(str(i) for ids in after.files.values() for i in ids), *after.invoices]
    if left or after.changed:
        raise Stop(DIFFERENT, "the way back is not complete", [f"{len(left) + len(after.changed)} thing(s) left"])
    say(f"files {m.load_id}: removed; not of this load, left alone: {'; '.join(after.others) or 'nothing'}")
    return OK


def _requests_back(db: Any, m: Manifest) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], list[str]]:
    """For every request with files of this load: the update that takes them off, and the filter that lets it happen
    only while the request is as it was read. The invoice record order-svc's upgrade made from one of our files goes
    too; one that staff saved again (`rev` above 1) stops the way back."""
    plan, issued = [], []
    keys = ("files", "invoices", "invoiceNumbers", "invoicesUpgraded")
    ours = {x.target: x for x in m.orders}
    for d in db.find("order", "orders", {"id": {"$in": list(ours)}}, {"id": 1, **dict.fromkeys(keys, 1)}):
        x = ours[d["id"]]
        entries = d.get("files") or []
        files = [f for f in entries if f.get("id") not in x.ids]
        invoices, numbers = dict(d.get("invoices") or {}), list(d.get("invoiceNumbers") or [])
        for kind, rec in list(invoices.items()):
            named = {r.get("fileId") for r in (rec or {}).get("revisions") or []} | {(rec or {}).get("fileId")}
            if not named & set(x.ids):
                continue
            if rec.get("source") != "LEGACY" or rec.get("rev") != 1 or rec.get("voided"):
                issued.append(d["id"])
                break
            del invoices[kind]
            key = f"{kind}:{' '.join(str(rec.get('number') or '').split()).lower()}"  # order_svc invoice_number_key
            numbers = [n for n in numbers if n != key]
        if files == entries and invoices == (d.get("invoices") or {}):
            continue
        new: dict[str, Any] = {
            "files": files if files or x.had else None,
            "invoices": invoices or None,
            "invoiceNumbers": numbers or None,
        }
        if not any(f.get("kind") in INVOICE_KINDS for f in files):
            new["invoicesUpgraded"] = None
        sets = {k: v for k, v in new.items() if v is not None and v != d.get(k)}
        unsets = {k: "" for k, v in new.items() if v is None and k in d}
        update = {**({"$set": sets} if sets else {}), **({"$unset": unsets} if unsets else {})}
        flt = {"_id": d["_id"], **{k: d.get(k, {"$exists": False}) for k in keys}}
        plan.append((flt, update))
    return plan, issued


# ------------------------------------------------------------------------------------------------- command line
def read_urls(args: argparse.Namespace) -> dict[str, str]:
    files = {s: args.one_login or args.logins / f"mongo_url_{s}" for s in LOGINS}
    if getattr(args, "only_pictures", False):
        files = {"media": files["media"]}
    elif not files["media"].is_file():
        del files["media"]  # only new pictures need it, and `load` says so when it is one short
    missing = sorted({str(f) for f in files.values() if not f.is_file()})
    if missing:
        raise Stop(INPUT, "no connection string for: " + ", ".join(missing))
    return {s: f.read_text(encoding="utf-8").strip() for s, f in files.items()}


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    for name in ("prepare", "scan", "dry-run", "load", "verify", "undo"):
        p = sub.add_parser(name)
        p.add_argument("dir", type=Path)
        if name == "prepare":
            p.add_argument("--data", type=Path, required=True, help="the converted data, with its load-manifest.json")
            p.add_argument("--leave-out", action="store_true", help="go on without the files that cannot be loaded")
            p.add_argument("--keep-other-types", action="store_true", help="store a file of another type as it is")
            p.add_argument("--max-mb", type=int, default=20, help="document-svc's limit for uploads (default 20)")
            continue
        if name == "scan":
            p.add_argument("--clamd", default=os.environ.get("CLAMD_HOST", "clamav"))
            p.add_argument("--port", type=int, default=int(os.environ.get("CLAMD_PORT", "3310")))
            continue
        p.add_argument("--logins", type=Path, default=Path("/run/secrets"), help="folder with the mongo_url_* files")
        p.add_argument("--one-login", type=Path, help="one file with one connection string for everything")
        p.add_argument("--db", default="inventory")
        p.add_argument("--replica-set", default="rs0")
        if name != "undo":
            p.add_argument("--only-pictures", action="store_true", help="files_public alone, with stores-media's login")
        if name == "verify":
            p.add_argument("--in-use", action="store_true", help="people work in it already: files of others are fine")
        if name == "undo":
            p.add_argument("--write", action="store_true", help="remove them; without it only counts")
            p.add_argument("--also-changed", action="store_true", help="remove files changed since, too")
    return ap


def run(args: argparse.Namespace) -> int:
    if args.command == "prepare":
        m = prepare(args.dir, args.data, leave_out=args.leave_out, keep=args.keep_other_types, max_mb=args.max_mb)
        print(
            f"files {m.load_id}: {len(m.of('protected'))} order file(s) on {len(m.orders)} request(s), "
            f"{len(m.of('public'))} picture file(s) of {len(m.products)} product(s), {m.size / 1e6:.1f} MB, "
            f"{len(m.left_out)} left out"
        )
        return OK
    m = Manifest.read(args.dir)
    if args.command == "scan":
        return scan(args.dir, m, args.clamd, args.port)
    db = Database(read_urls(args), args.db, args.replica_set)
    try:
        if args.command in ("dry-run", "load"):
            return load(db, args.dir, m, write=args.command == "load", only_pictures=args.only_pictures)
        if args.command == "verify":
            return verify(db, m, in_use=args.in_use, only_pictures=args.only_pictures)
        return undo(db, m, write=args.write, also_changed=args.also_changed)
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    started = time.monotonic()
    try:
        code = run(args)
    except Unsure as exc:
        code = BROKEN
        print(f"BROKEN OFF: {exc}: run the same command again", file=sys.stderr)
    except Stop as exc:
        code = exc.code
        print(f"STOPPED: {exc.summary}", file=sys.stderr)
        for line in exc.lines:
            print(f"  {line}", file=sys.stderr)
    print(f"{args.command}: exit {code}, {time.monotonic() - started:.1f} s")
    return code


if __name__ == "__main__":
    sys.exit(main())
