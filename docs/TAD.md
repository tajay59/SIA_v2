# Technical Architecture Document (TAD): CIMH Stores Platform v2

| | |
|---|---|
| **Document status** | DRAFT |
| **Document owner** | T. Edwards |
| **Related documents** | [PRD](PRD.md) · [TRD](TRD.md) · BSD (planned) · API Spec (planned) · [Documentation Index](DOCUMENTATION_INDEX.md) |
| **Last updated** | 2026-12-23 |

---

## 1. Introduction

### 1.1 Purpose
This document explains **how the CIMH Stores Platform v2 is built**: what the parts are, how they connect, and why it was designed that way. It turns the [PRD](PRD.md) requirements and the [TRD](TRD.md) technology choices into a concrete design.

### 1.2 Scope
- **In scope:** SHOP (customer web store), SIA (staff web app), SIA Mobile (Android), the backend microservices, messaging, data storage, files, the edge layer, deployment and operations.
- **Out of scope:** field-level schemas (in the BSD), endpoint contracts (in the API Specification), visual design (in the Design Brief).

### 1.3 Architectural drivers
| Driver | Source | Effect on the architecture |
|---|---|---|
| Up to 1M registered users, about 1,000 requests/s at peak | PRD §2, TRD §2 | Services that hold no state and can be scaled out; pooled connections; indexed queries; cursor paging |
| Security flaws in the current system | PRD §3 | Sign-in handled in one place, while every service checks tokens itself; roles and ownership checked everywhere; validated input |
| One account for every CIMH application | Owner decision | In production people sign in through the suite's sign-in service, not through identity-svc (§3.1, §8.1) |
| Request → quote → view and sign workflow (CIMH stock or supplier per line) | PRD O3–O8, O5a | order-svc runs the request status flow; inventory-svc reserves stock inside transactions when the quote is sent |
| Admin approval of accounts | PRD A3 | identity-svc runs the account status flow |
| MongoDB required; existing collection names kept | PRD §4 | One `inventory` database; each collection owned by exactly one service |
| Kafka for communication between services | Decision | Events for everything that "has happened"; HTTP only for queries that need an answer immediately |
| Docker Compose only; local files; nginx edge | TRD §10 | Two physical tiers (main host + Pis); one shared file volume; nginx serves files via `X-Accel-Redirect` |
| Hardware: 1 host (16 cores, 32 GB, 2 GPUs) + 2 Raspberry Pi 5 | TRD §6 | Everything except the MongoDB secondaries runs on the main host; GPUs used for image work |

### 1.4 Architectural principles
1. **Each service owns its data.** Only the owning service reads or writes a collection. Everything else goes through that service's API or events.
2. **Events for facts, HTTP for questions.** Changes of state are published to Kafka. Synchronous HTTP is used only when the caller needs an answer right away.
3. **Services hold no state.** Sessions, locks, rate limits and files live outside the service processes; where exactly depends on the set-up (§3.1). Any replica can serve any request.
4. **Never trust the client.** Every request is authenticated, authorised by role and checked for ownership on the server.
5. **Events can't be lost and can be applied twice safely.** The outbox stores the event in the same write as the change; consumers detect duplicates.
6. **Keep it simple.** No technology that Docker Compose on a few small hosts can't run.

---

## 2. System context

```mermaid
flowchart LR
    Customer([Customer<br/>member-state org staff])
    Staff([CIMH Staff / Admin])
    Warehouse([Warehouse staff<br/>Android device])

    subgraph Platform[CIMH Stores Platform v2]
      SHOP[SHOP web]
      SIA[SIA web]
      MOB[SIA Mobile]
      BE[Backend services]
    end

    Mail[(CIMH mail server)]
    Backup[(Backup store<br/>other CIMH site)]
    Carriers[FedEx / DHL<br/>public tracking pages]

    Customer --> SHOP
    Staff --> SIA
    Warehouse --> MOB
    SHOP --> BE
    SIA --> BE
    MOB --> BE
    BE -->|SMTP/TLS| Mail
    Mail -->|email| Customer
    Mail -->|email| Staff
    BE -->|restic| Backup
    SHOP -. link only .-> Carriers
```

| External actor or system | Interaction |
|---|---|
| Customer (`user`) | Registers, browses, submits requests, reviews and accepts quotes, tracks requests, all through SHOP |
| Staff (`staff`) | Manages products, stock, request desk, quotes, purchasing and shipping through SIA and SIA Mobile |
| Admin (`admin`) | Everything staff can do, plus account approvals, organisations, roles, settings and the audit log |
| Suite's sign-in service | Production only (suite set-up, §3.1): signs people in (OpenID Connect), keeps passwords, second factors, roles and organisations, and gives each service its own token |
| CIMH mail server | All outgoing email (SMTP over TLS). In the suite set-up the suite's mail service sends it |
| Backup store (other CIMH site) | Encrypted nightly backups (restic) |
| FedEx / DHL | **No integration.** SHOP links to their public tracking pages using the tracking number staff entered |

---

## 3. Container view

```mermaid
flowchart TB
    subgraph Clients
      SHOPW[SHOP SPA<br/>Vue 3 + TS]
      SIAW[SIA SPA<br/>Vue 3 + TS]
      MOB[SIA Mobile<br/>Kotlin/Compose]
    end

    NGX[nginx<br/>TLS · routing · rate limits · static files · X-Accel]

    subgraph Services[Application services: FastAPI]
      ID[identity-svc]
      CAT[catalog-svc]
      INV[inventory-svc]
      ORD[order-svc]
      DOC[document-svc]
      NOT[notification-svc]
      MW[media-worker<br/>GPU]
      REL[outbox relays<br/>one per service]
    end

    subgraph Platform[Platform components]
      K[(Kafka x3<br/>KRaft)]
      SR[Apicurio<br/>schema registry]
      R[(Redis)]
      M[(MongoDB replica set<br/>host + 2 Pis)]
      V[(File volume<br/>/srv/sia-data)]
      P[Prometheus +<br/>Alertmanager]
    end

    SHOPW & SIAW & MOB --> NGX
    NGX --> ID & CAT & INV & ORD & DOC
    ID & CAT & INV & ORD & DOC --> M
    ID & CAT & INV & ORD & DOC & NOT --> R
    REL --> K
    ID & CAT & INV & ORD & DOC & NOT & MW <--> K
    K --- SR
    DOC & MW --> V
    NGX --> V
    NOT -->|SMTP| MAIL[(CIMH mail)]
    P -.scrapes.-> Services & Platform
```

| Container | Technology | Responsibility |
|---|---|---|
| SHOP SPA | Vue 3, TypeScript, Vuetify 4, Pinia, file-based routing, Zod 4 | Customer store |
| SIA SPA | Same stack | Staff and admin app |
| SIA Mobile | Kotlin, Jetpack Compose, Room, WorkManager, CameraX/ML Kit | Scanning on the warehouse floor; offline queue |
| nginx | nginx | TLS, serving both SPAs, routing `/api/*` to services, rate limiting, public images, protected downloads (`X-Accel-Redirect`) |
| identity-svc | FastAPI | Accounts, organisations, login, tokens, approvals, roles, audit log |
| catalog-svc | FastAPI | Products, search, Pro Bono items and limits, reference data (`misc`), product images metadata |
| inventory-svc | FastAPI | Sites, locations, shelves, storage units, stow, pick, relocate, stock levels, reservations, movement history |
| order-svc | FastAPI | Carts, order requests, status flows, quotes (supplier + CIMH), acceptance, purchasing, shipping |
| document-svc | FastAPI | PDF generation (quotes, invoices, commercial invoices), uploads, protected downloads |
| notification-svc | FastAPI (consumers only) + Jinja2 | All email, driven by events |
| media-worker | Python, rembg, onnxruntime-gpu | Background removal, resizing, WebP versions, barcode decoding |
| outbox relay | Python (one small process per service) | Publishes saved events from each service's documents to Kafka |
| Kafka | Apache Kafka (KRaft) ×3 | Event backbone |
| Apicurio | Apicurio Registry | Event schemas and compatibility checks |
| Redis | Redis | Rate limits, processed-event IDs, cache, pub/sub. In the own set-up also token revocation, idempotency keys and leader locks (§3.1) |
| MongoDB | Replica set (primary on host, 2 secondaries on Pis) | All business data (`inventory` database) |
| File volume | Docker volume | PDFs, uploads, product images, QR codes |
| Prometheus + Alertmanager | Prometheus | Metrics, alert rules, email alerts |

### 3.1 Two set-ups
The same code runs in two ways, chosen by settings:

