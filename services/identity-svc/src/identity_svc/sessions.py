"""identity-svc as the session service (`AUTH_MODE=suite`).

People sign in at the suite's sign-in service (OpenID Connect, authorization code + PKCE). This module is the
client side of that and everything that follows from it:

- `Provider`: the sign-in service over HTTP (discovery document, JWKS, token endpoint). Every URL comes from
  settings or from the discovery document; server-to-server URLs can be given as lists and are tried in order.
- `SessionService`: the sign-in round trip (`begin`, `complete`), the session behind the browser's cookie
  (`access_token`, which refreshes under a per-session lease), and its end (`end`, `end_by_sid`,
  `end_by_subject`, `backchannel_logout`).
- `Directory`: the person's entry in `accounts` (id = the sign-in service's `sub`) and the organisation record
  (id = its `org_id`), written at sign-in.

What is kept where:

- The browser holds a random **session handle** in a cookie and nothing else. The database holds only the
  handle's SHA-256.
- The sign-in service's access and refresh tokens are kept in `sessions`, sealed with the service's data key
  (AES-GCM, bound to the session id). They never go to a browser: the gateway asks for the access token on each
  API call and puts it in `Authorization` itself.
- A session ends when it is deleted. There is no revocation list in this mode.

Refreshing. The sign-in service rotates refresh tokens and treats one presented twice as stolen, so exactly one
process may refresh a session at a time, across every host that shares the database. The lease is a field on
the session document, taken with one conditional update; its expiry is decided in code from the stored time
(hosts are expected to keep their clocks within a few seconds, as for the leader locks). The holder's call to
the sign-in service is bounded to less than the lease, and it saves only while it still holds the lease.

Lost answers. When a refresh was sent and no answer came (the sign-in service hung, or the line broke), the token
may have been replaced there without us knowing. It takes the old one again for a few seconds only (10);
after that the old one counts as stolen, and the person is signed out everywhere. So the refresh is repeated at
once, beside the request, until there is an answer (`_settle`): waiting for the person's next click is too late.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

import httpx
import jwt
from cryptography.exceptions import InvalidTag
from pymongo.errors import DuplicateKeyError

from cimh_common.auth import ALGORITHM, CIMH_DOMAIN, JwksCache, Principal, TokenVerifier, role_for
from cimh_common.errors import ProblemError
from cimh_common.ids import ulid
from cimh_common.outbox import new_event

from .config import APPS, OidcClient, Settings
from .security import Envelope
from .service import user_ref

log = logging.getLogger("identity.sessions")

BACKCHANNEL_EVENT = "http://schemas.openid.net/event/backchannel-logout"
LOGOUT_TOKEN_TYP = "logout+jwt"  # noqa: S105  # nosec B105  (a JWT header value)
DISCOVERY_PATH = "/.well-known/openid-configuration"
DISCOVERY_TTL_SECONDS = 600.0
RETURN_TO_MAX = 512
# A caller that finds another process refreshing gets the current token while it is still good for this long;
# with less left it waits for the new one.
WAIT_BELOW_SECONDS = 10.0
POLL_SECONDS = 0.1
# After a refresh whose answer was lost: ask again this often. One try (`oidc_timeout`, 4 s) and this pause
# together must stay under the time the sign-in service still takes a replaced refresh token (10 s).
SETTLE_EVERY_SECONDS = 3.0
SETTLE_FOR_SECONDS = 15 * 60.0
SETTLE_LIMIT = 50  # sessions at a time, per process
# A waiter gives the holder its whole lease and this much more, then answers 503.
WAIT_MARGIN_SECONDS = 5.0
ROLE_RANK = {"user": 1, "staff": 2, "admin": 3}
SIGNIN_ACTOR = {"id": "svc:identity", "name": "identity-svc", "role": "service"}
SIGNIN_REASON = "Signed in through the sign-in service"
UNKNOWN_COUNTRY = "ZZ"  # ISO 3166 user-assigned code: not known yet
# On a directory entry: when the sign-in service said the person's account no longer exists there. The
# retention job removes the entry's personal data a fixed time after this (jobs.py).
GONE_FIELD = "suite.goneAt"


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def utcnow() -> datetime:
    return datetime.now(UTC)


class ProviderUnavailable(Exception):
    """The sign-in service did not answer, or answered something that is not an OAuth reply. `maybe_done`: the
    request may have arrived there, so what it asked for may have happened."""

    def __init__(self, detail: str = "", *, maybe_done: bool = False) -> None:
        super().__init__(detail)
        self.maybe_done = maybe_done


class OidcError(Exception):
    """The sign-in service refused the request (RFC 6749 §5.2)."""

    def __init__(self, error: str, status: int) -> None:
        super().__init__(error)
        self.error = error
        self.status = status


class SessionEnded(Exception):
    """There is no such session (never was, signed out, expired, or ended by the sign-in service)."""


class SignInError(Exception):
    """The sign-in round trip failed. `app` is set once the request is known to be one this service started,
    which is when the browser can be sent back to that app with `code`."""

    def __init__(self, code: str, detail: str, app: str | None = None) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.app = app


class AccountConflict(Exception):
    """Another directory entry already holds this email address."""


class InvalidLogoutToken(Exception):
    pass


# ---------------------------------------------------------------------------------------------- the provider


class Provider:
    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.s = settings
        self.issuer = settings.issuer
        self._transport = transport
        self._clock = clock
        self._doc: dict[str, Any] | None = None
        self._doc_at = float("-inf")
        self._doc_lock = asyncio.Lock()
        self.jwks = JwksCache(self._fetch_jwks)

    def _http(self) -> httpx.AsyncClient:
        # One client per call: the service runs these from whichever event loop serves the request.
        return httpx.AsyncClient(transport=self._transport, timeout=self.s.oidc_timeout, follow_redirects=False)

    async def _get_json(self, urls: tuple[str, ...]) -> dict[str, Any]:
        last: Exception | None = None
        async with self._http() as client:
            for url in urls:
                try:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    data = resp.json()
                except (httpx.HTTPError, ValueError) as exc:
                    last = exc
                    continue
                if isinstance(data, dict):
                    return data
                last = ValueError("not a JSON object")
        raise ProviderUnavailable(type(last).__name__ if last else "no URL")

    async def discovery(self) -> dict[str, Any]:
        """The discovery document, kept 10 minutes; the last good one stays in use while none can be fetched."""
        if self._doc is not None and self._clock() - self._doc_at < DISCOVERY_TTL_SECONDS:
            return self._doc
        async with self._doc_lock:
            if self._doc is not None and self._clock() - self._doc_at < DISCOVERY_TTL_SECONDS:
                return self._doc
            urls = self.s.oidc_discovery_urls or (self.issuer.rstrip("/") + DISCOVERY_PATH,)
            try:
                doc = await self._get_json(urls)
            except ProviderUnavailable:
                if self._doc is not None:
                    return self._doc
                raise
            # RFC 8414 §3.3: a document for another issuer must not be used.
            if doc.get("issuer") != self.issuer:
                raise ProviderUnavailable("the discovery document names another issuer")
            for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                if not isinstance(doc.get(name), str) or not doc[name]:
                    raise ProviderUnavailable(f"the discovery document has no {name}")
            self._doc, self._doc_at = doc, self._clock()
            return doc

    async def _fetch_jwks(self) -> dict[str, Any]:
        urls = self.s.oidc_jwks_urls or ((await self.discovery())["jwks_uri"],)
        data = await self._get_json(urls)
        if not isinstance(data.get("keys"), list):
            raise ProviderUnavailable("malformed JWKS document")
        return data

    async def authorization_url(self, client: OidcClient, *, state: str, nonce: str, challenge: str) -> str:
        doc = await self.discovery()
        query = urlencode(
            {
                "response_type": "code",
                "client_id": client.client_id,
                "redirect_uri": client.redirect_uri,
                "scope": self.s.oidc_scope,
                "state": state,
                "nonce": nonce,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        endpoint = str(doc["authorization_endpoint"])
        return f"{endpoint}{'&' if '?' in endpoint else '?'}{query}"

    async def end_session_url(self, client: OidcClient) -> str:
        """Where the browser goes to sign out of the sign-in service itself, or the app's own origin when the
        sign-in service names no such page."""
        try:
            endpoint = (await self.discovery()).get("end_session_endpoint")
        except ProviderUnavailable:
            endpoint = None
        if not isinstance(endpoint, str) or not endpoint:
            return client.origin + "/"
        return f"{endpoint}{'&' if '?' in endpoint else '?'}{urlencode({'client_id': client.client_id})}"

    async def _token(self, client: OidcClient, form: dict[str, str]) -> dict[str, Any]:
        """POST the token endpoint as `client` (`client_secret_basic`). Each URL is tried in order until one
        gives an OAuth answer; a refusal (4xx with `error`) is final and is not retried elsewhere."""
        urls = self.s.oidc_token_urls or ((await self.discovery())["token_endpoint"],)
        # RFC 6749 §2.3.1: the id and the secret are form-encoded before they go into Basic.
        pair = f"{quote(client.client_id, safe='')}:{quote(client.client_secret, safe='')}"
        headers = {"Authorization": "Basic " + base64.b64encode(pair.encode()).decode(), "Accept": "application/json"}
        last, maybe_done = "no URL", False
        async with self._http() as http:
            for url in urls:
                try:
                    resp = await http.post(url, data=form, headers=headers)
                except httpx.HTTPError as exc:
                    last = type(exc).__name__
                    maybe_done = maybe_done or not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
                    continue
                try:
                    body = resp.json()
                except ValueError:
                    body = None
                if resp.status_code == 200 and isinstance(body, dict) and isinstance(body.get("access_token"), str):
                    return body
                if 400 <= resp.status_code < 500 and isinstance(body, dict) and isinstance(body.get("error"), str):
                    raise OidcError(body["error"], resp.status_code)
                last, maybe_done = f"status {resp.status_code}", True
        raise ProviderUnavailable(last, maybe_done=maybe_done)

    async def exchange_code(self, client: OidcClient, code: str, verifier: str) -> dict[str, Any]:
        return await self._token(
            client,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": client.redirect_uri,
                "code_verifier": verifier,
            },
        )

    async def refresh(self, client: OidcClient, refresh_token: str) -> dict[str, Any]:
        return await self._token(client, {"grant_type": "refresh_token", "refresh_token": refresh_token})

    async def _signed_claims(self, token: str, *, typ: tuple[str | None, ...], audience: Any) -> dict[str, Any]:
        """Claims of a JWT signed by the sign-in service (ES256, `kid`, `iss`, `aud`, `exp`, `iat`)."""
        header = jwt.get_unverified_header(token)
        if header.get("alg") != ALGORITHM:
            raise jwt.InvalidTokenError("algorithm")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise jwt.InvalidTokenError("kid")
        got = header.get("typ")
        if (got.lower() if isinstance(got, str) else got) not in typ:
            raise jwt.InvalidTokenError("typ")
        try:
            key = await self.jwks.get(kid)
        except ProblemError as exc:
            if exc.status == 401:
                raise jwt.InvalidTokenError("unknown key") from exc
            raise ProviderUnavailable("signing keys") from exc
        claims: dict[str, Any] = jwt.decode(
            token,
            key,
            algorithms=[ALGORITHM],
            issuer=self.issuer,
            audience=audience,
            leeway=30,
            options={"require": ["iss", "aud", "exp", "iat"]},
        )
        return claims

    async def id_token_claims(self, client: OidcClient, token: str, *, nonce_hash: str) -> dict[str, Any]:
        """OpenID Connect Core §3.1.3.7, for a token that came straight from the token endpoint."""
        claims = await self._signed_claims(token, typ=(None, "jwt"), audience=client.client_id)
        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            raise jwt.InvalidTokenError("sub")
        if claims.get("azp") not in (None, client.client_id):
            raise jwt.InvalidTokenError("azp")
        nonce = claims.get("nonce")
        if not isinstance(nonce, str) or not secrets.compare_digest(sha256(nonce), nonce_hash):
            raise jwt.InvalidTokenError("nonce")
        return claims

    async def logout_token_claims(self, token: str) -> dict[str, Any]:
        """OpenID Connect Back-Channel Logout 1.0 §2.6. `aud` is the client the token was made for; it must be
        one of ours."""
        ours = [c.client_id for c in self.s.oidc_clients.values()]
        try:
            claims = await self._signed_claims(token, typ=(LOGOUT_TOKEN_TYP,), audience=ours)
        except jwt.PyJWTError as exc:
            raise InvalidLogoutToken(str(exc)) from exc
        events = claims.get("events")
        if not isinstance(events, dict) or not isinstance(events.get(BACKCHANNEL_EVENT), dict):
            raise InvalidLogoutToken("events")
        if "nonce" in claims:
            raise InvalidLogoutToken("nonce")
        sid, sub = claims.get("sid"), claims.get("sub")
        if not (isinstance(sid, str) and sid) and not (isinstance(sub, str) and sub):
            raise InvalidLogoutToken("neither sid nor sub")
        if not all(v is None or isinstance(v, str) for v in (sid, sub)):
            raise InvalidLogoutToken("sid or sub")
        return claims


# --------------------------------------------------------------------------------------------- the directory


def split_name(name: str) -> tuple[str, str]:
    """The sign-in service gives one display name; the directory keeps a first and a last name. The last word
    is the last name; one word alone is a first name."""
    words = name.split()
    if len(words) < 2:
        return (words[0] if words else ""), ""
    return " ".join(words[:-1]), words[-1]


def status_event(event_type: str, acc: dict[str, Any], correlation_id: str) -> dict[str, Any]:
    """The outbox entry for a change of an entry's status; `acc` is the entry as it will be after the change."""
    evt = new_event(event_type, user_ref(acc), correlation_id=correlation_id, actor_id=SIGNIN_ACTOR["id"])
    return evt.model_dump(mode="python")


