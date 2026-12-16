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
        # Main assignment (fuzzy-matched update) + 3-days-before notice (create).
        self.assertEqual(len(non_summary), 2)
        main_acts = [a for a in non_summary if ":assignment:" in a["sync_id"]]
        self.assertEqual(len(main_acts), 1)
        self.assertEqual(main_acts[0]["action"], "update")
        self.assertEqual(main_acts[0]["event_id"], "orig_kokugo")

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "collected.json").write_text(json.dumps(collected), encoding="utf-8")
            (d / "sync_plan.json").write_text(json.dumps(plan), encoding="utf-8")
            out = sync_planner.format_3lines_summary(d)
            lines = out.splitlines()
            self.assertEqual(len(lines), 3)
            # Creates: daily summary + 3-days-before notice. Update: main assignment.
            self.assertTrue(lines[0].startswith("取得: 1件 / 新規登録: 2件(更新1件)"))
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

            t_evening = dt.datetime(2026, 12, 8, 21, 30, tzinfo=sync_planner.JST)
            self.assertFalse(sync_planner.check_unchanged_scrape(d, SAMPLE_CONFIG, now_jst=t_evening)["unchanged"])

    def test_drift_detection_and_utc_equivalence(self) -> None:
        collected = {
            "collected_at": "2026-12-08T06:00:00+09:00",
            "run_date": "2026-12-08",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [
                {
                    "source": "loilo",
                    "external_id": "13067406-sub-64",
                    "subject": "論理・表現Ⅰ",
                    "title": "L22WORKBOOk",
                    "due_date": "2026-12-09",
                    "due_time": "22:00",
                    "submitted": False,
                    "url": "https://loilonote.app/_/13067406/submissions/64",
                    "details": "",
                }
            ],
            "events": [
                {
                    "source": "classi",
                    "external_id": "ev-utc",
                    "category": "行事",
                    "title": "面談",
                    "date": "2026-12-10",
                    "end_date": "2026-12-10",
                    "start_time": "10:00",
                    "end_time": "11:00",
                    "url": "",
                    "details": "",
                }
            ],
            "notices": [],
        }
        desired = sync_planner.build_desired_events(collected, SAMPLE_CONFIG)
        by_id = {d["sync_id"]: d for d in desired}
        loilo_ev = by_id["loilo:assignment:13067406-sub-64"]
        classi_ev = by_id["classi:event:ev-utc:2026-12-10"]
        summary_ev = by_id["daily-summary:2026-12-08"]

        existing = [
            {
                "id": "drifted_loilo",
                "summary": loilo_ev["summary"],
                "description": loilo_ev["description"],
                # Same hash in description, but calendar start/end drifted +1 day!
                "start": {"dateTime": "2026-12-10T21:30:00+09:00"},
                "end": {"dateTime": "2026-12-10T22:00:00+09:00"},
                "colorId": "6",
            },
            {
                "id": "utc_equiv_event",
                "summary": classi_ev["summary"],
                "description": classi_ev["description"],
                # Same instant expressed in UTC Z
                "start": {"dateTime": "2026-12-10T01:00:00Z"},
                "end": {"dateTime": "2026-12-10T02:00:00Z"},
                "colorId": "2",
            },
            {
                "id": "sum_evt",
                "summary": summary_ev["summary"],
                "description": summary_ev["description"],
                "start": {"dateTime": summary_ev["start"]},
                "end": {"dateTime": summary_ev["end"]},
                "colorId": "9",
            },
        ]
        plan = sync_planner.compute_sync_plan(collected, existing, SAMPLE_CONFIG)
        actions = {a["sync_id"]: a for a in plan["actions"]}
        self.assertEqual(actions["loilo:assignment:13067406-sub-64"]["action"], "update")
        self.assertEqual(actions["classi:event:ev-utc:2026-12-10"]["action"], "skip")
        self.assertEqual(actions["daily-summary:2026-12-08"]["action"], "skip")

    def test_duplicate_sync_id_cleanup_and_container_url_collisions(self) -> None:
        collected = {
            "collected_at": "2026-12-08T06:00:00+09:00",
            "run_date": "2026-12-08",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [
                {
                    "source": "classi",
                    "external_id": "",
                    "subject": "国語",
                    "title": "冬休み課題A",
                    "due_date": "2027-01-12",
                    "due_time": None,
                    "submitted": False,
                    "url": "https://platform.classi.jp/group2/2282567",
                    "details": "A",
                },
                {
                    "source": "classi",
                    "external_id": "",
                    "subject": "英語",
                    "title": "冬休み課題B",
                    "due_date": "2027-01-13",
                    "due_time": None,
                    "submitted": False,
                    "url": "https://platform.classi.jp/group2/2282567",
                    "details": "B",
                },
            ],
            "events": [
                {
                    "source": "classi",
                    "external_id": "",
                    "category": "行事",
                    "title": "4限授業+出張講義",
                    "date": "2026-12-10",
                    "end_date": "2026-12-10",
                    "start_time": None,
                    "end_time": None,
                    "url": "https://platform.classi.jp/group2/2267144",
                    "details": "",
                },
                {
                    "source": "classi",
                    "external_id": "",
                    "category": "行事",
                    "title": "4限授業+出張講義",
                    "date": "2026-12-10",
                    "end_date": "2026-12-10",
                    "start_time": None,
                    "end_time": None,
                    "url": "https://platform.classi.jp/group2/2267144",
                    "details": "",
                },
                {
                    "source": "classi",
                    "external_id": "",
                    "category": "持ち物",
                    "title": "座席表持参",
                    "date": "2026-12-10",
                    "end_date": "2026-12-10",
                    "start_time": None,
                    "end_time": None,
                    "url": "https://platform.classi.jp/group2/2267144",
                    "details": "",
                },
            ],
            "notices": [],
        }
        desired = sync_planner.build_desired_events(collected, SAMPLE_CONFIG)
        # 2 distinct assignments + their 2 advance notices + 2 distinct
        # events (duplicate collapsed) + 1 daily summary = 7
        self.assertEqual(len(desired), 7)

        ev0 = desired[0]
        existing = [
            {
                "id": "dup_keep",
                "summary": ev0["summary"],
                "description": ev0["description"],
                "start": {"date": ev0["start"]},
                "end": {"date": ev0["end"]},
            },
            {
                "id": "dup_extra",
                "summary": ev0["summary"],
                "description": ev0["description"],
                "start": {"date": ev0["start"]},
                "end": {"date": ev0["end"]},
            },
        ]
        plan = sync_planner.compute_sync_plan(collected, existing, SAMPLE_CONFIG)
        self.assertEqual(plan["counts"].get("delete"), 1)
        del_cmds = [a for a in plan["actions"] if a["action"] == "delete"]
        self.assertEqual(del_cmds[0]["event_id"], "dup_extra")

    def test_auth_needed_source_specific_messages_and_partial_failure(self) -> None:
        existing = [
            {
                "id": "classi_keep",
                "summary": "[Classi課題] 数学I: 既登録課題",
                "description": "詳細\n\n[school-sync-id: classi:assignment:hw-999]\n[school-sync-hash: 1234567890ab]",
                "start": {"date": "2026-12-15"},
                "end": {"date": "2026-12-16"},
            }
        ]
        collected = {
            "collected_at": "2026-12-08T06:00:30+09:00",
            "run_date": "2026-12-08",
            "sources": {
                "classi": {"status": "auth_required", "detail": "Redirected to id.classi.jp"},
                "loilo": {"status": "ok", "detail": "21科目巡回"},
            },
            "assignments": [],
            "events": [],
            "notices": [],
        }
        plan = sync_planner.compute_sync_plan(collected, existing, SAMPLE_CONFIG)
        for act in plan["actions"]:
            for cmd in act["commands"]:
                self.assertNotIn("delete", cmd)
        first_cmd = plan["actions"][0]["commands"][0]
        if "--description" in first_cmd:
            desc = first_cmd[first_cmd.index("--description") + 1]
        else:
            desc = json.loads(first_cmd[first_cmd.index("--json") + 1])["description"]
        self.assertIn("CLASSI_ID / CLASSI_PASS", desc)
        self.assertNotIn("--login-loilo", desc)

    def test_hatch_gws_cli_backend_and_items_wrapper(self):
        existing_wrapped = {
            "items": [
                {
                    "id": "evt_existing_1",
                    "summary": "[課題] 数学: 旧タイトル",
                    "description": "[school-sync-id: loilo:assignment:10-sub-20]\n[school-sync-hash: oldhash]",
                    "start": {"dateTime": "2026-12-10T21:00:00+09:00"},
                    "end": {"dateTime": "2026-12-10T22:00:00+09:00"},
                }
            ]
        }
        extracted = sync_planner._extract_existing_events(existing_wrapped)
        self.assertEqual(len(extracted), 1)
        self.assertEqual(extracted[0]["id"], "evt_existing_1")

        collected = {
            "collected_at": "2026-12-09T21:30:00+09:00",
            "run_date": "2026-12-09",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [
                {
                    "source": "loilo",
                    "external_id": "10-sub-20",
                    "subject": "数学",
                    "title": "新タイトル",
                    "due_date": "2026-12-10",
                    "due_time": "22:00",
                    "submitted": False,
                    "url": "https://loilonote.app/_/10/submissions/20",
                    "details": "",
                }
            ],
            "events": [
                {
                    "source": "classi",
                    "external_id": "evt-new",
                    "category": "行事",
                    "title": "球技大会",
                    "date": "2026-12-12",
                    "end_date": None,
                    "start_time": None,
                    "end_time": None,
                    "url": "",
                    "details": "",
                }
            ],
            "notices": [],
        }

        plan_gws = sync_planner.compute_sync_plan(
            collected, extracted, SAMPLE_CONFIG, backend="hatch_gws_cli"
        )
        self.assertEqual(plan_gws["calendar_cli_backend"], "hatch_gws_cli")
        update_act = next(a for a in plan_gws["actions"] if a["action"] == "update")
        update_cmd = update_act["commands"][0]
        self.assertEqual(update_cmd[1:4], ["calendar", "events", "patch"])
        self.assertEqual(json.loads(update_cmd[update_cmd.index("--params") + 1])["eventId"], "evt_existing_1")

        create_act = next(a for a in plan_gws["actions"] if a["action"] == "create" and "球技大会" in a["summary"])
        create_cmd = create_act["commands"][0]
        self.assertEqual(create_cmd[1:4], ["calendar", "events", "insert"])
        create_body = json.loads(create_cmd[create_cmd.index("--json") + 1])
        self.assertEqual(create_body["start"], {"date": "2026-12-12"})
        self.assertEqual(create_body["end"], {"date": "2026-12-13"})

        plan_gcal = sync_planner.compute_sync_plan(
            collected, extracted, SAMPLE_CONFIG, backend="gcalendar"
        )
        self.assertEqual(plan_gcal["actions"][0]["commands"][0][0], "gcalendar")

        cmd_gws = sync_planner._build_existing_events_cmd("primary", "2026-12-01T00:00:00+09:00", "2026-12-31T23:59:59+09:00", "hatch_gws_cli")
        self.assertIn("calendar events list --params", cmd_gws)
        cmd_gcal = sync_planner._build_existing_events_cmd("primary", "2026-12-01T00:00:00+09:00", "2026-12-31T23:59:59+09:00", "gcalendar")
        self.assertIn("gcalendar readonly events --cal primary", cmd_gcal)

    def test_external_id_priority_and_normalized_title_dedup(self) -> None:
        existing = [
            {
                "id": "evt_ext_1",
                "summary": "[ロイロ課題] 論理・表現I: プリント60",
                "description": "取得元: ロイロノート\n\n[school-sync-id: loilo:assignment:sub-box-60]\n[school-sync-hash: oldhash00001]",
                "start": {"dateTime": "2026-12-13T21:00:00+09:00"},
                "end": {"dateTime": "2026-12-13T21:30:00+09:00"},
                "colorId": "6",
            },
            {
                "id": "evt_fuzzy_1",
                "summary": "[ロイロ課題] 現代の国語: 週末課題 本編21",
                "description": "取得元: ロイロノート\n\n[school-sync-id: loilo:assignment:abcdef123456]\n[school-sync-hash: oldhash00002]",
                "start": {"date": "2026-12-14"},
                "end": {"date": "2026-12-15"},
                "colorId": "6",
            },
            {
                "id": "evt_subj_math",
                "summary": "[ロイロ課題] 数学I: プリント60",
                "description": "取得元: ロイロノート\n\n[school-sync-id: loilo:assignment:111122223333]\n[school-sync-hash: oldhash00003]",
                "start": {"date": "2026-12-15"},
                "end": {"date": "2026-12-16"},
                "colorId": "6",
            },
        ]
        collected = {
            "collected_at": "2026-12-13T07:00:00+09:00",
            "run_date": "2026-12-13",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [
                # 1. external_id matches evt_ext_1 even with totally different title + doubled prefix
                {
                    "source": "loilo_submission",
                    "external_id": "sub-box-60",
                    "subject": "論理・表現I",
                    "title": "[ロイロ課題] 論理・表現I: 論理・表現I: 60",
                    "due_date": "2026-12-13",
                    "due_time": "21:30",
                    "submitted": False,
                    "url": "",
                    "details": "",
                },
                # 2. Duplicate external_id in same run with different title must NOT create a second event
                {
                    "source": "loilo_submission",
                    "external_id": "sub-box-60",
                    "subject": "論理・表現I",
                    "title": "別表記タイトル60",
                    "due_date": "2026-12-13",
                    "due_time": "21:30",
                    "submitted": False,
                    "url": "",
                    "details": "",
                },
                # 3. No external_id: subject prefix omitted + full-width space matches evt_fuzzy_1
                {
                    "source": "loilo",
                    "external_id": "",
                    "subject": "",
                    "title": "週末課題　本編21",
                    "due_date": "2026-12-14",
                    "due_time": None,
                    "submitted": False,
                    "url": "",
                    "details": "",
                },
                # 4. Different subject with same generic title on same day must NOT collide with evt_subj_math
                {
                    "source": "loilo",
                    "external_id": "",
                    "subject": "物理",
                    "title": "プリント60",
                    "due_date": "2026-12-15",
                    "due_time": None,
                    "submitted": False,
                    "url": "",
                    "details": "",
                },
            ],
            "events": [],
            "notices": [],
        }

        plan = sync_planner.compute_sync_plan(collected, existing, SAMPLE_CONFIG, backend="hatch_gws_cli")
        non_summary = [a for a in plan["actions"] if not a["sync_id"].startswith("daily-summary:")]

        # evt_ext_1 updated with normalized summary (no double tag / no double subject), no duplicate created
        ext_acts = [a for a in non_summary if a["sync_id"] == "loilo:assignment:sub-box-60"]
        self.assertEqual(len(ext_acts), 1)
        self.assertEqual(ext_acts[0]["action"], "update")
        self.assertEqual(ext_acts[0]["summary"], "[ロイロ課題] 論理・表現I: 60")

        # evt_fuzzy_1 matched via subject-prefix-absorbed normalized title + date
        fuzzy_acts = [a for a in non_summary if a["sync_id"] == "loilo:assignment:abcdef123456"]
        self.assertEqual(len(fuzzy_acts), 1)
        self.assertEqual(fuzzy_acts[0]["action"], "update")

        # 物理: プリント60 created separately (did not falsely merge into 数学I: プリント60)
        phys_acts = [a for a in non_summary if "物理" in a["summary"]]
        self.assertEqual(len(phys_acts), 1)
        self.assertEqual(phys_acts[0]["action"], "create")

    def test_assignment_notice_three_days_before(self) -> None:
        collected = {
            "collected_at": "2026-12-14T07:00:00+09:00",
            "run_date": "2026-12-14",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [
                {
                    "source": "loilo",
                    "external_id": "box-301",
                    "subject": "数学I",
                    "title": "練習ドリル2回目",
                    "due_date": "2026-12-20",
                    "due_time": "23:59",
                    "submitted": False,
                    "url": "",
                    "details": "",
                },
                {
                    # Notice date (12-13) already past -> no notice event.
                    "source": "loilo",
                    "external_id": "box-302",
                    "subject": "英語",
                    "title": "ワークブック",
                    "due_date": "2026-12-16",
                    "due_time": None,
                    "submitted": False,
                    "url": "",
                    "details": "",
                },
                {
                    # Already submitted and no existing notice -> no notice.
                    "source": "classi",
                    "external_id": "hw-303",
                    "subject": "国語",
                    "title": "漢字プリント",
                    "due_date": "2026-12-21",
                    "due_time": None,
                    "submitted": True,
                    "url": "",
                    "details": "",
                },
            ],
            "events": [],
            "notices": [],
        }
        desired = sync_planner.build_desired_events(collected, SAMPLE_CONFIG)
        by_id = {ev["sync_id"]: ev for ev in desired}
        notice = by_id["loilo:assignment-notice:box-301"]
        self.assertTrue(notice["all_day"])
        self.assertEqual(notice["start"], "2026-12-17")
        self.assertEqual(notice["end"], "2026-12-18")
        self.assertIn("[告知・3日前]", notice["summary"])
        self.assertIn("2026-12-20締切", notice["summary"])
        self.assertNotIn("loilo:assignment-notice:box-302", by_id)
        self.assertNotIn("classi:assignment-notice:hw-303", by_id)
        # Main assignment events are unaffected.
        self.assertIn("loilo:assignment:box-301", by_id)

    def test_audit_distinct_assignments_not_dropped(self) -> None:
        collected = {
            "collected_at": "2026-12-14T07:00:00+09:00", "run_date": "2026-12-14",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [
                {"source": "loilo", "external_id": "box-1", "subject": "数学I", "title": "プリント",
                 "due_date": "2026-12-20", "due_time": "09:00", "submitted": True},
                {"source": "classi", "external_id": "box-2", "subject": "数学I", "title": "プリント",
                 "due_date": "2026-12-20", "due_time": "22:00", "submitted": False},
                {"source": "loilo", "external_id": "課題", "subject": "国語", "title": "作文",
                 "due_date": "2026-12-21", "submitted": "false"},
                {"source": "loilo", "external_id": "テスト", "subject": "国語", "title": "漢字",
                 "due_date": "2026-12-21", "submitted": False},
            ],
            "events": [
                {"source": "classi", "external_id": "ev-1", "category": "テスト", "title": "確認",
                 "date": "2026-12-20", "start_time": "09:00"},
                {"source": "classi", "external_id": "ev-1", "category": "補習", "title": "確認",
                 "date": "2026-12-21", "start_time": "13:00"},
            ],
            "notices": [],
        }
        desired = sync_planner.build_desired_events(collected, SAMPLE_CONFIG)
        assignments = [e for e in desired if e["kind"] == "assignment"]
        self.assertEqual(len(assignments), 4)
        self.assertEqual(len([e for e in desired if e["kind"] == "event"]), 2)
        sakubun = [e for e in assignments if "作文" in e["summary"]][0]
        self.assertNotIn("[提出済]", sakubun["summary"])

    def test_audit_config_type_guards(self) -> None:
        cfg = dict(SAMPLE_CONFIG)
        cfg.update({"sync_window_past_days": None, "fuzzy_dedup_threshold": "abc",
                    "assignment_notice_days_before": None, "colors": None,
                    "morning_summary": "x"})
        win = sync_planner.compute_sync_window(cfg)
        self.assertIn("summary_date", win)
        collected = {"collected_at": "2026-12-14T07:00:00+09:00", "run_date": "2026-12-14",
                     "sources": "ok", "assignments": {}, "events": [], "notices": []}
        desired = sync_planner.build_desired_events(collected, cfg)
        self.assertTrue(any(e["kind"] == "summary" for e in desired))

    def test_pr16_extract_existing_events_rejects_auth_error_and_pagination(self) -> None:
        with self.assertRaises(RuntimeError):
            sync_planner._extract_existing_events({"status": "not_connected", "items": []})
        with self.assertRaises(RuntimeError):
            sync_planner._extract_existing_events({"error": "invalid_grant"})
        with self.assertRaises(RuntimeError):
            sync_planner._extract_existing_events({"items": [{"id": "1"}], "nextPageToken": "tok-2"})
        self.assertEqual(sync_planner._extract_existing_events({"items": [{"id": "1"}]}), [{"id": "1"}])

    def test_pr17_notice_fuzzy_submitted_update_and_no_past_replace(self) -> None:
        # Part A: Existing 3-day notice matched via fuzzy (different hash sync_id),
        # assignment becomes submitted=True -> existing notice updated to [提出済]
        existing_fuzzy = [
            {
                "id": "ev-notice-fuzzy",
                "summary": "[告知・3日前][Classi課題] 英語 単語テスト範囲確認（2026-12-20締切）",
                "description": "取得元: Classi\n[school-sync-id: classi:assignment-notice:aaaaaaaaaaaa]\n[school-sync-hash: oldhash]",
                "start": {"date": "2026-12-17"},
                "end": {"date": "2026-12-18"},
            }
        ]
        collected_sub = {
            "collected_at": "2026-12-14T07:00:00+09:00",
            "run_date": "2026-12-14",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [
                {
                    "source": "classi",
                    "subject": "英語",
                    "title": "単語テスト範囲確認プリント",
                    "due_date": "2026-12-20",
                    "submitted": True,
                }
            ],
            "events": [],
            "notices": [],
        }
        plan_a = sync_planner.compute_sync_plan(collected_sub, existing_fuzzy, SAMPLE_CONFIG)
        notice_actions_a = [a for a in plan_a["actions"] if ":assignment-notice:" in a.get("sync_id", "")]
        self.assertEqual(len(notice_actions_a), 1)
        self.assertEqual(notice_actions_a[0]["action"], "update")
        self.assertEqual(notice_actions_a[0]["event_id"], "ev-notice-fuzzy")
        self.assertIn("[提出済]", notice_actions_a[0]["summary"])

        # Part B: Deadline moved earlier so new 3-day notice date (2026-12-13) is in the past
        # relative to run_date (2026-12-14) -> suppress past-date replace, emit update only
        existing_moved = [
            {
                "id": "ev-notice-moved",
                "summary": "[告知・3日前][ロイロ課題] 数学Ⅰ 演習問題（2026-12-18締切）",
                "description": "取得元: ロイロノート\n[school-sync-id: loilo:assignment-notice:sub-999]\n[school-sync-hash: oldhash2]",
                "start": {"date": "2026-12-15"},
                "end": {"date": "2026-12-16"},
            }
        ]
        collected_moved = {
            "collected_at": "2026-12-14T07:00:00+09:00",
            "run_date": "2026-12-14",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [
                {
                    "source": "loilo",
                    "external_id": "sub-999",
                    "subject": "数学Ⅰ",
                    "title": "演習問題",
                    "due_date": "2026-12-16",  # 3 days before = 2026-12-13 < 2026-12-14
                    "submitted": False,
                }
            ],
            "events": [],
            "notices": [],
        }
        plan_b = sync_planner.compute_sync_plan(collected_moved, existing_moved, SAMPLE_CONFIG)
        notice_actions_b = [a for a in plan_b["actions"] if ":assignment-notice:" in a.get("sync_id", "")]
        self.assertEqual(len(notice_actions_b), 1)
        self.assertEqual(notice_actions_b[0]["action"], "update")
        self.assertEqual(notice_actions_b[0]["event_id"], "ev-notice-moved")
        self.assertEqual(plan_b["counts"]["replace"], 0)

    def test_pr17_execute_plan_retries_429_tolerates_delete_404_and_aborts_on_auth(self) -> None:
        from types import SimpleNamespace

        # Case 1: 429 retried and succeeds; delete 404 tolerated
        calls = []
        state = {"create_attempts": 0}

        def fake_runner(argv):
            calls.append(argv)
            if "create" in argv:
                state["create_attempts"] += 1
                if state["create_attempts"] == 1:
                    return SimpleNamespace(returncode=1, stdout="", stderr="HTTP 429 Too Many Requests")
                return SimpleNamespace(returncode=0, stdout='{"id":"new-1"}', stderr="")
            if "delete" in argv:
                return SimpleNamespace(returncode=1, stdout="", stderr="HTTP 404 Not Found")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        plan = {
            "actions": [
                {"action": "skip", "sync_id": "s0", "commands": []},
                {"action": "create", "sync_id": "s1", "commands": [["gcalendar", "create", "--summary", "A"]]},
                {"action": "delete", "sync_id": "s2", "commands": [["gcalendar", "delete", "--event-id", "e1"]]},
            ]
        }
        rep = sync_planner.execute_sync_plan(plan, runner=fake_runner, sleep_fn=lambda _: None)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["retries"], 1)
        self.assertEqual(rep["tolerated_404"], 1)
        self.assertEqual(rep["succeeded_actions"], 2)
        self.assertEqual(len(calls), 3)

        # Case 2: Auth error aborts immediately without executing subsequent actions
        auth_calls = []

        def auth_fail_runner(argv):
            auth_calls.append(argv)
            return SimpleNamespace(returncode=1, stdout='{"status":"not_connected"}', stderr="needs authentication")

        plan2 = {
            "actions": [
                {"action": "create", "sync_id": "s1", "commands": [["gcalendar", "create", "--summary", "A"]]},
                {"action": "create", "sync_id": "s2", "commands": [["gcalendar", "create", "--summary", "B"]]},
            ]
        }
        rep2 = sync_planner.execute_sync_plan(plan2, runner=auth_fail_runner, sleep_fn=lambda _: None)
        self.assertFalse(rep2["ok"])
        self.assertTrue(rep2["aborted_auth"])
        self.assertEqual(len(auth_calls), 1)

    def test_pr17_atomic_writes_have_0600_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            cfg_path = d / "config.json"
            col_path = d / "collected.json"
            ex_path = d / "existing.json"
            raw_path = d / "raw_scrape.json"
            out_plan = d / "sync_plan.json"
            out_sh = d / "sync_commands.sh"

            cfg_path.write_text(json.dumps(SAMPLE_CONFIG), encoding="utf-8")
            col_path.write_text(json.dumps({
                "collected_at": "2026-12-14T07:00:00+09:00",
                "run_date": "2026-12-14",
                "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
                "assignments": [], "events": [], "notices": [],
            }), encoding="utf-8")
            ex_path.write_text("[]", encoding="utf-8")
            raw_path.write_text(json.dumps({
                "content_hash": "h123",
                "classi": {"status": "ok"},
                "loilo": {"status": "ok"},
            }), encoding="utf-8")

            rc = sync_planner.main([
                "--config", str(cfg_path),
                "--collected", str(col_path),
                "--existing", str(ex_path),
                "--out-plan", str(out_plan),
                "--out-sh", str(out_sh),
            ])
            self.assertEqual(rc, 0)
            sync_planner.record_synced_state(d, SAMPLE_CONFIG)
            for p in (out_plan, out_sh, d / "last_synced_state.json"):
                self.assertEqual(p.stat().st_mode & 0o777, 0o600)

    def test_event_category_change_both_directions_and_cross_source_dedup(self) -> None:
        # Existing [学校情報] 進研模試 (legacy classi source / different external_id)
        # vs desired [テスト] 進研模試 (classi_group2_feed) on same day -> update, NOT create.
        existing_fwd = [
            {
                "id": "evt_shinken_old",
                "summary": "[学校情報] 進研模試",
                "description": "取得元: Classi\n種別: 学校情報\n\n[school-sync-id: classi:event:old-post-1:2026-12-20]\n[school-sync-hash: oldhash11111]",
                "start": {"date": "2026-12-20"},
                "end": {"date": "2026-12-21"},
                "colorId": "2",
            }
        ]
        collected_fwd = {
            "collected_at": "2026-12-15T07:00:00+09:00",
            "run_date": "2026-12-15",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [],
            "events": [
                {
                    "source": "classi_group2_feed",
                    "external_id": "chunk-post-99",
                    "category": "テスト",
                    "title": "進研模試",
                    "date": "2026-12-20",
                    "end_date": None,
                    "start_time": None,
                    "end_time": None,
                    "url": "",
                    "details": "模試実施",
                },
                # Duplicate in same run with different category & source must collapse
                {
                    "source": "classi_home",
                    "external_id": "home-post-77",
                    "category": "学校情報",
                    "title": "進研模試",
                    "date": "2026-12-20",
                    "end_date": None,
                    "start_time": None,
                    "end_time": None,
                    "url": "",
                    "details": "模試実施",
                },
            ],
            "notices": [],
        }
        plan_fwd = sync_planner.compute_sync_plan(collected_fwd, existing_fwd, SAMPLE_CONFIG)
        ev_acts_fwd = [a for a in plan_fwd["actions"] if ":event:" in a["sync_id"]]
        self.assertEqual(len(ev_acts_fwd), 1)
        self.assertEqual(ev_acts_fwd[0]["action"], "update")
        self.assertEqual(ev_acts_fwd[0]["event_id"], "evt_shinken_old")
        self.assertEqual(ev_acts_fwd[0]["summary"], "[テスト] 進研模試")

        # Reverse direction: existing [テスト] 進研模試 vs desired [学校情報] 進研模試 -> update, NOT create.
        existing_rev = [
            {
                "id": "evt_shinken_test",
                "summary": "[テスト] 進研模試",
                "description": "取得元: Classi\n種別: テスト\n\n[school-sync-id: classi_group2_feed:event:chunk-post-99:2026-12-20]\n[school-sync-hash: oldhash22222]",
                "start": {"date": "2026-12-20"},
                "end": {"date": "2026-12-21"},
                "colorId": "2",
            }
        ]
        collected_rev = {
            "collected_at": "2026-12-15T07:00:00+09:00",
            "run_date": "2026-12-15",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [],
            "events": [
                {
                    "source": "school",
                    "external_id": "",
                    "category": "学校情報",
                    "title": "進研模試",
                    "date": "2026-12-20",
                    "end_date": None,
                    "start_time": None,
                    "end_time": None,
                    "url": "",
                    "details": "",
                }
            ],
            "notices": [],
        }
        plan_rev = sync_planner.compute_sync_plan(collected_rev, existing_rev, SAMPLE_CONFIG)
        ev_acts_rev = [a for a in plan_rev["actions"] if ":event:" in a["sync_id"]]
        self.assertEqual(len(ev_acts_rev), 1)
        self.assertEqual(ev_acts_rev[0]["action"], "update")
        self.assertEqual(ev_acts_rev[0]["event_id"], "evt_shinken_test")
        self.assertEqual(ev_acts_rev[0]["summary"], "[学校情報] 進研模試")

    def test_event_category_wobble_never_duplicates(self) -> None:
        categories = ["学校情報", "テスト", "行事", "テスト", "テスト", "補習", "学校情報"]
        existing: list[dict] = []
        for idx, cat in enumerate(categories):
            collected = {
                "collected_at": "2026-12-15T07:00:00+09:00",
                "run_date": "2026-12-15",
                "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
                "assignments": [],
                "events": [
                    {
                        "source": "classi_group2_feed" if idx % 2 == 0 else "classi",
                        "external_id": f"post-{idx}",
                        "category": cat,
                        "title": "進研模試",
                        "date": "2026-12-20",
                        "end_date": None,
                        "start_time": None,
                        "end_time": None,
                        "url": "",
                        "details": "",
                    }
                ],
                "notices": [],
            }
            existing_map = sync_planner._index_existing_events(existing)
            desired = sync_planner.build_desired_events(collected, SAMPLE_CONFIG, existing_map=existing_map)
            plan = sync_planner.compute_sync_plan(collected, existing, SAMPLE_CONFIG)
            ev_acts = [a for a in plan["actions"] if ":event:" in a["sync_id"]]
            self.assertEqual(len(ev_acts), 1)
            if idx == 0:
                self.assertEqual(ev_acts[0]["action"], "create")
            elif categories[idx] == categories[idx - 1]:
                self.assertEqual(ev_acts[0]["action"], "skip")
            else:
                self.assertEqual(ev_acts[0]["action"], "update")
            # Simulate applying the single event to calendar
            desired_ev = next(d for d in desired if d["kind"] == "event")
            existing = [
                {
                    "id": "evt_stable_1",
                    "summary": desired_ev["summary"],
                    "description": desired_ev["description"],
                    "start": {"date": desired_ev["start"]},
                    "end": {"date": desired_ev["end"]},
                    "colorId": desired_ev["color_id"],
                }
            ]

    def test_event_dedup_guards_notice_vs_main_numbers_and_times(self) -> None:
        existing = [
            # Notice event on 2026-12-17 must NOT match a main assignment on 2026-12-17
            {
                "id": "evt_notice_only",
                "summary": "[告知・3日前][Classi課題] 英語: 単語テスト（2026-12-20締切）",
                "description": "取得元: Classi\n\n[school-sync-id: classi:assignment-notice:notice-1]\n[school-sync-hash: h1]",
                "start": {"date": "2026-12-17"},
                "end": {"date": "2026-12-18"},
            },
            # Number guard: Print60 must NOT absorb Print61
            {
                "id": "evt_print_60",
                "summary": "[学校情報] Print60",
                "description": "取得元: Classi\n\n[school-sync-id: classi:event:p60:2026-12-20]\n[school-sync-hash: h2]",
                "start": {"date": "2026-12-20"},
                "end": {"date": "2026-12-21"},
            },
            # Timed event at 09:00 must NOT absorb a distinct timed event at 15:00
            {
                "id": "evt_morning_hoshu",
                "summary": "[学校情報] 英語補習",
                "description": "取得元: Classi\n\n[school-sync-id: classi:event:hoshu-am:2026-12-21]\n[school-sync-hash: h3]",
                "start": {"dateTime": "2026-12-21T09:00:00+09:00"},
                "end": {"dateTime": "2026-12-21T10:00:00+09:00"},
            },
            # Container post event on 2026-12-22 must NOT be hijacked by event on 2026-12-23
            {
                "id": "evt_container_22",
                "summary": "[学校情報] 終業式",
                "description": "取得元: Classi\n\n[school-sync-id: classi:event:monthly-pdf:2026-12-22]\n[school-sync-hash: h4]",
                "start": {"date": "2026-12-22"},
                "end": {"date": "2026-12-23"},
            },
        ]
        collected = {
            "collected_at": "2026-12-15T07:00:00+09:00",
            "run_date": "2026-12-15",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [
                {
                    "source": "classi",
                    "external_id": "",
                    "subject": "英語",
                    "title": "単語テスト",
                    "due_date": "2026-12-17",
                    "submitted": False,
                }
            ],
            "events": [
                {
                    "source": "classi",
                    "external_id": "",
                    "category": "テスト",
                    "title": "Print61",
                    "date": "2026-12-20",
                },
                {
                    "source": "classi",
                    "external_id": "",
                    "category": "補習",
                    "title": "英語補習",
                    "date": "2026-12-21",
                    "start_time": "15:00",
                    "end_time": "16:00",
                },
                {
                    "source": "classi",
                    "external_id": "monthly-pdf",
                    "category": "行事",
                    "title": "大掃除",
                    "date": "2026-12-23",
                },
            ],
            "notices": [],
        }
        plan = sync_planner.compute_sync_plan(collected, existing, SAMPLE_CONFIG)
        acts = [a for a in plan["actions"] if not a["sync_id"].startswith("daily-summary:")]
        # Main assignment on 12-17 must be created separately (not matched to notice)
        main_asgn = [a for a in acts if ":assignment:" in a["sync_id"]]
        self.assertEqual(len(main_asgn), 1)
        self.assertEqual(main_asgn[0]["action"], "create")
        self.assertNotEqual(main_asgn[0].get("event_id"), "evt_notice_only")

        # Print61 must be created separately (not absorbed into Print60)
        p61 = [a for a in acts if "Print61" in a["summary"]]
        self.assertEqual(len(p61), 1)
        self.assertEqual(p61[0]["action"], "create")

        # 15:00 英語補習 must be created separately (not absorbed into 09:00 英語補習)
        hoshu = [a for a in acts if "英語補習" in a["summary"]]
        self.assertEqual(len(hoshu), 1)
        self.assertEqual(hoshu[0]["action"], "create")

        # 大掃除 on 12-23 from monthly-pdf must NOT hijack 終業式 on 12-22
        soji = [a for a in acts if "大掃除" in a["summary"]]
        self.assertEqual(len(soji), 1)
        self.assertEqual(soji[0]["action"], "create")

    def test_execute_plan_401_in_success_json_not_auth_error(self) -> None:
        from types import SimpleNamespace

        calls = []

        def fake_runner(argv):
            calls.append(argv)
            return SimpleNamespace(
                returncode=0,
                stdout='{"id":"evt1","summary":"[行事] 401教室で説明会"}',
                stderr="",
            )

        plan = {
            "actions": [
                {"action": "create", "sync_id": "s1", "commands": [["gcalendar", "create", "--summary", "[行事] 401教室で説明会"]]},
                {"action": "create", "sync_id": "s2", "commands": [["gcalendar", "create", "--summary", "次の予定"]]},
            ]
        }
        rep = sync_planner.execute_sync_plan(plan, runner=fake_runner, sleep_fn=lambda _: None)
        self.assertTrue(rep["ok"])
        self.assertFalse(rep["aborted_auth"])
        self.assertEqual(rep["succeeded_actions"], 2)
        self.assertEqual(len(calls), 2)

    def test_execute_plan_not_connected_with_rc0_aborts_auth(self) -> None:
        from types import SimpleNamespace

        calls = []

        def fake_runner(argv):
            calls.append(argv)
            return SimpleNamespace(
                returncode=0,
                stdout='{"status":"not_connected"}',
                stderr="",
            )

        plan = {
            "actions": [
                {"action": "create", "sync_id": "s1", "commands": [["gcalendar", "create", "--summary", "A"]]},
                {"action": "create", "sync_id": "s2", "commands": [["gcalendar", "create", "--summary", "B"]]},
            ]
        }
        rep = sync_planner.execute_sync_plan(plan, runner=fake_runner, sleep_fn=lambda _: None)
        self.assertFalse(rep["ok"])
        self.assertTrue(rep["aborted_auth"])
        self.assertEqual(rep["succeeded_actions"], 0)
        self.assertEqual(len(calls), 1)

    def test_past_date_notice_suppress_replace_is_idempotent(self) -> None:
        existing_moved = [
            {
                "id": "ev-notice-moved",
                "summary": "[告知・3日前][ロイロ課題] 数学Ⅰ 演習問題（2026-12-18締切）",
                "description": "取得元: ロイロノート\n[school-sync-id: loilo:assignment-notice:sub-999]\n[school-sync-hash: oldhash2]",
                "start": {"date": "2026-12-15"},
                "end": {"date": "2026-12-16"},
            }
        ]
        collected_moved = {
            "collected_at": "2026-12-14T07:00:00+09:00",
            "run_date": "2026-12-14",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [
                {
                    "source": "loilo",
                    "external_id": "sub-999",
                    "subject": "数学Ⅰ",
                    "title": "演習問題",
                    "due_date": "2026-12-16",  # 3 days before = 2026-12-13 < 2026-12-14
                    "submitted": False,
                }
            ],
            "events": [],
            "notices": [],
        }

        plan1 = sync_planner.compute_sync_plan(collected_moved, existing_moved, SAMPLE_CONFIG)
        notice_acts1 = [a for a in plan1["actions"] if ":assignment-notice:" in a.get("sync_id", "")]
        self.assertEqual(len(notice_acts1), 1)
        self.assertEqual(notice_acts1[0]["action"], "update")
        self.assertEqual(plan1["counts"]["replace"], 0)

        # Reflect the updated event payload from the emitted update command into existing
        argv = notice_acts1[0]["commands"][0]
        updated_ev = dict(existing_moved[0])
        if "--json" in argv:
            body = json.loads(argv[argv.index("--json") + 1])
            updated_ev["summary"] = body["summary"]
            updated_ev["description"] = body["description"]
            if "colorId" in body:
                updated_ev["colorId"] = body["colorId"]
        else:
            if "--summary" in argv:
                updated_ev["summary"] = argv[argv.index("--summary") + 1]
            if "--description" in argv:
                updated_ev["description"] = argv[argv.index("--description") + 1]
            if "--color-id" in argv:
                updated_ev["colorId"] = argv[argv.index("--color-id") + 1]

        plan2 = sync_planner.compute_sync_plan(collected_moved, [updated_ev], SAMPLE_CONFIG)
        notice_acts2 = [a for a in plan2["actions"] if ":assignment-notice:" in a.get("sync_id", "")]
        self.assertEqual(len(notice_acts2), 1)
        self.assertEqual(notice_acts2[0]["action"], "skip")
        self.assertEqual(plan2["counts"]["update"], 0)
        self.assertEqual(plan2["counts"]["replace"], 0)

    def test_overdue_carryover_creation_eligibility_and_format(self) -> None:
        collected = {
            "collected_at": "2026-12-15T07:00:00+09:00",
            "run_date": "2026-12-15",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [
                {
                    # Overdue & unsubmitted -> should create 1 all-day [遅れ] on 2026-12-15
                    "source": "loilo",
                    "external_id": "box-overdue-1",
                    "subject": "英コミⅠ",
                    "title": "週末課題TOPIC 1",
                    "due_date": "2026-12-14",
                    "due_time": "23:59",
                    "submitted": False,
                },
                {
                    # Overdue & unsubmitted without subject (Classi) -> no subject colon
                    "source": "classi",
                    "external_id": "hw-overdue-nosubj",
                    "subject": "",
                    "title": "アンケート回答",
                    "due_date": "2026-12-10",
                    "due_time": None,
                    "submitted": False,
                },
                {
                    # Due today -> must NOT create overdue
                    "source": "loilo",
                    "external_id": "box-today",
                    "subject": "数学Ⅰ",
                    "title": "当日締切課題",
                    "due_date": "2026-12-15",
                    "submitted": False,
                },
                {
                    # Future due date -> must NOT create overdue
                    "source": "loilo",
                    "external_id": "box-future",
                    "subject": "数学Ⅰ",
                    "title": "未来締切課題",
                    "due_date": "2026-12-20",
                    "submitted": False,
                },
                {
                    # Overdue but already submitted (no existing overdue) -> must NOT create overdue
                    "source": "loilo",
                    "external_id": "box-overdue-sub",
                    "subject": "国語",
                    "title": "提出済み過去課題",
                    "due_date": "2026-12-13",
                    "submitted": True,
                },
                {
                    # Older than 14-day sync window -> excluded
                    "source": "loilo",
                    "external_id": "box-too-old",
                    "subject": "英語",
                    "title": "古すぎる課題",
                    "due_date": "2026-11-25",
                    "submitted": False,
                },
            ],
            "events": [],
            "notices": [],
        }
        desired = sync_planner.build_desired_events(collected, SAMPLE_CONFIG)
        overdue_evs = [ev for ev in desired if ev["kind"] == "assignment-overdue"]
        by_id = {ev["sync_id"]: ev for ev in overdue_evs}
        self.assertEqual(
            set(by_id.keys()),
            {"loilo:assignment-overdue:box-overdue-1", "classi:assignment-overdue:hw-overdue-nosubj"},
        )

        ov1 = by_id["loilo:assignment-overdue:box-overdue-1"]
        self.assertTrue(ov1["all_day"])
        self.assertEqual(ov1["start"], "2026-12-15")
        self.assertEqual(ov1["end"], "2026-12-16")
        self.assertEqual(ov1["color_id"], "11")
        self.assertEqual(ov1["summary"], "[遅れ][ロイロ課題] 英コミI: 週末課題TOPIC 1（2026-12-14締切）")

        ov2 = by_id["classi:assignment-overdue:hw-overdue-nosubj"]
        self.assertEqual(ov2["summary"], "[遅れ][Classi課題] アンケート回答（2026-12-10締切）")
        self.assertEqual(ov2["color_id"], "11")

        # Main assignment for overdue item still exists separately
        self.assertTrue(any(ev["sync_id"] == "loilo:assignment:box-overdue-1" for ev in desired))

    def test_overdue_carryover_idempotent_next_day_move_and_submitted_update(self) -> None:
        base_assignment = {
            "source": "loilo",
            "external_id": "box-overdue-42",
            "subject": "英コミⅠ",
            "title": "週末課題TOPIC 1",
            "due_date": "2026-12-14",
            "due_time": "23:59",
            "submitted": False,
        }
        collected_day1 = {
            "collected_at": "2026-12-15T07:00:00+09:00",
            "run_date": "2026-12-15",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [dict(base_assignment)],
            "events": [],
            "notices": [],
        }
        desired_day1 = sync_planner.build_desired_events(collected_day1, SAMPLE_CONFIG)
        ov_day1 = [e for e in desired_day1 if e["kind"] == "assignment-overdue"][0]

        # Day 1 initial run -> create
        plan1 = sync_planner.compute_sync_plan(collected_day1, [], SAMPLE_CONFIG)
        ov_acts1 = [a for a in plan1["actions"] if a["sync_id"] == "loilo:assignment-overdue:box-overdue-42"]
        self.assertEqual(len(ov_acts1), 1)
        self.assertEqual(ov_acts1[0]["action"], "create")

        existing_day1 = [
            {
                "id": "evt-ov-day1",
                "summary": ov_day1["summary"],
                "description": ov_day1["description"],
                "start": {"date": ov_day1["start"]},
                "end": {"date": ov_day1["end"]},
                "colorId": ov_day1["color_id"],
            }
        ]

        # Day 1 re-run -> skip (idempotent)
        plan1_rerun = sync_planner.compute_sync_plan(collected_day1, existing_day1, SAMPLE_CONFIG)
        ov_acts_rerun = [a for a in plan1_rerun["actions"] if a["sync_id"] == "loilo:assignment-overdue:box-overdue-42"]
        self.assertEqual(len(ov_acts_rerun), 1)
        self.assertEqual(ov_acts_rerun[0]["action"], "skip")

        # Day 2 still unsubmitted -> replace (moves from 12-15 to 12-16, deletes old, no duplication)
        collected_day2 = {
            "collected_at": "2026-12-16T07:00:00+09:00",
            "run_date": "2026-12-16",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [dict(base_assignment)],
            "events": [],
            "notices": [],
        }
        plan2 = sync_planner.compute_sync_plan(collected_day2, existing_day1, SAMPLE_CONFIG)
        ov_acts2 = [a for a in plan2["actions"] if a["sync_id"] == "loilo:assignment-overdue:box-overdue-42"]
        self.assertEqual(len(ov_acts2), 1)
        self.assertEqual(ov_acts2[0]["action"], "replace")
        self.assertEqual(ov_acts2[0]["old_event_id"], "evt-ov-day1")
        self.assertEqual(len(ov_acts2[0]["commands"]), 2)
        desired_day2 = sync_planner.build_desired_events(collected_day2, SAMPLE_CONFIG)
        ov_day2 = [e for e in desired_day2 if e["kind"] == "assignment-overdue"][0]
        self.assertEqual(ov_day2["start"], "2026-12-16")
        self.assertEqual(ov_day2["end"], "2026-12-17")

        existing_day2 = [
            {
                "id": "evt-ov-day2",
                "summary": ov_day2["summary"],
                "description": ov_day2["description"],
                "start": {"date": ov_day2["start"]},
                "end": {"date": ov_day2["end"]},
                "colorId": ov_day2["color_id"],
            }
        ]

        # Day 3 transitions to submitted=True -> in-place update with [提出済], no delete, no move
        submitted_assignment = dict(base_assignment, submitted=True)
        collected_day3_sub = {
            "collected_at": "2026-12-17T07:00:00+09:00",
            "run_date": "2026-12-17",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [submitted_assignment],
            "events": [],
            "notices": [],
        }
        plan3 = sync_planner.compute_sync_plan(collected_day3_sub, existing_day2, SAMPLE_CONFIG)
        ov_acts3 = [a for a in plan3["actions"] if a["sync_id"] == "loilo:assignment-overdue:box-overdue-42"]
        self.assertEqual(len(ov_acts3), 1)
        self.assertEqual(ov_acts3[0]["action"], "update")
        self.assertEqual(ov_acts3[0]["event_id"], "evt-ov-day2")
        self.assertTrue(ov_acts3[0]["summary"].startswith("[提出済][遅れ][ロイロ課題]"))
        self.assertEqual(plan3["counts"].get("delete", 0), 0)
        self.assertEqual(plan3["counts"]["replace"], 0)

        # Day 3 re-run after submitted update -> skip (idempotent, stays on 12-16)
        desired_day3_sub = sync_planner.build_desired_events(
            collected_day3_sub, SAMPLE_CONFIG, existing_map=sync_planner._index_existing_events(existing_day2)
        )
        ov_day3 = [e for e in desired_day3_sub if e["kind"] == "assignment-overdue"][0]
        self.assertEqual(ov_day3["start"], "2026-12-16")
        existing_day3 = [
            {
                "id": "evt-ov-day2",
                "summary": ov_day3["summary"],
                "description": ov_day3["description"],
                "start": {"date": ov_day3["start"]},
                "end": {"date": ov_day3["end"]},
                "colorId": ov_day3["color_id"],
            }
        ]
        plan3_rerun = sync_planner.compute_sync_plan(collected_day3_sub, existing_day3, SAMPLE_CONFIG)
        ov_acts3_rerun = [a for a in plan3_rerun["actions"] if a["sync_id"] == "loilo:assignment-overdue:box-overdue-42"]
        self.assertEqual(len(ov_acts3_rerun), 1)
        self.assertEqual(ov_acts3_rerun[0]["action"], "skip")

    def test_overdue_carryover_isolated_from_main_and_notice_in_fuzzy_and_ext_id(self) -> None:
        # Existing main + notice on 2026-12-15 must NOT be hijacked by overdue,
        # and existing overdue must NOT be hijacked by main or notice.
        existing = [
            {
                "id": "evt-main-only",
                "summary": "[ロイロ課題] 英コミⅠ: 週末課題TOPIC 1",
                "description": "取得元: ロイロノート\n\n[school-sync-id: loilo:assignment:aaaaaaaaaaaa]\n[school-sync-hash: h1]",
                "start": {"date": "2026-12-14"},
                "end": {"date": "2026-12-15"},
            },
            {
                "id": "evt-notice-only",
                "summary": "[告知・3日前][ロイロ課題] 英コミⅠ: 週末課題TOPIC 1（2026-12-14締切）",
                "description": "取得元: ロイロノート\n\n[school-sync-id: loilo:assignment-notice:bbbbbbbbbbbb]\n[school-sync-hash: h2]",
                "start": {"date": "2026-12-14"},
                "end": {"date": "2026-12-15"},
            },
            {
                "id": "evt-overdue-other",
                "summary": "[遅れ][ロイロ課題] 数学Ⅰ: 演習プリント（2026-12-14締切）",
                "description": "取得元: ロイロノート\n\n[school-sync-id: loilo:assignment-overdue:cccccccccccc]\n[school-sync-hash: h3]",
                "start": {"date": "2026-12-15"},
                "end": {"date": "2026-12-16"},
            },
        ]
        collected = {
            "collected_at": "2026-12-15T07:00:00+09:00",
            "run_date": "2026-12-15",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [
                {
                    # ID-less overdue assignment -> must NOT match evt-main-only or evt-notice-only
                    "source": "loilo",
                    "external_id": "",
                    "subject": "英コミⅠ",
                    "title": "週末課題TOPIC 1",
                    "due_date": "2026-12-14",
                    "submitted": False,
                },
                {
                    # Main assignment due 2026-12-15 with same title as evt-overdue-other -> must NOT hijack overdue
                    "source": "loilo",
                    "external_id": "",
                    "subject": "数学Ⅰ",
                    "title": "演習プリント",
                    "due_date": "2026-12-15",
                    "submitted": False,
                },
            ],
            "events": [],
            "notices": [],
        }
        plan = sync_planner.compute_sync_plan(collected, existing, SAMPLE_CONFIG)
        overdue_acts = [a for a in plan["actions"] if ":assignment-overdue:" in a["sync_id"]]
        self.assertEqual(len(overdue_acts), 1)
        self.assertEqual(overdue_acts[0]["action"], "create")
        self.assertNotIn(overdue_acts[0].get("event_id"), ("evt-main-only", "evt-notice-only"))

        math_main_acts = [
            a for a in plan["actions"]
            if ":assignment:" in a["sync_id"] and "演習プリント" in a["summary"]
        ]
        self.assertEqual(len(math_main_acts), 1)
        self.assertEqual(math_main_acts[0]["action"], "create")
        self.assertNotEqual(math_main_acts[0].get("event_id"), "evt-overdue-other")

    def test_overdue_carryover_disabled_by_config(self) -> None:
        cfg = dict(SAMPLE_CONFIG, assignment_overdue_carryover=False)
        collected = {
            "collected_at": "2026-12-15T07:00:00+09:00",
            "run_date": "2026-12-15",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [
                {
                    "source": "loilo",
                    "external_id": "box-overdue-off",
                    "subject": "英コミⅠ",
                    "title": "週末課題TOPIC 1",
                    "due_date": "2026-12-14",
                    "submitted": False,
                }
            ],
            "events": [],
            "notices": [],
        }
        desired = sync_planner.build_desired_events(collected, cfg)
        self.assertFalse(any(ev["kind"] == "assignment-overdue" for ev in desired))
        # Repo config.json explicitly declares assignment_overdue_carryover: true
        repo_cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
        self.assertIs(repo_cfg.get("assignment_overdue_carryover"), True)

    def test_timeline_reconciliation_and_unverified_timeline_excluded_from_overdue(self) -> None:
        existing_events = [
            {
                "id": "evt-tl-overdue-old",
                "summary": "[遅れ][ロイロ課題] 論理・表現Ⅰ: 提出物(プリント60・61、Exercises L23)（2026-12-13締切）",
                "start": {"date": "2026-12-16"},
                "end": {"date": "2026-12-17"},
                "description": (
                    "取得元: ロイロノート\n\n"
                    "[school-sync-id: loilo:assignment-overdue:079ef0f51bd5]\n"
                    "[school-sync-hash: deadbeef1234]"
                ),
            }
        ]
        collected = {
            "collected_at": "2026-12-16T11:00:00+09:00",
            "run_date": "2026-12-16",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [
                {
                    "source": "loilo_submission",
                    "external_id": "13067406-sub-67",
                    "subject": "論理・表現Ⅰ",
                    "title": "60",
                    "due_date": "2026-12-13",
                    "due_time": "22:00",
                    "submitted": True,
                },
                {
                    "source": "loilo_submission",
                    "external_id": "13067406-sub-68",
                    "subject": "論理・表現Ⅰ",
                    "title": "61",
                    "due_date": "2026-12-13",
                    "due_time": "22:00",
                    "submitted": True,
                },
                {
                    "source": "loilo_timeline",
                    "subject": "論理・表現Ⅰ",
                    "title": "提出物(プリント60・61、Exercises L23)",
                    "due_date": "2026-12-13",
                    "due_time": "22:00",
                    "submitted": False,
                },
                {
                    "source": "loilo_timeline",
                    "subject": "英コミⅠ",
                    "title": "週末課題(TOPIC 1)",
                    "due_date": "2026-12-14",
                    "submitted": False,
                },
            ],
            "events": [],
            "notices": [],
        }
        plan = sync_planner.compute_sync_plan(collected, existing_events, SAMPLE_CONFIG)
        overdue_acts = [a for a in plan["actions"] if ":assignment-overdue:" in a["sync_id"]]
        # Reconciled submitted timeline updates existing overdue event to [提出済]
        self.assertEqual(len(overdue_acts), 1)
        self.assertEqual(overdue_acts[0]["action"], "update")
        self.assertEqual(overdue_acts[0]["event_id"], "evt-tl-overdue-old")
        self.assertIn("[提出済][遅れ]", overdue_acts[0]["summary"])
        # Unverified timeline (TOPIC 1) does NOT create a new [遅れ] event
        self.assertFalse(any("TOPIC 1" in a["summary"] for a in overdue_acts))

    def test_desired_fuzzy_dedup_prioritizes_stable_id_and_deletes_existing_hash_duplicate(self) -> None:
        # Existing calendar has BOTH stable URL sync_id and hash sync_id for L24 Exercises,
        # plus guarded non-duplicates (different number Print 61, different time 10:00, notice tag).
        existing_events = [
            {
                "id": "evt-l24-stable",
                "summary": "[ロイロ課題] 論理・表現Ⅰ: L24 Exercises",
                "start": {"dateTime": "2026-12-17T12:30:00+09:00"},
                "end": {"dateTime": "2026-12-17T13:00:00+09:00"},
                "description": (
                    "取得元: ロイロノート\n\n"
                    "[school-sync-id: loilo:assignment:url-c827b22cbe0d]\n"
                    "[school-sync-hash: oldhash11111]"
                ),
            },
            {
                "id": "evt-l24-hash-dup",
                "summary": "[ロイロ課題] 論理・表現Ⅰ: L24 Exercises",
                "start": {"dateTime": "2026-12-17T12:30:00+09:00"},
                "end": {"dateTime": "2026-12-17T13:00:00+09:00"},
                "description": (
                    "取得元: ロイロノート\n\n"
                    "[school-sync-id: loilo:assignment:58285ed9039d]\n"
                    "[school-sync-hash: oldhash22222]"
                ),
            },
            {
                "id": "evt-l25-diff-number",
                "summary": "[ロイロ課題] 論理・表現Ⅰ: L25 Exercises",
                "start": {"dateTime": "2026-12-17T12:30:00+09:00"},
                "end": {"dateTime": "2026-12-17T13:00:00+09:00"},
                "description": (
                    "取得元: ロイロノート\n\n"
                    "[school-sync-id: loilo:assignment:abcdef123456]\n"
                    "[school-sync-hash: oldhash33333]"
                ),
            },
            {
                "id": "evt-l24-diff-time",
                "summary": "[ロイロ課題] 論理・表現Ⅰ: L24 Exercises",
                "start": {"dateTime": "2026-12-17T09:30:00+09:00"},
                "end": {"dateTime": "2026-12-17T10:00:00+09:00"},
                "description": (
                    "取得元: ロイロノート\n\n"
                    "[school-sync-id: loilo:assignment:123456abcdef]\n"
                    "[school-sync-hash: oldhash44444]"
                ),
            },
            {
                "id": "evt-l24-notice-guard",
                "summary": "[告知・3日前][ロイロ課題] 論理・表現Ⅰ: L24 Exercises（2026-12-17締切）",
                "start": {"date": "2026-12-17"},
                "end": {"date": "2026-12-18"},
                "description": (
                    "取得元: ロイロノート\n\n"
                    "[school-sync-id: loilo:assignment-notice:999999aaaaaa]\n"
                    "[school-sync-hash: oldhash55555]"
                ),
            },
        ]
        # Pass ID-less timeline item BEFORE stable URL submission item to verify stable ID wins.
        collected = {
            "collected_at": "2026-12-16T11:00:00+09:00",
            "run_date": "2026-12-16",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [
                {
                    "source": "loilo_timeline",
                    "subject": "論理・表現Ⅰ",
                    "title": "L24 Exercises",
                    "due_date": "2026-12-17",
                    "due_time": "13:00",
                    "submitted": False,
                },
                {
                    "source": "loilo_submission",
                    "subject": "論理・表現Ⅰ",
                    "title": "L24 Exercises",
                    "due_date": "2026-12-17",
                    "due_time": "13:00",
                    "url": "https://loilonote.app/_/13067406/submissions/70",
                    "submitted": False,
                },
            ],
            "events": [],
            "notices": [],
        }
        plan = sync_planner.compute_sync_plan(collected, existing_events, SAMPLE_CONFIG)
        main_acts = [a for a in plan["actions"] if ":assignment:" in a["sync_id"] and a["action"] != "delete"]
        delete_acts = [a for a in plan["actions"] if a["action"] == "delete"]

        # Desired-level dedup kept only 1 main assignment (bound to stable existing event)
        self.assertEqual(len(main_acts), 1)
        self.assertEqual(main_acts[0]["sync_id"], "loilo:assignment:url-c827b22cbe0d")
        # Only the exact hash duplicate evt-l24-hash-dup is deleted; guarded events are untouched
        self.assertEqual([a["event_id"] for a in delete_acts], ["evt-l24-hash-dup"])

    def test_muted_sync_ids_suppresses_overdue_carryover_only(self) -> None:
        cfg = dict(
            SAMPLE_CONFIG,
            muted_sync_ids=[
                "loilo:assignment:13067406-sub-65",
                "loilo:assignment-overdue:box-muted-2",
                "box-muted-3",
            ],
        )
        collected = {
            "collected_at": "2026-12-16T11:00:00+09:00",
            "run_date": "2026-12-16",
            "sources": {"classi": {"status": "ok"}, "loilo": {"status": "ok"}},
            "assignments": [
                {
                    "source": "loilo_submission",
                    "external_id": "13067406-sub-65",
                    "subject": "論理・表現Ⅰ",
                    "title": "関係詞確認。",
                    "due_date": "2026-12-08",
                    "due_time": "22:00",
                    "submitted": False,
                },
                {
                    "source": "loilo_submission",
                    "external_id": "box-muted-2",
                    "subject": "論理・表現Ⅰ",
                    "title": "別課題2",
                    "due_date": "2026-12-09",
                    "submitted": False,
                },
                {
                    "source": "loilo_submission",
                    "external_id": "box-muted-3",
                    "subject": "論理・表現Ⅰ",
                    "title": "別課題3",
                    "due_date": "2026-12-10",
                    "submitted": False,
                },
                {
                    "source": "loilo_submission",
                    "external_id": "13067406-sub-64",
                    "subject": "論理・表現Ⅰ",
                    "title": "L22WORKBOOk",
                    "due_date": "2026-12-09",
                    "due_time": "22:00",
                    "submitted": False,
                },
            ],
            "events": [],
            "notices": [],
        }
        desired = sync_planner.build_desired_events(collected, cfg)
        overdue_sids = {ev["sync_id"] for ev in desired if ev["kind"] == "assignment-overdue"}
        main_sids = {ev["sync_id"] for ev in desired if ev["kind"] == "assignment"}

        # Muted items do NOT create [遅れ], non-muted L22 WORKBOOK DOES
        self.assertEqual(overdue_sids, {"loilo:assignment-overdue:13067406-sub-64"})
        # Main due-date events are still preserved
        self.assertIn("loilo:assignment:13067406-sub-65", main_sids)
        # Repo config.json includes muted_sync_ids with 関係詞確認 sync_id
        repo_cfg = json.loads((PROJECT_ROOT / "config.json").read_text(encoding="utf-8"))
        self.assertIn("loilo:assignment:13067406-sub-65", repo_cfg.get("muted_sync_ids") or [])


if __name__ == "__main__":
    unittest.main()
