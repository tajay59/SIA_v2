"""A stand-in for the suite's sign-in service, over HTTP. FOR TESTS ONLY: it asks nobody for a password.

    python tools/suite/signin.py            (in the identity-svc image: python /signin.py, one mounted file)

Imports only the standard library, `cimh_common` and what identity-svc installs. One process: everything it knows
is in memory and is gone after a restart (ids stay the same, sessions and tokens do not).

Settings (environment)
    SIGNIN_SECRETS_DIR        folder with one file per client, file name = client id, content = its secret.
                              `stores` and `sia` are the web clients, `stores-<service>` the service clients.
    SIGNIN_ISSUER             default http://localhost:18200; browsers must reach it at this address
    SIGNIN_ORIGINS_STORES     default http://localhost:18101,http://localhost:18111
    SIGNIN_ORIGINS_SIA        default http://localhost:18103,http://localhost:18113
                              the accepted redirect URIs are <origin>/api/identity/v1/auth/callback
    SIGNIN_BACKCHANNEL_URLS   full URLs (…/api/identity/v1/auth/backchannel-logout), commas; empty = none. Each
                              logout token goes to the first that answers 200 (the hosts share their sessions).
    SIGNIN_ACCESS_TTL         seconds an access token lives, default 900
    SIGNIN_SERVICE_TTL        the same for service tokens, default 900
    SIGNIN_HOST, SIGNIN_PORT  default 0.0.0.0 and 8000

What the services use
    GET  /.well-known/openid-configuration, /jwks.json     (endpoints in the document are on the issuer)
    GET  /health/live, /health/ready
    GET  /authorize?<query>   the page where the person at the browser says who they are
    POST /token               client_secret_basic; authorization_code, refresh_token, client_credentials
                              (audience `stores-svc`, or `auth` for stores-identity)
    GET  /logout?client_id=   ends this browser's session here, tells the apps (back-channel), "You are signed out"
    GET  /internal/users/{id}, /internal/registrations?approver=&app=
    POST /internal/registrations/{id}/approve | reject     service token, audience `auth`, with its scope

Signing in without a browser
    POST /authorize, form-encoded: every parameter of the /authorize query string as it came (client_id,
    redirect_uri, response_type, scope, state, nonce, code_challenge, code_challenge_method) and
        person=<key, email or id>       or      cancel=1
    Answer: 303 to <redirect_uri>?code=…&state=…&iss=… (or ?error=access_denied&state=…&iss=…); 400 (a page) for an
    unknown client, redirect URI or person. The cookie `signin_stand_in` keeps the session here: send it back
    and the second app joins the same session (same `sid`); without it every sign-in is a session of its own.
    POST /signup, form-encoded: name, email, organisation, client_id   -> 200, the sign-up waits for approval

The built-in people (key: who)
    client        Cass Client, customer:  stores:[client]
    staff         Sam Staff:              sia:[inventory_manager, sales_staff, storekeeper]
    admin         Ada Admin:              the same and sia_admin
    noaccess      Nora Noaccess:          no role anywhere; refused here    -> /login?error=access_denied
    unknownrole   Uma Unknown:            a role in both apps that they do not know -> /login?error=no_access
    disabled      Dee Disabled:           a customer whose account is disabled      -> /login?error=access_denied
    pending       Pia Pending:            a SHOP sign-up that waits for approval    -> /login?error=access_denied
A person without a role in the app they sign in to is refused as `noaccess` is (client at SIA, staff at SHOP).

TEST CONTROLS: /test/…, no sign-in, JSON in and out; <who> = key, email or id. Not part of any real service.
    GET  /test/state                   people, sessions, waiting sign-ups, decisions, back-channel calls, lifetimes
    POST /test/people                  {name, email?, key?, roles?:{app:[names]}, organisation?, country?,
                                       department?, phone?} -> 201, the person (`key`, `id`, …); 409 email or key taken
    POST /test/people/<who>/roles      {roles:{app:[names]}}: in the next token (sign-in or refresh)
    POST /test/people/<who>/disable    {backchannel?: true}: no sign-in, no refresh; and the apps are told unless
                                       false (then access ends when the access token is next refreshed)
    POST /test/people/<who>/enable
    POST /test/people/<who>/logout     {by?: "sid"|"sub"}: ends their sessions here and sends the logout tokens
                                       -> {ended, backchannel:[{client, url, status}]} (status null = no answer)
    POST /test/registrations           {name, email?, app?: "stores"|"sia", organisation?, country?, department?,
                                       phone?} -> 201 {id, …}; 409 email taken
    POST /test/settings                {access_ttl?, service_ttl?}: lifetimes in seconds of tokens made from now on.
                                       identity-svc refreshes a person's token with under 60 s left, so an
                                       access_ttl of 30 makes every call refresh.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import os
import secrets
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote_plus, urlencode, urlsplit

import httpx
import jwt
from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from cimh_common.auth import SERVICE_AUDIENCE
from cimh_common.clients import CLIENT_SCOPES
from cimh_common.testing import TokenMint

log = logging.getLogger("signin-stand-in")

CALLBACK = "/api/identity/v1/auth/callback"
COOKIE = "signin_stand_in"
BACKCHANNEL_EVENT = "http://schemas.openid.net/event/backchannel-logout"
API_AUDIENCE = "auth"
USERS_READ = "users:read"
REGISTRATIONS_APPROVE = "registrations:approve"
STAFF_ROLES = ["inventory_manager", "sales_staff", "storekeeper"]
# What an administrator of this application may give when approving a sign-up.
MAY_GIVE = {"stores": {"client"}, "sia": set(STAFF_ROLES)}
WEB_CLIENTS = ("stores", "sia")  # client id = the audience of its access tokens
AUTHORIZE_FIELDS = (
    "client_id",
    "redirect_uri",
    "response_type",
    "scope",
    "state",
    "nonce",
    "code_challenge",
    "code_challenge_method",
)
CODE_TTL = 60
MAX_LISTED = 200
NO_STORE = {"Cache-Control": "no-store"}


def stable_id(name: str) -> str:
    """The same UUID after every restart, so a kept database still knows the person or organisation."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"signin-stand-in:{name.lower()}"))


