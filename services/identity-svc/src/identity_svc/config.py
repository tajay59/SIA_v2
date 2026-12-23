"""Settings from the environment. Secrets come from files (Docker secrets), never from env values in git."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


def _read_secret(name: str) -> str | None:
    """`<NAME>_FILE` (Docker secret path) wins over `<NAME>` (dev only)."""
    path = os.environ.get(f"{name}_FILE")
    if path:
        return Path(path).read_text(encoding="utf-8").strip()
    return os.environ.get(name)


def _service_secrets() -> dict[str, str]:
    """SERVICE_SECRETS_FILE holds lines `catalog=<secret>`; one per calling service. `catalog` is the client
    `stores-catalog` at the stand-in token endpoint (the file keeps the format deployed hosts already have)."""
    raw = _read_secret("SERVICE_SECRETS") or ""
    out = {}
    for line in raw.replace(",", "\n").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


APPS = ("shop", "sia")


@dataclass(frozen=True)
class OidcClient:
    """One of this deployment's two clients at the suite's sign-in service (one per web app)."""

    app: str  # shop | sia
    audience: str  # the `aud` of the access tokens this client receives
    client_id: str
    client_secret: str
    origin: str  # the web app's own origin, e.g. https://shop.example: the only Origin its writes may come from
    redirect_uri: str  # registered with the sign-in service, exactly


def _origin(value: str, name: str) -> str:
    parts = urlsplit(value.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.path not in ("", "/") or parts.query:
        raise RuntimeError(f"{name} must be an origin like https://host[:port]")
    return f"{parts.scheme}://{parts.netloc}"


def _app_link(value: str | None) -> str | None:
    """`MOBILE_APP_LINK`: the one address a SIA Mobile sign-in is sent back to (an Android App Link)."""
    link = (value or "").strip()
    if not link:
        return None
    parts = urlsplit(link)
    plain = parts.scheme == "https" and parts.hostname and parts.netloc.rpartition("@")[1] == ""
    if not plain or parts.path in ("", "/") or "?" in link or "#" in link:
        raise RuntimeError("MOBILE_APP_LINK must be an address like https://host/path, with no query or fragment")
    return link


def _list(value: str | None) -> tuple[str, ...]:
    return tuple(v.strip() for v in (value or "").split(",") if v.strip())


def _oidc_clients() -> dict[str, OidcClient]:
    """`OIDC_CLIENT_ID_<APP>`, `OIDC_CLIENT_SECRET_<APP>[_FILE]`, `APP_ORIGIN_<APP>`, `OIDC_REDIRECT_URI_<APP>`
    for SHOP and SIA. Nothing here has a deployment's value as its default except the audiences, which are the
    token shape's own names."""
    from cimh_common.auth import AUD_SHOP, AUD_SIA

    env = os.environ.get
    out: dict[str, OidcClient] = {}
    for app, audience in (("shop", AUD_SHOP), ("sia", AUD_SIA)):
        key = app.upper()
        client_id = (env(f"OIDC_CLIENT_ID_{key}") or audience).strip()
        secret = _read_secret(f"OIDC_CLIENT_SECRET_{key}")
        origin = env(f"APP_ORIGIN_{key}")
        missing = [n for n, v in ((f"OIDC_CLIENT_SECRET_{key}", secret), (f"APP_ORIGIN_{key}", origin)) if not v]
        if missing:
            raise RuntimeError(f"{', '.join(missing)} not configured (AUTH_MODE=suite needs both web apps' clients)")
        if not secret or not origin:  # for the type checker: `missing` covers it
            raise RuntimeError(f"OIDC client for {app} not configured")
        origin = _origin(origin, f"APP_ORIGIN_{key}")
        redirect = env(f"OIDC_REDIRECT_URI_{key}") or f"{origin}/api/identity/v1/auth/callback"
        out[app] = OidcClient(app, audience, client_id, secret, origin, redirect.strip())
    return out


def _suite_api() -> dict[str, Any]:
    """The settings of the sign-in service's internal API (`suite_api.py`)."""
    env = os.environ.get
    return {
        "suite_api_urls": _list(env("SUITE_API_URL")),
        "suite_api_audience": (env("SUITE_API_AUDIENCE") or Settings.suite_api_audience).strip(),
        "service_token_urls": _list(env("SERVICE_TOKEN_URL")),
        "service_client_id": (env("SERVICE_CLIENT_ID") or Settings.service_client_id).strip(),
        "service_client_secret": _read_secret("SERVICE_SECRET"),
    }


