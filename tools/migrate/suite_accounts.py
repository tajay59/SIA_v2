"""Accounts migration when people sign in through the suite's sign-in service (`legacy_to_v2.py --mode suite`).

In that mode this application's account and organisation ids ARE the sign-in service's (`sub`, `org_id`), so the
accounts are imported there first and the conversion then writes the ids the import gave. This module holds
every file format of that exchange, so a change in the importer is a change in one place:

1. IMPORT FILE (written here, read by the sign-in service's importer), `suite-import.json`:

       {"format": "stores-accounts-import/1",
        "users": [{"ref": "<legacy account id>",          stable; the map answers with it
                   "email": "<lower-cased>",
                   "name": "<given family>", "given_name": "...", "family_name": "...",
                   "roles": {"stores": ["client"], "sia": ["storekeeper", ...]},   only the apps the person has
                   "org": {"id": "<organisation reference>", "name": "...", "kind": "client" | "staff"},
                   "status": "active",
                   "profile": {"country": "BB" | null, "department": "..." | null, "phone": null}}]}

   `profile` goes only there: the sign-in service keeps these three, so the converted entries (`accounts.json`)
   do not carry them.

   `org.id` is the organisation reference: the id this tool derives from the organisation's name (stable
   between runs), or the sign-in service's own id when an admin confirmed that the organisation already
   exists there (file 4).

2. MAP (written by the importer, read here with `--map`), `map.json`:

       {"users": [{"ref": "<legacy account id>", "email": "...", "sub": "<id>", "existing": false}],
        "organisations": [{"ref": "<organisation reference>", "org_id": "<id>", "existing": false}]}

   Also accepted: `"users": {"<ref or email>": "<sub>"}` and `"organisations": {"<ref>": "<org_id>"}`.
   A person is looked up by `ref`, then by lower-cased email. `existing: true` marks people and organisations
   the sign-in service already had (counted in the report, never listed).

3. LISTING of what the sign-in service already holds (optional, `--suite-listing`), for the dry-run reports:

       {"users": [{"email": "..."}], "organisations": [{"id": "...", "name": "...", "kind": "client"}]}

4. ORGANISATION MATCHES (`org-matches.local.json`, written by the dry run, edited by an admin, read back with
   `--org-matches`): organisation names only, no people.

       {"matches": [{"ref": "<organisation reference>", "name": "...",
                     "candidates": [{"id": "...", "name": "...", "kind": "..."}], "use": null}]}

   The admin sets `use` to a candidate's id to confirm that it is the same organisation.

5. ASSIGNMENTS (`--assign`): an organisation for each customer the legacy data gives none.

       {"assign": {"<legacy account id>": "<organisation name>"}}

Reports made from these hold counts and ids only; the one exception is file 4 (organisation names).
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

IMPORT_FORMAT = "stores-accounts-import/1"
IMPORT_FILE = "suite-import.json"
MATCHES_FILE = "org-matches.local.json"

CLIENT, STAFF = "client", "staff"  # organisation kinds
# Role names of the sign-in service, per application (audience).
STAFF_ROLES = ["sales_staff", "storekeeper", "inventory_manager"]
ADMIN_ROLES = [*STAFF_ROLES, "sia_admin"]
STAFF_ORG_NAME = "CIMH"
# Customers with an institute address cannot request items but keep their account: a client-kind organisation
# of their own, because the importer refuses a client in a staff organisation.
CIMH_CLIENTS_NAME = "CIMH (customers)"
SYSTEM_ACTOR = "svc:migrate"
PROFILE_FIELDS = ("country", "department", "phone")  # the sign-in service's; handed over in the import file


class SuiteMigrationError(Exception):
    """The conversion must stop; `lines` hold ids and counts only (never names or addresses)."""

    def __init__(self, summary: str, lines: list[str] | None = None) -> None:
        super().__init__(summary)
        self.summary, self.lines = summary, lines or []


def org_ref(name_key: str) -> str:
    """The organisation reference: the same for the same (lower-cased) name on every run."""
    return "ORG" + hashlib.sha256(name_key.encode("utf-8")).hexdigest()[:26].upper()


def match_key(name: str) -> str:
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower().replace("&", " and ")
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", s)).strip()


def roles_for(legacy_role: str, shops: bool) -> dict[str, list[str]]:
    """Legacy role -> the sign-in service's roles per application. Staff who placed requests keep the shop."""
    if legacy_role == "admin":
        roles = {"sia": list(ADMIN_ROLES)}
    elif legacy_role == "staff":
        roles = {"sia": list(STAFF_ROLES)}
    else:
        return {"stores": ["client"]}
    if shops:
        roles["stores"] = ["client"]
    return roles


