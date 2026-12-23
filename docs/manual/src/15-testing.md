# 15. Testing

[← Infrastructure](14-infrastructure.md) · [Manual home](README.md) · [Next: Implementation plan →](16-implementation-plan.md)

Source: [Test Strategy](../TEST_STRATEGY.md). Covers how "done" and "ready to launch" are proved: test levels, critical cases, generated authorisation tests, performance and resilience, environments and data, CI gates, severity, release criteria and traceability.

## 15.1 Purpose

Agrees **how "done" and "ready to launch" are proved**: which kinds of test exist, which tools, how much coverage, where tests run, what data they use, what blocks a merge or a release, and how every PRD requirement is traced to a test.

## 15.2 Quality goals (what the tests must prove)

| Goal | Source | Proved by |
|---|---|---|
| Every PRD "Must" works as specified | PRD §5 | Unit + integration + E2E, traced in the RTM |
| Nobody sees or changes data they shouldn't | SECURITY T-12…T-16 | Generated authorisation/IDOR suite (100 % of endpoints) |
| Status flows can't be broken (illegal transitions, double acceptance, oversold stock) | TAD §6.3, §7 | Domain unit tests (state machines), concurrency integration tests |
| API matches the spec | API specs | Contract tests (Schemathesis + event schema checks) |
| p95 < 300 ms reads / < 500 ms writes at 1,000 req/s; error rate < 0.1 % | TRD TR-PERF | k6 load tests |
| Survives loss of one MongoDB member or Kafka broker | TRD TR-AVAIL-2 | Resilience tests |
| WCAG 2.1 AA | TRD TR-ACC-1, Design Brief §11 | axe in CI + manual screen-reader pass |
| Migration loses nothing | MIGRATION_PLAN §6 | Migration verification suite + dry runs |
| No high/critical security findings | SECURITY §11 | SAST/DAST/dependency scans + **penetration test by Claude** (OWASP ASVS L2) |

## 15.3 Test levels (pyramid)

![Test pipeline](images/30-test-pipeline.svg)

| Level | What | Tools | Where | Target |
|---|---|---|---|---|
| **Unit** | Domain rules (status machines, pricing, CIMH option, exchange rate, Pro Bono limits, split cart), validators, mappers | pytest, Vitest, JUnit (Android) | Every PR, < 2 min | ≥ 90 % lines on `domain/`; ≥ 80 % service logic overall (TR-CI-6) |
| **Integration** | Repositories against real MongoDB (replica set, transactions), Kafka producers/consumers, outbox relay, Redis revocation, idempotency | pytest + **testcontainers** (MongoDB RS, Kafka, Redis) | Every PR | Every repository method and consumer |
| **Contract (API)** | Each service conforms to its OpenAPI spec; responses never include undeclared fields | **Schemathesis** (property-based) against a running service | Every PR | All endpoints, all documented status codes |
| **Contract (events)** | Produced events validate against `events.asyncapi.yaml`; consumers accept every documented version | JSON-Schema validation in producer tests; Apicurio compatibility check in CI | Every PR | Every event type |
| **Authorisation / IDOR** | For every endpoint × role × ownership case: allowed → 2xx, forbidden → 403, not visible → 404 | Generated pytest suite from the API role table (§5) | Every PR | **100 % of endpoints** |
| **Component (web)** | `packages/web-ui` components (status chip, quote comparison, agreement stepper, money input) | Vitest + Vue Test Utils; Playwright component tests + screenshot comparison | Every PR | Every shared component, light + dark |
| **End-to-end** | User journeys J-01–J-11 through real UIs and services | **Playwright** (Chromium, Firefox, WebKit; mobile viewport) | Every merge to `main` on staging; nightly full | All journeys + main alternatives |
| **Mobile** | Scan flows, offline queue, Keystore auth | Compose UI tests, Robolectric, instrumented tests on an **Android 12 emulator** (minimum version) + the warehouse device, a **Samsung Galaxy Note 10+ (SM-N975U1)** | Every PR (unit/UI), nightly (instrumented) | M-01–M-11 |
| **Performance** | Load, stress, soak | **k6** | Before each release on staging (sized as prod) | TRD TR-PERF-1…3 |
| **Resilience** | Kill a Pi / broker / service replica; primary step-down; Redis restart; disk full | Scripted chaos (`deploy/tests/chaos/*.sh`) | Before go-live, then quarterly | TR-AVAIL-2 |
| **Security** | SAST, dependency, image, secrets, DAST, penetration test (Claude) | Semgrep, Bandit, pip-audit, npm audit, Trivy, gitleaks, OWASP ZAP, internal ASVS review | PR / nightly / release / yearly | SECURITY §11 |
| **Accessibility** | Automated rules + manual | axe-core (Playwright), NVDA (Windows), TalkBack (Android) | Every E2E run; manual before release | WCAG 2.1 AA, 0 serious/critical axe issues |
| **Migration** | Mapping, verification, timing | `migrate --dry-run/--verify` | DR-1, DR-2, DR-3 | MIGRATION_PLAN §6 all green |
| **UAT** | Staff and admins run real tasks; **customer journeys are played by CIMH staff using test customer accounts** (no external organisations) | Scripted scenarios on staging | Before go-live | Sign-off by the product owner |

