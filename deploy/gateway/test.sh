#!/usr/bin/env bash
# Gateway configuration test: renders every mode (own | suite, local | gridfs), `nginx -t` on each, then
# checks the behaviour against stub upstreams: Authorization replaced, the session path 404 from outside,
# the back-channel and metrics allow-lists, what a failed session check becomes, X-Forwarded-For trust.
# One short-lived container, nothing on the host; needs only Docker. Used by CI (job infra) and before every
# change to deploy/gateway/. The checks themselves are in test-inside.sh.
set -euo pipefail
export MSYS_NO_PATHCONV=1   # Git Bash: keep container paths as written
here=$(cd "$(dirname "$0")" && (pwd -W 2>/dev/null || pwd))
docker run --rm \
  -v "$here/templates:/etc/nginx/templates:ro" -v "$here:/gateway:ro" \
  nginx:1.27-alpine sh /gateway/test-inside.sh
