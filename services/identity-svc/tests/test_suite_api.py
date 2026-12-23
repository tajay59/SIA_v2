"""The client of the sign-in service's internal API (`suite_api.py`), against a stand-in that is as strict as it."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import httpx
import pytest

from identity_svc.config import Settings
from identity_svc.suite_api import SuiteApi, SuiteRefused, SuiteUnavailable, suite_api_from

USER = "11111111-1111-4111-8111-111111111111"
ADMIN = "22222222-2222-4222-8222-222222222222"
TOKEN_URL = "https://signin.test/token"
SETTINGS = Settings(
    suite_api_urls=("https://a.test", "https://b.test/"),
    service_token_urls=(TOKEN_URL,),
    service_client_secret="-".join(["stand", "in"]),
)

Handler = Callable[[httpx.Request], httpx.Response]


class StandIn:
    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.calls: list[httpx.Request] = []
        self.grants: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            self.grants.append(request)
            return httpx.Response(200, json={"access_token": f"t{len(self.grants)}", "expires_in": 900})
        self.calls.append(request)
        return self.handler(request)


def client(handler: Handler) -> tuple[SuiteApi, StandIn]:
    stand_in = StandIn(handler)
    api = suite_api_from(SETTINGS, transport=httpx.MockTransport(stand_in))
    assert api is not None
    return api, stand_in


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_user_reads_the_profile_with_this_services_own_token() -> None:
    api, seen = client(lambda r: httpx.Response(200, json={"user_id": USER, "active": True, "country": "BB"}))
    assert run(api.user(USER)) == {"user_id": USER, "active": True, "country": "BB"}
    assert seen.calls[0].url.path == f"/internal/users/{USER}"
    assert seen.calls[0].headers["authorization"] == "Bearer t1"
    grant = dict(httpx.QueryParams(seen.grants[0].content.decode()))
    assert grant == {
        "grant_type": "client_credentials",
        "scope": "registrations:approve users:read",
        "audience": "auth",
    }


def test_an_unknown_user_is_none_and_a_strange_id_is_never_sent() -> None:
    api, seen = client(lambda r: httpx.Response(404, json={"detail": "No such user."}))
    assert run(api.user(USER)) is None
    assert run(api.user("../registrations")) is None
    assert len(seen.calls) == 1


@pytest.mark.parametrize("status", [400, 401, 403, 429, 500, 302])
def test_a_user_lookup_that_is_no_answer_is_unavailable_not_unknown(status: int) -> None:
    api, _ = client(lambda r: httpx.Response(status, json={"detail": "no"}))
    with pytest.raises(SuiteUnavailable):
        run(api.user(USER))


@pytest.mark.parametrize("content", [b"<html>", b"[]"])
def test_an_answer_that_is_no_object_is_unavailable(content: bytes) -> None:
    api, _ = client(lambda r: httpx.Response(200, content=content))
    with pytest.raises(SuiteUnavailable):
        run(api.user(USER))


def test_a_read_goes_on_to_the_next_url() -> None:
    def handler(r: httpx.Request) -> httpx.Response:
        if r.url.host == "a.test":
            raise httpx.ReadTimeout("slow", request=r)
        return httpx.Response(200, json={"registrations": [{"user_id": USER}, "junk"]})

    api, seen = client(handler)
    assert run(api.registrations(ADMIN, ["stores", "sia"])) == [{"user_id": USER}]
    assert [c.url.host for c in seen.calls] == ["a.test", "b.test"]
    assert seen.calls[1].url.params.multi_items() == [("approver", ADMIN), ("app", "stores"), ("app", "sia")]


def test_a_list_without_registrations_is_unavailable() -> None:
    api, _ = client(lambda r: httpx.Response(200, json={}))
    with pytest.raises(SuiteUnavailable):
        run(api.registrations(ADMIN))


def test_a_decision_is_sent_once_when_the_answer_is_lost() -> None:
    def handler(r: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=r)

    api, seen = client(handler)
    with pytest.raises(SuiteUnavailable):
        run(api.reject(USER, approver=ADMIN, reason="No"))
    assert len(seen.calls) == 1


def test_a_decision_uses_the_next_url_when_the_first_never_connected() -> None:
    def handler(r: httpx.Request) -> httpx.Response:
        if r.url.host == "a.test":
            raise httpx.ConnectError("down", request=r)
        return httpx.Response(200, json={"user_id": USER, "status": "rejected"})

    api, seen = client(handler)
    assert run(api.reject(USER, approver=ADMIN, reason="No"))["status"] == "rejected"
    assert json.loads(seen.calls[1].content) == {"approver": ADMIN, "reason": "No"}


@pytest.mark.parametrize(
    ("given", "sent"),
    [({"org_id": "org-1"}, {"org_id": "org-1"}), ({"new_org": "Met Office"}, {"new_org": {"name": "Met Office"}})],
)
def test_approve_sends_exactly_the_keys_that_api_takes(given: dict[str, str], sent: dict[str, Any]) -> None:
    api, seen = client(lambda r: httpx.Response(200, json={"user_id": USER, "status": "active", "org_id": "org-1"}))
    run(api.approve(USER, approver=ADMIN, roles={"stores": ("client",)}, **given))
    assert seen.calls[0].url.path == f"/internal/registrations/{USER}/approve"
    assert json.loads(seen.calls[0].content) == {"approver": ADMIN, "roles": {"stores": ["client"]}, **sent}


@pytest.mark.parametrize("given", [{}, {"org_id": "a", "new_org": "b"}])
def test_approve_wants_one_organisation(given: dict[str, str]) -> None:
    api, seen = client(lambda r: httpx.Response(200, json={}))
    with pytest.raises(ValueError, match="either"):
        run(api.approve(USER, approver=ADMIN, roles={}, **given))
    assert seen.calls == []


@pytest.mark.parametrize("status", [403, 404, 409, 422])
def test_a_refused_decision_keeps_its_status_and_sentence(status: int) -> None:
    api, _ = client(lambda r: httpx.Response(status, json={"detail": "That organisation does not exist."}))
    with pytest.raises(SuiteRefused) as refused:
        run(api.approve(USER, approver=ADMIN, roles={}, org_id="x"))
    assert (refused.value.status, refused.value.message) == (status, "That organisation does not exist.")


@pytest.mark.parametrize("content", [b"oops", b"[]", b'{"detail": [{"loc": ["body"]}]}'])
def test_a_refusal_without_a_plain_sentence_has_none(content: bytes) -> None:
    api, _ = client(lambda r: httpx.Response(422, content=content))
    with pytest.raises(SuiteRefused) as refused:
        run(api.reject(USER, approver=ADMIN, reason=""))
    assert refused.value.message == ""


def test_no_token_means_unavailable_and_no_call() -> None:
    calls: list[str] = []

    def handler(r: httpx.Request) -> httpx.Response:
        calls.append(str(r.url))
        return httpx.Response(401, json={"error": "invalid_client"})

    api = suite_api_from(SETTINGS, transport=httpx.MockTransport(handler))
    assert api is not None
    with pytest.raises(SuiteUnavailable):
        run(api.reject(USER, approver=ADMIN, reason="No"))
    assert calls == [TOKEN_URL]


def test_settings_that_name_no_api_give_no_client_and_are_refused_at_start() -> None:
    bare = replace(SETTINGS, suite_api_urls=(), service_client_secret=None)
    assert suite_api_from(bare) is None
    with pytest.raises(RuntimeError, match="SUITE_API_URL, SERVICE_SECRET not configured"):
        bare.require_suite_api()
    SETTINGS.require_suite_api()
