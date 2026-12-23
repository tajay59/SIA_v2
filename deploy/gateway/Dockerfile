# syntax=docker/dockerfile:1.7
# Gateway image: nginx with the SHOP and SIA web builds inside and the gateway configuration (templates
# rendered from GATEWAY_* settings at start; see README.md in this folder).
# Build context: the repository root.
#   docker build -f deploy/gateway/Dockerfile -t gateway .
# SHOP_URL (optional) is the public address of SHOP that SIA's "staff only" page links to; it is fixed at
# build time (the web apps are static files).

FROM node:24-alpine AS web
WORKDIR /src
COPY package.json package-lock.json tsconfig.base.json ./
COPY packages packages
COPY web web
ARG SHOP_URL=""
RUN npm ci --no-audit --no-fund \
 && if [ -n "$SHOP_URL" ]; then export VITE_SHOP_URL="$SHOP_URL"; fi \
 && npm run build -w @cimh/shop -w @cimh/sia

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
