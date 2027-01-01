#!/usr/bin/env python3
"""活路径回归：JSCalendar recurrenceRule ↔ RFC 5545 RRULE 无损还原（D-030 L2b）。

JSC↔ICS 解析桥（``rtc_jscalendar_ics`` 的 ``to_ics`` / ``from_ics`` /
``vevent_to_jsc`` / ``jsc_to_vevent_lines``）已随旧读路径下线；仅保留
``rtc_jscalendar_store`` 供 ``_native_rrule`` 使用的规则映射函数。
本文件只保留仍测活路径的用例，旧双向转换用例随桥一并删除。

运行：

    python -m unittest code.tests.test_jscalendar_ics -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
import rtc_jscalendar as jsc  # noqa: E402
import rtc_jscalendar_store as store  # noqa: E402


class RruleBridgeCase(unittest.TestCase):
    """RRULE ↔ recurrenceRule 双向无损映射（``_native_rrule`` 的活依赖）。"""

    def test_weekly_by_day_round_trip(self):
        rule = {"frequency": "weekly", "byDay": ["MO", "WE", "FR"]}
        text = store._rule_to_rrule(rule)
        self.assertEqual(text, "FREQ=WEEKLY;BYDAY=MO,WE,FR")
        self.assertEqual(store._rrule_to_rule(text), rule)

    def test_monthly_by_month_day_and_interval(self):
        rule = {"frequency": "monthly", "byMonthDay": [1, -1], "interval": 2}
        text = store._rule_to_rrule(rule)
        self.assertEqual(store._rrule_to_rule(text), rule)

    def test_daily_count_and_until(self):
        rule = {"frequency": "daily", "count": 30}
        self.assertEqual(store._rrule_to_rule(store._rule_to_rrule(rule)), rule)
        until_rule = {"frequency": "daily", "until": "2026-12-31T00:00:00Z"}
        self.assertEqual(store._rrule_to_rule(store._rule_to_rrule(until_rule)), until_rule)

    def test_byday_ordinals_preserved(self):
        for rule in (
            {"frequency": "monthly", "byDay": ["-1FR"]},
            {"frequency": "yearly", "byDay": ["1MO", "-1FR"]},
        ):
            with self.subTest(rule=rule):
                text = store._rule_to_rrule(rule)
                self.assertEqual(store._rrule_to_rule(text), rule)
                self.assertNotIn("BYDAY=FR", text.replace("BYDAY=-1FR", ""))

    def test_lossy_rules_rejected_not_widened(self):
        for text in ("FREQ=WEEKLY;BYDAY=SU,MO;WKST=SU;COUNT=4", "FREQ=MONTHLY;BYDAY=1MO;BYSETPOS=1"):
            with self.subTest(text=text), self.assertRaises(jsc.JSCalendarError):
                store._rrule_to_rule(text)
        for rule in (
            {"frequency": "weekly", "wkst": "SU", "byDay": ["MO"]},
            {"frequency": "monthly", "bySetPosition": [1]},
            {"frequency": "weekly", "byDay": ["MO\r\nBEGIN:VEVENT"]},
            {"frequency": "weekly", "byDay": ["0FR"]},
        ):
            with self.subTest(rule=rule), self.assertRaises(jsc.JSCalendarError):
                store._rule_to_rrule(rule)

    def test_native_rrule_restores_lossless_rule(self):
        rule = {"frequency": "weekly", "byDay": ["MO", "WE", "FR"]}
        event = {
            "@type": "Event",
            "uid": "native@rtc-kit",
            "start": "2026-12-07T07:00:00",
            "timeZone": "Asia/Shanghai",
            "recurrenceRules": [rule],
        }
        self.assertEqual(store._native_rrule(event), "FREQ=WEEKLY;BYDAY=MO,WE,FR")
        self.assertIsNone(
            store._native_rrule(
                {**event, "recurrenceOverrides": {"2026-12-14T07:00:00": {"status": "cancelled"}}}
            )
        )


if __name__ == "__main__":
    unittest.main()
