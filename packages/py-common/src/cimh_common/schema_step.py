"""The schema step: everything in MongoDB that needs schema rights, done once, outside the services.

    python -m cimh_common.schema_step [--service identity|catalog|inventory|order|document|all] [--check]
    stores-schema ...                    (the same, as a console script)

`MONGO_SCHEMA` says who keeps the schema:

- `self` (default; dev, CI, staging): each service does it at start, as before (`Store.ensure_indexes`, the
  `xuser` view, the data upgrades). Nothing in this module runs.
- `external`: for a database where the service accounts hold no schema right (no `createCollection`,
  `collMod`, `createIndexes`, `dropIndexes`, no views). An operator runs this step at each deploy with an
  account that holds them. Every process of a service (API, relay, consumers, job runner) then only CHECKS at
  start, and refuses to start on a mismatch (`SchemaMismatch`, with what differs).

What the step does for a service, in this order, changing only what differs (a second run changes nothing and
says so):

1. collections with their validators (`MONGO_VALIDATION` gives the level, as at service start);
2. views;
3. index drops the service declares, then the indexes it needs (a declared index that exists under its name
   with other options is dropped and built again; indexes nobody declares are reported and left alone);
4. the live state is read back and must equal the declarations;
5. the data upgrades that write;
6. the service's record in `stores_schema` (`_id` = service): a fingerprint of 1-3 and 5.

Where the declarations come from: each service has `<service>_svc/dbschema.py` with a `ServiceSchema`. Its
collections, validators and indexes are not listed a second time: the service's own `Store.ensure_indexes`
is run against a recorder (`declare`), so a collection or index added there is in the step at once.

The check a service makes in `external` mode needs `find` on `stores_schema` and `listIndexes` on its own
collections, nothing database-wide (no `listCollections`):

- the record's fingerprint equals the one computed from this process's code (validators and their level,
  views, indexes, upgrades), which says the step ran for THIS version of the code;
- every index the service needs exists with the declared keys and options (read live).

A validator changed in the database by hand after the step is not seen by a service (reading validators
needs `listCollections`); `--check` sees it, and the next step run puts it right.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .validation import DATE, ID, OBJECT, STRING, document

MODES = ("self", "external")
SCHEMA_COLLECTION = "stores_schema"
# Where each service keeps its `SCHEMA`. A service that owns no collection has no entry.
SERVICES = {
    "identity": "identity_svc.dbschema",
    "catalog": "catalog_svc.dbschema",
    "inventory": "inventory_svc.dbschema",
    "order": "order_svc.dbschema",
    "document": "document_svc.dbschema",  # used with FILE_STORE=gridfs; without it the collections stay empty
}
STATE_SCHEMA = document({"_id": ID, "fingerprint": STRING, "parts": OBJECT, "validation": STRING, "appliedAt": DATE})
# Index options that decide what an index does; the rest (`v`, `background`, text versions) is the server's.
INDEX_OPTIONS = ("unique", "sparse", "expireAfterSeconds", "partialFilterExpression", "weights")


class SchemaError(RuntimeError):
    """The step cannot do what the declarations ask."""


class SchemaMismatch(RuntimeError):
    """`MONGO_SCHEMA=external`: the database is not what this process expects. It must not start."""


def schema_mode(value: str | None = None) -> str:
    mode = (value or os.environ.get("MONGO_SCHEMA") or "self").lower()
    if mode not in MODES:
        raise ValueError(f"MONGO_SCHEMA must be self or external, not {mode!r}")
    return mode


@dataclass(frozen=True)
class View:
    source: str
    pipeline: list[dict[str, Any]]


Upgrade = Callable[[Any], Awaitable[int]]  # (db) -> documents changed; a second run returns 0


@dataclass(frozen=True)
class ServiceSchema:
    """What a service needs in the database. `ensure(db)` is the service's own start-up code
    (`Store(db).ensure_indexes()`): validators through `apply_validators`, then `create_index` calls."""

    name: str
    ensure: Callable[[Any], Awaitable[None]]
    views: dict[str, View] = field(default_factory=dict)
    drop_indexes: dict[str, tuple[str, ...]] = field(default_factory=dict)  # collection -> retired index names
    upgrades: dict[str, Upgrade] = field(default_factory=dict)  # name -> upgrade, run in this order


def load(service: str) -> ServiceSchema:
    if service not in SERVICES:
        raise SchemaError(f"no schema declaration for {service!r} (known: {', '.join(SERVICES)})")
    # The module name comes from the fixed table above (checked just before), never from input.
    # nosemgrep: python.lang.security.audit.non-literal-import.non-literal-import
    schema: ServiceSchema = importlib.import_module(SERVICES[service]).SCHEMA
    return schema


# ---------------------------------------------------------------- declarations, recorded from the service's code


def index_name(keys: list[tuple[str, Any]]) -> str:
    """The name the driver gives an index that has none."""
    return "_".join(f"{k}_{d}" for k, d in keys)


def _key_list(keys: Any) -> list[tuple[str, Any]]:
    if isinstance(keys, str):
        return [(keys, 1)]
    return [(k, 1) if isinstance(k, str) else (k[0], k[1]) for k in keys]


def _set(value: Any) -> bool:
    """An index option that is given: `unique: False` is the same as none, `expireAfterSeconds: 0` is not."""
    return value is not None and value is not False


@dataclass(frozen=True)
class IndexSpec:
    name: str
    keys: list[tuple[str, Any]]
    options: dict[str, Any]  # what `create_index` was given, without the name

    def comparable(self) -> dict[str, Any]:
        text = [k for k, d in self.keys if d == "text"]
        out: dict[str, Any] = {"key": "text" if text else [[k, d] for k, d in self.keys]}
        for opt in INDEX_OPTIONS:
            if _set(self.options.get(opt)):
                out[opt] = self.options[opt]
        if text:
            out.setdefault("weights", dict.fromkeys(text, 1))
        return out


def _actual_comparable(doc: dict[str, Any]) -> dict[str, Any]:
    key = dict(doc["key"])
    out: dict[str, Any] = {"key": "text" if "_fts" in key else [[k, d] for k, d in key.items()]}
    for opt in INDEX_OPTIONS:
        if _set(doc.get(opt)):
            out[opt] = dict(doc[opt]) if isinstance(doc[opt], dict) else doc[opt]
    return out


@dataclass
class Declared:
    service: str
    validators: dict[str, dict[str, Any]] = field(default_factory=dict)  # collection -> create options
    indexes: dict[str, list[IndexSpec]] = field(default_factory=dict)
    views: dict[str, View] = field(default_factory=dict)
    drop_indexes: dict[str, tuple[str, ...]] = field(default_factory=dict)
    upgrades: tuple[str, ...] = ()

    @property
    def collections(self) -> list[str]:
        return list(dict.fromkeys([*self.validators, *self.indexes]))

    def parts(self) -> dict[str, Any]:
        """One short hash per collection and view, so a mismatch can say where it is. Lists of pairs, not
        objects keyed by name: a collection name may hold a dot."""
        return {
            "validators": [[name, _digest(opts)] for name, opts in sorted(self.validators.items())],
            "indexes": [
                [name, _digest(sorted(([s.name, s.comparable()] for s in specs), key=lambda p: str(p[0])))]
                for name, specs in sorted(self.indexes.items())
            ],
            "views": [
                [n, _digest({"source": v.source, "pipeline": v.pipeline})] for n, v in sorted(self.views.items())
            ],
            "dropIndexes": [[name, sorted(names)] for name, names in sorted(self.drop_indexes.items()) if names],
            "upgrades": list(self.upgrades),
        }

    def fingerprint(self) -> str:
        return _digest(self.parts())


def _digest(value: Any) -> str:
    from bson import json_util

    text = json_util.dumps(value, sort_keys=True, json_options=json_util.CANONICAL_JSON_OPTIONS)
    return hashlib.sha256(text.encode()).hexdigest()[:32]


class _RecordingCollection:
    def __init__(self, declared: Declared, name: str) -> None:
        self._declared = declared
        self.name = name

    async def create_index(self, keys: Any, **kw: Any) -> str:
        pairs = _key_list(keys)
        name = str(kw.pop("name", None) or index_name(pairs))
        specs = self._declared.indexes.setdefault(self.name, [])
        if any(s.name == name for s in specs):
            raise SchemaError(f"{self._declared.service}: index {self.name}.{name} is declared twice")
        specs.append(IndexSpec(name, pairs, kw))
        return name

    def __getattr__(self, attr: str) -> Any:
        raise SchemaError(
            f"{self._declared.service}: ensure_indexes calls {attr} on {self.name}; the schema step can record "
            "only create_index and the validators (declare anything else in the service's dbschema.py)"
        )


class _Recorder:
    """Stands in for the database while a service's `ensure_indexes` runs: notes what it asks for."""

    def __init__(self, declared: Declared) -> None:
        self._declared = declared

    def __getitem__(self, name: str) -> _RecordingCollection:
        return _RecordingCollection(self._declared, name)

    async def command(self, command: Any, value: Any = None, **kw: Any) -> dict[str, Any]:
        if command != "create":
            raise SchemaError(f"{self._declared.service}: ensure_indexes runs the command {command!r}")
        self._declared.validators[str(value)] = dict(kw)
        return {"ok": 1}

    def __getattr__(self, attr: str) -> Any:
        raise SchemaError(f"{self._declared.service}: ensure_indexes uses db.{attr}; the schema step cannot record it")


