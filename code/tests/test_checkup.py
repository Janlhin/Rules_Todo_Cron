from __future__ import annotations

import json

from test_rtc import RtcCase, base_routine  # noqa: E402


class TestCheckup(RtcCase):
    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())

    def test_readonly_report_has_all_sections(self):
        before = {str(p.relative_to(self.ws)): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()}
        rc, out, err = self.cli("checkup", now="2026-11-13T09:00:00+08:00")
        self.assertEqual(rc, 0, err)
        for section in ("时间源", "今日窗口", "漏响", "回执", "备份", "数据库"):
            self.assertIn(section, out)
        self.assertIn("尚无计划", out)
        after = {str(p.relative_to(self.ws)): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()}
        self.assertEqual(before, after, "checkup 必须是只读命令")

    def test_reports_missed_delivery_and_db_health(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("due", now="2026-11-13T07:00:00+08:00")
        self.cli("due", now="2026-11-13T09:00:00+08:00")
        self.assertEqual(self.window("wake")["state"], "missed")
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
        rc, out, err = self.cli("checkup", "--json", now="2026-11-13T09:05:00+08:00")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["missed"][0]["id"], "wake")
        self.assertEqual(data["delivery"]["failed"], 1)
        self.assertEqual(data["windows"]["planDate"], "2026-11-13")
        statuses = {d["name"]: d["status"] for d in data["databases"]}
        self.assertIn("history.db", statuses)
        self.assertIn("tasks.db", statuses)
        self.assertTrue(any("投递失败" in w for w in data["warnings"]))

    def test_corrupt_database_reported_without_crash(self):
        (self.ws / "state" / "history.db").write_bytes(b"not a sqlite file")
        rc, out, err = self.cli("checkup", now="2026-11-13T09:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("history.db", out)
        self.assertIn("⚠", out)
