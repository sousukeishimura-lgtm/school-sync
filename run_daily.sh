#!/bin/bash
set -euo pipefail

# 1. 新規作成ファイルの権限を600、ディレクトリを700に固定
umask 077

# 既存 agy セッション内から手動実行した際のプロキシ衝突を防止
for var in "${!ANTIGRAVITY_@}" "${!RPC_PROXY_@}"; do
  if [ -n "$var" ]; then
    unset "$var"
  fi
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
LAST_3LINES_FILE="$DATA_DIR/last_3lines.txt"
STAGE2_STATUS_FILE="$DATA_DIR/last_stage2_status.txt"
LOCK_DIR="/tmp/school_sync_$(id -u).lock"
CURRENT_STAGE="init"

if [ -z "${PYTHON_BIN:-}" ]; then
  PYTHON_BIN="$(command -v python3 || true)"
  if [ -x /opt/homebrew/bin/python3 ]; then
    PYTHON_BIN="/opt/homebrew/bin/python3"
  elif [ -x /usr/local/bin/python3 ]; then
    PYTHON_BIN="/usr/local/bin/python3"
  fi
fi
if [ -z "$PYTHON_BIN" ]; then
  echo "ERROR: 実行失敗（自宅確認が必要 / stage=init rc=1）"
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
  STALE_LOCK="${LOCK_DIR}.stale.$$"
  if mv "$LOCK_DIR" "$STALE_LOCK" 2>/dev/null; then
    rm -rf "$STALE_LOCK" 2>/dev/null || true
  fi
  if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    echo "BUSY: すでに別の収集処理が実行中です。"
    exit 0
  fi
fi
echo "$$" > "$LOCK_DIR/pid"

# 呼び出し元の標準出力を FD 3 に退避し、以降の全出力を logs/latest.log へ隔離
exec 3>&1
exec > "$LATEST_LOG" 2>&1
chmod 600 "$LATEST_LOG" 2>/dev/null || true

rotate_error_logs() {
  local keep=5
  local count=0
  local f
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    count=$((count + 1))
    if [ "$count" -gt "$keep" ]; then
      rm -f "$f" 2>/dev/null || true
    fi
  done < <(ls -1t "$LOG_DIR"/error_*.log 2>/dev/null || true)
}

on_exit() {
  local rc=$?
  if [ "$(cat "$LOCK_DIR/pid" 2>/dev/null || true)" = "$$" ]; then
    rm -rf "$LOCK_DIR" 2>/dev/null || true
  fi
  chmod 600 "$LATEST_LOG" 2>/dev/null || true
  local stage2_summary=""
  local stage2_ai_failed="0"
  if [ -f "$STAGE2_STATUS_FILE" ]; then
    chmod 600 "$STAGE2_STATUS_FILE" 2>/dev/null || true
    local _st_sub="" _st_sync="" _st_ai="" _st_reason="" _st_agy="" _k="" _v=""
    while IFS='=' read -r _k _v; do
      case "$_k" in
        substage) _st_sub="$_v" ;;
        sync_ok) _st_sync="$_v" ;;
        ai_failed) _st_ai="$_v" ;;
        ai_failed_reason) _st_reason="$_v" ;;
        agy_rc) _st_agy="$_v" ;;
      esac
    done < "$STAGE2_STATUS_FILE"
    stage2_ai_failed="${_st_ai:-0}"
    if [ -n "$_st_sub" ] || [ -n "$_st_sync" ]; then
      stage2_summary=" substage=${_st_sub:-unknown} sync_ok=${_st_sync:-0}"
      if [ "$stage2_ai_failed" = "1" ] && [ -n "$_st_reason" ] && [ "$_st_reason" != "none" ]; then
        stage2_summary="${stage2_summary} ai_reason=${_st_reason}"
      fi
      if [ -n "$_st_agy" ]; then
        stage2_summary="${stage2_summary} agy_rc=${_st_agy}"
      fi
    fi
  fi
  if [ "$rc" -ne 0 ]; then
    cp "$LATEST_LOG" "$LOG_DIR/error_$(date '+%Y%m%d_%H%M%S').log" 2>/dev/null || true
    chmod 600 "$LOG_DIR"/error_*.log 2>/dev/null || true
    rotate_error_logs
    echo "ERROR: 実行失敗（自宅確認が必要 / stage=${CURRENT_STAGE} rc=${rc}${stage2_summary}）" >&3
  elif [ "$stage2_ai_failed" = "1" ]; then
    cp "$LATEST_LOG" "$LOG_DIR/error_$(date '+%Y%m%d_%H%M%S').log" 2>/dev/null || true
    chmod 600 "$LOG_DIR"/error_*.log 2>/dev/null || true
    rotate_error_logs
  fi
}
trap on_exit EXIT
trap 'exit 130' INT TERM

