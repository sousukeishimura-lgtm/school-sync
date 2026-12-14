#!/usr/bin/env python3
"""Unit tests for pre_processor.py using synthetic fixture data only."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "pre_processor.py"


def run_cli(*cli_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *cli_args],
        capture_output=True,
        text=True,
        check=True,
    )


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


if __name__ == "__main__":
    unittest.main()
