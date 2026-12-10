#!/usr/bin/env bash
# Production entrypoint: FastAPI only (Colab-backed; no Node bridge).
# Used by Render (and any Docker host).
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

# Render provides the public HTTPS URL. Local Docker users can set it explicitly.
export PUBLIC_BASE_URL="${PUBLIC_BASE_URL:-${RENDER_EXTERNAL_URL:-}}"
export COOKIE_SECURE="${COOKIE_SECURE:-true}"
export TRUST_PROXY_HEADERS="${TRUST_PROXY_HEADERS:-true}"
export ENVIRONMENT="${ENVIRONMENT:-production}"

# Proxy headers are handled by app.middleware.TrustedProxyHeadersMiddleware,
# which honors only explicitly configured TRUSTED_PROXY_HOSTS. Do not also let
# uvicorn rewrite request.client from untrusted X-Forwarded-For values.
exec uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "${PORT:-8000}"