### Suite set-up

The levels above run with the platform's own sign-in (`AUTH_MODE=own`). The set-up of production, behind the suite's sign-in service, has its own tests, because no test here can use the real shared services:

| What | Where | Proves |
|---|---|---|
| Suite mode of each service | Unit and contract tests next to the code, with a stand-in sign-in service in the test process | Sign-in, sessions, refresh under a lease, approvals, account changes, mail events. Operations of the other mode answer 404 |
| Who may call what | The authorisation matrix (`tests/authz/matrix.yaml`), checked in both modes | Each role gets the answer in the list; an operation that does not exist in a mode answers 404 to everybody |
| Shared state, files in GridFS, schema step, sessions, one broker | `tests/integration` on real containers | Two processes agree on a lock or a key; a service without schema rights starts only on a matching schema |
| Next MongoDB version | The same integration tests a second time with `ITEST_MONGO_IMAGE=mongo:9.0.9` (default: 8.0.30, the version the compose files run) | The shared database can be upgraded without a change here |
| The gateway | `deploy/gateway/test.sh`: the real nginx configuration in front of stub services, one port each | Every API path reaches its own service, session check, header replacement, address lists, start refused on wrong settings |
| The whole deployment | `tools/suite/run.sh`: `deploy/compose.suite.yml`, unchanged, started twice on one machine as host 1 and host 2, against stand-ins for the database, the broker and the sign-in service | A session, a file and an idempotency key made on one host work on the other; what still works with host 1 stopped |
| Journeys in a browser | `tests/e2e-suite` (Playwright), run by `tools/suite/run.sh ci` | SHOP and SIA with the sign-in service's page in between |
| SIA Mobile's sign-in | `tools/suite/mobile_journey.py`, run by `tools/suite/run.sh` | The app's part played over HTTP: PKCE, the one-time code, the handle, signing out |

The stand-in sign-in service is our reading of the real one. The first test against the real one is still to come and belongs to DR-2 (MIGRATION_PLAN §7).

## 15.4 What gets tested where (critical areas)

| Area | Key cases |
|---|---|
| **Registration and approval** | Code expiry and attempts; `@cimh.edu.bb` auto-activate and **cannot request**; approval requires an organisation; bulk decision partial failures (207); login blocked per status with the right code |
| **Tokens** | Refresh rotation; **reuse detection revokes the session family**; logout revokes; suspension revokes immediately; JWKS key rotation overlap; expired/forged/`alg=none` tokens rejected |
| **Cart and submission** | Pro Bono limit; mixed cart → **two requests**; currency required with paid lines; inactive product rejected; idempotent submit (double click → one request) |
| **Quote → view and sign → acceptance** | CIMH stock only when the **full** quantity is available (re-checked at send); one source per line (`LINE_SOURCE_CONFLICT`); estimated shipping per source required; USD requires exchange rate; total = lines + shipping + fee; quote versioning (a revision voids the agreement); accept only a `signed_agreement` stamped with the latest version; staff reject signature → back to QUOTED (≥ 7 days, stock kept, rejected file refused); stock reserved on `order.quoted`, swapped on `order.quote_revised`, released on decline/cancel/expiry; expiry job cancels at 30 days and reminder at 27 days |
| **Reservation and stock** | **Concurrent reservations for the same last units** (two requests at once → one wins, other `reservation_failed`); release on cancel and on signature rejection; picking only reserved units; supplier lines not pickable; stock counts match history |
| **Status machine** | Every allowed transition succeeds; **every disallowed transition returns 409** (generated from the transition table); conditional update prevents lost updates under parallel requests |
| **Events** | Outbox: crash after DB write but before publish → event still published; duplicate delivery → applied once; poison message → retry → DLQ + alert |
| **Files** | Magic-byte check (renamed `.exe` → 415); ClamAV EICAR test file → quarantined; size limit; download permission matrix; `X-Accel-Redirect` path never user-controlled |
| **Notifications** | Each event produces exactly one email with the right deep link (APD §7); templates escape injected HTML |
| **Search and paging** | Text search relevance basics; cursor paging stable under inserts; `limit` caps |
| **Mobile offline** | Scans queued offline sync once; server rejection appears in M-11; idempotency key reuse |

