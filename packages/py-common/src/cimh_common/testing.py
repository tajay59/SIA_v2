"""Test helpers. `AsyncMongoMock` wraps mongomock so service code written against the PyMongo
Async API (`await coll.find_one(...)`, `async for d in coll.find(...)`) runs in unit tests
without a database. Integration tests use a real replica set (testcontainers / dev compose).

Not imported by production code; requires `mongomock` (dev dependency).
"""

from __future__ import annotations

from typing import Any


class _AsyncCursor:
    def __init__(self, cursor: Any) -> None:
        self._cursor = cursor

    def sort(self, *args: Any, **kwargs: Any) -> _AsyncCursor:
        self._cursor = self._cursor.sort(*args, **kwargs)
        return self

    def limit(self, n: int) -> _AsyncCursor:
        self._cursor = self._cursor.limit(n)
        return self

    def skip(self, n: int) -> _AsyncCursor:
        self._cursor = self._cursor.skip(n)
        return self

    async def to_list(self, length: int | None = None) -> list[dict[str, Any]]:
        docs = list(self._cursor)
        return docs if length is None else docs[:length]

    def __aiter__(self) -> _AsyncCursor:
        return self

    async def __anext__(self) -> dict[str, Any]:
        try:
            doc: dict[str, Any] = next(self._cursor)
            return doc
        except StopIteration:
            raise StopAsyncIteration from None


class AsyncCollection:
    def __init__(self, coll: Any) -> None:
        self._c = coll
        self.name = coll.name

    async def find_one(self, *a: Any, **kw: Any) -> Any:
        return self._c.find_one(*a, **kw)

    def find(self, *a: Any, **kw: Any) -> _AsyncCursor:
        return _AsyncCursor(self._c.find(*a, **kw))

    async def insert_one(self, doc: dict[str, Any], **kw: Any) -> Any:
        return self._c.insert_one(doc)

    async def insert_many(self, docs: list[dict[str, Any]], **kw: Any) -> Any:
        return self._c.insert_many(docs)

    async def update_one(self, *a: Any, **kw: Any) -> Any:
        return self._c.update_one(*a, **kw)

    async def update_many(self, *a: Any, **kw: Any) -> Any:
        return self._c.update_many(*a, **kw)

    async def replace_one(self, *a: Any, **kw: Any) -> Any:
        return self._c.replace_one(*a, **kw)

    async def find_one_and_update(self, *a: Any, **kw: Any) -> Any:
        return self._c.find_one_and_update(*a, **kw)

    async def delete_one(self, *a: Any, **kw: Any) -> Any:
        return self._c.delete_one(*a, **kw)

    async def delete_many(self, *a: Any, **kw: Any) -> Any:
        return self._c.delete_many(*a, **kw)

    async def count_documents(self, *a: Any, **kw: Any) -> int:
        return int(self._c.count_documents(*a, **kw))

    async def aggregate(self, pipeline: list[dict[str, Any]], **kw: Any) -> _AsyncCursor:
        # PyMongo Async: `await coll.aggregate(...)` returns a cursor.
        return _AsyncCursor(iter(list(self._c.aggregate(pipeline))))

    async def create_index(self, keys: Any, **kw: Any) -> str:
        kw.pop("collation", None)  # mongomock doesn't support collations
        kw.pop("partialFilterExpression", None)
        # mongomock can't check a unique index on an array field (TypeError on the next insert). Such indexes are
        # named "*_multikey"; here they lose `unique`, so the service's own check is what unit tests exercise (the
        # real index is covered by an integration test against MongoDB).
        if str(kw.get("name", "")).endswith("_multikey"):
            kw.pop("unique", None)
        return str(self._c.create_index(keys, **kw))


