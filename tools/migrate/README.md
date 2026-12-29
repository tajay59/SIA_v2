# Legacy → v2 data migration (demo production on staging-lite)

Input: a mongoexport of the legacy `inventory` db in `db/` (git-ignored: real personal data, never commit).

1. `python tools/migrate/legacy_to_v2.py db db/v2`: converts M01–M07 + `stock` (MIGRATION_PLAN §5); writes
   `db/v2/<collection>.json` and `db/v2/report.json` (ids and counts only).
2. Copy `db/v2/*.json` + `load_staging.sh` to `/opt/sia-staging/import/` (mode 600), run
   `bash load_staging.sh /opt/sia-staging/import` on kw-server, then delete the json files. It dumps the
   current db to `/opt/sia-staging/backups/`, stops the apps, replaces the collections, flushes Redis and
   restarts (indexes + `xuser` view are created by the services).
3. Files (M08): with the legacy `app/` folder available locally,
   `python tools/migrate/files_to_v2.py <legacy app dir> db/v2 db/v2-files`, copy `db/v2-files` to the server
   and run `bash load_files_staging.sh <dir>`.
   Product and order ids are stable, so it can run any time after step 2.
   **Adding order files later** (e.g. the legacy `uploads/` folder, 66 files missing from `db/`): rerun with
   `--orders-only`. File ids are derived from (order id, legacy name) and each file is appended only if the
   request has no file with the same name and kind, so re-runs never duplicate and never drop files uploaded or
   generated since. Product images are skipped (their update replaces the list). Media for files already
   attached is still written to disk (unreferenced; harmless).

   **Files in MongoDB (`FILE_STORE=gridfs`)**: instead of copying `media/` to a volume,
   `MONGO_URL_FILE=<secret file> python tools/migrate/files_to_gridfs.py <dir>/media` loads it into the GridFS
   buckets and `files_meta` (scan `media/protected` for malware first; re-runs skip unchanged files and keep
   flags set since). The same command with a whole file volume as its argument moves an installation from the
   volume to GridFS. `backfill_file_meta.py --gridfs` writes missing `files_meta` records.

Rules applied beyond the plan: duplicate emails keep the account with orders, else the oldest; accounts get
their organisation from their latest order (legacy had no org field); unknown countries default to `BB`.

## Behind the suite's sign-in service (`--mode suite`)
The steps above (`--mode own`, the default) are unchanged. When people sign in through the suite's sign-in
service, account and organisation ids are that service's, so its import runs **before** the conversion. File
formats (import file, map, listing, matches, assignments) are documented in `suite_accounts.py`, the one place
to change if the importer differs.

1. **Dry run**: `python tools/migrate/legacy_to_v2.py db db/v2 --mode suite [--suite-listing listing.json]
   [--assign assign.json] [--org-matches matches.json] [--people people.json]`. The listing is what the sign-in
   service's `organisations list --out` writes. Writes only `report.json` (section `suite`: roles per
   app, overlap with the accounts the sign-in service already has **as counts**, `assign` = ids of customers with
   no organisation) and `org-matches.local.json` (organisation names the sign-in service already has, for an
   admin to confirm by setting `use`; organisation names only, no people). **Exit code 1 while `assign` is not
   empty**: give each of those customers an organisation in the `--assign` file and run again.
2. Once `assign` is empty the same command also writes `suite-import.json` (personal data: keep it in `db/`).
   Staff and admins sit in the staff organisation, institute-address customers in a client one, everyone else in
   the organisation of their latest request or the assigned one. It is refused here (exit 3, ids only) where the
   importer would refuse it.
   **Who goes across** (`report.json`, `suite.people`, ids and counts): one account per address, capitals aside: a
   confirmed one first, then one with requests, then the oldest; it takes over the others' requests, carts and
   history. Two roles on one address stop the run until `--people` leaves one out. An account that was never
   confirmed is left out, or imported disabled if requests, units or history name it. `--people` disables or
   leaves out single accounts (test accounts, people who left). `legacyFieldsNotKnown` names account fields the
   converter does not know: look whether one of them means "blocked". No password goes into the file.
3. Run the sign-in service's import with that file; keep the receipt it writes (`--receipt-out`): that is the map.
4. **Conversion**: the same command plus `--map <receipt>`, with the **same** `--assign`, `--org-matches` and
   `--people` files
   the import file was made with (it stops otherwise), into an empty output folder (a stopped run writes nothing,
   so files of an earlier run would still be there). Every account id (accounts, requests and carts, units,
   history, email lists, picks) becomes the map's `sub` and every organisation id its `org_id`; accounts are
   directory entries with no password field and without country, department and phone (the sign-in service keeps
   those; `suite-import.json` hands them over as `profile`). **It stops (exit 3, nothing written)** if an account or organisation
   the data refers to is missing from the map, listing ids and counts per field. A duplicate-email account's
   references go to the account that was kept. Ids that are no account of the export (old free text) are kept
   and counted (`suite.unknownAccountReferences`). Organisations nobody belongs to get no record.
5. Load into the shared database (next section). Files (M08) need no change: file records carry request and product
   ids only, and `files_to_v2.py` is the same in both modes. On the shared database `load_files_rs0.py` takes its output
   (section after next); the other file loaders take one login, and there no login may write all they write.

