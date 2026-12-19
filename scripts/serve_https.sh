#!/usr/bin/env bash
# Expose the real AgentMesh API over a public HTTPS URL with no account or
# billing: Cloudflare quick tunnel -> FastAPI (Colab executes tools).
#
#   ./scripts/serve_https.sh
#
# The tunnel lives only while this process runs. Stop with Ctrl+C.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

API_PORT="${API_PORT:-8000}"
TOOLS_DIR="$ROOT_DIR/.tools"
CLOUDFLARED="$TOOLS_DIR/cloudflared"
CF_LOG="$TOOLS_DIR/cloudflared.log"

if [ ! -x .venv/bin/uvicorn ]; then
  echo "Python environment missing. Run: make install" >&2
  exit 1
fi

HTTPS_ENV="$ROOT_DIR/.env.https"
if [ ! -f "$HTTPS_ENV" ]; then
  cp .env.example "$HTTPS_ENV"
fi
chmod 600 "$HTTPS_ENV"

env_get() {
  grep -E "^$1=" "$HTTPS_ENV" 2>/dev/null | head -1 | cut -d= -f2- || true
}

env_set() {
  .venv/bin/python - "$1" "$2" "$HTTPS_ENV" <<'PY'
import pathlib
import sys

key, value = sys.argv[1], sys.argv[2]
path = pathlib.Path(sys.argv[3])
lines = path.read_text().splitlines()
prefix = f"{key}="
for index, line in enumerate(lines):
    if line.startswith(prefix):
        lines[index] = f"{key}={value}"
        break
else:
    lines.append(f"{key}={value}")
path.write_text("\n".join(lines) + "\n")
PY
}

random_secret() {
  .venv/bin/python -c "import secrets; print(secrets.token_urlsafe($1))"
}

# Generate only what is missing or still a placeholder.
if [ -z "$(env_get SECRET_KEY)" ] || [[ "$(env_get SECRET_KEY)" == *change-me* ]]; then
  env_set SECRET_KEY "$(random_secret 48)"
fi
if [ -z "$(env_get CONTROL_API_TOKEN)" ]; then
  env_set CONTROL_API_TOKEN "$(random_secret 32)"
fi
if [ -z "$(env_get DASHBOARD_USERNAME)" ]; then
  env_set DASHBOARD_USERNAME "commander"
fi
if [ -z "$(env_get DASHBOARD_PASSWORD)" ]; then
  env_set DASHBOARD_PASSWORD "$(random_secret 24)"
fi
env_set ENVIRONMENT "production"
env_set COOKIE_SECURE "true"
env_set TRUST_PROXY_HEADERS "true"

set -a
# shellcheck disable=SC1090
. "$HTTPS_ENV"
set +a

CONTROL_API_TOKEN="$(env_get CONTROL_API_TOKEN)"
DASHBOARD_USERNAME="$(env_get DASHBOARD_USERNAME)"
DASHBOARD_PASSWORD="$(env_get DASHBOARD_PASSWORD)"

# Free Cloudflare quick tunnel: no account, no billing, HTTPS by default.
mkdir -p "$TOOLS_DIR"
if [ ! -x "$CLOUDFLARED" ]; then
  echo "Downloading cloudflared (one-time)..."
  curl -fsSL --max-time 120 \
    -o "$CLOUDFLARED" \
    https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
  chmod +x "$CLOUDFLARED"
fi

TUNNEL_PID=""
API_PID=""
cleanup() {
  echo ""
  echo "Shutting down tunnel and API..."
  for pid in "$API_PID" "$TUNNEL_PID"; do
    [ -n "$pid" ] && kill "$pid" 2>/dev/null || true
  done
}
trap cleanup EXIT INT TERM

echo "Opening Cloudflare quick tunnel..."
"$CLOUDFLARED" tunnel --url "http://127.0.0.1:$API_PORT" --no-autoupdate \
  >"$CF_LOG" 2>&1 &
TUNNEL_PID=$!

PUBLIC_URL=""
for _ in $(seq 1 40); do
  PUBLIC_URL="$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$CF_LOG" | head -1 || true)"
  [ -n "$PUBLIC_URL" ] && break
  sleep 0.5
done
if [ -z "$PUBLIC_URL" ]; then
  echo "Could not obtain a tunnel URL. See $CF_LOG" >&2
  tail -20 "$CF_LOG" >&2 || true
  exit 1
fi

export PUBLIC_BASE_URL="$PUBLIC_URL"

echo "Starting FastAPI on 127.0.0.1:$API_PORT..."
.venv/bin/uvicorn app.main:app \
  --host 127.0.0.1 \
  --port "$API_PORT" \
  --proxy-headers &
API_PID=$!

for _ in $(seq 1 80); do
  if curl -fsS "http://127.0.0.1:$API_PORT/healthz" >/dev/null 2>&1; then
    break
  fi
  sleep 0.25
done

echo "Waiting for the public HTTPS URL to resolve (usually 10-40s)..."
for _ in $(seq 1 120); do
  if curl -fsS --max-time 5 "$PUBLIC_URL/healthz" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

cat <<EOF

══════════════════════════════════════════════════════════════════
  AgentMesh is live over HTTPS (no billing account)

  Public URL     : $PUBLIC_URL
  API token      : $CONTROL_API_TOKEN
  Dashboard user : $DASHBOARD_USERNAME
  Dashboard pass : $DASHBOARD_PASSWORD

  OpenAPI docs   : $PUBLIC_URL/docs
  Health         : $PUBLIC_URL/healthz
  Agent guide    : $PUBLIC_URL/agent.md

  Connect a Google account in the dashboard, then call the public MCP:
    curl -s -X POST "$PUBLIC_URL/Collab/MCP" \\
      -H 'Content-Type: application/json' \\
      -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'

  Press Ctrl+C to stop. The tunnel URL changes on every restart.
══════════════════════════════════════════════════════════════════
EOF

wait "$API_PID"
