#!/usr/bin/env bash
# Starts deploy/compose.suite.yml, unchanged, as both hosts on this machine and checks it:
#   host 1 (gateway, services, workers, ClamAV)  http://localhost:18101 SHOP, :18103 SIA
#   host 2 (gateway, services)                   http://localhost:18111 SHOP, :18113 SIA
# against stand-ins for what the suite runs elsewhere (compose.standins.yml): MongoDB with TLS and accounts that hold
# data rights only, one Kafka broker with TLS, SCRAM and ACLs by prefix, a sign-in service (http://localhost:18200).
#
#   tools/suite/run.sh            build, start, check, stop
#   tools/suite/run.sh ci         the same, then the browser journeys (tests/e2e-suite)
#   tools/suite/run.sh up         build, start and check; leave it running
#   tools/suite/run.sh refresh gateway order   after `up`: build these again and replace them, keep the rest
#   tools/suite/run.sh down       stop what `up` left and remove its data
#   BUILD=0                       use the images of the last build
#
# Needs Docker, Bash, openssl and Python 3 (standard library only); `ci` needs `npm ci` and the Playwright browsers.
set -euo pipefail
export MSYS_NO_PATHCONV=1   # Git Bash on Windows: keep container paths as written
HERE=$(cd "$(dirname "$0")" && (pwd -W 2>/dev/null || pwd))
ROOT=$(cd "$HERE/../.." && (pwd -W 2>/dev/null || pwd))
MODE=${1:-check}
WORK=${SUITE_DIR:-$HERE/.work}   # git-ignored: test secrets and logs
SEC=$WORK/secrets                # SECRETS_DIR of both hosts
PYTHON=${PYTHON:-python3}
# Windows has a python3 that only opens the Store, so it must run, not just exist.
"$PYTHON" -c "" 2>/dev/null || PYTHON=python
"$PYTHON" -c "" 2>/dev/null || { echo "no Python found: set PYTHON=<path of python 3.11 or newer>" >&2; exit 2; }
case $MODE in check | ci | up | down | refresh) ;; *) echo "usage: run.sh [ci|up|down|refresh <service>...]" >&2; exit 2 ;; esac

SERVICES="identity catalog inventory order document notification media"
for s in $SERVICES gateway; do export "STORES_IMAGE_$(echo "$s" | tr '[:lower:]' '[:upper:]')=stores-suite/$s:test"; done

# --- settings of the compose file: the two hosts differ in ports and in where ClamAV is
export STANDIN_DIR=$WORK SECRETS_DIR=$SEC APP_LINKS_DIR=$WORK/app-links HOST_ADDRESS=127.0.0.1
export JWT_ISSUER=http://localhost:18200 OIDC_DISCOVERY_URL=http://signin:8000/.well-known/openid-configuration
export OIDC_TOKEN_URL=http://signin:8000/token JWKS_URL=http://signin:8000/jwks.json
export SERVICE_TOKEN_URL=http://signin:8000/token SUITE_API_URL=http://signin:8000
export ACCOUNT_URL=http://localhost:18200/profile ACCOUNT_ADMIN_URL=http://localhost:18200/admin
export KAFKA_BOOTSTRAP=kafka:9092 COOKIE_SECURE=false SIGNIN_RATE=600r/m
# No proxy in front here. Everyone may call the back-channel path and the metrics: the lists themselves are tested
# by deploy/gateway/test.sh, and container addresses are not known before the start.
export TRUSTED_PROXIES=192.0.2.2 BACKCHANNEL_ALLOW=0.0.0.0/0 METRICS_ALLOW=0.0.0.0/0
export CLAMD_PUBLISHED_PORT=18310

full() {
  APP_ORIGIN_SHOP=http://localhost:18101 APP_ORIGIN_SIA=http://localhost:18103 \
    MOBILE_APP_LINK=https://sia.example/app/signed-in CSP_CONNECT="ws://localhost:18101 ws://localhost:18103" \
    SHOP_PORT=18101 SIA_PORT=18103 METRICS_PORT=18121 CLAMD_HOST=clamav \
    docker compose -p stores-full -f "$ROOT/deploy/compose.suite.yml" "$@"
}
small() {
  APP_ORIGIN_SHOP=http://localhost:18111 APP_ORIGIN_SIA=http://localhost:18113 \
    MOBILE_APP_LINK=https://sia.example/app/signed-in CSP_CONNECT="ws://localhost:18111 ws://localhost:18113" \
    SHOP_PORT=18111 SIA_PORT=18113 METRICS_PORT=18131 CLAMD_HOST="${HOST2_CLAMD:-host1}" \
    docker compose -p stores-small -f "$ROOT/deploy/compose.suite.yml" "$@"
}
standins() { docker compose -p stores-standins -f "$HERE/compose.standins.yml" "$@"; }

