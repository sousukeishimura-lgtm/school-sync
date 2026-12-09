import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import sync_planner  # noqa: E402


SAMPLE_CONFIG = {
    "calendar_id": "primary",
    "timezone": "Asia/Tokyo",
    "sync_window_past_days": 14,
    "sync_window_future_days": 90,
    "require_stable_id_for_standalone_events": False,
    "fuzzy_dedup_threshold": 0.78,
    "morning_summary": {
        "enabled": True,
        "title_prefix": "【朝の学校まとめ】",
        "start_time": "06:00",
        "end_time": "06:30",
        "evening_rollover_hour": 18,
    },
    "colors": {
        "classi_assignment": "11",
        "loilo_assignment": "6",
        "school_event": "2",
        "morning_summary": "9",
        "auth_alert": "11",
    },
}


class TestSyncPlanner(unittest.TestCase):
    def test_calendar_id_resolution_and_env_override(self) -> None:
        win = sync_planner.compute_sync_window(SAMPLE_CONFIG)
        self.assertEqual(win["calendar_id"], "primary")
        with mock.patch.dict(os.environ, {"CALENDAR_ID": "custom@example.com"}):
            win2 = sync_planner.compute_sync_window(SAMPLE_CONFIG)
            self.assertEqual(win2["calendar_id"], "custom@example.com")

    def test_create_idempotent_skip_and_update(self) -> None:
        collected = {
            "collected_at": "2026-12-08T06:01:00+09:00",
            "run_date": "2026-12-08",
            "sources": {
                "classi": {"status": "ok", "detail": "ホーム・課題確認"},
                "loilo": {"status": "ok", "detail": "6科目巡回"},
            },
            "assignments": [
                {
                    "source": "classi",
                    "external_id": "hw-101",
                    "subject": "数学I",
                    "title": "第3章 演習プリント",
                    "due_date": "2026-12-10",
                    "due_time": None,
                    "submitted": False,
                    "url": "https://platform.classi.jp/hw/101",
                    "details": "p.45まで",
                },
                {
                    "source": "loilo",
                    "external_id": "box-202",
                    "subject": "現代文",
                    "title": "要約提出",
                    "due_date": "2026-12-09",
                    "due_time": "17:00",
                    "submitted": False,
                    "url": "https://loilonote.app/box/202",
                    "details": "カードを提出箱へ",
                },
            ],
            "events": [
                {
                    "source": "classi",
                    "external_id": "ev-1",
                    "category": "行事",
                    "title": "球技大会",
                    "date": "2026-12-15",
                    "end_date": "2026-12-16",
                    "start_time": None,
                    "end_time": None,
                    "url": "",
                    "details": "体操服持参",
                }
            ],
            "notices": [
                {
                    "source": "classi",
                    "title": "保健だより",
                    "posted_date": "2026-12-07",
                    "summary": "手洗い励行",
                    "url": "",
                }
            ],
        }

        existing = [
            {
                "id": "bday_2026",
                "eventType": "birthday",
                "summary": "誕生日おめでとう！",
                "start": {"date": "2026-10-23"},
                "end": {"date": "2026-10-24"},
            },
            {
                "id": "personal_1",
                "summary": "歯医者",
                "start": {"dateTime": "2026-12-08T15:00:00+09:00"},
                "end": {"dateTime": "2026-12-08T16:00:00+09:00"},
            },
        ]
        plan1 = sync_planner.compute_sync_plan(collected, existing, SAMPLE_CONFIG)
        self.assertEqual(plan1["counts"], {"create": 4, "update": 0, "replace": 0, "skip": 0})

        desired = sync_planner.build_desired_events(collected, SAMPLE_CONFIG)
        existing_after = list(existing)
        for idx, ev in enumerate(desired):
            existing_after.append(
                {
                    "id": f"evt_{idx}",
                    "summary": ev["summary"],
                    "description": ev["description"],
                    "start": {"date": ev["start"]} if ev["all_day"] else {"dateTime": ev["start"]},
                    "end": {"date": ev["end"]} if ev["all_day"] else {"dateTime": ev["end"]},
                }
            )

        plan2 = sync_planner.compute_sync_plan(collected, existing_after, SAMPLE_CONFIG)
        self.assertEqual(plan2["counts"], {"create": 0, "update": 0, "replace": 0, "skip": 4})

        collected_ext = json.loads(json.dumps(collected))
        collected_ext["assignments"][0]["due_date"] = "2026-12-12"
        plan4 = sync_planner.compute_sync_plan(collected_ext, existing_after, SAMPLE_CONFIG)
        by_sid4 = {a["sync_id"]: a for a in plan4["actions"]}
        self.assertEqual(by_sid4["classi:assignment:hw-101"]["action"], "replace")

    def test_fuzzy_dedup_and_3lines_output(self) -> None:
        existing = [
            {
                "id": "orig_kokugo",
                "summary": "[Classi課題] 国語: 国語科 冬季休暇中の課題",
                "description": "詳細\n\n[school-sync-id: classi:assignment:group2-2282567-11115]\n[school-sync-hash: aaaaaaaaaaaa]",
                "start": {"date": "2027-01-12"},
                "end": {"date": "2027-01-13"},
            }
        ]
        collected = {
            "collected_at": "2026-12-08T15:00:00+09:00",
            "run_date": "2026-12-08",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [
                {
                    "source": "classi",
                    "external_id": "invented-id",
                    "subject": "国語科",
                    "title": "国語科 冬季休暇中の課題",
                    "due_date": "2027-01-12",
                    "due_time": None,
                    "submitted": False,
                    "url": "https://platform.classi.jp/group2/2282567",
                    "details": "詳細",
                }
            ],
            "events": [],
            "notices": [],
        }
        plan = sync_planner.compute_sync_plan(collected, existing, SAMPLE_CONFIG)
        non_summary = [a for a in plan["actions"] if not a["sync_id"].startswith("daily-summary:")]
        self.assertEqual(len(non_summary), 1)
        self.assertEqual(non_summary[0]["action"], "update")
        self.assertEqual(non_summary[0]["event_id"], "orig_kokugo")

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "collected.json").write_text(json.dumps(collected), encoding="utf-8")
            (d / "sync_plan.json").write_text(json.dumps(plan), encoding="utf-8")
            out = sync_planner.format_3lines_summary(d)
            lines = out.splitlines()
            self.assertEqual(len(lines), 3)
            self.assertTrue(lines[0].startswith("取得: 1件 / 新規登録: 1件(更新1件)"))
            self.assertTrue(lines[1].startswith("主な内容:"))
            self.assertEqual(lines[2], "要確認: なし")

    def test_unchanged_scrape_and_auth_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            raw_err = {
                "content_hash": "deadbeef12345678",
                "classi": {"status": "ok"},
                "loilo": {"status": "auth_required"},
            }
            (d / "raw_scrape.json").write_text(json.dumps(raw_err), encoding="utf-8")
            t1 = dt.datetime(2026, 12, 8, 6, 0, tzinfo=sync_planner.JST)
            rec_err = sync_planner.record_synced_state(d, SAMPLE_CONFIG, now_jst=t1)
            self.assertTrue(rec_err.get("skipped"))
            self.assertFalse(sync_planner.check_unchanged_scrape(d, SAMPLE_CONFIG, now_jst=t1)["unchanged"])

            raw_ok = {
                "content_hash": "deadbeef12345678",
                "classi": {"status": "ok"},
                "loilo": {"status": "ok"},
            }
            (d / "raw_scrape.json").write_text(json.dumps(raw_ok), encoding="utf-8")
            sync_planner.record_synced_state(d, SAMPLE_CONFIG, now_jst=t1)
            self.assertTrue(sync_planner.check_unchanged_scrape(d, SAMPLE_CONFIG, now_jst=t1)["unchanged"])


if __name__ == "__main__":
    unittest.main()
