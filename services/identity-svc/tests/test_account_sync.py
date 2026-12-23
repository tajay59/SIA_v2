"""An account changes at the sign-in service (`AUTH_MODE=suite`): what `AccountSync` does to the entry, the
sessions and the events, the checks behind a refused refresh and a back-channel logout, and the reconcile job."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from cimh_common.testing import AsyncMongoMock
from identity_svc import jobs as jobs_module
from identity_svc.account_sync import (
    AccountSync,
    BackgroundChecks,
    ReconcileSettings,
    Unsettled,
    account_sync_from_env,
    reconcile,
)
from identity_svc.config import Settings
from identity_svc.jobs import Jobs
from identity_svc.main import build_app
from identity_svc.sessions import SessionService
from identity_svc.store import Store
from identity_svc.suite_api import SuiteUnavailable

from .suite_ctx import ORIGINS, SuiteCtx, person, suite  # noqa: F401
from .suite_provider import claims_of, make_secret
from .test_privacy import as_json, event_schema

SUB = "11111111-1111-4111-8111-111111111111"
OTHER = "33333333-3333-4333-8333-333333333333"
NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


class FakeApi:
    """`SuiteApi.user` from a table: True / False = `active`, None = 404, an exception = no answer."""

    def __init__(self, **people: Any) -> None:
        self.people: dict[str, Any] = {SUB: True, OTHER: True, **people}
        self.asked: list[str] = []
        self.after_answer: Callable[[], Coroutine[Any, Any, None]] | None = None  # runs once, before it arrives

    async def user(self, user_id: str) -> dict[str, Any] | None:
        self.asked.append(user_id)
        answer = self.people.get(user_id)
        if self.after_answer is not None:
            hook, self.after_answer = self.after_answer, None
            await hook()
        if isinstance(answer, Exception):
            raise answer
        return None if answer is None else {"user_id": user_id, "name": "Ada Example", "active": answer}


class World:
    def __init__(self, suite: SuiteCtx) -> None:  # noqa: F811
        self.suite = suite
        self.api = FakeApi()
        self.sync = AccountSync(suite.sessions, self.api)  # type: ignore[arg-type]
        suite.sign_in("shop", person())

    def check(self, sub: str = SUB) -> Any:
        return self.suite.run(self.sync.check(sub))

    def account(self, sub: str = SUB) -> dict[str, Any]:
        (doc,) = self.suite.docs("accounts", {"id": sub})
        return doc

    def events(self, sub: str = SUB) -> list[str]:
        return [e["type"] for e in self.account(sub)["outbox"]]

    def set(self, sub: str = SUB, **fields: Any) -> None:
        self.suite.run(self.suite.db["accounts"].update_one({"id": sub}, {"$set": fields}))


@pytest.fixture
def world(suite: SuiteCtx) -> World:  # noqa: F811
    return World(suite)


# ------------------------------------------------------------------------------------------------ one check


def test_nothing_changed_writes_and_publishes_nothing(world: World) -> None:
    before = world.account()
    assert world.check() == "active"
    assert world.account() == before
    assert len(world.suite.docs()) == 1


def test_a_disabled_account_is_suspended_once(world: World) -> None:
    world.api.people[SUB] = False
    assert world.check() == "inactive"
    assert world.suite.docs() == []
    acc = world.account()
    assert acc["status"] == "SUSPENDED"
    assert acc["statusHistory"][-1]["from"] == "ACTIVE"
    assert acc["statusHistory"][-1]["to"] == "SUSPENDED"
    assert "goneAt" not in acc["suite"]
    (evt,) = acc["outbox"]
    event_schema("user.suspended").validate(as_json(evt))
    assert evt["type"] == "user.suspended"
    assert (evt["payload"]["userId"], evt["payload"]["status"]) == (SUB, "SUSPENDED")
    for _ in range(3):
        assert world.check() == "inactive"
    assert world.account() == acc


def test_an_enabled_account_is_active_again(world: World) -> None:
    world.api.people[SUB] = False
    world.check()
    world.api.people[SUB] = True
    assert world.check() == "active"
    assert world.check() == "active"
    acc = world.account()
    assert acc["status"] == "ACTIVE"
    assert world.events() == ["user.suspended", "user.reactivated"]
    event_schema("user.reactivated").validate(as_json(acc["outbox"][-1]))
    assert acc["outbox"][-1]["payload"]["status"] == "ACTIVE"


def test_a_removed_account_is_suspended_now_and_deleted_once_by_the_purge(world: World) -> None:
    world.api.people[SUB] = None
    assert world.check() == "gone"
    marked = world.account()["suite"]["goneAt"]
    assert world.check() == "gone"
    acc = world.account()
    assert acc["suite"]["goneAt"] == marked
    assert acc["status"] == "SUSPENDED"
    assert world.events() == ["user.suspended"]
    assert world.suite.docs() == []
    jobs = Jobs(Store(world.suite.db))
    for _ in range(2):
        world.suite.run(jobs.purge_accounts(datetime.now(UTC) + timedelta(days=91)))
    assert world.events() == ["user.suspended", "user.deleted"]
    assert world.check() is None  # erased here: nobody to ask about


def test_an_account_disabled_first_and_removed_later_publishes_one_suspension(world: World) -> None:
    world.api.people[SUB] = False
    world.check()
    world.api.people[SUB] = None
    world.check()
    assert "goneAt" in world.account()["suite"]
    assert world.events() == ["user.suspended"]


@pytest.mark.parametrize(("answer", "status"), [(True, "ACTIVE"), (False, "SUSPENDED")])
def test_a_gone_mark_that_was_wrong_is_taken_off(world: World, answer: bool, status: str) -> None:
    world.api.people[SUB] = None
    world.check()
    world.api.people[SUB] = answer
    world.check()
    acc = world.account()
    assert "goneAt" not in acc["suite"]
    assert acc["status"] == status


def test_ids_that_are_not_the_sign_in_services_are_never_asked_about(world: World) -> None:
    """The API's client answers "unknown" for those, which would read as a removed account."""
    world.set(id="USR123")
    assert world.check("USR123") is None
    assert world.check(OTHER) is None  # no entry here
    assert world.api.asked == []


