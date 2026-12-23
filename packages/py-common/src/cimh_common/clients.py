"""Service-to-service calls: OAuth client-credentials tokens and the scopes of the internal APIs.

Each service is a client of the sign-in service (`stores-order`, `stores-catalog`, ...). It asks the token
endpoint for a token with `grant_type=client_credentials`, its client id and secret (HTTP Basic) and the scopes it
needs; the token has `sub` = the client id, `aud` = `stores-svc`, `roles: ["service"]` and `scope` (space
separated), and lives 15 minutes. `ServiceTokens` keeps it until shortly before it expires. Internal endpoints
check the scope (`cimh_common.authz.require_scope`), never the caller's name.

Where the token comes from is a setting (`SERVICE_TOKEN_URL`): the suite's sign-in service, or identity-svc's
stand-in endpoint in `AUTH_MODE=own` (dev and CI). Nothing here knows which.

`CLIENT_SCOPES` is the one list of who may call what: the stand-in grants from it, the tests mint from it, and it
is what has to be registered with the sign-in service for each client.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable, Iterable, Sequence
from typing import Any
from urllib.parse import quote_plus

import httpx

from .auth import SERVICE_AUDIENCE, SERVICE_CLIENT_PREFIX
from .settings import read_secret

log = logging.getLogger("cimh.clients")

# One scope per internal API (finer where reads and writes differ). Names are unique within `stores-svc`.
ACCOUNTS_READ = "accounts:read"  # identity  GET  /internal/accounts/{id}
CODES_CLAIM = "codes:claim"  # identity  GET  /internal/codes/{ref} (own mode only: one-time codes for account mail)
PRODUCTS_READ = "products:read"  # catalog   POST /internal/products/summaries
EMAIL_LISTS_READ = "email-lists:read"  # catalog   GET  /internal/email-lists
FEES_READ = "fees:read"  # catalog   GET  /internal/fees
PLACES_READ = "places:read"  # catalog   GET  /internal/places
PLACES_WRITE = "places:write"  # catalog   PUT  /internal/places
STOCK_RESERVE = "stock:reserve"  # inventory /internal/availability, /internal/reservations, /internal/picks
LABELS_WRITE = "labels:write"  # documents POST /internal/labels
REQUESTS_READ = "requests:read"  # orders    GET  /internal/requests/..., /internal/invoice-numbers/next
REQUESTS_WRITE = "requests:write"  # orders    POST /internal/requests/{id}/files, PUT/POST .../invoices/...

SCOPES: frozenset[str] = frozenset(
    {
        ACCOUNTS_READ,
        CODES_CLAIM,
        PRODUCTS_READ,
        EMAIL_LISTS_READ,
        FEES_READ,
        PLACES_READ,
        PLACES_WRITE,
        STOCK_RESERVE,
        LABELS_WRITE,
        REQUESTS_READ,
        REQUESTS_WRITE,
    }
)


def client_id_for(service: str) -> str:
    """`order` -> `stores-order`: the default client id of a service."""
    return SERVICE_CLIENT_PREFIX + service


# Least privilege: a client holds only the scopes of the calls it makes.
CLIENT_SCOPES: dict[str, frozenset[str]] = {
    client_id_for("catalog"): frozenset({ACCOUNTS_READ}),
    client_id_for("document"): frozenset({ACCOUNTS_READ, REQUESTS_READ, REQUESTS_WRITE}),
    client_id_for("inventory"): frozenset({PRODUCTS_READ, PLACES_READ, PLACES_WRITE, LABELS_WRITE}),
    client_id_for("notification"): frozenset({ACCOUNTS_READ, CODES_CLAIM, EMAIL_LISTS_READ}),
    client_id_for("order"): frozenset({ACCOUNTS_READ, PRODUCTS_READ, FEES_READ, STOCK_RESERVE}),
}

DEFAULT_EXPIRES_IN = 60.0
EXPIRY_MARGIN_SECONDS = 60.0


class TokenUnavailable(httpx.HTTPError):
    """No service token could be had (token endpoint down, or it refused the client). An `httpx.HTTPError`, so
    callers that turn a failed call into 503 treat it the same way."""


def _urls(value: str | Sequence[str]) -> list[str]:
    return [u.strip() for u in (value.split(",") if isinstance(value, str) else value) if u.strip()]


class ServiceTokens:
    """This service's client-credentials token, fetched when needed and kept until shortly before it expires.

    One instance per process, shared by every client in it. `request` sends a call with the token and, on a
    401, drops the token, fetches a new one and tries once more (the issuer's keys or the token may have been
    replaced early).
    """

    def __init__(
        self,
        token_urls: str | Sequence[str],
        *,
        client_id: str,
        client_secret: str,
        scopes: Iterable[str],
        audience: str | None = SERVICE_AUDIENCE,
        timeout: float = 3.0,
        margin: float = EXPIRY_MARGIN_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.urls = _urls(token_urls)
        if not self.urls:
            raise ValueError("ServiceTokens needs at least one token URL")
        if not client_id or not client_secret:
            raise ValueError("ServiceTokens needs a client id and a client secret")
        self.client_id = client_id
        self._secret = client_secret
        self.scope = " ".join(sorted(set(scopes)))
        self.audience = audience
        self.timeout = timeout
        self.margin = margin
        self.transport = transport
        self._clock = clock
        self._token: str | None = None
        self._until = 0.0
        self._lock = asyncio.Lock()

    def _form(self) -> dict[str, str]:
        form = {"grant_type": "client_credentials", "scope": self.scope}
        if self.audience:
            form["audience"] = self.audience
        return form

    async def _fetch(self) -> tuple[str, float]:
        last: Exception | None = None
        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
            for url in self.urls:
                try:
                    # HTTP Basic, the id and secret form-encoded first (RFC 6749 §2.3.1): the same bytes as the
                    # plain values for the ids and generated (letters, digits, - _) secrets used here.
                    auth = (quote_plus(self.client_id), quote_plus(self._secret))
                    r = await client.post(url, data=self._form(), auth=auth)
                except httpx.HTTPError as exc:
                    last = exc
                    continue
                if r.status_code >= 500:
                    last = TokenUnavailable(f"token endpoint answered {r.status_code}")
                    continue
                if r.status_code >= 400:
                    # The endpoint answered and said no (wrong secret, a scope the client does not hold):
                    # another URL of the same issuer would say the same.
                    raise TokenUnavailable(f"token endpoint refused client {self.client_id}: {_oauth_error(r)}")
                try:
                    body = r.json()
                    token = body["access_token"]
                    expires_in = float(body.get("expires_in", DEFAULT_EXPIRES_IN))
                except (ValueError, KeyError, TypeError) as exc:
                    last = exc
                    continue
                if not isinstance(token, str) or not token:
                    last = ValueError("token endpoint sent no access_token")
                    continue
                return token, expires_in
        raise TokenUnavailable("no token endpoint answered") from last

    async def token(self) -> str:
        if self._token is not None and self._clock() < self._until:
            return self._token
        async with self._lock:
            if self._token is not None and self._clock() < self._until:
                return self._token
            token, expires_in = await self._fetch()
            # Shortly before expiry; a very short-lived token is still used for half its life.
            self._token = token
            self._until = self._clock() + max(expires_in - self.margin, expires_in / 2)
            return token

    def forget(self, token: str | None = None) -> None:
        """Drop the cached token (all of it, or only if it is still `token`)."""
        if token is None or token == self._token:
            self._token = None
            self._until = 0.0

    async def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {await self.token()}"}

    async def request(self, client: httpx.AsyncClient, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """`client.request` with this service's token; one retry with a new token after a 401."""
        headers = dict(kwargs.pop("headers", None) or {})
        token = await self.token()
        r = await client.request(method, url, headers={**headers, "Authorization": f"Bearer {token}"}, **kwargs)
        if r.status_code != 401:
            return r
        self.forget(token)
        token = await self.token()
        return await client.request(method, url, headers={**headers, "Authorization": f"Bearer {token}"}, **kwargs)


