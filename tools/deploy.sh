#!/usr/bin/env bash
# Deploy clean main of Archivia (tests + systemd restart + active check).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_DIR"

branch="$(git symbolic-ref --short HEAD 2>/dev/null || true)"
if [ "$branch" != "main" ]; then
  echo "ERROR: deploy.sh must run on 'main' (current: '${branch:-detached}'). Merge your PR first." >&2
  exit 1
fi

if [ -n "$(git status --porcelain)" ]; then
  echo "ERROR: working tree in $REPO_DIR is dirty. Commit/PR or stash before deploying." >&2
  git status -sb >&2
  exit 1
fi

echo "==> Pulling latest origin/main (ff-only)..."
git fetch origin main
git pull --ff-only origin main

echo "==> Running unit tests..."
./venv/bin/python -m compileall -q -x '(^|/)(venv|\.git)/' .
./venv/bin/python -m unittest discover -s tests -v

echo "==> Restarting archivia.service..."
if sudo -n systemctl restart archivia.service 2>/dev/null; then
  systemctl is-active --quiet archivia.service
  echo "==> Deployed Archivia @ $(git rev-parse --short HEAD)."
else
  echo "NOTE: archivia.service requires sudo password to restart. Run: sudo systemctl restart archivia.service" >&2
  exit 0
fi
