"""DR-1 (MIGRATION_PLAN §7): load the converted export into a THROWAWAY MongoDB, run M09, verify (§6), report.

    python tools/migrate/legacy_to_v2.py db db/v2          # M01-M07 + stock
    python tools/migrate/dr1.py --legacy db --v2 db/v2 --uri mongodb://localhost:27099/?directConnection=true

`tools/migrate/dr1.sh` starts the throwaway container and runs both. The target database is wiped first, so the
script refuses any URI that is not a localhost port other than the dev stack's (27017/27018 are real databases on
this PC). Output: `<v2>/dr1/verify.json` and `verify.md`, ids and counts only (the export dir is git-ignored).

Files converted with `--mode suite` (report.json says so) get the checks for ids and organisations as well; give the
import's map with `--map` so that every id is compared with it.

    python dr1.py --v2 <dir> --loaded [--logins /run/secrets | --one-login F] [--map map.json]

checks a database that `load_rs0.py` has filled, the shared one included. It only reads: nothing is wiped, loaded or
built, and it uses the same four service logins. Those may not list collections, so the validators come from
`load-manifest.json`. `--legacy` may be left out there; what compares with the export is then skipped (it was checked
on the throwaway database, and `load_rs0.py verify` shows that the files and the database are the same).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from bson import json_util
from pymongo import AsyncMongoClient, MongoClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
import load_rs0
import suite_accounts

V2_COLLECTIONS = ["accounts", "organisations", "misc", "product", "storage", "stock", "history", "orders"]

# BSD enumerations the migrated data must stay inside.
ENUMS = {
    ("accounts", "role"): {"admin", "staff", "user"},
    ("accounts", "status"): {"PENDING_VERIFICATION", "PENDING_APPROVAL", "ACTIVE", "REJECTED", "SUSPENDED", "EXPIRED"},
    ("product", "type"): {"MET", "RAD", "EQUIP", "SUPP", "MISC", "PRO"},
    ("orders", "status"): {
        "CART",
        "SUBMITTED",
        "QUOTING",
        "QUOTED",
        "ACCEPTED",
        "DECLINED",
        "PURCHASING",
        "APPROVED",
        "REJECTED",
        "PICKING",
        "SHIPPED",
        "DELIVERED",
        "CANCELLED",
    },
    ("orders", "type"): {"PAID", "PROBONO"},
    ("orders", "shipments.carrier"): {"FEDEX", "DHL", "UPS", "HAND", "OTHER"},
}


def safe_uri(uri: str) -> None:
    u = urlparse(uri)
    if u.hostname not in ("localhost", "127.0.0.1") or u.port in (None, 27017, 27018):
        sys.exit(f"refusing {uri}: DR-1 wipes the target; use a throwaway localhost container (dr1.sh, port 27099)")


def load_json(path: Path) -> list[dict[str, Any]]:
    return json_util.loads(path.read_text(encoding="utf-8"))


def legacy(src: Path, name: str) -> list[dict[str, Any]]:
    return json_util.loads(Path(src, f"inventory.{name}.json").read_text(encoding="utf-8"))


def get(doc: dict[str, Any], dotted: str) -> Any:
    for part in dotted.split("."):
        if not isinstance(doc, dict):
            return None
        doc = doc.get(part)  # type: ignore[assignment]
    return doc


class Checks:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def add(self, group: str, name: str, ok: bool, detail: str = "", warn: bool = False) -> None:
        self.rows.append(
            {"group": group, "check": name, "result": "PASS" if ok else ("WARN" if warn else "FAIL"), "detail": detail}
        )

    def skip(self, group: str, name: str, why: str) -> None:
        self.rows.append({"group": group, "check": name, "result": "SKIP", "detail": why})

    @property
    def failed(self) -> int:
        return sum(r["result"] == "FAIL" for r in self.rows)


def load(db: Any, v2: Path) -> dict[str, int]:
    counts = {}
    for name in db.list_collection_names():
        db.drop_collection(name)
    for name in V2_COLLECTIONS:
        docs = load_json(v2 / f"{name}.json")
        if docs:
            db[name].insert_many(docs, ordered=True)
        counts[name] = len(docs)
    return counts


async def m09(uri: str, name: str) -> list[str]:
    """Indexes and the xuser view, created by the services' own code (one source of truth)."""
    from catalog_svc.store import Store as CatalogStore
    from identity_svc.store import Store as IdentityStore
    from inventory_svc.store import Store as InventoryStore
    from order_svc.store import Store as OrderStore

    client: Any = AsyncMongoClient(uri, tz_aware=True)
    db = client[name]
    done = []
    try:
        for label, store in (
            ("identity", IdentityStore(db)),
            ("catalog", CatalogStore(db)),
            ("inventory", InventoryStore(db)),
            ("order", OrderStore(db)),
        ):
            await store.ensure_indexes()
            done.append(f"{label} indexes")
        await CatalogStore(db).ensure_view()
        done.append("xuser view")
        if "products" in await db.list_collection_names():
            await db.drop_collection("products")
            done.append("dropped products")
    finally:
        await client.close()
    return done


