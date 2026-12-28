#!/bin/sh
# Runs INSIDE the test container started by test.sh (nginx image; templates at /etc/nginx/templates, this
# folder at /gateway). Renders every mode, `nginx -t` on each, then starts nginx with stub upstreams (more
# server blocks in the same nginx) and checks what the gateway does. Source addresses on loopback stand for
# the parties: 127.0.0.2 a trusted proxy, 127.0.0.3 the sign-in service, 127.0.0.4 a monitor, 127.0.0.1 anyone.
set -eu

apk add --no-cache -q curl >/dev/null
rm -f /etc/nginx/conf.d/default.conf
mkdir -p /srv/web/shop /srv/web/sia /srv/sia-data/public/products /srv/sia-data/protected /srv/app-links
echo shop-index > /srv/web/shop/index.html
echo sia-index > /srv/web/sia/index.html

export NGINX_ENVSUBST_OUTPUT_DIR=/etc/nginx/conf.d
export GATEWAY_RESOLVER=127.0.0.11 GATEWAY_SIGNIN_RATE=30r/m GATEWAY_MEDIA_CACHE_SIZE=16m
export GATEWAY_CSP_CONNECT='wss://$host' GATEWAY_ERROR_BASE=https://errors.example
export GATEWAY_UPSTREAM_IDENTITY=127.0.0.1:9001 GATEWAY_UPSTREAM_CATALOG=127.0.0.1:9002
export GATEWAY_UPSTREAM_PUSH=127.0.0.1:9003 GATEWAY_UPSTREAM_INVENTORY=127.0.0.1:9004
export GATEWAY_UPSTREAM_ORDER=127.0.0.1:9005 GATEWAY_UPSTREAM_DOCUMENT=127.0.0.1:9006
export GATEWAY_UPSTREAM_NOTIFICATION=127.0.0.1:9007
export GATEWAY_ACCOUNT_URL=https://signin.example/profile GATEWAY_ACCOUNT_ADMIN_URL='https://signin.example/admin?view=people'
export GATEWAY_SHOP_URL=http://shop.example:8080 GATEWAY_BUILT_MODE_FILE=/tmp/auth-mode
export GATEWAY_TRUSTED_PROXIES=127.0.0.2 GATEWAY_BACKCHANNEL_ALLOW=127.0.0.3 GATEWAY_METRICS_ALLOW="127.0.0.4, 192.0.2.0/24"

# Stub upstreams. The session stub answers by the cookie `stub`, or by a phone's handle sent as Bearer;
# everything else echoes what it was sent.
cat > /etc/nginx/conf.d/stub.conf <<'STUB'
server {
  listen 127.0.0.1:9001;
  listen 127.0.0.1:9002;
  listen 127.0.0.1:9003;
  listen 127.0.0.1:9004;
  listen 127.0.0.1:9005;
  listen 127.0.0.1:9006;
  listen 127.0.0.1:9007;
  access_log off;
  client_max_body_size 0;  # the limits checked are the gateway's own
  location = /api/identity/v1/internal/session {
    if ($http_x_session_app = "") { return 400; }
    if ($cookie_stub = active) {
      add_header X-Session-Authorization "Bearer stub.$http_x_session_app.$http_x_original_method" always;
      add_header X-Session-State active always;
      return 204;
    }
    if ($http_authorization = "Bearer phone-handle") {
      add_header X-Session-Authorization "Bearer stub.phone.$http_x_session_app.$http_x_original_method" always;
      add_header X-Session-State active always;
      return 204;
    }
    if ($http_authorization = "Bearer phone-ended") { return 401; }
    if ($cookie_stub = ended) { return 401; }
    if ($cookie_stub = csrf) { return 403; }
    if ($cookie_stub = down) { return 503; }
    if ($cookie_stub = gone) { return 502; }
    if ($cookie_stub = bad) { return 400; }
    return 204;
  }
  location = /health/ready { return 200 "ready\n"; }
  location = /metrics { return 200 "stub_metric 1\n"; }
  location /media/ {
    add_header Cache-Control "public, max-age=31536000, immutable" always;
    add_header Set-Cookie "stray=1" always;
    return 200 "media $msec $request_id\n";
  }
  location / {
    return 200 "port=[$server_port] uri=[$request_uri] method=[$request_method] auth=[$http_authorization] realip=[$http_x_real_ip] xff=[$http_x_forwarded_for] proto=[$http_x_forwarded_proto] range=[$http_range] ifrange=[$http_if_range] app=[$http_x_session_app] host=[$http_host]\n";
  }
}
STUB

