# 6. Security

[← Workflows](05-workflows.md) · [Manual home](README.md) · [Next: Deployment and operations →](07-deployment-operations.md)

Source: [Security and Threat Model](../SECURITY.md), [TAD §8](../TAD.md), [TRD §4.2, §5](../TRD.md).

## 6.1 Login and tokens

Every service checks every token itself, against the issuer's public keys. Who issues it depends on the set-up ([Chapter 3](03-architecture.md#two-set-ups)). **Own mode** (development, CI, staging demo):

![Login, refresh and revocation](images/18-auth-tokens.svg)

| Item | Design |
|---|---|
| Issuer | identity-svc only |
| Passwords | ≥ 12 characters; checked against known-breached passwords (Have I Been Pwned, sending only a short hash prefix); hashed with **Argon2id**; legacy hashes upgraded at next login |
| Lockout | 5 failed attempts → 15 min lock, longer each time it repeats |
| Signing | **ES256**; services verify tokens themselves using the cached public keys (JWKS) |
| Access token | 15 min; claims `iss`, `sub`, `aud`, `roles`, `org_id`, `sid`, `jti`, `iat`, `exp`; no email or name. Audience and roles together give the rights |
| Refresh token | 7 days; a **new one is issued on every use**; reusing an old one revokes the whole session |
| Web | `HttpOnly; Secure; SameSite=Lax` cookies + CSRF token |
| Mobile | `Authorization: Bearer`; tokens stored in Android Keystore |
| Revocation | Revoked `jti`s kept in Redis until they expire; checked on every request |
| Admin MFA | Authenticator-app codes (TOTP), **required** for admins; admin sessions ≤ 8 h |
| Between services | Each service is an OAuth client and fetches a 15-minute token; the called endpoint checks its scope |

**Suite mode** (production, not deployed yet):

![Suite mode: sign-in and session check](images/32-suite-sign-in.svg)

| Item | Design |
|---|---|
| Issuer | The suite's sign-in service, for people and for services. Passwords, lockout and the second factor (required for all staff) are its own |
| Web | A cookie with a random **session handle** (`stores_session`, `sia_session`), never a token. Changes need the CSRF token and the app's own `Origin` |
| Mobile | Signs in in the phone's browser, returns with a one-time code (60 s, PKCE), then holds a handle, sealed in the Android Keystore |
| Session | Kept by identity-svc in MongoDB, tokens encrypted. Lasts just under 7 days from the sign-in |
| Every API call | The gateway asks identity-svc for the session's token and puts it in the `Authorization` header, whatever the client sent there |
| Refresh | On the server, by one process at a time |
| How access ends | The session is deleted: on sign-out, or when the sign-in service reports a sign-out or suspension. No revocation list |
| Sign-in service down | Signed-in work continues until the token runs out (at most 15 min), then answers 503. Sessions survive |

What this means for the threats below is in 6.7.1.

## 6.2 Authorisation

