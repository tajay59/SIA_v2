"""catalog-svc app factory. Run: gunicorn 'catalog_svc.main:build_app()' -k uvicorn.workers.UvicornWorker"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from cimh_common.app import create_app
from cimh_common.auth import CachedDirectory, Directory, TokenVerifier, build_verifier
from cimh_common.blobs import GRIDFS, BlobStore, ensure_bucket_indexes, file_store_mode, open_blobs
from cimh_common.clients import tokens_from_env
from cimh_common.outbox import outbox_backlog_hook
from cimh_common.redis_client import redis_client
from cimh_common.schema_step import check_at_start

from .announcements import AnnouncementService, PushHub, redis_publisher
from .announcements_api import admin as announcements_admin
from .announcements_api import public as announcements_public
from .announcements_api import push as announcements_push
from .api import router
from .config import Settings
from .identity_client import IdentityClient
from .media import router as media_router
from .service import AccountLookup, CatalogService
from .store import Store

BASE = "/api/catalog/v1"


def build_app(
    settings: Settings | None = None,
    *,
    db: Any = None,
    redis: Any = None,
    token_verifier: TokenVerifier | None = None,
    lookup_account: AccountLookup | None = None,
    directory: Directory | None = None,
    configure_logs: bool = True,
    create_view: bool = True,
    incoming: BlobStore | None = None,
    public: BlobStore | None = None,
) -> FastAPI:
    s = settings or Settings.from_env()
    if db is None:
        from pymongo import AsyncMongoClient

        if not s.mongo_url:
            raise RuntimeError("MONGO_URL is required")
        db = AsyncMongoClient(s.mongo_url, tz_aware=True)[s.db_name]
    if redis is None and s.redis_url:
        redis = redis_client(s.redis_url)
    if token_verifier is None:
        if not s.jwks_url:
            raise RuntimeError("JWKS_URL is required")
        token_verifier = build_verifier(s.jwks_url, issuer=s.issuer, redis=redis)
    if lookup_account is None and s.identity_url:
        tokens = tokens_from_env("catalog")  # SERVICE_TOKEN_URL + SERVICE_SECRET; without them, no lookups
        if tokens is not None:
            lookup_account = IdentityClient(s.identity_url, tokens).account
    if directory is None and lookup_account is not None:
        directory = CachedDirectory(lookup_account)

    store = Store(db)
    # Originals wait in `incoming` for media-worker; its results are in `public` (the volume, or GridFS buckets).
    files_in_db = file_store_mode(s.file_store) == GRIDFS
    if incoming is None:
        incoming = open_blobs(s.file_store, "incoming", root=s.media_root, db=db)
    if public is None:
        public = open_blobs(s.file_store, "public", root=s.media_root, db=db)

    async def mongo_ok() -> bool:
        res = await db.command("ping")
        return bool(res.get("ok"))

    checks: dict[str, Any] = {"mongo": mongo_ok}
    if redis is not None:

        async def redis_ok() -> bool:
            return bool(await redis.ping())

        checks["redis"] = redis_ok

    app = create_app(
        "catalog-svc",
        version=os.environ.get("APP_VERSION", "0.1.0"),
        token_verifier=token_verifier,
        directory=directory,
        readiness_checks=checks,
        configure_logs=configure_logs,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> Any:
        if not await check_at_start(db, "catalog"):  # MONGO_SCHEMA=external: check, change nothing
            await store.ensure_indexes()
            if files_in_db:
                await ensure_bucket_indexes(db, "incoming")
            if create_view:
                await store.ensure_view()
        yield

    app.router.lifespan_context = lifespan
    app.state.metrics.scrape_hooks.append(
        outbox_backlog_hook(app.state.metrics, {"product": db["product"], "misc": db["misc"]})
    )
    app.state.settings = s
    app.state.catalog = CatalogService(store, lookup_account)
    app.state.announcements = AnnouncementService(store, redis_publisher(redis) if redis is not None else None)
    app.include_router(router, prefix=BASE)
    app.include_router(announcements_public, prefix=BASE)
    app.include_router(announcements_admin, prefix=BASE)
    app.state.incoming, app.state.public = incoming, public
    if files_in_db:  # no gateway volume to read: this service answers /media/… (the gateway proxies and caches it)
        app.include_router(media_router)
    return app


def build_push_app(
    settings: Settings | None = None,
    *,
    db: Any = None,
    redis: Any = None,
    token_verifier: TokenVerifier | None = None,
    configure_logs: bool = True,
) -> FastAPI:
    """catalog-push: the announcement socket and the live list only (plan 2026-11-23, D9). Same image as
    catalog-svc. Run: gunicorn 'catalog_svc.main:build_push_app()' -k uvicorn.workers.UvicornWorker -w 1"""
    s = settings or Settings.from_env()
    if db is None:
        from pymongo import AsyncMongoClient

        if not s.mongo_url:
            raise RuntimeError("MONGO_URL is required")
        db = AsyncMongoClient(s.mongo_url, tz_aware=True)[s.db_name]
    if redis is None and s.redis_url:
        redis = redis_client(s.redis_url)
    if token_verifier is None:
        if not s.jwks_url:
            raise RuntimeError("JWKS_URL is required")
        token_verifier = build_verifier(s.jwks_url, issuer=s.issuer, redis=redis)
    store = Store(db)

    async def mongo_ok() -> bool:
        res = await db.command("ping")
        return bool(res.get("ok"))

    app = create_app(
        "catalog-push",
        version=os.environ.get("APP_VERSION", "0.1.0"),
        token_verifier=token_verifier,
        readiness_checks={"mongo": mongo_ok},
        configure_logs=configure_logs,
    )
    service = AnnouncementService(store)
    hub = PushHub(
        service,
        max_sockets=s.push_max_sockets,
        reconcile_seconds=s.push_reconcile_seconds,
        redis=redis,
        metrics=app.state.metrics,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> Any:
        await check_at_start(db, "catalog")
        hub.start()
        try:
            yield
        finally:
            await hub.stop()

    app.router.lifespan_context = lifespan
    app.state.settings = s
    app.state.announcements = service
    app.state.push_hub = hub
    app.include_router(announcements_public, prefix=BASE)
    app.include_router(announcements_push, prefix=BASE)
    return app