class Directory:
    """`accounts` and `organisations` as a directory of people who have signed in (design note §4.1).

    The entry's id is the sign-in service's `sub`; the organisation's id is its `org_id`. Name, email, role and
    organisation come from the sign-in service at every sign-in; everything else on the entry (addresses,
    defaults) is this application's own and is never touched here.
    """

    def __init__(self, db: Any) -> None:
        self.accounts = db["accounts"]
        self.organisations = db["organisations"]

    @staticmethod
    def role_of(app_roles: dict[str, list[str]]) -> str | None:
        """The directory's one role for a person with roles in one or both apps: the highest."""
        found = [r for r in (role_for(aud, roles) for aud, roles in app_roles.items()) if r in ROLE_RANK]
        return max(found, key=lambda r: ROLE_RANK[r]) if found else None

    async def ensure_organisation(self, org_id: str) -> None:
        """A record for an organisation seen for the first time. Its name is not in any token, so the record
        starts with a placeholder (`nameKnown: false`); a record that exists is never changed here."""
        now = utcnow()
        await self.organisations.update_one(
            {"id": org_id},
            {
                "$setOnInsert": {
                    "id": org_id,
                    "name": f"Organisation {org_id}",
                    "nameKey": f"suite:{org_id}".lower(),
                    "nameKnown": False,
                    "country": UNKNOWN_COUNTRY,
                    "type": None,
                    "active": True,
                    "aliases": [],
                    "emailDomains": [],
                    "source": "suite",
                    "createdAt": now,
                    "updatedAt": now,
                    "version": 1,
                }
            },
            upsert=True,
        )

    async def mark_gone(self, sub: str, at: datetime | None = None) -> bool:
        """Note on the entry that the person's account no longer exists at the sign-in service.

        True when this call set the mark. The first mark stands (the same news arriving twice must not start
        the retention period again); an entry that is unknown or already erased is left alone. Nothing else on
        the entry changes: its data stays until the retention job removes it.
        """
        when = at or utcnow()
        res = await self.accounts.update_one(
            {"id": sub, "deletedAt": {"$exists": False}, GONE_FIELD: {"$exists": False}},
            {"$set": {GONE_FIELD: when, "updatedAt": when}, "$inc": {"version": 1}},
        )
        return bool(res.modified_count)

    async def record_roles(self, sub: str, audience: str, roles: list[str], org_id: str | None) -> None:
        """Roles and organisation as a later token of the same person states them (a refresh re-reads them)."""
        acc = await self.accounts.find_one({"id": sub})
        if acc is None:
            return
        app_roles = {**((acc.get("suite") or {}).get("roles") or {}), audience: list(roles)}
        changes: dict[str, Any] = {}
        role = self.role_of(app_roles)
        if role and role != acc.get("role"):
            changes["role"] = role
        if org_id and org_id != acc.get("organisationId"):
            await self.ensure_organisation(org_id)
            changes["organisationId"] = org_id
        if app_roles != ((acc.get("suite") or {}).get("roles") or {}):
            changes[f"suite.roles.{audience}"] = list(roles)
        if changes:
            changes["updatedAt"] = utcnow()
            await self.accounts.update_one({"id": sub}, {"$set": changes, "$inc": {"version": 1}})

    async def record_sign_in(self, principal: Principal, id_claims: dict[str, Any]) -> dict[str, Any]:
        """Create or bring up to date the entry of the person who just signed in; returns it."""
        sub = principal.sub
        email = str(id_claims.get("email") or "").strip().lower()
        if not email:
            raise SignInError("signin_failed", "the sign-in service gave no email address")
        first, last = split_name(str(id_claims.get("name") or ""))
        org_id = principal.org_id
        if org_id:
            await self.ensure_organisation(org_id)
        now = utcnow()
        for _ in range(3):
            acc = await self.accounts.find_one({"id": sub})
            if acc is None:
                other = await self.accounts.find_one({"email": email}, {"_id": 0, "id": 1})
                if other is not None:
                    raise AccountConflict(sub)
                app_roles = {principal.audience: list(principal.roles)}
                doc: dict[str, Any] = {
                    "id": sub,
                    "email": email,
                    "firstname": first,
                    "lastname": last,
                    "role": self.role_of(app_roles) or principal.role,
                    "status": "ACTIVE",
                    "isCimh": email.endswith(CIMH_DOMAIN),
                    "organisationId": org_id,
                    "organisationText": None,
                    "addresses": [],
                    "statusHistory": [
                        {"from": None, "to": "ACTIVE", "by": SIGNIN_ACTOR, "at": now, "reason": SIGNIN_REASON}
                    ],
                    "mfa": {"enabled": False},
                    "suite": {"roles": app_roles, "emailVerified": bool(id_claims.get("email_verified"))},
                    "outbox": [],
                    "createdAt": now,
                    "updatedAt": now,
                    "version": 1,
                }
                try:
                    await self.accounts.insert_one(doc)
                except DuplicateKeyError:
                    continue  # another sign-in of the same person got there first: update instead
                return doc
            if acc.get("deletedAt"):
                # Erased here on the person's request (or purged): signing in must not fill the entry again.
                raise SignInError("no_access", "this account was erased")
            suite = acc.get("suite") or {}
            app_roles = {**(suite.get("roles") or {}), principal.audience: list(principal.roles)}
            want: dict[str, Any] = {
                "email": email,
                "firstname": first,
                "lastname": last,
                "role": self.role_of(app_roles) or principal.role,
                "isCimh": email.endswith(CIMH_DOMAIN),
                "status": "ACTIVE",
            }
            if org_id:
                want["organisationId"] = org_id
            changes = {k: v for k, v in want.items() if acc.get(k) != v}
            if (suite.get("roles") or {}) != app_roles:
                changes[f"suite.roles.{principal.audience}"] = list(principal.roles)
            if suite.get("emailVerified") != bool(id_claims.get("email_verified")):
                changes["suite.emailVerified"] = bool(id_claims.get("email_verified"))
            # A sign-in proves the account exists at the sign-in service: a "gone" mark was wrong, and
            # leaving it would have the retention job erase a live person's entry.
            gone = bool(suite.get("goneAt"))
            if not changes and not gone:
                return dict(acc)
            update: dict[str, Any] = {"$set": {**changes, "updatedAt": now}, "$inc": {"version": 1}}
            if gone:
                update["$unset"] = {GONE_FIELD: ""}
            only_if: dict[str, Any] = {"id": sub}
            if "status" in changes:  # the sign-in service decides who is active
                entry = {
                    "from": acc.get("status"),
                    "to": "ACTIVE",
                    "by": SIGNIN_ACTOR,
                    "at": now,
                    "reason": SIGNIN_REASON,
                }
                update["$push"] = {"statusHistory": entry}
                # Conditional on the status just read, so two sign-ins at once record (and publish) it once.
                only_if["status"] = acc.get("status")
                if acc.get("status") == "SUSPENDED":
                    # The other services stopped acting for this person on `user.suspended`: tell them again.
                    evt = status_event("user.reactivated", {**acc, **want}, f"signin-{ulid()}")
                    update["$push"]["outbox"] = evt
            try:
                res = await self.accounts.update_one(only_if, update)
            except DuplicateKeyError as exc:
                raise AccountConflict(sub) from exc
            if "status" in only_if and not res.matched_count:
                continue  # the status changed meanwhile: read the entry again
            return {**acc, **want}
        raise AccountConflict(sub)