async def declare(schema: ServiceSchema) -> Declared:
    """What the service's code asks of the database, without touching one."""
    declared = Declared(
        schema.name, views=dict(schema.views), drop_indexes=dict(schema.drop_indexes), upgrades=tuple(schema.upgrades)
    )
    await schema.ensure(_Recorder(declared))
    for coll, names in declared.drop_indexes.items():
        still = {s.name for s in declared.indexes.get(coll, [])} & set(names)
        if still:
            raise SchemaError(f"{schema.name}: {coll} declares {sorted(still)} both as needed and as dropped")
    return declared


# ---------------------------------------------------------------- the step


@dataclass
class Change:
    target: str  # e.g. "collection orders", "index orders.id_1"
    what: str  # e.g. "create", "update validator", "drop", "replace (options differ)"
    run: Callable[[], Awaitable[Any]]


@dataclass
class Report:
    service: str
    changes: list[str] = field(default_factory=list)  # done, or pending with `--check`
    notes: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def changed(self) -> bool:
        return bool(self.changes)

    def lines(self, check_only: bool = False) -> list[str]:
        have = ", ".join(f"{n} {what}" for what, n in self.counts.items())
        verb = "would change" if check_only else "changed"
        head = f"{self.service}: {have}: " + (f"{verb} {len(self.changes)}" if self.changes else "nothing to change")
        return [head, *(f"  {c}" for c in self.changes), *(f"  note: {n}" for n in self.notes)]


