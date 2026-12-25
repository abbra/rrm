#!/bin/sh
# Build the image, start it, and check health, login, project creation and a signed webhook. Needs podman or docker.
# CONTAINERFILE=deploy/Containerfile.fedora ./deploy/smoke.sh   tests the Fedora image (default: deploy/Containerfile).
# If podman's Quadlet generator is installed, deploy/quadlet/*.container is also checked for syntax.
set -eu
CT=$(command -v podman || command -v docker)
cd "$(dirname "$0")/.."
PORT=${PORT:-18090}
PASSWORD=$(openssl rand -hex 12)
$CT build --format docker -t rrm-web-smoke -f "${CONTAINERFILE:-deploy/Containerfile}" . >/dev/null
$CT rm -f rrm-smoke >/dev/null 2>&1 || true
trap '$CT rm -f rrm-smoke >/dev/null 2>&1' EXIT
$CT run -d --name rrm-smoke -p 127.0.0.1:$PORT:8080 -e RRM_ADMIN_PASSWORD="$PASSWORD" rrm-web-smoke \
  rrm --data-dir /data web serve --host 0.0.0.0 --port 8080 --admin-user admin >/dev/null
for i in $(seq 30); do curl -sf http://127.0.0.1:$PORT/healthz >/dev/null && break; sleep 1; done
curl -sf http://127.0.0.1:$PORT/healthz >/dev/null
J='-H X-Requested-With:rrm -H Content-Type:application/json'
curl -sf -c /tmp/rrm-smoke.jar $J -d "{\"username\":\"admin\",\"password\":\"$PASSWORD\"}" http://127.0.0.1:$PORT/api/login >/dev/null
SECRET=$(curl -sf -b /tmp/rrm-smoke.jar $J -d '{"slug":"smoke","name":"Smoke","forge":"github","repo":"o/r"}' http://127.0.0.1:$PORT/api/projects \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["webhook_secret"])')
BODY='{"zen":"ok"}'
SIG=$(printf %s "$BODY" | openssl dgst -sha256 -hmac "$SECRET" | sed 's/.*= //')
curl -sf -H "X-GitHub-Event: ping" -H "X-GitHub-Delivery: smoke-1" -H "X-Hub-Signature-256: sha256=$SIG" -d "$BODY" http://127.0.0.1:$PORT/hooks/smoke | grep -q ignored
curl -sf http://127.0.0.1:$PORT/metrics >/dev/null 2>&1 || true
$CT exec rrm-smoke python3 -c 'from rrm.web import webauthn; assert -49 in webauthn.algorithms()'  # ML-DSA through openssl, which GitHub App signing needs too
GEN=/usr/lib/systemd/system-generators/podman-system-generator
if [ -x "$GEN" ]; then
  Q=$(mktemp -d); cp deploy/quadlet/* "$Q"
  QUADLET_UNIT_DIRS="$Q" "$GEN" --user --dryrun 2>&1 | grep -q 'rrm.service' || { echo "Quadlet files do not generate rrm.service" >&2; rm -rf "$Q"; exit 1; }
  rm -rf "$Q"
fi
echo "container smoke test passed"
