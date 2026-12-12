#!/usr/bin/env python3
"""snooze 必须带出至少一次后续响铃（issue #174）。

旧行为：``ack --snooze N`` 只把窗口挪到新槽、把 ``fireCount`` 原样保留。
``fireCount`` 一旦用尽 ``expectFires``，``due`` 就以「已达上限」跳过新槽——
命令退出 0，窗口却一路静默到 ``missed``：假成功。

契约（docs/behavior-contract.md §4.2）：成功的 snooze = 承诺新槽至少再响一次。
本文件只验证这条预算规则，不改时间平移语义与状态机其它分支。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

from test_rtc import RtcCase, base_routine  # noqa: E402


def budget_windows() -> list[dict]:
    """三条显式预算窗口（``repeatGroup``：次数由 ``expectFires`` 给，不按跨度反推）。

    - ``solo``：预算 1 次，等价于「一天只响一次」；
    - ``six``：预算 6 次，覆盖「响满 6 次才确认」的闹钟；
    - ``late``：贴着午夜，用于验证跨夜拒绝的语义没被这条改动放宽。
    """
    return [
        {
            "id": "solo",
            "label": "单响",
            "start": "08:00",
            "end": "08:05",
            "intervalMin": 5,
            "expectFires": 1,
            "repeatGroup": True,
            "ackHints": ["起了"],
        },
        {
            "id": "six",
            "label": "六响",
            "start": "07:00",
            "end": "07:25",
            "intervalMin": 5,
            "expectFires": 6,
            "repeatGroup": True,
            "ackHints": ["起了"],
        },
        {
            "id": "late",
            "label": "夜猫",
            "start": "23:40",
            "end": "23:55",
            "intervalMin": 5,
            "expectFires": 4,
            "repeatGroup": True,
            "ackHints": ["睡了"],
        },
    ]


class TestSnoozeFireBudget(RtcCase):
    """snooze 成功 ⇒ 新槽至少再响一次；次数没用完时不无谓抬高预算。"""

    def setUp(self):
        super().setUp()
        self.write_routine(base_routine(alarmWindows=budget_windows()))

    def _fire_six_until_exhausted(self) -> None:
        """把六响窗口响满 6 次（每次相隔 5 分钟，命中同一窗口的连续槽）。"""
        for hhmm in ("07:00", "07:05", "07:10", "07:15", "07:20", "07:25"):
            rc, out, err = self.cli("due", now=f"2026-11-10T{hhmm}:00+08:00")
            self.assertEqual(rc, 0, err)
            self.assertNotEqual(out, "", f"{hhmm} 应命中六响窗口")

    def test_exhausted_single_fire_window_fires_again_after_snooze(self):
        """预算 1 次、已响 1 次的窗口，snooze 后必须再响一次（不能静默到 missed）。"""
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-10T08:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotEqual(out, "")
        w = self.window("solo")
        self.assertEqual((w["state"], w["expectFires"], w["fireCount"]), ("ringing", 1, 1))

        rc, _, err = self.cli("ack", "--window", "solo", "--snooze", "30", now="2026-11-10T08:06:00+08:00")
        self.assertEqual(rc, 0, err)
        w = self.window("solo")
        self.assertEqual(w["state"], "pending", "推迟后新槽必须还能再响")
        self.assertEqual(w["fireCount"], 1, "已投递的证据不清零")
        self.assertEqual(w["start"], "2026-11-10T08:30:00+08:00")
        self.assertGreaterEqual(w["expectFires"], 2, "snooze 成功必须带出至少一次后续响铃")

        rc, out, err = self.cli("due", now="2026-11-10T08:31:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotEqual(out, "", "snooze 到的新槽必须真的响，不能假成功")
        w = self.window("solo")
        self.assertEqual(w["fireCount"], 2)
        self.assertEqual(w["lastFiredAt"], "2026-11-10T08:31:00+08:00")

        # 同一新槽不得重复投递
        rc, out2, _ = self.cli("due", now="2026-11-10T08:32:00+08:00")
        self.assertEqual((rc, out2), (0, ""))
        self.assertEqual(self.window("solo")["fireCount"], 2)

    def test_exhausted_six_fire_window_fires_again_after_snooze(self):
        """六次预算响完（fireCount=6）再 snooze：新槽仍要响，且只响一次。"""
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self._fire_six_until_exhausted()
        w = self.window("six")
        self.assertEqual((w["state"], w["expectFires"], w["fireCount"]), ("ringing", 6, 6))

        rc, _, err = self.cli("ack", "--window", "six", "--snooze", "30", now="2026-11-10T07:26:00+08:00")
        self.assertEqual(rc, 0, err)
        w = self.window("six")
        self.assertEqual(w["state"], "pending")
        self.assertEqual(w["fireCount"], 6)
        self.assertEqual(w["start"], "2026-11-10T07:30:00+08:00")
        self.assertGreaterEqual(w["expectFires"], 7, "次数用尽的窗口 snooze 后必须留出一次响铃")

        rc, out, err = self.cli("due", now="2026-11-10T07:31:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotEqual(out, "", "六次响完再 snooze 仍需在新槽响一次")
        w = self.window("six")
        self.assertEqual(w["fireCount"], 7)
        self.assertEqual(w["lastFiredAt"], "2026-11-10T07:31:00+08:00")

        rc, out2, _ = self.cli("due", now="2026-11-10T07:32:00+08:00")
        self.assertEqual((rc, out2), (0, ""), "新槽只响一次，不因抬预算而连响")

    def test_unexhausted_window_budget_is_not_inflated(self):
        """对照组：预算还有剩余（6 次里只响过 1 次）时不得无谓抬高 expectFires。"""
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, _, err = self.cli("due", now="2026-11-10T07:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window("six")["fireCount"], 1)

        rc, _, err = self.cli("ack", "--window", "six", "--snooze", "30", now="2026-11-10T07:06:00+08:00")
        self.assertEqual(rc, 0, err)
        w = self.window("six")
        self.assertEqual(w["expectFires"], 6, "预算没用完，不能被 snooze 改成 7")
        self.assertEqual(w["fireCount"], 1)
        self.assertEqual(w["start"], "2026-11-10T07:30:00+08:00")

        rc, out, err = self.cli("due", now="2026-11-10T07:31:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotEqual(out, "")
        self.assertEqual(self.window("six")["fireCount"], 2)
        # 剩余预算照旧可用：再过一个间隔仍能响
        rc, out, err = self.cli("due", now="2026-11-10T07:36:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotEqual(out, "")
        self.assertEqual(self.window("six")["fireCount"], 3)

    def test_repeated_same_snooze_does_not_inflate_budget_again(self):
        """同一 --snooze 值重复调用走幂等分支：预算不再抬高、不重复留痕。"""
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self._fire_six_until_exhausted()
        rc, _, err = self.cli("ack", "--window", "six", "--snooze", "30", now="2026-11-10T07:26:00+08:00")
        self.assertEqual(rc, 0, err)
        first = self.window("six")
        rev_before = self.state()["rev"]

        rc, out, err = self.cli("ack", "--window", "six", "--snooze", "30", now="2026-11-10T07:27:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "")
        self.assertIn("未重复平移", err)
        again = self.window("six")
        self.assertEqual(again["expectFires"], first["expectFires"], "幂等回调不得再抬预算")
        self.assertEqual(again["start"], first["start"])
        self.assertEqual(self.state()["rev"], rev_before)

    def test_cross_midnight_snooze_still_rejected(self):
        """跨夜平移仍按原规则拒绝：退出 3，账本一字未改，预算也不动。"""
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, _, err = self.cli("due", now="2026-11-10T23:40:00+08:00")
        self.assertEqual(rc, 0, err)
        rc, _, err = self.cli("ack", "--window", "late", "--snooze", "30", now="2026-11-10T23:41:00+08:00")
        self.assertEqual(rc, 3, err)
        w = self.window("late")
        self.assertEqual(w["state"], "ringing")
        self.assertEqual(w["expectFires"], 4)
        self.assertEqual((w["start"], w["end"]), ("2026-11-10T23:40:00+08:00", "2026-11-10T23:55:00+08:00"))
        self.assertNotIn("snoozeMinutes", w)


if __name__ == "__main__":
    unittest.main()
