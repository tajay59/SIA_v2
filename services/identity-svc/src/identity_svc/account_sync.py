"""Bring a directory entry in line with the person's account at the sign-in service (`AUTH_MODE=suite`).

Everything that suggests an account changed there ends in one function, `AccountSync.check(sub)`: an event of the
sign-in service (`account_events.py`), a refused refresh or a back-channel logout (`BackgroundChecks`), and the
slow walk over all entries (`reconcile`, run by `jobs.py`). None of these says what the state IS (events can
arrive late or out of order), so `check` asks the sign-in service and acts on the answer:

    answer          entry here             sessions   event (`identity.user.events`)
    active          SUSPENDED -> ACTIVE    kept       user.reactivated
    not active      ACTIVE -> SUSPENDED    ended      user.suspended
    no such account ACTIVE -> SUSPENDED,   ended      user.suspended now; user.deleted when the retention job
                    marked gone                       removes the entry's data 90 days later

An entry already in the right state is not written to and nothing is published, so any number of hints, in any
order, from any number of processes, publish a change once.

Why a gone account is not `user.deleted` at once: the consumers act on that event for good (open requests are
cancelled, names and addresses in requests overwritten), while a 404 can be put right (a sign-in or a later check
removes the mark). `user.suspended` stops what the person could do; the data goes with the purge or an admin's
erasure, which publish `user.deleted` themselves, once.

Logs of this module name neither the person nor their id.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, TypeGuard

from cimh_common.ids import ulid

from .config import Settings
from .security import Envelope
from .sessions import GONE_FIELD, SIGNIN_ACTOR, Provider, SessionService, status_event, utcnow
from .suite_api import SuiteApi, SuiteUnavailable, suite_api_from

log = logging.getLogger("identity.account_sync")

State = Literal["active", "inactive", "gone"]
REASONS: dict[State, str] = {
    "active": "Active at the sign-in service",
    "inactive": "Not active at the sign-in service",
    "gone": "Account removed at the sign-in service",
}
MAX_ROUNDS = 5
UUID_PATTERN = "^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"


class Unsettled(Exception):
    """The entry or the answer kept changing while it was looked at."""


def is_account_id(value: Any) -> TypeGuard[str]:
    """Accounts of the sign-in service have UUIDs. An entry with another id (own mode, not migrated) is none of
    its business: asking about it would get "no such account"."""
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def in_line(acc: dict[str, Any], state: State) -> bool:
    gone = bool((acc.get("suite") or {}).get("goneAt"))
    if state == "active":
        return acc["status"] != "SUSPENDED" and not gone
    return acc["status"] != "ACTIVE" and gone == (state == "gone")


class AccountSync:
    def __init__(self, sessions: SessionService, api: SuiteApi) -> None:
        self.sessions = sessions
        self.api = api
        self.accounts = sessions.directory.accounts

    async def ask(self, sub: str) -> State:
        """Raises `SuiteUnavailable` when there is no usable answer."""
        user = await self.api.user(sub)
        if user is None:
            return "gone"
        if not isinstance(user.get("active"), bool):
            raise SuiteUnavailable
        return "active" if user["active"] else "inactive"

    async def check(self, sub: str) -> State | None:
        """Ask about one person and act on the answer; the state found, or None when they have no entry here.

        After a change it asks again. Two processes can hold different answers, and the older answer can be
        written last; whoever writes last then sees the newer one and corrects it.
        """
        if not is_account_id(sub):
            return None
        for _ in range(MAX_ROUNDS):
            acc = await self.accounts.find_one({"id": sub, "deletedAt": {"$exists": False}})
            if acc is None:
                return None
            state = await self.ask(sub)
            if state != "active":
                await self.sessions.end_by_subject(sub, reason="account_inactive")
            if in_line(acc, state):
                return state
            await self._apply(acc, state)
        raise Unsettled

    async def _apply(self, acc: dict[str, Any], state: State) -> None:
        """One conditional update of the entry as read: status, history and event together. If the entry changed
        meanwhile nothing is written, and `check` looks again."""
        now = utcnow()
        target = "ACTIVE" if state == "active" else "SUSPENDED"
        update: dict[str, Any] = {"$set": {"updatedAt": now}, "$inc": {"version": 1}}
        if acc["status"] == ("SUSPENDED" if state == "active" else "ACTIVE"):
            update["$set"]["status"] = target
            entry = {"from": acc["status"], "to": target, "by": SIGNIN_ACTOR, "at": now, "reason": REASONS[state]}
            event_type = "user.reactivated" if state == "active" else "user.suspended"
            update["$push"] = {
                "statusHistory": {"$each": [entry], "$slice": -50},
                "outbox": status_event(event_type, {**acc, "status": target}, f"account-{ulid()}"),
            }
        if state != "gone" and (acc.get("suite") or {}).get("goneAt"):
            update["$unset"] = {GONE_FIELD: ""}  # the account exists after all: stop the retention period
        if "$push" in update or "$unset" in update:
            res = await self.accounts.update_one(
                {
                    "id": acc["id"],
                    "status": acc["status"],
                    "version": acc.get("version"),
                    "deletedAt": {"$exists": False},
                },
                update,
            )
            if not res.matched_count:
                return
        if state == "gone":
            await self.sessions.account_gone(acc["id"], now)


class BackgroundChecks:
    """`AccountSync.check` beside a request that must not wait for it. Most sessions the sign-in service ends are
    ordinary sign-outs, and then the check changes nothing. A check that fails or is cut off is not repeated: the
    event of the same change, or the reconcile job, does it."""

    def __init__(self, sync: AccountSync, *, timeout: float = 15.0, limit: int = 20) -> None:
        self._sync = sync
        self._timeout = timeout
        self._limit = limit
        self._tasks: set[asyncio.Task[None]] = set()

    def start(self, sub: str) -> None:
        if len(self._tasks) >= self._limit:
            log.warning("account check left out: %d are already running", len(self._tasks))
            return
        task = asyncio.get_running_loop().create_task(self._run(sub))
        self._tasks.add(task)  # the loop itself keeps only a weak reference
        task.add_done_callback(self._tasks.discard)

    async def _run(self, sub: str) -> None:
        try:
            await asyncio.wait_for(self._sync.check(sub), timeout=self._timeout)
        except Exception as exc:
            log.warning("account check failed: %s", type(exc).__name__)

    async def drain(self) -> None:
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        await self.drain()


# ------------------------------------------------------------------------------------------------ reconcile


@dataclass(frozen=True)
class ReconcileSettings:
    batch: int = 50  # entries per run
    every: timedelta = timedelta(hours=24)  # an entry is asked about at most this often
    pause: float = 0.2  # seconds between two questions
    max_gone: int = 5  # more accounts than this newly missing in one run: act on none of them

    @classmethod
    def from_env(cls) -> ReconcileSettings:
        env = os.environ.get
        return cls(
            batch=int(env("ACCOUNT_CHECK_BATCH") or cls.batch),
            every=timedelta(hours=float(env("ACCOUNT_CHECK_HOURS") or 24)),
            max_gone=int(env("ACCOUNT_CHECK_MAX_GONE") or cls.max_gone),
        )


async def reconcile(
    sync: AccountSync,
    settings: ReconcileSettings | None = None,
    *,
    at: datetime | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, int]:
    """Ask about the entries that have waited longest, one at a time; correct those that are out of line.

    Stops at the first question that gets no answer. A wrong API address can answer 404 for everybody, so when
    more than `max_gone` accounts are newly missing, none of those is touched and the run says so.
    """
    s = settings or ReconcileSettings()
    t = at or utcnow()
    cursor = (
        sync.accounts.find(
            {
                "id": {"$regex": UUID_PATTERN},
                "deletedAt": {"$exists": False},
                "$or": [{"suite.checkedAt": {"$exists": False}}, {"suite.checkedAt": {"$lt": t - s.every}}],
            },
            {"_id": 0, "id": 1, "status": 1, GONE_FIELD: 1},
        )
        .sort("suite.checkedAt", 1)
        .limit(s.batch)
    )
    out = {"checked": 0, "changed": 0, "failed": 0, "unanswered": 0}
    differ: list[str] = []
    missing: list[str] = []
    done: list[str] = []
    for i, acc in enumerate(await cursor.to_list(s.batch)):
        if i:
            await sleep(s.pause)
        try:
            state = await sync.ask(acc["id"])
        except SuiteUnavailable:
            out["unanswered"] = 1
            break
        if in_line(acc, state):
            done.append(acc["id"])
        else:
            (missing if state == "gone" else differ).append(acc["id"])
    if len(missing) > s.max_gone:
        # Not marked as checked: the next run finds them first again, until somebody has looked.
        log.error(
            "%d accounts are missing at the sign-in service; none was changed. Check SUITE_API_URL; if they really "
            "were removed, raise ACCOUNT_CHECK_MAX_GONE",
            len(missing),
        )
        missing = []
    for sub in differ + missing:
        try:
            await sync.check(sub)
            out["changed"] += 1
        except SuiteUnavailable:
            out["unanswered"] = 1
            break
        except Exception as exc:
            log.warning("account check failed: %s", type(exc).__name__)
            out["failed"] += 1
        done.append(sub)
    if done:
        # Bookkeeping only: no new version, so nobody's edit of the entry is refused because of it.
        await sync.accounts.update_many({"id": {"$in": done}}, {"$set": {"suite.checkedAt": t}})
    out["checked"] = len(done)
    return out


def account_sync_from_env(db: Any) -> AccountSync | None:
    """For a process of its own (events, jobs). None outside `AUTH_MODE=suite` or without the internal API."""
    if os.environ.get("AUTH_MODE", "").strip().lower() != "suite":
        return None
    s = Settings.for_account_checks()
    api = suite_api_from(s)
    if api is None:
        log.warning("no account checks: SUITE_API_URL, SERVICE_TOKEN_URL and SERVICE_SECRET_FILE are not all set")
        return None
    # Only ends sessions and marks entries. It never seals or opens a token, so it gets a throw-away key.
    return AccountSync(SessionService(s, db, Envelope(None), Provider(s)), api)
