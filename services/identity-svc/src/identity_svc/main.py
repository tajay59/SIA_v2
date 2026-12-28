"""identity-svc app factory. Run: gunicorn 'identity_svc.main:build_app()' -k uvicorn.workers.UvicornWorker"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from cimh_common.app import create_app
from cimh_common.auth import JwksCache, TokenVerifier, auth_mode, redis_revocation_check
from cimh_common.outbox import outbox_backlog_hook
from cimh_common.redis_client import redis_client
from cimh_common.schema_step import check_at_start

from . import security as sec
from .account_sync import AccountSync, BackgroundChecks
from .api import router
from .config import Settings
from .mobile import MobileSignIn
from .mobile_api import router as mobile_router
from .registrations import router as registrations_router
from .service import IdentityService
from .session_api import router as session_router
from .sessions import Provider, SessionService, SuiteSessionRevoker
from .store import Store
from .suite_api import SuiteApi, suite_api_from
from .suite_profile import SuiteProfiles
from .tokens import KeyRing, TokenService

BASE = "/api/identity/v1"


def build_app(
    settings: Settings | None = None,
    *,
    db: Any = None,
    redis: Any = None,
    breach_check: sec.BreachCheck | None = None,
    configure_logs: bool = True,
    provider_transport: Any = None,
    suite_api: SuiteApi | None = None,
) -> FastAPI:
    s = settings or Settings.from_env()
    # `own`: the password login, the key ring and the JWKS below are the stand-in for the suite's sign-in
    # service (dev and CI). `suite`: that service signs people in and this one keeps their sessions
    # (`sessions.py`). The deployment says which in as many words; nothing falls back to the stand-in.
    suite = auth_mode() == "suite"
    if suite:
        s.require_suite()
    if db is None:
        from pymongo import AsyncMongoClient

        if not s.mongo_url:
            raise RuntimeError("MONGO_URL is required")
        db = AsyncMongoClient(s.mongo_url, tz_aware=True)[s.db_name]
    store = Store(db)
    envelope = sec.Envelope(s.data_key_b64)
    session_service: SessionService | None = None
    keys: KeyRing | None = None
    account_checks: BackgroundChecks | None = None
    tokens: Any
    if suite:
        # No Redis in this mode: sessions live in the database every replica shares, and a deleted session is
        # the revocation. No signing key either: the tokens are the sign-in service's.
        redis = None
        provider = Provider(s, transport=provider_transport)
        verifier = TokenVerifier(provider.jwks, issuer=s.issuer)
        session_service = SessionService(s, db, envelope, provider)
        tokens = SuiteSessionRevoker(session_service)
        suite_api = suite_api or suite_api_from(s, transport=provider_transport)
    else:
        if redis is None:
            if not s.redis_url:
                raise RuntimeError("REDIS_URL is required")
            redis = redis_client(s.redis_url)
        own_keys = keys = KeyRing(s.private_key_pem, s.previous_public_keys_pem)

        async def own_jwks() -> dict[str, Any]:
            return own_keys.jwks()

        verifier = TokenVerifier(JwksCache(own_jwks), issuer=s.issuer, is_revoked=redis_revocation_check(redis))
        tokens = TokenService(s, own_keys, redis)

    async def mongo_ok() -> bool:
        res = await db.command("ping")
        return bool(res.get("ok"))

    async def redis_ok() -> bool:
        return bool(await redis.ping())

    async def directory(account_id: str) -> dict[str, Any] | None:
        # The caller's email, for audit entries: the token has none. Read fresh each time (an email change
        # shows at once); this service asks its own collection, so there is nothing to cache.
        doc = await db["accounts"].find_one({"id": account_id}, {"_id": 0, "id": 1, "email": 1})
        return dict(doc) if doc else None

    app = create_app(
        "identity-svc",
        version=os.environ.get("APP_VERSION", "0.1.0"),
        token_verifier=verifier,
        directory=directory,
        readiness_checks={"mongo": mongo_ok} if suite else {"mongo": mongo_ok, "redis": redis_ok},
        configure_logs=configure_logs,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> Any:
        if not await check_at_start(db, "identity"):  # MONGO_SCHEMA=external: check, change nothing
            await store.ensure_indexes()
        yield
        if account_checks is not None:
            await account_checks.close()
        if session_service is not None:
            await session_service.close()

    app.router.lifespan_context = lifespan
    app.state.metrics.scrape_hooks.append(outbox_backlog_hook(app.state.metrics, {"accounts": db["accounts"]}))
    app.state.settings = s
    app.state.keys = keys
    app.state.identity = IdentityService(
        s,
        store,
        tokens,
        envelope,
        breach_check or (sec.hibp_check() if s.hibp_enabled else sec.no_breach_check),
    )
    app.state.identity.on_event = app.state.metrics.security_event
    app.state.sessions = session_service
    app.state.suite_api = suite_api if suite else None
    app.state.suite_profiles = SuiteProfiles(suite_api, db["organisations"]) if suite else None
    app.state.mobile = (
        MobileSignIn(session_service, db, s.mobile_app_link) if session_service and s.mobile_app_link else None
    )
    if session_service is not None:
        session_service.on_event = app.state.metrics.security_event
        if suite_api is not None:
            account_checks = BackgroundChecks(AccountSync(session_service, suite_api))
            session_service.on_ended_there = account_checks.start
    app.state.account_checks = account_checks
    app.include_router(router, prefix=BASE)
    app.include_router(session_router, prefix=BASE)
    app.include_router(registrations_router, prefix=BASE)
    app.include_router(mobile_router, prefix=BASE)
    return app