- **Own set-up**: the platform brings everything itself, sign-in included. Development, CI and the staging demo run this way. It is the default of every setting that has one.
- **Suite set-up**: production. CIMH runs several applications on shared infrastructure ("the suite"). The platform uses the suite's sign-in service, database, message broker and mail service, and runs on two hosts behind a load balancer.

**The suite set-up is built but not deployed yet.** No server runs it. Until it is deployed, everything this document says about it describes code that is switched off.

| Concern | Own set-up | Suite set-up | Setting |
|---|---|---|---|
| Sign-in | identity-svc checks passwords and issues the tokens | The suite's sign-in service does both; identity-svc keeps the sessions (§8.1) | `AUTH_MODE` = `own` \| `suite` (**no default**: a service without it does not start) |
| Web apps | Their own sign-in, sign-up and password pages | One button that opens the sign-in service | `VITE_AUTH_MODE` = `own` \| `suite`, at build time |
| SIA Mobile | Email and password in the app | Signs in in the phone's browser | Gradle property `siaAuthMode` = `own` \| `suite`, at build time |
| Way in | nginx edge that ends TLS (`deploy/nginx`) | One plain-HTTP gateway per host behind the load balancer; it checks the session of every API call (`deploy/gateway`) | `GATEWAY_AUTH_MODE` = `own` \| `suite` (no default) |
| Database schema | Each service builds its collections and indexes when it starts | A separate schema step builds them; services only check (§6.5) | `MONGO_SCHEMA` = `self` \| `external` |
| Idempotency keys and leader locks | Redis | MongoDB, because each host has its own Redis | `SHARED_STATE` = `redis` \| `mongo` |
| Files | File volume `/srv/sia-data` | MongoDB GridFS buckets (§6.6) | `FILE_STORE` = `local` \| `gridfs` |
| Events | The platform's own Kafka | One shared broker (§5.3) | `KAFKA_BOOTSTRAP`, `KAFKA_GROUP_PREFIX`, `KAFKA_IDEMPOTENCE`, `KAFKA_SASL_MECHANISM` |
| Email | notification-svc renders and sends (SMTP) | notification-svc decides who gets which mail; the suite's mail service renders and sends (§4.6) | `NOTIFY_MODE` = `smtp` \| `suite` |

Each setting works on its own, so one part can be tried at a time. `NOTIFY_MODE=suite` needs `AUTH_MODE=suite`: the mail service only knows accounts of the sign-in service. In the rest of this document, "own mode" and "suite mode" mean the value of `AUTH_MODE`.

---

## 4. Service catalogue

Each service has the same internal structure:

```
api/          FastAPI routers (HTTP)
domain/       entities, status flows, business rules (no I/O)
repository/   MongoDB access (Beanie/PyMongo Async), the only code that touches collections
events/       producers (outbox), consumers (Kafka), event schemas
jobs/         scheduled jobs (APScheduler, run by the leader replica only)
auth/         shared token-checking library (from packages/)
```

### 4.1 identity-svc
| Aspect | Detail |
|---|---|
| **Responsibilities** (own mode) | Registration, email verification, admin approval, login/logout, token issue/refresh/revoke, password reset, profile, roles, suspension, organisations, audit log |
| **Responsibilities** (suite mode) | **Session service** in front of the sign-in service: starts sign-ins, keeps the sessions, answers the gateway's session check (§8.1). Keeps `accounts` and `organisations` as a **directory** of the people who have signed in or were migrated (addresses, defaults, and a copy of name, email, role and organisation). Passes an admin's decision on a sign-up to the sign-in service. Follows account changes made there. Profile, export, erasure and the audit log stay. It issues no tokens and holds no signing key, password or code |
| **Owns** | `accounts`, `temp`, `organisations`, `auditlog`; for suite mode `sessions`, `signin_states`, `mobile_codes` |
| **Public API** | `/api/identity/v1/*`: auth, accounts, admin/approvals, organisations, audit. Operations that exist in one mode only are marked `x-auth-mode` in the contract and answer 404 in the other |
| **Publishes events** | `identity.user.events`: `user.registered`, `user.verified`, `user.approved`, `user.rejected`, `user.suspended`, `user.reactivated`, `user.role_changed`, `user.profile_updated`, `user.approval_pending`, `user.erasure_requested`, `user.deleted` (purge or admin erasure). In suite mode only `user.suspended`, `user.reactivated`, `user.profile_updated`, `user.erasure_requested` and `user.deleted` |
| **Consumes** | `audit.events` (from all services) → writes to `auditlog`. In suite mode also the sign-in service's own audit topic (process `python -m identity_svc.account_events`): each event about an account makes identity-svc ask the sign-in service for that account's state and act on the answer (table below) |
| **Scheduled jobs** | Expire unverified accounts (24 h); remind admins of approvals pending > 48 h (`user.approval_pending`, once per account); delete `REJECTED`/`EXPIRED` accounts after 90 days in two phases (strip personal data and queue `user.deleted` on the document, then remove it once published). Process `identity-jobs` (`python -m identity_svc.jobs`), one leader via a lock; consumer process `identity-audit-consumer`. In suite mode there are no unverified or waiting accounts here; the job instead asks the sign-in service about a few directory entries per run (each about once a day), because no event says that an account was removed, and purges entries whose account has been gone for 90 days |
| **Special** (own mode) | Holds the **private signing key**. Publishes its public keys at `/.well-known/jwks.json` so other services can verify tokens. `@cimh.edu.bb` accounts skip approval |

**Account changes at the sign-in service** (suite mode). A hint (an audit event, a refused refresh, a back-channel logout, the daily check) never decides anything by itself; the sign-in service's answer does:

| Answer | Directory entry | Sessions | Event |
|---|---|---|---|
| Active | `SUSPENDED` → `ACTIVE` | Kept | `user.reactivated` |
| Not active | `ACTIVE` → `SUSPENDED` | Ended | `user.suspended` |
| No such account | `SUSPENDED`, marked as gone | Ended | `user.suspended` now; `user.deleted` when the entry is purged 90 days later or an admin erases it |

A changed role or organisation signs nobody out: the next API call fetches a new token with the new roles. If more than 5 entries turn out to be missing in one run, none is touched and an error is logged, because a wrong address would look the same.

### 4.2 catalog-svc
| Aspect | Detail |
|---|---|
| **Responsibilities** | Products (create, edit, search, browse), sellable/PROBONO flags, Pro Bono per-item limits, departments/types/projects/fees/email lists (`misc`), product image records |
| **Owns** | `product`, `xuser` (view), `misc`, `announcements` (TTL, BSD §5.12) |
| **Public API** | `/api/catalog/v1/*`: products, search, probono, reference data, images |
| **Internal API** | Product summaries in bulk (for order-svc snapshots); fee settings; email lists (for notification-svc) |
| **Publishes** | `catalog.product.events`: `product.created`, `product.updated`, `product.deleted`, `product.image_added`. `media.jobs`: `image.process` |
| **Consumes** | `media.results` (processed image ready); `inventory.stock.events` (keeps an "in stock / on request" flag on each product for SHOP) |
| **Announcements** (2026-11-23, ADR-0016) | Admin CRUD + live list in catalog-svc; process **`catalog-push`** (same image, `build_push_app`) holds the browser WebSockets (`/announcements/stream`): Redis pub/sub `cat:ann:changed` pokes every worker, which re-reads MongoDB and sends each socket its difference; reconcile every 30 s (expiry, scheduled starts, lost pokes) |
| **Search** | MongoDB text index + prefix indexes (TR-DATA-9). The customer view only returns sellable products and never returns `cost` |
| **Built (P3)** | `services/catalog-svc`: API, outbox relay (`product`, `misc` → `catalog.product.events`, `media.jobs`, `audit.events`), process `catalog-consumer` (`stock.changed` → `inStock`/`stockCount`; `image.processed` → `images[]` + `product.image_added`). Admin changes to reference data, settings, product cost and deactivation are audited via `audit.events`. Email-list members are checked against identity-svc (`GET /internal/accounts/{id}`, service token; admin-only and rare). Uploads are checked by their bytes (JPEG/PNG/WebP), written to the `incoming` file area and processed by media-worker. With `FILE_STORE=gridfs` catalog-svc also answers `GET /media/…` itself (§6.6) |

