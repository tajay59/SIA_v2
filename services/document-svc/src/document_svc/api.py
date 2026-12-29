"""HTTP layer for document-svc: docs/api/documents.openapi.yaml is the contract."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import UploadFile

from cimh_common.auth import Principal
from cimh_common.authz import current_principal, require_scope, require_staff
from cimh_common.blobs import http_date, parse_range
from cimh_common.clients import LABELS_WRITE
from cimh_common.errors import ProblemError, not_found
from cimh_common.uploads import BINARY, form_fields, form_files, multipart_body, upload_form

from .files import GridFileStore
from .service import DocumentService

router = APIRouter()
MAX_LABELS = 200
UploadKind = Literal["supplier_quote", "signed_agreement", "payment_proof", "upload", "commercial_invoice"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ReasonIn(Strict):
    reason: str = Field(min_length=3, max_length=500)


class LabelsIn(Strict):
    productId: str = Field(min_length=1, max_length=64)
    productName: str | None = Field(default=None, max_length=200)
    # ~15 ms per QR code (pure-Python encoder): 200 labels ≈ 3 s, rendered off the event loop.
    # No control characters: reportlab's QR encoder crashes on some (Schemathesis sent a newline); real codes have
    # none.
    barcodes: list[Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$")]] = Field(
        min_length=1, max_length=MAX_LABELS
    )


def svc(request: Request) -> DocumentService:
    s: DocumentService = request.app.state.documents
    return s


def cid(request: Request) -> str:
    return str(getattr(request.state, "trace_id", "") or "")


# Internal: label PDFs for inventory-svc (the scope its service token carries).
require_inventory_svc = require_scope(LABELS_WRITE)


async def _read_capped(file: UploadFile, limit: int) -> bytes:
    """Read at most limit + 1 bytes: a 2 GB body is refused after 20 MB, not buffered whole."""
    chunks, size = [], 0
    while chunk := await file.read(1024 * 1024):
        size += len(chunk)
        if size > limit:
            raise ProblemError(413, "FILE_TOO_LARGE", f"Files can be at most {limit // (1024 * 1024)} MB")
        chunks.append(chunk)
    return b"".join(chunks)


class UploadForm(BaseModel):
    requestId: str = Field(min_length=1, max_length=64, pattern=r"^[0-9A-Za-z_-]+$")
    kind: UploadKind


UPLOAD_BODY = multipart_body(
    {"file": BINARY, "requestId": {"type": "string"}, "kind": {"type": "string"}}, ["file", "requestId", "kind"]
)


@router.post("/files", status_code=201, tags=["files"], openapi_extra=UPLOAD_BODY)
async def upload(request: Request, me: Principal = Depends(current_principal)) -> dict[str, Any]:
    s = svc(request)
    async with upload_form(request, max_files=1, max_bytes=s.max_bytes) as form:
        fields = form_fields(form, UploadForm)
        file = form_files(form, "file")[0]
        name, data = file.filename, await _read_capped(file, s.max_bytes)
    return await s.upload(me, fields.requestId, fields.kind, name, data, cid(request))


@router.get("/files/{fileId}", tags=["files"])
async def download(
    fileId: str,
    request: Request,
    disposition: Annotated[Literal["inline", "attachment"], Query()] = "inline",
    me: Principal = Depends(current_principal),
) -> Response:
    meta, rel = await svc(request).download(me, fileId)
    name = meta["name"]
    ascii_name = name.encode("ascii", "replace").decode().replace('"', "_").replace("?", "_")
    headers = {
        "Content-Disposition": f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
    store = svc(request).files
    if isinstance(store, GridFileStore):  # FILE_STORE=gridfs: the bytes are in MongoDB, streamed after the check above
        return await _stream(request, store, meta, headers)
    if request.app.state.settings.serve_direct:  # dev only: no nginx in front
        return FileResponse(store.root / rel, media_type=meta["mime"], headers=headers)
    headers["X-Accel-Redirect"] = "/_protected/" + rel.removeprefix("protected/")
    return Response(status_code=200, media_type=meta["mime"], headers=headers)


async def _stream(request: Request, store: GridFileStore, meta: dict[str, Any], headers: dict[str, str]) -> Response:
    """What nginx does with a file on the volume: the whole file, or one byte range (206; 416 when it cannot be
    met), with a validator so a viewer can resume. Several ranges at once are answered with the whole file."""
    info = await store.info(meta)
    if info is None:  # a record without its bytes: the same answer as no file
        raise not_found("No file with this id")
    etag = f'"{info.etag}"'
    headers |= {
        "Accept-Ranges": "bytes",
        "ETag": etag,
        "Last-Modified": http_date(info.modified),
    }
    wanted = parse_range(request.headers.get("range"), info.length)
    if_range = request.headers.get("if-range")
    if if_range is not None and if_range.strip() != etag:
        wanted = None  # the client's copy is of another file: send it all
    if wanted is False:
        headers["Content-Range"] = f"bytes */{info.length}"
        return Response(status_code=416, headers=headers)
    if isinstance(wanted, tuple):
        first, last = wanted
        headers |= {"Content-Range": f"bytes {first}-{last}/{info.length}", "Content-Length": str(last - first + 1)}
        return StreamingResponse(store.stream(meta, first, last), 206, media_type=meta["mime"], headers=headers)
    headers["Content-Length"] = str(info.length)
    return StreamingResponse(store.stream(meta), media_type=meta["mime"], headers=headers)


@router.delete("/files/{fileId}", status_code=204, tags=["files"])
async def delete(fileId: str, body: ReasonIn, request: Request, me: Principal = Depends(require_staff)) -> Response:
    await svc(request).delete(me, fileId, body.reason, cid(request))
    return Response(status_code=204)


@router.get("/requests/{requestId}/agreement-preview", tags=["files"])
async def agreement_preview(requestId: str, request: Request, me: Principal = Depends(require_staff)) -> Response:
    data = await svc(request).agreement_preview(me, requestId)
    name = f"agreement-preview-{requestId}.pdf".encode("ascii", "replace").decode().replace('"', "_")
    headers = {
        "Content-Disposition": f'inline; filename="{name}"',
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return Response(content=data, media_type="application/pdf", headers=headers)


InvoiceKind = Literal["invoice", "commercial_invoice"]
Money = Annotated[str, Field(pattern=r"^\d{1,12}(\.\d{1,2})?$")]


class InvoiceLineIn(Strict):
    lineId: str | None = Field(default=None, max_length=64)
    description: str = Field(min_length=1, max_length=300)
    qty: int = Field(ge=1, le=100_000)
    unitPrice: Money


class InvoiceIn(Strict):
    kind: InvoiceKind
    number: str = Field(min_length=1, max_length=50)
    date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
    lines: list[InvoiceLineIn] = Field(min_length=1, max_length=200)
    fees: Money = "0.00"
    discount: Money = "0.00"
    shipping: Money = "0.00"
    emailCustomer: bool = False
    emailStaff: bool = False


def _pdf(data: bytes, name: str) -> Response:
    headers = {
        "Content-Disposition": f'inline; filename="{name}"',
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return Response(content=data, media_type="application/pdf", headers=headers)


def _invoice_body(body: InvoiceIn) -> dict[str, Any]:
    out = body.model_dump()
    try:
        out["date"] = datetime.fromisoformat(body.date)
    except ValueError as exc:
        raise ProblemError(422, "VALIDATION_FAILED", errors=[{"field": "date", "message": "not a date"}]) from exc
    return out


@router.get("/requests/{requestId}/invoice-draft", tags=["files"])
async def invoice_draft(
    requestId: str, request: Request, kind: Annotated[InvoiceKind, Query()], me: Principal = Depends(require_staff)
) -> dict[str, Any]:
    return await svc(request).invoice_draft(me, requestId, kind)


@router.post("/requests/{requestId}/invoice-preview", tags=["files"])
async def invoice_preview(
    requestId: str, body: InvoiceIn, request: Request, me: Principal = Depends(require_staff)
) -> Response:
    data = await svc(request).invoice_preview(me, requestId, _invoice_body(body))
    return _pdf(data, f"{body.kind}-preview.pdf")


@router.post("/requests/{requestId}/invoices", status_code=201, tags=["files"])
async def create_invoice(
    requestId: str, body: InvoiceIn, request: Request, me: Principal = Depends(require_staff)
) -> dict[str, Any]:
    return await svc(request).create_invoice(me, requestId, _invoice_body(body), cid(request))


def _rev(value: str | None) -> int:
    """`If-Match: <rev>` of the invoice being changed (428 without it, as every If-Match operation)."""
    if not value:
        raise ProblemError(428, "PRECONDITION_REQUIRED", "If-Match header with the invoice revision is required")
    try:
        rev = int(value.strip().removeprefix("W/").strip('"'))
    except ValueError as exc:
        raise ProblemError(400, None, "If-Match must be a revision number") from exc
    if not 1 <= rev <= 10_000:
        raise ProblemError(400, None, "If-Match must be a revision number")
    return rev


IfMatch = Annotated[str | None, Header(alias="If-Match")]


@router.get("/requests/{requestId}/invoices/{kind}", tags=["files"])
async def get_invoice(
    requestId: str, kind: InvoiceKind, request: Request, me: Principal = Depends(require_staff)
) -> JSONResponse:
    body = await svc(request).invoice_get(me, requestId, kind)
    return JSONResponse(body, headers={"ETag": f'"{body["rev"]}"', "Cache-Control": "private, no-store"})


@router.put("/requests/{requestId}/invoices/{kind}", tags=["files"])
async def revise_invoice(
    requestId: str,
    kind: InvoiceKind,
    body: InvoiceIn,
    request: Request,
    v: IfMatch = None,
    me: Principal = Depends(require_staff),
) -> dict[str, Any]:
    rev = _rev(v)
    return await svc(request).revise_invoice(me, requestId, kind, _invoice_body(body), rev, cid(request))


@router.delete("/requests/{requestId}/invoices/{kind}", status_code=204, tags=["files"])
async def void_invoice(
    requestId: str,
    kind: InvoiceKind,
    body: ReasonIn,
    request: Request,
    v: IfMatch = None,
    me: Principal = Depends(require_staff),
) -> Response:
    await svc(request).void_invoice(me, requestId, kind, _rev(v), body.reason, cid(request))
    return Response(status_code=204)


@router.post("/internal/labels", status_code=201, tags=["internal"])
async def labels(body: LabelsIn, request: Request, me: Principal = Depends(require_inventory_svc)) -> dict[str, Any]:
    return await svc(request).labels(me, body.productId, body.productName, body.barcodes, cid(request))
