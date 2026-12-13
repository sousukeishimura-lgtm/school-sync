#!/usr/bin/env python3
"""
school-sync pre_processor.py
- 3状態判定 (noop / summary_only / needs_prepare)
- 構造化ソースの0トークンバイパス
- アイテム単位SHA-256キャッシュ (TTL 30日 / LRU 500件 / ネガティブキャッシュ / 権限600アトミック書込)
- ref_id 出力圧縮・メタデータ復元・[OCR要確認]自動付与
- 時間割の動的注入・時限→時刻の後段補完・長文テキストのキーワード優先スマートトリミング
- AI失敗時のグレースフル・デグラデーション・PIIゼロのMETRICSログ出力
Python 3 標準ライブラリのみで動作。
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
DEFAULT_CACHE_TTL_DAYS = 30
DEFAULT_CACHE_MAX_ITEMS = 500
DEFAULT_MAX_ITEM_CHARS = 800
DEFAULT_EVENING_ROLLOVER_HOUR = 18

JST = dt.timezone(dt.timedelta(hours=9))

DEFAULT_PERIOD_TIMES: dict[str, tuple[str, str]] = {
    "1": ("08:50", "09:40"),
    "2": ("09:50", "10:40"),
    "3": ("10:50", "11:40"),
    "4": ("11:50", "12:40"),
    "5": ("13:25", "14:15"),
    "6": ("14:25", "15:15"),
    "7": ("15:25", "16:15"),
}

TIMETABLE_TRIGGER_RE = re.compile(
    r"(時間割変更|授業変更|時程変更|特別時程|補習|教室変更|自習|[1-7１-７]限|担当)"
)

IMPORTANT_LINE_RE = re.compile(
    r"(\d{1,2}[/／月]\d{1,2}|明日|明後日|来週|今週|[月火水木金土日]曜|"
    r"提出|締切|締め切り|期限|まで|持参|持ち物|準備|テスト|小テスト|考査|"
    r"範囲|変更|中止|延期|補習|集合|アンケート|課題|ワーク|プリント)"
)

VOLATILE_NOISE_RE = re.compile(
    r"(既読\s*\d+\s*人?|未読\s*\d+\s*件?|\d+\s*件のコメント|閲覧数\s*\d+)"
)

OCR_BLOCK_RE = re.compile(
    r"\[画像OCR\s*(?:\(conf:(\d+|N/A)\))?:\s*<ocr_text>.*?</ocr_text>\]",
    re.DOTALL,
)

TIMELINE_HEADER_RE = re.compile(
    r"^\s*(?:(?:\d{4}[/-])?\d{1,2}[/-]\d{1,2}(?:\s+\d{1,2}:\d{2})?)\s*\([^)]*->[^)]*\)\s*"
)

TIMELINE_DATE_PREFIX_RE = re.compile(
    r"^\s*((?:\d{4}[/-])?\d{1,2}[/-]\d{1,2}(?:\s+\d{1,2}:\d{2})?)"
)


def now_jst() -> dt.datetime:
    return dt.datetime.now(JST)


def compute_summary_date(now: dt.datetime, rollover_hour: int) -> str:
    target = now.date()
    if now.hour >= rollover_hour:
        target = target + dt.timedelta(days=1)
    return target.isoformat()


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(path.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_json_safe(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        print(f"WARN: failed to load {path.name} ({type(exc).__name__}); fallback to default", file=sys.stderr)
        return default


def normalize_for_hash(text: str) -> str:
    cleaned = VOLATILE_NOISE_RE.sub("", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def compute_item_hash(source: str, subject: str, text: str, external_id: str = "") -> str:
    payload = f"{source}|{subject}|{external_id}|{normalize_for_hash(text)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def smart_trim(text: str, max_chars: int = DEFAULT_MAX_ITEM_CHARS) -> str:
    if not text:
        return ""
    lines = []
    seen = set()
    for raw_line in text.splitlines():
        line = re.sub(r"[ \t\u3000]+", " ", raw_line).strip()
        if not line or line in seen:
            continue
        seen.add(line)
        lines.append(line)

    joined = "\n".join(lines)
    if len(joined) <= max_chars:
        return joined

    important = [ln for ln in lines if IMPORTANT_LINE_RE.search(ln)]
    normal = [ln for ln in lines if not IMPORTANT_LINE_RE.search(ln)]

    selected: list[str] = []
    total = 0
    for ln in important + normal:
        cost = len(ln) + (1 if selected else 0)
        if total + cost <= max_chars - 6:
            selected.append(ln)
            total += cost
        elif not selected:
            selected.append(ln[: max_chars - 6])
            break

    order = {ln: idx for idx, ln in enumerate(lines)}
    selected.sort(key=lambda ln: order.get(ln, 10**9))
    result = "\n".join(selected)
    if len(result) > max_chars - 6:
        result = result[: max_chars - 6]
    return result + "\n…(省略)"


def extract_timetable_hint(timetable_path: Path | None, texts: list[str], today: dt.date) -> str | None:
    if not timetable_path or not timetable_path.exists():
        return None
    if not any(TIMETABLE_TRIGGER_RE.search(t) for t in texts):
        return None

    content = timetable_path.read_text(encoding="utf-8")
    weekday_ja = ["月", "火", "水", "木", "金", "土", "日"]
    target_days = {weekday_ja[today.weekday()], weekday_ja[(today.weekday() + 1) % 7]}

    joined = "\n".join(texts)
    for d in weekday_ja:
        if f"{d}曜" in joined or f"({d})" in joined or f"（{d}）" in joined:
            target_days.add(d)

    matched_lines = [
        ln.strip()
        for ln in content.splitlines()
        if ln.strip() and (any(d in ln for d in target_days) or ln.startswith("| 時限") or ln.startswith("#"))
    ]
    hint = "\n".join(matched_lines)
    return hint[:1200] if hint else content[:1200]


def normalize_subject(title: str, aliases: dict[str, str]) -> str:
    out = title
    for src, dst in aliases.items():
        if src and src in out:
            out = out.replace(src, dst)
    return out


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


def collapse_duplicate_subject_prefix(title: str, subject: str) -> str:
    out = (title or "").strip()
    subj = (subject or "").strip()
    if not out or not subj:
        return out
    escaped = re.escape(subj)
    dup_pattern = re.compile(rf"^({escaped}\s*[:：/／\-－—]\s*)(?:{escaped}\s*[:：/／\-－—]\s*)+")
    return dup_pattern.sub(r"\1", out, count=1).strip()


def apply_period_time(item: dict[str, Any], period_times: dict[str, tuple[str, str]]) -> dict[str, Any]:
    period = item.get("period")
    if period is None:
        return item
    key = str(period).strip()
    if key in period_times:
        start_t, end_t = period_times[key]
        if not item.get("start_time"):
            item["start_time"] = start_t
        if not item.get("end_time"):
            item["end_time"] = end_t
    return item


def prune_cache(cache: dict[str, Any], now: dt.datetime, ttl_days: int, max_items: int) -> dict[str, Any]:
    entries = cache.get("entries", {})
    if not isinstance(entries, dict):
        entries = {}

    cutoff = now - dt.timedelta(days=ttl_days)
    kept: dict[str, dict[str, Any]] = {}
    for k, v in entries.items():
        if not isinstance(v, dict) or v.get("schemaVersion") != SCHEMA_VERSION:
            continue
        ts_str = v.get("lastAccessedAt", "")
        try:
            ts = dt.datetime.fromisoformat(ts_str)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=JST)
        except Exception:
            ts = now
        if ts >= cutoff:
            kept[k] = v

    if len(kept) > max_items:
        sorted_keys = sorted(kept.keys(), key=lambda k: kept[k].get("lastAccessedAt", ""))
        for old_k in sorted_keys[: len(kept) - max_items]:
            del kept[old_k]

    return {"schemaVersion": SCHEMA_VERSION, "entries": kept}


def _extract_due_from_deadline(
    sub: dict[str, Any],
) -> tuple[str | None, str | None, str]:
    due_date = sub.get("due_date") or sub.get("deadline_date")
    due_time = sub.get("due_time") or sub.get("deadline_time")
    deadline_raw = str(sub.get("deadline_text") or sub.get("deadline") or "").strip()
    if not due_date and deadline_raw:
        m = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", deadline_raw)
        if m:
            due_date = f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    if not due_time and deadline_raw:
        tm = re.search(r"(\d{1,2}):(\d{2})", deadline_raw)
        if tm:
            due_time = f"{int(tm.group(1)):02d}:{int(tm.group(2)):02d}"
    return (str(due_date) if due_date else None), (str(due_time) if due_time else None), deadline_raw


def _parse_timeline_entry_str(entry: str) -> tuple[str, bool, int | None]:
    text = entry.strip()
    posted_at = ""
    dm = TIMELINE_DATE_PREFIX_RE.match(text)
    if dm:
        posted_at = dm.group(1).replace("/", "-")

    ocr_matches = list(OCR_BLOCK_RE.finditer(text))
    if not ocr_matches:
        return posted_at, False, None

    ocr_conf: int | None = None
    for m in ocr_matches:
        conf_str = m.group(1)
        if conf_str and conf_str.isdigit():
            ocr_conf = int(conf_str)
            break

    without_ocr = OCR_BLOCK_RE.sub("", text).strip()
    without_header = TIMELINE_HEADER_RE.sub("", without_ocr).strip()
    substantial_body = re.sub(r"[\s:：・\-/()（）]+", "", without_header)
    is_ocr_only = not bool(substantial_body)
    return posted_at, is_ocr_only, ocr_conf


def extract_items_from_raw(raw: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    bypassed_assignments: list[dict[str, Any]] = []
    unstructured_items: list[dict[str, Any]] = []

    # 1. ロイロノート
    loilo = raw.get("loilo", {})
    if isinstance(loilo, dict) and loilo.get("status", "ok") == "ok":
        # 実仕様: フラット構造 (active_submissions / recent_timeline)
        for sub in loilo.get("active_submissions") or []:
            if not isinstance(sub, dict):
                continue
            subject = str(sub.get("course") or sub.get("subject") or "").strip()
            title = str(sub.get("title") or "").strip()
            if not title:
                continue
            due_date, due_time, deadline_raw = _extract_due_from_deadline(sub)
            if due_date:
                clean_title = re.sub(r"^\[ロイロ課題\]\s*", "", title).strip()
                clean_title = strip_subject_prefix(clean_title, subject)
                full_title = f"[ロイロ課題] {subject}: {clean_title}" if subject else f"[ロイロ課題] {clean_title}"
                bypassed_assignments.append(
                    {
                        "source": "loilo_submission",
                        "external_id": str(sub.get("external_id") or sub.get("id") or ""),
                        "subject": subject,
                        "title": full_title,
                        "due_date": due_date,
                        "due_time": due_time,
                        "submitted": bool(sub.get("submitted", False)),
                        "url": str(sub.get("url") or ""),
                        "details": deadline_raw,
                    }
                )
            else:
                unstructured_items.append(
                    {
                        "source": "loilo_submission",
                        "subject": subject,
                        "posted_at": "",
                        "external_id": str(sub.get("external_id") or sub.get("id") or ""),
                        "url": str(sub.get("url") or ""),
                        "is_ocr_only": False,
                        "ocr_conf": None,
                        "text": f"提出箱: {title} / 締切表記: {deadline_raw}",
                    }
                )

        for course_tl in loilo.get("recent_timeline") or []:
            if not isinstance(course_tl, dict):
                continue
            subject = str(course_tl.get("course") or course_tl.get("subject") or "").strip()
            for entry in course_tl.get("entries") or []:
                if not isinstance(entry, str) or not entry.strip():
                    continue
                posted_at, is_ocr_only, ocr_conf = _parse_timeline_entry_str(entry)
                unstructured_items.append(
                    {
                        "source": "loilo_timeline",
                        "subject": subject,
                        "posted_at": posted_at,
                        "external_id": "",
                        "url": "",
                        "is_ocr_only": is_ocr_only,
                        "ocr_conf": ocr_conf,
                        "text": entry.strip(),
                    }
                )

        # 後方互換: courses 配列形式
        for course in loilo.get("courses") or []:
            if not isinstance(course, dict):
                continue
            subject = str(course.get("name") or course.get("subject") or "").strip()

            # 提出箱（構造化バイパス対象）
            for sub in course.get("submissions") or []:
                if not isinstance(sub, dict):
                    continue
                title = str(sub.get("title") or "").strip()
                if not title:
                    continue
                due_date, due_time, deadline_raw = _extract_due_from_deadline(sub)

                if due_date:
                    full_title = f"[ロイロ課題] {subject}: {title}" if subject else f"[ロイロ課題] {title}"
                    bypassed_assignments.append(
                        {
                            "source": "loilo_submission",
                            "external_id": str(sub.get("external_id") or sub.get("id") or ""),
                            "subject": subject,
                            "title": full_title,
                            "due_date": due_date,
                            "due_time": due_time,
                            "submitted": bool(sub.get("submitted", False)),
                            "url": str(sub.get("url") or ""),
                            "details": deadline_raw,
                        }
                    )
                else:
                    unstructured_items.append(
                        {
                            "source": "loilo_submission",
                            "subject": subject,
                            "posted_at": "",
                            "external_id": str(sub.get("external_id") or sub.get("id") or ""),
                            "url": str(sub.get("url") or ""),
                            "is_ocr_only": False,
                            "ocr_conf": None,
                            "text": f"提出箱: {title} / 締切表記: {deadline_raw}",
                        }
                    )

            # タイムライン（非構造化対象）
            for entry in course.get("timeline") or []:
                if not isinstance(entry, dict):
                    continue
                body = str(entry.get("text") or entry.get("direct_text") or entry.get("body") or "").strip()
                ocr = str(entry.get("ocr_text") or "").strip()
                ocr_conf = entry.get("ocr_conf")
                is_ocr_only = (not bool(body)) and bool(ocr)
                parts = []
                if body:
                    parts.append(f"<card_text>{body}</card_text>")
                if ocr:
                    conf_label = f" (conf:{ocr_conf})" if ocr_conf is not None else ""
                    parts.append(f"[画像OCR{conf_label}: <ocr_text>{ocr}</ocr_text>]")
                combined = "\n".join(parts).strip()
                if not combined:
                    continue
                unstructured_items.append(
                    {
                        "source": "loilo_timeline",
                        "subject": subject,
                        "posted_at": str(entry.get("posted_at") or entry.get("date") or ""),
                        "external_id": str(entry.get("external_id") or entry.get("id") or ""),
                        "url": str(entry.get("url") or ""),
                        "is_ocr_only": is_ocr_only,
                        "ocr_conf": ocr_conf,
                        "text": combined,
                    }
                )

    # 2. Classi
    classi = raw.get("classi", {})
    if isinstance(classi, dict) and classi.get("status", "ok") == "ok":
        sections = classi.get("sections") or {}
        if isinstance(sections, dict):
            for sec_name, sec_items in sections.items():
                if isinstance(sec_items, str) and sec_items.strip():
                    unstructured_items.append(
                        {
                            "source": f"classi_{sec_name}",
                            "subject": sec_name,
                            "posted_at": "",
                            "external_id": "",
                            "url": "",
                            "is_ocr_only": False,
                            "ocr_conf": None,
                            "text": sec_items.strip(),
                        }
                    )
                elif isinstance(sec_items, dict):
                    text = str(sec_items.get("text") or "").strip()
                    if text:
                        unstructured_items.append(
                            {
                                "source": f"classi_{sec_name}",
                                "subject": sec_name,
                                "posted_at": "",
                                "external_id": "",
                                "url": str(sec_items.get("url") or ""),
                                "is_ocr_only": False,
                                "ocr_conf": None,
                                "text": text,
                            }
                        )
                elif isinstance(sec_items, list):
                    for idx, entry in enumerate(sec_items):
                        if isinstance(entry, str):
                            text = entry.strip()
                            if text:
                                unstructured_items.append(
                                    {
                                        "source": f"classi_{sec_name}",
                                        "subject": sec_name,
                                        "posted_at": "",
                                        "external_id": f"{sec_name}_{idx}",
                                        "url": "",
                                        "is_ocr_only": False,
                                        "ocr_conf": None,
                                        "text": text,
                                    }
                                )
                        elif isinstance(entry, dict):
                            title = str(entry.get("title") or "").strip()
                            body = str(entry.get("body") or entry.get("text") or "").strip()
                            due_date = entry.get("due_date")
                            if sec_name in ("webtest", "questionnaire", "calendar_todo") and title and due_date:
                                bypassed_assignments.append(
                                    {
                                        "source": f"classi_{sec_name}",
                                        "external_id": str(entry.get("external_id") or entry.get("id") or ""),
                                        "subject": sec_name,
                                        "title": f"[Classi] {title}",
                                        "due_date": str(due_date),
                                        "due_time": entry.get("due_time"),
                                        "submitted": bool(entry.get("submitted", False)),
                                        "url": str(entry.get("url") or ""),
                                        "details": body[:200],
                                    }
                                )
                                continue
                            combined = f"{title}\n{body}".strip()
                            if combined:
                                unstructured_items.append(
                                    {
                                        "source": f"classi_{sec_name}",
                                        "subject": str(entry.get("group") or sec_name),
                                        "posted_at": str(entry.get("posted_at") or entry.get("date") or ""),
                                        "external_id": str(entry.get("external_id") or entry.get("id") or ""),
                                        "url": str(entry.get("url") or ""),
                                        "is_ocr_only": False,
                                        "ocr_conf": None,
                                        "text": combined,
                                    }
                                )

    return bypassed_assignments, unstructured_items


def parse_ai_json_text(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end >= start:
        text = text[start : end + 1]
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ValueError("AI output JSON must contain a 'results' list")
    return data


def cmd_check_state(args: argparse.Namespace) -> int:
    raw = load_json_safe(Path(args.raw), {})
    last_state = load_json_safe(Path(args.last_state), {})
    config = load_json_safe(Path(args.config), {})

    rollover = int(config.get("evening_rollover_hour", DEFAULT_EVENING_ROLLOVER_HOUR))
    now = dt.datetime.fromisoformat(args.now) if args.now else now_jst()
    if now.tzinfo is None:
        now = now.replace(tzinfo=JST)
    summary_date = compute_summary_date(now, rollover)

    cur_hash = str(raw.get("content_hash") or "")
    prev_hash = str(last_state.get("content_hash") or "")
    prev_summary_date = str(last_state.get("summary_date") or "")

    classi_ok = isinstance(raw.get("classi"), dict) and raw["classi"].get("status") == "ok"
    loilo_ok = isinstance(raw.get("loilo"), dict) and raw["loilo"].get("status") == "ok"
    both_ok = classi_ok and loilo_ok

    if args.force:
        state = "needs_prepare"
    elif both_ok and cur_hash and cur_hash == prev_hash and summary_date == prev_summary_date:
        state = "noop"
    elif both_ok and cur_hash and cur_hash == prev_hash and summary_date != prev_summary_date:
        state = "summary_only"
    else:
        state = "needs_prepare"

    print(
        json.dumps(
            {
                "state": state,
                "summary_date": summary_date,
                "content_hash": cur_hash,
                "both_ok": both_ok,
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_prepare(args: argparse.Namespace) -> int:
    raw = load_json_safe(Path(args.raw), {})
    config = load_json_safe(Path(args.config), {})
    cache_path = Path(args.cache)
    now = dt.datetime.fromisoformat(args.now) if args.now else now_jst()
    if now.tzinfo is None:
        now = now.replace(tzinfo=JST)

    ttl_days = int(config.get("parsed_cache_ttl_days", DEFAULT_CACHE_TTL_DAYS))
    max_items = int(config.get("parsed_cache_max_items", DEFAULT_CACHE_MAX_ITEMS))
    max_chars = int(config.get("max_item_chars", DEFAULT_MAX_ITEM_CHARS))

    cache = prune_cache(load_json_safe(cache_path, {}), now, ttl_days, max_items)
    entries = cache["entries"]

    bypassed_assignments, unstructured_items = extract_items_from_raw(raw)

    cached_assignments: list[dict[str, Any]] = []
    cached_events: list[dict[str, Any]] = []
    cached_notices: list[dict[str, Any]] = []
    ai_items: list[dict[str, Any]] = []
    ref_map: dict[str, dict[str, Any]] = {}

    cached_count = 0
    for item in unstructured_items:
        item_hash = compute_item_hash(
            item["source"], item["subject"], item["text"], item.get("external_id", "")
        )
        if item_hash in entries:
            cached_count += 1
            entry = entries[item_hash]
            entry["lastAccessedAt"] = now.isoformat()
            cached_assignments.extend(entry.get("assignments", []))
            cached_events.extend(entry.get("events", []))
            cached_notices.extend(entry.get("notices", []))
        else:
            ref_id = len(ai_items) + 1
            ai_items.append(
                {
                    "ref_id": ref_id,
                    "source": item["source"],
                    "subject": item["subject"],
                    "posted_at": item["posted_at"],
                    "is_ocr_only": item["is_ocr_only"],
                    "ocr_conf": item["ocr_conf"],
                    "text": smart_trim(item["text"], max_chars=max_chars),
                }
            )
            ref_map[str(ref_id)] = {
                "item_hash": item_hash,
                "source": item["source"],
                "subject": item["subject"],
                "posted_at": item.get("posted_at", ""),
                "external_id": item.get("external_id", ""),
                "url": item.get("url", ""),
                "is_ocr_only": item["is_ocr_only"],
                "ocr_conf": item["ocr_conf"],
            }

    atomic_write_json(cache_path, cache)

    needs_ai = len(ai_items) > 0
    classi_raw = raw.get("classi") if isinstance(raw.get("classi"), dict) else {}
    loilo_raw = raw.get("loilo") if isinstance(raw.get("loilo"), dict) else {}
    run_date = str(raw.get("run_date") or now.date().isoformat())
    sources_obj = {
        "classi": {
            "status": str(classi_raw.get("status", "unknown")),
            "detail": str(classi_raw.get("detail", "")),
        },
        "loilo": {
            "status": str(loilo_raw.get("status", "unknown")),
            "detail": str(loilo_raw.get("detail", "")),
        },
    }
    meta = {
        "collected_at": now.isoformat(),
        "run_date": run_date,
        "sources": sources_obj,
        "metrics": {
            "items_total": len(bypassed_assignments) + len(unstructured_items),
            "items_bypassed": len(bypassed_assignments),
            "items_cached": cached_count,
            "items_sent_to_ai": len(ai_items),
        },
        "bypassed_assignments": bypassed_assignments,
        "cached_assignments": cached_assignments,
        "cached_events": cached_events,
        "cached_notices": cached_notices,
        "ref_map": ref_map,
    }
    atomic_write_json(Path(args.out_meta), meta)

    ai_input_chars = 0
    if needs_ai:
        ai_payload: dict[str, Any] = {
            "today_jst": now.date().isoformat(),
            "items": ai_items,
        }
        timetable_path = Path(args.timetable) if args.timetable else None
        hint = extract_timetable_hint(timetable_path, [x["text"] for x in ai_items], now.date())
        if hint:
            ai_payload["timetable_hint"] = hint
        atomic_write_json(Path(args.out_input), ai_payload)
        ai_input_chars = len(json.dumps(ai_payload, ensure_ascii=False))
    else:
        collected = {
            "collected_at": now.isoformat(),
            "run_date": run_date,
            "sources": sources_obj,
            "assignments": bypassed_assignments + cached_assignments,
            "events": cached_events,
            "notices": cached_notices[:10],
        }
        atomic_write_json(Path(args.out_collected), collected)
        print(
            f"METRICS: mode=bypass_only items_total={meta['metrics']['items_total']} "
            f"items_bypassed={meta['metrics']['items_bypassed']} "
            f"items_cached={meta['metrics']['items_cached']} "
            f"items_sent_to_ai=0 ai_input_chars=0 ai_output_chars=0",
            file=sys.stderr,
        )

    print(
        json.dumps(
            {
                "needs_ai": needs_ai,
                "mode": "ai_called" if needs_ai else "bypass_only",
                "items_sent_to_ai": len(ai_items),
                "ai_input_chars": ai_input_chars,
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    meta = load_json_safe(Path(args.meta), {})
    config = load_json_safe(Path(args.config), {})
    cache_path = Path(args.cache)
    now = dt.datetime.fromisoformat(args.now) if args.now else now_jst()
    if now.tzinfo is None:
        now = now.replace(tzinfo=JST)

    ttl_days = int(config.get("parsed_cache_ttl_days", DEFAULT_CACHE_TTL_DAYS))
    max_items = int(config.get("parsed_cache_max_items", DEFAULT_CACHE_MAX_ITEMS))
    aliases = config.get("subject_aliases") or {}
    period_times = {**DEFAULT_PERIOD_TIMES}
    for k, v in (config.get("period_times") or {}).items():
        if isinstance(v, list) and len(v) == 2:
            period_times[str(k)] = (str(v[0]), str(v[1]))

    cache = prune_cache(load_json_safe(cache_path, {}), now, ttl_days, max_items)
    entries = cache["entries"]

    new_assignments: list[dict[str, Any]] = []
    new_events: list[dict[str, Any]] = []
    new_notices: list[dict[str, Any]] = []

    ai_partial_failure = False
    ai_output_chars = 0

    if args.ai_failed:
        ai_partial_failure = True
    else:
        try:
            raw_ai_text = Path(args.ai_output).read_text(encoding="utf-8")
            ai_output_chars = len(raw_ai_text)
            parsed = parse_ai_json_text(raw_ai_text)
        except Exception as exc:
            print(f"WARN: AI output parse failed ({type(exc).__name__}); falling back to partial sync", file=sys.stderr)
            ai_partial_failure = True
            parsed = {"results": []}

        if not ai_partial_failure:
            ref_map = meta.get("ref_map") or {}
            processed_refs: set[str] = set()

            for res in parsed.get("results", []):
                if not isinstance(res, dict):
                    continue
                ref_key = str(res.get("ref_id", ""))
                ref_meta = ref_map.get(ref_key)
                if not ref_meta:
                    continue
                processed_refs.add(ref_key)

                def _enrich_title(raw_title: Any, *, subject: str = "", strip_subject: bool = False) -> str:
                    title = normalize_subject(str(raw_title or "").strip(), aliases)
                    if strip_subject:
                        title = re.sub(r"^\[(?:ロイロ課題|Classi課題|Classi)\]\s*", "", title).strip()
                        title = strip_subject_prefix(title, subject)
                    elif subject:
                        title = collapse_duplicate_subject_prefix(title, subject)
                    if ref_meta.get("is_ocr_only") and title and not title.startswith("[OCR要確認]"):
                        title = f"[OCR要確認] {title}"
                    return title

                def enrich_assignment(obj: dict[str, Any]) -> dict[str, Any]:
                    details = str(obj.get("details") or obj.get("note") or obj.get("notes") or "").strip()
                    subject = normalize_subject(str(obj.get("subject") or ref_meta.get("subject") or "").strip(), aliases)
                    return {
                        "source": ref_meta["source"],
                        "external_id": str(obj.get("external_id") or ref_meta.get("external_id") or ""),
                        "subject": subject,
                        "title": _enrich_title(obj.get("title"), subject=subject, strip_subject=True),
                        "due_date": obj.get("due_date"),
                        "due_time": obj.get("due_time"),
                        "submitted": bool(obj.get("submitted", False)),
                        "url": str(obj.get("url") or ref_meta.get("url") or ""),
                        "details": details,
                    }

                def enrich_event(obj: dict[str, Any]) -> dict[str, Any]:
                    tmp = apply_period_time(dict(obj), period_times)
                    details = str(tmp.get("details") or tmp.get("note") or tmp.get("notes") or "").strip()
                    subject = normalize_subject(str(ref_meta.get("subject") or "").strip(), aliases)
                    return {
                        "source": ref_meta["source"],
                        "external_id": str(tmp.get("external_id") or ref_meta.get("external_id") or ""),
                        "category": str(tmp.get("category") or "学校情報"),
                        "title": _enrich_title(tmp.get("title"), subject=subject, strip_subject=False),
                        "date": tmp.get("date"),
                        "end_date": tmp.get("end_date"),
                        "start_time": tmp.get("start_time"),
                        "end_time": tmp.get("end_time"),
                        "url": str(tmp.get("url") or ref_meta.get("url") or ""),
                        "details": details,
                    }

                def enrich_notice(obj: dict[str, Any]) -> dict[str, Any]:
                    summary = str(obj.get("summary") or obj.get("note") or obj.get("details") or "").strip()
                    subject = normalize_subject(str(ref_meta.get("subject") or "").strip(), aliases)
                    posted_date = str(
                        obj.get("posted_date")
                        or ref_meta.get("posted_at")
                        or meta.get("run_date")
                        or now.date().isoformat()
                    )
                    return {
                        "source": ref_meta["source"],
                        "title": _enrich_title(obj.get("title"), subject=subject, strip_subject=False),
                        "posted_date": posted_date,
                        "summary": summary,
                        "url": str(obj.get("url") or ref_meta.get("url") or ""),
                    }

                item_assignments = [enrich_assignment(a) for a in (res.get("assignments") or []) if isinstance(a, dict)]
                item_events = [enrich_event(e) for e in (res.get("events") or []) if isinstance(e, dict)]
                item_notices = [enrich_notice(n) for n in (res.get("notices") or []) if isinstance(n, dict)]

                entries[ref_meta["item_hash"]] = {
                    "schemaVersion": SCHEMA_VERSION,
                    "lastAccessedAt": now.isoformat(),
                    "empty": not (item_assignments or item_events or item_notices),
                    "assignments": item_assignments,
                    "events": item_events,
                    "notices": item_notices,
                }
                new_assignments.extend(item_assignments)
                new_events.extend(item_events)
                new_notices.extend(item_notices)

            if len(processed_refs) < len(ref_map):
                ai_partial_failure = True

    atomic_write_json(cache_path, cache)

    run_date = str(meta.get("run_date") or now.date().isoformat())
    all_notices = (meta.get("cached_notices") or []) + new_notices
    if ai_partial_failure:
        all_notices.insert(
            0,
            {
                "source": "system",
                "title": "AI解析一部保留（次回自動再試行）",
                "posted_date": run_date,
                "summary": "提出箱・既処理キャッシュ・朝のまとめは正常同期済み",
                "url": "",
            },
        )

    collected = {
        "collected_at": now.isoformat(),
        "run_date": run_date,
        "sources": meta.get("sources") or {},
        "ai_partial_failure": ai_partial_failure,
        "assignments": (meta.get("bypassed_assignments") or [])
        + (meta.get("cached_assignments") or [])
        + new_assignments,
        "events": (meta.get("cached_events") or []) + new_events,
        "notices": all_notices[:10],
    }
    atomic_write_json(Path(args.out_collected), collected)

    m = meta.get("metrics") or {}
    mode = "ai_partial_fallback" if ai_partial_failure else "ai_called"
    print(
        f"METRICS: mode={mode} items_total={m.get('items_total', 0)} "
        f"items_bypassed={m.get('items_bypassed', 0)} "
        f"items_cached={m.get('items_cached', 0)} "
        f"items_sent_to_ai={m.get('items_sent_to_ai', 0)} "
        f"ai_input_chars={args.ai_input_chars} ai_output_chars={ai_output_chars}",
        file=sys.stderr,
    )
    print(json.dumps({"ai_partial_failure": ai_partial_failure, "mode": mode}, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="school-sync token optimization preprocessor")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_chk = sub.add_parser("check-state")
    p_chk.add_argument("--raw", required=True)
    p_chk.add_argument("--last-state", required=True)
    p_chk.add_argument("--config", required=True)
    p_chk.add_argument("--force", action="store_true")
    p_chk.add_argument("--now", default="")

    p_prep = sub.add_parser("prepare")
    p_prep.add_argument("--raw", required=True)
    p_prep.add_argument("--cache", required=True)
    p_prep.add_argument("--config", required=True)
    p_prep.add_argument("--timetable", default="")
    p_prep.add_argument("--out-input", required=True)
    p_prep.add_argument("--out-meta", required=True)
    p_prep.add_argument("--out-collected", required=True)
    p_prep.add_argument("--now", default="")

    p_mrg = sub.add_parser("merge")
    p_mrg.add_argument("--meta", required=True)
    p_mrg.add_argument("--ai-output", default="")
    p_mrg.add_argument("--ai-failed", action="store_true")
    p_mrg.add_argument("--cache", required=True)
    p_mrg.add_argument("--config", required=True)
    p_mrg.add_argument("--out-collected", required=True)
    p_mrg.add_argument("--ai-input-chars", type=int, default=0)
    p_mrg.add_argument("--now", default="")

    return p


def main() -> int:
    args = build_parser().parse_args()
    if args.cmd == "check-state":
        return cmd_check_state(args)
    if args.cmd == "prepare":
        return cmd_prepare(args)
    if args.cmd == "merge":
        return cmd_merge(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
