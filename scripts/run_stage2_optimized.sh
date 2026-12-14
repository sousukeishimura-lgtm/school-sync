#!/usr/bin/env bash
set -euo pipefail

# 生成ファイルを常に権限 600 に固定
umask 077

REPO_DIR="${REPO_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
FORCE_SYNC="${FORCE_SYNC:-0}"
# Pipeline-internal AI is Hydrogen regardless of caller AGY_MODEL (Neon elsewhere).
AGY_MODEL="${PIPELINE_AGY_MODEL:-gemini-4-hydrogen-medium}"

PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || true)}"
if [ -x /usr/local/bin/python3 ]; then
  PYTHON_BIN="/usr/local/bin/python3"
fi
if [ -z "$PYTHON_BIN" ]; then
  echo "ERROR: python3 が見つかりません。" >&2
  exit 1
fi

cd "$REPO_DIR"

DATA_DIR="$REPO_DIR/data"
RAW_FILE="$DATA_DIR/raw_scrape.json"
LAST_STATE_FILE="$DATA_DIR/last_synced_state.json"
CONFIG_FILE="$REPO_DIR/config.json"
TIMETABLE_FILE="$REPO_DIR/docs/timetable-2026.md"
CACHE_FILE="$DATA_DIR/parsed_items_cache.json"
AI_INPUT_FILE="$DATA_DIR/ai_input.json"
AI_META_FILE="$DATA_DIR/ai_meta.json"
AI_OUTPUT_FILE="$DATA_DIR/ai_output.json"
COLLECTED_FILE="$DATA_DIR/collected.json"
EXISTING_EVENTS_FILE="$DATA_DIR/existing_events.json"
SYNC_PLAN_FILE="$DATA_DIR/sync_plan.json"
SYNC_COMMANDS_FILE="$DATA_DIR/sync_commands.sh"
PROMPT_FILE="$REPO_DIR/prompt.md"

mkdir -p "$DATA_DIR"
chmod 700 "$DATA_DIR"

TIMEOUT_ARR=()
if command -v timeout >/dev/null 2>&1; then
  TIMEOUT_ARR=(timeout -k 10 330)
elif command -v gtimeout >/dev/null 2>&1; then
  TIMEOUT_ARR=(gtimeout -k 10 330)
fi

ensure_keyring_unlocked() {
  if [ ! -f "$HOME/workspace/school-daily/ensure-keyring.sh" ]; then
    return 0
  fi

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

  local keyring_rc=0
  _run_ensure_keyring || keyring_rc=$?
  if [ "$keyring_rc" -ne 0 ]; then
    echo "ERROR: ensure-keyring.sh failed with exit code ${keyring_rc}" >&2
    return 1
  fi

  local keyring_ready=0
  local kr_try
  for kr_try in 1 2 3 4 5 6 7 8 9 10; do
    if _keyring_login_unlocked; then
      keyring_ready=1
      break
    fi
    if [ "$kr_try" -eq 4 ]; then
      _run_ensure_keyring || true
    fi
    sleep 1
  done
  if [ "$keyring_ready" -ne 1 ]; then
    echo "ERROR: gnome-keyring login collection not unlocked after recovery (daemon=$(command -v gnome-keyring-daemon >/dev/null 2>&1 && echo yes || echo no), dbus=${DBUS_SESSION_BUS_ADDRESS:+yes})" >&2
    return 1
  fi
  echo "INFO: keyring unlocked and ready" >&2
}

sync_calendar() {
  local should_record="${1:-1}"

  rm -f "$SYNC_PLAN_FILE" "$SYNC_COMMANDS_FILE" "$EXISTING_EVENTS_FILE"

  local window_json=""
  window_json="$("$PYTHON_BIN" "$REPO_DIR/sync_planner.py" --print-window)"
  local existing_cmd=""
  existing_cmd="$("$PYTHON_BIN" -c 'import json,sys; print(json.loads(sys.stdin.read()).get("existing_events_cmd", ""))' <<< "$window_json")"
  if [ -z "$existing_cmd" ]; then
    echo "ERROR: existing_events_cmd could not be resolved" >&2
    return 1
  fi

  bash -c "$existing_cmd"
  if [ ! -f "$EXISTING_EVENTS_FILE" ]; then
    echo "ERROR: existing_events.json was not generated" >&2
    return 1
  fi
  chmod 600 "$EXISTING_EVENTS_FILE"

  "$PYTHON_BIN" "$REPO_DIR/sync_planner.py"
  if [ ! -f "$SYNC_PLAN_FILE" ]; then
    echo "ERROR: sync_plan.json was not generated" >&2
    return 1
  fi
  chmod 600 "$SYNC_PLAN_FILE"

  if [ ! -f "$SYNC_COMMANDS_FILE" ]; then
    echo "ERROR: sync_commands.sh was not generated" >&2
    return 1
  fi
  chmod 600 "$SYNC_COMMANDS_FILE"
  bash "$SYNC_COMMANDS_FILE"

  if [ "$should_record" -eq 1 ]; then
    if ! "$PYTHON_BIN" "$REPO_DIR/sync_planner.py" --record-synced >/dev/null; then
      echo "WARN: --record-synced failed; next run will re-sync" >&2
    fi
  fi

  "$PYTHON_BIN" "$REPO_DIR/sync_planner.py" --print-3lines
}

# 1. 3状態判定 (noop / summary_only / needs_prepare)
CHK_ARGS=(
  check-state
  --raw "$RAW_FILE"
  --last-state "$LAST_STATE_FILE"
  --config "$CONFIG_FILE"
)
if [ "$FORCE_SYNC" -eq 1 ]; then
  CHK_ARGS+=(--force)
