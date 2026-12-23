"""Access-token verification for every service (API README §2, TR-AUTH).

Tokens are ES256 (ECDSA P-256) JWTs in the shape of the suite's sign-in service: header `typ: at+jwt` and
`kid`; claims `iss`, `sub`, `aud`, `roles`, `org_id`, `sid`, `jti`, `iat`, `exp`. They carry no email, no name
and no single `role`: the service derives its role (`user`, `staff`, `admin`, `service`) from `aud` and `roles`
(`role_for`), and reads the caller's email from the accounts directory (`Directory`, `CachedDirectory`), never
from the token. In `AUTH_MODE=own` (dev and CI) identity-svc issues tokens of the same shape, so there is one
check everywhere.

Services verify the signature with the issuer's JWKS: fetched from the first URL that answers, cached
10 minutes, refetched on an unknown `kid` at most once every 10 seconds; the last good key set stays in use
while the issuer is unreachable. Web clients send the token in the `access_token` cookie (+ CSRF header on
writes); mobile and service clients send `Authorization: Bearer`.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import jwt
from fastapi import Request
from starlette.requests import HTTPConnection

from .errors import ProblemError, unauthorized

log = logging.getLogger("cimh.auth")

Role = Literal["admin", "staff", "user", "service"]
ROLES: tuple[Role, ...] = ("admin", "staff", "user", "service")

ACCESS_COOKIE = "access_token"
CSRF_COOKIE = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
CIMH_DOMAIN = "@cimh.edu.bb"

ALGORITHM = "ES256"
ACCESS_TOKEN_TYP = "at+jwt"  # noqa: S105  # nosec B105  (a JWT header value, RFC 9068)

# Audiences. A person's token is for one app; a service token is for the services' own audience, which no
# person's token can carry.
AUD_SHOP = "stores"
AUD_SIA = "sia"
USER_AUDIENCES: tuple[str, ...] = (AUD_SHOP, AUD_SIA)
SERVICE_AUDIENCE = "stores-svc"

# Role names inside `roles`.
ROLE_CLIENT = "client"
ROLE_SIA_ADMIN = "sia_admin"
SIA_STAFF_ROLES = frozenset({"sales_staff", "storekeeper", "inventory_manager"})
ROLE_SERVICE = "service"

# A service token's `sub` is the service's client id at the sign-in service (`stores-order`). Records and audit
# entries name a service as `svc:<name>` (`svc:order`), as they always have: see `service_actor_id`.
SERVICE_CLIENT_PREFIX = "stores-"
SERVICE_ACTOR_PREFIX = "svc:"


def service_actor_id(client_id: str) -> str:
    """The id a service is recorded under: `stores-order` -> `svc:order`; any other client id -> `svc:<id>`.

    A label only. What a service may call is decided by its token's scopes, never by this name.
    """
    return SERVICE_ACTOR_PREFIX + client_id.removeprefix(SERVICE_CLIENT_PREFIX)


AuthMode = Literal["own", "suite"]


def auth_mode() -> AuthMode:
    """`AUTH_MODE`: `own` = identity-svc signs people in itself (dev and CI); `suite` = the suite's sign-in
    service does. No default: a deployment has to say which, so a missing setting can never fall back to the
    stand-in login."""
    value = os.environ.get("AUTH_MODE", "").strip().lower()
    if value == "own":
        return "own"
    if value == "suite":
        return "suite"
    raise RuntimeError("AUTH_MODE must be set to 'own' (dev and CI) or 'suite'")


def role_for(audience: str, roles: Sequence[str]) -> Role | None:
    """The service's role for a verified token, or None when the token gives no access here.

    A service token is exactly `roles: ["service"]` on the services' audience. On an app's audience the same
    roles give nothing: the sign-in service can register a service client for an app audience, and that must
    not make it a caller of internal endpoints.
    """
    if audience == SERVICE_AUDIENCE:
        return "service" if list(roles) == [ROLE_SERVICE] else None
    if audience == AUD_SIA:
        if ROLE_SIA_ADMIN in roles:
            return "admin"
        if SIA_STAFF_ROLES.intersection(roles):
            return "staff"
        return None
    if audience == AUD_SHOP:
        return "user" if ROLE_CLIENT in roles else None
    return None


@dataclass(frozen=True)
class Principal:
    """The authenticated caller."""

    sub: str
    role: Role
    # From the accounts directory (cimh_common.authz), never from the token. Empty when the service has no
    # directory, the directory did not answer (`email_known` False) or it has no such account.
    email: str = ""
    email_known: bool = False
    org_id: str | None = None
    jti: str = ""
    session_id: str | None = None
    audience: str = ""
    roles: tuple[str, ...] = ()
    # Service tokens only: the token's `scope` (what the caller may do) and its client id (the token's `sub`).
    scopes: frozenset[str] = frozenset()
    client_id: str | None = None
    claims: dict[str, Any] = field(default_factory=dict)

    @property
    def is_staff(self) -> bool:
        return self.role in ("staff", "admin")

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def mfa(self) -> bool:
        """False only when the token says so (`mfa: false`).

        The suite's sign-in service demands a second factor from every staff role before it issues a token and
        has no such claim, so a token without it has passed. Only the `own` stand-in sets `mfa: false`, for an
        admin who has not finished setting up: that still blocks (MFA_REQUIRED).
        """
        return self.claims.get("mfa") is not False

    @property
    def is_cimh(self) -> bool:
        """@cimh.edu.bb accounts cannot request items. Only meaningful when `email_known`."""
        return self.email.lower().endswith(CIMH_DOMAIN)


JwksFetcher = Callable[[], Awaitable[dict[str, Any]]]
# accountId -> the account (at least `email`), or None when there is no such account. Raises when it cannot tell.
Directory = Callable[[str], Awaitable[dict[str, Any] | None]]
RevocationCheck = Callable[[str, str | None], Awaitable[bool]]

JWKS_TTL_SECONDS = 600.0
REFETCH_MIN_INTERVAL_SECONDS = 10.0


def _parse_keys(jwks: dict[str, Any]) -> dict[str, Any]:
    keys: dict[str, Any] = {}
    for jwk in jwks.get("keys", []):
        if not isinstance(jwk, dict):
            continue
        kid = jwk.get("kid")
        if not isinstance(kid, str) or not kid:
            continue
        if jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
            continue
        if jwk.get("use", "sig") != "sig" or jwk.get("alg", ALGORITHM) != ALGORITHM:
            continue
        if "d" in jwk:  # a private key in a JWKS: never use it
            log.error("jwks contains a private key; ignoring it", extra={"kid": kid})
            continue
        try:
            keys[kid] = jwt.PyJWK(jwk, algorithm=ALGORITHM).key
        except (jwt.PyJWTError, KeyError, ValueError, TypeError):
            log.warning("jwks key unusable", extra={"kid": kid})
    return keys


class JwksCache:
    """Caches the issuer's JWKS.

    Refetches after `ttl` seconds or on an unknown `kid`, but never more often than `refetch_min_interval`, so
    a flood of forged `kid` values cannot hammer the issuer. Calls that need a key while a fetch is running wait
    for it (a fresh process, a new signing key); calls whose key is cached do not. A failed fetch keeps the last
    good keys; with no keys at all the answer is 503, not 401.
    """

    def __init__(
        self,
        fetch: JwksFetcher,
        ttl: float = JWKS_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        refetch_min_interval: float = REFETCH_MIN_INTERVAL_SECONDS,
    ) -> None:
        self._fetch = fetch
        self._ttl = ttl
        self._clock = clock
        self._min_interval = refetch_min_interval
        self._keys: dict[str, Any] = {}
        self._loaded = False
        self._fetched_at = float("-inf")  # last successful fetch
        self._attempted_at = float("-inf")  # end of the last attempt, successful or not
        self._lock = asyncio.Lock()

    async def _refresh(self) -> None:
        try:
            jwks = await self._fetch()
        except Exception as exc:
            self._attempted_at = self._clock()
            log.warning("jwks fetch failed; keeping %d cached keys (%s)", len(self._keys), type(exc).__name__)
            return
        self._keys = _parse_keys(jwks)
        self._loaded = True
        self._fetched_at = self._attempted_at = self._clock()

    def _wants_fetch(self, kid: str) -> bool:
        now = self._clock()
        stale = now - self._fetched_at >= self._ttl
        return (stale or kid not in self._keys) and now - self._attempted_at >= self._min_interval

    async def get(self, kid: str) -> Any:
        someone_fetches = kid in self._keys and self._lock.locked()  # a stale key is good enough meanwhile
        if self._wants_fetch(kid) and not someone_fetches:
            async with self._lock:
                if self._wants_fetch(kid):
                    await self._refresh()
        if not self._loaded:
            raise ProblemError(503, "DEPENDENCY_UNAVAILABLE", "Signing keys unavailable")
        key = self._keys.get(kid)
        if key is None:
            raise unauthorized("Unknown signing key")
        return key


def http_jwks_fetcher(urls: str | Sequence[str], timeout: float = 3.0) -> JwksFetcher:
    """GET the JWKS from each URL in order until one answers. `urls`: a list, or one string with commas."""
    candidates = [u.strip() for u in (urls.split(",") if isinstance(urls, str) else urls) if u.strip()]
    if not candidates:
        raise ValueError("http_jwks_fetcher needs at least one URL")

    async def fetch() -> dict[str, Any]:
        import httpx

        last: Exception | None = None
        async with httpx.AsyncClient(timeout=timeout) as client:
            for url in candidates:
                try:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    data = resp.json()
                except (httpx.HTTPError, ValueError) as exc:
                    last = exc
                    continue
                if isinstance(data, dict) and isinstance(data.get("keys"), list):
                    return data
                last = ValueError("malformed JWKS document")
        raise RuntimeError("no JWKS URL answered") from last

    return fetch


def redis_revocation_check(redis: Any) -> RevocationCheck:
    """Revoked if `revoked:jti:<jti>` or `revoked:session:<sid>` exists (identity-svc writes them).

    `own` mode only, while the browser itself holds the token: there is no such list for the suite's tokens.
    """

    async def check(jti: str, session_id: str | None) -> bool:
        keys = [f"revoked:jti:{jti}"]
        if session_id:
            keys.append(f"revoked:session:{session_id}")
        return bool(await redis.exists(*keys))

    return check


class TokenVerifier:
    def __init__(
        self,
        jwks: JwksCache,
        *,
        issuer: str,
        audiences: Sequence[str] = (*USER_AUDIENCES, SERVICE_AUDIENCE),
        is_revoked: RevocationCheck | None = None,
        leeway: float = 30.0,
    ) -> None:
        if not audiences:
            raise ValueError("TokenVerifier needs at least one audience")
        self._jwks = jwks
        self._issuer = issuer
        self._audiences = tuple(audiences)
        self._is_revoked = is_revoked
        self._leeway = leeway

    async def verify(self, token: str) -> Principal:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise unauthorized("Malformed token") from exc
        if header.get("alg") != ALGORITHM:
            raise unauthorized("Unsupported token algorithm")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise unauthorized("Token names no signing key")
        # `typ` keeps an ID token or a logout token of the same issuer from being used as an access token.
        if str(header.get("typ") or "").lower().removeprefix("application/") != ACCESS_TOKEN_TYP:
            raise unauthorized("Not an access token")
        key = await self._jwks.get(kid)
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                key,
                algorithms=[ALGORITHM],
                issuer=self._issuer,
                audience=self._audiences,
                leeway=self._leeway,
                options={"require": ["iss", "aud", "exp", "iat", "sub", "jti"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise unauthorized("Token expired", code="TOKEN_EXPIRED") from exc
        except jwt.PyJWTError as exc:
            raise unauthorized("Invalid token") from exc

        # One audience, as a string: a list could pair an app's audience with the services' own.
        audience = claims.get("aud")
        roles = claims.get("roles")
        if not isinstance(audience, str) or not isinstance(roles, list) or not all(isinstance(r, str) for r in roles):
            raise unauthorized("Invalid token")
        role = role_for(audience, roles)
        if role is None:
            raise unauthorized("This token gives no access here")
        sid = claims.get("sid")
        if sid is not None and not isinstance(sid, str):
            raise unauthorized("Invalid token")
        if self._is_revoked is not None:
            try:
                revoked = await self._is_revoked(str(claims["jti"]), sid)
            except Exception as exc:  # fail closed: Redis down means no access
                raise ProblemError(503, "DEPENDENCY_UNAVAILABLE", "Revocation check unavailable") from exc
            if revoked:
                raise unauthorized("Token revoked", code="TOKEN_REVOKED")
        org = claims.get("org_id")
        sub = str(claims["sub"])
        scopes: frozenset[str] = frozenset()
        client_id: str | None = None
        if role == "service":
            scope = claims.get("scope", "")
            if not isinstance(scope, str):
                raise unauthorized("Invalid token")
            scopes, client_id, sub = frozenset(scope.split()), sub, service_actor_id(sub)
        return Principal(
            sub=sub,
            scopes=scopes,
            client_id=client_id,
            role=role,
            org_id=org if isinstance(org, str) and org else None,
            jti=str(claims["jti"]),
            session_id=sid,
            audience=audience,
            roles=tuple(roles),
            claims=claims,
        )


class CachedDirectory:
    """A `Directory` that remembers answers for `ttl` seconds (a missing account for `miss_ttl`), per process.

    Every signed-in request asks who the caller is, so the lookup behind this (an HTTP call to identity-svc)
    must not run each time. A failed lookup is not remembered and is raised to the caller.
    """

    def __init__(
        self,
        lookup: Directory,
        *,
        ttl: float = 120.0,
        miss_ttl: float = 15.0,
        max_entries: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lookup = lookup
        self._ttl = ttl
        self._miss_ttl = miss_ttl
        self._max = max_entries
        self._clock = clock
        self._entries: dict[str, tuple[float, dict[str, Any] | None]] = {}

    async def __call__(self, account_id: str) -> dict[str, Any] | None:
        now = self._clock()
        hit = self._entries.get(account_id)
        if hit is not None and hit[0] > now:
            return hit[1]
        account = await self._lookup(account_id)
        if len(self._entries) >= self._max:
            self._entries = {k: v for k, v in self._entries.items() if v[0] > now}
            if len(self._entries) >= self._max:
                self._entries.clear()
        self._entries[account_id] = (now + (self._ttl if account is not None else self._miss_ttl), account)
        return account


def build_verifier(jwks_urls: str | Sequence[str], *, issuer: str, redis: Any = None) -> TokenVerifier:
    """The verifier every service uses. The revocation list is read only in `own` mode (see
    `redis_revocation_check`); there a service with no Redis has no check, as before."""
    check = redis_revocation_check(redis) if redis is not None and auth_mode() == "own" else None
    return TokenVerifier(JwksCache(http_jwks_fetcher(jwks_urls)), issuer=issuer, is_revoked=check)


MAX_COOKIE_CANDIDATES = 4


def cookie_values(request: HTTPConnection, name: str) -> list[str]:
    """Every non-empty value of cookie `name`, in the order the browser sent them.

    `request.cookies` keeps only the LAST value of a repeated name. A browser holds one cookie per (name, domain,
    path) and sends the longest path first, so a stray `access_token` / `csrf_token` / `refresh_token` set by another
    app on the same host (every localhost port shares one cookie jar) or on a parent domain, on a shorter path than
    ours ("/" vs "/api"), came last and replaced ours: sign-in and refresh succeeded, then every call was 401
    "Malformed token" (dev, 2026-11-18). Ours is the most specific, so it comes first here.
    """
    out: list[str] = []
    for chunk in request.headers.get("cookie", "").split(";"):
        key, sep, value = chunk.partition("=")
        value = value.strip()
        if sep and key.strip() == name and value:
            out.append(value)
    return out


def extract_tokens(request: HTTPConnection) -> tuple[list[str], bool]:
    """Return (candidate tokens, from_cookie). Bearer wins over cookies; cookies: every access_token, ours first.

    In `suite` mode the gateway's session check supplies the header and no cookie of ours carries a token: a
    cookie of that name was set by someone else, so it is not read.
    """
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        return ([token] if token else []), False
    if auth_mode() == "suite":
        return [], False
    return cookie_values(request, ACCESS_COOKIE)[:MAX_COOKIE_CANDIDATES], True


def extract_token(request: HTTPConnection) -> tuple[str | None, bool]:
    """Return (token, from_cookie): the first candidate of `extract_tokens`."""
    tokens, from_cookie = extract_tokens(request)
    return (tokens[0] if tokens else None), from_cookie


def check_csrf(request: Request) -> None:
    """Double-submit check for cookie-authenticated writes.

    The header must equal one of the csrf_token cookies: the web client echoes the first it reads, which is not
    always the one `request.cookies` keeps when a stray cookie of the same name exists (see `cookie_values`). A
    cookie the attacker could plant could already be made to match, so this is no weaker than one value.
    """
    if request.method not in UNSAFE_METHODS:
        return
    header = request.headers.get(CSRF_HEADER, "").encode()
    cookies = cookie_values(request, CSRF_COOKIE)[:MAX_COOKIE_CANDIDATES]
    # Bytes: compare_digest raises TypeError on non-ASCII str, which would be a 500 instead of a 403.
    if not header or not any(hmac.compare_digest(c.encode(), header) for c in cookies):
        raise ProblemError(403, "CSRF_FAILED", "Missing or invalid CSRF token")
