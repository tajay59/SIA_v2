"""What document-svc needs in the database when it keeps files there (`FILE_STORE=gridfs`), for the schema step
(`cimh_common.schema_step`): the `files_meta` records and the protected GridFS bucket. `GridFileStore.ensure`
builds the same at start in `self` mode, so there is one list."""

from __future__ import annotations

from typing import Any

from cimh_common.blobs import ensure_bucket_indexes
from cimh_common.schema_step import ServiceSchema
from cimh_common.validation import apply_validators

from .schemas import SCHEMAS


async def ensure_files(db: Any) -> None:
    await apply_validators(db, SCHEMAS)
    await db["files_meta"].create_index("id", unique=True)
    await db["files_meta"].create_index("requestId")
    await ensure_bucket_indexes(db, "protected")


SCHEMA = ServiceSchema("document", ensure_files)