render() {  # render <auth mode> <file store>
  echo "$1" > /tmp/auth-mode
  GATEWAY_AUTH_MODE=$1 GATEWAY_FILE_STORE=$2 sh /gateway/render-lists.sh >/dev/null
  GATEWAY_AUTH_MODE=$1 GATEWAY_FILE_STORE=$2 /docker-entrypoint.sh nginx -t -q >/tmp/render.log 2>&1 || {
    cat /tmp/render.log
    echo "FAIL: nginx -t ($1, $2)"
    exit 1
  }
  echo "ok   nginx -t ($1, $2)"
}

fails=0
ok() { echo "ok   $1"; }
bad() {
  echo "FAIL $1"
  fails=$((fails + 1))
}
# status <want> <label> <curl args...>
status() {
  want=$1 label=$2
  shift 2
  got=$(curl -s -o /tmp/body -D /tmp/head -w '%{http_code}' "$@" || true)
  if [ "$got" = "$want" ]; then ok "$label ($got)"; else bad "$label: got $got, wanted $want"; fi
}
# has <label> <text>: the last body contains the text; hdr / nohdr: the last response headers.
has() { if grep -qF -- "$2" /tmp/body; then ok "$1"; else bad "$1: body is $(cat /tmp/body)"; fi; }
hdr() { if grep -qiF -- "$2" /tmp/head; then ok "$1"; else bad "$1: headers are $(tr -d '\r' < /tmp/head | tr '\n' '|')"; fi; }
nohdr() { if grep -qiF -- "$2" /tmp/head; then bad "$1: header present"; else ok "$1"; fi; }

SHOP=http://127.0.0.1:8101
SIA=http://127.0.0.1:8103
METRICS=http://127.0.0.1:9201
SENT='Authorization: Bearer sent-by-the-client'

# --- the start-up step refuses what it cannot read
echo suite > /tmp/auth-mode
if GATEWAY_AUTH_MODE='' GATEWAY_FILE_STORE=local sh /gateway/render-lists.sh >/dev/null 2>&1; then bad "no auth mode accepted"; else ok "no auth mode: refused"; fi
if GATEWAY_AUTH_MODE=suite GATEWAY_FILE_STORE=s3 sh /gateway/render-lists.sh >/dev/null 2>&1; then bad "unknown file store accepted"; else ok "unknown file store: refused"; fi
if GATEWAY_AUTH_MODE=suite GATEWAY_FILE_STORE=local GATEWAY_METRICS_ALLOW='10.0.0.1; allow all' sh /gateway/render-lists.sh >/dev/null 2>&1; then bad "bad list entry accepted"; else ok "bad list entry: refused"; fi

if GATEWAY_AUTH_MODE=own GATEWAY_FILE_STORE=local sh /gateway/render-lists.sh >/dev/null 2>&1; then bad "web apps built for the other mode accepted"; else ok "web apps built for the other mode: refused"; fi
if GATEWAY_AUTH_MODE=suite GATEWAY_FILE_STORE=local GATEWAY_BUILT_MODE_FILE=/none sh /gateway/render-lists.sh >/dev/null 2>&1; then bad "unknown web build accepted"; else ok "unknown web build: refused"; fi
for a in '' 'signin.example' 'https://a.example/";return 200 "x'; do
  if GATEWAY_AUTH_MODE=suite GATEWAY_FILE_STORE=local GATEWAY_ACCOUNT_URL="$a" sh /gateway/render-lists.sh >/dev/null 2>&1; then bad "account address '$a' accepted"; else ok "account address '$a': refused"; fi
done
if GATEWAY_AUTH_MODE=suite GATEWAY_FILE_STORE=local sh /gateway/render-lists.sh >/dev/null 2>&1; then ok "good settings: accepted"; else bad "good settings refused"; fi