- Every endpoint declares the role it requires.
- Every data access is checked against **ownership** (or organisation, for customers viewing requests). The caller's identity is passed into every data-access function, so the check can't be skipped by accident.
- Automated tests try to access other users' data using their ids (IDOR tests).
- The role matrix is in [Chapter 2.1](02-users-roles-apps.md#21-roles).

## 6.3 Controls

| Area | Control |
|---|---|
| Input | Pydantic models reject unknown fields; search text is escaped; field names come from an allowed list; **no dynamic code execution** (the legacy `eval` calls are removed) |
| Transport | TLS 1.2+ only; HSTS; CSP; `X-Content-Type-Options`; `frame-ancestors`; `Referrer-Policy` |
| Network | MongoDB, Kafka and Redis on an internal Docker network; MongoDB port open only to the Pis and the host; replica set members authenticate to each other (keyfile/x.509) over TLS |
| Rate limits | nginx (20 requests/s for the API in general; 5 requests/min for auth; suite mode: 30 sign-in starts and returns per minute) + per-account limits in Redis |
| Secrets | Never in git or images; Docker secrets / `.env` with `0600` permissions; separate database user for each service; rotated yearly and immediately after any exposure |
| Files | Content type checked from the file itself; 20 MB limit; re-encoding; UUID names; permission-checked `X-Accel-Redirect` |
| Email | Templates escape every value; SPF, DKIM and DMARC set up on the CIMH mail domain |
| Supply chain | CI: pip-audit, npm audit, Semgrep, Bandit, Trivy, gitleaks; high or critical findings block merging |
| Audit | Security-relevant actions → `audit.events` → `auditlog` (can only be added to) |
| Logs | No passwords, tokens or full personal data in logs |

## 6.4 Immediate actions carried over from the old system

| Item | Status |
|---|---|
| `eval()` on request data removed from the Flask app | Done (interim fix) |
| Login required on user-profile and order-file routes; ownership checks added | Done (interim fix) |
| Token check failures now deny access; logged-out tokens now rejected | Done (interim fix) |
| Rotate every secret in `SIA/.env` and the MongoDB admin password shared in chat | **To do before go-live** |
| Remove customer PDFs, uploads, databases and logs from the app folders | To do |

<!-- threat-model (generated from SECURITY.md) -->

## 6.5 Assets

| # | Asset | Where | Sensitivity | Why it matters |
|---|---|---|---|---|
| A1 | Account credentials and sessions (password hashes, refresh tokens, MFA secrets) | `accounts`, Redis | **Critical** | Account takeover, admin takeover |
| A2 | Personal data (names, emails, phones, addresses, organisation, IPs) | `accounts`, `orders` (`customerSnapshot`, `shipTo`, `billTo`), `auditlog` | **High** | Privacy law (Barbados Data Protection Act 2019), trust |
| A3 | Signed payment agreements and quotes | File volume, `orders.agreement` | **High** | Legal commitment to pay; financial dispute evidence |
| A4 | Pricing and supplier data (cost, supplier names, purchase orders, exchange rates) | `product.cost`, `orders.quotes`, `purchaseOrders` | **High** | Commercial confidentiality |
| A5 | Stock integrity (units, reservations, history) | `storage`, `history`, `stock` | **High** | Theft concealment, overselling |
| A6 | Request status integrity (who accepted what, when) | `orders.history`, `auditlog` | **High** | Non-repudiation of acceptance |
| A7 | Service secrets (DB users, JWT signing key, SMTP, service credentials, backup keys) | `.env` / Docker secrets | **Critical** | Full compromise |
| A8 | Availability of SHOP/SIA/Mobile | Main host | Medium | Operations stop |
| A9 | Backups | Pi B → other CIMH site | **Critical** | Recovery and also a full copy of A1–A6 |

## 6.6 Threat actors

| Actor | Motivation | Capability |
|---|---|---|
| Opportunistic internet attacker / bot | Credential stuffing, scraping, spam, crypto-mining | Automated tools, leaked password lists |
| Malicious registrant | Get access to pricing, impersonate an organisation | Can register; must pass admin approval |
| Approved customer acting outside their rights | See other organisations' requests or quotes; tamper with acceptance | Valid `user` token |
| Insider (staff) | Hide theft (stock manipulation), leak supplier pricing | Valid `staff` token, physical access to the warehouse |
| Compromised staff/admin device or account | Anything that account can do | Stolen session or phished password |
| Network attacker on the CIMH LAN | Intercept or attack the Pis and MongoDB | LAN access |
| Supply-chain attacker | Malicious dependency, image or skill | Code execution in build or runtime |

## 6.7 Trust boundaries and data flows

![Trust boundaries](images/29-trust-boundaries.svg)

| Boundary | Crossing | Protection |
|---|---|---|
| **TB1** Internet → nginx | All client traffic | TLS 1.2+, HSTS, rate limits, request size limits, security headers |
| **TB2** nginx → services | `/api/*` proxied | Internal network `app`; services still authenticate every request (no trust in nginx headers other than `X-Forwarded-*` from the known proxy) |
| **TB3** Service → service | Internal HTTP | Service tokens (15 min, one client per service, the scope is checked), `/internal/*` never routed by nginx |
| **TB4** Services → data (MongoDB, Kafka, Redis) | Queries, events | `data` network is internal; per-service MongoDB users with least privilege; Kafka/Redis passwords; no host ports published |
| **TB5** Main host ↔ Pis | Replication | TLS + keyfile/x.509; firewall allows only the 3 fixed IPs |
| **TB6** Host / Pi B → other CIMH site | Backups | restic (encrypted client-side), append-only credentials |
| **TB7** Developer / CI → production | Deploys | GitHub Actions, protected branch, environment approval, SSH deploy key limited to `docker compose` |
| **TB8** Mobile device ↔ API | Offline queue | Keystore-encrypted tokens; queued scans hold no personal data |

### 6.7.1 With the suite's sign-in service (`AUTH_MODE=suite`)

**What we trust the sign-in service with.** It decides who a person is, checks the password and the second factor, and gives the roles. A mistake or a break-in there is a break-in here: whoever controls its signing key can be anyone in SHOP and SIA. We limit this in three ways:
- Every service still checks signature, issuer, audience and expiry of every token itself. A token made for another application is refused.
- Roles are read only from the audience they belong to: a SHOP token never gives staff rights.
- Ownership checks (T-12), quotes, stock rules and the audit log stay in the platform.

**Boundaries that change:**

| Boundary | In suite mode |
|---|---|
| **TB1** Internet → load balancer → gateway | The load balancer ends TLS. The gateway speaks HTTP and believes `X-Forwarded-For` only from the addresses in `GATEWAY_TRUSTED_PROXIES`. Its ports must be closed to everyone else by the host firewall |
| **TB2** Gateway → services | The gateway asks identity-svc about the session of every API call, **removes any `Authorization` header the client sent** and puts the token there. Services still verify the token |
| **TB3** Service → service | Tokens come from the sign-in service; each service has its own client secret |
| **TB4** Services → data | Shared database and broker, over TLS, with this platform's own users. Service users hold no schema rights; the schema step has its own user |
| **TB5** Main host ↔ Pis | Does not exist |
| **TB9** identity-svc ↔ sign-in service | Sign-in, refresh, service tokens, approvals, profile. Client secrets; answers verified against its published keys |
| **TB10** Sign-in service → gateway | `POST /auth/backchannel-logout`: allowed only from `GATEWAY_BACKCHANNEL_ALLOW`, and the logout token's signature is verified |
| **TB11** Host 2 → host 1 | ClamAV (port 3310) has no sign-in of its own: the firewall must admit only host 2 |

**What browsers and phones hold.** A random session handle, never a token. MongoDB keeps a SHA-256 of the handle and the tokens encrypted with `DATA_KEY`, so a copy of the database gives nobody a session.

| | Browser | SIA Mobile |
|---|---|---|
| Handle | Cookie `stores_session` (SHOP) or `sia_session` (SIA): `HttpOnly; Secure; SameSite=Lax`, this host only, path `/api` | Sealed with a key in the Android Keystore; sent as `Authorization: Bearer` |
| Protection against forged requests | Every change needs the CSRF token in a header **and** the app's own `Origin`; otherwise 403 `CSRF_FAILED` | Not needed: no cookie is sent |
| How it is obtained | Sign-in with `state`, `nonce` and PKCE, tied to the browser that started it by a short-lived cookie | A one-time code (60 s, stored as a hash) that comes back through the app's own link and works only with the app's PKCE secret |
| How it ends | Signing out, a sign-out or suspension at the sign-in service, or just under 7 days | The same |

**Who owns the identity threats (6.8 and T-12) in suite mode:**

| ID | Owner | What stays here |
|---|---|---|
| T-01 Password guessing | Sign-in service | 30 sign-in starts and returns per minute per address at the gateway |
| T-02 Finding out who has an account | Sign-in service | SHOP and SIA have no sign-in or sign-up form |
| T-03 Stolen refresh token | **Shared** | Refresh tokens never leave the server; a lease keeps two processes from using one twice, which the sign-in service would treat as theft |
| T-04 Admin takeover | **Shared** | The second factor is the sign-in service's. The platform audits every admin action; admin sessions are not shortened to 8 h |
| T-05 False claim of an organisation | **Shared** | A Stores admin decides every sign-up in SIA, `@cimh.edu.bb` included. The admin role cannot be given there |
| T-06 Forged token | **Shared** | The same check in every service (T-06). The signing key is the sign-in service's |
| T-07 Code guessing | Sign-in service | – |
| T-08 Denied acceptance | Platform | Unchanged |
| T-09 Suspended user keeps working | **Shared** | Suspension happens there. Its logout call deletes the sessions at once. Should that call be lost, the refresh is refused, so access ends within 15 minutes |
| T-10 Session theft by script | Platform | Unchanged, and a script finds no token |
| T-11 Forged cross-site request | Platform | CSRF token and `Origin`, checked in one place (the session check) |
| T-12 Reading other people's data | Platform | Unchanged |

**New risks:** the sign-in service being down stops all signed-in work after at most 15 minutes (TAD §12, R9). `DATA_KEY` must be the same on both hosts (replacing it: 6.10). The erasure of an account is confirmed by typing its email, because the platform no longer knows a password; the endpoint still needs an admin.

## 6.8 Threats and controls (STRIDE)

Status: ✅ designed (in TAD/TRD/API) · 🛠 build task · ⚠ residual risk accepted / needs decision.

### 5.1 Identity and access (identity-svc, login)

| ID | STRIDE | Threat | Risk | Controls | Status |
|---|---|---|---|---|---|
| T-01 | S | Credential stuffing / brute force on `/auth/login` | H | nginx 5 req/min/IP on auth; per-account lockout after 5 failures (15 min, increasing; wrong TOTP codes count, a reused right code does not: it only answers an exact match of a code valid seconds ago, `MFA_CODE_REUSED`, 2026-11-25); Argon2id; breached-password check at sign-up/reset; generic error messages | ✅ |
| T-02 | S | Account enumeration via register / forgot / login responses | M | Register and forgot always return 202; login uses the same error for unknown email and bad password; timing-equalised hashing | ✅ |
| T-03 | S | Stolen refresh token reused | H | Rotation on every refresh; **reuse detection revokes the whole session family**; HttpOnly cookies (web), Keystore (mobile) | ✅ |
| T-04 | S | Admin account takeover | H | **TOTP MFA required for admin** (TRD TR-AUTH-9, Must); admin sessions 8 h max; audit of every admin action; alert on admin login from a new IP | ✅ |
| T-05 | S/E | Malicious registrant claims a member organisation | M | **Admin approval** with organisation link; domain match hint; `@cimh.edu.bb` auto-approve only after email verification and **no request rights** | ✅ |
| T-06 | E | JWT forgery / algorithm confusion | H | ES256 only; library pinned to `alg=ES256`; header `typ: at+jwt` required; key from JWKS by `kid`; `exp`, `iss`, `aud` checked; the role is accepted only from the audience it belongs to | ✅ |
| T-07 | S | Verification / reset code guessing | M | 6 digits, hashed, 15 min, 5 attempts (then `CODE_ATTEMPTS_EXCEEDED`), 3 resends/hour, rate-limited endpoint; a reset checks the new password before the code, so a refused password never uses the code up (2026-11-26) | ✅ |
| T-08 | R | User denies having accepted a quote | M | Acceptance records user, time, IP **and the signed agreement file** (SHA-256), stamped with the quote version it was signed for; `auditlog` (insert-only) | ✅ |
| T-09 | E | Suspended user keeps working with a live token | M | Suspension writes revoke-all marker in Redis, checked on every request | ✅ |
| T-10 | I | Session theft via XSS | H | No `v-html` with user data (lint rule); strict CSP (`script-src 'self'`, no inline, no eval; named explicitly since 2026-11-25, and Zod runs `jitless` so it never probes `new Function`, which Chrome reported as a violation on every page); HttpOnly cookies; DOMPurify for any rich text | 🛠 |
| T-11 | T | CSRF on cookie-authenticated changes | H | `SameSite=Lax` + double-submit `X-CSRF-Token` on POST/PUT/PATCH/DELETE (header equal to any `csrf_token` cookie, so a stray same-name cookie from another app on the host breaks nothing; a planted one could already match, so no weaker) | ✅ |

### 5.2 Authorisation and data access (all services)

| ID | STRIDE | Threat | Risk | Controls | Status |
|---|---|---|---|---|---|
| T-12 | I/E | **IDOR**: reading another user's/organisation's request, files, profile by changing an id (present in legacy) | **H** | Caller identity passed into every repository call; queries always filtered by `customer` / `organisationId` for `user`; hidden = 404; **automated IDOR tests per endpoint** in CI | ✅ design · 🛠 tests |
| T-13 | E | Customer calls staff endpoints | H | Role declared per route (decorator), deny by default; contract tests assert 403 for each role | ✅ |
| T-14 | I | Over-exposure of fields (cost, supplier, serials) to customers | H | Separate response models (`ProductPublic` vs `ProductStaff`); `xuser` view projects public fields only; snapshot tests on customer responses | ✅ |
| T-15 | E | Mass assignment (setting `role`, `status`, `version`, `cost` via PATCH) | H | Pydantic `extra="forbid"`; separate input models without privileged fields | ✅ |
| T-16 | T | Same-organisation colleague accepts or cancels someone else's request | M | Only requester or admin may act; org members are read-only | ✅ |
| T-17 | T/R | Insider manipulates stock to hide theft | M | Every stow/pick/relocate in `history` with user + time; picks need a reason or a reserved request; low-stock + reconciliation report; no delete endpoints for units | ✅ · ⚠ periodic stock-take process (organisational) |
| T-18 | T | Staff alters a sent quote or acceptance after the fact | M | Quotes are versioned and append-only; acceptance immutable; status changes conditional + audited | ✅ |

### 5.3 Input handling (all services)

| ID | STRIDE | Threat | Risk | Controls | Status |
|---|---|---|---|---|---|
| T-19 | E | **Code injection via `eval`** (present in legacy Flask: 13 places) | **Critical** | No dynamic evaluation anywhere; Bandit/Semgrep rule bans `eval`/`exec`/`pickle` on input | ✅ legacy fixed (Phase 0) · ✅ v2 rule |
| T-20 | T/D | **NoSQL/regex injection, ReDoS** (legacy unescaped `$regex`, user-controlled field names) | H | Text index search; any regex built from escaped input and anchored; field names from allow-lists only; operators (`$`-keys) rejected in input | ✅ |
| T-21 | T | Template injection in emails (legacy f-string HTML) | M | Jinja2 with autoescape; never build HTML by string concatenation | ✅ |
| T-22 | D | Oversized payloads, deep JSON, huge pages | M | nginx `client_max_body_size 20M`; JSON size/depth limits; `limit` ≤ 100 | ✅ |

### 5.4 Files (document-svc, media-worker, nginx)

| ID | STRIDE | Threat | Risk | Controls | Status |
|---|---|---|---|---|---|
| T-23 | E/T | Malicious upload (polyglot PDF, script, path traversal filename) | H | Type checked by magic bytes; allow-list PDF/JPEG/PNG/WebP; random UUID names; never use user filename in paths; images re-encoded; PDFs stored as data only, never rendered server-side except by our own generator | ✅ |
| T-24 | I | Downloading another customer's signed agreement/quote | H | Permission check per download (owner/org or staff) before `X-Accel-Redirect`; `/_protected/` is `internal` in nginx | ✅ |
| T-25 | T | Forged signed agreement (customer uploads an unsigned or edited PDF) | M | Staff verification required before purchasing; agreement PDF carries request id, quote version, total and a hash of the generated file printed in the footer; SHA-256 of the upload stored | ✅ · ⚠ no cryptographic e-signature (manual signature accepted by business decision) |
| T-26 | D | Image-processing bombs (decompression bombs, huge dimensions) | M | Pillow `MAX_IMAGE_PIXELS`; size limit; media-worker isolated with memory limit and timeout | ✅ |
| T-27 | E | Malware in uploads reaching staff machines | M | ClamAV scan in document-svc before files become downloadable (quarantine on hit, fail closed if clamd is down); type from magic bytes; images re-encoded. Built in P6, EICAR test passes. **Staging-lite does not scan** (no memory; owner decision 2026-11-08) | ✅ (TR-SEC-6) |

### 5.5 Messaging, data stores and infrastructure

| ID | STRIDE | Threat | Risk | Controls | Status |
|---|---|---|---|---|---|
| T-28 | S/T | Unauthenticated access to MongoDB/Kafka/Redis | **H** | No published ports on `data` network; MongoDB auth + per-service users; Kafka SASL/SCRAM; Redis ACL user + password; firewall | ✅ (TR-SEC-7) |
| T-29 | T | Forged event injected into Kafka | M | Only service principals can produce, per-topic ACLs (producer = owning service only); consumers validate schema | ✅ (TR-SEC-7) |
| T-30 | I | Sniffing replication traffic on the LAN | M | MongoDB TLS between members; Pis, host on a **dedicated VLAN** | ✅ (TR-SEC-12) |
| T-31 | T/D | Physical theft or tampering of a Raspberry Pi (holds a full DB copy) | M | Pis in a locked rack/room; **encrypted disk (LUKS)** on Pi SSDs; MongoDB encrypted storage not available in Community, so rely on LUKS | ✅ (TR-SEC-10) |
| T-32 | I | Backup theft at the other site | H | restic encryption (key held separately); append-only repo credentials; quarterly restore test | ✅ |
| T-33 | D | DoS / traffic flood | M | nginx rate limits and connection limits; health-checked services; CIMH upstream/ISP protection | ⚠ no WAF/CDN by decision |
| T-34 | E | Container escape / over-privileged containers | M | Non-root users, read-only root FS, `cap_drop: ALL`, `no-new-privileges`, no Docker socket mounts, GPU only for media-worker | ✅ (TR-SEC-8) |
| T-35 | I | Secrets leaked in logs, images, git | **H** | No secrets in git/images (gitleaks in CI); Docker secrets / `0600` env files; log redaction of tokens, passwords, codes | ✅ |

### 5.6 Supply chain and delivery

| ID | STRIDE | Threat | Risk | Controls | Status |
|---|---|---|---|---|---|
| T-36 | T/E | Malicious or vulnerable dependency (PyPI/npm) | H | Lockfiles; pip-audit / npm audit / Trivy in CI (high/critical block); Dependabot; minimal images | ✅ |
| T-37 | T | Malicious Claude Code skill or tooling in the repo | M | Third-party skills reviewed before install (done 2026-11-06); `skills-lock.json` pinned; review diffs on update | ✅ |
| T-38 | E | Compromised CI → production | H | Protected `main`; required reviews; production environment needs manual approval; deploy key can only run the deploy script; images signed (cosign) and verified on pull | ✅ (TR-SEC-9) |

### 5.7 Mobile

| ID | STRIDE | Threat | Risk | Controls | Status |
|---|---|---|---|---|---|
| T-39 | I | Lost/stolen staff phone | M | Tokens in Keystore; app lock with device credential after 5 min inactivity; admin can revoke sessions (suspend / logout-all) | ✅ (TR-SEC-11) |
| T-40 | T | Replayed or tampered offline scans | L | Idempotency key per scan; server re-validates everything; queue holds no tokens | ✅ |
| T-41 | I | Traffic interception on warehouse Wi-Fi | M | HTTPS only (`cleartextTrafficPermitted=false`); certificate pinning (built: ISRG Root X1, X2 and Root YE, pin set expiring 2027-12-31 so a CA change can't lock staff out; pins are roots rather than intermediates because Let's Encrypt rotates intermediates; CIMH CA added if production uses one) | ✅ (TR-SEC-11) |
| T-42 | S/I | Cross-site WebSocket hijacking of the announcement socket | M | Origin must be SHOP/SIA (else HTTP 403); only announcements travel on it; `app=sia` needs a verified staff cookie (in suite mode the token the gateway adds), closed 4401 at token expiry | ✅ (2026-11-23) |
| T-43 | D | Socket exhaustion on catalog-push | M | `limit_conn 20` per address, `PUSH_MAX_SOCKETS` per worker (1013 → polling), own container + memory limit, alert `PushSocketsNearCap` | ✅ (2026-11-23) |
| T-44 | T | Script or phishing link in an announcement | M | Admin + MFA, audited; plain text only; links https, site path or a checked product; confirm before publishing; End now everywhere at once | ✅ (2026-11-23) |
| T-45 | T/R | An issued invoice silently changed or withdrawn | M | One current invoice per kind; every save a new revision (earlier PDFs kept, staff-only); audited; read-only once paid, then only an admin can void (with a reason); voided numbers stay used | ✅ (2026-11-24) |

## 6.9 Legacy application findings (Flask, running until cut-over)

| Finding | Severity | Status |
|---|---|---|
| `eval()` on request data (13 places) → remote code execution | Critical | **Fixed** (Phase 0, uncommitted) |
| Unauthenticated routes: product image add/delete, upload, decode, QR batch, barcode, `user/items` | High | Partly fixed (`user/<id>`, order files); **remaining routes still open** |
| IDOR: user id taken from URL/body on most routes | High | Partly fixed; **systemic: only fully fixed by v2** |
| Token verification failed open on errors; logout didn't revoke | High | **Fixed** (Phase 0) |
| Regex injection / ReDoS in search | Medium | **Fixed** (escaped) |
| Test email route to a personal address (`/send/<code>`) | Medium | **Removed** |
| `DEBUG=True` in production `.env`; hard-coded fallback `SECRET_KEY` | High | Fallback removed; **set `DEBUG=False` in production** |
| Real credentials in `SIA/.env` on disk; customer PDFs, uploads, DBs, logs inside app folders | High | **Open** |
| TLS 1.0/1.1 enabled, `listen 443` without `ssl` in nginx | Medium | TLS fixed in config; **verify TLS termination** |

**Rule during transition:** the Phase 0 fixes must be committed and deployed now; the remaining open legacy routes get `@jwt_required()` + ownership checks or are disabled before v2 traffic starts.

## 6.10 Secrets management

| Secret | Holder | Storage | Rotation |
|---|---|---|---|
| JWT signing key (EC P-256, ES256); own mode only | identity-svc | Docker secret | Yearly; JWKS publishes old + new keys during overlap |
| MongoDB users (`svc_*`, `admin_ops`, `svc_backup`) | Each service / ops | Docker secrets | Yearly + on staff change |
| Kafka SASL, Redis ACL | Services | Docker secrets | Yearly |
| Service client secrets (`SERVICE_SECRET`, one per service) | Each service, and whoever issues the tokens: identity-svc in own mode, the sign-in service in suite mode | Docker secrets | Yearly |
| Sign-in client secrets of SHOP and SIA (suite mode) | identity-svc and the sign-in service | Secret files | Yearly |
| `DATA_KEY` (encrypts TOTP secrets in own mode, session tokens in suite mode) | identity-svc, the same on both hosts | Secret file | After an exposure only. In suite mode: stop identity-svc on both hosts, replace the key on both, start again. Everybody signs in again: a session made with the old key answers 401 and is removed when its time is up. **A host started with a wrong key ends the session of every browser that reaches it**: compare the key's checksum on both hosts before a start. identity-svc logs `a session cannot be opened with this DATA_KEY` |
| SMTP (CIMH mail) | notification-svc | Docker secret | Per CIMH IT policy |
| restic repository key | Backup job + **offline copy in a safe** | Pi B secret file + paper/USB in safe | Never lost; change on custodian change |
| TOTP secrets | identity-svc (encrypted field) | MongoDB, encrypted with a key from Docker secret | On reset |
| GitHub deploy key, GHCR token | CI | GitHub encrypted secrets / environment | Yearly |

**Immediate actions (before go-live):**
1. **Rotate** every credential in `SIA/.env` and the MongoDB `cimhAdmin` password (shared in chat for **both** 127.0.0.1 and 172.16.0.203).
2. Create a **read-only** MongoDB user for analysis/migration dry runs; stop using `cimhAdmin` for scripts.
3. Remove `.env` from any copy outside the server; confirm it was never committed (`git log -p -- .env`).

## 6.11 Roles and permissions

Authoritative matrix: [API README §3](../api/README.md#3-roles-and-access). Summary: `user` (own + organisation read; act on own), `user@cimh.edu.bb` (browse only), `staff` (operations), `admin` (operations + accounts, organisations, settings, audit). Deny by default; hidden resources return 404.

## 6.12 Logging, monitoring and audit

| What | Where | Retention |
|---|---|---|
| Security-relevant actions (login success/fail, lockout, MFA, approvals, role changes, suspensions, status changes, file deletes, settings) | `auditlog` (insert-only) | Indefinite |
| Request logs (method, route, status, duration, userId, traceId; **no bodies, tokens or passwords**) | Docker logs | 10 × 50 MB rotation |
| Security alerts (Alertmanager → email) | — | — |

**Security alert rules (TRD TR-OBS-3):** > 20 failed logins/min overall; any account lockout of an admin; admin login from a new IP; token-reuse detections; 403/404 spikes from one user (IDOR probing); ClamAV hit; backup older than 26 h; replica-set member down.

## 6.13 Privacy (Barbados Data Protection Act 2019)

| Principle | How the platform meets it |
|---|---|
| Lawful purpose and minimisation | Only data needed to supply items: name, email, phone, organisation, addresses; no IDs, no payment data |
| Transparency | Privacy notice at sign-up (Privacy Policy, doc #30); purposes listed |
| Retention | BSD §8: rejected/expired accounts deleted after 90 d; carts 180 d; financial records kept |
| Data subject rights | Access: self-service download or by an admin; erasure: the person asks (password), an admin erases; personal data removed, `[deleted]` replacement in requests, audit kept (BSD §8) |
| Security | This document |
| Sharing | Same-organisation visibility (disclosed at sign-up); carriers receive name/address/phone; no third-party analytics or trackers |
| Breach notification | Incident Response Plan (doc #25): assess within 24 h, notify the Data Protection Commissioner and affected people without undue delay where required |
| Location | All data on CIMH premises (host, Pis, other CIMH site); no cloud processors |

## 6.14 Vulnerability management and testing

| Activity | When | Tool / owner |
|---|---|---|
| Dependency, image, secret scanning | Every PR + nightly | pip-audit, npm audit, Trivy, gitleaks |
| SAST | Every PR | Semgrep (OWASP + custom rules: no `eval`, no `v-html`, no raw `$regex`), Bandit |
| Authorisation tests (IDOR, role matrix) | Every PR | pytest contract tests generated from the API role table |
| DAST | Before each release (staging) | OWASP ZAP baseline + authenticated scan |
| Penetration test | Before go-live, then yearly | **Performed by Claude (Claude Code)** against **staging**, under a written scope/authorisation from the owner (no production, no DoS): OWASP ASVS L2, authenticated ZAP full scan, manual exploitation attempts for every T-xx threat; tech lead reviews findings; scope = SHOP, SIA, API, Mobile |
| Patch windows | Monthly (OS, Docker, images); critical within 72 h | Ops |
| Security review gate | Pre-launch | Checklist = every T-xx row ✅ or accepted ⚠ with sign-off |

## 6.15 Residual risks and decisions

| # | Risk | Recommendation | Outcome |
|---|---|---|---|
| R1 | No WAF/CDN (decision: nginx only) → limited DDoS protection | Accept; rely on rate limits + ISP; revisit if attacked | **Accepted** |
| R2 | Signed agreements are hand/scan signatures, not cryptographic e-signatures | Accept (business decision); staff verification + hashes | **Accepted** |
| R3 | Main host single point of failure (also a security availability risk) | Accept (documented in TAD R1) | **Accepted** |
| R4 | Pis on the general LAN | Put the 3 database machines on a dedicated VLAN | **Agreed**: TR-SEC-12 |
| R5 | MFA for admins is "Should" in TRD | **Make it Must** | **Agreed**: TR-AUTH-9 is Must |
| R6 | ClamAV, Kafka SASL/ACLs, Redis ACL, container hardening, cosign, LUKS on Pis, mobile cert pinning and app lock are not yet in the TRD | Add them to TRD as requirements | **Agreed**: TR-SEC-6 to TR-SEC-11 |
| R7 | No **independent** penetration test (no budget): the test is run by Claude within the project, so it may share the design's blind spots | Claude-run pen test (ASVS L2 + authenticated DAST + manual probes) with a fresh-context review; reconsider an external test if budget appears or after any incident | **Accepted** |

## Penetration test 2026-11

Run by Claude on the local dev stack and a local copy of the staging gateway, under a scope the owner approved (staging and real data were out of scope). Method: OWASP ASVS L2, ZAP API scans of all five services, and 80 repeatable probes (`tools/security/probes.py`). Ten findings:

| # | Severity | Finding | Status |
|---|---|---|---|
| F-01 | S2 | Production had no nginx/certbot, although rate limits, CSP, body size and protected downloads rely on them | Fixed: `deploy/nginx/` built and probed |
| F-02 | S2 | URL-encoded paths (`/%69nternal/`) passed the gateway's `/internal` block | Fixed (match the decoded URI) |
| F-06 | S2 | An admin without MFA got the staff catalogue view (costs, serials) on public endpoints | Fixed |
| F-07 | S2 | Every Redis restart caused bursts of 503s (stale connections, fail-closed revocation) | Fixed (shared retrying client) |
| F-03 | S3 | Locking an account revealed that the email exists (different status and timing) | Fixed |
| F-04 | S3 | Internal endpoints accepted any service, not just their callers | Fixed (per-route caller lists) |
| F-08 | S4 | No `Cross-Origin-Resource-Policy` header | Fixed |
| F-09 | S3 | Non-ASCII secrets, TOTP codes or CSRF tokens crashed a comparison (500) | Fixed (found by the contract tests) |
| F-10 | S3 | Integers beyond MongoDB's range (product fields, If-Match) crashed writes (500) | Fixed (found by the contract tests) |
| F-05 | S4 | Services trust `X-Real-IP` as sent (safe only behind the edge) | Accepted |

Held: JWT forgery (alg none, HS256 with the public key, edited claims), refresh-token reuse, mass assignment, same-organisation rules, idempotency per caller, paging tampering, upload type checks, revocation failing closed, mobile token storage and pinning.

