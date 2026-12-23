#!/usr/bin/env bash
# kafka-setup job (INFRASTRUCTURE Â§5.2, TR-SEC-7): SCRAM users, topics, ACLs. Idempotent; runs on every deploy.
# Runs inside the apache/kafka image on the INTERNAL (mTLS) listener with the broker certificate, which is a
# super user; that is how the very first SCRAM user (admin) gets created in KRaft.
#   env: BOOTSTRAP (kafka1:9094,...), REPLICATION (3), SECRETS_DIR (/run/secrets)
#        PARTITIONS, RETRY_PARTITIONS, MIN_ISR: see create-topics.sh (unset = this cluster's values)
#        IDEMPOTENT_WRITE_ACL (true): false leaves out the cluster-level IdempotentWrite grant, which
#        Kafka 3.0 and later no longer need (a producer with Write on a topic may be idempotent)
#        ACCOUNT_EVENTS_TOPIC (unset): the sign-in service's audit topic, when it is on this cluster;
#        identity may then read it (AUTH_MODE=suite, identity_svc.account_events)
#        USER_PREFIX (unset): put in front of every user and group name (e.g. stores- on a shared broker, with
#        the services' KAFKA_GROUP_PREFIX the same); the password files keep their names (kafka_<service>)
#        JOBS (1): Kafka commands run side by side
set -euo pipefail
X=${USER_PREFIX:-}
B=${BOOTSTRAP:-kafka1:9094,kafka2:9094,kafka3:9094}
S=${SECRETS_DIR:-/run/secrets}
BIN=/opt/kafka/bin
CFG=/tmp/admin.properties
cat > "$CFG" <<EOF
security.protocol=SSL
ssl.keystore.type=PEM
ssl.keystore.location=$S/kafka.pem
ssl.truststore.type=PEM
ssl.truststore.location=$S/ca.pem
EOF

until $BIN/kafka-topics.sh --bootstrap-server "$B" --command-config "$CFG" --list >/dev/null 2>&1; do
  echo "waiting for kafka"; sleep 3
done

# Each kafka-*.sh call starts a JVM. JOBS=1 (default): one after another; more: that many side by side. A failed
# call ends the script either way.
PIDS=()
par() { "$@" & PIDS+=("$!"); if [ "${#PIDS[@]}" -ge "${JOBS:-1}" ]; then par_end; fi; }
par_end() { local p; for p in "${PIDS[@]}"; do wait "$p"; done; PIDS=(); }

# 1. SCRAM credentials: admin (ops, over SASL_SSL) and every service principal.
USERS="admin identity catalog inventory order document notification media relay exporter"
for u in $USERS; do
  par $BIN/kafka-configs.sh --bootstrap-server "$B" --command-config "$CFG" --alter --entity-type users \
    --entity-name "$X$u" --add-config "SCRAM-SHA-512=[password=$(cat "$S/kafka_$u")]"
done >/dev/null
par_end
echo "scram users ready"

# 2. Topics (shared script; same list as dev).
BOOTSTRAP="$B" REPLICATION="${REPLICATION:-3}" COMMAND_CONFIG="$CFG" bash /setup/create-topics.sh

# 3. ACLs: producers write only their own topics; consumers read their topics via their own group and may
#    write (and re-read) only the retry/DLQ topics of what they consume (TAD §5.3). One kafka-acls call per
#    rule set (each call starts a JVM), with many --topic arguments.
acl() { par $BIN/kafka-acls.sh --bootstrap-server "$B" --command-config "$CFG" --add --force "$@" >/dev/null; }
topics() { local a=(); for t in "$@"; do a+=(--topic "$t"); done; echo "${a[@]}"; }
produce() { # principal topic...
  local p=$1; shift
  # shellcheck disable=SC2046
  acl --allow-principal "User:$X$p" --operation Write --operation Describe $(topics "$@")
  if [ "${IDEMPOTENT_WRITE_ACL:-true}" = true ]; then acl --allow-principal "User:$X$p" --operation IdempotentWrite --cluster; fi
}
consume() { # principal group topic...
  local p=$1 g=$2; shift 2
  local retry=() rw=()
  for t in "$@"; do retry+=("$t.retry"); rw+=("$t.retry" "$t.dlq"); done
  # shellcheck disable=SC2046
  acl --allow-principal "User:$X$p" --operation Read --operation Describe $(topics "$@" "${retry[@]}")
  # shellcheck disable=SC2046
  acl --allow-principal "User:$X$p" --operation Write --operation Describe $(topics "${rw[@]}")
  acl --allow-principal "User:$X$p" --operation Read --group "$X$g" --resource-pattern-type prefixed
}

# Relays publish every service's outbox (one principal for all relays).
produce relay identity.user.events catalog.product.events inventory.stock.events order.events document.events media.jobs audit.events
produce media media.results
# document-svc owns no collection, so no outbox: it publishes its own events (TAD §4.5).
produce document document.events audit.events
# NOTIFY_MODE=suite: notification-svc writes one event per mail for the suite's mail service.
produce notification notify.outbound

consume identity identity identity.user.events audit.events
# Another service's topic: read only, and no .retry/.dlq of it (`consume` would grant writes there).
if [ -n "${ACCOUNT_EVENTS_TOPIC:-}" ]; then
  acl --allow-principal "User:${X}identity" --operation Read --operation Describe --topic "$ACCOUNT_EVENTS_TOPIC"
fi
consume catalog catalog identity.user.events media.results inventory.stock.events
consume inventory inventory order.events catalog.product.events
consume order order inventory.stock.events catalog.product.events document.events identity.user.events
consume document document order.events
consume notification notification identity.user.events order.events document.events inventory.stock.events
consume media media media.jobs
acl --allow-principal "User:${X}exporter" --operation Describe --topic '*' --group '*'
acl --allow-principal "User:${X}exporter" --operation Describe --cluster
par_end
echo "acls ready"
rm -f "$CFG"
