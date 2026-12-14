#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
chmod 700 "$REPO_DIR/run_daily.sh" "$REPO_DIR/scripts/"*.sh
if [ -d "$REPO_DIR/vm-ops" ]; then
  find "$REPO_DIR/vm-ops" -maxdepth 1 \( -name '*.sh' -o -name '*.py' \) -exec chmod 700 {} +
fi
if [ -f "$REPO_DIR/.env" ]; then
  chmod 600 "$REPO_DIR/.env"
fi
if [ -d "$REPO_DIR/data" ]; then
  chmod 700 "$REPO_DIR/data"
fi
if [ -d "$REPO_DIR/logs" ]; then
  chmod 700 "$REPO_DIR/logs"
fi
echo "OK: permissions restored"