# Every API path reaches its own service (each stub has its own port). The session check runs inside the same request
# and nginx shares variables with it, so it must not change the address the request goes to.
own_service() {  # own_service <mode>
  while read -r port path; do
    status 200 "$1: $path" -b stub=active "$SIA$path"
    has "$1: $path reaches its own service" "port=[$port]"
  done <<'PATHS'
9001 /api/identity/v1/me
9002 /api/catalog/v1/products
9002 /api/catalog/v1/products/P1/images
9002 /api/catalog/v1/admin/announcements/images
9003 /api/catalog/v1/announcements/stream
9004 /api/inventory/v1/stock
9005 /api/orders/v1/requests
9006 /api/documents/v1/files
9006 /api/documents/v1/files/F1
PATHS
}
# How large a body each route lets through: the upload routes their files, every other route 1 MB.
body_limits() {  # body_limits <mode>
  for mb in 2 21 22 211; do [ -f /tmp/$mb.mb ] || dd if=/dev/zero of=/tmp/$mb.mb bs=1M count=$mb 2>/dev/null; done
  while read -r want mb path; do
    status "$want" "$1: $mb MB to $path" -X POST -b stub=active -H 'Content-Type: application/octet-stream' --data-binary "@/tmp/$mb.mb" "$SIA$path"
  done <<'LIMITS'
200 21 /api/documents/v1/files
413 22 /api/documents/v1/files
413 2 /api/documents/v1/files/F1
413 2 /api/documents/v1/requests/R1/invoice-preview
200 21 /api/catalog/v1/admin/announcements/images
413 22 /api/catalog/v1/admin/announcements/images
413 2 /api/catalog/v1/admin/announcements
200 22 /api/catalog/v1/products/P1/images
413 211 /api/catalog/v1/products/P1/images
413 2 /api/catalog/v1/products
413 2 /api/orders/v1/requests
413 2 /api/inventory/v1/scans
413 2 /api/identity/v1/me
LIMITS
  # Without a length in its header the body is counted while it is read.
  status 413 "$1: 2 MB without a length" -X POST -b stub=active -H 'Content-Type: application/json' -H 'Transfer-Encoding: chunked' --data-binary @/tmp/2.mb "$SIA/api/documents/v1/requests/R1/invoice-preview"
}
# --- every combination passes nginx -t
render own local
render own gridfs
render suite local
render suite gridfs

# --- suite mode, files in the database
nginx >/tmp/nginx.log 2>&1   # its log is shown only when a check fails
sleep 1

own_service suite
body_limits suite
status 200 "suite: API call with a session" -H "$SENT" -b stub=active "$SHOP/api/orders/v1/requests?x=1"
has "Authorization replaced by the session's token (SHOP, GET)" "auth=[Bearer stub.shop.GET]"
has "request URI kept" "uri=[/api/orders/v1/requests?x=1]"
has "Host kept with its port (services compare it with Origin)" "host=[127.0.0.1:8101]"
has "session headers do not reach the service" "app=[]"
status 200 "suite: write with a session on SIA" -X POST -H "$SENT" -b stub=active "$SIA/api/inventory/v1/scans"
has "Authorization replaced (SIA, POST)" "auth=[Bearer stub.sia.POST]"
status 200 "suite: visitor (no session)" -H "$SENT" "$SHOP/api/catalog/v1/products"
has "visitor: the client's Authorization is dropped" "auth=[]"
status 200 "suite: upload path with a session" -X POST -b stub=active -d x "$SIA/api/catalog/v1/products/P1/images"
has "upload path: Authorization replaced" "auth=[Bearer stub.sia.POST]"
status 200 "suite: announcement socket path" -H "$SENT" -b stub=active "$SHOP/api/catalog/v1/announcements/stream"
has "socket path: Authorization replaced" "auth=[Bearer stub.shop.GET]"
has "socket path: Host kept with its port" "host=[127.0.0.1:8101]"

status 401 "suite: ended session" -b stub=ended "$SHOP/api/orders/v1/requests"
has "401 says SESSION_ENDED" '"code":"SESSION_ENDED"'
hdr "401 is a problem document" "content-type: application/problem+json"
nohdr "401 clears no cookie" "set-cookie"
status 403 "suite: write refused by the session check" -X POST -b stub=csrf "$SHOP/api/orders/v1/cart/items"
has "403 says CSRF_FAILED" '"code":"CSRF_FAILED"'
status 503 "suite: session service answers 503" -b stub=down "$SHOP/api/orders/v1/requests"
has "503 says SESSION_UNAVAILABLE" '"code":"SESSION_UNAVAILABLE"'
hdr "503 carries Retry-After" "retry-after: 5"
status 503 "suite: session service answers 502" -b stub=gone "$SHOP/api/orders/v1/requests"
status 500 "suite: session service answers 400 (gateway fault)" -b stub=bad "$SHOP/api/orders/v1/requests"
nohdr "500 carries no Retry-After" "retry-after"