fi

STATE_JSON="$("$PYTHON_BIN" "$REPO_DIR/pre_processor.py" "${CHK_ARGS[@]}")"
STATE="$("$PYTHON_BIN" -c 'import json,sys; print(json.loads(sys.stdin.read()).get("state", "needs_prepare"))' <<< "$STATE_JSON")"

if [ "$STATE" = "noop" ]; then
  echo "METRICS: mode=noop items_total=0 items_bypassed=0 items_cached=0 items_sent_to_ai=0 ai_input_chars=0 ai_output_chars=0" >&2
  printf '取得: 変更なし / 新規登録: 0件 / 重複スキップ: 0件\n主な内容: 新規予定なし\n要確認: なし\n'
  exit 0
fi

if [ "$STATE" = "summary_only" ] && [ -f "$COLLECTED_FILE" ]; then
  echo "METRICS: mode=summary_only items_total=0 items_bypassed=0 items_cached=0 items_sent_to_ai=0 ai_input_chars=0 ai_output_chars=0" >&2
  "$PYTHON_BIN" "$REPO_DIR/pre_processor.py" refresh-summary --collected "$COLLECTED_FILE" >/dev/null
  sync_calendar 1
  exit 0
fi

# 2. prepare（構造化バイパス・アイテム単位キャッシュ判定）
PREP_ARGS=(
  prepare
  --raw "$RAW_FILE"
  --cache "$CACHE_FILE"
  --config "$CONFIG_FILE"
  --out-input "$AI_INPUT_FILE"
  --out-meta "$AI_META_FILE"
  --out-collected "$COLLECTED_FILE"
)
if [ -f "$TIMETABLE_FILE" ]; then
  PREP_ARGS+=(--timetable "$TIMETABLE_FILE")
fi

PREP_JSON="$("$PYTHON_BIN" "$REPO_DIR/pre_processor.py" "${PREP_ARGS[@]}")"
NEEDS_AI="$("$PYTHON_BIN" -c 'import json,sys; print(1 if json.loads(sys.stdin.read()).get("needs_ai") else 0)' <<< "$PREP_JSON")"
AI_INPUT_CHARS="$("$PYTHON_BIN" -c 'import json,sys; print(int(json.loads(sys.stdin.read()).get("ai_input_chars", 0)))' <<< "$PREP_JSON")"

if [ "$NEEDS_AI" -eq 0 ]; then
  sync_calendar 1
  exit 0
fi

# 3. AI 呼び出し（キーリング自己復旧 + 単一ターン JSON 変換）
KEYRING_OK=1
if ! ensure_keyring_unlocked; then
  echo "WARN: keyring unavailable; treating as AI failure (bypass items still sync)" >&2
  KEYRING_OK=0
fi

if [ ! -s "$PROMPT_FILE" ] || [ ! -s "$AI_INPUT_FILE" ]; then
  echo "ERROR: prompt.md or ai_input.json missing/empty" >&2
  exit 1
fi
COMBINED_PROMPT="$(printf '%s\n\n# 入力 JSON\n%s\n' "$(cat "$PROMPT_FILE")" "$(cat "$AI_INPUT_FILE")")"
rm -f "$AI_OUTPUT_FILE"

AI_FAILED=0
if [ "$KEYRING_OK" -eq 0 ]; then
  AI_FAILED=1
elif [ "${#TIMEOUT_ARR[@]}" -gt 0 ]; then
  if ! "${TIMEOUT_ARR[@]}" agy -p "$COMBINED_PROMPT" --print-timeout 300s --model "$AGY_MODEL" > "$AI_OUTPUT_FILE"; then
    AI_FAILED=1
  fi
else
  if ! agy -p "$COMBINED_PROMPT" --print-timeout 300s --model "$AGY_MODEL" > "$AI_OUTPUT_FILE"; then
    AI_FAILED=1
  fi
fi

if [ -f "$AI_OUTPUT_FILE" ]; then
  chmod 600 "$AI_OUTPUT_FILE"
fi
if [ ! -s "$AI_OUTPUT_FILE" ]; then
  AI_FAILED=1
fi

# 4. merge + カレンダー同期（失敗・部分失敗・バッチ上限超過時は --record-synced せず次回再試行）
if [ "$AI_FAILED" -eq 1 ]; then
  "$PYTHON_BIN" "$REPO_DIR/pre_processor.py" merge \
    --meta "$AI_META_FILE" \
    --ai-failed \
    --cache "$CACHE_FILE" \
    --config "$CONFIG_FILE" \
    --out-collected "$COLLECTED_FILE" \
    --ai-input-chars "$AI_INPUT_CHARS" >/dev/null
  sync_calendar 0
  exit 0
fi

MERGE_JSON="$("$PYTHON_BIN" "$REPO_DIR/pre_processor.py" merge \
  --meta "$AI_META_FILE" \
  --ai-output "$AI_OUTPUT_FILE" \
  --cache "$CACHE_FILE" \
  --config "$CONFIG_FILE" \
  --out-collected "$COLLECTED_FILE" \
  --ai-input-chars "$AI_INPUT_CHARS")"
AI_PARTIAL_FAILURE="$("$PYTHON_BIN" -c 'import json,sys; print(1 if json.loads(sys.stdin.read()).get("ai_partial_failure") else 0)' <<< "$MERGE_JSON")"

if [ "$AI_PARTIAL_FAILURE" -eq 1 ]; then
  sync_calendar 0
else
  sync_calendar 1
fi
