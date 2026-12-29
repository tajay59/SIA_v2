"""`load_files_rs0.py` against a stand-in for the database that has the rights of the DB kit's logins and can break off.

All files are made up (tools/migrate/made_up_files.py). The driver itself, elections, the real rights and what the
services make of the loaded files are in test_load_files_rs0_mongo.py.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
import struct
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import mongomock
import pytest
import yaml
from bson import json_util

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "migrate"))
import load_files_rs0 as lf
import load_rs0 as lr
import made_up_files

from cimh_common.testing import AsyncMongoMock

ACCESS = Path(__file__).parent / "data" / "access-stores.yml"
SERVICES = Path(__file__).resolve().parents[2] / "services"
sys.path[:0] = [str(SERVICES / "document-svc/src"), str(SERVICES / "order-svc/src")]
BUCKETS = [f"{b}.{p}" for b in ("files_public", "files_protected") for p in ("files", "chunks")]


class Stand:
    """The five calls of `load_files_rs0.Database` on mongomock. Every call needs the right the kit's role gives."""

    def __init__(self, src: Path, data: Path, logins: tuple[str, ...] = lf.LOGINS) -> None:
        self.clients = dict.fromkeys(logins)
        self.db: Any = mongomock.MongoClient()["inventory"]
        self.roles = yaml.safe_load(ACCESS.read_text(encoding="utf-8"))["roles"]
        self.calls: list[tuple[str, str, str]] = []
        self.writes = 0
        self.break_at = -1  # the number of the write at which the connection goes
        self.applied = False  # whether that write reached the database all the same
        for s, f in lf.Manifest.read(src).schema.items():
            self.db.stores_schema.insert_one({"_id": s, "fingerprint": f, "validation": "strict"})
        for name in ("orders", "product"):
            docs = json_util.loads((data / f"{name}.json").read_text(encoding="utf-8"), json_options=lr.JSON)
            self.db[name].insert_many(docs)

    def _may(self, login: str, collection: str, action: str) -> Any:
        assert login in self.clients, f"no connection string for stores-{login} here"
        rights = self.roles[f"svc_stores_{login}"]["privileges"].get(f"inventory.{collection}", [])
        assert action in rights, f"stores-{login} may not {action} on {collection}"
        self.calls.append((login, collection, action))
        return self.db[collection]

    def _write(self, fn: Callable[[], Any]) -> Any:
        self.writes += 1
        if self.writes == self.break_at:
            if self.applied:
                fn()
            raise lr.Unsure("AutoReconnect")
        return fn()

    def check_member(self) -> None:
        for login in self.clients:
            self._may(login, "stores_schema", "find")

    def find(self, login: str, collection: str, flt: dict[str, Any], fields: Any = None) -> list[dict[str, Any]]:
        return list(self._may(login, collection, "find").find(flt, fields).sort("_id", 1))

    def put(self, login: str, collection: str, docs: list[dict[str, Any]]) -> None:
        coll = self._may(login, collection, "insert")
        self._write(lambda: coll.insert_many(docs))

    def change(self, login: str, collection: str, flt: dict[str, Any], update: dict[str, Any]) -> int:
        coll = self._may(login, collection, "update")
        return int(self._write(lambda: coll.update_one(flt, update)).matched_count)

    def take(self, login: str, collection: str, flt: dict[str, Any]) -> int:
        coll = self._may(login, collection, "remove")
        return int(self._write(lambda: coll.delete_many(flt)).deleted_count)

    def all(self) -> dict[str, list[dict[str, Any]]]:
        names = (*BUCKETS, "files_meta", "orders", "product")
        return {n: list(self.db[n].find({}).sort("_id", 1)) for n in names}

    def counts(self) -> dict[str, int]:
        return {n: self.db[n].count_documents({}) for n in (*BUCKETS, "files_meta")}


def scanned(src: Path) -> None:
    done = {"loadId": lf.Manifest.read(src).load_id, "files": 0, "infected": 0}
    (src / lf.SCANNED).write_text(json.dumps(done), encoding="utf-8")


