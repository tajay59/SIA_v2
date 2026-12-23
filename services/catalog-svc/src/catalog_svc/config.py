"""catalog-svc settings from the environment. Secrets come from `*_FILE` (Docker secrets)."""

from __future__ import annotations

import os
from dataclasses import dataclass

from cimh_common.blobs import file_store_mode
from cimh_common.settings import read_secret


@dataclass(frozen=True)
class Settings:
    mongo_url: str | None = None
    redis_url: str | None = None
    db_name: str = "inventory"
    jwks_url: str | None = None
    issuer: str = "https://identity.cimh.internal"
    # identity-svc internal API: checks that email-list members are staff/admin accounts.
    identity_url: str | None = None
    service_secret: str | None = None
    # Files volume (INFRASTRUCTURE §5): originals wait in incoming/, media-worker writes products/.
    media_root: str = "/srv/sia-data"
    # `local` = that volume (default); `gridfs` = MongoDB GridFS buckets, and this service serves `/media/` itself.
    file_store: str = "local"
    media_url_prefix: str = "/media/products/"
    max_image_bytes: int = 20 * 1024 * 1024
    max_images_per_upload: int = 10
    # catalog-push (announcement sockets): cap per worker, reconcile tick, allowed browser origins (comma list;
    # empty = the Origin must match the Host the request came in on).
    push_max_sockets: int = 5000
    push_reconcile_seconds: float = 30.0
    push_origins: tuple[str, ...] = ()

    @classmethod
    def from_env(cls) -> Settings:
        env = os.environ.get
        return cls(
            mongo_url=read_secret("MONGO_URL"),
            redis_url=read_secret("REDIS_URL"),
            db_name=env("MONGO_DB", cls.db_name),
            jwks_url=env("JWKS_URL"),  # one URL, or several with commas: first that answers
            issuer=env("JWT_ISSUER", cls.issuer),
            identity_url=env("IDENTITY_URL"),
            service_secret=read_secret("SERVICE_SECRET"),
            media_root=env("MEDIA_ROOT", cls.media_root),
            file_store=file_store_mode(),
            media_url_prefix=env("MEDIA_URL_PREFIX", cls.media_url_prefix),
            push_max_sockets=int(env("PUSH_MAX_SOCKETS", str(cls.push_max_sockets))),
            push_reconcile_seconds=float(env("PUSH_RECONCILE_SECONDS", str(cls.push_reconcile_seconds))),
            push_origins=tuple(o.strip().rstrip("/") for o in env("PUSH_ORIGINS", "").split(",") if o.strip()),
        )
