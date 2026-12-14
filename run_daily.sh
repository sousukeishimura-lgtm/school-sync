#!/bin/bash
set -euo pipefail

# 1. 新規作成ファイルの権限を600、ディレクトリを700に固定
umask 077

# 既存 agy セッション内から手動実行した際のプロキシ衝突を防止
for var in $(env | awk -F= '/^(ANTIGRAVITY_|RPC_PROXY_)/ {print $1}'); do
  unset "$var"
done

# 2. 非対話シェル対策（macOS・Linux 両対応で $HOME 基準に解決）
export PATH="$HOME/.local/bin:$HOME/.gemini/antigravity-cli/bin:$PATH"
if [ -d "$HOME/.nvm/versions/node" ]; then
  NVM_NODE_BIN="$(ls -d "$HOME/.nvm/versions/node/"*/bin 2>/dev/null | sort -V | tail -n 1 || true)"
  if [ -n "$NVM_NODE_BIN" ]; then
    export PATH="$NVM_NODE_BIN:$PATH"
  fi
fi
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
if [ -d /opt/hatch/bin ]; then
  export PATH="$PATH:/opt/hatch/bin"
fi
export TZ="Asia/Tokyo"

BASE_DIR="$(cd "$(dirname "$0")" && pwd)"
LOG_DIR="$BASE_DIR/logs"
DATA_DIR="$BASE_DIR/data"
LATEST_LOG="$LOG_DIR/latest.log"
LOCK_DIR="/tmp/school_sync_$(id -u).lock"

PYTHON_BIN="$(command -v python3 || true)"
if [ -x /usr/local/bin/python3 ]; then
  PYTHON_BIN="/usr/local/bin/python3"
fi
if [ -z "$PYTHON_BIN" ]; then
  echo "ERROR: python3 が見つかりません。"
  exit 1
fi

mkdir -p "$LOG_DIR" "$DATA_DIR"
chmod 700 "$LOG_DIR" "$DATA_DIR"

# 3. 多重起動防止（PID 生存確認付きロック）
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  OLD_PID=""
  for _try in 1 2 3 4 5; do
    OLD_PID="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
    [ -n "$OLD_PID" ] && break
    sleep 1
  done
  if [ -n "$OLD_PID" ] && [ "$OLD_PID" != "0" ] && kill -0 "$OLD_PID" 2>/dev/null; then
    echo "BUSY: すでに別の収集処理が実行中です。"
    exit 0
  fi
  rm -rf "$LOCK_DIR"
  if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    echo "BUSY: すでに別の収集処理が実行中です。"
    exit 0
  fi
fi
echo "$$" > "$LOCK_DIR/pid"

# 呼び出し元の標準出力を FD 3 に退避し、以降の全出力を logs/latest.log へ隔離
exec 3>&1
exec > "$LATEST_LOG" 2>&1

on_exit() {
  local rc=$?
  if [ "$(cat "$LOCK_DIR/pid" 2>/dev/null || true)" = "$$" ]; then
    rm -rf "$LOCK_DIR" 2>/dev/null || true
  fi
  chmod 600 "$LATEST_LOG" 2>/dev/null || true
  if [ "$rc" -ne 0 ]; then
    cp "$LATEST_LOG" "$LOG_DIR/error_$(date '+%Y%m%d_%H%M%S').log" 2>/dev/null || true
    chmod 600 "$LOG_DIR"/error_*.log 2>/dev/null || true
    echo "ERROR: 処理が失敗しました（詳細は logs/latest.log を確認）" >&3
  fi
}
trap on_exit EXIT
trap 'exit 130' INT TERM

cd "$BASE_DIR"

FORCE_RUN=0
if [ "${1:-}" = "--force" ]; then
  FORCE_RUN=1
fi

# .env から非機密の設定（CALENDAR_ID のみ）を安全に参照（認証情報は agy 環境変数へ渡さない）
if [ -f "$BASE_DIR/.env" ]; then
  ENV_CAL_ID="$(awk -F= '/^[[:space:]]*CALENDAR_ID=/{sub(/^[^=]*=/, ""); gsub(/^[[:space:]"\x27]+|[[:space:]"\x27\r]+$/, ""); print; exit}' "$BASE_DIR/.env" || true)"
  if [ -n "$ENV_CAL_ID" ]; then
    export CALENDAR_ID="$ENV_CAL_ID"
  fi
fi

echo "=== 実行開始: $(date '+%Y-%m-%d %H:%M:%S') ==="

if [ -x /usr/bin/caffeinate ]; then
  /usr/bin/caffeinate -i -w "$$" >/dev/null 2>&1 &
fi

if [ "${WAIT_NETWORK_SEC:-0}" -gt 0 ] 2>/dev/null && command -v curl >/dev/null 2>&1; then
  NET_DEADLINE=$(( $(date +%s) + WAIT_NETWORK_SEC ))
  NET_READY=0
  while [ "$(date +%s)" -lt "$NET_DEADLINE" ]; do
    if curl -fsS --max-time 3 "https://www.googleapis.com/generate_204" >/dev/null 2>&1; then
      NET_READY=1
      break
    fi
    sleep 3
  done
  if [ "$NET_READY" -ne 1 ]; then
    echo "ERROR: Network unreachable after ${WAIT_NETWORK_SEC}s"
    exit 1
  fi
fi

# 第1段: .env を読んで情報抽出のみ実施（ID/PWをLLMに渡さない）
if command -v timeout >/dev/null 2>&1; then
  timeout -k 30 1800 node "$BASE_DIR/fetch_school.js" 3>&-
else
  node "$BASE_DIR/fetch_school.js" 3>&-
fi

# 第2段: 3状態判定・前処理・単一ターンAI・カレンダー同期
if command -v timeout >/dev/null 2>&1; then
  REPO_DIR="$PWD" FORCE_SYNC="${FORCE_RUN:-0}" PYTHON_BIN="$PYTHON_BIN" timeout -k 30 1800 bash scripts/run_stage2_optimized.sh 3>&-
else
  REPO_DIR="$PWD" FORCE_SYNC="${FORCE_RUN:-0}" PYTHON_BIN="$PYTHON_BIN" bash scripts/run_stage2_optimized.sh 3>&-
fi

if grep -qiE 'needs authentication|no credentials found: run gcalendar auth login|"status":[[:space:]]*"not_connected"|insufficientPermissions' "$LATEST_LOG"; then
  echo "ERROR: Google Calendar auth required"
  exit 1
fi

if grep -qiE 'violates the current security policy|(gcalendar|hatch_gws_cli).*(failed|error|denied)' "$LATEST_LOG"; then
  echo "ERROR: Google Calendar mutation error detected in log"
  exit 1
fi

echo "=== 実行完了: $(date '+%Y-%m-%d %H:%M:%S') ==="

# 空行・コードフェンス・完了時刻行を除いた実質末尾3行だけを FD 3（Muse側標準出力）へ返す
RESULT="$(grep -vE '^[[:space:]]*$|^```|^=== 実行完了:' "$LATEST_LOG" | tail -n 3 || true)"
if [ -n "$RESULT" ]; then
  printf '%s\n' "$RESULT" >&3
else
  echo "SUCCESS: 完了しましたが要約行が取得できませんでした（logs/latest.logを確認）" >&3
fi