@pytest.mark.parametrize("answer", [SuiteUnavailable(), "yes"])
def test_no_usable_answer_changes_nothing(world: World, answer: Any) -> None:
    world.api.people[SUB] = answer
    before = world.account()
    with pytest.raises(SuiteUnavailable):
        world.check()
    assert world.account() == before
    assert len(world.suite.docs()) == 1


def test_an_answer_that_was_overtaken_is_corrected(world: World) -> None:
    """Process A is told "not active" and is slow; meanwhile the account is enabled and process B, told
    "active", finds the entry in order. A writes last, asks again and puts it right."""
    b = AccountSync(world.suite.sessions, world.api)  # type: ignore[arg-type]
    world.api.people[SUB] = False

    async def meanwhile() -> None:
        world.api.people[SUB] = True
        assert await b.check(SUB) == "active"

    world.api.after_answer = meanwhile
    assert world.check() == "active"
    assert world.account()["status"] == "ACTIVE"
    assert world.events() == ["user.suspended", "user.reactivated"]


def test_two_processes_told_the_same_publish_once(world: World) -> None:
    b = AccountSync(world.suite.sessions, world.api)  # type: ignore[arg-type]
    world.api.people[SUB] = False

    async def meanwhile() -> None:
        assert await b.check(SUB) == "inactive"

    world.api.after_answer = meanwhile
    assert world.check() == "inactive"
    assert world.events() == ["user.suspended"]
    assert world.account()["version"] == 2


def test_an_entry_that_never_settles_gives_up(world: World) -> None:
    async def flip(user_id: str) -> dict[str, Any]:
        world.api.asked.append(user_id)
        return {"active": len(world.api.asked) % 2 == 0}

    world.api.user = flip  # type: ignore[method-assign,assignment]
    with pytest.raises(Unsettled):
        world.check()


# ------------------------------------------------------------------------------------------------- sign-in


def test_a_sign_in_of_a_suspended_entry_is_published(world: World) -> None:
    world.api.people[SUB] = False
    world.check()
    world.suite.provider.people[SUB].email = "new@example.org"
    world.suite.sign_in("shop")
    world.suite.sign_in("shop")
    acc = world.account()
    assert acc["status"] == "ACTIVE"
    assert world.events() == ["user.suspended", "user.reactivated"]
    evt = as_json(acc["outbox"][-1])
    event_schema("user.reactivated").validate(evt)
    assert evt["payload"]["status"] == "ACTIVE"
    assert evt["payload"]["email"] == "new@example.org"