status 404 "session path from outside: /_session" -b stub=active "$SHOP/_session"
nohdr "no token on /_session" "x-session-authorization"
status 404 "session path from outside: /api/identity/v1/internal/session" -b stub=active "$SHOP/api/identity/v1/internal/session"
status 404 "session path from outside: encoded" -b stub=active "$SIA/api/identity/v1/%69nternal/session"
status 404 "internal paths of other services" "$SIA/api/orders/v1/internal/requests/1"

status 200 "sign-in start with an ended session's cookie" -H "$SENT" -b stub=ended "$SHOP/api/identity/v1/auth/login?app=shop"
has "sign-in: the client's Authorization is dropped" "auth=[]"
status 200 "sign-in return with an ended session's cookie" -b stub=ended "$SIA/api/identity/v1/auth/callback?code=c&state=s"
status 200 "logout with an ended session's cookie" -X POST -b stub=ended "$SIA/api/identity/v1/auth/logout"

# SIA Mobile: the handle reaches the session check as Bearer and never a service.
PHONE='Authorization: Bearer phone-handle'
status 200 "phone: write with a handle, no cookie, no CSRF token" -X POST -H "$PHONE" "$SIA/api/inventory/v1/scans"
has "phone: the handle is replaced by the session's token" "auth=[Bearer stub.phone.sia.POST]"
status 401 "phone: ended session" -H 'Authorization: Bearer phone-ended' "$SIA/api/orders/v1/requests"
has "phone: 401 says SESSION_ENDED" '"code":"SESSION_ENDED"'
for p in start exchange sign-out; do
  status 200 "phone: $p runs no session check" --interface 127.0.0.6 -H 'Authorization: Bearer phone-ended' "$SIA/api/identity/v1/auth/mobile/$p"
  has "phone: $p drops the client's Authorization" "auth=[]"
done
status 404 "App Link file: not mounted" "$SIA/.well-known/assetlinks.json"
echo '[]' > /srv/app-links/assetlinks.json
status 200 "App Link file" "$SIA/.well-known/assetlinks.json"
hdr "App Link file is JSON" "content-type: application/json"
status 404 "App Link file: not on the SHOP port" "$SHOP/.well-known/assetlinks.json"
status 200 "App Link return page" "$SIA/app/signed-in?code=c&state=s"
has "return page says what to do" "Go back to SIA Mobile"
hdr "return page is HTML" "content-type: text/html"
hdr "return page is not stored" "cache-control: no-store"

status 302 "link to the sign-in service's profile page" -b stub=ended "$SHOP/go/account"
hdr "profile link target" "location: https://signin.example/profile"
status 302 "link to its administration pages" "$SIA/go/account-admin"
hdr "administration link target" "location: https://signin.example/admin?view=people"
status 302 "link to SHOP" "$SIA/go/shop"
hdr "SHOP link target" "location: http://shop.example:8080"

BC=/api/identity/v1/auth/backchannel-logout
status 403 "back-channel logout: anyone" -X POST -d logout_token=x "$SHOP$BC"
status 403 "back-channel logout: anyone claiming the allowed address" -X POST -d logout_token=x -H 'X-Forwarded-For: 127.0.0.3' "$SHOP$BC"
status 403 "back-channel logout: through a trusted proxy" --interface 127.0.0.2 -X POST -d logout_token=x -H 'X-Forwarded-For: 127.0.0.3' "$SHOP$BC"
status 200 "back-channel logout: the sign-in service" --interface 127.0.0.3 -X POST -d logout_token=x "$SHOP$BC"
status 200 "back-channel logout: the sign-in service, SIA port" --interface 127.0.0.3 -X POST -d logout_token=x "$SIA$BC"

status 200 "X-Forwarded-For from anyone" -H 'X-Forwarded-For: 198.51.100.7' -H 'X-Forwarded-Proto: https' "$SHOP/api/catalog/v1/products"
has "not believed: client is the peer" "realip=[127.0.0.1] xff=[127.0.0.1] proto=[http]"
status 200 "X-Forwarded-For from a trusted proxy" --interface 127.0.0.2 -H 'X-Forwarded-For: 203.0.113.9, 198.51.100.7' -H 'X-Forwarded-Proto: https' "$SHOP/api/catalog/v1/products"
has "believed: last address the proxy added, and its scheme" "realip=[198.51.100.7] xff=[198.51.100.7] proto=[https]"

