# 13. Data migration

[← Design system](12-design-system.md) · [Manual home](README.md) · [Next: Infrastructure →](14-infrastructure.md)

Source: [Data Migration Plan](../MIGRATION_PLAN.md). Moves the real data (reference DB `inventory` on 172.16.0.203, ~1.8k documents + files) into v2 in a single verified cut-over.

## 13.1 Purpose

How existing data moves from the legacy Flask system into v2 **without loss**: what moves, how each field is transformed, how it is checked, the dry-run schedule, the cut-over steps and how to roll back.

**Two targets.** The plan was written for the stand-alone stack with its own sign-in. Production will run behind the suite's sign-in service. The mapping, checks and order stay the same; what differs is in **13.4.1** (accounts and ids), at the end of **13.8** (runbook) and at the end of **13.9** (messages).

## 13.2 Source and target

| | Source (legacy) | Target (v2) |
|---|---|---|
| Database | `inventory` on 172.16.0.203, standalone | `inventory` on replica set `rs0` (host + 2 Pis) |
| Schema | Legacy (BSD "⟲/✖" fields) | BSD §5 |
| Files | `SIA/app/` on the legacy host: `invoices/`, `uploads/`, `tempquotations/`, `productImages/`, `qrcodes/` | `/srv/sia-data/{protected,public}` with UUID names |
| Login tokens | SQLite `database.db` (`Tokenlist`) | Not migrated: everyone logs in again |

### 2.1 Source inventory (counted 2026-11-06)

| Collection | Docs | Notes |
|---|---|---|
| `accounts` | 65 | 56 user / 6 staff / 3 admin; 9 `@cimh.edu.bb`; carts embedded |
| `product` | 83 | MET 49, EQUIP 19, RAD 12, PRO 3; sellable yes 48 / no 32 / **probono 3** |
| `storage` | 697 | 484 stowed, 213 picked; no duplicate barcodes |
| `orders` | 39 | 36 with `cart`, 3 with `ncicart`; complete 7, cancelled 1, paid 8; `shipping.method` free text |
| `history` | 860 | stow 639, orderpick 189, pick 32 |
| `misc` | 12 | departments, emails, fees, types, 2 project, 2 site, 4 location (with `shelves[]`) |
| `temp` | 0 | — |
| `products` | 0 | Empty legacy collection: **dropped** |
| `xuser` | view | Recreated (BSD §5.6) |
| **Total** | **~1,756 documents** | Plus files on disk (to be counted in dry run 1) |

## 13.3 Strategy

![Cut-over](images/22-legacy-transition.svg)

**One-time cut-over in a short maintenance window**, not a long parallel run.

| Option | Verdict |
|---|---|
| Run legacy and v2 in parallel on two databases with continuous sync | **Rejected:** the legacy app writes the old schema; two-way sync for status, carts and stock is complex and error-prone for ~1.8k documents |
| Point legacy Flask at the new schema | **Rejected:** would need rewriting legacy code |
| **Freeze → migrate → verify → switch → keep legacy read-only for rollback** | **Chosen:** small data (minutes to migrate), clean rollback, one source of truth at all times |

Consequence for [TAD §9.5](../TAD.md) (strangler): the **front-end/route switch** can still be staged during testing on staging, but **production data moves once**; at cut-over all `/api/*` routes go to v2 together, and `/sia/api/*` is switched off (read-only fallback kept for 30 days).

```
 Legacy (live) ──freeze──► final dump ──► migrate (scripts) ──► verify ──► go / no-go
                                                                      │
                                     go ──► switch nginx to v2 ──► smoke tests ──► open
                                  no-go ──► unfreeze legacy (nothing lost)
```

## 13.4 Tooling

| Item | Design |
|---|---|
| Runner | `tools/migrate/` Python package, run as a one-off container (`docker compose run migrate …`) |
| Steps | Ordered, **idempotent** scripts `m001_…py` … each with `plan()` (dry-run report), `apply()`, `verify()` |
| Modes | `--dry-run` (read source, write a report + would-be documents to a scratch DB) · `--apply` (write target) · `--verify` |
| Credentials | Source: **read-only** user `svc_migrate_ro` on 172.16.0.203 (create it; do not use `cimhAdmin`). Target: `svc_migrate` (`readWrite` on `inventory`), disabled after sign-off |
| Reports | `reports/migration/<run-id>/`: counts, mapping table of every free-text value, warnings, PII-free (ids only) |
| Validators | Target `$jsonSchema` at `moderate`/`warn` during apply (BSD §7), switched to `strict` after verify |
| Re-runnable | Target is wiped and rebuilt from the dump on every run until sign-off; never mutates the source |

