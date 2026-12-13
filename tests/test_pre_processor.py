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
                    "parsed_cache_ttl_days": 30,
                    "parsed_cache_max_items": 500,
                    "subject_aliases": {"数I": "数学I"},
                }
            ),
            encoding="utf-8",
        )
        self.timetable = self.root / "timetable.md"
        self.timetable.write_text(
            "# 時間割\n| 時限 | 月 | 火 |\n| 1限 | 英語 | 数学I |\n| 3限 | 現代文 | 物理 |\n",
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
                        "visited_courses": ["数学I"],
                        "active_submissions": [
                            {
                                "course": "数学I",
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
        self.assertIn("collected_at", data)
        self.assertEqual(data["run_date"], "2026-12-13")
        self.assertEqual(data["sources"]["classi"]["status"], "ok")
        self.assertEqual(data["sources"]["loilo"]["detail"], "取得成功")
        self.assertEqual(len(data["assignments"]), 1)
        a0 = data["assignments"][0]
        self.assertEqual(a0["title"], "[ロイロ課題] 数学I: ワーク提出")
        self.assertEqual(a0["subject"], "数学I")
        self.assertEqual(a0["due_date"], "2026-12-15")
        self.assertEqual(a0["due_time"], "22:00")
        self.assertEqual(a0["details"], "2026/12/15 22:00")
        self.assertEqual(stat.S_IMODE(os.stat(collected).st_mode), 0o600)

    def test_item_cache_ref_id_ocr_and_period(self) -> None:
        raw = self.root / "raw.json"
        raw.write_text(
            json.dumps(
                {
                    "scraped_at": "2026-12-13T07:00:00+09:00",
                    "run_date": "2026-12-13",
                    "content_hash": "hash002",
                    "smoke_only": False,
                    "classi": {
                        "status": "ok",
                        "detail": "ok",
                        "sections": {
                            "notification": {
                                "url": "https://platform.classi.jp/notice/1",
                                "text": "図書室からのお知らせ: 冬季貸出を開始します。",
                            }
                        },
                    },
                    "loilo": {
                        "status": "ok",
                        "detail": "ok",
                        "visited_courses": ["数I"],
                        "active_submissions": [
                            {
                                "course": "数I",
                                "course_id": "c_201",
                                "badge": "",
                                "title": "冬休みレポート",
                                "deadline_text": "期限未設定",
                                "submitted": False,
                                "external_id": "sub_nodate",
                                "url": "https://loilonote.app/sub/nodate",
                            }
                        ],
                        "recent_timeline": [
                            {
                                "course": "数I",
                                "course_id": "c_201",
                                "entries": [
                                    "2026/12/12 15:00 (担当先生 -> 全体共有) [画像OCR (conf:85): <ocr_text>3限に小テストあり</ocr_text>]",
                                    "2026/12/12 16:00 (担当先生 -> 全体共有) [元テキスト: <card_text>お疲れ様でした。良い週末を。</card_text>]",
                                ],
                            }
                        ],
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
        ai_out = self.root / "ai_out.json"

        r1 = json.loads(
            run_cli(
                "prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
                "--timetable", str(self.timetable), "--out-input", str(ai_in), "--out-meta", str(meta),
                "--out-collected", str(collected), "--now", "2026-12-13T07:00:00+09:00",
            ).stdout
        )
        self.assertTrue(r1["needs_ai"])
        in_data = json.loads(ai_in.read_text(encoding="utf-8"))
        # 1 unparseable submission + 2 timeline entries + 1 classi section = 4 items
        self.assertEqual(len(in_data["items"]), 4)
        self.assertIn("timetable_hint", in_data)
        tl_ocr_item = next(x for x in in_data["items"] if "小テスト" in x["text"])
        tl_txt_item = next(x for x in in_data["items"] if "良い週末" in x["text"])
        self.assertTrue(tl_ocr_item["is_ocr_only"])
        self.assertEqual(tl_ocr_item["ocr_conf"], 85)
        self.assertFalse(tl_txt_item["is_ocr_only"])
        self.assertIsNone(tl_txt_item["ocr_conf"])

        sub_item = next(x for x in in_data["items"] if "冬休みレポート" in x["text"])
        classi_item = next(x for x in in_data["items"] if "冬季貸出" in x["text"])

        ai_out.write_text(
            "```json\n"
            + json.dumps(
                {
                    "results": [
                        {
                            "ref_id": sub_item["ref_id"],
                            "assignments": [{"title": "数I: 冬休みレポート", "due_date": None, "due_time": None, "note": "期限未設定"}],
                            "events": [],
                            "notices": [],
                        },
                        {
                            "ref_id": tl_ocr_item["ref_id"],
                            "assignments": [],
                            "events": [{"title": "数I 小テスト", "date": "2026-12-14", "period": 3, "note": "電卓持参"}],
                            "notices": [],
                        },
                        {"ref_id": tl_txt_item["ref_id"], "assignments": [], "events": [], "notices": []},
                        {
                            "ref_id": classi_item["ref_id"],
                            "assignments": [],
                            "events": [],
                            "notices": [{"title": "図書室 冬季貸出", "note": "12/15から開始"}],
                        },
                    ]
                }
            )
            + "\n```",
            encoding="utf-8",
        )

        run_cli(
            "merge", "--meta", str(meta), "--ai-output", str(ai_out), "--cache", str(cache),
            "--config", str(self.config), "--out-collected", str(collected),
            "--now", "2026-12-13T07:00:00+09:00",
        )
        col = json.loads(collected.read_text(encoding="utf-8"))
        self.assertEqual(col["run_date"], "2026-12-13")
        self.assertIn("collected_at", col)
        self.assertEqual(col["sources"]["classi"]["status"], "ok")
        self.assertEqual(len(col["assignments"]), 1)
        self.assertEqual(col["assignments"][0]["details"], "期限未設定")
        self.assertEqual(col["assignments"][0]["url"], "https://loilonote.app/sub/nodate")
        self.assertEqual(len(col["events"]), 1)
        ev = col["events"][0]
        self.assertEqual(ev["title"], "[OCR要確認] 数学I 小テスト")
        self.assertEqual(ev["start_time"], "10:50")
        self.assertEqual(ev["end_time"], "11:40")
        self.assertEqual(ev["details"], "電卓持参")
        self.assertEqual(ev["category"], "学校情報")
        self.assertEqual(len(col["notices"]), 1)
        nt = col["notices"][0]
        self.assertEqual(nt["title"], "図書室 冬季貸出")
        self.assertEqual(nt["summary"], "12/15から開始")
        self.assertEqual(nt["url"], "https://platform.classi.jp/notice/1")
        self.assertEqual(nt["posted_date"], "2026-12-13")

        r2 = json.loads(
            run_cli(
                "prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
                "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected),
                "--now", "2026-12-13T08:00:00+09:00",
            ).stdout
        )
        self.assertFalse(r2["needs_ai"])

    def test_smart_trim_preserves_deadline_at_end(self) -> None:
        long_intro = "\n".join([f"講義ノート解説行 {i}: 一般的な説明文です。" for i in range(60)])
        tail = "重要: 12/20までにレポートを提出すること。持ち物は定規。"
        raw = self.root / "raw.json"
        raw.write_text(
            json.dumps(
                {
                    "run_date": "2026-12-13",
                    "classi": {
                        "status": "ok",
                        "detail": "ok",
                        "sections": {
                            "notification": {
                                "url": "https://platform.classi.jp/notification",
                                "text": long_intro + "\n" + tail,
                            }
                        },
                    },
                    "loilo": {"status": "ok", "detail": "ok", "active_submissions": [], "recent_timeline": []},
                }
            ),
            encoding="utf-8",
        )
        cache = self.root / "cache.json"
        ai_in = self.root / "ai_in.json"
        meta = self.root / "meta.json"
        collected = self.root / "collected.json"

        run_cli(
            "prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
            "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected),
        )
        in_data = json.loads(ai_in.read_text(encoding="utf-8"))
        text = in_data["items"][0]["text"]
        self.assertLessEqual(len(text), 800)
        self.assertIn("12/20までにレポートを提出すること", text)

    def test_ai_failure_graceful_degradation(self) -> None:
        raw = self.root / "raw.json"
        raw.write_text(
            json.dumps(
                {
                    "run_date": "2026-12-13",
                    "classi": {
                        "status": "ok",
                        "detail": "ok",
                        "sections": {
                            "notification": {
                                "url": "https://platform.classi.jp/notification",
                                "text": "新着お知らせ: 12/18に球技大会",
                            }
                        },
                    },
                    "loilo": {
                        "status": "ok",
                        "detail": "ok",
                        "active_submissions": [
                            {
                                "course": "英語",
                                "course_id": "c_301",
                                "title": "単語テスト",
                                "deadline_text": "2026-12-16",
                                "external_id": "e1",
                                "url": "https://loilonote.app/sub/e1",
                                "submitted": False,
                            }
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

        run_cli(
            "prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
            "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected),
        )
        run_cli(
            "merge", "--meta", str(meta), "--ai-failed", "--cache", str(cache),
            "--config", str(self.config), "--out-collected", str(collected),
        )
        col = json.loads(collected.read_text(encoding="utf-8"))
        self.assertTrue(col["ai_partial_failure"])
        self.assertEqual(len(col["assignments"]), 1)
        self.assertEqual(col["notices"][0]["summary"], "提出箱・既処理キャッシュ・朝のまとめは正常同期済み")
        cache_data = json.loads(cache.read_text(encoding="utf-8"))
        self.assertEqual(len(cache_data["entries"]), 0)

    def test_subject_prefix_normalization_bypass_and_ai(self) -> None:
        raw = self.root / "raw.json"
        raw.write_text(
            json.dumps(
                {
                    "run_date": "2026-12-13",
                    "classi": {"status": "ok", "detail": "ok", "sections": {}},
                    "loilo": {
                        "status": "ok",
                        "detail": "ok",
                        "active_submissions": [
                            {
                                "course": "論理・表現I",
                                "title": "論理・表現I: プリント60",
                                "deadline_text": "2026-12-13 21:30",
                                "external_id": "sub_60",
                                "url": "https://loilonote.app/sub/60",
                                "submitted": False,
                            },
                            {
                                "course": "現代の国語",
                                "title": "現代の国語：現代の国語: 週末課題",
                                "deadline_text": "2026-12-14 08:40",
                                "external_id": "sub_jp",
                                "url": "https://loilonote.app/sub/jp",
                                "submitted": False,
                            },
                        ],
                        "recent_timeline": [
                            {
                                "course": "現代の国語",
                                "entries": [
                                    "2026/12/13 10:00 (先生 -> 全体共有) [元テキスト: <card_text>読書レポートと小テストの連絡</card_text>]"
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
            "--out-input", str(ai_in), "--out-meta", str(meta), "--out-collected", str(collected),
            "--now", "2026-12-13T07:00:00+09:00",
        )
        ai_out.write_text(
            json.dumps(
                {
                    "results": [
                        {
                            "ref_id": 1,
                            "assignments": [
                                {"title": "現代の国語: 読書レポート", "due_date": "2026-12-20", "due_time": None, "note": ""}
                            ],
                            "events": [
                                {"title": "現代の国語: 現代の国語: 小テスト", "date": "2026-12-18", "note": ""}
                            ],
                            "notices": [],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        run_cli(
            "merge", "--meta", str(meta), "--ai-output", str(ai_out), "--cache", str(cache),
            "--config", str(self.config), "--out-collected", str(collected),
            "--now", "2026-12-13T07:00:00+09:00",
        )
        col = json.loads(collected.read_text(encoding="utf-8"))
        titles = [a["title"] for a in col["assignments"]]
        self.assertIn("[ロイロ課題] 論理・表現I: プリント60", titles)
        self.assertIn("[ロイロ課題] 現代の国語: 週末課題", titles)
        ai_assn = next(a for a in col["assignments"] if a["due_date"] == "2026-12-20")
        self.assertEqual(ai_assn["subject"], "現代の国語")
        self.assertEqual(ai_assn["title"], "読書レポート")
        self.assertEqual(col["events"][0]["title"], "現代の国語: 小テスト")


if __name__ == "__main__":
    unittest.main()
