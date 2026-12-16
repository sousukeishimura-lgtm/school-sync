#!/usr/bin/env python3
"""
school-sync pre_processor.py
- 3状態判定 (noop / summary_only / needs_prepare) + summary_only 用日付更新 (refresh-summary)
- 構造化ソースの0トークンバイパス (ロイロ提出箱の「今日/明日/明後日/M月D日」決定論的解決を含む)
- Classi 長文セクションの投稿単位チャンク分割 (14,000文字欠落防止 + 既出投稿の0トークン化)
- アイテム単位SHA-256キャッシュ (TTL 30日 / LRU 500件 / ネガティブキャッシュ / 権限600アトミック書込)
- ref_id 出力圧縮・メタデータ復元・[OCR要確認]自動付与 (日本語日付タイムライン対応)
- 時間割の動的注入 (1〜8限対応)・時限→時刻の後段補完・長文テキストのキーワード優先スマートトリミング
- 1バッチ上限による ARG_MAX 保護・AI失敗時のグレースフル・デグラデーション・PIIゼロのMETRICSログ出力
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
import unicodedata
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
DEFAULT_CACHE_TTL_DAYS = 30
DEFAULT_CACHE_MAX_ITEMS = 500
DEFAULT_MAX_ITEM_CHARS = 800
DEFAULT_MAX_AI_ITEMS_PER_RUN = 25
DEFAULT_MAX_AI_INPUT_CHARS = 24000
DEFAULT_MAX_AI_INPUT_BYTES = 80000
DEFAULT_EVENING_ROLLOVER_HOUR = 18
FAILURE_RETENTION_DAYS = 7
FAILURE_COOLDOWN_THRESHOLD = 3
FAILURE_COOLDOWN_HOURS = 24

NON_SUBJECT_SECTIONS = {
    "home", "notification", "questionnaire", "webtest",
    "training", "mokuroku", "calendar_todo", "message", "group2_feed",
}


def get_rollover_hour(config: dict[str, Any]) -> int:
    ms = config.get("morning_summary") if isinstance(config.get("morning_summary"), dict) else {}
    raw_val = ms.get("evening_rollover_hour", config.get("evening_rollover_hour", DEFAULT_EVENING_ROLLOVER_HOUR))
    return min(23, max(0, _cfg_int(raw_val, DEFAULT_EVENING_ROLLOVER_HOUR)))

JST = dt.timezone(dt.timedelta(hours=9))

DEFAULT_PERIOD_TIMES: dict[str, tuple[str, str]] = {
    "1": ("08:50", "09:35"),
    "2": ("09:45", "10:30"),
    "3": ("10:40", "11:25"),
    "4": ("11:35", "12:20"),
    "5": ("13:20", "14:05"),
    "6": ("14:15", "15:00"),
    "7": ("15:10", "15:55"),
    "8": ("16:10", "16:55"),
}

TIMETABLE_TRIGGER_RE = re.compile(
    r"(時間割変更|授業変更|時程変更|特別時程|補習|教室変更|自習|[1-8１-８]限|担当)"
)

IMPORTANT_LINE_RE = re.compile(
    r"(\d{1,2}[/／月]\d{1,2}|明日|明後日|来週|今週|[月火水木金土日]曜|"
    r"提出|締切|締め切り|期限|まで|持参|持ち物|準備|テスト|小テスト|考査|"
    r"範囲|変更|中止|延期|補習|集合|アンケート|課題|ワーク|プリント)"
)

VOLATILE_NOISE_RE = re.compile(
    r"(既読\s*\d+\s*人?|未読\s*\d+\s*件?|\d+\s*件のコメント|閲覧数\s*\d+|見ました\s*既読\s*\d*\s*\d*)"
)

OCR_BLOCK_RE = re.compile(
    r"\[画像OCR\s*(?:\(conf:(\d+|N/A)\))?:\s*<ocr_text>.*?</ocr_text>\]",
    re.DOTALL,
)

_TIMELINE_DATE_PATTERN = (
    r"(?:\d{4}[/-]\d{1,2}[/-]\d{1,2}|\d{4}年\d{1,2}月\d{1,2}日|\d{1,2}[/-]\d{1,2}|\d{1,2}月\d{1,2}日)"
    r"(?:\s*[（(][^）)]*[）)])?"
    r"(?:\s+\d{1,2}:\d{2})?"
)

TIMELINE_DATE_PREFIX_RE = re.compile(rf"^\s*({_TIMELINE_DATE_PATTERN})")
TIMELINE_HEADER_RE = re.compile(rf"^\s*{_TIMELINE_DATE_PATTERN}\s*[（(][^）)]*->[^）)]*[）)]\s*")

CLASSI_POST_BOUNDARY_RE = re.compile(
    r"^(?:\d{4}[/年-]\d{1,2}[/月-]\d{1,2}日?(?:\s*[（(][^）)]*[）)])?(?:\s+\d{1,2}:\d{2})?|"
    r"\d{1,2}月\d{1,2}日(?:\s*[（(][^）)]*[）)])?(?:\s+\d{1,2}:\d{2})?)(?=\s|$)"
)


def now_jst() -> dt.datetime:
    return dt.datetime.now(JST)


def compute_summary_date(now: dt.datetime, rollover_hour: int) -> str:
    target = now.date()
    if now.hour >= rollover_hour:
        target = target + dt.timedelta(days=1)
    return target.isoformat()


def atomic_write_json(path: Path, data: Any, *, compact: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(path.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if compact:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            else:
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


def _cfg_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _cfg_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return False


def _valid_date_str(value: Any) -> str | None:
    if not value:
        return None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", str(value).strip())
    if not m:
        return None
    try:
        parsed = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    return parsed.isoformat() if 2000 <= parsed.year <= 2100 else None


def _valid_time_str(value: Any) -> str | None:
    if not value:
        return None
    m = re.match(r"^(\d{1,2}):(\d{2})(?::\d{2})?$", str(value).strip())
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour == 24 and minute == 0:
        return "23:59"
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return f"{hour:02d}:{minute:02d}"
    return None


def load_json_strict_dict(path: Path) -> dict[str, Any] | None:
    """Return dict, or None if the file exists but is corrupt/not a dict."""
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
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
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        print(f"WARN: failed to load {path.name} ({type(exc).__name__}); fallback to default", file=sys.stderr)
        return default


def normalize_for_hash(text: str) -> str:
    cleaned = VOLATILE_NOISE_RE.sub("", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def compute_item_hash(
    source: str, subject: str, text: str, external_id: str = "", *extra: str
) -> str:
    parts = [source, subject, external_id, normalize_for_hash(text), *extra]
    payload = "\x1f".join(parts)
    return hashlib.sha256(payload.encode("utf-8", "surrogatepass")).hexdigest()[:16]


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
            m = IMPORTANT_LINE_RE.search(ln)
            if m and m.start() > max_chars // 2:
                start = max(0, m.start() - (max_chars - 6) // 2)
                selected.append(ln[start : start + max_chars - 6])
            else:
                selected.append(ln[: max_chars - 6])
            break
        elif IMPORTANT_LINE_RE.search(ln) and total < max_chars - 6:
            m = IMPORTANT_LINE_RE.search(ln)
            start = max(0, (m.start() if m else 0) - (max_chars - 6 - total) // 2)
            piece = ln[start : start + (max_chars - 6 - total)]
            if piece:
                selected.append(piece)
                total += len(piece) + 1

    order = {ln: idx for idx, ln in enumerate(lines)}
    selected.sort(key=lambda ln: order.get(ln, 10**9))
    result = "\n".join(selected)
    if len(result) > max_chars - 6:
        result = result[: max_chars - 6]
    return result + "\n…(省略)"


def split_classi_section_text(text: str, max_chunk_chars: int = 1200) -> list[str]:
    """Classiの長文セクションを投稿・段落単位の独立チャンクへ分割し、個別キャッシュを可能にする。"""
    cleaned = (text or "").replace("\r", "").strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chunk_chars:
        return [cleaned]

    raw_blocks: list[str] = []
    cur: list[str] = []
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            if cur:
                raw_blocks.append("\n".join(cur))
                cur = []
            continue
        if CLASSI_POST_BOUNDARY_RE.match(line) and cur:
            raw_blocks.append("\n".join(cur))
            cur = [line]
            continue
        cur.append(line)
    if cur:
        raw_blocks.append("\n".join(cur))

    chunks: list[str] = []
    buf = ""
    for blk in raw_blocks:
        if len(blk) > max_chunk_chars:
            if buf:
                chunks.append(buf)
                buf = ""
            sub_buf = ""
            header = blk.splitlines()[0] if blk.splitlines() and CLASSI_POST_BOUNDARY_RE.match(blk.splitlines()[0]) else ""
            for raw_ln in blk.splitlines():
                ln = raw_ln
                while len(ln) > max_chunk_chars:
                    if sub_buf:
                        chunks.append(sub_buf)
                        sub_buf = ""
                    chunks.append(((header + "\n") if header and not ln.startswith(header) else "") + ln[:max_chunk_chars])
                    ln = ln[max_chunk_chars:]
                if not sub_buf:
                    sub_buf = ln
                elif len(sub_buf) + 1 + len(ln) <= max_chunk_chars:
                    sub_buf += "\n" + ln
                else:
                    chunks.append(sub_buf)
                    sub_buf = ((header + "\n") if header and ln != header else "") + ln
            if sub_buf:
                chunks.append(sub_buf)
            continue

        if not buf:
            buf = blk
        elif len(buf) < 120 and len(buf) + 2 + len(blk) <= max_chunk_chars:
            buf = buf + "\n\n" + blk
        else:
            chunks.append(buf)
            buf = blk
    if buf:
        chunks.append(buf)

    return [c for c in chunks if c.strip()]


def extract_timetable_hint(timetable_path: Path | None, texts: list[str], today: dt.date) -> str | None:
    if not timetable_path or not timetable_path.exists():
        return None
    if not any(TIMETABLE_TRIGGER_RE.search(t) for t in texts):
        return None

    try:
        content = timetable_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    weekday_ja = ["月", "火", "水", "木", "金", "土", "日"]
    target_days = {weekday_ja[today.weekday()], weekday_ja[(today.weekday() + 1) % 7]}

    joined = "\n".join(texts)
    for d in weekday_ja:
        if f"{d}曜" in joined or f"({d})" in joined or f"（{d}）" in joined:
            target_days.add(d)

    matched_lines = [
        ln.strip()
        for ln in content.splitlines()
        if ln.strip() and (any(d in ln for d in target_days) or ln.startswith("| 時限") or ln.startswith("| 限") or ln.startswith("#"))
    ]
    hint = "\n".join(matched_lines)
    return hint[:1200] if hint else content[:1200]


_ALIAS_PATTERN_CACHE: dict[str, re.Pattern[str]] = {}


def normalize_subject(title: str, aliases: dict[str, str]) -> str:
    out = title
    if not isinstance(aliases, dict):
        return out
    for src, dst in aliases.items():
        if not src or not isinstance(dst, str):
            continue
        src_key = str(src)
        # Boundary-aware: 数学II / 英コミII / 関数I must not be rewritten.
        pattern = _ALIAS_PATTERN_CACHE.get(src_key)
        if pattern is None:
            pattern = re.compile(
                r"(?<![A-Za-z0-9\u4e00-\u9fff])" + re.escape(src_key) + r"(?![A-Za-z0-9\u2160-\u2169])"
            )
            _ALIAS_PATTERN_CACHE[src_key] = pattern
        out = pattern.sub(dst, out)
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
    key = str(period).strip().translate(str.maketrans("１２３４５６７８", "12345678"))
    key = re.sub(r"限$", "", key)
    if re.fullmatch(r"\d+\.0", key):
        key = key[:-2]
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
            ts = dt.datetime.fromisoformat(str(ts_str))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=JST)
        except Exception:
            continue  # unparseable timestamp: treat as expired
        if ts > now:
            ts = now
            v = dict(v)
            v["lastAccessedAt"] = now.isoformat()
        entry_cutoff = now - dt.timedelta(days=min(ttl_days, 3)) if v.get("empty") else cutoff
        if ts >= entry_cutoff:
            kept[k] = v

    if len(kept) > max_items:
        def _ts_of(key: str) -> dt.datetime:
            try:
                parsed = dt.datetime.fromisoformat(str(kept[key].get("lastAccessedAt", "")))
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=JST)
            except Exception:
                return dt.datetime.min.replace(tzinfo=JST)

        sorted_keys = sorted(kept.keys(), key=_ts_of)
        for old_k in sorted_keys[: len(kept) - max_items]:
            del kept[old_k]

    raw_failures = cache.get("failures", {})
    if not isinstance(raw_failures, dict):
        raw_failures = {}
    failure_cutoff = now - dt.timedelta(days=FAILURE_RETENTION_DAYS)
    kept_failures: dict[str, dict[str, Any]] = {}
    for fk, fv in raw_failures.items():
        if not isinstance(fv, dict):
            continue
        ts_str = fv.get("lastFailedAt", "")
        try:
            fts = dt.datetime.fromisoformat(str(ts_str))
            if fts.tzinfo is None:
                fts = fts.replace(tzinfo=JST)
        except Exception:
            continue
        if fts > now:
            fts = now
            fv = dict(fv)
            fv["lastFailedAt"] = now.isoformat()
        if fts >= failure_cutoff:
            kept_failures[fk] = fv

    return {"schemaVersion": SCHEMA_VERSION, "entries": kept, "failures": kept_failures}


def _resolve_month_day(month: int, day: int, base_date: dt.date) -> str | None:
    best: dt.date | None = None
    best_abs = 10**9
    for y in (base_date.year - 1, base_date.year, base_date.year + 1):
        try:
            cand = dt.date(y, month, day)
        except ValueError:
            continue
        diff = (cand - base_date).days
        if -14 <= diff <= 330 and abs(diff) < best_abs:
            best_abs = abs(diff)
            best = cand
    return best.isoformat() if best else None


def _extract_due_from_deadline(
    sub: dict[str, Any],
    base_date: dt.date,
) -> tuple[str | None, str | None, str]:
    due_date = sub.get("due_date") or sub.get("deadline_date")
    due_time = sub.get("due_time") or sub.get("deadline_time")
    deadline_raw = str(sub.get("deadline_text") or sub.get("deadline") or "").strip()

    has_relative = any(w in deadline_raw for w in ("今日", "明日", "明後日"))
    abs_match = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", deadline_raw)
    if has_relative and abs_match and not due_date:
        # Mixed relative + absolute dates are ambiguous (配布日 vs 締切日):
        # leave to AI instead of guessing deterministically.
        return None, None, deadline_raw
    if not due_date and deadline_raw:
        m = abs_match
        if m:
            due_date = _valid_date_str(f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}")
            if due_date is None:
                return None, None, deadline_raw
        elif "明後日" in deadline_raw:
            due_date = (base_date + dt.timedelta(days=2)).isoformat()
        elif "明日" in deadline_raw:
            due_date = (base_date + dt.timedelta(days=1)).isoformat()
        elif "今日" in deadline_raw:
            due_date = base_date.isoformat()
        else:
            md = re.search(r"(\d{1,2})月(\d{1,2})日", deadline_raw)
            if md:
                due_date = _resolve_month_day(int(md.group(1)), int(md.group(2)), base_date)

    if due_date:
        due_date = _valid_date_str(due_date)
    if due_time:
        due_time = _valid_time_str(due_time)
    if not due_time and deadline_raw:
        times = re.findall(r"(\d{1,2}):(\d{2})", deadline_raw)
        hour_only = re.findall(r"(\d{1,2})時(?:(\d{1,2})分)?", deadline_raw)
        candidates = [f"{int(h):02d}:{int(mi):02d}" for h, mi in times]
        candidates += [f"{int(h):02d}:{int(mi or 0):02d}" for h, mi in hour_only]
        candidates = [c for c in dict.fromkeys(candidates) if _valid_time_str(c)]
        ctx = re.search(r"(\d{1,2}):(\d{2})\s*(?:まで|締切|期限)", deadline_raw) or re.search(
            r"(?:締切|期限)[^\d]{0,6}(\d{1,2}):(\d{2})", deadline_raw
        )
        if ctx:
            due_time = _valid_time_str(f"{int(ctx.group(1)):02d}:{int(ctx.group(2)):02d}")
        elif len(candidates) == 1:
            due_time = candidates[0]

    if due_date and any(w in deadline_raw for w in ("今日", "明日", "明後日")):
        stable_note = f"{due_date} {due_time}".strip() if due_time else due_date
    else:
        stable_note = deadline_raw

    return (str(due_date) if due_date else None), (str(due_time) if due_time else None), stable_note


def _parse_timeline_entry_str(entry: str) -> tuple[str, bool, int | None]:
    text = entry.strip()
    posted_at = ""
    dm = TIMELINE_DATE_PREFIX_RE.match(text)
    if dm:
        posted_at = dm.group(1).replace("/", "-").strip()

    ocr_matches = list(OCR_BLOCK_RE.finditer(text))
    if not ocr_matches:
        return posted_at, False, None

    confs = [int(m.group(1)) for m in ocr_matches if m.group(1) and m.group(1).isdigit()]
    ocr_conf = min(confs) if confs else None

    without_ocr = OCR_BLOCK_RE.sub("", text).strip()
    without_header = TIMELINE_HEADER_RE.sub("", without_ocr).strip()
    without_header = TIMELINE_DATE_PREFIX_RE.sub("", without_header).strip()
    substantial_body = re.sub(r"[\s:：・\-/()（）]+", "", without_header)
    is_ocr_only = not bool(substantial_body)
    return posted_at, is_ocr_only, ocr_conf


def extract_items_from_raw(
    raw: dict[str, Any],
    base_date: dt.date,
    aliases: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    bypassed_assignments: list[dict[str, Any]] = []
    unstructured_items: list[dict[str, Any]] = []
    alias_map = aliases or {}

    # 1. ロイロノート
    loilo = raw.get("loilo", {})
    if isinstance(loilo, dict) and loilo.get("status", "ok") == "ok":
        for sub in loilo.get("active_submissions") or []:
            if not isinstance(sub, dict):
                continue
            subject = normalize_subject(str(sub.get("course") or sub.get("subject") or "").strip(), alias_map)
            title = str(sub.get("title") or "").strip()
            if not title:
                continue
            due_date, due_time, stable_note = _extract_due_from_deadline(sub, base_date)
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
                        "submitted": _cfg_bool(sub.get("submitted", False)),
                        "url": str(sub.get("url") or ""),
                        "details": stable_note,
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
                        "submitted": _cfg_bool(sub.get("submitted", False)),
                        "is_ocr_only": False,
                        "ocr_conf": None,
                        "text": f"提出箱: {title} / 締切表記: {stable_note}",
                    }
                )

        for course_tl in loilo.get("recent_timeline") or []:
            if not isinstance(course_tl, dict):
                continue
            subject = normalize_subject(str(course_tl.get("course") or course_tl.get("subject") or "").strip(), alias_map)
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

        for course in loilo.get("courses") or []:
            if not isinstance(course, dict):
                continue
            subject = normalize_subject(str(course.get("name") or course.get("subject") or "").strip(), alias_map)
            for sub in course.get("submissions") or []:
                if not isinstance(sub, dict):
                    continue
                title = str(sub.get("title") or "").strip()
                if not title:
                    continue
                due_date, due_time, stable_note = _extract_due_from_deadline(sub, base_date)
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
                            "submitted": _cfg_bool(sub.get("submitted", False)),
                            "url": str(sub.get("url") or ""),
                            "details": stable_note,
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
                            "submitted": _cfg_bool(sub.get("submitted", False)),
                            "is_ocr_only": False,
                            "ocr_conf": None,
                            "text": f"提出箱: {title} / 締切表記: {stable_note}",
                        }
                    )

            for entry in course.get("timeline") or []:
                if not isinstance(entry, dict):
                    continue
                body = str(entry.get("text") or entry.get("direct_text") or entry.get("body") or "").strip()
                ocr = str(entry.get("ocr_text") or "").strip()
                ocr_conf = entry.get("ocr_conf")
                is_ocr_only = (not bool(body)) and bool(ocr)
                parts = []
                if body:
                    safe_body = body.replace("</card_text>", "<\\/card_text>").replace("</ocr_text>", "<\\/ocr_text>")
                    parts.append(f"<card_text>{safe_body}</card_text>")
                if ocr:
                    safe_ocr = ocr.replace("</ocr_text>", "<\\/ocr_text>").replace("</card_text>", "<\\/card_text>")
                    conf_label = f" (conf:{ocr_conf})" if ocr_conf is not None else ""
                    parts.append(f"[画像OCR{conf_label}: <ocr_text>{safe_ocr}</ocr_text>]")
                combined = "\n".join(parts).strip()
                if combined:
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

    # 2. Classi (長文セクションは投稿単位チャンク分割して個別キャッシュ)
    classi = raw.get("classi", {})
    if isinstance(classi, dict) and classi.get("status", "ok") == "ok":
        sections = classi.get("sections") or {}
        if isinstance(sections, dict):
            for sec_name, sec_items in sections.items():
                if isinstance(sec_items, str) and sec_items.strip():
                    for chunk in split_classi_section_text(sec_items):
                        unstructured_items.append(
                            {
                                "source": f"classi_{sec_name}",
                                "subject": sec_name,
                                "posted_at": "",
                                "external_id": "",
                                "url": "",
                                "is_ocr_only": False,
                                "ocr_conf": None,
                                "text": chunk,
                            }
                        )
                elif isinstance(sec_items, dict):
                    text = str(sec_items.get("text") or "").strip()
                    sec_url = str(sec_items.get("url") or "")
                    for chunk in split_classi_section_text(text):
                        unstructured_items.append(
                            {
                                "source": f"classi_{sec_name}",
                                "subject": sec_name,
                                "posted_at": "",
                                "external_id": "",
                                "url": sec_url,
                                "is_ocr_only": False,
                                "ocr_conf": None,
                                "text": chunk,
                            }
                        )
                elif isinstance(sec_items, list):
                    for idx, entry in enumerate(sec_items):
                        if isinstance(entry, str) and entry.strip():
                            unstructured_items.append(
                                {
                                    "source": f"classi_{sec_name}",
                                    "subject": sec_name,
                                    "posted_at": "",
                                    "external_id": "",
                                    "url": "",
                                    "is_ocr_only": False,
                                    "ocr_conf": None,
                                    "text": entry.strip(),
                                }
                            )
                        elif isinstance(entry, dict):
                            title = str(entry.get("title") or "").strip()
                            body = str(entry.get("body") or entry.get("text") or "").strip()
                            due_date = _valid_date_str(entry.get("due_date"))
                            if sec_name in ("webtest", "questionnaire", "calendar_todo") and title and due_date:
                                bypassed_assignments.append(
                                    {
                                        "source": f"classi_{sec_name}",
                                        "external_id": str(entry.get("external_id") or entry.get("id") or ""),
                                        "subject": sec_name,
                                        "title": f"[Classi] {title}",
                                        "due_date": str(due_date),
                                        "due_time": _valid_time_str(entry.get("due_time")),
                                        "submitted": _cfg_bool(entry.get("submitted", False)),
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

    seen_bypass: set[tuple[str, ...]] = set()
    uniq_bypass: list[dict[str, Any]] = []
    for a in bypassed_assignments:
        key = (a.get("source", ""), a.get("external_id", ""), a.get("title", ""), str(a.get("due_date", "")))
        if key in seen_bypass:
            continue
        seen_bypass.add(key)
        uniq_bypass.append(a)
    return uniq_bypass, unstructured_items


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


def _norm_reconcile_text(value: Any) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or "")).strip()).lower()


def reconcile_timeline_assignments(assignments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reconcile loilo_timeline assignments against loilo_submission boxes by (subject, due_date)."""
    submission_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in assignments:
        if not isinstance(item, dict):
            continue
        src = str(item.get("source") or "").strip().lower()
        due = _valid_date_str(item.get("due_date"))
        if src != "loilo_submission" or not due:
            continue
        subj_key = _norm_reconcile_text(item.get("subject"))
        submission_groups.setdefault((subj_key, due), []).append(item)

    reconciled: list[dict[str, Any]] = []
    for item in assignments:
        if not isinstance(item, dict):
            continue
        src = str(item.get("source") or "").strip().lower()
        if src != "loilo_timeline":
            reconciled.append(item)
            continue

        updated = dict(item)
        due = _valid_date_str(updated.get("due_date"))
        subj_key = _norm_reconcile_text(updated.get("subject"))
        candidates = submission_groups.get((subj_key, due), []) if due else []
        if candidates:
            tl_norm = _norm_reconcile_text(updated.get("title"))
            tl_nums = set(re.findall(r"\d+", tl_norm))
            matched: list[dict[str, Any]] = []
            for box in candidates:
                box_norm = _norm_reconcile_text(box.get("title"))
                box_nums = set(re.findall(r"\d+", box_norm))
                if (box_nums and tl_nums and box_nums.issubset(tl_nums)) or (
                    len(box_norm) >= 3 and (box_norm in tl_norm or tl_norm in box_norm)
                ):
                    matched.append(box)
            target_boxes = matched if matched else candidates
            all_submitted = all(_cfg_bool(b.get("submitted", False)) for b in target_boxes)
            updated["submission_verified"] = True
            if all_submitted:
                updated["submitted"] = True
        else:
            updated["submission_verified"] = False
        reconciled.append(updated)
    return reconciled


