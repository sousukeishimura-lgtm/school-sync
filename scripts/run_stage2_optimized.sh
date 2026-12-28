#!/usr/bin/env bash
set -euo pipefail

umask 077

for _v in "${!ANTIGRAVITY_@}" "${!RPC_PROXY_@}"; do
  [ -n "$_v" ] && unset "$_v"
done
unset _v

REPO_DIR="${REPO_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"

if [ -z "${PYTHON_BIN:-}" ]; then
  if [ -x /opt/homebrew/bin/python3 ]; then
    PYTHON_BIN="/opt/homebrew/bin/python3"
  elif [ -x /usr/local/bin/python3 ]; then
    PYTHON_BIN="/usr/local/bin/python3"
  else
    PYTHON_BIN="$(command -v python3 || true)"
  fi
fi
if [ -z "$PYTHON_BIN" ]; then
  echo "ERROR: python3 が見つかりません。" >&2
  exit 1
fi

export REPO_DIR
exec "$PYTHON_BIN" "$REPO_DIR/stage2_runner.py"