def _oauth_error(r: httpx.Response) -> str:
    try:
        body = r.json()
    except ValueError:
        body = None
    error = body.get("error") if isinstance(body, dict) else None
    return f"{r.status_code} {error}" if isinstance(error, str) else str(r.status_code)


def tokens_from_env(service: str, *, transport: httpx.AsyncBaseTransport | None = None) -> ServiceTokens | None:
    """The calling service's token source from its settings, or None when it has none configured.

    `SERVICE_TOKEN_URL`     the token endpoint; several with commas are tried in order
    `SERVICE_SECRET[_FILE]` the client secret
    `SERVICE_CLIENT_ID`     default `stores-<service>`
    `SERVICE_SCOPES`        space separated; default: the client's row in `CLIENT_SCOPES`
    `SERVICE_TOKEN_AUDIENCE` sent as `audience`; default `stores-svc`; empty: not sent
    """
    env = os.environ.get
    urls = env("SERVICE_TOKEN_URL", "").strip()
    secret = read_secret("SERVICE_SECRET")
    if not urls or not secret:
        return None
    client_id = env("SERVICE_CLIENT_ID", "").strip() or client_id_for(service)
    scopes = env("SERVICE_SCOPES", "").split() or sorted(CLIENT_SCOPES.get(client_id, ()))
    audience = env("SERVICE_TOKEN_AUDIENCE", SERVICE_AUDIENCE).strip() or None
    return ServiceTokens(
        urls, client_id=client_id, client_secret=secret, scopes=scopes, audience=audience, transport=transport
    )
