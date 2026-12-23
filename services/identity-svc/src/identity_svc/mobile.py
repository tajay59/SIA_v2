"""Signing in to SIA Mobile (`AUTH_MODE=suite`, `MOBILE_APP_LINK` set).

The app opens the system browser at `/auth/mobile/start`, the person signs in at the suite's sign-in service as
for the web app (`sessions.py`: same client, same redirect URI, same state record), and the browser is sent to
the app's own link (an Android App Link) with a one-time code. The app trades the code for a **session handle**
of kind `mobile`, which it sends as `Authorization: Bearer`. No token ever reaches the phone or the browser.

What protects the code on its way through the browser:

- It is bound to the S256 challenge the app gave at the start (RFC 7636), so another app that catches the link
  cannot use it.
- It lives 60 seconds, works once (the record is deleted before anything is checked, so of two processes only one
  gets it) and is stored only as a hash. A wrong verifier uses it up, and the session behind it ends.
- It goes to the address in the setting, never to one named in a request.

Between the callback and the exchange the session exists with a handle nobody knows and the code's short life; the
exchange gives it its real handle and its full length. So a sign-out at the sign-in service in that minute ends
it like any other session, and a code never exchanged leaves nothing behind.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from cimh_common.errors import ProblemError

from .sessions import SessionService, SignedIn, sha256

APP = "sia"
KIND = "mobile"


@dataclass(frozen=True)
class MobileSession:
    handle: str
    expires_at: datetime


def s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


class MobileSignIn:
    def __init__(self, sessions: SessionService, db: Any, app_link: str) -> None:
        self.svc = sessions
        self.codes = db["mobile_codes"]
        self.app_link = app_link

    async def begin(self, challenge: str, app_state: str) -> tuple[str, str]:
        """As `SessionService.begin`, with what the app sent kept on the state record."""
        return await self.svc.begin(APP, None, mobile={"challenge": challenge, "state": app_state})

    async def pending(self, state: str | None) -> dict[str, Any] | None:
        """What the app sent, when `state` belongs to a sign-in an app started. Read before the state is used up,
        so that a failed sign-in can be reported to the app too."""
        if not state:
            return None
        doc = await self.svc.states.find_one({"_id": sha256(state)}, {"mobile": 1})
        return (doc or {}).get("mobile") or None

    def link(self, pending: dict[str, Any], **params: str) -> str:
        return f"{self.app_link}?{urlencode({**params, 'state': pending['state']})}"

    async def issue_code(self, done: SignedIn, pending: dict[str, Any]) -> str:
        """The sign-in worked: the link that takes a one-time code to the app."""
        code = secrets.token_urlsafe(32)
        now = self.svc.now()
        await self.codes.insert_one(
            {
                "_id": sha256(code),
                "challenge": pending["challenge"],
                "handleHash": sha256(done.handle),
                "createdAt": now,
                "expiresAt": now + timedelta(seconds=self.svc.s.mobile_code_ttl),
            }
        )
        return self.link(pending, code=code)

    async def exchange(self, code: str, verifier: str) -> MobileSession:
        code_id = sha256(code)
        doc = await self.codes.find_one({"_id": code_id})
        if doc is None or (await self.codes.delete_one({"_id": code_id})).deleted_count != 1:
            raise self._refused()
        now = self.svc.now()
        waiting = {"handleHash": doc["handleHash"], "app": APP, "kind": KIND}
        if doc["expiresAt"] <= now or not secrets.compare_digest(s256(verifier), doc["challenge"]):
            await self.svc.sessions.delete_one(waiting)
            raise self._refused()
        session = await self.svc.sessions.find_one(waiting)
        if session is None:  # ended at the sign-in service in the meantime
            raise self._refused()
        handle = secrets.token_urlsafe(32)
        # Counted from the sign-in, as for a browser: the refresh tokens end a fixed time after it.
        expires = session["createdAt"] + timedelta(seconds=self.svc.s.session_ttl)
        saved = await self.svc.sessions.update_one(
            waiting,
            {"$set": {"handleHash": sha256(handle), "expiresAt": expires, "updatedAt": now}, "$inc": {"version": 1}},
        )
        if saved.modified_count != 1:
            raise self._refused()
        return MobileSession(handle, expires)

    def _refused(self) -> ProblemError:
        # One answer for every reason: the caller learns nothing about which codes exist.
        self.svc.on_event("mobile_code_refused", "-")
        return ProblemError(400, "SIGNIN_FAILED", "Sign-in could not be completed; start again")

    async def sign_out(self, handle: str) -> str:
        """End the phone's session (nothing to do when there is none); where the browser signs out of the sign-in
        service itself. Without that second step the next person to press "Sign in" on the same phone could be
        signed in as this one."""
        await self.svc.sessions.delete_one({"handleHash": sha256(handle), "app": APP, "kind": KIND})
        return await self.svc.provider.end_session_url(self.svc.client(APP))