## 15.5 Authorisation test generation

A single YAML table (`tests/authz/matrix.yaml`), derived from the API README §3, lists every endpoint with the allowed roles and the ownership rule (`self`, `same_org`, `requester`, `staff`, `admin`, `public`). A generator creates, per endpoint:

1. anonymous → 401 (or 200 if public);
2. each role not allowed → 403;
3. allowed role on **another user's / organisation's** resource → **404** (hidden);
4. allowed role on own resource → 2xx;
5. `@cimh.edu.bb` user on cart/request endpoints → 403 `CIMH_CANNOT_REQUEST`.

CI fails if an endpoint exists in a running service but **not** in the matrix (no untested endpoint can ship).

## 15.6 Performance tests (k6)

| Scenario | Load | Pass criteria |
|---|---|---|
| **Browse mix** (60 % catalogue/search, 20 % product detail, 10 % my requests, 10 % login/refresh) | Ramp to **1,000 req/s**, hold 30 min | p95 < 300 ms, p99 < 1 s, errors < 0.1 % (TR-PERF-1/3) |
| **Write mix** (cart updates, submissions, staff actions, scans) | 100 req/s alongside browse | p95 < 500 ms (TR-PERF-2); no 409 storms except intended conflicts |
| **Stress** | Increase until failure | Graceful degradation (429/503, no data corruption); find the knee |
| **Soak** | 300 req/s for 8 h | No memory growth beyond limits; no consumer lag build-up |
| **Burst** | 20,000 concurrent sessions logging in over 10 min | Login p95 < 1 s (Argon2 cost tuned accordingly) |

Test data: 2 M products, 30 M units, 1.5 M orders generated synthetically on staging (sized-as-prod run done with staging stack alone, TRD §6.3). Memory and CPU per container recorded and compared to INFRASTRUCTURE §4.1. **Results feed the 64 GB upgrade decision** (INFRASTRUCTURE Q4).

### Phase checks (before P9)

Each service phase ends with a smaller check on the dev stack, with **one** container at its production limits. Tools in `tools/perf/`: a bulk seeder (`seed_catalog.py`, removable with `--cleanup`), an **explain check** that records the queries the real service methods send and fails on any collection scan (the same cases run in CI on 20k products, which enforces **TR-DATA-5**), and a k6 scenario with a runner script (`MODE=steady` gate or `MODE=knee` ramp).

| Phase | Data | Load | Result |
|---|---|---|---|
| **P3 catalogue** | 200k products | 55 req/s for 3 min (lists, detail, search, staff) | **Pass.** p95 43 ms, p99 71 ms, 0 errors; search p95 68 ms; all 55 queries index-backed |
| **P4 inventory** | 200k units, 2k products | Explain only | **Pass.** 133 queries, all index-backed (incl. partial indexes) |

P4's gate is concurrency: integration tests race two reservations for the last units (one wins, the loser holds nothing), two crossing multi-line reservations (fails without the transaction), and two devices scanning the same unit.

**For P9:** one catalog-svc container (0.5 CPU) is CPU-bound at ~145 req/s, so the 1,000 req/s browse mix needs about 6 replicas at 0.5 CPU (or more CPU each), not 2. Text search ranks all matches in memory and is the first read to re-check at 2M products.