class Routed:
    """`db` for `--loaded`: every collection through the login that owns it."""

    def __init__(self, clients: dict[str, Any], name: str) -> None:
        self._clients, self._name = clients, name

    def __getitem__(self, collection: str) -> Any:
        login = "catalog" if collection == "xuser" else load_rs0.LOGIN_OF[collection]
        return self._clients[login][self._name][collection]

    __getattr__ = __getitem__


def verify(db: Any, src: Path | None, report: dict[str, Any], *, validators: dict[str, Any] | None = None) -> Checks:
    """`validators`: given when the database may only be read through the service logins (`--loaded`)."""
    c = Checks()
    if src is not None:
        against_export(c, db, src, report)
    else:
        c.skip("counts", "against the export", "no --legacy: checked on the throwaway database, same files")
        for coll in ("product", "storage", "history"):
            a, b = report["source"][coll], db[coll].count_documents({})
            c.add("counts", coll, a == b, f"{a} -> {b} (report.json)")
    c.add(
        "counts",
        "stock (one per product)",
        db.stock.count_documents({}) == db.product.count_documents({}),
        f"{db.stock.count_documents({})} stock docs for {db.product.count_documents({})} products",
    )
    in_the_database(c, db, validators)
    # M08 files are checked by files_to_v2.py on its own output; logins need known passwords (manual, DR-2).
    return c


