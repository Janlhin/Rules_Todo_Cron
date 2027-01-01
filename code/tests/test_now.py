#!/usr/bin/env python3
"""`rtc now`：回答「今天几号 / 现在几点 / 什么时区」的最小权威入口。

2026-11-29 的实机事故：模型没有可信的「今天」，翻到历史归档目录，
把 8 天前（11-21）的快照当成今天汇报，还念出了那天的旧作息和旧清单。
这条命令就是为了让「今天」只有一个来源，且零解析成本。

运行：
    python -m unittest code.tests.test_now -v
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_core as core  # noqa: E402
from test_rtc import RtcCase, base_routine  # noqa: E402


class TestNow(RtcCase):
    """命令行面：输出字段、周几映射、账本新鲜度、下一档推算。"""

    def now_out(self, *args: str, at: str | None = None) -> str:
        rc, out, err = self.cli("now", *args, now=at)
        self.assertEqual(rc, 0, err)
        return out

    def now_json(self, at: str | None = None) -> dict:
        return json.loads(self.now_out("--json", at=at))

    def test_json_reports_date_weekday_and_kind(self):
        """2026-11-29 是周日：日期、周几、日期类型三者必须自洽。"""
        self.write_routine(base_routine())
        data = self.now_json("2026-11-29T15:28:02+08:00")
        self.assertEqual(data["date"], "2026-11-29")
        self.assertEqual(data["time"], "15:28:02")
        self.assertEqual(data["weekday"], "周日")
        self.assertEqual(data["dateKind"], "weekend")

    def test_workday_mapping_matches_date_types(self):
        """0=周日 的口径要和 routines.dateTypes 一致：周二算工作日。"""
        self.write_routine(base_routine())
        data = self.now_json("2026-12-01T09:00:00+08:00")
        self.assertEqual(data["weekday"], "周二")
        self.assertEqual(data["dateKind"], "workday")

    def test_timezone_name_and_offset(self):
        """时区名要回落到 routines 的口径，偏移要带冒号，便于人读。"""
        self.write_routine(base_routine())
        data = self.now_json("2026-11-29T15:00:00+08:00")
        self.assertEqual(data["timezone"]["name"], "Asia/Shanghai")
        self.assertEqual(data["timezone"]["utcOffset"], "+08:00")
        self.assertIn(data["timezone"]["kind"], ("iana", "fixed_offset"))

    def test_workspace_points_at_the_asked_one(self):
        """「今天是哪一天」必须绑定工作区——找错工作区就是找错今天。"""
        self.write_routine(base_routine())
        data = self.now_json("2026-11-29T15:00:00+08:00")
        self.assertEqual(Path(data["workspace"]), self.ws)

    def test_no_plan_says_so_instead_of_guessing(self):
        self.write_routine(base_routine())
        data = self.now_json("2026-11-29T15:00:00+08:00")
        self.assertIsNone(data["plan"]["date"])
        self.assertIn("还没排计划", self.now_out(at="2026-11-29T15:00:00+08:00"))

    def test_stale_ledger_is_flagged_and_no_next(self):
        """账本是昨天的：必须明说「今天不会响」，而不是拿旧账继续报下一档。"""
        self.write_routine(base_routine())
        rc, _, err = self.cli("plan", now="2026-11-28T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        data = self.now_json("2026-11-29T15:00:00+08:00")
        self.assertTrue(data["plan"]["stale"])
        self.assertIsNone(data["plan"]["next"])
        self.assertIn("账本", self.now_out(at="2026-11-29T15:00:00+08:00"))

    def test_next_pending_window_and_countdown(self):
        self.write_routine(base_routine())
        rc, _, err = self.cli("plan", now="2026-12-01T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        data = self.now_json("2026-12-01T06:50:00+08:00")
        self.assertFalse(data["plan"]["stale"])
        self.assertEqual(data["plan"]["next"]["id"], "wake")
        self.assertEqual(data["plan"]["next"]["minutesUntil"], 10)

    def test_missing_routine_still_answers_the_time(self):
        """时刻表缺了也要能答「现在几点」——时间不该依赖业务文件在不在。"""
        data = self.now_json("2026-11-29T15:00:00+08:00")
        self.assertEqual(data["time"], "15:00:00")
        self.assertTrue(data["warnings"])
        self.assertEqual(data["timezone"]["name"], core.DEFAULT_TZ_NAME)

    def test_corrupt_ledger_still_answers_time_with_plan_unavailable(self):
        """账本坏了也要答时间：显式标 plan.available=false，且绝不篡改损坏文件。"""
        self.write_routine(base_routine())
        bad = "{oops"
        from test_rtc import db_ledger_file

        db_ledger_file(self.ws).write_text(bad, encoding="utf-8")
        rc, out, err = self.cli("now", "--json", now="2026-11-29T15:00:00+08:00")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["time"], "15:00:00")
        self.assertFalse(data["plan"]["available"])
        self.assertIsNone(data["plan"]["next"])
        self.assertTrue(data["warnings"])
        self.assertEqual(db_ledger_file(self.ws).read_text(encoding="utf-8"), bad)
        plain = self.now_out(at="2026-11-29T15:00:00+08:00")
        self.assertIn("计划不可用", plain)

    def test_fixed_offset_routine_reports_fixed_kind(self):
        """旧配置只有 tzOffset：照实说「固定偏移」，不假装成 IANA。"""
        routine = base_routine()
        routine.pop("timezone", None)
        routine["tzOffset"] = "+08:00"
        self.write_routine(routine)
        data = self.now_json("2026-11-29T15:00:00+08:00")
        self.assertEqual(data["timezone"]["kind"], "fixed_offset")
        self.assertEqual(data["timezone"]["utcOffset"], "+08:00")


if __name__ == "__main__":
    unittest.main(verbosity=2)
