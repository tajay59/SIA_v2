"""`load_files_rs0.py` on a real replica set of three members, with the DB kit's logins and roles, the real schema step
and the services' own code reading what was loaded. How to run it: as test_load_rs0_mongo.py. All data is made up.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from pymongo import AsyncMongoClient, MongoClient
from pymongo.errors import OperationFailure

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "migrate"))
import after_load
import load_files_rs0 as lf
import load_rs0 as lr
import made_up_files
from local_rs0 import LocalRs0

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif("MONGOD_BIN" not in os.environ, reason="MONGOD_BIN: a mongod program"),
]
FILES = [f"{b}.{p}" for b in ("files_public", "files_protected") for p in ("files", "chunks")] + ["files_meta"]


@pytest.fixture(scope="module")
def rs(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LocalRs0]:
    base = tmp_path_factory.mktemp("rs0")
    server = LocalRs0(base, os.environ["MONGOD_BIN"])
    try:
        server.start()
        server.schema_step()
        yield server
    finally:
        server.stop()
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture(scope="module")
def made(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    v2, files = made_up_files.made_up_files(tmp_path_factory.mktemp("files"))
    assert lr.main(["prepare", str(v2)]) == lr.OK
    assert lf.main(["prepare", str(files), "--data", str(v2)]) == lr.OK
    done = {"loadId": lf.Manifest.read(files).load_id, "files": 23, "infected": 0}  # no ClamAV in these tests
    (files / lf.SCANNED).write_text(json.dumps(done), encoding="utf-8")
    return v2, files


@pytest.fixture(scope="module")
def logins(rs: LocalRs0, tmp_path_factory: pytest.TempPathFactory) -> Path:
    return rs.login_files(tmp_path_factory.mktemp("logins"))


@pytest.fixture
def data(rs: LocalRs0, made: tuple[Path, Path], logins: Path) -> LocalRs0:
    """The data is loaded, no file yet."""
    rs.empty()
    assert lr.main(["load", str(made[0]), "--logins", str(logins)]) == lr.OK
    return rs


def run(command: str, src: Path, logins: Path, *more: str) -> int:
    return lf.main([command, str(src), "--logins", str(logins), *more])


def hashes(rs: LocalRs0, port: int | None = None) -> dict[str, str]:
    with MongoClient(rs.url(direct=port or rs.primary())) as c:
        return dict(c.inventory.command("dbHash")["collections"])


def counts(rs: LocalRs0) -> dict[str, int]:
    with rs.root() as c:
        return {n: c.inventory[n].count_documents({}) for n in FILES}


def upgrades(rs: LocalRs0) -> int:
    async def go() -> int:
        async with AsyncMongoClient(rs.url("stores-order"), tz_aware=True) as client:
            return await after_load.upgrade(client.inventory, lambda _s: None)

    return asyncio.run(go())


def as_the_services_see_it(rs: LocalRs0, src: Path) -> tuple[int, int]:
    """(order files, pictures) that document-svc's and catalog-svc's own code opens, each with its own login."""
    from cimh_common.blobs import open_blobs
    from document_svc.files import GridFileStore

    m = lf.Manifest.read(src)
    want = {f.name: f for f in m.files}

    async def go() -> tuple[int, int]:
        opened = [0, 0]
        async with (
            AsyncMongoClient(rs.url("stores-document"), tz_aware=True) as c1,
            AsyncMongoClient(rs.url("stores-catalog"), tz_aware=True) as c2,
        ):
            store = GridFileStore(c1.inventory)
            for fid in m.order_ids:
                meta = await store.meta(fid)
                if meta is None:
                    continue
                info = await store.info(meta)
                body = b"".join([p async for p in store.stream(meta)])
                name = store._name(meta)
                assert info is not None
                assert (info.length, info.etag, info.content_type) == (len(body), want[name].sha256, meta["mime"])
                assert lr.sha(body) == want[name].sha256 == meta["sha256"]
                opened[0] += 1
            pictures = open_blobs("gridfs", "public", db=c2.inventory)
            for f in m.of("public"):
                got = await pictures.read(f.name)
                if got is not None:
                    assert lr.sha(got) == f.sha256
                    opened[1] += 1
        return opened[0], opened[1]

    return asyncio.run(go())


def test_the_whole_way_and_back(data: LocalRs0, made: tuple[Path, Path], logins: Path, capsys: Any) -> None:
    v2, src = made
    before = hashes(data)
    assert run("dry-run", src, logins) == lr.OK
    assert hashes(data) == before
    assert run("load", src, logins) == lr.OK
    assert as_the_services_see_it(data, src) == (23, 18)
    loaded = hashes(data)
    assert run("load", src, logins) == lr.OK
    assert "nothing to do" in capsys.readouterr().out
    assert run("verify", src, logins) == lr.OK
    assert lr.main(["verify", str(v2), "--logins", str(logins)]) == lr.OK  # the data loader takes the links as its own
    assert run("undo", src, logins) == lr.OK
    assert hashes(data) == loaded
    assert run("undo", src, logins, "--write") == lr.OK
    assert hashes(data) == before  # every collection, byte for byte


def test_migrated_invoices_are_current_at_the_end(data: LocalRs0, made: tuple[Path, Path], logins: Path) -> None:
    """The order of CUTOVER section 5: data, after, files, after; with the login of order-svc and its own code."""
    _v2, src = made
    assert upgrades(data) == 39
    with data.root() as c:
        orders = c.inventory.orders
        current = {"invoices.invoice.fileId": {"$exists": True}}
        assert run("load", src, logins) == lr.OK
        assert orders.count_documents(current) == 0
        assert data.schema_step("order", check_only=True)[0].endswith("nothing to change")  # nobody is told
        assert upgrades(data) == 19
        assert orders.count_documents(current) == 19
        for o in orders.find(current):
            rec = o["invoices"]["invoice"]
            entry = next(f for f in o["files"] if f["id"] == rec["fileId"])
            assert (rec["source"], rec["rev"], entry["kind"], "replaced" in entry) == ("LEGACY", 1, "invoice", False)
        # Pro Bono invoices are files of the request, never its current invoice: the service knows no such kind.
        free = orders.find_one({"files.kind": "probono_invoice"})
        assert "invoices" not in free
        assert upgrades(data) == 0
        assert run("verify", src, logins) == lr.OK
        assert run("undo", src, logins, "--write") == lr.OK
        assert orders.count_documents(current) == 0
        assert sum(counts(data).values()) == 0
        assert run("load", src, logins) == lr.OK
        assert upgrades(data) == 19
        assert orders.count_documents(current) == 19


def big(src: Path) -> lf.File:
    return max(lf.Manifest.read(src).files, key=lambda f: f.size)


def break_inside_the_big_file(
    monkeypatch: pytest.MonkeyPatch, src: Path, then: Callable[[], None], tries: int = 4
) -> list[dict[str, int]]:
    """Calls `then` while the second write of the 12 MB file's pieces is on its way (four pieces a write)."""
    real = lf.Database.put
    first = big(src).first
    prefix = lf.Manifest.read(src).prefix("files_protected.chunks")
    fired: list[dict[str, int]] = []

    def put(self: Any, login: str, collection: str, docs: list[dict[str, Any]]) -> None:
        if docs[0]["_id"] == lr.oid(prefix, first + 4) and not fired:
            fired.append({"n": docs[0]["n"]})
            threading.Thread(target=then).start()
        real(self, login, collection, docs)

    monkeypatch.setattr(lf.Database, "put", put)
    more = {"tries": tries, "wait": 1.0, "batch_bytes": 4 * lf.PIECE}
    monkeypatch.setattr(lf.load, "__kwdefaults__", {**lf.load.__kwdefaults__, **more})
    return fired