@pytest.fixture(scope="session")
def made(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    v2, files = made_up_files.made_up_files(tmp_path_factory.mktemp("files"), products=2, big=700_000)
    lr.prepare(v2)
    lf.prepare(files, v2)
    scanned(files)
    return v2, files


@pytest.fixture(scope="session")
def few(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Few enough to break off at every single write: 7 order files on 4 requests, one product's pictures."""
    v2, files = made_up_files.made_up_files(tmp_path_factory.mktemp("few"), products=1, requests=6, big=700_000)
    lr.prepare(v2)
    lf.prepare(files, v2)
    scanned(files)
    return v2, files


@pytest.fixture(scope="session")
def bad(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    v2, files = made_up_files.made_up_files(tmp_path_factory.mktemp("bad"), bad=True, products=1, big=700_000)
    lr.prepare(v2)
    return v2, files


def go(db: Stand, src: Path, **kw: Any) -> int:
    options = {"write": True, "batch_bytes": lf.PIECE, "sleep": lambda _s: None, "say": lambda _s: None, **kw}
    return lf.load(db, src, lf.Manifest.read(src), **options)


def check(db: Stand, src: Path, **kw: Any) -> tuple[int, list[str]]:
    said: list[str] = []
    code = lf.verify(db, lf.Manifest.read(src), say=said.append, **kw)
    return code, [x for x in said if x.startswith(("WRONG", "note"))]


def nothing_half_linked(db: Stand) -> None:
    """Whatever a user can reach is whole: link -> record -> file -> every piece."""
    names = {}
    for bucket in ("files_public", "files_protected"):
        for d in db.db[f"{bucket}.files"].find({}):
            body = b"".join(c["data"] for c in db.db[f"{bucket}.chunks"].find({"files_id": d["_id"]}).sort("n", 1))
            assert lr.sha(body) == d["metadata"]["sha256"]
            names[d["filename"]] = len(body)
    records = {r["id"]: r for r in db.db.files_meta.find({})}
    for r in records.values():
        assert names[lf.stored_name(r)] == r["size"]
    for o in db.db.orders.find({"files.0": {"$exists": True}}):
        assert {f["id"] for f in o["files"]} <= set(records)
    for p in db.db.product.find({"images.0": {"$exists": True}}):
        assert all(f"products/{p['id']}/{i['fileId']}{s}.webp" in names for i in p["images"] for s in lf.SIZES)


# ------------------------------------------------------------------------------------------------ prepare
def test_prepare_is_repeatable_and_holds_no_names(made: tuple[Path, Path]) -> None:
    v2, files = made
    first = (files / lf.MANIFEST).read_bytes()
    m = lf.prepare(files, v2)
    assert (files / lf.MANIFEST).read_bytes() == first
    assert (len(m.of("protected")), len(m.orders), len(m.of("public")), len(m.products)) == (23, 20, 6, 2)
    assert b"slip" not in first
    assert b"file.pdf" not in first
    assert b"made-up" not in first


def test_the_five_bad_files_need_a_decision(bad: tuple[Path, Path]) -> None:
    v2, files = bad
    with pytest.raises(lr.Stop) as exc:
        lf.prepare(files, v2)
    assert exc.value.code == lr.DIFFERENT
    assert not (files / lf.MANIFEST).exists()
    says = {line.split(":")[0]: line.split(": ", 2)[-1] for line in exc.value.lines}
    assert says["ORD000011"].startswith("application/pdf, but it does not open")
    assert says["ORD000013"] == "not a PDF, JPEG, PNG or WebP by its content (named .pdf)"
    assert says["ORD000015"] == "21.0 MB, over the limit of 20 MB"
    assert says["ORD000017"] == "empty"
    assert says["ORD000021"].startswith("image/jpeg, but it does not open")


def test_left_out_files_leave_no_trace_and_a_misnamed_picture_becomes_one(bad: tuple[Path, Path]) -> None:
    v2, files = bad
    m = lf.prepare(files, v2, leave_out=True, say=lambda _s: None)
    scanned(files)
    assert len(m.left_out) == 5
    db = Stand(files, v2)
    assert go(db, files) == lr.OK
    for i in (11, 13, 15, 17, 21):
        assert db.db.orders.find_one({"id": f"ORD{i:06d}"})["files"] == []
        assert db.db.files_meta.count_documents({"requestId": f"ORD{i:06d}"}) == 0
        assert db.db["files_protected.files"].count_documents({"filename": {"$regex": f"ORD{i:06d}"}}) == 0
    link = db.db.orders.find_one({"id": "ORD000019"})["files"][0]
    assert (link["mime"], link["name"], link["path"][-4:]) == ("image/png", "file.png", ".png")
    assert check(db, files) == (lr.OK, [])


def test_the_two_other_answers_to_a_file_that_does_not_fit(bad: tuple[Path, Path]) -> None:
    v2, files = bad
    m = lf.prepare(files, v2, leave_out=True, keep=True, max_mb=25, say=lambda _s: None)
    assert [x.split(":")[0] for x in m.left_out] == ["ORD000011", "ORD000017", "ORD000021"]
    office = next(f for f in m.files if "ORD000013" in f.name)
    assert (office.mime, office.name[-4:]) == ("application/octet-stream", ".bin")


def test_prepare_refuses_a_folder_that_is_not_whole(made: tuple[Path, Path], tmp_path: Path) -> None:
    v2, files = made
    copy = tmp_path / "files"
    shutil.copytree(files, copy)
    one = next((copy / "media/protected/orders/ORD000007").iterdir())
    one.write_bytes(one.read_bytes()[:-1] + b"!")
    next((copy / "media/public").rglob("*@320.webp")).unlink()
    with pytest.raises(lr.Stop, match="not whole") as exc:
        lf.prepare(copy, v2, leave_out=True)
    assert len(exc.value.lines) == 2
    assert not (copy / lf.MANIFEST).exists()


def test_names_and_types_are_the_ones_the_document_service_uses(made: tuple[Path, Path]) -> None:
    from document_svc import files as service

    assert service.EXT == lf.EXT
    for body in (b"%PDF-1", b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"RIFF1234WEBP", b"PK\3\4", b""):
        assert service.sniff(body) == lf.sniff(body)
    for mime in (*lf.EXT, "application/octet-stream"):
        for request in ("ORD1", None):
            record = {"id": "FIL1", "mime": mime, "requestId": request}
            assert "protected/" + lf.stored_name(record) == service._rel_path(record)
    # files_to_v2.py names a .jpeg after its ending; under that name the service would answer 404.
    assert next((made[1] / "media/protected/orders/ORD000005").glob("*.jpeg"))
    m = lf.Manifest.read(made[1])
    assert [f.name[-4:] for f in m.files if f.mime == "image/jpeg"] == [".jpg"]


def test_invoice_kinds_and_number_key_are_the_order_services() -> None:
    from order_svc.service import INVOICE_KINDS, invoice_number_key

    assert INVOICE_KINDS == lf.INVOICE_KINDS
    assert invoice_number_key("invoice", " A  b 1") == "invoice:a b 1"  # as _requests_back writes it


# ------------------------------------------------------------------------------------------------ load
def test_load_then_nothing_to_do(made: tuple[Path, Path]) -> None:
    v2, files = made
    db = Stand(files, v2)
    assert go(db, files, write=False) == lr.OK
    assert db.writes == 0
    assert go(db, files) == lr.OK
    assert db.counts() == {
        "files_public.files": 6,
        "files_public.chunks": 6,
        "files_protected.files": 23,
        "files_protected.chunks": 26,  # 700,000 bytes are three pieces, 300,000 two
        "files_meta": 23,
    }
    assert check(db, files) == (lr.OK, [])
    before, writes = db.all(), db.writes
    assert go(db, files) == lr.OK
    assert (db.all(), db.writes) == (before, writes)
    wrote = {(login, c) for login, c, action in db.calls if action != "find"}
    assert wrote == {
        *(("media", c) for c in BUCKETS[:2]),
        *(("document", c) for c in (*BUCKETS[2:], "files_meta")),
        ("order", "orders"),
        ("catalog", "product"),
    }


@pytest.mark.parametrize("applied", [False, True])
def test_a_break_at_any_write_leaves_nothing_half_linked(few: tuple[Path, Path], applied: bool) -> None:
    """The run stops at each of its writes in turn, whether the write got through or not; the next run finishes."""
    v2, files = few
    whole = Stand(files, v2)
    go(whole, files)
    want = whole.all()
    assert whole.writes == 28  # 3 pictures and 7 files, two of the pieces extra; the records; 5 links
    for d in (*want["orders"], *want["product"]):
        d.pop("_id")  # the stand-in's own
    for at in range(1, whole.writes + 1):
        db = Stand(files, v2)
        db.break_at, db.applied = at, applied
        with pytest.raises(lr.Stop) as exc:
            go(db, files, tries=0)
        assert exc.value.code == lr.BROKEN
        nothing_half_linked(db)
        assert go(db, files) == lr.OK, f"write {at}"
        got = db.all()
        for d in (*got["orders"], *got["product"]):
            d.pop("_id")
        assert got == want, f"write {at}"
        assert db.writes <= whole.writes + 1


def test_a_short_break_is_waited_for(made: tuple[Path, Path]) -> None:
    db = Stand(made[1], made[0])
    db.break_at = 30
    said: list[str] = []
    assert go(db, made[1], say=said.append) == lr.OK
    assert any("waiting" in x for x in said)


def test_a_half_loaded_request_is_never_seen_by_the_invoice_upgrade(made: tuple[Path, Path]) -> None:
    """after_load.py marks a request as done at its first invoice; both files of ORD000001 come in one write."""
    v2, files = made
    db = Stand(files, v2)
    seen: list[int] = []
    real = db.change

    def change(login: str, collection: str, flt: dict[str, Any], update: dict[str, Any]) -> int:
        out = real(login, collection, flt, update)
        seen.append(len((db.db.orders.find_one({"id": "ORD000001"}) or {})["files"]))
        return out

    db.change = change  # type: ignore[method-assign]
    go(db, files)
    assert set(seen) <= {0, 2}
    assert seen[-1] == 2


def test_two_runs_at_once_link_nothing_twice(few: tuple[Path, Path]) -> None:
    """The other run links a request between this one's look and its write."""
    v2, files = few
    db = Stand(files, v2)
    real = db.change
    twice: list[str] = []

    def change(login: str, collection: str, flt: dict[str, Any], update: dict[str, Any]) -> int:
        if collection == "orders" and not twice:
            twice.append(flt["id"])
            real(login, collection, flt, update)
        return real(login, collection, flt, update)

    db.change = change  # type: ignore[method-assign]
    assert go(db, files) == lr.OK
    listed = [f["id"] for f in db.db.orders.find_one({"id": twice[0]})["files"]]
    assert len(listed) == len(set(listed))
    assert check(db, files) == (lr.OK, [])


def test_no_data_no_scan_no_schema_or_strangers_stop_it(made: tuple[Path, Path], tmp_path: Path) -> None:
    v2, files = made
    copy = tmp_path / "files"
    shutil.copytree(files, copy)
    (copy / lf.SCANNED).unlink()

    def stops(change: Callable[[Any], Any], code: int, says: str, src: Path = files) -> None:
        db = Stand(files, v2)
        change(db.db)
        with pytest.raises(lr.Stop) as exc:
            go(db, src)
        assert (exc.value.code, db.writes) == (code, 0)
        assert says in " ".join([exc.value.summary, *exc.value.lines])

    record = {"id": "FILOTHER00001", "requestId": "ORD000002", "mime": "application/pdf"}
    stops(lambda _db: None, lr.INPUT, "ClamAV", copy)
    stops(lambda db: db.orders.delete_one({"id": "ORD000001"}), lr.IN_USE, "load the data first")
    stops(lambda db: db.stores_schema.delete_one({"_id": "document"}), lr.DATABASE, "has not run")
    stops(lambda db: db.stores_schema.update_one({"_id": "order"}, {"$set": {"validation": "off"}}), lr.DATABASE, "off")
    stops(lambda db: db.files_meta.insert_one(record), lr.IN_USE, "files_meta: 1 record(s)")
    stops(lambda db: db["files_public.files"].insert_one({"filename": "x"}), lr.IN_USE, "files_public: 1 file(s)")
    stops(
        lambda db: db.orders.update_one({"id": "ORD000002"}, {"$set": {"files": [{"id": "FILOTHER00001"}]}}),
        lr.IN_USE,
        "orders: 1 with files of others",
    )
    stops(
        lambda db: db.product.update_one({"id": "MET1"}, {"$set": {"images": [{"fileId": "IMG1"}]}}),
        lr.IN_USE,
        "product: 1 with pictures of others",
    )


def test_a_file_changed_after_prepare_is_refused_before_the_first_write(
    made: tuple[Path, Path], tmp_path: Path
) -> None:
    copy = tmp_path / "files"
    shutil.copytree(made[1], copy)
    last = lf.Manifest.read(copy).of("protected")[-1]
    path = copy / "media" / last.source
    path.write_bytes(path.read_bytes()[:-1] + b"!")
    db = Stand(copy, made[0])
    with pytest.raises(lr.Stop, match="not the one `prepare` checked"):
        go(db, copy)
    assert db.writes == 0


def test_a_manifest_that_was_edited_is_refused(made: tuple[Path, Path], tmp_path: Path) -> None:
    d = json.loads((made[1] / lf.MANIFEST).read_text(encoding="utf-8"))
    d["files"][3]["sha256"] = "0" * 64
    (tmp_path / lf.MANIFEST).write_text(json.dumps(d), encoding="utf-8")
    with pytest.raises(lr.Stop, match="damaged"):
        lf.Manifest.read(tmp_path)


def test_pictures_alone_where_only_that_login_is(made: tuple[Path, Path]) -> None:
    v2, files = made
    db = Stand(files, v2, ("document", "order", "catalog"))
    with pytest.raises(lr.Stop, match="only stores-media may write them"):
        go(db, files)
    assert db.writes == 0
    db.clients = {"media": None}
    assert go(db, files, only_pictures=True) == lr.OK
    assert db.counts()["files_public.files"] == 6
    assert db.counts()["files_meta"] == 0
    db.clients = dict.fromkeys(("document", "order", "catalog"))
    assert go(db, files) == lr.OK
    assert check(db, files) == (lr.OK, [])


def test_the_stand_in_refuses_what_the_kit_refuses(made: tuple[Path, Path]) -> None:
    db = Stand(made[1], made[0])
    for login, collection in (("catalog", "files_public.files"), ("order", "files_meta"), ("document", "orders")):
        with pytest.raises(AssertionError, match="may not insert"):
            db.put(login, collection, [{}])


# ------------------------------------------------------------------------------------------------ verify
FAULTS: dict[str, tuple[Callable[[Any], Any], str]] = {
    "a changed byte": (
        lambda db: db["files_protected.chunks"].update_one({"n": 1}, {"$set": {"data": b"x" * lf.PIECE}}),
        "the bytes are not the ones",
    ),
    "a lost piece": (lambda db: db["files_protected.chunks"].delete_one({"n": 2}), "the bytes are not the ones"),
    "a lost file": (lambda db: db["files_protected.files"].delete_one({}), "has no file of its length"),
    "a lost picture size": (
        lambda db: db["files_public.files"].delete_one({"filename": {"$regex": "@800"}}),
        "@800 is not there",
    ),
    "a lost record": (lambda db: db.files_meta.delete_one({}), "has no record that fits"),
    "a record without its link": (
        lambda db: db.orders.update_one({"id": "ORD000005"}, {"$set": {"files": []}}),
        "no request lists it",
    ),
    "a file without a record": (
        lambda db: db["files_protected.files"].insert_one({"filename": "orders/X/FILX.pdf", "length": 0}),
        "orders/X/FILX.pdf has no record",
    ),
    "pieces without a file": (
        lambda db: db["files_public.chunks"].insert_one({"files_id": 1, "n": 0, "data": b""}),
        "pieces of 1 file(s)",
    ),
    "a wrong length in the link": (
        lambda db: db.orders.update_one({"id": "ORD000005"}, {"$set": {"files.0.size": 1}}),
        "has no record that fits",
    ),
    "a record of another request": (
        lambda db: db.files_meta.update_one({"requestId": "ORD000005"}, {"$set": {"requestId": "ORD000009"}}),
        "has no record that fits",
    ),
    "a picture no product shows": (
        lambda db: db.product.update_one({"id": "MET1"}, {"$set": {"images": []}}),
        "no product shows it",
    ),
    "an invoice record of a lost file": (
        lambda db: db.orders.update_one({"id": "ORD000002"}, {"$set": {"invoices": {"invoice": {"fileId": "FIL0"}}}}),
        "invoice record names a file",
    ),
}


@pytest.mark.parametrize("in_use", [False, True])
@pytest.mark.parametrize("fault", FAULTS)
def test_verify_finds_a_planted_fault(few: tuple[Path, Path], fault: str, in_use: bool) -> None:
    v2, files = few
    db = Stand(files, v2)
    go(db, files)
    plant, says = FAULTS[fault]
    plant(db.db)
    code, lines = check(db, files, in_use=in_use)
    assert code == lr.DIFFERENT
    assert any(says in x and x.startswith("WRONG") for x in lines), lines


def test_verify_lets_people_work_only_when_told(made: tuple[Path, Path]) -> None:
    v2, files = made
    db = Stand(files, v2)
    go(db, files)
    fid = db.db.orders.find_one({"id": "ORD000007"})["files"][0]["id"]
    db.db.files_meta.update_one({"id": fid}, {"$set": {"deleted": True}})
    db.db.orders.update_one({"files.id": fid}, {"$set": {"files.$.deleted": True}})
    db.db["files_protected.files"].insert_one(
        {"filename": "quarantine/FILX.bin", "length": 0, "metadata": {"sha256": lr.sha(b"")}}
    )
    code, lines = check(db, files)
    assert code == lr.DIFFERENT
    assert len(lines) == 3
    code, lines = check(db, files, in_use=True)
    assert (code, len(lines)) == (lr.OK, 1)


# ------------------------------------------------------------------------------------------------ undo
def back(db: Stand, src: Path, **kw: Any) -> int:
    return lf.undo(db, lf.Manifest.read(src), **{"write": True, "say": lambda _s: None, **kw})


def upgrade(db: Stand) -> int:
    """order-svc's real upgrades on the stand-in's requests, as after_load.py runs them."""
    import after_load

    mock = AsyncMongoMock()
    mock._db = db.db
    return asyncio.run(after_load.upgrade(mock, say=lambda _s: None))


def test_undo_takes_out_its_own_and_nothing_else(made: tuple[Path, Path]) -> None:
    v2, files = made
    db = Stand(files, v2)
    before = db.all()
    go(db, files)
    db.db["files_protected.files"].insert_one({"_id": 1, "filename": "labels/FILOTHER00001.pdf", "length": 1})
    db.db["files_protected.chunks"].insert_one({"_id": 1, "files_id": 1, "n": 0, "data": b"x"})
    db.db.files_meta.insert_one({"_id": 1, "id": "FILOTHER00001", "mime": "application/pdf", "size": 1})
    writes = db.writes
    assert back(db, files, write=False) == lr.OK
    assert db.writes == writes
    assert back(db, files) == lr.OK
    after = db.all()
    assert [len(after[n]) for n in (*BUCKETS, "files_meta")] == [0, 0, 1, 1, 1]
    assert (after["orders"], after["product"]) == (before["orders"], before["product"])
    assert back(db, files) == lr.OK  # a second time: nothing to do


def test_undo_broken_off_at_any_write_goes_on(few: tuple[Path, Path]) -> None:
    v2, files = few
    whole = Stand(files, v2)
    go(whole, files)
    first = whole.writes
    back(whole, files)
    for at in range(first + 1, whole.writes + 1):
        db = Stand(files, v2)
        before = db.all()
        go(db, files)
        db.break_at, db.applied = at, at % 2 == 0
        with pytest.raises(lr.Unsure):
            back(db, files)
        nothing_half_linked(db)
        assert back(db, files) == lr.OK
        assert db.all() == before


def test_undo_still_works_when_the_data_went_first(made: tuple[Path, Path]) -> None:
    """The wrong order: load_rs0.py's undo before this one."""
    v2, files = made
    db = Stand(files, v2)
    go(db, files)
    db.db.orders.delete_many({})
    db.db.product.delete_many({})
    assert check(db, files)[0] == lr.DIFFERENT
    assert back(db, files) == lr.OK
    assert sum(db.counts().values()) == 0


def test_undo_stops_at_files_people_changed(made: tuple[Path, Path]) -> None:
    v2, files = made
    db = Stand(files, v2)
    go(db, files)
    db.db.files_meta.update_one({"requestId": "ORD000007"}, {"$set": {"deleted": True}})
    writes = db.writes
    with pytest.raises(lr.Stop) as exc:
        back(db, files)
    assert (exc.value.code, db.writes) == (lr.IN_USE, writes)
    assert back(db, files, also_changed=True) == lr.OK
    assert sum(db.counts().values()) == 0


# ------------------------------------------------------------------------------------- the order with after_load.py
def invoices(db: Stand) -> dict[str, tuple[str, str, int]]:
    out = {}
    for o in db.db.orders.find({"invoices": {"$exists": True}}):
        for kind, rec in o["invoices"].items():
            entry = next(f for f in o["files"] if f["id"] == rec["fileId"])
            assert entry["kind"] == kind
            assert not entry.get("replaced")
            out[o["id"]] = (kind, rec["source"], rec["rev"])
    return out


WITH_INVOICE = {f"ORD{i:06d}": ("invoice", "LEGACY", 1) for i in range(1, 39, 2)}


@pytest.mark.parametrize("before_the_files", [False, True])
def test_migrated_invoices_are_current_after_the_second_upgrade(
    made: tuple[Path, Path], before_the_files: bool
) -> None:
    """The order of CUTOVER section 5: data, (after), files, after. Running it early does no harm."""
    v2, files = made
    db = Stand(files, v2)
    if before_the_files:
        assert upgrade(db) > 0
        assert invoices(db) == {}
    go(db, files)
    assert invoices(db) == {}  # the files alone do not make them current
    assert upgrade(db) > 0
    assert invoices(db) == WITH_INVOICE
    two = db.db.orders.find_one({"id": "ORD000001"})
    assert [f.get("replaced", False) for f in two["files"]] == [True, False]
    assert upgrade(db) == 0
    assert check(db, files) == (lr.OK, [])  # the upgrade's own marks are no change
    assert go(db, files) == lr.OK


def test_the_upgrade_between_a_break_and_the_next_run(made: tuple[Path, Path]) -> None:
    v2, files = made
    db = Stand(files, v2)
    db.break_at = 70  # among the links
    with pytest.raises(lr.Stop):
        go(db, files, tries=0)
    linked = db.db.orders.count_documents({"files.0": {"$exists": True}})
    assert 0 < linked < 20
    upgrade(db)
    assert 0 < len(invoices(db)) < len(WITH_INVOICE)
    assert go(db, files) == lr.OK
    upgrade(db)
    assert invoices(db) == WITH_INVOICE


def test_undo_takes_back_the_invoice_records_made_from_its_files(made: tuple[Path, Path]) -> None:
    v2, files = made
    db = Stand(files, v2)
    db.db.orders.update_one({"id": "ORD000007"}, {"$set": {"invoice": {"number": "Made  Up 14"}}})
    upgrade(db)  # nameKeys and so on
    before = db.all()["orders"]
    go(db, files)
    upgrade(db)
    assert db.db.orders.find_one({"id": "ORD000007"})["invoiceNumbers"] == ["invoice:made up 14"]
    assert back(db, files) == lr.OK
    assert db.all()["orders"] == before
    go(db, files)
    upgrade(db)
    assert invoices(db) == WITH_INVOICE


def test_undo_stops_at_an_invoice_staff_saved_again(made: tuple[Path, Path]) -> None:
    v2, files = made
    db = Stand(files, v2)
    go(db, files)
    upgrade(db)
    db.db.orders.update_one(
        {"id": "ORD000007"}, {"$set": {"invoices.invoice.rev": 2, "invoices.invoice.fileId": "FILNEW"}}
    )
    writes = db.writes
    for more in ({}, {"also_changed": True}):
        with pytest.raises(lr.Stop, match="staff have worked on invoices") as exc:
            back(db, files, **more)
        assert exc.value.lines == ["orders: ORD000007"]
    assert db.writes == writes


# ------------------------------------------------------------------------------------------------ the scan
@pytest.fixture
def fake_clamd() -> Iterator[tuple[int, dict[str, Any]]]:
    """Speaks INSTREAM as clamd does; not ClamAV. Finds the marker given in `state`."""
    state: dict[str, Any] = {"marker": b"\0never\0", "scanned": 0, "answer": None}
    server = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn, conn.makefile("rb") as f:
                assert f.read(10) == b"zINSTREAM\0"
                body = b""
                while n := struct.unpack(">I", f.read(4))[0]:
                    body += f.read(n)
                state["scanned"] += 1
                verdict = b"stream: Made.Up FOUND\0" if state["marker"] in body else b"stream: OK\0"
                conn.sendall(state["answer"] or verdict)

    threading.Thread(target=serve, daemon=True).start()
    yield server.getsockname()[1], state
    server.close()


def test_the_scan_opens_the_load_and_an_infected_file_stops_it(
    made: tuple[Path, Path], tmp_path: Path, fake_clamd: tuple[int, dict[str, Any]]
) -> None:
    v2, files = made
    port, state = fake_clamd
    copy = tmp_path / "files"
    shutil.copytree(files, copy)
    m = lf.Manifest.read(copy)
    quiet = {"say": lambda _s: None}
    assert lf.scan(copy, m, "127.0.0.1", port, **quiet) == lr.OK
    assert state["scanned"] == 23
    assert go(Stand(copy, v2), copy, write=False) == lr.OK
    state["marker"] = (copy / "media" / m.of("protected")[4].source).read_bytes()[-900:]
    with pytest.raises(lr.Stop, match="1 infected") as exc:
        lf.scan(copy, m, "127.0.0.1", port, **quiet)
    assert exc.value.code == lr.DIFFERENT
    state["answer"] = b"INSTREAM size limit exceeded. ERROR\0"
    with pytest.raises(lr.Stop, match="no verdict"):
        lf.scan(copy, m, "127.0.0.1", port, **quiet)
    with pytest.raises(lr.Stop, match="does not answer"):
        lf.scan(copy, m, "127.0.0.1", 1, **quiet)
    db = Stand(copy, v2)
    with pytest.raises(lr.Stop, match="ClamAV"):
        go(db, copy)
    assert db.writes == 0


def test_command_line_without_logins_or_manifest(tmp_path: Path, made: tuple[Path, Path]) -> None:
    assert lf.main(["load", str(tmp_path)]) == lr.INPUT
    assert lf.main(["load", str(made[1]), "--logins", str(tmp_path)]) == lr.INPUT
    with pytest.raises(SystemExit):
        lf.main(["prepare", str(tmp_path)])
