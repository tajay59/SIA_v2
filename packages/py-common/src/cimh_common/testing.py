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
