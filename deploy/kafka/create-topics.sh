#!/usr/bin/env bash
# Create every topic from TAD §5 (idempotent). Prod: REPLICATION=3, min.insync.replicas=2.
# Settings (all optional; unset keeps the counts below and the broker's own min.insync.replicas):
#   REPLICATION       replication factor (default 3; 1 on a single broker)
#   PARTITIONS        partitions of every main topic (e.g. 3)
#   RETRY_PARTITIONS  partitions of every .retry and .dlq topic (default: as its main topic)
#   MIN_ISR           min.insync.replicas per topic (keep it at or below REPLICATION)
#   JOBS              topics made side by side (default 1)
# An existing topic is left as it is (--if-not-exists).
set -euo pipefail
B=${BOOTSTRAP:-kafka:9092}; R=${REPLICATION:-3}
KT="/opt/kafka/bin/kafka-topics.sh ${COMMAND_CONFIG:+--command-config $COMMAND_CONFIG}"
until $KT --bootstrap-server "$B" --list >/dev/null 2>&1; do echo "waiting for kafka"; sleep 2; done
mk() { # name partitions retention-ms|compact
  local name=$1 parts=$2 ret=$3 cfg
  case $name in *.retry|*.dlq) parts=${RETRY_PARTITIONS:-$parts} ;; *) parts=${PARTITIONS:-$parts} ;; esac
  if [ "$ret" = compact ]; then cfg="--config cleanup.policy=compact"; else cfg="--config retention.ms=$ret"; fi
  if [ -n "${MIN_ISR:-}" ]; then cfg="$cfg --config min.insync.replicas=$MIN_ISR"; fi
  $KT --bootstrap-server "$B" --create --if-not-exists --topic "$name" --partitions "$parts" --replication-factor "$R" $cfg
}
# Each kafka-*.sh call starts a JVM. JOBS=1 (default): one after another; more: that many side by side. A failed
# call ends the script either way.
PIDS=()
par() { "$@" & PIDS+=("$!"); if [ "${#PIDS[@]}" -ge "${JOBS:-1}" ]; then par_end; fi; }
par_end() { local p; for p in "${PIDS[@]}"; do wait "$p"; done; PIDS=(); }
DAY=86400000
par mk identity.user.events 6 compact
par mk catalog.product.events 12 compact
par mk inventory.stock.events 12 $((7*DAY))
par mk order.events 12 $((7*DAY))
par mk document.events 6 $((7*DAY))
par mk media.jobs 4 $((3*DAY))
par mk media.results 4 $((3*DAY))
par mk audit.events 6 $((30*DAY))
par_end
mk_retry() { # the .retry and .dlq topics of a main topic, with its partitions
  local p; p=$($KT --bootstrap-server "$B" --describe --topic "$1" | grep -o 'PartitionCount: *[0-9]*' | grep -o '[0-9]*$')
  mk "$1.retry" "$p" $((14*DAY)); mk "$1.dlq" "$p" $((14*DAY))
}
for t in identity.user.events catalog.product.events inventory.stock.events order.events document.events media.jobs media.results audit.events; do
  par mk_retry "$t"
done
par_end
# Mail events for the suite's mail service (notification-svc, NOTIFY_MODE=suite). Stores only writes it, so it
# has no retry or DLQ topic here.
mk notify.outbound 3 $((7*DAY))
echo "topics ready"