cd "$BASE_DIR"
rm -f "$LAST_3LINES_FILE" "$STAGE2_STATUS_FILE"

FORCE_RUN=0
if [ "${1:-}" = "--force" ]; then
  FORCE_RUN=1
fi

# .env から非機密の設定（CALENDAR_ID のみ）を BSD/GNU awk 互換で安全抽出
if [ -f "$BASE_DIR/.env" ]; then
  ENV_CAL_ID="$(awk -v q="'" -F= '/^[[:space:]]*CALENDAR_ID=/{sub(/^[^=]*=/, ""); gsub("^[[:space:]\"" q "]+|[[:space:]\"" q "\r]+$", ""); print; exit}' "$BASE_DIR/.env" || true)"
  if [ -n "$ENV_CAL_ID" ]; then
    export CALENDAR_ID="$ENV_CAL_ID"
  fi
fi

echo "=== 実行開始: $(date '+%Y-%m-%d %H:%M:%S') ==="

if [ -x /usr/bin/caffeinate ]; then
  /usr/bin/caffeinate -i -w "$$" >/dev/null 2>&1 &
fi

CURRENT_STAGE="network"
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

TIMEOUT_CMD=()
if command -v timeout >/dev/null 2>&1; then
  TIMEOUT_CMD=(timeout -k 30 1800)
elif command -v gtimeout >/dev/null 2>&1; then
  TIMEOUT_CMD=(gtimeout -k 30 1800)
fi

# 第1段: .env を読んで情報抽出のみ実施（ID/PWをLLMに渡さない）
CURRENT_STAGE="fetch"
if [ "${#TIMEOUT_CMD[@]}" -gt 0 ]; then
  "${TIMEOUT_CMD[@]}" node "$BASE_DIR/fetch_school.js" 3>&-
else
  node "$BASE_DIR/fetch_school.js" 3>&-
fi

# 第2段: 3状態判定・前処理・単一ターンAI・カレンダー同期（認証検査・3行生成は内部で完結）
CURRENT_STAGE="stage2"
if [ "${#TIMEOUT_CMD[@]}" -gt 0 ]; then
  REPO_DIR="$PWD" FORCE_SYNC="${FORCE_RUN:-0}" PYTHON_BIN="$PYTHON_BIN" LAST_3LINES_FILE="$LAST_3LINES_FILE" STAGE2_STATUS_FILE="$STAGE2_STATUS_FILE" \
    "${TIMEOUT_CMD[@]}" bash scripts/run_stage2_optimized.sh 3>&-
else
  REPO_DIR="$PWD" FORCE_SYNC="${FORCE_RUN:-0}" PYTHON_BIN="$PYTHON_BIN" LAST_3LINES_FILE="$LAST_3LINES_FILE" STAGE2_STATUS_FILE="$STAGE2_STATUS_FILE" \
    bash scripts/run_stage2_optimized.sh 3>&-
fi

CURRENT_STAGE="done"
echo "=== 実行完了: $(date '+%Y-%m-%d %H:%M:%S') ==="

# 3行サマリー専用ファイル（stderr混入なし）のみを FD 3 へ返す（latest.log の生出力は露出させない）
if [ -s "$LAST_3LINES_FILE" ]; then
  chmod 600 "$LAST_3LINES_FILE" 2>/dev/null || true
  head -n 3 "$LAST_3LINES_FILE" >&3
else
  echo "SUCCESS: 完了しましたが要約行が取得できませんでした（logs/latest.logを確認）" >&3
fi
