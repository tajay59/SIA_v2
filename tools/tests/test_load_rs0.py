"""`load_rs0.py` against a stand-in for the database that has the rights of the DB kit's logins and can break off.

All data is made up (tools/migrate/made_up_export.py). The driver itself, elections and the real validators are in
test_load_rs0_mongo.py.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import bson
import pytest
import yaml
from bson import json_util
from bson.objectid import ObjectId

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "migrate"))
import load_rs0 as lr
import made_up_export

ACCESS = Path(__file__).parent / "data" / "access-stores.yml"
COUNTS = {
    "organisations": 25,
    "accounts": 59,
    "misc": 54,
    "product": 83,
    "stock": 83,
    "storage": 697,
    "orders": 48,
    "history": 860,
}


class Stand:
    """The interface of `load_rs0.Database` on dictionaries. Every call needs the right the kit's role gives."""

    def __init__(self, manifest: lr.Manifest) -> None:
        self.data: dict[str, dict[ObjectId, bytes]] = {}
        self.records = {s: {"fingerprint": f, "validation": "strict"} for s, f in manifest.schema.items()}
        self.roles = yaml.safe_load(ACCESS.read_text(encoding="utf-8"))["roles"]
        self.writes = 0
        self.break_after: int | None = None  # documents written until the connection goes
        self.stay_down = 0  # how many calls fail after that
        self.before_insert: Callable[[str], None] = lambda _name: None

    def _may(self, login: str, collection: str, action: str) -> None:
        rights = self.roles[f"svc_stores_{login}"]["privileges"].get(f"inventory.{collection}", [])
        assert action in rights, f"stores-{login} may not {action} on {collection}"

    def _up(self) -> None:
        if self.stay_down:
            self.stay_down -= 1
            raise lr.Unsure("AutoReconnect")

    def check_member(self) -> None:
        self._up()

    def schema_records(self) -> dict[str, dict[str, Any]]:
        for s in lr.LOGINS:
            self._may(s, "stores_schema", "find")
        return self.records

    def count(self, login: str, collection: str) -> int:
        self._up()
        self._may(login, collection, "find")
        return len(self.data.get(collection, {}))

    def own(self, collection: str, prefix: bytes, start: int = 0) -> Iterator[tuple[int, bytes]]:
        self._up()
        self._may(lr.LOGIN_OF[collection], collection, "find")
        for key in sorted(self.data.get(collection, {})):
            if key.binary[:9] == prefix and int.from_bytes(key.binary[9:], "big") >= start:
                yield int.from_bytes(key.binary[9:], "big"), self.data[collection][key]

    def insert(self, collection: str, raws: list[bytes]) -> None:
        self._up()
        self._may(lr.LOGIN_OF[collection], collection, "insert")
        self.before_insert(collection)
        there = self.data.setdefault(collection, {})
        for raw in raws:
            if self.break_after is not None:
                if self.break_after == 0:
                    self.break_after = None
                    raise lr.Unsure("AutoReconnect")
                self.break_after -= 1
            key = bson.decode(raw)["_id"]
            if key in there:
                raise lr.Unsure("some are there already")
            there[key] = raw
            self.writes += 1

    def delete(self, collection: str, ids: list[ObjectId]) -> int:
        self._up()
        self._may(lr.LOGIN_OF[collection], collection, "remove")
        for i in ids:
            del self.data[collection][i]
            self.writes += 1
        return len(ids)

    # what people and services do
    def change(self, collection: str, position: int, **fields: Any) -> None:
        key = sorted(self.data[collection])[position]
        doc = bson.decode(self.data[collection][key], codec_options=lr.CODEC)
        self.data[collection][key] = bson.encode({**doc, **fields}, codec_options=lr.CODEC)

    def add(self, collection: str, **fields: Any) -> ObjectId:
        key = ObjectId()
        self.data.setdefault(collection, {})[key] = bson.encode({"_id": key, **fields})
        return key


