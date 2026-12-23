# ADR-0018: Production on two hosts with the suite's shared database, broker and mail service

- Status: Accepted (2026-12-23); built, not deployed
- Related: TAD §3.1, §5.3, §6.5, §6.6, §9, INFRASTRUCTURE §15, ADR-0004, ADR-0005, ADR-0008, ADR-0013, ADR-0017

## Context
ADR-0013 put everything on one host and said that going beyond it needs a new ADR. CIMH now runs shared infrastructure for all its applications: a MongoDB replica set, a message broker, a mail service and a load balancer in front of two application hosts. Running a second database cluster, a second broker and a second mail path only for this platform would double the work of looking after them.

## Options
1. **Keep the stand-alone stack** (ADR-0013): independent, but one host remains a single point of failure, and everything is run twice.
2. **Use the shared infrastructure**, with a setting for each part that differs, so that the stand-alone stack still works for development, CI and the staging demo.
3. **Rewrite for the shared infrastructure only**: less code, but nothing could be tested without the suite.

## Decision
Option 2.

- **Two hosts, host 1 and host 2,** run the gateway and the services. The background processes run on host 1 only.
- **Database:** the shared replica set, in the platform's own `inventory` database. A separate schema step holds the schema rights; services hold data rights only (`MONGO_SCHEMA=external`).
- **Broker:** one shared broker with one copy of each topic, the platform's own users and a prefix on its consumer groups.
- **State both hosts must agree on:** idempotency keys and leader locks in MongoDB (`SHARED_STATE=mongo`). The Redis on each host holds caches and rate limits only.
- **Files:** GridFS in the shared database (`FILE_STORE=gridfs`), so both hosts serve every file. This replaces ADR-0008 in production.
- **Mail:** notification-svc decides who gets which mail and sends an event; the suite's mail service renders and sends it (`NOTIFY_MODE=suite`).

## Consequences
- One host can be lost or updated while the other serves. While host 1 is down, events, emails, PDFs and image processing wait, and uploads are refused, because the virus scanner runs there.
- One database backup covers data and files. The database grows by the size of the files.
- With one broker and one copy, a lost broker disk loses the events that were not consumed yet. Requests, stock and documents are in the database and are not affected.
- The platform depends on infrastructure that others also use: versions, restarts and quotas have to be agreed.
- `compose.prod.yml` and the two Pis (ADR-0004, ADR-0013) stay in the repository as the stand-alone set-up.
