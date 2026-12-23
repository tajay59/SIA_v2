"""Leader lock (one outbox relay / scheduler leader per service): in Redis, or in a MongoDB collection when the
replicas do not share a Redis (`shared_state.lock_factory` chooses). Both behave the same:

- `acquire` succeeds only when nobody holds the lock, the caller included (a held lock is never re-taken);
- `extend` and `release` succeed only for the holder, and only while the lock has not run out.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from pymongo.errors import DuplicateKeyError

_RELEASE = """
if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end
"""
_EXTEND = """
if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('pexpire', KEYS[1], ARGV[2]) else return 0 end
"""


class RedisLock:
    def __init__(self, redis: Any, name: str, ttl_ms: int = 15_000) -> None:
        self.redis = redis
        self.key = f"lock:{name}"
        self.ttl_ms = ttl_ms
        self.token = os.urandom(16).hex()

    async def acquire(self) -> bool:
        return bool(await self.redis.set(self.key, self.token, nx=True, px=self.ttl_ms))

    async def extend(self) -> bool:
        return bool(await self.redis.eval(_EXTEND, 1, self.key, self.token, self.ttl_ms))

    async def release(self) -> bool:
        return bool(await self.redis.eval(_RELEASE, 1, self.key, self.token))


class LeaderLock(Protocol):
    ttl_ms: int

    async def acquire(self) -> bool: ...
    async def extend(self) -> bool: ...
    async def release(self) -> bool: ...


def utcnow() -> datetime:
    return datetime.now(UTC)


class MongoLock:
    """The same lock as one document `{_id: "lock:<name>", token, expiresAt}`.

    Only `_id` uniqueness is relied on, so it works before any index exists. A lock that has run out is taken
    over in place by a conditional update; the TTL index removes forgotten ones later.
    """

    def __init__(
        self, collection: Any, name: str, ttl_ms: int = 15_000, *, clock: Callable[[], datetime] = utcnow
    ) -> None:
        self.coll = collection
        self.key = f"lock:{name}"
        self.ttl_ms = ttl_ms
        self.token = os.urandom(16).hex()
        self.clock = clock

    def _until(self, now: datetime) -> datetime:
        return now + timedelta(milliseconds=self.ttl_ms)

    async def acquire(self) -> bool:
        now = self.clock()
        held = {"token": self.token, "expiresAt": self._until(now)}
        try:
            await self.coll.insert_one({"_id": self.key, **held})
            return True
        except DuplicateKeyError:
            res = await self.coll.update_one({"_id": self.key, "expiresAt": {"$lte": now}}, {"$set": held})
            return bool(res.matched_count == 1)

    async def extend(self) -> bool:
        now = self.clock()
        res = await self.coll.update_one(
            {"_id": self.key, "token": self.token, "expiresAt": {"$gt": now}},
            {"$set": {"expiresAt": self._until(now)}},
        )
        return bool(res.matched_count == 1)

    async def release(self) -> bool:
        res = await self.coll.delete_one({"_id": self.key, "token": self.token, "expiresAt": {"$gt": self.clock()}})
        return bool(res.deleted_count == 1)