@pytest.fixture(scope="session")
def converted(tmp_path_factory: pytest.TempPathFactory) -> Path:
    src = made_up_export.made_up(tmp_path_factory.mktemp("made-up"))
    lr.prepare(src)
    return src


@pytest.fixture
def manifest(converted: Path) -> lr.Manifest:
    return lr.Manifest.read(converted)


def go(db: Stand, src: Path, **kw: Any) -> int:
    said: list[str] = kw.pop("said", [])
    options = {"write": True, "batch": 100, "sleep": lambda _s: None, "say": said.append, **kw}
    return lr.load(db, src, lr.Manifest.read(src), **options)


def there(db: Stand) -> dict[str, int]:
    return {n: len(db.data.get(n, {})) for n in lr.ORDER}


# ------------------------------------------------------------------------------------------------ prepare
def test_prepare_is_repeatable_and_holds_no_personal_data(converted: Path, tmp_path: Path) -> None:
    copy = tmp_path / "v2"
    shutil.copytree(converted, copy)
    first = (copy / lr.MANIFEST).read_bytes()
    lr.prepare(copy)
    assert (copy / lr.MANIFEST).read_bytes() == first
    assert {n: p.count for n, p in lr.Manifest.read(copy).parts.items()} == COUNTS
    text = first.decode().lower()
    assert not [x for x in ("@", "person", "example.org", "made-up road") if x in text]


def edit(src: Path, dst: Path, name: str, change: Callable[[list[dict[str, Any]]], None]) -> Path:
    shutil.copytree(src, dst)
    (dst / lr.MANIFEST).unlink()
    file = dst / f"{name}.json"
    docs = json_util.loads(file.read_text(encoding="utf-8"), json_options=lr.JSON)
    change(docs)
    file.write_text(json_util.dumps(docs, json_options=lr.JSON), encoding="utf-8")
    return dst


@pytest.mark.parametrize(
    ("name", "change", "says"),
    [
        ("accounts", lambda d: d[3].update(role="boss"), "accounts: role: a value that is not allowed"),
        ("accounts", lambda d: d[3].update(legacyPasswordHash="x"), "accounts: a password field"),
        ("accounts", lambda d: d[3].update(email=d[4]["email"]), "accounts: email: used twice"),
        ("orders", lambda d: d[20]["lines"][0].update(qty=0), "orders: lines[].qty: below 1"),
        ("orders", lambda d: d[20].update(outbox=[{"type": "x"}]), "orders: outbox: not empty"),
        ("stock", lambda d: d[0].update(available=-1), "stock: available: below 0"),
        ("history", lambda d: d[5].pop("date"), "history: date: missing"),
    ],
)
def test_prepare_refuses_files_that_would_not_load(
    converted: Path, tmp_path: Path, name: str, change: Callable[[Any], None], says: str
) -> None:
    src = edit(converted, tmp_path / "v2", name, change)
    with pytest.raises(lr.Stop) as exc:
        lr.prepare(src)
    assert exc.value.code == lr.INPUT
    assert any(line.startswith(says) for line in exc.value.lines), exc.value.lines
    assert not (src / lr.MANIFEST).exists()
    assert "example.org" not in " ".join(exc.value.lines)


def test_prepare_refuses_the_stand_alone_conversion(converted: Path, tmp_path: Path) -> None:
    src = tmp_path / "v2"
    shutil.copytree(converted, src)
    report = json.loads((src / "report.json").read_text(encoding="utf-8"))
    del report["mode"]
    (src / "report.json").write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(lr.Stop, match="--mode suite"):
        lr.prepare(src)


# ---------------------------------------------------------------------------------------------------- load
def test_dry_run_counts_and_writes_nothing(converted: Path, manifest: lr.Manifest) -> None:
    db, said = Stand(manifest), []
    assert go(db, converted, write=False, said=said) == lr.OK
    assert db.writes == 0
    assert "would write 1909 of 1909" in said[-1]


