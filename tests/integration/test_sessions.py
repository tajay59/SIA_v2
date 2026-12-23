"""Integration: the session service (`AUTH_MODE=suite`) on a real replica set.

Two `SessionService` objects, each with its own client (own connection pool), stand for identity-svc on two
hosts. What the unit tests' mock cannot show: the strict validators accepting every document the sign-in
writes, the indexes as the server reports them, and real races between connections for a session's refresh
lease: however the calls interleave, the sign-in service sees one refresh.
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
ORIGINS = {"shop": "https://shop.test", "sia": "https://sia.test"}
AUDIENCES = {"shop": "stores", "sia": "sia"}
CALLBACK = "/api/identity/v1/auth/callback"


def _stand_in() -> Any:
    """The stand-in sign-in service of identity-svc's own tests (loaded by path: it is not a package here)."""
    name = "identity_suite_provider"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, ROOT / "services/identity-svc/tests/suite_provider.py")
        assert spec is not None
        assert spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def _run(stack: Any, body: Any) -> Any:
    from pymongo import AsyncMongoClient

    async def go() -> Any:
        a: Any = AsyncMongoClient(stack.mongo_url, tz_aware=True)
        b: Any = AsyncMongoClient(stack.mongo_url, tz_aware=True)
        name = f"itest_sessions_{uuid.uuid4().hex[:8]}"
        try:
            return await body(a[name], b[name])
        finally:
            await a.drop_database(name)
            await a.close()
            await b.close()

    return asyncio.run(go())


class Hosts:
    """identity-svc on two hosts: one database, one sign-in service, the same data key and client secrets."""

    def __init__(self, db_a: Any, db_b: Any) -> None:
        from identity_svc.config import OidcClient, Settings
        from identity_svc.security import Envelope
        from identity_svc.sessions import Provider, SessionService

        sp = _stand_in()
        secrets = {app: sp.make_secret(app) for app in ORIGINS}
        self.provider = sp.StandInProvider(
            [sp.Client(AUDIENCES[a], secrets[a], AUDIENCES[a], ORIGINS[a] + CALLBACK) for a in ORIGINS]
        )
        self.person = self.provider.add(sp.Person(sub=str(uuid.uuid4()), roles={"stores": ["client"]}))
        settings = Settings(
            issuer=sp.ISSUER,
            data_key_b64=base64.b64encode(os.urandom(32)).decode(),
            oidc_clients={
                a: OidcClient(a, AUDIENCES[a], AUDIENCES[a], secrets[a], ORIGINS[a], ORIGINS[a] + CALLBACK)
                for a in ORIGINS
            },
        )
        settings.require_suite()

        def service(db: Any) -> Any:
            provider = Provider(settings, transport=self.provider.transport())
            return SessionService(settings, db, Envelope(settings.data_key_b64), provider)

        self.a, self.b = service(db_a), service(db_b)
        self.db = db_a

    async def sign_in(self, app: str = "shop") -> str:
        url, binder = await self.a.begin(app, "/")
        back = self.provider.authorize(url)
        params = {k: v[0] for k, v in parse_qs(urlsplit(back).query).items()}
        # The callback lands on the other host.
        return str((await self.b.complete(params, [binder])).handle)

    async def expire_access(self, seconds_left: float) -> None:
        when = datetime.now(UTC) + timedelta(seconds=seconds_left)
        await self.db["sessions"].update_many({}, {"$set": {"accessExp": when}})


async def _declare(db: Any) -> None:
    from identity_svc.store import Store

    await Store(db).ensure_indexes()


def test_collections_are_declared_and_take_what_the_sign_in_writes(stack: Any) -> None:
    async def body(db_a: Any, db_b: Any) -> None:
        from pymongo.errors import DuplicateKeyError, WriteError

        await _declare(db_a)
        await _declare(db_a)  # every start-up
        for name in ("sessions", "signin_states", "mobile_codes"):
            info = await db_a[name].index_information()
            assert info["expiresAt_1"]["expireAfterSeconds"] == 0, name
            options = (await (await db_a.list_collections(filter={"name": name})).to_list())[0]["options"]
            assert options["validationLevel"] == "strict", name
            with pytest.raises(WriteError):  # a document that could never be cleared away is refused
                await db_a[name].insert_one({"_id": "x"})
        assert (await db_a["sessions"].index_information())["handleHash_1"]["unique"] is True

        hosts = Hosts(db_a, db_b)
        url, _binder = await hosts.a.begin("shop", "/")  # a sign-in left unfinished: the state document
        assert await db_a["signin_states"].count_documents({}) == 1
        assert hosts.provider.issuer in url
        handle = await hosts.sign_in("shop")  # state, account, organisation and session under strict validators
        assert await db_a["sessions"].count_documents({}) == 1
        assert await db_a["accounts"].count_documents({"id": hosts.person.sub}) == 1
        assert await db_a["organisations"].count_documents({"id": "org-1"}) == 1
        session = await db_a["sessions"].find_one({})
        assert handle not in repr(session)
        with pytest.raises(DuplicateKeyError):
            await db_a["sessions"].insert_one({**session, "_id": "other", "id": "SES-other"})
        # The token comes back on either host, and a refresh is saved under the validator too.
        token = await hosts.a.access_token(handle, "shop")
        await hosts.expire_access(0)
        assert await hosts.b.access_token(handle, "shop") != token
        assert (await db_a["sessions"].find_one({}))["version"] == 2

    _run(stack, body)


