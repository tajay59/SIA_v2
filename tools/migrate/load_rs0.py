"""Load the converted data into `inventory` on the suite's shared replica set (docs/runbooks/CUTOVER.md, G8).

    python load_rs0.py prepare <dir>                             on the PC: checks the files, writes the manifest
    python load_rs0.py dry-run <dir>  [logins]                   counts only, writes nothing
    python load_rs0.py load    <dir>  [logins]                   loads; run it again after a break and it goes on
    python load_rs0.py verify  <dir>  [logins]                   counts and checksums, files against database
    python load_rs0.py undo    <dir>  [logins] [--write]         takes out exactly what `load` put in

<dir> holds the output of `legacy_to_v2.py --mode suite --map ...`. `verify` and `undo` need only its
`load-manifest.json`, which holds ids and hashes and no personal data: the converted files can be deleted after the
load and the way back still works. Everything but `prepare` is this one file, Python 3.11 and pymongo, so it runs in any
of the service images (`load_rs0.sh`).

LOGINS. No login of the shared database may write all eight collections, and none is needed: the loader uses the four
service logins that own them (stores-identity, stores-catalog, stores-inventory, stores-order), from the files the
services mount: `--logins /run/secrets` (the default) with `mongo_url_identity`, `mongo_url_catalog`,
`mongo_url_inventory` and `mongo_url_order`. `--one-login <file>` takes one connection string for everything instead
(a rehearsal database, or a login of the loader's own if there ever is one). It never builds anything: collections,
validators and indexes are the schema step's, and it refuses to start when that step has not run for this version.

HOW IT KNOWS ITS OWN DOCUMENTS. The converted documents have no `_id`. The loader gives each one: 4 bytes time of the
conversion, 5 bytes hash of the file, 3 bytes position in the file. So the same files give the same ids on every run,
"what this load wrote" is one range of `_id` per collection, and documents of the same second keep their order.

WHAT IT REFUSES. It writes only into a database nobody has used: any document that is not its own in the eight
collections, or any session, announcement, file, idempotency key or audit entry, stops it before the first write. After
a break it goes on only if what is there is the front part of the load, unchanged. It never changes or replaces a
document. A load that is complete is never topped up, whatever people deleted since.

Every write is confirmed by a majority of the members and in their journals. Output: counts, positions and hashes only.

Exit codes: 0 done / nothing to do; 1 a check found a difference; 2 wrong files or arguments; 3 wrong database, schema
step missing or a login refused; 4 refused, the database is in use; 5 broken off, run the same command again.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import bson
from bson import json_util
from bson.codec_options import CodecOptions, DatetimeConversion
from bson.objectid import ObjectId
from bson.raw_bson import RawBSONDocument

FORMAT = "stores-load/1"
MANIFEST = "load-manifest.json"
# The order of loading. `history` is last on purpose: no code deletes from it, so its last document says "complete".
ORDER = ("organisations", "accounts", "misc", "product", "stock", "storage", "orders", "history")
LOGIN_OF = {
    "organisations": "identity",
    "accounts": "identity",
    "misc": "catalog",
    "product": "catalog",
    "stock": "inventory",
    "storage": "inventory",
    "orders": "order",
    "history": "inventory",
}
LOGINS = ("identity", "catalog", "inventory", "order")
# Collections the same logins can read and that stay empty until somebody uses the application. Leader locks
# (`locks_*`) are left out: a running job writes them without anybody using anything.
SIGNS_OF_USE = {
    "identity": ("temp", "auditlog", "sessions", "signin_states", "mobile_codes"),
    "catalog": ("announcements", "files_incoming.files", "files_public.files"),
    "inventory": ("idempotency_inventory",),
    "order": ("idempotency_order",),
}
# Fields the release itself adds to loaded documents, without a person doing anything: the schema step's data upgrades
# and order-svc's names task (order_svc/upgrade.py), and the files (`apply.js` of files_to_v2.py). A document that
# differs in these alone is still "as loaded". People's changes also raise `version` or `updatedAt`.
RELEASE_FIELDS = {
    "orders": ("nameKeys", "namesChecked", "invoices", "invoiceNumbers", "invoicesUpgraded", "files"),
    "product": ("images",),
    "accounts": ("suite",),  # when identity-svc last asked the sign-in service about the person
}
PASSWORD_FIELDS = ("passwordHash", "legacyPasswordHash", "failedLogins")
JSON = json_util.JSONOptions(
    json_mode=json_util.JSONMode.CANONICAL, tz_aware=False, datetime_conversion=DatetimeConversion.DATETIME_AUTO
)
CODEC: CodecOptions[dict[str, Any]] = CodecOptions(datetime_conversion=DatetimeConversion.DATETIME_AUTO)
MAX_POSITION = 1 << 24

OK, DIFFERENT, INPUT, DATABASE, IN_USE, BROKEN = 0, 1, 2, 3, 4, 5


class Stop(Exception):
    """The run ends here, with an exit code and lines that hold no personal data."""

    def __init__(self, code: int, summary: str, lines: Iterable[str] = ()) -> None:
        super().__init__(summary)
        self.code, self.summary, self.lines = code, summary, list(lines)


class Unsure(Exception):
    """A write whose outcome is not known (connection lost, election, no majority in time): look, then go on."""


# ------------------------------------------------------------------------------------------- documents and ids
def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def id_prefix(collection: str, file_sha: str, converted_at: datetime) -> bytes:
    stamp = int(converted_at.timestamp()).to_bytes(4, "big")
    return stamp + hashlib.sha256(f"{FORMAT}\0{collection}\0{file_sha}".encode()).digest()[:5]


def oid(prefix: bytes, position: int) -> ObjectId:
    return ObjectId(prefix + position.to_bytes(3, "big"))


def core_hash(collection: str, raw: bytes) -> str:
    """The hash of a document without the fields the release adds by itself."""
    skip = RELEASE_FIELDS.get(collection, ())
    doc = bson.decode(raw, codec_options=CODEC)
    return sha(bson.encode({k: v for k, v in doc.items() if k not in skip}, codec_options=CODEC))


def checksum(hashes: Iterable[str]) -> str:
    """One value for a collection: the hash of its documents' hashes, in the order of the file."""
    return sha("\n".join(hashes).encode())


