"""`legacy_to_v2.py --mode suite`: import file, map, STOP on a missing account, dry-run reports; and the default
mode unchanged. The export is synthetic (made-up people, example.org addresses)."""

from __future__ import annotations

import json
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from bson import json_util
from bson.decimal128 import Decimal128

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "migrate"))
import legacy_to_v2
import suite_accounts

from catalog_svc.schemas import SCHEMAS as CATALOG
from identity_svc.schemas import SCHEMAS as IDENTITY
from identity_svc.sessions import Directory
from inventory_svc.schemas import SCHEMAS as INVENTORY
from order_svc.schemas import SCHEMAS as ORDER

ADDRESS = {"firstname": "Test", "lastname": "Person", "email": "a@example.org", "address": "1 Sample Road"}


def account(ref: str, email: str, role: str = "user", **more: Any) -> dict[str, Any]:
    return {
        "id": ref,
        "email": email,
        "password": ":".join(("legacy", "hash", ref)),
        "firstname": "Test",
        "lastname": f"Person {ref}",
        "role": role,
        "timestamp": 1700000000 + len(ref),
        **more,
    }


def order(oid: str, customer: str, organisation: str, **more: Any) -> dict[str, Any]:
    place = {**ADDRESS, "organization": organisation, "country": "Barbados"}
    return {
        "id": oid,
        "customer": customer,
        "ordered": "2025-03-01",
        "firstname": "Test",
        "lastname": "Person",
        "shipto": place,
        "billedto": place,
        "cart": [{"id": "MET1", "count": 2, "picked": [{"barcode": "MET1_aa", "pickedby": "S1"}]}],
        **more,
    }


def export(tmp_path: Path, *, accounts: list[dict[str, Any]] | None = None) -> Path:
    src = tmp_path / "export"
    src.mkdir()
    data = {
        "accounts": accounts
        or [
            account("U1", "one@example.org", cart=[{"id": "MET1", "count": 1}]),
            account("U2", "two@example.org"),  # no request: no organisation
            account("U3", "three@cimh.edu.bb"),  # institute customer
            account("U4", "One@Example.org", cart=[{"id": "MET1", "count": 3}]),  # duplicate of U1, dropped
            account("S1", "staff@cimh.edu.bb", "staff", shelf="SH1", site="A", location="B"),
            account("A1", "admin@example.org", "admin"),
        ],
        "orders": [
            order("ORDa", "U1", "Example Met Office"),
            order("ORDb", "A1", "Somewhere Else Ltd", billedto={**ADDRESS, "organization": "Billing Only Org"}),
        ],
        "product": [{"id": "MET1", "name": "Sensor", "type": "MET", "sellable": "yes", "number": 1, "cost": "5"}],
        "storage": [
            {
                "barcode": "MET1_aa",
                "product": "MET1",
                "stowed": False,
                "picked": True,
                "stowby": "S1",
                "pickedby": "S1",
                "images": [],
            },
            {"barcode": "MET1_bb", "product": "MET1", "stowed": True, "picked": False, "stowby": "GONE9", "images": []},
        ],
        "history": [
            {"id": "MET1_aa", "user": "S1", "operation": "stow", "date": "2025-01-01"},
            {"id": "MET1_bb", "user": "GONE9", "operation": "stow", "date": "2025-01-02"},
        ],
        "misc": [{"id": "emails", "order": [{"account": "S1"}], "registration": [{"account": "A1"}]}],
    }
    for name, docs in data.items():
        (src / f"inventory.{name}.json").write_text(json_util.dumps(docs), encoding="utf-8")
    return src


def write(path: Path, data: Any) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def read(dst: Path, name: str) -> Any:
    return json_util.loads((dst / name).read_text(encoding="utf-8"))


ASSIGN = {"assign": {"U2": "Example Met Office"}}


def plan(tmp_path: Path, src: Path, *extra: str) -> tuple[int, Path]:
    dst = tmp_path / "out"
    assign = write(tmp_path / "assign.json", ASSIGN)
    return legacy_to_v2.main([str(src), str(dst), "--mode", "suite", "--assign", str(assign), *extra]), dst