down() {
  # Order: the stand-ins are on both hosts' networks, host 1's ClamAV on host 2's.
  standins down -v --remove-orphans >/dev/null 2>&1 || true
  full --profile workers --profile schema down -v --remove-orphans >/dev/null 2>&1 || true
  small --profile workers --profile schema down -v --remove-orphans >/dev/null 2>&1 || true
}
dockerfile() { case $1 in gateway) echo deploy/gateway/Dockerfile ;; media) echo services/media-worker/Dockerfile ;; *) echo "services/$1-svc/Dockerfile" ;; esac; }
if [ "$MODE" = refresh ]; then   # after `up`: build these again and replace what runs them, everything else stays
  shift
  for s in "$@"; do docker build -q --build-arg AUTH_MODE=suite -f "$ROOT/$(dockerfile "$s")" -t "stores-suite/$s:test" "$ROOT"; done
  full --profile workers up -d --wait --wait-timeout 420
  small up -d --wait --wait-timeout 180
  exit 0
fi
if [ "$MODE" = down ]; then down; rm -rf "$WORK"; echo "stopped"; exit 0; fi

T0=$(date +%s)
step() { echo "== $* ($(($(date +%s) - T0)) s)"; }
fails=0
ok() { echo "  ok    $*"; }
bad() { echo "  FAIL  $*"; fails=$((fails + 1)); }
check() { local name=$1; shift; if "$@" >"$WORK/check.log" 2>&1; then ok "$name"; else bad "$name"; tail -n 5 "$WORK/check.log" | sed 's/^/        /'; fi; }
finish() {
  local rc=$?
  if [ -d "$WORK/logs" ]; then
    full --profile workers logs --no-color >"$WORK/logs/host1.log" 2>&1 || true
    small logs --no-color >"$WORK/logs/host2.log" 2>&1 || true
    standins logs --no-color >"$WORK/logs/standins.log" 2>&1 || true
    [ "$rc" = 0 ] || { full ps -a --format '{{.Name}} {{.Status}}' | grep -v healthy || true; echo "logs: $WORK/logs"; }
  fi
  if [ "$MODE" != up ]; then down; fi
}

step "clean start, test certificates and secrets"
down
rm -rf "$WORK"; mkdir -p "$SEC" "$WORK/signin" "$WORK/app-links" "$WORK/logs"
trap finish EXIT
PKI_HOSTS="mongo:localhost kafka:localhost" PKI_CLIENTS="" bash "$ROOT/deploy/pki/make-certs.sh" "$WORK/pki" >/dev/null
word() { openssl rand -hex 16; }
cp "$WORK/pki/ca.pem" "$SEC/ca.pem"
openssl rand -base64 32 | tr -d '\n' >"$SEC/data_key"
openssl rand -base64 512 | tr -d '\n' >"$WORK/mongo_keyfile"
OPTIONS='replicaSet=rs0&tls=true&tlsCAFile=/run/secrets/ca.pem&authSource=admin&w=majority&retryWrites=true&serverSelectionTimeoutMS=15000&maxPoolSize=10'
mongo_words=""
for s in identity catalog inventory order document media schema; do
  w=$(word); printf 'mongodb://svc_%s:%s@mongo:27017/?%s' "$s" "$w" "$OPTIONS" >"$SEC/mongo_url_$s"
  mongo_words="$mongo_words\"mongo_svc_$s\": \"$w\", "
done
ROOT_WORD=$(word)
for s in backup monitor; do mongo_words="$mongo_words\"mongo_svc_$s\": \"$(word)\", "; done
printf 'const SECRETS = {%s"mongo_root": "%s", "mongo_admin_ops": "%s"}; const SCHEMA_MODE = "external";\n' \
  "$mongo_words" "$ROOT_WORD" "$(word)" >"$WORK/mongo_secrets.js"