def _read(path: Path | None) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8")) if path else {}


@dataclass
class SuiteInputs:
    """The optional input files of a suite-mode run (formats 3, 4 and 5 above)."""

    assign: dict[str, str] = field(default_factory=dict)
    confirmed: dict[str, str] = field(default_factory=dict)  # organisation reference -> existing id
    listed_emails: set[str] = field(default_factory=set)
    listed_orgs: list[dict[str, Any]] = field(default_factory=list)
    has_listing: bool = False

    @classmethod
    def load(cls, assign: Path | None, matches: Path | None, listing: Path | None) -> SuiteInputs:
        a = _read(assign).get("assign") or {}
        m = _read(matches).get("matches") or []
        lst = _read(listing)
        return cls(
            assign={str(k): str(v).strip() for k, v in a.items() if str(v).strip()},
            confirmed={str(x["ref"]): str(x["use"]) for x in m if x.get("use")},
            listed_emails={str(u.get("email") or "").strip().lower() for u in lst.get("users") or []} - {""},
            listed_orgs=[o for o in lst.get("organisations") or [] if o.get("id") and o.get("name")],
            has_listing=bool(listing),
        )


def staff_org_ref() -> str:
    return org_ref(STAFF_ORG_NAME.lower())


def org_kind(ref: str) -> str:
    return STAFF if ref == staff_org_ref() else CLIENT


# ------------------------------------------------------------------------------------------- import file
def build_import(
    accounts: list[dict[str, Any]], organisations: list[dict[str, Any]], inputs: SuiteInputs
) -> dict[str, Any]:
    """The import file from the converted accounts (still under their legacy ids).

    Refuses what the importer would refuse, so it is found here: a person without an organisation, a staff
    role in a client organisation, a client (and nothing else) in the staff organisation.
    """
    orgs = {o["id"]: o for o in organisations}
    problems: list[str] = []
    users = []
    for a in accounts:
        roles = (a.get("suite") or {}).get("roles") or {}
        ref = a.get("organisationId")
        if not ref or ref not in orgs:
            problems.append(f"account {a['id']}: no organisation")
            continue
        kind = org_kind(ref)
        if "sia" in roles and kind != STAFF:
            problems.append(f"account {a['id']}: staff role in a client organisation")
        if "sia" not in roles and kind == STAFF:
            problems.append(f"account {a['id']}: client in the staff organisation")
        users.append(
            {
                "ref": a["id"],
                "email": a["email"],
                "name": f"{a['firstname']} {a['lastname']}".strip(),
                "given_name": a["firstname"],
                "family_name": a["lastname"],
                "roles": roles,
                "org": {"id": inputs.confirmed.get(ref, ref), "name": orgs[ref]["name"], "kind": kind},
                "status": "active",
                "profile": {f: a.get(f) for f in PROFILE_FIELDS},
            }
        )
    if problems:
        raise SuiteMigrationError(f"the import file was not written: {len(problems)} account(s) refused", problems)
    return {"format": IMPORT_FORMAT, "users": users}


# ------------------------------------------------------------------------------------------- dry-run reports
def organisation_matches(organisations: list[dict[str, Any]], inputs: SuiteInputs) -> list[dict[str, Any]]:
    """Organisations whose name the sign-in service already has, for an admin to confirm (names only)."""
    listed: dict[str, list[dict[str, Any]]] = {}
    for o in inputs.listed_orgs:
        listed.setdefault(match_key(str(o["name"])), []).append(
            {"id": str(o["id"]), "name": str(o["name"]), "kind": o.get("kind")}
        )
    out = []
    for o in sorted(organisations, key=lambda o: o["id"]):
        names = [o["name"], *(o.get("aliases") or [])]
        found = {c["id"]: c for n in names for c in listed.get(match_key(n), [])}
        if found or o["id"] in inputs.confirmed:
            out.append(
                {
                    "ref": o["id"],
                    "name": o["name"],
                    "candidates": sorted(found.values(), key=lambda c: c["id"]),
                    "use": inputs.confirmed.get(o["id"]),
                }
            )
    return out


