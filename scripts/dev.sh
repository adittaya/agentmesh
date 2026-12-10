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

if [ ! -f .env ]; then
  echo "Creating .env from .env.example..."
  cp .env.example .env
  SECRET="$(.venv/bin/python -c "import secrets; print(secrets.token_urlsafe(48))")"
  sed -i "s|SECRET_KEY=.*|SECRET_KEY=$SECRET|" .env
  echo "Generated random SECRET_KEY."
fi

echo "Starting FastAPI on http://127.0.0.1:8000..."
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
