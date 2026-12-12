#!/usr/bin/env python3
"""issue #129 聚焦回归：未回复 → missed 只收口当日这一次，不掐断后续链。

运行：
    python code/tests/test_missed_chain.py
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

from test_rtc import RtcCase, base_routine  # noqa: E402


class TestMissedChain(RtcCase):
    """连续多日没回话：次日仍是全新 pending，且每次 missed 都可审计。"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "wake",
                "label": "起床",
                "start": "07:00",
                "end": "07:05",
                "intervalMin": 5,
                "expectFires": 2,
                "ackHints": ["起了"],
            }
        ]
        self.write_routine(r)

    def audit_events(self) -> list[dict]:
        p = self.ws / "state" / "audit.jsonl"
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()]

    def test_consecutive_missed_days_keep_next_pending(self):
        days = ["2026-11-10", "2026-11-11", "2026-11-12"]
        for d in days:
            rc, out, err = self.cli("plan", now=f"{d}T06:00:00+08:00")
            self.assertEqual(rc, 0, err)
            w = self.window("wake")
            self.assertEqual(w["state"], "pending", f"{d} 应是全新 pending 窗口")
            self.assertEqual(w["fireCount"], 0)
            self.assertIsNone(w["missedReason"])

            # 先真实响一次、但没确认；窗口过期后才判 missed（#180：零触发不算 missed）
            rc, out, err = self.cli("due", now=f"{d}T07:00:00+08:00")
            self.assertEqual(rc, 0, err)
            w = self.window("wake")
            self.assertEqual(w["state"], "ringing", f"{d} 到点应真的响")
            self.assertEqual(w["fireCount"], 1)

            rc, out, err = self.cli("due", now=f"{d}T08:00:00+08:00")
            self.assertEqual(rc, 0, err)
            w = self.window("wake")
            self.assertEqual(w["state"], "missed", f"{d} 响过没确认应判 missed")
            self.assertEqual(w["missedReason"], "window_expired")

        # 第 N+1 天照常重建，不继承前一天的 missed
        rc, out, err = self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.state()["planDate"], "2026-11-13")
        w = self.window("wake")
        self.assertEqual(w["state"], "pending")
        self.assertEqual(w["fireCount"], 0)
        self.assertIsNone(w["missedReason"])

        # 每次 missed 都落 audit.jsonl，可按日回放
        missed = [e for e in self.audit_events() if e["action"] == "due-missed"]
        self.assertEqual(len(missed), 3)
        self.assertEqual([e["target"] for e in missed], ["wake"] * 3)
        self.assertEqual([e["ts"][:10] for e in missed], days)
        for e in missed:
            self.assertEqual(e["old"]["window"]["state"], "ringing")
            self.assertEqual(e["new"]["window"]["state"], "missed")
            self.assertEqual(e["new"]["window"]["missedReason"], "window_expired")

        # 日切归档也按日留下 missed，不会吞掉后续
        hist = [h for h in self.state()["history"] if h["id"] == "wake"]
        self.assertEqual([h["date"] for h in hist], days)
        self.assertTrue(all(h["state"] == "missed" for h in hist))

    def test_same_day_reply_after_missed_recovers(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T07:00:00+08:00")
        self.cli("due", now="2026-11-10T08:00:00+08:00")
        self.assertEqual(self.window("wake")["state"], "missed")

        rc, out, err = self.cli("ack", "--text", "起了", now="2026-11-10T08:30:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window("wake")["state"], "acked", "同日回话应把 missed 接回")
        actions = [e["action"] for e in self.audit_events()]
        self.assertIn("due-missed", actions)
        self.assertIn("ack", actions)

    def test_prebuilt_next_day_still_pending_after_missed(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T07:00:00+08:00")
        self.cli("due", now="2026-11-10T08:00:00+08:00")
        self.assertEqual(self.window("wake")["state"], "missed")

        # 跨日第一轮 due 激活 D+1 预排：同样应是全新 pending
        rc, out, err = self.cli("due", now="2026-11-11T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.state()["planDate"], "2026-11-11")
        w = self.window("wake")
        self.assertEqual(w["state"], "pending")
        self.assertEqual(w["fireCount"], 0)
        self.assertIsNone(w["missedReason"])


if __name__ == "__main__":
    unittest.main()