def dry_run_report(
    accounts: list[dict[str, Any]], organisations: list[dict[str, Any]], inputs: SuiteInputs
) -> dict[str, Any]:
    """Counts and ids only. `assign` (customers with no organisation) must be empty before the rehearsal."""
    matches = organisation_matches(organisations, inputs)
    overlap = [a for a in accounts if a["email"] in inputs.listed_emails]
    return {
        "accounts": len(accounts),
        "rolesByApp": dict(
            sorted(
                Counter(f"{app}:{r}" for a in accounts for app, rs in a["suite"]["roles"].items() for r in rs).items()
            )
        ),
        "organisationsByKind": dict(sorted(Counter(org_kind(o["id"]) for o in organisations).items())),
        "assign": sorted(a["id"] for a in accounts if not a.get("organisationId")),
        "overlap": {
            "listingGiven": inputs.has_listing,
            "accountsAlreadyThere": len(overlap),
            "byRole": dict(sorted(Counter(a["role"] for a in overlap).items())),
        },
        "organisationNameMatches": {
            "found": len(matches),
            "confirmed": sum(1 for m in matches if m["use"]),
            "toConfirm": sum(1 for m in matches if not m["use"]),
            "file": MATCHES_FILE,
        },
    }


# ------------------------------------------------------------------------------------------------ the map
class IdMap:
    """`map.json` (format 2): legacy `ref` -> `sub`, organisation reference -> `org_id`."""

    def __init__(self, raw: dict[str, Any]) -> None:
        self.subs: dict[str, str] = {}
        self.orgs: dict[str, str] = {}
        self.existing_users = self.existing_orgs = 0
        users, orgs = raw.get("users") or [], raw.get("organisations") or []
        if isinstance(users, dict):
            users = [{"ref": k, "email": k, "sub": v} for k, v in users.items()]
        if isinstance(orgs, dict):
            orgs = [{"ref": k, "org_id": v} for k, v in orgs.items()]
        for u in users:
            sub = str(u.get("sub") or "").strip()
            if not sub:
                continue
            for key in (u.get("ref"), str(u.get("email") or "").strip().lower()):
                if key:
                    self.subs[str(key)] = sub
            self.existing_users += bool(u.get("existing"))
        for o in orgs:
            if o.get("ref") and str(o.get("org_id") or "").strip():
                self.orgs[str(o["ref"])] = str(o["org_id"]).strip()
                self.existing_orgs += bool(o.get("existing"))

    @classmethod
    def load(cls, path: Path) -> IdMap:
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    def sub(self, ref: str, email: str | None = None) -> str | None:
        return self.subs.get(ref) or (self.subs.get(email.strip().lower()) if email else None)


