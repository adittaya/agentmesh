#!/usr/bin/env bash
# Load AgentMesh env vars into current shell.
# Usage:
#   source ./env.sh
#
# Behavior:
# - loads .env if present (local, not committed)
# - otherwise loads env.example.sh placeholders
# This file contains NO secrets.

set -a
if [ -f ".env" ]; then
  # shellcheck disable=SC1091
  . ".env"
  echo "Loaded .env"
elif [ -f "./env.example.sh" ]; then
  # shellcheck disable=SC1091
  . "./env.example.sh"
  echo "Loaded env.example.sh (placeholders)"
else
  echo "No .env or env.example.sh found" >&2
fi
set +a