def make_map(dst: Path, tmp_path: Path, *, leave_out: str | None = None) -> tuple[Path, dict[str, str], dict[str, str]]:
    """What the importer would answer for the import file: new ids (UUIDs) for people and organisations."""
    users = read(dst, suite_accounts.IMPORT_FILE)["users"]
    subs = {u["ref"]: str(uuid.uuid5(uuid.NAMESPACE_DNS, u["ref"])) for u in users if u["ref"] != leave_out}
    orgs = {u["org"]["id"]: str(uuid.uuid5(uuid.NAMESPACE_DNS, u["org"]["id"])) for u in users}
    body = {
        "users": [{"ref": r, "sub": s, "existing": r == "A1"} for r, s in subs.items()],
        "organisations": [{"ref": r, "org_id": o} for r, o in orgs.items()],
    }
    return write(tmp_path / "map.json", body), subs, orgs


# ------------------------------------------------------------------------------------------- default mode
def test_default_mode_is_unchanged(tmp_path: Path) -> None:
    src, dst = export(tmp_path), tmp_path / "out"
    assert legacy_to_v2.main([str(src), str(dst)]) == 0
    accounts = {a["id"]: a for a in read(dst, "accounts.json")}
    assert set(accounts) == {"U1", "U2", "U3", "S1", "A1"}  # legacy ids, duplicate dropped
    assert all(a["legacyPasswordHash"] and a["passwordHash"] == "" and "suite" not in a for a in accounts.values())
    orgs = read(dst, "organisations.json")
    assert all(o["id"].startswith("ORG") and len(o["id"]) == 29 for o in orgs)
    assert suite_accounts.CIMH_CLIENTS_NAME not in {o["name"] for o in orgs}
    assert accounts["U3"]["organisationId"] == accounts["S1"]["organisationId"]
    assert not (dst / suite_accounts.IMPORT_FILE).exists()
    assert "suite" not in json.loads((dst / "report.json").read_text(encoding="utf-8"))
    assert {o["customer"] for o in read(dst, "orders.json")} == {"U1", "U4", "A1"}