def against_export(c: Checks, db: Any, src: Path, report: dict[str, Any]) -> None:
    leg = {n: legacy(src, n) for n in ("accounts", "product", "storage", "history", "orders", "misc")}

    # Counts (§6). Accounts: duplicates merged by the converter (CLAUDE.md decision); the report says how many.
    merged = sum(1 for w in report.get("warnings", []) + report.get("review", []) if "duplicate" in w.lower())
    n_acc = db.accounts.count_documents({})
    c.add(
        "counts",
        "accounts",
        n_acc <= len(leg["accounts"]),
        f"{len(leg['accounts'])} legacy -> {n_acc} v2 "
        f"({len(leg['accounts']) - n_acc} duplicate-email accounts merged; {merged} report lines)",
    )
    for coll, src_name in (("product", "product"), ("storage", "storage"), ("history", "history")):
        a, b = len(leg[src_name]), db[coll].count_documents({})
        c.add("counts", coll, a == b, f"{a} -> {b}")
    req = db.orders.count_documents({"status": {"$ne": "CART"}})
    split = db.orders.count_documents({"history.reason": {"$regex": "split from"}, "status": {"$ne": "CART"}})
    skipped = sum(1 for w in report.get("warnings", []) if "no lines, skipped" in w)
    c.add(
        "counts",
        "orders -> requests",
        req == len(leg["orders"]) - skipped + split,
        f"{len(leg['orders'])} legacy - {skipped} empty + {split} split siblings = {req} requests; "
        f"+ {db.orders.count_documents({'status': 'CART'})} carts",
    )

    # Sums: stowed / picked units unchanged; line quantities per legacy order.
    lst = Counter(
        ("stowed" if u.get("stowed") else "") + ("+picked" if u.get("picked") else "") for u in leg["storage"]
    )
    v2st = Counter(
        ("stowed" if u.get("stowed") else "") + ("+picked" if u.get("picked") else "")
        for u in db.storage.find({}, {"stowed": 1, "picked": 1})
    )
    assigned = db.storage.count_documents({"assignedTo": {"$nin": [None]}})
    c.add(
        "sums",
        "unit states",
        sum(lst.values()) == sum(v2st.values()),
        f"legacy {dict(lst)} -> v2 {dict(v2st)}; {assigned} self-stowed units now assignedTo a person",
        warn=dict(lst) != dict(v2st),
    )
    # A mixed legacy order becomes a PAID request (same id) + a PROBONO sibling whose history says "split from <id>".
    v2_qty: Counter = Counter()
    split_re = re.compile(r"split from (ORD\w+)")
    for o in db.orders.find({"status": {"$ne": "CART"}}, {"id": 1, "history.reason": 1, "lines.qty": 1}):
        reasons = " ".join(h.get("reason") or "" for h in o.get("history", []))
        m = split_re.search(reasons)
        v2_qty[m.group(1) if m else o["id"]] += sum(int(line.get("qty", 0)) for line in o.get("lines", []))
    mismatched = []
    want_total = 0
    for o in leg["orders"]:
        items = [i for i in (o.get("cart") or []) + (o.get("ncicart") or []) if isinstance(i, dict)]
        want = sum(max(1, int(i.get("count") or 1)) for i in items)  # the converter's rule (qty >= 1)
        want_total += want
        if want and v2_qty.get(o["id"], 0) != want:
            mismatched.append(o["id"])
    c.add(
        "sums",
        "line quantities per legacy order",
        not mismatched,
        f"{len(leg['orders']) - len(mismatched)} of {len(leg['orders'])} match; "
        f"total {want_total} -> {sum(v2_qty.values())}"
        + (f"; differ: {', '.join(mismatched[:10])}" if mismatched else ""),
    )


