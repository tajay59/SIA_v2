"""MADE-UP legacy files for `made_up_export.py`: product pictures, order files and invoices, run through files_to_v2.py.

    python tools/migrate/made_up_files.py <empty dir> [--bad]

Writes `<dir>/v2` (the converted data, see made_up_export.py), `<dir>/legacy` (a made-up `app/` folder of the old shop)
and `<dir>/v2-files` (what `load_files_rs0.py prepare` takes). `--bad` puts files among them that cannot be loaded.
"""

from __future__ import annotations

import argparse
import io
import random
import sys
import zipfile
from pathlib import Path

from bson import json_util

sys.path.insert(0, str(Path(__file__).resolve().parent))
import files_to_v2
import made_up_export

BIG = 12 * 1024 * 1024


def pdf(number: int, weight: int = 2000) -> bytes:
    """A readable PDF of about `weight` bytes; the same number gives the same pages and the same weight."""
    from pypdf import PdfWriter

    w = PdfWriter()
    w.add_blank_page(200, 200)
    w.add_attachment("made-up.bin", random.Random(number).randbytes(weight))  # noqa: S311 - made-up data
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


def picture(number: int, kind: str = "PNG", size: tuple[int, int] = (60, 40)) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", size, (number * 37 % 256, number * 91 % 256, 120)).save(out, kind)
    return out.getvalue()


def no_pdf() -> bytes:
    """An Office document is a zip file."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("made-up.txt", "made up")
    return out.getvalue()


def made_up_files(
    dst: Path, *, bad: bool = False, products: int = 6, requests: int = 39, big: int = BIG
) -> tuple[Path, Path]:
    """(converted data, converted files). Requests ORD000001, 3, 5 ... have an invoice file each; ORD000001 and
    ORD000003 also have the PDF the old shop drew, so two invoices; ORD000003's is a large one; ORD000005 has a
    photograph with the ending .jpeg too, and ORD000000 is a Pro Bono request with its invoice. `products` and
    `requests` limit how many of them get files."""
    v2 = made_up_export.made_up(dst)
    path = v2 / "orders.json"
    orders = json_util.loads(path.read_text(encoding="utf-8"))
    for o in orders:
        if o["id"] == "ORD000005":
            o["legacy"]["files"].append({"legacyFile": "slip.jpeg", "name": "slip.jpeg", "kind": "upload"})
    path.write_text(json_util.dumps(orders, json_options=json_util.CANONICAL_JSON_OPTIONS), encoding="utf-8")

    app = dst / "legacy"
    for name in ("productImages", "invoices", "uploads"):
        (app / name).mkdir(parents=True)
    for i in range(1, products + 1):
        (app / "productImages" / f"part{i}.png").write_bytes(picture(i, size=(900 if i == 1 else 60, 40)))
    (app / "invoices" / "ORD000001.pdf").write_bytes(pdf(1001))
    (app / "invoices" / "ORD000003.pdf").write_bytes(pdf(1003, big))
    (app / "invoices" / "ORD000000_nci.pdf").write_bytes(pdf(1000))
    for i in range(1, requests, 2):
        (app / "uploads" / f"made-up-{i}.pdf").write_bytes(pdf(i, 300_000 if i == 7 else 2000))
    (app / "uploads" / "slip.jpeg").write_bytes(picture(99, "JPEG"))
    if bad:
        for name, body in {
            "made-up-11.pdf": pdf(11)[:700],  # broke off
            "made-up-13.pdf": no_pdf(),
            "made-up-15.pdf": pdf(15, 21 * 1024 * 1024),  # over document-svc's 20 MB
            "made-up-17.pdf": b"",
            "made-up-19.pdf": picture(19),  # a picture that is called .pdf
            "made-up-21.pdf": picture(21, "JPEG")[:400],  # half a photograph
        }.items():
            (app / "uploads" / name).write_bytes(body)
    out = dst / "v2-files"
    before = sys.argv
    sys.argv = ["files_to_v2.py", str(app), str(v2), str(out)]
    try:
        files_to_v2.main()
    finally:
        sys.argv = before
    return v2, out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("dir", type=Path)
    ap.add_argument("--bad", action="store_true")
    a = ap.parse_args()
    print(*made_up_files(a.dir, bad=a.bad))
