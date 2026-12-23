# Gateway

One nginx per host, plain HTTP, for running behind a load balancer that ends TLS (and on localhost in dev).
It is a second way in beside the TLS edge in `deploy/nginx/`, which is unchanged.

| Port | What |
|---|---|
| 8101 | SHOP: pages, `/api/`, `/media/`, the announcement socket |
| 8103 | SIA: the same, plus the staff-only inventory API |
| 9201 | `/metrics/<service>` (identity, catalog, catalog-push, inventory, order, document, notification) |
| 127.0.0.1:8100 | `/health` for the container's own health check |

The image (`Dockerfile`, built by CI on `main`) holds both web builds and these templates.

## Two modes, chosen by a setting

`GATEWAY_AUTH_MODE` picks the included files `server-<mode>.inc` and `session-<mode>.inc`:

- **`own`** (dev, CI): no session check. The request goes to the service as sent, with the routes and limits
  of the TLS edge.
- **`suite`**: every API call first asks the session service (`auth_request` to the internal `/_session`,
  which calls identity-svc `/api/identity/v1/internal/session` with `X-Session-App` = the port's app and
  `X-Original-Method`). Its token becomes the `Authorization` header the service sees; whatever the client
  sent is dropped, and a visitor gets none.
  - The check's answers: 401 → 401 `SESSION_ENDED`, 403 → 403 `CSRF_FAILED`, 502/503/504 → 503
    `SESSION_UNAVAILABLE` with `Retry-After`, anything else → 500 (a 400 means this gateway is set up wrongly).
  - `/api/identity/v1/auth/*` never runs the check, so a browser holding the cookie of an ended session can
    sign in again. `login`, `callback`, `mobile/start` and `mobile/exchange` are rate limited
    (`GATEWAY_SIGNIN_RATE`).
  - SIA Mobile sends its session handle as `Authorization: Bearer`. The handle goes to the session check only;
    the service gets the check's token, as for a browser. On `/auth/` routes the header is dropped.
  - The App Link of SIA Mobile, on the SIA port only: `/app/signed-in` (a sign-in returns to the app there; set
    identity-svc's `MOBILE_APP_LINK` to `https://<SIA's host>/app/signed-in`) and
    `/.well-known/assetlinks.json`, served from a file mounted at `/srv/app-links/assetlinks.json` (404 without
    it). Make it from `assetlinks.example.json` with the SHA-256 fingerprint of the app's signing certificate
    (`keytool -list -v -keystore <key>.jks`, or `apksigner verify --print-certs <apk>`).
  - `/api/identity/v1/auth/backchannel-logout` is answered only for `GATEWAY_BACKCHANNEL_ALLOW`.
  - `/health` is identity-svc's readiness, so a host without a working session service fails the load
    balancer's check.

  - `/go/account`, `/go/account-admin` and `/go/shop` redirect to `GATEWAY_ACCOUNT_URL`, `GATEWAY_ACCOUNT_ADMIN_URL`
    and `GATEWAY_SHOP_URL`: the web apps link to these paths, so the image holds no address.

The web apps are static files, so how they sign people in is fixed when the image is built: build argument
`AUTH_MODE` (`own`, the default, or `suite`; CI publishes `suite`). The container refuses to start when
`GATEWAY_AUTH_MODE` is not the mode of the build.

`GATEWAY_FILE_STORE` picks `media-<store>.inc`: `local` serves `/media/` and `/_protected/` from the volume;
`gridfs` proxies `/media/` to catalog-svc and keeps the answers for an hour (200 only, one copy per path).

## Settings

| Setting | Default in the image | Meaning |
|---|---|---|
| `GATEWAY_AUTH_MODE` | none (start refused) | `own` or `suite` |
| `GATEWAY_FILE_STORE` | `local` | `local` or `gridfs` |
| `GATEWAY_TRUSTED_PROXIES` | empty | Whose `X-Forwarded-For` (and `X-Forwarded-Proto: https`) is believed, e.g. `192.0.2.10, 192.0.2.11` |
| `GATEWAY_BACKCHANNEL_ALLOW` | empty | Who may call the back-channel logout path, e.g. `192.0.2.20` |
| `GATEWAY_METRICS_ALLOW` | empty | Who may read port 9201, e.g. `192.0.2.30, 192.0.2.64/26` |
| `GATEWAY_ACCOUNT_URL`, `GATEWAY_ACCOUNT_ADMIN_URL` | none (required in `suite`) | The sign-in service's profile page and administration pages |
| `GATEWAY_SHOP_URL` | none (required in `suite`) | SHOP's public address (SIA's "staff only" page links to it) |
| `GATEWAY_UPSTREAM_IDENTITY`, `_CATALOG`, `_PUSH`, `_INVENTORY`, `_ORDER`, `_DOCUMENT`, `_NOTIFICATION` | `<service>:8000` | `host:port` of each service |
| `GATEWAY_RESOLVER` | `127.0.0.11` | DNS server for upstream names (Docker's) |
| `GATEWAY_SIGNIN_RATE` | `30r/m` | Sign-in starts and returns per client address (burst 10) |
| `GATEWAY_MEDIA_CACHE_SIZE` | `1g` | Size of the `/media/` cache (`gridfs`) |
| `GATEWAY_CSP_CONNECT` | `wss://$host` | Added to the CSP's `connect-src` (the announcement socket) |
| `GATEWAY_ERROR_BASE` | as py-common | Start of the `type` of the gateway's own error documents |

Lists are addresses or CIDR ranges separated by commas or spaces. **Empty means nobody.** They are checked
and written as include files by `render-lists.sh` when the container starts; a wrong entry stops the start.
The back-channel and metrics lists are matched on the address the connection comes from, never on
`X-Forwarded-For`, so those callers must reach the gateway port directly.

Without a trusted proxy the client is the connection's address. With one, it is the last address in
`X-Forwarded-For` that is not itself a trusted proxy. Services receive it as `X-Real-IP`.

## Test

`bash deploy/gateway/test.sh` (Docker only, about 30 s): renders the four mode combinations, `nginx -t` on
each, then runs the gateway against stub upstreams in the same container and checks the behaviour above.
Run it before every change here; CI runs it in the `infra` job.

## Dev stack

`docker compose -f deploy/compose.dev.yml --profile gateway up -d --build gateway` adds the gateway in `own`
mode on `http://localhost:8101` (SHOP), `:8103` (SIA) and `:9201`; nothing else in the dev stack moves.

## Running it read-only

The image runs as the nginx user (uid 101) and writes at start: the rendered templates in
`/etc/nginx/conf.d`, the address lists in `/etc/nginx/gateway-lists`, plus `/tmp` and `/var/cache/nginx`.
With a read-only root file system each of the four needs a tmpfs **owned by uid 101**
(`<path>:uid=101,gid=101,mode=0755`); a plain tmpfs belongs to root and the container stops at start with
"Permission denied". `compose.dev.yml` shows the form.
