#!/usr/bin/env python3
"""D1=1b 回归：窗口确认策略 ackPolicy（required / none / optional）。

口径（二轮审查报告 §三 D1=1b）：
- required（默认）：响了必须确认；整窗零触发记 never_fired，响过未确认记 missed。
- none / optional：不要求确认；整窗零触发记 skipped（简报隐藏、不告警、不计漏），
  响过就算交付；optional 响过未确认在简报单列「未确认」，不并入 missed / never_fired。
- 每条收口都必须留审计事件与状态跃迁快照，回放能重建终态（补 #172 optional expiry 漏审计缺口）。

运行：
    python code/tests/test_ack_policy.py
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_audit as audit  # noqa: E402
import rtc_core as core  # noqa: E402
from test_rtc import RtcCase, base_routine  # noqa: E402

DAY = "2026-11-10"


def _three_window_routine() -> dict:
    r = base_routine()
    r["alarmWindows"] = [
        {
            "id": "req",
            "label": "起床",
            "start": "07:00",
            "end": "07:25",
            "intervalMin": 5,
            "expectFires": 6,
            "ackHints": ["起了"],
        },
        {
            "id": "none",
            "label": "广播",
            "start": "08:00",
            "end": "08:20",
            "intervalMin": 10,
            "expectFires": 3,
            "ackHints": ["好"],
            "ackPolicy": "none",
        },
        {
            "id": "opt",
            "label": "可选",
            "start": "09:00",
            "end": "09:20",
            "intervalMin": 10,
            "expectFires": 3,
            "ackHints": ["好"],
            "ackPolicy": "optional",
        },
    ]
    return r


class AckPolicyCase(RtcCase):
    def setUp(self):
        super().setUp()
        self.write_routine(_three_window_routine())

    def audit_events(self) -> list[dict]:
        p = self.ws / "state" / "audit.jsonl"
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()]

    def events_for(self, wid: str) -> list[dict]:
        return [e for e in self.audit_events() if e.get("target") == wid]

    def replay_window(self, wid: str) -> dict:
        rebuilt = audit.replay_state(self.audit_events(), base=self.state())
        return next((w for w in rebuilt.get("windows", []) if w["id"] == wid), {})


class TestPolicyValidation(AckPolicyCase):
    def test_invalid_policy_rejected(self):
        r = base_routine()
        r["alarmWindows"][0]["ackPolicy"] = "maybe"
        self.write_routine(r)
        core.set_workspace(self.ws)
        with self.assertRaises(core.Validation):
            core.load_routine(read_only=True)

    def test_valid_policies_plan_cleanly(self):
        rc, _, err = self.cli("plan", now=f"{DAY}T05:30:00+08:00")
        self.assertEqual(rc, 0, err)
        ids = {w["id"] for w in self.state().get("windows", [])}
        self.assertEqual(ids, {"req", "none", "opt"})


class TestZeroFireClosure(AckPolicyCase):
    """整窗零触发：required→never_fired；none/optional→skipped，隐藏不告警。"""

    def setUp(self):
        super().setUp()
        self.cli("plan", now=f"{DAY}T05:30:00+08:00")
        rc, _, err = self.cli("due", now=f"{DAY}T09:30:00+08:00")
        self.assertEqual(rc, 0, err)

    def test_required_zero_fire_is_never_fired(self):
        w = self.window("req")
        self.assertEqual(w["state"], "never_fired")
        self.assertEqual(w["fireCount"], 0)
        self.assertEqual(w["missedReason"], "window_expired")

        events = self.events_for("req")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["action"], "due-missed")
        self.assertEqual(events[0]["old"]["window"]["state"], "pending")
        self.assertEqual(events[0]["new"]["window"]["state"], "never_fired")

    def test_none_zero_fire_is_skipped_and_audited(self):
        w = self.window("none")
        self.assertEqual(w["state"], "skipped")
        self.assertEqual(w["fireCount"], 0)
        self.assertIsNone(w["missedReason"])

        events = self.events_for("none")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["action"], "due-policy-close")
        self.assertEqual(events[0]["old"]["window"]["state"], "pending")
        self.assertEqual(events[0]["new"]["window"]["state"], "skipped")

        # 回放重建终态，不能停在 pending / ringing。
        self.assertEqual(self.replay_window("none")["state"], "skipped")

    def test_optional_zero_fire_is_skipped_not_unconfirmed(self):
        w = self.window("opt")
        self.assertEqual(w["state"], "skipped")
        self.assertIsNone(w["missedReason"])

        events = self.events_for("opt")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["action"], "due-policy-close")
        self.assertEqual(events[0]["new"]["window"]["state"], "skipped")
        self.assertEqual(self.replay_window("opt")["state"], "skipped")

    def test_brief_hides_skipped_and_counts_only_required(self):
        rc, out, err = self.cli("brief", now=f"{DAY}T10:00:00+08:00")
        self.assertEqual(rc, 0, err)
        unsettled = next((ln for ln in out.splitlines() if ln.startswith("欠着的")), "")
        self.assertNotIn("广播", unsettled, "none 零触发不该进欠着的")
        self.assertNotIn("可选", unsettled, "optional 零触发不该进欠着的")
        self.assertNotIn("未确认", out, "零触发不是「未确认」")
        self.assertIn("漏 1 条", out, "只有 required 的 never_fired 计入漏")
        self.assertIn("起床", unsettled)


class TestFiredClosure(AckPolicyCase):
    """响过：none 直接交付；optional 响过未确认单列「未确认」；required 才记 missed。"""

    def setUp(self):
        super().setUp()
        self.cli("plan", now=f"{DAY}T05:30:00+08:00")
        self.cli("due", now=f"{DAY}T07:00:00+08:00")  # req 响一次
        self.cli("due", now=f"{DAY}T08:00:00+08:00")  # none 响一次
        self.cli("due", now=f"{DAY}T09:00:00+08:00")  # opt 响一次
        rc, _, err = self.cli("due", now=f"{DAY}T09:30:00+08:00")
        self.assertEqual(rc, 0, err)

    def test_none_fired_is_delivered(self):
        w = self.window("none")
        self.assertEqual(w["state"], "delivered")
        self.assertEqual(w["fireCount"], 1)
        events = self.events_for("none")
        self.assertTrue(any(e["action"] == "due-fire" for e in events))
        self.assertEqual(self.replay_window("none")["state"], "delivered")

    def test_optional_fired_unconfirmed_not_missed(self):
        w = self.window("opt")
        self.assertEqual(w["state"], "delivered")
        self.assertEqual(w["fireCount"], 1)
        self.assertIsNone(w["ackedAt"])
        events = self.events_for("opt")
        self.assertTrue(any(e["action"] == "due-policy-close" for e in events))
        self.assertEqual(self.replay_window("opt")["state"], "delivered")

    def test_required_fired_is_still_missed(self):
        w = self.window("req")
        self.assertEqual(w["state"], "missed")
        self.assertEqual(w["fireCount"], 1)
        missed = [e for e in self.events_for("req") if e["action"] == "due-missed"]
        self.assertEqual(len(missed), 1)
        self.assertEqual(missed[0]["old"]["window"]["state"], "ringing")
        self.assertEqual(missed[0]["new"]["window"]["state"], "missed")

    def test_brief_lists_optional_as_unconfirmed(self):
        rc, out, err = self.cli("brief", now=f"{DAY}T10:00:00+08:00")
        self.assertEqual(rc, 0, err)
        unconfirmed = next((ln for ln in out.splitlines() if ln.startswith("未确认")), "")
        self.assertIn("可选", unconfirmed)
        self.assertNotIn("广播", unconfirmed, "none 已交付，不进未确认")
        self.assertIn("漏 1 条", out, "optional 响过未确认不计漏")


class TestRollover(AckPolicyCase):
    """日切归档：none/optional 零触发归档 skipped，不坍回 never_fired / missed。"""

    def test_zero_fire_rollover_archives_skipped(self):
        self.cli("plan", now=f"{DAY}T05:30:00+08:00")
        self.cli("due", now=f"{DAY}T09:30:00+08:00")
        self.cli("plan", now="2026-11-11T06:00:00+08:00")

        hist = {h["id"]: h for h in self.state().get("history", [])}
        self.assertEqual(hist["req"]["state"], "never_fired")
        self.assertEqual(hist["none"]["state"], "skipped")
        self.assertEqual(hist["opt"]["state"], "skipped")

    def test_fired_optional_rollover_not_missed(self):
        self.cli("plan", now=f"{DAY}T05:30:00+08:00")
        self.cli("due", now=f"{DAY}T09:00:00+08:00")
        self.cli("plan", now="2026-11-11T06:00:00+08:00")

        hist = {h["id"]: h for h in self.state().get("history", [])}
        self.assertEqual(hist["opt"]["state"], "delivered")
        self.assertEqual(hist["opt"]["fires"], 1)
        self.assertNotEqual(hist["opt"]["state"], "missed")


class TestCliAddWindow(AckPolicyCase):
    def test_add_window_writes_policy(self):
        rc, out, err = self.cli(
            "add-window",
            "--id",
            "lunch",
            "--label",
            "午饭",
            "--start",
            "12:00",
            "--end",
            "12:10",
            "--interval",
            "10",
            "--ack-policy",
            "optional",
        )
        self.assertEqual(rc, 0, err)
        routine = json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))
        lunch = next(w for w in routine["alarmWindows"] if w["id"] == "lunch")
        self.assertEqual(lunch["ackPolicy"], "optional")

    def test_add_window_rejects_bad_choice(self):
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "x",
            "--label",
            "X",
            "--start",
            "12:00",
            "--end",
            "12:10",
            "--ack-policy",
            "maybe",
        )
        self.assertEqual(rc, 2)
        self.assertIn("ack-policy", err)


if __name__ == "__main__":
    unittest.main()