### 4.3 inventory-svc
| Aspect | Detail |
|---|---|
| **Responsibilities** | Sites, locations, shelves (QR), unit labels, stow, pick, relocate, self-assign, lookups, stock counts, low-stock detection, **reservations** |
| **Owns** | `storage`, `history`, `stock` (per-product counts + outbox, BSD §5.11). Sites/shelves records are kept in `misc` through catalog-svc's internal places API (looked up by barcode, cached in Redis); see the BSD |
| **Public API** | `/api/inventory/v1/*`: sites, shelves, units, stow, pick, relocate, lookup, stock |
| **Internal API** | `POST /internal/availability` (for each product, whether the full quantity is available; with `orderId`, units already held for that request count), `POST /internal/reservations`, `DELETE /internal/reservations/{orderId}`, `POST /internal/picks` (order-svc picks a reserved unit for a staff member) |
| **Publishes** | `inventory.stock.events`: `stock.changed`, `stock.low`, `stock.reserved`, `stock.released`, `unit.stowed`, `unit.picked` |
| **Consumes** | `catalog.product.events` (name, threshold, active → `stock`); `order.events`: `order.quoted` (reserve the lines quoted from CIMH stock: the signed agreement promises them), `order.quote_revised` (swap the reservation for the revised CIMH lines in one transaction), `order.accepted` (reserve only if nothing is held), `order.probono_approved` (reserve every line), `order.declined` / `order.cancelled` / `order.expired` (release what is held; a rejected signature keeps it). A shortfall publishes `stock.reservation_failed`; nothing is half-reserved. Units are marked picked by the pick itself (`/internal/picks`), not at shipping |
| **Concurrency** | Every scan and every reservation is **one multi-document transaction** (unit + `history` + `stock` counts + events; §7.3); scans carry an `Idempotency-Key` (kept 24 h; Redis, or MongoDB with `SHARED_STATE=mongo`) |

