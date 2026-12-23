"""inventory-svc app factory. Run: gunicorn 'inventory_svc.main:build_app()' -k uvicorn.workers.UvicornWorker"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from cimh_common.app import create_app
from cimh_common.auth import TokenVerifier, build_verifier
from cimh_common.clients import tokens_from_env
from cimh_common.outbox import outbox_backlog_hook
from cimh_common.redis_client import redis_client
from cimh_common.schema_step import check_at_start
from cimh_common.shared_state import idempotency_store

from .api import router
from .config import Settings
from .documents import DocumentLabels, LabelPdfs
from .places import CatalogPlaces, Places
from .service import InventoryService
from .store import Store

BASE = "/api/inventory/v1"


def build_app(
    settings: Settings | None = None,
    *,
    db: Any = None,
    redis: Any = None,
    token_verifier: TokenVerifier | None = None,
    places: Places | None = None,
    label_pdfs: LabelPdfs | None = None,
    configure_logs: bool = True,
) -> FastAPI:
    s = settings or Settings.from_env()
    if db is None:
        from pymongo import AsyncMongoClient

        if not s.mongo_url:
            raise RuntimeError("MONGO_URL is required")
        db = AsyncMongoClient(s.mongo_url, tz_aware=True)[s.db_name]
    if redis is None:
        if not s.redis_url:
            raise RuntimeError("REDIS_URL is required (idempotency keys, place cache)")

        redis = redis_client(s.redis_url)
    if token_verifier is None:
        if not s.jwks_url:
            raise RuntimeError("JWKS_URL is required")
        token_verifier = build_verifier(s.jwks_url, issuer=s.issuer, redis=redis)
    tokens = tokens_from_env("inventory") if places is None or label_pdfs is None else None  # one for both
    if places is None:
        if not (s.catalog_url and tokens):
            raise RuntimeError("CATALOG_URL, SERVICE_TOKEN_URL and SERVICE_SECRET are required (places)")
        places = CatalogPlaces(s.catalog_url, tokens)
    if label_pdfs is None and s.document_url and tokens:
        label_pdfs = DocumentLabels(s.document_url, tokens)

    store = Store(db)

    async def mongo_ok() -> bool:
        res = await db.command("ping")
        return bool(res.get("ok"))

    async def redis_ok() -> bool:
        return bool(await redis.ping())

    app = create_app(
        "inventory-svc",
        version=os.environ.get("APP_VERSION", "0.1.0"),
        token_verifier=token_verifier,
        readiness_checks={"mongo": mongo_ok, "redis": redis_ok},
        configure_logs=configure_logs,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> Any:
        if not await check_at_start(db, "inventory"):  # MONGO_SCHEMA=external: check, change nothing
            await store.ensure_indexes()
        yield

    app.router.lifespan_context = lifespan
    app.state.metrics.scrape_hooks.append(outbox_backlog_hook(app.state.metrics, {"stock": db["stock"]}))
    app.state.settings = s
    app.state.inventory = InventoryService(
        store, places, redis, cache_seconds=s.place_cache_seconds, label_pdfs=label_pdfs
    )
    # Redis ACL: inventory owns inv:*. With SHARED_STATE=mongo the keys are in `idempotency_inventory` instead.
    app.state.idempotency = idempotency_store("inventory", redis=redis, db=db, prefix="inv:idem")
    app.include_router(router, prefix=BASE)
    return app
