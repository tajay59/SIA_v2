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
                   "status": "active" | "disabled",
                   "email_verified": false,                only with "disabled": an address nobody confirmed
                   "country": "BB", "department": "...", "phone": "..."}]}      each only when there is one

   Country, department and phone go only there: the sign-in service keeps these three, so the converted entries
   (`accounts.json`) do not carry them. They stand beside the name, not in an object of their own: the importer
   reads them there and ignores what it does not know. The legacy accounts have no phone, so none is written.

   No password and no hash goes into the file: the importer refuses one. Legacy hashes are Werkzeug's, the
   sign-in service checks Argon2id only; each new person sets a password from the invitation (or with "Forgot
   password"), and a person it already knows keeps the password they have there.

   `org.id` is the organisation reference: the id this tool derives from the organisation's name (stable
   between runs), or the sign-in service's own id when an admin confirmed that the organisation already
   exists there (file 4). A confirmed one also goes out under the name and kind it has THERE: the importer
   refuses the whole file when an id comes with another name.

2. MAP (written by the importer, read here with `--map`): its receipt (`--receipt-out`), ids only:

       {"users": [{"ref": "<legacy account id>", "sub": "<id>" | null, "existing": false, "org_id": "<id>"}],
        "organisations": [{"ref": "<organisation reference>", "org_id": "<id>", "existing": false}]}

   Also accepted: `"users": {"<ref or email>": "<sub>"}` with `"organisations": {"<ref>": "<org_id>"}`, and the
   importer's plain `{"<email>": "<sub>"}` (`--map-out`), where every organisation keeps the id it was sent with.
   A person is looked up by `ref`, then by lower-cased email. `existing: true` marks people and organisations
   the sign-in service already had (counted in the report, never listed). `sub: null` is a person whose sign-up
   there is not finished: missing, so the conversion stops until somebody approved or removed it.

3. LISTING of what the sign-in service already holds (optional, `--suite-listing`), for the dry-run reports:

       {"users": [{"email": "..."}], "organisations": [{"id": "...", "name": "...", "kind": "client"}]}

4. ORGANISATION MATCHES (`org-matches.local.json`, written by the dry run, edited by an admin, read back with
   `--org-matches`): organisation names only, no people.

       {"matches": [{"ref": "<organisation reference>", "name": "...",
                     "candidates": [{"id": "...", "name": "...", "kind": "..."}], "use": null}]}

   The admin sets `use` to a candidate's id to confirm that it is the same organisation. The staff
   organisation is offered every staff organisation there is, whatever its name (names are unique there, and
   "CIMH" may be taken by a client organisation). A candidate of the other kind is refused.

5. ASSIGNMENTS (`--assign`): an organisation for each customer the legacy data gives none.

       {"assign": {"<legacy account id>": "<organisation name>"}}

6. DECISIONS about single people (`--people`), by an admin:

       {"people": {"<legacy account id>": "disable" | "leave-out"}}

   `disable`: imported, but disabled (no roles for a person the sign-in service already knows, no mail): for
   somebody who must not get in any more but whose requests need their owner. `leave-out`: not imported; refused
   for an account that requests, units or history name. The legacy data has no "disabled" of its own.