def test_suite_options_need_suite_mode(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        legacy_to_v2.main([str(export(tmp_path)), str(tmp_path / "out"), "--map", "map.json"])


# ------------------------------------------------------------------------------------------------ dry run
def test_dry_run_lists_customers_without_an_organisation(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src, dst = export(tmp_path), tmp_path / "out"
    assert legacy_to_v2.main([str(src), str(dst), "--mode", "suite"]) == 1
    rep = json.loads((dst / "report.json").read_text(encoding="utf-8"))
    assert rep["suite"]["assign"] == ["U2"]
    assert rep["suite"]["importFile"] is None
    assert not (dst / suite_accounts.IMPORT_FILE).exists()
    assert not (dst / "accounts.json").exists()  # the collections need the map
    out = capsys.readouterr()
    assert "example.org" not in out.out + out.err
    assert "Person" not in out.out + out.err


def test_import_file(tmp_path: Path) -> None:
    code, dst = plan(tmp_path, export(tmp_path))
    assert code == 0
    doc = read(dst, suite_accounts.IMPORT_FILE)
    assert doc["format"] == suite_accounts.IMPORT_FORMAT
    users = {u["ref"]: u for u in doc["users"]}
    assert set(users) == {"U1", "U2", "U3", "S1", "A1"}
    assert users["U1"]["roles"] == {"stores": ["client"]}
    assert users["S1"]["roles"] == {"sia": ["sales_staff", "storekeeper", "inventory_manager"]}
    # An admin who placed a request keeps the shop as well.
    assert users["A1"]["roles"] == {
        "sia": ["sales_staff", "storekeeper", "inventory_manager", "sia_admin"],
        "stores": ["client"],
    }
    assert users["U1"]["email"] == "one@example.org"
    assert users["U1"]["status"] == "active"
    # Country, department and phone are handed over here, and only here (the sign-in service keeps them), beside
    # the name: the importer reads them there and ignores an object of their own.
    assert users["U1"]["country"] == "BB"
    assert all("profile" not in u for u in users.values())
    assert not [u["ref"] for u in users.values() if "department" in u or "phone" in u]  # none given: not there
    assert (users["U1"]["given_name"], users["U1"]["family_name"]) == ("Test", "Person U1")
    assert users["U1"]["org"] == users["U2"]["org"]  # assigned to the same organisation by name
    assert users["U1"]["org"]["kind"] == "client"
    assert users["U1"]["org"]["name"] == "Example Met Office"
    assert (
        users["S1"]["org"]
        == users["A1"]["org"]
        == {
            "id": suite_accounts.staff_org_ref(),
            "name": "CIMH",
            "kind": "staff",
        }
    )
    assert users["U3"]["org"]["kind"] == "client"
    assert users["U3"]["org"]["name"] == suite_accounts.CIMH_CLIENTS_NAME
    # The organisation reference is the same on every run.
    first = {u["ref"]: u["org"]["id"] for u in doc["users"]}
    (tmp_path / "again").mkdir()
    assert plan(tmp_path, export(tmp_path / "again"))[0] == 0
    assert {u["ref"]: u["org"]["id"] for u in read(dst, suite_accounts.IMPORT_FILE)["users"]} == first


def test_overlap_and_name_matches_then_a_confirmed_match(tmp_path: Path) -> None:
    src = export(tmp_path)
    listing = write(
        tmp_path / "listing.json",
        {
            "users": [{"email": "ADMIN@example.org"}, {"email": "nobody@example.org"}],
            "organisations": [
                {"id": "9f0c1d5e-0000-4000-8000-000000000001", "name": "EXAMPLE  Met-Office", "kind": "client"}
            ],
        },
    )
    code, dst = plan(tmp_path, src, "--suite-listing", str(listing))
    assert code == 0
    rep = json.loads((dst / "report.json").read_text(encoding="utf-8"))["suite"]
    assert rep["overlap"] == {"listingGiven": True, "accountsAlreadyThere": 1, "byRole": {"admin": 1}}
    assert rep["organisationNameMatches"] == {
        "found": 1,
        "confirmed": 0,
        "toConfirm": 1,
        "file": suite_accounts.MATCHES_FILE,
    }
    assert "example.org" not in json.dumps(rep)
    matches = read(dst, suite_accounts.MATCHES_FILE)["matches"]
    assert [(m["name"], m["use"]) for m in matches] == [("Example Met Office", None)]
    assert matches[0]["candidates"][0]["id"] == "9f0c1d5e-0000-4000-8000-000000000001"
    assert set(matches[0]) == {"ref", "name", "candidates", "use"}  # organisation names only, no people

    # The admin confirms it: the import file and the data then carry the sign-in service's existing id.
    matches[0]["use"] = matches[0]["candidates"][0]["id"]
    confirmed = write(tmp_path / "confirmed.json", {"matches": matches})
    code, dst = plan(tmp_path, src, "--suite-listing", str(listing), "--org-matches", str(confirmed))
    assert code == 0
    users = {u["ref"]: u for u in read(dst, suite_accounts.IMPORT_FILE)["users"]}
    # Under the name it has there: the importer refuses the file when an id comes with another name.
    assert users["U1"]["org"] == {
        "id": "9f0c1d5e-0000-4000-8000-000000000001",
        "name": "EXAMPLE  Met-Office",
        "kind": "client",
    }
    assert read(dst, suite_accounts.MATCHES_FILE)["matches"][0]["use"] == matches[0]["use"]
    map_file, subs, _ = make_map(dst, tmp_path)
    body = json.loads(map_file.read_text(encoding="utf-8"))
    body["organisations"] = [o for o in body["organisations"] if not o["ref"].startswith("9f0c")]
    write(map_file, body)  # an importer that says nothing about an id it was given still works
    code, dst = plan(tmp_path, src, "--org-matches", str(confirmed), "--map", str(map_file))
    assert code == 0
    accounts = {a["id"]: a for a in read(dst, "accounts.json")}
    assert accounts[subs["U1"]]["organisationId"] == "9f0c1d5e-0000-4000-8000-000000000001"


def test_import_refuses_what_the_importer_would_refuse() -> None:
    staff_org = {"id": suite_accounts.staff_org_ref(), "name": "CIMH"}
    other = {"id": suite_accounts.org_ref("x"), "name": "X"}
    base = {"email": "p@example.org", "firstname": "T", "lastname": "P"}
    people = [
        {**base, "id": "P1", "organisationId": None, "suite": {"roles": {"stores": ["client"]}}},
        {**base, "id": "P2", "organisationId": other["id"], "suite": {"roles": {"sia": ["storekeeper"]}}},
        {**base, "id": "P3", "organisationId": staff_org["id"], "suite": {"roles": {"stores": ["client"]}}},
    ]
    with pytest.raises(suite_accounts.SuiteMigrationError) as exc:
        suite_accounts.build_import(people, [staff_org, other], suite_accounts.SuiteInputs())
    assert len(exc.value.lines) == 3
    assert "example.org" not in " ".join(exc.value.lines)


# --------------------------------------------------------------------------------------------- with the map
def converted(tmp_path: Path) -> tuple[Path, dict[str, str], dict[str, str]]:
    src = export(tmp_path)
    code, dst = plan(tmp_path, src)
    assert code == 0
    map_file, subs, orgs = make_map(dst, tmp_path)
    code, dst = plan(tmp_path, src, "--map", str(map_file))
    assert code == 0
    return dst, subs, orgs


def test_every_account_and_organisation_id_is_the_maps(tmp_path: Path) -> None:
    dst, subs, orgs = converted(tmp_path)
    accounts = {a["id"]: a for a in read(dst, "accounts.json")}
    assert set(accounts) == set(subs.values())
    for a in accounts.values():
        assert not {"passwordHash", "legacyPasswordHash", "failedLogins"} & set(a)
        assert not set(suite_accounts.PROFILE_FIELDS) & set(a)
        assert a["organisationId"] in orgs.values()
        assert a["mfa"] == {"enabled": False}
        assert a["status"] == "ACTIVE"
        # The role the session service would derive from the same roles: a sign-in changes nothing.
        assert Directory.role_of(a["suite"]["roles"]) == a["role"]
    organisations = read(dst, "organisations.json")
    assert {o["id"] for o in organisations} == set(orgs.values())  # "Billing Only Org" has no member: left out
    assert all(o["nameKnown"] is True and o["source"] == "migration" for o in organisations)

    lists = next(m for m in read(dst, "misc.json") if m["kind"] == "emailLists")
    assert lists["order"][0]["accountId"] == subs["S1"]
    assert lists["registration"][0]["accountId"] == subs["A1"]
    units = {u["barcode"]: u for u in read(dst, "storage.json")}
    assert units["MET1_aa"]["stowby"] == units["MET1_aa"]["pickedby"] == subs["S1"]
    assert units["MET1_bb"]["stowby"] == "GONE9"  # not an account of the export: kept, counted
    history = read(dst, "history.json")
    assert [(h["user"], h["accountId"]) for h in history] == [(subs["S1"], subs["S1"]), ("GONE9", "GONE9")]
    orders = read(dst, "orders.json")
    requests = {o["id"]: o for o in orders if o["status"] != "CART"}
    assert requests["ORDa"]["customer"] == subs["U1"]
    assert requests["ORDb"]["customer"] == subs["A1"]
    assert requests["ORDa"]["organisationId"] == accounts[subs["U1"]]["organisationId"]
    assert requests["ORDa"]["organisationName"] == "Example Met Office"
    assert requests["ORDa"]["lines"][0]["picked"][0]["pickedby"] == subs["S1"]
    assert requests["ORDa"]["history"][0]["by"]["id"] == "svc:migrate"
    # The duplicate account's cart went to the kept account, which already had one.
    assert [o["customer"] for o in orders if o["status"] == "CART"] == [subs["U1"]]

    rep = json.loads((dst / "report.json").read_text(encoding="utf-8"))
    assert rep["suite"]["unknownAccountReferences"] == {"history.accountId": 1, "history.user": 1, "storage.stowby": 1}
    assert rep["suite"]["map"] == {
        "accounts": 5,
        "organisations": 3,
        "organisationsMerged": 0,
        "organisationsWithoutMembersLeftOut": 2,
        "peopleAlreadyThere": 1,
        "organisationsAlreadyThere": 0,
        "peopleInAnotherOrganisationThere": [],
    }
    legacy_ids = {"U1", "U2", "U3", "U4", "S1", "A1"}
    for name in ("accounts", "orders", "storage", "history", "misc"):
        text = (dst / f"{name}.json").read_text(encoding="utf-8")
        assert not [i for i in legacy_ids if f'"{i}"' in text], name


def test_stops_when_an_account_is_missing_from_the_map(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = export(tmp_path)
    code, dst = plan(tmp_path, src)
    assert code == 0
    map_file, _, _ = make_map(dst, tmp_path, leave_out="S1")
    out = tmp_path / "stopped"
    assign = write(tmp_path / "assign.json", ASSIGN)
    args = [str(src), str(out), "--mode", "suite", "--assign", str(assign), "--map", str(map_file)]
    assert legacy_to_v2.main(args) == 3
    assert not out.exists()  # nothing written
    err = capsys.readouterr().err
    assert "STOPPED" in err
    assert "S1" in err
    assert "accounts.id: 1" in err
    assert "storage.stowby: 1" in err
    assert "example.org" not in err
    assert "cimh.edu.bb" not in err


def test_map_by_email_and_duplicate_subs(tmp_path: Path) -> None:
    by_email = suite_accounts.IdMap({"users": {"One@Example.org": "sub-1"}, "organisations": {"ORGX": "org-1"}})
    assert by_email.sub("U1", "one@example.org") == "sub-1"
    assert by_email.sub("U9", "x@example.org") is None
    assert by_email.orgs == {"ORGX": "org-1"}

    src = export(tmp_path)
    _code, dst = plan(tmp_path, src)
    map_file, _, _ = make_map(dst, tmp_path)
    body = json.loads(map_file.read_text(encoding="utf-8"))
    body["users"][1]["sub"] = body["users"][0]["sub"]
    assert plan(tmp_path, src, "--map", str(write(map_file, body)))[0] == 3


def test_confirmed_organisations_on_one_id_become_one_record() -> None:
    def org(name: str) -> dict[str, Any]:
        ref = suite_accounts.org_ref(name.lower())
        return {"id": ref, "name": name, "aliases": [], "emailDomains": []}

    a, b = org("Met Office"), org("The Met Office")
    acc = [
        {"id": "U1", "email": "a@example.org", "organisationId": a["id"]},
        {"id": "U2", "email": "b@example.org", "organisationId": b["id"]},
    ]
    cols: dict[str, list[dict[str, Any]]] = {
        "accounts": acc,
        "organisations": [a, b],
        "misc": [],
        "storage": [],
        "history": [],
        "orders": [],
    }
    inputs = suite_accounts.SuiteInputs(confirmed={a["id"]: "org-7", b["id"]: "org-7"})
    rep: dict[str, Any] = {"suite": {}, "review": []}
    idmap = suite_accounts.IdMap({"users": {"U1": "s1", "U2": "s2"}})
    suite_accounts.apply_map(cols, idmap, {"U1": "U1", "U2": "U2"}, inputs, rep)
    assert [(o["id"], o["aliases"]) for o in cols["organisations"]] == [("org-7", ["The Met Office"])] or [
        (o["id"], o["aliases"]) for o in cols["organisations"]
    ] == [("org-7", ["Met Office"])]
    assert {x["organisationId"] for x in acc} == {"org-7"}
    assert rep["suite"]["map"]["organisationsMerged"] == 1


# ------------------------------------------------------------------ who goes across, and as what
def people(tmp_path: Path, accounts: list[dict[str, Any]], *extra: str) -> tuple[int, dict[str, Any], dict[str, Any]]:
    """A dry run over made-up accounts: (exit code, the import file's users by ref, the report's suite section)."""
    src = export(tmp_path, accounts=accounts)
    assign = write(tmp_path / "assign.json", {"assign": {a["id"]: "Example Met Office" for a in accounts}})
    dst = tmp_path / "out"
    code = legacy_to_v2.main([str(src), str(dst), "--mode", "suite", "--assign", str(assign), *extra])
    if code == 3:
        return code, {}, {}
    users = {u["ref"]: u for u in read(dst, suite_accounts.IMPORT_FILE)["users"]}
    return code, users, json.loads((dst / "report.json").read_text(encoding="utf-8"))["suite"]


STAFF = [account("S1", "staff@cimh.edu.bb", "staff"), account("A1", "admin@example.org", "admin")]


def test_never_confirmed_accounts(tmp_path: Path) -> None:
    code, users, rep = people(
        tmp_path,
        [
            account("U1", "one@example.org", emailconfirmed=False, cart=[{"id": "MET1", "count": 1}]),  # has a request
            account("U2", "two@example.org", emailconfirmed=False),  # nothing names it
            account("U3", "three@example.org", emailconfirmed=True),
            account("U5", "THREE@example.org ", emailconfirmed=False),  # somebody typed U3's address
            *STAFF,
        ],
    )
    assert code == 0
    assert set(users) == {"U1", "U3", "S1", "A1"}
    assert (users["U1"]["status"], users["U1"]["email_verified"]) == ("disabled", False)
    assert users["U3"]["status"] == "active"
    assert "email_verified" not in users["U3"]
    assert rep["people"]["neverConfirmedLeftOut"] == ["U2"]
    assert rep["people"]["neverConfirmedImportedDisabled"] == ["U1"]
    assert rep["people"]["foldedIntoAnotherWithTheAddress"] == 1
    assert rep["people"]["confirmationNotStated"] == 2


@pytest.mark.parametrize("value", [False, 0, "", None, "false", "no"])
def test_every_way_to_say_not_confirmed(value: Any) -> None:
    assert not suite_accounts.confirmed_address({"emailconfirmed": value})
    assert suite_accounts.confirmed_address({"emailconfirmed": True})
    assert suite_accounts.confirmed_address({})


def test_decisions_disable_and_leave_out(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    accounts = [account("U1", "one@example.org"), account("T1", "test@example.org"), *STAFF]
    decide = write(tmp_path / "people.json", {"people": {"U1": "disable", "T1": "leave-out"}})
    code, users, rep = people(tmp_path, accounts, "--people", str(decide))
    assert code == 0
    assert set(users) == {"U1", "S1", "A1"}
    assert users["U1"]["status"] == "disabled"
    assert "email_verified" not in users["U1"]  # the address was confirmed
    assert (rep["people"]["decidedDisabled"], rep["people"]["decidedLeftOut"]) == (["U1"], ["T1"])
    # Leaving out somebody a request names would leave the request without its owner.
    (tmp_path / "b").mkdir()
    write(decide, {"people": {"U1": "leave-out", "NOBODY": "disable"}})
    assert people(tmp_path / "b", accounts, "--people", str(decide))[0] == 3
    err = capsys.readouterr().err
    assert "account U1: requests, units or history name it" in err
    assert "account NOBODY: --people names it" in err
    write(decide, {"people": {"U1": "delete"}})
    assert legacy_to_v2.main([str(tmp_path), str(tmp_path / "x"), "--mode", "suite", "--people", str(decide)]) == 3


def test_one_address_two_accounts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The kept account takes the other's requests with their organisation; two roles need a decision."""
    accounts = [
        account("U1", "one@example.org"),  # has a request
        account("U4", " One@Example.org"),
        account("U6", "ONE@example.org", "staff"),
        *STAFF,
    ]
    assert people(tmp_path, accounts)[0] == 3
    err = capsys.readouterr().err
    assert "accounts U1 (user) and U4 (user) and U6 (staff): one address, two roles" in err
    assert "example.org" not in err.lower()
    (tmp_path / "b").mkdir()
    decide = write(tmp_path / "people.json", {"people": {"U6": "leave-out"}})
    code, users, rep = people(tmp_path / "b", accounts, "--people", str(decide))
    assert code == 0
    assert set(users) == {"U1", "S1", "A1"}
    assert users["U1"]["roles"] == {"stores": ["client"]}
    assert rep["people"]["foldedIntoAnotherWithTheAddress"] == 1


def test_a_folded_accounts_request_keeps_its_owner_and_organisation(tmp_path: Path) -> None:
    src = export(tmp_path)
    orders = [order("ORDa", "U1", "Example Met Office"), order("ORDc", "U4", "Later Org", ordered="2025-06-01")]
    (src / "inventory.orders.json").write_text(json_util.dumps(orders), encoding="utf-8")
    code, dst = plan(tmp_path, src)
    assert code == 0
    map_file, subs, orgs = make_map(dst, tmp_path)
    assert plan(tmp_path, src, "--map", str(map_file))[0] == 0
    later = next(o for o in read(dst, "orders.json") if o["id"] == "ORDc")
    assert later["customer"] == subs["U1"]
    assert later["organisationName"] == "Later Org"  # the latest request, whichever account made it
    assert later["organisationId"] in orgs.values()


def test_a_field_that_may_mean_blocked_is_reported(tmp_path: Path) -> None:
    _, _, rep = people(tmp_path, [account("U1", "one@example.org", blocked=True), *STAFF])
    assert rep["people"]["legacyFieldsNotKnown"] == {"blocked": 1}


def test_a_value_the_importer_would_refuse_names_the_account(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    accounts = [account("U1", "one@example"), account("U2", "two@example.org", department="x" * 101), *STAFF]
    assert people(tmp_path, accounts)[0] == 3
    err = capsys.readouterr().err
    assert "account U1: not usable: email" in err
    assert "account U2: not usable: department" in err
    assert "one@example" not in err


def test_the_staff_organisation_is_offered_every_staff_organisation(tmp_path: Path) -> None:
    """There, "CIMH" is a client organisation and the staff one has another name."""
    src = export(tmp_path)
    there = [
        {"id": "ENT1", "name": "CIMH", "kind": "client"},
        {"id": "inst-staff", "name": "CIMH staff", "kind": "staff"},
    ]
    listing = write(tmp_path / "listing.json", {"organisations": there})
    code, dst = plan(tmp_path, src, "--suite-listing", str(listing))
    assert code == 0
    matches = read(dst, suite_accounts.MATCHES_FILE)["matches"]
    assert {m["name"]: [c["id"] for c in m["candidates"]] for m in matches} == {
        "CIMH": ["inst-staff"],
        suite_accounts.CIMH_CLIENTS_NAME: ["ENT1"],
    }
    for m in matches:
        m["use"] = m["candidates"][0]["id"]
    chosen = write(tmp_path / "chosen.json", {"matches": matches})
    code, dst = plan(tmp_path, src, "--suite-listing", str(listing), "--org-matches", str(chosen))
    assert code == 0
    users = {u["ref"]: u for u in read(dst, suite_accounts.IMPORT_FILE)["users"]}
    assert users["S1"]["org"] == {"id": "inst-staff", "name": "CIMH staff", "kind": "staff"}
    assert users["U3"]["org"] == {"id": "ENT1", "name": "CIMH", "kind": "client"}
    # The other kind is refused, whoever wrote it into the file.
    next(m for m in matches if m["name"] == "CIMH")["use"] = "ENT1"
    write(chosen, {"matches": matches})
    assert plan(tmp_path, src, "--suite-listing", str(listing), "--org-matches", str(chosen))[0] == 3


def test_the_importers_plain_map_and_an_unfinished_sign_up(tmp_path: Path) -> None:
    src = export(tmp_path)
    code, dst = plan(tmp_path, src)
    assert code == 0
    users = read(dst, suite_accounts.IMPORT_FILE)["users"]
    plain = write(tmp_path / "plain.json", {u["email"]: f"sub-{u['ref']}" for u in users})
    assert plan(tmp_path, src, "--map", str(plain))[0] == 0
    accounts = {a["id"]: a for a in read(dst, "accounts.json")}
    assert set(accounts) == {f"sub-{u['ref']}" for u in users}
    assert accounts["sub-U1"]["organisationId"] == users[0]["org"]["id"]  # organisations keep the id they were sent
    unfinished = {"users": [{"ref": u["ref"], "sub": None if u["ref"] == "U1" else u["ref"] * 9} for u in users]}
    assert plan(tmp_path, src, "--map", str(write(plain, {**unfinished, "organisations": []})))[0] == 3


# ------------------------------------------------------------------------ validators accept the new ids
BSON = {
    "string": str,
    "bool": bool,
    "date": datetime,
    "object": dict,
    "array": list,
    "int": int,
    "long": int,
    "decimal": Decimal128,
    "double": float,
    "null": type(None),
}


def problems(schema: dict[str, Any], value: Any, path: str = "") -> list[str]:
    """A small `$jsonSchema` check: the keywords the services' validators use."""
    out: list[str] = []
    if "anyOf" in schema and all(problems(s, value, path) for s in schema["anyOf"]):
        out.append(f"{path}: no alternative fits")
    types = schema.get("bsonType")
    if types:
        names = [types] if isinstance(types, str) else types
        if not any(
            isinstance(value, BSON[t]) and not (t in ("int", "long") and isinstance(value, bool)) for t in names
        ):
            return [*out, f"{path}: not {names}"]
    if "enum" in schema and value not in schema["enum"]:
        out.append(f"{path}: not in the list")
    if isinstance(value, str) and len(value) < schema.get("minLength", 0):
        out.append(f"{path}: too short")
    if isinstance(value, dict):
        out += [f"{path}.{k}: missing" for k in schema.get("required", []) if k not in value]
        for k, sub in (schema.get("properties") or {}).items():
            if k in value:
                out += problems(sub, value[k], f"{path}.{k}")
    return out


def test_validators_accept_documents_keyed_by_the_sign_in_services_ids(tmp_path: Path) -> None:
    dst, subs, _ = converted(tmp_path)
    assert all(str(uuid.UUID(s)) == s for s in subs.values())  # the ids under test are UUIDs
    owners = {
        "accounts": IDENTITY,
        "organisations": IDENTITY,
        "misc": CATALOG,
        "product": CATALOG,
        "storage": INVENTORY,
        "stock": INVENTORY,
        "history": INVENTORY,
        "orders": ORDER,
    }
    for name, schemas in owners.items():
        docs = read(dst, f"{name}.json")
        assert docs, name
        for doc in docs:
            assert problems(schemas[name], doc) == [], name
    # The check itself refuses a wrong document.
    assert problems(IDENTITY["accounts"], {**read(dst, "accounts.json")[0], "id": ""})
    assert problems(IDENTITY["accounts"], {"id": "x"})


def test_validators_accept_disabled_accounts(tmp_path: Path) -> None:
    """One an admin wants shut, one whose address was never confirmed but who has a request."""
    accounts = [
        account("U1", "one@example.org", emailconfirmed=False),
        account("U2", "two@example.org"),
        account("S1", "staff@cimh.edu.bb", "staff"),
        account("A1", "admin@example.org", "admin"),
    ]
    src = export(tmp_path, accounts=accounts)
    decide = write(tmp_path / "people.json", {"people": {"U2": "disable"}})
    code, dst = plan(tmp_path, src, "--people", str(decide))
    assert code == 0
    map_file, subs, _ = make_map(dst, tmp_path)
    # Without the decisions the import file was made with, U2 would come back active.
    assert plan(tmp_path, src, "--people", str(decide), "--map", str(map_file))[0] == 0
    shut = [a for a in read(dst, "accounts.json") if a["status"] == "SUSPENDED"]
    assert {a["id"] for a in shut} == {subs["U1"], subs["U2"]}
    assert [problems(IDENTITY["accounts"], a) for a in shut] == [[], []]


def test_a_customer_naming_the_institute_is_not_put_in_the_staff_organisation(tmp_path: Path) -> None:
    src, dst = export(tmp_path), tmp_path / "out"
    assign = write(tmp_path / "assign.json", {"assign": {"U2": "cimh"}})
    assert legacy_to_v2.main([str(src), str(dst), "--mode", "suite", "--assign", str(assign)]) == 0
    users = {u["ref"]: u for u in read(dst, suite_accounts.IMPORT_FILE)["users"]}
    assert users["U2"]["org"] == users["U3"]["org"]
    assert users["U2"]["org"]["kind"] == "client"


def test_the_conversion_needs_the_assignments_the_import_was_made_with(tmp_path: Path) -> None:
    src = export(tmp_path)
    code, dst = plan(tmp_path, src)
    assert code == 0
    map_file, _, _ = make_map(dst, tmp_path)
    out = tmp_path / "no-assign"
    assert legacy_to_v2.main([str(src), str(out), "--mode", "suite", "--map", str(map_file)]) == 3
    assert not out.exists()