def cmd_check_state(args: argparse.Namespace) -> int:
    raw = load_json_safe(Path(args.raw), {})
    last_state = load_json_safe(Path(args.last_state), {})
    config = load_json_safe(Path(args.config), {})
    if not isinstance(raw, dict):
        raw = {}
    if not isinstance(last_state, dict):
        last_state = {}
    if not isinstance(config, dict):
        config = {}

    rollover = get_rollover_hour(config)
    now = dt.datetime.fromisoformat(args.now) if args.now else now_jst()
    if now.tzinfo is None:
        now = now.replace(tzinfo=JST)
    summary_date = compute_summary_date(now, rollover)

    cur_hash = str(raw.get("content_hash") or "")
    prev_hash = str(last_state.get("content_hash") or "")
    prev_summary_date = str(last_state.get("summary_date") or "")

    classi_ok = isinstance(raw.get("classi"), dict) and raw["classi"].get("status", "ok") == "ok"
    loilo_ok = isinstance(raw.get("loilo"), dict) and raw["loilo"].get("status", "ok") == "ok"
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


def cmd_refresh_summary(args: argparse.Namespace) -> int:
    """summary_only 時に collected.json の collected_at / run_date を現在 JST へ更新する。"""
    col_path = Path(args.collected)
    col = load_json_safe(col_path, None)
    if not isinstance(col, dict):
        print("ERROR: collected.json not found or invalid", file=sys.stderr)
        return 1
    now = dt.datetime.fromisoformat(args.now) if args.now else now_jst()
    if now.tzinfo is None:
        now = now.replace(tzinfo=JST)
    config = load_json_safe(Path(args.config), {}) if args.config else {}
    if not isinstance(config, dict):
        config = {}
    col["collected_at"] = now.isoformat()
    col["run_date"] = now.date().isoformat()
    col["summary_date"] = compute_summary_date(now, get_rollover_hour(config))
    atomic_write_json(col_path, col)
    print(json.dumps({"ok": True, "collected_at": col["collected_at"], "run_date": col["run_date"]}, ensure_ascii=False))
    return 0