class AsyncMongoMock:
    """Stand-in for `AsyncMongoClient(...)[db]`."""

    def __init__(self, name: str = "inventory") -> None:
        import mongomock

        self._db: Any = mongomock.MongoClient(tz_aware=True)[name]

    def __getitem__(self, name: str) -> AsyncCollection:
        return AsyncCollection(self._db[name])

    async def command(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return {"ok": 1}


class _SchemaCollection(AsyncCollection):
    def __init__(self, coll: Any, db: SchemaMock) -> None:
        super().__init__(coll)
        self._db = db

    async def create_index(self, keys: Any, **kw: Any) -> str:
        from pymongo.errors import OperationFailure

        from .schema_step import _key_list, index_name

        pairs = _key_list(keys)
        name = str(kw.get("name") or index_name(pairs))
        text = [k for k, d in pairs if d == "text"]
        doc: dict[str, Any] = {"v": 2, "key": {"_fts": "text", "_ftsx": 1} if text else dict(pairs), "name": name}
        doc.update({k: v for k, v in kw.items() if k != "name"})
        if text:
            doc.setdefault("weights", dict.fromkeys(text, 1))
        indexes = self._db.indexes.setdefault(self.name, {})
        if name in indexes and indexes[name] != doc:
            raise OperationFailure(f"index {name} exists with other options", code=86)
        self._db.collections.setdefault(self.name, {"type": "collection", "options": {}})
        if name not in indexes:
            self._db.commands.append(f"createIndexes {self.name}.{name}")
        indexes[name] = doc
        return await super().create_index(keys, **kw)

    async def drop_index(self, name: str) -> None:
        del self._db.indexes[self.name][name]
        self._db.commands.append(f"dropIndexes {self.name}.{name}")
        self._c.drop_index(name)

    async def list_indexes(self) -> _AsyncCursor:
        found = [dict(i) for i in self._db.indexes.get(self.name, {}).values()]
        if self.name in self._db.collections:
            found.insert(0, {"v": 2, "key": {"_id": 1}, "name": "_id_"})
        return _AsyncCursor(iter(found))


class SchemaMock(AsyncMongoMock):
    """`AsyncMongoMock` that also keeps what mongomock drops: collection options (validators, views) and the
    full index definitions, for tests of the schema step and of `MONGO_SCHEMA=external`. It answers `create`,
    `collMod`, `list_collections` and `list_indexes` the way the server does; it enforces no validator and no
    privilege (the integration tests do that on a real MongoDB with authentication)."""

    def __init__(self, name: str = "inventory") -> None:
        super().__init__(name)
        self.collections: dict[str, dict[str, Any]] = {}  # name -> {"type", "options"}
        self.indexes: dict[str, dict[str, dict[str, Any]]] = {}
        self.commands: list[str] = []  # every schema-changing command, in order

    def __getitem__(self, name: str) -> _SchemaCollection:
        return _SchemaCollection(self._db[name], self)

    async def command(self, command: Any, value: Any = None, **kw: Any) -> dict[str, Any]:
        from pymongo.errors import OperationFailure

        if isinstance(command, dict):
            (command, value), *rest = command.items()
            kw = {**dict(rest), **kw}
        if command not in ("create", "collMod"):
            return {"ok": 1}
        name = str(value)
        if command == "create" and name in self.collections:
            raise OperationFailure(f"collection {name} already exists", code=48)
        if command == "collMod" and name not in self.collections:
            raise OperationFailure(f"ns does not exist: {name}", code=26)
        self.commands.append(f"{command} {name}")
        kind = "view" if "viewOn" in kw else "collection"
        old = self.collections.get(name, {}).get("options", {})
        self.collections[name] = {"name": name, "type": kind, "options": {**old, **kw}}
        return {"ok": 1}

    async def create_collection(self, name: str, **kw: Any) -> Any:
        await self.command("create", name, **kw)
        return self[name]

    async def list_collections(self, filter: dict[str, Any] | None = None) -> _AsyncCursor:
        wanted = (filter or {}).get("name")
        found = [{"name": n, **c} for n, c in self.collections.items() if wanted in (None, n)]
        return _AsyncCursor(iter(found))

    async def list_collection_names(self, filter: dict[str, Any] | None = None) -> list[str]:
        return [c["name"] async for c in await self.list_collections(filter)]


def service_tokens(transport: Any, service: str = "order", **kwargs: Any) -> Any:
    """A `ServiceTokens` for client tests: the client `stores-<service>` against a token endpoint served by
    `transport` at `GRANT_URL` (answer it with `{"access_token": ..., "expires_in": ...}`)."""
    from .clients import CLIENT_SCOPES, ServiceTokens, client_id_for

    client_id = client_id_for(service)
    kwargs.setdefault("scopes", CLIENT_SCOPES.get(client_id, ()))
    kwargs.setdefault("client_secret", f"test-{service}")
    return ServiceTokens(GRANT_URL, client_id=client_id, transport=transport, **kwargs)


GRANT_URL = "http://signin:8000/token"  # the token endpoint these tests serve from a MockTransport
GRANT_PATH = "/token"


class TokenMint:
    """Signs access tokens of the production shape for tests, from the service's own role names.

    `token("staff", "USR2")` gives what the sign-in service would issue for a storekeeper signed in to SIA:
    ES256, `typ: at+jwt`, `aud: sia`, `roles: ["storekeeper"]`. Tests keep saying `user` / `staff` / `admin` /
    `service`, and the verifier under test does the real mapping.
    """

    SHAPES: dict[str, tuple[str, list[str]]] = {  # noqa: RUF012
        "user": ("stores", ["client"]),
        "staff": ("sia", ["storekeeper"]),
        "admin": ("sia", ["sia_admin"]),
        "service": ("stores-svc", ["service"]),
    }

    def __init__(self, issuer: str = "i", kid: str = "k1") -> None:
        from cryptography.hazmat.primitives.asymmetric import ec

        self.issuer = issuer
        self.kid = kid
        self.emails: dict[str, str] = {}  # sub -> email, served by `directory`
        # ES256 is ECDSA on P-256 by definition (RFC 7518); the token format fixes the curve.
        # nosemgrep: python.cryptography.security.insufficient-ec-key-size.insufficient-ec-key-size
        self.private = ec.generate_private_key(ec.SECP256R1())

    def jwks(self) -> dict[str, Any]:
        from jwt.algorithms import ECAlgorithm

        jwk: dict[str, Any] = ECAlgorithm.to_jwk(self.private.public_key(), as_dict=True)
        jwk.update(kid=self.kid, use="sig", alg="ES256")
        return {"keys": [jwk]}

    async def fetch(self) -> dict[str, Any]:
        return self.jwks()

    async def directory(self, account_id: str) -> dict[str, Any] | None:
        """The accounts directory for `create_app(directory=...)`: the emails given to `token` / `bearer`."""
        email = self.emails.get(account_id)
        return None if email is None else {"id": account_id, "email": email}

    def verifier(self, **kwargs: Any) -> Any:
        from .auth import JwksCache, TokenVerifier

        return TokenVerifier(JwksCache(self.fetch), issuer=self.issuer, **kwargs)

    def claims(
        self, role: str, sub: str = "USR1", *, mfa: bool = True, org: str | None = None, ttl: int = 3600
    ) -> dict[str, Any]:
        import time

        aud, roles = self.SHAPES[role]
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "sub": sub,
            "aud": aud,
            "roles": list(roles),
            "jti": f"j-{sub}-{role}-{now}",
            "iat": now,
            "exp": now + ttl,
        }
        if role == "service":
            # `svc:order` (how tests have always named a service) becomes the client `stores-order` with the
            # scopes that client holds; pass `scope="..."` to `token` for anything else.
            from .auth import SERVICE_ACTOR_PREFIX
            from .clients import CLIENT_SCOPES, client_id_for

            if sub.startswith(SERVICE_ACTOR_PREFIX):
                claims["sub"] = client_id_for(sub.removeprefix(SERVICE_ACTOR_PREFIX))
            claims["scope"] = " ".join(sorted(CLIENT_SCOPES.get(claims["sub"], ())))
        else:
            claims["org_id"] = org
            claims["sid"] = f"s-{sub}"
        if not mfa:
            claims["mfa"] = False  # only the `own` stand-in says this (Principal.mfa)
        return claims

    def sign(self, claims: dict[str, Any], *, typ: str = "at+jwt", kid: str | None = None) -> str:
        import jwt

        return jwt.encode(claims, self.private, algorithm="ES256", headers={"kid": kid or self.kid, "typ": typ})

    def token(self, role: str, sub: str = "USR1", **kwargs: Any) -> str:
        email = kwargs.pop("email", None)
        if email is not None:  # never a claim: the token carries no email
            self.emails[sub] = email
        extra = {k: kwargs.pop(k) for k in list(kwargs) if k not in ("mfa", "org", "ttl")}
        claims = self.claims(role, sub, **kwargs)
        claims.update(extra)
        return self.sign(claims)

    def bearer(self, role: str, sub: str = "USR1", **kwargs: Any) -> dict[str, str]:
        return {"Authorization": "Bearer " + self.token(role, sub, **kwargs)}


