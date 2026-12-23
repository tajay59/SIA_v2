"""Account events of the suite's sign-in service (`AUTH_MODE=suite`).

    python -m identity_svc.account_events

Reads that service's audit topic (`ACCOUNT_EVENTS_TOPIC`, default `audit`) and has `AccountSync` look at the
person each relevant event is about. An event is only a hint: the topic is keyed by who acted, so two events about
one person can arrive in either order. What it says about roles or status is not read.

This is not one of our topics, so it does not go through `IdempotentConsumer`:

- The envelope is another one: `{event_id, type: "audit.recorded", data: {action, target, ...}}`.
- Nothing is published for it. That consumer copies a message it cannot handle to `<topic>.retry` or `.dlq`; here
  that would copy other people's personal data, to topics this account may not write.
- No Redis and no list of processed ids: `AccountSync` changes only what is out of line, so a repeat does nothing.

Order of work: one record at a time, its offset committed when it is dealt with.

- Not JSON, another shape, another action, nobody we know: committed and passed over.
- The sign-in service or the database does not answer: the consumer goes back to that record and polls it again,
  after 1, 2, 4 ... 30 seconds, for as long as it takes. Polling again (instead of waiting inside the handler)
  keeps it a live member of its group.
- Anything else goes wrong with one record: after `MAX_ATTEMPTS` it is passed over with an error in the log, so
  one person's entry cannot stop everybody else's events. The reconcile job looks at that entry later.

Offsets: a new group starts at the oldest record kept. Every record only makes us ask for the present state, so
old ones are harmless, and the same setting applies when the committed offset has expired after a long stop:
"latest" would then skip what is still there. What the topic no longer holds, `account_sync.reconcile` covers.

Logged of an event: its id and its action, both only when they look like one. Never the person, never an
exception's text.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pymongo.errors import PyMongoError, WriteError

from .account_sync import AccountSync, account_sync_from_env, is_account_id
from .suite_api import SuiteUnavailable

log = logging.getLogger("identity.account_events")

DEFAULT_TOPIC = "audit"
# Not `identity`: that group reads another topic, and one group with two subscriptions keeps rebalancing. The
# prefix is the one the service's group permission covers.
GROUP = "identity-account-events"
EVENT_TYPE = "audit.recorded"
ACCESS_CHANGED = "user.access"
ACTIONS = frozenset({"user.approve", "user.reject", "user.disable", "user.enable", ACCESS_CHANGED})
MAX_ATTEMPTS = 5
MAX_BACKOFF_SECONDS = 30.0


@dataclass(frozen=True)
class Hint:
    event_id: str  # "-" when the event has none that looks like an id
    action: str
    target: str


def parse(value: bytes | None) -> Hint | None:
    """The hint in a record, or None when there is nothing in it for us."""
    try:
        event = json.loads(value or b"")
    except (ValueError, RecursionError):
        return None
    if not isinstance(event, dict) or event.get("type") != EVENT_TYPE or not isinstance(event.get("data"), dict):
        return None
    action, target = event["data"].get("action"), event["data"].get("target")
    if not isinstance(action, str) or action not in ACTIONS or not is_account_id(target):
        return None
    event_id = event.get("event_id")
    return Hint(event_id if is_account_id(event_id) else "-", action, target)


async def apply(sync: AccountSync, hint: Hint) -> None:
    state = await sync.check(hint.target)
    if state == "active" and hint.action == ACCESS_CHANGED:
        # Refresh rather than sign out: the refreshed token has the new roles and organisation, `_refresh` copies
        # them to the entry, and the person keeps their work. If the change took this application away from them,
        # the sign-in service refuses the refresh and the session ends there and then.
        await sync.sessions.expire_access(hint.target)
    if state is not None:
        log.info("account event handled", extra={"eventId": hint.event_id, "action": hint.action})


def _nothing_answers(exc: Exception) -> bool:
    """The trouble is with a service, not with this record. A refused write is about the one entry."""
    return isinstance(exc, SuiteUnavailable) or (isinstance(exc, PyMongoError) and not isinstance(exc, WriteError))


async def consume_events(
    kafka: Any,
    sync: AccountSync,
    stop: asyncio.Event,
    *,
    pause: Callable[[float], Awaitable[None]] | None = None,
) -> None:
    """Handle records from a started aiokafka consumer until `stop` is set."""
    from aiokafka.errors import KafkaError

    async def wait_or_stop(seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=seconds)

    wait = pause or wait_or_stop
    outage = 0  # tries in a row that found a service not answering
    attempts: dict[tuple[Any, int], int] = {}  # per record: other failures
    while not stop.is_set():
        batches = await kafka.getmany(timeout_ms=1000, max_records=1)
        for tp, records in batches.items():
            for record in records:
                hint = parse(record.value)
                if hint is not None:
                    try:
                        await apply(sync, hint)
                    except Exception as exc:
                        about = {"eventId": hint.event_id, "action": hint.action, "error": type(exc).__name__}
                        at = (tp, record.offset)
                        waiting = _nothing_answers(exc)
                        if waiting:
                            tries = outage = outage + 1
                        else:
                            tries = attempts[at] = attempts.get(at, 0) + 1
                        if waiting or tries < MAX_ATTEMPTS:
                            log.warning("account event not handled yet", extra={**about, "attempt": tries})
                            # Not assigned to us any more: whoever has the partition now reads the record again.
                            with contextlib.suppress(KafkaError):
                                kafka.seek(tp, record.offset)
                            await wait(min(MAX_BACKOFF_SECONDS, 2.0 ** min(tries - 1, 10)))
                            continue
                        log.error("account event passed over", extra=about)
                    else:
                        outage = 0
                    attempts.pop((tp, record.offset), None)
                try:
                    await kafka.commit({tp: record.offset + 1})
                except KafkaError as exc:
                    # The group rebalanced, or the broker is away. The record may come again, which is harmless.
                    log.warning("offset not committed: %s", type(exc).__name__)


async def main() -> None:
    from aiokafka import AIOKafkaConsumer
    from pymongo import AsyncMongoClient

    from cimh_common.consume_loop import group_ids, kafka_security
    from cimh_common.logging import configure_logging
    from cimh_common.schema_step import check_at_start
    from cimh_common.settings import env_secret

    configure_logging("identity-account-events", os.environ.get("LOG_LEVEL", "INFO"))
    db: Any = AsyncMongoClient(env_secret("MONGO_URL"), tz_aware=True)[os.environ.get("MONGO_DB", "inventory")]
    sync = account_sync_from_env(db)
    if sync is None:
        raise RuntimeError("needs AUTH_MODE=suite, SUITE_API_URL, SERVICE_TOKEN_URL and SERVICE_SECRET_FILE")
    await check_at_start(db, "identity")  # MONGO_SCHEMA=external: refuse to start on a mismatch
    group, _ = group_ids(GROUP, os.environ.get("KAFKA_GROUP_PREFIX", ""))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    kafka = AIOKafkaConsumer(
        os.environ.get("ACCOUNT_EVENTS_TOPIC") or DEFAULT_TOPIC,
        bootstrap_servers=os.environ["KAFKA_BOOTSTRAP"],
        group_id=group,
        client_id=f"{group}-consumer",
        enable_auto_commit=False,
        auto_offset_reset="earliest",
        **kafka_security(dict(os.environ)),
    )
    try:
        await kafka.start()
        await consume_events(kafka, sync, stop)
    finally:
        await kafka.stop()


if __name__ == "__main__":
    asyncio.run(main())