def cmd_prepare(args: argparse.Namespace) -> int:
    raw = load_json_strict_dict(Path(args.raw))
    if raw is None:
        return 1
    config = load_json_safe(Path(args.config), {})
    if not isinstance(config, dict):
        config = {}
    cache_path = Path(args.cache)
    now = dt.datetime.fromisoformat(args.now) if args.now else now_jst()
    if now.tzinfo is None:
        now = now.replace(tzinfo=JST)

    ttl_days = max(1, _cfg_int(config.get("parsed_cache_ttl_days", DEFAULT_CACHE_TTL_DAYS), DEFAULT_CACHE_TTL_DAYS))
    max_items = max(1, _cfg_int(config.get("parsed_cache_max_items", DEFAULT_CACHE_MAX_ITEMS), DEFAULT_CACHE_MAX_ITEMS))
    max_chars = min(4000, max(100, _cfg_int(config.get("max_item_chars", DEFAULT_MAX_ITEM_CHARS), DEFAULT_MAX_ITEM_CHARS)))
    max_ai_items = _cfg_int(config.get("max_ai_items_per_run", DEFAULT_MAX_AI_ITEMS_PER_RUN), DEFAULT_MAX_AI_ITEMS_PER_RUN)
    max_ai_input_chars = max(1000, _cfg_int(config.get("max_ai_input_chars", DEFAULT_MAX_AI_INPUT_CHARS), DEFAULT_MAX_AI_INPUT_CHARS))
    max_ai_input_bytes = max(2000, _cfg_int(config.get("max_ai_input_bytes", DEFAULT_MAX_AI_INPUT_BYTES), DEFAULT_MAX_AI_INPUT_BYTES))
    aliases = config.get("subject_aliases") if isinstance(config.get("subject_aliases"), dict) else {}
    config_fingerprint = hashlib.sha256(
        json.dumps({"aliases": aliases, "max_chars": max_chars}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:8]

    run_date_str = str(raw.get("run_date") or now.date().isoformat())
    try:
        base_date = dt.date.fromisoformat(run_date_str)
    except ValueError:
        base_date = now.date()

    loaded_cache = load_json_safe(cache_path, {})
    cache = prune_cache(loaded_cache if isinstance(loaded_cache, dict) else {}, now, ttl_days, max_items)
    entries = cache["entries"]
    failures = cache.get("failures", {})

    bypassed_assignments, unstructured_items = extract_items_from_raw(raw, base_date=base_date, aliases=aliases)

    cached_assignments: list[dict[str, Any]] = []
    cached_events: list[dict[str, Any]] = []
    cached_notices: list[dict[str, Any]] = []
    ai_items: list[dict[str, Any]] = []
    ref_map: dict[str, dict[str, Any]] = {}

    cached_count = 0
    ai_chars_budget = 0
    ai_bytes_budget = len(
        json.dumps({"today_jst": now.date().isoformat(), "items": []}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    batch_truncated = False

    seen_hashes: set[str] = set()
    pending_unstructured: list[tuple[int, int, int, str, dict[str, Any]]] = []
    for orig_idx, item in enumerate(unstructured_items):
        item_hash = compute_item_hash(
            item["source"], item["subject"], item["text"], item.get("external_id", ""),
            str(item.get("posted_at", "")), str(item.get("url", "")),
            str(item.get("submitted", "")), config_fingerprint,
        )
        if item_hash in seen_hashes:
            continue
        seen_hashes.add(item_hash)
        if item_hash in entries:
            cached_count += 1
            entry = entries[item_hash]
            if not entry.get("empty"):
                entries[item_hash] = {**entry, "lastAccessedAt": now.isoformat()}
            for key, sink in (
                ("assignments", cached_assignments),
                ("events", cached_events),
                ("notices", cached_notices),
            ):
                vals = entry.get(key)
                if isinstance(vals, list):
                    sink.extend(v for v in vals if isinstance(v, dict))
        else:
            fail_rec = failures.get(item_hash) if isinstance(failures, dict) else None
            fail_count = 0
            if isinstance(fail_rec, dict):
                fail_count = max(0, _cfg_int(fail_rec.get("count", 0), 0))
                next_retry_str = fail_rec.get("next_retry_at")
                if next_retry_str:
                    try:
                        next_retry_dt = dt.datetime.fromisoformat(str(next_retry_str))
                        if next_retry_dt.tzinfo is None:
                            next_retry_dt = next_retry_dt.replace(tzinfo=JST)
                        if now < next_retry_dt:
                            continue
                    except Exception:
                        pass
            pending_unstructured.append((1 if fail_count > 0 else 0, fail_count, orig_idx, item_hash, item))

    pending_unstructured.sort(key=lambda t: (t[0], t[1], t[2]))

    for _, _, _, item_hash, item in pending_unstructured:
        trimmed = smart_trim(item["text"], max_chars=max_chars)
        est_chars = (
            len(json.dumps(trimmed, ensure_ascii=False))
            + len(item.get("subject", ""))
            + len(item.get("source", ""))
            + len(str(item.get("posted_at", "")))
            + 220
        )
        candidate_ref_id = len(ai_items) + 1
        candidate_obj: dict[str, Any] = {
            "ref_id": candidate_ref_id,
            "source": item["source"],
            "subject": item["subject"],
        }
        if item["posted_at"]:
            candidate_obj["posted_at"] = item["posted_at"]
        if item["is_ocr_only"]:
            candidate_obj["is_ocr_only"] = True
        if item["ocr_conf"] is not None:
            candidate_obj["ocr_conf"] = item["ocr_conf"]
        candidate_obj["text"] = trimmed
        est_bytes = len(json.dumps(candidate_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1
        if (
            max_ai_items <= 0
            or len(ai_items) >= max_ai_items
            or (ai_items and ai_chars_budget + est_chars > max_ai_input_chars)
            or (ai_items and ai_bytes_budget + est_bytes > max_ai_input_bytes)
        ):
            batch_truncated = True
            continue
        ref_id = candidate_ref_id
        ai_items.append(candidate_obj)
        ai_chars_budget += est_chars
        ai_bytes_budget += est_bytes
        ref_map[str(ref_id)] = {
            "item_hash": item_hash,
            "source": item["source"],
            "subject": item["subject"],
            "posted_at": item.get("posted_at", ""),
            "external_id": item.get("external_id", ""),
            "url": item.get("url", ""),
            "submitted": bool(item.get("submitted", False)),
            "is_ocr_only": item["is_ocr_only"],
            "ocr_conf": item["ocr_conf"],
        }

    if not (cache_path.exists() and cache == loaded_cache):
        atomic_write_json(cache_path, cache)

    needs_ai = len(ai_items) > 0
    classi_raw = raw.get("classi") if isinstance(raw.get("classi"), dict) else {}
    loilo_raw = raw.get("loilo") if isinstance(raw.get("loilo"), dict) else {}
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
        "run_date": run_date_str,
        "sources": sources_obj,
        "batch_truncated": batch_truncated,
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
            if len(json.dumps(ai_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > max_ai_input_bytes:
                ai_payload.pop("timetable_hint", None)
        atomic_write_json(Path(args.out_input), ai_payload, compact=True)
        ai_input_chars = len(json.dumps(ai_payload, ensure_ascii=False, separators=(",", ":")))
    else:
        bypass_notices = list(cached_notices)
        if batch_truncated:
            bypass_notices.insert(0, {
                "source": "system",
                "title": "AI解析一部保留（次回自動再試行）",
                "posted_date": run_date_str,
                "summary": "バッチ上限のため一部項目を次回へ保留",
                "url": "",
            })
        collected = {
            "collected_at": now.isoformat(),
            "run_date": run_date_str,
            "sources": sources_obj,
            "ai_partial_failure": batch_truncated,
            "assignments": reconcile_timeline_assignments(bypassed_assignments + cached_assignments),
            "events": cached_events,
            "notices": bypass_notices[:10],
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
                "batch_truncated": batch_truncated,
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    meta = load_json_strict_dict(Path(args.meta))
    if meta is None:
        return 1
    config = load_json_safe(Path(args.config), {})
    if not isinstance(config, dict):
        config = {}
    cache_path = Path(args.cache)
    now = dt.datetime.fromisoformat(args.now) if args.now else now_jst()
    if now.tzinfo is None:
        now = now.replace(tzinfo=JST)

    ttl_days = max(1, _cfg_int(config.get("parsed_cache_ttl_days", DEFAULT_CACHE_TTL_DAYS), DEFAULT_CACHE_TTL_DAYS))
    max_items = max(1, _cfg_int(config.get("parsed_cache_max_items", DEFAULT_CACHE_MAX_ITEMS), DEFAULT_CACHE_MAX_ITEMS))
    aliases = config.get("subject_aliases") if isinstance(config.get("subject_aliases"), dict) else {}
    period_times = {**DEFAULT_PERIOD_TIMES}
    for k, v in (config.get("period_times") if isinstance(config.get("period_times"), dict) else {}).items():
        if isinstance(v, list) and len(v) == 2:
            period_times[str(k)] = (str(v[0]), str(v[1]))

    loaded_cache = load_json_safe(cache_path, {})
    cache = prune_cache(loaded_cache if isinstance(loaded_cache, dict) else {}, now, ttl_days, max_items)
    entries = cache["entries"]
    failures = cache.setdefault("failures", {})

    new_assignments: list[dict[str, Any]] = []
    new_events: list[dict[str, Any]] = []
    new_notices: list[dict[str, Any]] = []

    ai_partial_failure = bool(meta.get("batch_truncated", False))
    ai_output_chars = 0
    ref_map = meta.get("ref_map") or {}
    processed_refs: set[str] = set()

    parse_ok = False
    if args.ai_failed:
        ai_partial_failure = True
    else:
        try:
            raw_ai_text = Path(args.ai_output).read_text(encoding="utf-8")
            ai_output_chars = len(raw_ai_text)
            parsed = parse_ai_json_text(raw_ai_text)
            parse_ok = True
        except Exception as exc:
            print(f"WARN: AI output parse failed ({type(exc).__name__}); falling back to partial sync", file=sys.stderr)
            ai_partial_failure = True
            parse_ok = False
            parsed = {"results": []}

        if parse_ok:
            for res in parsed.get("results", []):
                if not isinstance(res, dict):
                    continue
                ref_key = str(res.get("ref_id", ""))
                ref_meta = ref_map.get(ref_key)
                if not ref_meta or ref_key in processed_refs:
                    continue
                if any(
                    res.get(k) is not None and not isinstance(res.get(k), list)
                    for k in ("assignments", "events", "notices")
                ):
                    # Type-broken AI output: do not negative-cache it.
                    ai_partial_failure = True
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
                    details = str(obj.get("details") or obj.get("note") or obj.get("notes") or "").strip()[:1000]
                    raw_ref_subj = str(ref_meta.get("subject") or "").strip()
                    fallback_subj = "" if raw_ref_subj in NON_SUBJECT_SECTIONS else raw_ref_subj
                    subject = normalize_subject(str(obj.get("subject") or fallback_subj).strip(), aliases)
                    return {
                        "source": ref_meta["source"],
                        "external_id": str(ref_meta.get("external_id") or ""),
                        "subject": subject,
                        "title": _enrich_title(obj.get("title"), subject=subject, strip_subject=True),
                        "due_date": _valid_date_str(obj.get("due_date")),
                        "due_time": _valid_time_str(obj.get("due_time")),
                        "submitted": bool(ref_meta.get("submitted", False)) or _cfg_bool(obj.get("submitted", False)),
                        "url": str(ref_meta.get("url") or ""),
                        "details": details,
                    }

                def enrich_event(obj: dict[str, Any]) -> dict[str, Any]:
                    tmp = apply_period_time(dict(obj), period_times)
                    details = str(tmp.get("details") or tmp.get("note") or tmp.get("notes") or "").strip()[:1000]
                    subject = normalize_subject(str(ref_meta.get("subject") or "").strip(), aliases)
                    return {
                        "source": ref_meta["source"],
                        "external_id": str(ref_meta.get("external_id") or ""),
                        "category": str(tmp.get("category") or "学校情報"),
                        "title": _enrich_title(tmp.get("title"), subject=subject, strip_subject=False),
                        "date": _valid_date_str(tmp.get("date")),
                        "end_date": _valid_date_str(tmp.get("end_date")),
                        "start_time": _valid_time_str(tmp.get("start_time")),
                        "end_time": _valid_time_str(tmp.get("end_time")),
                        "url": str(ref_meta.get("url") or ""),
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
                        "url": str(ref_meta.get("url") or ""),
                    }

                raw_assignments = res.get("assignments") or []
                raw_events = res.get("events") or []
                raw_notices = res.get("notices") or []
                has_non_dict = (
                    any(not isinstance(a, dict) for a in raw_assignments)
                    or any(not isinstance(e, dict) for e in raw_events)
                    or any(not isinstance(n, dict) for n in raw_notices)
                )
                item_assignments = [enrich_assignment(a) for a in raw_assignments if isinstance(a, dict)]
                enriched_events = [enrich_event(e) for e in raw_events if isinstance(e, dict)]
                item_notices = [enrich_notice(n) for n in raw_notices if isinstance(n, dict)]

                item_events: list[dict[str, Any]] = []
                for ev in enriched_events:
                    if ev["title"] and not ev["date"]:
                        item_notices.append({
                            "source": ev["source"],
                            "title": ev["title"],
                            "posted_date": str(ref_meta.get("posted_at") or meta.get("run_date") or now.date().isoformat()),
                            "summary": f"日付未確定: {ev['details']}".strip(": "),
                            "url": ev["url"],
                        })
                    else:
                        item_events.append(ev)

                invalid = (
                    has_non_dict
                    or any(not a["title"] for a in item_assignments)
                    or any(not e["title"] or not e["date"] for e in item_events)
                    or any(not n["title"] for n in item_notices)
                )
                if invalid:
                    ai_partial_failure = True
                    processed_refs.discard(ref_key)
                    continue

                entries[ref_meta["item_hash"]] = {
                    "schemaVersion": SCHEMA_VERSION,
                    "lastAccessedAt": now.isoformat(),
                    "cachedAt": now.isoformat(),
                    "empty": not (item_assignments or item_events or item_notices),
                    "assignments": item_assignments,
                    "events": item_events,
                    "notices": item_notices,
                }
                failures.pop(ref_meta["item_hash"], None)
                new_assignments.extend(item_assignments)
                new_events.extend(item_events)
                new_notices.extend(item_notices)

            if len(processed_refs) < len(ref_map):
                ai_partial_failure = True

    # 全体障害（--ai-failed / JSON全体パース失敗）では個別アイテムにクールダウンを付けない
    if (not args.ai_failed) and parse_ok:
        for ref_key, ref_meta in ref_map.items():
            if ref_key in processed_refs or not isinstance(ref_meta, dict):
                continue
            item_hash = str(ref_meta.get("item_hash") or "")
            if not item_hash:
                continue
            prev_fail = failures.get(item_hash) if isinstance(failures.get(item_hash), dict) else {}
            new_count = max(0, _cfg_int(prev_fail.get("count", 0), 0)) + 1
            next_retry_at = (
                (now + dt.timedelta(hours=FAILURE_COOLDOWN_HOURS)).isoformat()
                if new_count >= FAILURE_COOLDOWN_THRESHOLD
                else None
            )
            failures[item_hash] = {
                "count": new_count,
                "lastFailedAt": now.isoformat(),
                "next_retry_at": next_retry_at,
            }

    cache = prune_cache(cache, now, ttl_days, max_items)
    atomic_write_json(cache_path, cache)

    run_date = str(meta.get("run_date") or now.date().isoformat())
    cached_notices_meta = meta.get("cached_notices") if isinstance(meta.get("cached_notices"), list) else []
    all_notices = new_notices + cached_notices_meta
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

    raw_merged_assignments = (
        (meta.get("bypassed_assignments") if isinstance(meta.get("bypassed_assignments"), list) else [])
        + (meta.get("cached_assignments") if isinstance(meta.get("cached_assignments"), list) else [])
        + new_assignments
    )
    collected = {
        "collected_at": now.isoformat(),
        "run_date": run_date,
        "sources": meta.get("sources") or {},
        "ai_partial_failure": ai_partial_failure,
        "assignments": reconcile_timeline_assignments(raw_merged_assignments),
        "events": (meta.get("cached_events") if isinstance(meta.get("cached_events"), list) else []) + new_events,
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

    p_ref = sub.add_parser("refresh-summary")
    p_ref.add_argument("--collected", required=True)
    p_ref.add_argument("--config", default="")
    p_ref.add_argument("--now", default="")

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
    if args.cmd == "refresh-summary":
        return cmd_refresh_summary(args)
    if args.cmd == "prepare":
        return cmd_prepare(args)
    if args.cmd == "merge":
        return cmd_merge(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