def test_load_then_a_second_run_changes_nothing(converted: Path, manifest: lr.Manifest) -> None:
    db, said = Stand(manifest), []
    assert go(db, converted, said=said) == lr.OK
    assert there(db) == COUNTS
    assert sum("equal" in s for s in said) == 8
    before, writes = {n: dict(d) for n, d in db.data.items()}, db.writes
    assert go(db, converted, said=said) == lr.OK
    assert db.writes == writes
    assert db.data == before
    assert "nothing to do" in said[-1]


@pytest.mark.parametrize("after", [0, 1, 25, 84, 100, 777, 1000, 1908])
def test_a_break_at_any_point_is_made_good_in_the_same_run(converted: Path, manifest: lr.Manifest, after: int) -> None:
    db = Stand(manifest)
    db.break_after, db.stay_down = after, 0
    assert go(db, converted) == lr.OK
    assert there(db) == COUNTS
    assert db.writes == 1909  # nothing written twice


@pytest.mark.parametrize("after", [0, 1, 84, 500, 1500])
def test_a_run_that_breaks_off_goes_on_with_the_next(converted: Path, manifest: lr.Manifest, after: int) -> None:
    db = Stand(manifest)

    def down(_name: str) -> None:
        if db.break_after == 0:
            db.stay_down = 100

    db.break_after, db.before_insert = after, down
    with pytest.raises((lr.Stop, lr.Unsure)) as exc:
        go(db, converted, batch=1)
    assert getattr(exc.value, "code", lr.BROKEN) == lr.BROKEN
    assert sum(there(db).values()) == after
    db.break_after, db.stay_down = None, 0
    db.before_insert = lambda _name: None
    assert go(db, converted) == lr.OK
    assert db.writes == 1909


def test_the_files_must_be_the_ones_of_the_manifest(converted: Path, manifest: lr.Manifest, tmp_path: Path) -> None:
    src = edit(converted, tmp_path / "v2", "history", lambda d: d[7].update(reason="another"))
    shutil.copy(converted / lr.MANIFEST, src / lr.MANIFEST)
    db = Stand(manifest)
    with pytest.raises(lr.Stop, match=r"history\.json is not the file"):
        go(db, src)
    assert db.writes == 0  # found before the first write, though history is loaded last


@pytest.mark.parametrize("collection", [*lr.ORDER, *(c for names in lr.SIGNS_OF_USE.values() for c in names)])
def test_one_document_of_somebody_else_stops_it(converted: Path, manifest: lr.Manifest, collection: str) -> None:
    db = Stand(manifest)
    db.add(collection, id="somebody-elses")
    for write in (True, False):
        with pytest.raises(lr.Stop) as exc:
            go(db, converted, write=write)
        assert exc.value.code == lr.IN_USE
        assert len(exc.value.lines) == 1
        assert exc.value.lines[0].startswith(f"{collection}: 1 document(s)")
    assert db.writes == 0
    if collection not in lr.ORDER:
        assert go(db, converted, allowed=[collection]) == lr.OK


def test_another_conversion_of_the_same_export_is_somebody_elses(
    converted: Path, manifest: lr.Manifest, tmp_path: Path
) -> None:
    db = Stand(manifest)
    assert go(db, converted) == lr.OK
    other = edit(converted, tmp_path / "v2", "orders", lambda d: d[0].update(id="CRTother"))
    lr.prepare(other)
    with pytest.raises(lr.Stop) as exc:
        go(db, other)
    assert exc.value.code == lr.IN_USE


def test_documents_people_took_out_are_not_put_back(converted: Path, manifest: lr.Manifest) -> None:
    db = Stand(manifest)
    assert go(db, converted) == lr.OK
    del db.data["orders"][sorted(db.data["orders"])[0]]  # somebody ordered: the cart is gone
    with pytest.raises(lr.Stop, match="in use") as exc:
        go(db, converted)
    assert "taken out" in exc.value.lines[0]
    assert len(db.data["orders"]) == 47


def test_somebody_working_while_it_loads_stops_it(converted: Path, manifest: lr.Manifest) -> None:
    db = Stand(manifest)

    def sign_in(name: str) -> None:
        if name == "accounts" and db.break_after:
            db.add("accounts", id="new")

    db.break_after, db.before_insert = 30, sign_in
    with pytest.raises(lr.Stop, match="while the load ran"):
        go(db, converted)


