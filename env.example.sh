#!/usr/bin/env bash
# AgentMesh environment template (NO secrets).
# Copy values into .env.local.sh (gitignored) for real use, then:
#   source ./env.sh

# --- Core ---
export APP_NAME="AgentMesh"
export ENVIRONMENT="production"
export DEBUG="false"
export SECRET_KEY="change-me-to-a-long-random-secret"
export PUBLIC_BASE_URL="https://agentmesh-aoq.pages.dev"

# --- Auth / control plane ---
# Leave empty to disable API token auth for public agent/MCP flows.
export CONTROL_API_TOKEN=""
# Legacy dashboard basic-auth fallback (owner account is preferred).
export DASHBOARD_USERNAME=""
export DASHBOARD_PASSWORD=""

# --- Database (current: Supabase/Postgres; target migration: D1 via Worker bindings) ---
export DATABASE_URL=""

# --- Artifact storage (preferred: Tigris S3-compatible, direct presigned transfer) ---
# Enables: Gemini calls MCP (small JSON) -> Colab does HTTP PUT/GET directly to storage.
# No Render/Worker/Supabase byte proxy. No Gemini curl.
export S3_ENDPOINT_URL=""
export S3_ACCESS_KEY_ID=""
export S3_SECRET_ACCESS_KEY=""
export S3_BUCKET=""
export S3_REGION="auto"
export S3_PUBLIC_URL=""
export S3_FORCE_PATH_STYLE="true"

# --- Optional legacy storage fallbacks ---
export R2_BUCKET=""
export R2_ENDPOINT=""
export R2_PUBLIC_URL=""
export SUPABASE_URL=""
export SUPABASE_SERVICE_ROLE_KEY=""
export SUPABASE_STORAGE_BUCKET="agent-files"

# --- Bridge / sandbox execution ---
export BRIDGE_URL="http://127.0.0.1:8787"
export BRIDGE_SHARED_SECRET=""
export BRIDGE_TIMEOUT_SECONDS="180"

# --- Uploads / retention / behavior ---
export MAX_UPLOAD_BYTES="2147483648"   # 2 GiB
export FILE_TTL_DAYS="7"
export CLEANUP_ENABLED="true"
export CLEANUP_INTERVAL_SECONDS="3600"

# --- Proxy / cookies ---
export COOKIE_SECURE="true"
export TRUST_PROXY_HEADERS="true"
export TRUSTED_PROXY_HOSTS="127.0.0.1,::1"

# --- Cloudflare (API ops only; never commit real values) ---
export CLOUDFLARE_API_TOKEN=""
export CLOUDFLARE_ACCOUNT_ID=""
export CLOUDFLARE_PAGES_PROJECT="agentmesh"