### 13.4.1 Behind the suite's sign-in service

In production people will sign in through the suite's sign-in service (built, **not deployed yet**; TAD §3.1). Then **every account and organisation id changes** to the id the sign-in service uses, and no password is carried over. The converter does this with `--mode suite`; without it, it works as described in the rest of this plan.

| # | Step | Result |
|---|---|---|
| 1 | Dry run: `python tools/migrate/legacy_to_v2.py <export> <out> --mode suite` (`--suite-listing <file>`: accounts and organisations the sign-in service already has) | `report.json`, section `suite`, and `org-matches.local.json`. **Exit code 1 while customers without an organisation remain** (`assign` lists their ids) |
| 2 | An admin gives each of those customers an organisation (`--assign <file>`) and confirms organisations that already exist there (`--org-matches <file>`). Run step 1 again | Once nobody is left, the same command also writes `suite-import.json`: personal data, never commit or mail it |
| 3 | Import that file into the sign-in service (`--receipt-out <map>`) | A receipt, used as the map: old account → new id, old organisation → new id. It is also the way back |
| 4 | Convert: the command of step 1 with `--map <map>` and the **same** `--assign`, `--org-matches` and `--people` files, into an empty folder | The files to load. **Exit code 3 and nothing written** if an account or organisation is missing from the map |
| 5 | Load the data and the files | Data: `load_rs0.py` ([CUTOVER §5](../runbooks/CUTOVER.md)). Files: `load_files_rs0.py` ([CUTOVER §5](../runbooks/CUTOVER.md)), then the order service's upgrades once more |

**Who gets what:** customers become clients of SHOP. Staff get the three staff roles of SIA; admins get those and the administrator role. Staff who have an old request can also sign in to SHOP. Staff and admins belong to the organisation `CIMH`; customers with an institute address to `CIMH (customers)`.

**Who does not:** accounts whose address was never confirmed are left out, or imported disabled when a request, a unit or the history names them. An admin can disable or leave out single accounts (`--people <file>`). Of several accounts with one address one is kept. Old passwords cannot be used by the sign-in service.

**Formats:** the import file and the map are defined in one file, `tools/migrate/suite_accounts.py`, and were tried against the sign-in service's importer with made-up people (28 December 2026). The shared database has its own loaders, `tools/migrate/load_rs0.py` for the data and `load_files_rs0.py` for the files, and `dr1.py` has checks for `--mode suite` output; all three have been run on made-up data only (CUTOVER §5, G8 to G10).

## 13.5 Mapping by collection

Field-level targets are in the [BSD](../BSD.md). Order of execution follows dependencies.

### M01 `misc` (→ catalog reference data)
| Legacy | v2 |
|---|---|
| `id:"departments"` | `kind:"departments"`, `values[]` |
| `id:"types"` (dict) | `kind:"types"`, `values:[{key: MET…, label}]` (key = product code) |
| `id:"project"` (2 docs) | one `kind:"projects"` doc each: `id:"project:<code>"`, `code`, `name`, `active:true` |
| `id:"fees"` | `kind:"fees"`; `fee` int → `Money` (BBD) |
| `id:"emails"` (`registration/order/invoice/cancellation[]`) | `kind:"emailLists"`; members keep `account` → `accountId`; add empty `lowStock[]` |
| site docs (2) | `kind:"site"`, `id`=`barcode`, `name`, `country`, `address`, `active:true` |
| location docs (4) with `shelves[]` | `kind:"location"` (4 docs) **+ one `kind:"shelf"` doc per array entry** (`barcode`, `number` (Int64→int), `site`, `location`) |
| — | `kind:"settings"` with defaults (30 / 3 / 48 / 90 / 180) · `kind:"counter"` `product` = max(`product.number`) |

### M02 `organisations` (new) and `accounts`
The table is the own-sign-in target. With the suite's sign-in service: `id` and `organisationId` come from the map, `passwordHash`, `legacyPasswordHash` and `verifiedAt` are not written, and `country`, `department` and `phone` go to the sign-in service instead.

