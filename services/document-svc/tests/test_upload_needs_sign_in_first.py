"""An upload is refused before its body is read when the caller may not upload.

The application is called without a server in between, with a body that counts what the service takes of it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .conftest import BASE, USER, FakeClamd, MemoryOrders, MemoryPublisher, make_app, request_doc

CHUNK = 64 * 1024
CHUNKS = 48  # 3 MB: enough to see it, small enough for any test run
HEAD = (
    b'--x\r\nContent-Disposition: form-data; name="%s"; filename="a.jpg"\r\n'
    b"Content-Type: image/jpeg\r\n\r\n\xff\xd8\xff"
)


def post(app: Any, path: str, field: bytes, headers: dict[str, str], length: int | None = None) -> tuple[int, int]:
    """(status, body bytes the service took)."""
    parts: Iterator[bytes] = iter([HEAD % field, *([b"\x00" * CHUNK] * CHUNKS), b"\r\n--x--\r\n"])
    taken, status = 0, 0

    async def receive() -> dict[str, Any]:
        nonlocal taken
        part = next(parts, None)
        if part is None:
            return {"type": "http.request", "body": b"", "more_body": False}
        taken += len(part)
        return {"type": "http.request", "body": part, "more_body": True}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]

    raw = [(b"content-type", b"multipart/form-data; boundary=x"), (b"host", b"testserver")]
    raw += [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    if length is not None:
        raw.append((b"content-length", str(length).encode()))
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "", "headers": raw,
        "client": ("192.0.2.1", 1), "server": ("testserver", 80),
    }  # fmt: skip
    asyncio.run(app(scope, receive, send))
    return status, taken


def app_with(tmp_path: Path, **settings: Any) -> Any:
    orders = MemoryOrders(requests={"ORD1": request_doc("ORD1")})
    return make_app(tmp_path, orders, MemoryPublisher(), FakeClamd(), **settings)


def test_a_visitor_is_refused_before_the_body_is_read(tmp_path: Path) -> None:
    assert post(app_with(tmp_path), BASE + "/files", b"file", {}) == (401, 0)


def test_a_body_over_the_limit_is_cut_off(tmp_path: Path) -> None:
    app = app_with(tmp_path, max_bytes=2**20)
    status, taken = post(app, BASE + "/files", b"file", USER)
    assert status == 413
    assert taken < 1.2 * 2**20  # the rest was never taken
    assert post(app, BASE + "/files", b"file", USER, length=10**9) == (413, 0)
