#!/usr/bin/env python3
"""引用回复改期（审查大名单「引用回复改期」⚠️ 项）聚焦测试。

- 单元层：``rtc_reschedule.parse_reply`` 封闭词表确定性解析，无模型 / 无系统时间。
- 进程层：``ack --text`` 自动识别改期；没识别按普通 ack；跨日 / 非法短语
  明确拒绝而不是静默改写账本。

运行：
    python -m unittest discover -s code/tests -p "test_reschedule_reply.py" -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[2]
CODE = REPO / "code"
sys.path.insert(0, str(CODE))
import rtc_reschedule  # noqa: E402
from test_rtc import db_ledger_file  # noqa: E402

RTC = CODE / "rtc.py"
SH = ZoneInfo("Asia/Shanghai")
ENV = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")
NOW = datetime(2026, 11, 10, 7, 6, tzinfo=SH)
ACK_NOW = "2026-11-10T07:06:00+08:00"


def base_routine() -> dict:
    return {
        "version": 1,
        "timezone": "Asia/Shanghai",
        "tzOffset": "+08:00",
        "dateTypes": {"workday": [1, 2, 3, 4, 5], "weekend": [0, 6], "holidayOverrides": []},
        "alarmWindows": [
            {
                "id": "wake",
                "label": "起床",
                "start": "07:00",
                "end": "07:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["起了"],
            }
        ],
        "rollcalls": [],
        "phases": [],
    }


class ParseReplyCase(unittest.TestCase):
    """封闭词表确定性解析：同日分钟数 / 跨日拒绝 / 无意图 / 安全拒绝。"""

    def test_relative_duration_phrases(self):
        cases = {
            "推迟半小时": 30,
            "延后 30 分钟": 30,
            "再过十分钟": 10,
            "推迟两小时": 120,
            "能不能推迟二十分钟": 20,
        }
        for text, minutes in cases.items():
            with self.subTest(text=text):
                r = rtc_reschedule.parse_reply(text, NOW, SH)
                self.assertTrue(r.intent)
                self.assertEqual(r.minutes, minutes)
                self.assertEqual(r.reason, "")

    def test_decimal_durations_are_rejected_before_punctuation_removal(self):
        for text in (
            "推迟1.5小时",
            "推迟0.5小时",
            "推迟1.5分钟",
            "推迟１．５小时",
            "推迟1。5小时",
            "推迟1,5小时",
            "推迟.5小时",
            "推迟1 . 5小时",
        ):
            with self.subTest(text=text):
                result = rtc_reschedule.parse_reply(text, NOW, SH)
                self.assertTrue(result.intent)
                self.assertIsNone(result.minutes)
                self.assertIn("小数", result.reason)

    def test_repeated_and_mixed_numeric_separators_are_rejected(self):
        for text in (
            "推迟1,,5小时",
            "推迟1。。5小时",
            "推迟1.,5小时",
            "推迟1，。5小时",
            "推迟1 , ， 5小时",
            "推迟１，，５小时",
            "推迟1;;5小时",
            "推迟1!?5小时",
            "推迟1~5小时",
            "推迟1、5小时",
            "推迟1．，5分钟",
        ):
            with self.subTest(text=text):
                result = rtc_reschedule.parse_reply(text, NOW, SH)
                self.assertTrue(result.intent)
                self.assertIsNone(result.minutes)
                self.assertTrue(result.reason)

    def test_clause_boundary_after_clock_is_not_labeled_as_decimal(self):
        for text in ("改到9:30，5分钟后", "改到9:30,5分钟后", "改到9:30。5分钟后"):
            with self.subTest(text=text):
                result = rtc_reschedule.parse_reply(text, NOW, SH)
                self.assertTrue(result.intent)
                self.assertIsNone(result.minutes)
                self.assertNotIn("小数", result.reason)
                self.assertIn("相对时长只能单独出现一次", result.reason)

    def test_sentence_punctuation_and_half_hours_remain_supported(self):
        for text, minutes in (
            ("推迟30分钟。", 30),
            ("推迟一个半小时！", 90),
            ("推迟，30分钟", 30),
            ("改到9:30", 144),
        ):
            with self.subTest(text=text):
                self.assertEqual(rtc_reschedule.parse_reply(text, NOW, SH).minutes, minutes)

    def test_cross_day_absolute_time_rejected(self):
        r = rtc_reschedule.parse_reply("改到明天3点", NOW, SH)
        self.assertTrue(r.intent, "识别出改期意图，不能按普通 ack 静默确认")
        self.assertIsNone(r.minutes)
        self.assertIn("跨出今天", r.reason)

    def test_cross_midnight_relative_duration_rejected(self):
        late = datetime(2026, 11, 10, 23, 45, tzinfo=SH)
        r = rtc_reschedule.parse_reply("推迟半小时", late, SH)
        self.assertTrue(r.intent)
        self.assertIsNone(r.minutes, "同日改期不得跨夜，口径与 --snooze 一致")

    def test_plain_replies_have_no_intent(self):
        for text in ("知道了", "好了", "别响了", "起了", "知道了1.5", "", None):
            with self.subTest(text=text):
                r = rtc_reschedule.parse_reply(text, NOW, SH)
                self.assertFalse(r.intent)
                self.assertIsNone(r.minutes)
                self.assertEqual(r.reason, "")

    def test_unparseable_phrase_is_rejected_with_reason(self):
        r = rtc_reschedule.parse_reply("推迟到宇宙尽头", NOW, SH)
        self.assertTrue(r.intent)
        self.assertIsNone(r.minutes)
        self.assertIn("没听懂", r.reason)

    def test_no_time_in_intent_is_rejected_with_reason(self):
        r = rtc_reschedule.parse_reply("推迟吧", NOW, SH)
        self.assertTrue(r.intent)
        self.assertIsNone(r.minutes)
        self.assertIn("没听出要推迟多久", r.reason)

    def test_deterministic_for_same_input(self):
        first = rtc_reschedule.parse_reply("推迟半小时", NOW, SH)
        second = rtc_reschedule.parse_reply("推迟半小时", NOW, SH)
        self.assertEqual(first, second)


class AckTextRescheduleCase(unittest.TestCase):
    """进程级 E2E：ack --text 自动识别 / 不误改期 / 明确拒绝。"""

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-replay-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(base_routine(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T07:00:00+08:00")

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def cli(self, *args, now=None):
        cmd = [sys.executable, str(RTC), "--workspace", str(self.ws)] + list(args)
        if now:
            cmd += ["--now", now]
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=ENV)
        return p.returncode, p.stdout, p.stderr

    def state(self) -> dict:
        import rtc_db as state_db

        return state_db.read_alarm_state(self.ws, "current") or {}

    def window(self, wid: str) -> dict:
        return next((w for w in self.state().get("windows", []) if w["id"] == wid), {})

    def test_half_hour_reply_applies_same_day_snooze(self):
        rev_before = self.state()["rev"]
        rc, out, err = self.cli("ack", "--text", "推迟半小时", now=ACK_NOW)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "", "交互命令 stdout 必须为空")
        w = self.window("wake")
        self.assertEqual(w["state"], "pending", "推迟后新时刻仍要再响一次")
        self.assertEqual(w["start"], "2026-11-10T07:30:00+08:00")
        self.assertEqual(w["end"], "2026-11-10T07:55:00+08:00")
        self.assertEqual(w["snoozeStep"], 30)
        self.assertEqual(w["snoozeCount"], 1)
        self.assertEqual(w["snoozeMinutes"], 30)
        self.assertEqual(w["ackText"], "推迟半小时")
        self.assertEqual(self.state()["rev"], rev_before + 1)

    def test_arbitrary_minutes_reply_applies_snooze(self):
        rc, _, err = self.cli("ack", "--text", "延后 30 分钟", now=ACK_NOW)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window("wake")["snoozeStep"], 30)

    def test_cross_day_reply_rejected_explicitly(self):
        before = self.window("wake")
        rev_before = self.state()["rev"]
        rc, _, err = self.cli("ack", "--text", "改到明天3点", now=ACK_NOW)
        self.assertEqual(rc, 3)
        self.assertIn("跨出今天", err)
        self.assertEqual(self.window("wake"), before, "跨日拒绝时账本一字未改")
        self.assertEqual(self.state()["rev"], rev_before)

    def test_plain_reply_is_not_mistaken_for_reschedule(self):
        rc, _, err = self.cli("ack", "--text", "知道了", now=ACK_NOW)
        self.assertEqual(rc, 0, err)
        w = self.window("wake")
        self.assertEqual(w["state"], "acked")
        self.assertNotIn("snoozeStep", w)
        self.assertNotIn("snoozeCount", w)
        self.assertEqual(w["ackText"], "知道了")

    def test_unparseable_reply_rejected_safely(self):
        before = self.window("wake")
        rev_before = self.state()["rev"]
        rc, _, err = self.cli("ack", "--text", "推迟到宇宙尽头", now=ACK_NOW)
        self.assertEqual(rc, 3)
        self.assertIn("没听懂", err)
        self.assertEqual(self.window("wake"), before)
        self.assertEqual(self.state()["rev"], rev_before)

    def test_decimal_reply_does_not_change_schedule_or_ledger(self):
        paths = [self.ws / "rules" / "routines.json", db_ledger_file(self.ws)]
        before = [p.read_bytes() for p in paths]
        for text in ("推迟1.5小时", "推迟0.5小时", "推迟1.5分钟", "推迟１．５小时"):
            with self.subTest(text=text):
                rc, out, err = self.cli("ack", "--text", text, now=ACK_NOW)
                self.assertEqual(rc, 3)
                self.assertEqual(out, "")
                self.assertIn("小数", err)
                self.assertEqual([p.read_bytes() for p in paths], before)

    def test_separator_runs_do_not_change_schedule_or_ledger(self):
        paths = [self.ws / "rules" / "routines.json", db_ledger_file(self.ws)]
        before = [p.read_bytes() for p in paths]
        for text in ("推迟1,,5小时", "推迟1。。5小时", "推迟1，。5分钟", "推迟1!?5小时"):
            with self.subTest(text=text):
                rc, out, err = self.cli("ack", "--text", text, now=ACK_NOW)
                self.assertEqual(rc, 3)
                self.assertEqual(out, "")
                self.assertTrue(err)
                self.assertEqual([p.read_bytes() for p in paths], before)

    def test_explicit_integer_snooze_still_overrides_decimal_text(self):
        rc, _, err = self.cli("ack", "--snooze", "15", "--text", "推迟1.5小时", now=ACK_NOW)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window("wake")["snoozeStep"], 15)

    def test_explicit_snooze_overrides_text_detection(self):
        rc, _, err = self.cli("ack", "--snooze", "15", "--text", "推迟半小时", now=ACK_NOW)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window("wake")["snoozeStep"], 15)


if __name__ == "__main__":
    unittest.main(verbosity=2)