## The shared database (`load_rs0.py`, CUTOVER §5, G8 and G9)
On the PC, in the checkout of the release that runs: `python tools/migrate/load_rs0.py prepare <v2>`. It checks every
document against the services' validators and unique indexes and writes `load-manifest.json` (ids and hashes, no personal
data). On the host, as root, with the files in a folder of user 10001:
`bash load_rs0.sh <dir> dry-run`, then `load`, `after`, `verify`, `dr1`; `undo` is the way back.
- **Logins:** the four service logins that own the eight collections, from the files the services mount. No other login
  is needed; none may create or drop anything, so the schema step must have run first.
- **It refuses** a database that somebody has used, other files than the manifest's, and another version's schema.
- **A break** (network, election): it looks what is there and goes on, or ends with exit code 5; the same command again
  goes on. A second run of a finished load writes nothing, whatever people changed or deleted since.
- **`after`** (`after_load.py`) runs order-svc's data upgrades on the loaded requests, with order-svc's login: after the
  load, and again after the files. The schema step's `--check` does not see that they are needed.
- **`undo`** counts; `undo --write` removes the documents of this load alone, and stops if people changed any of them.
- **`dr1.py --loaded`** makes the checks of §6 and those for ids and organisations on the filled database, reading only.

Made-up data in the real sizes, for rehearsals: `python tools/migrate/made_up_export.py <empty dir>`. Tests:
`tools/tests/test_load_rs0.py` (no database) and `test_load_rs0_mongo.py` (three members started from a `mongod` program
on this computer, `MONGOD_BIN`; marked `integration`).

## The files on the shared database (`load_files_rs0.py`, CUTOVER §5, G10)
After the data. On the PC: `python tools/migrate/load_files_rs0.py prepare <files> --data <v2>`, where `<files>` is the
output of `files_to_v2.py`. On the host, as root: `bash load_rs0.sh <files> files-scan`, then `files-dry-run`,
`files-load`, `files-verify`, and `bash load_rs0.sh <v2> after`; `files-undo` is the way back.
- **Logins:** stores-media writes the pictures, stores-document the order files and their records, stores-order and
  stores-catalog the links on requests and products. `load --only-pictures` needs stores-media alone, for a host that has
  only that one; everything else runs without it once the pictures are there.
- **`prepare` looks into every file.** Damaged, empty, over 20 MB, or no PDF, JPEG, PNG or WebP by its content: it lists
  them and writes no manifest. Then either a good copy goes into the legacy folder and `files_to_v2.py` runs again, or
  `--leave-out` goes on without them (not loaded, not linked). `--max-mb` and `--keep-other-types` (stored as `.bin`, only
  to be downloaded) are the other two answers. A picture called `.pdf` gets the type and the ending of a picture. A PDF
  counts as damaged when its pages cannot be found: a locked one does too, and damage inside a page is not seen.
- **Names:** order files are stored under the name document-svc looks for, made from the type; `files_to_v2.py` uses the
  ending of the old file, and a `.jpeg` loaded under that name is not found (404).
- **Order:** bytes, records, links, each complete before the next begins; all files of a request in one write. A break
  leaves nothing a user can see or open. A second run writes nothing.
- **`files-verify`** reads every byte back and compares links, records and files with each other, in all four directions.
- **Not for later additions:** it refuses buckets that hold other files, so `files_to_v2.py --orders-only` for a database
  in use still has no loader here.

Made-up files, with `--bad` also ones that cannot be loaded: `python tools/migrate/made_up_files.py <empty dir>`. Tests:
`tools/tests/test_load_files_rs0.py` and `test_load_files_rs0_mongo.py`, as above.

## DR-1 (local rehearsal, MIGRATION_PLAN §7)
Options after the folder go to the converter, so `bash tools/migrate/dr1.sh db --mode suite --assign F --org-matches F
--map F` rehearses the suite's conversion, with the checks for ids and organisations.

`bash tools/migrate/dr1.sh db` (repo root; Docker + `.venv`): converts, loads into a **throwaway** MongoDB on port
27099 (removed afterwards), runs M09 through the services' own `ensure_indexes`/`ensure_view`, and runs the §6
checks. Output in `db/v2/`: `report.json` (ids, counts, mapping summary), `mappings.local.json` (full free-text
mapping table, may contain names: review locally, never share), `dr1/verify.{json,md}`. Exit code 1 if any check
fails. `dr1.py` refuses any target that is not a localhost port other than 27017/27018, because it wipes it.

## Production cut-over (docs/runbooks/CUTOVER.md)
On sia-host, from the deploy directory (holds `compose.prod.yml` and `secrets/`):
- `bash load_prod.sh <dir>` (G1): dumps the current db to `/srv/sia-backups/cutover/`, stops the apps, imports
  the converted collections over TLS as `root` (password via stdin, never on a command line), empties Redis,
  starts the apps (indexes, strict validators, `xuser`), then runs the count check. Refuses when accounts exist
  unless `--replace`. `--verify-only` = the count check alone (G2): every collection's count must equal its file;
  also prints validator levels, stock = product, `xuser` present.
- `bash load_files_prod.sh <dir>` (G3): copies `media/` into `/srv/sia-data`, scans `protected/` with a one-off
  `clamscan` (exit 1 on any infection), runs `apply.js`. With `FILE_STORE=gridfs` (and `MONGO_URL` or
  `MONGO_URL_FILE`) nothing is copied: the source's `protected/` is scanned, then `files_to_gridfs.py` loads
  `media/`; `APPLY=skip` leaves `apply.js` to be run separately. That branch has not been run on a server.
Overrides for rehearsals: `PROJECT`, `COMPOSE_FILE`, `MONGO_CONTAINER`, `MONGO_SELF`, `SECRETS`, `REDIS_DATA`,
`DATA_DIR`, `BACKUPS`. Not yet run against a real replica set: DR-2 is their first run.
