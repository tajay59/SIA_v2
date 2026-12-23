#!/bin/sh
# Gateway start-up step (in the image: /docker-entrypoint.d/15-gateway-lists.sh, before the templates are
# rendered). Checks the mode settings and the redirect addresses and writes the address lists nginx includes:
#
#   GATEWAY_TRUSTED_PROXIES    whose X-Forwarded-For is believed (the load balancer's addresses)
#   GATEWAY_BACKCHANNEL_ALLOW  who may call the back-channel logout path (the sign-in service's addresses)
#   GATEWAY_METRICS_ALLOW      who may read the metrics listener (Prometheus, an admin PC)
#
# Each is a list of addresses or CIDR ranges separated by commas or spaces. Empty or unset = nobody.
# An entry that is not an address stops the start: a typing mistake must not open or close a path silently.
set -eu

out=${GATEWAY_LISTS_DIR:-/etc/nginx/gateway-lists}

case "${GATEWAY_AUTH_MODE:-}" in
  own | suite) ;;
  *) echo "gateway: GATEWAY_AUTH_MODE must be own or suite (it has no default)" >&2; exit 1 ;;
esac
# The web apps are built for one of the two modes: with the other they would show the wrong sign-in.
built=$(cat "${GATEWAY_BUILT_MODE_FILE:-/srv/web/auth-mode}" 2>/dev/null || true)
if [ "$built" != "$GATEWAY_AUTH_MODE" ]; then
  echo "gateway: GATEWAY_AUTH_MODE is $GATEWAY_AUTH_MODE but the web apps in this image are built for '${built:-unknown}'" >&2
  exit 1
fi
case "${GATEWAY_FILE_STORE:-}" in
  local | gridfs) ;;
  *) echo "gateway: GATEWAY_FILE_STORE must be local or gridfs" >&2; exit 1 ;;
esac

# entries <setting name> <value>: one checked entry per line.
entries() {
  for entry in $(printf '%s' "$2" | tr ',' ' '); do
    if ! printf '%s\n' "$entry" | grep -Eq '^([0-9]{1,3}(\.[0-9]{1,3}){3}|[0-9A-Fa-f:]*:[0-9A-Fa-f:]*)(/[0-9]{1,3})?$'; then
      echo "gateway: $1: '$entry' is not an address or a CIDR range" >&2
      return 1
    fi
    printf '%s\n' "$entry"
  done
}

# suite: the addresses behind /go/... (written into the configuration, so checked first).
if [ "$GATEWAY_AUTH_MODE" = suite ]; then
  for pair in "GATEWAY_ACCOUNT_URL ${GATEWAY_ACCOUNT_URL:-}" "GATEWAY_ACCOUNT_ADMIN_URL ${GATEWAY_ACCOUNT_ADMIN_URL:-}" \
    "GATEWAY_SHOP_URL ${GATEWAY_SHOP_URL:-}"; do
    if ! printf '%s\n' "${pair#* }" | grep -Eqx 'https?://[A-Za-z0-9.-]+(:[0-9]+)?([/?#][A-Za-z0-9._~/?#=&%+-]*)?'; then
      echo "gateway: ${pair%% *}: '${pair#* }' is not a web address (needed in suite mode)" >&2
      exit 1
    fi
  done
fi

mkdir -p "$out"
proxies=$(entries GATEWAY_TRUSTED_PROXIES "${GATEWAY_TRUSTED_PROXIES:-}")
signin=$(entries GATEWAY_BACKCHANNEL_ALLOW "${GATEWAY_BACKCHANNEL_ALLOW:-}")
monitors=$(entries GATEWAY_METRICS_ALLOW "${GATEWAY_METRICS_ALLOW:-}")

# set_real_ip_from lines (http level) and `<address> 1;` lines for the geo blocks.
: > "$out/trusted-proxies.inc"
for a in $proxies; do printf 'set_real_ip_from %s;\n' "$a" >> "$out/trusted-proxies.inc"; done
write_geo() {
  file=$out/$1
  shift
  : > "$file"
  for a in "$@"; do printf '%s 1;\n' "$a" >> "$file"; done
}
# shellcheck disable=SC2086  # one argument per entry on purpose
write_geo trusted-proxies-geo.inc $proxies
# shellcheck disable=SC2086
write_geo backchannel-geo.inc $signin
# shellcheck disable=SC2086
write_geo metrics-geo.inc $monitors

echo "gateway: mode ${GATEWAY_AUTH_MODE}, files ${GATEWAY_FILE_STORE}; lists: $(echo "$proxies" | wc -w) proxies, $(echo "$signin" | wc -w) sign-in service, $(echo "$monitors" | wc -w) monitors"
