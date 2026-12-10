#!/usr/bin/env bash
# AgentMesh env loader (seamless / continuous work).
# Usage:
#   source ./env.sh            # from repo root
#   source /path/to/env.sh     # from anywhere
#
# Load order:
#   1) .env.local.sh   (real local secrets, gitignored)  [preferred]
#   2) .env            (legacy local env file, if present)
#   3) env.example.sh  (safe placeholders)
#
# No secrets are stored in this file.

_agentmesh_env_root="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"

set -a

_loaded=""
if [ -f "${_agentmesh_env_root}/.env.local.sh" ]; then
  # shellcheck disable=SC1091
  . "${_agentmesh_env_root}/.env.local.sh"
  _loaded=".env.local.sh"
elif [ -f "${_agentmesh_env_root}/.env" ]; then
  # shellcheck disable=SC1091
  . "${_agentmesh_env_root}/.env"
  _loaded=".env"
elif [ -f "${_agentmesh_env_root}/env.example.sh" ]; then
  # shellcheck disable=SC1091
  . "${_agentmesh_env_root}/env.example.sh"
  _loaded="env.example.sh (placeholders)"
else
  echo "agentmesh: no env file found in ${_agentmesh_env_root}" >&2
  set +a
  unset _agentmesh_env_root _loaded
  return 1 2>/dev/null || exit 1
fi

set +a

# Lightweight status (no secrets printed)
_has() { [ -n "${1:-}" ]; }
_real() { [ -n "${1:-}" ] && [ "${1}" != "change-me-to-a-long-random-secret" ]; }
echo "agentmesh env loaded: ${_loaded}"
echo "  ENVIRONMENT=${ENVIRONMENT:-unset} PUBLIC_BASE_URL=${PUBLIC_BASE_URL:-unset}"
echo "  S3 configured=$(_has \"${S3_ENDPOINT_URL:-}\" && _has \"${S3_BUCKET:-}\" && _has \"${S3_ACCESS_KEY_ID:-}\" && echo yes || echo no)  DB configured=$(_real \"${DATABASE_URL:-}\" && echo yes || echo no)"

unset _agentmesh_env_root _loaded _has _real
