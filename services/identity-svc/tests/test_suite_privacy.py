"""Personal-data rights with `AUTH_MODE=suite` (TR-PRIV-1): the typed-email confirmation of an erasure, the
export of this application's data only, and the retention purge of directory entries whose account at the
sign-in service is gone. Own mode's behaviour around the same routes is pinned at the end."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from identity_svc.jobs import GONE_REASON, Jobs
from identity_svc.privacy import DELETED, strip_account
from identity_svc.sessions import GONE_FIELD
from identity_svc.store import Store

from .conftest import GOOD_PW, Ctx
from .suite_ctx import SuiteCtx, person, suite  # noqa: F401
from .test_suite_signin import sign_in_error

SUB = "11111111-1111-4111-8111-111111111111"
EMAIL = "ada@example.org"
NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


def account(suite: SuiteCtx, sub: str = SUB) -> dict[str, Any]:  # noqa: F811
    (doc,) = suite.docs("accounts", {"id": sub})
    return doc


def me(suite: SuiteCtx, app: str = "shop") -> dict[str, str]:  # noqa: F811
    return {"Authorization": "Bearer " + suite.token(app)}


def admin(suite: SuiteCtx, **extra: str) -> dict[str, str]:  # noqa: F811
    return {"Authorization": "Bearer " + suite.provider.mint.token("admin", "ADM1"), **extra}


def api(suite: SuiteCtx) -> Any:  # noqa: F811
    return suite.browser("sia", new=True)


# ------------------------------------------------------------------------------------------- erasure


@pytest.mark.req("TR-PRIV-1")
def test_an_erasure_request_is_confirmed_with_the_accounts_email(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    h = me(suite)
    url = suite.url("/me/erasure-request")
    # No password is known here, so one cannot confirm anything.
    r = api(suite).post(url, headers=h, json={"password": GOOD_PW})
    assert r.status_code == 422, r.text
    assert r.json()["errors"] == [{"field": "email", "message": "is required"}]
    r = api(suite).post(url, headers=h, json={"email": "someone.else@example.org"})
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "VALIDATION_FAILED"
    assert r.json()["errors"][0]["field"] == "email"
    assert "erasureRequestedAt" not in account(suite)

    for typed in ("  Ada@Example.ORG ", EMAIL):
        assert api(suite).post(url, headers=h, json={"email": typed}).status_code == 202
    acc = account(suite)
    assert acc["erasureRequestedAt"]
    assert [e["type"] for e in acc["outbox"]] == ["user.erasure_requested"]
    assert len(suite.docs("auditlog", {"action": "privacy.erasure_requested"})) == 1
    # Asking does not sign the person out.
    assert suite.gateway("shop").status_code == 204


def test_a_non_ascii_confirmation_is_a_mismatch_not_an_error(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    r = api(suite).post(suite.url("/me/erasure-request"), headers=me(suite), json={"email": "ädä@example.org"})
    assert r.status_code == 422, r.text


@pytest.mark.req("TR-PRIV-1")
def test_an_admin_erases_only_after_typing_the_accounts_email(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    url = suite.url(f"/admin/accounts/{SUB}/erase")
    version = str(account(suite)["version"])
    h = admin(suite, **{"If-Match": version})
    for body in ({"reason": "asked for it"}, {"reason": "asked for it", "email": "other@example.org"}):
        r = api(suite).post(url, headers=h, json=body)
        assert r.status_code == 422, r.text
        assert r.json()["errors"][0]["field"] == "email"
    assert account(suite)["email"] == EMAIL
    assert len(suite.docs()) == 1

    r = api(suite).post(url, headers=h, json={"reason": "asked for it", "email": "ADA@example.org"})
    assert r.status_code == 204, r.text
    acc = account(suite)
    assert acc["firstname"] == DELETED
    assert acc["outbox"][-1]["type"] == "user.deleted"
    assert suite.docs() == []
    assert suite.docs("auditlog", {"action": "account.erased"})[0]["reason"] == "asked for it"


# ------------------------------------------------------------------------------------------- export


@pytest.mark.req("TR-PRIV-1")
def test_the_export_holds_this_applications_data_and_says_what_is_elsewhere(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    h = me(suite)
    patched = api(suite).patch(
        suite.url("/me"), headers={**h, "If-Match": str(account(suite)["version"])}, json={"phone": "+1 246 555 0100"}
    )
    assert patched.status_code == 200, patched.text

    r = api(suite).get(suite.url("/me/export"), headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["subjectId"] == SUB
    acc = body["sections"]["identity"]["account"]
    # This application's own data, and its copy of the name and email.
    assert acc["phone"] == "+1 246 555 0100"
    assert acc["email"] == EMAIL
    # Sign-in state is not held here, so it is not reported as if it were.
    assert "mfaEnabled" not in acc
    assert "verifiedAt" not in acc
    text = json.dumps(body["sections"])
    for word in ("passwordHash", "totp", "failedLogins", "lockouts", '"suite"'):
        assert word not in text
    held = body["heldElsewhere"]["signInService"]
    assert any("password" in line for line in held["holds"])
    assert any("sign-in history" in line.lower() for line in held["holds"])
    assert "sign-in service" in held["note"]
    assert len(suite.docs("auditlog", {"action": "privacy.exported"})) == 1


def test_the_admin_export_is_the_same_bundle(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    r = api(suite).get(suite.url(f"/admin/accounts/{SUB}/export"), headers=admin(suite))
    assert r.status_code == 200, r.text
    body = r.json()
    assert "mfaEnabled" not in body["sections"]["identity"]["account"]
    assert "signInService" in body["heldElsewhere"]


# ------------------------------------------------------------------------- gone at the sign-in service


def test_marking_an_account_as_gone_ends_its_sessions_and_starts_the_period(suite: SuiteCtx) -> None:  # noqa: F811
    suite.provider.add(person(roles={"stores": ["client"], "sia": ["storekeeper"]}))
    suite.sign_in("shop")
    suite.sign_in("sia")
    before = account(suite)

    assert suite.run(suite.sessions.account_gone(SUB, NOW)) is True
    assert suite.docs() == []
    assert suite.gateway("shop").status_code == 401
    acc = account(suite)
    assert acc["suite"]["goneAt"] == NOW
    assert acc["version"] == before["version"] + 1
    # The data stays until the retention job removes it.
    assert (acc["email"], acc["firstname"], acc["status"]) == (EMAIL, "Ada", "ACTIVE")
    assert acc["suite"]["roles"] == before["suite"]["roles"]

    # The same news again does not start the period again.
    assert suite.run(suite.sessions.account_gone(SUB, NOW + timedelta(days=30))) is False
    assert account(suite)["suite"]["goneAt"] == NOW


def test_marking_skips_unknown_and_erased_entries(suite: SuiteCtx) -> None:  # noqa: F811
    assert suite.run(suite.sessions.account_gone("22222222-2222-4222-8222-222222222222")) is False
    assert suite.docs("accounts") == []
    suite.sign_in("shop", person())
    suite.run(suite.db["accounts"].update_one({"id": SUB}, {"$set": {"deletedAt": NOW}}))
    assert suite.run(suite.sessions.directory.mark_gone(SUB)) is False
    assert "goneAt" not in account(suite)["suite"]


def test_the_mark_takes_the_current_time_by_default(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    assert suite.run(suite.sessions.account_gone(SUB)) is True
    assert abs((datetime.now(UTC) - account(suite)["suite"]["goneAt"]).total_seconds()) < 60


def test_a_sign_in_removes_a_mark_that_was_wrong(suite: SuiteCtx) -> None:  # noqa: F811
    suite.provider.add(person())
    suite.sign_in("shop")
    suite.run(suite.sessions.account_gone(SUB, NOW - timedelta(days=200)))
    version = account(suite)["version"]

    assert suite.sign_in("shop", browser=suite.browser("shop", new=True)).status_code == 302
    acc = account(suite)
    assert "goneAt" not in acc["suite"]
    assert acc["version"] == version + 1
    assert acc["suite"]["roles"] == {"stores": ["client"]}
    # ... so the retention job leaves the person alone.
    assert suite.run(Jobs(Store(suite.db)).purge_accounts(datetime.now(UTC))) == {"purged": 0, "removed": 0}
    assert account(suite)["email"] == EMAIL


@pytest.mark.req("TR-PRIV-1")
def test_entries_gone_for_90_days_are_purged_like_any_other(suite: SuiteCtx) -> None:  # noqa: F811
    other = "33333333-3333-4333-8333-333333333333"
    suite.sign_in("shop", person())
    suite.sign_in("sia", person(other, email="bob@example.org", name="Bob Recent", roles={"sia": ["storekeeper"]}))
    suite.run(suite.sessions.account_gone(SUB, NOW - timedelta(days=91)))
    suite.run(suite.sessions.account_gone(other, NOW - timedelta(days=89)))
    # Something else touched the old entry since; the period still runs from the mark.
    suite.run(suite.db["accounts"].update_one({"id": SUB}, {"$set": {"updatedAt": NOW}}))
    suite.run(
        suite.db["auditlog"].insert_one(
            {"id": "AUD1", "action": "x", "actor": {"id": SUB, "name": "Ada Example", "role": "user"}, "ip": "1.2.3.4"}
        )
    )
    jobs = Jobs(Store(suite.db))

    assert suite.run(jobs.purge_accounts(NOW)) == {"purged": 1, "removed": 0}
    acc = account(suite)
    assert acc["firstname"] == DELETED
    assert acc["lastname"] == DELETED
    assert acc["email"].endswith("@deleted.invalid")
    assert acc["addresses"] == []
    assert [e["type"] for e in acc["outbox"]] == ["user.deleted"]
    assert acc["outbox"][0]["payload"] == {"userId": SUB}
    (entry,) = suite.docs("auditlog", {"id": "AUD1"})
    assert entry["actor"]["name"] == DELETED
    assert "ip" not in entry
    (deleted,) = suite.docs("auditlog", {"action": "account.deleted"})
    assert deleted["reason"] == GONE_REASON
    assert account(suite, other)["firstname"] == "Bob"  # 89 days: not yet

    # A second run finds nothing new; once the relay has published the tombstone the document goes.
    assert suite.run(jobs.purge_accounts(NOW)) == {"purged": 0, "removed": 0}
    suite.run(suite.db["accounts"].update_one({"id": SUB}, {"$set": {"outbox": []}}))
    assert suite.run(jobs.purge_accounts(NOW)) == {"purged": 0, "removed": 1}
    assert suite.docs("accounts", {"id": SUB}) == []
    assert account(suite, other)["email"] == "bob@example.org"


def test_a_purged_entry_is_not_filled_again_while_it_exists(suite: SuiteCtx) -> None:  # noqa: F811
    suite.provider.add(person())
    suite.sign_in("shop")
    suite.run(suite.sessions.account_gone(SUB, NOW - timedelta(days=91)))
    suite.run(Jobs(Store(suite.db)).purge_accounts(NOW))
    assert sign_in_error(suite.sign_in("shop", browser=suite.browser("shop", new=True))) == "no_access"
    assert account(suite)["firstname"] == DELETED


def test_the_strip_does_nothing_once_the_mark_is_gone(suite: SuiteCtx) -> None:  # noqa: F811
    """The job read the entry, then the person signed in (mark removed): the conditional update must miss."""
    suite.sign_in("shop", person())
    suite.run(suite.sessions.account_gone(SUB, NOW - timedelta(days=91)))
    read_by_the_job = account(suite)
    suite.run(suite.db["accounts"].update_one({"id": SUB}, {"$unset": {GONE_FIELD: ""}}))
    done = suite.run(
        strip_account(
            Store(suite.db),
            read_by_the_job,
            NOW,
            actor={"id": "system", "name": "System", "role": "service"},
            action="account.deleted",
            reason=GONE_REASON,
            correlation_id="job-purge-x",
            only_if={GONE_FIELD: {"$lt": NOW - timedelta(days=90)}},
        )
    )
    assert done is False
    assert account(suite)["email"] == EMAIL
    assert suite.docs("auditlog", {"action": "account.deleted"}) == []


# ------------------------------------------------------------------------------------------- own mode


def test_own_mode_still_confirms_an_erasure_request_with_the_password(ctx: Ctx) -> None:
    ctx.seed_account("u@met.bb")
    h = ctx.bearer("u@met.bb")
    url = ctx.url("/me/erasure-request")
    # The email is no substitute for the password here.
    r = ctx.client.post(url, headers=h, json={"email": "u@met.bb"})
    assert r.status_code == 422, r.text
    assert r.json()["errors"] == [{"field": "password", "message": "is required"}]
    assert ctx.client.post(url, headers=h, json={"password": "not the password"}).status_code == 401
    assert "erasureRequestedAt" not in ctx.account("u@met.bb")
    assert ctx.client.post(url, headers=h, json={"password": GOOD_PW}).status_code == 202
    assert ctx.account("u@met.bb")["erasureRequestedAt"]


def test_own_mode_checks_the_email_of_an_erase_when_it_is_sent(ctx: Ctx) -> None:
    _, ah = ctx.admin()
    user = ctx.seed_account("u@met.bb")
    url = ctx.url(f"/admin/accounts/{user['id']}/erase")
    h = {**ah, "If-Match": "1"}
    r = ctx.client.post(url, headers=h, json={"reason": "asked", "email": "v@met.bb"})
    assert r.status_code == 422, r.text
    assert ctx.account("u@met.bb")["firstname"] != DELETED
    assert ctx.client.post(url, headers=h, json={"reason": "asked", "email": "u@met.bb"}).status_code == 204


def test_own_mode_export_is_unchanged(ctx: Ctx) -> None:
    ctx.seed_account("u@met.bb")
    body = ctx.client.get(ctx.url("/me/export"), headers=ctx.bearer("u@met.bb")).json()
    assert "heldElsewhere" not in body
    assert body["sections"]["identity"]["account"]["mfaEnabled"] is False
