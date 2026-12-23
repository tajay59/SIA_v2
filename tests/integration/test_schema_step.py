"""Integration: the schema step and `MONGO_SCHEMA=external` on a real MongoDB with authentication.

Its own `mongod --auth` container (not the shared `stack`): the users and roles are made by running
`deploy/mongo/roles.js` in `external` mode, exactly as provisioning does, so what is proven here is the split
of rights that file describes: `svc_schema` builds the schema, a service account can only use it.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from .conftest import MONGO_IMAGE, _until

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
UNAUTHORIZED = 13
USERS = ("root", "svc_identity", "svc_catalog", "svc_inventory", "svc_order", "svc_document", "svc_media",
         "svc_schema", "svc_backup", "svc_monitor", "admin_ops")  # fmt: skip
SERVICES = ("identity", "catalog", "inventory", "order", "document")
BASE = "/api/catalog/v1"


@dataclass
class Secured:
    address: str
    words: dict[str, str]  # user -> the password made for this run

    def url(self, user: str) -> str:
        return f"mongodb://{user}:{self.words[user]}@{self.address}/?authSource=admin&directConnection=true"

    def db(self, user: str) -> Any:
        """A new client each time: one per event loop."""
        from pymongo import AsyncMongoClient

        return AsyncMongoClient(self.url(user), tz_aware=True)["inventory"]

    def root(self) -> Any:
        from pymongo import MongoClient

        return MongoClient(self.url("root"), tz_aware=True)


@pytest.fixture(scope="module")
def secured() -> Iterator[Secured]:
    from testcontainers.core.container import DockerContainer

    c = DockerContainer(MONGO_IMAGE).with_command("--auth --bind_ip_all").with_exposed_ports(27017)
    c.start()
    try:
        ping = ["mongosh", "--quiet", "--eval", "db.runCommand({ping: 1}).ok"]
        _until(lambda: c.exec(ping).exit_code == 0, 120, c)
        words = {user: secrets.token_hex(12) for user in USERS}
        names = {user: "mongo_root" if user == "root" else f"mongo_{user}" for user in USERS}
        given = json.dumps({names[user]: word for user, word in words.items()})
        script = (ROOT / "deploy" / "mongo" / "roles.js").read_text(encoding="utf-8")
        # As provision.sh does: the passwords and the mode are put in front of the script.
        done = c.exec(
            ["mongosh", "--quiet", "--eval", f'const SECRETS = {given}; const SCHEMA_MODE = "external";\n{script}']
        )
        assert done.exit_code == 0, done.output.decode(errors="replace")[-2000:]
        assert b"users ready" in done.output
        assert b"user svc_schema: the schema step" in done.output
        yield Secured(f"{c.get_container_host_ip()}:{c.get_exposed_port(27017)}", words)
    finally:
        c.stop()


@pytest.fixture
def empty(secured: Secured) -> Secured:
    client = secured.root()
    try:
        client.drop_database("inventory")
    finally:
        client.close()
    return secured


def schema_step(secured: Secured, service: str = "all", *, check_only: bool = False) -> tuple[int, list[str]]:
    from cimh_common import schema_step as step

    async def go() -> tuple[int, list[str]]:
        lines: list[str] = []
        db = secured.db("svc_schema")
        try:
            return await step.run(db, service, check_only=check_only, out=lines.append), lines
        finally:
            await db.client.close()

    return asyncio.run(go())


def catalog_app(secured: Secured, tmp_path: Path) -> tuple[Any, dict[str, str]]:
    from catalog_svc.config import Settings
    from catalog_svc.main import build_app
    from cimh_common.testing import TokenMint

    mint = TokenMint()
    app = build_app(
        Settings(media_root=str(tmp_path)),
        db=secured.db("svc_catalog"),
        token_verifier=mint.verifier(),
        directory=mint.directory,
        configure_logs=False,
    )
    return app, mint.bearer("staff", "USRS", email="s@cimh.edu.bb")


async def _outcome(call: Any) -> Any:
    """The error an operation ends in, or None when the server allowed it."""
    from pymongo.errors import OperationFailure

    try:
        await call
    except OperationFailure as exc:
        return exc
    return None


def code_of_async(outcome: Any) -> int | None:
    return None if outcome is None else outcome.code


def test_schema_account_builds_and_service_accounts_only_use(
    empty: Secured, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cimh_common import schema_step as step
    from cimh_common.schema_step import SchemaMismatch

    monkeypatch.setenv("MONGO_SCHEMA", "external")
    app, staff = catalog_app(empty, tmp_path)
    with pytest.raises(SchemaMismatch, match="catalog: the schema step has not run"), TestClient(app):
        pass

    code, first = schema_step(empty)
    assert code == 0
    heads = [line for line in first if not line.startswith("  ")]
    assert [h.split(":")[0] for h in heads] == list(SERVICES)  # every service, in this order
    assert all(": changed " in h for h in heads), heads
    assert "  view xuser: create" in first
    assert "  index product.product_text: create" in first

    root = empty.root()
    try:
        records = {r["_id"]: r for r in root["inventory"]["stores_schema"].find({})}
        assert set(records) == set(SERVICES)

        # The second run reads the real server's answers (text index, partial filters, TTL) and finds nothing.
        code, second = schema_step(empty)
        assert code == 0
        assert [line.rsplit(": ", 1)[1] for line in second] == ["nothing to change"] * len(SERVICES), second
        assert schema_step(empty, check_only=True)[0] == 0
        assert {r["_id"]: r for r in root["inventory"]["stores_schema"].find({})} == records  # not rewritten

        # Every service account passes the check with its own rights (find on the record, listIndexes).
        async def checks() -> None:
            for service in SERVICES:
                db = empty.db(f"svc_{service}")
                try:
                    await step.check(db, step.load(service))
                finally:
                    await db.client.close()

        asyncio.run(checks())

        # catalog-svc starts as its own account and serves: a write (the validator is in force) and reads.
        app, staff = catalog_app(empty, tmp_path)
        with TestClient(app) as client:
            body = {"name": "Rain gauge", "type": "MET", "department": "Met", "sellable": True, "probono": False,
                    "threshold": 0}  # fmt: skip
            made = client.post(f"{BASE}/products", headers=staff, json=body)
            assert made.status_code == 201, made.text
            listed = client.get(f"{BASE}/products")
            assert listed.status_code == 200, listed.text
            assert [p["name"] for p in listed.json()["items"]] == ["Rain gauge"]
        assert root["inventory"]["xuser"].count_documents({}) == 1  # the view the step made

        # ...and holds no schema right.
        async def rights() -> dict[str, int | None]:
            from pymongo.errors import OperationFailure

            db = empty.db("svc_catalog")
            tries = {
                "collMod": lambda: db.command("collMod", "product", validationLevel="off"),
                "createIndexes": lambda: db["product"].create_index("anything"),
                "dropIndexes": lambda: db["product"].drop_index("sn_1"),
                "listCollections": lambda: db.command("listCollections", filter={"name": "product"}),
                "create view": lambda: db.command("create", "another", viewOn="product", pipeline=[]),
                "write the record": lambda: db["stores_schema"].update_one({"_id": "catalog"}, {"$set": {"x": 1}}),
                "another service's collection": lambda: db["orders"].find_one({}),
            }
            got: dict[str, int | None] = {}
            try:
                for name, attempt in tries.items():
                    try:
                        await attempt()
                        got[name] = None
                    except OperationFailure as exc:
                        got[name] = exc.code
                assert await db["xuser"].find_one({}) is not None  # the view is readable
            finally:
                await db.client.close()
            return got

        refused = asyncio.run(rights())
        assert refused == dict.fromkeys(refused, UNAUTHORIZED), refused

        # The schema account is no data account: it reads and updates only what its upgrades work on.
        async def schema_account() -> list[int | None]:
            db = empty.db("svc_schema")
            try:
                assert await db["orders"].find_one({}) is None
                return [
                    code_of_async(await _outcome(db["accounts"].find_one({}))),
                    code_of_async(await _outcome(db["product"].delete_many({}))),
                    code_of_async(await _outcome(db["product"].insert_one({"id": "X"}))),
                ]
            finally:
                await db.client.close()

        assert asyncio.run(schema_account()) == [UNAUTHORIZED] * 3
    finally:
        root.close()


def test_self_mode_fails_on_privileges_for_the_same_account(
    empty: Secured, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The split is real: with the `external` roles a service cannot build its own schema."""
    from pymongo.errors import OperationFailure

    monkeypatch.setenv("MONGO_SCHEMA", "self")
    app, _ = catalog_app(empty, tmp_path)
    with pytest.raises(OperationFailure) as exc, TestClient(app):
        pass
    assert exc.value.code == UNAUTHORIZED
    # Which command it is: `create` passes (the server lets an account with `insert` on a collection create
    # it), the first index does not.
    assert "createIndexes" in str(exc.value), str(exc.value)


