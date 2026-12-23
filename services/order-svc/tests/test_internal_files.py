"""`POST /internal/requests/{id}/files`: what document-svc may attach (contract fuzz find, 2026-12-23)."""

from __future__ import annotations

import pytest

from .conftest import DOCUMENT, Ctx


@pytest.mark.parametrize(
    ("uploaded_at", "status"),
    [
        ("2026-12-23T10:15:00Z", 204),
        ("2026-12-23T10:15:00.250+00:00", 204),
        (None, 204),
        ("2024-01-01T12:99:00Z", 422),
        ("yesterday", 422),
    ],
)
def test_uploaded_at_must_be_a_time(ctx: Ctx, uploaded_at: str | None, status: int) -> None:
    rid = ctx.paid_request()
    body = {"id": "FIL" + "a" * 32, "kind": "upload", "name": "note.pdf", "mime": "application/pdf", "size": 10}
    if uploaded_at is not None:
        body["uploadedAt"] = uploaded_at
    r = ctx.client.post(ctx.url(f"/internal/requests/{rid}/files"), headers=DOCUMENT, json=body)
    assert r.status_code == status, r.text