1. **Organisations** are created from distinct values found in `orders.shipto.organization` / `billedto.organization` and account data, normalised (trim, case-fold), **reviewed by an admin** in the dry-run report (merge duplicates, set country). CIMH itself becomes an organisation for `@cimh.edu.bb` accounts.
2. **Accounts:**

| Legacy | v2 |
|---|---|
| `id`, `email` (lower-cased), `firstname`, `lastname`, `role`, `department`, `image` | same |
| `password` (Werkzeug hash) | `legacyPasswordHash`; `passwordHash` empty until first login (TRD TR-AUTH-7 upgrade) |
| `emailconfirmed:true`, `registered` | `verifiedAt` = `registered` parsed (fallback `timestamp`) |
| — | `status: ACTIVE` (all 65); `isCimh` from email domain; `organisationId` from step 1 (customers without a match → **listed for admin to assign before go-live**) |
| `address[]` | `addresses[]` (structured where parseable; else `line1` = original text) |
| `site/sitename/location/locationname/shelf/shelfnumber` | `defaults{site,location,shelf}` (staff/admin only; dropped for customers) |
| `cart[]` | → M06 carts; removed from account |
| `timestamp` | `createdAt` |
| — | `statusHistory:[{to:"ACTIVE", by:"svc:migrate", at:<cut-over>, reason:"Migrated from legacy"}]`, `failedLogins:{count:0}`, `outbox:[]`, `version:1` |

### M03 `product`
| Legacy | v2 |
|---|---|
| `sellable:"yes"` | `sellable:true, probono:false` |
| `sellable:"no"` | `sellable:false, probono:false` |
| `sellable:"probono"` | `sellable:true, probono:true` (3 products) |
| `cost` float | `Money` Decimal128 (2 dp, BBD) |
| `images[]` (file names) | `images[]{fileId,url,w,h,primary}`: files copied by M08; first = primary |
| `keywords[]` | lower-cased, de-duplicated |
| other fields | unchanged; add `active:true`, `inStock` (computed from storage), `createdAt/updatedAt` = cut-over, `outbox:[]`, `version:1` |

### M04 `storage`
Unchanged fields + `assignedTo` (**mapped from legacy self-stow data**: units stowed to a person rather than a shelf become `assignedTo: <accountId>` and `stowed: false`; the exact field rule is listed in the DR-1 report), `updatedAt`. `reservedFor`/`reservedAt` are left absent (= free). Indexes rebuilt per BSD §5.8 (`barcode` **unique**).

Then build **`stock`** (BSD §5.11): one document per product with `productName`, `type`, `threshold`, `active` from `product`, counts computed from the migrated `storage`, `low`, `outbox: []` (no events at cut-over). Check: for every product, `available + reserved` = stowed, unpicked units.

### M05 `history`
| Legacy `operation` | v2 |
|---|---|
| `stow` | `stow` |
| `pick` | `pick` |
| `orderpick` | `pick` + `orderId` (from the matching `orders.cart[].picked` / `ncicart[].picked` entry by barcode and date) |

### M06 Carts (from `accounts.cart`)
Each non-empty `accounts.cart` → one `orders` document `id: CRT…`, `status: CART`, `customer`, `lines[]{productId, qty: count}` (product snapshots **not** copied from the legacy cart; rebuilt from `product`). Lines for inactive/unknown products are dropped and listed in the report.

