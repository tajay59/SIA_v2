"""Label PDFs from document-svc (POST /internal/labels). Optional: without DOCUMENT_URL, or when document-svc is
down, /labels still allocates the units and returns fileId null (the SIA screen draws the QR labels itself)."""

from __future__ import annotations

import logging
from typing import Any, Protocol

import httpx

from cimh_common.clients import ServiceTokens

log = logging.getLogger("inventory.documents")


class LabelPdfs(Protocol):
    async def render(self, product_id: str, name: str | None, barcodes: list[str]) -> str | None: ...


class DocumentLabels:
    def __init__(
        self,
        document_url: str,
        tokens: ServiceTokens,
        *,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.url = document_url.rstrip("/") + "/api/documents/v1/internal/labels"
        self.tokens, self.timeout, self.transport = tokens, timeout, transport

    async def render(self, product_id: str, name: str | None, barcodes: list[str]) -> str | None:
        try:
            async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
                r = await self.tokens.request(
                    client,
                    "POST",
                    self.url,
                    json={"productId": product_id, "productName": name, "barcodes": barcodes},
                )
                r.raise_for_status()
                out: Any = r.json().get("id")
                return str(out) if out else None
        except (httpx.HTTPError, ValueError):
            log.warning("label PDF unavailable", extra={"productId": product_id})
            return None
