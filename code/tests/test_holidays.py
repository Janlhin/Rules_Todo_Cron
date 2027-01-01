from __future__ import annotations

import json
from datetime import date

import rtc
from test_rtc import RtcCase, base_routine  # noqa: E402


class TestChinaHolidays(RtcCase):
    def test_2026_holidays_and_makeup_workdays(self):
        r = base_routine()
        expected = {
            "2026-01-01": "holiday",  # 元旦（周四）
            "2026-01-04": "workday",  # 元旦调休（周日上班）
            "2026-02-17": "holiday",  # 春节（周二）
            "2026-02-14": "workday",  # 春节调休（周六上班）
            "2026-05-09": "workday",  # 劳动节调休（周六上班）
            "2026-10-01": "holiday",  # 国庆（周四）
            "2026-10-10": "workday",  # 国庆调休（周六上班）
            "2026-11-13": "workday",  # 普通周五
            "2026-11-14": "weekend",  # 普通周六
            "2027-01-01": "workday",  # 未内置年份退回周几判定（周五）
        }
        for iso, want in expected.items():
            with self.subTest(iso=iso):
                self.assertEqual(rtc.plan_kind(date.fromisoformat(iso), r), want)

    def test_override_wins_over_builtin(self):
        r = base_routine()
        r["dateTypes"]["holidayOverrides"] = [{"date": "2026-10-01", "type": "workday"}]
        self.assertEqual(rtc.plan_kind(date.fromisoformat("2026-10-01"), r), "workday")

    def test_can_disable_builtin(self):
        r = base_routine()
        r["dateTypes"]["chinaHolidays"] = False
        self.assertEqual(rtc.plan_kind(date.fromisoformat("2026-10-01"), r), "workday")
        self.assertEqual(rtc.plan_kind(date.fromisoformat("2026-01-01"), r), "workday")

    def test_add_window_date_types_limits_holidays(self):
        r = base_routine()  # 保留一条不限制日期类型的 wake，避免空日校验
        self.write_routine(r)
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "standup",
            "--label",
            "站会",
            "--start",
            "09:00",
            "--end",
            "09:10",
            "--interval",
            "5",
            "--date-types",
            "workday",
        )
        self.assertEqual(rc, 0, err)
        routine = json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))
        standup = next(w for w in routine["alarmWindows"] if w["id"] == "standup")
        self.assertEqual(standup["dateTypes"], ["workday"])

        rc, _, err = self.cli("plan", now="2026-10-01T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        ids = [w["id"] for w in self.state().get("windows", [])]
        self.assertNotIn("standup", ids, "国庆节不是工作日，窗口不应生成")

        rc, _, err = self.cli("plan", now="2026-10-09T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        ids = [w["id"] for w in self.state().get("windows", [])]
        self.assertIn("standup", ids)

    def test_add_window_rejects_bad_date_type(self):
        r = base_routine()
        r["alarmWindows"] = []
        self.write_routine(r)
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "bad",
            "--label",
            "坏",
            "--start",
            "09:00",
            "--end",
            "09:10",
            "--interval",
            "5",
            "--date-types",
            "weekday",
        )
        self.assertEqual(rc, 3)
        self.assertIn("--date-types", err)
