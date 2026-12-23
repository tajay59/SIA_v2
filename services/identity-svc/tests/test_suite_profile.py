"""Country, department and phone in `AUTH_MODE=suite` (`suite_profile.py`): read from the sign-in service for the
answer, kept for a minute, never stored; and the organisation's name that comes with them."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest
from pymongo.errors import PyMongoError

from cimh_common.testing import AsyncMongoMock
from identity_svc import suite_profile
from identity_svc.sessions import Directory
from identity_svc.suite_api import SuiteUnavailable
from identity_svc.suite_profile import NOT_READ, PROFILE_FIELDS, SuiteProfiles

from .conftest import Ctx
from .suite_ctx import SuiteCtx, person, suite  # noqa: F401

SUB = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
PROFILE = {"country": "GD", "department": "Hydrology", "phone": "+1 246 555 0100"}
ADDRESS = {"line1": "1 Husbands", "city": "St James", "country": "BB", "firstname": "Ada", "lastname": "Example",
           "email": "ada@example.org"}  # fmt: skip


class SignInService:
    """`user()` of the internal API: a person, an outage, or a call that hangs until `release` is set."""

    def __init__(self, **fields: Any) -> None:
        self.answer: dict[str, Any] | None = {
            "user_id": SUB, "name": "Ada Example", "active": True, "org_id": "org-1", "organisation": "Met Office",
            **PROFILE, **fields}  # fmt: skip
        self.error: Exception | None = None
        self.release: asyncio.Event | None = None
        self.calls: list[str] = []

    async def user(self, user_id: str) -> dict[str, Any] | None:
        self.calls.append(user_id)
        if self.release is not None:
            await self.release.wait()
        if self.error is not None:
            raise self.error
        return self.answer


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def connect(suite: SuiteCtx, api: SignInService) -> Clock:  # noqa: F811
    clock = Clock()
    suite.app.state.suite_profiles = SuiteProfiles(api, suite.db["organisations"], clock=clock)
    return clock


def me(suite: SuiteCtx) -> dict[str, str]:  # noqa: F811
    return {"Authorization": "Bearer " + suite.token("shop")}


def admin(suite: SuiteCtx) -> dict[str, str]:  # noqa: F811
    return {"Authorization": "Bearer " + suite.provider.mint.token("admin", "ADM1")}


def get(suite: SuiteCtx, path: str, headers: dict[str, str]) -> dict[str, Any]:  # noqa: F811
    r = suite.browser("shop", new=True).get(suite.url(path), headers=headers)
    assert r.status_code == 200, r.text
    return dict(r.json())


def patch(suite: SuiteCtx, body: dict[str, Any]) -> Any:  # noqa: F811
    (acc,) = suite.docs("accounts", {"id": SUB})
    h = {**me(suite), "If-Match": str(acc["version"])}
    return suite.browser("shop", new=True).patch(suite.url("/me"), headers=h, json=body)


# ------------------------------------------------------------------------------------------- the routes


def test_me_and_the_admin_record_show_what_the_sign_in_service_holds(suite: SuiteCtx) -> None:  # noqa: F811
    api = SignInService()
    connect(suite, api)
    suite.sign_in("shop", person())
    assert api.calls == []  # signing in asks nothing
    for body in (get(suite, "/me", me(suite)), get(suite, f"/admin/accounts/{SUB}", admin(suite))):
        assert {f: body[f] for f in PROFILE_FIELDS} == PROFILE
        assert body["profileUnavailable"] is False
    assert api.calls == [SUB]  # the second answer came from the cache
    # The list makes no calls: its rows carry none of the three.
    (row,) = get(suite, "/admin/accounts", admin(suite))["items"]
    assert not {*PROFILE_FIELDS, "profileUnavailable"} & set(row)
    assert api.calls == [SUB]


def test_not_given_is_told_apart_from_not_read(suite: SuiteCtx) -> None:  # noqa: F811
    api = SignInService(country=None, department="  ", phone=None)
    clock = connect(suite, api)
    suite.sign_in("shop", person())
    body = get(suite, "/me", me(suite))
    assert [body[f] for f in PROFILE_FIELDS] == [None, None, None]
    assert body["profileUnavailable"] is False

    clock.now += 61
    api.error = SuiteUnavailable()
    body = get(suite, "/me", me(suite))
    assert [body[f] for f in PROFILE_FIELDS] == [None, None, None]
    assert body["profileUnavailable"] is True
    assert body["email"] == "ada@example.org"  # the rest of the page is there


def test_without_an_answer_nothing_stored_is_shown_instead(suite: SuiteCtx) -> None:  # noqa: F811
    api = SignInService()
    api.error = SuiteUnavailable()
    connect(suite, api)
    suite.sign_in("shop", person())
    suite.run(suite.db["accounts"].update_one({"id": SUB}, {"$set": PROFILE}))
    for body in (get(suite, "/me", me(suite)), get(suite, f"/admin/accounts/{SUB}", admin(suite))):
        assert {k: body[k] for k in NOT_READ} == NOT_READ


def test_nothing_is_stored_and_the_answer_to_a_change_is_filled_too(suite: SuiteCtx) -> None:  # noqa: F811
    connect(suite, SignInService())
    suite.sign_in("shop", person())
    get(suite, "/me", me(suite))
    r = patch(suite, {"addresses": [ADDRESS]})
    assert r.status_code == 200, r.text
    assert {f: r.json()[f] for f in PROFILE_FIELDS} == PROFILE  # the web app shows this answer from now on
    assert r.json()["addresses"][0]["country"] == "BB"
    (acc,) = suite.docs("accounts")
    assert not set(PROFILE_FIELDS) & set(acc)
    text = json.dumps([suite.docs(c) for c in ("accounts", "auditlog", "sessions", "organisations")], default=str)
    assert "Hydrology" not in text
    assert "555 0100" not in text


@pytest.mark.parametrize("field", ["firstname", "lastname", *PROFILE_FIELDS])
def test_fields_of_the_sign_in_service_are_refused(suite: SuiteCtx, field: str) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    (before,) = suite.docs("accounts")
    r = patch(suite, {field: "BB", "addresses": [ADDRESS]})
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "VALIDATION_FAILED"
    assert [e["field"] for e in r.json()["errors"]] == [field]
    assert suite.docs("accounts") == [before]


def test_null_is_refused_as_well_and_every_field_is_named(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    r = patch(suite, dict.fromkeys(PROFILE_FIELDS))
    assert r.status_code == 422, r.text
    assert [e["field"] for e in r.json()["errors"]] == list(PROFILE_FIELDS)


def test_the_export_leaves_them_out_and_says_who_holds_them(suite: SuiteCtx) -> None:  # noqa: F811
    connect(suite, SignInService())
    suite.sign_in("shop", person())
    suite.run(suite.db["accounts"].update_one({"id": SUB}, {"$set": PROFILE}))  # an old import
    body = get(suite, "/me/export", me(suite))
    assert not {*PROFILE_FIELDS, "profileUnavailable"} & set(body["sections"]["identity"]["account"])
    assert "Hydrology" not in json.dumps(body)
    assert any("country, department and phone" in line for line in body["heldElsewhere"]["signInService"]["holds"])


def test_erasing_removes_them_from_an_entry_that_had_them(suite: SuiteCtx) -> None:  # noqa: F811
    suite.sign_in("shop", person())
    suite.run(suite.db["accounts"].update_one({"id": SUB}, {"$set": PROFILE}))
    r = suite.browser("sia", new=True).post(
        suite.url(f"/admin/accounts/{SUB}/erase"),
        headers={**admin(suite), "If-Match": "1"},
        json={"reason": "asked for it", "email": "ada@example.org"},
    )
    assert r.status_code == 204, r.text
    (acc,) = suite.docs("accounts")
    assert not set(PROFILE_FIELDS) & set(acc)


def test_own_mode_keeps_the_fields_on_the_account(ctx: Ctx) -> None:
    ctx.seed_account("u@met.bb")
    h = ctx.bearer("u@met.bb")
    r = ctx.client.patch(ctx.url("/me"), headers={**h, "If-Match": "1"}, json={**PROFILE, "firstname": "Una"})
    assert r.status_code == 200, r.text
    assert {f: r.json()[f] for f in PROFILE_FIELDS} == PROFILE
    assert "profileUnavailable" not in r.json()
    assert {f: ctx.account("u@met.bb")[f] for f in PROFILE_FIELDS} == PROFILE


# ------------------------------------------------------------------------------------------- the cache


def view(user_id: str = SUB) -> dict[str, Any]:
    return {"id": user_id, "organisationId": "org-1", "organisationName": None}


def reader(api: SignInService | None, **kw: Any) -> tuple[SuiteProfiles, Clock]:
    clock = Clock()
    return SuiteProfiles(api, AsyncMongoMock()["organisations"], clock=clock, **kw), clock


def test_an_answer_is_kept_for_a_minute_and_a_failure_for_seconds() -> None:
    api = SignInService()
    profiles, clock = reader(api)

    async def go() -> None:
        await profiles.fill(view())
        clock.now += 59
        await profiles.fill(view())
        assert len(api.calls) == 1
        clock.now += 2
        api.error = SuiteUnavailable()
        assert (await profiles.fill(view()))["profileUnavailable"] is True
        assert (await profiles.fill(view()))["profileUnavailable"] is True
        assert len(api.calls) == 2
        clock.now += 11
        api.error = None
        assert (await profiles.fill(view()))["profileUnavailable"] is False
        assert len(api.calls) == 3

    asyncio.run(go())


def test_one_call_at_a_time_per_person() -> None:
    api = SignInService()
    profiles, _ = reader(api)

    async def go() -> None:
        api.release = asyncio.Event()
        asked = [asyncio.create_task(profiles.fill(view(u))) for u in (SUB, SUB, OTHER, SUB)]
        await asyncio.sleep(0.01)
        asked[0].cancel()  # a browser that went away does not stop the call the others wait for
        await asyncio.sleep(0)
        api.release.set()
        answers = await asyncio.gather(*asked[1:])
        assert [a["phone"] for a in answers] == [PROFILE["phone"]] * 3

    asyncio.run(go())
    assert sorted(api.calls) == [SUB, OTHER]


def test_a_slow_answer_is_not_waited_for_but_serves_the_next_request() -> None:
    api = SignInService()
    profiles = SuiteProfiles(api, AsyncMongoMock()["organisations"], wait=0.05)

    async def go() -> None:
        api.release = asyncio.Event()
        assert (await asyncio.wait_for(profiles.fill(view()), 2))["profileUnavailable"] is True
        assert (await asyncio.wait_for(profiles.fill(view()), 2))["profileUnavailable"] is True
        api.release.set()
        await asyncio.sleep(0.01)
        assert (await profiles.fill(view()))["phone"] == PROFILE["phone"]
        assert len(api.calls) == 1

    asyncio.run(go())


def test_a_call_whose_loop_ended_does_not_block_the_person() -> None:
    api = SignInService()
    profiles, _ = reader(api, wait=0.01)

    async def hang() -> None:
        api.release = asyncio.Event()
        await profiles.fill(view())

    asyncio.run(hang())  # the call is cancelled with its loop
    api.release = None
    assert asyncio.run(profiles.fill(view()))["profileUnavailable"] is False


def test_the_cache_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(suite_profile, "MAX_KEPT", 3)
    profiles, clock = reader(SignInService())

    async def go() -> None:
        for n in range(5):
            await profiles.fill(view(f"p{n}"))
        assert list(profiles._kept) == ["p2", "p3", "p4"]
        clock.now += 61
        await profiles.fill(view("p9"))  # room is made by dropping what has expired
        assert list(profiles._kept) == ["p9"]

    asyncio.run(go())


@pytest.mark.parametrize("case", ["no such account", "not configured", "unexpected"])
def test_anything_but_an_answer_is_not_read(case: str, caplog: pytest.LogCaptureFixture) -> None:
    api = SignInService()
    if case == "no such account":
        api.answer = None
    elif case == "unexpected":
        api.error = ValueError("+1 246 555 0100")
    profiles, _ = reader(None if case == "not configured" else api)
    with caplog.at_level(logging.DEBUG):
        assert {k: v for k, v in asyncio.run(profiles.fill(view())).items() if k in NOT_READ} == NOT_READ
    assert "555" not in caplog.text


def test_personal_data_is_not_in_the_repr() -> None:
    profiles, _ = reader(SignInService())
    asyncio.run(profiles.fill(view()))
    assert "555" not in repr(profiles._kept)
    assert "Hydrology" not in repr(profiles._kept)


# ------------------------------------------------------------------------------- the organisation's name


def test_the_placeholder_gets_the_real_name_once(suite: SuiteCtx) -> None:  # noqa: F811
    api = SignInService(organisation="  Met Office ")
    clock = connect(suite, api)
    suite.sign_in("shop", person(org_id="org-1"))
    (org,) = suite.docs("organisations")
    assert org["name"] == suite_profile.placeholder_name("org-1")
    assert get(suite, "/me", me(suite))["organisationName"] == "Met Office"  # already in this answer
    (org,) = suite.docs("organisations")
    assert (org["name"], org["nameKey"], org["nameKnown"], org["version"]) == ("Met Office", "met office", True, 2)
    # Known now: a later answer changes nothing.
    clock.now += 61
    api.answer = {**(api.answer or {}), "organisation": "Something Else"}
    assert get(suite, "/me", me(suite))["organisationName"] == "Met Office"
    assert suite.docs("organisations") == [org]


def named(db: AsyncMongoMock, **fields: Any) -> list[dict[str, Any]]:
    """The organisation records after one read of Ada's profile."""

    async def go() -> list[dict[str, Any]]:
        orgs = db["organisations"]
        await orgs.create_index("nameKey", unique=True)
        await Directory(db).ensure_organisation("org-1")
        if fields:
            await orgs.update_one({"id": "org-1"}, {"$set": fields})
        await SuiteProfiles(SignInService(), orgs).fill(view())
        return list(await orgs.find({}, {"_id": 0}).sort("id", 1).to_list())

    return asyncio.run(go())


def test_a_name_an_admin_gave_is_kept() -> None:
    (org,) = named(AsyncMongoMock(), name="Our name for it", nameKey="our name for it")
    assert org["name"] == "Our name for it"
    assert org["version"] == 1


def test_a_name_another_record_has_keeps_the_key_of_the_id() -> None:
    db = AsyncMongoMock()
    asyncio.run(db["organisations"].insert_one({"id": "ORGX", "name": "MET Office", "nameKey": "met office"}))
    other, org = named(db)
    assert other == {"id": "ORGX", "name": "MET Office", "nameKey": "met office"}
    assert (org["name"], org["nameKey"], org["nameKnown"]) == ("Met Office", "suite:org-1", True)


def test_a_database_failure_while_naming_does_not_reach_the_page() -> None:
    class Broken:
        async def find_one(self, *_: Any) -> None:
            raise PyMongoError("down")

    out = asyncio.run(SuiteProfiles(SignInService(), Broken()).fill(view()))
    assert out["phone"] == PROFILE["phone"]
    assert out["organisationName"] is None
