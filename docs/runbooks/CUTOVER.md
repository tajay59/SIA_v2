# Cut-over run book: legacy → v2 production (P10)

For: whoever runs the cut-over (the developer, with an admin and one staff member on call). Background: MIGRATION_PLAN §3–§10 (strategy, mapping, checks, rollback); this book is the exact command sequence for §8. DR-3 must run **this book, unchanged**, on staging. Sections 1 to 4 are written for the stand-alone stack; **if production runs behind the suite's sign-in service, read §5 first**.

## 0. What must exist first (gaps found 2026-11-19)

The plan's one-off `migrate --apply/--verify` container was never built. The working tools are `tools/migrate/legacy_to_v2.py` (convert), `dr1.sh`/`dr1.py` (load into a throwaway Mongo + every §6 check) and `load_staging.sh` / `load_files_staging.sh` (staging only). Before DR-2:

| # | Gap | To build |
|---|---|---|
| G1 | Production loader | **Built** `tools/migrate/load_prod.sh` (2026-11-19); first run = DR-2 |
| G2 | Production count check | **Built** `load_prod.sh --verify-only` (counts = files, validator levels, stock = product, `xuser`); the full §6 check stays `dr1.sh` on the same files |
| G3 | Production files loader | **Built** `tools/migrate/load_files_prod.sh` (copy, one-off `clamscan`, `apply.js`) |
| G4 | Read-only source user `svc_migrate_ro` not created | Create on 172.16.0.203 (`read` on `inventory`); drop after sign-off |
| G5 | Legacy maintenance page not written | One nginx `server` block on the legacy box returning 503 + a static page for SHOP/SIA, and 503 JSON for `/sia/api/` |
| G6 | 66 order uploads missing (only on the legacy server: the local `SIA/app/uploads` copy holds files of 34 other orders, none in the export) | Owner fetches `uploads/` (+ `tempquotations/`); `files_to_v2.py --orders-only` then adds them to staging without duplicates (tested 2026-11-19); at cut-over they come with the final file copy |

## 1. Days before

