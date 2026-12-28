#!/usr/bin/env python3
"""Deterministic Google Calendar sync planner for Classi & LoiLoNote data.

Features:
  - Single-source-of-truth sync window (--print-window + strict window clamping)
  - Evening rollover (runs at/after evening_rollover_hour target next morning's summary)
  - Stable ID hierarchy: external_id -> canonical URL ID -> NFKC-normalized hash
  - Same-day fuzzy title deduplication guard for ID-less items
  - Safe all-day rescheduling (create + delete) respecting gcalendar update constraints
  - Partial-failure protection (never deletes unrelated/failed-source events)
  - Run summary generator detecting Classi, LoiLoNote, and gcalendar auth errors
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import difflib
import hashlib
import json
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent
SYNC_ID_RE = re.compile(r"^\[school-sync-id:\s*([^\]]+)\]\s*$", re.MULTILINE)
SYNC_HASH_RE = re.compile(r"^\[school-sync-hash:\s*([^\]]+)\]\s*$", re.MULTILINE)
DATE_YYYYMMDD_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
TITLE_PREFIX_RE = re.compile(r"^(?:\[[^\]]+\]|【[^】]+】)\s*")
KNOWN_TAG_RE = re.compile(
    r"(?:\[(?:学校情報|行事|テスト|持ち物|時間割変更|補習|提出済|告知・\d+日前|遅れ|Classi課題|ロイロ課題|学校課題|Classi|OCR要確認)\]|"
    r"【(?:学校情報|行事|テスト|持ち物|時間割変更|補習|提出済|告知・\d+日前|遅れ|Classi課題|ロイロ課題|学校課題|Classi|OCR要確認)】)\s*",
    re.IGNORECASE,
)
NOTICE_TAG_RE = re.compile(r"(?:\[告知(?:[・\-\s][^\]]+)?\]|【告知(?:[・\-\s][^】]+)?】)")
OVERDUE_TAG_RE = re.compile(r"(?:\[遅れ(?:[・\-\s][^\]]+)?\]|【遅れ(?:[・\-\s][^】]+)?】)")
DUE_SUFFIX_RE = re.compile(r"\s*[（(]\d{4}-\d{2}-\d{2}締切[）)]\s*$")
FUZZY_NOISE_RE = re.compile(r"[\s\-_/・、。,.!！?？:：;；()（）「」『』【】\[\]の]+")
HEX_HASH_RE = re.compile(r"^[0-9a-f]{12}$")
# 裸の \b401\b を廃止し、「401教室」等による誤認証中断を防止
AUTH_ERROR_RE = re.compile(
    r"needs authentication|no credentials found|\"status\"\s*:\s*\"not_connected\"|"
    r"not_connected|insufficientPermissions|invalid_grant|unauthenticated|"
    r"(?:http\s+401|status(?:\s+code)?[:=\s]+401|\"code\"\s*:\s*401|\b401\s+unauthorized\b)|"
    r"\b403\b.*(?:forbidden|permission|auth)",
    re.IGNORECASE,
)
RETRYABLE_ERROR_RE = re.compile(
    r"\b(?:429|500|502|503|504)\b|rate[ -]?limit|too many requests|"
    r"quota exceeded|temporarily unavailable|backendError|internalError",
    re.IGNORECASE,
)
NOT_FOUND_RE = re.compile(
    r"\b(?:404|410)\b|not found|notFound|resource has been deleted|gone",
    re.IGNORECASE,
)


def _atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".tmp", dir=str(path.parent))
    try:
        os.chmod(tmp_name, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, mode)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

VOLATILE_QUERY_KEYS = {
    "token",
    "auth",
    "session",
    "sid",
    "ts",
    "timestamp",
    "t",
    "_",
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "backto",
    "redirect",
    "state",
    "nonce",
}

JST = dt.timezone(dt.timedelta(hours=9))
HATCH_GWS_CLI = "/opt/hatch/bin/hatch_gws_cli"


def _resolve_calendar_backend(env: Optional[Dict[str, str]] = None) -> str:
    src = os.environ if env is None else env
    explicit = str(src.get("CALENDAR_CLI_BACKEND") or "").strip().lower()
    if explicit in ("gcalendar", "hatch_gws_cli"):
        return explicit
    if shutil.which("gcalendar"):
        return "gcalendar"
    if os.path.exists(HATCH_GWS_CLI) or shutil.which("hatch_gws_cli"):
        return "hatch_gws_cli"
    return "gcalendar"


def _hatch_gws_cli_bin() -> str:
    return HATCH_GWS_CLI if os.path.exists(HATCH_GWS_CLI) else (shutil.which("hatch_gws_cli") or HATCH_GWS_CLI)


def _build_existing_events_argv(
    cal_id: str, time_min: str, time_max: str, backend: str, *, use_managed_filter: bool = False
) -> List[str]:
    if backend == "hatch_gws_cli":
        params: Dict[str, Any] = {
            "calendarId": cal_id,
            "timeMin": time_min,
            "timeMax": time_max,
            "singleEvents": True,
            "orderBy": "startTime",
            "maxResults": 2500,
            "fields": "nextPageToken,items(id,summary,description,start,end,colorId,eventType,status)",
        }
        if use_managed_filter:
            params["privateExtendedProperty"] = "schoolSyncManaged=1"
        return [
            _hatch_gws_cli_bin(),
            "calendar",
            "events",
            "list",
            "--params",
            json.dumps(params, ensure_ascii=False, separators=(",", ":")),
        ]
    return [
        "gcalendar",
        "readonly",
        "events",
        "--cal",
        cal_id,
        "--start",
        time_min,
        "--end",
        time_max,
        "--max",
        "2500",
        "--json",
    ]


def _build_existing_events_cmd(cal_id: str, time_min: str, time_max: str, backend: str) -> str:
    argv = _build_existing_events_argv(cal_id, time_min, time_max, backend)
    return f"{shlex.join(argv)} > data/existing_events.json"


def _extract_existing_events(parsed: Any) -> List[Dict[str, Any]]:
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        if parsed.get("status") == "not_connected" or parsed.get("error"):
            raise RuntimeError(
                f"calendar CLI auth/API error in existing_events.json: status={parsed.get('status')} error={parsed.get('error')}"
            )
        if isinstance(parsed.get("items"), list):
            if parsed.get("nextPageToken"):
                raise RuntimeError(
                    "existing_events.json truncated (nextPageToken present); aborting sync to prevent duplicates"
                )
            return parsed["items"]
    raise ValueError("existing_events.json must contain a JSON array or an object with 'items' array")


def _resolve_calendar_id(config: Dict[str, Any]) -> str:
    env_cal = os.environ.get("CALENDAR_ID", "").strip()
    if env_cal:
        return env_cal
    cfg_cal = str(config.get("calendar_id") or "").strip()
    return cfg_cal or "primary"


def _norm_text(value: Optional[str]) -> str:
    if not value:
        return ""
    nfkc = unicodedata.normalize("NFKC", str(value))
    return re.sub(r"\s+", " ", nfkc.strip())


# 表示用は NFKC をかけず、比較・ハッシュ用のみ NFKC を使う
def _norm_display(value: Optional[str]) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", str(value).strip())


def _cfg_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _cfg_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _cfg_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no", ""):
            return False
    return default


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def _strip_title_prefix_tags(title: Optional[str]) -> str:
    text = _norm_text(title)
    while True:
        stripped = TITLE_PREFIX_RE.sub("", text, count=1)
        if stripped == text:
            break
        text = stripped.strip()
    text = KNOWN_TAG_RE.sub("", text).strip()
    return DUE_SUFFIX_RE.sub("", text).strip()


def _source_family(source: Optional[str]) -> str:
    s = _norm_text(source).lower()
    if "classi" in s:
        return "classi"
    if "loilo" in s or "ロイロ" in s:
        return "loilo"
    return s or "school"


def _extract_start_hhmm_jst(start_val: Optional[str], all_day: bool) -> Optional[Tuple[int, int]]:
    if all_day or not start_val:
        return None
    parsed = _parse_datetime_jst(start_val)
    if parsed is None:
        return None
    return parsed.hour, parsed.minute


def _split_subject_and_body_for_fuzzy(title: Optional[str]) -> Tuple[str, str, str]:
    text = _strip_title_prefix_tags(title).lower()
    parts = [p.strip() for p in re.split(r"[:：]", text) if p.strip()]
    if len(parts) >= 2:
        dedup_parts: List[str] = []
        for p in parts:
            if not dedup_parts or FUZZY_NOISE_RE.sub("", p) != FUZZY_NOISE_RE.sub("", dedup_parts[-1]):
                dedup_parts.append(p)
        if len(dedup_parts) >= 2:
            subj = FUZZY_NOISE_RE.sub("", dedup_parts[0])
            body = FUZZY_NOISE_RE.sub("", "".join(dedup_parts[1:]))
            return subj + body, subj, body
        full = FUZZY_NOISE_RE.sub("", dedup_parts[0])
        return full, "", full
    full = FUZZY_NOISE_RE.sub("", text)
    return full, "", full


def _normalize_for_fuzzy(title: Optional[str]) -> str:
    full, _, _ = _split_subject_and_body_for_fuzzy(title)
    return full


def _subjects_conflict(a: str, b: str) -> bool:
    if not a or not b or a == b:
        return False
    return re.sub(r"科$", "", a) != re.sub(r"科$", "", b)


def _strip_redundant_assignment_prefix(title: str, subject: str) -> str:
    out = _norm_text(title)
    out = re.sub(r"^(?:\[(?:提出済|遅れ|Classi課題|ロイロ課題|学校課題|Classi)\]\s*)+", "", out).strip()
    subj = _norm_text(subject)
    if out and subj:
        escaped = re.escape(subj)
        pattern = re.compile(rf"^{escaped}\s*(?:[:：/／\-－—]\s*|\s+)")
        while True:
            nxt = pattern.sub("", out, count=1).strip()
            if not nxt or nxt == out:
                break
            out = nxt
    return out or _norm_text(title)


def _extract_external_id_from_existing(ev: Dict[str, Any], sync_id: str) -> str:
    raw_ext = _norm_text(ev.get("external_id"))
    if raw_ext:
        return _slug_id(raw_ext)
    parts = sync_id.split(":", 2)
    if len(parts) == 3:
        kind = parts[1]
        tail = parts[2]
        if kind == "event" and len(tail) > 11 and DATE_YYYYMMDD_RE.match(tail[-10:]) and tail[-11] == ":":
            tail = tail[:-11]
        if tail and not tail.startswith("url-") and not HEX_HASH_RE.match(tail):
            return tail
    return ""


def _slug_id(value: str) -> str:
    raw = _norm_text(value)
    cleaned = re.sub(r"[^a-zA-Z0-9._:-]+", "-", raw).strip("-")
    if cleaned == raw and len(cleaned) <= 80:
        return cleaned or "item"
    # Slugification lost information (non-ASCII, separators, truncation):
    # append a short hash of the original so distinct IDs cannot collide.
    suffix = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    base = cleaned[:71].strip("-") or "item"
    return f"{base}-{suffix}"


def _stable_hash(*parts: str, length: int = 12) -> str:
    joined = "|".join(_norm_text(p).lower() for p in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:length]


def _parse_date(date_str: Optional[str]) -> Optional[dt.date]:
    if not date_str:
        return None
    raw = str(date_str).strip()
    m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[T ].*)?$", raw)
    if not m:
        return None
    try:
        parsed = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    if not (2000 <= parsed.year <= 2100):
        return None
    return parsed


def _parse_datetime_jst(iso_str: Optional[str]) -> Optional[dt.datetime]:
    if not iso_str:
        return None
    raw = str(iso_str).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=JST)
    return parsed.astimezone(JST)


def _parse_hhmm(time_str: Optional[str]) -> Optional[Tuple[int, int]]:
    if not time_str:
        return None
    m = re.match(r"^(\d{1,2}):(\d{2})(?::\d{2})?$", str(time_str).strip())
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour == 24 and minute == 0:
        return 23, 59
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour, minute
    return None


def _fmt_rfc3339(date_val: dt.date, hour: int, minute: int, tz: dt.timezone = JST) -> str:
    return dt.datetime(date_val.year, date_val.month, date_val.day, hour, minute, 0, tzinfo=tz).isoformat()


def compute_sync_window(config: Dict[str, Any], now_jst: Optional[dt.datetime] = None) -> Dict[str, Any]:
    now = (
        now_jst.astimezone(JST)
        if now_jst and now_jst.tzinfo
        else (now_jst.replace(tzinfo=JST) if now_jst else dt.datetime.now(JST))
    )
    today = now.date()
    past_days = min(365, max(0, _cfg_int(config.get("sync_window_past_days", 14), 14)))
    future_days = min(730, max(1, _cfg_int(config.get("sync_window_future_days", 90), 90)))

    start_date = today - dt.timedelta(days=max(0, past_days))
    end_date = today + dt.timedelta(days=max(1, future_days))

    ms_cfg = _as_dict(config.get("morning_summary"))
    rollover_hour = min(23, max(0, _cfg_int(ms_cfg.get("evening_rollover_hour", config.get("evening_rollover_hour", 18)), 18)))
    summary_date = today + dt.timedelta(days=1) if now.hour >= rollover_hour else today

    cal_id = _resolve_calendar_id(config)
    time_min = f"{start_date.isoformat()}T00:00:00+09:00"
    time_max = f"{(end_date + dt.timedelta(days=1)).isoformat()}T23:59:59+09:00"
    backend = _resolve_calendar_backend()

    return {
        "calendar_id": cal_id,
        "calendar_cli_backend": backend,
        "existing_events_cmd": _build_existing_events_cmd(cal_id, time_min, time_max, backend),
        "existing_events_argv": _build_existing_events_argv(cal_id, time_min, time_max, backend),
        "now_jst": now.isoformat(),
        "run_date": today.isoformat(),
        "summary_date": summary_date.isoformat(),
        "window_start_date": start_date.isoformat(),
        "window_end_date": end_date.isoformat(),
        "time_min": time_min,
        "time_max": time_max,
    }


def extract_url_stable_id(url: Optional[str]) -> Optional[str]:
    """Derive a stable identifier from a Classi / LoiLoNote URL, ignoring volatile query params."""
    if not url:
        return None
    raw = _norm_text(url)
    if not raw.startswith(("http://", "https://")):
        return None
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").lower()
    path = parsed.path.rstrip("/")
    if not host or not path or path in ("/", "/login", "/home", "/top"):
        return None
    stable_params: List[Tuple[str, str]] = []
    for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False):
        if k.lower() in VOLATILE_QUERY_KEYS:
            continue
        stable_params.append((k, v))
    stable_params.sort()
    canonical = f"{host}{path}"
    if stable_params:
        canonical += "?" + urllib.parse.urlencode(stable_params)
    if len(path.strip("/").split("/")) < 2 and not stable_params and not re.search(r"\d", path):
        return None
    return "url-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def extract_sync_meta(description: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if not description or not isinstance(description, str):
        return None, None
    id_match = SYNC_ID_RE.search(description)
    hash_match = SYNC_HASH_RE.search(description)
    sync_id = id_match.group(1).strip() if id_match else None
    sync_hash = hash_match.group(1).strip() if hash_match else None
    return sync_id, sync_hash


def _compute_payload_hash(
    summary: str,
    body_without_hash: str,
    all_day: bool,
    start: str,
    end: str,
    color_id: Optional[str],
) -> str:
    canonical = json.dumps(
        {
            "summary": summary,
            "body": body_without_hash,
            "all_day": all_day,
            "start": start,
            "end": end,
            "color_id": color_id or "",
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def _make_desired_event(
    *,
    sync_id: str,
    summary: str,
    body_lines: List[str],
    all_day: bool,
    start: str,
    end: str,
    color_id: Optional[str],
    has_stable_id: bool = True,
    source: str = "school",
    kind: str = "event",
    target_date: Optional[str] = None,
    external_id: str = "",
) -> Dict[str, Any]:
    clean_lines = [line.rstrip() for line in body_lines if line is not None]
    base_body = "\n".join(clean_lines).strip()
    footer_id = f"[school-sync-id: {sync_id}]"
    body_for_hash = f"{base_body}\n\n{footer_id}" if base_body else footer_id
    sync_hash = _compute_payload_hash(summary, body_for_hash, all_day, start, end, color_id)
    description = f"{body_for_hash}\n[school-sync-hash: {sync_hash}]"
    return {
        "sync_id": sync_id,
        "sync_hash": sync_hash,
        "summary": summary,
        "description": description,
        "all_day": all_day,
        "start": start,
        "end": end,
        "color_id": color_id,
        "has_stable_id": has_stable_id,
        "source": source,
        "kind": kind,
        "target_date": target_date,
        "external_id": external_id,
        "_body_lines": clean_lines,
    }


def _rebind_sync_id(ev: Dict[str, Any], new_sync_id: str, *, has_stable_id: bool = True) -> Dict[str, Any]:
    return _make_desired_event(
        sync_id=new_sync_id,
        summary=ev["summary"],
        body_lines=ev["_body_lines"],
        all_day=ev["all_day"],
        start=ev["start"],
        end=ev["end"],
        color_id=ev["color_id"],
        has_stable_id=has_stable_id,
        source=ev["source"],
        kind=ev["kind"],
        target_date=ev["target_date"],
        external_id=ev.get("external_id", ""),
    )


def _index_existing_events(existing_events: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    indexed: Dict[str, Dict[str, Any]] = {}
    for ev in existing_events:
        if not isinstance(ev, dict):
            continue
        if ev.get("eventType") == "birthday" or ev.get("status") == "cancelled":
            continue
        sync_id, sync_hash = extract_sync_meta(ev.get("description"))
        if not sync_id:
            continue
        start_obj = _as_dict(ev.get("start"))
        end_obj = _as_dict(ev.get("end"))
        is_all_day = "date" in start_obj and "dateTime" not in start_obj
        start_val = start_obj.get("date") if is_all_day else start_obj.get("dateTime")
        end_val = end_obj.get("date") if is_all_day else end_obj.get("dateTime")
        if is_all_day:
            event_date = start_val[:10] if isinstance(start_val, str) and len(start_val) >= 10 else None
        else:
            parsed_start = _parse_datetime_jst(start_val)
            event_date = (
                parsed_start.date().isoformat()
                if parsed_start is not None
                else (start_val[:10] if isinstance(start_val, str) and len(start_val) >= 10 else None)
            )
        parts = sync_id.split(":", 2)
        fuzzy_parts = _split_subject_and_body_for_fuzzy(ev.get("summary"))
        entry = {
            "event_id": ev.get("id"),
            "sync_id": sync_id,
            "sync_hash": sync_hash,
            "source": parts[0] if len(parts) >= 2 else "",
            "kind": parts[1] if len(parts) >= 2 else "",
            "all_day": is_all_day,
            "start": start_val,
            "end": end_val,
            "date": event_date,
            "parsed_date": _parse_date(event_date),
            "summary": ev.get("summary") or "",
            "is_notice_tag": bool(NOTICE_TAG_RE.search(_norm_text(ev.get("summary")))),
            "is_overdue_tag": bool(OVERDUE_TAG_RE.search(_norm_text(ev.get("summary")))),
            "color_id": str(ev.get("colorId") or ""),
            "has_color_id": "colorId" in ev,
            "external_id": _extract_external_id_from_existing(ev, sync_id),
            "fuzzy_title": _normalize_for_fuzzy(ev.get("summary")),
            "fuzzy_parts": fuzzy_parts,
            "numbers": re.findall(r"\d+", fuzzy_parts[0]),
            "start_hhmm": _extract_start_hhmm_jst(start_val, is_all_day),
            "_extra_entries": [],
        }
        if sync_id in indexed:
            cur = indexed[sync_id]
            if entry["event_id"] and not cur.get("event_id"):
                entry["_extra_entries"] = cur.get("_extra_entries", [])
                indexed[sync_id] = entry
            elif entry["event_id"]:
                cur["_extra_entries"].append(entry)
        else:
            indexed[sync_id] = entry
    return indexed


def _existing_matches_desired(cur: Dict[str, Any], ev: Dict[str, Any]) -> bool:
    """Verify payload hash and actual calendar start/end/summary/color match."""
    if cur.get("sync_hash") != ev.get("sync_hash"):
        return False
    if bool(cur.get("all_day")) != bool(ev.get("all_day")):
        return False
    if (cur.get("summary") or "") != (ev.get("summary") or ""):
        return False
    if cur.get("has_color_id") and ev.get("color_id") and str(cur.get("color_id") or "") != str(ev["color_id"]):
        return False
    if ev.get("all_day"):
        return cur.get("start") == ev.get("start") and cur.get("end") == ev.get("end")

    cur_s = _parse_datetime_jst(cur.get("start"))
    ev_s = _parse_datetime_jst(ev.get("start"))
    cur_e = _parse_datetime_jst(cur.get("end"))
    ev_e = _parse_datetime_jst(ev.get("end"))
    if cur_s and ev_s and cur_e and ev_e:
        return cur_s == ev_s and cur_e == ev_e
    return cur.get("start") == ev.get("start") and cur.get("end") == ev.get("end")


def _find_external_id_existing_match(
    desired_ev: Dict[str, Any],
    existing_map: Dict[str, Dict[str, Any]],
    claimed_sync_ids: set[str],
) -> Optional[str]:
    """Match an item by external_id first, independent of title variations."""
    ext_id = desired_ev.get("external_id") or ""
    if not ext_id:
        return None
    desired_kind = desired_ev.get("kind")
    desired_date = desired_ev.get("target_date") or ""
    fallback_sid: Optional[str] = None
    for sid, ex in existing_map.items():
        if sid in claimed_sync_ids:
            continue
        if ex.get("kind") != desired_kind:
            continue
        if ex.get("external_id") != ext_id:
            continue
        if desired_kind == "event" and desired_date and ex.get("date") != desired_date:
            continue
        if ex.get("source") == desired_ev.get("source"):
            return sid
        if fallback_sid is None:
            fallback_sid = sid
    return fallback_sid


def _is_hash_sync_id(sync_id: str) -> bool:
    parts = sync_id.split(":", 2)
    if len(parts) != 3:
        return False
    return bool(HEX_HASH_RE.match(parts[2]))


def _norm_reconcile_text(value: Any) -> str:
    return re.sub(r"\s+", "", _norm_text(value)).lower()


def _norm_reconcile_title(title: Any, subject: Any) -> str:
    cleaned = _strip_redundant_assignment_prefix(_norm_text(title), _norm_text(subject))
    cleaned = re.sub(r"^(?:\[(?:提出済|遅れ|Classi課題|ロイロ課題|学校課題|Classi|OCR要確認)\]\s*)+", "", cleaned).strip()
    cleaned = _strip_redundant_assignment_prefix(cleaned, _norm_text(subject))
    return _norm_reconcile_text(cleaned)


def _is_sync_id_muted(sid: str, muted_sync_ids: set[str], ext_slug: str = "") -> bool:
    if not muted_sync_ids:
        return False
    if sid and sid in muted_sync_ids:
        return True
    if ext_slug and ext_slug in muted_sync_ids:
        return True
    if sid:
        parts = sid.split(":", 2)
        if len(parts) == 3:
            src, kind, tail = parts
            if tail and tail in muted_sync_ids:
                return True
            if kind == "assignment" and f"{src}:assignment-overdue:{tail}" in muted_sync_ids:
                return True
            if kind == "assignment-overdue" and f"{src}:assignment:{tail}" in muted_sync_ids:
                return True
            if ext_slug and (
                f"{src}:assignment:{ext_slug}" in muted_sync_ids
                or f"{src}:assignment-overdue:{ext_slug}" in muted_sync_ids
            ):
                return True
    return False


def _reconcile_timeline_assignments(assignments: List[Any]) -> List[Dict[str, Any]]:
    """Reconcile loilo_timeline assignments against loilo_submission boxes by (subject, due_date)."""
    submission_groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for item in assignments:
        if not isinstance(item, dict):
            continue
        raw_src = _norm_text(item.get("source")).lower()
        due_obj = _parse_date(item.get("due_date"))
        if raw_src != "loilo_submission" or not due_obj:
            continue
        if "submission_verified" in item and not _cfg_bool(item.get("submission_verified")):
            continue
        subj_key = _norm_reconcile_text(item.get("subject"))
        submission_groups.setdefault((subj_key, due_obj.isoformat()), []).append(item)

    out: List[Dict[str, Any]] = []
    for item in assignments:
        if not isinstance(item, dict):
            continue
        raw_src = _norm_text(item.get("source")).lower()
        if raw_src != "loilo_timeline":
            out.append(item)
            continue
        updated = dict(item)
        due_obj = _parse_date(updated.get("due_date"))
        subj_key = _norm_reconcile_text(updated.get("subject"))
        candidates = submission_groups.get((subj_key, due_obj.isoformat()), []) if due_obj else []
        matched: List[Dict[str, Any]] = []
        if candidates:
            tl_norm = _norm_reconcile_title(updated.get("title"), updated.get("subject"))
            tl_nums = set(re.findall(r"\d+", tl_norm))
            for box in candidates:
                box_norm = _norm_reconcile_title(box.get("title"), box.get("subject"))
                box_nums = set(re.findall(r"\d+", box_norm))
                if (box_nums and tl_nums and (box_nums.issubset(tl_nums) or tl_nums.issubset(box_nums))) or (
                    len(box_norm) >= 3 and len(tl_norm) >= 3 and (box_norm in tl_norm or tl_norm in box_norm)
                ):
                    matched.append(box)
        if matched:
            all_submitted = all(_cfg_bool(b.get("submitted", False)) for b in matched)
            updated["submission_verified"] = True
            if all_submitted:
                updated["submitted"] = True
            else:
                unsubmitted_boxes = [b for b in matched if not _cfg_bool(b.get("submitted", False))]
                if unsubmitted_boxes and all(_norm_text(b.get("external_id")) for b in unsubmitted_boxes):
                    updated["reconciled_external_ids"] = list(
                        dict.fromkeys(_norm_text(b.get("external_id")) for b in unsubmitted_boxes)
                    )
        elif candidates or "submission_verified" not in updated:
            updated["submission_verified"] = False
        out.append(updated)
    return out


def _find_fuzzy_desired_match_index(
    ev_obj: Dict[str, Any],
    desired: List[Dict[str, Any]],
    threshold: float,
) -> Optional[int]:
    """Find an already-claimed desired event that is a fuzzy duplicate of ev_obj on the same date."""
    cand_summary = ev_obj.get("summary") or ""
    cand_norm, cand_subj, cand_body = _split_subject_and_body_for_fuzzy(cand_summary)
    cand_date = ev_obj.get("target_date") or ""
    if not cand_norm or not cand_date:
        return None

    desired_kind = ev_obj.get("kind")
    desired_family = _source_family(ev_obj.get("source"))
    cand_is_notice_tag = bool(NOTICE_TAG_RE.search(_norm_text(cand_summary)))
    cand_is_overdue_tag = bool(OVERDUE_TAG_RE.search(_norm_text(cand_summary)))
    cand_all_day = bool(ev_obj.get("all_day"))
    cand_time = _extract_start_hhmm_jst(ev_obj.get("start"), cand_all_day)
    cand_numbers = re.findall(r"\d+", cand_norm)
    cand_ext = ev_obj.get("external_id") or ""
    cand_due = _extract_due_suffix(cand_summary) if desired_kind == "assignment-overdue" else ""

    best_idx: Optional[int] = None
    best_score = 0.0
    for idx, d in enumerate(desired):
        if d.get("kind") != desired_kind:
            continue
        if desired_kind != "event" and _source_family(d.get("source")) != desired_family:
            continue
        if (d.get("target_date") or "") != cand_date:
            continue
        d_ext = d.get("external_id") or ""
        if cand_ext and d_ext and cand_ext != d_ext:
            continue
        d_summary = d.get("summary") or ""
        if cand_due:
            d_due = _extract_due_suffix(d_summary)
            if d_due and cand_due != d_due:
                continue
        if bool(NOTICE_TAG_RE.search(_norm_text(d_summary))) != cand_is_notice_tag:
            continue
        if bool(OVERDUE_TAG_RE.search(_norm_text(d_summary))) != cand_is_overdue_tag:
            continue
        d_all_day = bool(d.get("all_day"))
        d_time = _extract_start_hhmm_jst(d.get("start"), d_all_day)
        if cand_all_day != d_all_day:
            continue
        if not cand_all_day and cand_time is not None and d_time is not None and cand_time != d_time:
            continue
        d_norm, d_subj, d_body = _split_subject_and_body_for_fuzzy(d_summary)
        if not d_norm:
            continue
        if _subjects_conflict(cand_subj, d_subj):
            continue
        if cand_numbers != re.findall(r"\d+", d_norm):
            continue
        score = _fuzzy_pair_score(cand_norm, d_norm)
        if (bool(cand_subj) != bool(d_subj)) or (cand_subj and d_subj and cand_subj == d_subj):
            score = max(score, _fuzzy_pair_score(cand_body, d_body))
        if score >= threshold and score > best_score:
            best_score = score
            best_idx = idx
    return best_idx


def _is_compatible_url_match(
    cur_ex: Dict[str, Any],
    desired_ev: Dict[str, Any],
    threshold: float,
) -> bool:
    """Guard container-URL sync_ids (url-*) from hijacking a different item from the same post."""
    desired_kind = desired_ev.get("kind")
    if desired_kind == "event":
        cand_time = _extract_start_hhmm_jst(desired_ev.get("start"), bool(desired_ev.get("all_day")))
        ex_time = (
            cur_ex["start_hhmm"]
            if "start_hhmm" in cur_ex
            else _extract_start_hhmm_jst(cur_ex.get("start"), bool(cur_ex.get("all_day")))
        )
        if cand_time is not None and ex_time is not None and cand_time != ex_time:
            return False
    cand_summary = desired_ev.get("summary") or ""
    ex_summary = cur_ex.get("summary") or ""
    cand_norm, cand_subj, cand_body = _split_subject_and_body_for_fuzzy(cand_summary)
    ex_norm, ex_subj, ex_body = cur_ex.get("fuzzy_parts") or _split_subject_and_body_for_fuzzy(ex_summary)
    if not cand_norm or not ex_norm:
        return True
    if cand_norm == ex_norm:
        return True
    cand_numbers = re.findall(r"\d+", cand_norm)
    ex_numbers = cur_ex["numbers"] if "numbers" in cur_ex else re.findall(r"\d+", ex_norm)
    if cand_numbers != ex_numbers:
        return False
    if desired_kind == "assignment-overdue":
        max_day_delta = 14
    elif desired_kind in ("assignment", "assignment-notice"):
        max_day_delta = 1
    else:
        max_day_delta = 0
    cand_date = _parse_date(desired_ev.get("target_date"))
    ex_date = cur_ex["parsed_date"] if "parsed_date" in cur_ex else _parse_date(cur_ex.get("date"))
    if cand_date and ex_date and abs((ex_date - cand_date).days) > max_day_delta:
        return False
    if cand_subj and ex_subj and cand_subj != ex_subj:
        return False
    score = _fuzzy_pair_score(cand_norm, ex_norm)
    if (bool(cand_subj) != bool(ex_subj)) or (cand_subj and ex_subj and cand_subj == ex_subj):
        score = max(score, _fuzzy_pair_score(cand_body, ex_body))
    return score >= threshold


def _extract_due_suffix(summary: Optional[str]) -> str:
    m = DUE_SUFFIX_RE.search(_norm_text(summary))
    return m.group(0).strip() if m else ""


def _is_exact_slot_match(cur_ex: Dict[str, Any], ev_obj: Dict[str, Any]) -> bool:
    """Return True when cur_ex occupies the same calendar slot (date/all-day/start-time/due-tag) as ev_obj."""
    kind = ev_obj.get("kind")
    if kind == "event":
        cand_all_day = bool(ev_obj.get("all_day"))
        ex_all_day = bool(cur_ex.get("all_day"))
        if cand_all_day != ex_all_day:
            return False
        cand_date = ev_obj.get("target_date")
        ex_date = cur_ex.get("date")
        if cand_date and ex_date and cand_date != ex_date:
            return False
        if not cand_all_day:
            cand_time = _extract_start_hhmm_jst(ev_obj.get("start"), False)
            ex_time = (
                cur_ex["start_hhmm"]
                if "start_hhmm" in cur_ex
                else _extract_start_hhmm_jst(cur_ex.get("start"), False)
            )
            if cand_time is not None and ex_time is not None and cand_time != ex_time:
                return False
        return True
    if kind in ("assignment", "assignment-notice"):
        cand_date = ev_obj.get("target_date")
        ex_date = cur_ex.get("date")
        return bool(cand_date and ex_date and cand_date == ex_date)
    if kind == "assignment-overdue":
        cand_due = _extract_due_suffix(ev_obj.get("summary"))
        ex_due = _extract_due_suffix(cur_ex.get("summary"))
        if cand_due and ex_due:
            return cand_due == ex_due
        return True
    return True


def _select_best_existing_candidate(
    candidates: List[str],
    ev_obj: Dict[str, Any],
    existing_index: Dict[str, Dict[str, Any]],
    claimed_sync_ids: set[str],
    fuzzy_threshold: float,
) -> Optional[str]:
    """Pick the best unclaimed compatible existing sync_id among candidates: exact slot match first."""
    seen: set[str] = set()
    uniq: List[str] = []
    for sid in candidates:
        if sid and sid not in seen and sid not in claimed_sync_ids:
            seen.add(sid)
            uniq.append(sid)
    for sid in uniq:
        ex = existing_index.get(sid)
        if (
            ex is not None
            and _is_compatible_existing_match(ex, ev_obj, sid, fuzzy_threshold)
            and _is_exact_slot_match(ex, ev_obj)
        ):
            return sid
    for sid in uniq:
        ex = existing_index.get(sid)
        if ex is not None and _is_compatible_existing_match(ex, ev_obj, sid, fuzzy_threshold):
            return sid
    return None


def _is_compatible_existing_match(
    cur_ex: Dict[str, Any],
    ev_obj: Dict[str, Any],
    sid: str,
    fuzzy_threshold: float,
) -> bool:
    if ":url-" in sid and not _is_compatible_url_match(cur_ex, ev_obj, fuzzy_threshold):
        return False
    if ev_obj["kind"] == "event":
        cand_time = _extract_start_hhmm_jst(ev_obj.get("start"), bool(ev_obj.get("all_day")))
        ex_time = (
            cur_ex["start_hhmm"]
            if "start_hhmm" in cur_ex
            else _extract_start_hhmm_jst(cur_ex.get("start"), bool(cur_ex.get("all_day")))
        )
        if cand_time is not None and ex_time is not None and cand_time != ex_time:
            return False
    return True


def _claim_desired_event(
    *,
    ev_obj: Dict[str, Any],
    fallback_sync_id: str,
    secondary_fallback_sync_id: Optional[str] = None,
    signature: Tuple[str, ...],
    existing_index: Dict[str, Dict[str, Any]],
    claimed_sync_ids: set[str],
    claimed_signatures: set[Tuple[str, ...]],
    claimed_external_ids: set[Tuple[str, ...]],
    fuzzy_threshold: float,
    desired: List[Dict[str, Any]],
) -> bool:
    """Deduplicate identical items (external_id first, then desired fuzzy with stable ID priority) and disambiguate colliding container sync_ids."""
    ext_id = ev_obj.get("external_id") or ""
    ext_key = (
        (ev_obj.get("source", ""), ev_obj["kind"], ext_id, ev_obj.get("target_date", "") if ev_obj["kind"] == "event" else "")
        if ext_id
        else None
    )
    if ext_key and ext_key in claimed_external_ids:
        return False
    if signature in claimed_signatures:
        return False
    dup_desired_idx = _find_fuzzy_desired_match_index(ev_obj, desired, fuzzy_threshold)
    if dup_desired_idx is not None:
        existing_d = desired[dup_desired_idx]
        if existing_d.get("has_stable_id") or not ev_obj.get("has_stable_id"):
            return False
        # Replace lower-priority ID-less desired item with stable-ID item
        old_sid = existing_d["sync_id"]
        claimed_sync_ids.discard(old_sid)
        if ev_obj["sync_id"] not in existing_index:
            matched_sid = _find_external_id_existing_match(ev_obj, existing_index, claimed_sync_ids)
            if not matched_sid:
                matched_sid = _find_fuzzy_existing_match(ev_obj, existing_index, claimed_sync_ids, fuzzy_threshold)
            if matched_sid:
                ev_obj = _rebind_sync_id(ev_obj, matched_sid)
        if ev_obj["sync_id"] in claimed_sync_ids:
            claimed_sync_ids.add(old_sid)
            return False
        if ext_key:
            claimed_external_ids.add(ext_key)
        claimed_signatures.add(signature)
        claimed_sync_ids.add(ev_obj["sync_id"])
        desired[dup_desired_idx] = ev_obj
        return True
    cur_exact = existing_index.get(ev_obj["sync_id"])
    if cur_exact is not None and not ext_id:
        is_compat = _is_compatible_existing_match(cur_exact, ev_obj, ev_obj["sync_id"], fuzzy_threshold)
        alt_candidates = [
            cand_sid
            for cand_sid in (fallback_sync_id, secondary_fallback_sync_id)
            if cand_sid and cand_sid != ev_obj["sync_id"]
        ]
        if not is_compat:
            rebound_sid = _select_best_existing_candidate(
                alt_candidates, ev_obj, existing_index, claimed_sync_ids, fuzzy_threshold
            )
            if rebound_sid is None:
                for cand_sid in alt_candidates:
                    if cand_sid not in claimed_sync_ids and cand_sid not in existing_index:
                        rebound_sid = cand_sid
                        break
            if rebound_sid is not None:
                ev_obj = _rebind_sync_id(ev_obj, rebound_sid, has_stable_id=ev_obj["has_stable_id"])
            else:
                matched_sid = _find_fuzzy_existing_match(ev_obj, existing_index, claimed_sync_ids, fuzzy_threshold)
                if matched_sid:
                    ev_obj = _rebind_sync_id(ev_obj, matched_sid)
                elif (
                    secondary_fallback_sync_id
                    and secondary_fallback_sync_id != ev_obj["sync_id"]
                    and secondary_fallback_sync_id not in claimed_sync_ids
                    and secondary_fallback_sync_id in existing_index
                    and ":url-" not in secondary_fallback_sync_id
                ):
                    # Slot-unique secondary fallback already exists (e.g. manually drifted time/date):
                    # restore it rather than silently dropping the event.
                    ev_obj = _rebind_sync_id(ev_obj, secondary_fallback_sync_id, has_stable_id=ev_obj["has_stable_id"])
                else:
                    return False
        elif not _is_exact_slot_match(cur_exact, ev_obj):
            # cur_exact is loosely compatible (e.g. all-day vs timed, or different due date),
            # so prefer an unclaimed existing exact-slot match if one already exists.
            exact_alt_sid: Optional[str] = None
            for cand_sid in alt_candidates:
                if cand_sid in claimed_sync_ids:
                    continue
                cand_ex = existing_index.get(cand_sid)
                if (
                    cand_ex is not None
                    and _is_compatible_existing_match(cand_ex, ev_obj, cand_sid, fuzzy_threshold)
                    and _is_exact_slot_match(cand_ex, ev_obj)
                ):
                    exact_alt_sid = cand_sid
                    break
            if exact_alt_sid is not None:
                ev_obj = _rebind_sync_id(ev_obj, exact_alt_sid, has_stable_id=ev_obj["has_stable_id"])
            else:
                matched_sid = _find_fuzzy_existing_match(ev_obj, existing_index, claimed_sync_ids, fuzzy_threshold)
                if matched_sid and matched_sid != ev_obj["sync_id"] and matched_sid in existing_index:
                    matched_ex = existing_index[matched_sid]
                    cand_norm = _normalize_for_fuzzy(ev_obj.get("summary"))
                    ex_norm = matched_ex.get("fuzzy_title") or _normalize_for_fuzzy(matched_ex.get("summary"))
                    if cand_norm and cand_norm == ex_norm and _is_exact_slot_match(matched_ex, ev_obj):
                        ev_obj = _rebind_sync_id(ev_obj, matched_sid)
    if ev_obj["sync_id"] not in existing_index:
        matched_sid = _find_external_id_existing_match(ev_obj, existing_index, claimed_sync_ids)
        if not matched_sid:
            matched_sid = _find_fuzzy_existing_match(ev_obj, existing_index, claimed_sync_ids, fuzzy_threshold)
        if matched_sid:
            ev_obj = _rebind_sync_id(ev_obj, matched_sid)
    if ev_obj["sync_id"] in claimed_sync_ids:
        alt_candidates = [
            alt_sid
            for alt_sid in (fallback_sync_id, secondary_fallback_sync_id)
            if alt_sid and alt_sid != ev_obj["sync_id"]
        ]
        ordered_alts: List[str] = []
        for alt_sid in alt_candidates:
            if alt_sid in claimed_sync_ids:
                continue
            ex_alt = existing_index.get(alt_sid)
            if (
                ex_alt is not None
                and (ext_id or _is_compatible_existing_match(ex_alt, ev_obj, alt_sid, fuzzy_threshold))
                and _is_exact_slot_match(ex_alt, ev_obj)
            ):
                ordered_alts.append(alt_sid)
        for alt_sid in alt_candidates:
            if alt_sid in ordered_alts or alt_sid in claimed_sync_ids:
                continue
            ex_alt = existing_index.get(alt_sid)
            if ex_alt is not None and (ext_id or _is_compatible_existing_match(ex_alt, ev_obj, alt_sid, fuzzy_threshold)):
                ordered_alts.append(alt_sid)
        for alt_sid in alt_candidates:
            if alt_sid in ordered_alts or alt_sid in claimed_sync_ids:
                continue
            if alt_sid not in existing_index:
                ordered_alts.append(alt_sid)
        for alt_sid in ordered_alts:
            ev_obj = _rebind_sync_id(ev_obj, alt_sid, has_stable_id=ev_obj["has_stable_id"])
            if ev_obj["sync_id"] not in existing_index:
                matched_sid = _find_fuzzy_existing_match(ev_obj, existing_index, claimed_sync_ids, fuzzy_threshold)
                if matched_sid:
                    ev_obj = _rebind_sync_id(ev_obj, matched_sid)
            if ev_obj["sync_id"] not in claimed_sync_ids:
                break
        if ev_obj["sync_id"] in claimed_sync_ids:
            if (
                secondary_fallback_sync_id
                and secondary_fallback_sync_id != ev_obj["sync_id"]
                and secondary_fallback_sync_id not in claimed_sync_ids
                and secondary_fallback_sync_id in existing_index
                and ":url-" not in secondary_fallback_sync_id
            ):
                ev_obj = _rebind_sync_id(ev_obj, secondary_fallback_sync_id, has_stable_id=ev_obj["has_stable_id"])
            else:
                return False
    if ext_key:
        claimed_external_ids.add(ext_key)
    claimed_signatures.add(signature)
    claimed_sync_ids.add(ev_obj["sync_id"])
    desired.append(ev_obj)
    return True


def _fuzzy_pair_score(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if min(len(a), len(b)) >= 4 and (a in b or b in a):
        return 0.92
    return difflib.SequenceMatcher(None, a, b).ratio()


def _find_fuzzy_existing_match(
    desired_ev: Dict[str, Any],
    existing_map: Dict[str, Dict[str, Any]],
    claimed_sync_ids: set[str],
    threshold: float,
) -> Optional[str]:
    """Match an ID-less desired item against existing managed events on the same date (+/-1d for assignments)."""
    cand_summary = desired_ev.get("summary") or ""
    cand_norm, cand_subj, cand_body = _split_subject_and_body_for_fuzzy(cand_summary)
    cand_date = _parse_date(desired_ev.get("target_date"))
    if not cand_norm or not cand_date:
        return None

    desired_kind = desired_ev.get("kind")
    desired_source = desired_ev.get("source") or ""
    desired_family = _source_family(desired_source)
    cand_is_notice_tag = bool(NOTICE_TAG_RE.search(_norm_text(cand_summary)))
    cand_is_overdue_tag = bool(OVERDUE_TAG_RE.search(_norm_text(cand_summary)))
    cand_all_day = bool(desired_ev.get("all_day"))
    cand_time = _extract_start_hhmm_jst(desired_ev.get("start"), cand_all_day)
    cand_numbers = re.findall(r"\d+", cand_norm)
    cand_ext = desired_ev.get("external_id") or ""
    cand_due = _extract_due_suffix(cand_summary) if desired_kind == "assignment-overdue" else ""

    if desired_kind == "assignment-overdue":
        max_day_delta = 14
    elif desired_kind in ("assignment", "assignment-notice"):
        max_day_delta = 1
    else:
        max_day_delta = 0
    best_sid: Optional[str] = None
    best_rank: Tuple[float, int, int, int] = (0.0, -1, -1, -1)

    for sid, ex in existing_map.items():
        if sid in claimed_sync_ids:
            continue
        if ex.get("kind") != desired_kind:
            continue
        ex_source = ex.get("source") or ""
        ex_family = _source_family(ex_source)
        if desired_kind != "event" and ex_family != desired_family:
            continue
        ex_summary = ex.get("summary") or ""
        if cand_due:
            ex_due = _extract_due_suffix(ex_summary)
            if ex_due and cand_due != ex_due:
                continue
        ex_is_notice_tag = (
            ex["is_notice_tag"]
            if "is_notice_tag" in ex
            else bool(NOTICE_TAG_RE.search(_norm_text(ex_summary)))
        )
        if ex_is_notice_tag != cand_is_notice_tag:
            continue
        ex_is_overdue_tag = (
            ex["is_overdue_tag"]
            if "is_overdue_tag" in ex
            else bool(OVERDUE_TAG_RE.search(_norm_text(ex_summary)))
        )
        if ex_is_overdue_tag != cand_is_overdue_tag:
            continue
        ex_date = ex["parsed_date"] if "parsed_date" in ex else _parse_date(ex.get("date"))
        if not ex_date or abs((ex_date - cand_date).days) > max_day_delta:
            continue
        ex_ext = ex.get("external_id") or ""
        if (
            desired_kind in ("assignment", "assignment-notice", "assignment-overdue")
            and cand_ext
            and ex_ext
            and cand_ext != ex_ext
            and ex_date != cand_date
        ):
            continue
        ex_all_day = bool(ex.get("all_day"))
        ex_time = (
            ex["start_hhmm"]
            if "start_hhmm" in ex
            else _extract_start_hhmm_jst(ex.get("start"), ex_all_day)
        )
        if desired_kind == "event" and cand_time is not None and ex_time is not None and cand_time != ex_time:
            continue
        ex_norm, ex_subj, ex_body = ex.get("fuzzy_parts") or _split_subject_and_body_for_fuzzy(ex_summary)
        if not ex_norm:
            continue
        if _subjects_conflict(cand_subj, ex_subj):
            continue

        # Titles differing only in numbers (Print60 vs Print61) are
        # different items, not fuzzy duplicates.
        ex_numbers = ex["numbers"] if "numbers" in ex else re.findall(r"\d+", ex_norm)
        if cand_numbers != ex_numbers:
            continue
        score = _fuzzy_pair_score(cand_norm, ex_norm)
        if (bool(cand_subj) != bool(ex_subj)) or (cand_subj and ex_subj and cand_subj == ex_subj):
            score = max(score, _fuzzy_pair_score(cand_body, ex_body))

        if score >= threshold:
            time_match = 1 if (cand_all_day == ex_all_day and cand_time == ex_time) else 0
            exact_source = 1 if ex_source == desired_source else 0
            same_family = 1 if ex_family == desired_family else 0
            rank = (round(score, 6), time_match, exact_source, same_family)
            if rank > best_rank:
                best_rank = rank
                best_sid = sid

    return best_sid


def build_desired_events(
    collected: Dict[str, Any],
    config: Dict[str, Any],
    existing_map: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    collected = _as_dict(collected)
    config = _as_dict(config)
    colors = _as_dict(config.get("colors"))
    collected_dt = _parse_datetime_jst(collected.get("collected_at"))
    if collected_dt is None:
        rd = _parse_date(collected.get("run_date"))
        if rd:
            collected_dt = dt.datetime(rd.year, rd.month, rd.day, 6, 0, tzinfo=JST)
        else:
            collected_dt = dt.datetime.now(JST)

    window = compute_sync_window(config, now_jst=collected_dt)
    window_start = _parse_date(window["window_start_date"])
    window_end = _parse_date(window["window_end_date"])
    summary_date_obj = _parse_date(window["summary_date"]) or collected_dt.date()
    summary_date = summary_date_obj.isoformat()

    require_stable_id = _cfg_bool(config.get("require_stable_id_for_standalone_events", False))
    fuzzy_threshold = min(1.0, max(0.5, _cfg_float(config.get("fuzzy_dedup_threshold", 0.78), 0.78)))
    # All-day advance notice for assignments, N days before the due date.
    # 0 (or negative) disables it. Notices whose date has already passed
    # relative to the run date are skipped.
    notice_days_before = min(60, _cfg_int(config.get("assignment_notice_days_before", 3), 3))
    overdue_carryover_enabled = _cfg_bool(config.get("assignment_overdue_carryover", True), True)
    muted_sync_ids = {
        _norm_text(x)
        for x in _as_list(config.get("muted_sync_ids"))
        if _norm_text(x)
    }
    run_date_obj = collected_dt.date()
    existing_index = existing_map or {}

    desired: List[Dict[str, Any]] = []
    claimed_sync_ids: set[str] = set()
    claimed_signatures: set[Tuple[str, ...]] = set()
    claimed_external_ids: set[Tuple[str, ...]] = set()
    deferred_future_notes: List[str] = []
    demoted_event_notices: List[Dict[str, Any]] = []

    raw_assignments = _reconcile_timeline_assignments(_as_list(collected.get("assignments")))
    # Process stable-ID assignments (external_id / canonical URL) before ID-less items
    # so desired-level fuzzy dedup always prioritizes stable IDs; among stable IDs,
    # process items already present in existing_index first so new items cannot hijack them.
    existing_assignment_ext_ids = {
        ex.get("external_id")
        for ex in existing_index.values()
        if ex.get("kind") == "assignment" and ex.get("external_id")
    }
    assignments = sorted(
        raw_assignments,
        key=lambda x: (
            0
            if (
                _norm_text(x.get("external_id"))
                or extract_url_stable_id(_norm_text(x.get("url")))
            )
            else 1,
            0
            if (
                _norm_text(x.get("external_id"))
                and _slug_id(_norm_text(x.get("external_id"))) in existing_assignment_ext_ids
            )
            else 1,
        ),
    )
    valid_assignments_for_digest: List[Dict[str, Any]] = []
    seen_digest_keys: set[Tuple[str, ...]] = set()
    for item in assignments:
        if not isinstance(item, dict):
            continue
        raw_source = _norm_text(item.get("source")).lower()
        source = raw_source
        if source not in ("classi", "loilo"):
            source = "classi" if "classi" in source else "loilo" if "loilo" in source or "ロイロ" in source else "school"
        title = _norm_text(item.get("title"))
        due_date_obj = _parse_date(item.get("due_date"))
        if not title:
            continue
        subject = _norm_text(item.get("subject"))
        submitted = _cfg_bool(item.get("submitted", False))
        unverified_timeline = (raw_source == "loilo_timeline") and (not _cfg_bool(item.get("submission_verified", False)))
        unverified_submission = (
            raw_source == "loilo_submission"
            and "submission_verified" in item
            and not _cfg_bool(item.get("submission_verified", False))
        )
        due_time = _parse_hhmm(item.get("due_time"))
        url = _norm_text(item.get("url"))
        details = _norm_text(item.get("details") or item.get("notes") or item.get("note"))
        ext_id = _norm_text(item.get("external_id"))
        ext_slug = _slug_id(ext_id) if ext_id else ""
        clean_title = _strip_redundant_assignment_prefix(title, subject)

        if not (due_date_obj and window_start and due_date_obj < window_start):
            digest_due = due_date_obj.isoformat() if due_date_obj else "期限未定"
            digest_key = (
                source,
                ext_slug if ext_slug else _normalize_for_fuzzy(f"{subject} {clean_title}"),
                digest_due,
            )
            if digest_key not in seen_digest_keys:
                seen_digest_keys.add(digest_key)
                valid_assignments_for_digest.append(
                    {
                        "source": source,
                        "subject": subject,
                        "title": clean_title,
                        "due_date": digest_due,
                        "due_time": f"{due_time[0]:02d}:{due_time[1]:02d}" if due_time else _norm_text(item.get("due_time")),
                        "submitted": submitted,
                    }
                )

        if not due_date_obj:
            continue

        if window_start and due_date_obj < window_start:
            continue
        if window_end and due_date_obj > window_end:
            deferred_future_notes.append(f"[課題/{due_date_obj.isoformat()}] {subject + ' ' if subject else ''}{clean_title}")
            continue

        url_id = extract_url_stable_id(url)
        if ext_id:
            sync_id = f"{source}:assignment:{ext_slug}"
            has_stable = True
        elif url_id:
            sync_id = f"{source}:assignment:{url_id}"
            has_stable = True
        else:
            sync_id = f"{source}:assignment:{_stable_hash(source, subject, _normalize_for_fuzzy(clean_title))}"
            has_stable = False

        tag = "[Classi課題]" if source == "classi" else "[ロイロ課題]" if source == "loilo" else "[学校課題]"
        status_prefix = "[提出済]" if submitted else ""
        subj_part = f"{subject}: " if subject else ""
        summary = f"{status_prefix}{tag} {subj_part}{clean_title}"

        if due_time and not (due_time == (0, 0)):
            end_dt = dt.datetime(due_date_obj.year, due_date_obj.month, due_date_obj.day, due_time[0], due_time[1], tzinfo=JST)
            start_dt = end_dt - dt.timedelta(minutes=30)
            day_floor = dt.datetime(due_date_obj.year, due_date_obj.month, due_date_obj.day, 0, 0, tzinfo=JST)
            if start_dt < day_floor:
                start_dt = day_floor
            all_day = False
            start_str = start_dt.isoformat()
            end_str = end_dt.isoformat()
        else:
            all_day = True
            start_str = due_date_obj.isoformat()
            end_str = (due_date_obj + dt.timedelta(days=1)).isoformat()

        body_lines = [
            f"取得元: {'Classi' if source == 'classi' else 'ロイロノート' if source == 'loilo' else source}",
            f"教科: {subject or '未指定'}",
            f"提出状況: {'提出済' if submitted else '未提出'}",
            f"提出期限: {due_date_obj.isoformat()}" + (f" {due_time[0]:02d}:{due_time[1]:02d}" if due_time else "（終日）"),
        ]
        if details:
            body_lines.append(f"内容: {details}")
        if url:
            body_lines.append(f"URL: {url}")

        color_id = colors.get("classi_assignment") if source == "classi" else colors.get("loilo_assignment")
        ev_obj = _make_desired_event(
            sync_id=sync_id,
            summary=summary,
            body_lines=body_lines,
            all_day=all_day,
            start=start_str,
            end=end_str,
            color_id=color_id,
            has_stable_id=has_stable,
            source=source,
            kind="assignment",
            target_date=due_date_obj.isoformat(),
            external_id=ext_slug,
        )

        main_claimed = _claim_desired_event(
            ev_obj=ev_obj,
            fallback_sync_id=f"{source}:assignment:{_stable_hash(source, subject, _normalize_for_fuzzy(clean_title))}",
            secondary_fallback_sync_id=f"{source}:assignment:{_stable_hash(source, subject, _normalize_for_fuzzy(clean_title), due_date_obj.isoformat())}",
            signature=(
                "assignment", source, ext_slug or url_id, due_date_obj.isoformat(),
                _normalize_for_fuzzy(f"{subject} {clean_title}"),
                f"{due_time[0]:02d}:{due_time[1]:02d}" if due_time else "",
                "submitted" if submitted else "pending",
            ),
            existing_index=existing_index,
            claimed_sync_ids=claimed_sync_ids,
            claimed_signatures=claimed_signatures,
            claimed_external_ids=claimed_external_ids,
            fuzzy_threshold=fuzzy_threshold,
            desired=desired,
        )

        if notice_days_before > 0 and main_claimed:
            notice_date_obj = due_date_obj - dt.timedelta(days=notice_days_before)
            if ext_id:
                notice_sync_id = f"{source}:assignment-notice:{ext_slug}"
                notice_stable = True
            elif url_id:
                notice_sync_id = f"{source}:assignment-notice:{url_id}"
                notice_stable = True
            else:
                notice_sync_id = (
                    f"{source}:assignment-notice:"
                    f"{_stable_hash(source, subject, _normalize_for_fuzzy(clean_title))}"
                )
                notice_stable = False
            notice_summary = (
                f"{status_prefix}[告知・{notice_days_before}日前]{tag} {subj_part}{clean_title}"
                f"（{due_date_obj.isoformat()}締切）"
            )
            notice_body = [
                f"取得元: {'Classi' if source == 'classi' else 'ロイロノート' if source == 'loilo' else source}",
                f"教科: {subject or '未指定'}",
                f"提出状況: {'提出済' if submitted else '未提出'}",
                f"提出期限: {due_date_obj.isoformat()}"
                + (f" {due_time[0]:02d}:{due_time[1]:02d}" if due_time else "（終日）"),
                f"告知: 締切{notice_days_before}日前",
            ]
            if details:
                notice_body.append(f"内容: {details}")
            if url:
                notice_body.append(f"URL: {url}")
            notice_ev = _make_desired_event(
                sync_id=notice_sync_id,
                summary=notice_summary,
                body_lines=notice_body,
                all_day=True,
                start=notice_date_obj.isoformat(),
                end=(notice_date_obj + dt.timedelta(days=1)).isoformat(),
                color_id=color_id,
                has_stable_id=notice_stable,
                source=source,
                kind="assignment-notice",
                target_date=notice_date_obj.isoformat(),
                external_id=ext_slug,
            )

            fallback_notice_sid = (
                f"{source}:assignment-notice:"
                f"{_stable_hash(source, subject, _normalize_for_fuzzy(clean_title))}"
            )
            fallback_notice_sid_dated = (
                f"{source}:assignment-notice:"
                f"{_stable_hash(source, subject, _normalize_for_fuzzy(clean_title), due_date_obj.isoformat())}"
            )
            existing_notice_sid: Optional[str] = None
            if ext_id and notice_sync_id in existing_index and notice_sync_id not in claimed_sync_ids:
                existing_notice_sid = notice_sync_id
            if existing_notice_sid is None:
                existing_notice_sid = _select_best_existing_candidate(
                    [notice_sync_id, fallback_notice_sid, fallback_notice_sid_dated],
                    notice_ev,
                    existing_index,
                    claimed_sync_ids,
                    fuzzy_threshold,
                )
            if existing_notice_sid is None:
                existing_notice_sid = _find_external_id_existing_match(
                    notice_ev, existing_index, claimed_sync_ids
                )
                if not existing_notice_sid:
                    existing_notice_sid = _find_fuzzy_existing_match(
                        notice_ev, existing_index, claimed_sync_ids, fuzzy_threshold
                    )

            # Skip notices already in the past unless an existing notice matches.
            # For submitted assignments, only update a notice that already exists
            # (marking it submitted) instead of creating a new one.
            if (
                existing_notice_sid is not None
                or (
                    notice_date_obj >= collected_dt.date()
                    and (not window_start or notice_date_obj >= window_start)
                    and not submitted
                )
            ):
                if existing_notice_sid is not None:
                    if existing_notice_sid != notice_ev["sync_id"]:
                        notice_ev = _rebind_sync_id(notice_ev, existing_notice_sid)
                    cur_ex = existing_index.get(existing_notice_sid)
                    # If a deadline moved earlier so the new notice date is in the past,
                    # suppress past-date replace and update the existing notice in place,
                    # unless the existing notice sits after the new deadline (move to today).
                    if cur_ex and notice_date_obj < collected_dt.date() and cur_ex.get("all_day"):
                        cur_ex_date = cur_ex.get("parsed_date") or _parse_date(cur_ex.get("date") or cur_ex.get("start"))
                        if cur_ex_date and cur_ex_date > due_date_obj:
                            target_notice_date = collected_dt.date()
                            keep_start = target_notice_date.isoformat()
                            keep_end = (target_notice_date + dt.timedelta(days=1)).isoformat()
                            keep_target = keep_start
                        else:
                            keep_start = cur_ex["start"]
                            keep_end = cur_ex["end"]
                            keep_target = cur_ex.get("date") or cur_ex["start"]
                        notice_ev = _make_desired_event(
                            sync_id=notice_ev["sync_id"],
                            summary=notice_ev["summary"],
                            body_lines=notice_ev["_body_lines"],
                            all_day=True,
                            start=keep_start,
                            end=keep_end,
                            color_id=notice_ev["color_id"],
                            has_stable_id=notice_ev["has_stable_id"],
                            source=notice_ev["source"],
                            kind=notice_ev["kind"],
                            target_date=keep_target,
                            external_id=notice_ev.get("external_id", ""),
                        )
                _claim_desired_event(
                    ev_obj=notice_ev,
                    fallback_sync_id=fallback_notice_sid,
                    secondary_fallback_sync_id=fallback_notice_sid_dated,
                    signature=(
                        "assignment-notice", source, ext_slug or url_id,
                        notice_ev["target_date"],
                        _normalize_for_fuzzy(f"{subject} {clean_title}"),
                        "submitted" if submitted else "pending",
                    ),
                    existing_index=existing_index,
                    claimed_sync_ids=claimed_sync_ids,
                    claimed_signatures=claimed_signatures,
                    claimed_external_ids=claimed_external_ids,
                    fuzzy_threshold=fuzzy_threshold,
                    desired=desired,
                )

        if overdue_carryover_enabled and main_claimed and due_date_obj < run_date_obj:
            if ext_id:
                overdue_sync_id = f"{source}:assignment-overdue:{ext_slug}"
                overdue_stable = True
            elif url_id:
                overdue_sync_id = f"{source}:assignment-overdue:{url_id}"
                overdue_stable = True
            else:
                overdue_sync_id = (
                    f"{source}:assignment-overdue:"
                    f"{_stable_hash(source, subject, _normalize_for_fuzzy(clean_title))}"
                )
                overdue_stable = False
            reconciled_ext_slugs = [
                _slug_id(_norm_text(x))
                for x in _as_list(item.get("reconciled_external_ids"))
                if _norm_text(x)
            ]
            is_reconciled_muted = bool(
                muted_sync_ids
                and reconciled_ext_slugs
                and all(
                    _is_sync_id_muted(f"{source}:assignment:{r_slug}", muted_sync_ids, r_slug)
                    for r_slug in reconciled_ext_slugs
                )
            )
            is_muted_overdue = (
                _is_sync_id_muted(sync_id, muted_sync_ids, ext_slug)
                or _is_sync_id_muted(overdue_sync_id, muted_sync_ids, ext_slug)
                or is_reconciled_muted
            )
            if is_muted_overdue or ((unverified_timeline or unverified_submission) and not submitted):
                continue
            overdue_summary = (
                f"{status_prefix}[遅れ]{tag} {subj_part}{clean_title}"
                f"（{due_date_obj.isoformat()}締切）"
            )
            overdue_body = [
                f"取得元: {'Classi' if source == 'classi' else 'ロイロノート' if source == 'loilo' else source}",
                f"教科: {subject or '未指定'}",
                f"提出状況: {'提出済' if submitted else '未提出'}",
                f"提出期限: {due_date_obj.isoformat()}"
                + (f" {due_time[0]:02d}:{due_time[1]:02d}" if due_time else "（終日）"),
                "種別: 期限切れ未提出の繰り越し" if not submitted else "種別: 期限切れ課題（提出済）",
            ]
            if details:
                overdue_body.append(f"内容: {details}")
            if url:
                overdue_body.append(f"URL: {url}")
            overdue_color_id = str(colors.get("overdue_assignment") or "11")
            overdue_ev = _make_desired_event(
                sync_id=overdue_sync_id,
                summary=overdue_summary,
                body_lines=overdue_body,
                all_day=True,
                start=run_date_obj.isoformat(),
                end=(run_date_obj + dt.timedelta(days=1)).isoformat(),
                color_id=overdue_color_id,
                has_stable_id=overdue_stable,
                source=source,
                kind="assignment-overdue",
                target_date=run_date_obj.isoformat(),
                external_id=ext_slug,
            )

            fallback_overdue_sid = (
                f"{source}:assignment-overdue:"
                f"{_stable_hash(source, subject, _normalize_for_fuzzy(clean_title))}"
            )
            fallback_overdue_sid_dated = (
                f"{source}:assignment-overdue:"
                f"{_stable_hash(source, subject, _normalize_for_fuzzy(clean_title), due_date_obj.isoformat())}"
            )
            existing_overdue_sid: Optional[str] = None
            if ext_id and overdue_sync_id in existing_index and overdue_sync_id not in claimed_sync_ids:
                existing_overdue_sid = overdue_sync_id
            if existing_overdue_sid is None:
                existing_overdue_sid = _select_best_existing_candidate(
                    [overdue_sync_id, fallback_overdue_sid, fallback_overdue_sid_dated],
                    overdue_ev,
                    existing_index,
                    claimed_sync_ids,
                    fuzzy_threshold,
                )
            if existing_overdue_sid is None:
                existing_overdue_sid = _find_external_id_existing_match(
                    overdue_ev, existing_index, claimed_sync_ids
                )
                if not existing_overdue_sid:
                    existing_overdue_sid = _find_fuzzy_existing_match(
                        overdue_ev, existing_index, claimed_sync_ids, fuzzy_threshold
                    )
            if existing_overdue_sid and _is_sync_id_muted(existing_overdue_sid, muted_sync_ids):
                continue

            # Create a single all-day carryover event on run_date for unsubmitted
            # overdue assignments. If submitted, never create a new one, but update
            # an existing overdue event in place with [提出済] instead of deleting it.
            if existing_overdue_sid is not None or not submitted:
                if existing_overdue_sid is not None:
                    if existing_overdue_sid != overdue_ev["sync_id"]:
                        overdue_ev = _rebind_sync_id(overdue_ev, existing_overdue_sid)
                    cur_ex = existing_index.get(existing_overdue_sid)
                    if cur_ex and submitted and cur_ex.get("all_day"):
                        overdue_ev = _make_desired_event(
                            sync_id=overdue_ev["sync_id"],
                            summary=overdue_ev["summary"],
                            body_lines=overdue_ev["_body_lines"],
                            all_day=True,
                            start=cur_ex["start"],
                            end=cur_ex["end"],
                            color_id=overdue_ev["color_id"],
                            has_stable_id=overdue_ev["has_stable_id"],
                            source=overdue_ev["source"],
                            kind=overdue_ev["kind"],
                            target_date=cur_ex.get("date") or cur_ex["start"],
                            external_id=overdue_ev.get("external_id", ""),
                        )
                _claim_desired_event(
                    ev_obj=overdue_ev,
                    fallback_sync_id=fallback_overdue_sid,
                    secondary_fallback_sync_id=fallback_overdue_sid_dated,
                    signature=(
                        "assignment-overdue", source, ext_slug or url_id,
                        due_date_obj.isoformat(),
                        overdue_ev["target_date"],
                        _normalize_for_fuzzy(f"{subject} {clean_title}"),
                        "submitted" if submitted else "pending",
                    ),
                    existing_index=existing_index,
                    claimed_sync_ids=claimed_sync_ids,
                    claimed_signatures=claimed_signatures,
                    claimed_external_ids=claimed_external_ids,
                    fuzzy_threshold=fuzzy_threshold,
                    desired=desired,
                )

    events = _as_list(collected.get("events"))
    for item in events:
        if not isinstance(item, dict):
            continue
        source = _norm_text(item.get("source")).lower() or "school"
        title = _norm_text(item.get("title"))
        date_obj = _parse_date(item.get("date"))
        if not title or not date_obj:
            continue
        end_date_obj = _parse_date(item.get("end_date")) or date_obj
        if end_date_obj < date_obj:
            end_date_obj = date_obj

        if window_start and end_date_obj < window_start:
            continue
        if window_end and date_obj > window_end:
            deferred_future_notes.append(f"[予定/{date_obj.isoformat()}] {title}")
            continue

        category = _norm_text(item.get("category")) or "学校情報"
        ext_id = _norm_text(item.get("external_id"))
        ext_slug = _slug_id(ext_id) if ext_id else ""
        url = _norm_text(item.get("url"))
        url_id = extract_url_stable_id(url)
        details = _norm_text(item.get("details") or item.get("notes") or item.get("note"))

        if ext_id:
            sync_id = f"{source}:event:{ext_slug}:{date_obj.isoformat()}"
            has_stable = True
        elif url_id:
            sync_id = f"{source}:event:{url_id}:{date_obj.isoformat()}"
            has_stable = True
        else:
            if require_stable_id:
                demoted_event_notices.append(
                    {
                        "source": source,
                        "title": f"[{category}] {title} ({date_obj.isoformat()})",
                        "posted_date": date_obj.isoformat(),
                        "summary": details,
                        "url": url,
                    }
                )
                continue
            sync_id = f"{source}:event:{_stable_hash(source, _normalize_for_fuzzy(title), date_obj.isoformat())}"
            has_stable = False

        start_hm = _parse_hhmm(item.get("start_time"))
        end_hm = _parse_hhmm(item.get("end_time"))
        if start_hm:
            all_day = False
            start_dt = dt.datetime(date_obj.year, date_obj.month, date_obj.day, start_hm[0], start_hm[1], tzinfo=JST)
            if end_hm:
                end_dt = dt.datetime(end_date_obj.year, end_date_obj.month, end_date_obj.day, end_hm[0], end_hm[1], tzinfo=JST)
                if end_dt <= start_dt:
                    end_dt = start_dt + dt.timedelta(hours=1)
            else:
                end_dt = start_dt + dt.timedelta(hours=1)
            start_str = start_dt.isoformat()
            end_str = end_dt.isoformat()
        else:
            all_day = True
            start_str = date_obj.isoformat()
            end_str = (end_date_obj + dt.timedelta(days=1)).isoformat()

        summary = f"[{category}] {title}"
        source_family = _source_family(source)
        body_lines = [
            f"取得元: {'Classi' if source_family == 'classi' else 'ロイロノート' if source_family == 'loilo' else source}",
            f"種別: {category}",
        ]
        if details:
            body_lines.append(f"詳細: {details}")
        if url:
            body_lines.append(f"URL: {url}")

        ev_obj = _make_desired_event(
            sync_id=sync_id,
            summary=summary,
            body_lines=body_lines,
            all_day=all_day,
            start=start_str,
            end=end_str,
            color_id=colors.get("school_event"),
            has_stable_id=has_stable,
            source=source,
            kind="event",
            target_date=date_obj.isoformat(),
            external_id=ext_slug,
        )

        start_hm_str = f"{start_hm[0]:02d}:{start_hm[1]:02d}" if start_hm else ""
        _claim_desired_event(
            ev_obj=ev_obj,
            fallback_sync_id=f"{source}:event:{_stable_hash(source, _normalize_for_fuzzy(title), date_obj.isoformat())}",
            secondary_fallback_sync_id=(
                f"{source}:event:{_stable_hash(source, _normalize_for_fuzzy(title), date_obj.isoformat(), start_hm_str or 'allday')}"
            ),
            signature=(
                "event", date_obj.isoformat(),
                _normalize_for_fuzzy(title),
                start_hm_str,
            ),
            existing_index=existing_index,
            claimed_sync_ids=claimed_sync_ids,
            claimed_signatures=claimed_signatures,
            claimed_external_ids=claimed_external_ids,
            fuzzy_threshold=fuzzy_threshold,
            desired=desired,
        )

    ms_cfg = _as_dict(config.get("morning_summary"))
    if _cfg_bool(ms_cfg.get("enabled", True), True):
        sources_status = _as_dict(collected.get("sources"))
        classi_st = _as_dict(sources_status.get("classi"))
        loilo_st = _as_dict(sources_status.get("loilo"))
        auth_needed = [
            name
            for name, st in (("Classi", classi_st), ("ロイロノート", loilo_st))
            if st.get("status") == "auth_required"
        ]
        errors = [
            f"{name}: {st.get('detail') or st.get('status')}"
            for name, st in (("Classi", classi_st), ("ロイロノート", loilo_st))
            if st.get("status") not in ("ok", None)
        ]

        summary_prefix = ms_cfg.get("title_prefix", "【朝の学校まとめ】")
        if auth_needed:
            summary_title = f"{summary_prefix}要再ログイン({', '.join(auth_needed)}) {summary_date}"
            summary_color = colors.get("auth_alert")
        else:
            summary_title = f"{summary_prefix}{summary_date}"
            summary_color = colors.get("morning_summary")

        body_lines = [
            f"対象日: {summary_date}",
            f"Classi: {classi_st.get('status', 'unknown')}" + (f" ({classi_st['detail']})" if classi_st.get("detail") else ""),
            f"ロイロノート: {loilo_st.get('status', 'unknown')}" + (f" ({loilo_st['detail']})" if loilo_st.get("detail") else ""),
        ]
        if auth_needed:
            body_lines.append("")
            body_lines.append("⚠ 再ログインが必要です。以下を確認してください:")
            if "Classi" in auth_needed:
                body_lines.append("- Classi: .env の CLASSI_ID / CLASSI_PASS を確認")
            if "ロイロノート" in auth_needed:
                body_lines.append("- ロイロノート: HEADLESS=false node fetch_school.js --login-loilo")

        pending_assignments = sorted(
            [a for a in valid_assignments_for_digest if not a["submitted"]],
            key=lambda x: (x["due_date"], x["due_time"], x["title"]),
        )
        body_lines.append("")
        body_lines.append(f"■ 未提出課題 ({len(pending_assignments)}件)")
        if pending_assignments:
            for a in pending_assignments[:20]:
                src_label = "Classi" if a["source"] == "classi" else "ロイロ" if a["source"] == "loilo" else a["source"]
                subj = f"{a['subject']} / " if a["subject"] else ""
                due = f"{a['due_date']} {a['due_time']}".strip()
                body_lines.append(f"- [{src_label}] {subj}{a['title']} (期限: {due})")
        else:
            body_lines.append("- なし")

        notices = _as_list(collected.get("notices")) + demoted_event_notices
        body_lines.append("")
        body_lines.append(f"■ 学校連絡・お知らせ ({len(notices)}件)")
        if notices:
            for n in notices[:20]:
                if not isinstance(n, dict):
                    continue
                src = _norm_text(n.get("source"))
                src_fam = _source_family(src)
                src_label = "Classi" if src_fam == "classi" else "ロイロ" if src_fam == "loilo" else (src or "学校")
                n_title = _norm_text(n.get("title")) or "(無題)"
                n_sum = _norm_text(n.get("summary") or n.get("notes") or n.get("note"))
                n_date = _norm_text(n.get("posted_date") or n.get("date"))
                prefix = f"({n_date}) " if n_date else ""
                line = f"- [{src_label}] {prefix}{n_title}"
                if n_sum:
                    line += f": {n_sum}"
                body_lines.append(line)
        else:
            body_lines.append("- 新着なし")

        if deferred_future_notes:
            body_lines.append("")
            body_lines.append(f"■ 同期期間外（+{config.get('sync_window_future_days', 90)}日より先・個別登録保留）")
            for note in deferred_future_notes[:10]:
                body_lines.append(f"- {note}")

        if errors and not auth_needed:
            body_lines.append("")
            body_lines.append("■ 警告・エラー")
            for e in errors:
                body_lines.append(f"- {e}")

        st_hm = _parse_hhmm(ms_cfg.get("start_time", "06:00")) or (6, 0)
        en_hm = _parse_hhmm(ms_cfg.get("end_time", "06:30")) or (6, 30)
        summary_start_dt = dt.datetime(
            summary_date_obj.year, summary_date_obj.month, summary_date_obj.day, st_hm[0], st_hm[1], tzinfo=JST
        )
        summary_end_dt = dt.datetime(
            summary_date_obj.year, summary_date_obj.month, summary_date_obj.day, en_hm[0], en_hm[1], tzinfo=JST
        )
        if summary_end_dt <= summary_start_dt:
            summary_end_dt = summary_start_dt + dt.timedelta(minutes=30)
        desired.append(
            _make_desired_event(
                sync_id=f"daily-summary:{summary_date}",
                summary=summary_title,
                body_lines=body_lines,
                all_day=False,
                start=summary_start_dt.isoformat(),
                end=summary_end_dt.isoformat(),
                color_id=summary_color,
                has_stable_id=True,
                source="daily-summary",
                kind="summary",
                target_date=summary_date,
            )
        )

    return desired


def _build_create_argv(cal_id: str, ev: Dict[str, Any], backend: str = "gcalendar") -> List[str]:
    if backend == "hatch_gws_cli":
        body: Dict[str, Any] = {
            "summary": ev["summary"],
            "description": ev["description"],
            "start": {"date": ev["start"]} if ev["all_day"] else {"dateTime": ev["start"]},
            "end": {"date": ev["end"]} if ev["all_day"] else {"dateTime": ev["end"]},
        }
        body["extendedProperties"] = {"private": {"schoolSyncManaged": "1"}}
        if ev.get("color_id"):
            body["colorId"] = str(ev["color_id"])
        params = {"calendarId": cal_id, "sendUpdates": "none"}
        return [
            _hatch_gws_cli_bin(),
            "calendar",
            "events",
            "insert",
            "--params",
            json.dumps(params, ensure_ascii=False, separators=(",", ":")),
            "--json",
            json.dumps(body, ensure_ascii=False, separators=(",", ":")),
        ]
    argv = [
        "gcalendar",
        "mutate",
        "create",
        "--cal",
        cal_id,
        "--summary",
        ev["summary"],
        "--description",
        ev["description"],
        "--start",
        ev["start"],
        "--end",
        ev["end"],
        "--send-updates",
        "none",
    ]
    if ev["all_day"]:
        argv.append("--all-day")
    if ev.get("color_id"):
        argv.extend(["--color", str(ev["color_id"])])
    return argv


def _build_update_argv(
    cal_id: str,
    event_id: str,
    ev: Dict[str, Any],
    include_time: bool,
    backend: str = "gcalendar",
) -> List[str]:
    if backend == "hatch_gws_cli":
        body: Dict[str, Any] = {
            "summary": ev["summary"],
            "description": ev["description"],
        }
        body["extendedProperties"] = {"private": {"schoolSyncManaged": "1"}}
        if include_time:
            body["start"] = {"date": ev["start"]} if ev["all_day"] else {"dateTime": ev["start"]}
            body["end"] = {"date": ev["end"]} if ev["all_day"] else {"dateTime": ev["end"]}
        if ev.get("color_id"):
            body["colorId"] = str(ev["color_id"])
        params = {"calendarId": cal_id, "eventId": event_id, "sendUpdates": "none"}
        return [
            _hatch_gws_cli_bin(),
            "calendar",
            "events",
            "patch",
            "--params",
            json.dumps(params, ensure_ascii=False, separators=(",", ":")),
            "--json",
            json.dumps(body, ensure_ascii=False, separators=(",", ":")),
        ]
    argv = [
        "gcalendar",
        "mutate",
        "update",
        event_id,
        "--cal",
        cal_id,
        "--summary",
        ev["summary"],
        "--description",
        ev["description"],
        "--send-updates",
        "none",
    ]
    if include_time:
        argv.extend(["--start", ev["start"], "--end", ev["end"]])
    if ev.get("color_id"):
        argv.extend(["--color", str(ev["color_id"])])
    return argv


def _build_delete_argv(cal_id: str, event_id: str, backend: str = "gcalendar") -> List[str]:
    if backend == "hatch_gws_cli":
        params = {"calendarId": cal_id, "eventId": event_id, "sendUpdates": "none"}
        return [
            _hatch_gws_cli_bin(),
            "calendar",
            "events",
            "delete",
            "--params",
            json.dumps(params, ensure_ascii=False, separators=(",", ":")),
        ]
    return ["gcalendar", "mutate", "delete", event_id, "--cal", cal_id, "--send-updates", "none"]


def compute_sync_plan(
    collected: Dict[str, Any],
    existing_events: List[Dict[str, Any]],
    config: Dict[str, Any],
    *,
    backend: Optional[str] = None,
) -> Dict[str, Any]:
    cal_id = _resolve_calendar_id(config)
    cli_backend = backend or _resolve_calendar_backend()
    existing_map = _index_existing_events(existing_events)
    desired = build_desired_events(collected, config, existing_map=existing_map)

    actions: List[Dict[str, Any]] = []
    counts = {"create": 0, "update": 0, "replace": 0, "skip": 0}

    for ev in desired:
        sid = ev["sync_id"]
        cur = existing_map.get(sid)
        if not cur or not cur.get("event_id"):
            counts["create"] += 1
            actions.append(
                {
                    "action": "create",
                    "sync_id": sid,
                    "summary": ev["summary"],
                    "commands": [_build_create_argv(cal_id, ev, backend=cli_backend)],
                }
            )
            continue

        extras = list(cur.get("_extra_entries") or [])
        candidates = [cur] + extras
        matched_cur = next((c for c in candidates if _existing_matches_desired(c, ev)), None)
        if matched_cur:
            cur = matched_cur
        duplicates_to_delete = [
            c for c in candidates if c.get("event_id") and c.get("event_id") != cur.get("event_id")
        ]

        if _existing_matches_desired(cur, ev):
            counts["skip"] += 1
            actions.append(
                {
                    "action": "skip",
                    "sync_id": sid,
                    "event_id": cur["event_id"],
                    "summary": ev["summary"],
                    "commands": [],
                }
            )
        elif cur["all_day"] and ev["all_day"]:
            if cur["start"] == ev["start"] and cur["end"] == ev["end"]:
                counts["update"] += 1
                actions.append(
                    {
                        "action": "update",
                        "sync_id": sid,
                        "event_id": cur["event_id"],
                        "summary": ev["summary"],
                        "commands": [
                            _build_update_argv(cal_id, cur["event_id"], ev, include_time=False, backend=cli_backend)
                        ],
                    }
                )
            elif cli_backend == "hatch_gws_cli":
                # hatch_gws_cli は patch で終日 start.date / end.date を直接更新可能（1 API・eventId維持）
                counts["update"] += 1
                actions.append(
                    {
                        "action": "update",
                        "sync_id": sid,
                        "event_id": cur["event_id"],
                        "summary": ev["summary"],
                        "commands": [
                            _build_update_argv(cal_id, cur["event_id"], ev, include_time=True, backend=cli_backend)
                        ],
                    }
                )
            else:
                counts["replace"] += 1
                actions.append(
                    {
                        "action": "replace",
                        "sync_id": sid,
                        "old_event_id": cur["event_id"],
                        "summary": ev["summary"],
                        "commands": [
                            _build_create_argv(cal_id, ev, backend=cli_backend),
                            _build_delete_argv(cal_id, cur["event_id"], backend=cli_backend),
                        ],
                    }
                )
        elif (not cur["all_day"]) and (not ev["all_day"]):
            counts["update"] += 1
            actions.append(
                {
                    "action": "update",
                    "sync_id": sid,
                    "event_id": cur["event_id"],
                    "summary": ev["summary"],
                    "commands": [
                        _build_update_argv(cal_id, cur["event_id"], ev, include_time=True, backend=cli_backend)
                    ],
                }
            )
        else:
            counts["replace"] += 1
            actions.append(
                {
                    "action": "replace",
                    "sync_id": sid,
                    "old_event_id": cur["event_id"],
                    "summary": ev["summary"],
                    "commands": [
                        _build_create_argv(cal_id, ev, backend=cli_backend),
                        _build_delete_argv(cal_id, cur["event_id"], backend=cli_backend),
                    ],
                }
            )

        for dup in duplicates_to_delete:
            counts["delete"] = counts.get("delete", 0) + 1
            actions.append(
                {
                    "action": "delete",
                    "sync_id": sid,
                    "event_id": dup["event_id"],
                    "summary": dup.get("summary") or ev["summary"],
                    "commands": [_build_delete_argv(cal_id, dup["event_id"], backend=cli_backend)],
                }
            )

    # Cross-sync_id duplicate cleanup: if a stable-ID desired event coexists with an
    # unclaimed hash-ID existing event on the same date, same source, same kind/tags,
    # same time, same number tokens, and high fuzzy similarity, delete the hash-ID duplicate.
    fuzzy_threshold = min(1.0, max(0.5, _cfg_float(_as_dict(config).get("fuzzy_dedup_threshold", 0.78), 0.78)))
    desired_sync_ids = {ev["sync_id"] for ev in desired}
    deleted_event_ids = {
        a.get("event_id") for a in actions if a.get("action") == "delete" and a.get("event_id")
    }
    for ev in desired:
        sid = ev["sync_id"]
        if _is_hash_sync_id(sid):
            continue
        ev_summary = ev.get("summary") or ""
        cand_norm, cand_subj, cand_body = _split_subject_and_body_for_fuzzy(ev_summary)
        cand_date = ev.get("target_date") or ""
        if not cand_norm or not cand_date:
            continue
        ev_kind = ev.get("kind")
        ev_family = _source_family(ev.get("source"))
        ev_is_notice = bool(NOTICE_TAG_RE.search(_norm_text(ev_summary)))
        ev_is_overdue = bool(OVERDUE_TAG_RE.search(_norm_text(ev_summary)))
        ev_all_day = bool(ev.get("all_day"))
        ev_time = _extract_start_hhmm_jst(ev.get("start"), ev_all_day)
        ev_numbers = re.findall(r"\d+", cand_norm)
        ev_due = _extract_due_suffix(ev_summary) if ev_kind == "assignment-overdue" else ""

        for ex_sid, ex in existing_map.items():
            if ex_sid in desired_sync_ids or not _is_hash_sync_id(ex_sid):
                continue
            if ex.get("kind") != ev_kind:
                continue
            if _source_family(ex.get("source")) != ev_family:
                continue
            if (ex.get("date") or "") != cand_date:
                continue
            if ev_due:
                ex_due = _extract_due_suffix(ex.get("summary"))
                if ex_due and ev_due != ex_due:
                    continue
            if bool(ex.get("is_notice_tag")) != ev_is_notice:
                continue
            if bool(ex.get("is_overdue_tag")) != ev_is_overdue:
                continue
            ex_all_day = bool(ex.get("all_day"))
            if ex_all_day != ev_all_day:
                continue
            if not ev_all_day and ev_time is not None and ex.get("start_hhmm") is not None and ex.get("start_hhmm") != ev_time:
                continue
            ex_norm, ex_subj, ex_body = ex.get("fuzzy_parts") or _split_subject_and_body_for_fuzzy(ex.get("summary"))
            if not ex_norm:
                continue
            if _subjects_conflict(cand_subj, ex_subj):
                continue
            if (ex.get("numbers") if "numbers" in ex else re.findall(r"\d+", ex_norm)) != ev_numbers:
                continue
            score = _fuzzy_pair_score(cand_norm, ex_norm)
            if (bool(cand_subj) != bool(ex_subj)) or (cand_subj and ex_subj and cand_subj == ex_subj):
                score = max(score, _fuzzy_pair_score(cand_body, ex_body))
            if score < fuzzy_threshold:
                continue

            for dup_entry in [ex] + list(ex.get("_extra_entries") or []):
                dup_eid = dup_entry.get("event_id")
                if not dup_eid or dup_eid in deleted_event_ids:
                    continue
                deleted_event_ids.add(dup_eid)
                counts["delete"] = counts.get("delete", 0) + 1
                actions.append(
                    {
                        "action": "delete",
                        "sync_id": ex_sid,
                        "event_id": dup_eid,
                        "summary": dup_entry.get("summary") or ev_summary,
                        "commands": [_build_delete_argv(cal_id, dup_eid, backend=cli_backend)],
                    }
                )

    return {
        "calendar_id": cal_id,
        "calendar_cli_backend": cli_backend,
        "run_date": collected.get("run_date"),
        "counts": counts,
        "actions": actions,
    }


def render_shell_commands(plan: Dict[str, Any]) -> str:
    lines = ["#!/usr/bin/env bash", "set -euo pipefail", ""]
    for item in plan.get("actions", []):
        for argv in item.get("commands", []):
            lines.append(" ".join(shlex.quote(arg) for arg in argv))
    return "\n".join(lines) + "\n"


def _is_delete_command(action_type: str, argv: List[str]) -> bool:
    if action_type == "delete":
        return True
    return any(tok in ("delete", "calendar.events.delete") for tok in argv[:4])


def _extract_json_error(stdout: str) -> str:
    s = (stdout or "").strip()
    if s.startswith("{") and s.endswith("}"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict) and obj.get("error"):
                return json.dumps(obj["error"], ensure_ascii=False)
        except Exception:
            pass
    return ""


def _is_auth_error_blob(stdout: str, stderr: str, returncode: int = 1) -> bool:
    s = (stdout or "").strip()
    if s.startswith("{") and s.endswith("}"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                if obj.get("status") == "not_connected":
                    return True
                err_val = obj.get("error")
                if err_val and AUTH_ERROR_RE.search(str(err_val)):
                    return True
        except Exception:
            pass
    if returncode == 0:
        return bool(AUTH_ERROR_RE.search(stderr or ""))
    return bool(AUTH_ERROR_RE.search(f"{stdout}\n{stderr}"))


def execute_sync_plan(
    plan: Dict[str, Any],
    *,
    runner: Optional[Callable[[List[str]], Any]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    max_retries: int = 2,
    max_workers: int = 3,
) -> Dict[str, Any]:
    if runner is None:
        def _default_runner(argv: List[str]) -> Any:
            return subprocess.run(argv, capture_output=True, text=True, timeout=30)
        runner = _default_runner

    executable = [
        item for item in plan.get("actions", [])
        if isinstance(item, dict) and (item.get("commands") or [])
    ]
    abort_event = threading.Event()
    lock = threading.Lock()
    stats = {"executed": 0, "succeeded": 0, "retries": 0, "tolerated_404": 0}
    failures: List[Dict[str, Any]] = []

    def _run_action(item: Dict[str, Any]) -> None:
        if abort_event.is_set():
            return
        action_type = str(item.get("action") or "")
        sync_id = str(item.get("sync_id") or "")
        with lock:
            if abort_event.is_set():
                return
            stats["executed"] += 1
        action_ok = True
        for argv in item.get("commands") or []:
            if abort_event.is_set():
                action_ok = False
                break
            if not isinstance(argv, list) or not argv:
                continue
            is_del = _is_delete_command(action_type, argv)
            cmd_ok = False
            for attempt in range(max_retries + 1):
                if abort_event.is_set():
                    break
                try:
                    proc = runner([str(a) for a in argv])
                    rc = int(getattr(proc, "returncode", 1))
                    stdout = str(getattr(proc, "stdout", "") or "")
                    stderr = str(getattr(proc, "stderr", "") or "")
                except Exception as exc:
                    rc, stdout, stderr = -1, "", f"{type(exc).__name__}: {exc}"

                blob = f"{stdout}\n{stderr}".strip()
                last_err = (stderr or stdout).strip()[:300]

                if _is_auth_error_blob(stdout, stderr, rc):
                    abort_event.set()
                    if stderr.strip() or stdout.strip():
                        print((stderr or stdout).strip(), file=sys.stderr)
                    with lock:
                        failures.append({"action": action_type, "sync_id": sync_id, "returncode": rc, "reason": "auth_error", "error": last_err})
                    action_ok = False
                    break

                if rc == 0:
                    json_err = _extract_json_error(stdout)
                    if not json_err:
                        cmd_ok = True
                        break
                    rc, blob, last_err = 1, f"{json_err}\n{stderr}".strip(), json_err[:300]

                if is_del and NOT_FOUND_RE.search(blob):
                    with lock:
                        stats["tolerated_404"] += 1
                    cmd_ok = True
                    break

                if attempt < max_retries and RETRYABLE_ERROR_RE.search(blob):
                    with lock:
                        stats["retries"] += 1
                    sleep_fn(float(1 << attempt) + random.uniform(0.0, 0.25))
                    continue

                if stderr.strip() or last_err:
                    print((stderr.strip() or last_err), file=sys.stderr)
                with lock:
                    failures.append({"action": action_type, "sync_id": sync_id, "returncode": rc, "reason": "command_failed", "error": last_err})
                action_ok = False
                break
            if abort_event.is_set() or not cmd_ok:
                break
        if action_ok and not abort_event.is_set():
            with lock:
                stats["succeeded"] += 1

    workers = 1 if len(executable) <= 1 else max(1, min(max_workers, len(executable)))
    if workers == 1:
        for item in executable:
            _run_action(item)
            if abort_event.is_set():
                break
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_run_action, item) for item in executable]
            concurrent.futures.wait(futs)

    return {
        "ok": (not abort_event.is_set()) and len(failures) == 0,
        "aborted_auth": abort_event.is_set(),
        "executed_actions": stats["executed"],
        "succeeded_actions": stats["succeeded"],
        "failed_actions": len(failures),
        "retries": stats["retries"],
        "tolerated_404": stats["tolerated_404"],
        "failures": failures,
    }


def format_3lines_summary(data_dir: Path, *, ai_failed_reason: str = "") -> str:
    col_path = data_dir / "collected.json"
    plan_path = data_dir / "sync_plan.json"

    total_fetched = 0
    unknown_dates: List[str] = []
    auth_warn: List[str] = []

    if col_path.exists():
        try:
            col = json.loads(col_path.read_text(encoding="utf-8"))
            assignments = col.get("assignments") or []
            events = col.get("events") or []
            total_fetched = len(assignments) + len(events)
            for a in assignments:
                if isinstance(a, dict) and a.get("title") and not _parse_date(a.get("due_date")):
                    unknown_dates.append(str(a.get("title")))
            for ev in events:
                if isinstance(ev, dict) and ev.get("title") and not _parse_date(ev.get("date")):
                    unknown_dates.append(str(ev.get("title")))
            for key, label in (("classi", "Classi"), ("loilo", "ロイロノート")):
                st = (col.get("sources") or {}).get(key) or {}
                if st.get("status") == "auth_required":
                    auth_warn.append(f"{label}要再ログイン")
                elif st.get("status") not in ("ok", None):
                    auth_warn.append(f"{label}取得異常({st.get('status')})")
            if col.get("ai_partial_failure"):
                auth_warn.append("AI解析一部保留（次回自動再試行）")
        except Exception:
            pass

    if ai_failed_reason and ai_failed_reason != "none":
        auth_warn.append(f"AI劣化運転({ai_failed_reason})")

    created = 0
    updated = 0
    deleted = 0
    skipped = 0
    changed_titles: List[str] = []
    if plan_path.exists():
        try:
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            counts = plan.get("counts") or {}
            created = int(counts.get("create", 0))
            updated = int(counts.get("update", 0)) + int(counts.get("replace", 0))
            deleted = int(counts.get("delete", 0))
            skipped = int(counts.get("skip", 0))
            for item in plan.get("actions") or []:
                if item.get("action") in ("create", "update", "replace") and item.get("summary"):
                    changed_titles.append(str(item["summary"]))
        except Exception:
            pass

    mods: List[str] = []
    if updated > 0:
        mods.append(f"更新{updated}件")
    if deleted > 0:
        mods.append(f"重複削除{deleted}件")
    reg_part = f"{created}件" if not mods else f"{created}件({'/'.join(mods)})"
    line1 = f"取得: {total_fetched}件 / 新規登録: {reg_part} / 重複スキップ: {skipped}件"
    line2 = "主な内容: " + (", ".join(changed_titles[:8]) if changed_titles else "新規予定なし")
    checks = auth_warn[:]
    if unknown_dates:
        checks.append("日付不明: " + ", ".join(unknown_dates[:5]))
    line3 = "要確認: " + (" / ".join(checks) if checks else "なし")
    return f"{line1}\n{line2}\n{line3}"


def summarize_run(data_dir: Path) -> str:
    res_path = data_dir / "last_agy_result.json"
    col_path = data_dir / "collected.json"
    plan_path = data_dir / "sync_plan.json"

    status = "UNKNOWN"
    response_blob = ""
    if res_path.exists():
        try:
            res = json.loads(res_path.read_text(encoding="utf-8"))
            status = str(res.get("status", "UNKNOWN"))
            response_blob = f"{res.get('response', '')}\n{res.get('error', '')}"
        except Exception:
            pass

    if re.search(
        r"gcalendar/google needs authentication|needs authentication.*gcalendar|gcalendar.*401|hatch_gws_cli.*(not_connected|401|insufficientPermissions)",
        response_blob,
        re.IGNORECASE,
    ):
        return "要再認証: Google Calendar (Google Calendar コネクタまたは gcalendar に再サインインしてください)"

    auth_warn: List[str] = []
    if col_path.exists():
        try:
            col = json.loads(col_path.read_text(encoding="utf-8"))
            for key, label in (("classi", "Classi"), ("loilo", "ロイロノート")):
                if (col.get("sources") or {}).get(key, {}).get("status") == "auth_required":
                    auth_warn.append(label)
        except Exception:
            pass

    counts: Dict[str, int] = {}
    if plan_path.exists():
        try:
            counts = json.loads(plan_path.read_text(encoding="utf-8")).get("counts", {})
        except Exception:
            pass

    if auth_warn:
        hints = []
        if "Classi" in auth_warn:
            hints.append(".env の CLASSI_ID/CLASSI_PASS を確認")
        if "ロイロノート" in auth_warn:
            hints.append("HEADLESS=false node fetch_school.js --login-loilo を実行")
        return f"要再ログイン: {', '.join(auth_warn)} ({' / '.join(hints)})"
    if status == "SUCCESS":
        c = counts.get("create", 0)
        u = counts.get("update", 0) + counts.get("replace", 0)
        s = counts.get("skip", 0)
        return f"同期完了: 新規{c}件 / 更新{u}件 / 変更なし{s}件"
    return f"同期ステータス: {status}"


def check_unchanged_scrape(data_dir: Path, config: Dict[str, Any], now_jst: Optional[dt.datetime] = None) -> Dict[str, Any]:
    raw_path = data_dir / "raw_scrape.json"
    state_path = data_dir / "last_synced_state.json"
    window = compute_sync_window(config, now_jst=now_jst)
    cur_summary_date = window["summary_date"]

    if not raw_path.exists() or not state_path.exists():
        return {"unchanged": False, "reason": "no_prior_state", "summary_date": cur_summary_date}
    try:
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
        prev = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return {"unchanged": False, "reason": "corrupt_state", "summary_date": cur_summary_date}

    cur_hash = raw.get("content_hash")
    if not cur_hash:
        return {"unchanged": False, "reason": "missing_content_hash", "summary_date": cur_summary_date}

    if (raw.get("classi") or {}).get("status") != "ok" or (raw.get("loilo") or {}).get("status") != "ok":
        return {"unchanged": False, "reason": "source_not_ok", "summary_date": cur_summary_date}

    cur_run_date = window["run_date"]
    prev_run_date = prev.get("run_date") or (str(prev.get("synced_at") or "")[:10] or None)
    if prev_run_date and not _parse_date(prev_run_date):
        prev_run_date = None
    run_date_ok = (not prev_run_date) or (prev_run_date == cur_run_date)
    is_same = prev.get("content_hash") == cur_hash and prev.get("summary_date") == cur_summary_date and run_date_ok
    return {
        "unchanged": is_same,
        "content_hash": cur_hash,
        "run_date": cur_run_date,
        "prev_run_date": prev_run_date,
        "summary_date": cur_summary_date,
        "prev_summary_date": prev.get("summary_date"),
    }


def record_synced_state(data_dir: Path, config: Dict[str, Any], now_jst: Optional[dt.datetime] = None) -> Dict[str, Any]:
    raw_path = data_dir / "raw_scrape.json"
    state_path = data_dir / "last_synced_state.json"
    window = compute_sync_window(config, now_jst=now_jst)
    content_hash = None
    if raw_path.exists():
        try:
            raw = json.loads(raw_path.read_text(encoding="utf-8"))
            if (raw.get("classi") or {}).get("status") != "ok" or (raw.get("loilo") or {}).get("status") != "ok":
                return {"skipped": True, "reason": "source_not_ok", "summary_date": window["summary_date"]}
            content_hash = raw.get("content_hash")
        except Exception:
            pass
    payload = {
        "content_hash": content_hash,
        "run_date": window["run_date"],
        "summary_date": window["summary_date"],
        "synced_at": window["now_jst"],
    }
    _atomic_write_text(state_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", mode=0o600)
    return payload


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Plan idempotent gcalendar mutations from collected school data")
    parser.add_argument("--config", type=Path, default=PROJECT_ROOT / "config.json")
    parser.add_argument("--collected", type=Path, default=PROJECT_ROOT / "data/collected.json")
    parser.add_argument("--existing", type=Path, default=PROJECT_ROOT / "data/existing_events.json")
    parser.add_argument("--out-plan", type=Path, default=PROJECT_ROOT / "data/sync_plan.json")
    parser.add_argument("--out-sh", type=Path, default=PROJECT_ROOT / "data/sync_commands.sh")
    parser.add_argument("--print-window", action="store_true", help="Print unified calendar sync window JSON and exit")
    parser.add_argument("--print-3lines", action="store_true", help="Print 3-line summary for Muse output")
    parser.add_argument("--summarize-run", action="store_true", help="Print a one-line notification summary for the latest run")
    parser.add_argument("--check-unchanged", action="store_true", help="Exit 0 if raw_scrape content_hash & summary_date are unchanged, else exit 1")
    parser.add_argument("--record-synced", action="store_true", help="Record current raw_scrape content_hash & summary_date as synced")
    parser.add_argument("--execute-plan", type=Path, default=None, help="Execute a sync_plan.json with per-action retry and 404 delete tolerance")
    args = parser.parse_args(argv)

    if args.execute_plan is not None:
        plan = json.loads(args.execute_plan.read_text(encoding="utf-8"))
        report = execute_sync_plan(plan)
        print(json.dumps(report, ensure_ascii=False))
        return 0 if report["ok"] else 1

    config = json.loads(args.config.read_text(encoding="utf-8"))
    data_dir = args.collected.parent

    if args.print_window:
        print(json.dumps(compute_sync_window(config), ensure_ascii=False, indent=2))
        return 0

    if args.print_3lines:
        print(format_3lines_summary(data_dir))
        return 0

    if args.summarize_run:
        print(summarize_run(data_dir))
        return 0

    if args.check_unchanged:
        info = check_unchanged_scrape(data_dir, config)
        print(json.dumps(info, ensure_ascii=False))
        return 0 if info.get("unchanged") else 1

    if args.record_synced:
        rec = record_synced_state(data_dir, config)
        print(json.dumps(rec, ensure_ascii=False))
        return 0

    collected = json.loads(args.collected.read_text(encoding="utf-8"))
    existing_raw = args.existing.read_text(encoding="utf-8").strip()
    existing_events = _extract_existing_events(json.loads(existing_raw)) if existing_raw else []

    plan = compute_sync_plan(collected, existing_events, config)
    _atomic_write_text(args.out_plan, json.dumps(plan, ensure_ascii=False, indent=2) + "\n", mode=0o600)
    _atomic_write_text(args.out_sh, render_shell_commands(plan), mode=0o600)

    print(json.dumps({"ok": True, "counts": plan["counts"], "out_plan": str(args.out_plan), "out_sh": str(args.out_sh)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
