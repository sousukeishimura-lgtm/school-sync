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
  OLD_PID="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
  if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
    echo "BUSY: すでに別の収集処理が実行中です。"
    exit 0
  fi
  rm -rf "$LOCK_DIR"
  mkdir "$LOCK_DIR"
fi
echo "$$" > "$LOCK_DIR/pid"

# 呼び出し元の標準出力を FD 3 に退避し、以降の全出力を logs/latest.log へ隔離
exec 3>&1
exec > "$LATEST_LOG" 2>&1

on_exit() {
  local rc=$?
  rm -rf "$LOCK_DIR" 2>/dev/null || true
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

# timeout コマンドの互換吸収（Linux標準 timeout / macOS Homebrew gtimeout / なし）
TIMEOUT_ARR=()
if command -v timeout >/dev/null 2>&1; then
  TIMEOUT_ARR=(timeout 300)
elif command -v gtimeout >/dev/null 2>&1; then
  TIMEOUT_ARR=(gtimeout 300)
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
node "$BASE_DIR/fetch_school.js"

# 変更なし時（かつ両ソース正常時）は agy を呼ばず 0 トークンで完了
SKIPPED_UNCHANGED=0
if [ "$FORCE_RUN" -eq 0 ]; then
  if "$PYTHON_BIN" "$BASE_DIR/sync_planner.py" --check-unchanged; then
    SKIPPED_UNCHANGED=1
    echo "Unchanged scrape detected; skipping agy (0 tokens)."
    printf '%s\n' \
      "取得: 変更なし / 新規登録: 0件 / 重複スキップ: 0件" \
      "主な内容: 新規予定なし（前回と同一内容のためAI処理をスキップ）" \
      "要確認: なし"
  fi
fi

# 第2段: 抽出済みテキストのみを agy へ渡して整理・カレンダー登録
if [ "$SKIPPED_UNCHANGED" -eq 0 ]; then
  # Linux VM 入れ替え時の gnome-keyring / D-Bus 自己復旧（umask 077 下での apt-get/_apt 権限失敗と非同期アンロック待機を吸収）
  if [ -f "$HOME/workspace/school-daily/ensure-keyring.sh" ]; then
    _run_ensure_keyring() {
      local rc=0
      umask 022
      set +euo pipefail
      # shellcheck disable=SC1091
      source "$HOME/workspace/school-daily/ensure-keyring.sh"
      rc=$?
      set -euo pipefail
      umask 077
      return "$rc"
    }

    _keyring_login_unlocked() {
      command -v gnome-keyring-daemon >/dev/null 2>&1 || return 1
      command -v dbus-send >/dev/null 2>&1 || return 1
      [ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ] || return 1
      local locked_out=""
      locked_out="$(dbus-send --session --print-reply \
        --dest=org.freedesktop.secrets /org/freedesktop/secrets/collection/login \
        org.freedesktop.DBus.Properties.Get \
        string:org.freedesktop.Secret.Collection string:Locked 2>/dev/null || true)"
      case "$locked_out" in
        *"boolean false"*) return 0 ;;
        *) return 1 ;;
      esac
    }

    KEYRING_RC=0
    _run_ensure_keyring || KEYRING_RC=$?
    if [ "$KEYRING_RC" -ne 0 ]; then
      echo "ERROR: ensure-keyring.sh failed with exit code ${KEYRING_RC}"
      exit 1
    fi

    KEYRING_READY=0
    for _kr_try in 1 2 3 4 5 6 7 8 9 10; do
      if _keyring_login_unlocked; then
        KEYRING_READY=1
        break
      fi
      if [ "$_kr_try" -eq 4 ]; then
        _run_ensure_keyring || true
      fi
      sleep 1
    done
    if [ "$KEYRING_READY" -ne 1 ]; then
      echo "ERROR: gnome-keyring login collection not unlocked after recovery (daemon=$(command -v gnome-keyring-daemon >/dev/null 2>&1 && echo yes || echo no), dbus=${DBUS_SESSION_BUS_ADDRESS:+yes})"
      exit 1
    fi
    echo "INFO: keyring unlocked and ready"
  fi

  rm -f "$DATA_DIR/sync_plan.json" "$DATA_DIR/sync_commands.sh"
  PROMPT_BODY="$(cat "$BASE_DIR/prompt.md")"
  AGY_CMD_ARGS=(
    -p "$PROMPT_BODY"
    --print-timeout 300s
    --dangerously-skip-permissions
  )
  if [ -n "${AGY_MODEL:-}" ]; then
    AGY_CMD_ARGS+=(--model "$AGY_MODEL")
  fi

  if [ "${#TIMEOUT_ARR[@]}" -gt 0 ]; then
    "${TIMEOUT_ARR[@]}" agy "${AGY_CMD_ARGS[@]}"
  else
    agy "${AGY_CMD_ARGS[@]}"
  fi

  if grep -qiE 'needs authentication|no credentials found: run gcalendar auth login|"status":[[:space:]]*"not_connected"|insufficientPermissions' "$LATEST_LOG"; then
    echo "ERROR: Google Calendar auth required"
    exit 1
  fi

  if [ ! -f "$BASE_DIR/data/sync_plan.json" ]; then
    echo "ERROR: sync_plan.json was not generated"
    exit 1
  fi

  if grep -qiE 'violates the current security policy|(gcalendar|hatch_gws_cli).*(failed|error|denied)' "$LATEST_LOG"; then
    echo "ERROR: Google Calendar mutation error detected in log"
    exit 1
  fi

  "$PYTHON_BIN" "$BASE_DIR/sync_planner.py" --record-synced >/dev/null 2>&1 || true
  "$PYTHON_BIN" "$BASE_DIR/sync_planner.py" --print-3lines
fi

echo "=== 実行完了: $(date '+%Y-%m-%d %H:%M:%S') ==="

# 空行・コードフェンス・完了時刻行を除いた実質末尾3行だけを FD 3（Muse側標準出力）へ返す
RESULT="$(grep -vE '^[[:space:]]*$|^```|^=== 実行完了:' "$LATEST_LOG" | tail -n 3 || true)"
if [ -n "$RESULT" ]; then
  printf '%s\n' "$RESULT" >&3
else
  echo "SUCCESS: 完了しましたが要約行が取得できませんでした（logs/latest.logを確認）" >&3
fi