@pytest.mark.parametrize("wrong", ["absent", "other version", "not strict"])
def test_the_schema_step_must_have_run(converted: Path, manifest: lr.Manifest, wrong: str) -> None:
    db = Stand(manifest)
    if wrong == "absent":
        del db.records["order"]
    elif wrong == "other version":
        db.records["order"]["fingerprint"] = "x"
    else:
        db.records["order"]["validation"] = "moderate"
    with pytest.raises(lr.Stop) as exc:
        go(db, converted)
    assert exc.value.code == lr.DATABASE
    assert [line.split(":")[0] for line in exc.value.lines] == ["order"]
    assert db.writes == 0


# -------------------------------------------------------------------------------------------------- verify
def look(db: Stand, manifest: lr.Manifest, **kw: Any) -> tuple[int, dict[str, str]]:
    said: list[str] = []
    code = lr.verify(db, manifest, say=said.append, **kw)
    return code, {s.split()[0]: s for s in said[1:-1]}


def test_verify_finds_one_changed_value_one_missing_and_one_added(converted: Path, manifest: lr.Manifest) -> None:
    db = Stand(manifest)
    go(db, converted)
    assert look(db, manifest)[0] == lr.OK
    db.change("storage", 400, picked=True)
    code, lines = look(db, manifest)
    assert code == lr.DIFFERENT
    assert "DIFFERENT: 0 missing, 1 changed" in lines["storage"]
    assert [n for n, s in lines.items() if "DIFFERENT" in s] == ["storage"]
    del db.data["misc"][sorted(db.data["misc"])[3]]
    assert "DIFFERENT: 1 missing" in look(db, manifest)[1]["misc"]
    db.add("product", id="new")
    assert "DIFFERENT" in look(db, manifest)[1]["product"]
    assert "DIFFERENT" not in look(db, manifest, in_use=True)[1]["product"]


def test_a_change_of_type_alone_is_found(converted: Path, manifest: lr.Manifest) -> None:
    """1 and 1.0 print alike and are not the same document."""
    db = Stand(manifest)
    go(db, converted)
    db.change("product", 2, unitquantity=1.0)
    assert look(db, manifest)[0] == lr.DIFFERENT


def test_what_the_release_adds_by_itself_is_not_a_change(converted: Path, manifest: lr.Manifest) -> None:
    db = Stand(manifest)
    go(db, converted)
    for i in range(9, 48):
        db.change("orders", i, nameKeys=["person 9"], files=[{"id": "FIL1"}])
    db.change("product", 0, images=[{"fileId": "x"}])
    code, lines = look(db, manifest)
    assert code == lr.OK
    assert "39 documents" in lines["orders"]
    lost = db.data["orders"].popitem()  # a loss beside them is no less a loss
    assert look(db, manifest)[0] == lr.DIFFERENT
    db.data["orders"].update([lost])
    assert look(db, manifest)[0] == lr.OK
    db.change("orders", 20, status="CANCELLED")  # with the added fields: still found
    assert look(db, manifest)[0] == lr.DIFFERENT


# ---------------------------------------------------------------------------------------------------- undo
def back(db: Stand, manifest: lr.Manifest, **kw: Any) -> int:
    return lr.undo(db, manifest, **{"write": True, "batch": 100, "say": lambda _s: None, **kw})


def test_undo_takes_out_exactly_the_load(converted: Path, manifest: lr.Manifest) -> None:
    db = Stand(manifest)
    go(db, converted)
    kept = {n: db.add(n, id=f"later-{n}") for n in lr.ORDER}
    db.add("sessions", id="s")
    writes = db.writes
    assert back(db, manifest, write=False) == lr.OK
    assert db.writes == writes
    assert back(db, manifest) == lr.OK
    assert {n: list(db.data[n]) for n in lr.ORDER} == {n: [k] for n, k in kept.items()}
    assert len(db.data["sessions"]) == 1
    writes = db.writes
    assert back(db, manifest) == lr.OK  # a second time: nothing left to do
    assert db.writes == writes


