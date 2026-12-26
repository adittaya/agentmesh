#!/usr/bin/env bash

set -Eeuo pipefail

CONFIG_DIR="$HOME/.config/opencode"
CONFIG_FILE="$CONFIG_DIR/opencode.json"
KEY_FILE="$CONFIG_DIR/agentmesh-token"

echo ""
echo "========================================"
echo "       AGENTMESH PROFILE SETUP"
echo "========================================"
echo ""

# Install OpenCode if missing
if ! command -v opencode >/dev/null 2>&1; then
    echo "Installing OpenCode..."
    curl -fsSL https://opencode.ai/install | bash
    export PATH="$HOME/.opencode/bin:$PATH"
fi

command -v opencode >/dev/null 2>&1 || {
    echo "OpenCode installation failed."
    exit 1
}

# Profile details
read -rp "1. AgentMesh Base URL [https://agentmesh-aoq.pages.dev]: " BASE_URL
BASE_URL="${BASE_URL:-https://agentmesh-aoq.pages.dev}"
BASE_URL="${BASE_URL%/}"

read -rp "2. User Profile: " PROFILE

read -rsp "3. Profile Token: " TOKEN
echo ""

if [[ -z "$PROFILE" || -z "$TOKEN" ]]; then
    echo "Profile and token are required."
    exit 1
fi

# Validate profile name
if [[ ! "$PROFILE" =~ ^[a-zA-Z0-9_-]+$ ]]; then
    echo "Invalid profile name."
    exit 1
fi

API_URL="$BASE_URL/p/$PROFILE/ai-studio/v1"

echo ""
echo "Checking AgentMesh profile endpoint..."

# Check API authentication and profile routing.
# This is a lightweight compatibility check, not a generation request.
HTTP_CODE=$(curl -sS -o /tmp/agentmesh-check.json \
    -w "%{http_code}" \
    --max-time 30 \
    "$API_URL/models" \
    -H "Authorization: Bearer $TOKEN" \
    -H "User-Agent: agentmesh-client/1.0" \
    -H "Content-Type: application/json" || true)

if [[ "$HTTP_CODE" != "200" ]]; then
    echo "Model endpoint returned HTTP $HTTP_CODE."
    echo "Your AgentMesh deployment may not expose /models."
    echo "Continuing with manual model selection."
    MODELS=()
else
    MODELS=()
    while IFS= read -r model; do
        [[ -n "$model" ]] && MODELS+=("$model")
    done < <(jq -r '.data[]?.id // empty' /tmp/agentmesh-check.json 2>/dev/null || true)
fi

echo ""

if [[ ${#MODELS[@]} -gt 0 ]]; then
    echo "Available models:"
    for i in "${!MODELS[@]}"; do
        printf "%d. %s\n" "$((i+1))" "${MODELS[$i]}"
    done

    while true; do
        read -rp "Select model number: " CHOICE
        if [[ "$CHOICE" =~ ^[0-9]+$ ]] &&
            (( CHOICE >= 1 && CHOICE <= ${#MODELS[@]} )); then
            MODEL="${MODELS[$((CHOICE-1))]}"
            break
        fi
        echo "Invalid selection."
    done
else
    read -rp "Enter model ID manually: " MODEL
    [[ -n "$MODEL" ]] || {
        echo "Model ID required."
        exit 1
    }
fi

mkdir -p "$CONFIG_DIR"
chmod 700 "$CONFIG_DIR"

# Save profile token securely
printf '%s\n' "$TOKEN" > "$KEY_FILE"
chmod 600 "$KEY_FILE"
unset TOKEN

# Preserve other OpenCode settings
if [[ -f "$CONFIG_FILE" ]]; then
    jq empty "$CONFIG_FILE" || {
        echo "Existing OpenCode config is invalid JSON."
        exit 1
    }
else
    echo '{}' > "$CONFIG_FILE"
fi

# Configure OpenCode's OpenAI-compatible provider
jq \
    --arg model "agentmesh/$MODEL" \
    --arg base "$API_URL" \
    --arg selected "$MODEL" \
    '
    . + {
        "$schema": "https://opencode.ai/config.json",
        "model": $model,
        "provider": (
            (.provider // {}) + {
                "agentmesh": {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": "AgentMesh User Profile",
                    "options": {
                        "baseURL": $base,
                        "apiKey": "{env:AGENTMESH_PROFILE_TOKEN}",
                        "headers": {
                            "User-Agent": "agentmesh-client/1.0"
                        }
                    },
                    "models": {
                        ($selected): {
                            "name": $selected
                        }
                    }
                }
            }
        )
    }
    ' "$CONFIG_FILE" > "$CONFIG_FILE.tmp"

mv "$CONFIG_FILE.tmp" "$CONFIG_FILE"
chmod 600 "$CONFIG_FILE"

export AGENTMESH_PROFILE_TOKEN
AGENTMESH_PROFILE_TOKEN="$(cat "$KEY_FILE")"

rm -f /tmp/agentmesh-check.json

echo ""
echo "========================================"
echo "       AGENTMESH CONFIGURED"
echo "========================================"
echo "Profile : $PROFILE"
echo "Model   : $MODEL"
echo "Endpoint: $API_URL"
echo ""
echo "Launching OpenCode..."
echo ""

exec opencode