| When | Step | Done when |
|---|---|---|
| T-14 d | G1–G6 built; DR-2 run on staging with them (MIGRATION_PLAN §7) | All §6 checks green; spot-check signed |
| T-7 d | Staff trained on SIA v2; signed mobile APK on every staff device (DEPLOYMENT #8) | Each device logs in to production |
| T-7 d | Admins assigned an organisation to every active customer (DR report warning = 0) | `report.json` `warnings` empty |
| T-5 d | Announce the window: email to all ACTIVE accounts + SHOP banner (MIGRATION_PLAN §9) | Sent |
| ≤ T-7 d | **DR-3** on staging with a fresh dump and this book | ≤ 45 min, zero manual fixes |
| T-1 d | Production stack healthy with an **empty** database (`provision.sh prod`, every service deployed by digest); a restic backup of the empty stack; web builds copied to `/srv/sia-web/{shop,sia}.new` | `smoke.sh` passes; Prometheus quiet |

## 2. The window (weekday after 17:00 Barbados time; 2 h reserved)

Shell variables used below (set them once on each machine):

```bash
# legacy box
SRC='mongodb://svc_migrate_ro:<pw>@172.16.0.203:27017/inventory?authSource=admin'   # typed, never saved
OUT=/root/cutover-$(date -u +%Y%m%d)
# workstation (repo root, .venv)
EXP=db/cutover          # git-ignored; real personal data
```

| T | Step | Command / check | Owner |
|---|---|---|---|
| 0:00 | Legacy maintenance on | enable the G5 server block; `nginx -t && nginx -s reload`; SHOP shows the page, `/sia/api/` 503 | Ops |
| 0:05 | Stop Flask, confirm no writes | stop gunicorn; `mongosh "$SRC" --eval 'db.history.find().sort({date:-1}).limit(1).forEach(d=>print(d.date))'` (time only) stays the same for 2 min | Ops |
| 0:10 | Final dump + files | `for c in accounts product storage history orders misc temp; do mongoexport --uri "$SRC" -c $c --jsonArray --jsonFormat=canonical -o "$OUT/inventory.$c.json"; done`; `tar czf $OUT/app-files.tgz -C <legacy app dir> productImages invoices uploads tempquotations`; `sha256sum $OUT/* > $OUT/SHA256SUMS`; copy `$OUT` to the workstation as `$EXP` and check the sums | Ops |
| 0:20 | Convert + full check | `bash tools/migrate/dr1.sh $EXP` → **0 failures**, warnings reviewed (`$EXP/v2/dr1/verify.md`); `python tools/migrate/files_to_v2.py <unpacked app dir> $EXP/v2 $EXP/v2-files` | Tech lead |
| 0:30 | Load data | copy `$EXP/v2/*.json` to the host (mode 600); `bash load_prod.sh <dir>` (G1); delete the json files | Tech lead |
| 0:38 | Load files | `bash load_files_prod.sh $EXP/v2-files` (G3); the script scans with ClamAV: 0 infected | Tech lead |
| 0:42 | Verify production | `bash load_prod.sh <dir> --verify-only` (G2): all PASS, validators `strict`; every service `/health/ready` | Tech lead |
| 0:45 | Spot-check + role logins | staff: 10 orders, 10 products, 10 units, 5 accounts side by side (legacy read-only copy vs v2); one admin, one staff, one customer log in with their **existing** password (admin then enrols MFA) | Staff + admin |
| 0:55 | **Go / no-go** | all of 0:20–0:45 green and spot-check signed → go; anything else → §3 | Owner |
| 1:00 | Switch | `mv /srv/sia-web/shop.new /srv/sia-web/shop` (same for sia); point DNS/edge at v2 (`deploy/nginx`, `test-config.sh`, `up -d nginx`); legacy routes removed | Ops |
| 1:05 | Smoke | `deploy/scripts/smoke.sh`; by hand: log in per role, browse, submit a test request and cancel it, stow + pick a test unit, download a migrated invoice, a staff device scans once | QA |
| 1:15 | Open | remove the banner; post "We've upgraded" (log in again, same password) | Admin |
| +1 h | Watch | Prometheus `/ops/prometheus/`: `ServiceDown`, `HighErrorRate`, `SlowP95`, `OutboxBacklog`, `ConsumerLagHigh`, `security_events_total` quiet; legacy stays stopped but intact | Ops |

Record each step's actual time; DR-3 and the real run are compared in the close-out.

## 3. Rollback

| Situation | Action |
|---|---|
| No-go (before 1:00) | Stop v2 app services; drop the production `inventory` db (backup from `load_prod.sh` kept); start Flask; legacy maintenance off. Nothing lost: the source was never written |
| Critical defect ≤ 48 h after go-live | MIGRATION_PLAN §10: v2 maintenance; export changes since cut-over (ids only report + CSV for staff); restart legacy on its untouched DB; staff re-key |
| After 48 h | Fix forward |

## 4. After

| When | Step |
|---|---|
| T+1 d | Email customers with SUBMITTED paid requests: a formal quote follows, they view and sign it (MIGRATION_PLAN §9) |
| T+2 d | Drop `svc_migrate_ro`; delete `$EXP` and every copy of the dump from the workstation and host (`shred`); keep only the restic snapshot |
| T+30 d | Archive legacy DB + files (encrypted, restic); decommission the legacy server; rotate any secret it held |
| T+30 d | Close-out notes: timings vs DR-3, issues, lessons (Documentation Index #32) |

## 5. With the suite's sign-in service

Use this section when production runs behind the suite's sign-in service on two hosts (INFRASTRUCTURE §15). Nothing of it has been deployed or rehearsed yet: DR-2 is its first run. Sections 1 to 4 apply, with these differences.

**To settle before DR-2**

| # | Gap | What is needed |
|---|---|---|
| G7 | The import file and the map were our assumption | **Tried with made-up people on 28 December 2026 and fitted to the importer**, without mail and with the way back. Left: the sign-in service needs the release that has `--receipt-out` and `users import-undo` |
| G8 | `load_prod.sh` expects the stand-alone stack's own MongoDB container | **Built** `tools/migrate/load_rs0.py` with `load_rs0.sh` (2026-12-28): uses the four service logins that own the data, refuses a database in use, goes on after a break, compares counts and checksums, and `undo` takes out exactly what it loaded. Not yet run in a container or on the shared database: first run = DR-2 |
| G9 | `dr1.py` was never run on `--mode suite` output | **Built** (2026-12-28): `dr1.py` checks ids and organisations (`--map`), and `--loaded` checks a filled database and only reads. Run on made-up data only, not on a dry run of the real export |
| G10 | The files (0:38): `apply.js` writes `product` and `orders`, `files_to_gridfs.py` writes `files_public` and `files_protected`; each takes one connection string, and no login of the shared database may write both | **Built** `tools/migrate/load_files_rs0.py` (2026-12-28), run through `load_rs0.sh <files> files-...`: four service logins, each for its own collections; bytes, then records, then links, so that a break leaves nothing half linked. Run on made-up files only; the scan was tried against a stand-in, not against ClamAV. First run = DR-2 |

**Days before**

| When | Step | Done when |
|---|---|---|
| T-14 d | `python tools/migrate/legacy_to_v2.py <export> <out> --mode suite --suite-listing <listing>`; admins fill the `--assign`, `--org-matches` and `--people` files; repeat | exit code 0 and `suite-import.json` written |
| T-5 d | Send the notice (MIGRATION_PLAN §9, the table for the suite) | Sent |
| T-2 d | Database: apply `deploy/mongo/roles.js`, **before** the new build starts. Broker: topics, users and access rules (`deploy/kafka/`) | A second run changes nothing |
| T-1 d | Schema step for each of identity, catalog, inventory, order, document, then start both hosts (INFRASTRUCTURE §15.4) | A second run of the step answers "nothing to change"; `/health` answers on both gateways |
| T-1 d | Rehearse the load on the host with the files of the last dry run: `load_rs0.sh <dir> dry-run` | It says how many documents it would write, and nothing about use. A refusal names the collections somebody has written to: who empties them, and how, is decided now, not in the window |
| T-1 d | Files that need a decision: `python tools/migrate/load_files_rs0.py prepare <files> --data <v2>` on the PC, with the files of the last dry run | It writes `files-manifest.json`, or lists the files that are damaged, empty, over 20 MB or of another type than PDF, JPEG, PNG and WebP. For each: a good copy into the legacy folder, or left out (`--leave-out`) |
| T-1 d | Every phone: queue empty, new app installed | Each staff member confirms |

**The window**

| Instead of | Do |
|---|---|
| 0:20 Convert | Convert the final dump again without `--map` → `suite-import.json`. Run the sign-in service's import **with mail switched off** (`--merge-roles --no-notify --links-out --receipt-out`), then once with `--update-profile` and a receipt of its own. Convert once more with `--map <receipt of the first run>` and the same `--assign`, `--org-matches` and `--people` files, into an empty folder. Exit code 3 = something is missing from the map: stop and fix it |
| 0:28 Prepare | On the PC, in the checkout of the release that runs: `python tools/migrate/load_rs0.py prepare <v2>`; it checks every document against the validators and writes `load-manifest.json`. Then `python tools/migrate/load_files_rs0.py prepare <files> --data <v2>`, with the choices made on T-1 d; it writes `files-manifest.json`. Keep a copy of both: the way back needs them |
| 0:30 Load data | The gateway closed for everybody. Copy the eight converted files, `report.json` and `load-manifest.json` to the host (folder of user 10001, mode 700) with `load_rs0.sh`, `load_rs0.py`, `after_load.py`, `dr1.py` and `suite_accounts.py` in another folder. Then as root: `bash load_rs0.sh <dir> dry-run`, `load`, `after`, `verify`, `dr1`. A break: the same command again. Then restart the Stores containers, so that no cache is older than the data |
| 0:38 Load files | Copy `media/`, `apply.js` and `files-manifest.json` to a second folder of user 10001 (mode 700) on the host that runs the workers (ClamAV and media-worker), and `load_files_rs0.py` to the other scripts. As root: `bash load_rs0.sh <files> files-scan` (ClamAV: 0 infected; the load refuses to start without it), `files-dry-run`, `files-load`, `files-verify` ("0 problem(s)"). A break: the same command again. Then `bash load_rs0.sh <dir> after` **once more**: only now do the migrated invoices become the current ones. The schema step's look does **not** ask for this, it says "nothing to change". Then restart the Stores containers again |
| 0:42 Verify | `bash load_rs0.sh <dir> verify`: every collection "equal", or "equal apart from the release's own fields" for `orders` and `product` |
| 0:45 Role logins | One admin, one staff member and one customer who already have an account at the sign-in service |
| 1:00 Switch | Point the load balancer at the two gateways |
| 1:05 Smoke | Also: sign out and in again; sign in on a phone and scan once; approve a test sign-up in SIA; stop one gateway and see that the site stays up |
| 1:15 Open | Send the invitation mails (`--reissue-links --created-by <receipt>`: new people only) |

**Rollback.** Before the switch nothing is visible to anyone: `bash load_rs0.sh <dir> undo` shows what would go, `undo --write` takes it out (it needs `load-manifest.json` alone, and stops at documents somebody changed since), then start the legacy app. When files were loaded, they go **first**: `bash load_rs0.sh <files> files-undo`, then `files-undo --write` (it needs `files-manifest.json` alone; it also takes back the invoice records `after` made from these files, and stops when staff have saved such an invoice again). The imported accounts may stay at the sign-in service, because no mail has gone out; or take them back with `users import-undo <receipt>`, the second receipt first (it leaves accounts that were used). After the switch MIGRATION_PLAN §10 applies; people then use their old password on the legacy app again.

**Afterwards.** Delete `suite-import.json`, the map and every converted file together with the dump. Seven days after the mails, ask the sign-in service's administrator who has not set a password yet.
