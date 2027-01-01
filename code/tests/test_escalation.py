from __future__ import annotations

import json

from test_rtc import RtcCase, base_routine  # noqa: E402


class TestAlertEscalation(RtcCase):
    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())

    def test_missed_window_escalates_after_30_minutes_in_context(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("due", now="2026-11-13T07:00:00+08:00")
        self.cli("due", now="2026-11-13T09:00:00+08:00")
        self.assertEqual(self.window("wake")["state"], "missed")

        rc, out, err = self.cli("status", "--context", now="2026-11-13T09:10:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("告警升级", out, "未满 30 分钟不升级")

        rc, out, err = self.cli("status", "--context", now="2026-11-13T09:31:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("[RTC 告警] 🔔 告警升级", out)
        self.assertIn("已响未确认超过 30 分钟", out)
        self.assertNotIn("漏响（未响过）", out)
        self.assertIn("起床", out)

    def test_never_fired_window_says_missed_not_unacked(self):
        # 整窗一次都没响（没跑 due 直接过期）→ never_fired，措辞是「漏响（未响过）」，
        # 不能和「响过了没人确认」混成一句（issue #384 #6）。
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("due", now="2026-11-13T09:00:00+08:00")
        self.assertEqual(self.window("wake")["state"], "never_fired")

        rc, out, err = self.cli("status", "--context", now="2026-11-13T09:31:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("告警升级", out)
        self.assertIn("漏响（未响过）超过 30 分钟", out)
        self.assertNotIn("已响未确认", out)
        self.assertIn("起床", out)

    def test_delivery_failure_escalates_in_status_and_checkup(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli(
            "delivery-record",
            "--window",
            "wake",
            "--target",
            "wx",
            "--result",
            "fail",
            "--error",
            "network down",
            "--at",
            "2026-11-13T07:00:00+08:00",
        )
        rc, out, err = self.cli("status", now="2026-11-13T07:10:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("告警升级", out)

        rc, out, err = self.cli("status", "--json", now="2026-11-13T07:31:00+08:00")
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertTrue(any("投递失败" in line for line in payload.get("escalation", [])))

        rc, out, err = self.cli("checkup", "--json", now="2026-11-13T07:31:00+08:00")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertTrue(any("告警升级" in w and "投递失败" in w for w in data["warnings"]))

    def test_escalation_disappears_after_ack(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("due", now="2026-11-13T07:00:00+08:00")
        self.cli("due", now="2026-11-13T09:00:00+08:00")
        rc, out, err = self.cli("status", "--context", now="2026-11-13T09:31:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("告警升级", out)
        self.cli("ack", "--text", "起了", now="2026-11-13T09:35:00+08:00")
        rc, out, err = self.cli("status", "--context", now="2026-11-13T09:36:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("告警升级", out, "确认后异常消失，升级提醒自动停止")
