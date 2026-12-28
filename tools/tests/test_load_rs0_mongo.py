"""`load_rs0.py` and `dr1.py --loaded` on a real replica set of three members with logins, the DB kit's roles and the
real schema step. No Docker: it starts the `mongod` program named in MONGOD_BIN three times, on 127.0.0.1.

    MONGOD_BIN=/usr/bin/mongod pytest tools/tests/test_load_rs0_mongo.py -m integration -o addopts=

Marked `integration`, and skipped without MONGOD_BIN. All data is made up.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import threading
import time
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pymongo import AsyncMongoClient
from pymongo.errors import OperationFailure

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "migrate"))
import after_load
import dr1
import load_rs0 as lr
import made_up_export
from local_rs0 import LocalRs0

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif("MONGOD_BIN" not in os.environ, reason="MONGOD_BIN: a mongod program"),
]
TOTAL = 1909


@pytest.fixture(scope="module")
def rs(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LocalRs0]:
    base = tmp_path_factory.mktemp("rs0")
    server = LocalRs0(base, os.environ["MONGOD_BIN"])
    try:
        server.start()
        yield server
    finally:
        server.stop()
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture(scope="module")
def src(tmp_path_factory: pytest.TempPathFactory) -> Path:
    v2 = made_up_export.made_up(tmp_path_factory.mktemp("made-up"))
    assert lr.main(["prepare", str(v2)]) == lr.OK
    return v2


@pytest.fixture(scope="module")
def logins(rs: LocalRs0, tmp_path_factory: pytest.TempPathFactory) -> Path:
    return rs.login_files(tmp_path_factory.mktemp("logins"))


@pytest.fixture
def empty(rs: LocalRs0) -> LocalRs0:
    rs.schema_step()
    rs.empty()
    return rs


def run(command: str, src: Path, logins: Path, *more: str) -> int:
    return lr.main([command, str(src), "--logins", str(logins), *more])


def counts(rs: LocalRs0) -> dict[str, int]:
    with rs.root() as c:
        return {n: c.inventory[n].count_documents({}) for n in lr.ORDER}


def hashes(rs: LocalRs0) -> dict[str, str]:
    with rs.root() as c:
        return dict(c.inventory.command("dbHash")["collections"])


def test_refused_before_the_schema_step(rs: LocalRs0, src: Path, logins: Path, capsys: Any) -> None:
    """First in the file: nothing is in the database yet, and an insert would make bare collections."""
    assert run("load", src, logins) == lr.DATABASE
    assert "the schema step has not run" in capsys.readouterr().err
    with rs.root() as c:
        assert c.inventory.list_collection_names() == []


def test_dry_run_load_again_verify_and_the_way_back(empty: LocalRs0, src: Path, logins: Path, capsys: Any) -> None:
    before = hashes(empty)
    assert run("dry-run", src, logins) == lr.OK
    assert hashes(empty) == before
    assert run("load", src, logins) == lr.OK
    assert sum(counts(empty).values()) == TOTAL
    loaded = hashes(empty)
    assert run("load", src, logins) == lr.OK
    assert "nothing to do" in capsys.readouterr().out
    assert run("verify", src, logins) == lr.OK
    assert hashes(empty) == loaded
    assert run("undo", src, logins) == lr.OK
    assert hashes(empty) == loaded  # without --write: only counts
    assert run("undo", src, logins, "--write") == lr.OK
    assert hashes(empty) == before


def test_the_kits_look_does_not_see_that_new_requests_need_the_upgrades(
    empty: LocalRs0, src: Path, logins: Path, capsys: Any
) -> None:
    """Why there is an after_load.py. It uses the login of order-svc alone."""
    assert run("load", src, logins) == lr.OK
    assert empty.schema_step("order", check_only=True)[0].endswith("nothing to change")
    with empty.root() as c:
        without = {"status": {"$ne": "CART"}, "nameKeys": {"$exists": False}}
        assert c.inventory.orders.count_documents(without) == 39
        said: list[str] = []

        async def upgrades() -> int:
            async with AsyncMongoClient(empty.url("stores-order"), tz_aware=True) as client:
                return await after_load.upgrade(client.inventory, said.append)

        assert asyncio.run(upgrades()) == 39
        assert asyncio.run(upgrades()) == 0
        assert c.inventory.orders.count_documents(without) == 0
    assert run("verify", src, logins) == lr.OK  # the release's own fields are no difference
    assert "own fields (39 documents)" in capsys.readouterr().out
    assert run("undo", src, logins, "--write") == lr.OK
    assert sum(counts(empty).values()) == 0


def dr1_rows(where: Path) -> dict[str, dict[str, str]]:
    return {r["check"]: r for r in json.loads((where / "verify.json").read_text(encoding="utf-8"))["checks"]}


def test_dr1_on_the_loaded_database_reads_only(empty: LocalRs0, src: Path, logins: Path) -> None:
    assert run("load", src, logins) == lr.OK
    before = hashes(empty)
    base = src.parent
    args = ["--v2", str(src), "--loaded", "--logins", str(logins), "--map", str(base / "map.json")]
    assert dr1.main([*args, "--legacy", str(base / "export")]) == 0
    rows = dr1_rows(src / "dr1-loaded")
    assert Counter(r["result"] for r in rows.values()) == {"PASS": len(rows) - 1, "WARN": 1}
    assert rows["staff can search requests by name"]["result"] == "WARN"
    assert dr1.main(args) == 0  # as on the server, without the export
    assert dr1_rows(src / "dr1-loaded")["against the export"]["result"] == "SKIP"
    assert hashes(empty) == before


@pytest.mark.parametrize(
    ("collection", "find", "change", "fails"),
    [
        ("orders", {"status": "SUBMITTED"}, {"customer": "ACC00000012"}, "customers and mail lists are accounts"),
        ("storage", {"picked": True}, {"pickedby": "ACC00000004"}, "no old account or organisation id is left"),
        ("storage", {"picked": True}, {"pickedby": "nobody"}, "other people are accounts or were counted as unknown"),
        ("accounts", {"role": "user"}, {"organisationId": None}, "every account has one that exists"),
        ("accounts", {"role": "user"}, {"legacyPasswordHash": "x"}, "accounts hold no password and no profile"),
        ("accounts", {"role": "user"}, {"organisationId": "STAFF"}, "no customer is in the staff organisation"),
        (
            "accounts",
            {"role": "user"},
            {"suite.roles.sia": ["sia_admin"]},
            "roles fit: SIA for staff and admins, SHOP alone for customers",
        ),
        ("accounts", {"role": "staff"}, {"id": "not-in-the-map"}, "accounts.id is an id of the map"),
        ("organisations", {}, {"name": "Renamed"}, "a request carries that organisation's name"),
        (
            "orders",
            {"status": "SUBMITTED"},
            {"organisationId": "ORGold"},
            "a request carries its customer's organisation",
        ),
    ],
)
def test_dr1_finds_a_planted_fault(
    empty: LocalRs0, src: Path, logins: Path, collection: str, find: Any, change: Any, fails: str
) -> None:
    assert run("load", src, logins) == lr.OK
    with empty.root() as c:
        if change.get("organisationId") == "STAFF":
            change = {"organisationId": c.inventory.accounts.find_one({"role": "admin"})["organisationId"]}
        if collection == "organisations":
            find = {"id": c.inventory.orders.find_one({"status": "SUBMITTED"})["organisationId"]}
        assert c.inventory[collection].update_one(find, {"$set": change}).modified_count == 1
    base = src.parent
    args = ["--v2", str(src), "--loaded", "--logins", str(logins), "--map", str(base / "map.json")]
    assert dr1.main([*args, "--legacy", str(base / "export")]) == 1
    failed = {n for n, r in dr1_rows(src / "dr1-loaded").items() if r["result"] == "FAIL"}
    assert fails in failed


def test_dr1_on_a_throwaway_database_as_before(empty: LocalRs0, src: Path) -> None:
    """The old way, which wipes: run for the first time on `--mode suite` output (CUTOVER G9)."""
    base = src.parent
    uri = empty.url(direct=empty.primary())
    args = [
        "--legacy",
        str(base / "export"),
        "--v2",
        str(src),
        "--uri",
        uri,
        "--db",
        "dr1",
        "--map",
        str(base / "map.json"),
    ]
    assert dr1.main(args) == 0
    assert Counter(r["result"] for r in dr1_rows(src / "dr1").values())["FAIL"] == 0
    with empty.root() as c:
        c.drop_database("dr1")


def test_a_planted_change_a_loss_and_a_stranger_are_found(empty: LocalRs0, src: Path, logins: Path) -> None:
    assert run("load", src, logins) == lr.OK
    with empty.root() as c:
        c.inventory.storage.update_one({}, {"$set": {"shelf": "ELSEWHERE"}})
        assert run("verify", src, logins) == lr.DIFFERENT
        assert run("undo", src, logins, "--write") == lr.IN_USE
        assert sum(counts(empty).values()) == TOTAL
        assert run("undo", src, logins, "--write", "--also-changed") == lr.OK
        c.inventory.sessions.insert_one(
            {k: "x" for k in ("id", "handleHash", "sub", "sid", "tokens")}
            | {"app": "sia", "kind": "web", "version": 1}
            | dict.fromkeys(("accessExp", "createdAt", "updatedAt", "expiresAt"), datetime(2090, 1, 1, tzinfo=UTC))
        )
    assert run("load", src, logins) == lr.IN_USE
    assert sum(counts(empty).values()) == 0


def test_the_real_validators_and_unique_indexes_refuse(empty: LocalRs0, src: Path) -> None:
    """`prepare` finds such files; this shows the database would, had `prepare` not."""
    import bson

    db = lr.Database({s: empty.url(f"stores-{s}") for s in lr.LOGINS}, "inventory", "rs0")
    manifest = lr.Manifest.read(src)
    _part, raws, docs = lr.read_part(src, "accounts", made_up_export.START)
    bad = bson.encode({"_id": lr.oid(b"\1" * 9, 1), **docs[0], "role": "boss"})
    with pytest.raises(lr.Stop, match="the validator refuses it"):
        db.insert("accounts", [bad])
    twin = bson.encode({"_id": lr.oid(b"\1" * 9, 2), **docs[0]})
    with pytest.raises(lr.Stop, match=r"the same (id|email)") as exc:
        db.insert("accounts", [raws[0], twin])
    assert "example.org" not in str(exc.value)
    assert manifest.total == TOTAL
    db.close()


def test_a_login_can_do_no_more_than_the_kit_says(empty: LocalRs0) -> None:
    from pymongo import MongoClient

    with MongoClient(empty.url("stores-identity")) as c:
        c.inventory.accounts.count_documents({})
        for action in (
            lambda: c.inventory.orders.count_documents({}),
            lambda: c.inventory.accounts.drop(),
            lambda: c.inventory.list_collection_names(),
        ):
            with pytest.raises(OperationFailure) as exc:
                action()
            assert exc.value.code == 13


def test_wrong_password_and_wrong_server(empty: LocalRs0, src: Path, logins: Path, tmp_path: Path) -> None:
    other = tmp_path / "logins"
    shutil.copytree(logins, other)
    (other / "mongo_url_order").write_text(empty.url("stores-order").replace("made-up-", "wrong-"), encoding="utf-8")
    assert run("load", src, other) == lr.DATABASE
    assert run("load", src, logins, "--replica-set", "rs1") == lr.DATABASE
    assert sum(counts(empty).values()) == 0


@pytest.mark.parametrize("how", ["killed primary", "no majority"])
def test_the_load_survives_or_goes_on_after_a_lost_member(
    empty: LocalRs0, src: Path, logins: Path, how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Members are killed (not shut down) after some writes."""
    real, done = lr.Database.insert, []
    killed: list[int] = []

    def insert(self: Any, collection: str, raws: list[bytes]) -> None:
        if len(done) == 40:
            victims = [empty.primary()] if how == "killed primary" else [p for p in empty.ports if p != empty.primary()]
            for port in victims:
                killed.append(port)
                threading.Thread(target=empty.kill_member, args=(port,)).start()
        done.append(collection)
        real(self, collection, raws)

    monkeypatch.setattr(lr.Database, "insert", insert)
    monkeypatch.setattr(lr.load, "__kwdefaults__", {**lr.load.__kwdefaults__, "tries": 4, "wait": 1.0})
    code = run("load", src, logins, "--batch", "20")
    monkeypatch.setattr(lr.Database, "insert", real)
    for port in killed:
        empty.start_member(port)
    empty.wait_healthy()
    if how == "killed primary":
        assert code == lr.OK  # another member took over and the run went on by itself
    else:
        assert code == lr.BROKEN
        assert run("load", src, logins) == lr.OK
    assert run("verify", src, logins) == lr.OK
    assert sum(counts(empty).values()) == TOTAL
    # The same on every member, not only on the one that answers.
    time.sleep(1)
    from pymongo import MongoClient

    seen = []
    for port in empty.ports:
        with MongoClient(empty.url(direct=port)) as c:
            seen.append({n: h for n, h in c.inventory.command("dbHash")["collections"].items() if n in lr.ORDER})
    assert seen[0] == seen[1] == seen[2]
