#!/usr/bin/env python3
"""issue #180 聚焦回归：整窗零触发（never_fired）与响过没确认（missed）分开收口。

一条窗口「一次都没响过」和「响了没人确认」是两种完全不同的事：前者说明那段时间
设备多半在休眠，用户只需要知道一声、今天不受影响；后者才是需要补确认的缺口。
本文件锁住这个区分在判定 / 日切 / 次日自检 / 展示层四个落点都不坍回 missed。

运行：
    python code/tests/test_never_fired.py
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

from test_rtc import RtcCase, base_routine  # noqa: E402


class NeverFiredCase(RtcCase):
    """共用上午窗口 wake（07:00–07:25）与一个更早的早窗 early（06:00–06:10）。"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "early",
                "label": "早窗",
                "start": "06:00",
                "end": "06:10",
                "intervalMin": 5,
                "expectFires": 3,
                "ackHints": ["早"],
            },
            {
                "id": "wake",
                "label": "起床",
                "start": "07:00",
                "end": "07:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["起了"],
            },
        ]
        self.write_routine(r)

    def audit_events(self) -> list[dict]:
        p = self.ws / "state" / "audit.jsonl"
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()]

    def write_state(self, state: dict) -> None:
        (self.ws / "state" / "alarms.json").write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def history(self) -> list[dict]:
        return list(self.state().get("history", []))


class TestNeverFiredState(NeverFiredCase):
    """a) 普通窗口整窗跳过 → never_fired；b) 响过再过期 → 仍是 missed。"""

    def test_whole_window_skipped_is_never_fired(self):
        self.cli("plan", now="2026-11-10T05:30:00+08:00")
        rc, _, err = self.cli("due", now="2026-11-10T09:00:00+08:00")
        self.assertEqual(rc, 0, err)

        w = self.window("wake")
        self.assertEqual(w["state"], "never_fired", "整窗零触发不能记成 missed")
        self.assertEqual(w["fireCount"], 0)
        self.assertEqual(w["missedReason"], "window_expired")

        # 留痕照走原路：due-missed 事件仍然记，但 new 里是 never_fired
        expired = [e for e in self.audit_events() if e["action"] == "due-missed"]
        wake = [e for e in expired if e["target"] == "wake"]
        self.assertEqual(len(wake), 1)
        self.assertEqual(wake[0]["old"]["window"]["state"], "pending")
        self.assertEqual(wake[0]["new"]["window"]["state"], "never_fired")

    def test_fired_then_expired_is_still_missed(self):
        """#129 的缺口不能被 #180 抹掉：响过一次就是 missed。"""
        self.cli("plan", now="2026-11-10T05:30:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-10T07:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window("wake")["state"], "ringing")

        rc, _, err = self.cli("due", now="2026-11-10T09:00:00+08:00")
        self.assertEqual(rc, 0, err)
        w = self.window("wake")
        self.assertEqual(w["state"], "missed", "响过但没确认必须仍是 missed")
        self.assertEqual(w["fireCount"], 1)
        self.assertEqual(w["missedReason"], "window_expired")

    def test_one_off_whole_window_skipped_is_never_fired(self):
        """f) 一次性窗口整窗跳过同样是 never_fired。"""
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "pickup",
                "label": "取件",
                "start": "10:00",
                "end": "10:05",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-11-10",
                "validUntil": "2026-11-10",
            }
        ]
        self.write_routine(r)
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, _, err = self.cli("due", now="2026-11-10T11:00:00+08:00")
        self.assertEqual(rc, 0, err)
        w = self.window("pickup")
        self.assertEqual(w["state"], "never_fired")
        self.assertEqual(w["fireCount"], 0)


class TestNeverFiredRollover(NeverFiredCase):
    """日切归档也要区分：否则次日又会把零触发写回 missed。"""

    def test_rollover_archives_never_fired(self):
        self.cli("plan", now="2026-11-10T05:30:00+08:00")
        self.cli("due", now="2026-11-10T09:00:00+08:00")
        self.assertEqual(self.window("wake")["state"], "never_fired")

        self.cli("plan", now="2026-11-11T06:00:00+08:00")
        entry = next(h for h in self.history() if h["date"] == "2026-11-10" and h["id"] == "wake")
        self.assertEqual(entry["state"], "never_fired")
        self.assertEqual(entry["fires"], 0)
        self.assertEqual(entry["missedReason"], "window_expired")

    def test_rollover_pending_zero_fire_becomes_never_fired(self):
        """没说过期、直接跨日：pending + fires==0 归档为 never_fired，不是 missed。"""
        self.cli("plan", now="2026-11-10T05:30:00+08:00")
        self.cli("plan", now="2026-11-11T06:00:00+08:00")
        entry = next(h for h in self.history() if h["date"] == "2026-11-10" and h["id"] == "wake")
        self.assertEqual(entry["state"], "never_fired")
        self.assertEqual(entry["fires"], 0)