**Search at 2M products (P9, 2026-11-11).** The text-score sort read every match ("sensor": 187k documents) and concurrent searches ran MongoDB out of memory even with production memory. catalog-svc now ranks a broad query over its first 300 matches (index order, scored with the text-index weights); narrow queries keep MongoDB's ranking. Each search has a 2 s limit and at most 6 run at once per process (more: 503 `SEARCH_BUSY`). Result at 55 req/s: search p95 20 ms, no errors.

**Mixes (P9, 2026-11-11).** Browse, write, login burst and a 10-minute soak (`tools/perf/mix.k6.js`) on one dev container per service. The burst found password hashing blocking each identity process; it now runs in worker threads with a cap (503 `AUTH_BUSY` when full), and Argon2id uses the OWASP setting (19 MiB, 2 passes; owner decision). Soak: 24,299 requests, no errors, reads p95 8 ms, writes p95 68 ms, memory flat. One 0.5-CPU identity replica signs in ~6–7 people per second, so a 33/s login storm needs ~5 replicas.

## 15.7 Resilience tests

| Test | Expected | Where it runs (P9) |
|---|---|---|
| Stop Pi A | No user impact; alert "member down" | **Rehearsal** (`tools/infra/rehearsal/run.sh` §9): member health 0 in `mongodb-exporter`; alert rule in promtool tests. Real Pi: owner |
| Stop sia-host mongo1 | Pi becomes primary within 30 s; writes resume; host rejoins and takes primary back | **Rehearsal** §7 |
| Stop one Kafka broker | No message loss; producers continue (`min.insync.replicas=2`) | **Rehearsal** §9: relay publishes, event read back |
| Kill a service replica mid-request | nginx retries idempotent GETs; client retries POST with the same Idempotency-Key → one effect | Idempotency replay: unit/integration tests (`IdempotencyStore`); nginx retry: on the host (owner) |
| Restart Redis | Revocations survive (AOF); rate limits reset (acceptable) | **Rehearsal** §9 |
| Outbox relay down 10 min | Events queue on documents; published on restart; alert "outbox backlog" fired | **Rehearsal** §9 (backlog metric, drain, event read back); alert `OutboxBacklog` in `deploy/prometheus/tests/alerts.test.yml` |
| Disk 90 % | Alert at 80 %; services keep running; Kafka retention trims | Host (owner) |
| Power cut simulation | Pis need manual LUKS unlock; runbook steps work; RTO measured | Host + Pis (owner) |

Alert rules are checked in CI (`promtool check config` + `test rules`). Found in P9: the production Prometheus config did not parse (unquoted `${ENV}` in a flow mapping) and the MongoDB/Kafka/Redis exporters it scraped did not exist, so three alerts could never fire; both fixed.

## 15.8 Test environments and data

| Environment | Data | Notes |
|---|---|---|
| Local | Seed script (fake data, faker), fixed ids for tests | `compose.dev.yml`; Mailpit catches email |
| CI | testcontainers per test module; factories | No shared state between jobs |
| Staging | **Anonymised copy** of production (names, emails, phones, addresses masked; files replaced by placeholders) + synthetic volume for load tests | Started on demand; E2E and load runs; LAN-only access |
| Production | — | Smoke tests only (read-only + a test request created and cancelled by a test account) |

Rules: **no real personal data outside production**; test accounts are clearly named (`test-user-*@example.cimh`) and excluded from emails and reports.

## 15.9 CI gates

| Stage | Runs | Blocks merge / deploy if |
|---|---|---|
| PR | lint, type-check, unit, integration (testcontainers: Mongo RS, Redis, Kafka), contract (Schemathesis against `docs/api`), authz, component, SAST, dependency/secret scans, shellcheck + actionlint + compose render, SHOP/SIA build, **Playwright journeys J-01, J-08, J-10, J-11** and the personal-data journey (J-10 runs the real image pipeline: relay, Kafka, media-worker) (production builds against the dev stack), **SIA Mobile** JVM unit tests + Android lint (warnings fail) + debug/release build, a11y on components, **Lighthouse gate** (2026-11-25, `tools/perf/lighthouse-gate.mjs` in the e2e job: SHOP home, catalogue, a product, login at phone size + SIA sign-in, production builds; scores in the job summary, reports as an artifact) | Any failure; coverage below target; high/critical vulnerability; untested endpoint; Lighthouse accessibility below 100 or layout shift (CLS) above 0.1 (performance is reported, not gated) |
| Merge to `main` → staging | Image build + Trivy, cosign sign, platform rehearsal (`tools/infra/rehearsal`), deploy staging, E2E smoke (J-01, J-02, J-03, J-09) | Any failure → staging rollback |
| Nightly | Full E2E (all journeys, 3 browsers), instrumented Android, ZAP baseline, full dependency scan | Failure opens an issue (severity S2 by default) |
| Release candidate | Full regression, k6 performance, resilience subset, manual a11y, UAT sign-off (go-live) | Any S1/S2 open; performance targets missed |
| Production deploy | Health checks + smoke tests | Automatic rollback to previous SHA on failure |

