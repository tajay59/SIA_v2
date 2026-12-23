"""`$jsonSchema` validator for document-svc's one collection, `files_meta` (used with `FILE_STORE=gridfs` only):
one document per stored file, with the fields the metadata sidecar holds on the file volume. Applied at start-up.
"""

from cimh_common.validation import BOOL, COUNT, ID, OBJECT, STRING, document, nullable

SCHEMAS = {
    "files_meta": document(
        {"id": ID, "kind": STRING, "name": STRING, "mime": STRING, "size": COUNT, "sha256": STRING, "generated": BOOL},
        {
            "requestId": nullable(STRING),  # null for unit-label batches
            "uploadedBy": nullable(OBJECT),
            "uploadedAt": nullable(STRING),  # ISO 8601 text, as in the sidecars and the API answers
            "deleted": BOOL,
            "replaced": BOOL,
            "voided": BOOL,
        },
    ),
}
