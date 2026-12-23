"""Personal-data rights (TR-PRIV-1, BSD §8, SECURITY §10): export and erasure.

Erasure is shared by the 90-day retention purge (jobs.py) and an admin erasure on request. Both strip the
document in one conditional update that also queues `user.deleted`; the emptied document is removed by the
jobs once the relay has published the tombstone (the outbox lives on the document).
"""

from __future__ import annotations

import hmac
from datetime import datetime
from typing import Any

from cimh_common.errors import ProblemError
from cimh_common.outbox import new_event

from .store import Store
from .suite_profile import PROFILE_FIELDS

DELETED = "[deleted]"
AUDIT_EXPORT_LIMIT = 1000
# Fields of the account view that describe sign-in state. With `AUTH_MODE=suite` the sign-in service holds
# that state, so an export from here leaves them out.
SIGN_IN_FIELDS = ("mfaEnabled", "verifiedAt")


def held_elsewhere() -> dict[str, Any]:
    """What an export says about data this application does not hold (`AUTH_MODE=suite`)."""
    return {
        "signInService": {
            "holds": [
                "the account itself: name, email address, roles and organisation "
                "(this export shows the copy taken at the last sign-in)",
                "contact details: country, department and phone number",
                "password and two-step verification settings",
                "sign-in history: sign-ins, failed attempts, lockouts and role changes",
            ],
            "note": (
                "This export covers the data this application holds. The account and its sign-in records "
                "are kept by the sign-in service; ask CIMH for a copy of those."
            ),
        }
    }


def missing(field: str) -> ProblemError:
    return ProblemError(422, "VALIDATION_FAILED", errors=[{"field": field, "message": "is required"}])


def confirm_email(acc: dict[str, Any], typed: str | None, *, required: bool) -> None:
    """The typed confirmation must be the account's email address (case and outer spaces ignored)."""
    if typed is None:
        if required:
            raise missing("email")
        return
    # Bytes: compare_digest raises TypeError on non-ASCII str.
    if not hmac.compare_digest(typed.strip().lower().encode(), str(acc.get("email") or "").strip().lower().encode()):
        raise ProblemError(
            422,
            "VALIDATION_FAILED",
            "The email address does not match this account",
            errors=[{"field": "email", "message": "does not match the account's email address"}],
        )


def deleted_email(account_id: str) -> str:
    # Keeps the unique email index happy and frees the real address for a new sign-up.
    return f"deleted-{account_id.lower()}@deleted.invalid"


async def strip_account(
    store: Store,
    acc: dict[str, Any],
    t: datetime,
    *,
    actor: dict[str, Any],
    action: str,
    reason: str,
    correlation_id: str,
    version: int | None = None,
    only_if: dict[str, Any] | None = None,
) -> bool:
    """Remove the person's data from `acc`. False if it changed meanwhile (status/version, or it no longer
    matches `only_if`) or is already gone."""
    aid = acc["id"]
    evt = new_event("user.deleted", {"userId": aid}, correlation_id=correlation_id, actor_id=actor["id"])
    filt: dict[str, Any] = {**(only_if or {}), "id": aid, "status": acc["status"], "deletedAt": {"$exists": False}}
    if version is not None:
        filt["version"] = version
    # An entry written by a sign-in through the suite has none of these; one that does (an old import) loses
    # them. Told from the entry, not from AUTH_MODE: the retention job runs this too.
    suite_entry = "suite" in acc
    res = await store.accounts.update_one(
        filt,
        {
            "$set": {
                "deletedAt": t,
                "updatedAt": t,
                "email": deleted_email(aid),
                "firstname": DELETED,
                "lastname": DELETED,
                **({} if suite_entry else {"phone": None, "department": None}),
                "organisationText": None,
                "addresses": [],
                "image": None,
                "statusHistory": [],
            },
            "$unset": {
                "passwordHash": "",
                "legacyPasswordHash": "",
                "mfa": "",
                "totpSecretEnc": "",
                "failedLogins": "",
                "lockouts": "",
                "lockedUntil": "",
                "erasureRequestedAt": "",
                "defaults": "",
                **(dict.fromkeys(PROFILE_FIELDS, "") if suite_entry else {}),
            },
            "$inc": {"version": 1},
            "$push": {"outbox": evt.model_dump(mode="python")},
        },
    )
    if not res.modified_count:
        return False
    await store.temp.delete_many({"accountId": aid})
    # BSD §5.4: audit entries stay; the person's name and IP go. This is the only update svc_identity makes
    # on auditlog.
    await store.audit.update_many({"actor.id": aid}, {"$set": {"actor.name": DELETED}, "$unset": {"ip": ""}})
    await store.record_audit(
        actor=actor,
        action=action,
        entity_type="account",
        entity_id=aid,
        correlation_id=correlation_id,
        before=acc["status"],
        reason=reason,
    )
    return True


def _by(actor: dict[str, Any] | None, subject_id: str, *, for_admin: bool) -> str:
    actor = actor or {}
    if actor.get("id") == subject_id:
        return "you" if not for_admin else f"{actor.get('name', '')} (account holder)".strip()
    role = actor.get("role", "service")
    if for_admin:
        return f"{actor.get('name') or actor.get('id', '')} ({role})"
    return "system" if role == "service" else f"CIMH {role}"


def _status_by(actor: dict[str, Any] | None, subject_id: str, *, for_admin: bool) -> dict[str, Any]:
    actor = actor or {}
    if for_admin or actor.get("id") == subject_id:
        return actor
    role = actor.get("role", "service")
    return {"id": "", "name": _by(actor, subject_id, for_admin=False), "role": role}


async def audit_trail(store: Store, subject_id: str, *, for_admin: bool) -> list[dict[str, Any]]:
    from .service import iso

    cursor = (
        store.audit.find({"$or": [{"entity.id": subject_id}, {"actor.id": subject_id}]}, {"_id": 0})
        .sort("at", -1)
        .limit(AUDIT_EXPORT_LIMIT)
    )
    out = []
    async for d in cursor:
        item: dict[str, Any] = {
            "at": iso(d["at"]),
            "action": d["action"],
            "by": _by(d.get("actor"), subject_id, for_admin=for_admin),
            "reason": d.get("reason"),
        }
        for k in ("from", "to"):
            if k in d:
                item[k] = d[k]
        out.append(item)
    return out


def export_account_view(view: dict[str, Any], subject_id: str, *, for_admin: bool) -> dict[str, Any]:
    """Account view with staff identities hidden in the status history for a self-service export."""
    out = dict(view)
    out["statusHistory"] = [
        {**h, "by": _status_by(h.get("by"), subject_id, for_admin=for_admin)} for h in view.get("statusHistory", [])
    ]
    return out