def in_the_database(c: Checks, db: Any, validators: dict[str, Any] | None) -> None:
    # References.
    pids = set(db.product.distinct("id"))
    accs = set(db.accounts.distinct("id"))
    bad_units = db.storage.count_documents({"product": {"$nin": list(pids)}})
    c.add("references", "storage.product exists", bad_units == 0, f"{bad_units} units with an unknown product")
    bad_cust = db.orders.count_documents({"customer": {"$nin": list(accs)}})
    c.add("references", "orders.customer exists", bad_cust == 0, f"{bad_cust} requests with an unknown customer")
    bad_lines = sum(
        1
        for o in db.orders.find({}, {"lines.productId": 1})
        for line in o.get("lines", [])
        if line.get("productId") not in pids
    )
    c.add("references", "orders.lines.productId exists", bad_lines == 0, f"{bad_lines} lines with an unknown product")
    no_org = db.accounts.count_documents(
        {"role": "user", "status": "ACTIVE", "isCimh": {"$ne": True}, "organisationId": None}
    )
    c.add(
        "references",
        "ACTIVE customers have an organisation",
        no_org == 0,
        f"{no_org} without one (admin assigns them before DR-2, MIGRATION_PLAN §9)",
        warn=True,
    )

    # Enumerations.
    for (coll, field), allowed in ENUMS.items():
        seen = {v for v in db[coll].distinct(field) if v is not None}
        extra = sorted(seen - allowed)
        c.add(
            "enumerations",
            f"{coll}.{field}",
            not extra,
            f"values {sorted(seen)}" + (f"; NOT allowed {extra}" if extra else ""),
        )
    c.add(
        "enumerations",
        "product sellable/probono are booleans",
        db.product.count_documents(
            {"$or": [{"sellable": {"$not": {"$type": "bool"}}}, {"probono": {"$not": {"$type": "bool"}}}]}
        )
        == 0,
    )
    c.add(
        "enumerations",
        "Pro Bono products are sellable",
        db.product.count_documents({"probono": True, "sellable": False}) == 0,
    )

    # Uniqueness (the unique indexes from M09 would also have refused duplicates on insert).
    for coll, field in (("accounts", "email"), ("storage", "barcode"), ("product", "id"), ("orders", "id")):
        dup = list(
            db[coll].aggregate([{"$group": {"_id": f"${field}", "n": {"$sum": 1}}}, {"$match": {"n": {"$gt": 1}}}])
        )
        c.add("uniqueness", f"{coll}.{field}", not dup, f"{len(dup)} duplicated values")
    carts = list(
        db.orders.aggregate(
            [
                {"$match": {"status": "CART"}},
                {"$group": {"_id": "$customer", "n": {"$sum": 1}}},
                {"$match": {"n": {"$gt": 1}}},
            ]
        )
    )
    c.add("uniqueness", "one cart per customer", not carts, f"{len(carts)} customers with more than one cart")

    # M09 state.
    if validators is None:
        c.add("m09", "xuser view exists", "xuser" in db.list_collection_names())
        c.add("m09", "products (legacy) dropped", "products" not in db.list_collection_names())
    else:  # a service login may not list collections; a view that is not there counts 0
        seen_by_view = db.xuser.count_documents({})
        c.add("m09", "xuser view answers", bool(seen_by_view), f"{seen_by_view} products through it")
    # BSD §7 validators (applied by the services' ensure_indexes): every migrated document must satisfy them, or
    # it could not be updated once the level is strict.
    for name in V2_COLLECTIONS:
        if validators is None:
            info = next(iter(db.list_collections(filter={"name": name})), None)
            validator = (info or {}).get("options", {}).get("validator")
        else:
            validator = {"$jsonSchema": validators[name]} if name in validators else None
        if not validator:
            c.add("m09", f"validator on {name}", False, "no validator")
            continue
        bad = db[name].count_documents({"$nor": [validator]})
        c.add("m09", f"validator on {name}", bad == 0, f"{bad} of {db[name].count_documents({})} documents invalid")


