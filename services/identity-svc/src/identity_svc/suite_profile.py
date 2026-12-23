"""Country, department and phone in `AUTH_MODE=suite`: the sign-in service keeps them, this service reads them.

`SuiteProfiles.fill` puts the three fields into an account view just before it is answered. They are kept in
this process for about a minute, are never written to the database and never logged.

A view always says whether its three fields can be believed: `profileUnavailable: true` means they could not be
read (null = unknown), `false` means null = the person never gave it. "Could not be read" covers a sign-in
service that does not answer in time and an account it does not know (any more).

`GET /me` is behind every page load, so an outage must not be felt there: one read waits at most
`WAIT_SECONDS`, callers for the same person share it, and a failure is remembered for `RETRY_SECONDS`.

The same answer names the person's organisation, which no token does. `_name_organisation` gives that name to a
record that still has the placeholder of its first sign-in (`Directory.ensure_organisation`).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from pymongo.errors import DuplicateKeyError, PyMongoError

from .suite_api import SuiteUnavailable

log = logging.getLogger("identity.suite_profile")

# On an account view and, in `AUTH_MODE=own`, on the entry itself.
PROFILE_FIELDS = ("country", "department", "phone")
UNAVAILABLE = "profileUnavailable"
NOT_READ: dict[str, Any] = {**dict.fromkeys(PROFILE_FIELDS), UNAVAILABLE: True}

KEEP_SECONDS = 60.0
RETRY_SECONDS = 10.0
WAIT_SECONDS = 3.0
MAX_KEPT = 2000
ORG_NAME_MAX = 200  # as in the contract (OrganisationInput)


class UserLookup(Protocol):
    async def user(self, user_id: str) -> dict[str, Any] | None: ...


@dataclass(frozen=True)
class Profile:
    # repr=False: personal data must not reach a log through an object printed by accident.
    country: str | None = field(repr=False)
    department: str | None = field(repr=False)
    phone: str | None = field(repr=False)
    org_id: str | None
    organisation: str | None


def _text(value: Any) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


def placeholder_name(org_id: str) -> str:
    """The name `Directory.ensure_organisation` gives a record it knows only the id of."""
    return f"Organisation {org_id}"


def own_only(fields: dict[str, Any]) -> list[dict[str, str]]:
    """The errors for a `PATCH /me` that names something the sign-in service keeps (sent as null counts)."""
    kept_there = ("firstname", "lastname", *PROFILE_FIELDS)
    return [{"field": f, "message": "is changed in the sign-in service"} for f in kept_there if f in fields]


class SuiteProfiles:
    def __init__(
        self,
        api: UserLookup | None,
        organisations: Any,
        *,
        wait: float = WAIT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.api = api  # None: not configured (tests of other parts); nothing can be read
        self._organisations = organisations
        self._wait = wait
        self._clock = clock
        self._kept: dict[str, tuple[float, Profile | None]] = {}  # id -> (good until, profile or "not read")
        self._reading: dict[str, tuple[float, asyncio.Task[Profile | None]]] = {}  # id -> (started, the call)

    async def fill(self, view: dict[str, Any]) -> dict[str, Any]:
        """The account view with the three fields as the sign-in service has them; the view itself is not
        changed. Never raises for anything that service does or fails to do."""
        profile = await self._get(view["id"])
        if profile is None:
            return {**view, **NOT_READ}
        out = {**view, **{f: getattr(profile, f) for f in PROFILE_FIELDS}, UNAVAILABLE: False}
        if await self._name_organisation(profile) and profile.org_id == view.get("organisationId"):
            out["organisationName"] = profile.organisation
        return out

    # ------------------------------------------------------------------------------------------ reading

    async def _get(self, user_id: str) -> Profile | None:
        kept = self._kept.get(user_id)
        if kept is not None and self._clock() < kept[0]:
            return kept[1]
        running = self._reading.get(user_id)
        if running is None or running[1].done():
            self._reading[user_id] = (self._clock(), asyncio.create_task(self._read(user_id)))
        started, task = self._reading[user_id]
        # The wait counts from the start of the call, so a later caller does not wait the whole time again.
        # `asyncio.wait` leaves the call running when it gives up (or when this caller goes away): its answer
        # still serves the next request.
        done, _ = await asyncio.wait({task}, timeout=max(0.0, self._wait - (self._clock() - started)))
        return task.result() if done and not task.cancelled() else None

    async def _read(self, user_id: str) -> Profile | None:
        profile: Profile | None = None
        try:
            found = await self.api.user(user_id) if self.api is not None else None
            if found is not None:
                profile = Profile(
                    country=_text(found.get("country")),
                    department=_text(found.get("department")),
                    phone=_text(found.get("phone")),
                    org_id=_text(found.get("org_id")),
                    organisation=_text(found.get("organisation")),
                )
        except SuiteUnavailable:
            pass  # logged where the call is made
        except Exception as exc:  # whatever it is, the page works without these fields
            # The type only: a message could quote the answer.
            log.error("reading a profile from the sign-in service failed", extra={"error": type(exc).__name__})
        finally:
            self._reading.pop(user_id, None)
        self._keep(user_id, profile)
        return profile

    def _keep(self, user_id: str, profile: Profile | None) -> None:
        now = self._clock()
        if len(self._kept) >= MAX_KEPT:
            self._kept = {k: v for k, v in self._kept.items() if now < v[0]}
        while len(self._kept) >= MAX_KEPT:
            del self._kept[next(iter(self._kept))]  # oldest first
        self._kept.pop(user_id, None)
        self._kept[user_id] = (now + (RETRY_SECONDS if profile is None else KEEP_SECONDS), profile)

    # ------------------------------------------------------------------------------- the organisation's name

    async def _name_organisation(self, profile: Profile) -> bool:
        """Replace the placeholder with the real name; True when this call did. A record that has a name (from
        the migration, an admin, or an earlier call) never matches. Best effort: a failure waits for the next
        read."""
        org_id, name = profile.org_id, (profile.organisation or "")[:ORG_NAME_MAX].strip()
        if not org_id or not name:
            return False
        unnamed = {"id": org_id, "nameKnown": False, "name": placeholder_name(org_id)}
        named = {"name": name, "nameKnown": True, "updatedAt": datetime.now(UTC)}
        try:
            if await self._organisations.find_one(unnamed, {"_id": 0, "id": 1}) is None:
                return False
            try:
                res = await self._organisations.update_one(
                    unnamed, {"$set": {**named, "nameKey": name.lower()}, "$inc": {"version": 1}}
                )
            except DuplicateKeyError:
                # Another record has this name (`nameKey` is unique). People should still see the real name, so
                # it is shown, and the record keeps the key made from its id; an admin can merge the two.
                log.warning("two organisation records have the same name", extra={"organisationId": org_id})
                res = await self._organisations.update_one(unnamed, {"$set": named, "$inc": {"version": 1}})
            return bool(res.modified_count)
        except PyMongoError as exc:
            log.warning("an organisation could not be named", extra={"error": type(exc).__name__})
            return False
