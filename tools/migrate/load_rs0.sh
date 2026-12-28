#!/usr/bin/env bash
# Run the loader of the shared database (load_rs0.py), order-svc's upgrades (after_load.py) or the checks (dr1.py) on a
# Stores host, inside a container of the release: its Python, its network, its names for the database, its CA.
#
#   bash load_rs0.sh <dir> dry-run | load | verify | undo [--write] | after | dr1     (as root, on the host)
#
# <dir>    the converted files with load-manifest.json, owned by the containers' user (10001), mode 700
# STORES   where the Stores compose project is (default /opt/instr/stores)
#
# The files beside this one are mounted read-only; no password is typed, printed or copied: the four connection strings
# are the ones the services mount from $STORES/secrets. Nothing is built, stopped or started.
set -euo pipefail
DIR=${1:?folder with the converted files}
WHAT=${2:?dry-run, load, verify, undo, after or dr1}
shift 2
STORES=${STORES:-/opt/instr/stores}
OWNER=${OWNER:-10001}
TOOLS=$(cd "$(dirname "$0")" && pwd)
DIR=$(cd "$DIR" && pwd)
[ -f "$DIR/load-manifest.json" ] || { echo "no load-manifest.json in $DIR: run load_rs0.py prepare on the PC" >&2; exit 2; }
if [ "$(stat -c %u "$DIR")" != "$OWNER" ]; then
  echo "$DIR must belong to the containers' user: chown -R $OWNER '$DIR' && chmod 700 '$DIR'" >&2
  exit 2
fi

mounts=(-v "$TOOLS:/tools:ro" -v "$DIR:/import")
case $WHAT in
  dry-run | load | verify | undo) service=identity-svc; run=(python /tools/load_rs0.py "$WHAT" /import) ;;
  dr1) service=identity-svc; run=(python /tools/dr1.py --v2 /import --loaded) ;;
  after) service=order-svc; run=(python /tools/after_load.py) ;;
  *) echo "unknown: $WHAT" >&2; exit 2 ;;
esac
if [ "$service" = identity-svc ]; then  # its own string is mounted already; the other three owners' come with it
  for s in catalog inventory order; do
    [ -f "$STORES/secrets/mongo_url_$s" ] || { echo "no $STORES/secrets/mongo_url_$s" >&2; exit 2; }
    mounts+=(-v "$STORES/secrets/mongo_url_$s:/run/secrets/mongo_url_$s:ro")
  done
fi
cd "$STORES"
exec docker compose run --rm --no-deps -T "${mounts[@]}" "$service" "${run[@]}" "$@"
