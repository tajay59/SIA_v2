#!/usr/bin/env bash
# Run the loaders of the shared database (load_rs0.py, load_files_rs0.py), order-svc's upgrades (after_load.py) or the
# checks (dr1.py) on a Stores host, inside a container of the release: its Python, its network, its names for the
# database, its CA.
#
#   bash load_rs0.sh <dir> dry-run | load | verify | undo [--write] | after | dr1     (as root, on the host)
#   bash load_rs0.sh <files> files-scan | files-dry-run | files-load | files-verify | files-undo [--write]
#
# <dir>    the converted files with load-manifest.json, owned by the containers' user (10001), mode 700
# <files>  the output of files_to_v2.py with files-manifest.json, the same owner and mode
# STORES   where the Stores compose project is (default /opt/instr/stores)
#
# The files beside this one are mounted read-only; no password is typed, printed or copied: the four connection strings
# are the ones the services mount from $STORES/secrets. Nothing is built, stopped or started.
set -euo pipefail
DIR=${1:?folder with the converted files}
WHAT=${2:?dry-run, load, verify, undo, after, dr1 or files-scan, files-dry-run, files-load, files-verify, files-undo}
shift 2
STORES=${STORES:-/opt/instr/stores}
OWNER=${OWNER:-10001}
TOOLS=$(cd "$(dirname "$0")" && pwd)
DIR=$(cd "$DIR" && pwd)
case $WHAT in files-*) manifest=files-manifest.json maker=load_files_rs0.py ;; *) manifest=load-manifest.json maker=load_rs0.py ;; esac
[ -f "$DIR/$manifest" ] || { echo "no $manifest in $DIR: run $maker prepare on the PC" >&2; exit 2; }
if [ "$(stat -c %u "$DIR")" != "$OWNER" ]; then
  echo "$DIR must belong to the containers' user: chown -R $OWNER '$DIR' && chmod 700 '$DIR'" >&2
  exit 2
fi

mounts=(-v "$TOOLS:/tools:ro" -v "$DIR:/import")
case $WHAT in
  dry-run | load | verify | undo) service=identity-svc; run=(python /tools/load_rs0.py "$WHAT" /import) ;;
  dr1) service=identity-svc; run=(python /tools/dr1.py --v2 /import --loaded) ;;
  after) service=order-svc; run=(python /tools/after_load.py) ;;
  files-scan | files-dry-run | files-load | files-verify | files-undo)  # document-svc also knows where ClamAV is
    service=document-svc; run=(python /tools/load_files_rs0.py "${WHAT#files-}" /import) ;;
  *) echo "unknown: $WHAT" >&2; exit 2 ;;
esac
# The service's own string is mounted already; those of the other owners come with it.
case $service in identity-svc) others="catalog inventory order" ;; document-svc) others="catalog order media" ;; *) others="" ;; esac
[ "$WHAT" != files-scan ] || others=""
for s in $others; do
  if [ ! -f "$STORES/secrets/mongo_url_$s" ]; then
    [ "$s" != media ] || continue  # the loader says so when pictures are still to be written
    echo "no $STORES/secrets/mongo_url_$s" >&2
    exit 2
  fi
  mounts+=(-v "$STORES/secrets/mongo_url_$s:/run/secrets/mongo_url_$s:ro")
done
cd "$STORES"
exec docker compose run --rm --no-deps -T "${mounts[@]}" "$service" "${run[@]}" "$@"
