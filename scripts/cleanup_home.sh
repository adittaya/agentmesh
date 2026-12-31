#!/usr/bin/env bash
# Quick local disk-cleanup for the AgentMesh home workspace.
# Keeps code/config; nukes caches, test artifacts, and local DB files.
#
# All heavy build work (python venv, npm modules, wrangler cache) goes under
# $TMPDIR so the home disk stays free. Home is only for committed source.

set -euo pipefail

HOME_DIR="$(pwd)"
TMPDIR_WORK="${TMPDIR:-/tmp/opencode}/agentmesh-builds/$$"

echo "== home workspace cleanup =="
echo "projects:"
echo "  home: $(du -sh "$HOME_DIR" | cut -f1)  (source + caches)"
echo "  tmp build dir: $TMPDIR_WORK"

echo
echo "== remove caches ==="
rm -rf ".ruff_cache" ".pytest_cache" ".wrangler/cache"
find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
find . -type f -name "*.pyc" -delete 2>/dev/null || true
find . -type f -name "*.pyo" -delete 2>/dev/null || true
find . -type d -name ".pytest_cache" -exec rm -rf {} + 2>/dev/null || true

echo
echo "== remove local db artifacts (scratch only) =="
# Keep the directory scaffolding so git does not recreate empty folders oddly,
# but remove sqlite artifacts that are scratch/db-only.
for f in data/sandbox_commander.db data/sandbox_commander.db-wal data/sandbox_commander.db-shm; do
  if [ -f "$f" ]; then
    rm -f "$f"
    echo "  removed: $f"
  fi
done
# Storage drops: remove any files under storage/drops if present (keep dir if non-empty gitkeep).
if [ -d "storage/drops" ]; then
  find "storage/drops" -mindepth 1 -delete 2>/dev/null || true
fi

echo
echo "== legacy scratch dirs that are gitignored =="
# These are not committed. Removing them reclaims home space.
for d in ".venv" "node_modules" "worker/node_modules" "storage/.tmp"; do
  if [ -d "$d" ]; then
    rm -rf "$d"
    echo "  removed: $d"
  fi
done

echo
echo "== TMPDIR build dir ==="
mkdir -p "$TMPDIR_WORK"
echo "  ready at: $TMPDIR_WORK"

echo
echo "== after ==="
echo "home: $(du -sh "$HOME_DIR" | cut -f1)"
echo "tmp build dir: $(du -sh "$TMPDIR_WORK" | cut -f1)"