@dataclass
class Part:
    """One collection of the load, as the manifest describes it."""

    name: str
    file_sha: str
    count: int
    size: int
    prefix: bytes
    hashes: list[str]
    cores: list[str]  # empty for a collection without RELEASE_FIELDS

    def core(self, position: int) -> str:
        return self.cores[position] if self.cores else self.hashes[position]

    def to_json(self) -> dict[str, Any]:
        return {
            "sha256": self.file_sha,
            "count": self.count,
            "bytes": self.size,
            "idPrefix": self.prefix.hex(),
            "checksum": checksum(self.hashes),
            "hashes": self.hashes,
            **({"cores": self.cores} if self.cores else {}),
        }

    @classmethod
    def from_json(cls, name: str, d: dict[str, Any]) -> Part:
        part = cls(
            name, d["sha256"], d["count"], d["bytes"], bytes.fromhex(d["idPrefix"]), d["hashes"], d.get("cores", [])
        )
        if len(part.hashes) != part.count or (part.cores and len(part.cores) != part.count):
            raise Stop(INPUT, f"{MANIFEST}: {name} lists {len(part.hashes)} documents, not {part.count}")
        if checksum(part.hashes) != d["checksum"] or len(part.prefix) != 9:
            raise Stop(INPUT, f"{MANIFEST}: the entry for {name} is damaged")
        return part


def read_part(src: Path, name: str, converted_at: datetime) -> tuple[Part, list[bytes], list[dict[str, Any]]]:
    """A converted file -> its manifest entry, the documents as they will be stored, and as they were read."""
    path = src / f"{name}.json"
    if not path.is_file():
        raise Stop(INPUT, f"{path.name} is missing: is this the output of legacy_to_v2.py --mode suite --map?")
    data = path.read_bytes()
    docs = json_util.loads(data.decode("utf-8"), json_options=JSON)
    if not isinstance(docs, list) or not all(isinstance(d, dict) for d in docs):
        raise Stop(INPUT, f"{path.name} is not a list of documents")
    if len(docs) >= MAX_POSITION:
        raise Stop(INPUT, f"{path.name}: {len(docs)} documents are more than one load can number")
    if any("_id" in d for d in docs):
        raise Stop(INPUT, f"{path.name}: a document already has an _id; the converter writes none")
    prefix = id_prefix(name, sha(data), converted_at)
    raws = [bson.encode({"_id": oid(prefix, i), **d}, codec_options=CODEC) for i, d in enumerate(docs)]
    cores = [core_hash(name, r) for r in raws] if name in RELEASE_FIELDS else []
    part = Part(name, sha(data), len(docs), sum(map(len, raws)), prefix, [sha(r) for r in raws], cores)
    return part, raws, docs


