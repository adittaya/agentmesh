#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [ ! -d .venv ]; then
  echo "Virtualenv not found. Creating..."
  python3 -m venv .venv
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -r requirements-dev.txt
fi

if [ ! -d bridge/node_modules ]; then
  echo "Node modules not found. Installing..."
  (cd bridge && npm install)
fi

if [ ! -f .env ]; then
  echo "Creating .env from .env.example..."
  cp .env.example .env
  SECRET="$(.venv/bin/python -c "import secrets; print(secrets.token_urlsafe(48))")"
  BRIDGE_SECRET="$(.venv/bin/python -c "import secrets; print(secrets.token_urlsafe(32))")"
  sed -i "s|SECRET_KEY=.*|SECRET_KEY=$SECRET|" .env
  sed -i "s|BRIDGE_SHARED_SECRET=.*|BRIDGE_SHARED_SECRET=$BRIDGE_SECRET|" .env
  sed -i "s|MOCK_CODESANDBOX=.*|MOCK_CODESANDBOX=true|" .env
  echo "Generated random SECRET_KEY and BRIDGE_SHARED_SECRET with MOCK_CODESANDBOX=true."
fi

cleanup() {
  echo ""
  echo "Shutting down background services..."
  kill 0 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "Starting Node bridge..."
(cd bridge && npm start) &

echo "Waiting for Node bridge on http://127.0.0.1:8787/health..."
for i in {1..30}; do
  if curl -s http://127.0.0.1:8787/health >/dev/null; then
    echo "Bridge is online."
    break
  fi
  sleep 0.5
done

echo "Starting FastAPI on http://127.0.0.1:8000..."
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