class _FakeGridOut:
    """One stored file, as `AsyncGridOut` shows it (the few members `GridBlobs` uses)."""

    def __init__(self, doc: dict[str, Any]) -> None:
        self._id = doc["_id"]
        self.filename: str = doc["filename"]
        self.length: int = len(doc["data"])
        self.metadata: dict[str, Any] | None = doc.get("metadata")
        self.upload_date = doc["uploadDate"]
        self._data: bytes = doc["data"]
        self._pos = 0

    async def read(self, size: int = -1) -> bytes:
        end = len(self._data) if size < 0 else min(len(self._data), self._pos + size)
        piece = self._data[self._pos : end]
        self._pos = end
        return piece

    async def seek(self, pos: int, whence: int = 0) -> int:
        self._pos = max(0, min(len(self._data), pos))
        return self._pos


class _FakeGridCursor:
    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self._docs = docs

    def sort(self, *_: Any, **__: Any) -> _FakeGridCursor:
        self._docs.sort(key=lambda d: d["seq"], reverse=True)  # newest first, the only order asked for
        return self

    def limit(self, n: int) -> _FakeGridCursor:
        self._docs = self._docs[:n]
        return self

    def __aiter__(self) -> _FakeGridCursor:
        self._it = iter(self._docs)
        return self

    async def __anext__(self) -> _FakeGridOut:
        try:
            return _FakeGridOut(next(self._it))
        except StopIteration:
            raise StopAsyncIteration from None


