"""media-worker: `media.jobs` (image.process) -> WebP files in the file store -> `media.results` (image.processed).

    python -m media_worker.worker

Layout (BSD §2): originals wait in `<MEDIA_ROOT>/incoming/`; results go to
`<MEDIA_ROOT>/public/products/<productId>/<fileId>[@800|@320].webp`, served by nginx at `/media/products/…`;
announcement pictures and backgrounds (`target: announcement`, 2026-11-26) go to
`<MEDIA_ROOT>/public/announcements/<fileId>[@800|@320].webp`, served at `/media/announcements/…`.
The file id is derived from the job id, so a redelivered job writes the same files and reports the same
result (catalog-svc attaches each fileId once). The original is deleted after the result is published.

`FILE_STORE=gridfs` keeps the same files in MongoDB (needs MONGO_URL): originals in the incoming bucket, results in
the public bucket under the same names (`products/<productId>/<fileId>.webp`, `announcements/<fileId>.webp`);
catalog-svc serves them at the same `/media/…` addresses.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import signal
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from cimh_common.blobs import (
    GRIDFS,
    BlobStore,
    LocalBlobs,
    ensure_bucket_indexes,
    file_store_mode,
    mongo_db,
    open_blobs,
)
from cimh_common.outbox import EventEnvelope, new_event
from cimh_common.redis_client import redis_client
from cimh_common.schema_step import schema_mode
from cimh_common.settings import read_secret

from .imaging import BackgroundRemover, ImageRejected, render, size_of

log = logging.getLogger("media.worker")
JOBS_TOPIC = "media.jobs"
RESULTS_TOPIC = "media.results"
SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
SAFE_SOURCE = re.compile(r"^incoming/[A-Za-z0-9_-]{8,64}\.(jpg|png|webp)$")


class Producer(Protocol):
    async def send_and_wait(self, topic: str, value: bytes, key: bytes | None = None) -> Any: ...


@dataclass(frozen=True)
class Settings:
    media_root: Path
    url_prefix: str = "/media/products/"
    announcement_url_prefix: str = "/media/announcements/"
    file_store: str = "local"  # or gridfs (MongoDB; then mongo_url is required)
    mongo_url: str | None = None
    db_name: str = "inventory"

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            media_root=Path(os.environ.get("MEDIA_ROOT", "/srv/sia-data")),
            url_prefix=os.environ.get("MEDIA_URL_PREFIX", "/media/products/"),
            announcement_url_prefix=os.environ.get("ANNOUNCEMENT_MEDIA_URL_PREFIX", "/media/announcements/"),
            file_store=file_store_mode(),
            mongo_url=read_secret("MONGO_URL"),
            db_name=os.environ.get("MONGO_DB", "inventory"),
        )


def file_id_for(job_id: str) -> str:
    return "IMG" + job_id.removeprefix("JOB")


class MediaWorker:
    def __init__(
        self,
        settings: Settings,
        producer: Producer,
        remover: BackgroundRemover | None = None,
        *,
        incoming: BlobStore | None = None,
        public: BlobStore | None = None,
    ) -> None:
        self.s = settings
        self.producer = producer
        self.remover = remover
        # Without stores given: the file volume, as always.
        self.incoming: BlobStore = incoming if incoming is not None else LocalBlobs(settings.media_root / "incoming")
        self.public: BlobStore = public if public is not None else LocalBlobs(settings.media_root / "public")

    async def _publish(self, event: EventEnvelope, payload: dict[str, Any]) -> None:
        result = new_event(
            "image.processed", payload, correlation_id=event.correlationId or event.eventId, actor_id=event.actorId
        )
        # .envelope(): the published message is the plain envelope (no outbox bookkeeping fields such as
        # `attempts`), exactly what consumers validate with EventEnvelope (extra fields are refused).
        key = payload.get("productId") or payload["jobId"]
        body = result.envelope().model_dump_json().encode()
        await self.producer.send_and_wait(RESULTS_TOPIC, body, key=str(key).encode())

    async def handle(self, event: EventEnvelope) -> None:
        if event.type != "image.process":
            return
        p = event.payload
        job_id, product_id, source = p.get("jobId"), p.get("productId"), p.get("sourcePath")
        target = p.get("target", "product")
        if target not in ("product", "announcement"):
            raise ValueError(f"image.process {event.eventId}: unknown target")  # -> DLQ
        if not (isinstance(job_id, str) and SAFE_ID.match(job_id)) or (
            target == "product" and not (isinstance(product_id, str) and SAFE_ID.match(product_id))
        ):
            raise ValueError(f"image.process {event.eventId}: bad jobId/productId")  # -> DLQ
        base: dict[str, Any] = (
            {"jobId": job_id, "productId": product_id}
            if target == "product"
            else {"jobId": job_id, "target": "announcement"}
        )
        if not (isinstance(source, str) and SAFE_SOURCE.match(source)):
            # Never follow a path that isn't a plain file name in incoming/ (no traversal, no other folders).
            await self._publish(event, {**base, "ok": False, "error": "invalid source path"})
            return
        src = source.removeprefix("incoming/")
        file_id = file_id_for(job_id)
        if target == "product":
            folder = f"products/{product_id}"
            url = f"{self.s.url_prefix}{product_id}/{file_id}.webp"
        else:
            folder = "announcements"
            url = f"{self.s.announcement_url_prefix}{file_id}.webp"
        main = f"{folder}/{file_id}.webp"

        original = await self.incoming.read(src)
        if original is None:
            done_before = await self.public.read(main)
            if done_before is not None:  # redelivery after success: report the same result again
                w, h = size_of(done_before)
                await self._publish(event, {**base, "ok": True, "fileId": file_id, "url": url, "w": w, "h": h})
            else:
                await self._publish(event, {**base, "ok": False, "error": "source file missing"})
            return

        wants_bg = bool(p.get("removeBackground"))
        if wants_bg and self.remover is None:
            log.warning("background removal requested but not available here", extra={"jobId": job_id})
        try:
            # Pillow work is CPU-bound: keep the event loop (and the Kafka heartbeat) free.
            done = await asyncio.to_thread(render, original, remove_background=wants_bg, remover=self.remover)
        except ImageRejected as exc:
            await self._publish(event, {**base, "ok": False, "error": f"not a usable image: {exc}"})
            await self.incoming.delete(src)
            return
        # Smaller sizes first, the main file last: a redelivery that finds the main file finds them all.
        for suffix in sorted(done.files, reverse=True):
            name = f"{folder}/{file_id}{suffix}.webp"
            await self.public.put(name, done.files[suffix], content_type="image/webp")
        await self._publish(
            event, {**base, "ok": True, "fileId": file_id, "url": url, "w": done.width, "h": done.height}
        )
        await self.incoming.delete(src)


async def main() -> None:
    from aiokafka import AIOKafkaProducer

    from cimh_common.consume_loop import kafka_security, producer_options, run_service_consumer
    from cimh_common.consumer import IdempotentConsumer
    from cimh_common.logging import configure_logging
    from cimh_common.settings import env_secret

    from .imaging import rembg_remover

    configure_logging("media-worker", os.environ.get("LOG_LEVEL", "INFO"))
    redis: Any = redis_client(env_secret("REDIS_URL"))
    security = kafka_security(dict(os.environ))
    bootstrap = os.environ["KAFKA_BOOTSTRAP"]
    producer = AIOKafkaProducer(
        bootstrap_servers=bootstrap, **producer_options(os.environ, idempotent=False), **security
    )
    await producer.start()
    remover = rembg_remover() if os.environ.get("REMBG_ENABLED", "false").lower() == "true" else None
    log.info("media-worker ready", extra={"backgroundRemoval": remover is not None})
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    s = Settings.from_env()
    if file_store_mode(s.file_store) == GRIDFS:
        db = mongo_db(s.mongo_url, s.db_name)
        if schema_mode() == "self":  # external: catalog's schema step makes both buckets
            await ensure_bucket_indexes(db, "public")
        worker = MediaWorker(
            s,
            producer,
            remover,
            incoming=open_blobs(GRIDFS, "incoming", db=db),
            public=open_blobs(GRIDFS, "public", db=db),
        )
    else:
        worker = MediaWorker(s, producer, remover)
    handler = IdempotentConsumer("media", worker.handle, redis, producer)
    try:
        await run_service_consumer(
            group="media", topics=[JOBS_TOPIC], handler=handler, bootstrap=bootstrap, security=security, stop=stop
        )
    finally:
        await producer.stop()


if __name__ == "__main__":
    asyncio.run(main())