### M07 `orders` (requests)
| Legacy | v2 |
|---|---|
| `cart[]` and `ncicart[]` both non-empty | **Split:** original id keeps the PAID lines (`type: PAID`); new id `ORD<hex>` for the Pro Bono lines (`type: PROBONO`); both get a `history` note linking the sibling |
| only `cart[]` | `type: PAID` |
| only `ncicart[]` | `type: PROBONO` |
| `cart[]/ncicart[]` `{id, count, picked[]}` | `lines[]{lineId, productId: id, qty: count, picked[]}` + product snapshot from `product`; legacy `cart[].cost` kept as `legacy.lineCost` |
| `complete:true` | `status: DELIVERED` |
| `cancelled:true` | `status: CANCELLED` (`cancellation.reason:"Cancelled in legacy system"`) |
| otherwise | **`status: SUBMITTED`** (decision); `legacy.paid` kept for staff reference |
| `customer` | same; `customerSnapshot` from legacy `firstname/lastname` + account email; `customerName` (first + last, else email) and `organisationName` (from the account's organisation) written too, since staff lists show them |
| — | `organisationId` from the customer's account (M02) |
| `ordered` | `submittedAt`, `createdAt` |
| `shipto` / `billedto` | `shipTo` / `billTo` (`organization` → `organisation`, `office` → `attention`) |
| `shipping.method` free text | `"FedEx"` → `FEDEX` · `"DHL"` → `DHL` · `"Hand delivered…"` → `HAND` (+ `note` = original text) · empty → no shipment · other → `HAND` + `note`, listed in report. The record becomes `shipments[0]` covering every line (source CIMH on Pro Bono, else null) |
| `shipping.tracking/cost/date` | `tracking`, `cost` (Money), `date` (string dates parsed; unparseable → report) |
| `shipping.cost1`, `total`, `shippingestimate` | `legacy.shippingCost1`, `legacy.total`, `legacy.shippingEstimate` (read-only) |
| `invoice{number…, date}` | `invoice` (date string → Date) |
| `files[]{file,name,type}` | `files[]{id, kind, name, mime, size, sha256, path}`: file copied by M08; `type` mapped to `kind` (`inv`→`invoice`, `ci`→`commercial_invoice`, other→`upload`) |
| — | `currency: "BBD"` for PAID (legacy prices are BBD), `null` for PROBONO; `version:1`; `history:[{to:<status>, by:"svc:migrate", reason:"Migrated from legacy"}]`; `outbox:[]` |

> Legacy orders have **no quotes or agreements**. SUBMITTED paid orders will be quoted in v2 normally (customers notified, see §9).

### M08 Files
| Source | Target | Rule |
|---|---|---|
| `SIA/app/productImages/*` | `public/products/<productId>/<uuid>.webp` (+@800, @320) | Re-encoded through the media pipeline (EXIF stripped) |
| `SIA/app/invoices/*.pdf`, `uploads/*`, `tempquotations/*` referenced by `orders.files[]` or by order id in the file name | `protected/orders/<orderId>/<uuid>.pdf` | SHA-256 recorded; **ClamAV scan** first; unreferenced files listed (not migrated unless an admin says so) |
| `SIA/app/qrcodes/*` | — | **Not migrated**: regenerated from shelf/site barcodes |
| `database.db`, `Spares.db`, logs | — | Not migrated; archived with the legacy backup |

### M09 Indexes, views, validators
Create every index in BSD §5 (incl. unique `accounts.email`, `storage.barcode`, cart partial index, text index); recreate `xuser` view (BSD §5.6); apply validators (`moderate` → `strict` after verify); drop `products`.

## 13.6 Verification (automated, every run)

| Check | Rule |
|---|---|
| Counts | accounts 65 → 65; product 83 → 83; storage 697 → 697; history 860 → 860; orders 39 → 39 + (number of split orders, expected 0–3) requests + carts = non-empty legacy carts; misc 12 → 12 − 4 locations-with-arrays + 4 locations + N shelves + settings + counter |
| Sums | Σ line qty per legacy order = Σ v2 line qty (incl. split sibling); count of picked units unchanged; stowed/picked unit counts unchanged (484/213) |
| References | every `storage.product` exists in `product`; every `orders.customer` exists in `accounts`; every `orders.lines.productId` exists; every `files[].id` has a file on disk with matching SHA-256; every non-CIMH ACTIVE customer has `organisationId` |
| Schema | 0 validator warnings on all collections before switching to `strict` |
| Enumerations | `status`, `type`, `carrier`, `sellable/probono` only take allowed values |
| Uniqueness | `accounts.email`, `storage.barcode`, one CART per customer |
| Spot checks (manual) | 10 random orders, 10 products, 10 units, 5 accounts compared side by side legacy UI vs v2 UI by a staff member |
| Login | Test accounts (one per role) log in with their **existing** password (legacy hash → Argon2id upgrade works) |

Go/no-go requires **all automated checks green** and the manual spot-check signed off.

## 13.7 Dry runs

| Run | When | Environment | Goal | Exit criteria |
|---|---|---|---|---|
| DR-1 | When M01–M09 first complete | Local / CI against a dump | Scripts run end-to-end; report reviewed | All scripts succeed; report lists every free-text mapping |
| DR-2 | After organisation review and fixes | Staging (main host, `sia-staging`) | Full rehearsal incl. files and ClamAV; v2 UI checks | All checks green; spot-check signed; timing measured |
| DR-3 | ≤ 7 days before cut-over | Staging, fresh dump | Final rehearsal with the exact runbook (§8) | Duration ≤ 45 min; zero manual fixes needed |

**DR-1 result (2026-11-10): pass.** `bash tools/migrate/dr1.sh db` converts the export (M01–M07 + `stock`), loads it into a throwaway MongoDB 8.0.30 replica set, runs M09 with the services' own index code and `xuser` view, and runs every automated check in §6 in **10 s**: 34 pass, 0 fail, 1 warning (after the validator fix below).

| Area | Result |
|---|---|
| Counts | accounts 65 → 59 (6 duplicate-email accounts merged); product 83, storage 697, history 860 unchanged; 39 orders → 39 requests (0 split: no legacy order mixed paid and Pro Bono lines) + 9 carts; 83 `stock` docs |
| Sums | unit states unchanged (484 stowed, 213 picked; no self-stowed units, so 0 `assignedTo`); line quantities 39/39 orders, 185 → 185 |
| References, enumerations, uniqueness | all pass |
| Mapping table | every free-text decision: country text → ISO (12 spellings), order state → status, `sellable` → booleans, shipping method → carrier (11 values), organisation text → organisation (24). Values that can hold names (shipping method, organisation text) are summarised in `report.json`; the full table is in `mappings.local.json` next to the export (git-ignored) |
| Warning | 29 active customers without an organisation: admins assign them before DR-2 (§9) |
| Validators | **found** missing in every service (first run); **built** the same day (BSD §7). Rerun: every migrated document satisfies its collection's validator (8 collections, 0 invalid); totals now 34 pass, 1 warning |
| Not covered by DR-1 | M08 files (checked by `files_to_v2.py` on its own output; 66 order uploads missing from the export), logins with existing passwords (need known passwords: DR-2), manual spot-check |

Each dry run produces a **Migration Dry-run Report** (Documentation Index #19).

## 13.8 Cut-over runbook (production)

Exact commands and the tooling still to build (G1–G6: production loaders, production count check, file loader, read-only source user, legacy maintenance page, missing uploads) are in `docs/runbooks/CUTOVER.md`. G1–G3 are built (`load_prod.sh`, `--verify-only`, `load_files_prod.sh`; first run in DR-2).

Window: a weekday **after 17:00 Barbados time**, 2 hours reserved (expected ~45 min). Customers and staff notified 5 working days ahead.

| T | Step | Owner |
|---|---|---|
| T-5 d | Announce maintenance window (email to all ACTIVE accounts + SHOP banner) | Admin |
| T-1 d | v2 production stack deployed and healthy with an **empty** database; DR-3 signed | Tech lead |
| T-0:00 | Enable **maintenance mode** on legacy nginx (SHOP/SIA show a maintenance page; `/sia/api` returns 503) | Ops |
| T-0:05 | Stop Flask (gunicorn); confirm no writes (`db.currentOp()`, last `history.date`) | Ops |
| T-0:10 | `mongodump` of source (read-only user) + copy legacy file folders; checksum both | Ops |
| T-0:20 | Run `migrate --apply` (M01–M09) into production `rs0` | Tech lead |
| T-0:35 | Run `migrate --verify`; review report | Tech lead |
| T-0:45 | Manual spot-check (staff member) + role logins | Staff + admin |
| T-0:55 | **Go / no-go** decision | Owner |
| T-1:00 | Switch nginx to v2 (`/api/*`, new SHOP/SIA builds); remove legacy routes; enable validators `strict` | Ops |
| T-1:05 | Smoke tests: login per role, browse, submit test request (then cancel), stow/pick a test unit, download a migrated invoice | QA |
| T-1:15 | Lift maintenance; post "We've upgraded" notice | Admin |
| T+1 h | Watch alerts (errors, logins, 403/404), keep legacy read-only VM/containers stopped but intact | Ops |

**With the suite's sign-in service** the runbook has the same order. What is different:

| T | Step | Owner |
|---|---|---|
| Before T-5 d | Dry run in suite mode until nobody lacks an organisation (§13.4.1, steps 1 and 2) | Admin + tech lead |
| T-5 d | The notice also says: you will set a **new password**; one account for every CIMH application (§13.9) | Admin |
| T-1 d | Staff send every scan that waits in a phone, then install the new app. **The old queue cannot be sent after the switch**: it belongs to account ids that no longer exist | Staff |
| T-1 d | Database roles applied, schema step run, services healthy on both hosts with an empty database (Chapter 14.15) | Tech lead |
| T-0:20 | Import the accounts into the sign-in service **without sending mail**, keep the map, then convert with it (§13.4.1, steps 3 and 4) | Tech lead |
| T-0:45 | Role logins with accounts that already exist at the sign-in service; "existing password" does not apply | Staff + admin |
| T-1:00 | The switch is made at the load balancer, not at a local nginx | Ops |
| After T-1:15 | Send the invitation mails. Each new person sets a password from the link in it | Admin |

## 13.9 Communication

| Audience | Message | When |
|---|---|---|
| All accounts | Maintenance window; afterwards **log in again** (same password); new look | T-5 d and T+0 |
| Customers with SUBMITTED paid orders | Your request will now receive a formal quote; you'll accept by signing an agreement | T+1 d |
| Staff | Training on SIA v2 + mobile app update (install from internal distribution) before T-0 | T-7 d |
| Admins | Review the organisation list and unassigned customers (dry-run report) | Before DR-2 |

**With the suite's sign-in service** the messages change. The first notice goes out **five days before** the switch.

| Audience | Message | When |
|---|---|---|
| Everyone | Maintenance window. Afterwards you sign in on the CIMH sign-in page, with one account for every CIMH application. **Your old password will not work: set a new password from the email we send after the switch.** The link works for 7 days; after that use "Forgot password" | T-5 d; the email itself after the switch |
| People who already have a CIMH account | Sign in with that account and its password. Nothing to set | T-5 d |
| Staff with phones | **Before the switch:** open the app, send all waiting scans and check that the queue is empty, then install the new app. Scans still waiting in the old app are lost. **Afterwards:** sign in through the phone's browser, once a week | T-5 d, reminder T-1 d |
| Staff and admins | A second factor is required for SIA and is set up at the first sign-in | T-5 d |
| Admins | New sign-ups wait in SIA under Pending accounts, `@cimh.edu.bb` addresses too. Roles and suspensions are managed at the sign-in service | T-5 d |
| People who work with exports or reports | Account and organisation ids change; do not match on old ids | T-5 d |

## 13.10 Rollback

| Situation | Action | Data loss |
|---|---|---|
| No-go at T-0:55 | Discard target DB; restart Flask; remove maintenance mode | None (source never modified) |
| Critical defect within **48 h** after go-live | Put v2 in maintenance; **export v2 changes made since cut-over** (new accounts, requests, scans, from `auditlog`/`history`/`orders` by `createdAt` ≥ cut-over) to a CSV report; restart legacy from its untouched DB; staff re-key the exported changes in legacy | Only re-keying effort; nothing lost |
| After 48 h | Fix forward (no rollback) | — |

Legacy database and files are kept **read-only for 30 days**, then archived (encrypted, restic) and the legacy server decommissioned.

## 13.11 Risks

| # | Risk | Mitigation |
|---|---|---|
| MR1 | Free-text values (organisations, shipping method, dates, addresses) mapped wrongly | Every distinct value listed in the dry-run report and reviewed before DR-2 |
| MR2 | Customers without a clear organisation block go-live (ACTIVE requires `organisationId`) | Admin review before DR-2; fallback organisation "Unassigned (review)" is **not** allowed, so list must be complete |
| MR3 | Legacy password hashes not verifiable in v2 | Test with real staff accounts in DR-2; fallback: forced password reset email |
| MR4 | Missing or orphaned files on the legacy server | File inventory in DR-1; missing files reported per order; unreferenced files reviewed |
| MR5 | Writes during the freeze (cron jobs, mobile app queue) | Stop Flask entirely; mobile app v1 shows maintenance (503); verify last write time |
| MR6 | Legacy currency | Resolved: BBD |

## 13.12 Questions

| # | Question | Outcome |
|---|---|---|
| 1 | Are legacy order amounts in BBD? | **Resolved:** yes. Paid orders get `currency: "BBD"`. |
| 2 | Status of the 8 orders marked `paid: true` but not complete? | **Resolved:** `SUBMITTED` (with `legacy.paid` kept for staff). |
| 3 | Where are the legacy files? | **Resolved:** in `SIA/app/` (`invoices/`, `uploads/`, `tempquotations/`, `productImages/`, `qrcodes/`) on the legacy host. |
| 4 | Can self-stow data be mapped to `assignedTo`? | **Resolved:** yes. M04 maps it (rule confirmed in DR-1). |
