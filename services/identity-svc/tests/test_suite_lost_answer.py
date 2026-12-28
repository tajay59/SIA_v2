"""`AUTH_MODE=suite`: a refresh that the sign-in service carried out, but whose answer never arrived.

The stand-in is made to behave like the real one here: it answers a replaced refresh token once more for a short time
(10 seconds, here half a second) and ends the person's every session when it sees one later than that.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from identity_svc import sessions as sessions_module

from .suite_ctx import SuiteCtx, person
from .test_suite_sessions import TwoProcesses, two  # noqa: F401

GRACE = 0.5


class LikeTheRealOne:
    """Wraps the stand-in's token endpoint. `mute`: does what it is asked, and the line breaks before the answer."""

    def __init__(self, ctx: SuiteCtx) -> None:
        self.mute = False
        self.asked = asyncio.Event()
        self.hold: asyncio.Event | None = None
        self.tries = 0
        self._real = ctx.provider._token
        self._given: dict[str, tuple[float, httpx.Response]] = {}
        ctx.provider._token = self._token  # type: ignore[method-assign]

    async def _token(self, request: httpx.Request) -> httpx.Response:
        token = parse_qs(request.content.decode()).get("refresh_token", [""])[0]
        self.tries += bool(token)
        self.asked.set()
        if self.hold:
            await self.hold.wait()
        at, answer = self._given.get(token, (float("-inf"), None))
        if answer is None or time.monotonic() - at > GRACE:
            answer = await self._real(request)
            if token and answer.status_code == 200:
                self._given[token] = (time.monotonic(), answer)
        if self.mute:
            raise httpx.ReadTimeout("no answer", request=request)
        return answer


@pytest.fixture
def lost(two: TwoProcesses, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: F811
    monkeypatch.setattr(sessions_module, "SETTLE_EVERY_SECONDS", 0.1, raising=False)
    two.a.sign_in("shop", person())
    two.a.expire_access(0)
    return two, two.a.handle("shop"), LikeTheRealOne(two.a)


def test_who_comes_back_later_is_still_signed_in(lost: tuple[TwoProcesses, str, LikeTheRealOne]) -> None:
    """One click while the sign-in service hangs, the next one after its short patience with the old token is over."""
    two, handle, auth = lost  # noqa: F811

    async def run() -> tuple[int, int]:
        auth.mute = True
        first = await two.call(two.a, handle)
        await asyncio.sleep(0.25)
        auth.mute = False
        await asyncio.sleep(GRACE + 0.5)
        second = await two.call(two.a, handle)
        return first.status_code, second.status_code

    assert asyncio.run(run()) == (503, 204)
    assert not two.provider.dead_families
    (doc,) = two.a.docs()
    assert "lease" not in doc


def test_a_token_still_good_is_handed_out_meanwhile(lost: tuple[TwoProcesses, str, LikeTheRealOne]) -> None:
    two, handle, auth = lost  # noqa: F811
    two.a.expire_access(30)

    async def run() -> list[int]:
        auth.mute = True
        during = await two.call(two.a, handle)
        auth.mute = False
        await asyncio.sleep(GRACE + 0.5)
        return [during.status_code, (await two.call(two.a, handle)).status_code]

    assert asyncio.run(run()) == [204, 204]
    assert not two.provider.dead_families


def test_nobody_waits_for_the_same_silence_twice(
    lost: tuple[TwoProcesses, str, LikeTheRealOne], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one who asks holds the session's lease. A click meanwhile waits for that answer; when none comes, it does
    not ask once more by itself (another 4 seconds of the same silence)."""
    two, handle, auth = lost  # noqa: F811
    monkeypatch.setattr(sessions_module, "SETTLE_EVERY_SECONDS", 60.0, raising=False)

    async def run() -> tuple[int, int, int]:
        auth.mute = True
        auth.hold = asyncio.Event()
        first = asyncio.ensure_future(two.call(two.a, handle))
        await asyncio.wait_for(auth.asked.wait(), 10)
        second = asyncio.ensure_future(two.call(two.b, handle))
        await asyncio.sleep(1.0)  # it has read the lease by now
        auth.hold.set()
        codes = (await first).status_code, (await second).status_code
        tries = auth.tries
        await two.a.sessions.close()
        await two.b.sessions.close()
        return *codes, tries

    assert asyncio.run(run()) == (503, 503, 1)


def test_the_repeat_ends_with_the_session(lost: tuple[TwoProcesses, str, LikeTheRealOne]) -> None:
    two, handle, auth = lost  # noqa: F811

    async def run() -> tuple[int, int]:
        auth.mute = True
        await two.call(two.a, handle)
        await two.a.sessions.end(handle, "shop")
        await asyncio.sleep(0.25)
        tries = auth.tries
        await asyncio.sleep(0.3)
        assert not two.a.sessions._settling
        return tries, auth.tries

    before, after = asyncio.run(run())
    assert before == after


def test_nothing_is_repeated_when_the_request_never_arrived(lost: tuple[TwoProcesses, str, LikeTheRealOne]) -> None:
    """Connection refused (the sign-in service is stopped): its token was not used, the next click asks."""
    two, handle, _ = lost  # noqa: F811

    async def run() -> int:
        two.provider.down = True
        status = (await two.call(two.a, handle)).status_code
        assert not two.a.sessions._settling
        two.provider.down = False
        return status

    assert asyncio.run(run()) == 503


def test_the_number_of_repeats_is_limited_and_a_stop_ends_them(
    lost: tuple[TwoProcesses, str, LikeTheRealOne], monkeypatch: pytest.MonkeyPatch
) -> None:
    two, handle, auth = lost  # noqa: F811

    async def run() -> None:
        auth.mute = True
        monkeypatch.setattr(sessions_module, "SETTLE_LIMIT", 0, raising=False)
        await two.call(two.a, handle)
        assert not two.a.sessions._settling
        monkeypatch.setattr(sessions_module, "SETTLE_LIMIT", 1, raising=False)
        await two.call(two.a, handle)
        await two.call(two.a, handle)
        assert len(two.a.sessions._settling) == 1
        await two.a.sessions.close()
        await asyncio.sleep(0)
        assert not two.a.sessions._settling

    asyncio.run(run())
