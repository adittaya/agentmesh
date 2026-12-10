#!/usr/bin/env bash
# Auto-provision Tigris storage for AgentMesh and write .env.local.sh.
#
# Prereqs:
#   - tigris CLI installed
#   - already logged in: `tigris login`
#
# Usage:
#   bash ./setup_storage_env.sh
#   # then:
#   source ./env.sh
#
# What it does:
#   - verifies tigris login
#   - creates (or reuses) a Tigris bucket
#   - creates a new access key
#   - writes .env.local.sh (gitignored) with S3_* vars filled automatically
#
# Safety:
#   - NEVER prints secret values
#   - writes .env.local.sh with chmod 600

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
cd "$ROOT"

LOCAL_ENV_FILE="${LOCAL_ENV_FILE:-$ROOT/.env.local.sh}"
EXAMPLE_FILE="${EXAMPLE_FILE:-$ROOT/env.example.sh}"
BUCKET="${TIGRIS_BUCKET:-agentmesh-artifacts-$(date +%s)}"
KEY_NAME="${TIGRIS_KEY_NAME:-agentmesh-$(hostname -s 2>/dev/null || echo host)-$(date +%s)}"
ENDPOINT="${S3_ENDPOINT_URL:-https://fly.storage.tigris.dev}"
REGION="${S3_REGION:-auto}"

log() { printf '[setup-storage] %s\n' "$*" >&2; }
die() { printf '[setup-storage] ERROR: %s\n' "$*" >&2; exit 1; }

need_cmd() { command -v "$1" >/dev/null 2>&1 || die "Missing required command: $1"; }

need_cmd tigris
need_cmd python3

log "Checking Tigris login..."
if ! tigris whoami >/dev/null 2>&1; then
  # fallback check
  if ! tigris orgs list >/dev/null 2>&1; then
    die "Not logged in to Tigris. Run: tigris login"
  fi
fi

log "Using bucket: ${BUCKET}"
# Create bucket (ignore already-exists errors)
if tigris ls 2>/dev/null | awk '{print $1}' | grep -Fxq "$BUCKET"; then
  log "Bucket already exists: ${BUCKET}"
else
  if tigris mk "$BUCKET" >/dev/null 2>&1; then
    log "Bucket created: ${BUCKET}"
  elif tigris create "$BUCKET" >/dev/null 2>&1; then
    log "Bucket created: ${BUCKET}"
  elif tigris buckets create "$BUCKET" >/dev/null 2>&1; then
    log "Bucket created: ${BUCKET}"
  else
    # maybe it already exists or name taken; continue if visible
    if tigris ls 2>/dev/null | awk '{print $1}' | grep -Fxq "$BUCKET"; then
      log "Bucket exists: ${BUCKET}"
    else
      die "Could not create bucket '${BUCKET}'. Try: TIGRIS_BUCKET=<unique-name> bash ./setup_storage_env.sh"
    fi
  fi
fi

log "Creating access key (name: ${KEY_NAME})..."
KEY_OUTPUT=""
# Try common CLI forms / JSON flags. Capture output without printing.
for cmd in \
  "tigris access-keys create $KEY_NAME --format json" \
  "tigris access-keys create $KEY_NAME -f json" \
  "tigris access-keys create $KEY_NAME --json" \
  "tigris access-keys create $KEY_NAME" \
  "tigris iam access-keys create $KEY_NAME --format json" \
  "tigris iam access-keys create $KEY_NAME -f json" \
  "tigris iam access-keys create $KEY_NAME --json" \
  "tigris iam access-keys create $KEY_NAME" \
  "tigris access-key create $KEY_NAME --format json" \
  "tigris access-key create $KEY_NAME"
do
  if KEY_OUTPUT=$(eval "$cmd" 2>/dev/null) && [ -n "$KEY_OUTPUT" ]; then
    break
  fi
  KEY_OUTPUT=""
done

[ -n "$KEY_OUTPUT" ] || die "Could not create access key. Run 'tigris access-keys --help' and create one manually, then fill .env.local.sh."