# ------------------------------------------------------------------------------- behind the sign-in service (G9)
def texts(value: Any, path: str = "") -> Iterator[tuple[str, str]]:
    """Every string in a document with where it stands (list positions left out)."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from texts(v, f"{path}.{k}" if path else str(k))
    elif isinstance(value, list):
        for v in value:
            yield from texts(v, path)


# Where a person's id stands. The first three were free text in the old application, so a value that is nobody's id
# may be there; the converter counted those (`unknownAccountReferences`), and the count must still be the same.
PERSON_REFERENCES = {
    "storage": ("stowby", "pickedby", "assignedTo"),
    "history": ("user", "accountId"),
    "orders": ("lines.picked.pickedby", "customer"),
    "misc": tuple(f"{n}.accountId" for n in ("registration", "order", "invoice", "cancellation", "lowStock")),
}
MUST_BE_AN_ACCOUNT = {"orders.customer", *(f"misc.{f}" for f in PERSON_REFERENCES["misc"])}
SYSTEM_ACTORS = {"svc:migrate", "system", ""}


def verify_suite(
    c: Checks, db: Any, report: dict[str, Any], old_accounts: set[str] | None, idmap: suite_accounts.IdMap | None
) -> None:
    """Ids and organisations of `--mode suite`: both are the sign-in service's, everywhere."""
    docs = {n: list(db[n].find({}, {"_id": 0})) for n in V2_COLLECTIONS if n not in ("product", "stock")}
    accounts, orgs = docs["accounts"], {o["id"]: o for o in docs["organisations"]}
    by_id = {a["id"]: a for a in accounts}

    if idmap is not None:
        subs, org_ids = set(idmap.subs.values()), set(idmap.orgs.values())
        n = sum(a["id"] not in subs for a in accounts)
        c.add("suite ids", "accounts.id is an id of the map", n == 0, f"{n} of {len(accounts)} are not in the map")
        n = sum(o not in org_ids for o in orgs)
        c.add(
            "suite ids",
            "organisations.id is an id of the map",
            n == 0,
            f"{n} of {len(orgs)} are not in it (an organisation the sign-in service had already may be missing)",
            warn=True,
        )
        unused = len(subs - set(by_id))
        c.add("suite ids", "everybody in the map is here", unused == 0, f"{unused} of {len(subs)} have no account")
        old = {k for k in [*idmap.subs, *idmap.orgs] if "@" not in k} - subs - org_ids
    else:
        c.skip("suite ids", "ids against the map", "no --map")
        old = set()
    old |= (old_accounts or set()) - set(by_id)
    if old:
        left = Counter(f"{n}.{path}" for n, ds in docs.items() for d in ds for path, v in texts(d) if v in old)
        c.add(
            "suite ids",
            "no old account or organisation id is left",
            not left,
            f"looked for {len(old)} ids" + (f"; found in {dict(left)}" if left else ""),
        )
    else:
        c.skip("suite ids", "no old account or organisation id is left", "neither --legacy nor --map")

    gone = ("passwordHash", "legacyPasswordHash", "failedLogins", *suite_accounts.PROFILE_FIELDS)
    n = sum(any(f in a for f in gone) for a in accounts)
    c.add(
        "suite ids", "accounts hold no password and no profile", n == 0, f"{n} accounts with one of {', '.join(gone)}"
    )

    # References to people.
    unknown: Counter = Counter()
    for name, fields in PERSON_REFERENCES.items():
        for d in docs[name]:
            for path, value in texts(d):
                if path in fields and value not in by_id and value not in SYSTEM_ACTORS:
                    unknown[f"{name}.{path}"] += 1
    hard = {f: n for f, n in unknown.items() if f in MUST_BE_AN_ACCOUNT}
    c.add("suite ids", "customers and mail lists are accounts", not hard, f"unknown: {hard or 0}")
    soft = {f: n for f, n in unknown.items() if f not in MUST_BE_AN_ACCOUNT}
    counted = report["suite"].get("unknownAccountReferences") or {}
    c.add(
        "suite ids",
        "other people are accounts or were counted as unknown",
        soft == counted,
        f"in the database {dict(sorted(soft.items()))}, report.json {counted}",
    )

    # Organisations.
    def group(name: str, bad: list[str], what: str) -> None:
        c.add("suite organisations", name, not bad, f"{len(bad)} {what}" + (f": {', '.join(bad[:5])}" if bad else ""))

    group(
        "every account has one that exists",
        [a["id"] for a in accounts if a.get("organisationId") not in orgs],
        "accounts without",
    )
    members = Counter(a.get("organisationId") for a in accounts)
    group("every organisation has a member", [o for o in orgs if not members[o]], "without")
    group(
        "they are marked as migrated, with a known name",
        [i for i, o in orgs.items() if o.get("source") != "migration" or o.get("nameKnown") is not True],
        "are not",
    )
    staff = {a["organisationId"] for a in accounts if a["role"] in ("staff", "admin")}
    c.add("suite organisations", "staff and admins are in one organisation", len(staff) <= 1, f"{len(staff)} in use")
    group(
        "no customer is in the staff organisation",
        [a["id"] for a in accounts if a["role"] == "user" and a.get("organisationId") in staff],
        "customers",
    )
    group(
        "roles fit: SIA for staff and admins, SHOP alone for customers",
        [
            a["id"]
            for a in accounts
            if ("sia" in ((a.get("suite") or {}).get("roles") or {})) != (a["role"] in ("staff", "admin"))
            or ("sia_admin" in (a["suite"]["roles"].get("sia") or [])) != (a["role"] == "admin")
        ],
        "accounts",
    )
    requests = [o for o in docs["orders"] if o.get("status") != "CART"]
    group(
        "a request carries its customer's organisation",
        [
            o["id"]
            for o in requests
            if o.get("organisationId") != (by_id.get(o.get("customer")) or {}).get("organisationId")
        ],
        "requests differ",
    )
    group(
        "a request carries that organisation's name",
        [
            o["id"]
            for o in requests
            if o.get("organisationName") != (orgs.get(o.get("organisationId")) or {}).get("name")
        ],
        "requests differ",
    )
    # order-svc fills `nameKeys` in a data upgrade that a look (`--check`) at the schema does not ask for.
    n = sum("nameKeys" not in o for o in requests)
    c.add(
        "suite after the load",
        "staff can search requests by name",
        n == 0,
        f"{n} of {len(requests)} requests have no nameKeys: run after_load.py",
        warn=True,
    )


