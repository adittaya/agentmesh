#!/usr/bin/env bash

BASE_URL="https://agentmesh-y4mf.onrender.com/p/default/ai-studio/v1"

read -rsp "API Key: " API_KEY
echo

echo "Fetching models..."

MODELS=$(curl -fsS "${BASE_URL}/models" \
  -H "Authorization: Bearer $API_KEY" |
  python3 -c 'import sys,json; print("\n".join(m["id"] for m in json.load(sys.stdin)["data"]))') || exit 1

echo "Select a model:"
select MODEL in $MODELS; do
  [[ -n "$MODEL" ]] && break
done

export CUSTOM_API_KEY="$API_KEY"

exec codex --model "$MODEL" \
  -c 'model_provider="custom"' \
  -c 'model_providers.custom.name="AgentMesh"' \
  -c "model_providers.custom.base_url=\"$BASE_URL\"" \
  -c 'model_providers.custom.env_key="CUSTOM_API_KEY"' \
  -c 'model_providers.custom.wire_api="responses"' \
  -c 'model_providers.custom.stream_idle_timeout_ms=600000' \
  -c 'model_providers.custom.stream_max_retries=10'
