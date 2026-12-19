#!/usr/bin/env bash
# AgentMesh one-shot setup/deploy/check script.
#
# What this script DOES automatically (when possible):
#   1) Ensures Tigris S3 env exists (.env.local.sh) by running setup_storage_env.sh
#   2) Loads env (source ./env.sh)
#   3) Verifies Cloudflare auth (cf/wrangler) and optionally deploys cloudflare/ proxy worker
#   4) Configures + deploys Render backend via Render API when RENDER_API_KEY is provided
#      (auto-detects RENDER_SERVICE_ID when possible)
#   5) Waits for live backend to serve new presign endpoints
#   6) Runs end-to-end smoke test: init -> direct PUT to presigned URL -> complete -> download
#      (bytes go direct to S3/Tigris, not through backend)
#
# Usage:
#   bash ./finish_setup.sh
#
# Optional env vars:
#   RENDER_API_KEY=...                 # auto-configure & deploy Render backend
#   RENDER_SERVICE_ID=...              # optional; auto-detected if omitted
#   DEPLOY_CLOUDFLARE_PROXY=yes|no     # default: yes
#   RUN_E2E=yes|no                     # default: yes
#   LIVE_BASE_URL=https://agentmesh-aoq.pages.dev
#   E2E_BYTES=1048576                  # smoke size (1 MiB default)

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
cd "$ROOT"

DEPLOY_CLOUDFLARE_PROXY="${DEPLOY_CLOUDFLARE_PROXY:-yes}"
RUN_E2E="${RUN_E2E:-yes}"
LIVE_BASE_URL="${LIVE_BASE_URL:-https://agentmesh-aoq.pages.dev}"
E2E_BYTES="${E2E_BYTES:-1048576}"
RENDER_API_KEY="${RENDER_API_KEY:-}"
RENDER_SERVICE_ID="${RENDER_SERVICE_ID:-}"

