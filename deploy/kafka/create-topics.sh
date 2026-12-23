#!/usr/bin/env bash
# Create every topic from TAD §5 (idempotent). Prod: REPLICATION=3, min.insync.replicas=2.
# Settings (all optional; unset keeps the counts below and the broker's own min.insync.replicas):
#   REPLICATION       replication factor (default 3; 1 on a single broker)
#   PARTITIONS        partitions of every main topic (e.g. 3)
#   RETRY_PARTITIONS  partitions of every .retry and .dlq topic (default: as its main topic)
#   MIN_ISR           min.insync.replicas per topic (keep it at or below REPLICATION)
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
DAY=86400000
mk identity.user.events 6 compact
mk catalog.product.events 12 compact
mk inventory.stock.events 12 $((7*DAY))
mk order.events 12 $((7*DAY))
mk document.events 6 $((7*DAY))
mk media.jobs 4 $((3*DAY))
mk media.results 4 $((3*DAY))
mk audit.events 6 $((30*DAY))
for t in identity.user.events catalog.product.events inventory.stock.events order.events document.events media.jobs media.results audit.events; do
  p=$($KT --bootstrap-server "$B" --describe --topic "$t" | grep -o 'PartitionCount: *[0-9]*' | grep -o '[0-9]*$')
  mk "$t.retry" "$p" $((14*DAY)); mk "$t.dlq" "$p" $((14*DAY))
done
# Mail events for the suite's mail service (notification-svc, NOTIFY_MODE=suite). Stores only writes it, so it
# has no retry or DLQ topic here.
mk notify.outbound 3 $((7*DAY))
echo "topics ready"