@dataclass(frozen=True)
class Settings:
    issuer: str = "https://identity.cimh.internal"
    access_ttl: int = 15 * 60
    refresh_ttl: int = 7 * 24 * 3600
    admin_session_ttl: int = 8 * 3600
    service_token_ttl: int = 15 * 60
    code_ttl: int = 15 * 60
    code_max_attempts: int = 5
    code_max_sends_per_hour: int = 3
    lockout_threshold: int = 5
    lockout_base_seconds: int = 15 * 60
    password_min_length: int = 12
    cookie_secure: bool = True
    cookie_domain: str | None = None
    private_key_pem: str | None = None
    previous_public_keys_pem: str | None = None
    data_key_b64: str | None = None  # 32-byte AES-GCM key for TOTP secrets and code envelopes
    code_pepper: str = "dev-pepper-change-me"
    service_secrets: dict[str, str] = field(default_factory=dict)
    hibp_enabled: bool = True
    mongo_url: str | None = None
    redis_url: str | None = None
    db_name: str = "inventory"
    # --- AUTH_MODE=suite: identity-svc is the session service in front of the suite's sign-in service ---
    oidc_clients: dict[str, OidcClient] = field(default_factory=dict)
    oidc_discovery_urls: tuple[str, ...] = ()  # default: <issuer>/.well-known/openid-configuration
    oidc_token_urls: tuple[str, ...] = ()  # server-to-server; default: the discovery document's token_endpoint
    oidc_jwks_urls: tuple[str, ...] = ()  # server-to-server; default: the discovery document's jwks_uri
    oidc_scope: str = "openid profile email"
    oidc_timeout: float = 4.0  # seconds, per URL tried
    # The sign-in service's refresh tokens end 7 days after sign-in. A session ends a little earlier, so its
    # last refresh is never the one that is refused (a refused refresh ends the person's other app too).
    session_ttl: int = 7 * 24 * 3600 - 300
    session_refresh_before: int = 60  # refresh when the access token has less than this left
    session_lease_seconds: int = 20  # how long one process may hold a session's refresh
    signin_state_ttl: int = 10 * 60
    mobile_app_link: str | None = None  # SIA Mobile's App Link; None = the app cannot sign in here (404)
    mobile_code_ttl: int = 60  # the one-time code that link carries
    # The sign-in service's internal API (`suite_api.py`), called with this service's own client
    suite_api_urls: tuple[str, ...] = ()  # server-to-server base URLs, tried in order
    suite_api_audience: str = "auth"  # the `aud` that API asks of a service token
    service_token_urls: tuple[str, ...] = ()
    service_client_id: str = "stores-identity"
    service_client_secret: str | None = None

    @classmethod
    def from_env(cls) -> Settings:
        env = os.environ.get
        settings = cls(
            issuer=env("JWT_ISSUER", cls.issuer),
            cookie_secure=env("COOKIE_SECURE", "true").lower() != "false",
            cookie_domain=env("COOKIE_DOMAIN") or None,
            private_key_pem=_read_secret("JWT_PRIVATE_KEY"),
            previous_public_keys_pem=_read_secret("JWT_PREVIOUS_PUBLIC_KEYS"),
            data_key_b64=_read_secret("DATA_KEY"),
            code_pepper=_read_secret("CODE_PEPPER") or cls.code_pepper,
            service_secrets=_service_secrets(),
            hibp_enabled=env("HIBP_ENABLED", "true").lower() != "false",
            mongo_url=_read_secret("MONGO_URL"),
            redis_url=_read_secret("REDIS_URL"),
            db_name=env("MONGO_DB", cls.db_name),
        )
        if env("AUTH_MODE", "").strip().lower() == "suite":
            settings = replace(
                settings,
                oidc_clients=_oidc_clients(),
                oidc_discovery_urls=_list(env("OIDC_DISCOVERY_URL")),
                oidc_token_urls=_list(env("OIDC_TOKEN_URL")),
                oidc_jwks_urls=_list(env("JWKS_URL")),
                mobile_app_link=_app_link(env("MOBILE_APP_LINK")),
                session_ttl=int(env("SESSION_TTL_SECONDS") or cls.session_ttl),
                **_suite_api(),
            )
            settings.require_suite()
            settings.require_suite_api()
            return settings
        settings.require_keys(allow_ephemeral=env("ALLOW_EPHEMERAL_KEYS", "false").lower() == "true")
        return settings

    @classmethod
    def for_account_checks(cls) -> Settings:
        """For the processes that only ask the sign-in service about accounts (`account_events`, `jobs`): they
        sign nobody in and open no session, so they are not given the web apps' client secrets or the data key."""
        return cls(issuer=os.environ.get("JWT_ISSUER", cls.issuer), **_suite_api())

    def require_suite(self) -> None:
        """What `AUTH_MODE=suite` cannot run without. The data key seals the sign-in service's tokens at rest
        and every replica must open what another sealed, so there is no throw-away key in this mode; there is
        no signing key at all (identity-svc issues no tokens)."""
        if not self.data_key_b64:
            raise RuntimeError("DATA_KEY not configured (set DATA_KEY_FILE); AUTH_MODE=suite seals sessions with it")
        missing = [app for app in APPS if app not in self.oidc_clients]
        if missing:
            raise RuntimeError(f"no OIDC client configured for: {', '.join(missing)}")
        if self.session_lease_seconds <= self.oidc_timeout * max(1, len(self.oidc_token_urls)) + 2:
            raise RuntimeError("session_lease_seconds must be longer than every token URL's timeout together")

    def require_suite_api(self) -> None:
        """A deployment without these would sign people in and then fail on approvals and profiles, one
        screen at a time: refuse at start instead."""
        values = (
            ("SUITE_API_URL", self.suite_api_urls),
            ("SERVICE_TOKEN_URL", self.service_token_urls),
            ("SERVICE_SECRET", self.service_client_secret),
        )
        missing = [name for name, value in values if not value]
        if missing:
            raise RuntimeError(f"{', '.join(missing)} not configured (AUTH_MODE=suite needs them)")

    def require_keys(self, *, allow_ephemeral: bool) -> None:
        """Without a configured JWT key and data key, every worker process would invent its own: tokens
        signed by one worker fail on another, and codes sealed by one can't be opened by another. Only a
        single-worker dev process may run with throw-away keys (ALLOW_EPHEMERAL_KEYS=true)."""
        missing = [n for n, v in (("JWT_PRIVATE_KEY", self.private_key_pem), ("DATA_KEY", self.data_key_b64)) if not v]
        if missing and not allow_ephemeral:
            names = ", ".join(missing)
            raise RuntimeError(f"{names} not configured (set *_FILE); refusing to start with per-process keys")
