"""identity-svc in `AUTH_MODE=suite` for tests: the app, a stand-in sign-in service and a browser per web app."""

from __future__ import annotations

import asyncio
import base64
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cimh_common.testing import AsyncMongoMock
from identity_svc.config import OidcClient, Settings
from identity_svc.main import BASE, build_app
from identity_svc.session_api import APP_HEADER, METHOD_HEADER, SESSION_COOKIES, TOKEN_HEADER

from .suite_provider import ISSUER, Client, Person, StandInProvider, make_secret

ORIGINS = {"shop": "https://shop.test", "sia": "https://sia.test"}
AUDIENCES = {"shop": "stores", "sia": "sia"}
CALLBACK = BASE + "/auth/callback"
APP_LINK = "https://sia.test/app/signed-in"


def suite_settings(secrets: dict[str, str], **overrides: Any) -> Settings:
    clients = {
        app: OidcClient(app, AUDIENCES[app], AUDIENCES[app], secrets[app], ORIGINS[app], ORIGINS[app] + CALLBACK)
        for app in ORIGINS
    }
    values: dict[str, Any] = {
        "issuer": ISSUER,
        "cookie_secure": True,
        "oidc_clients": clients,
        "mobile_app_link": APP_LINK,
        "data_key_b64": overrides.pop("data_key_b64", None) or base64.b64encode(os.urandom(32)).decode(),
    }
    values.update(overrides)
    return Settings(**values)


class SuiteCtx:
    """One identity-svc process. Pass `db`, `provider`, `secrets` and `data_key_b64` of another to get a second
    process on the same database (another host). `internal` answers the sign-in service's internal API."""

    def __init__(
        self,
        *,
        db: Any = None,
        provider: StandInProvider | None = None,
        secrets: dict[str, str] | None = None,
        internal: Any = None,
        **settings: Any,
    ) -> None:
        self.secrets = secrets or {app: make_secret(app) for app in ORIGINS}
        self.provider = provider or StandInProvider(
            [Client(AUDIENCES[a], self.secrets[a], AUDIENCES[a], ORIGINS[a] + CALLBACK) for a in ORIGINS]
        )
        self.db = db if db is not None else AsyncMongoMock()
        if internal is not None:
            settings = {**internal_api(self.provider, internal), **settings}
        self.settings = suite_settings(self.secrets, **settings)
        self.app = build_app(
            self.settings, db=self.db, provider_transport=self.provider.transport(), configure_logs=False
        )
        self.sessions = self.app.state.sessions
        self.browsers: dict[str, TestClient] = {}
        self.loop = asyncio.new_event_loop()

    def run(self, coro: Any) -> Any:
        return self.loop.run_until_complete(coro)

    def url(self, path: str) -> str:
        return BASE + path

    def browser(self, app: str = "shop", *, new: bool = False) -> TestClient:
        """The browser at one web app's origin (its own cookie jar; redirects are not followed)."""
        if new or app not in self.browsers:
            client = TestClient(self.app, base_url=ORIGINS[app], follow_redirects=False)
            if new:
                return client
            self.browsers[app] = client
        return self.browsers[app]

    def start(self, app: str = "shop", browser: TestClient | None = None, **params: str) -> Any:
        return (browser or self.browser(app)).get(self.url("/auth/login"), params={"app": app, **params})

    def sign_in(self, app: str = "shop", person: Person | None = None, browser: TestClient | None = None) -> Any:
        """The whole round trip; the callback's response (a 302 into the app when it worked)."""
        if person is not None:
            self.provider.add(person)
        browser = browser or self.browser(app)
        started = self.start(app, browser)
        assert started.status_code == 302, started.text
        return browser.get(self.provider.authorize(started.headers["location"]))

    def gateway(
        self, app: str = "shop", method: str | None = "GET", browser: TestClient | None = None, **headers: str
    ) -> Any:
        """What the gateway's `auth_request` sends for a request of `method` from this browser."""
        extra = {APP_HEADER: app, **headers}
        if method is not None:
            extra[METHOD_HEADER] = method
        return (browser or self.browser(app)).get(self.url("/internal/session"), headers=extra)

    def token(self, app: str = "shop") -> str:
        r = self.gateway(app)
        assert r.status_code == 204, r.text
        return str(r.headers[TOKEN_HEADER]).removeprefix("Bearer ")

    def write_headers(self, app: str = "shop") -> dict[str, str]:
        """Origin and CSRF token as the web app sends them on a write."""
        return {"Origin": ORIGINS[app], "X-CSRF-Token": str(self.browser(app).cookies.get("csrf_token"))}

    def handle(self, app: str = "shop") -> str:
        return str(self.browser(app).cookies.get(SESSION_COOKIES[app]))

    def docs(self, collection: str = "sessions", query: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        return list(self.run(self.db[collection].find(query or {}).to_list()))

    def expire_access(self, seconds_left: float = 0, **query: Any) -> None:
        """Make stored access tokens look as if they had `seconds_left` to live."""
        when = datetime.now(UTC) + timedelta(seconds=seconds_left)
        self.run(self.db["sessions"].update_many(query, {"$set": {"accessExp": when}}))


def internal_api(provider: StandInProvider, internal: Any) -> dict[str, Any]:
    """Attach a stand-in internal API to `provider`; the settings that let `SuiteCtx` call it."""
    settings = {
        "suite_api_urls": (ISSUER,),
        "service_token_urls": (f"{ISSUER}/token",),
        "service_client_secret": make_secret("svc"),
    }
    provider.internal = internal
    provider.service_client = ("stores-identity", settings["service_client_secret"])
    return settings


@pytest.fixture
def suite(monkeypatch: pytest.MonkeyPatch) -> Iterator[SuiteCtx]:
    monkeypatch.setenv("AUTH_MODE", "suite")
    c = SuiteCtx()
    yield c
    c.loop.close()


def person(sub: str = "11111111-1111-4111-8111-111111111111", **kw: Any) -> Person:
    return Person(sub=sub, **kw)
