"""A stand-in for the sign-in service's calls on waiting sign-ups, as strict as `suite_registrations_contract.yaml`."""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import yaml

CONTRACT: dict[str, Any] = yaml.safe_load(
    (Path(__file__).resolve().parent / "suite_registrations_contract.yaml").read_text(encoding="utf-8")
)
_DECISION = re.compile(r"/internal/registrations/([^/]+)/(approve|reject)")


class StandInRegistrations:
    """Attach with `StandInProvider.internal = StandInRegistrations(admins={...})`."""

    def __init__(self, admins: set[str]) -> None:
        self.admins = admins
        self.waiting: dict[str, dict[str, Any]] = {}
        self.organisations: dict[str, str] = {}  # id -> name
        self.calls: list[tuple[str, dict[str, Any]]] = []  # (what, query or body), in order
        self.lose_answer = False  # do what is asked, then drop the connection
        self.answer: httpx.Response | None = None  # say this instead of working

    def add(self, user_id: str, **fields: Any) -> str:
        entry: dict[str, Any] = dict.fromkeys(CONTRACT["list"]["registration"])
        entry.update(
            user_id=user_id,
            email="new@met.example",
            name="Nia New",
            signup_client="stores",
            created_at="2026-12-20T10:00:00Z",
        )
        assert set(fields) <= set(entry), "not a field of that service"
        entry.update(fields)
        self.waiting[user_id] = entry
        return user_id

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == CONTRACT["list"]["path"]:
            query = parse_qs(request.url.query.decode())
            assert set(query) <= set(CONTRACT["list"]["query"])
            self.calls.append(("list", dict(query)))
            return self.answer or self._list(query)
        found = _DECISION.fullmatch(path)
        assert found is not None, f"{request.method} {path} is not a call of that service"
        assert request.method == "POST"
        what, body = found[2], json.loads(request.content)
        self.calls.append((what, body))
        answer = self.answer or (self._approve if what == "approve" else self._reject)(found[1], body)
        if self.lose_answer:
            raise httpx.ReadTimeout("no answer", request=request)
        return answer

    @staticmethod
    def _refuse(status: int, detail: str) -> httpx.Response:
        assert status in CONTRACT["refusals"]
        return httpx.Response(status, json={"detail": detail})

    def _list(self, query: dict[str, list[str]]) -> httpx.Response:
        if query["approver"][0] not in self.admins:
            return self._refuse(403, "You may not decide on sign-ups.")
        apps = query.get("app", [])
        found = [r for r in self.waiting.values() if not apps or r["signup_client"] in apps]
        return httpx.Response(200, json={"registrations": sorted(found, key=lambda r: str(r["created_at"]))})

    def _pending(self, user_id: str, body: dict[str, Any]) -> httpx.Response | None:
        if body["approver"] not in self.admins:
            return self._refuse(403, "You may not decide on sign-ups.")
        if user_id not in self.waiting:
            return self._refuse(404, "No such sign-up is waiting.")
        return None

    def _approve(self, user_id: str, body: dict[str, Any]) -> httpx.Response:
        rules = CONTRACT["approve"]["body"]
        given = [k for k in rules["exactly_one_of"] if k in body]
        if set(body) != {*rules["required"], *given} or len(given) != 1:
            return self._refuse(422, "Give either org_id or new_org.")
        if refused := self._pending(user_id, body):
            return refused
        for app, names in body["roles"].items():
            if not names or not set(names) <= set(CONTRACT["roles"].get(app, [])):
                return self._refuse(422, "You may not give these roles.")
        if "new_org" in body:
            assert list(body["new_org"]) == rules["new_org"]
            name = body["new_org"]["name"]
            if name.lower() in {n.lower() for n in self.organisations.values()}:
                return self._refuse(409, "An organisation with that name exists.")
            org_id = str(uuid.uuid4())
            self.organisations[org_id] = name
        else:
            org_id = body["org_id"]
            if org_id not in self.organisations:
                return self._refuse(422, "That organisation does not exist.")
        del self.waiting[user_id]
        return httpx.Response(200, json={"user_id": user_id, "status": "active", "org_id": org_id})

    def _reject(self, user_id: str, body: dict[str, Any]) -> httpx.Response:
        rules = CONTRACT["reject"]["body"]
        if set(body) != set(rules["required"]) or len(body["reason"]) > rules["reason_max"]:
            return self._refuse(422, "Give a reason.")
        if refused := self._pending(user_id, body):
            return refused
        del self.waiting[user_id]
        return httpx.Response(200, json={"user_id": user_id, "status": "rejected"})