def test_a_sign_in_out_of_another_state_publishes_nothing(world: World) -> None:
    world.set(status="EXPIRED")
    world.suite.sign_in("shop")
    assert world.account()["status"] == "ACTIVE"
    assert world.events() == []


def test_two_sign_ins_at_once_publish_the_return_once(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.set(status="SUSPENDED")
    directory = world.suite.sessions.directory
    real = directory.accounts.update_one
    first = [True]

    async def raced(filt: dict[str, Any], update: dict[str, Any], **kw: Any) -> Any:
        if first:  # the other sign-in writes between this one's read and its write
            first.clear()
            await real(filt, update, **kw)
        return await real(filt, update, **kw)

    monkeypatch.setattr(directory.accounts, "update_one", raced)
    assert world.suite.sign_in("shop").status_code == 302
    assert world.account()["status"] == "ACTIVE"
    assert world.events() == ["user.reactivated"]


# --------------------------------------------------------------------------------- new roles: forced refresh


def test_expired_access_gives_the_new_roles_on_the_next_call(suite: SuiteCtx) -> None:  # noqa: F811
    ada = suite.provider.add(person(roles={"sia": ["storekeeper"]}))
    suite.sign_in("sia")
    ada.roles = {"sia": ["sia_admin"]}
    assert claims_of(suite.token("sia"))["roles"] == ["storekeeper"]
    suite.run(suite.sessions.expire_access(SUB))
    assert claims_of(suite.token("sia"))["roles"] == ["sia_admin"]  # still signed in
    (acc,) = suite.docs("accounts", {"id": SUB})
    assert acc["role"] == "admin"
    assert suite.provider.refresh_count() == 1


def test_expiring_waits_for_a_refresh_under_way(suite: SuiteCtx) -> None:  # noqa: F811
    """The refresh may have been answered with the old roles before the change: its result is expired too, and
    its lease is left alone."""
    suite.sign_in("shop", person())
    sessions = suite.db["sessions"]

    async def run() -> None:
        until = datetime.now(UTC) + timedelta(seconds=30)
        await sessions.update_one({}, {"$set": {"lease": {"owner": "b", "until": until}}})
        task = asyncio.create_task(suite.sessions.expire_access(SUB))
        await asyncio.sleep(0.05)
        doc = await sessions.find_one({})
        assert doc["lease"]["owner"] == "b"
        assert doc["accessExp"] > datetime.now(UTC)
        await sessions.update_one({"lease.owner": "b"}, {"$unset": {"lease": ""}})
        await asyncio.wait_for(task, 5)
        assert (await sessions.find_one({}))["accessExp"] <= datetime.now(UTC)

    suite.run(run())


# --------------------------------------------------------------------- refused refresh, back-channel logout


def seen(world: World) -> list[str]:
    calls: list[str] = []
    world.suite.sessions.on_ended_there = calls.append
    return calls


def test_a_refused_refresh_asks_for_a_check(world: World) -> None:
    calls = seen(world)
    world.suite.provider.token_error = (400, "invalid_grant")
    world.suite.expire_access()
    assert world.suite.gateway("shop").status_code == 401
    assert calls == [SUB]


@pytest.mark.parametrize("claims", [("sid",), ("sub",), ("sid", "sub")])
def test_a_back_channel_logout_asks_for_a_check(world: World, claims: tuple[str, ...]) -> None:
    known = {"sid": str(claims_of(world.suite.token("shop"))["sid"]), "sub": SUB}
    calls = seen(world)
    token = world.suite.provider.logout_token("stores", **{c: known[c] for c in claims})
    for _ in range(2):
        assert world.suite.run(world.suite.sessions.backchannel_logout(token)) in (0, 1)
    # The second time the session is gone, and with a `sid` alone nobody can say whose it was.
    assert calls == ([SUB] if claims == ("sid",) else [SUB, SUB])


def test_signing_out_here_asks_for_none(world: World) -> None:
    calls = seen(world)
    world.suite.run(world.suite.sessions.end(world.suite.handle("shop"), "shop"))
    assert calls == []


@pytest.mark.parametrize(("active", "events"), [(True, []), (False, ["user.suspended"])])
def test_the_app_runs_the_check_beside_the_answer(world: World, active: bool, events: list[str]) -> None:
    """An ordinary sign-out publishes nothing; a disabled account does. The sender is answered before that."""
    world.api.people[SUB] = active
    s = world.suite
    app = build_app(
        s.settings,
        db=s.db,
        provider_transport=s.provider.transport(),
        configure_logs=False,
        suite_api=world.api,  # type: ignore[arg-type]
    )
    token = s.provider.logout_token("stores", sub=SUB)

    async def run() -> None:
        gate = asyncio.Event()
        world.api.after_answer = gate.wait  # type: ignore[assignment]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=ORIGINS["shop"]) as client:
            r = await client.post(s.url("/auth/backchannel-logout"), data={"logout_token": token})
        assert r.status_code == 200
        assert (await s.db["accounts"].find_one({"id": SUB}))["status"] == "ACTIVE"
        gate.set()
        await app.state.account_checks.drain()

    asyncio.run(run())
    assert world.events() == events


def test_without_the_api_nothing_is_wired(world: World) -> None:
    assert world.suite.app.state.account_checks is None


def test_a_background_check_that_fails_hangs_or_is_one_too_many(world: World, caplog: pytest.LogCaptureFixture) -> None:
    class Slow:
        started = 0

        async def check(self, sub: str) -> None:
            Slow.started += 1
            if Slow.started == 1:
                raise RuntimeError(f"cannot handle {sub} ada@example.org")
            await asyncio.sleep(60)

    async def run() -> None:
        checks = BackgroundChecks(Slow(), timeout=0.05, limit=2)  # type: ignore[arg-type]
        for _ in range(3):
            checks.start(SUB)
        await checks.drain()
        checks.start(SUB)
        await asyncio.sleep(0)
        await checks.close()
        await asyncio.sleep(0)
        assert not checks._tasks

    with caplog.at_level(logging.DEBUG):
        asyncio.run(run())
    assert Slow.started == 3
    assert "RuntimeError" in caplog.text
    assert "TimeoutError" in caplog.text
    assert "left out" in caplog.text
    assert SUB not in caplog.text
    assert "ada@" not in caplog.text


# ----------------------------------------------------------------------------------------------- reconcile


async def no_sleep(_: float) -> None:
    return None


def entries(world: World, n: int) -> list[str]:
    """`n` more entries, copies of Ada's."""
    ids = [f"{i:08d}-0000-4000-8000-000000000000" for i in range(1, n + 1)]
    base = {k: v for k, v in world.account().items() if k != "_id"}
    docs = [{**base, "id": i, "email": f"{i}@example.org", "suite": {"roles": {}}, "outbox": []} for i in ids]
    world.suite.run(world.suite.db["accounts"].insert_many(docs))
    world.api.people.update(dict.fromkeys(ids, True))
    return ids


def walk(world: World, at: datetime = NOW, **settings: Any) -> dict[str, int]:
    return dict(world.suite.run(reconcile(world.sync, ReconcileSettings(**settings), at=at, sleep=no_sleep)))


def test_reconcile_finds_what_no_event_said(world: World) -> None:
    a, b, c = entries(world, 3)
    world.set(id="USR1", sub=c)  # not an id of the sign-in service: never asked about
    world.api.people.update({a: None, b: False})
    version = world.account()["version"]
    assert walk(world) == {"checked": 3, "changed": 2, "failed": 0, "unanswered": 0}
    assert "goneAt" in world.account(a)["suite"]
    assert world.events(a) == world.events(b) == ["user.suspended"]
    assert world.account()["version"] == version  # bookkeeping makes no new version
    assert "USR1" not in world.api.asked


def test_reconcile_takes_a_few_at_a_time_and_goes_round(world: World) -> None:
    ids = {SUB, *entries(world, 4)}
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    s = ReconcileSettings(batch=2)
    world.suite.run(reconcile(world.sync, s, at=NOW, sleep=sleep))
    assert slept == [0.2]
    assert len(set(world.api.asked)) == 2
    walk(world, NOW + timedelta(minutes=15), batch=2)
    walk(world, NOW + timedelta(minutes=30), batch=2)
    assert sorted(world.api.asked) == sorted(ids)  # each once
    assert walk(world, NOW + timedelta(minutes=45))["checked"] == 0
    assert walk(world, NOW + timedelta(hours=26))["checked"] == 5


def test_reconcile_stops_at_the_first_question_without_an_answer(world: World) -> None:
    ids = entries(world, 3)
    world.api.people.update(dict.fromkeys([SUB, *ids], SuiteUnavailable()))
    assert walk(world) == {"checked": 0, "changed": 0, "failed": 0, "unanswered": 1}
    assert len(world.api.asked) == 1


def test_reconcile_does_not_believe_that_everybody_is_gone(world: World, caplog: pytest.LogCaptureFixture) -> None:
    ids = entries(world, 4)
    world.api.people = {}
    assert walk(world, max_gone=3)["changed"] == 0
    assert "ACCOUNT_CHECK_MAX_GONE" in caplog.text
    assert all(world.account(i)["status"] == "ACTIVE" for i in [SUB, *ids])
    assert walk(world, max_gone=5)["changed"] == 5


def test_reconcile_goes_past_an_entry_that_fails(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    (a,) = entries(world, 1)
    world.api.people.update({SUB: False, a: False})
    real = world.sync.check

    async def check(sub: str) -> Any:
        if sub == a:
            raise ValueError(sub)
        return await real(sub)

    monkeypatch.setattr(world.sync, "check", check)
    assert walk(world) == {"checked": 2, "changed": 1, "failed": 1, "unanswered": 0}


# --------------------------------------------------------------------------------------- processes and jobs


def suite_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "suite")
    monkeypatch.setenv("SUITE_API_URL", "https://a.test")
    monkeypatch.setenv("SERVICE_TOKEN_URL", "https://a.test/token")
    monkeypatch.setenv("SERVICE_SECRET", make_secret("identity"))


def test_the_processes_need_only_the_internal_api(monkeypatch: pytest.MonkeyPatch) -> None:
    db = AsyncMongoMock()
    suite_env(monkeypatch)
    for name in ("DATA_KEY", "OIDC_CLIENT_SECRET_SHOP", "REDIS_URL"):
        monkeypatch.delenv(name, raising=False)
    sync = account_sync_from_env(db)
    assert sync is not None
    assert isinstance(sync.sessions, SessionService)
    assert sync.api.urls == ["https://a.test"]
    assert logging.getLogger("httpx").level == logging.WARNING  # its INFO lines hold the URL, so the id
    assert Settings.for_account_checks().service_client_id == "stores-identity"
    monkeypatch.delenv("SUITE_API_URL")
    assert account_sync_from_env(db) is None
    suite_env(monkeypatch)
    monkeypatch.setenv("AUTH_MODE", "own")
    assert account_sync_from_env(db) is None


def test_reconcile_settings_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ReconcileSettings.from_env() == ReconcileSettings()
    monkeypatch.setenv("ACCOUNT_CHECK_BATCH", "7")
    monkeypatch.setenv("ACCOUNT_CHECK_HOURS", "12")
    monkeypatch.setenv("ACCOUNT_CHECK_MAX_GONE", "9")
    s = ReconcileSettings.from_env()
    assert (s.batch, s.every, s.max_gone) == (7, timedelta(hours=12), 9)


@pytest.mark.parametrize("with_sync", [True, False])
def test_the_jobs_process_runs_it_in_suite_mode_only(
    world: World, monkeypatch: pytest.MonkeyPatch, with_sync: bool
) -> None:
    db = world.suite.db

    async def nothing(*_: Any) -> bool:
        return True

    monkeypatch.setenv("MONGO_URL", "mongodb://unused")
    monkeypatch.setattr("pymongo.AsyncMongoClient", lambda *a, **kw: {"inventory": db})
    monkeypatch.setattr("cimh_common.schema_step.check_at_start", nothing)
    monkeypatch.setattr("cimh_common.logging.configure_logging", lambda *a: None)
    monkeypatch.setattr(jobs_module, "account_sync_from_env", lambda _: world.sync if with_sync else None)
    asyncio.run(jobs_module.main(once=True))
    assert world.api.asked == ([SUB] if with_sync else [])
