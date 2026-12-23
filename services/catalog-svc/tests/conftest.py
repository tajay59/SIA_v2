from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from catalog_svc.config import Settings
from catalog_svc.main import BASE, build_app
from cimh_common.auth import TokenVerifier
from cimh_common.testing import AsyncMongoMock, TokenMint

# Tokens of the production shape (ES256, `aud` + `roles`), minted from this service's own role names. The
# emails given to `token` are served by MINT.directory, as the accounts directory does in production.
MINT = TokenMint()
SCHEMAS = Path(__file__).resolve().parents[3] / "packages" / "event-schemas" / "schemas"


def verifier() -> TokenVerifier:
    v: TokenVerifier = MINT.verifier()
    return v


# Tokens are minted when this module loads and reused all run: an hour, so a slow full run (coverage, ~6 min)
# never sends expired ones (they were 5 min; order-svc's late tests got 401s, 2026-11-25).
def token(role: str, sub: str = "USR1", email: str = "x@example.org", mfa: bool = True) -> dict[str, str]:
    return MINT.bearer(role, sub, email=email, mfa=mfa)


STAFF = token("staff", "USRSTAFF", "s@cimh.edu.bb")
ADMIN = token("admin", "USRADMIN", "a@cimh.edu.bb")
USER = token("user", "USRUSER", "u@met.bb")
INVENTORY = token("service", "svc:inventory", "")
ORDER = token("service", "svc:order", "")

ACCOUNTS = {
    "USRSTAFF": {"id": "USRSTAFF", "email": "s@cimh.edu.bb", "firstname": "Sam", "lastname": "Staff", "role": "staff"},
    "USRADMIN": {"id": "USRADMIN", "email": "a@cimh.edu.bb", "firstname": "Ada", "lastname": "Admin", "role": "admin"},
    "USRUSER": {"id": "USRUSER", "email": "u@met.bb", "firstname": "Uma", "lastname": "User", "role": "user"},
    "USROFF": {"id": "USROFF", "email": "o@cimh.edu.bb", "firstname": "Old", "lastname": "Staff", "role": "staff"},
}


async def lookup(account_id: str) -> dict[str, Any] | None:
    acc = ACCOUNTS.get(account_id)
    if acc is None:
        return None
    return {**acc, "status": "SUSPENDED" if account_id == "USROFF" else "ACTIVE"}


def event_schema(etype: str) -> Draft202012Validator:
    index = json.loads((SCHEMAS / "index.json").read_text(encoding="utf-8"))
    return Draft202012Validator(json.loads((SCHEMAS / index[etype]).read_text(encoding="utf-8")))


def check_event(evt: dict[str, Any]) -> None:
    event_schema(evt["type"]).validate(json.loads(json.dumps(evt, default=str)))


class Ctx:
    def __init__(self, media_root: Path, **settings: Any) -> None:
        self.db = AsyncMongoMock()
        self.settings = Settings(media_root=str(media_root), **settings)
        self.app = build_app(
            self.settings,
            db=self.db,
            token_verifier=verifier(),
            directory=MINT.directory,
            lookup_account=lookup,
            configure_logs=False,
            create_view=False,
        )
        self.client = TestClient(self.app)
        self.loop = asyncio.new_event_loop()
        self.media = media_root

    def run(self, coro: Any) -> Any:
        return self.loop.run_until_complete(coro)

    def url(self, path: str) -> str:
        return BASE + path

    def product(self, pid: str) -> dict[str, Any]:
        return dict(self.run(self.db["product"].find_one({"id": pid})))

    def misc(self, mid: str) -> dict[str, Any]:
        return dict(self.run(self.db["misc"].find_one({"id": mid})))

    def create(self, **over: Any) -> dict[str, Any]:
        body = {
            "name": "Rain gauge",
            "type": "MET",
            "department": "Meteorology",
            "sellable": True,
            "probono": False,
            "threshold": 2,
            "cost": "1250.00",
            "make": "Acme",
            "modelnumber": "RG-200",
            "sn": "SN-0001",
            "keywords": ["Rain", "gauge", "rain"],
            **over,
        }
        r = self.client.post(self.url("/products"), headers=STAFF, json=body)
        assert r.status_code == 201, r.text
        return dict(r.json())


@pytest.fixture
def ctx(tmp_path: Path) -> Iterator[Ctx]:
    c = Ctx(tmp_path)
    with c.client:
        yield c
    c.loop.close()