class TestSelfCheckWording(NeverFiredCase):
    """c/d/e) 次日自检只说一句，不吓人，也不和 missed 并列。"""

    def _yesterday(self) -> str:
        return "2026-11-10"

    def test_next_day_prints_one_quiet_line(self):
        self.cli("plan", now=f"{self._yesterday()}T05:30:00+08:00")
        self.cli("due", now=f"{self._yesterday()}T09:00:00+08:00")
        self.cli("plan", now="2026-11-11T06:00:00+08:00")

        rc, out, err = self.cli("due", now="2026-11-11T06:10:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("没有响过（可能设备休眠），已记录，不影响今天", out)
        self.assertIn("起床", out, "要说清是哪一条，别只报个 id")
        for bad in ("系统坏了", "已停用", "系统故障"):
            self.assertNotIn(bad, out, f"零触发不是故障，不该出现 {bad}")

    def test_never_fired_and_missed_do_not_double_report(self):
        """同一天既有零触发（early）又有响过没确认（wake）：只留零触发那句。"""
        self.cli("plan", now=f"{self._yesterday()}T05:30:00+08:00")
        # 07:00 起床真的响了一次；08:00 时 early 零触发、wake 响过未确认
        self.cli("due", now=f"{self._yesterday()}T07:00:00+08:00")
        self.cli("due", now=f"{self._yesterday()}T08:00:00+08:00")
        self.assertEqual(self.window("early")["state"], "never_fired")
        self.assertEqual(self.window("wake")["state"], "missed")

        self.cli("plan", now="2026-11-11T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-11T06:10:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.count("⚠️ 昨天"), 1, f"零触发只该有一句，实际：{out!r}")
        self.assertIn("早窗", out)
        self.assertIn("没有响过", out)
        self.assertNotIn("起床", out, "响过没确认的窗口不在这句话里并列输出")
        self.assertNotIn("明天照常", out, "#129 的照常文案不与零触发并排")

    def test_legacy_missed_with_zero_fires_counts_as_zero_fire(self):
        """e) 旧账本没有 never_fired：missed + fires==0 仍要按零触发识别。"""
        self.cli("plan", now="2026-11-11T06:00:00+08:00")
        state = self.state()
        state.setdefault("history", []).append(
            {
                "date": self._yesterday(),
                "id": "legacy",
                "label": "旧记录",
                "expect": 1,
                "state": "missed",
                "fires": 0,
                "ackedAt": None,
                "missedReason": "window_expired",
            }
        )
        self.write_state(state)

        rc, out, err = self.cli("due", now="2026-11-11T06:10:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("旧记录", out)
        self.assertIn("没有响过（可能设备休眠）", out)

    def test_prebuilt_activation_tick_stays_silent(self):
        """预排账本激活轮不投递、也不夹带昨天的零触发告知；下一轮再告知。"""
        self.cli("plan", now=f"{self._yesterday()}T05:30:00+08:00")
        self.cli("due", now=f"{self._yesterday()}T09:00:00+08:00")
        self.assertEqual(self.window("wake")["state"], "never_fired")

        rc, out, err = self.cli("due", now="2026-11-11T06:55:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("起床", out, "激活轮只转正预排账本，不该投递当天窗口")
        self.assertNotIn("没有响过", out, "激活轮不该夹带昨天的零触发告知")

        rc, out, err = self.cli("due", now="2026-11-11T07:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("起床", out, "激活后的第一个正常 tick 仍要照常响")
        self.assertIn("没有响过", out, "零触发告知不能因为激活轮被永久吞掉")

    def test_many_zero_fire_windows_collapse_into_one_line(self):
        """多个零触发窗口合成一句，最多列 3 个 + 等 N 个。"""
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": f"w{i}",
                "label": f"窗口{i}",
                "start": f"{7 + i:02d}:00",
                "end": f"{7 + i:02d}:05",
                "intervalMin": 5,
                "expectFires": 2,
                "ackHints": ["好"],
            }
            for i in range(5)
        ]
        self.write_routine(r)
        self.cli("plan", now="2026-11-10T05:30:00+08:00")
        self.cli("plan", now="2026-11-11T06:00:00+08:00")

        rc, out, err = self.cli("due", now="2026-11-11T06:10:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.count("⚠️ 昨天"), 1)
        self.assertIn("窗口0", out)
        self.assertIn("等 5 个", out)


class TestNeverFiredDisplay(NeverFiredCase):
    """g) 展示层：简报 / 历史 / 导出遇到 never_fired 不报错、分类正确。"""

    def setUp(self):
        super().setUp()
        self.cli("plan", now="2026-11-10T05:30:00+08:00")
        self.cli("due", now="2026-11-10T09:00:00+08:00")
        self.assertEqual(self.window("wake")["state"], "never_fired")

    def test_brief_says_never_fired_not_expired(self):
        rc, out, err = self.cli("brief", now="2026-11-10T10:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("未响过", out)
        self.assertNotIn("过期未确认", out, "零触发不该显示成「过期未确认」")
        self.assertIn("漏 2 条", out, "零触发要计入「漏」的统计，不能漏算")

    def test_history_lists_never_fired(self):
        rc, out, err = self.cli("history", "2026-11-10")
        self.assertEqual(rc, 0, err)
        self.assertIn("未响过", out)

    def test_ics_export_handles_never_fired(self):
        import rtc_ics

        out = rtc_ics.export_calendar(self.ws)
        self.assertIn("X-RTC-STATE:never_fired", out)
        self.assertIn("STATUS:CONFIRMED", out, "与 missed 同一套 VEVENT STATUS 映射")
        self.assertNotIn("STATUS:COMPLETED", out)

    def test_query_lists_never_fired_window(self):
        rc, out, err = self.cli("list", "--date", "2026-11-10")
        self.assertEqual(rc, 0, err)
        self.assertIn("never_fired", out)


if __name__ == "__main__":
    unittest.main()