# Parse key id / secret from JSON or plain text (do not print secrets).
set +e
parse_result=$(KEY_OUTPUT="$KEY_OUTPUT" python3 - <<'PY'
import json, os, re, sys
raw = os.environ.get('KEY_OUTPUT','')
access_key = ''
secret_key = ''

# Try JSON (object or nested)
def find_keys(obj):
    a=s=''
    if isinstance(obj, dict):
        # common field names
        for k in ('access_key_id','accessKeyId','access_key','accessKey','key_id','keyId','id','username'):
            v=obj.get(k)
            if isinstance(v,str) and (v.startswith('tid_') or len(v) > 8) and not a:
                # avoid picking the name/id of record when secret not sibling; prefer explicit names
                pass
        # explicit mapping
        for k in ('access_key_id','accessKeyId','access_key','accessKey','key_id','keyId'):
            if isinstance(obj.get(k), str) and obj.get(k).strip():
                a = obj.get(k).strip()
                break
        for k in ('secret_access_key','secretAccessKey','secret_key','secretKey','secret','password'):
            if isinstance(obj.get(k), str) and obj.get(k).strip():
                s = obj.get(k).strip()
                break
        if a and s:
            return a,s
        for v in obj.values():
            aa,ss = find_keys(v)
            if aa and ss:
                return aa,ss
    elif isinstance(obj, list):
        for v in obj:
            aa,ss = find_keys(v)
            if aa and ss:
                return aa,ss
    return a,s

try:
    obj = json.loads(raw)
    access_key, secret_key = find_keys(obj)
except Exception:
    pass

# Plain text fallbacks
if not (access_key and secret_key):
    patterns_a = [
        r'Access Key ID\s*[:=]\s*(\S+)',
        r'Access key\s*[:=]\s*(\S+)',
        r'access_key_id\s*[:=]\s*(\S+)',
        r'Key ID\s*[:=]\s*(\S+)',
        r'\b(tid_[A-Za-z0-9_\-]+)\b',
    ]
    patterns_s = [
        r'Secret Access Key\s*[:=]\s*(\S+)',
        r'Secret key\s*[:=]\s*(\S+)',
        r'secret_access_key\s*[:=]\s*(\S+)',
        r'Secret\s*[:=]\s*(\S+)',
        r'\b(tsec_[A-Za-z0-9_\-]+)\b',
    ]
    for p in patterns_a:
        m = re.search(p, raw, re.IGNORECASE)
        if m:
            access_key = m.group(1).strip().strip('"\'')
            break
    for p in patterns_s:
        m = re.search(p, raw, re.IGNORECASE)
        if m:
            secret_key = m.group(1).strip().strip('"\'')
            break

# Last resort: two long tokens on lines
if not (access_key and secret_key):
    toks = re.findall(r'[A-Za-z0-9_\-]{16,}', raw)
    if len(toks) >= 2:
        access_key, secret_key = toks[0], toks[1]

if not (access_key and secret_key):
    print('ERROR')
    sys.exit(2)

# Print as base64 to avoid shell escaping issues; do NOT print raw secrets to logs.
import base64
print(base64.b64encode(access_key.encode()).decode())
print(base64.b64encode(secret_key.encode()).decode())
PY
)
parse_status=$?
set -e

if [ $parse_status -ne 0 ] || [ -z "$parse_result" ] || [ "$parse_result" = "ERROR" ]; then
  die "Created key but could not parse credentials. Delete the key in Tigris console and retry, or fill .env.local.sh manually."
fi

ACCESS_KEY_ID_B64=$(printf '%s\n' "$parse_result" | sed -n '1p')
SECRET_ACCESS_KEY_B64=$(printf '%s\n' "$parse_result" | sed -n '2p')

[ -n "$ACCESS_KEY_ID_B64" ] && [ -n "$SECRET_ACCESS_KEY_B64" ] || die "Failed to parse access key output."

# Decode in python to avoid shell mangling; write directly to file via python.
LOCAL_ENV_FILE="$LOCAL_ENV_FILE" EXAMPLE_FILE="$EXAMPLE_FILE" \
ACCESS_KEY_ID_B64="$ACCESS_KEY_ID_B64" SECRET_ACCESS_KEY_B64="$SECRET_ACCESS_KEY_B64" \
BUCKET="$BUCKET" ENDPOINT="$ENDPOINT" REGION="$REGION" python3 - <<'PY'
import base64, os, pathlib, re, secrets

local = pathlib.Path(os.environ['LOCAL_ENV_FILE'])
example = pathlib.Path(os.environ['EXAMPLE_FILE'])
access_key = base64.b64decode(os.environ['ACCESS_KEY_ID_B64']).decode()
secret_key = base64.b64decode(os.environ['SECRET_ACCESS_KEY_B64']).decode()
bucket = os.environ['BUCKET']
endpoint = os.environ['ENDPOINT']
region = os.environ['REGION']

if local.exists():
    text = local.read_text()
elif example.exists():
    text = example.read_text()
else:
    text = '#!/usr/bin/env bash\n'

def set_var(text, name, value):
    line = f'export {name}="{value}"'
    pat = re.compile(rf'^export {re.escape(name)}=.*$', re.MULTILINE)
    if pat.search(text):
        return pat.sub(line, text, count=1)
    if not text.endswith('\n'):
        text += '\n'
    return text + line + '\n'

repls = {
    'S3_ENDPOINT_URL': endpoint,
    'S3_ACCESS_KEY_ID': access_key,
    'S3_SECRET_ACCESS_KEY': secret_key,
    'S3_BUCKET': bucket,
    'S3_REGION': region,
    'S3_PUBLIC_URL': '',
    'S3_FORCE_PATH_STYLE': 'true',
    'PUBLIC_BASE_URL': os.environ.get('PUBLIC_BASE_URL', 'https://agentmesh-aoq.pages.dev'),
    'CONTROL_API_TOKEN': os.environ.get('CONTROL_API_TOKEN', ''),
}
for k,v in repls.items():
    text = set_var(text, k, v)

# Generate SECRET_KEY if missing/placeholder
m = re.search(r'^export SECRET_KEY="(.*)"$', text, re.MULTILINE)
if not m or not m.group(1) or m.group(1) == 'change-me-to-a-long-random-secret':
    text = set_var(text, 'SECRET_KEY', secrets.token_urlsafe(48))

local.write_text(text)
os.chmod(local, 0o600)
print('ok')
PY

log "Wrote local env: ${LOCAL_ENV_FILE} (chmod 600)"
log "Storage configured:"
log "  S3_ENDPOINT_URL=${ENDPOINT}"
log "  S3_BUCKET=${BUCKET}"
log "  S3_REGION=${REGION}"
log "  S3_ACCESS_KEY_ID=<written to ${LOCAL_ENV_FILE}>"
log "  S3_SECRET_ACCESS_KEY=<written to ${LOCAL_ENV_FILE}>"
log ""
log "Next:"
log "  source ./env.sh"
log "  # then deploy the same S3_* values to your Cloudflare/Render/Worker env (do NOT commit .env.local.sh)"
