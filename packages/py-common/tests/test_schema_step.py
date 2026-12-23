"""The schema step and the check a service makes with `MONGO_SCHEMA=external`.

On `SchemaMock`: it keeps collection options and index definitions the way the server reports them, but it
enforces no validator and no privilege. What a real MongoDB with authentication says is in
`tests/integration/test_schema_step.py`.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from cimh_common import schema_step as step
from cimh_common.schema_step import SCHEMA_COLLECTION, SchemaError, SchemaMismatch, ServiceSchema, View
from cimh_common.shared_state import LOCK_SCHEMA, ensure_ttl_indexes
from cimh_common.testing import SchemaMock
from cimh_common.validation import ID, STRING, apply_validators, document

THINGS = document({"id": ID}, {"name": STRING})
WEIGHTS = {"name": 10, "maker": 3}
PIPELINE: list[dict[str, Any]] = [{"$match": {"shown": True}}, {"$project": {"_id": 0, "id": 1}}]


def toy(schemas: dict[str, Any] | None = None, **kw: Any) -> ServiceSchema:
    async def ensure(db: Any) -> None:
        await apply_validators(db, schemas or {"things": THINGS, "locks_toy": LOCK_SCHEMA})
        await ensure_ttl_indexes(db, ["locks_toy"])
        things = db["things"]
        await things.create_index("id", unique=True)
        await things.create_index([(f, "text") for f in WEIGHTS], weights=WEIGHTS, name="things_text")
        await things.create_index([("kind", 1), ("at", -1)], partialFilterExpression={"kind": {"$gt": ""}})
        await things.create_index("sn", sparse=True)
        await db["loose"].create_index("x")  # a collection without a validator

    return ServiceSchema("toy", ensure, **kw)


def applied(schema: ServiceSchema | None = None) -> tuple[SchemaMock, ServiceSchema]:
    db, schema = SchemaMock(), schema or toy()
    asyncio.run(step.apply(db, schema))
    return db, schema


def refusal(db: Any, schema: ServiceSchema) -> str:
    with pytest.raises(SchemaMismatch) as exc:
        asyncio.run(step.check(db, schema))
    return str(exc.value)


# ---------------------------------------------------------------- the setting


def test_mode_defaults_to_self(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MONGO_SCHEMA", raising=False)
    assert step.schema_mode() == "self"
    monkeypatch.setenv("MONGO_SCHEMA", "External")
    assert step.schema_mode() == "external"
    with pytest.raises(ValueError, match="MONGO_SCHEMA"):
        step.schema_mode("operator")


# ---------------------------------------------------------------- declarations


def test_declarations_come_from_the_services_own_start_up_code() -> None:
    d = asyncio.run(step.declare(toy(views={"shown": View("things", PIPELINE)})))
    assert d.collections == ["things", "locks_toy", "loose"]
    assert d.validators["things"] == {
        "validator": {"$jsonSchema": THINGS},
        "validationLevel": "strict",
        "validationAction": "error",
    }
    assert [s.name for s in d.indexes["things"]] == ["id_1", "things_text", "kind_1_at_-1", "sn_1"]
    assert d.indexes["locks_toy"][0].comparable() == {"key": [["expiresAt", 1]], "expireAfterSeconds": 0}
    assert d.indexes["things"][1].comparable() == {"key": "text", "weights": WEIGHTS}
    assert list(d.views) == ["shown"]


def test_validation_level_is_part_of_the_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    strict = asyncio.run(step.declare(toy())).fingerprint()
    assert strict == asyncio.run(step.declare(toy())).fingerprint()  # stable
    monkeypatch.setenv("MONGO_VALIDATION", "migration")
    assert asyncio.run(step.declare(toy())).fingerprint() != strict


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("drop", "calls drop on things"),
        ("command", "runs the command 'collMod'"),
        ("names", "uses db.list_collection_names"),
        ("twice", "declared twice"),
    ],
)
def test_start_up_code_the_step_cannot_record_is_refused(body: str, message: str) -> None:
    async def ensure(db: Any) -> None:
        if body == "drop":
            await db["things"].drop()
        elif body == "command":
            await db.command("collMod", "things")
        elif body == "names":
            await db.list_collection_names()
        else:
            await db["things"].create_index("id")
            await db["things"].create_index([("id", 1)])

    with pytest.raises(SchemaError, match=message):
        asyncio.run(step.declare(ServiceSchema("toy", ensure)))


def test_an_index_cannot_be_needed_and_retired() -> None:
    with pytest.raises(SchemaError, match="both as needed and as dropped"):
        asyncio.run(step.declare(toy(drop_indexes={"things": ("id_1",)})))


def test_unknown_service_has_no_declaration() -> None:
    with pytest.raises(SchemaError, match="no schema declaration for 'media'"):
        step.load("media")


# ---------------------------------------------------------------- the step


def test_first_run_builds_everything_in_order_and_the_second_changes_nothing() -> None:
    seen: list[str] = []

    async def fill(db: Any) -> int:
        # validators and indexes are there before an upgrade writes
        seen.append(",".join(sorted(db.indexes["things"])))
        seen.append(str("things" in db.collections))
        return 3 if len(seen) == 2 else 0

    schema = toy(views={"shown": View("things", PIPELINE)}, upgrades={"fill": fill})
    db = SchemaMock()
    first = asyncio.run(step.apply(db, schema))
    assert seen == ["id_1,kind_1_at_-1,sn_1,things_text", "True"]
    assert first.changes == [
        "collection things: create",
        "collection locks_toy: create",
        "collection loose: create",
        "view shown: create",
        "index locks_toy.expiresAt_1: create",
        "index things.id_1: create",
        "index things.things_text: create",
        "index things.kind_1_at_-1: create",
        "index things.sn_1: create",
        "index loose.x_1: create",
        "upgrade fill: 3 documents changed",
        f"record {SCHEMA_COLLECTION}/toy: create",
    ]
    assert first.lines()[0] == "toy: 3 collections, 1 views, 6 indexes, 1 upgrades: changed 12"
    assert db.collections["shown"]["type"] == "view"
    assert db.collections["shown"]["options"] == {"viewOn": "things", "pipeline": PIPELINE}
    assert db.indexes["things"]["kind_1_at_-1"]["partialFilterExpression"] == {"kind": {"$gt": ""}}
    asyncio.run(step.check(db, schema))  # a service would start

    commands, record = list(db.commands), asyncio.run(db[SCHEMA_COLLECTION].find_one({"_id": "toy"}))
    second = asyncio.run(step.apply(db, schema))
    assert second.changes == []
    assert not second.changed
    assert second.lines() == ["toy: 3 collections, 1 views, 6 indexes, 1 upgrades: nothing to change"]
    assert db.commands == commands  # no create, no collMod
    assert asyncio.run(db[SCHEMA_COLLECTION].find_one({"_id": "toy"})) == record  # not even rewritten


def test_check_only_reports_and_writes_nothing() -> None:
    db = SchemaMock()
    report = asyncio.run(step.apply(db, toy(upgrades={"fill": lambda _db: asyncio.sleep(0, 1)}), check_only=True))
    assert "collection things: create" in report.changes
    assert "upgrade fill: not recorded as run" in report.changes
    assert report.lines(check_only=True)[0].endswith("would change 11")
    assert db.collections == {}
    assert db.indexes == {}
    assert asyncio.run(db[SCHEMA_COLLECTION].find_one({"_id": "toy"})) is None


def test_a_validator_changed_in_the_database_is_seen_by_the_check_run_and_put_right() -> None:
    db, schema = applied()
    asyncio.run(db.command("collMod", "things", validator={"$jsonSchema": document({"id": STRING})}))
    asyncio.run(db.command("collMod", "locks_toy", validationAction="warn"))
    asyncio.run(step.check(db, schema))  # a service cannot see it (it may not list collections): documented
    drift = asyncio.run(step.apply(db, schema, check_only=True))
    assert drift.changes == ["collection things: update validator", "collection locks_toy: update validator"]
    fixed = asyncio.run(step.apply(db, schema))
    assert fixed.changes == drift.changes
    assert db.collections["things"]["options"]["validator"] == {"$jsonSchema": THINGS}
    assert db.collections["locks_toy"]["options"]["validationAction"] == "error"
    assert asyncio.run(step.apply(db, schema, check_only=True)).changes == []


def test_indexes_are_created_replaced_and_dropped_and_strangers_left_alone() -> None:
    db, _ = applied()
    asyncio.run(db["things"].drop_index("sn_1"))
    asyncio.run(db["things"].drop_index("id_1"))
    asyncio.run(db["things"].create_index("id"))  # same name, no longer unique
    asyncio.run(db["things"].create_index("old", name="old_1"))
    asyncio.run(db["things"].create_index("mine", name="by_hand"))
    report = asyncio.run(step.apply(db, toy(drop_indexes={"things": ("old_1", "never_there")})))
    assert report.changes == [
        "index things.old_1: drop (retired)",
        "index things.id_1: replace (keys or options differ)",
        "index things.sn_1: create",
        f"record {SCHEMA_COLLECTION}/toy: write",
    ]
    assert report.notes == ["things has indexes nobody declares, left alone: by_hand"]
    assert report.lines()[-1] == "  note: things has indexes nobody declares, left alone: by_hand"
    assert db.indexes["things"]["id_1"]["unique"] is True
    assert sorted(db.indexes["things"]) == ["by_hand", "id_1", "kind_1_at_-1", "sn_1", "things_text"]


def test_a_view_is_redefined_when_its_pipeline_changes() -> None:
    db, _ = applied(toy(views={"shown": View("things", PIPELINE)}))
    report = asyncio.run(step.apply(db, toy(views={"shown": View("things", PIPELINE[:1])})))
    assert report.changes == ["view shown: redefine", f"record {SCHEMA_COLLECTION}/toy: write"]
    assert db.collections["shown"]["options"] == {"viewOn": "things", "pipeline": PIPELINE[:1]}


def test_a_view_and_a_collection_are_never_swapped() -> None:
    db, _ = applied()
    with pytest.raises(SchemaError, match="loose is a collection, a view is declared"):
        asyncio.run(step.apply(db, toy(views={"loose": View("things", PIPELINE)})))
    db = SchemaMock()
    asyncio.run(db.command("create", "things", viewOn="other", pipeline=[]))
    with pytest.raises(SchemaError, match="things is a view, a collection is declared"):
        asyncio.run(step.apply(db, toy()))


def test_the_step_fails_when_the_database_still_differs_afterwards() -> None:
    class Deaf(SchemaMock):
        async def command(self, command: Any, value: Any = None, **kw: Any) -> dict[str, Any]:
            if command == "collMod":
                return {"ok": 1}  # accepted, not applied
            return await super().command(command, value, **kw)

    db = Deaf()
    asyncio.run(step.apply(db, toy()))
    with pytest.raises(SchemaError, match="still differs after the step: collection things: update validator"):
        asyncio.run(step.apply(db, toy({"things": document({"id": STRING}), "locks_toy": LOCK_SCHEMA})))


# ---------------------------------------------------------------- the check a service makes


def test_a_service_refuses_when_the_step_has_not_run() -> None:
    message = refusal(SchemaMock(), toy())
    assert "the schema step has not run" in message
    assert "stores-schema --service toy" in message


def test_a_service_refuses_a_schema_of_another_version_and_says_what_differs() -> None:
    db, _ = applied()
    newer = toy({"things": document({"id": ID, "name": STRING}), "locks_toy": LOCK_SCHEMA})
    assert "is not this version's: validators of things;" in refusal(db, newer)

    async def ensure(d: Any) -> None:
        await toy().ensure(d)
        await d["things"].create_index("colour")

    assert "is not this version's: indexes of things;" in refusal(db, ServiceSchema("toy", ensure))
    assert "views of shown;" in refusal(db, toy(views={"shown": View("things", PIPELINE)}))
    assert "upgrade fill not run;" in refusal(db, toy(upgrades={"fill": lambda _db: asyncio.sleep(0, 0)}))
    assert "retired indexes;" in refusal(db, toy(drop_indexes={"things": ("old_1",)}))


def test_a_service_refuses_another_validation_level(monkeypatch: pytest.MonkeyPatch) -> None:
    db, schema = applied()
    monkeypatch.setenv("MONGO_VALIDATION", "migration")
    message = refusal(db, schema)
    assert "applied validation level 'strict', this process expects 'moderate'" in message


def test_a_service_refuses_when_an_index_or_a_collection_is_gone() -> None:
    db, schema = applied()
    asyncio.run(db["things"].drop_index("sn_1"))
    asyncio.run(db["things"].drop_index("id_1"))
    asyncio.run(db["things"].create_index("id"))
    del db.collections["loose"], db.indexes["loose"]
    message = refusal(db, schema)
    assert "index things.id_1 has other keys or options" in message
    assert "index things.sn_1 is missing" in message
    assert "collection loose is missing" in message


def test_a_record_that_matches_nothing_known_still_refuses() -> None:
    db, schema = applied()
    asyncio.run(db[SCHEMA_COLLECTION].update_one({"_id": "toy"}, {"$set": {"fingerprint": "other"}}))
    assert "the declarations (run the step again)" in refusal(db, schema)


def test_check_at_start_does_nothing_in_self_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MONGO_SCHEMA", raising=False)
    assert asyncio.run(step.check_at_start(object(), "nothing-is-loaded")) is False
    monkeypatch.setenv("MONGO_SCHEMA", "external")
    with pytest.raises(SchemaError, match="no schema declaration"):
        asyncio.run(step.check_at_start(SchemaMock(), "nothing-is-loaded"))


# ---------------------------------------------------------------- the command


def test_run_does_one_service_or_every_installed_one(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types

    module = types.ModuleType("toy_dbschema")
    module.SCHEMA = toy()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "toy_dbschema", module)
    monkeypatch.setattr(step, "SERVICES", {"toy": "toy_dbschema", "absent": "no_such_package.dbschema"})
    db, lines = SchemaMock(), []
    assert asyncio.run(step.run(db, "all", check_only=True, out=lines.append)) == 1  # something to do
    assert lines[0] == "absent: not installed in this image, skipped"
    assert asyncio.run(step.run(db, "toy", out=lines.append)) == 0
    lines.clear()
    assert asyncio.run(step.run(db, "all", check_only=True, out=lines.append)) == 0
    assert lines == [
        "absent: not installed in this image, skipped",
        "toy: 3 collections, 0 views, 6 indexes, 0 upgrades: nothing to change",
    ]
    with pytest.raises(SchemaError, match="the code of absent is not installed here"):
        asyncio.run(step.run(db, "absent"))
    monkeypatch.setattr(step, "SERVICES", {"absent": "no_such_package.dbschema"})
    with pytest.raises(SchemaError, match="no service code is installed here"):
        asyncio.run(step.run(db, "all"))


def test_command_line(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, bool]] = []

    async def main(service: str, check_only: bool) -> int:
        calls.append((service, check_only))
        return 1 if check_only else 0

    monkeypatch.setattr(step, "main", main)
    with pytest.raises(SystemExit) as done:
        step.cli([])
    assert done.value.code == 0
    with pytest.raises(SystemExit) as drift:
        step.cli(["--service", "order", "--check"])
    assert drift.value.code == 1
    assert calls == [("all", False), ("order", True)]
    with pytest.raises(SystemExit):
        step.cli(["--service", "media"])
