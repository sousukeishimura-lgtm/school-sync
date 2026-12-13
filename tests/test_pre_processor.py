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
                    "classi": {"status": "ok", "sections": {}},
                    "loilo": {
                        "status": "ok",
                        "courses": [
                            {
                                "name": "数学I",
                                "submissions": [
                                    {
                                        "title": "ワーク提出",
                                        "deadline": "2026-12-15 22:00",
                                        "submitted": False,
                                        "external_id": "sub_001",
                                        "url": "https://loilonote.app/sub/1",
                                    }
                                ],
                                "timeline": [],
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
        self.assertEqual(len(data["assignments"]), 1)
        self.assertEqual(data["assignments"][0]["due_date"], "2026-12-15")
        self.assertEqual(stat.S_IMODE(os.stat(collected).st_mode), 0o600)

    def test_item_cache_ref_id_ocr_and_period(self) -> None:
        raw = self.root / "raw.json"
        raw.write_text(
            json.dumps(
                {
                    "classi": {"status": "ok", "sections": {}},
                    "loilo": {
                        "status": "ok",
                        "courses": [
                            {
                                "name": "数I",
                                "submissions": [],
                                "timeline": [
                                    {
                                        "external_id": "tl_1",
                                        "url": "https://loilonote.app/tl/1",
                                        "posted_at": "2026-12-12",
                                        "ocr_text": "3限に小テストあり",
                                        "ocr_conf": 85,
                                    },
                                    {
                                        "external_id": "tl_2",
                                        "url": "https://loilonote.app/tl/2",
                                        "posted_at": "2026-12-12",
                                        "direct_text": "お疲れ様でした。良い週末を。",
                                    },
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

        r1 = json.loads(
            run_cli(
                "prepare", "--raw", str(raw), "--cache", str(cache), "--config", str(self.config),
                "--timetable", str(self.timetable), "--out-input", str(ai_in), "--out-meta", str(meta),
                "--out-collected", str(collected), "--now", "2026-12-13T07:00:00+09:00",
            ).stdout
        )
        self.assertTrue(r1["needs_ai"])
        in_data = json.loads(ai_in.read_text(encoding="utf-8"))
        self.assertEqual(len(in_data["items"]), 2)
        self.assertIn("timetable_hint", in_data)

        ai_out.write_text(
            "```json\n"
            + json.dumps(
                {
                    "results": [
                        {
                            "ref_id": 1,
                            "assignments": [],
                            "events": [{"title": "数I 小テスト", "date": "2026-12-14", "period": 3}],
                            "notices": [],
                        },
                        {"ref_id": 2, "assignments": [], "events": [], "notices": []},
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
        self.assertEqual(len(col["events"]), 1)
        ev = col["events"][0]
        self.assertEqual(ev["title"], "[OCR要確認] 数学I 小テスト")
        self.assertEqual(ev["url"], "https://loilonote.app/tl/1")
        self.assertEqual(ev["start_time"], "10:50")
        self.assertEqual(ev["end_time"], "11:40")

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
                    "classi": {"status": "ok", "sections": {"notification": [long_intro + "\n" + tail]}},
                    "loilo": {"status": "ok", "courses": []},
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
                    "classi": {"status": "ok", "sections": {"notification": ["新着お知らせ: 12/18に球技大会"]}},
                    "loilo": {
                        "status": "ok",
                        "courses": [
                            {
                                "name": "英語",
                                "submissions": [{"title": "単語テスト", "deadline": "2026-12-16", "external_id": "e1"}],
                                "timeline": [],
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
        cache_data = json.loads(cache.read_text(encoding="utf-8"))
        self.assertEqual(len(cache_data["entries"]), 0)


if __name__ == "__main__":
    unittest.main()
