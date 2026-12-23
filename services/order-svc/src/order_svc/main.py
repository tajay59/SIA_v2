"""order-svc app factory. Run: gunicorn 'order_svc.main:build_app()' -k uvicorn.workers.UvicornWorker"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from cimh_common.app import create_app
from cimh_common.auth import CachedDirectory, Directory, TokenVerifier, build_verifier
from cimh_common.clients import tokens_from_env
from cimh_common.outbox import outbox_backlog_hook
from cimh_common.redis_client import redis_client
from cimh_common.schema_step import check_at_start
from cimh_common.shared_state import idempotency_store

from . import upgrade
from .api import router
from .clients import Deps, HttpDeps
from .config import Settings
from .service import OrderService
from .store import Store

BASE = "/api/orders/v1"


def build_app(
    settings: Settings | None = None,
    *,
    db: Any = None,
    redis: Any = None,
    token_verifier: TokenVerifier | None = None,
    deps: Deps | None = None,
    directory: Directory | None = None,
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
            raise RuntimeError("REDIS_URL is required (idempotency keys, revocation)")

        redis = redis_client(s.redis_url)
    if token_verifier is None:
        if not s.jwks_url:
            raise RuntimeError("JWKS_URL is required")
        token_verifier = build_verifier(s.jwks_url, issuer=s.issuer, redis=redis)
    if deps is None:
        tokens = tokens_from_env("order")
        if not (s.catalog_url and s.identity_url and s.inventory_url and tokens):
            raise RuntimeError(
                "CATALOG_URL, INVENTORY_URL, IDENTITY_URL, SERVICE_TOKEN_URL and SERVICE_SECRET are required"
            )
        deps = HttpDeps(
            identity_url=s.identity_url,
            catalog_url=s.catalog_url,
            inventory_url=s.inventory_url,
            tokens=tokens,
        )

    store = Store(db)

    async def mongo_ok() -> bool:
        res = await db.command("ping")
        return bool(res.get("ok"))

    async def redis_ok() -> bool:
        return bool(await redis.ping())

    app = create_app(
        "order-svc",
        version=os.environ.get("APP_VERSION", "0.1.0"),
        token_verifier=token_verifier,
        # Who the caller is (email): names in the audit trail, and the rule that CIMH accounts cannot request.
        directory=directory or CachedDirectory(deps.account),
        readiness_checks={"mongo": mongo_ok, "redis": redis_ok},
        configure_logs=configure_logs,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> Any:
        # MONGO_SCHEMA=external: the schema step has built the schema and run the upgrades (dbschema.py);
        # this process checks and changes nothing. `customer_names` below runs in both modes (it needs identity).
        external = await check_at_start(db, "order")
        if not external:
            await store.ensure_indexes()
            await upgrade.view_and_sign(store.orders)  # idempotent one-off (2026-11-17); remove after cut-over
            await upgrade.shipments(store.orders)  # idempotent one-off (2026-11-19); remove after cut-over
        # idempotent one-off (2026-11-20); remove after cut-over. In the background: it asks identity once per
        # customer, and requests whose organisation has no name are asked again at every start, which held start-up
        # past gunicorn's boot timeout on the dev stack (hundreds of test accounts; the worker was killed).
        names = asyncio.create_task(upgrade.customer_names(store.orders, deps))
        late: list[asyncio.Task[Any]] = [names]
        if not external:
            late.append(asyncio.create_task(upgrade.name_keys(store.orders)))  # one-off (2026-11-23), background
            late.append(asyncio.create_task(upgrade.invoices(store.orders)))  # one-off (2026-11-24), background
        yield
        for task in late:
            task.cancel()

    app.router.lifespan_context = lifespan
    app.state.metrics.scrape_hooks.append(outbox_backlog_hook(app.state.metrics, {"orders": db["orders"]}))
    app.state.settings = s
    app.state.orders = OrderService(store, deps, quote_valid_days=s.quote_valid_days)
    # Redis ACL: order owns ord:*. With SHARED_STATE=mongo the keys are in `idempotency_order` instead.
    app.state.idempotency = idempotency_store("order", redis=redis, db=db, prefix="ord:idem")
    app.include_router(router, prefix=BASE)
    return app