def _validator_options(info: dict[str, Any]) -> dict[str, Any]:
    opts = info.get("options") or {}
    return {
        "validator": opts.get("validator"),
        "validationLevel": opts.get("validationLevel", "strict"),
        "validationAction": opts.get("validationAction", "error"),
    }


async def _collections(db: Any) -> dict[str, dict[str, Any]]:
    return {c["name"]: c async for c in await db.list_collections()}


async def _indexes(db: Any, coll: str) -> dict[str, dict[str, Any]]:
    return {i["name"]: dict(i) async for i in await db[coll].list_indexes()}


def _command(db: Any, command: str, name: str, options: dict[str, Any]) -> Callable[[], Awaitable[Any]]:
    async def run() -> Any:
        return await db.command(command, name, **options)

    return run


def _index_change(coll: Any, spec: IndexSpec | None, drop: str | None) -> Callable[[], Awaitable[Any]]:
    async def run() -> None:
        if drop is not None:
            await coll.drop_index(drop)
        if spec is not None:
            await coll.create_index(spec.keys, name=spec.name, **spec.options)

    return run


async def pending(db: Any, declared: Declared, report: Report | None = None) -> list[Change]:
    """What the database lacks against the declarations, in the order it must be done."""
    existing = await _collections(db)
    out: list[Change] = []

    def is_view(name: str) -> bool:
        return existing[name].get("type") == "view"

    for name in declared.collections:
        opts = declared.validators.get(name)
        if name in existing and is_view(name):
            raise SchemaError(f"{declared.service}: {name} is a view, a collection is declared")
        if name not in existing:
            out.append(Change(f"collection {name}", "create", _command(db, "create", name, opts or {})))
        elif opts is not None and _validator_options(existing[name]) != opts:
            out.append(Change(f"collection {name}", "update validator", _command(db, "collMod", name, opts)))
    for name, view in declared.views.items():
        definition = {"viewOn": view.source, "pipeline": view.pipeline}
        if name not in existing:
            out.append(Change(f"view {name}", "create", _command(db, "create", name, definition)))
            continue
        if not is_view(name):
            raise SchemaError(f"{declared.service}: {name} is a collection, a view is declared")
        opts = existing[name].get("options") or {}
        if {"viewOn": opts.get("viewOn"), "pipeline": opts.get("pipeline")} != definition:
            out.append(Change(f"view {name}", "redefine", _command(db, "collMod", name, definition)))
    for coll in dict.fromkeys([*declared.drop_indexes, *declared.indexes]):
        actual = await _indexes(db, coll) if coll in existing else {}
        retired = declared.drop_indexes.get(coll, ())
        for name in retired:
            if name in actual:
                out.append(Change(f"index {coll}.{name}", "drop (retired)", _index_change(db[coll], None, name)))
        specs = declared.indexes.get(coll, [])
        for spec in specs:
            target = f"index {coll}.{spec.name}"
            if spec.name not in actual:
                out.append(Change(target, "create", _index_change(db[coll], spec, None)))
            elif _actual_comparable(actual[spec.name]) != spec.comparable():
                run = _index_change(db[coll], spec, spec.name)
                out.append(Change(target, "replace (keys or options differ)", run))
        extra = sorted(set(actual) - {s.name for s in specs} - set(retired) - {"_id_"})
        if extra and report is not None:
            report.notes.append(f"{coll} has indexes nobody declares, left alone: {', '.join(extra)}")
    return out