class FakeGridBucket:
    """In-memory stand-in for `gridfs.AsyncGridFSBucket` (the driver refuses a mongomock database). Like the
    real bucket, a second upload of a name is a new revision; `tests/integration` runs the same checks on MongoDB."""

    def __init__(self) -> None:
        self.docs: dict[int, dict[str, Any]] = {}
        self._seq = 0

    async def upload_from_stream(self, filename: str, source: Any, metadata: dict[str, Any] | None = None) -> int:
        from datetime import datetime

        from bson.tz_util import utc  # what the driver puts on dates it reads: not `datetime.UTC` itself

        self._seq += 1
        self.docs[self._seq] = {
            "_id": self._seq,
            "seq": self._seq,
            "filename": filename,
            "data": bytes(source.read()),
            "metadata": dict(metadata) if metadata is not None else None,
            "uploadDate": datetime.now(utc),
        }
        return self._seq

    def find(self, query: dict[str, Any]) -> _FakeGridCursor:
        import re

        want = query["filename"]
        if isinstance(want, dict):
            pattern = re.compile(want["$regex"])
            docs = [d for d in self.docs.values() if pattern.search(d["filename"])]
        else:
            docs = [d for d in self.docs.values() if d["filename"] == want]
        return _FakeGridCursor(sorted(docs, key=lambda d: d["seq"]))

    async def delete(self, file_id: Any) -> None:
        from gridfs.errors import NoFile

        if self.docs.pop(file_id, None) is None:
            raise NoFile(f"no file with id {file_id!r}")

    def filenames(self) -> list[str]:
        return sorted(d["filename"] for d in self.docs.values())


async def blob_store_contract(store: Any) -> None:
    """What every `cimh_common.blobs.BlobStore` must do. Run against the volume, the fake bucket (unit tests) and
    a real GridFS bucket (integration), so the three cannot drift apart. Raises AssertionError on a difference."""
    from datetime import UTC

    def same(got: Any, want: Any, what: str) -> None:
        if got != want:
            raise AssertionError(f"{what}: {got!r} != {want!r}")

    async def part(name: str, *span: int) -> bytes:
        return b"".join([p async for p in store.stream(name, *span)])

    body = bytes(range(256)) * 40  # 10,240 bytes
    one = "orders/R1/a.pdf"
    same(await store.read(one), None, "read of an unknown name")
    same(await store.info(one), None, "info of an unknown name")
    same(await part(one), b"", "stream of an unknown name")
    same(await store.delete(one), False, "delete of an unknown name")

    await store.put(one, body, content_type="application/pdf")
    same(await store.read(one), body, "read")
    info = await store.info(one)
    same((info.name, info.length), (one, len(body)), "info")
    same(bool(info.etag), True, "etag present")
    same(info.modified.tzinfo, UTC, "modified is in standard UTC")
    same(await part(one), body, "whole stream")
    same(await part(one, 100, 299), body[100:300], "inner range")
    same(await part(one, 10_000), body[10_000:], "open-ended range")
    same(await part(one, 5, 5), body[5:6], "one byte")
    same(await part(one, 10_200, 99_999), body[10_200:], "range past the end")

    # A name holds one file: writing it again replaces the bytes and leaves nothing of the first.
    await store.put(one, b"second")
    same(await store.read(one), b"second", "read after replace")
    same((await store.info(one)).length, 6, "length after replace")
    same(await store.names("orders/R1/"), [one], "names after replace")

    await store.put("orders/R1/b@800.webp", b"b")
    await store.put("orders/R10/c.pdf", b"c")
    await store.put("labels/l.pdf", b"l")
    same(await store.names("orders/R1/"), [one, "orders/R1/b@800.webp"], "names in a folder")
    same(await store.names("orders/R1/b"), ["orders/R1/b@800.webp"], "names by file prefix")
    same(await store.names("orders/"), [one, "orders/R1/b@800.webp", "orders/R10/c.pdf"], "names below a folder")
    same(await store.names("nothing/here"), [], "names of nothing")

    same(await store.delete(one), True, "delete")
    same(await store.delete(one), False, "second delete")
    same(await store.read(one), None, "read after delete")
    same(await store.read("labels/l.pdf"), b"l", "other files stay")
    same(await store.ready(), True, "ready")

    for bad in ("../x", "a/../b", "/abs", "a//b", ".hidden", "a\\b", ""):
        try:
            await store.put(bad, b"x")
        except ValueError:
            continue
        raise AssertionError(f"{bad!r} was accepted")
