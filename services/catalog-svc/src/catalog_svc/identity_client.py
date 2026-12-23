"""identity-svc internal API with this service's client-credentials token (email-list members, C8; emails).

A short sync call is acceptable here: it only happens when an admin saves the email lists (TAD §6 lists the
service-to-service calls; this one is admin-only and rare).
"""

from __future__ import annotations

from typing import Any

import httpx

from cimh_common.clients import ServiceTokens


class IdentityClient:
    def __init__(
        self,
        base_url: str,
        tokens: ServiceTokens,
        *,
        timeout: float = 3.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base = base_url.rstrip("/") + "/api/identity/v1"
        self.tokens = tokens
        self.timeout = timeout
        self.transport = transport

    async def account(self, account_id: str) -> dict[str, Any] | None:
        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
            r = await self.tokens.request(client, "GET", f"{self.base}/internal/accounts/{account_id}")
            if r.status_code == 404:
                return None
            r.raise_for_status()
            data: dict[str, Any] = r.json()
            return data
