#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DATA_DIR="$REPO_DIR/data"
LOG_DIR="$REPO_DIR/logs"

if [ -z "${PYTHON_BIN:-}" ]; then
  if [ -x /opt/homebrew/bin/python3 ]; then
    PYTHON_BIN="/opt/homebrew/bin/python3"
  elif [ -x /usr/local/bin/python3 ]; then
    PYTHON_BIN="/usr/local/bin/python3"
  else
    PYTHON_BIN="$(command -v python3 || true)"
  fi
fi

echo "=== school-sync safe diagnostics (no PII / no secrets) ==="
echo "commit: $(git -C "$REPO_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)"
echo "perms:"
for p in "$REPO_DIR/.env" "$REPO_DIR/run_daily.sh" "$REPO_DIR/scripts/run_stage2_optimized.sh" "$DATA_DIR" "$LOG_DIR"; do
  if [ -e "$p" ]; then
    mode="$(stat -c '%a' "$p" 2>/dev/null || stat -f '%Lp' "$p" 2>/dev/null || echo '?')"
    echo "  $(basename "$p"): $mode"
  else
    echo "  $(basename "$p"): missing"
  fi
done

echo "tools:"
for cmd in node python3 agy gcalendar dbus-send gnome-keyring-daemon; do
  echo "  $cmd: $(command -v "$cmd" >/dev/null 2>&1 && echo yes || echo no)"
done
echo "  hatch_gws_cli: $([ -x /opt/hatch/bin/hatch_gws_cli ] && echo yes || echo no)"

"$PYTHON_BIN" - "$DATA_DIR" <<'PY'
import json, sys
from pathlib import Path

d = Path(sys.argv[1])
OCR_ALLOWED_KEYS = {
    "enabled", "candidates", "direct_text", "direct_pdf", "direct_cache_hits",
    "ocr_fallback", "processed", "cache_hits", "empty_results", "extracted",
    "avg_confidence", "failed", "warnings", "epipe_warnings",
    "skipped_limit", "skipped_size", "skipped_memory_limit",
}

def load(name):
    p = d / name
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        return {"_error": type(e).__name__}

raw = load("raw_scrape.json")
if isinstance(raw, dict):
    c = raw.get("classi") or {}
    l = raw.get("loilo") or {}
    secs = c.get("sections") or {}
    sec_err = sum(1 for v in secs.values() if isinstance(v, dict) and v.get("error"))
    print(f"raw_scrape: run_date={raw.get('run_date')} classi={c.get('status')} sec_total={len(secs)} sec_err={sec_err} loilo={l.get('status')} courses={len(l.get('visited_courses') or [])} subs={len(l.get('active_submissions') or [])}")
    ocr = l.get("ocr_stats")
    if isinstance(ocr, dict):
        safe_ocr = {
            k: v for k, v in ocr.items()
            if k in OCR_ALLOWED_KEYS and (v is None or isinstance(v, (bool, int, float)))
        }
        print("ocr_stats:", json.dumps(safe_ocr, ensure_ascii=False, sort_keys=True))
else:
    print("raw_scrape: none")

col = load("collected.json")
if isinstance(col, dict):
    print(f"collected: run_date={col.get('run_date')} ai_partial_failure={col.get('ai_partial_failure')} assignments={len(col.get('assignments') or [])} events={len(col.get('events') or [])} notices={len(col.get('notices') or [])}")

plan = load("sync_plan.json")
if isinstance(plan, dict):
    print("sync_plan:", json.dumps({"backend": plan.get("calendar_cli_backend"), "counts": plan.get("counts")}, ensure_ascii=False))

state = load("last_synced_state.json")
if isinstance(state, dict):
    print("last_synced_state:", json.dumps({"run_date": state.get("run_date"), "summary_date": state.get("summary_date"), "synced_at": state.get("synced_at")}, ensure_ascii=False))

pcache = load("parsed_items_cache.json")
if isinstance(pcache, dict) and "_error" not in pcache:
    p_entries = pcache.get("entries") if isinstance(pcache.get("entries"), dict) else {}
    p_failures = pcache.get("failures") if isinstance(pcache.get("failures"), dict) else {}
    print(f"parsed_cache: entries={len(p_entries)} failures={len(p_failures)}")
elif isinstance(pcache, dict):
    print(f"parsed_cache: error={pcache.get('_error')}")

ocache = load("ocr_cache.json")
if isinstance(ocache, dict) and "_error" not in ocache:
    print(f"ocr_cache: entries={len(ocache)}")
elif isinstance(ocache, dict):
    print(f"ocr_cache: error={ocache.get('_error')}")
PY

if [ -f "$LOG_DIR/latest.log" ]; then
  echo "latest_metrics:"
  METRICS_LINES="$({ grep -E '^METRICS:' "$LOG_DIR/latest.log" || true; } | tail -n 3)"
  if [ -n "$METRICS_LINES" ]; then
    printf '%s\n' "$METRICS_LINES"
  else
    echo "  (none)"
  fi
  echo "latest_error_lines_count: $(grep -ciE '^ERROR:' "$LOG_DIR/latest.log" || true)"
fi
if [ -d "$LOG_DIR" ]; then
  ERR_COUNT="$(find "$LOG_DIR" -maxdepth 1 -name 'error_*.log' 2>/dev/null | wc -l | tr -d ' ' || true)"
  ERR_COUNT="${ERR_COUNT:-0}"
else
  ERR_COUNT=0
fi
echo "error_log_files: ${ERR_COUNT}"