log() { printf '\n[finish-setup] %s\n' "$*" >&2; }
warn() { printf '[finish-setup] WARN: %s\n' "$*" >&2; }
die() { printf '[finish-setup] ERROR: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }
need_cmd() { have "$1" || die "Missing required command: $1"; }

log "Starting AgentMesh finish setup"

need_cmd bash
need_cmd python3

# 1) Ensure local storage env exists
if [ ! -f "$ROOT/.env.local.sh" ]; then
  log "No .env.local.sh found. Running setup_storage_env.sh to create Tigris bucket/key and local env..."
  [ -x "$ROOT/setup_storage_env.sh" ] || chmod +x "$ROOT/setup_storage_env.sh"
  bash "$ROOT/setup_storage_env.sh"
else
  log "Found existing .env.local.sh"
fi

# 2) Load env
log "Loading env"
# shellcheck disable=SC1091
source "$ROOT/env.sh"

# 3) Validate required S3 vars (without printing secrets)
missing=()
for v in S3_ENDPOINT_URL S3_ACCESS_KEY_ID S3_SECRET_ACCESS_KEY S3_BUCKET S3_REGION; do
  if [ -z "${!v:-}" ]; then missing+=("$v"); fi
done
if [ ${#missing[@]} -gt 0 ]; then
  die "Missing required storage env vars: ${missing[*]}"
fi
log "Storage env looks present (values hidden)"

# 4) Cloudflare auth check / login (uses official cf CLI when available)
log "Checking Cloudflare auth"
CF_OK=no
WRANGLER_OK=no
if have cf; then
  if cf auth whoami >/tmp/cf_whoami.json 2>/tmp/cf_whoami.err; then
    CF_OK=yes
    log "Cloudflare cf auth: OK"
  else
    warn "Cloudflare cf not authenticated."
    if [ -t 0 ] && [ -t 1 ]; then
      log "Launching 'cf auth login' (follow browser prompt)..."
      if cf auth login; then
        if cf auth whoami >/tmp/cf_whoami.json 2>/tmp/cf_whoami.err; then
          CF_OK=yes
          log "Cloudflare cf auth: OK"
        fi
      else
        warn "cf auth login did not complete."
      fi
    else
      warn "Non-interactive shell. Run manually: cf auth login"
      warn "Docs: https://developers.cloudflare.com/cf/"
    fi
  fi
else
  warn "cf CLI not found. Install/use Cloudflare cf CLI (https://developers.cloudflare.com/cf/)."
fi

if have npx; then
  if npx --yes wrangler@4 whoami >/tmp/wrangler_whoami.txt 2>/tmp/wrangler_whoami.err; then
    WRANGLER_OK=yes
    log "Wrangler auth: OK"
  else
    # wrangler may use different auth; non-fatal if cf is ok
    warn "wrangler whoami not authenticated (non-fatal if cf deploy works)"
  fi
fi

# 5) Deploy Cloudflare proxy worker (safe; keeps current routing)
if [ "$DEPLOY_CLOUDFLARE_PROXY" = "yes" ]; then
  if [ -f "$ROOT/cloudflare/wrangler.toml" ] && have npx; then
    if [ "$WRANGLER_OK" = "yes" ] || [ -n "${CLOUDFLARE_API_TOKEN:-}" ]; then
      log "Deploying Cloudflare Pages worker and frontend (canonical)..."
      (
        cd "$ROOT"
        npx --yes wrangler@4 pages deploy cloudflare/pages \
          --project-name agentmesh --branch main
      ) || warn "Cloudflare Pages deploy failed. Continuing."
    else
      warn "Skipping Cloudflare proxy deploy: wrangler not authenticated."
      warn "Cloudflare cf auth is ${CF_OK}. Wrangler uses separate auth."
      warn "To deploy proxy worker, run: npx wrangler@4 login   (or set CLOUDFLARE_API_TOKEN)"
      warn "Proxy deploy is optional; backend env/deploy is the critical step."
    fi
  else
    warn "Skipping Cloudflare proxy deploy (missing wrangler/project)."
  fi
else
  log "Skipping Cloudflare proxy deploy (DEPLOY_CLOUDFLARE_PROXY=no)"
fi

# 6) Optionally configure + deploy Render backend
RENDER_CONFIGURED=no
if [ -n "$RENDER_API_KEY" ]; then
  log "Render API key detected. Configuring backend env vars and triggering deploy..."
  set +e
  RENDER_API_KEY="$RENDER_API_KEY" RENDER_SERVICE_ID="$RENDER_SERVICE_ID" LIVE_BASE_URL="$LIVE_BASE_URL" python3 - <<'PY'
import json, os, sys, urllib.request, urllib.error

api = os.environ['RENDER_API_KEY'].strip()
svc = os.environ.get('RENDER_SERVICE_ID','').strip()
base = 'https://api.render.com/v1'

keys = [
  'S3_ENDPOINT_URL','S3_ACCESS_KEY_ID','S3_SECRET_ACCESS_KEY','S3_BUCKET','S3_REGION','S3_PUBLIC_URL','S3_FORCE_PATH_STYLE',
  'PUBLIC_BASE_URL','CONTROL_API_TOKEN','MAX_UPLOAD_BYTES','FILE_TTL_DAYS'
]
env_vars = []
for k in keys:
    v = os.environ.get(k)
    if v is not None and v != '':
        env_vars.append({'key': k, 'value': v})

def req(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    r = urllib.request.Request(base+path, data=data, method=method)
    r.add_header('Authorization', f'Bearer {api}')
    r.add_header('Accept', 'application/json')
    r.add_header('Content-Type', 'application/json')
    try:
        with urllib.request.urlopen(r, timeout=60) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()
    except Exception as e:
        return 0, str(e)

# Auto-detect service id if missing
if not svc:
    status, body = req('GET', '/services?limit=100')
    if status >= 300:
        print('render_services_list_failed', status)
        sys.exit(2)
    try:
        items = json.loads(body)
    except Exception:
        items = []
    candidates = []
    for item in items:
        s = item.get('service') or item
        name = (s.get('name') or '').lower()
        sid = s.get('id') or ''
        stype = s.get('type') or ''
        url = (s.get('serviceDetails', {}) or {}).get('url') or ''
        hay = name + ' ' + url.lower()
        if sid and ('agentmesh' in hay or 'sandbox' in hay or 'commander' in hay):
            candidates.append((name, sid, stype, url))
    if len(candidates) == 1:
        svc = candidates[0][1]
        print('render_service_auto_selected', candidates[0][0])
    elif len(candidates) > 1:
        print('render_service_ambiguous')
        for c in candidates[:10]:
            print('candidate', c[0], c[1], c[2])
        sys.exit(3)
    else:
        print('render_service_not_found')
        sys.exit(4)

status, body = req('PUT', f'/services/{svc}/env-vars', env_vars)
if status >= 300:
    ok = True
    for item in env_vars:
        s,b = req('PUT', f"/services/{svc}/env-vars/{item['key']}", {'value': item['value']})
        if s >= 300:
            ok = False
            print('ERR', item['key'], s)
    if not ok:
        sys.exit(5)
    print('render_env=ok_fallback')
else:
    print('render_env=ok')

# trigger deploy
status, body = req('POST', f'/services/{svc}/deploys', {'clearCache': 'do_not_clear'})
if status >= 300:
    print('render_deploy_failed', status)
    sys.exit(6)
print('render_deploy=triggered')
print('render_service_id=' + svc)
PY
  RENDER_RC=$?
  set -e
  if [ $RENDER_RC -eq 0 ]; then
    RENDER_CONFIGURED=yes
    log "Render env vars updated and deploy triggered."
  else
    warn "Render config/deploy did not complete (rc=$RENDER_RC). You may need to provide RENDER_SERVICE_ID or set backend env vars manually."
  fi
else
  warn "RENDER_API_KEY not provided. Skipping auto backend env+deploy."
  warn "Set S3_* vars on the backend behind ${LIVE_BASE_URL} and redeploy it."
  warn "To automate: RENDER_API_KEY=... RENDER_SERVICE_ID=... bash ./finish_setup.sh"
fi

# 7) Check live endpoint readiness
log "Checking live endpoints at ${LIVE_BASE_URL}"
LIVE_BASE_URL="$LIVE_BASE_URL" python3 - <<'PY'
import json, os, urllib.request, urllib.error
base=os.environ.get('LIVE_BASE_URL','https://agentmesh-aoq.pages.dev').rstrip('/')
UA='Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'

def show(method, path, data=None, headers=None):
    h={'User-Agent': UA}
    if headers: h.update(headers)
    req=urllib.request.Request(base+path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body=r.read().decode('utf-8', errors='replace')
            print(r.status, path)
            print(' ', body[:220].replace('\n',' '))
    except urllib.error.HTTPError as e:
        body=e.read().decode('utf-8', errors='replace')
        print(e.code, path)
        print(' ', body[:220].replace('\n',' '))
    except Exception as e:
        print(0, path)
        print(' ', str(e)[:220])

show('GET', '/healthz')
body=json.dumps({'jsonrpc':'2.0','id':1,'method':'initialize','params':{}}).encode()
show('POST', '/Collab/MCP', data=body, headers={'Content-Type':'application/json'})
show('POST', '/api/v1/agent/uploads/init', data=b'filename=probe.txt&content_type=text/plain&expires_in=1h', headers={'Content-Type':'application/x-www-form-urlencoded'})
PY

# 8) Poll for presign endpoint availability after deploy
if [ "$RENDER_CONFIGURED" = "yes" ]; then
  log "Waiting for live backend to expose presign endpoint (up to ~10 min)..."
  set +e
  LIVE_BASE_URL="$LIVE_BASE_URL" python3 - <<'PY'
import os, time, urllib.request, urllib.error
base=os.environ.get('LIVE_BASE_URL','https://agentmesh-aoq.pages.dev').rstrip('/')
UA='Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
url=base+'/api/v1/agent/uploads/init'
ready=False
for i in range(60):
    try:
        req=urllib.request.Request(url, data=b'filename=probe.txt&content_type=text/plain&expires_in=1h', headers={'Content-Type':'application/x-www-form-urlencoded','User-Agent':UA}, method='POST')
        with urllib.request.urlopen(req, timeout=30) as r:
            status=r.status; body=r.read().decode()
    except urllib.error.HTTPError as e:
        status=e.code; body=e.read().decode()
    except Exception:
        status=0; body=''
    # 201 means endpoint exists and S3 configured; 503 means endpoint exists but S3 not configured; 404 means old deploy
    if status in (201, 503, 400, 422):
        print('ready', status)
        print(body[:300])
        ready=True
        break
    print('waiting', i+1, 'status', status)
    time.sleep(10)
if not ready:
    print('timeout')
    raise SystemExit(1)
PY
  POLL_RC=$?
  set -e
  if [ $POLL_RC -ne 0 ]; then
    warn "Timed out waiting for new backend endpoint. Backend may still be deploying."
  fi
fi

# 9) E2E smoke test
E2E_STATUS=0
if [ "$RUN_E2E" = "yes" ]; then
  log "Running end-to-end smoke test (direct presigned PUT to storage)..."
  set +e
  LIVE_BASE_URL="$LIVE_BASE_URL" E2E_BYTES="$E2E_BYTES" python3 - <<'PY'
import hashlib, json, os, sys, urllib.request, urllib.error, urllib.parse

base=os.environ['LIVE_BASE_URL'].rstrip('/')
size=int(os.environ.get('E2E_BYTES','1048576'))
payload=os.urandom(size)
sha=hashlib.sha256(payload).hexdigest()

UA='Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'

def post_form(path, data):
    body=urllib.parse.urlencode(data).encode()
    req=urllib.request.Request(base+path, data=body, headers={'Content-Type':'application/x-www-form-urlencoded','User-Agent':UA}, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()

def get_json(path):
    req=urllib.request.Request(base+path, headers={'Accept':'application/json','User-Agent':UA})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()

status, body = post_form('/api/v1/agent/uploads/init', {
    'filename':'smoke.bin','content_type':'application/octet-stream','expires_in':'1h','size_bytes':str(size)
})
print('init_status=', status)
if status != 201:
    print(body[:800])
    sys.exit(2)
init=json.loads(body)
upload=init['upload']
url=upload['url']
headers=upload.get('headers') or {}

# direct PUT to storage (NOT backend)
req=urllib.request.Request(url, data=payload, method='PUT')
for k,v in headers.items():
    req.add_header(k, v)
try:
    with urllib.request.urlopen(req, timeout=300) as r:
        put_status=r.status
        r.read()
except urllib.error.HTTPError as e:
    put_status=e.code
    print('put_error=', e.read().decode()[:500])
    sys.exit(3)
print('direct_put_status=', put_status)

status, body = post_form('/api/v1/agent/uploads/complete', {
    'token': init['token'], 'size_bytes': str(size), 'sha256': sha
})
print('complete_status=', status)
if status != 200:
    print(body[:800])
    sys.exit(4)

status, body = get_json(f"/api/v1/agent/files/{init['token']}/download-url")
print('download_url_status=', status)
if status != 200:
    print(body[:800]); sys.exit(5)
ref=json.loads(body)
dl=ref.get('download_url')
req=urllib.request.Request(dl)
with urllib.request.urlopen(req, timeout=300) as r:
    out=r.read()
print('downloaded_bytes=', len(out))
print('sha_match=', hashlib.sha256(out).hexdigest() == sha)
print('artifact_token=', init.get('token'))
if hashlib.sha256(out).hexdigest() != sha:
    sys.exit(6)
print('E2E_OK')
PY
  E2E_STATUS=$?
  set -e
  if [ $E2E_STATUS -ne 0 ]; then
    warn "E2E smoke test did not pass."
    warn "Common causes: backend not deployed with latest code, S3_* not set on backend, or storage creds invalid."
    warn "If backend is on Render: rerun with RENDER_API_KEY=... RENDER_SERVICE_ID=... bash ./finish_setup.sh"
  else
    log "E2E smoke test passed (direct presigned upload/download)."
  fi
else
  log "Skipping E2E (RUN_E2E=no)"
fi

log "Done."
log "Summary:"
log "  Local env: .env.local.sh loaded"
log "  Cloudflare auth: cf=${CF_OK} wrangler=${WRANGLER_OK}"
log "  Render auto-configured: ${RENDER_CONFIGURED}"
log "  Live base: ${LIVE_BASE_URL}"
log "  E2E: $([ "$RUN_E2E" = yes ] && ([ $E2E_STATUS -eq 0 ] && echo PASS || echo FAIL) || echo SKIPPED)"

exit $E2E_STATUS
