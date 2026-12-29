"""Multipart uploads for routes that check the caller first.

FastAPI reads the whole body of a route with `File()` or `Form()` parameters before it runs the dependencies. Routes
that take files declare the caller with `Depends` and read the body themselves, up to a limit:

    @router.post("/files", openapi_extra=multipart_body({"file": BINARY}, required=["file"]))
    async def upload(request: Request, me: Principal = Depends(require_staff)) -> ...:
        async with upload_form(request, max_files=1, max_bytes=limit) as form:
            file = form_files(form, "file")[0]
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException, MultiPartParser

from .errors import ProblemError

OVERHEAD = 64 * 1024  # part headers and the text fields beside the files
MAX_FIELDS = 20
BINARY = {"type": "string", "format": "binary"}


class _TooLarge(MultiPartException):
    """A MultiPartException, so the parser closes the files it has opened so far."""


def multipart_body(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    """`openapi_extra` for a route that reads its form itself."""
    schema = {"type": "object", "properties": properties, "required": required}
    return {"requestBody": {"required": True, "content": {"multipart/form-data": {"schema": schema}}}}


async def _capped(request: Request, limit: int) -> AsyncGenerator[bytes]:
    taken = 0
    async for chunk in request.stream():
        taken += len(chunk)
        if taken > limit:
            raise _TooLarge("too large")
        yield chunk


@asynccontextmanager
async def upload_form(request: Request, *, max_files: int, max_bytes: int) -> AsyncIterator[FormData]:
    """The parsed form; its files are closed at the end. More than `max_bytes` of files: 413, the rest is not read."""
    limit = max_bytes + OVERHEAD
    too_large = ProblemError(413, "FILE_TOO_LARGE", f"Uploads can be at most {max(1, max_bytes // 2**20)} MB")
    length = request.headers.get("content-length", "")
    if length.isascii() and length.isdigit() and int(length) > limit:
        raise too_large
    form = FormData()
    if request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
        try:
            form = await MultiPartParser(
                request.headers, _capped(request, limit), max_files=max_files, max_fields=MAX_FIELDS
            ).parse()
        except _TooLarge:
            raise too_large from None
        except MultiPartException as exc:
            raise HTTPException(400, exc.message) from exc
    try:
        yield form
    finally:
        await form.close()


def form_files(form: FormData, name: str) -> list[UploadFile]:
    """The files sent under `name`: at least one, or 422."""
    values = form.getlist(name)
    files = [v for v in values if isinstance(v, UploadFile)]
    if not files or len(files) != len(values):
        raise RequestValidationError([{"type": "missing", "loc": ("body", name), "msg": "A file is required"}])
    return files


def form_fields[M: BaseModel](form: FormData, model: type[M]) -> M:
    """The text fields checked against `model`; an empty field counts as not sent, as FastAPI does it."""
    sent = {k: v for k, v in form.items() if isinstance(v, str) and v != "" and k in model.model_fields}
    try:
        return model.model_validate(sent)
    except ValidationError as exc:
        raise RequestValidationError([{**e, "loc": ("body", *e["loc"])} for e in exc.errors()]) from exc
