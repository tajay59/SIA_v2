"""Sign-ups waiting for a decision, in `AUTH_MODE=suite` (SIA A-16).

    GET  /admin/registrations                sign-ups of SHOP and SIA that wait, oldest first
    POST /admin/registrations/{id}/approve   an organisation (on record, or a new one's name) and a role
    POST /admin/registrations/{id}/reject    a reason

The suite's sign-in service keeps the sign-ups and makes the decision (`suite_api.py`); it also mails the person
and records who decided. This module passes an admin's decision on and keeps the directory in step:

- The approver is the `sub` of the checked token. The bodies have no such field and refuse unknown ones.
- `organisationId` is a record of our own directory, whose ids are that service's `org_id`s in this mode.
- An approval never makes an administrator: `ROLES` is the whole list of what can be given here.
- Once that service has answered, the decision stands. What is written here afterwards (the new organisation's
  record, the audit entry) is logged when it fails and never turns the answer into an error.
- When that service gives no usable answer to a decision, nobody here knows whether it was made: the 503 says
  so (`DECISION_UNCONFIRMED`), and the admin looks at the list again before deciding again.

None of these exist in `AUTH_MODE=own` (404): there the sign-ups are this service's own accounts.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import Field
from pymongo.errors import DuplicateKeyError

from cimh_common.auth import AUD_SHOP, AUD_SIA, ROLE_CLIENT, SIA_STAFF_ROLES, Principal
from cimh_common.authz import require_admin
from cimh_common.errors import ProblemError, conflict, forbidden

from .api import ReasonIn, Strict, cid, svc
from .service import IdentityService
from .session_api import suite_mode_only
from .sessions import Directory, split_name, utcnow
from .suite_api import SuiteApi, SuiteRefused, SuiteUnavailable

log = logging.getLogger("identity.registrations")

# Our two applications, by the name this API gives them; that service knows each by its client id (a setting).
APPS = {"shop": AUD_SHOP, "sia": AUD_SIA}
# What each choice on A-16 gives. Staff get every staff role: this application knows one kind of staff, and the
# migrated staff accounts hold the same three. An administrator is made in the sign-in service only.
ROLES: dict[str, dict[str, tuple[str, ...]]] = {
    "user": {AUD_SHOP: (ROLE_CLIENT,)},
    "staff": {AUD_SIA: tuple(sorted(SIA_STAFF_ROLES))},
}


class ApproveRegistrationIn(Strict):
    organisationId: str | None = Field(default=None, min_length=1, max_length=100)
    newOrganisationName: str | None = Field(default=None, max_length=200)
    role: Literal["user", "staff"]


def _text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def registration_view(r: dict[str, Any], apps: dict[str, str]) -> dict[str, Any]:
    first, last = split_name(_text(r.get("name")) or "")
    given, family = _text(r.get("given_name")), _text(r.get("family_name"))
    if given or family:
        first, last = given or "", family or ""
    return {
        "id": r["user_id"],
        "firstname": first,
        "lastname": last,
        "email": _text(r.get("email")) or "",
        "organisationText": _text(r.get("requested_org")),
        "country": _text(r.get("country")),
        "department": _text(r.get("department")),
        "phone": _text(r.get("phone")),
        "app": apps.get(str(r.get("signup_client"))),
        "createdAt": _text(r.get("created_at")),
    }


def _refused(exc: SuiteRefused) -> ProblemError:
    """The sign-in service's refusal of a decision, with its own sentence where it gave one."""
    if exc.status == 403:
        return forbidden(exc.message or "The sign-in service does not let you decide this", "APPROVER_NOT_ALLOWED")
    if exc.status == 404:
        return ProblemError(
            404, "REGISTRATION_NOT_PENDING", exc.message or "This sign-up is not waiting for a decision any more"
        )
    if exc.status == 409:
        return conflict("DUPLICATE", exc.message or "An organisation with this name exists")
    return ProblemError(422, "VALIDATION_FAILED", exc.message or "The sign-in service did not accept the decision")


def _unconfirmed() -> ProblemError:
    return ProblemError(
        503,
        "DECISION_UNCONFIRMED",
        "The sign-in service did not confirm the decision: it may or may not have been made. "
        "Look at the list again before deciding again.",
    )


