# syntax=docker/dockerfile:1.7
# Gateway image: nginx with the SHOP and SIA web builds inside and the gateway configuration (templates
# rendered from GATEWAY_* settings at start; see README.md in this folder).
# Build context: the repository root.
#   docker build -f deploy/gateway/Dockerfile -t gateway .
# AUTH_MODE (own | suite) is how the web apps inside sign people in. They are static files, so it is fixed at
# build time and written to /srv/web/auth-mode; the container refuses to start with another GATEWAY_AUTH_MODE.
# suite: their links to the sign-in service and to SHOP are paths of this gateway (/go/...), which it redirects
# to the addresses in its settings, so the image holds no address.
# SHOP_URL (own only, optional): the public address of SHOP that SIA's "staff only" page links to.

FROM node:24-alpine AS web
WORKDIR /src
COPY package.json package-lock.json tsconfig.base.json ./
COPY packages packages
COPY web web
RUN npm ci --no-audit --no-fund
ARG AUTH_MODE=own
ARG SHOP_URL=""
RUN case "$AUTH_MODE" in \
      own) if [ -n "$SHOP_URL" ]; then export VITE_SHOP_URL="$SHOP_URL"; fi ;; \
      suite) export VITE_AUTH_MODE=suite VITE_SHOP_URL=/go/shop \
               VITE_ACCOUNT_URL=/go/account VITE_ACCOUNT_ADMIN_URL=/go/account-admin ;; \
      *) echo "AUTH_MODE must be own or suite" >&2; exit 1 ;; \
    esac \
 && npm run build -w @cimh/shop -w @cimh/sia \
 && echo "$AUTH_MODE" > /src/web/auth-mode

FROM nginx:1.27-alpine
# OS security fixes published after the base image was built (Trivy blocks HIGH). Runs as the image's
# unprivileged nginx user (uid 101): every port is above 1024, and the paths nginx and the start-up scripts
# write to belong to it (in compose they are tmpfs on a read-only root).
RUN apk upgrade --no-cache \
 && rm -f /etc/nginx/conf.d/default.conf \
 && sed -i -e '/^user /d' -e 's#^pid .*#pid /tmp/nginx.pid;#' /etc/nginx/nginx.conf \
 && mkdir -p /etc/nginx/gateway-lists /var/cache/nginx/media /srv/sia-data \
 && chown -R nginx:nginx /etc/nginx/conf.d /etc/nginx/gateway-lists /var/cache/nginx
COPY deploy/gateway/templates /etc/nginx/templates
COPY --chmod=755 deploy/gateway/render-lists.sh /docker-entrypoint.d/15-gateway-lists.sh
COPY --from=web /src/web/shop/dist /srv/web/shop
COPY --from=web /src/web/sia/dist /srv/web/sia
COPY --from=web /src/web/auth-mode /srv/web/auth-mode
# Defaults for everything except GATEWAY_AUTH_MODE, which has none on purpose (own | suite): the container
# does not start without it. Upstreams are the compose service names; the address lists are empty = nobody.
ENV NGINX_ENVSUBST_OUTPUT_DIR=/etc/nginx/conf.d \
    GATEWAY_FILE_STORE=local \
    GATEWAY_RESOLVER=127.0.0.11 \
    GATEWAY_UPSTREAM_IDENTITY=identity-svc:8000 \
    GATEWAY_UPSTREAM_CATALOG=catalog-svc:8000 \
    GATEWAY_UPSTREAM_PUSH=catalog-push:8000 \
    GATEWAY_UPSTREAM_INVENTORY=inventory-svc:8000 \
    GATEWAY_UPSTREAM_ORDER=order-svc:8000 \
    GATEWAY_UPSTREAM_DOCUMENT=document-svc:8000 \
    GATEWAY_UPSTREAM_NOTIFICATION=notification-svc:8000 \
    GATEWAY_TRUSTED_PROXIES="" \
    GATEWAY_BACKCHANNEL_ALLOW="" \
    GATEWAY_METRICS_ALLOW="" \
    GATEWAY_ACCOUNT_URL="" \
    GATEWAY_ACCOUNT_ADMIN_URL="" \
    GATEWAY_SHOP_URL="" \
    GATEWAY_SIGNIN_RATE=30r/m \
    GATEWAY_MEDIA_CACHE_SIZE=1g \
    GATEWAY_CSP_CONNECT="wss://\$host" \
    GATEWAY_ERROR_BASE=https://errors.cimh.edu.bb
ARG APP_VERSION=dev
ENV APP_VERSION=$APP_VERSION
USER nginx
EXPOSE 8101 8103 9201
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD wget -q -O /dev/null http://127.0.0.1:8100/health || exit 1
