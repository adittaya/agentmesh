#!/usr/bin/env bash
# Production entrypoint for a single container: Node bridge + FastAPI.
# Used by Render (and any Docker host). The bridge stays private on loopback.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

export BRIDGE_HOST="${BRIDGE_HOST:-127.0.0.1}"
export BRIDGE_PORT="${BRIDGE_PORT:-8787}"
export BRIDGE_URL="${BRIDGE_URL:-http://127.0.0.1:${BRIDGE_PORT}}"
# Render provides the public HTTPS URL. Local Docker users can set it explicitly.
export PUBLIC_BASE_URL="${PUBLIC_BASE_URL:-${RENDER_EXTERNAL_URL:-}}"
export COOKIE_SECURE="${COOKIE_SECURE:-true}"
export TRUST_PROXY_HEADERS="${TRUST_PROXY_HEADERS:-true}"
export ENVIRONMENT="${ENVIRONMENT:-production}"

BRIDGE_PID=""
API_PID=""

cleanup() {
  trap - EXIT INT TERM
  [ -n "$API_PID" ] && kill "$API_PID" 2>/dev/null || true
  [ -n "$BRIDGE_PID" ] && kill "$BRIDGE_PID" 2>/dev/null || true
  [ -n "$API_PID" ] && wait "$API_PID" 2>/dev/null || true
  [ -n "$BRIDGE_PID" ] && wait "$BRIDGE_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "Starting Node bridge on ${BRIDGE_HOST}:${BRIDGE_PORT}..."
node bridge/src/server.js &
BRIDGE_PID=$!

bridge_ready=0
for _ in $(seq 1 60); do
  if curl -fsS "${BRIDGE_URL}/health" >/dev/null 2>&1; then
    echo "Bridge is online."
    bridge_ready=1
    break
  fi
  if ! kill -0 "$BRIDGE_PID" 2>/dev/null; then
    echo "Bridge exited before becoming healthy." >&2
    exit 1
  fi
  sleep 0.5
done

if [ "$bridge_ready" -ne 1 ]; then
  echo "Bridge did not become healthy within 30s; refusing to start the API." >&2
  exit 1
fi

echo "Starting FastAPI on 0.0.0.0:${PORT:-8000}..."
# Proxy headers are handled by app.middleware.TrustedProxyHeadersMiddleware,
# which honors only explicitly configured TRUSTED_PROXY_HOSTS. Do not also let
# uvicorn rewrite request.client from untrusted X-Forwarded-For values.
uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "${PORT:-8000}" &
API_PID=$!

wait "$API_PID"
