#!/usr/bin/env python3
"""Shared deterministic helpers for school-sync (zero third-party dependencies)."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

JST = dt.timezone(dt.timedelta(hours=9))
DEFAULT_EVENING_ROLLOVER_HOUR = 18

_RECONCILE_TAG_PREFIX_RE = re.compile(
    r"^(?:\[(?:提出済|遅れ|Classi課題|ロイロ課題|学校課題|Classi|OCR要確認)\]\s*)+"
)
_DATE_YYYY_MM_DD_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[T ].*)?$")
_TIME_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::\d{2})?$")


def now_jst() -> dt.datetime:
    return dt.datetime.now(JST)


def parse_now_jst(now_str: str | None) -> dt.datetime:
    if not now_str:
        return now_jst()
    raw = str(now_str).strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=JST)
    return parsed.astimezone(JST)


def cfg_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def cfg_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def cfg_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no", ""):
            return False
    return default


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def get_rollover_hour(config: dict[str, Any]) -> int:
    ms = as_dict(config.get("morning_summary"))
    raw_val = ms.get(
        "evening_rollover_hour",
        config.get("evening_rollover_hour", DEFAULT_EVENING_ROLLOVER_HOUR),
    )
    return min(23, max(0, cfg_int(raw_val, DEFAULT_EVENING_ROLLOVER_HOUR)))


def compute_summary_date(now: dt.datetime, rollover_hour: int) -> str:
    target = now.date()
    if now.hour >= rollover_hour:
        target = target + dt.timedelta(days=1)
    return target.isoformat()


def atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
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


def atomic_write_json(path: Path, data: Any, *, compact: bool = False, mode: int = 0o600) -> None:
    if compact:
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n"
    else:
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, payload, mode=mode)


def load_json_strict_dict(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:
        print(f"ERROR: failed to load {path.name} ({type(exc).__name__})", file=sys.stderr)
        return None
    if not isinstance(data, dict):
        print(f"ERROR: {path.name} is not a JSON object", file=sys.stderr)
        return None
    return data


def load_json_safe(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as exc:
        print(
            f"WARN: failed to load {path.name} ({type(exc).__name__}); fallback to default",
            file=sys.stderr,
        )
        return default


def valid_date_str(value: Any) -> str | None:
    if not value:
        return None
    m = _DATE_YYYY_MM_DD_RE.match(str(value).strip())
    if not m:
        return None
    try:
        parsed = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    return parsed.isoformat() if 2000 <= parsed.year <= 2100 else None


def valid_time_str(value: Any) -> str | None:
    if not value:
        return None
    m = _TIME_HHMM_RE.match(str(value).strip())
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour == 24 and minute == 0:
        return "23:59"
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return f"{hour:02d}:{minute:02d}"
    return None


def norm_display_text(value: Any) -> str:
    """Display-safe normalization: preserve Roman numerals (e.g. 数学Ⅰ) while collapsing whitespace."""
    if not value:
        return ""
    return re.sub(r"\s+", " ", str(value).strip())


def norm_compare_text(value: Any) -> str:
    """Comparison/hash normalization using NFKC."""
    if not value:
        return ""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(value)).strip())


def strip_subject_prefix(title: str, subject: str) -> str:
    out = (title or "").strip()
    subj = (subject or "").strip()
    if not out or not subj:
        return out
    escaped = re.escape(subj)
    pattern = re.compile(rf"^{escaped}\s*(?:[:：/／\-－—]\s*|\s+)")
    while True:
        nxt = pattern.sub("", out, count=1).strip()
        if not nxt or nxt == out:
            break
        out = nxt
    return out


def _norm_reconcile_text(value: Any) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or "")).strip()).lower()


def _norm_reconcile_title(title: Any, subject: Any) -> str:
    cleaned = _RECONCILE_TAG_PREFIX_RE.sub("", str(title or "").strip()).strip()
    cleaned = strip_subject_prefix(cleaned, str(subject or "").strip())
    cleaned = _RECONCILE_TAG_PREFIX_RE.sub("", cleaned).strip()
    return _norm_reconcile_text(cleaned)


def reconcile_timeline_assignments(assignments: list[Any]) -> list[dict[str, Any]]:
    """Single source of truth: reconcile loilo_timeline assignments against loilo_submission boxes."""
    submission_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in assignments:
        if not isinstance(item, dict):
            continue
        src = norm_compare_text(item.get("source")).lower()
        due = valid_date_str(item.get("due_date"))
        if src != "loilo_submission" or not due:
            continue
        if "submission_verified" in item and not cfg_bool(item.get("submission_verified")):
            continue
        subj_key = _norm_reconcile_text(item.get("subject"))
        submission_groups.setdefault((subj_key, due), []).append(item)

    reconciled: list[dict[str, Any]] = []
    for item in assignments:
        if not isinstance(item, dict):
            continue
        src = norm_compare_text(item.get("source")).lower()
        if src != "loilo_timeline":
            reconciled.append(item)
            continue

        updated = dict(item)
        due = valid_date_str(updated.get("due_date"))
        subj_key = _norm_reconcile_text(updated.get("subject"))
        candidates = submission_groups.get((subj_key, due), []) if due else []
        matched: list[dict[str, Any]] = []
        if candidates:
            tl_norm = _norm_reconcile_title(updated.get("title"), updated.get("subject"))
            tl_nums = set(re.findall(r"\d+", tl_norm))
            for box in candidates:
                box_norm = _norm_reconcile_title(box.get("title"), box.get("subject"))
                box_nums = set(re.findall(r"\d+", box_norm))
                if (
                    box_nums
                    and tl_nums
                    and (box_nums.issubset(tl_nums) or tl_nums.issubset(box_nums))
                ) or (
                    len(box_norm) >= 3
                    and len(tl_norm) >= 3
                    and (box_norm in tl_norm or tl_norm in box_norm)
                ):
                    matched.append(box)

        if matched:
            all_submitted = all(cfg_bool(b.get("submitted", False)) for b in matched)
            updated["submission_verified"] = True
            if all_submitted:
                updated["submitted"] = True
            else:
                unsubmitted_boxes = [b for b in matched if not cfg_bool(b.get("submitted", False))]
                if unsubmitted_boxes and all(str(b.get("external_id") or "").strip() for b in unsubmitted_boxes):
                    updated["reconciled_external_ids"] = list(
                        dict.fromkeys(str(b.get("external_id") or "").strip() for b in unsubmitted_boxes)
                    )
        else:
            updated["submission_verified"] = False
        reconciled.append(updated)
    return reconciled
