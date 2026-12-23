"""The internal API of the suite's sign-in service, as identity-svc uses it in `AUTH_MODE=suite`.

Three uses: the profile fields that service keeps (`user`), whether an account still exists and is active
(`user`, for account events), and the sign-ups an admin of this application decides on (`registrations`,
`approve`, `reject`).

The calls carry this service's own client-credentials token, for the audience of that API (not `stores-svc`).
`approver` is always the signed-in admin's id from the checked token, never something a browser sent.

Answers of that service are not passed on as they are: a refusal becomes `SuiteRefused` with its status and
message, anything that is no answer becomes `SuiteUnavailable`. Neither carries personal data into a log.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote

import httpx

from cimh_common.clients import ServiceTokens

from .config import Settings

log = logging.getLogger("identity.suite_api")

USERS_READ = "users:read"
REGISTRATIONS_APPROVE = "registrations:approve"
SUITE_API_SCOPES = frozenset({USERS_READ, REGISTRATIONS_APPROVE})

# Refusals that say something about the request. 401 and any other 4xx mean this service is set up wrongly
# (client, scope, URL), which is nothing the person at the screen can act on.
_ANSWERS = frozenset({403, 404, 409, 422})


class SuiteUnavailable(Exception):
    """The sign-in service did not answer, or not in a way that can be used."""


class SuiteRefused(Exception):
    """The sign-in service said no. `message` is its own plain sentence, safe to show to the admin."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"refused with {status}")
        self.status = status
        self.message = message


def _message(r: httpx.Response) -> str:
    try:
        detail = r.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    return detail if isinstance(detail, str) else ""


class SuiteApi:
    def __init__(
        self,
        base_urls: Sequence[str],
        tokens: ServiceTokens,
        *,
        timeout: float = 4.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.urls = [u.rstrip("/") for u in base_urls if u.strip()]
        if not self.urls:
            raise ValueError("SuiteApi needs at least one base URL")
        self._tokens = tokens
        self._timeout = timeout
        self._transport = transport

    async def _call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        """One call. A read tries every URL in turn. A write moves on only when the connection was never made:
        after a lost answer the decision may already stand."""
        read = method == "GET"
        async with httpx.AsyncClient(
            timeout=self._timeout, transport=self._transport, follow_redirects=False
        ) as client:
            # Fetched first, so that a failure below is about the API and not about the token endpoint.
            try:
                await self._tokens.token()
            except httpx.HTTPError as exc:
                log.error("no service token for the sign-in service's internal API")
                raise SuiteUnavailable from exc
            for url in self.urls:
                try:
                    r = await self._tokens.request(client, method, url + path, **kwargs)
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    continue
                except httpx.HTTPError as exc:
                    if read:
                        continue
                    raise SuiteUnavailable from exc
                if r.status_code >= 500 and read:
                    continue
                return self._answer(method, r)
        log.warning("the sign-in service's internal API did not answer", extra={"method": method})
        raise SuiteUnavailable

    @staticmethod
    def _answer(method: str, r: httpx.Response) -> dict[str, Any]:
        if r.status_code in _ANSWERS:
            raise SuiteRefused(r.status_code, _message(r))
        if r.status_code != 200:
            log.error(
                "unexpected answer from the sign-in service's internal API",
                extra={"method": method, "status": r.status_code},
            )
            raise SuiteUnavailable
        try:
            body = r.json()
        except ValueError as exc:
            raise SuiteUnavailable from exc
        if not isinstance(body, dict):
            raise SuiteUnavailable
        return body

    async def user(self, user_id: str) -> dict[str, Any] | None:
        """`user_id, name, org_id, organisation, active` and the profile fields (`given_name, family_name,
        country, department, phone`, each may be null). None when there is no such account."""
        try:
            return await self._call("GET", f"/internal/users/{_segment(user_id)}")
        except SuiteRefused as exc:
            if exc.status == 404:
                return None
            # 403 here is about this service's scope, not about the account.
            log.error("the sign-in service refused a user lookup", extra={"status": exc.status})
            raise SuiteUnavailable from exc

    async def registrations(self, approver: str, apps: Sequence[str] = ()) -> list[dict[str, Any]]:
        """Sign-ups waiting for this approver, oldest first; `apps` (client ids) narrows them."""
        params = [("approver", approver), *(("app", a) for a in apps)]
        body = await self._call("GET", "/internal/registrations", params=params)
        found = body.get("registrations")
        if not isinstance(found, list):
            raise SuiteUnavailable
        return [r for r in found if isinstance(r, dict)]

    async def approve(
        self,
        registration_id: str,
        *,
        approver: str,
        roles: Mapping[str, Sequence[str]],
        org_id: str | None = None,
        new_org: str | None = None,
    ) -> dict[str, Any]:
        """Activate a sign-up with an organisation (exactly one of `org_id` and `new_org`) and roles. Answers
        `user_id, status, org_id`. That service mails the person."""
        if (org_id is None) == (new_org is None):
            raise ValueError("give either org_id or new_org")
        body: dict[str, Any] = {"approver": approver, "roles": {app: list(names) for app, names in roles.items()}}
        if org_id is not None:
            body["org_id"] = org_id
        else:
            body["new_org"] = {"name": new_org}
        return await self._call("POST", f"/internal/registrations/{_segment(registration_id)}/approve", json=body)

    async def reject(self, registration_id: str, *, approver: str, reason: str) -> dict[str, Any]:
        """Refuse a sign-up. That service mails the person the reason."""
        path = f"/internal/registrations/{_segment(registration_id)}/reject"
        return await self._call("POST", path, json={"approver": approver, "reason": reason})


def suite_api_from(s: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> SuiteApi | None:
    """The client these settings describe, or None when they name no API (tests of other parts)."""
    if not s.suite_api_urls or not s.service_token_urls or not s.service_client_secret:
        return None
    # httpx logs every request's URL at INFO, and here the URL holds the person's account id.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    tokens = ServiceTokens(
        s.service_token_urls,
        client_id=s.service_client_id,
        client_secret=s.service_client_secret,
        scopes=SUITE_API_SCOPES,
        audience=s.suite_api_audience,
        transport=transport,
    )
    return SuiteApi(s.suite_api_urls, tokens, timeout=s.oidc_timeout, transport=transport)


def _segment(value: str) -> str:
    """An id as one path segment. Ids of that service are UUIDs; anything else names nobody there."""
    try:
        return quote(str(uuid.UUID(value)), safe="")
    except (ValueError, AttributeError, TypeError):
        raise SuiteRefused(404, "") from None
