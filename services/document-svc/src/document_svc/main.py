"""document-svc app factory. Run: gunicorn 'document_svc.main:build_app()' -k uvicorn.workers.UvicornWorker"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from cimh_common.app import create_app
from cimh_common.auth import CachedDirectory, Directory, TokenVerifier, build_verifier
from cimh_common.blobs import GRIDFS, file_store_mode, mongo_db
from cimh_common.clients import tokens_from_env
from cimh_common.redis_client import redis_client

from .api import router
from .clients import HttpOrders, KafkaPublisher, Orders, Publisher
from .config import Settings
from .files import ClamdScanner, FileStore, GridFileStore, NoScanner, Scanner, open_file_store
from .service import DocumentService

BASE = "/api/documents/v1"


def build_app(
    settings: Settings | None = None,
    *,
    redis: Any = None,
    token_verifier: TokenVerifier | None = None,
    orders: Orders | None = None,
    directory: Directory | None = None,
    publisher: Publisher | None = None,
    scanner: Scanner | None = None,
    files: FileStore | GridFileStore | None = None,
    configure_logs: bool = True,
) -> FastAPI:
    s = settings or Settings.from_env()
    if token_verifier is None:
        if not (s.jwks_url and s.redis_url):
            raise RuntimeError("JWKS_URL and REDIS_URL are required")

        redis = redis or redis_client(s.redis_url)
        token_verifier = build_verifier(s.jwks_url, issuer=s.issuer, redis=redis)
    if orders is None:
        tokens = tokens_from_env("document")
        if not (s.identity_url and s.order_url and tokens):
            raise RuntimeError("IDENTITY_URL, ORDER_URL, SERVICE_TOKEN_URL and SERVICE_SECRET are required")
        http_orders = HttpOrders(identity_url=s.identity_url, order_url=s.order_url, tokens=tokens)
        orders = http_orders
        if directory is None:
            directory = CachedDirectory(http_orders.account)
    kafka: KafkaPublisher | None = None
    if publisher is None:
        if not s.kafka_bootstrap:
            raise RuntimeError("KAFKA_BOOTSTRAP is required (document.events)")
        from cimh_common.consume_loop import kafka_security, producer_options

        idempotent = producer_options(os.environ, idempotent=True)["enable_idempotence"]
        kafka = KafkaPublisher(s.kafka_bootstrap, kafka_security(dict(os.environ)), idempotent=idempotent)
        publisher = kafka
    if scanner is None:
        scanner = ClamdScanner(s.clamd_host, s.clamd_port) if s.scan_enabled else NoScanner()

    if files is None:
        db = mongo_db(s.mongo_url, s.db_name) if file_store_mode(s.file_store) == GRIDFS else None
        files = open_file_store(s.file_store, root=s.data_dir, db=db)
    store = files

    app = create_app(
        "document-svc",
        version=os.environ.get("APP_VERSION", "0.1.0"),
        token_verifier=token_verifier,
        directory=directory,
        readiness_checks={("files" if store.streams else "volume"): store.ready, "scanner": scanner.ready},
        configure_logs=configure_logs,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> Any:
        await store.ensure()
        if kafka is not None:
            await kafka.start()
        try:
            yield
        finally:
            if kafka is not None:
                await kafka.stop()

    app.router.lifespan_context = lifespan
    app.state.settings = s
    app.state.documents = DocumentService(files, orders, publisher, scanner, max_bytes=s.max_bytes)
    app.state.documents.on_event = app.state.metrics.security_event
    app.include_router(router, prefix=BASE)
    return app
