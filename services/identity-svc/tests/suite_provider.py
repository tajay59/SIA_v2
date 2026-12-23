"""A stand-in OpenID Connect provider for the session-service tests (`AUTH_MODE=suite`).

It behaves as the suite's sign-in service does towards a confidential client: discovery document, JWKS,
authorization endpoint (code + PKCE S256, `state` required, `openid` scope, exact redirect URI), token endpoint
(`client_secret_basic`; a code works once and is bound to the client, redirect URI and PKCE challenge; refresh
tokens rotate, and one presented again ends its whole family: there is no grace window here, so a test that
refreshes twice fails loudly), and signed back-channel logout tokens. Keys and signatures come from
`cimh_common.testing.TokenMint`.

`transport()` is what `build_app(provider_transport=...)` takes; `authorize(url)` plays the browser at the
sign-in page and returns where the provider sends it back to.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, unquote_plus, urlencode, urlsplit

import httpx

from cimh_common.testing import TokenMint

ISSUER = "https://signin.test"
BACKCHANNEL_EVENT = "http://schemas.openid.net/event/backchannel-logout"


def make_secret(label: str) -> str:
    """A client secret made at run time (nothing in the repository looks like a credential)."""
    return f"{label}-{secrets.token_hex(8)}"


@dataclass
class Person:
    sub: str
    name: str = "Ada Example"
    email: str = "ada@example.org"
    roles: dict[str, list[str]] = field(default_factory=lambda: {"stores": ["client"]})
    org_id: str | None = "org-1"
    active: bool = True
    email_verified: bool = True


@dataclass
class Client:
    client_id: str
    secret: str
    audience: str
    redirect_uri: str


class StandInProvider:
    def __init__(self, clients: list[Client], *, issuer: str = ISSUER, access_ttl: int = 900) -> None:
        self.issuer = issuer
        self.mint = TokenMint(issuer=issuer)
        self.clients = {c.client_id: c for c in clients}
        self.access_ttl = access_ttl
        self.people: dict[str, Person] = {}
        self.person: Person | None = None  # who is "at the keyboard" for `authorize`
        self.codes: dict[str, dict[str, Any]] = {}
        self.sids: dict[str, str] = {}  # sub -> the person's session at the provider
        self.refresh_tokens: dict[str, dict[str, Any]] = {}  # token -> {family, sub, client, sid, used}
        self.dead_families: set[str] = set()
        self.grants: list[str] = []  # every grant the token endpoint was asked for, in order
        self.refresh_started = asyncio.Event()  # set when a refresh grant arrives
        self.refresh_gate: asyncio.Event | None = None  # when set, a refresh grant waits for it
        self.down = False  # the provider does not answer at all
        self.token_error: tuple[int, str] | None = None  # answer every grant with this OAuth error
        # The internal API (sign-ups, users), when a test attaches one, and the client allowed to call it.
        self.internal: Callable[[httpx.Request], httpx.Response] | None = None
        self.service_client: tuple[str, str] | None = None
        self.service_token = secrets.token_urlsafe(16)
        self.omit_iss = False
        self.tamper: dict[str, Any] = {}  # overrides for the next ID token's claims

    # ---------------------------------------------------------------- set-up

    def add(self, person: Person) -> Person:
        self.people[person.sub] = person
        self.person = person
        return person

    def refresh_count(self) -> int:
        return self.grants.count("refresh_token")

    # ---------------------------------------------------------------- the browser's side

    def authorize(self, url: str) -> str:
        """Visit the authorization endpoint as `self.person`; the redirect back to the client."""
        parts = urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == f"{self.issuer}/authorize", url
        q = {k: v[0] for k, v in parse_qs(parts.query).items()}
        client = self.clients[q["client_id"]]
        assert q["redirect_uri"] == client.redirect_uri, "redirect_uri is not the registered one"
        assert q["response_type"] == "code"
        assert q["code_challenge_method"] == "S256"
        assert len(q["code_challenge"]) >= 43
        assert q.get("state"), "state is required"
        assert "openid" in q["scope"].split()
        person = self.person
        assert person is not None
        if not person.active or not person.roles.get(client.audience):
            return f"{client.redirect_uri}?{urlencode({'error': 'access_denied', 'state': q['state']})}"
        code = secrets.token_urlsafe(24)
        self.codes[code] = {
            "client": client.client_id,
            "redirect_uri": q["redirect_uri"],
            "challenge": q["code_challenge"],
            "nonce": q.get("nonce"),
            "scope": q["scope"],
            "sub": person.sub,
            # One session at the provider per person: signing in to the second app joins it.
            "sid": self.sids.setdefault(person.sub, "sid-" + secrets.token_hex(6)),
        }
        back = {"code": code, "state": q["state"]}
        if not self.omit_iss:
            back["iss"] = self.issuer
        return f"{client.redirect_uri}?{urlencode(back)}"

    # ---------------------------------------------------------------- tokens

    def access_token(self, person: Person, client: Client, sid: str, **claims: Any) -> str:
        now = int(time.time())
        body: dict[str, Any] = {
            "iss": self.issuer,
            "sub": person.sub,
            "aud": client.audience,
            "roles": list(person.roles.get(client.audience, [])),
            "sid": sid,
            "client_id": client.client_id,
            "jti": str(uuid.uuid4()),
            "iat": now,
            "exp": now + self.access_ttl,
        }
        if person.org_id:
            body["org_id"] = person.org_id
        body.update(claims)
        return self.mint.sign(body)

    def id_token(self, person: Person, client: Client, sid: str, nonce: str | None, scope: str) -> str:
        now = int(time.time())
        body: dict[str, Any] = {
            "iss": self.issuer,
            "sub": person.sub,
            "aud": client.client_id,
            "iat": now,
            "exp": now + self.access_ttl,
            "auth_time": now,
            "sid": sid,
        }
        if nonce:
            body["nonce"] = nonce
        if "profile" in scope.split():
            body["name"] = person.name
        if "email" in scope.split():
            body["email"] = person.email
            body["email_verified"] = person.email_verified
        body.update(self.tamper)
        return self.mint.sign(body, typ="JWT")

    def logout_token(self, client_id: str, *, sid: str | None = None, sub: str | None = None, **claims: Any) -> str:
        now = int(time.time())
        body: dict[str, Any] = {
            "iss": self.issuer,
            "aud": client_id,
            "iat": now,
            "exp": now + 120,
            "jti": str(uuid.uuid4()),
            "events": {BACKCHANNEL_EVENT: {}},
        }
        if sid:
            body["sid"] = sid
        if sub:
            body["sub"] = sub
        typ = claims.pop("typ", "logout+jwt")
        body.update(claims)
        return self.mint.sign({k: v for k, v in body.items() if v is not None}, typ=typ)

    def _new_refresh(self, family: str, sub: str, client: str, sid: str) -> str:
        token = secrets.token_urlsafe(32)
        self.refresh_tokens[token] = {"family": family, "sub": sub, "client": client, "sid": sid, "used": False}
        return token

    # ---------------------------------------------------------------- HTTP

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("the provider is down", request=request)
        path = request.url.path
        if path == "/.well-known/openid-configuration":
            return httpx.Response(200, json=self.discovery())
        if path == "/jwks.json":
            return httpx.Response(200, json=self.mint.jwks())
        if path == "/token" and request.method == "POST":
            if self.internal is not None and b"grant_type=client_credentials" in request.content:
                return self._service_grant(request)
            return await self._token(request)
        if self.internal is not None and path.startswith("/internal/"):
            if request.headers.get("authorization") != f"Bearer {self.service_token}":
                return httpx.Response(401, json={"detail": "Invalid token."})
            return self.internal(request)
        return httpx.Response(404, json={"error": "not_found"})

    def discovery(self) -> dict[str, Any]:
        return {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/authorize",
            "token_endpoint": f"{self.issuer}/token",
            "jwks_uri": f"{self.issuer}/jwks.json",
            "end_session_endpoint": f"{self.issuer}/logout",
            "token_endpoint_auth_methods_supported": ["client_secret_basic"],
            "code_challenge_methods_supported": ["S256"],
            "backchannel_logout_supported": True,
        }

    def _service_grant(self, request: httpx.Request) -> httpx.Response:
        basic = request.headers.get("authorization", "").removeprefix("Basic ")
        client_id, _, secret = base64.b64decode(basic).decode().partition(":")
        if (unquote_plus(client_id), unquote_plus(secret)) != self.service_client:
            return self._error("invalid_client", 401)
        return httpx.Response(200, json={"access_token": self.service_token, "expires_in": 900})

    def _client(self, request: httpx.Request) -> Client | None:
        scheme, _, value = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "basic":
            return None
        client_id, _, secret = base64.b64decode(value).decode().partition(":")
        client = self.clients.get(unquote_plus(client_id))
        if client is None or not secrets.compare_digest(client.secret, unquote_plus(secret)):
            return None
        return client

    @staticmethod
    def _error(error: str, status: int = 400) -> httpx.Response:
        return httpx.Response(status, json={"error": error})

    async def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        grant = form.get("grant_type", "")
        self.grants.append(grant)
        client = self._client(request)
        if client is None:
            return self._error("invalid_client", 401)
        if self.token_error is not None:
            return self._error(self.token_error[1], self.token_error[0])
        if grant == "authorization_code":
            return self._code_grant(client, form)
        if grant == "refresh_token":
            self.refresh_started.set()
            if self.refresh_gate is not None:
                await self.refresh_gate.wait()
            return self._refresh_grant(client, form)
        return self._error("unsupported_grant_type")

    def _code_grant(self, client: Client, form: dict[str, str]) -> httpx.Response:
        code = self.codes.pop(form.get("code", ""), None)  # single use
        if code is None or code["client"] != client.client_id or code["redirect_uri"] != form.get("redirect_uri"):
            return self._error("invalid_grant")
        digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
        if base64.urlsafe_b64encode(digest).rstrip(b"=").decode() != code["challenge"]:
            return self._error("invalid_grant")
        person = self.people[code["sub"]]
        family = secrets.token_hex(8)
        return httpx.Response(
            200,
            json={
                "access_token": self.access_token(person, client, code["sid"]),
                "token_type": "Bearer",
                "expires_in": self.access_ttl,
                "scope": code["scope"],
                "refresh_token": self._new_refresh(family, person.sub, client.client_id, code["sid"]),
                "id_token": self.id_token(person, client, code["sid"], code["nonce"], code["scope"]),
            },
        )

    def _refresh_grant(self, client: Client, form: dict[str, str]) -> httpx.Response:
        entry = self.refresh_tokens.get(form.get("refresh_token", ""))
        if entry is None or entry["client"] != client.client_id or entry["family"] in self.dead_families:
            return self._error("invalid_grant")
        if entry["used"]:  # a rotated token again: stolen or replayed, so the family ends
            self.dead_families.add(entry["family"])
            return self._error("invalid_grant")
        person = self.people[entry["sub"]]
        if not person.active or not person.roles.get(client.audience):
            self.dead_families.add(entry["family"])
            return self._error("invalid_grant")
        entry["used"] = True
        return httpx.Response(
            200,
            json={
                "access_token": self.access_token(person, client, entry["sid"]),
                "token_type": "Bearer",
                "expires_in": self.access_ttl,
                "refresh_token": self._new_refresh(entry["family"], person.sub, client.client_id, entry["sid"]),
            },
        )

    def end_session(self, sid: str) -> None:
        """Sign out at the provider: the session's refresh tokens stop working."""
        for entry in self.refresh_tokens.values():
            if entry["sid"] == sid:
                self.dead_families.add(entry["family"])


def claims_of(token: str) -> dict[str, Any]:
    payload = token.split(".")[1]
    data: dict[str, Any] = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    return data