def _record(declared: Declared, level: str) -> dict[str, Any]:
    return {"fingerprint": declared.fingerprint(), "parts": declared.parts(), "validation": level}


def _level(declared: Declared) -> str:
    levels = {str(o.get("validationLevel")) for o in declared.validators.values()}
    return "/".join(sorted(levels)) or "none"


async def apply(db: Any, schema: ServiceSchema, *, check_only: bool = False) -> Report:
    """Run the step for one service. With `check_only` nothing is written: the report lists what a run would do."""
    declared = await declare(schema)
    report = Report(schema.name)
    report.counts = {
        "collections": len(declared.collections),
        "views": len(declared.views),
        "indexes": sum(len(s) for s in declared.indexes.values()),
        "upgrades": len(declared.upgrades),
    }
    state = db[SCHEMA_COLLECTION]
    if not check_only:
        # The step's own collection, before anything is recorded in it.
        own = Declared("schema", validators={SCHEMA_COLLECTION: _state_options()})
        for change in await pending(db, own):
            await change.run()
    changes = await pending(db, declared, report)
    for change in changes:
        report.changes.append(f"{change.target}: {change.what}")
        if not check_only:
            await change.run()
    if changes and not check_only:
        left = await pending(db, declared)
        if left:
            raise SchemaError(
                f"{schema.name}: still differs after the step: " + "; ".join(f"{c.target}: {c.what}" for c in left)
            )
    stored = await state.find_one({"_id": schema.name}) or {}
    want = _record(declared, _level(declared))
    if check_only:
        missing = [name for name in declared.upgrades if name not in (stored.get("parts") or {}).get("upgrades", [])]
        report.changes += [f"upgrade {name}: not recorded as run" for name in missing]
    else:
        for name, upgrade in schema.upgrades.items():
            done = int(await upgrade(db))
            if done:
                report.changes.append(f"upgrade {name}: {done} documents changed")
    if {k: stored.get(k) for k in want} != want:
        report.changes.append(f"record {SCHEMA_COLLECTION}/{schema.name}: " + ("write" if stored else "create"))
        if not check_only:
            doc = {**want, "appliedAt": datetime.now(UTC)}
            await state.replace_one({"_id": schema.name}, doc, upsert=True)
    return report


def _state_options() -> dict[str, Any]:
    return {"validator": {"$jsonSchema": STATE_SCHEMA}, "validationLevel": "strict", "validationAction": "error"}


# ---------------------------------------------------------------- the check a service makes at start


