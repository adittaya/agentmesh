#!/usr/bin/env bash

set -e

echo "================================"
echo "       OpenCode Launcher"
echo "================================"

read -rp "Enter API Base URL: " BASE_URL
read -rsp "Enter API Key: " API_KEY
echo

BASE_URL="${BASE_URL%/}"

if ! command -v opencode >/dev/null 2>&1; then
    echo "Installing OpenCode..."
    curl -fsSL https://opencode.ai/install | bash
    export PATH="$HOME/.opencode/bin:$PATH"
fi

echo
echo "Fetching available models..."

MODELS=$(curl -fsS \
    -H "Authorization: Bearer $API_KEY" \
    "$BASE_URL/models")

if ! command -v jq >/dev/null 2>&1; then
    echo "Please install jq first: sudo apt-get install -y jq"
    exit 1
fi

mapfile -t MODEL_LIST < <(echo "$MODELS" | jq -r '.data[].id')

if [ ${#MODEL_LIST[@]} -eq 0 ]; then
    echo "No models found."
    exit 1
fi

echo
echo "Available models:"
select MODEL in "${MODEL_LIST[@]}"; do
    if [[ -n "$MODEL" ]]; then
        break
    fi
    echo "Invalid selection."
done

CONFIG=$(mktemp)
chmod 600 "$CONFIG"

cleanup() {
    rm -f "$CONFIG"
}
trap cleanup EXIT

jq -n \
    --arg url "$BASE_URL" \
    --arg key "$API_KEY" \
    --arg model "$MODEL" \
    '{
      "$schema": "https://opencode.ai/config.json",
      "model": ("custom/" + $model),
      "provider": {
        "custom": {
          "npm": "@ai-sdk/openai-compatible",
          "name": "Custom API",
          "options": {
            "baseURL": $url,
            "apiKey": $key
          },
          "models": {
            ($model): {
              "name": $model
            }
          }
        }
      }
    }' > "$CONFIG"

echo
echo "Launching OpenCode with model: $MODEL"

export OPENCODE_CONFIG="$CONFIG"
opencode
