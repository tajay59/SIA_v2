"""`$jsonSchema` validators for identity-svc's collections (BSD §5, §7); applied at start-up."""

from cimh_common.shared_state import LOCK_SCHEMA, locks_collection
from cimh_common.validation import ARRAY, BOOL, DATE, ID, INT, OBJECT, STRING, VERSION, document, enum, nullable

ROLES = enum("admin", "staff", "user")
STATUSES = enum("PENDING_VERIFICATION", "PENDING_APPROVAL", "ACTIVE", "REJECTED", "SUSPENDED", "EXPIRED")

SCHEMAS = {
    "accounts": document(
        {
            "id": ID,
            "email": STRING,
            "firstname": STRING,
            "lastname": STRING,
            "role": ROLES,
            "status": STATUSES,
            "isCimh": BOOL,
            "statusHistory": ARRAY,
            "outbox": ARRAY,
            "createdAt": DATE,
            "updatedAt": DATE,
            "version": VERSION,
        },
        # passwordHash is removed when an account is erased (BSD §8), so it is typed, not required.
        {
            "organisationId": nullable(STRING),
            "organisationText": nullable(STRING),
            "mfa": OBJECT,
            "passwordHash": STRING,
        },
    ),
    # Email codes (hash + sealed copy; never the plain code). TTL index on expireAt.
    "temp": document(
        {
            "id": ID,
            "kind": STRING,
            "accountId": ID,
            "codeHash": STRING,
            "attempts": INT,
            "createdAt": DATE,
            "expireAt": DATE,
        }
    ),
    "organisations": document(
        {
            "id": ID,
            "name": STRING,
            "nameKey": STRING,
            "country": STRING,
            "active": BOOL,
            "aliases": ARRAY,
            "emailDomains": ARRAY,
            "createdAt": DATE,
            "updatedAt": DATE,
            "version": VERSION,
        },
        {"type": nullable(STRING), "mergedInto": nullable(STRING)},
    ),
    "auditlog": document({"id": ID, "action": STRING, "actor": OBJECT, "entity": OBJECT, "at": DATE}),
    # The session service (AUTH_MODE=suite): one document per signed-in browser. `handleHash` is the SHA-256 of
    # the cookie's value (the value itself is never stored); `tokens` is the sign-in service's access and
    # refresh token, sealed with the data key. TTL index on expiresAt. `lease` = who is refreshing it now.
    "sessions": document(
        {
            "id": ID,
            "handleHash": ID,
            "sub": ID,
            "sid": ID,
            "app": enum("shop", "sia"),
            "kind": enum("web", "mobile"),
            "tokens": ID,
            "accessExp": DATE,
            "createdAt": DATE,
            "updatedAt": DATE,
            "expiresAt": DATE,
            "version": VERSION,
        },
        {"roles": ARRAY, "orgId": nullable(STRING), "lease": nullable(OBJECT)},
    ),
    # A sign-in under way: `_id` is the SHA-256 of the `state` sent to the sign-in service; the PKCE verifier
    # is sealed, the nonce and the browser's binder are kept as hashes. Used once. TTL index on expiresAt.
    "signin_states": document(
        {
            "_id": ID,
            "app": enum("shop", "sia"),
            "binderHash": ID,
            "nonceHash": ID,
            "verifier": ID,
            "returnTo": STRING,
            "createdAt": DATE,
            "expiresAt": DATE,
        },
        {"mobile": OBJECT},  # a sign-in SIA Mobile started: its PKCE challenge and its own state
    ),
    # SIA Mobile's one-time codes: `_id` is the SHA-256 of the code, `handleHash` the session it is for. Used
    # once, within 60 seconds. TTL index on expiresAt.
    "mobile_codes": document(
        {"_id": ID, "challenge": ID, "handleHash": ID, "createdAt": DATE, "expiresAt": DATE},
    ),
    # Shared state of every replica (py-common `shared_state`); written only with SHARED_STATE=mongo.
    locks_collection("identity"): LOCK_SCHEMA,
}
