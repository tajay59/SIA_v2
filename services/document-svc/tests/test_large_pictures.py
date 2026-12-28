"""The pixel limit of uploaded pictures, read from their header."""

from __future__ import annotations

import io

import pytest
from PIL import Image

from document_svc import files

from .conftest import Ctx


def png(width: int, height: int) -> bytes:
    out = io.BytesIO()
    Image.new("1", (width, height)).save(out, "PNG")
    return out.getvalue()


def test_a_picture_with_too_many_pixels_is_refused(ctx: Ctx) -> None:
    data = png(8000, 5001)  # just over 40 million
    assert len(data) < 20_000
    r = ctx.upload("ORD1", data=data, name="scan.png")
    assert r.status_code == 413, r.text
    assert r.json()["code"] == "FILE_TOO_LARGE"
    assert ctx.orders.attached == []


def test_an_ordinary_scan_is_still_accepted(ctx: Ctx) -> None:
    assert ctx.upload("ORD1", data=png(2480, 3508), name="scan.png").status_code == 201  # A4 at 300 dpi


@pytest.mark.parametrize(
    ("fmt", "mode", "status"), [("PNG", "RGBA", 201), ("JPEG", "RGB", 201), ("JPEG", "CMYK", 413), ("WEBP", "RGB", 413)]
)
def test_the_limit_follows_the_memory_a_kind_of_picture_needs(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, fmt: str, mode: str, status: int
) -> None:
    monkeypatch.setattr(files, "MAX_PICTURE_BYTES", 2**20)  # 262,144 pixels at 4 bytes, half of it at 8
    out = io.BytesIO()
    Image.new(mode, (500, 500)).save(out, fmt)
    assert ctx.upload("ORD1", data=out.getvalue(), name="scan").status_code == status


def test_a_phone_photo_fits_in_every_format() -> None:
    kinds = [("image/png", "RGBA"), ("image/jpeg", "RGB"), ("image/jpeg", "CMYK"), ("image/webp", "RGB")]
    assert all(files.pixel_limit(mime, mode) >= 4032 * 3024 for mime, mode in kinds)