class Registrations:
    def __init__(self, api: SuiteApi, identity: IdentityService) -> None:
        self.api = api
        self.identity = identity
        self.directory = Directory(identity.store.db)
        self.apps = {identity.s.oidc_clients[app].client_id: name for app, name in APPS.items()}

    async def pending(self, me: Principal) -> list[dict[str, Any]]:
        try:
            found = await self.api.registrations(me.sub, tuple(self.apps))
        except SuiteRefused as exc:
            if exc.status == 403:
                raise _refused(exc) from exc
            log.error("the sign-in service refused the list of sign-ups", extra={"status": exc.status})
            raise _list_unavailable() from exc
        except SuiteUnavailable as exc:
            raise _list_unavailable() from exc
        return [registration_view(r, self.apps) for r in found if _text(r.get("user_id"))]

    async def approve(self, me: Principal, registration_id: str, body: ApproveRegistrationIn, trace: str) -> Any:
        name = (body.newOrganisationName or "").strip() or None
        if (body.organisationId is None) == (name is None):
            message = "give either an organisation on record or a new organisation's name"
            raise ProblemError(422, "VALIDATION_FAILED", errors=[{"field": "organisationId", "message": message}])
        if body.organisationId is not None:
            await self.identity._active_org(body.organisationId)
        answer = await self._decide(
            "approve",
            registration_id,
            self.api.approve(
                registration_id,
                approver=me.sub,
                roles=ROLES[body.role],
                org_id=body.organisationId,
                new_org=name,
            ),
        )
        registration_id = _text(answer.get("user_id")) or registration_id
        org_id = _text(answer.get("org_id")) or body.organisationId
        if name is not None and org_id is not None:
            await self._afterwards("directory record", registration_id, lambda: self._record_org(org_id, name))
        after = {"organisationId": org_id, "role": body.role}
        await self._audit(me, "account.approved", registration_id, trace, after)
        return {"id": registration_id, "status": "ACTIVE", "organisationId": org_id}

    async def reject(self, me: Principal, registration_id: str, reason: str, trace: str) -> Any:
        reason = reason.strip()
        if len(reason) < 3:
            raise ProblemError(422, "VALIDATION_FAILED", errors=[{"field": "reason", "message": "required to reject"}])
        answer = await self._decide(
            "reject", registration_id, self.api.reject(registration_id, approver=me.sub, reason=reason)
        )
        registration_id = _text(answer.get("user_id")) or registration_id
        await self._audit(me, "account.rejected", registration_id, trace)
        return {"id": registration_id, "status": "REJECTED"}

    async def _decide(self, what: str, registration_id: str, call: Awaitable[dict[str, Any]]) -> dict[str, Any]:
        try:
            return await call
        except SuiteRefused as exc:
            raise _refused(exc) from exc
        except SuiteUnavailable as exc:
            log.warning("a decision on a sign-up is unconfirmed", extra={"decision": what, "account": registration_id})
            raise _unconfirmed() from exc

    async def _afterwards(self, what: str, registration_id: str, write: Callable[[], Awaitable[None]]) -> None:
        """A write that follows a decision which already stands."""
        try:
            await write()
        except Exception:
            log.exception("%s not written after a decision", what, extra={"account": registration_id})

    async def _record_org(self, org_id: str, name: str) -> None:
        """The new organisation's record, with its name. The person may have signed in already, which leaves a
        placeholder: that is what gets the name. A record that has a name keeps it."""
        await self.directory.ensure_organisation(org_id)
        named = {"name": name, "nameKnown": True, "updatedAt": utcnow()}
        unnamed = {"id": org_id, "nameKnown": False}
        try:
            await self.directory.organisations.update_one(
                unnamed, {"$set": {**named, "nameKey": name.lower()}, "$inc": {"version": 1}}
            )
        except DuplicateKeyError:
            # Another record here has this name (the sign-in service does not know that one). The person belongs
            # to the new one, so both stay; the placeholder's key, which cannot clash, tells them apart.
            log.warning("two organisation records have the same name", extra={"organisation": org_id})
            await self.directory.organisations.update_one(unnamed, {"$set": named, "$inc": {"version": 1}})

    async def _audit(
        self, me: Principal, action: str, registration_id: str, trace: str, after: dict[str, Any] | None = None
    ) -> None:
        """Ids only: the person has no entry here yet, so nothing would remove a name or an address later. The
        reason of a rejection is free text about them and stays with the sign-in service."""

        async def write() -> None:
            await self.identity.store.record_audit(
                actor={"id": me.sub, "name": me.sub, "role": me.role},
                action=action,
                entity_type="account",
                entity_id=registration_id,
                correlation_id=trace,
                after=after,
            )

        await self._afterwards("audit entry", registration_id, write)


def _list_unavailable() -> ProblemError:
    return ProblemError(503, "DEPENDENCY_UNAVAILABLE", "The sign-in service did not answer; try again in a moment")


def registrations(request: Request) -> Registrations:
    api: SuiteApi | None = request.app.state.suite_api
    if api is None:
        raise ProblemError(503, "DEPENDENCY_UNAVAILABLE", "The sign-in service's internal API is not configured")
    return Registrations(api, svc(request))


# The mode first: in own mode these do not exist, whoever asks.
router = APIRouter(prefix="/admin/registrations", tags=["admin-accounts"], dependencies=[Depends(suite_mode_only)])


@router.get("")
async def list_registrations(request: Request, me: Principal = Depends(require_admin)) -> dict[str, Any]:
    return {"items": await registrations(request).pending(me)}


@router.post("/{registrationId}/approve")
async def approve_registration(
    registrationId: str, body: ApproveRegistrationIn, request: Request, me: Principal = Depends(require_admin)
) -> Any:
    return await registrations(request).approve(me, registrationId, body, cid(request))


@router.post("/{registrationId}/reject")
async def reject_registration(
    registrationId: str, body: ReasonIn, request: Request, me: Principal = Depends(require_admin)
) -> Any:
    return await registrations(request).reject(me, registrationId, body.reason, cid(request))
