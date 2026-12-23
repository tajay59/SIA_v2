"""Where the state that every replica must see is kept: idempotency keys and leader locks.

`SHARED_STATE` chooses the store:

- `redis` (default; dev, CI, staging): one Redis serves every replica, as before.
- `mongo`: for a deployment with a Redis per host. A retried request can land on the other host, and only one
  relay or job runner may lead across both, so these two uses move to collections of the shared database.
  Everything else (rate limits, caches, processed-event ids, pub/sub) stays in the host's own Redis.

Each service owns its collections (`idempotency_<service>`, `locks_<service>`): it declares them in its
`schemas.py` (`IDEMPOTENCY_SCHEMA`, `LOCK_SCHEMA`) and gives them a TTL index in `ensure_indexes`
(`ensure_ttl_indexes`). The collections exist in both modes; with `redis` nothing writes to them.

Expiry is decided in code from `expiresAt`, with this process's clock: the TTL index only clears documents
away later (the server sweeps about once a minute, which is longer than a relay lock lives). Hosts sharing a
database are expected to keep their clocks synchronised to well under the shortest lock time (15 s).
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from .idempotency import IdempotencyStore, MongoIdempotencyStore
from .locks import LeaderLock, MongoLock, RedisLock
from .redis_client import redis_client
from .settings import env_secret
from .validation import DATE, ID, STRING, document

BACKENDS = ("redis", "mongo")

# `_id` is the key (the same string the Redis key would be); `data` is the JSON text Redis would hold.
IDEMPOTENCY_SCHEMA = document({"_id": ID, "data": STRING, "expiresAt": DATE})
LOCK_SCHEMA = document({"_id": ID, "token": ID, "expiresAt": DATE})


def backend(value: str | None = None) -> str:
    mode = (value or os.environ.get("SHARED_STATE") or "redis").lower()
    if mode not in BACKENDS:
        raise ValueError(f"SHARED_STATE must be redis or mongo, not {mode!r}")
    return mode


def idempotency_collection(service: str) -> str:
    return f"idempotency_{service}"


def locks_collection(service: str) -> str:
    return f"locks_{service}"


async def ensure_ttl_indexes(db: Any, names: list[str]) -> None:
    """The clean-up index of each shared-state collection: a document goes once `expiresAt` has passed."""
    for name in names:
        await db[name].create_index("expiresAt", expireAfterSeconds=0)


def idempotency_store(service: str, *, redis: Any, db: Any, prefix: str, mode: str | None = None) -> IdempotencyStore:
    if backend(mode) == "mongo":
        return MongoIdempotencyStore(db[idempotency_collection(service)], prefix=prefix)
    return IdempotencyStore(redis, prefix=prefix)


LockFactory = Callable[[str, int], LeaderLock]


def lock_factory(service: str, *, db: Any, redis: Any = None, mode: str | None = None) -> LockFactory:
    """`make(name, ttl_ms)` for a relay or a job runner. Redis is opened (from `REDIS_URL`) only in `redis` mode,
    so in `mongo` mode these processes need no Redis at all."""
    if backend(mode) == "mongo":
        coll = db[locks_collection(service)]
        return lambda name, ttl_ms: MongoLock(coll, name, ttl_ms=ttl_ms)
    client = redis if redis is not None else redis_client(env_secret("REDIS_URL"))
    return lambda name, ttl_ms: RedisLock(client, name, ttl_ms=ttl_ms)
