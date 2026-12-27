#!/usr/bin/env bash
set -Eeuo pipefail

CONFIG_DIR="$HOME/.config/opencode"
CONFIG_FILE="$CONFIG_DIR/opencode.json"
UA="agentmesh-client/1.0"
PROVIDER="agentmesh"

echo ""
echo "======================================"
echo "       AGENTMESH OPENCODE LAUNCHER"
echo "======================================"
echo ""

# Install OpenCode if missing
if ! command -v opencode >/dev/null 2>&1; then
    curl -fsSL https://opencode.ai/install | bash
    export PATH="$HOME/.opencode/bin:$HOME/.local/bin:$PATH"
fi

command -v opencode >/dev/null 2>&1 || {
    echo "OpenCode installation failed."
    exit 1
}

command -v python3 >/dev/null 2>&1 || {
    echo "Python 3 is required."
    exit 1
}

# Ask for only two things
read -rp "1. API Base URL: " BASE_URL
read -rsp "2. API Token: " API_TOKEN
echo ""

BASE_URL="${BASE_URL%/}"

if [[ ! "$BASE_URL" =~ ^https?:// ]] || [[ -z "$API_TOKEN" ]]; then
    echo "Invalid URL or empty API token."
    exit 1
fi

# Normalize endpoint if user pasted chat/completions URL
BASE_URL="${BASE_URL%/chat/completions}"
BASE_URL="${BASE_URL%/models}"
BASE_URL="${BASE_URL%/}"

# Temporary workspace
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

echo ""
echo "Fetching authorized models..."
echo "User-Agent: $UA"

# Profile-specific model discovery
HTTP_CODE=$(curl -sS \
    --connect-timeout 15 \
    --max-time 40 \
    -o "$TMP/models.json" \
    -w "%{http_code}" \
    "$BASE_URL/models" \
    -H "Authorization: Bearer $API_TOKEN" \
    -H "User-Agent: $UA" \
    -H "Accept: application/json" || true)

if [[ "$HTTP_CODE" != "200" ]]; then
    echo ""
    echo "Model discovery failed: HTTP $HTTP_CODE"
    cat "$TMP/models.json" 2>/dev/null || true
    exit 1
fi

# Parse the authorized model list (including context_window/max_output_tokens when exposed)
python3 - "$TMP/models.json" "$TMP/models.tsv" <<'PY'
import json, sys

with open(sys.argv[1]) as f:
    response = json.load(f)

models = response.get("data", [])

if not isinstance(models, list):
    raise SystemExit("Unexpected model-list response.")

seen = set()
result = []

for model in models:
    if not isinstance(model, dict):
        continue

    model_id = model.get("id")
    if not model_id or model_id in seen:
        continue

    seen.add(model_id)
    display = model.get("display_name") or model_id
    ctx = model.get("context_length") or model.get("context_window") or model.get("max_input_tokens")
    out = model.get("max_output_tokens")
    result.append((model_id, display, ctx, out))

if not result:
    raise SystemExit("No authorized models returned.")

with open(sys.argv[2], "w") as f:
    for item in result:
        # JSON encoding avoids delimiter/newline ambiguity.
        f.write(json.dumps(list(item)) + "\n")
PY

mapfile -t MODELS < "$TMP/models.tsv"

echo ""
echo "======================================"
echo "       AUTHORIZED MODELS"
echo "======================================"

for i in "${!MODELS[@]}"; do
    readarray -t ITEM < <(
        python3 -c 'import json,sys; x=json.loads(sys.argv[1]); print(x[0]); print(x[1]); print("" if x[2] is None else x[2]); print("" if x[3] is None else x[3])' "${MODELS[$i]}"
    )
    if [[ -n "${ITEM[2]}" ]]; then
        printf "  %d. %s (context: %s)\n" "$((i+1))" "${ITEM[1]}" "${ITEM[2]}"
    else
        printf "  %d. %s\n" "$((i+1))" "${ITEM[1]}"
    fi
done

echo "======================================"

while true; do
    read -rp "Select model number: " CHOICE

    if [[ "$CHOICE" =~ ^[0-9]+$ ]] &&
       (( CHOICE >= 1 && CHOICE <= ${#MODELS[@]} )); then
        break
    fi

    echo "Invalid selection."
done

SELECTED_JSON="${MODELS[$((CHOICE-1))]}"

readarray -t SELECTED < <(
    python3 -c 'import json,sys; x=json.loads(sys.argv[1]); print(x[0]); print(x[1]); print("" if x[2] is None else x[2]); print("" if x[3] is None else x[3])' "$SELECTED_JSON"
)

MODEL_ID="${SELECTED[0]}"
DISPLAY_NAME="${SELECTED[1]}"
CONTEXT_LIMIT="${SELECTED[2]}"
OUTPUT_LIMIT="${SELECTED[3]}"

# Create a safe OpenCode model alias.
MODEL_ALIAS=$(python3 - "$MODEL_ID" <<'PY'
import re, sys
name = sys.argv[1].split("/")[-1]
name = re.sub(r"[^a-zA-Z0-9_-]", "-", name)
print(name or "selected-model")
PY
)

# Keep existing unrelated configuration
mkdir -p "$CONFIG_DIR"
chmod 700 "$CONFIG_DIR"

if [[ -f "$CONFIG_FILE" ]]; then
    python3 -m json.tool "$CONFIG_FILE" >/dev/null || {
        echo "Existing OpenCode config is invalid JSON."
        exit 1
    }
else
    echo '{}' > "$CONFIG_FILE"
fi

export AM_CONFIG="$CONFIG_FILE"
export AM_BASE="$BASE_URL"
export AM_MODEL="$MODEL_ID"
export AM_ALIAS="$MODEL_ALIAS"
export AM_DISPLAY="$DISPLAY_NAME"
export AM_PROVIDER="$PROVIDER"
export AM_CONTEXT="$CONTEXT_LIMIT"
export AM_OUTPUT="$OUTPUT_LIMIT"

# Configure OpenCode
python3 <<'PY'
import json, os
from pathlib import Path

path = Path(os.environ["AM_CONFIG"])
config = json.loads(path.read_text())

provider_id = os.environ["AM_PROVIDER"]
model_id = os.environ["AM_MODEL"]
alias = os.environ["AM_ALIAS"]
ctx_raw = os.environ.get("AM_CONTEXT", "").strip()
out_raw = os.environ.get("AM_OUTPUT", "").strip()

model_entry = {
    "name": os.environ["AM_DISPLAY"],
    "modelID": model_id,
}
limits = {}
if ctx_raw.isdigit() and int(ctx_raw) > 0:
    limits["context"] = int(ctx_raw)
if out_raw.isdigit() and int(out_raw) > 0:
    limits["output"] = int(out_raw)
if limits:
    model_entry["limit"] = limits

providers = config.setdefault("providers", {})

providers[provider_id] = {
    "name": "AgentMesh Profile API",
    "env": ["AGENTMESH_API_KEY"],
    "package": "@opencode-ai/ai/providers/openai-compatible",
    "settings": {
        "baseURL": os.environ["AM_BASE"],
        "apiKey": "{env:AGENTMESH_API_KEY}"
    },
    "headers": {
        "User-Agent": "agentmesh-client/1.0"
    },
    "models": {
        alias: model_entry
    }
}

config["$schema"] = "https://opencode.ai/config.json"
config["model"] = provider_id + "/" + alias

path.write_text(json.dumps(config, indent=2) + "\n")
path.chmod(0o600)
PY

# Supply token to OpenCode process only
export AGENTMESH_API_KEY="$API_TOKEN"
unset API_TOKEN

echo ""
echo "======================================"
echo "       CONFIGURATION COMPLETE"
echo "======================================"
echo "Provider : AgentMesh"
echo "Model    : $DISPLAY_NAME"
echo "Model ID : $MODEL_ID"
echo "User-Agent: $UA"
echo "Auth     : Bearer token"
echo ""
echo "Launching OpenCode..."
echo ""

exec opencode