def _list(value: str) -> tuple[str, ...]:
    return tuple(v.strip().rstrip("/") for v in value.split(",") if v.strip())


@dataclass(frozen=True)
class Config:
    secrets: dict[str, str]
    issuer: str = "http://localhost:18200"
    origins: dict[str, tuple[str, ...]] = field(
        default_factory=lambda: {
            "stores": ("http://localhost:18101", "http://localhost:18111"),
            "sia": ("http://localhost:18103", "http://localhost:18113"),
        }
    )
    backchannel_urls: tuple[str, ...] = ()
    access_ttl: int = 900
    service_ttl: int = 900

    @classmethod
    def from_env(cls) -> Config:
        env = os.environ
        folder = Path(env["SIGNIN_SECRETS_DIR"])
        found = {p.name: p.read_text(encoding="utf-8").strip() for p in sorted(folder.iterdir()) if p.is_file()}
        missing = [c for c in WEB_CLIENTS if not found.get(c)]
        if missing:
            raise SystemExit(f"no client secret in SIGNIN_SECRETS_DIR for: {', '.join(missing)}")
        plain = cls(secrets=found)
        return cls(
            secrets={name: value for name, value in found.items() if value},
            issuer=(env.get("SIGNIN_ISSUER") or plain.issuer).rstrip("/"),
            origins={c: _list(env.get(f"SIGNIN_ORIGINS_{c.upper()}", "")) or plain.origins[c] for c in WEB_CLIENTS},
            backchannel_urls=_list(env.get("SIGNIN_BACKCHANNEL_URLS", "")),
            access_ttl=int(env.get("SIGNIN_ACCESS_TTL") or plain.access_ttl),
            service_ttl=int(env.get("SIGNIN_SERVICE_TTL") or plain.service_ttl),
        )


@dataclass
class Person:
    key: str
    id: str
    name: str
    email: str
    roles: dict[str, list[str]] = field(default_factory=dict)
    org_id: str | None = None
    status: str = "active"  # active | disabled | pending | rejected
    country: str | None = "BB"
    department: str | None = None
    phone: str | None = None
    requested_org: str | None = None
    signup_client: str | None = None
    created_at: str = ""

    @property
    def names(self) -> tuple[str, str | None]:
        first, _, last = self.name.rpartition(" ")
        return (first, last) if first else (self.name, None)


@dataclass
class Session:
    sid: str
    person: str
    clients: set[str] = field(default_factory=set)


class OAuthRefusal(Exception):
    def __init__(self, error: str, status: int = 400) -> None:
        super().__init__(error)
        self.error, self.status = error, status