def _part_differences(want: dict[str, Any], have: dict[str, Any]) -> list[str]:
    out = []
    for part in ("validators", "indexes", "views"):
        w, h = dict(want.get(part) or []), dict(have.get(part) or [])
        out += [f"{part} of {name}" for name in sorted(set(w) | set(h)) if w.get(name) != h.get(name)]
    out += [f"upgrade {u} not run" for u in want.get("upgrades") or [] if u not in (have.get("upgrades") or [])]
    if want.get("dropIndexes") != (have.get("dropIndexes") or []):
        out.append("retired indexes")
    return out or ["the declarations (run the step again)"]


async def check(db: Any, schema: ServiceSchema) -> None:
    """Raises `SchemaMismatch` unless the step has run for this code and the indexes exist. Reads only."""
    declared = await declare(schema)
    hint = f"run the schema step for this version: stores-schema --service {schema.name}"
    stored = await db[SCHEMA_COLLECTION].find_one({"_id": schema.name})
    if stored is None:
        raise SchemaMismatch(f"{schema.name}: the schema step has not run (no record in {SCHEMA_COLLECTION}); {hint}")
    if stored.get("fingerprint") != declared.fingerprint():
        level = _level(declared)
        if stored.get("validation") != level:
            raise SchemaMismatch(
                f"{schema.name}: the schema step applied validation level {stored.get('validation')!r}, this "
                f"process expects {level!r} (MONGO_VALIDATION must be the same for both); {hint}"
            )
        differs = ", ".join(_part_differences(declared.parts(), stored.get("parts") or {}))
        raise SchemaMismatch(f"{schema.name}: the schema in the database is not this version's: {differs}; {hint}")
    problems = []
    for coll in declared.collections:
        actual = await _indexes(db, coll)
        if not actual:  # an existing collection has at least the index on `_id`
            problems.append(f"collection {coll} is missing")
            continue
        for spec in declared.indexes.get(coll, []):
            if spec.name not in actual:
                problems.append(f"index {coll}.{spec.name} is missing")
            elif _actual_comparable(actual[spec.name]) != spec.comparable():
                problems.append(f"index {coll}.{spec.name} has other keys or options")
    if problems:
        raise SchemaMismatch(f"{schema.name}: " + "; ".join(problems) + f"; {hint}")


async def check_at_start(db: Any, service: str) -> bool:
    """For every process of a service that does not build the schema itself (relay, consumer, job runner):
    in `external` mode the check, in `self` mode nothing. True when the check ran."""
    if schema_mode() != "external":
        return False
    await check(db, load(service))
    return True


# ---------------------------------------------------------------- command line


def installed(names: list[str]) -> tuple[list[ServiceSchema], list[str]]:
    """The declarations that can be loaded here, and the services whose code is not installed (an image holds
    one service)."""
    found, absent = [], []
    for name in names:
        try:
            found.append(load(name))
        except ModuleNotFoundError:
            absent.append(name)
    return found, absent


async def run(db: Any, service: str = "all", *, check_only: bool = False, out: Callable[[str], None] = print) -> int:
    """The step for one service or for every installed one. Returns the exit code: 0, or 1 when `check_only`
    found something to change."""
    found, absent = installed(list(SERVICES) if service == "all" else [service])
    if absent and service != "all":
        raise SchemaError(f"the code of {service} is not installed here")
    if not found:
        raise SchemaError("no service code is installed here")
    for name in absent:
        out(f"{name}: not installed in this image, skipped")
    drift = False
    for schema in found:
        report = await apply(db, schema, check_only=check_only)
        drift = drift or report.changed
        for line in report.lines(check_only):
            out(line)
    return 1 if check_only and drift else 0


async def main(service: str, check_only: bool) -> int:
    from pymongo import AsyncMongoClient

    from .settings import env_secret

    client: Any = AsyncMongoClient(env_secret("MONGO_URL"), tz_aware=True)
    try:
        return await run(client[os.environ.get("MONGO_DB", "inventory")], service, check_only=check_only)
    finally:
        await client.close()


def cli(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="stores-schema", description=(__doc__ or "").split("\n", 1)[0])
    ap.add_argument("--service", default="all", choices=[*SERVICES, "all"])
    ap.add_argument("--check", action="store_true", help="change nothing; exit 1 if a run would change something")
    args = ap.parse_args(argv)
    raise SystemExit(asyncio.run(main(args.service, args.check)))


if __name__ == "__main__":
    cli()