for s in relay $SERVICES; do printf %s "$(word)" >"$SEC/kafka_$s"; done
mkdir -p "$WORK/kafka"; cp "$SEC"/kafka_* "$WORK/kafka/"; cp "$WORK/pki/kafka.pem" "$WORK/pki/ca.pem" "$WORK/kafka/"
for s in admin exporter; do printf %s "$(word)" >"$WORK/kafka/kafka_$s"; done
for s in $SERVICES relay exporter; do
  w=$(word); printf %s "$w" >"$SEC/redis_$s"; printf 'redis://%s:%s@redis:6379/0' "$s" "$w" >"$SEC/redis_url_$s"
done
bash "$ROOT/deploy/redis/render-acl.sh" "$SEC" >/dev/null
# One secret per client of the sign-in service: the web clients (`stores` = SHOP, `sia`) and the services.
for pair in stores:oidc_client_secret_shop sia:oidc_client_secret_sia; do
  printf %s "$(word)" >"$WORK/signin/${pair%%:*}"; cp "$WORK/signin/${pair%%:*}" "$SEC/${pair#*:}"
done
for s in identity catalog inventory order document notification; do
  printf %s "$(word)" >"$WORK/signin/stores-$s"; cp "$WORK/signin/stores-$s" "$SEC/service_secret_$s"
done
for k in keystore:kafka truststore:ca; do
  printf 'ssl.%s.type=PEM\nssl.%s.location=/in/pki/%s.pem\n' "${k%:*}" "${k%:*}" "${k#*:}"
done >"$WORK/ssl.properties"; echo "security.protocol=SSL" >>"$WORK/ssl.properties"   # the broker's own (super) user
chmod -R a+rX "$WORK"   # test values: the containers run as other users than the one that made them

step "stand-ins: MongoDB and Kafka (their set-up runs beside the next steps)"
standins up -d --quiet-pull mongo kafka >"$WORK/logs/up-standins.log" 2>&1 || { cat "$WORK/logs/up-standins.log"; exit 1; }
mongosh_in() { standins exec -T mongo mongosh --quiet --tls --tlsCAFile /in/pki/ca.pem --host localhost "$@"; }
prepare_mongo() {
  for _ in $(seq 60); do mongosh_in --eval 1 >/dev/null 2>&1 && break; sleep 1; done
  mongosh_in --eval 'rs.initiate({_id: "rs0", members: [{_id: 0, host: "mongo:27017"}]}).ok' &&
    for _ in $(seq 30); do [ "$(mongosh_in --eval 'db.hello().isWritablePrimary' | tr -d '\r')" = true ] && break; sleep 1; done
  cat "$WORK/mongo_secrets.js" "$ROOT/deploy/mongo/roles.js" >"$WORK/roles.js"
  mongosh_in --file /in/roles.js
}
prepare_kafka() { standins run --rm -T kafka-setup; }   # users, topics and ACLs by the repository's own script
prepare_mongo >"$WORK/logs/prepare-mongo.log" 2>&1 & m=$!
prepare_kafka >"$WORK/logs/prepare-kafka.log" 2>&1 & k=$!
if [ "${BUILD:-1}" = 1 ]; then
  step "images"
  build() { # name dockerfile [build arguments]; a second try covers a package index that did not answer
    local log=$WORK/logs/build-$1.log
    for _ in 1 2; do docker build -f "$ROOT/$2" "${@:3}" -t "stores-suite/$1:test" "$ROOT" >"$log" 2>&1 && return 0; done
    echo "build of $1 failed"; tail -n 15 "$log"; return 1
  }
  group() { local p; for p in "$@"; do wait "$p"; done; }   # four at a time
  pids=(); for s in identity catalog inventory order; do build "$s" "services/$s-svc/Dockerfile" & pids+=($!); done; group "${pids[@]}"
  pids=(); for s in document notification; do build "$s" "services/$s-svc/Dockerfile" & pids+=($!); done
  build media services/media-worker/Dockerfile & pids+=($!)
  build gateway deploy/gateway/Dockerfile --build-arg AUTH_MODE=suite & pids+=($!)
  group "${pids[@]}"
fi

step "both hosts' containers and the sign-in service"
standins up -d --wait signin >>"$WORK/logs/up-standins.log" 2>&1 || { cat "$WORK/logs/up-standins.log"; exit 1; }
# Make both hosts' networks (nothing starts yet) and put the stand-ins on them: the compose file stays as it is.
full --profile workers --profile schema create --quiet-pull >"$WORK/logs/create-host1.log" 2>&1 || { tail "$WORK/logs/create-host1.log"; exit 1; }
small create >"$WORK/logs/create-host2.log" 2>&1 || { tail "$WORK/logs/create-host2.log"; exit 1; }
for h in full small; do for s in mongo kafka signin; do
  docker network connect --alias "$s" "stores-${h}_stores" "stores-standins-$s-1"