### 4.4 order-svc
| Aspect | Detail |
|---|---|
| **Responsibilities** | Cart; submission with automatic split into paid and Pro Bono requests; paid and Pro Bono status flows; supplier quotes and CIMH stock quote, one source per line ("view and sign", 2026-11-17); the agreement the customer signs; purchasing; shipping (carrier + manual tracking number); cancellation; organisation-wide visibility |
| **Owns** | `orders` (carts are stored as `orders` documents with `status: CART`; see the BSD) |
| **Public API** | `/api/orders/v1/*`: cart, requests, quotes, acceptance, purchase orders, shipping, staff queue |
| **Internal API** | `GET /internal/requests/{id}/access?user=` (document-svc asks whether a user may see a request's files); `POST /internal/requests/{id}/files` (document-svc attaches file metadata; normally via `document.events`); `GET /internal/requests/{id}/quote-preview` (the request as `send-quote` would leave it, priced from the draft by the same code, nothing saved: document-svc draws the agreement preview staff see before sending); `PUT /internal/requests/{id}/invoices/{kind}` + `POST …/void` (document-svc records a rendered invoice as the request's current one, or voids it: one per kind, revision, lock once paid and unique numbers are decided here, in one conditional update) and `GET /internal/invoice-numbers/next?kind=` (2026-11-24) |
| **Publishes** | `order.events`: `order.submitted`, `order.quoting_started`, `order.quoted`, `order.quote_revised` (both carry every line with its source, shipping estimates and the total), `order.agreement_rejected`, `order.accepted`, `order.declined`, `order.probono_approved`, `order.probono_rejected`, `order.purchasing`, `order.shipment_recorded` / `order.shipment_updated` (one per parcel: source, supplier, lines, carrier, tracking link), `order.shipped` (every line shipped; not emailed), `order.delivered`, `order.cancelled`, `order.expired` (a failed reservation is reported by inventory as `stock.reservation_failed`) |
| **Consumes** | `document.events` (attach generated or uploaded files to `files[]`; the agreement and CIMH-quote PDF ids are linked only for the quote version they were made for); `inventory.stock.events` (`stock.reserved` → line `RESERVED` + units, `stock.reservation_failed` → line `FAILED` for staff to requote, `stock.released` → `RELEASED`); `identity.user.events` (`user.suspended` → the cart gets `blocked` and answers 403 `ACCOUNT_SUSPENDED`, `user.reactivated` → unblocked; defence in depth, since suspension already revokes every session; `user.deleted` → open requests cancelled (`order.cancelled`, auto, reason "Account deleted"; PURCHASING/PICKING/SHIPPED left for staff), personal data in the person's requests replaced with `"[deleted]"`, their name removed wherever they acted, cart deleted) |
| **Scheduled jobs** | `order-jobs`: quote expiry after 30 days (`QUOTED` → `CANCELLED`, `order.expired`); `order.quote_expiring` once per expiry date when a live quote expires within `QUOTE_REMINDER_DAYS` (3); carts untouched for 180 days are emptied |
| **Calls (HTTP)** | catalog-svc (`/internal/products/summaries`: snapshots, cost, Pro Bono limits; `/internal/fees`: admin fee); inventory-svc (`/internal/availability` when quoting starts and again when the quote is sent, `/internal/picks`); identity-svc (`/internal/accounts/{id}`: names and organisation at submission, file-access checks) |

### 4.5 document-svc
| Aspect | Detail |
|---|---|
| **Responsibilities** | Generate PDFs (supplier quote summary, CIMH quote, invoice, commercial invoice, Pro Bono versions), store uploads, check permission and serve downloads, QR/label PDFs |
| **Owns** | On the file volume: **no collection**. With `FILE_STORE=gridfs`: the GridFS bucket `files_protected` and `files_meta` (one record per file, §6.6). In both, order-svc lists a request's files in `orders.files[]` and catalog-svc keeps the product images' records |
| **Public API** | `/api/documents/v1/*`: upload, download (`X-Accel-Redirect`), delete; internal `POST /internal/labels` (inventory-svc: unit-label PDF) |
| **Publishes** | `document.events`: `document.generated`, `document.uploaded`, `document.deleted` (+ `audit.recorded` for deletes and quarantines). **No outbox** (it owns no collection): events go straight to Kafka (acks=all). An upload is refused, and its file removed, if `document.uploaded` can't be published; it is then also attached to the request synchronously (`POST /internal/requests/{id}/files`) so the customer can accept at once |
| **Consumes** | `order.events` (`document-consumer`): `order.quoted` / `order.quote_revised` → quote agreement (every line, source, price, estimated shipping, total, signature line) + CIMH stock quote when there are CIMH lines, both only while their quote version is current; `order.shipment_recorded` for a CIMH parcel to a ship-to outside Barbados → commercial invoice for that parcel's lines (suppliers send their own); `order.delivered` → invoice (paid) or Pro Bono delivery note. An invoice / commercial invoice is made only when the request has none of that kind (staff open, revise and void them: `GET/PUT/DELETE /requests/{id}/invoices/{kind}`; document-svc renders, order-svc records; a refused record removes the new file), drawn in the legacy SIA layout and charging the signed total (estimated shipping). The file id is derived from the event id, so a redelivery rewrites the same file. PDFs are rendered (reportlab) from `GET /internal/requests/{id}` on order-svc. **Agreement preview** (staff, `GET /requests/{id}/agreement-preview`, 2026-11-18): the same agreement drawn from `GET /internal/requests/{id}/quote-preview`, marked "Preview · not sent" on every page, returned directly (`no-store`), never stored, attached or published |
| **Access check** | Before serving a file: (staff/admin role) **or** (order-svc confirms the user or their organisation may see the request); otherwise 404. Label batches: staff only. Uploads: staff any kind; customers only `signed_agreement`, as requester (or admin), while QUOTED, stamped with the current quote version (order-svc answers `allowed`, `canAct`, `status`, `quoteVersion`) |
| **Files** | Type from magic bytes (PDF/JPEG/PNG/WebP), ≤ 20 MB, images re-encoded (metadata dropped), ClamAV `INSTREAM` before storing; a hit goes to `quarantine/` (422 `FILE_INFECTED`); scanner down → 503 (fail closed). Metadata sidecar `protected/meta/<fileId>.json`. Staging-lite runs with `SCAN_ENABLED=false` (no memory for clamd) |

### 4.6 notification-svc
| Aspect | Detail |
|---|---|
| **Responsibilities** | Render and send every email; retries; staff distribution lists |
| **Owns** | No collection (email lists are read from catalog-svc and cached in Redis for 5 min) |
| **Consumes** | `identity.user.events`, `order.events`, `inventory.stock.events` (`stock.low`), `document.events` |
| **Sends to** | CIMH mail server (SMTP over TLS) |
| **Rules** | Each event triggers at most one email per recipient (consumer dedupe by `eventId` + Redis mark `ntf:sent:<eventId>:<recipient hash>` after each send, so a retry after a partial failure only sends the missing ones); templates escape all values; failed sends are retried, then go to the DLQ. A new consumer group starts at the **latest** offset and events older than 48 h (`MAX_EVENT_AGE_HOURS`) are not emailed, so a first deploy or a late replay never mails old news. Codes are claimed once from identity and parked in Redis (`ntf:code:*`, 15 min) until sent |
| **Suite's mail service** (`NOTIFY_MODE=suite`) | Routing stays here (who gets which mail, the 48-hour limit, staff lists). Each mail becomes one event on the topic `notify.outbound`: `event_id`, `type`, `recipients` (one **account id**, never an address), `template`, `data`, `priority`. The mail service looks the address up, renders and sends. `event_id` is derived from the source event, the route and the recipient, so a retry is dropped there as a duplicate and no `ntf:sent:*` marks are written. An email address inside free text is replaced with `[email address removed]`. The seven account mails (codes, approvals) are not sent: the sign-in service sends its own. The mail service must have the `stores_*` templates before this is switched on |
| **Runs as** | `notification-consumer` (worker, no HTTP API). Dev and staging-lite send to **Mailpit** (staging-lite holds real customer data: nothing may reach a real inbox); production uses the CIMH relay (STARTTLS) on the `smtp` network |

### 4.7 media-worker
| Aspect | Detail |
|---|---|
| **Responsibilities** | Background removal (rembg on GPU), resizing, WebP conversion, stripping image metadata (EXIF), barcode decoding of uploaded photos |
| **Consumes** | `media.jobs` |
| **Publishes** | `media.results` |
| **Deployment** | 2 replicas, each pinned to one GPU; falls back to the CPU if the GPU is unavailable. The model is loaded **once at startup** (today it is loaded on every request) |
| **Built (P3)** | `services/media-worker`: decodes and re-encodes every upload (JPEG/PNG/WebP in, WebP out at 1600, 800 and 320 px; EXIF orientation applied, all metadata dropped; 40 MP decompression-bomb limit), reads only `incoming/<name>` (no other paths), writes `public/products/<productId>/<fileId>[@800\|@320].webp` (announcement pictures and backgrounds, `target: announcement` since 2026-11-26: `public/announcements/<fileId>…`), publishes `image.processed` directly (plain envelope) and then deletes the original. The file id comes from the job id, so redelivery is harmless. Background removal is pluggable (`REMBG_ENABLED`); the CPU image skips it with a log line, and the GPU image with rembg and the model baked in is built on sia-host. Barcode decoding: not built yet (needed with inventory, P4) |

### 4.8 Shared packages
| Package | Contents |
|---|---|
| `packages/py-common` | Token verification (JWKS caching), the services' own tokens and scopes, role and ownership checks, event envelope, outbox relay, idempotent consumer, shared state and locks (Redis or MongoDB), file store (volume or GridFS), schema step, error format (RFC 9457), logging, metrics middleware |
| `packages/event-schemas` | JSON Schemas for every event, registered in Apicurio |
| `packages/web-api` | TypeScript API clients and types generated from the OpenAPI specs |
| `packages/web-ui` | Shared Vuetify 4 theme and components (status chips, quote comparison, tables) |

---

## 5. Communication

### 5.1 Edge routing (nginx)
| Path | Destination |
|---|---|
| `store.cimh.edu.bb/` | SHOP SPA (static; `index.html` never cached; hashed assets cached for 1 year) |
| `sia.cimh.edu.bb/` | SIA SPA |
| `*/api/identity/` | identity-svc upstream |
| `*/api/catalog/` | catalog-svc upstream |
| `= */api/catalog/v1/announcements/stream` | catalog-push (WebSocket upgrade, `proxy_read_timeout 75s`, `limit_conn 20` per address) |
| `*/api/inventory/` | inventory-svc upstream (only `staff`/`admin` tokens get past the service's checks) |
| `*/api/orders/` | order-svc upstream |
| `*/api/documents/` | document-svc upstream |
| `*/media/products/` | File volume, public product images, read directly by nginx |
| `/_protected/` | `internal;` location, reachable only through `X-Accel-Redirect` from document-svc |
| `*/sia/api/` | **Legacy Flask app**, during the transition only (PRD M9) |

Upstreams use Docker's internal DNS, so any number of replicas started with `--scale` are load-balanced automatically. Auth endpoints have stricter rate limits (5 requests/min per IP) than the rest of the API (20 requests/s per IP).

**The gateway** (`deploy/gateway`) routes the same paths for the suite set-up. The load balancer in front of it ends TLS. Differences:

- One port per app instead of one name per app: 8101 SHOP, 8103 SIA. Port 9201 serves `/metrics/<service>` to the addresses allowed to read it.
- Every API call first runs the session check (§8.1). The `/auth/*` routes do not, so that the cookie of an ended session cannot block a new sign-in.
- `/media/` is fetched from catalog-svc and cached for an hour; `/_protected/` does not exist (files are in GridFS, §6.6).
- `/health` reports identity-svc's readiness, so a host that cannot check sessions leaves the load balancer's pool.
- The client's address is taken from `X-Forwarded-For` only when the connection comes from a trusted proxy (`GATEWAY_TRUSTED_PROXIES`).
- Starting and finishing a sign-in is limited to 30 requests/min per address (burst 10).

### 5.2 Synchronous calls between services
Used **only** where the caller needs an answer immediately:

| Caller → callee | Call | Why it's synchronous |
|---|---|---|
| order-svc → catalog-svc | Bulk product summaries, admin fee, Pro Bono limits | Needed to check the cart and save product details on the request at submission |
| order-svc → inventory-svc | Availability check; picks | Staff need the CIMH stock option when they start quoting; a pick must be checked against the request's line first |
| order-svc → identity-svc | Account summary | Names and organisation copied at submission; file-access answers for document-svc |
| document-svc → order-svc | Access check; request data for PDFs; immediate attach of uploads | Has to be answered before a file is served or a PDF rendered |
| inventory-svc → document-svc | Unit-label PDF | The label screen offers the PDF at once (if document-svc is down, `fileId` is null and the screen draws the labels) |
| notification-svc → catalog-svc | Email lists (cached) | Needed to address an email |
| notification-svc → identity-svc | `GET /internal/codes/{codeRef}`: claim a verification/reset code once (own mode only) | Codes must never be in Kafka (retained/compacted); identity stores them hashed plus one sealed copy |
| identity-svc → sign-in service | Suite mode: sign-ups waiting for a decision, the decision itself, one account's state and profile | The admin and the person wait for the answer |

Rules:
- Calls between the platform's services never pass through nginx or the gateway. They use the internal Docker network with a **service token**: an OAuth client-credentials token of 15 minutes that each service fetches for itself (§8.1). The called endpoint checks the token's **scope**, never the caller's name.
- Timeout 2 s, at most 2 retries for read calls, and a circuit breaker (stop calling a failing service for a short time).
- If a dependency is down, the caller returns `503` with a clear message. It never writes partial data.

### 5.3 Asynchronous messaging (Kafka)

**Event envelope** (every message):
```json
{
  "eventId": "01JC8...ULID",
  "type": "order.accepted",
  "version": 1,
  "occurredAt": "2026-11-06T14:03:22Z",
  "correlationId": "trace-…",
  "actorId": "USR…",
  "payload": { }
}
```

**Topics:**
| Topic | Key | Partitions | Retention | Producer | Consumers |
|---|---|---|---|---|---|
| `identity.user.events` | userId | 6 | compacted | identity | order, notification |
| `catalog.product.events` | productId | 12 | compacted | catalog | inventory, order |
| `inventory.stock.events` | productId | 12 | 7 d | inventory | catalog, order, notification |
| `order.events` | orderId | 12 | 7 d | order | inventory, document, notification |
| `document.events` | orderId | 6 | 7 d | document | order, notification |
| `media.jobs` / `media.results` | productId | 4 | 3 d | catalog / media-worker | media-worker / catalog |
| `audit.events` | entityId | 6 | 30 d | all | identity |
| `<topic>.retry`, `<topic>.dlq` | same | same | 14 d | consumers | ops replay |
| `notify.outbound` | recipient | set by the mail service | set by the mail service | notification (`NOTIFY_MODE=suite` only) | the suite's mail service |

Settings of the platform's own three-broker cluster: replication factor 3, `min.insync.replicas=2`, producers `acks=all` with idempotence enabled, one consumer group per service.

**On one shared broker** (suite set-up) the topic names, keys and retention stay the same. What differs:
- **One copy** of everything (replication factor 1, `min.insync.replicas=1`), with 3 partitions per topic and 1 per `.retry` and `.dlq` topic (`create-topics.sh`: `REPLICATION`, `PARTITIONS`, `RETRY_PARTITIONS`, `MIN_ISR`). While the broker is down no events flow; they wait in the outboxes and nothing is lost.
- **Consumer group names** get a prefix (`KAFKA_GROUP_PREFIX`), because the broker's access rules are written per prefix.
- Producers stay idempotent; a user needs only `Write` on its topics for that. `KAFKA_IDEMPOTENCE=false` turns it off for a broker that refuses it. Events may then arrive twice, which consumers already handle.

**Outbox:**

```mermaid
sequenceDiagram
    participant API as Service API
    participant DB as MongoDB (owning collection)
    participant RL as Outbox relay
    participant K as Kafka
    API->>DB: updateOne({_id, status: expected}, {$set: newState, $push: {outbox: event}})
    Note over API,DB: State change and event saved in the SAME write (or one transaction)
    RL->>DB: watch documents with unsent outbox events (change stream + periodic sweep)
    RL->>K: produce(event, key=entityId)
    K-->>RL: ack (acks=all)
    RL->>DB: $pull sent event from outbox
```

- The relay uses a **MongoDB change stream** (available because we run a replica set), plus a sweep every 30 s as a fallback.
- An event can be published more than once (for example, the relay crashes after Kafka acknowledged but before the event was removed). Consumers handle this.

**Idempotent consumers:**
1. Look up `eventId` in Redis (`SET NX` with a 7-day expiry). If it's already there, skip the message.
2. Apply the change using a conditional update (on status or version), so replaying an event has no further effect.
3. On error: send to `.retry` with a delay (1 min, 5 min, 30 min). After 3 failures, send to `.dlq`, which triggers an alert.

**Schema evolution:** event schemas are registered in Apicurio with **backward-compatible** rules. Adding optional fields is allowed. A breaking change needs a new `version`, and producers publish both versions until every consumer has moved over.

---

## 6. Data architecture

Full schemas, indexes and access rules are defined in the **BSD**. This section covers the structure only.

### 6.1 Ownership
| Collection | Owner | Notes |
|---|---|---|
| `accounts` | identity | Cart removed (moved to `orders` as `status: CART`); `status`, `organisationId` and `statusHistory[]` added. Suite mode: a directory entry, id = the account's id at the sign-in service |
| `temp` | identity | Verification and reset codes, TTL index on `expireAt` |
| `organisations` | identity | **New** |
| `auditlog` | identity | **New**; can only be added to |
| `sessions`, `signin_states`, `mobile_codes` | identity | Suite mode only (§8.1); TTL indexes. Empty in own mode |
| `files_meta`, `files_*` buckets | document, catalog, media-worker | `FILE_STORE=gridfs` only (§6.6) |
| `idempotency_<service>`, `locks_<service>` | the service named | Written only with `SHARED_STATE=mongo`; TTL indexes |
| `stores_schema` | the schema step | What the step last applied, one record per service (§6.5) |
| `product` | catalog | `sellable` converted to boolean; `probono`, `probonoMaxPerRequest`, `inStock` added |
| `xuser` (view) | catalog | Customer-facing product view |
| `misc` | catalog | Reference data: departments, types, projects, fees, email lists, **sites/shelves** |
| `storage` | inventory | One document per physical unit; `reservedFor` (orderId) added |
| `history` | inventory | Movement log |
| `orders` | order | Carts and requests: `status`, `type` (`PAID`/`PROBONO`), `currency`, `quotes[]`, `cimhQuote`, `acceptance`, `purchaseOrders[]`, `shipments[]`, `files[]`, `history[]`, `outbox[]`, `organisationId` |

> **Design note:** sites and shelves are used heavily by inventory-svc but stored in `misc` (owned by catalog-svc), because existing collection names are kept. inventory-svc reads them through catalog-svc's reference-data API and caches them in Redis. If this becomes a bottleneck, ADR-0012 proposes moving them into a new `locations` collection owned by inventory-svc.

### 6.2 Cross-service references
References between services are **IDs only**, never database joins:

```mermaid
erDiagram
    organisations ||--o{ accounts : "organisationId"
    accounts ||--o{ orders : "customer"
    organisations ||--o{ orders : "organisationId"
    product ||--o{ storage : "product"
    orders ||--o{ storage : "reservedFor / orderid"
    product ||--o{ orders : "lines[].productId"
    accounts ||--o{ history : "user"
    storage ||--o{ history : "barcode"
```

When a request is submitted, order-svc **saves a copy of each product's name, make, model and type on the request**, so the request still shows correctly if the product changes later. It never stores `cost` on customer-visible fields. Prices only appear in the quote sections, which staff create.

### 6.3 Consistency model
| Situation | Mechanism |
|---|---|
| Status change on one request or account | Single-document conditional update (`filter` includes the expected current `status`) → `409` if the document has already moved on |
| Reserving several storage units | Multi-document transaction in inventory-svc (§7.3) |
| A change in one service that others must react to | Outbox → Kafka → idempotent consumers (**eventually consistent**, usually < 1 s) |
| Values derived from another service (e.g. the product `inStock` flag) | Updated by events; may be briefly out of date; never used to make decisions (decisions always ask the owning service) |

### 6.4 Read and write settings
- Writes: `w: "majority"`, `retryWrites: true`.
- Reads: `primary` for business operations; `secondaryPreferred` for reports, exports and backups.
- Each service connects with its own MongoDB user and a **custom role** that only grants access to the collections it owns (TR-DATA-1).

### 6.5 Who builds the schema
`MONGO_SCHEMA` decides who creates collections, validators, indexes and the `xuser` view, and who runs the data upgrades:

- **`self`** (default): each service does it for its own collections when it starts, so its database role also holds the schema rights.
- **`external`**: only the **schema step** changes the schema: `python -m cimh_common.schema_step` (or `stores-schema`), run once per service image before the services start. It has its own database user, `svc_schema`. Service roles then hold data rights only.

The step changes only what differs, reads the result back and writes a record to `stores_schema`. A second run answers "nothing to change"; `--check` writes nothing and exits 1 on a difference. In `external` mode every process checks at start that the record matches its own code and that its indexes exist, and refuses to start otherwise, naming what differs. There is no second list of collections: the step reads what each service declares for itself.

### 6.6 Where files are kept
`FILE_STORE` decides. The names of the files are the same in both stores.

| | `local` (default) | `gridfs` |
|---|---|---|
| Bytes | Volume `/srv/sia-data`: `incoming/`, `public/`, `protected/`, `quarantine/` | GridFS buckets `files_incoming`, `files_public`, `files_protected`; quarantined files sit in `files_protected` under `quarantine/` and have no record, so they are never served |
| Records of protected files | Sidecars `protected/meta/<fileId>.json` | Collection `files_meta` |
| Product and announcement images | nginx, from the volume | catalog-svc (`GET /media/…`), cached by the gateway |
| Protected downloads | document-svc checks, nginx sends (`X-Accel-Redirect`) | document-svc checks and streams the file itself, byte ranges included |

GridFS lets two hosts serve the same files, and one database backup covers data and files together.

---

## 7. Key workflows

### 7.1 Registration and approval
**Suite mode:** people sign up on the sign-in service's pages, which also check the email address. Every sign-up waits for a decision, `@cimh.edu.bb` addresses included. A Stores admin decides in SIA (A-16): identity-svc fetches the waiting sign-ups of SHOP and SIA from the sign-in service and passes the decision on. Approving gives an organisation (one on record here, or the name of a new one) and a role: customer or staff, never administrator. The sign-in service records the decision and emails the person. If it does not confirm a decision (503 `DECISION_UNCONFIRMED`), the decision may or may not stand: the list is read again before anyone decides twice.

**Own mode:**
```mermaid
sequenceDiagram
    actor U as Registrant
    participant SHOP
    participant ID as identity-svc
    participant K as Kafka
    participant N as notification-svc
    actor A as Admin (SIA)

    U->>SHOP: Sign-up form
    SHOP->>ID: POST /accounts (name, email, password, organisation text…)
    ID->>ID: create PENDING_VERIFICATION + code in temp
    ID-->>K: user.registered (codeRef only)
    K-->>N: user.registered
    N->>ID: GET /internal/codes/{codeRef} (once)
    N-->>U: verification code email
    U->>SHOP: enter code
    SHOP->>ID: POST /accounts/verify
    alt email ends with @cimh.edu.bb
        ID->>ID: status ACTIVE (no approval; cannot request items)
        ID-->>K: user.approved (auto)
    else member-state user
        ID->>ID: status PENDING_APPROVAL
        ID-->>K: user.verified
        K-->>N: email admins (registration list) + "awaiting approval" to user
        A->>ID: POST /admin/approvals/{id} approve (organisationId, role) / deny (reason)
        ID->>ID: conditional update → ACTIVE / REJECTED, statusHistory
        ID-->>K: user.approved / user.rejected + audit event
        K-->>N: email user
    end
```

### 7.2 Paid request: quote, view and sign
"View and sign" (owner, 2026-11-17): staff decide where every line comes from (CIMH stock when the full quantity is
on the shelves, otherwise one supplier, who ships it straight to the customer) and estimate the shipping per source.
The agreement PDF comes with the quote. The customer has nothing to choose: they sign and upload it, or cancel.
```mermaid
sequenceDiagram
    actor C as Customer
    participant O as order-svc
    participant CAT as catalog-svc
    participant I as inventory-svc
    participant D as document-svc
    participant K as Kafka
    actor S as Staff

    C->>O: POST /requests (from cart; every quote in BBD)
    O->>CAT: product snapshots, Pro Bono limits
    O->>O: split cart → PAID request (+ Pro Bono request if any)
    O-->>K: order.submitted
    S->>O: POST /requests/{id}/start-quoting
    O->>I: POST /internal/availability (lines)
    I-->>O: full quantity available? per line
    S->>D: upload supplier quote files (customers see them)
    D-->>K: document.uploaded → O attaches to files[]
    S->>O: PUT quote-draft (one source per line, supplier prices, estimated shipping per source)
    S->>O: POST /requests/{id}/send-quote
    O->>I: POST /internal/availability (CIMH lines, orderId) — still in stock?
    O->>CAT: catalogue cost (CIMH lines), admin fee
    O->>O: QUOTED; sources fixed; agreement {quoteVersion, total = lines + shipping + fee}
    O-->>K: order.quoted (lines with source, shipping estimates, total)
    K-->>D: generate quote agreement + CIMH stock quote PDFs (for this quote version)
    K-->>I: reserve the CIMH lines (transaction)
    alt reservation ok
        I-->>K: stock.reserved → line RESERVED
    else stock gone meanwhile
        I-->>K: stock.reservation_failed → line FAILED → staff revise the quote
    end
    K-->>C: (via notification-svc) "Your quote is ready to sign"
    C->>D: download agreement, sign, upload (kind signed_agreement, stamped with the quote version)
    C->>O: POST /requests/{id}/accept {quoteVersion, signedAgreementFileId}
    O->>O: QUOTED → ACCEPTED (conditional), record acceptance (user, time, IP, signed file)
    O-->>K: order.accepted
    alt signature not acceptable
        S->>O: reject-agreement (reason) → QUOTED, ≥ 7 days left; stock stays held
    end
    S->>O: verify signed agreement + purchase orders → PURCHASING
    Note over S,O: supplier items ship direct to the customer (no stock/units); only CIMH-stock lines are picked
    S->>O: SHIPPED (carrier + tracking) → DELIVERED
    O-->>K: order.shipment_recorded (per parcel) / order.shipped / order.delivered
    K-->>D: generate invoice (the signed total)
```
A revised quote (`order.quote_revised`) voids the earlier agreement and any signed copy of it; inventory swaps the
reservation for the revised CIMH lines in one transaction (an unchanged set changes nothing). The customer's
**Cancel request** is `decline` (`QUOTED → DECLINED → CANCELLED`), which releases the held stock.

**Paid request status flow:**
```mermaid
stateDiagram-v2
    [*] --> SUBMITTED
    SUBMITTED --> QUOTING
    QUOTING --> QUOTED: quote + agreement sent (CIMH stock held)
    QUOTED --> QUOTED: quote revised
    QUOTED --> ACCEPTED: signed agreement uploaded
    ACCEPTED --> QUOTED: staff reject signature
    QUOTED --> DECLINED: customer cancels
    QUOTED --> CANCELLED: expired (30 d)
    DECLINED --> CANCELLED
    ACCEPTED --> PURCHASING
    ACCEPTED --> CANCELLED: staff cancel
    PURCHASING --> SHIPPED
    SHIPPED --> DELIVERED
    SUBMITTED --> CANCELLED
    QUOTING --> CANCELLED
    CANCELLED --> [*]
    DELIVERED --> [*]
```

**Pro Bono request status flow:**
```mermaid
stateDiagram-v2
    [*] --> SUBMITTED
    SUBMITTED --> APPROVED: staff approve (reserve stock)
    SUBMITTED --> REJECTED
    SUBMITTED --> CANCELLED
    APPROVED --> PICKING
    APPROVED --> CANCELLED: release stock
    PICKING --> SHIPPED
    SHIPPED --> DELIVERED
    DELIVERED --> [*]
    REJECTED --> [*]
    CANCELLED --> [*]
```

### 7.3 Stock reservation (inventory-svc)
1. Start a MongoDB transaction (`readConcern: snapshot`, `writeConcern: majority`).
2. For each line, select `quantity` units where `product = X`, `stowed = true`, `picked = false`, `reservedFor = null`, using an index on `(product, stowed, picked, reservedFor)`.
3. Run `updateMany({_id: {$in: ids}, reservedFor: null}, {$set: {reservedFor: orderId}})` and check that the number modified equals the quantity requested.
4. If the count is short, **abort the transaction** and publish `stock.reservation_failed`. Otherwise add `stock.reserved` to the outbox and commit.
5. If the transaction fails because of a temporary conflict (`TransientTransactionError`), retry it up to 3 times.

Releasing stock (on cancel) runs `updateMany({reservedFor: orderId}, {$set: {reservedFor: null}})`. Running it twice has no further effect.

A **revised quote** replaces the reservation in the same transaction: the units the request holds are released first,
then the new CIMH lines are reserved, and one result event goes out (`stock.reserved` for the whole new allocation, or
`stock.reservation_failed`, after which everything the request held is given back). When the revised quote holds
the same products and quantities, nothing changes and no event is sent.

### 7.4 Stow and pick (web or mobile)
1. Scan the shelf QR → `GET /api/inventory/v1/shelves/{barcode}` (checks the shelf exists).
2. Scan each unit → `POST /api/inventory/v1/stow` with `Idempotency-Key` = a unique ID the device generates per scan, so if the mobile app resends a scan from its offline queue, it isn't applied twice.
3. inventory-svc updates the `storage` unit (`stowed`, location fields, `stowby`, `stowdate`), adds a `history` record, and publishes `unit.stowed` and `stock.changed`.
4. Picking is the same, with a reason, or with an `orderId` when picking for a request. The unit must be reserved for that request.

### 7.5 Protected file download
On the file volume. With `FILE_STORE=gridfs` the check is the same, but document-svc streams the file itself instead of answering with `X-Accel-Redirect`.
```mermaid
sequenceDiagram
    actor U as User
    participant N as nginx
    participant D as document-svc
    participant O as order-svc
    U->>N: GET /api/documents/v1/files/{fileId}
    N->>D: proxy
    D->>D: verify token, look up file → requestId
    alt staff/admin
        D-->>N: 200 + X-Accel-Redirect: /_protected/{uuid}
    else customer
        D->>O: GET /internal/requests/{id}/access?user=
        O-->>D: allowed (owner or same organisation) / denied
        D-->>N: X-Accel-Redirect or 403
    end
    N-->>U: file streamed by nginx
```

---

## 8. Security architecture

### 8.1 Authentication
**One token check in every service.** The tokens have the same shape in both modes, so each service verifies them the same way (py-common `TokenVerifier`) and never needs to know who signed the person in.

| Item | Design |
|---|---|
| Signing | ES256 (ECDSA P-256) only; header `typ: at+jwt` and a `kid` are required |
| Claims | `iss`, `sub`, `aud` (one value), `roles`, `org_id`, `sid`, `jti`, `iat`, `exp`. **No email or name**: a service that needs them asks identity-svc's directory (`GET /internal/accounts/{id}`, remembered for 2 min) |
| Role | Derived from `aud` + `roles`: `stores` + `client` → `user`; `sia` + `sia_admin` → `admin`; `sia` + `sales_staff`, `storekeeper` or `inventory_manager` → `staff` (all three have the same rights); `stores-svc` + `service` → a service. Anything else is 401 |
| Keys | Fetched from the issuer's JWKS (`JWKS_URL`, several addresses tried in order), kept 10 min, fetched again on an unknown `kid`. While the issuer cannot be reached the last good keys stay in use; with no keys at all the answer is 503 |
| Service-to-service | Each service is an OAuth client (`stores-order`, `stores-catalog`, …). It fetches a client-credentials token from `SERVICE_TOKEN_URL` (15 min, `aud: stores-svc`, `scope`) and keeps it until a minute before it expires. The scopes each client holds are listed in the [API README §2](api/README.md#2-authentication) |

**What differs per mode:**

| Item | Own mode (dev, CI, staging demo) | Suite mode (production) |
|---|---|---|
| Who issues tokens | identity-svc, for people and for services (`POST /internal/token`) | The suite's sign-in service, for both. identity-svc issues none |
| What a browser holds | `access_token` (15 min) and `refresh_token` (7 days, replaced on every use) in `HttpOnly; Secure; SameSite=Lax` cookies, plus a CSRF token | A random **session handle** (`stores_session` or `sia_session`; `HttpOnly; Secure; SameSite=Lax`, path `/api`, this host only) and a CSRF token. **Never a token** |
| What a phone holds | Access and refresh token; the refresh token sealed in the Android Keystore | A session handle, sealed in the Android Keystore |
| Who refreshes | The client (`POST /auth/refresh`). An old refresh token presented again revokes the whole session family | identity-svc, on the server, when less than a minute is left. The client has nothing to refresh |
| How long a sign-in lasts | 7 days from the last use (admins 8 h) | Just under 7 days from the sign-in, however much it is used |
| How access ends | Revoked token and session ids in Redis, checked on every request; if Redis is down the answer is 503 | The session is deleted, which stops both web and phone at the next call. No revocation list |
| Second factor | TOTP, required for admins | The sign-in service's rule: required for every staff role |

### 8.1.1 Signing in and the session check (suite mode)

![Sign-in and session check](manual/images/32-suite-sign-in.svg)

1. "Sign in" is a full page load of `GET /auth/login?app=shop|sia`. identity-svc sends the browser to the sign-in service (OpenID Connect, authorization code with PKCE, `state` and `nonce`). SHOP and SIA are two clients there.
2. The browser comes back to `/auth/callback`. identity-svc checks that this browser started the sign-in, exchanges the code, verifies the tokens, updates the directory entry and creates the session. The tokens are stored in `sessions`, encrypted; of the handle only a hash is stored.
3. For **every API call** the gateway first asks identity-svc `GET /internal/session` (nginx `auth_request`). A write that comes with a cookie must carry the app's own `Origin` and the CSRF token.
4. The gateway replaces the `Authorization` header with the token from that answer, whatever the client sent. A visitor without a session gets no header, and the service treats the call as anonymous.

| Session check answers | The client sees |
|---|---|
| Session is good, or there is none (visitor) | The service's own answer |
| Session has ended | 401 `SESSION_ENDED`: sign in again |
| Write without the right `Origin` or CSRF token | 403 `CSRF_FAILED` |
| Token has expired and the sign-in service cannot be reached | 503 `SESSION_UNAVAILABLE`, with `Retry-After` |

**Refreshing.** The sign-in service treats a refresh token that is used twice as stolen. So only one process may refresh a session at a time, across both hosts: it takes a short lease on the session document. Other calls use the old token while it is still good, or wait. Only a clear refusal ends the session; an outage does not.

**Signing out.** `POST /auth/logout` deletes the sessions of both apps from this sign-in and answers with the sign-in service's sign-out page, which the web app opens. When a person signs out there or is disabled there, the sign-in service calls `POST /auth/backchannel-logout`, and identity-svc deletes that person's sessions in both apps. The gateway admits this call only from the addresses in `GATEWAY_BACKCHANNEL_ALLOW`.

**SIA Mobile.** The app opens the phone's browser at `/auth/mobile/start` with a PKCE challenge. After the sign-in the browser returns to the app's own link with a one-time code (60 seconds, works once), which the app exchanges for a session handle. It sends the handle as `Authorization: Bearer`, and the gateway swaps it for the token. A 401 means signing in again; scans waiting in the phone stay there.

**What depends on the sign-in service.** People who are signed in keep working through an outage until their current token runs out (at most 15 minutes). Calls between services stop at the same point. New sign-ins, approvals and profile details fail at once.

### 8.2 Authorisation
Each route declares its required role. Each repository method also takes the caller's identity as an argument, so the ownership check can't be skipped by accident.

| Role | SHOP | SIA | Mobile | Requests visible | Can change |
|---|---|---|---|---|---|
| `user` (member org) | ✓ | ✗ | ✗ | Own **and** same organisation | Own cart; own requests (accept, decline, cancel) |
| `user` (`@cimh.edu.bb`) | browse only | ✗ | ✗ | None | No cart or requests |
| `staff` | ✓ (browse) | ✓ | ✓ | All | Products, stock, request processing, quotes, shipping |
| `admin` | ✓ | ✓ | ✓ | All | Everything + approvals, organisations, roles, settings, audit |

In suite mode a person's role depends on the app they signed in to: someone who works in SIA and also orders in SHOP needs a role for each. Roles, suspension, and creating or merging organisations are managed at the sign-in service, not in SIA.

### 8.3 Other controls
- **Input:** Pydantic models with `extra="forbid"`; search text is escaped or tokenised; fields are allowed only from a list; no dynamic code execution.
- **Transport:** TLS 1.2+ at nginx; HSTS; Content Security Policy; MongoDB replica set and Kafka on a private network; replica set members authenticate to each other and talk over TLS.
- **Secrets:** Docker secrets / `.env` files with `0600` permissions; separate MongoDB users per service; all credentials exposed today are rotated before go-live.
- **Files:** content-type checked from the file itself; size limit; re-encoding; UUID names; never served from a path the user supplies.
- **Abuse:** nginx rate limits plus per-account limits in Redis; account lockout; checks against breached passwords. In suite mode the sign-in service does the last two.
- **Audit:** every security-relevant action sends an `audit.events` message → `auditlog`, which can only be added to.

---

## 9. Deployment architecture

Sections 9.1 to 9.4 are the stand-alone stack: it is complete in the repository and CI rehearses it. The set-up production moves to is in §9.6.

### 9.1 Physical view
```mermaid
flowchart LR
    subgraph Host[Main host: 16c / 32 GB / 2 GPU]
      direction TB
      NGX[nginx + certbot]
      SVC[identity · catalog · inventory · order · document · notification<br/>x2 replicas each]
      RLY[outbox relays]
      MW[media-worker x2 GPU]
      K[Kafka x3 + Apicurio]
      R[Redis]
      M1[(mongo1 PRIMARY p=10)]
      P[Prometheus + Alertmanager]
      VOL[(/srv/sia-data)]
      STG[staging stack<br/>separate Compose project]
    end
    subgraph PiA[Raspberry Pi 5 A]
      M2[(mongo2 SECONDARY p=1)]
    end
    subgraph PiB[Raspberry Pi 5 B]
      M3[(mongo3 SECONDARY p=1)]
      BK[backup job: mongodump + restic]
    end
    M1 <-->|replication TLS| M2
    M1 <-->|replication TLS| M3
    BK -->|restic| OFF[(Other CIMH site)]
    VOL -->|restic nightly| OFF
```

### 9.2 Compose projects
| Host | Project | Contents |
|---|---|---|
| Main host | `sia-prod` | nginx, certbot, 6 services + relays, media-worker, Kafka ×3, Apicurio, Redis, mongo1, Prometheus, Alertmanager, node/mongodb/kafka/redis exporters |
| Main host | `sia-staging` | Reduced copy: 1 replica per service, 1 Kafka broker, single-node replica set; started only when needed |
| Pi A | `sia-db-a` | mongo2, node-exporter |
| Pi B | `sia-db-b` | mongo3, node-exporter, backup job |

**Networks (main host):**
- `edge`: nginx only, published on ports 80 and 443.
- `app`: nginx and the services.
- `data`: services, MongoDB, Kafka and Redis. Marked internal, so nothing on it is reachable from outside.

MongoDB's port 27017 is reachable **only from the Pis' fixed IPs and the host**, enforced by the host firewall (ufw/nftables).

**Volumes:** `mongo-data`, `kafka-data-{1..3}`, `redis-data`, `sia-files` (bind mount of `/srv/sia-data`), `prometheus-data`, `certs`.

**Resource limits:** every container has `mem_limit` and `cpus` set according to the TRD §6.3 budget.

### 9.3 Scaling
| Layer | How to scale |
|---|---|
| Services | `docker compose up -d --scale order-svc=4`; nginx picks up the new replicas through DNS |
| Kafka consumers | Add replicas, up to the number of partitions in the topic |
| media-worker | Limited to the 2 GPUs (CPU replicas can be added) |
| MongoDB reads | Reports read from the secondaries; the primary is limited by the host's hardware |
| Beyond one host | Not possible with this stack; the suite set-up runs on two hosts (§9.6, ADR-0018) |

### 9.4 Release process
1. CI builds images tagged with the git SHA and pushes them to GHCR.
2. Database migration scripts run once (`migrate` job container).
3. Services are updated one at a time with `docker compose up -d --no-deps <svc>`. The next one starts only after the previous passes its `/health/ready` check.
4. **Rollback:** redeploy the previous SHA. Migrations must allow rollback, by first adding new fields and only removing old ones in a later release.

### 9.5 Transition from the legacy Flask app
**Staged testing, single data cut-over** (revised by the [Data Migration Plan](MIGRATION_PLAN.md) §3). The real data is small (~1.8k documents), and the legacy app can't read the v2 schema, so the two systems never share or sync a database.
1. Build and test v2 on **staging**, enabling route groups in order there: identity → catalog → inventory → orders/documents, with the SHOP and SIA v2 frontends.
2. Run migration dry runs DR-1 to DR-3 against copies of the reference DB.
3. **Cut-over window** (about 45 min): freeze legacy (maintenance mode), final dump, migrate, verify, go/no-go, then switch **all** `/api/*` routes and the new frontends to v2 at once.
4. Release the Android app on the new API at the same time (PRD M9); the v1 app shows a maintenance message.
5. Keep legacy **read-only for 30 days** as the rollback path (rollback allowed within 48 h), then archive it, retire Flask and delete the SQLite token store.

With the suite's sign-in service the order is the same; ids change and people set a new password (MIGRATION_PLAN §4.1 and §8).

### 9.6 Suite set-up (two hosts)

Sections 9.1 to 9.4 describe the stand-alone stack. Production moves to the set-up below. It is built (`deploy/compose.suite.yml`) and **not deployed yet**.

![Suite set-up](manual/images/33-suite-deployment.svg)

- **Both hosts** run the gateway, the six API processes (identity, catalog, catalog-push, inventory, order, document) and a Redis of their own. The load balancer ends TLS and sends requests to either.
- **Host 1 also** runs the background processes: outbox relays, consumers, timed jobs, media-worker, ClamAV. A second copy is not needed for normal work. Starting them on host 2 when host 1 is lost is the plan, but has not been tried yet.
- **Shared:** the suite's database, broker, mail service and sign-in service.
- **Nothing on a host is worth a backup.** Data, files and sessions are in the shared database.
- **Release:** pull the images, run the schema step once, then start host 1 and host 2. Requests are served by the other host meanwhile. A release that changes the schema in a way the running build does not accept needs a short stop, because processes check the schema when they start.
- **Scaling:** more gateways and services on more hosts; the background processes stay on one.

Containers, memory limits, ports, settings and commands: [INFRASTRUCTURE §15](INFRASTRUCTURE.md#15-suite-set-up-two-hosts-and-shared-services).

---

## 10. Observability

| Concern | Implementation |
|---|---|
| Metrics | Each service exposes `/metrics`: request rate, errors and duration per route; `app_exceptions_total{service,endpoint,type}`; outbox backlog; consumer processing time. Exporters: node (host + Pis), MongoDB, Kafka (lag), Redis |
| Dashboards | Prometheus built-in web UI (no Grafana) |
| Alerts | Alertmanager → email via the CIMH mail server; rules as in TRD TR-OBS-3, plus the outbox backlog older than 1 min and a Pi becoming primary |
| Logs | JSON to stdout, Docker `local` driver with rotation; every line has `traceId`, `service`, `userId`; read with `docker compose logs … \| jq` |
| Tracing | `traceId` set by nginx (`$request_id`) and passed along via HTTP headers and the Kafka envelope `correlationId` |
| Health | `/health/live` and `/health/ready` per service; Docker `healthcheck` uses them; Compose `depends_on: condition: service_healthy` |

---

## 11. Architecture Decision Records

Each ADR is written in full in [`docs/adr/`](adr/README.md) (context, options, decision, consequences). Summary:

| ADR | Decision | Status |
|---|---|---|
| 0001 | Microservices split by business area (identity, catalog, inventory, order, document, notification) | Accepted |
| 0002 | FastAPI + Python for all services | Accepted |
| 0003 | MongoDB kept; one `inventory` database; existing collection names; each collection owned by one service | Accepted |
| 0004 | Replica set: primary on main host, secondaries on 2 Raspberry Pi 5 | Accepted |
| 0005 | Kafka (KRaft, 3 brokers) for events between services; HTTP only for immediate questions | Accepted |
| 0006 | Outbox stored on the changed document + relay using change streams | Accepted |
| 0007 | ES256 tokens verified locally via JWKS; revocation in Redis (own mode) | Accepted (amended 2026-12-23) |
| 0008 | Local file volume + nginx `X-Accel-Redirect`; no object storage | Accepted |
| 0009 | Docker Compose only; one project per host | Accepted |
| 0010 | Vue 3 + TypeScript + Vuetify 4 + file-based routing + Zod 4 | Accepted |
| 0011 | Monitoring with Prometheus + Alertmanager only (no Grafana, Loki or Sentry) | Accepted |
| 0012 | Sites/shelves kept in `misc` (owned by catalog-svc) for now | Proposed (review after load tests) |
| 0013 | Single application host; scaling out beyond one host deferred | Accepted |
| 0014 | Carts stored in `orders` with `status: CART` | Accepted (implemented P5) |
| 0015 | Quote → view and sign workflow replaces online payment | Accepted (amended 2026-11-17) |
| 0016 | Server push over a WebSocket from `catalog-push` (announcements) | Accepted (2026-11-23) |
| 0017 | Sign-in through the suite's sign-in service; identity-svc keeps the sessions | Accepted (2026-12-23); built, not deployed |
| 0018 | Production on two hosts with the suite's shared database, broker and mail service | Accepted (2026-12-23); built, not deployed |

---

## 12. Risks and technical debt

| # | Risk | Impact | Mitigation |
|---|---|---|---|
| R1 | **Main host is a single point of failure** for services, Kafka and the primary database | Outage until the host is restored (RTO 4 h) | Offsite backups; documented rebuild procedure; Pis keep the data; UPS |
| R2 | Memory at 29.5–31.5 GB of 32 GB (incl. ClamAV) | Out-of-memory kills under load | `mem_limit` per container; memory alert at 85%; staging stopped during peaks; upgrade to 64 GB if alerts repeat |
| R3 | Pis promoted to primary handle the full load slowly | Slow service while the host is down | Accept as a degraded mode; host takes back the primary role automatically (priority 10) |
| R4 | `misc` shared by two kinds of reference data and used heavily by inventory | Coupling between services; hot document | Redis cache; ADR-0012 review |
| R5 | Kafka, transactions and an outbox add complexity for a small team | Slower delivery, operational errors | Shared `py-common` library; Operations Run Book; DLQ alerts |
| R6 | Migration of legacy data (small: ~1.8k documents) with free-text fields (shipping method, organisations) | Mapping errors | Dry runs + manual review of mapped values (Data Migration Plan) |
| R7 | Legacy Flask stays live during the transition with its known flaws | Security exposure | Phase-0 hot-fixes already applied (`eval` removed, auth added); shortest possible transition |
| R8 | Only staff check the free-text organisation name | Wrong organisation visibility | Organisation linking is required at approval; merge tool; audit |
| R9 | Suite set-up: the sign-in service is on the path of every signed-in call | An outage longer than about 15 min stops all signed-in work | `OIDC_TOKEN_URL`, `JWKS_URL` and `SERVICE_TOKEN_URL` take several addresses, tried in order, for a standby; an outage never ends a session |
| R10 | Suite set-up: one shared broker, and one host for the background processes | No events, emails, PDFs or image processing while either is down | Events wait in the outboxes; requests, scans and the catalogue keep working |

---

## 13. Glossary
| Term | Meaning |
|---|---|
| **Pro Bono** | Pro Bono item: supplied free from CIMH stock; no quote step |
| **CIMH stock quote** | Generated quote that offers lines fully available in CIMH stock (catalogue cost + admin fee) |
| **Outbox** | Pending events saved in the same write as a state change, then published to Kafka by a relay |
| **DLQ** | Dead-letter queue: where messages go after their retries are used up |
| **JWKS** | JSON Web Key Set: the public keys used to verify tokens |
| **Suite** | CIMH's applications together, with the infrastructure they share |
| **Sign-in service** | The suite's service that signs people in for every CIMH application (OpenID Connect) |
| **Own mode / suite mode** | Who signs people in: identity-svc itself, or the suite's sign-in service (§3.1) |
| **Session handle** | Random value a browser or phone holds instead of a token in suite mode |
| **Strangler** | Replacing a legacy system one route group at a time, behind the same front door |
| **Idempotent** | Safe to apply more than once with the same result |