# ---------------------------------------------------------------------------------------------- the sessions


@dataclass(frozen=True)
class SignedIn:
    app: str
    handle: str
    return_to: str
    sub: str
    role: str


def safe_return_to(value: str | None) -> str:
    """A path on the app's own origin, or `/`. Never a URL: `//host`, `/\\host` and anything with a scheme or
    a control character are refused."""
    if not value or len(value) > RETURN_TO_MAX or not value.startswith("/"):
        return "/"
    if value.startswith(("//", "/\\")) or "\\" in value or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return "/"
    return value


def _claims_as_issued(token: str) -> dict[str, Any]:
    """The claims of an access token that has just come from the sign-in service's token endpoint, read without
    checking the signature: only to learn when it expires and whose it is. Every service that is given the
    token checks its signature; nothing here trusts these claims for access."""
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("not a JWT")
    claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    if not isinstance(claims, dict):
        raise ValueError("not a JWT")
    return claims


class SessionService:
    def __init__(
        self,
        settings: Settings,
        db: Any,
        envelope: Envelope,
        provider: Provider,
        *,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self.s = settings
        self.sessions = db["sessions"]
        self.states = db["signin_states"]
        self.env = envelope
        self.provider = provider
        self.directory = Directory(db)
        self.now = now
        self.on_event: Callable[[str, str], None] = lambda event, role: None
        # Called with the person's id when the sign-in service ended a session (not a sign-out here): their
        # account may have changed there. Must return at once and not raise (`account_sync.BackgroundChecks`).
        self.on_ended_there: Callable[[str], None] = lambda sub: None
        self._settling: dict[str, asyncio.Task[None]] = {}  # session id -> its repeated refresh
        # One verifier per app: a token for SIA must never open a SHOP session, and the other way round.
        self._verifiers = {
            app: TokenVerifier(provider.jwks, issuer=settings.issuer, audiences=(client.audience,))
            for app, client in settings.oidc_clients.items()
        }

    def client(self, app: str) -> OidcClient:
        return self.s.oidc_clients[app]

    # ------------------------------------------------------------------ signing in

    async def begin(self, app: str, return_to: str | None, *, mobile: dict[str, str] | None = None) -> tuple[str, str]:
        """Start a sign-in for `app`: (the sign-in service's URL to send the browser to, the binder that goes
        into this browser's cookie). The state, nonce and PKCE verifier stay here, keyed by the state's hash.
        `mobile`: what SIA Mobile sent, when it started this (`mobile.py`)."""
        if app not in APPS:
            raise ProblemError(422, "VALIDATION_FAILED", "app must be shop or sia")
        client = self.client(app)
        state, nonce, binder = (secrets.token_urlsafe(32) for _ in range(3))
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        try:
            url = await self.provider.authorization_url(client, state=state, nonce=nonce, challenge=challenge)
        except ProviderUnavailable as exc:
            raise ProblemError(503, "DEPENDENCY_UNAVAILABLE", "Sign-in is unavailable; try again in a moment") from exc
        now = self.now()
        state_id = sha256(state)
        await self.states.insert_one(
            {
                "_id": state_id,
                "app": app,
                "binderHash": sha256(binder),
                "nonceHash": sha256(nonce),
                "verifier": self.env.seal(verifier, state_id),
                "returnTo": safe_return_to(return_to),
                "createdAt": now,
                "expiresAt": now + timedelta(seconds=self.s.signin_state_ttl),
                **({"mobile": mobile} if mobile else {}),
            }
        )
        return url, binder

    async def complete(self, params: dict[str, str], binders: list[str]) -> SignedIn:
        """The sign-in service sent the browser back. Raises `SignInError`; a state is used up by its first
        callback whatever the outcome."""
        state = params.get("state") or ""
        if not state:
            raise SignInError("signin_failed", "no state")
        state_id = sha256(state)
        doc = await self.states.find_one({"_id": state_id})
        if doc is None or (await self.states.delete_one({"_id": state_id})).deleted_count != 1:
            raise SignInError("signin_failed", "unknown or used state")
        if doc["expiresAt"] <= self.now():
            raise SignInError("signin_failed", "state expired")
        # The state must come back to the browser that started it (login CSRF: someone else's code and state).
        if not any(secrets.compare_digest(sha256(b), doc["binderHash"]) for b in binders):
            raise SignInError("signin_failed", "this browser did not start the sign-in")
        app = str(doc["app"])
        client = self.client(app)
        # RFC 9207: when the answer names its issuer, it must be ours.
        if params.get("iss") not in (None, self.s.issuer):
            raise SignInError("signin_failed", "answer from another issuer", app)
        if params.get("error"):
            code = "access_denied" if params["error"] == "access_denied" else "signin_failed"
            raise SignInError(code, "the sign-in service answered with an error", app)
        code = params.get("code") or ""
        if not code:
            raise SignInError("signin_failed", "no code", app)
        try:
            verifier = self.env.open(doc["verifier"], state_id)
        except InvalidTag as exc:
            raise SignInError("signin_failed", "the state was sealed with another data key", app) from exc
        try:
            body = await self.provider.exchange_code(client, code, verifier)
        except OidcError as exc:
            raise SignInError("signin_failed", f"code refused ({exc.error})", app) from exc
        except ProviderUnavailable as exc:
            raise SignInError("unavailable", "the sign-in service did not answer", app) from exc
        access, refresh, id_token = body.get("access_token"), body.get("refresh_token"), body.get("id_token")
        if not (isinstance(access, str) and isinstance(refresh, str) and isinstance(id_token, str)):
            raise SignInError("signin_failed", "incomplete token answer", app)
        try:
            id_claims = await self.provider.id_token_claims(client, id_token, nonce_hash=doc["nonceHash"])
        except jwt.PyJWTError as exc:
            raise SignInError("signin_failed", f"ID token refused ({exc})", app) from exc
        except ProviderUnavailable as exc:
            raise SignInError("unavailable", "signing keys unavailable", app) from exc
        try:
            principal = await self._verifiers[app].verify(access)
        except ProblemError as exc:
            if exc.status == 503:
                raise SignInError("unavailable", "signing keys unavailable", app) from exc
            # Signed and for this app, but no role this application knows: no session.
            raise SignInError("no_access", "the access token gives no access to this application", app) from exc
        if principal.sub != id_claims["sub"] or principal.role not in ROLE_RANK:
            raise SignInError("signin_failed", "the tokens do not belong together", app)
        if id_claims.get("sid") not in (None, principal.session_id):
            raise SignInError("signin_failed", "the tokens name different sessions", app)
        try:
            await self.directory.record_sign_in(principal, id_claims)
        except AccountConflict as exc:
            log.error("sign-in refused: another directory entry holds this email", extra={"sub": principal.sub})
            raise SignInError("account_conflict", "another account holds this email address", app) from exc
        except SignInError as exc:
            raise SignInError(exc.code, exc.detail, app) from exc
        handle = await self._create(app, principal, access, refresh, "mobile" if doc.get("mobile") else "web")
        self.on_event("signin", principal.role)
        return SignedIn(app, handle, str(doc.get("returnTo") or "/"), principal.sub, principal.role)

    def _seal(self, session_id: str, access: str, refresh: str) -> str:
        return self.env.seal(json.dumps({"access": access, "refresh": refresh}), session_id)

    def _open(self, doc: dict[str, Any]) -> dict[str, str]:
        """The session's tokens. Sealed with another `DATA_KEY` (it was replaced): the person signs in again. The
        record is not deleted here, but the web app answers the 401 by signing out, which does delete it: a host started
        with a wrong key ends the session of every browser that reaches it."""
        try:
            tokens: dict[str, str] = json.loads(self.env.open(doc["tokens"], doc["id"]))
        except InvalidTag as exc:
            log.error("a session cannot be opened with this DATA_KEY")
            raise SessionEnded() from exc
        return tokens

    async def _create(self, app: str, principal: Principal, access: str, refresh: str, kind: str = "web") -> str:
        handle = secrets.token_urlsafe(32)
        now = self.now()
        session_id = "SES" + ulid()
        await self.sessions.insert_one(
            {
                "id": session_id,
                "handleHash": sha256(handle),
                "sub": principal.sub,
                "sid": principal.session_id or session_id,
                "app": app,
                "kind": kind,
                "roles": list(principal.roles),
                "orgId": principal.org_id,
                "tokens": self._seal(session_id, access, refresh),
                "accessExp": datetime.fromtimestamp(int(principal.claims["exp"]), UTC),
                "createdAt": now,
                "updatedAt": now,
                # The refresh tokens behind this session end a fixed time after sign-in; rotation does not
                # extend them, so neither does a refresh here. A phone's session starts with the life of its
                # one-time code; the exchange gives it the rest (`mobile.py`).
                "expiresAt": now
                + timedelta(seconds=self.s.mobile_code_ttl if kind == "mobile" else self.s.session_ttl),
                "version": 1,
            }
        )
        return handle

    # ------------------------------------------------------------------ every API call

    async def find(self, handle: str, app: str, *, kind: str = "web") -> dict[str, Any]:
        """The live session behind `handle`, or `SessionEnded`."""
        doc = await self.sessions.find_one({"handleHash": sha256(handle)})
        if doc is None or doc.get("app") != app or doc.get("kind") != kind:
            raise SessionEnded()
        if doc["expiresAt"] <= self.now():
            await self.sessions.delete_one({"id": doc["id"]})
            raise SessionEnded()
        return dict(doc)

    async def access_token(self, handle: str, app: str, *, kind: str = "web") -> str:
        """The sign-in service's access token for this session, refreshed first when it is about to expire.

        Raises `SessionEnded` (answer 401) or `ProblemError` 503 when the token has expired and the sign-in
        service cannot be reached or another process's refresh did not finish in time.
        """
        deadline = time.monotonic() + self.s.session_lease_seconds + WAIT_MARGIN_SECONDS
        waited: tuple[str, int] | None = None  # the refresh of somebody else this call waited for
        while True:
            doc = await self.find(handle, app, kind=kind)
            now = self.now()
            remaining = (doc["accessExp"] - now).total_seconds()
            if remaining > self.s.session_refresh_before:
                return self._open(doc)["access"]
            lease = doc.get("lease") or {}
            if waited and waited[0] != lease.get("owner") and waited[1] == doc["version"]:
                # That refresh is over and changed nothing: the sign-in service has just not answered. Asking
                # it again here would make this person wait for the same silence a second time.
                if remaining > 0:
                    return self._open(doc)["access"]
                raise _unavailable()
            if not lease or lease["until"] <= now:
                owner = await self._take_lease(doc, now)
                if owner:
                    # Shielded: if this request goes away mid-refresh, the rotation still has to be saved,
                    # or the next refresh would present a token the sign-in service has already replaced.
                    return await asyncio.shield(self._refresh(doc, owner, remaining))
                continue
            if remaining > WAIT_BELOW_SECONDS:
                return self._open(doc)["access"]
            if time.monotonic() >= deadline:
                raise _unavailable()
            waited = (lease["owner"], doc["version"])
            await asyncio.sleep(POLL_SECONDS)

    async def _take_lease(self, doc: dict[str, Any], now: datetime) -> str | None:
        """The new holder's name, or None. Only on the document as just read: if another process refreshed in
        between, the version moved, this update matches nothing, and the next read finds the new token."""
        owner = secrets.token_hex(16)
        taken = await self.sessions.update_one(
            {
                "id": doc["id"],
                "version": doc["version"],
                "$or": [{"lease": None}, {"lease.until": {"$lte": now}}],
            },
            {"$set": {"lease": {"owner": owner, "until": now + timedelta(seconds=self.s.session_lease_seconds)}}},
        )
        return owner if taken.modified_count == 1 else None

    async def _refresh(self, doc: dict[str, Any], owner: str, remaining: float) -> str:
        old = self._open(doc)
        client = self.client(doc["app"])
        try:
            body = await asyncio.wait_for(
                self.provider.refresh(client, old["refresh"]), timeout=self.s.session_lease_seconds - 2
            )
            access = body["access_token"]
            claims = _claims_as_issued(access)
            expires = datetime.fromtimestamp(int(claims["exp"]), UTC)
            if claims.get("sub") != doc["sub"]:
                raise ProviderUnavailable("token for another subject")
        except OidcError as exc:
            if exc.error == "invalid_grant":
                # The sign-in service will not continue this session (signed out there, disabled, role
                # removed, refresh token expired or seen twice): it is over here too, in every app.
                await self.end_by_sid(str(doc["sid"]), reason="refresh_refused")
                await self.sessions.delete_one({"id": doc["id"]})
                self.on_ended_there(str(doc["sub"]))
                raise SessionEnded() from exc
            # Anything else (a wrong client secret, say) is this deployment's fault, not the person's.
            log.error("refresh refused by the sign-in service: %s", exc.error)
            return await self._give_up(doc, owner, old, remaining)
        except (ProviderUnavailable, TimeoutError, KeyError, ValueError, TypeError) as exc:
            log.warning("refresh failed: %s", type(exc).__name__)
            if isinstance(exc, TimeoutError) or getattr(exc, "maybe_done", False):
                self._settle_later(doc)
            return await self._give_up(doc, owner, old, remaining)
        refresh = body.get("refresh_token")
        roles: list[str] = list(claims["roles"] if isinstance(claims.get("roles"), list) else doc.get("roles") or [])
        org_id = claims.get("org_id") if isinstance(claims.get("org_id"), str) else None
        saved = await self.sessions.update_one(
            {"id": doc["id"], "lease.owner": owner},
            {
                "$set": {
                    "tokens": self._seal(doc["id"], access, refresh if isinstance(refresh, str) else old["refresh"]),
                    "accessExp": expires,
                    "roles": roles,
                    "orgId": org_id,
                    "updatedAt": self.now(),
                },
                "$inc": {"version": 1},
                "$unset": {"lease": ""},
            },
        )
        if saved.modified_count != 1:
            # Signed out while the refresh was under way (the document is gone): the new token is not handed out.
            if await self.sessions.find_one({"id": doc["id"]}, {"_id": 0, "id": 1}) is None:
                raise SessionEnded()
            log.error("session lease lost before the refreshed tokens were saved", extra={"session": doc["id"]})
            return str(access)
        if roles != (doc.get("roles") or []) or org_id != doc.get("orgId"):
            try:
                await self.directory.record_roles(doc["sub"], client.audience, list(roles), org_id)
            except Exception:  # the directory is a copy; the session already holds the truth
                log.warning("directory not updated after a refresh", exc_info=True)
        return str(access)

    async def _give_up(self, doc: dict[str, Any], owner: str, old: dict[str, str], remaining: float) -> str:
        await self.sessions.update_one({"id": doc["id"], "lease.owner": owner}, {"$unset": {"lease": ""}})
        if remaining > 0:
            return old["access"]  # still good; the next call tries again
        raise _unavailable()

    def _settle_later(self, doc: dict[str, Any]) -> None:
        """A refresh was sent and its answer lost: repeat it beside the requests (see `Lost answers` above)."""
        session_id = str(doc["id"])
        if session_id in self._settling:
            return
        if len(self._settling) >= SETTLE_LIMIT:
            log.warning("a lost refresh is not repeated: %d are already running", len(self._settling))
            return
        task = asyncio.get_running_loop().create_task(self._settle(session_id, str(doc["tokens"])))
        self._settling[session_id] = task
        task.add_done_callback(lambda _: self._settling.pop(session_id, None))

    async def _settle(self, session_id: str, tokens: str) -> None:
        """Until the sign-in service has said yes or no, somebody else has the answer, or the time is up."""
        deadline = time.monotonic() + SETTLE_FOR_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(SETTLE_EVERY_SECONDS)
            try:
                doc = await self.sessions.find_one({"id": session_id})
                if doc is None or doc["tokens"] != tokens:
                    return
                owner = await self._take_lease(doc, self.now())
                if owner is None:
                    continue  # a request is asking right now
                await self._refresh(doc, owner, 0)
            except SessionEnded:
                return
            except ProblemError:
                continue  # still no answer
            except Exception as exc:  # the database, say: the next round tries again
                log.warning("a lost refresh could not be repeated: %s", type(exc).__name__)
                continue
            return
        log.warning("a lost refresh was never answered")

    async def close(self) -> None:
        tasks = list(self._settling.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------------ ending

    async def end(self, handle: str, app: str) -> bool:
        """The session behind a browser's cookie (a phone's ends in `mobile.py`)."""
        res = await self.sessions.delete_one({"handleHash": sha256(handle), "app": app, "kind": "web"})
        return bool(res.deleted_count)

    async def end_sign_in(self, handle: str, app: str) -> int:
        """Signing out in one application: the session behind the cookie, and the other application's session
        from the same sign-in (the same browser).

        The sign-in service's own sign-out ends both too, but it can only do so while it still knows the browser.
        Its session there ends after a while without use, long before the sessions here do; its
        page then says "signed out of all applications" and sends no notice."""
        doc = await self.sessions.find_one({"handleHash": sha256(handle), "app": app, "kind": "web"}, {"sid": 1})
        if doc is None:
            return 0
        return await self.end_by_sid(doc["sid"], reason="logout")

    async def end_by_sid(self, sid: str, *, reason: str) -> int:
        """Every session (SHOP and SIA) that came from one sign-in at the sign-in service."""
        n = int((await self.sessions.delete_many({"sid": sid})).deleted_count)
        if n:
            self.on_event(f"session_ended_{reason}", "-")
        return n

    async def end_by_subject(self, sub: str, *, reason: str, except_sid: str | None = None) -> int:
        """Every session of one person: for a disabled or erased account."""
        query: dict[str, Any] = {"sub": sub}
        if except_sid:
            query["sid"] = {"$ne": except_sid}
        n = int((await self.sessions.delete_many(query)).deleted_count)
        if n:
            self.on_event(f"session_ended_{reason}", "-")
        return n

    async def expire_access(self, sub: str) -> None:
        """Make the next call of each of this person's sessions refresh first: their roles or organisation
        changed, and the access tokens held here still say the old ones.

        A refresh under way may already have been given a token with the old roles, and its lease must not be
        broken (the rotated refresh token would be lost). So sessions being refreshed are waited for, no longer
        than a lease lives, and then expired too."""
        deadline = time.monotonic() + self.s.session_lease_seconds
        while True:
            now = self.now()
            refreshing = await self.sessions.count_documents({"sub": sub, "lease.until": {"$gt": now}})
            await self.sessions.update_many(
                {
                    "sub": sub,
                    "accessExp": {"$gt": now},
                    "$or": [{"lease": None}, {"lease.until": {"$lte": now}}],
                },
                {"$set": {"accessExp": now}, "$inc": {"version": 1}},
            )
            if not refreshing or time.monotonic() >= deadline:
                return
            await asyncio.sleep(POLL_SECONDS)

    async def account_gone(self, sub: str, at: datetime | None = None) -> bool:
        """The sign-in service no longer has this person's account: end their sessions here and mark the
        directory entry, which starts its retention period. True when the entry was marked by this call.
        Safe to call again for the same person."""
        await self.end_by_subject(sub, reason="account_gone")
        return await self.directory.mark_gone(sub, at or self.now())

    async def backchannel_logout(self, logout_token: str) -> int:
        """Raises `InvalidLogoutToken`, or `ProviderUnavailable` when the token cannot be checked right now.
        A token for a session this service does not hold is still accepted: there is nothing left to end."""
        claims = await self.provider.logout_token_claims(logout_token)
        sub = claims.get("sub")
        if claims.get("sid"):
            if not sub:  # the token need not say whose session it was; the session does
                doc = await self.sessions.find_one({"sid": claims["sid"]}, {"_id": 0, "sub": 1})
                sub = doc["sub"] if doc else None
            n = await self.end_by_sid(claims["sid"], reason="backchannel")
        else:
            n = await self.end_by_subject(claims["sub"], reason="backchannel")
        if sub:
            self.on_ended_there(sub)
        return n


def _unavailable() -> ProblemError:
    return ProblemError(
        503, "DEPENDENCY_UNAVAILABLE", "Sign-in is unavailable; try again in a moment", headers={"Retry-After": "5"}
    )


class SuiteSessionRevoker:
    """What `IdentityService` asks of its token service once the sessions live here: ending a person's
    sessions (an erased account). Everything else that class did belongs to the sign-in service in this mode,
    and those routes are not served."""

    def __init__(self, sessions: SessionService) -> None:
        self._sessions = sessions

    async def revoke_all(self, sub: str, except_sid: str | None = None) -> None:
        await self._sessions.end_by_subject(sub, reason="account", except_sid=except_sid)

    async def revoke_session(self, sid: str) -> None:
        await self._sessions.end_by_sid(sid, reason="account")