status 404 "inventory API on the SHOP port" -b stub=active "$SHOP/api/inventory/v1/stock"
status 200 "inventory API on the SIA port" -b stub=active "$SIA/api/inventory/v1/stock"
status 404 "unknown API path is not the web app" "$SHOP/api/nothing/v1/x"
status 200 "web app page" "$SHOP/requests/123"
has "SHOP page from the SHOP build" "shop-index"
hdr "page carries the CSP" "content-security-policy: default-src 'self'"
status 200 "web app page (SIA)" "$SIA/"
has "SIA page from the SIA build" "sia-index"
status 200 "health goes through the session service" "$SHOP/health"
has "readiness answer" "ready"

status 200 "documents: ranged download" -b stub=active -H 'Range: bytes=0-9' -H 'If-Range: "abc"' "$SHOP/api/documents/v1/files/F1"
has "Range and If-Range reach the service" 'range=[bytes=0-9] ifrange=["abc"]'

status 200 "media from the service (first)" -b stub=ended "$SHOP/media/products/a.webp?v=1"
hdr "media: not from the cache yet" "x-cache-status: MISS"
hdr "media: the service's cache header goes out" "cache-control: public, max-age=31536000, immutable"
nohdr "media: no cookie from the service" "set-cookie"
first=$(cat /tmp/body)
status 200 "media from the service (second, other query string)" "$SIA/media/products/a.webp?v=2"
hdr "media: from the cache" "x-cache-status: HIT"
if [ "$first" = "$(cat /tmp/body)" ]; then ok "media: same stored copy"; else bad "media: a second copy was fetched"; fi
status 404 "no /_protected/ in this mode" "$SHOP/_protected/x.pdf"

status 403 "metrics: anyone" "$METRICS/metrics/identity"
status 403 "metrics: anyone claiming a monitor's address" -H 'X-Forwarded-For: 127.0.0.4' "$METRICS/metrics/identity"
status 200 "metrics: a monitor" --interface 127.0.0.4 "$METRICS/metrics/identity"
has "metrics text" "stub_metric 1"
for s in catalog catalog-push inventory order document notification; do
  status 200 "metrics: $s" --interface 127.0.0.4 "$METRICS/metrics/$s"
done
status 404 "metrics: unknown service" --interface 127.0.0.4 "$METRICS/metrics/mongo"
status 404 "metrics: nothing else on the listener" --interface 127.0.0.4 "$METRICS/api/orders/v1/requests"
status 200 "container health (loopback listener)" http://127.0.0.1:8100/health

# Sign-in rate limit (30 a minute, burst 10): the 14 calls come within a second.
limited=0
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14; do
  [ "$(curl -s -o /dev/null -w '%{http_code}' --interface 127.0.0.5 "$SHOP/api/identity/v1/auth/login?app=shop")" = 429 ] && limited=$((limited + 1))
done
if [ "$limited" -ge 1 ]; then ok "sign-in is rate limited ($limited of 14 refused)"; else bad "sign-in is not rate limited"; fi

limited=0
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14; do
  [ "$(curl -s -o /dev/null -w '%{http_code}' --interface 127.0.0.7 -X POST "$SIA/api/identity/v1/auth/mobile/exchange")" = 429 ] && limited=$((limited + 1))
done
if [ "$limited" -ge 1 ]; then ok "phone: the code exchange is rate limited ($limited of 14 refused)"; else bad "phone: the code exchange is not rate limited"; fi

# --- own mode, files on the volume: no session check, the request passes as sent
render own local
echo img > /srv/sia-data/public/products/a.webp
nginx -s reload >>/tmp/nginx.log 2>&1
sleep 2
own_service own
body_limits own
status 200 "own: API call" -H "$SENT" -b stub=ended "$SHOP/api/orders/v1/requests"
has "own: the client's Authorization passes" "auth=[Bearer sent-by-the-client]"
status 200 "own: password login route" -X POST "$SHOP/api/identity/v1/auth/login"
status 404 "own: internal paths" "$SHOP/api/identity/v1/internal/token"
status 200 "own: health is the gateway's own" "$SHOP/health"
status 200 "own: /go/ is an ordinary page of the web app" "$SHOP/go/account"
status 200 "own: health again" "$SHOP/health"
has "own: static health answer" '"status":"ok"'
status 200 "own: media from the volume" "$SHOP/media/products/a.webp"
hdr "own: media content type" "content-type: image/webp"

nginx -s quit >>/tmp/nginx.log 2>&1 || true
if [ "$fails" -gt 0 ]; then
  grep -E '\[(emerg|alert|crit)\]' /tmp/nginx.log | tail -n 20 || true
  echo "$fails check(s) failed"
  exit 1
fi
echo "gateway: all checks passed"
