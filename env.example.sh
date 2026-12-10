#!/usr/bin/env bash
# AgentMesh environment template (shell exports).
# Copy to .env or fill locally, then: source ./env.sh
# NEVER commit real secrets.

# --- Core ---
export APP_NAME="AgentMesh"
export ENVIRONMENT="production"
export DEBUG="false"
export SECRET_KEY="change-me-to-a-long-random-secret"
export PUBLIC_BASE_URL="https://agentmesh-aoq.pages.dev"

# --- Control plane auth (optional) ---
# Leave empty to disable API token auth for public agent/MCP flows.
export CONTROL_API_TOKEN=""

# --- Dashboard auth (legacy optional; website owner account is preferred) ---
export DASHBOARD_USERNAME=""
export DASHBOARD_PASSWORD=""

# --- Database ---
# Supabase/Postgres (current) or any Postgres URL. For migration target use D1 via Worker bindings.
export DATABASE_URL=""

# --- Storage (preferred: Tigris S3-compatible direct presigned uploads) ---
# When set, /api/v1/agent/uploads/init returns presigned PUT URL so bytes go
# directly Colab <-> storage (no Render/Worker/Supabase byte proxy, no Gemini curl).
export S3_ENDPOINT_URL=""
export S3_ACCESS_KEY_ID=""
export S3_SECRET_ACCESS_KEY=""
export S3_BUCKET=""
export S3_REGION="auto"
export S3_PUBLIC_URL=""
export S3_FORCE_PATH_STYLE="true"

# --- Cloudflare R2 (optional; blocked if R2 not enabled on account) ---
export R2_BUCKET=""
export R2_ENDPOINT=""
export R2_PUBLIC_URL=""

# --- Legacy Supabase Storage fallback (optional) ---
export SUPABASE_URL=""
export SUPABASE_SERVICE_ROLE_KEY=""
export SUPABASE_STORAGE_BUCKET="agent-files"

# --- Bridge / sandbox ---
export BRIDGE_URL="http://127.0.0.1:8787"
export BRIDGE_SHARED_SECRET=""
export BRIDGE_TIMEOUT_SECONDS="180"

# --- Upload/retention ---
export MAX_UPLOAD_BYTES="2147483648"
export FILE_TTL_DAYS="7"
export CLEANUP_ENABLED="true"
export CLEANUP_INTERVAL_SECONDS="3600"

# --- Proxy/cookies ---
export COOKIE_SECURE="true"
export TRUST_PROXY_HEADERS="true"
export TRUSTED_PROXY_HOSTS="127.0.0.1,::1"

# --- Cloudflare (for API operations; do not commit real tokens) ---
export CLOUDFLARE_API_TOKEN=""
export CLOUDFLARE_ACCOUNT_ID=""
export CLOUDFLARE_PAGES_PROJECT="agentmesh"
