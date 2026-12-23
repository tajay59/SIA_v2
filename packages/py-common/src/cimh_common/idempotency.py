"""`Idempotency-Key` handling (TRD TR-API-6, API README §1): a repeat within 24 h returns the first response.

    result = await IdempotencyStore(redis).run(scope=f"{principal.sub}:POST /stow", key=key,
                                                fingerprint=body_json, call=lambda: do_stow(...))

- The first call runs `call()` and stores its JSON result (or its 4xx ProblemError, so a replayed scan that
  failed gets the same answer). 5xx and unexpected errors are not stored: the client may retry them.
- A repeat with the same key and the same request returns the stored outcome without running `call()`.
- The same key with a different request -> 422 IDEMPOTENCY_KEY_REUSED.
- A repeat while the first is still running -> 409 IDEMPOTENCY_IN_PROGRESS (the client retries shortly).
Keys are scoped by caller and operation, so two devices can't collide.

`IdempotencyStore` keeps the keys in Redis; `MongoIdempotencyStore` keeps them in a collection, for replicas that
do not share a Redis. Services get the right one from `shared_state.idempotency_store`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from pymongo.errors import DuplicateKeyError

from .errors import ProblemError

TTL_SECONDS = 24 * 3600
PENDING_SECONDS = 60


def fingerprint(body: Any) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


class IdempotencyStore:
    def __init__(self, redis: Any, *, prefix: str = "idem", ttl: int = TTL_SECONDS) -> None:
        self.redis = redis
        self.prefix = prefix
        self.ttl = ttl

    def _key(self, scope: str, key: str) -> str:
        return f"{self.prefix}:{hashlib.sha256(f'{scope}|{key}'.encode()).hexdigest()}"

    @staticmethod
    def _replay(stored: dict[str, Any], fp: str) -> Any:
        if stored.get("fp") != fp:
            raise ProblemError(422, "IDEMPOTENCY_KEY_REUSED", "This Idempotency-Key was used for a different request")
        if stored.get("pending"):
            raise ProblemError(409, "IDEMPOTENCY_IN_PROGRESS", "The first request with this key is still running")
        if "error" in stored:
            e = stored["error"]
            raise ProblemError(e["status"], e.get("code"), e.get("detail"), errors=e.get("errors"))
        return stored["result"]

    async def run(self, *, scope: str, key: str, fingerprint: str, call: Callable[[], Awaitable[Any]]) -> Any:
        rkey = self._key(scope, key)
        claimed = await self.redis.set(
            rkey, json.dumps({"fp": fingerprint, "pending": True}), nx=True, ex=PENDING_SECONDS
        )
        if not claimed:
            raw = await self.redis.get(rkey)
            if raw is not None:
                return self._replay(json.loads(raw), fingerprint)
            # Expired between SET and GET: treat as new (rare).
            await self.redis.set(rkey, json.dumps({"fp": fingerprint, "pending": True}), ex=PENDING_SECONDS)
        try:
            result = await call()
        except ProblemError as exc:
            if 400 <= exc.status < 500:
                err = {"status": exc.status, "code": exc.code, "detail": exc.detail, "errors": exc.errors}
                await self.redis.set(rkey, json.dumps({"fp": fingerprint, "error": err}), ex=self.ttl)
            else:
                await self.redis.delete(rkey)
            raise
        except BaseException:
            await self.redis.delete(rkey)
            raise
        await self.redis.set(rkey, json.dumps({"fp": fingerprint, "result": result}, default=str), ex=self.ttl)
        return result


def utcnow() -> datetime:
    return datetime.now(UTC)


class MongoIdempotencyStore(IdempotencyStore):
    """The same store on a MongoDB collection, for replicas that do not share a Redis (`shared_state`).

    One document per key: `{_id: "<prefix>:<hash>", data, expiresAt}`, where `data` is the very JSON text the
    Redis store keeps, so a replay gives the same answer whichever store, and whichever replica, holds it.
    Only `_id` uniqueness is relied on: the first insert wins the key. A document past `expiresAt` counts as
    absent (the TTL index removes it later) and is taken over in place by a conditional update.
    """

    def __init__(
        self,
        collection: Any,
        *,
        prefix: str = "idem",
        ttl: int = TTL_SECONDS,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        super().__init__(None, prefix=prefix, ttl=ttl)
        self.coll = collection
        self.clock = clock

    async def _claim(self, doc_id: str, fp: str) -> bool:
        now = self.clock()
        pending = {
            "data": json.dumps({"fp": fp, "pending": True}),
            "expiresAt": now + timedelta(seconds=PENDING_SECONDS),
        }
        try:
            await self.coll.insert_one({"_id": doc_id, **pending})
            return True
        except DuplicateKeyError:
            res = await self.coll.update_one({"_id": doc_id, "expiresAt": {"$lte": now}}, {"$set": pending})
            return bool(res.matched_count == 1)

    async def _read(self, doc_id: str) -> dict[str, Any] | None:
        doc = await self.coll.find_one({"_id": doc_id, "expiresAt": {"$gt": self.clock()}})
        if doc is None:
            return None
        stored: dict[str, Any] = json.loads(doc["data"])
        return stored

    async def _put(self, doc_id: str, outcome: dict[str, Any]) -> None:
        # An upsert: the pending document may have run out (a call longer than PENDING_SECONDS) and been removed.
        await self.coll.update_one(
            {"_id": doc_id},
            {
                "$set": {
                    "data": json.dumps(outcome, default=str),
                    "expiresAt": self.clock() + timedelta(seconds=self.ttl),
                }
            },
            upsert=True,
        )

    async def run(self, *, scope: str, key: str, fingerprint: str, call: Callable[[], Awaitable[Any]]) -> Any:
        doc_id = self._key(scope, key)
        if not await self._claim(doc_id, fingerprint):
            stored = await self._read(doc_id)
            if stored is not None:
                return self._replay(stored, fingerprint)
            # It ran out between the claim and the read (rare): claim again, and if another caller got there
            # first, theirs is the request in progress.
            if not await self._claim(doc_id, fingerprint):
                return self._replay({"fp": fingerprint, "pending": True}, fingerprint)
        try:
            result = await call()
        except ProblemError as exc:
            if 400 <= exc.status < 500:
                err = {"status": exc.status, "code": exc.code, "detail": exc.detail, "errors": exc.errors}
                await self._put(doc_id, {"fp": fingerprint, "error": err})
            else:
                await self.coll.delete_one({"_id": doc_id})
            raise
        except BaseException:
            await self.coll.delete_one({"_id": doc_id})
            raise
        await self._put(doc_id, {"fp": fingerprint, "result": result})
        return result