def same_everywhere(rs: LocalRs0) -> bool:
    seen = [hashes(rs, port) for port in rs.ports]
    return seen[0] == seen[1] == seen[2]


def test_the_primary_is_killed_inside_a_large_file(
    data: LocalRs0, made: tuple[Path, Path], logins: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _v2, src = made
    assert big(src).pieces > 40
    victim = data.primary()
    fired = break_inside_the_big_file(monkeypatch, src, lambda: data.kill_member(victim))
    code = run("load", src, logins)
    said = capsys.readouterr().out
    data.start_member(victim)
    data.wait_healthy()
    assert fired == [{"n": 4}]
    assert code == lr.OK, said  # another member took over and the run went on by itself
    assert run("verify", src, logins) == lr.OK
    assert as_the_services_see_it(data, src) == (23, 18)
    assert counts(data)["files_protected.chunks"] == sum(f.pieces for f in lf.Manifest.read(src).of("protected"))
    assert same_everywhere(data)


def test_no_majority_inside_a_large_file_then_the_same_command(
    data: LocalRs0, made: tuple[Path, Path], logins: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _v2, src = made
    victims = [p for p in data.ports if p != data.primary()]

    def two_go() -> None:
        for port in victims:
            data.kill_member(port)

    fired = break_inside_the_big_file(monkeypatch, src, two_go, tries=1)
    code = run("load", src, logins)
    for port in victims:
        data.start_member(port)
    data.wait_healthy()
    assert (code, fired) == (lr.BROKEN, [{"n": 4}])
    left = counts(data)
    assert 4 <= left["files_protected.chunks"] < sum(f.pieces for f in lf.Manifest.read(src).of("protected"))
    assert left["files_meta"] == 0  # pieces are there, and nobody can see or open anything
    assert as_the_services_see_it(data, src)[0] == 0
    with data.root() as c:
        assert c.inventory.orders.count_documents({"files.0": {"$exists": True}}) == 0
        assert c.inventory["files_protected.files"].count_documents({"filename": big(src).name}) == 0
    assert run("load", src, logins) == lr.OK
    assert run("verify", src, logins) == lr.OK
    assert as_the_services_see_it(data, src) == (23, 18)


def test_the_real_rights(data: LocalRs0, made: tuple[Path, Path], logins: Path, tmp_path: Path) -> None:
    for login, collection in (
        ("catalog", "files_public.files"),
        ("media", "files_protected.files"),
        ("order", "files_meta"),
        ("document", "orders"),
    ):
        with MongoClient(data.url(f"stores-{login}")) as c, pytest.raises(OperationFailure) as exc:
            c.inventory[collection].insert_one({"made": "up"})
        assert exc.value.code == 13
    # Without stores-media's string: the pictures first, elsewhere, then the rest here.
    here = tmp_path / "logins"
    shutil.copytree(logins, here)
    (here / "mongo_url_media").rename(tmp_path / "mongo_url_media")
    assert run("load", made[1], here) == lr.INPUT
    assert sum(counts(data).values()) == 0
    assert run("load", made[1], tmp_path, "--only-pictures") == lr.OK
    assert run("load", made[1], here) == lr.OK
    assert run("verify", made[1], here) == lr.OK
    assert run("undo", made[1], here, "--write") == lr.OK
    assert sum(counts(data).values()) == 0


def test_a_planted_fault_is_found(data: LocalRs0, made: tuple[Path, Path], logins: Path, capsys: Any) -> None:
    _v2, src = made
    assert run("load", src, logins) == lr.OK
    with data.root() as c:
        c.inventory["files_protected.chunks"].update_one({"n": 20}, {"$set": {"data": b"\0" * lf.PIECE}})
        capsys.readouterr()
        assert run("verify", src, logins) == lr.DIFFERENT
        assert "the bytes are not the ones that were stored" in capsys.readouterr().out
        c.inventory.files_meta.insert_one(
            {"id": "FILOTHER00001", "kind": "upload", "name": "x", "mime": "application/pdf", "size": 1}
            | {"sha256": "0", "generated": False, "requestId": "ORD000002"}
        )
    assert run("verify", src, logins, "--in-use") == lr.DIFFERENT
    assert "FILOTHER00001.pdf has no file of its length" in capsys.readouterr().out