## 15.10 Defect severity

| Severity | Definition | Examples | Release |
|---|---|---|---|
| **S1 Critical** | Security breach, data loss/corruption, platform down, money/commitment wrong | IDOR leak, oversold stock, wrong quote total, failed migration check | Blocks; fix immediately |
| **S2 High** | Core journey broken, no workaround | Can't accept a quote, can't scan in mobile | Blocks |
| **S3 Medium** | Feature impaired, workaround exists | Filter wrong, email link opens wrong tab | Allowed with a fix date |
| **S4 Low** | Cosmetic | Spacing, typo | Allowed |

## 15.11 Entry and exit criteria

**Release candidate entry:** all PR gates green; feature complete for the release's PRD scope; staging deployed; test data loaded.

**Go-live exit:**
- 0 open S1/S2; S3s have dates.
- Every PRD **Must** has ≥ 1 passing automated test (RTM 100 %).
- Performance and resilience targets met (or 64 GB decision taken).
- Authorisation suite 100 % of endpoints; DAST (authenticated ZAP full scan) no high; **Claude-run penetration test** (staging, ASVS L2) findings high+ fixed.
- 0 serious/critical axe issues; manual screen-reader pass done.
- Migration DR-3 green within 45 min.
- UAT signed by the product owner.

## 15.12 Traceability

The **Requirements Traceability Matrix** (Documentation Index #17, `RTM.md`) is generated from test tags: each test is tagged with the requirement ids it covers (`@req("O6")`, `@req("TR-AUTH-1")`, `@threat("T-12")`, `@journey("J-03")`). A CI job builds the matrix (requirement → tests → last result) and fails the release gate if a Must has no passing test.

## 15.13 Roles

| Role | Responsibility |
|---|---|
| Developers | Unit, integration, contract, component tests with every change; tags for traceability |
| QA / tech lead | Authz matrix, E2E suites, performance and resilience runs, release sign-off on quality |
| Staff (stores) | UAT scenarios for SIA and Mobile |
| Admins | UAT for approvals, organisations, settings |
| CIMH staff as "customers" | UAT for SHOP journeys, using test customer accounts in fictitious test organisations on staging (not their own `@cimh.edu.bb` accounts, which can't request) |
| **Claude (Claude Code)** + tech lead | **Penetration test** before go-live and yearly: Claude runs it against **staging only**, under a written scope and authorisation from the owner (targets, accounts, time window, no production, no DoS). Covers the OWASP ASVS Level 2 checklist, authenticated ZAP full scan, manual probes of every SECURITY T-xx threat (IDOR, token reuse, agreement forgery, upload abuse, injection). Findings are filed as S1–S4 issues; the tech lead reviews and signs off |

## 15.14 Questions

| # | Question | Outcome |
|---|---|---|
| 1 | Which member-state organisations join UAT? | **Resolved:** none. CIMH staff test the customer journeys with test accounts. Risk: real-customer usability issues may only appear after launch, so collect feedback in the first month (a SHOP feedback link). |
| 2 | Which warehouse Android device? | **Resolved:** **Samsung Galaxy Note 10+ (SM-N975U1)**. It's the physical test device, alongside the Android 12 emulator (minimum supported). |
| 3 | External penetration test? | **Resolved:** no budget. **Claude performs the penetration test** on staging (scope and authorisation in writing) plus ASVS L2 + authenticated ZAP. Residual risk (not independent) in SECURITY R7. |