def apply_map(
    cols: dict[str, list[dict[str, Any]]],
    idmap: IdMap,
    alias: dict[str, str],
    inputs: SuiteInputs,
    rep: dict[str, Any],
) -> None:
    """Rewrite every account and organisation id in the converted documents (in place) to the map's ids.

    `alias`: every legacy account id -> the id of the account kept for its email (itself, unless it was a
    duplicate). Raises `SuiteMigrationError`, before anything is changed, when an account or organisation the
    documents refer to has no entry in the map, or when two accounts were given the same `sub`.
    """
    accounts, organisations = cols["accounts"], cols["organisations"]
    email_of = {a["id"]: a["email"] for a in accounts}
    missing: Counter = Counter()
    missing_ids: set[str] = set()
    unknown: Counter = Counter()

    def sub_of(value: Any, where: str, *, hard: bool = False) -> Any:
        if not value or value == SYSTEM_ACTOR or not isinstance(value, str):
            return value
        kept = alias.get(value)
        if kept is None:  # not an account of the export (free text or a long-gone account)
            if hard:
                missing[where] += 1
                missing_ids.add(value)
            else:
                unknown[where] += 1
            return value
        sub = idmap.sub(kept, email_of.get(kept))
        if sub is None:
            missing[where] += 1
            missing_ids.add(kept)
            return value
        return sub

    # An organisation nobody belongs to (a name seen only on an old request's address) is not in the import
    # file, so the sign-in service has no id for it: it gets no record here either.
    used = {a.get("organisationId") for a in accounts}
    unused = [o["id"] for o in organisations if o["id"] not in used]
    org_ids: dict[str, str] = {}
    for o in organisations:
        if o["id"] not in used:
            continue
        sent = inputs.confirmed.get(o["id"], o["id"])
        target = idmap.orgs.get(sent) or idmap.orgs.get(o["id"]) or inputs.confirmed.get(o["id"])
        if target is None:
            missing["organisations.id"] += 1
            missing_ids.add(o["id"])
        else:
            org_ids[o["id"]] = target

    def org_of(value: Any) -> Any:
        return org_ids.get(value, value) if value else value

    def walk(apply: bool) -> None:
        """One pass over every reference; with `apply` false it only collects what is missing."""

        def put(doc: dict[str, Any], key: str, where: str, *, hard: bool = False) -> None:
            if key in doc:
                new = sub_of(doc[key], where, hard=hard)
                if apply:
                    doc[key] = new

        for a in accounts:
            put(a, "id", "accounts.id", hard=True)
            if apply:
                a["organisationId"] = org_of(a.get("organisationId"))
                for f in PROFILE_FIELDS:
                    a.pop(f, None)
        for m in cols["misc"]:
            if m.get("kind") == "emailLists":
                for name, members in m.items():
                    if isinstance(members, list):
                        for x in members:
                            if isinstance(x, dict):
                                put(x, "accountId", f"misc.emailLists.{name}", hard=True)
        for u in cols["storage"]:
            for key in ("stowby", "pickedby", "assignedTo"):
                put(u, key, f"storage.{key}")
        for h in cols["history"]:
            put(h, "user", "history.user")
            put(h, "accountId", "history.accountId")
        for o in cols["orders"]:
            put(o, "customer", "orders.customer", hard=True)
            if apply:
                o["organisationId"] = org_of(o.get("organisationId"))
            for line in o.get("lines") or []:
                for p in line.get("picked") or []:
                    put(p, "pickedby", "orders.lines.picked.pickedby")

    walk(apply=False)
    if missing:
        lines = [f"{where}: {n} reference(s)" for where, n in sorted(missing.items())]
        lines.append("ids not in the map: " + ", ".join(sorted(missing_ids)))
        raise SuiteMigrationError(
            f"{len(missing_ids)} account(s) or organisation(s) are referenced but missing from the map; "
            "nothing was written",
            lines,
        )
    subs = Counter(idmap.sub(a["id"], a["email"]) for a in accounts)
    twice = sorted(a["id"] for a in accounts if subs[idmap.sub(a["id"], a["email"])] > 1)
    if twice:
        raise SuiteMigrationError(
            "the map gives one id to more than one account; nothing was written", ["accounts: " + ", ".join(twice)]
        )
    rep["suite"]["unknownAccountReferences"] = dict(sorted(unknown.items()))  # counted in the collecting pass
    unknown = Counter()
    walk(apply=True)

    # Organisations confirmed as one the sign-in service already has may land on the same id: one record each.
    merged: dict[str, dict[str, Any]] = {}
    for o in sorted(organisations, key=lambda o: o["id"]):
        if o["id"] not in org_ids:
            continue
        o["id"] = org_ids[o["id"]]
        o["source"], o["nameKnown"] = "migration", True
        first = merged.setdefault(o["id"], o)
        if first is not o:
            first["aliases"] = sorted({*first["aliases"], o["name"], *o["aliases"]} - {first["name"]})
            first["emailDomains"] = sorted({*first["emailDomains"], *o["emailDomains"]})
    organisations[:] = list(merged.values())
    names = {o["id"]: o["name"] for o in organisations}
    for o in cols["orders"]:
        if o.get("organisationId") and "organisationName" in o:
            o["organisationName"] = names.get(o["organisationId"], o.get("organisationName"))

    # A duplicate account's cart now belongs to the kept account: one cart per person.
    seen: set[str] = set()
    kept_orders = []
    for o in cols["orders"]:
        if o.get("status") == "CART":
            if o["customer"] in seen:
                rep["review"].append(f"cart {o['id']}: second cart of one person (duplicate account), dropped")
                continue
            seen.add(o["customer"])
        kept_orders.append(o)
    cols["orders"][:] = kept_orders
    rep["suite"]["map"] = {
        "accounts": len(accounts),
        "organisations": len(organisations),
        "organisationsMerged": len(org_ids) - len(organisations),
        "organisationsWithoutMembersLeftOut": len(unused),
        "peopleAlreadyThere": idmap.existing_users,
        "organisationsAlreadyThere": idmap.existing_orgs,
    }