@dataclass
class Manifest:
    load_id: str
    converted_at: str
    schema: dict[str, str]  # service -> fingerprint of the schema step these files were checked against
    validators: dict[str, Any]
    parts: dict[str, Part]

    @property
    def total(self) -> int:
        return sum(p.count for p in self.parts.values())

    def write(self, path: Path) -> None:
        body = {
            "format": FORMAT,
            "loadId": self.load_id,
            "convertedAt": self.converted_at,
            "schema": self.schema,
            "validators": self.validators,
            "collections": {n: self.parts[n].to_json() for n in ORDER},
        }
        path.write_text(json.dumps(body, indent=1) + "\n", encoding="utf-8", newline="\n")

    @classmethod
    def read(cls, src: Path) -> Manifest:
        path = src / MANIFEST
        if not path.is_file():
            raise Stop(
                INPUT, f"no {MANIFEST} in this folder: run `prepare` first (on the PC, in the release's checkout)"
            )
        d = json.loads(path.read_text(encoding="utf-8"))
        if d.get("format") != FORMAT or set(d["collections"]) != set(ORDER):
            raise Stop(INPUT, f"{MANIFEST} is not of the format {FORMAT}")
        parts = {n: Part.from_json(n, d["collections"][n]) for n in ORDER}
        return cls(d["loadId"], d["convertedAt"], d["schema"], d["validators"], parts)


# --------------------------------------------------------------------------------------------- prepare (offline)
BSON_KINDS: dict[str, Callable[[Any], bool]] = {
    "string": lambda v: isinstance(v, str),
    "bool": lambda v: isinstance(v, bool),
    "date": lambda v: isinstance(v, datetime) or type(v).__name__ == "DatetimeMS",
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "int": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "long": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "decimal": lambda v: type(v).__name__ == "Decimal128",
    "double": lambda v: isinstance(v, float),
    "null": lambda v: v is None,
}
KNOWN_KEYWORDS = {"bsonType", "enum", "minLength", "minimum", "required", "properties", "items", "anyOf"}


def schema_problems(schema: dict[str, Any], value: Any, path: str = "") -> list[str]:
    """The `$jsonSchema` keywords the services' validators use, checked without a database. Field names only."""
    unknown = set(schema) - KNOWN_KEYWORDS
    if unknown:
        raise Stop(INPUT, f"a validator uses {sorted(unknown)}, which `prepare` cannot check: extend schema_problems")
    out: list[str] = []
    where = path or "document"
    kinds = schema.get("bsonType")
    if kinds and not any(BSON_KINDS[k](value) for k in ([kinds] if isinstance(kinds, str) else kinds)):
        return [f"{where}: not {kinds}"]
    if "anyOf" in schema and all(schema_problems(s, value, path) for s in schema["anyOf"]):
        out.append(f"{where}: no alternative fits")
    if "enum" in schema and value not in schema["enum"]:
        out.append(f"{where}: a value that is not allowed")
    if isinstance(value, str) and len(value) < schema.get("minLength", 0):
        out.append(f"{where}: too short")
    if "minimum" in schema and isinstance(value, (int, float)) and value < schema["minimum"]:
        out.append(f"{where}: below {schema['minimum']}")
    if isinstance(value, dict):
        out += [f"{path}.{k}".lstrip(".") + ": missing" for k in schema.get("required", []) if k not in value]
        for k, sub in (schema.get("properties") or {}).items():
            if k in value:
                out += schema_problems(sub, value[k], f"{path}.{k}".lstrip("."))
    if isinstance(value, list) and "items" in schema:
        for v in value:
            out += schema_problems(schema["items"], v, f"{path}[]")
    return out


@dataclass
class Declared:
    """What the release's own code says about the eight collections (cimh_common.schema_step)."""

    fingerprints: dict[str, str] = field(default_factory=dict)
    validators: dict[str, Any] = field(default_factory=dict)
    unique: dict[str, list[str]] = field(default_factory=dict)  # collection -> fields with a unique index


def declared_by_the_code() -> Declared:
    """From the checkout this file is in, never from another copy that may be installed."""
    import asyncio

    root = Path(__file__).resolve().parents[2]
    folders = [root / "packages/py-common/src", *sorted((root / "services").glob("*/src"))]
    sys.path[:0] = [str(p) for p in folders if p.is_dir()]
    from cimh_common import schema_step

    out = Declared()
    for service in LOGINS:
        d = asyncio.run(schema_step.declare(schema_step.load(service)))
        out.fingerprints[service] = d.fingerprint()
        for name in ORDER:
            if name in d.validators:
                out.validators[name] = d.validators[name]["validator"]["$jsonSchema"]
            for spec in d.indexes.get(name, []):
                if spec.options.get("unique") and len(spec.keys) == 1:
                    out.unique.setdefault(name, []).append(str(spec.keys[0][0]))
    return out


