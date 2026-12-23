#!/usr/bin/env bash
# Cut-over G3 (docs/runbooks/CUTOVER.md): load files_to_v2.py output into PRODUCTION.
# Run ON sia-host from the deploy directory, after load_prod.sh:  bash load_files_prod.sh <dir with media/ and apply.js>
# Copies media/ into /srv/sia-data (app user 10001; protected files 0644 so the edge nginx can serve them through
# X-Accel-Redirect: /_protected/ is internal), scans protected/ with ClamAV, then attaches the records.
#
# FILE_STORE=gridfs (files in MongoDB, not on a volume): nothing is copied to /srv/sia-data. The source's
# protected/ files are scanned where they are, then files_to_gridfs.py loads media/ into the GridFS buckets and
# the files_meta collection. It needs MONGO_URL or MONGO_URL_FILE in the environment (an account that may write
# those collections) and a Python that has pymongo, e.g. the repo's venv (PYTHON, default python3); run it from a
# checkout of this repo.
# Set APPLY=skip when apply.js is run separately (no local mongo container to exec into).
set -euo pipefail
SRC=${1:?dir}
DEPLOY=${DEPLOY:-$PWD}
SECRETS=${SECRETS:-$DEPLOY/secrets}
DATA=${DATA_DIR:-/srv/sia-data}
MONGO=${MONGO_CONTAINER:-sia-prod-mongo1-1}
HOST=${MONGO_SELF:-sia-host.cimh.local}
STORE=${FILE_STORE:-local}
[ -d "$SRC/media" ] && [ -f "$SRC/apply.js" ] || { echo "need $SRC/media and $SRC/apply.js" >&2; exit 2; }
case "$STORE" in local|gridfs) ;; *) echo "FILE_STORE must be local or gridfs" >&2; exit 2 ;; esac
MEDIA="$(cd "$SRC" && pwd)/media"

if [ "$STORE" = local ]; then
  docker run --rm -v "$DATA:/srv/sia-data" -v "$MEDIA:/in:ro" alpine:3.20 sh -c \
    'cp -R /in/. /srv/sia-data/ && chown -R 10001:10001 /srv/sia-data/public /srv/sia-data/protected &&
     find /srv/sia-data/public /srv/sia-data/protected -type d -exec chmod 755 {} + &&
     find /srv/sia-data/public /srv/sia-data/protected -type f -exec chmod 644 {} +'
  SCAN="$DATA/protected"
else
  [ -n "${MONGO_URL:-}${MONGO_URL_FILE:-}" ] || { echo "FILE_STORE=gridfs needs MONGO_URL or MONGO_URL_FILE" >&2; exit 2; }
  SCAN="$MEDIA/protected"
  [ -d "$SCAN" ] || SCAN=""   # a product-images-only load has nothing to scan
fi

# Legacy uploads never went through ClamAV: scan before anyone can download them.
# The clamd container doesn't mount the data dir, so a one-off clamscan uses its signature databases (needs ~1.5 GB
# RAM for a minute: run it before the go/no-go, not under load).
if [ -n "$SCAN" ]; then
  docker run --rm --network none -v "${CLAMAV_DB:-/srv/clamav}:/var/lib/clamav:ro" -v "$SCAN:/scan:ro" \
    --entrypoint clamscan clamav/clamav:1.4 -r --infected --no-summary /scan \
    && echo "clamav: 0 infected" \
    || { echo "clamav found infected files (listed above) or failed: resolve before go-live" >&2; exit 1; }
fi

if [ "$STORE" = gridfs ]; then
  # Only after a clean scan. Re-runs skip what is already stored with the same bytes.
  "${PYTHON:-python3}" "$(cd "$(dirname "$0")" && pwd)/files_to_gridfs.py" "$MEDIA" --db "${MONGO_DB:-inventory}"
fi

if [ "${APPLY:-run}" = skip ]; then
  echo "apply.js not run (APPLY=skip): run it against the inventory database to attach the records"
  exit 0
fi
{ printf 'db.getSiblingDB("admin").auth("root", %s);\n' "$(sed 's/\\/\\\\/g; s/"/\\"/g; s/.*/"&"/' "$SECRETS/mongo_root")"; cat "$SRC/apply.js"; } |
  docker exec -i "$MONGO" mongosh --quiet --tls --tlsCAFile /run/secrets/ca.pem --host "$HOST" inventory