def test_service_refuses_a_changed_validator_and_a_missing_index(
    empty: Secured, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from catalog_svc.schemas import SCHEMAS
    from cimh_common.schema_step import SchemaMismatch
    from cimh_common.validation import ID, document

    monkeypatch.setenv("MONGO_SCHEMA", "external")
    assert schema_step(empty, "catalog")[0] == 0

    def refusal() -> str:
        app, _ = catalog_app(empty, tmp_path)
        with pytest.raises(SchemaMismatch) as exc, TestClient(app):
            pass
        return str(exc.value)

    def starts() -> None:
        app, _ = catalog_app(empty, tmp_path)
        with TestClient(app) as client:
            assert client.get("/health/ready").status_code == 200

    starts()
    root = empty.root()
    try:
        # 1. This version of the code declares another validator than the step applied.
        with monkeypatch.context() as patch:
            patch.setitem(SCHEMAS, "misc", document({"id": ID, "addedLater": ID}))
            assert "validators of misc" in refusal()
            assert schema_step(empty, "catalog", check_only=True)[0] == 1
        starts()

        # 2. An index is gone.
        root["inventory"]["product"].drop_index("sn_1")
        assert "index product.sn_1 is missing" in refusal()
        code, lines = schema_step(empty, "catalog", check_only=True)
        assert (code, lines[1:]) == (1, ["  index product.sn_1: create"])
        assert schema_step(empty, "catalog")[1][1:] == ["  index product.sn_1: create"]
        starts()

        # 3. An index was rebuilt by hand with other options.
        root["inventory"]["announcements"].drop_index("announcement_ttl")
        root["inventory"]["announcements"].create_index("expiresAt", expireAfterSeconds=60, name="announcement_ttl")
        assert "index announcements.announcement_ttl has other keys or options" in refusal()
        assert schema_step(empty, "catalog")[1][1:] == [
            "  index announcements.announcement_ttl: replace (keys or options differ)"
        ]
        starts()

        # 4. A validator changed in the database by hand: a service cannot see it (reading validators needs
        #    listCollections, which it does not hold); the step's check run does, and a run puts it right.
        root["inventory"].command("collMod", "product", validator={"$jsonSchema": document({"id": ID})})
        root["inventory"].command("collMod", "xuser", viewOn="product", pipeline=[])
        starts()
        code, lines = schema_step(empty, "catalog", check_only=True)
        assert (code, lines[1:]) == (1, ["  collection product: update validator", "  view xuser: redefine"])
        assert schema_step(empty, "catalog")[1][1:] == lines[1:]
        assert schema_step(empty, "catalog", check_only=True)[0] == 0
    finally:
        root.close()


def test_first_files_with_data_rights_only(empty: Secured, monkeypatch: pytest.MonkeyPatch) -> None:
    """`FILE_STORE=gridfs` + `external`: the driver looks for a bucket's indexes on its first upload and makes the
    missing ones, which these accounts may not do. After the step nothing is missing, so the uploads pass."""
    from cimh_common.blobs import open_blobs
    from cimh_common.schema_step import SchemaMismatch
    from document_svc.files import GridFileStore

    monkeypatch.setenv("MONGO_SCHEMA", "external")

    async def documents() -> None:
        db = empty.db("svc_document")
        try:
            store = GridFileStore(db)
            await store.ensure()
            meta = {"id": "FIL0123456789", "kind": "invoice", "name": "a.pdf", "mime": "application/pdf", "size": 5,
                    "sha256": "0" * 64, "generated": True, "requestId": "ORD1", "ext": "pdf"}  # fmt: skip
            await store.save(meta, b"%PDF-")
            assert await db["files_meta"].count_documents({}) == 1
            refused = await _outcome(db["files_public.files"].find_one({}))
            assert code_of_async(refused) == UNAUTHORIZED  # another service's bucket
        finally:
            await db.client.close()

    async def images() -> None:
        catalog, media = empty.db("svc_catalog"), empty.db("svc_media")
        try:
            await open_blobs("gridfs", "incoming", db=catalog).put("a.jpg", b"original")
            assert await open_blobs("gridfs", "incoming", db=media).read("a.jpg") == b"original"
            await open_blobs("gridfs", "public", db=media).put("products/P/a.webp", b"small")
            await open_blobs("gridfs", "incoming", db=media).delete("a.jpg")
            assert await open_blobs("gridfs", "public", db=catalog).read("products/P/a.webp") == b"small"
        finally:
            await catalog.client.close()
            await media.client.close()

    with pytest.raises(SchemaMismatch, match="document: the schema step has not run"):
        asyncio.run(documents())
    assert schema_step(empty)[0] == 0
    asyncio.run(documents())
    asyncio.run(images())