def prepare(src: Path, declared: Declared | None = None) -> Manifest:
    """Read and check every file, write the manifest. The same files give the same manifest, byte for byte."""
    declared = declared or declared_by_the_code()
    report_file = src / "report.json"
    if not report_file.is_file():
        raise Stop(INPUT, "report.json is missing: is this the output of legacy_to_v2.py?")
    report = json.loads(report_file.read_text(encoding="utf-8"))
    if report.get("mode") != "suite" or not (report.get("suite") or {}).get("map"):
        raise Stop(
            INPUT,
            "these files were not converted with --mode suite and --map: the shared database takes only the sign-in "
            "service's ids and no passwords (the stand-alone stack has load_prod.sh)",
        )
    converted_at = datetime.fromisoformat(report["generatedAt"])
    problems: list[str] = []
    parts: dict[str, Part] = {}
    for name in ORDER:
        part, _raws, docs = read_part(src, name, converted_at)
        parts[name] = part
        if name not in declared.validators:
            problems.append(f"{name}: the release's code declares no validator for it")
            continue
        found: dict[str, list[int]] = {}
        for i, d in enumerate(docs):
            for p in schema_problems(declared.validators[name], d):
                found.setdefault(p, []).append(i)
            if d.get("outbox"):
                found.setdefault("outbox: not empty, loading it would send events", []).append(i)
            if name == "accounts" and any(f in d for f in PASSWORD_FIELDS):
                found.setdefault("a password field", []).append(i)
        for key in declared.unique.get(name, []):
            seen: set[str] = set()
            for i, d in enumerate(docs):
                value = d.get(key)
                if key not in d:
                    continue  # a missing value counts only in an index that is not sparse; the validators ask for those
                if str(value) in seen:
                    found.setdefault(f"{key}: used twice, the database allows it once", []).append(i)
                seen.add(str(value))
        problems += [
            f"{name}: {p}: {len(at)} document(s), first at position {at[0]} of the file" for p, at in found.items()
        ]
    if problems:
        raise Stop(INPUT, "the files would not load, no manifest was written", problems)
    load_id = sha(json.dumps([[n, parts[n].file_sha, parts[n].prefix.hex()] for n in ORDER]).encode())[:16]
    manifest = Manifest(load_id, converted_at.isoformat(), declared.fingerprints, declared.validators, parts)
    manifest.write(src / MANIFEST)
    return manifest


def batches_of(sizes: list[int], batch: int, max_bytes: int = 8_000_000) -> Iterator[tuple[int, int]]:
    """(start, end) positions of the writes: at most `batch` documents and `max_bytes` each."""
    start = 0
    while start < len(sizes):
        end, total = start, 0
        while end < len(sizes) and end - start < batch and (end == start or total + sizes[end] <= max_bytes):
            total += sizes[end]
            end += 1
        yield start, end
        start = end


def estimate(manifest: Manifest, batch: int, mbit: float, confirm_s: float) -> dict[str, float]:
    """Plain arithmetic, not a measurement: the documents go over the line about four times (looked at once before
    the load, written, sent on to a second member, read back)."""
    size = sum(p.size for p in manifest.parts.values())
    writes = sum(math.ceil(p.count / batch) for p in manifest.parts.values())
    return {
        "megabytes": round(size / 1e6, 2),
        "writes": writes,
        "seconds": round(4 * size * 8 / (mbit * 1e6) + writes * confirm_s, 1),
    }