Without a decision: an account whose address was never confirmed (`emailconfirmed` false) is left out, or
imported disabled and unconfirmed when requests, units or history name it. Of several accounts with one address
(capitals and spaces aside) one is kept, a confirmed one first, then one with requests, then the oldest; the
others' requests, carts and history go to it. When their roles differ the import file is not written until
`--people` leaves the wrong one out.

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
DISABLE, LEAVE_OUT = "disable", "leave-out"
# The fields of a legacy account that the conversion knows; others are reported by name, so that one that means
# "blocked" is not overlooked.
LEGACY_FIELDS = frozenset(
    {
        *("_id", "id", "email", "password", "firstname", "lastname", "role", "department", "image", "cart"),
        *("emailconfirmed", "registered", "timestamp", "address"),
        *("site", "sitename", "location", "locationname", "shelf", "shelfnumber"),
    }
)
# The importer refuses the whole file for one bad value: its limits, checked here so that the id is named.
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s.]+(\.[^@\s.]+)+$")
EMAIL_MAX, TEXT_MAX, ORG_NAME_MAX = 254, 100, 200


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
    # organisation reference -> {"id", "name", "kind"} as the sign-in service has the confirmed one
    confirmed_as: dict[str, dict[str, Any]] = field(default_factory=dict)
    decisions: dict[str, str] = field(default_factory=dict)  # legacy account id -> DISABLE or LEAVE_OUT
    referenced: set[str] = field(default_factory=set)  # legacy account ids that requests, units or history name
    problems: list[str] = field(default_factory=list)  # found while converting the accounts (ids only)
    people: dict[str, Any] = field(default_factory=dict)  # the report's section about people (ids and counts)

    @classmethod
    def load(
        cls, assign: Path | None, matches: Path | None, listing: Path | None, people: Path | None = None
    ) -> SuiteInputs:
        a = _read(assign).get("assign") or {}
        m = _read(matches).get("matches") or []
        lst = _read(listing)
        decisions = {str(k): v for k, v in (_read(people).get("people") or {}).items()}
        if wrong := sorted(k for k, v in decisions.items() if v not in (DISABLE, LEAVE_OUT)):
            raise SuiteMigrationError(
                f"--people: the decision must be {DISABLE} or {LEAVE_OUT}", ["accounts: " + ", ".join(wrong)]
            )
        known = {str(o["id"]): o for o in lst.get("organisations") or [] if o.get("id") and o.get("name")}
        return cls(
            decisions=decisions,
            confirmed_as={
                str(x["ref"]): found
                for x in m
                if x.get("use")
                and (
                    found := next((c for c in x.get("candidates") or [] if c.get("id") == x["use"]), None)
                    or known.get(str(x["use"]))
                )
            },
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


def truthy(value: Any) -> bool:
    """A legacy flag, whatever type it was stored as."""
    return str(value).strip().lower() in ("true", "1", "yes", "y")


def confirmed_address(account: dict[str, Any]) -> bool:
    """False only where the legacy record says so; a record without the field is counted in the report."""
    return "emailconfirmed" not in account or truthy(account["emailconfirmed"])


def referenced_accounts(
    orders: list[dict[str, Any]],
    storage: list[dict[str, Any]],
    history: list[dict[str, Any]],
    misc: list[dict[str, Any]],
) -> set[str]:
    """Every legacy account id that something other than the account itself names."""
    out = {o.get("customer") for o in orders} | {h.get("user") for h in history}
    for s in storage:
        out |= {s.get("stowby"), s.get("pickedby")}
    for o in orders:
        for part in ("cart", "ncicart"):
            for line in o.get(part) or []:
                out |= {p.get("pickedby") for p in line.get("picked") or [] if isinstance(p, dict)}
    for m in misc:
        if m.get("id") == "emails":
            for members in m.values():
                if isinstance(members, list):
                    out |= {x.get("account") for x in members if isinstance(x, dict)}
    return {str(x) for x in out if x}


def choose_accounts(
    accounts: list[dict[str, Any]], active_ids: set[str], inputs: SuiteInputs
) -> tuple[dict[str, str], dict[str, str]]:
    """Which legacy accounts go across: ({legacy id: kept id} for every account that does, itself or folded into
    another with the same address; {kept id: why it is disabled}). Fills `inputs.people` and `inputs.problems`.

    The address is compared without regard to capitals and surrounding spaces, as the sign-in service does."""
    ids = {a["id"] for a in accounts}
    for ref in sorted(set(inputs.decisions) - ids):
        inputs.problems.append(f"account {ref}: --people names it, the export does not have it")
    left_out: list[str] = []
    by_email: dict[str, list[dict[str, Any]]] = {}
    for a in accounts:
        if inputs.decisions.get(a["id"]) == LEAVE_OUT:
            left_out.append(a["id"])
        else:
            by_email.setdefault(a["email"].strip().lower(), []).append(a)
    kept_of: dict[str, str] = {}
    disabled: dict[str, str] = {}
    never: list[str] = []
    differ: list[str] = []
    folded = 0
    for group in by_email.values():
        # Asked to be shut is asked for the person: it holds for the address, whichever account is kept.
        shut = any(inputs.decisions.get(a["id"]) == DISABLE for a in group)
        proven = [a for a in group if confirmed_address(a)]
        if not proven and not any(a["id"] in inputs.referenced for a in group):
            never += [a["id"] for a in group]
            continue
        # An address somebody typed but never proved gives no roles to the one who did prove it.
        if len({a["role"] for a in proven or group}) > 1:
            differ.append(" and ".join(sorted(f"{a['id']} ({a['role']})" for a in proven or group)))
        first = min(proven or group, key=lambda a: (a["id"] not in active_ids, a.get("timestamp") or 0))
        kept_of.update({a["id"]: first["id"] for a in group})
        folded += len(group) - 1
        if shut:
            disabled[first["id"]] = "decided"
        elif not proven:
            disabled[first["id"]] = "never confirmed"
    for ref in sorted(set(left_out) & inputs.referenced):
        inputs.problems.append(f"account {ref}: requests, units or history name it: use {DISABLE}, not {LEAVE_OUT}")
    for pair in sorted(differ):
        inputs.problems.append(f"accounts {pair}: one address, two roles: leave the wrong one out with --people")
    unknown = Counter(k for a in accounts for k in a if k not in LEGACY_FIELDS)
    inputs.people = {
        "neverConfirmedLeftOut": sorted(never),
        "neverConfirmedImportedDisabled": sorted(k for k, why in disabled.items() if why == "never confirmed"),
        "confirmationNotStated": sum("emailconfirmed" not in a for a in accounts),
        "decidedDisabled": sorted(k for k, why in disabled.items() if why == "decided"),
        "decidedLeftOut": sorted(left_out),
        "foldedIntoAnotherWithTheAddress": folded,
        "sameAddressTwoRoles": len(differ),
        "legacyFieldsNotKnown": dict(sorted(unknown.items())),
    }
    return kept_of, disabled


# ------------------------------------------------------------------------------------------- import file
def bad_values(a: dict[str, Any]) -> list[str]:
    """What the importer would refuse in this account's own details (names of fields, never the values)."""
    out = []
    if len(a["email"]) > EMAIL_MAX or not EMAIL_RE.match(a["email"]):
        out.append("email")
    if not f"{a['firstname']}{a['lastname']}".strip():
        out.append("name")
    for name in ("firstname", "lastname", "department"):
        text = " ".join((a.get(name) or "").split())
        if len(text) > TEXT_MAX or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            out.append(name)
    return out


def build_import(
    accounts: list[dict[str, Any]], organisations: list[dict[str, Any]], inputs: SuiteInputs
) -> dict[str, Any]:
    """The import file from the converted accounts (still under their legacy ids).

    Refuses what the importer would refuse, so it is found here: a person without an organisation, a staff
    role in a client organisation, a client (and nothing else) in the staff organisation.
    """
    orgs = {o["id"]: o for o in organisations}
    problems: list[str] = list(inputs.problems)
    users = []
    sent_as: dict[str, dict[str, Any]] = {}
    for ref in sorted({a.get("organisationId") for a in accounts} & set(orgs)):
        there = inputs.confirmed_as.get(ref)
        sent_as[ref] = {
            "id": inputs.confirmed.get(ref, ref),
            "name": there["name"] if there else orgs[ref]["name"],
            "kind": org_kind(ref),
        }
        if ref in inputs.confirmed and there is None and (inputs.has_listing or inputs.confirmed_as):
            problems.append(f"organisation {ref}: the id confirmed for it is not in the listing")
        if there and there.get("kind") and there["kind"] != org_kind(ref):
            problems.append(f"organisation {ref}: confirmed as one of kind {there['kind']}, it must be {org_kind(ref)}")
        if len(sent_as[ref]["name"]) > ORG_NAME_MAX:
            problems.append(f"organisation {ref}: name longer than {ORG_NAME_MAX} characters")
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
        if bad := bad_values(a):
            problems.append(f"account {a['id']}: not usable: {', '.join(bad)}")
        disabled = a.get("status") == "SUSPENDED"
        # Only what there is: a missing field and an empty one are the same to the importer.
        details = {f: a[f] for f in PROFILE_FIELDS if a.get(f)}
        if disabled and not (a.get("suite") or {}).get("emailVerified", True):
            details["email_verified"] = False
        users.append(
            {
                "ref": a["id"],
                "email": a["email"],
                "name": f"{a['firstname']} {a['lastname']}".strip(),
                "given_name": a["firstname"],
                "family_name": a["lastname"],
                "roles": roles,
                "org": sent_as[ref],
                "status": "disabled" if disabled else "active",
                **details,
            }
        )
    if problems:
        raise SuiteMigrationError(f"the import file was not written: {len(problems)} problem(s)", problems)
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
        kind = org_kind(o["id"])
        if o["id"] == staff_org_ref():
            found = {c["id"]: c for cs in listed.values() for c in cs if c["kind"] == STAFF}
        else:
            if o["name"] == CIMH_CLIENTS_NAME:
                names.append(STAFF_ORG_NAME)  # a client organisation of the institute's name is the same one
            found = {c["id"]: c for n in names for c in listed.get(match_key(n), []) if c["kind"] in (kind, None)}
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
        "people": inputs.people,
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
        self.org_of: dict[str, str] = {}  # legacy id -> the organisation the person is in at the sign-in service
        # The importer's plain `{"<email>": "<sub>"}`: it keeps the organisation ids it is given.
        self.same_org_ids = bool(raw) and not {"users", "organisations"} & set(raw)
        if self.same_org_ids:
            raw = {"users": raw}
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
            if u.get("ref") and u.get("org_id"):
                self.org_of[str(u["ref"])] = str(u["org_id"])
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
        if target is None and idmap.same_org_ids:
            target = sent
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
    # The importer never moves a person. Their requests are filed under the organisation the requests name, their
    # token carries the other one: colleagues there do not see those requests until an admin has settled it.
    elsewhere = sorted(
        a["id"]
        for a in accounts
        if idmap.org_of.get(a["id"], "") not in ("", org_ids.get(str(a.get("organisationId"))))
    )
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
        "peopleInAnotherOrganisationThere": elsewhere,
    }
