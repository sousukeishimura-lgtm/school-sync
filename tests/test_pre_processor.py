#!/usr/bin/env python3
"""Unit tests for pre_processor.py using synthetic fixture data only."""

import contextlib
import datetime as dt
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

SCRIPT = Path(__file__).resolve().parent.parent / "pre_processor.py"
if str(SCRIPT.parent) not in sys.path:
    sys.path.insert(0, str(SCRIPT.parent))
import pre_processor


def run_cli(*cli_args: str):
    out_buf, err_buf = io.StringIO(), io.StringIO()
    orig_argv = sys.argv
    sys.argv = ["pre_processor.py", *cli_args]
    try:
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = pre_processor.main()
    finally:
        sys.argv = orig_argv
    if rc != 0:
        raise subprocess.CalledProcessError(rc, ["pre_processor.py", *cli_args], out_buf.getvalue(), err_buf.getvalue())
    return SimpleNamespace(returncode=rc, stdout=out_buf.getvalue(), stderr=err_buf.getvalue())


class TestPreProcessor(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = self.root / "config.json"
        self.config.write_text(
            json.dumps(
                {
                    "evening_rollover_hour": 18,
                    "max_item_chars": 800,
                    "max_ai_items_per_run": 25,
                    "max_ai_input_chars": 24000,
                    "parsed_cache_ttl_days": 30,
                    "parsed_cache_max_items": 500,
                    "subject_aliases": {"数I": "数学Ⅰ", "数Ⅰ": "数学Ⅰ"},
                }
            ),
            encoding="utf-8",
        )
        self.timetable = self.root / "timetable.md"
        self.timetable.write_text(
            "# 時間割\n| 限 | 月 | 火 |\n| 1 | 言語文化 | 言語文化 |\n| 3 | 物理基礎 | 英会話 |\n| 8 | 英語 | 国語 |\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_check_state_three_branches(self) -> None:
        raw = self.root / "raw.json"
        last = self.root / "last.json"
        raw.write_text(
            json.dumps({"content_hash": "abc123", "classi": {"status": "ok"}, "loilo": {"status": "ok"}}),
            encoding="utf-8",
        )
        last.write_text(
            json.dumps({"content_hash": "abc123", "summary_date": "2026-12-13"}),
            encoding="utf-8",
        )

        res1 = json.loads(
            run_cli(
                "check-state", "--raw", str(raw), "--last-state", str(last),
                "--config", str(self.config), "--now", "2026-12-13T07:00:00+09:00",
            ).stdout
        )
        self.assertEqual(res1["state"], "noop")

        res2 = json.loads(
            run_cli(
                "check-state", "--raw", str(raw), "--last-state", str(last),
                "--config", str(self.config), "--now", "2026-12-14T07:00:00+09:00",
            ).stdout
        )
        self.assertEqual(res2["state"], "summary_only")

        res3 = json.loads(
            run_cli(
                "check-state", "--raw", str(raw), "--last-state", str(last),
                "--config", str(self.config), "--force", "--now", "2026-12-13T07:00:00+09:00",
            ).stdout
        )
        self.assertEqual(res3["state"], "needs_prepare")

    def test_bypass_only_zero_tokens(self) -> None:
        raw = self.root / "raw.json"
        raw.write_text(
            json.dumps(
                {
                    "scraped_at": "2026-12-13T07:00:00+09:00",
                    "run_date": "2026-12-13",
                    "content_hash": "hash001",
                    "smoke_only": False,
                    "classi": {
                        "status": "ok",
                        "detail": "取得成功",
                        "sections": {
                            "home": {"url": "https://platform.classi.jp/home", "text": ""},
                            "webtest": {"url": "https://platform.classi.jp/webtest", "error": "timeout"},
                        },
                    },
                    "loilo": {
                        "status": "ok",
                        "detail": "取得成功",
                        "visited_courses": ["数学Ⅰ"],
                        "active_submissions": [
                            {
                                "course": "数学Ⅰ",
                                "course_id": "c_101",
                                "badge": "1",
                                "title": "ワーク提出",
                                "deadline_text": "2026/12/15 22:00",
                                "submitted": False,
                                "external_id": "sub_001",
                                "url": "https://loilonote.app/sub/1",
                            }
                        ],
                        "recent_timeline": [],
                        "ocr_stats": {},
                    },
                }
            ),
            encoding="utf-8",
        )
        cache = self.root / "cache.json"
        ai_in = self.root / "ai_in.json"
        meta = self.root / "meta.json"
        collected = self.root / "collected.json"

        res = json.loads(
            run_cli(
                "prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
                "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected),
                "--now", "2026-12-13T07:00:00+09:00",
            ).stdout
        )
        self.assertFalse(res["needs_ai"])
        self.assertEqual(res["mode"], "bypass_only")
        data = json.loads(collected.read_text(encoding="utf-8"))
        self.assertEqual(data["assignments"][0]["due_date"], "2026-12-15")
        self.assertEqual(stat.S_IMODE(os.stat(collected).st_mode), 0o600)

    def test_loilo_relative_and_jp_deadlines_bypass_zero_tokens(self) -> None:
        raw = self.root / "raw.json"
        raw.write_text(
            json.dumps(
                {
                    "run_date": "2026-12-28",
                    "classi": {"status": "ok", "sections": {}},
                    "loilo": {
                        "status": "ok",
                        "active_submissions": [
                            {"course": "英語", "title": "プリントA", "deadline_text": "今日 22:00", "external_id": "s1"},
                            {"course": "数I", "title": "ワークB", "deadline_text": "明日 21:30", "external_id": "s2"},
                            {"course": "物理", "title": "レポートC", "deadline_text": "明後日 17:00", "external_id": "s3"},
                            {"course": "国語", "title": "冬休み課題", "deadline_text": "1月10日(日) 22:00", "external_id": "s4"},
                        ],
                        "recent_timeline": [],
                    },
                }
            ),
            encoding="utf-8",
        )
        cache = self.root / "cache.json"
        ai_in = self.root / "ai_in.json"
        meta = self.root / "meta.json"
        collected = self.root / "collected.json"

        res = json.loads(
            run_cli(
                "prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
                "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected),
                "--now", "2026-12-28T07:00:00+09:00",
            ).stdout
        )
        self.assertFalse(res["needs_ai"])
        col = json.loads(collected.read_text(encoding="utf-8"))
        by_ext = {a["external_id"]: a for a in col["assignments"]}
        self.assertEqual(by_ext["s1"]["due_date"], "2026-12-28")
        self.assertEqual(by_ext["s1"]["details"], "2026-12-28 22:00")
        self.assertEqual(by_ext["s2"]["due_date"], "2026-12-29")
        self.assertEqual(by_ext["s2"]["subject"], "数学Ⅰ")
        self.assertEqual(by_ext["s3"]["due_date"], "2026-12-30")
        self.assertEqual(by_ext["s4"]["due_date"], "2027-01-10")

    def test_classi_large_section_chunked_and_cached_individually(self) -> None:
        post1 = "2026/12/10 10:00\n" + ("古い投稿の本文です。" * 80)
        post2 = "2026/12/12 15:00\n" + ("2つ目の投稿の本文です。" * 80) + "\n12/20に球技大会を実施します。"
        raw = self.root / "raw.json"
        raw.write_text(
            json.dumps(
                {
                    "run_date": "2026-12-13",
                    "classi": {
                        "status": "ok",
                        "sections": {"group2_feed": {"url": "https://platform.classi.jp/group2/", "text": post1 + "\n\n" + post2}},
                    },
                    "loilo": {"status": "ok", "active_submissions": [], "recent_timeline": []},
                }
            ),
            encoding="utf-8",
        )
        cache = self.root / "cache.json"
        ai_in = self.root / "ai_in.json"
        meta = self.root / "meta.json"
        collected = self.root / "collected.json"
        ai_out = self.root / "ai_out.json"

        r1 = json.loads(
            run_cli(
                "prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
                "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected),
            ).stdout
        )
        self.assertGreaterEqual(r1["items_sent_to_ai"], 2)
        in_data = json.loads(ai_in.read_text(encoding="utf-8"))
        self.assertTrue(any("球技大会" in it["text"] for it in in_data["items"]))

        ai_out.write_text(
            json.dumps({"results": [{"ref_id": it["ref_id"], "assignments": [], "events": [], "notices": []} for it in in_data["items"]]}),
            encoding="utf-8",
        )
        run_cli("merge", "--meta", str(meta), "--ai-output", str(ai_out), "--cache", str(cache), "--config", str(self.config), "--out-collected", str(collected))

        post3 = "2026/12/13 08:00\n新着連絡: 12/18は体操服を持参してください。"
        raw.write_text(
            json.dumps(
                {
                    "run_date": "2026-12-13",
                    "classi": {
                        "status": "ok",
                        "sections": {"group2_feed": {"url": "https://platform.classi.jp/group2/", "text": post3 + "\n\n" + post1 + "\n\n" + post2}},
                    },
                    "loilo": {"status": "ok", "active_submissions": [], "recent_timeline": []},
                }
            ),
            encoding="utf-8",
        )
        r2 = json.loads(
            run_cli(
                "prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
                "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected),
            ).stdout
        )
        self.assertEqual(r2["items_sent_to_ai"], 1)

    def test_refresh_summary_updates_collected_date(self) -> None:
        collected = self.root / "collected.json"
        collected.write_text(
            json.dumps({"collected_at": "2026-12-13T07:00:00+09:00", "run_date": "2026-12-13", "assignments": []}),
            encoding="utf-8",
        )
        run_cli("refresh-summary", "--collected", str(collected), "--now", "2026-12-14T07:00:00+09:00")
        updated = json.loads(collected.read_text(encoding="utf-8"))
        self.assertEqual(updated["run_date"], "2026-12-14")
        self.assertTrue(updated["collected_at"].startswith("2026-12-14T07:00:00"))

    def test_item_cache_jp_timeline_ocr_and_period_8(self) -> None:
        raw = self.root / "raw.json"
        raw.write_text(
            json.dumps(
                {
                    "run_date": "2026-12-13",
                    "classi": {"status": "ok", "sections": {}},
                    "loilo": {
                        "status": "ok",
                        "active_submissions": [],
                        "recent_timeline": [
                            {
                                "course": "数I",
                                "entries": [
                                    "12月7日(月) 16:55 (担当先生 -> 全体共有) [画像OCR (conf:82): <ocr_text>8限に補習あり</ocr_text>]",
                                    "12月7日(月) 17:00 (担当先生 -> 全体共有) [元テキスト: <card_text>お疲れ様でした。</card_text>]",
                                ],
                            }
                        ],
                    },
                }
            ),
            encoding="utf-8",
        )
        cache = self.root / "cache.json"
        ai_in = self.root / "ai_in.json"
        meta = self.root / "meta.json"
        collected = self.root / "collected.json"
        ai_out = self.root / "ai_out.json"

        run_cli(
            "prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
            "--timetable", str(self.timetable), "--out-input", str(ai_in), "--out-meta", str(meta),
            "--out-collected", str(collected), "--now", "2026-12-13T07:00:00+09:00",
        )
        in_data = json.loads(ai_in.read_text(encoding="utf-8"))
        ocr_item = next(x for x in in_data["items"] if "補習" in x["text"])
        self.assertTrue(ocr_item["is_ocr_only"])
        self.assertEqual(ocr_item["ocr_conf"], 82)
        self.assertEqual(ocr_item["posted_at"], "12月7日(月) 16:55")
        self.assertIn("timetable_hint", in_data)

        ai_out.write_text(
            json.dumps(
                {
                    "results": [
                        {
                            "ref_id": ocr_item["ref_id"],
                            "assignments": [],
                            "events": [{"category": "補習", "title": "数I 補習", "date": "2026-12-14", "period": 8}],
                            "notices": [],
                        },
                        {"ref_id": 2, "assignments": [], "events": [], "notices": []},
                    ]
                }
            ),
            encoding="utf-8",
        )
        run_cli("merge", "--meta", str(meta), "--ai-output", str(ai_out), "--cache", str(cache), "--config", str(self.config), "--out-collected", str(collected))
        col = json.loads(collected.read_text(encoding="utf-8"))
        ev = col["events"][0]
        self.assertEqual(ev["title"], "[OCR要確認] 数学Ⅰ 補習")
        self.assertEqual(ev["start_time"], "16:10")
        self.assertEqual(ev["end_time"], "16:55")
        self.assertEqual(ev["category"], "補習")

        r2 = json.loads(
            run_cli(
                "prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
                "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected),
            ).stdout
        )
        self.assertFalse(r2["needs_ai"])

    def test_ai_failure_and_batch_cap_graceful_degradation(self) -> None:
        self.config.write_text(json.dumps({"max_ai_items_per_run": 2, "max_ai_input_chars": 24000}), encoding="utf-8")
        raw = self.root / "raw.json"
        raw.write_text(
            json.dumps(
                {
                    "run_date": "2026-12-13",
                    "classi": {"status": "ok", "sections": {"notification": ["連絡1", "連絡2", "連絡3"]}},
                    "loilo": {
                        "status": "ok",
                        "active_submissions": [{"course": "英語", "title": "単語テスト", "deadline_text": "2026-12-16", "external_id": "e1"}],
                        "recent_timeline": [],
                    },
                }
            ),
            encoding="utf-8",
        )
        cache = self.root / "cache.json"
        ai_in = self.root / "ai_in.json"
        meta = self.root / "meta.json"
        collected = self.root / "collected.json"

        r1 = json.loads(
            run_cli(
                "prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
                "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected),
            ).stdout
        )
        self.assertEqual(r1["items_sent_to_ai"], 2)
        self.assertTrue(r1["batch_truncated"])

        run_cli("merge", "--meta", str(meta), "--ai-failed", "--cache", str(cache), "--config", str(self.config), "--out-collected", str(collected))
        col = json.loads(collected.read_text(encoding="utf-8"))
        self.assertTrue(col["ai_partial_failure"])
        self.assertEqual(len(col["assignments"]), 1)
        self.assertEqual(len(json.loads(cache.read_text(encoding="utf-8"))["entries"]), 0)

    def test_audit_alias_boundary_and_deadline_validation(self) -> None:
        sys.path.insert(0, str(SCRIPT.parent))
        import pre_processor as pp
        aliases = {"数学I": "数学Ⅰ", "数I": "数学Ⅰ", "英コミI": "英コミⅠ"}
        self.assertEqual(pp.normalize_subject("数学II", aliases), "数学II")
        self.assertEqual(pp.normalize_subject("英コミII", aliases), "英コミII")
        self.assertEqual(pp.normalize_subject("数学I", aliases), "数学Ⅰ")
        import datetime as dt
        base = dt.date(2026, 12, 14)
        due, _, _ = pp._extract_due_from_deadline({"deadline_text": "2026/12/10配布 明日締切"}, base)
        self.assertIsNone(due)
        due, _, _ = pp._extract_due_from_deadline({"deadline_text": "2026/13/40 25:99"}, base)
        self.assertIsNone(due)
        due, tm, _ = pp._extract_due_from_deadline({"deadline_text": "明日 22時"}, base)
        self.assertEqual((due, tm), ("2026-12-15", "22:00"))

    def test_audit_corrupt_raw_fails(self) -> None:
        raw = self.root / "raw.json"; raw.write_text("{broken", encoding="utf-8")
        cache = self.root / "cache.json"; ai_in = self.root / "in.json"
        meta = self.root / "meta.json"; collected = self.root / "col.json"
        collected.write_text('{"keep": true}', encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "prepare", "--raw", str(raw), "--cache", str(cache),
             "--config", str(self.config), "--out-input", str(ai_in), "--out-meta", str(meta),
             "--out-collected", str(collected)],
            capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(json.loads(collected.read_text(encoding="utf-8")), {"keep": True})

    def test_pr16_low_conf_ocr_null_date_event_demoted_to_notice_and_cached(self) -> None:
        raw = self.root / "raw.json"
        raw.write_text(
            json.dumps(
                {
                    "run_date": "2026-12-14",
                    "classi": {"status": "ok", "sections": {}},
                    "loilo": {
                        "status": "ok",
                        "active_submissions": [],
                        "recent_timeline": [
                            {"course": "数学I", "entries": ["12月14日(月) 09:00 [画像OCR (conf:55): <ocr_text>テスト範囲 P10</ocr_text>]"]}
                        ],
                    },
                }
            ),
            encoding="utf-8",
        )
        cache = self.root / "cache.json"
        ai_in = self.root / "ai_in.json"
        meta = self.root / "meta.json"
        ai_out = self.root / "ai_out.json"
        collected = self.root / "collected.json"

        r1 = json.loads(
            run_cli(
                "prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
                "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected),
            ).stdout
        )
        self.assertTrue(r1["needs_ai"])
        in_data = json.loads(ai_in.read_text(encoding="utf-8"))
        self.assertTrue(in_data["items"][0]["is_ocr_only"])
        self.assertEqual(in_data["items"][0]["ocr_conf"], 55)

        ai_out.write_text(
            json.dumps(
                {
                    "results": [
                        {
                            "ref_id": 1,
                            "assignments": [],
                            "events": [
                                {
                                    "category": "テスト",
                                    "title": "数学小テスト",
                                    "date": None,
                                    "end_date": None,
                                    "start_time": None,
                                    "end_time": None,
                                    "period": None,
                                    "note": "範囲 P10",
                                }
                            ],
                            "notices": [],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        m = json.loads(
            run_cli(
                "merge", "--meta", str(meta), "--ai-output", str(ai_out),
                "--cache", str(cache), "--config", str(self.config), "--out-collected", str(collected),
            ).stdout
        )
        self.assertFalse(m["ai_partial_failure"])
        col = json.loads(collected.read_text(encoding="utf-8"))
        self.assertEqual(len(col["events"]), 0)
        self.assertEqual(len(col["notices"]), 1)
        self.assertIn("数学小テスト", col["notices"][0]["title"])
        self.assertIn("[OCR要確認]", col["notices"][0]["title"])
        self.assertIn("日付未確定", col["notices"][0]["summary"])

        # Cached cleanly: second prepare does not re-send to AI.
        r2 = json.loads(
            run_cli(
                "prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
                "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected),
            ).stdout
        )
        self.assertFalse(r2["needs_ai"])

    def test_pr16_group2_feed_assignment_subject_not_section_name(self) -> None:
        self.config.write_text(json.dumps({"subject_aliases": {"数学I": "数学Ⅰ"}}), encoding="utf-8")
        raw = self.root / "raw.json"
        raw.write_text(
            json.dumps(
                {
                    "run_date": "2026-12-14",
                    "classi": {
                        "status": "ok",
                        "sections": {
                            "group2_feed": {
                                "url": "https://platform.classi.jp/group2/",
                                "text": "数学プリントとアンケートを提出してください。",
                            }
                        },
                    },
                    "loilo": {"status": "ok", "active_submissions": [], "recent_timeline": []},
                }
            ),
            encoding="utf-8",
        )
        cache = self.root / "cache.json"
        ai_in = self.root / "ai_in.json"
        meta = self.root / "meta.json"
        ai_out = self.root / "ai_out.json"
        collected = self.root / "collected.json"

        run_cli(
            "prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
            "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected),
        )
        ai_out.write_text(
            json.dumps(
                {
                    "results": [
                        {
                            "ref_id": 1,
                            "assignments": [
                                {"subject": "数学I", "title": "演習プリント", "due_date": "2026-12-18", "due_time": None, "note": ""},
                                {"subject": None, "title": "進路アンケート", "due_date": "2026-12-19", "due_time": None, "note": ""},
                            ],
                            "events": [],
                            "notices": [],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        run_cli(
            "merge", "--meta", str(meta), "--ai-output", str(ai_out),
            "--cache", str(cache), "--config", str(self.config), "--out-collected", str(collected),
        )
        col = json.loads(collected.read_text(encoding="utf-8"))
        self.assertEqual(col["assignments"][0]["subject"], "数学Ⅰ")
        self.assertEqual(col["assignments"][1]["subject"], "")
        self.assertNotEqual(col["assignments"][1]["subject"], "group2_feed")

    def test_pr16_loilo_submission_ai_fallback_propagates_submitted_and_cache_key(self) -> None:
        raw = self.root / "raw.json"
        cache = self.root / "cache.json"
        ai_in = self.root / "ai_in.json"
        meta = self.root / "meta.json"
        ai_out = self.root / "ai_out.json"
        collected = self.root / "collected.json"

        def write_raw(submitted_flag: bool) -> None:
            raw.write_text(
                json.dumps(
                    {
                        "run_date": "2026-12-14",
                        "classi": {"status": "ok", "sections": {}},
                        "loilo": {
                            "status": "ok",
                            "active_submissions": [
                                {
                                    "course": "英語",
                                    "title": "エッセイ課題",
                                    "deadline_text": "来週中",
                                    "external_id": "sub-99",
                                    "submitted": submitted_flag,
                                }
                            ],
                            "recent_timeline": [],
                        },
                    }
                ),
                encoding="utf-8",
            )

        write_raw(False)
        r1 = json.loads(
            run_cli(
                "prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
                "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected),
            ).stdout
        )
        self.assertTrue(r1["needs_ai"])
        ai_out.write_text(
            json.dumps(
                {
                    "results": [
                        {
                            "ref_id": 1,
                            "assignments": [
                                {"subject": "英語", "title": "エッセイ課題", "due_date": "2026-12-21", "due_time": None, "note": ""}
                            ],
                            "events": [],
                            "notices": [],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        run_cli(
            "merge", "--meta", str(meta), "--ai-output", str(ai_out),
            "--cache", str(cache), "--config", str(self.config), "--out-collected", str(collected),
        )
        col1 = json.loads(collected.read_text(encoding="utf-8"))
        self.assertFalse(col1["assignments"][0]["submitted"])

        # Flip submitted -> True: cache key must change, and merged output must reflect submitted=True
        write_raw(True)
        r2 = json.loads(
            run_cli(
                "prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
                "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected),
            ).stdout
        )
        self.assertTrue(r2["needs_ai"])
        run_cli(
            "merge", "--meta", str(meta), "--ai-output", str(ai_out),
            "--cache", str(cache), "--config", str(self.config), "--out-collected", str(collected),
        )
        col2 = json.loads(collected.read_text(encoding="utf-8"))
        self.assertTrue(col2["assignments"][0]["submitted"])

    def test_pr16_evening_rollover_hour_unified_across_three_paths(self) -> None:
        sys.path.insert(0, str(SCRIPT.parent))
        import sync_planner
        import datetime as dt

        cfg_data = {
            "morning_summary": {
                "enabled": True,
                "evening_rollover_hour": 15,
            }
        }
        self.config.write_text(json.dumps(cfg_data), encoding="utf-8")
        now_iso = "2026-12-14T16:00:00+09:00"

        raw = self.root / "raw.json"
        raw.write_text(
            json.dumps(
                {
                    "content_hash": "h-roll",
                    "classi": {"status": "ok"},
                    "loilo": {"status": "ok"},
                }
            ),
            encoding="utf-8",
        )
        last = self.root / "last.json"
        last.write_text(json.dumps({"content_hash": "h-roll", "summary_date": "2026-12-14"}), encoding="utf-8")
        chk = json.loads(
            run_cli(
                "check-state", "--raw", str(raw), "--last-state", str(last),
                "--config", str(self.config), "--now", now_iso,
            ).stdout
        )

        col_path = self.root / "collected.json"
        col_path.write_text(json.dumps({"run_date": "2026-12-14", "assignments": [], "events": [], "notices": []}), encoding="utf-8")
        run_cli("refresh-summary", "--collected", str(col_path), "--config", str(self.config), "--now", now_iso)
        refreshed_summary_date = json.loads(col_path.read_text(encoding="utf-8"))["summary_date"]

        win = sync_planner.compute_sync_window(cfg_data, now_jst=dt.datetime.fromisoformat(now_iso))
        self.assertEqual(chk["summary_date"], "2026-12-15")
        self.assertEqual(refreshed_summary_date, "2026-12-15")
        self.assertEqual(win["summary_date"], "2026-12-15")

    def test_pr16_stage2_force_sync_false_and_batch_truncated_skips_record_synced(self) -> None:
        import shutil
        import os

        stage2_src = SCRIPT.parent / "scripts" / "run_stage2_optimized.sh"
        work_repo = self.root / "repo"
        (work_repo / "scripts").mkdir(parents=True)
        (work_repo / "data").mkdir(parents=True)
        shutil.copy2(SCRIPT, work_repo / "pre_processor.py")
        shutil.copy2(SCRIPT.parent / "stage2_runner.py", work_repo / "stage2_runner.py")
        shutil.copy2(SCRIPT.parent / "sync_common.py", work_repo / "sync_common.py")
        shutil.copy2(stage2_src, work_repo / "scripts" / "run_stage2_optimized.sh")

        record_marker = work_repo / "data" / "record_synced_called.txt"
        stub_planner = work_repo / "sync_planner.py"
        stub_planner.write_text(
            "import sys\n"
            "from pathlib import Path\n"
            "def compute_sync_window(config, now_jst=None):\n"
            "    return {'existing_events_argv': [sys.executable, '-c', 'print(\"[]\")']}\n"
            "def _extract_existing_events(raw):\n"
            "    return raw if isinstance(raw, list) else []\n"
            "def compute_sync_plan(collected, existing_events, config):\n"
            "    return {'actions': [], 'counts': {'create': 0, 'update': 0, 'replace': 0, 'skip': 0}}\n"
            "def execute_sync_plan(plan):\n"
            "    return {'ok': True, 'failed_actions': 0, 'aborted_auth': False}\n"
            "def record_synced_state(data_dir, config, now_jst=None):\n"
            "    (Path(data_dir) / 'record_synced_called.txt').write_text('yes', encoding='utf-8')\n"
            "    return {}\n"
            "def format_3lines_summary(data_dir, ai_failed_reason=''):\n"
            "    return '取得: テスト / 新規登録: 0件 / 重複スキップ: 0件\\n主な内容: テスト\\n要確認: なし'\n",
            encoding="utf-8",
        )

        # Case 1: FORCE_SYNC=false with matching hash & summary_date -> noop (exit 0)
        (work_repo / "config.json").write_text(
            json.dumps({"morning_summary": {"evening_rollover_hour": 18}, "max_ai_items_per_run": 25}),
            encoding="utf-8",
        )
        (work_repo / "data" / "raw_scrape.json").write_text(
            json.dumps({"content_hash": "same-hash", "classi": {"status": "ok"}, "loilo": {"status": "ok"}}),
            encoding="utf-8",
        )
        chk_now = json.loads(
            run_cli(
                "check-state",
                "--raw", str(work_repo / "data" / "raw_scrape.json"),
                "--last-state", str(work_repo / "data" / "last_synced_state.json"),
                "--config", str(work_repo / "config.json"),
            ).stdout
        )
        (work_repo / "data" / "last_synced_state.json").write_text(
            json.dumps({"content_hash": "same-hash", "summary_date": chk_now["summary_date"]}),
            encoding="utf-8",
        )
        env = dict(os.environ)
        env.update({"REPO_DIR": str(work_repo), "FORCE_SYNC": "false", "PYTHON_BIN": sys.executable})
        p1 = subprocess.run(
            ["bash", str(work_repo / "scripts" / "run_stage2_optimized.sh")],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p1.returncode, 0, msg=p1.stderr)
        self.assertIn("mode=noop", p1.stderr)

        # Case 2: max_ai_items_per_run=0 with unprocessed item -> batch_truncated=1 -> --record-synced NOT called
        (work_repo / "config.json").write_text(
            json.dumps({"morning_summary": {"evening_rollover_hour": 18}, "max_ai_items_per_run": 0}),
            encoding="utf-8",
        )
        (work_repo / "data" / "raw_scrape.json").write_text(
            json.dumps(
                {
                    "run_date": "2026-12-14",
                    "content_hash": "new-hash",
                    "classi": {"status": "ok", "sections": {"notification": ["未処理のお知らせ"]}},
                    "loilo": {"status": "ok", "active_submissions": [], "recent_timeline": []},
                }
            ),
            encoding="utf-8",
        )
        env["FORCE_SYNC"] = "true"
        p2 = subprocess.run(
            ["bash", str(work_repo / "scripts" / "run_stage2_optimized.sh")],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p2.returncode, 0, msg=p2.stderr)
        self.assertFalse(record_marker.exists())

    def test_pr17_failed_item_moves_to_tail_and_enters_24h_cooldown_after_3_failures(self) -> None:
        raw_path = self.root / "raw.json"
        cfg_path = self.root / "config.json"
        cache_path = self.root / "cache.json"
        out_input = self.root / "ai_input.json"
        out_meta = self.root / "ai_meta.json"
        out_collected = self.root / "collected.json"
        ai_out_path = self.root / "ai_out.json"

        raw_data = {
            "run_date": "2026-12-14",
            "classi": {
                "status": "ok",
                "sections": {
                    "notification": {"text": "2026/12/14 08:00\n不良アイテムA"},
                    "message": {"text": "2026/12/14 09:00\n正常アイテムB"},
                },
            },
            "loilo": {"status": "ok", "active_submissions": [], "recent_timeline": []},
        }
        raw_path.write_text(json.dumps(raw_data, ensure_ascii=False), encoding="utf-8")
        cfg_path.write_text(json.dumps({"max_ai_items_per_run": 1}), encoding="utf-8")

        t0 = "2026-12-14T07:00:00+09:00"
        # Run 1: item A is first in queue, sent to AI, fails (invalid/missing)
        p1 = json.loads(
            run_cli(
                "prepare", "--raw", str(raw_path), "--cache", str(cache_path),
                "--config", str(cfg_path), "--out-input", str(out_input),
                "--out-meta", str(out_meta), "--out-collected", str(out_collected),
                "--now", t0,
            ).stdout
        )
        self.assertTrue(p1["needs_ai"])
        in1 = json.loads(out_input.read_text(encoding="utf-8"))
        self.assertEqual(len(in1["items"]), 1)
        self.assertIn("不良アイテムA", in1["items"][0]["text"])

        # AI returns valid JSON, but target ref_id is missing -> per-item failure
        ai_out_path.write_text(json.dumps({"results": []}), encoding="utf-8")
        run_cli(
            "merge", "--meta", str(out_meta), "--ai-output", str(ai_out_path),
            "--cache", str(cache_path), "--config", str(cfg_path),
            "--out-collected", str(out_collected), "--now", t0,
        )

        # Run 2: failed item A is moved to tail; fresh item B is picked first!
        p2 = json.loads(
            run_cli(
                "prepare", "--raw", str(raw_path), "--cache", str(cache_path),
                "--config", str(cfg_path), "--out-input", str(out_input),
                "--out-meta", str(out_meta), "--out-collected", str(out_collected),
                "--now", "2026-12-14T07:10:00+09:00",
            ).stdout
        )
        self.assertTrue(p2["needs_ai"])
        in2 = json.loads(out_input.read_text(encoding="utf-8"))
        self.assertIn("正常アイテムB", in2["items"][0]["text"])

        # Mark item B as succeeded
        ai_out_path.write_text(
            json.dumps({"results": [{"ref_id": 1, "assignments": [], "events": [], "notices": [{"title": "B連絡", "note": "ok"}]}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        run_cli(
            "merge", "--meta", str(out_meta), "--ai-output", str(ai_out_path),
            "--cache", str(cache_path), "--config", str(cfg_path),
            "--out-collected", str(out_collected), "--now", "2026-12-14T07:10:00+09:00",
        )

        # Runs 3 and 4: item A fails a 2nd and 3rd time -> enters 24h cooldown
        for ts in ("2026-12-14T07:20:00+09:00", "2026-12-14T07:30:00+09:00"):
            prep = json.loads(
                run_cli(
                    "prepare", "--raw", str(raw_path), "--cache", str(cache_path),
                    "--config", str(cfg_path), "--out-input", str(out_input),
                    "--out-meta", str(out_meta), "--out-collected", str(out_collected),
                    "--now", ts,
                ).stdout
            )
            self.assertTrue(prep["needs_ai"])
            ai_out_path.write_text(json.dumps({"results": []}), encoding="utf-8")
            run_cli(
                "merge", "--meta", str(out_meta), "--ai-output", str(ai_out_path),
                "--cache", str(cache_path), "--config", str(cfg_path),
                "--out-collected", str(out_collected), "--now", ts,
            )

        cache_after = json.loads(cache_path.read_text(encoding="utf-8"))
        self.assertEqual(len(cache_after["failures"]), 1)
        fail_entry = next(iter(cache_after["failures"].values()))
        self.assertEqual(fail_entry["count"], 3)
        self.assertIsNotNone(fail_entry["next_retry_at"])

        # Within 24h cooldown (12h later): item A is skipped -> needs_ai=False
        p_cool = json.loads(
            run_cli(
                "prepare", "--raw", str(raw_path), "--cache", str(cache_path),
                "--config", str(cfg_path), "--out-input", str(out_input),
                "--out-meta", str(out_meta), "--out-collected", str(out_collected),
                "--now", "2026-12-14T19:30:00+09:00",
            ).stdout
        )
        self.assertFalse(p_cool["needs_ai"])

        # After 24h cooldown (25h later): item A is eligible again
        p_retry = json.loads(
            run_cli(
                "prepare", "--raw", str(raw_path), "--cache", str(cache_path),
                "--config", str(cfg_path), "--out-input", str(out_input),
                "--out-meta", str(out_meta), "--out-collected", str(out_collected),
                "--now", "2026-12-15T08:30:00+09:00",
            ).stdout
        )
        self.assertTrue(p_retry["needs_ai"])

    def test_pr17_compact_ai_input_and_byte_cap(self) -> None:
        raw_path = self.root / "raw_bytes.json"
        cfg_path = self.root / "config_bytes.json"
        cache_path = self.root / "cache_bytes.json"
        out_input = self.root / "ai_input_bytes.json"
        out_meta = self.root / "ai_meta_bytes.json"
        out_collected = self.root / "collected_bytes.json"

        # 3 multibyte items (~1500 bytes each in UTF-8) with max_ai_input_bytes=2500
        posts = "\n".join(
            f"2026/12/14 0{i}:00\n" + ("日本語のお知らせ本文" * 50)
            for i in range(1, 4)
        )
        raw_path.write_text(
            json.dumps(
                {
                    "run_date": "2026-12-14",
                    "classi": {"status": "ok", "sections": {"notification": {"text": posts}}},
                    "loilo": {"status": "ok", "active_submissions": [], "recent_timeline": []},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        cfg_path.write_text(
            json.dumps({"max_ai_items_per_run": 10, "max_ai_input_chars": 24000, "max_ai_input_bytes": 2500}),
            encoding="utf-8",
        )
        res = json.loads(
            run_cli(
                "prepare", "--raw", str(raw_path), "--cache", str(cache_path),
                "--config", str(cfg_path), "--out-input", str(out_input),
                "--out-meta", str(out_meta), "--out-collected", str(out_collected),
                "--now", "2026-12-14T07:00:00+09:00",
            ).stdout
        )
        self.assertTrue(res["needs_ai"])
        self.assertTrue(res["batch_truncated"])
        raw_bytes = out_input.read_bytes()
        self.assertLessEqual(len(raw_bytes), 2500)
        # Compact JSON has no indentation newlines inside
        self.assertEqual(len(raw_bytes.decode("utf-8").strip().splitlines()), 1)

    def test_pr18_resolve_month_day_window_minus14_to_plus330(self) -> None:
        base = dt.date(2026, 12, 14)
        # -14 days -> resolves to same year (recent past)
        self.assertEqual(pre_processor._resolve_month_day(11, 30, base), "2026-11-30")
        # -15 days -> outside [-14, +330] (next year is +350 days) -> None
        self.assertIsNone(pre_processor._resolve_month_day(11, 29, base))
        # -43 days in 2026 / +322 days in 2027 -> resolves to future 2027-11-01
        self.assertEqual(pre_processor._resolve_month_day(11, 1, base), "2027-11-01")
        # +330 days -> boundary inclusive -> resolves to 2027-11-09
        self.assertEqual(pre_processor._resolve_month_day(11, 9, base), "2027-11-09")
        # +331 days (and -34 days in 2026) -> outside [-14, +330] -> None
        self.assertIsNone(pre_processor._resolve_month_day(11, 10, base))
        # Year rollover +32 days -> resolves to 2027-01-15
        self.assertEqual(pre_processor._resolve_month_day(1, 15, base), "2027-01-15")

    def test_pr18_classi_post_boundary_matches_date_with_author_and_splits_chunks(self) -> None:
        self.assertIsNotNone(pre_processor.CLASSI_POST_BOUNDARY_RE.match("2026/12/14 10:30 田中先生"))
        self.assertIsNotNone(pre_processor.CLASSI_POST_BOUNDARY_RE.match("2026年12月14日(月) 08:45 教務部"))
        self.assertIsNotNone(pre_processor.CLASSI_POST_BOUNDARY_RE.match("12月14日（月） 鹿毛"))
        self.assertIsNotNone(pre_processor.CLASSI_POST_BOUNDARY_RE.match("2026/12/14"))
        # Body lines starting with M月D日 followed directly by Japanese particles must not match
        self.assertIsNone(pre_processor.CLASSI_POST_BOUNDARY_RE.match("12月14日までに提出してください"))
        self.assertIsNone(pre_processor.CLASSI_POST_BOUNDARY_RE.match("12月14日の授業は教室変更です"))

        text = "\n".join(
            [
                "2026/12/14 10:30 田中先生",
                "12月14日までに数学プリントを提出してください。" * 4,
                "2026/12/15 08:15 教務部",
                "来週の保護者会について案内を配布しました。" * 4,
            ]
        )
        chunks = pre_processor.split_classi_section_text(text, max_chunk_chars=130)
        self.assertEqual(len(chunks), 2)
        self.assertTrue(chunks[0].startswith("2026/12/14 10:30 田中先生"))
        self.assertTrue(chunks[1].startswith("2026/12/15 08:15 教務部"))

    def test_ai_failed_3_times_does_not_increment_failures_and_retries_immediately(self) -> None:
        raw_path = self.root / "raw_ai_fail.json"
        cfg_path = self.root / "config_ai_fail.json"
        cache_path = self.root / "cache_ai_fail.json"
        out_input = self.root / "ai_input_fail.json"
        out_meta = self.root / "ai_meta_fail.json"
        out_collected = self.root / "collected_fail.json"
        ai_out_path = self.root / "ai_out_corrupt.json"

        raw_path.write_text(
            json.dumps(
                {
                    "run_date": "2026-12-14",
                    "classi": {
                        "status": "ok",
                        "sections": {"notification": {"text": "2026/12/14 08:00\n重要連絡: 明日の持ち物"}},
                    },
                    "loilo": {"status": "ok", "active_submissions": [], "recent_timeline": []},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        cfg_path.write_text(json.dumps({"max_ai_items_per_run": 5}), encoding="utf-8")

        for ts in (
            "2026-12-14T07:00:00+09:00",
            "2026-12-14T07:10:00+09:00",
            "2026-12-14T07:20:00+09:00",
        ):
            prep = json.loads(
                run_cli(
                    "prepare", "--raw", str(raw_path), "--cache", str(cache_path),
                    "--config", str(cfg_path), "--out-input", str(out_input),
                    "--out-meta", str(out_meta), "--out-collected", str(out_collected),
                    "--now", ts,
                ).stdout
            )
            self.assertTrue(prep["needs_ai"])
            run_cli(
                "merge", "--meta", str(out_meta), "--ai-failed",
                "--cache", str(cache_path), "--config", str(cfg_path),
                "--out-collected", str(out_collected), "--now", ts,
            )

        # Also verify whole-response JSON parse failure does not increment failures
        ai_out_path.write_text("{not valid json", encoding="utf-8")
        run_cli(
            "merge", "--meta", str(out_meta), "--ai-output", str(ai_out_path),
            "--cache", str(cache_path), "--config", str(cfg_path),
            "--out-collected", str(out_collected), "--now", "2026-12-14T07:25:00+09:00",
        )

        cache_after = json.loads(cache_path.read_text(encoding="utf-8"))
        self.assertEqual(cache_after["failures"], {})

        # Immediately after recovery, the item is still eligible for AI analysis
        prep_after = json.loads(
            run_cli(
                "prepare", "--raw", str(raw_path), "--cache", str(cache_path),
                "--config", str(cfg_path), "--out-input", str(out_input),
                "--out-meta", str(out_meta), "--out-collected", str(out_collected),
                "--now", "2026-12-14T07:30:00+09:00",
            ).stdout
        )
        self.assertTrue(prep_after["needs_ai"])
        self.assertEqual(prep_after["items_sent_to_ai"], 1)

    def test_ai_input_omits_default_keys_and_preserves_non_default_keys(self) -> None:
        raw_path = self.root / "raw_omit.json"
        cache_path = self.root / "cache_omit.json"
        out_input = self.root / "ai_input_omit.json"
        out_meta = self.root / "ai_meta_omit.json"
        out_collected = self.root / "collected_omit.json"

        raw_path.write_text(
            json.dumps(
                {
                    "run_date": "2026-12-14",
                    "classi": {
                        "status": "ok",
                        "sections": {"notification": ["通常のお知らせ本文です。"]},
                    },
                    "loilo": {
                        "status": "ok",
                        "active_submissions": [],
                        "recent_timeline": [
                            {
                                "course": "数I",
                                "entries": [
                                    "12月14日(月) 09:00 (先生 -> 全体) [画像OCR (conf:82): <ocr_text>プリント提出</ocr_text>]"
                                ],
                            }
                        ],
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        res = json.loads(
            run_cli(
                "prepare", "--raw", str(raw_path), "--cache", str(cache_path),
                "--config", str(self.config), "--out-input", str(out_input),
                "--out-meta", str(out_meta), "--out-collected", str(out_collected),
                "--now", "2026-12-14T07:00:00+09:00",
            ).stdout
        )
        self.assertTrue(res["needs_ai"])
        in_data = json.loads(out_input.read_text(encoding="utf-8"))
        normal_item = next(x for x in in_data["items"] if x["source"] == "classi_notification")
        ocr_item = next(x for x in in_data["items"] if x["source"] == "loilo_timeline")

        self.assertNotIn("posted_at", normal_item)
        self.assertNotIn("is_ocr_only", normal_item)
        self.assertNotIn("ocr_conf", normal_item)
        self.assertEqual(normal_item["text"], "通常のお知らせ本文です。")

        self.assertEqual(ocr_item["posted_at"], "12月14日(月) 09:00")
        self.assertTrue(ocr_item["is_ocr_only"])
        self.assertEqual(ocr_item["ocr_conf"], 82)

        # ref_map still retains all metadata keys
        meta_data = json.loads(out_meta.read_text(encoding="utf-8"))
        normal_ref = meta_data["ref_map"][str(normal_item["ref_id"])]
        self.assertIn("posted_at", normal_ref)
        self.assertIn("is_ocr_only", normal_ref)
        self.assertIn("ocr_conf", normal_ref)

    def test_reconcile_timeline_assignments_by_subject_and_due_date(self) -> None:
        items = [
            {
                "source": "loilo_submission",
                "external_id": "sub-60",
                "subject": "論理・表現Ⅰ",
                "title": "[ロイロ課題] 論理・表現Ⅰ: 60",
                "due_date": "2026-12-13",
                "submitted": True,
            },
            {
                "source": "loilo_submission",
                "external_id": "sub-61",
                "subject": "論理・表現Ⅰ",
                "title": "[ロイロ課題] 論理・表現Ⅰ: 61",
                "due_date": "2026-12-13",
                "submitted": True,
            },
            {
                "source": "loilo_submission",
                "external_id": "sub-l23",
                "subject": "論理・表現Ⅰ",
                "title": "[ロイロ課題] 論理・表現Ⅰ: L23 Exercises",
                "due_date": "2026-12-13",
                "submitted": True,
            },
            {
                "source": "loilo_submission",
                "external_id": "sub-l22",
                "subject": "論理・表現Ⅰ",
                "title": "[ロイロ課題] 論理・表現Ⅰ: L22 WORKBOOK",
                "due_date": "2026-12-09",
                "submitted": False,
            },
            {
                "source": "loilo_timeline",
                "subject": "論理・表現Ⅰ",
                "title": "提出物(プリント60・61、Exercises L23)",
                "due_date": "2026-12-13",
                "submitted": False,
            },
            {
                "source": "loilo_timeline",
                "subject": "論理・表現Ⅰ",
                "title": "L22 WORKBOOK 提出",
                "due_date": "2026-12-09",
                "submitted": False,
            },
            {
                "source": "loilo_timeline",
                "subject": "英コミⅠ",
                "title": "週末課題(TOPIC 1)",
                "due_date": "2026-12-14",
                "submitted": False,
            },
        ]
        reconciled = pre_processor.reconcile_timeline_assignments(items)
        by_title = {x["title"]: x for x in reconciled if x["source"] == "loilo_timeline"}

        # All matching submission boxes submitted -> timeline marked submitted & verified
        self.assertTrue(by_title["提出物(プリント60・61、Exercises L23)"]["submitted"])
        self.assertTrue(by_title["提出物(プリント60・61、Exercises L23)"]["submission_verified"])

        # Matching submission box still unsubmitted -> timeline stays unsubmitted & verified
        self.assertFalse(by_title["L22 WORKBOOK 提出"]["submitted"])
        self.assertTrue(by_title["L22 WORKBOOK 提出"]["submission_verified"])

        # No matching submission box -> submission_verified is False
        self.assertFalse(by_title["週末課題(TOPIC 1)"]["submitted"])
        self.assertFalse(by_title["週末課題(TOPIC 1)"]["submission_verified"])

    def test_audit_fix_timetable_hint_extracts_column_oriented_weekday_rows(self) -> None:
        real_tt = SCRIPT.parent / "docs" / "timetable-2026.md"
        # Tuesday 2026-12-15 -> targets 火 and 水 (+ 金 mentioned in text)
        hint = pre_processor.extract_timetable_hint(
            real_tt, ["金曜の3限は時間割変更です"], dt.date(2026, 12, 15)
        )
        self.assertIsNotNone(hint)
        assert hint is not None
        self.assertIn("| 限 | 火 | 水 | 金 |", hint)
        self.assertIn("英会話／ピエール・ジェイムズ", hint)
        self.assertIn("家庭基礎／天本", hint)
        self.assertNotIn("生物基礎／吉留", hint)  # Mon/Thu column omitted to save tokens

        # Saturday fallback (no weekday mentioned) still returns actual period rows
        sat_hint = pre_processor.extract_timetable_hint(real_tt, ["来週の補習について"], dt.date(2026, 12, 12))
        self.assertIsNotNone(sat_hint)
        assert sat_hint is not None
        self.assertIn("物理基礎／白澤", sat_hint)

    def test_audit_fix_check_state_morning_after_evening_rollover_returns_summary_only(self) -> None:
        raw = self.root / "raw_ov.json"
        last = self.root / "last_ov.json"
        raw.write_text(
            json.dumps({"content_hash": "same-h", "classi": {"status": "ok"}, "loilo": {"status": "ok"}}),
            encoding="utf-8",
        )
        # Evening run on Dec 15 21:30 rolled summary_date to Dec 16, but run_date was Dec 15
        last.write_text(
            json.dumps({
                "content_hash": "same-h",
                "run_date": "2026-12-15",
                "summary_date": "2026-12-16",
                "synced_at": "2026-12-15T21:30:00+09:00",
            }),
            encoding="utf-8",
        )
        # Next morning Dec 16 07:00: summary_date is still Dec 16, but run_date changed -> summary_only!
        res = json.loads(
            run_cli(
                "check-state", "--raw", str(raw), "--last-state", str(last),
                "--config", str(self.config), "--now", "2026-12-16T07:00:00+09:00",
            ).stdout
        )
        self.assertEqual(res["state"], "summary_only")

        # Same day Dec 16 after syncing on Dec 16 -> noop
        last.write_text(
            json.dumps({
                "content_hash": "same-h",
                "run_date": "2026-12-16",
                "summary_date": "2026-12-16",
                "synced_at": "2026-12-16T07:00:00+09:00",
            }),
            encoding="utf-8",
        )
        res2 = json.loads(
            run_cli(
                "check-state", "--raw", str(raw), "--last-state", str(last),
                "--config", str(self.config), "--now", "2026-12-16T09:00:00+09:00",
            ).stdout
        )
        self.assertEqual(res2["state"], "noop")

    def test_audit_fix_deadline_mixed_month_day_24h_period_trim_chunk_and_json_parser(self) -> None:
        base = dt.date(2026, 12, 14)
        # Mixed relative + M月D日 must defer to AI
        due, tm, _ = pre_processor._extract_due_from_deadline({"deadline_text": "今日配布 12月20日締切"}, base)
        self.assertIsNone(due)
        self.assertIsNone(tm)
        # 24:00 normalizes to 23:59
        due2, tm2, _ = pre_processor._extract_due_from_deadline({"deadline_text": "明日 24:00"}, base)
        self.assertEqual((due2, tm2), ("2026-12-15", "23:59"))
        # Context time with 時まで when multiple times exist
        due3, tm3, _ = pre_processor._extract_due_from_deadline({"deadline_text": "明日 9:00配布 17時まで"}, base)
        self.assertEqual((due3, tm3), ("2026-12-15", "17:00"))

        # apply_period_time recovers when start_time is invalid truthy string like "3限"
        ev = pre_processor.apply_period_time({"period": "第3限目", "start_time": "3限", "end_time": ""}, pre_processor.DEFAULT_PERIOD_TIMES)
        self.assertEqual(ev["start_time"], "10:40")
        self.assertEqual(ev["end_time"], "11:25")

        # split_classi_section_text never exceeds max_chunk_chars even with long first line or header
        huge = "2026/12/14 10:00 " + ("あ" * 400) + "\n" + ("い" * 400)
        chunks = pre_processor.split_classi_section_text(huge, max_chunk_chars=150)
        self.assertTrue(all(len(c) <= 150 for c in chunks), msg=[len(c) for c in chunks])

        # smart_trim preserves chronological position of partial important lines and respects max_chars
        text = "12/20 提出締切 " + ("あ" * 100) + "\n" + ("通常行" * 20) + "\n12/21 テスト範囲 " + ("い" * 100)
        trimmed = pre_processor.smart_trim(text, max_chars=140)
        self.assertLessEqual(len(trimmed), 140)
        self.assertIn("12/20", trimmed)

        # parse_ai_json_text tolerates log lines containing braces before/after JSON
        noisy = 'INFO: cfg={a=1}\n{"results": [{"ref_id": 1, "assignments": [], "events": [], "notices": []}]}\nDONE {ok}'
        parsed = pre_processor.parse_ai_json_text(noisy)
        self.assertEqual(len(parsed["results"]), 1)

    def test_audit_fix_notices_deduped_and_capped_at_20(self) -> None:
        raw = self.root / "raw_notices.json"
        raw.write_text(
            json.dumps({
                "run_date": "2026-12-14",
                "classi": {"status": "ok", "sections": {"notification": ["お知らせテスト"]}},
                "loilo": {"status": "ok", "active_submissions": [], "recent_timeline": []},
            }),
            encoding="utf-8",
        )
        cache = self.root / "cache_n.json"
        ai_in = self.root / "ai_in_n.json"
        meta = self.root / "meta_n.json"
        ai_out = self.root / "ai_out_n.json"
        collected = self.root / "col_n.json"
        run_cli("prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
                "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected))
        notices = [{"title": f"連絡{i}", "note": f"要点{i}"} for i in range(25)]
        notices.append({"title": "連絡0", "note": "要点0"})  # duplicate
        ai_out.write_text(json.dumps({"results": [{"ref_id": 1, "assignments": [], "events": [], "notices": notices}]}), encoding="utf-8")
        run_cli("merge", "--meta", str(meta), "--ai-output", str(ai_out), "--cache", str(cache),
                "--config", str(self.config), "--out-collected", str(collected))
        col = json.loads(collected.read_text(encoding="utf-8"))
        self.assertEqual(len(col["notices"]), 20)

    def test_audit_fix_stage2_corrupt_collected_in_summary_only_falls_back_to_prepare(self) -> None:
        import shutil

        stage2_src = SCRIPT.parent / "scripts" / "run_stage2_optimized.sh"
        work_repo = self.root / "repo_corrupt_col"
        (work_repo / "scripts").mkdir(parents=True)
        (work_repo / "data").mkdir(parents=True)
        shutil.copy2(SCRIPT, work_repo / "pre_processor.py")
        shutil.copy2(SCRIPT.parent / "stage2_runner.py", work_repo / "stage2_runner.py")
        shutil.copy2(SCRIPT.parent / "sync_common.py", work_repo / "sync_common.py")
        shutil.copy2(stage2_src, work_repo / "scripts" / "run_stage2_optimized.sh")
        (work_repo / "config.json").write_text(
            json.dumps({"morning_summary": {"evening_rollover_hour": 18}}), encoding="utf-8"
        )
        (work_repo / "data" / "raw_scrape.json").write_text(
            json.dumps({
                "run_date": "2026-12-15",
                "content_hash": "same-h",
                "classi": {"status": "ok", "sections": {}},
                "loilo": {"status": "ok", "active_submissions": [], "recent_timeline": []},
            }),
            encoding="utf-8",
        )
        # Previous day -> check-state returns summary_only
        (work_repo / "data" / "last_synced_state.json").write_text(
            json.dumps({"content_hash": "same-h", "summary_date": "2000-01-01", "run_date": "2000-01-01"}),
            encoding="utf-8",
        )
        # Corrupt collected.json must NOT crash stage2; it should fall back to prepare & rebuild collected.json!
        (work_repo / "data" / "collected.json").write_text("{corrupt json", encoding="utf-8")
        (work_repo / "sync_planner.py").write_text(
            "import sys\n"
            "def compute_sync_window(config, now_jst=None):\n"
            "    return {'existing_events_argv': [sys.executable, '-c', 'print(\"[]\")']}\n"
            "def _extract_existing_events(raw):\n"
            "    return raw if isinstance(raw, list) else []\n"
            "def compute_sync_plan(collected, existing_events, config):\n"
            "    return {'actions': [], 'counts': {'create': 0, 'update': 0, 'replace': 0, 'skip': 0}}\n"
            "def execute_sync_plan(plan):\n"
            "    return {'ok': True, 'failed_actions': 0, 'aborted_auth': False}\n"
            "def record_synced_state(data_dir, config, now_jst=None):\n"
            "    return {}\n"
            "def format_3lines_summary(data_dir, ai_failed_reason=''):\n"
            "    return '取得: 0件 / 新規登録: 0件 / 重複スキップ: 0件\\n主な内容: なし\\n要確認: なし'\n",
            encoding="utf-8",
        )
        env = dict(os.environ)
        env.update({"REPO_DIR": str(work_repo), "FORCE_SYNC": "false", "PYTHON_BIN": sys.executable})
        p = subprocess.run(
            ["bash", str(work_repo / "scripts" / "run_stage2_optimized.sh")],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p.returncode, 0, msg=p.stderr)
        self.assertIn("falling back to prepare", p.stderr)
        rebuilt = json.loads((work_repo / "data" / "collected.json").read_text(encoding="utf-8"))
        self.assertEqual(rebuilt["run_date"], "2026-12-15")

    def test_review_fix_deadline_duration_pm_compact_timetable_multiperiod_chunk_and_refresh(self) -> None:
        base = dt.date(2026, 12, 14)
        # Duration ("1時間") and period ("3時限目") must NOT be misparsed as clock times
        self.assertEqual(
            pre_processor._extract_due_from_deadline({"deadline_text": "明日 (目安1時間)"}, base)[:2],
            ("2026-12-15", None),
        )
        self.assertEqual(
            pre_processor._extract_due_from_deadline({"deadline_text": "明日 3時限目"}, base)[:2],
            ("2026-12-15", None),
        )
        # 12-hour PM/AM expressions convert properly to 24-hour HH:MM
        self.assertEqual(
            pre_processor._extract_due_from_deadline({"deadline_text": "明日 午後5時"}, base)[:2],
            ("2026-12-15", "17:00"),
        )
        self.assertEqual(
            pre_processor._extract_due_from_deadline({"deadline_text": "明日 午後12時30分"}, base)[:2],
            ("2026-12-15", "12:30"),
        )
        self.assertEqual(
            pre_processor._extract_due_from_deadline({"deadline_text": "明日 午前12時"}, base)[:2],
            ("2026-12-15", "00:00"),
        )

        # Multi-period ranges ("3-4限", "3〜4限") map to first period start .. last period end
        ev_rng = pre_processor.apply_period_time({"period": "3-4限", "start_time": "", "end_time": ""}, pre_processor.DEFAULT_PERIOD_TIMES)
        self.assertEqual(ev_rng["start_time"], "10:40")
        self.assertEqual(ev_rng["end_time"], "12:20")

        # split_classi_section_text must not emit an orphan header-only chunk
        text = "2026/12/14\n" + ("あ" * 95) + "\n" + ("い" * 95)
        chunks = pre_processor.split_classi_section_text(text, max_chunk_chars=100)
        self.assertTrue(all(len(c) <= 100 for c in chunks), msg=[len(c) for c in chunks])
        self.assertTrue(all(c.strip() != "2026/12/14" for c in chunks), msg=chunks)
        self.assertTrue(all(c.startswith("2026/12/14\n") for c in chunks), msg=chunks)

        # Compact Markdown timetable header "|限|月|..." without leading spaces still parses
        compact_tt = self.root / "compact_tt.md"
        compact_tt.write_text("# 時間割\n|限|月|火|水|\n|---|---|---|---|\n|1|物理|数学|英語|\n", encoding="utf-8")
        hint = pre_processor.extract_timetable_hint(compact_tt, ["1限の時間割変更"], dt.date(2026, 12, 15))
        self.assertIsNotNone(hint)
        assert hint is not None
        self.assertIn("| 限 | 火 | 水 |", hint)
        self.assertIn("| 1 | 数学 | 英語 |", hint)

        # refresh-summary rejects empty {} collected.json so stage2 falls back to prepare
        empty_col = self.root / "empty_col.json"
        empty_col.write_text("{}", encoding="utf-8")
        p_ref = subprocess.run(
            [sys.executable, str(SCRIPT), "refresh-summary", "--collected", str(empty_col), "--config", str(self.config)],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(p_ref.returncode, 0)

        # LoiLo submission title strips subject alias prefix cleanly
        raw_alias = {
            "run_date": "2026-12-14",
            "classi": {"status": "ok", "sections": {}},
            "loilo": {
                "status": "ok",
                "active_submissions": [
                    {
                        "course": "数I",
                        "title": "数I: 週末プリント",
                        "deadline_text": "12月18日 17:00",
                        "submitted": False,
                        "external_id": "sub-alias-1",
                    }
                ],
                "recent_timeline": [],
            },
        }
        bypassed, unstructured = pre_processor.extract_items_from_raw(raw_alias, dt.date(2026, 12, 14), {"数I": "数学Ⅰ"})
        self.assertEqual(len(bypassed), 1)
        self.assertEqual(len(unstructured), 0)
        self.assertEqual(bypassed[0]["subject"], "数学Ⅰ")
        self.assertEqual(bypassed[0]["title"], "[ロイロ課題] 数学Ⅰ: 週末プリント")

        # run_stage2_optimized.sh strips ANTIGRAVITY_*/RPC_PROXY_* and handles huge --help without SIGPIPE
        import shutil

        stage2_src = SCRIPT.parent / "scripts" / "run_stage2_optimized.sh"
        work_repo = self.root / "repo_sigpipe"
        (work_repo / "scripts").mkdir(parents=True)
        (work_repo / "data").mkdir(parents=True)
        shutil.copy2(SCRIPT, work_repo / "pre_processor.py")
        shutil.copy2(SCRIPT.parent / "stage2_runner.py", work_repo / "stage2_runner.py")
        shutil.copy2(SCRIPT.parent / "sync_common.py", work_repo / "sync_common.py")
        shutil.copy2(stage2_src, work_repo / "scripts" / "run_stage2_optimized.sh")
        (work_repo / "config.json").write_text(json.dumps({"morning_summary": {"evening_rollover_hour": 18}}), encoding="utf-8")
        (work_repo / "data" / "raw_scrape.json").write_text(
            json.dumps({
                "run_date": "2026-12-15",
                "content_hash": "h-sigpipe",
                "classi": {"status": "ok", "sections": {}},
                "loilo": {"status": "ok", "active_submissions": [], "recent_timeline": []},
            }),
            encoding="utf-8",
        )
        (work_repo / "sync_planner.py").write_text(
            "import os, sys\n"
            "from pathlib import Path\n"
            "def compute_sync_window(config, now_jst=None):\n"
            "    return {'existing_events_argv': [sys.executable, '-c', 'print(\"[]\")']}\n"
            "def _extract_existing_events(raw):\n"
            "    return raw if isinstance(raw, list) else []\n"
            "def compute_sync_plan(collected, existing_events, config):\n"
            "    return {'actions': [], 'counts': {'create': 0, 'update': 0, 'replace': 0, 'skip': 0}}\n"
            "def execute_sync_plan(plan):\n"
            "    leaked = [k for k in os.environ if k.startswith(('ANTIGRAVITY_', 'RPC_PROXY_'))]\n"
            "    (Path('data') / 'exec_marker.txt').write_text('EXEC_PLAN:' + ','.join(leaked), encoding='utf-8')\n"
            "    return {'ok': True, 'failed_actions': 0, 'aborted_auth': False}\n"
            "def record_synced_state(data_dir, config, now_jst=None):\n"
            "    return {}\n"
            "def format_3lines_summary(data_dir, ai_failed_reason=''):\n"
            "    return '取得: 0件 / 新規登録: 0件 / 重複スキップ: 0件\\n主な内容: なし\\n要確認: なし'\n",
            encoding="utf-8",
        )
        env = dict(os.environ)
        env.update({
            "REPO_DIR": str(work_repo),
            "FORCE_SYNC": "1",
            "PYTHON_BIN": sys.executable,
            "ANTIGRAVITY_LEAK_TEST": "bad",
            "RPC_PROXY_LEAK_TEST": "bad",
        })
        p_s2 = subprocess.run(
            ["bash", str(work_repo / "scripts" / "run_stage2_optimized.sh")],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_s2.returncode, 0, msg=p_s2.stderr)
        self.assertEqual((work_repo / "data" / "exec_marker.txt").read_text(encoding="utf-8"), "EXEC_PLAN:")

    def test_final_fix_legacy_loilo_courses_alias_and_fullwidth_period_ranges(self) -> None:
        # 1. Legacy loilo.courses[*].submissions normalizes subject aliases in title before prefix stripping
        raw_legacy = {
            "run_date": "2026-12-14",
            "classi": {"status": "ok", "sections": {}},
            "loilo": {
                "status": "ok",
                "courses": [
                    {
                        "name": "数I",
                        "submissions": [
                            {
                                "title": "数I: 週末プリント",
                                "deadline_text": "12月18日 17:00",
                                "submitted": False,
                                "external_id": "legacy-alias-1",
                            },
                            {
                                "title": "[ロイロ課題] 数I 演習シート",
                                "deadline_text": "12月19日 18:00",
                                "submitted": True,
                                "external_id": "legacy-alias-2",
                            },
                        ],
                    }
                ],
            },
        }
        bypassed, unstructured = pre_processor.extract_items_from_raw(
            raw_legacy, dt.date(2026, 12, 14), {"数I": "数学Ⅰ"}
        )
        self.assertEqual(len(bypassed), 2)
        self.assertEqual(len(unstructured), 0)
        self.assertEqual(bypassed[0]["subject"], "数学Ⅰ")
        self.assertEqual(bypassed[0]["title"], "[ロイロ課題] 数学Ⅰ: 週末プリント")
        self.assertEqual(bypassed[1]["subject"], "数学Ⅰ")
        self.assertEqual(bypassed[1]["title"], "[ロイロ課題] 数学Ⅰ: 演習シート")
        self.assertTrue(bypassed[1]["submitted"])

        # 2. apply_period_time supports full-width dashes/hyphens, ０/９ digits, and 時限目 notation
        for expr in ("３－４限", "3–4限", "3—4限", "３限－４限"):
            ev = pre_processor.apply_period_time(
                {"period": expr, "start_time": "", "end_time": ""},
                pre_processor.DEFAULT_PERIOD_TIMES,
            )
            self.assertEqual((ev["start_time"], ev["end_time"]), ("10:40", "12:20"), msg=expr)

        ev_jigen = pre_processor.apply_period_time(
            {"period": "第3時限目", "start_time": "", "end_time": ""},
            pre_processor.DEFAULT_PERIOD_TIMES,
        )
        self.assertEqual((ev_jigen["start_time"], ev_jigen["end_time"]), ("10:40", "11:25"))

        ext_periods = {
            **pre_processor.DEFAULT_PERIOD_TIMES,
            "0": ("07:50", "08:35"),
            "9": ("17:05", "17:50"),
            "10": ("18:00", "18:45"),
        }
        for expr, expected in (
            ("０限", ("07:50", "08:35")),
            ("９限", ("17:05", "17:50")),
            ("１０限", ("18:00", "18:45")),
            ("０－１限", ("07:50", "09:35")),
        ):
            ev_ext = pre_processor.apply_period_time(
                {"period": expr, "start_time": "", "end_time": ""}, ext_periods
            )
            self.assertEqual((ev_ext["start_time"], ev_ext["end_time"]), expected, msg=expr)

        # Reversed range and non-contiguous list delimiters must not populate times
        for bad_expr in ("４－３限", "3・5限", "1,3限"):
            ev_bad = pre_processor.apply_period_time(
                {"period": bad_expr, "start_time": "", "end_time": ""},
                pre_processor.DEFAULT_PERIOD_TIMES,
            )
            self.assertEqual((ev_bad["start_time"], ev_bad["end_time"]), ("", ""), msg=bad_expr)

        # Consecutive list delimiters, continuous multi-period ranges, spaced 第, and zero-padded periods
        for expr, expected in (
            ("3・4限", ("10:40", "12:20")),
            ("3,4限", ("10:40", "12:20")),
            ("3、4限", ("10:40", "12:20")),
            ("第3限－第 4限", ("10:40", "12:20")),
            ("3-5限", ("10:40", "14:05")),
            ("３－５限", ("10:40", "14:05")),
            ("03限", ("10:40", "11:25")),
        ):
            ev_ok = pre_processor.apply_period_time(
                {"period": expr, "start_time": "", "end_time": ""},
                pre_processor.DEFAULT_PERIOD_TIMES,
            )
            self.assertEqual((ev_ok["start_time"], ev_ok["end_time"]), expected, msg=expr)

        # Pre-existing valid start_time/end_time must never be combined into an inverted interval
        ev_late_start = pre_processor.apply_period_time(
            {"period": "3限", "start_time": "12:00", "end_time": ""},
            pre_processor.DEFAULT_PERIOD_TIMES,
        )
        self.assertEqual((ev_late_start["start_time"], ev_late_start["end_time"]), ("12:00", ""))
        ev_early_end = pre_processor.apply_period_time(
            {"period": "3限", "start_time": "", "end_time": "10:00"},
            pre_processor.DEFAULT_PERIOD_TIMES,
        )
        self.assertEqual((ev_early_end["start_time"], ev_early_end["end_time"]), ("", "10:00"))
        ev_valid_end = pre_processor.apply_period_time(
            {"period": "3限", "start_time": "", "end_time": "11:30"},
            pre_processor.DEFAULT_PERIOD_TIMES,
        )
        self.assertEqual((ev_valid_end["start_time"], ev_valid_end["end_time"]), ("10:40", "11:30"))
        self.assertIsNotNone(pre_processor.TIMETABLE_TRIGGER_RE.search("第3時限目に教室変更"))

    def test_p0p1_reconcile_strips_prefixes_bidirectional_nums_no_unmatched_fallback_and_propagates_unverified(
        self,
    ) -> None:
        raw = {
            "loilo": {
                "status": "ok",
                "active_submissions": [
                    {
                        "course": "論理・表現I",
                        "title": "プリント60・61",
                        "deadline_text": "2026年12月16日 22:00",
                        "external_id": "13067406-sub-70",
                        "url": "https://loilonote.app/_/13067406/submissions/70",
                        "submitted": True,
                        "is_closed": True,
                        "detail_loaded": True,
                    },
                    {
                        "course": "論理・表現I",
                        "title": "関係詞確認",
                        "deadline_text": "2026年12月16日 22:00",
                        "external_id": "13067406-sub-65",
                        "url": "https://loilonote.app/_/13067406/submissions/65",
                        "submitted": False,
                        "is_closed": True,
                        "detail_loaded": True,
                    },
                    {
                        "course": "論理・表現I",
                        "title": "詳細未取得課題",
                        "deadline_text": "2026年12月15日 22:00",
                        "external_id": "",
                        "url": "https://loilonote.app/_/13067406/submissions",
                        "submitted": False,
                        "is_closed": True,
                        "detail_loaded": False,
                        "submission_verified": False,
                    },
                ],
                "recent_timeline": [],
            },
            "classi": {"status": "ok", "sections": {}},
        }
        aliases = {"論理・表現I": "論理・表現Ⅰ"}
        bypassed, _ = pre_processor.extract_items_from_raw(raw, base_date=dt.date(2026, 12, 17), aliases=aliases)
        unverified_box = next(x for x in bypassed if "詳細未取得課題" in x["title"])
        self.assertIs(unverified_box.get("submission_verified"), False)

        timeline_items = [
            {
                "source": "loilo_timeline",
                "subject": "論理・表現Ⅰ",
                "title": "[OCR要確認] プリント60",
                "due_date": "2026-12-16",
                "submitted": False,
            },
            {
                "source": "loilo_timeline",
                "subject": "論理・表現Ⅰ",
                "title": "L23 Exercises",
                "due_date": "2026-12-16",
                "submitted": False,
            },
            {
                "source": "loilo_timeline",
                "subject": "論理・表現Ⅰ",
                "title": "関係詞確認テスト",
                "due_date": "2026-12-16",
                "submitted": False,
            },
            {
                "source": "loilo_timeline",
                "subject": "論理・表現Ⅰ",
                "title": "詳細未取得課題",
                "due_date": "2026-12-15",
                "submitted": False,
            },
        ]
        reconciled = pre_processor.reconcile_timeline_assignments(bypassed + timeline_items)
        by_title = {x["title"]: x for x in reconciled if x["source"] == "loilo_timeline"}

        # [OCR要確認] プリント60 matches [ロイロ課題] 論理・表現Ⅰ: プリント60・61 (submitted=True)
        self.assertTrue(by_title["[OCR要確認] プリント60"]["submission_verified"])
        self.assertTrue(by_title["[OCR要確認] プリント60"]["submitted"])

        # Unmatched title on same (subject, due_date) MUST stay submission_verified=False
        self.assertFalse(by_title["L23 Exercises"]["submission_verified"])
        self.assertFalse(by_title["L23 Exercises"]["submitted"])

        # Matched unsubmitted box propagates external_id for mute check
        self.assertTrue(by_title["関係詞確認テスト"]["submission_verified"])
        self.assertFalse(by_title["関係詞確認テスト"]["submitted"])
        self.assertEqual(by_title["関係詞確認テスト"].get("reconciled_external_ids"), ["13067406-sub-65"])

        # Unverified closed box does NOT verify timeline item
        self.assertFalse(by_title["詳細未取得課題"]["submission_verified"])

    def test_audit_20261220_cache_includes_submission_verified_and_now_utc_to_jst(self) -> None:
        # S-M7: cache key includes submission_verified so detail_loaded False -> True misses stale cache
        raw_path = self.root / "raw_sv.json"
        cache_path = self.root / "cache_sv.json"
        ai_in = self.root / "ai_in_sv.json"
        meta = self.root / "meta_sv.json"
        ai_out = self.root / "ai_out_sv.json"
        collected = self.root / "col_sv.json"

        raw_obj = {
            "run_date": "2026-12-20",
            "classi": {"status": "ok", "sections": {}},
            "loilo": {
                "status": "ok",
                "active_submissions": [
                    {
                        "course": "英語",
                        "title": "課題X",
                        "external_id": "sub-x",
                        "deadline_text": "今日 12月18日まで",
                        "submitted": False,
                        "is_closed": True,
                        "detail_loaded": False,
                    }
                ],
                "recent_timeline": [],
            },
        }
        raw_path.write_text(json.dumps(raw_obj, ensure_ascii=False), encoding="utf-8")
        p1 = run_cli(
            "prepare", "--raw", str(raw_path), "--cache", str(cache_path), "--config", str(self.config),
            "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected),
            "--now", "2026-12-20T07:00:00+09:00",
        )
        self.assertTrue(json.loads(p1.stdout)["needs_ai"])
        ai_out.write_text(
            json.dumps({"results": [{"ref_id": 1, "assignments": [{"subject": "英語", "title": "課題X", "due_date": "2026-12-18", "submitted": False}], "events": [], "notices": []}]}),
            encoding="utf-8",
        )
        run_cli(
            "merge", "--meta", str(meta), "--ai-output", str(ai_out), "--cache", str(cache_path),
            "--config", str(self.config), "--out-collected", str(collected),
            "--now", "2026-12-20T07:00:00+09:00",
        )
        col1 = json.loads(collected.read_text(encoding="utf-8"))
        self.assertIs(col1["assignments"][0].get("submission_verified"), False)

        # Now detail_loaded succeeds (verified unsubmitted): must NOT hit stale unverified cache
        raw_obj["loilo"]["active_submissions"][0]["detail_loaded"] = True
        raw_path.write_text(json.dumps(raw_obj, ensure_ascii=False), encoding="utf-8")
        p2 = run_cli(
            "prepare", "--raw", str(raw_path), "--cache", str(cache_path), "--config", str(self.config),
            "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected),
            "--now", "2026-12-20T07:00:00+09:00",
        )
        self.assertTrue(json.loads(p2.stdout)["needs_ai"])

        # S-L1: --now with UTC (+00:00 and Z) converts to JST for evening_rollover_hour
        col_utc = self.root / "col_utc.json"
        col_utc.write_text(json.dumps({"assignments": [], "events": [], "notices": []}), encoding="utf-8")
        # 2026-12-20T09:00:00Z == 2026-12-20T18:00:00+09:00 -> rollover to 2026-12-21
        run_cli("refresh-summary", "--collected", str(col_utc), "--config", str(self.config), "--now", "2026-12-20T09:00:00Z")
        refreshed = json.loads(col_utc.read_text(encoding="utf-8"))
        self.assertEqual(refreshed["run_date"], "2026-12-20")
        self.assertEqual(refreshed["summary_date"], "2026-12-21")
        self.assertTrue(refreshed["collected_at"].endswith("+09:00"))

        raw_chk = self.root / "raw_chk_utc.json"
        raw_chk.write_text(json.dumps({"content_hash": "h1", "classi": {"status": "ok"}, "loilo": {"status": "ok"}}), encoding="utf-8")
        st_chk = self.root / "st_chk_utc.json"
        st_chk.write_text(json.dumps({"content_hash": "h1", "run_date": "2026-12-20", "summary_date": "2026-12-21"}), encoding="utf-8")
        p_chk = run_cli("check-state", "--raw", str(raw_chk), "--last-state", str(st_chk), "--config", str(self.config), "--now", "2026-12-20T09:00:00+00:00")
        chk_res = json.loads(p_chk.stdout)
        self.assertEqual(chk_res["state"], "noop")
        self.assertEqual(chk_res["summary_date"], "2026-12-21")


if __name__ == "__main__":
    unittest.main()