def test_undo_needs_no_converted_files_and_a_load_can_follow(
    converted: Path, manifest: lr.Manifest, tmp_path: Path
) -> None:
    db = Stand(manifest)
    go(db, converted)
    alone = tmp_path / "only-the-manifest"
    alone.mkdir()
    shutil.copy(converted / lr.MANIFEST, alone)
    assert back(db, lr.Manifest.read(alone)) == lr.OK
    assert sum(there(db).values()) == 0
    assert go(db, converted) == lr.OK
    assert there(db) == COUNTS


def test_undo_stops_at_documents_people_changed(converted: Path, manifest: lr.Manifest) -> None:
    db = Stand(manifest)
    go(db, converted)
    db.change("orders", 12, status="QUOTING", version=2)
    with pytest.raises(lr.Stop) as exc:
        back(db, manifest)
    assert exc.value.lines[0] == "orders: 1, first at position 12"
    assert there(db) == COUNTS
    assert back(db, manifest, also_changed=True) == lr.OK
    assert sum(there(db).values()) == 0


def test_undo_that_breaks_off_goes_on(converted: Path, manifest: lr.Manifest) -> None:
    db = Stand(manifest)
    go(db, converted)
    real, calls = db.delete, []

    def delete(collection: str, ids: list[ObjectId]) -> int:
        calls.append(collection)
        if len(calls) == 12:
            raise lr.Unsure("AutoReconnect")
        return real(collection, ids)

    db.delete = delete  # type: ignore[method-assign]
    with pytest.raises(lr.Unsure):
        back(db, manifest)
    assert 0 < sum(there(db).values()) < 1909
    assert back(db, manifest) == lr.OK
    assert sum(there(db).values()) == 0


# -------------------------------------------------------------------------------------------- small things
def test_ids_sort_as_the_file_does_and_ranges_do_not_meet(manifest: lr.Manifest) -> None:
    prefixes = {p.prefix for p in manifest.parts.values()}
    assert len(prefixes) == 8
    p = manifest.parts["history"].prefix
    ids = [lr.oid(p, i) for i in range(860)]
    assert ids == sorted(ids)
    assert ids[-1] < ObjectId()  # older than anything written from now on


def test_batches() -> None:
    assert list(lr.batches_of([1] * 5, 2)) == [(0, 2), (2, 4), (4, 5)]
    assert list(lr.batches_of([6, 6, 20, 1], 10, max_bytes=12)) == [(0, 2), (2, 3), (3, 4)]
    assert list(lr.batches_of([], 10)) == []


def test_every_collection_is_written_by_the_login_that_owns_it() -> None:
    access = yaml.safe_load(ACCESS.read_text(encoding="utf-8"))
    for name, login in lr.LOGIN_OF.items():
        owners = [
            r
            for r, d in access["roles"].items()
            if {"insert", "remove"} <= set(d["privileges"].get(f"inventory.{name}", []))
        ]
        assert owners == [f"svc_stores_{login}"]


@pytest.mark.skipif("ACCESS_YML" not in os.environ, reason="ACCESS_YML: the DB kit's access.yml")
def test_the_copy_of_the_rights_is_the_kits() -> None:
    kit = yaml.safe_load(Path(os.environ["ACCESS_YML"]).read_text(encoding="utf-8"))
    copy = yaml.safe_load(ACCESS.read_text(encoding="utf-8"))
    for name, role in copy["roles"].items():
        assert kit["roles"][name] == role
    for name, user in copy["users"].items():
        assert kit["users"][name]["role"] == user["role"]


def test_command_line_says_what_is_missing(converted: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert lr.main(["load", str(converted), "--logins", str(tmp_path)]) == lr.INPUT
    assert "mongo_url_catalog" in capsys.readouterr().err
    assert lr.main(["verify", str(tmp_path)]) == lr.INPUT
