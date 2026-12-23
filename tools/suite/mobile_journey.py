"""SIA Mobile's sign-in, step by step over HTTP, against a running stack in suite mode. No browser, no phone.

    python tools/suite/mobile_journey.py            exit 0 = every check passed; one line per check

It plays the app (PKCE, the one-time code, the session handle) and the phone's browser (the redirects). It follows
no redirect by itself: the address the browser would open in the app is only read, never fetched. After a failed
check that later steps need, the rest is not run and the exit code is 1.

Settings (environment)
    SIA_URL        the SIA gateway, default http://localhost:18103
    SIGNIN_URL     the stand-in sign-in service (signin.py), default http://localhost:18200
    MOBILE_PERSON  who signs in, default `staff`
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import sys
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx

API = "/api/identity/v1"
START = f"{API}/auth/mobile/start"
CALLBACK = f"{API}/auth/callback"


class Failed(Exception):
    """A check failed and the steps after it cannot run."""


class Journey:
    def __init__(self, client: httpx.Client, sia: str, signin: str, person: str = "staff") -> None:
        self.http, self.sia, self.signin, self.person = client, sia.rstrip("/"), signin.rstrip("/"), person
        self.failures = 0

    def check(self, name: str, ok: bool, seen: object = "") -> None:
        """`seen` is printed for a failure only: a status or an error code, never a code, handle or token."""
        print(f"ok    {name}" if ok else f"FAIL  {name}: {seen}", flush=True)
        if not ok:
            self.failures += 1

    def need(self, name: str, ok: bool, seen: object = "") -> None:
        self.check(name, ok, seen)
        if not ok:
            raise Failed(name)

    def run(self) -> int:
        try:
            handle = self.sign_in()
            self.use(handle)
            self.sign_out(handle)
        except Failed:
            print("stopped: the steps after this one need it")
        except httpx.HTTPError as exc:
            self.check("every address answers", False, type(exc).__name__)
        print("all checks passed" if not self.failures else f"{self.failures} check(s) failed")
        return 1 if self.failures else 0

    def me(self, handle: str) -> httpx.Response:
        return self.http.get(f"{self.sia}{API}/me", headers={"Authorization": f"Bearer {handle}"})

    def sign_in(self) -> str:
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(24)

        asked = {"code_challenge": challenge, "code_challenge_method": "S256", "state": state}
        r = self.http.get(self.sia + START, params=asked)
        self.need("start sends the browser to the sign-in service", r.status_code == 302, r.status_code)
        query = dict(parse_qsl(urlsplit(r.headers["location"]).query))
        self.check("the sign-in service is asked for the sia client", query.get("client_id") == "sia")
        self.check("its PKCE challenge is not the app's", query.get("code_challenge") not in (None, challenge))
        # Carried by hand: a client keeps no `Secure` cookie from an http address.
        cookies = "; ".join(c.split(";", 1)[0] for c in r.headers.get_list("set-cookie"))
        self.need("start binds the sign-in to this browser", bool(cookies), "no cookie")

        r = self.http.post(f"{self.signin}/authorize", data={**query, "person": self.person})
        self.need("the sign-in service sends the browser back", r.status_code == 303, r.status_code)
        back = urlsplit(r.headers["location"])
        self.need("it goes back to the web callback", back.path == CALLBACK, back.path)

        r = self.http.get(f"{self.sia}{CALLBACK}?{back.query}", headers={"Cookie": cookies})
        self.need("the callback redirects", r.status_code in (302, 303), r.status_code)
        link = urlsplit(r.headers["location"])
        got = dict(parse_qsl(link.query))
        self.check("the redirect is the app's own https link", link.scheme == "https", link.scheme or "no scheme")
        self.need("it carries a code", "code" in got, got.get("error", "no code"))
        self.check("it carries the app's state and nothing else", got == {"code": got["code"], "state": state})
        self.check(
            "the browser gets no session",
            not any("_session=" in c for c in r.headers.get_list("set-cookie")),
            "a session cookie",
        )

        body = {"code": got["code"], "codeVerifier": verifier}
        r = self.exchange(body)
        self.need("the code is exchanged for a session handle", r.status_code == 200, r.status_code)
        answer = r.json()
        handle = str(answer.get("sessionHandle") or "")
        self.need("the answer is a handle and its end", set(answer) == {"sessionHandle", "expiresAt"}, sorted(answer))
        self.check("the handle is not a token", bool(handle) and "." not in handle)

        r = self.exchange(body)
        self.check("a second exchange is refused", r.status_code == 400, r.status_code)
        self.check("with the code SIGNIN_FAILED", _code(r) == "SIGNIN_FAILED", _code(r))
        return handle

    def exchange(self, body: dict[str, str]) -> httpx.Response:
        return self.http.post(f"{self.sia}{API}/auth/mobile/exchange", json=body)

    def use(self, handle: str) -> None:
        r = self.me(handle)
        self.need("the handle works at the API", r.status_code == 200, r.status_code)
        self.check("as a member of staff", r.json().get("role") in ("staff", "admin"), r.json().get("role"))
        r = self.http.get(f"{self.sia}{API}/me", headers={"Cookie": f"sia_session={handle}"})
        self.check("the handle is refused as a browser's cookie", r.status_code == 401, r.status_code)
        r = self.me(secrets.token_urlsafe(32))
        self.check("a made-up handle is refused", r.status_code == 401, r.status_code)

    def sign_out(self, handle: str) -> None:
        r = self.http.post(f"{self.sia}{API}/auth/mobile/sign-out", json={"sessionHandle": handle})
        self.need("signing out answers", r.status_code == 200, r.status_code)
        target = urlsplit(str(r.json().get("redirectTo") or ""))
        r = self.http.get(f"{self.signin}{target.path}?{target.query}")
        self.check("and leads to the sign-in service's own sign-out page", r.status_code == 200, r.status_code)
        r = self.me(handle)
        self.check("the handle is dead", r.status_code == 401, r.status_code)


def _code(r: httpx.Response) -> Any:
    try:
        return r.json().get("code")
    except ValueError:
        return None


def main() -> int:
    env = os.environ.get
    with httpx.Client(timeout=15, follow_redirects=False) as client:
        return Journey(
            client,
            env("SIA_URL") or "http://localhost:18103",
            env("SIGNIN_URL") or "http://localhost:18200",
            env("MOBILE_PERSON") or "staff",
        ).run()


if __name__ == "__main__":
    sys.exit(main())