class Refusal(Exception):
    """A plain refusal, answered as `{"detail": …}`."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status, self.detail = status, detail


class SignIn:
    """Everything the stand-in knows, and the rules."""

    def __init__(self, config: Config, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.c = config
        self.transport = transport  # how back-channel logout tokens are sent (tests)
        # A new key id each start: the services keep keys by id, and this start's key is a new one.
        self.mint = TokenMint(issuer=config.issuer, kid=f"stand-in-{secrets.token_hex(4)}")
        self.access_ttl, self.service_ttl = config.access_ttl, config.service_ttl
        self.people: dict[str, Person] = {}
        self.organisations: dict[str, str] = {}
        self.sessions: dict[str, Session] = {}
        self.codes: dict[str, dict[str, Any]] = {}
        self.refresh: dict[str, dict[str, Any]] = {}  # token -> {sid, client, scope, used}
        self.decisions: list[dict[str, Any]] = []
        self.backchannel: list[dict[str, Any]] = []
        self._seed()

    def _seed(self) -> None:
        met, institute = "Example Met Office", "Example Institute"
        self.add("Cass Client", "cass.client@example.org", key="client", roles={"stores": ["client"]}, organisation=met)
        staff = {"sia": STAFF_ROLES}
        self.add("Sam Staff", "sam.staff@example.org", key="staff", roles=staff, organisation=institute)
        admin = {"sia": [*STAFF_ROLES, "sia_admin"]}
        self.add("Ada Admin", "ada.admin@example.org", key="admin", roles=admin, organisation=institute)
        self.add("Nora Noaccess", "nora.noaccess@example.org", key="noaccess", organisation=met)
        odd = {"stores": ["visitor"], "sia": ["visitor"]}
        self.add("Uma Unknown", "uma.unknown@example.org", key="unknownrole", roles=odd, organisation=met)
        gone = self.add("Dee Disabled", "dee.disabled@example.org", key="disabled", roles={"stores": ["client"]})
        gone.status = "disabled"
        self.register("Pia Pending", "pia.pending@example.net", "stores", key="pending", organisation="Pending Bureau")

    # ---------------------------------------------------------------- people

    def org(self, name: str) -> str:
        for org_id, known in self.organisations.items():
            if known.lower() == name.lower():
                return org_id
        org_id = stable_id(f"org:{name}")
        self.organisations[org_id] = name
        return org_id

    def add(
        self,
        name: str,
        email: str = "",
        *,
        key: str = "",
        roles: dict[str, list[str]] | None = None,
        organisation: str | None = None,
        **profile: str | None,
    ) -> Person:
        name = " ".join(name.split())
        if not name:
            raise Refusal(422, "A name is needed.")
        email = (email or f"{name.lower().replace(' ', '.')}@example.org").strip().lower()
        key = key or email
        if any(p.email == email or p.key == key for p in self.people.values()):
            raise Refusal(409, "Somebody has this email address or key.")
        person = Person(key, stable_id(email), name, email, {a: list(r) for a, r in (roles or {}).items()}, **profile)  # type: ignore[arg-type]
        person.org_id = self.org(organisation) if organisation else None
        person.created_at = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        self.people[person.id] = person
        return person

    def register(self, name: str, email: str, app: str, *, organisation: str | None = None, **more: Any) -> Person:
        if app not in WEB_CLIENTS:
            raise Refusal(422, "app must be stores or sia.")
        person = self.add(name, email, **more)
        person.status, person.signup_client, person.requested_org = "pending", app, organisation or None
        return person

    def find(self, who: str) -> Person:
        for p in self.people.values():
            if who in (p.key, p.id) or who.strip().lower() == p.email:
                return p
        raise Refusal(404, "There is no such person.")

    # ---------------------------------------------------------------- signing in

    def check_client(self, q: dict[str, str]) -> None:
        """The two things that must be right before anything may be sent back to the caller (RFC 6749 §4.1.2.1)."""
        client_id = q.get("client_id", "")
        if client_id not in WEB_CLIENTS or client_id not in self.c.secrets:
            raise Refusal(400, "Unknown client.")
        if q.get("redirect_uri") not in [o + CALLBACK for o in self.c.origins[client_id]]:
            raise Refusal(400, "This redirect_uri is not registered for the client.")

    @staticmethod
    def request_error(q: dict[str, str]) -> str | None:
        if q.get("response_type") != "code":
            return "unsupported_response_type"
        if "openid" not in q.get("scope", "").split():
            return "invalid_scope"
        if not q.get("state") or q.get("code_challenge_method") != "S256" or len(q.get("code_challenge", "")) != 43:
            return "invalid_request"
        return None

    def back(self, q: dict[str, str], **params: str) -> str:
        return f"{q['redirect_uri']}?{urlencode({**params, 'state': q.get('state', ''), 'iss': self.c.issuer})}"

    def authorize(self, q: dict[str, str], person: Person, sid: str | None) -> tuple[str, str | None]:
        """Where the browser goes next, and its session here."""
        client_id = q["client_id"]
        if person.status != "active" or not person.roles.get(client_id):
            return self.back(q, error="access_denied"), None
        session = self.sessions.get(sid or "")
        if session is None or session.person != person.id:
            session = Session(str(uuid.uuid4()), person.id)
            self.sessions[session.sid] = session
        session.clients.add(client_id)
        code = secrets.token_urlsafe(32)
        self.codes[code] = {
            **{k: q.get(k) for k in ("client_id", "redirect_uri", "code_challenge", "nonce", "scope")},
            "sid": session.sid,
            "until": time.time() + CODE_TTL,
        }
        return self.back(q, code=code), session.sid

    # ---------------------------------------------------------------- tokens

    def client_of(self, authorization: str) -> str:
        scheme, _, value = authorization.partition(" ")
        try:
            name, _, word = base64.b64decode(value, validate=True).decode().partition(":")
        except ValueError:
            name, word = "", ""
        client_id = unquote_plus(name)
        known = self.c.secrets.get(client_id)
        if scheme.lower() != "basic" or not known:
            raise OAuthRefusal("invalid_client", 401)
        if not secrets.compare_digest(known.encode(), unquote_plus(word).encode()):
            raise OAuthRefusal("invalid_client", 401)
        return client_id

    def token(self, authorization: str, form: dict[str, str]) -> dict[str, Any]:
        client_id = self.client_of(authorization)
        grant = form.get("grant_type", "")
        if grant == "client_credentials":
            return self.service_grant(client_id, form)
        if grant not in ("authorization_code", "refresh_token"):
            raise OAuthRefusal("unsupported_grant_type")
        if client_id not in WEB_CLIENTS:
            raise OAuthRefusal("unauthorized_client")
        return (
            self.code_grant(client_id, form) if grant == "authorization_code" else self.refresh_grant(client_id, form)
        )

    def code_grant(self, client_id: str, form: dict[str, str]) -> dict[str, Any]:
        code = self.codes.pop(form.get("code", ""), None)  # works once, whatever comes of it
        if code is None or code["client_id"] != client_id or code["redirect_uri"] != form.get("redirect_uri"):
            raise OAuthRefusal("invalid_grant")
        digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        if code["until"] < time.time() or challenge != code["code_challenge"]:
            raise OAuthRefusal("invalid_grant")
        session, person = self.live(code["sid"], client_id)
        answer = self.issue(session, person, client_id, code["scope"])
        now = int(time.time())
        claims: dict[str, Any] = {"iss": self.c.issuer, "sub": person.id, "aud": client_id, "sid": session.sid}
        claims |= {"iat": now, "auth_time": now, "exp": now + self.access_ttl}
        if code["nonce"]:
            claims["nonce"] = code["nonce"]
        if "profile" in code["scope"].split():
            claims["name"] = person.name
        if "email" in code["scope"].split():
            claims |= {"email": person.email, "email_verified": True}
        return {**answer, "id_token": self.mint.sign(claims, typ="JWT")}

    def refresh_grant(self, client_id: str, form: dict[str, str]) -> dict[str, Any]:
        entry = self.refresh.get(form.get("refresh_token", ""))
        if entry is None or entry["client"] != client_id:
            raise OAuthRefusal("invalid_grant")
        if entry["used"]:  # a replaced token again: stolen or replayed, so the session ends (no grace period here)
            self.sessions.pop(entry["sid"], None)
            raise OAuthRefusal("invalid_grant")
        session, person = self.live(entry["sid"], client_id)
        entry["used"] = True
        return self.issue(session, person, client_id, entry["scope"])

    def live(self, sid: str, client_id: str) -> tuple[Session, Person]:
        session = self.sessions.get(sid)
        person = self.people.get(session.person) if session else None
        if session is None or person is None or person.status != "active" or not person.roles.get(client_id):
            raise OAuthRefusal("invalid_grant")
        return session, person

    def issue(self, session: Session, person: Person, client_id: str, scope: str) -> dict[str, Any]:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.c.issuer,
            "sub": person.id,
            "aud": client_id,
            "roles": list(person.roles[client_id]),
            "sid": session.sid,
            "client_id": client_id,
            "jti": str(uuid.uuid4()),
            "iat": now,
            "exp": now + self.access_ttl,
        }
        if person.org_id:
            claims["org_id"] = person.org_id
        again = secrets.token_urlsafe(32)
        self.refresh[again] = {"sid": session.sid, "client": client_id, "scope": scope, "used": False}
        return {
            "access_token": self.mint.sign(claims),
            "token_type": "Bearer",
            "expires_in": self.access_ttl,
            "scope": scope,
            "refresh_token": again,
        }

    def service_grant(self, client_id: str, form: dict[str, str]) -> dict[str, Any]:
        if client_id == "stores-identity":
            audience, held = API_AUDIENCE, frozenset({USERS_READ, REGISTRATIONS_APPROVE})
        elif client_id in CLIENT_SCOPES:
            audience, held = SERVICE_AUDIENCE, CLIENT_SCOPES[client_id]
        else:
            raise OAuthRefusal("unauthorized_client")
        if form.get("audience", audience) != audience:
            raise OAuthRefusal("invalid_target")
        asked = set(form.get("scope", "").split()) or set(held)
        if not asked <= held:
            raise OAuthRefusal("invalid_scope")
        now, scope = int(time.time()), " ".join(sorted(asked))
        claims = {
            "iss": self.c.issuer,
            "sub": client_id,
            "client_id": client_id,
            "aud": audience,
            "roles": ["service"],
            "scope": scope,
            "jti": str(uuid.uuid4()),
            "iat": now,
            "exp": now + self.service_ttl,
        }
        body = {"access_token": self.mint.sign(claims), "token_type": "Bearer"}
        return {**body, "expires_in": self.service_ttl, "scope": scope}

    # ---------------------------------------------------------------- ending sessions

    async def end(self, sessions: list[Session], *, tell: bool = True, by: str = "sid") -> list[dict[str, Any]]:
        """End sessions here and send each app its signed logout token; what came of every call."""
        told: list[dict[str, Any]] = []
        sent: set[tuple[str, str]] = set()
        for s in sessions:
            self.sessions.pop(s.sid, None)
            for client_id in sorted(s.clients) if tell else ():
                if by == "sub":  # one token for all of the person's sessions in the app
                    if (client_id, s.person) in sent:
                        continue
                    sent.add((client_id, s.person))
                about = {"sub": s.person} if by == "sub" else {"sub": s.person, "sid": s.sid}
                told += await self._tell(client_id, about)
        self.backchannel += told
        return told

    async def _tell(self, client_id: str, about: dict[str, str]) -> list[dict[str, Any]]:
        now = int(time.time())
        claims = {"iss": self.c.issuer, "aud": client_id, "iat": now, "exp": now + 120, "jti": str(uuid.uuid4())}
        token = self.mint.sign({**claims, **about, "events": {BACKCHANNEL_EVENT: {}}}, typ="logout+jwt")
        out: list[dict[str, Any]] = []
        async with httpx.AsyncClient(transport=self.transport, timeout=5.0) as http:
            for url in self.c.backchannel_urls:
                try:
                    status: int | None = (await http.post(url, data={"logout_token": token})).status_code
                except httpx.HTTPError as exc:
                    log.warning("no answer from %s (%s)", url, type(exc).__name__)
                    status = None
                out.append({"client": client_id, "url": url, "status": status})
                if status == 200:
                    break
        return out

    def sessions_of(self, person: Person) -> list[Session]:
        return [s for s in self.sessions.values() if s.person == person.id]

    # ---------------------------------------------------------------- the internal API

    def service_call(self, authorization: str, scope: str) -> None:
        scheme, _, token = authorization.partition(" ")
        try:
            claims = jwt.decode(
                token if scheme.lower() == "bearer" else "",
                self.mint.private.public_key(),
                algorithms=["ES256"],
                audience=API_AUDIENCE,
                issuer=self.c.issuer,
            )
        except jwt.PyJWTError as exc:
            raise Refusal(401, "Invalid token.") from exc
        if scope not in str(claims.get("scope", "")).split():
            raise Refusal(403, "This client may not do that.")

    def user(self, user_id: str) -> dict[str, Any]:
        try:
            p = self.people.get(str(uuid.UUID(user_id)))
        except ValueError:
            raise Refusal(422, "Not an id.") from None
        if p is None:
            raise Refusal(404, "No such user.")
        first, last = p.names
        return {
            "user_id": p.id,
            "name": p.name,
            "org_id": p.org_id,
            "organisation": self.organisations.get(p.org_id or ""),
            "active": p.status == "active",
            "given_name": first,
            "family_name": last,
            "country": p.country,
            "department": p.department,
            "phone": p.phone,
        }

    def _approver(self, approver: Any) -> None:
        p = self.people.get(str(approver))
        if p is None or p.status != "active" or "sia_admin" not in p.roles.get("sia", []):
            raise Refusal(403, "You may not decide on sign-ups.")

    def registrations(self, approver: str, apps: list[str]) -> list[dict[str, Any]]:
        self._approver(approver)
        found = [p for p in self.people.values() if p.status == "pending" and (not apps or p.signup_client in apps)]
        found.sort(key=lambda p: p.created_at)
        return [
            {
                "user_id": p.id,
                "email": p.email,
                "name": p.name,
                "given_name": p.names[0],
                "family_name": p.names[1],
                "requested_org": p.requested_org,
                "country": p.country,
                "department": p.department,
                "phone": p.phone,
                "signup_client": p.signup_client,
                "created_at": p.created_at,
            }
            for p in found[:MAX_LISTED]
        ]

    def decide(self, user_id: str, what: str, body: dict[str, Any]) -> dict[str, Any]:
        self._check_decision(what, body)
        self._approver(body["approver"])
        person = self.people.get(user_id)
        if person is None or person.status != "pending":
            raise Refusal(404, "No such sign-up is waiting.")
        decision = {"what": what, "at": datetime.now(UTC).isoformat(), "email": person.email, "user_id": person.id}
        if what == "reject":
            person.status = "rejected"
            self.decisions.append({**decision, **body})
            return {"user_id": person.id, "status": "rejected"}
        if "new_org" in body:
            name = body["new_org"]["name"].strip()
            if name.lower() in {n.lower() for n in self.organisations.values()}:
                raise Refusal(409, "An organisation with that name exists.")
            org_id = self.org(name)
        else:
            org_id = str(body["org_id"])
            if org_id not in self.organisations:
                raise Refusal(422, "That organisation does not exist.")
        person.status, person.org_id = "active", org_id
        person.roles = {app: list(names) for app, names in body["roles"].items()}
        self.decisions.append({**decision, **body, "org_id": org_id})
        return {"user_id": person.id, "status": "active", "org_id": org_id}

    @staticmethod
    def _check_decision(what: str, body: dict[str, Any]) -> None:
        if what == "reject":
            reason = body.get("reason")
            if set(body) != {"approver", "reason"} or not isinstance(reason, str) or not 1 <= len(reason) <= 500:
                raise Refusal(422, "Give a reason of at most 500 characters.")
            return
        if set(body) not in ({"approver", "roles", "org_id"}, {"approver", "roles", "new_org"}):
            raise Refusal(422, "Give the approver, the roles and either org_id or new_org.")
        new, roles = body.get("new_org"), body["roles"]
        if "new_org" in body and not (
            isinstance(new, dict) and set(new) == {"name"} and isinstance(new["name"], str) and new["name"].strip()
        ):
            raise Refusal(422, "A new organisation is a name.")
        if not isinstance(roles, dict) or not roles:
            raise Refusal(422, "Give at least one role.")
        for app, names in roles.items():
            if not isinstance(names, list) or not names or not set(map(str, names)) <= MAY_GIVE.get(app, set()):
                raise Refusal(422, "You may not give these roles.")

    # ---------------------------------------------------------------- test controls

    def view(self, p: Person) -> dict[str, Any]:
        kept = ("key", "id", "name", "email", "roles", "org_id", "status")
        return {**{k: getattr(p, k) for k in kept}, "organisation": self.organisations.get(p.org_id or "")}

    def state(self) -> dict[str, Any]:
        return {
            "people": [self.view(p) for p in self.people.values()],
            "organisations": self.organisations,
            "sessions": [
                {"sid": s.sid, "person": s.person, "clients": sorted(s.clients)} for s in self.sessions.values()
            ],
            "waiting": [self.view(p) for p in self.people.values() if p.status == "pending"],
            "decisions": self.decisions,
            "backchannel": self.backchannel,
            "access_ttl": self.access_ttl,
            "service_ttl": self.service_ttl,
        }


# -------------------------------------------------------------------------------------------------- the pages

STYLE = (
    "body{font:16px/1.5 system-ui,sans-serif;max-width:40rem;margin:2rem auto;padding:0 1rem}"
    "ul{list-style:none;padding:0}li{margin:.5rem 0}button{font:inherit;padding:.5rem;width:100%;text-align:left}"
    "label{display:block;margin:.5rem 0}input{font:inherit;display:block;width:100%;box-sizing:border-box}"
)


def page(title: str, body: str, status: int = 200) -> HTMLResponse:
    text = (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
        f'<meta name="viewport" content="width=device-width, initial-scale=1"><style>{STYLE}</style></head>'
        f"<body><main><h1>{html.escape(title)}</h1><p>Stand-in sign-in service, for tests only.</p>"
        f"{body}</main></body></html>"
    )
    # No form-action: it would also apply to the redirect back to the application.
    policy = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"
    return HTMLResponse(text, status, headers={**NO_STORE, "Content-Security-Policy": policy})


def _describe(p: Person) -> str:
    held = "; ".join(f"{app}: {', '.join(names)}" for app, names in p.roles.items()) or "no role"
    return f"{p.email}, {p.status}, {held}"


def choose_page(s: SignIn, q: dict[str, str]) -> HTMLResponse:
    hidden = "".join(
        f'<input type="hidden" name="{name}" value="{html.escape(q[name])}">' for name in AUTHORIZE_FIELDS if name in q
    )
    rows = "".join(
        f'<li><button name="person" value="{html.escape(p.id)}" aria-label="Sign in as {html.escape(p.name)}">'
        f"<strong>{html.escape(p.name)}</strong><br><small>{html.escape(_describe(p))}</small></button></li>"
        for p in s.people.values()
    )
    client = html.escape(q["client_id"])
    return page(
        "Who is signing in?",
        f"<p>To continue to <strong>{client}</strong>, choose a person.</p>"
        f'<form method="post" action="/authorize">{hidden}<ul aria-label="People">{rows}</ul>'
        '<button name="cancel" value="1">Cancel</button></form>'
        '<section aria-labelledby="new"><h2 id="new">Create an account</h2><form method="post" action="/signup">'
        f'<input type="hidden" name="client_id" value="{client}">'
        '<label>Your name <input name="name" required></label>'
        '<label>Email <input name="email" type="email" required></label>'
        '<label>Organisation <input name="organisation"></label><button>Sign up</button></form></section>',
    )


# --------------------------------------------------------------------------------------------------- the app


async def form_of(request: Request) -> dict[str, str]:
    fields = parse_qs((await request.body()).decode(errors="replace"), keep_blank_values=True)
    return {k: v[0] for k, v in fields.items()}


async def json_of(request: Request) -> dict[str, Any]:
    raw = await request.body()
    try:
        body = json.loads(raw) if raw else {}
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise Refusal(422, "The body must be a JSON object.")
    return body


def build_app(config: Config, *, backchannel_transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    s = SignIn(config, backchannel_transport)
    app = FastAPI(title="signin stand-in", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.signin = s

    @app.exception_handler(Refusal)
    async def refused(_: Request, exc: Refusal) -> JSONResponse:
        return JSONResponse({"detail": exc.detail}, exc.status, headers=NO_STORE)

    @app.exception_handler(OAuthRefusal)
    async def oauth_refused(_: Request, exc: OAuthRefusal) -> JSONResponse:
        extra = {"WWW-Authenticate": 'Basic realm="signin"'} if exc.status == 401 else {}
        return JSONResponse({"error": exc.error}, exc.status, headers={**NO_STORE, **extra})

    _service_routes(app, s)
    _browser_routes(app, s)
    _test_routes(app, s)
    return app


def _service_routes(app: FastAPI, s: SignIn) -> None:
    issuer = s.c.issuer

    @app.get("/health/live")
    @app.get("/health/ready")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/.well-known/openid-configuration")
    async def discovery() -> dict[str, Any]:
        return {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/authorize",
            "token_endpoint": f"{issuer}/token",
            "jwks_uri": f"{issuer}/jwks.json",
            "end_session_endpoint": f"{issuer}/logout",
            "response_types_supported": ["code"],
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": ["ES256"],
            "scopes_supported": ["openid", "profile", "email"],
            "grant_types_supported": ["authorization_code", "refresh_token", "client_credentials"],
            "token_endpoint_auth_methods_supported": ["client_secret_basic"],
            "code_challenge_methods_supported": ["S256"],
            "authorization_response_iss_parameter_supported": True,
            "backchannel_logout_supported": True,
            "backchannel_logout_session_supported": True,
        }

    @app.get("/jwks.json")
    async def jwks() -> dict[str, Any]:
        return s.mint.jwks()

    @app.post("/token")
    async def token(request: Request) -> JSONResponse:
        answer = s.token(request.headers.get("authorization", ""), await form_of(request))
        return JSONResponse(answer, headers=NO_STORE)

    @app.get("/internal/users/{user_id}")
    async def user(user_id: str, request: Request) -> dict[str, Any]:
        s.service_call(request.headers.get("authorization", ""), USERS_READ)
        return s.user(user_id)

    @app.get("/internal/registrations")
    async def registrations(request: Request) -> dict[str, Any]:
        s.service_call(request.headers.get("authorization", ""), REGISTRATIONS_APPROVE)
        query = request.query_params
        return {"registrations": s.registrations(query.get("approver", ""), query.getlist("app"))}

    async def decide(user_id: str, what: str, request: Request) -> dict[str, Any]:
        s.service_call(request.headers.get("authorization", ""), REGISTRATIONS_APPROVE)
        return s.decide(user_id, what, await json_of(request))

    @app.post("/internal/registrations/{user_id}/approve")
    async def approve(user_id: str, request: Request) -> dict[str, Any]:
        return await decide(user_id, "approve", request)

    @app.post("/internal/registrations/{user_id}/reject")
    async def reject(user_id: str, request: Request) -> dict[str, Any]:
        return await decide(user_id, "reject", request)


def _browser_routes(app: FastAPI, s: SignIn) -> None:
    async def authorize(q: dict[str, str], choice: dict[str, str] | None, sid: str | None) -> Response:
        try:
            s.check_client(q)
            person = s.find(choice["person"]) if choice and "cancel" not in choice and "person" in choice else None
        except Refusal as exc:
            return page("Sign-in cannot start", f"<p>{html.escape(exc.detail)}</p>", 400)
        problem = s.request_error(q)
        if problem is None and choice and "cancel" in choice:
            problem = "access_denied"
        if problem is not None:
            return RedirectResponse(s.back(q, error=problem), 303, headers=NO_STORE)
        if person is None:
            return choose_page(s, q)
        target, new_sid = s.authorize(q, person, sid)
        answer = RedirectResponse(target, 303, headers=NO_STORE)
        if new_sid:
            answer.set_cookie(COOKIE, new_sid, httponly=True, samesite="lax", path="/")
        return answer

    @app.get("/authorize")
    async def ask(request: Request) -> Response:
        return await authorize(dict(request.query_params), None, None)

    @app.post("/authorize")
    async def chosen(request: Request) -> Response:
        form = await form_of(request)
        return await authorize(form, form, request.cookies.get(COOKIE))

    @app.post("/signup")
    async def signup(request: Request) -> HTMLResponse:
        form = await form_of(request)
        email = form.get("email", "").strip()
        try:
            if "@" not in email:
                raise Refusal(422, "An email address is needed.")
            s.register(form.get("name", ""), email, form.get("client_id", ""), organisation=form.get("organisation"))
        except Refusal as exc:
            return page("Sign-up not possible", f"<p>{html.escape(exc.detail)}</p>", exc.status)
        return page("Your sign-up is waiting", "<p>An administrator has to approve it before you can sign in.</p>")

    @app.get("/logout")
    async def logout(request: Request) -> HTMLResponse:
        session = s.sessions.get(request.cookies.get(COOKIE, ""))
        if session is not None:
            await s.end([session])
        origins = s.c.origins.get(request.query_params.get("client_id", ""), ())
        links = "".join(f'<li><a href="{html.escape(o)}/">Back to {html.escape(o)}</a></li>' for o in origins)
        answer = page("You are signed out", f"<ul>{links}</ul>")
        answer.delete_cookie(COOKIE, path="/", httponly=True, samesite="lax")
        return answer


def _test_routes(app: FastAPI, s: SignIn) -> None:
    """Test controls: nothing a real sign-in service has."""

    def roles_in(body: dict[str, Any]) -> dict[str, list[str]]:
        roles = body.get("roles") or {}
        if not isinstance(roles, dict) or not all(isinstance(names, list) for names in roles.values()):
            raise Refusal(422, "roles is {app: [names]}.")
        return roles

    def fields(body: dict[str, Any], *allowed: str) -> dict[str, Any]:
        if unknown := set(body) - set(allowed):
            raise Refusal(422, f"Unknown: {', '.join(sorted(unknown))}.")
        return body

    @app.get("/test/state")
    async def state() -> dict[str, Any]:
        return s.state()

    @app.post("/test/people", status_code=201)
    async def add_person(request: Request) -> dict[str, Any]:
        profile = ("organisation", "country", "department", "phone")
        body = fields(await json_of(request), "name", "email", "key", "roles", *profile)
        body["roles"] = roles_in(body)
        return s.view(s.add(str(body.pop("name", "")), body.pop("email", ""), **body))

    @app.post("/test/people/{who}/roles")
    async def set_roles(who: str, request: Request) -> dict[str, Any]:
        person = s.find(who)
        person.roles = {a: list(r) for a, r in roles_in(fields(await json_of(request), "roles")).items()}
        return s.view(person)

    @app.post("/test/people/{who}/disable")
    async def disable(who: str, request: Request) -> dict[str, Any]:
        person = s.find(who)
        tell = fields(await json_of(request), "backchannel").get("backchannel", True) is not False
        person.status = "disabled"
        return {**s.view(person), "backchannel": await s.end(s.sessions_of(person), tell=tell)}

    @app.post("/test/people/{who}/enable")
    async def enable(who: str) -> dict[str, Any]:
        person = s.find(who)
        person.status = "active"
        return s.view(person)

    @app.post("/test/people/{who}/logout")
    async def end_sessions(who: str, request: Request) -> dict[str, Any]:
        by = fields(await json_of(request), "by").get("by", "sid")
        if by not in ("sid", "sub"):
            raise Refusal(422, "by is sid or sub.")
        found = s.sessions_of(s.find(who))
        return {"ended": len(found), "backchannel": await s.end(found, by=by)}

    @app.post("/test/registrations", status_code=201)
    async def add_registration(request: Request) -> dict[str, Any]:
        profile = ("organisation", "country", "department", "phone")
        body = fields(await json_of(request), "name", "email", "app", *profile)
        name, email, client = str(body.pop("name", "")), body.pop("email", ""), body.pop("app", "stores")
        return s.view(s.register(name, email, client, **body))

    @app.post("/test/settings")
    async def settings(request: Request) -> dict[str, int]:
        body = fields(await json_of(request), "access_ttl", "service_ttl")
        if not all(isinstance(v, int) and v > 0 for v in body.values()):
            raise Refusal(422, "Lifetimes are whole seconds, more than 0.")
        s.access_ttl = body.get("access_ttl", s.access_ttl)
        s.service_ttl = body.get("service_ttl", s.service_ttl)
        return {"access_ttl": s.access_ttl, "service_ttl": s.service_ttl}


def main() -> None:
    import uvicorn

    config = Config.from_env()
    if urlsplit(config.issuer).scheme not in ("http", "https"):
        raise SystemExit("SIGNIN_ISSUER must be a web address")
    host = os.environ.get("SIGNIN_HOST") or "0.0.0.0"  # noqa: S104  (a container's own address)
    # Its state is in this process: never more than one worker.
    uvicorn.run(build_app(config), host=host, port=int(os.environ.get("SIGNIN_PORT") or 8000), workers=1)


if __name__ == "__main__":
    main()