# ------------------------------------------------------------------------------------------------ the database
class Database:
    """The few things the loader asks of MongoDB, each with the login that may do it. Errors come out as `Stop` or
    `Unsure`, never with the driver's text: that can quote a document."""

    def __init__(self, urls: dict[str, str], name: str, replica_set: str, *, wtimeout_ms: int = 60_000) -> None:
        from pymongo import MongoClient, ReadPreference, WriteConcern
        from pymongo.read_concern import ReadConcern

        self.name, self.replica_set = name, replica_set
        made: dict[str, Any] = {}
        self.clients: dict[str, Any] = {}
        for login, url in urls.items():
            if url not in made:
                made[url] = MongoClient(url, appname="stores-load", connect=False)
            self.clients[login] = made[url]
        self._raw = CodecOptions(document_class=RawBSONDocument)
        self._options = {
            "read_concern": ReadConcern("majority"),
            "write_concern": WriteConcern("majority", j=True, wtimeout=wtimeout_ms),
            "read_preference": ReadPreference.PRIMARY,
        }

    def close(self) -> None:
        for c in {id(c): c for c in self.clients.values()}.values():
            c.close()

    def _coll(self, login: str, name: str) -> Any:
        return self.clients[login][self.name].get_collection(name, codec_options=self._raw, **self._options)

    def _do(self, what: str, fn: Callable[[], Any]) -> Any:
        from pymongo import errors

        try:
            return fn()
        except errors.BulkWriteError as exc:
            write_errors = exc.details.get("writeErrors") or []
            if not write_errors:
                raise Unsure(f"{what}: not confirmed by a majority in time") from None
            err = write_errors[0]
            keys = list(err.get("keyPattern") or {})
            if err.get("code") == 11000 and keys == ["_id"]:
                raise Unsure(f"{what}: some of these documents are there already") from None
            if err.get("code") == 11000:
                raise Stop(IN_USE, f"{what}: another document already has the same {', '.join(keys)}") from None
            if err.get("code") in (91, 189, 10107, 11600, 11602, 13435, 13436):  # shutting down, no longer primary
                raise Unsure(f"{what}: the member stopped being the primary") from None
            reason = "the validator refuses it" if err.get("code") == 121 else f"code {err.get('code')}"
            raise Stop(DATABASE, f"{what}: document {err.get('index')} of this write was refused: {reason}") from None
        except (errors.WTimeoutError, errors.WriteConcernError):
            raise Unsure(f"{what}: not confirmed by a majority in time") from None
        except errors.OperationFailure as exc:
            if exc.code in (13, 18):
                raise Stop(DATABASE, f"{what}: the login was refused (code {exc.code})") from None
            if exc.has_error_label("RetryableWriteError"):
                raise Unsure(f"{what}: code {exc.code}") from None
            raise Stop(DATABASE, f"{what}: the database answers code {exc.code}") from None
        except errors.ConnectionFailure as exc:  # includes AutoReconnect, NotPrimaryError, ServerSelectionTimeoutError
            raise Unsure(f"{what}: {type(exc).__name__}") from None
        except errors.PyMongoError as exc:
            raise Stop(DATABASE, f"{what}: {type(exc).__name__}") from None

    def check_member(self) -> None:
        """Each login gets in, and it is the replica set that was meant."""
        for login in LOGINS:
            hello = self._do(f"login {login}", lambda c=self.clients[login]: c.admin.command("hello"))
            if hello.get("setName") != self.replica_set:
                found = f"the replica set {hello['setName']}" if hello.get("setName") else "a single server"
                raise Stop(DATABASE, f"login {login}: this is {found}, expected the replica set {self.replica_set}")
            # `hello` answers without a login being checked; the first read does not.
            self._do(f"login {login}", lambda login=login: self._coll(login, "stores_schema").find_one({}, {"_id": 1}))

    def schema_records(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for service in LOGINS:
            raw = self._do("stores_schema", lambda s=service: self._coll(s, "stores_schema").find_one({"_id": s}))
            if raw is not None:
                out[service] = bson.decode(raw.raw)
        return out

    def count(self, login: str, collection: str) -> int:
        return int(self._do(collection, lambda: self._coll(login, collection).count_documents({})))

    def own(self, collection: str, prefix: bytes, start: int = 0) -> Iterator[tuple[int, bytes]]:
        """(position, document) of everything there with an id of this load, in order."""
        flt = {"_id": {"$gte": oid(prefix, start), "$lte": oid(prefix, MAX_POSITION - 1)}}
        coll = self._coll(LOGIN_OF[collection], collection)
        cursor = self._do(collection, lambda: coll.find(flt).sort("_id", 1).batch_size(1000))
        end = object()
        while True:
            doc = self._do(collection, lambda: next(cursor, end))
            if doc is end:
                return
            yield int.from_bytes(doc["_id"].binary[9:], "big"), bytes(doc.raw)

    def insert(self, collection: str, raws: list[bytes]) -> None:
        coll = self._coll(LOGIN_OF[collection], collection)
        docs = [RawBSONDocument(r) for r in raws]
        self._do(collection, lambda: coll.insert_many(docs, ordered=True))

    def delete(self, collection: str, ids: list[ObjectId]) -> int:
        coll = self._coll(LOGIN_OF[collection], collection)
        return int(self._do(collection, lambda: coll.delete_many({"_id": {"$in": ids}})).deleted_count)


# ------------------------------------------------------------------------------------------------ looking
@dataclass
class State:
    """One collection: what is there, against the manifest."""

    name: str
    want: int
    same: int = 0
    release: int = 0  # differs only in RELEASE_FIELDS
    changed: list[int] = field(default_factory=list)
    missing: list[int] = field(default_factory=list)
    others: int = 0
    checksum: str = ""
    expected: str = ""

    @property
    def present(self) -> int:
        return self.same + self.release + len(self.changed)


def look_at(db: Any, part: Part) -> State:
    st = State(part.name, part.count, expected=checksum(part.hashes))
    seen: list[str] = []
    at = 0
    strays = 0
    for position, raw in db.own(part.name, part.prefix):
        if position >= part.count:
            strays += 1  # an id of this range that the file does not have: not ours
            continue
        st.missing += range(at, position)
        at = position + 1
        h = sha(raw)
        seen.append(h)
        if h == part.hashes[position]:
            st.same += 1
        elif part.cores and core_hash(part.name, raw) == part.cores[position]:
            st.release += 1
        else:
            st.changed.append(position)
    st.missing += range(at, part.count)
    # Counted after the documents were read, so one that arrives in between shows as somebody else's.
    st.others = db.count(LOGIN_OF[part.name], part.name) - st.present
    st.checksum = checksum(seen)
    if strays:
        st.others = max(st.others, strays)
    return st


def look(db: Any, manifest: Manifest) -> list[State]:
    return [look_at(db, manifest.parts[n]) for n in ORDER]


def signs_of_use(db: Any) -> dict[str, int]:
    found = {c: db.count(login, c) for login, names in SIGNS_OF_USE.items() for c in names}
    return {c: n for c, n in found.items() if n}


def check_schema(db: Any, manifest: Manifest) -> None:
    """The schema step ran for the version these files were checked against. Without it an insert would create the
    collection bare, with no validator and no unique index."""
    records = db.schema_records()
    lines = []
    for service, want in manifest.schema.items():
        have = records.get(service)
        if have is None:
            lines.append(f"{service}: no record, the schema step has not run")
        elif have.get("fingerprint") != want:
            lines.append(f"{service}: the database has another version's schema than the checkout `prepare` ran in")
        elif have.get("validation") != "strict":
            lines.append(f"{service}: the validators are {have.get('validation')}, not strict")
    if lines:
        raise Stop(DATABASE, "the schema step must run first, for this release", lines)


def table(states: list[State]) -> list[str]:
    out = [f"{'collection':<14}{'in the file':>12}{'there':>8}{'missing':>9}{'others':>8}  documents"]
    for s in states:
        if s.changed:
            verdict = f"{len(s.changed)} CHANGED since the load"
        elif s.release:
            verdict = f"as loaded; the release added its own fields to {s.release}"
        elif s.present:
            verdict = "as loaded"
        else:
            verdict = "-"
        out.append(f"{s.name:<14}{s.want:>12}{s.present:>8}{len(s.missing):>9}{s.others:>8}  {verdict}")
    return out


def first_missing(states: list[State]) -> tuple[int, int] | None:
    """(number in ORDER, position) of the first document that is not there."""
    for i, s in enumerate(states):
        if s.missing:
            return i, s.missing[0]
    return None


def reasons_not_to_write(states: list[State], used: dict[str, int], allowed: Iterable[str] = ()) -> list[str]:
    """Why a load with documents still missing must not go on. Empty: it may."""
    lines = [f"{s.name}: {s.others} document(s) that are not of this load" for s in states if s.others]
    lines += [f"{c}: {n} document(s): somebody has used the application" for c, n in used.items() if c not in allowed]
    lines += [f"{s.name}: {len(s.changed)} document(s) of this load were changed since" for s in states if s.changed]
    gap = first_missing(states)
    if gap is not None:
        i, position = gap
        later = states[i].present - position + sum(s.present for s in states[i + 1 :])
        if later:
            lines.append(
                f"{states[i].name}: document {position} is missing although {later} later one(s) are there: not a load "
                "that broke off, but documents that were taken out"
            )
    return lines


# ------------------------------------------------------------------------------------------------ the commands
Say = Callable[[str], None]


def load(
    db: Any,
    src: Path,
    manifest: Manifest,
    *,
    write: bool,
    batch: int = 500,
    allowed: Iterable[str] = (),
    tries: int = 6,
    wait: float = 5.0,
    say: Say = print,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    db.check_member()
    check_schema(db, manifest)
    states = look(db, manifest)
    used = signs_of_use(db)
    for line in table(states):
        say(line)
    gap = first_missing(states)
    if gap is None:
        say(f"load {manifest.load_id}: complete already, nothing to do ({manifest.total} documents)")
        return OK
    reasons = reasons_not_to_write(states, used, allowed)
    if reasons:
        raise Stop(IN_USE, "this database is in use or not as the load left it; nothing was written", reasons)
    todo = sum(len(s.missing) for s in states)
    if not write:
        say(f"dry run: load {manifest.load_id} would write {todo} of {manifest.total} documents; nothing was written")
        return OK
    converted_at = datetime.fromisoformat(manifest.converted_at)
    # Every file is read and compared before the first write, not when its turn comes.
    raws_of: dict[str, list[bytes]] = {}
    for name in ORDER[gap[0] :]:
        part, raws, _docs = read_part(src, name, converted_at)
        if part.hashes != manifest.parts[name].hashes or part.prefix != manifest.parts[name].prefix:
            raise Stop(INPUT, f"{name}.json is not the file the manifest was made from; nothing was written")
        raws_of[name] = raws
    if todo < manifest.total:
        say(f"going on with a load that broke off: {manifest.total - todo} documents are there")
    for state in states[gap[0] :]:
        name = state.name
        if state.missing:
            _insert_all(db, manifest.parts[name], raws_of[name], state.missing[0], batch, tries, wait, sleep, say)
        say(f"{name:<14}{state.want:>8} written")
    say("reading everything back")
    return verify(db, manifest, checked=True, say=say)


def _insert_all(
    db: Any,
    part: Part,
    raws: list[bytes],
    at: int,
    batch: int,
    tries: int,
    wait: float,
    sleep: Callable[[float], None],
    say: Say,
) -> None:
    left = tries
    while at < len(raws):
        try:
            for start, end in list(batches_of([len(r) for r in raws[at:]], batch)):
                db.insert(part.name, raws[at + start : at + end])
                left = tries  # something was confirmed: the count of tries starts again
            return
        except Unsure as exc:
            state = None
            while state is None:
                left -= 1
                if left <= 0:
                    raise Stop(
                        BROKEN,
                        f"broken off: {exc}",
                        ["nothing is half written: run the same command again, it goes on where this one stopped"],
                    ) from None
                say(f"{exc}; waiting {wait:g} s, then looking what is there")
                sleep(wait)
                try:
                    state = look_at(db, part)
                except Unsure as again:
                    exc = again
            reasons = [r for r in reasons_not_to_write([state], {})]
            if reasons:
                raise Stop(IN_USE, "the database was used while the load ran; stopped", reasons) from None
            if not state.missing:
                return
            at = state.missing[0]


def verify(db: Any, manifest: Manifest, *, in_use: bool = False, checked: bool = False, say: Say = print) -> int:
    if not checked:
        db.check_member()
    states = look(db, manifest)
    bad = 0
    say(f"{'collection':<14}{'file':>7}{'there':>7}{'others':>8}  {'checksum file':<14}{'there':<14}")
    for s in states:
        whole = s.present == s.want and not s.changed and (in_use or not s.others)
        if whole and s.checksum == s.expected:
            verdict = "equal"
        elif whole and s.release:
            verdict = f"equal apart from the release's own fields ({s.release} documents)"
        else:
            verdict = "DIFFERENT"
            bad += 1
        say(
            f"{s.name:<14}{s.want:>7}{s.present:>7}{s.others:>8}  {s.expected[:12]:<14}{s.checksum[:12]:<14}{verdict}"
            + (f": {len(s.missing)} missing, {len(s.changed)} changed" if s.missing or s.changed else "")
        )
    total = sum(s.present for s in states)
    say(f"load {manifest.load_id}: {total} of {manifest.total} documents, {bad} collection(s) different")
    return DIFFERENT if bad else OK


def undo(
    db: Any, manifest: Manifest, *, write: bool, also_changed: bool = False, batch: int = 500, say: Say = print
) -> int:
    """Take out what the load put in, last document first, and nothing else."""
    db.check_member()
    before = look(db, manifest)
    for line in table(before):
        say(line)
    present = sum(s.present for s in before)
    if not present:
        say(f"load {manifest.load_id}: nothing of it is there")
        return OK
    changed = [f"{s.name}: {len(s.changed)}, first at position {s.changed[0]}" for s in before if s.changed]
    if changed and not also_changed:
        raise Stop(
            IN_USE,
            "documents of this load were changed since, by people or by a running service; nothing was removed",
            [*changed, "--also-changed removes them too, with every change made to them"],
        )
    others = {s.name: s.others for s in before if s.others}
    if others:
        say("left alone, not of this load: " + ", ".join(f"{n} {c}" for c, n in others.items()))
    if not write:
        say(f"dry run: would remove {present} documents; add --write to do it")
        return OK
    for state in reversed(before):
        part = manifest.parts[state.name]
        absent, touched = set(state.missing), set(state.changed)
        positions = [p for p in range(state.want) if p not in absent]
        for end in range(len(positions), 0, -batch):
            chunk = positions[max(0, end - batch) : end]
            # Read again right before they go: a document somebody changed in the meantime stays, and stops the run.
            now = dict(_positions(db, part, chunk[0], chunk[-1]))
            fresh = [p for p, ok in now.items() if not ok and p not in touched]
            if fresh and not also_changed:
                raise Stop(IN_USE, f"{state.name}: changed while this ran, at position {fresh[0]}; stopped there")
            db.delete(state.name, [oid(part.prefix, p) for p in sorted(now)])
        say(f"{state.name:<14}{len(positions):>8} removed")
    after = look(db, manifest)
    left = [f"{s.name}: {s.present} left" for s in after if s.present]
    lost = [f"{a.name}: {b.others} -> {a.others}" for a, b in zip(after, before, strict=True) if a.others < b.others]
    if left or lost:
        raise Stop(DIFFERENT, "the way back is not complete, or somebody else worked in the database", left + lost)
    say(f"load {manifest.load_id}: removed, {present} documents; {sum(s.others for s in after)} of others untouched")
    return OK


def _positions(db: Any, part: Part, first: int, last: int) -> Iterator[tuple[int, bool]]:
    """(position, still as loaded) between two positions."""
    for position, raw in db.own(part.name, part.prefix, first):
        if position > last or position >= part.count:
            return
        yield position, sha(raw) == part.hashes[position] or core_hash(part.name, raw) == part.core(position)


# ------------------------------------------------------------------------------------------------- command line
def read_urls(args: argparse.Namespace) -> dict[str, str]:
    files = {s: args.one_login or args.logins / f"mongo_url_{s}" for s in LOGINS}
    missing = sorted({str(f) for f in files.values() if not f.is_file()})
    if missing:
        raise Stop(INPUT, "no connection string for: " + ", ".join(missing))
    return {s: f.read_text(encoding="utf-8").strip() for s, f in files.items()}


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    for name in ("prepare", "dry-run", "load", "verify", "undo"):
        p = sub.add_parser(name)
        p.add_argument("dir", type=Path)
        p.add_argument("--batch", type=int, default=500, help="documents in one write (default 500)")
        if name == "prepare":
            p.add_argument("--mbit", type=float, default=100, help="estimate: speed of the line")
            p.add_argument("--confirm-s", type=float, default=0.5, help="estimate: seconds until a majority confirms")
            continue
        p.add_argument("--logins", type=Path, default=Path("/run/secrets"), help="folder with the mongo_url_* files")
        p.add_argument("--one-login", type=Path, help="one file with one connection string for everything")
        p.add_argument("--db", default="inventory")
        p.add_argument("--replica-set", default="rs0")
        if name in ("dry-run", "load"):
            p.add_argument(
                "--allow",
                action="append",
                default=[],
                choices=sorted(c for names in SIGNS_OF_USE.values() for c in names),
                help="this collection may hold documents already (never one of the eight)",
            )
        if name == "verify":
            p.add_argument(
                "--in-use", action="store_true", help="people work in it already: documents of others are fine"
            )
        if name == "undo":
            p.add_argument("--write", action="store_true", help="remove them; without it only counts")
            p.add_argument("--also-changed", action="store_true", help="remove loaded documents changed since, too")
    return ap


def run(args: argparse.Namespace) -> int:
    if args.batch < 1:
        raise Stop(INPUT, "--batch must be 1 or more")
    if args.command == "prepare":
        manifest = prepare(args.dir)
        for name in ORDER:
            p = manifest.parts[name]
            print(f"{name:<14}{p.count:>8} documents {p.size:>12} bytes  {checksum(p.hashes)[:12]}")
        e = estimate(manifest, args.batch, args.mbit, args.confirm_s)
        print(f"load {manifest.load_id}: {manifest.total} documents, {e['megabytes']} MB, {e['writes']:g} writes")
        print(f"estimate, not measured: {e['seconds']} s at {args.mbit:g} Mbit/s and {args.confirm_s:g} s per write")
        return OK
    manifest = Manifest.read(args.dir)
    db = Database(read_urls(args), args.db, args.replica_set)
    try:
        if args.command in ("dry-run", "load"):
            return load(db, args.dir, manifest, write=args.command == "load", batch=args.batch, allowed=args.allow)
        if args.command == "verify":
            return verify(db, manifest, in_use=args.in_use)
        return undo(db, manifest, write=args.write, also_changed=args.also_changed, batch=args.batch)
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