def markdown(meta: dict[str, Any], checks: Checks) -> str:
    lines = [f"# DR-1 verification ({meta['at']})", "", f"Source: legacy export · target: {meta['target']}", ""]
    lines += [f"M09: {', '.join(meta['m09'])}", "", "| Group | Check | Result | Detail |", "|---|---|---|---|"]
    lines += [f"| {r['group']} | {r['check']} | {r['result']} | {r['detail']} |" for r in checks.rows]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--legacy", type=Path, help="the export; needed unless --loaded")
    ap.add_argument("--v2", type=Path, required=True)
    ap.add_argument("--uri", help="the throwaway database, which is WIPED; not with --loaded")
    ap.add_argument("--db", default="inventory")
    ap.add_argument("--map", type=Path, dest="map_file", help="suite: the import's map the files were converted with")
    ap.add_argument("--loaded", action="store_true", help="check what load_rs0.py loaded; reads only")
    ap.add_argument("--logins", type=Path, default=Path("/run/secrets"), help="--loaded: folder with mongo_url_*")
    ap.add_argument("--one-login", type=Path, help="--loaded: one connection string for everything")
    a = ap.parse_args(argv)
    if a.loaded == bool(a.uri):
        ap.error("give either --uri (a throwaway database, wiped first) or --loaded (reads only)")
    if not a.loaded and not a.legacy:
        ap.error("--legacy is needed with --uri")

    report = json.loads((a.v2 / "report.json").read_text(encoding="utf-8"))
    started = datetime.now(UTC)
    if a.loaded:
        validators = load_rs0.Manifest.read(a.v2).validators
        urls = load_rs0.read_urls(a)
        clients = {url: MongoClient(url, tz_aware=True, appname="stores-dr1") for url in set(urls.values())}
        db: Any = Routed({login: clients[url] for login, url in urls.items()}, a.db)
        loaded = {n: db[n].count_documents({}) for n in V2_COLLECTIONS}
        done = ["not run: --loaded only reads"]
        checks = verify(db, a.legacy, report, validators=validators)
    else:
        safe_uri(a.uri)
        client: Any = MongoClient(a.uri, tz_aware=True)
        db = client[a.db]
        loaded = load(db, a.v2)
        done = asyncio.run(m09(a.uri, a.db))
        checks = verify(db, a.legacy, report)
    if report.get("mode") == "suite":
        old = {x["id"] for x in legacy(a.legacy, "accounts")} if a.legacy else None
        verify_suite(checks, db, report, old, suite_accounts.IdMap.load(a.map_file) if a.map_file else None)
    meta = {
        "at": started.isoformat(timespec="seconds"),
        "db": a.db,
        "target": f"`{a.db}`, already loaded, only read" if a.loaded else f"throwaway `{a.db}`",
        "loaded": loaded,
        "m09": done,
        "seconds": round((datetime.now(UTC) - started).total_seconds(), 1),
    }
    out = a.v2 / ("dr1-loaded" if a.loaded else "dr1")
    out.mkdir(exist_ok=True)
    (out / "verify.json").write_text(json.dumps({**meta, "checks": checks.rows}, indent=2), encoding="utf-8")
    (out / "verify.md").write_text(markdown(meta, checks), encoding="utf-8")
    summary = Counter(r["result"] for r in checks.rows)
    print(json.dumps({"loaded": loaded, "m09": done, "results": summary, "seconds": meta["seconds"]}, indent=1))
    return 1 if checks.failed else 0


if __name__ == "__main__":
    sys.exit(main())
