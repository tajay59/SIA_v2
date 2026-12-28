"""A MADE-UP legacy export with the sizes of the real one (MIGRATION_PLAN section 2.1), and its suite conversion.

    python tools/migrate/made_up_export.py <empty dir> [--scale 1]

For rehearsals and tests of the loaders: nothing in it comes from a real person, order or product (names are
"Person 12", addresses end in example.org). Writes `<dir>/export`, a made-up `assign.json` and `map.json` in the place
of the sign-in service's, and `<dir>/v2`, converted with `--mode suite --map`.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bson import json_util
from bson.int64 import Int64

sys.path.insert(0, str(Path(__file__).resolve().parent))
import legacy_to_v2
import suite_accounts

START = datetime(2024, 1, 8, 12, 0, tzinfo=UTC)
LOREM = "made up text for a made up product, long enough to weigh what a real description weighs "


def documents(scale: int = 1) -> dict[str, list[dict[str, Any]]]:
    """The legacy collections at `scale` times the size counted on 2026-11-06. The same call gives the same data."""
    rnd = random.Random(20261228)  # noqa: S311 - made-up data, no secret

    def when(i: int) -> str:
        return (START + timedelta(hours=i)).strftime("%Y-%m-%d %H:%M:%S")

    accounts = []
    for i in range(65 * scale):
        kind = i % 65
        role = "admin" if kind < 3 else "staff" if kind < 9 else "user"
        inside = kind < 9
        email = f"person{i}@{'cimh.edu.bb' if inside else 'example.org'}"
        if kind >= 59:  # registered twice: the same address in capitals, six per 65
            email = f"PERSON{i - 40}@example.org"
        accounts.append(
            {
                "id": f"ACC{i:08d}",
                "email": email,
                "password": "made:up:" + "0" * 56,
                "firstname": "Person",
                "lastname": str(i),
                "role": role,
                "timestamp": Int64(1_704_715_200_000 + i * 1000),
                "department": "",
                "cart": [{"id": f"MET{(i * 7) % 48 + 1}", "count": 1 + i % 3}] if 10 <= kind < 19 else [],
                **({"shelf": "SHELF1", "site": "SITE1", "location": "LOC1"} if inside else {}),
            }
        )
    products = []
    for i in range(1, 83 * scale + 1):
        kind = (i - 1) % 83
        code = "MET" if kind < 49 else "EQUIP" if kind < 68 else "RAD" if kind < 80 else "PRO"
        products.append(
            {
                "id": f"{code}{i}" if code != "MET" else f"MET{i}",
                "number": Int64(i),
                "name": f"Made-up part {i}",
                "description": LOREM * 3,
                "details": LOREM * 6,
                "make": "Example Works",
                "modelname": f"M{i}",
                "modelnumber": f"{i:05d}",
                "type": code,
                "department": "Instruments",
                "sellable": "yes" if kind < 48 else "no" if kind < 80 else "probono",
                "cost": round(rnd.uniform(1, 900), 2),
                "threshold": kind % 4,
                "unitquantity": 1,
                "weight": 1.5,
                "keywords": ["made", "up", f"part{i}"],
                "images": [f"part{i}.png"],
            }
        )
    storage, history = [], []
    for i in range(697 * scale):
        product = products[i % len(products)]
        picked = i % 697 < 213
        barcode = f"{product['id']}_{i:06d}"
        staff = f"ACC{3 + i % 6:08d}"
        storage.append(
            {
                "barcode": barcode,
                "product": product["id"],
                "stowed": not picked,
                "picked": picked,
                "stowby": staff if i % 50 else "Someone long gone",  # free text, as the old application allowed
                "pickedby": staff if picked else "",
                "stowdate": when(i),
                "pickeddate": when(i + 900) if picked else "",
                "site": "SITE1",
                "location": "LOC1",
                "shelf": "SHELF1",
                "orderid": f"ORD{(i % 697) % 39:06d}" if picked and i % 697 < 189 else "",
                "images": [],
            }
        )
    for i in range(860 * scale):
        operation = "stow" if i % 860 < 639 else "orderpick" if i % 860 < 828 else "pick"
        unit = storage[(i % 860) % 189 if operation == "orderpick" else i % len(storage)]
        history.append(
            {
                "id": unit["barcode"],
                "user": f"ACC{3 + i % 6:08d}" if i % 40 else "Someone long gone",
                "operation": operation,
                "date": when(i // 4),  # four of one second: their order must survive
                "site": "SITE1",
                "location": "LOC1",
                "shelf": "SHELF1",
                "reason": "",
            }
        )
    orders = []
    for i in range(39 * scale):
        customer = 9 + (i * 65 // 39) % 50 + 65 * (i // 39)
        place = {
            "firstname": "Person",
            "lastname": str(customer),
            "email": f"person{customer}@example.org",
            "tel": "000",
            "address": f"{i} Made-up Road",
            "city": "Sampletown",
            "country": "Barbados",
            "organization": f"Made-up Organisation {i % 24}",
        }
        items = [
            {
                "id": products[(i * 5 + k) % 48]["id"],
                "count": 1 + k,
                "cost": 12.5,
                "picked": [{"barcode": storage[i]["barcode"], "pickedby": "ACC00000003", "pickeddate": when(i)}],
            }
            for k in range(1 + i % 5)
        ]
        free = [{"id": products[80 + i % 3]["id"], "count": 1, "picked": []}]
        state = {"complete": True} if i % 39 < 7 else {"cancelled": True} if i % 39 == 7 else {}
        orders.append(
            {
                "id": f"ORD{i:06d}",
                "customer": f"ACC{customer:08d}",
                "ordered": when(i * 20),
                "firstname": "Person",
                "lastname": str(customer),
                "shipto": place,
                "billedto": place,
                "total": 100.0 + i,
                "paid": i % 5 == 0,
                **({"ncicart": free} if i % 13 == 0 else {"cart": items}),
                **(
                    {"shipping": {"method": "FedEx", "tracking": "0", "cost": 20, "date": when(i * 21)}}
                    if i % 3
                    else {}
                ),
                **({"files": [{"file": f"made-up-{i}.pdf", "name": "file.pdf", "type": "inv"}]} if i % 2 else {}),
                **state,
            }
        )
    misc: list[dict[str, Any]] = [
        {"id": "departments", "departments": ["Instruments", "Operations"]},
        {"id": "types", "types": {"Met": "MET", "Radar": "RAD", "Equipment": "EQUIP", "Projects": "PRO"}},
        {"id": "fees", "types": [{"name": "Handling", "fee": 25}]},
        {"id": "emails", "order": [{"account": "ACC00000003"}], "registration": [{"account": "ACC00000000"}]},
        *({"id": "project", "name": f"Made-up project {i}", "barcode": f"PRJ{i}"} for i in (1, 2)),
        *({"id": "site", "barcode": f"SITE{i}", "name": f"Site {i}", "country": "Barbados"} for i in (1, 2)),
        *(
            {
                "id": "location",
                "barcode": f"LOC{i}",
                "name": f"Room {i}",
                "site": f"SITE{1 + i % 2}",
                "shelves": [{"barcode": f"SHELF{i * 10 + k}", "number": Int64(k)} for k in range(10)],
            }
            for i in range(1, 5)
        ),
    ]
    return {
        "accounts": accounts,
        "product": products,
        "storage": storage,
        "history": history,
        "orders": orders,
        "misc": misc,
    }


def made_up(dst: Path, scale: int = 1) -> Path:
    """Export, assignments, map and conversion under `dst`; returns the folder a loader takes."""
    export = dst / "export"
    export.mkdir(parents=True)
    for name, docs in documents(scale).items():
        (export / f"inventory.{name}.json").write_text(
            json_util.dumps(docs, json_options=json_util.CANONICAL_JSON_OPTIONS), encoding="utf-8"
        )
    plan = dst / "plan"
    legacy_to_v2.main([str(export), str(plan), "--mode", "suite"])
    report = json.loads((plan / "report.json").read_text(encoding="utf-8"))
    assign = dst / "assign.json"
    assign.write_text(
        json.dumps({"assign": dict.fromkeys(report["suite"]["assign"], "Made-up Organisation 1")}), encoding="utf-8"
    )
    options = ["--mode", "suite", "--assign", str(assign)]
    if legacy_to_v2.main([str(export), str(plan), *options]) != 0:
        raise SystemExit("the made-up export does not convert")
    users = json.loads((plan / suite_accounts.IMPORT_FILE).read_text(encoding="utf-8"))["users"]

    def new_id(ref: str) -> str:
        return str(uuid.uuid5(uuid.NAMESPACE_DNS, "made-up-" + ref))

    answer = {
        "users": [{"ref": u["ref"], "sub": new_id(u["ref"]), "existing": False} for u in users],
        "organisations": [
            {"ref": r, "org_id": new_id(r), "existing": False} for r in sorted({u["org"]["id"] for u in users})
        ],
    }
    (dst / "map.json").write_text(json.dumps(answer), encoding="utf-8")
    v2 = dst / "v2"
    if legacy_to_v2.main([str(export), str(v2), *options, "--map", str(dst / "map.json")]) != 0:
        raise SystemExit("the made-up export does not convert with its map")
    return v2


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("dir", type=Path)
    ap.add_argument("--scale", type=int, default=1)
    a = ap.parse_args()
    print(made_up(a.dir, a.scale))