done; done
docker network connect --alias host1 stores-small_stores stores-full-clamav-1   # host 1's address on host 2
wait "$m" || { tail "$WORK/logs/prepare-mongo.log"; exit 1; }

schema() { # name of the run: every service's step, side by side; its output in one file per service
  local s pids=()
  for s in identity catalog inventory order document; do
    full --profile schema run --rm -T "stores-schema-$s" >"$WORK/logs/schema-$1-$s.log" 2>&1 & pids+=($!)
  done
  for s in "${pids[@]}"; do wait "$s" || { tail -n 5 "$WORK"/logs/schema-"$1"-*.log; return 1; }; done
}
start() { full --profile workers up -d --wait --wait-timeout 420 && small up -d --wait --wait-timeout 180; }

step "a service refuses to start before the schema step"
full run --rm -T --no-deps order-svc >"$WORK/logs/before-schema.log" 2>&1 &
early=$!
for _ in $(seq 40); do grep -q "schema step has not run" "$WORK/logs/before-schema.log" && break; sleep 1; done
check "order-svc says what to run" grep -q "stores-schema --service order" "$WORK/logs/before-schema.log"
docker ps -q --filter label=com.docker.compose.project=stores-full --filter label=com.docker.compose.oneoff=True \
  | xargs -r docker rm -f >/dev/null || true  # it ends by itself and --rm may be removing it at this very moment
wait "$early" 2>/dev/null || true

step "schema step"
schema first
check "the schema step changed the database" grep -hq ": changed " "$WORK"/logs/schema-first-*.log
schema second
nothing_left() { ! grep -h ": changed " "$WORK"/logs/schema-second-*.log; }
check "a second run finds nothing to change" nothing_left

step "both hosts, first start"
wait "$k" || { tail "$WORK/logs/prepare-kafka.log"; exit 1; }
start >"$WORK/logs/up-first.log" 2>&1 || { tail -n 20 "$WORK/logs/up-first.log"; exit 1; }
ok "every container healthy on both hosts"

step "both hosts, second start (containers made anew, data kept)"
restart() { full --profile workers up -d --force-recreate --wait --wait-timeout 420 && small up -d --force-recreate --wait --wait-timeout 180; }
# clamav is made anew too, so host 2 needs its name for it again.
restart >"$WORK/logs/up-second.log" 2>&1 || { tail -n 20 "$WORK/logs/up-second.log"; exit 1; }
docker network connect --alias host1 stores-small_stores stores-full-clamav-1
ok "every container healthy on both hosts"

step "checks"
"$PYTHON" "$HERE/check.py" || fails=$((fails + 1))
if "$PYTHON" -c "import httpx" 2>/dev/null; then "$PYTHON" "$HERE/mobile_journey.py" || fails=$((fails + 1))
else docker run --rm --network host -v "$HERE/mobile_journey.py:/m.py:ro" stores-suite/identity:test python /m.py || fails=$((fails + 1)); fi
restarts() { docker ps -aq --filter label=com.docker.compose.project="stores-$1" | xargs docker inspect -f '{{.Name}} {{.RestartCount}} {{.State.OOMKilled}}' | grep -v ' 0 false$'; }
no_restarts() { ! restarts "$1"; }
check "host 1: nothing restarted or ran out of memory" no_restarts full
check "host 2: nothing restarted or ran out of memory" no_restarts small

if [ "$MODE" = ci ]; then
  step "browser journeys"
  (cd "$ROOT" && npx playwright test -c tests/e2e-suite) || fails=$((fails + 1))
fi

if [ "$MODE" != up ]; then
  step "host 1 down: host 2 goes on"
  full --profile workers stop -t 5 >/dev/null 2>&1
  "$PYTHON" "$HERE/check.py" --host1-down || fails=$((fails + 1))
  step "host 2 takes over the background processes"
  if HOST2_CLAMD=clamav small --profile workers up -d --wait --wait-timeout 420 >"$WORK/logs/up-takeover.log" 2>&1; then
    "$PYTHON" "$HERE/check.py" --taken-over || fails=$((fails + 1))
  else bad "host 2 with the background processes is healthy"; tail -n 20 "$WORK/logs/up-takeover.log"; fi
fi

step "done"
if [ "$fails" -gt 0 ]; then echo "$fails part(s) failed"; exit 1; fi
echo "suite harness: all checks passed"