def test_two_hosts_one_refresh(stack: Any) -> None:
    async def body(db_a: Any, db_b: Any) -> None:
        await _declare(db_a)
        hosts = Hosts(db_a, db_b)
        handle = await hosts.sign_in("shop")
        old = await hosts.a.access_token(handle, "shop")

        # Host A is mid-refresh when host B gets a call for the same session: B waits and gets A's token.
        await hosts.expire_access(5)
        hosts.provider.refresh_gate = asyncio.Event()
        hosts.provider.refresh_started = asyncio.Event()
        first = asyncio.create_task(hosts.a.access_token(handle, "shop"))
        await asyncio.wait_for(hosts.provider.refresh_started.wait(), 10)
        second = asyncio.create_task(hosts.b.access_token(handle, "shop"))
        await asyncio.sleep(0.5)
        assert not first.done()
        assert not second.done()
        hosts.provider.refresh_gate.set()
        got = await asyncio.gather(first, second)
        assert got[0] == got[1]
        assert got[0] != old
        assert hosts.provider.refresh_count() == 1

        # No gate: twenty calls race for the lease over two connection pools, five times over.
        hosts.provider.refresh_gate = None
        for round_no in range(1, 6):
            await hosts.expire_access(2)
            calls = [svc.access_token(handle, "shop") for svc in (hosts.a, hosts.b) * 10]
            tokens = await asyncio.gather(*calls)
            assert len(set(tokens)) == 1, round_no
            assert hosts.provider.refresh_count() == 1 + round_no, round_no
        doc = await db_a["sessions"].find_one({})
        assert doc["version"] == 7
        assert "lease" not in doc

    _run(stack, body)


def test_a_logout_on_one_host_ends_the_session_on_the_other(stack: Any) -> None:
    async def body(db_a: Any, db_b: Any) -> None:
        from identity_svc.sessions import SessionEnded

        await _declare(db_a)
        hosts = Hosts(db_a, db_b)
        handle = await hosts.sign_in("shop")
        sid = (await db_a["sessions"].find_one({}))["sid"]
        assert await hosts.a.backchannel_logout(hosts.provider.logout_token("stores", sid=sid)) == 1
        with pytest.raises(SessionEnded):
            await hosts.b.access_token(handle, "shop")
        # A refused refresh does the same.
        handle = await hosts.sign_in("shop")
        hosts.person.active = False
        await hosts.expire_access(0)
        with pytest.raises(SessionEnded):
            await hosts.a.access_token(handle, "shop")
        assert await db_b["sessions"].count_documents({}) == 0

    _run(stack, body)


def test_a_phones_one_time_code_works_once_on_two_hosts(stack: Any) -> None:
    async def body(db_a: Any, db_b: Any) -> None:
        from cimh_common.errors import ProblemError
        from identity_svc.mobile import MobileSignIn, s256

        await _declare(db_a)
        hosts = Hosts(db_a, db_b)
        hosts.person.roles = {"sia": ["storekeeper"]}
        link = "https://sia.test/app/signed-in"
        a, b = MobileSignIn(hosts.a, db_a, link), MobileSignIn(hosts.b, db_b, link)
        verifier = uuid.uuid4().hex * 2
        for _ in range(10):
            url, binder = await a.begin(s256(verifier), "app-state-0123456789")
            back = {k: v[0] for k, v in parse_qs(urlsplit(hosts.provider.authorize(url)).query).items()}
            pending = await b.pending(back["state"])
            assert pending is not None
            done = await hosts.b.complete(back, [binder])
            code = parse_qs(urlsplit(await b.issue_code(done, pending)).query)["code"][0]
            results = await asyncio.gather(*(m.exchange(code, verifier) for m in (a, b) * 5), return_exceptions=True)
            won = [r for r in results if not isinstance(r, BaseException)]
            assert len(won) == 1
            assert all(isinstance(r, ProblemError) for r in results if r is not won[0])
            assert await hosts.b.access_token(won[0].handle, "sia", kind="mobile")
        assert await db_a["mobile_codes"].count_documents({}) == 0

    _run(stack, body)
