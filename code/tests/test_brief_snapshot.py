#!/usr/bin/env python3
"""每日快照查询容错：一个坏文件不能毁掉整月视图。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

from test_rtc import RtcCase, base_routine, db_snapshot_file  # noqa: E402


class TestBriefSnapshotRobustness(RtcCase):
    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())

    def snapshot(self, day: str):
        return db_snapshot_file(self.ws, day)

    def test_month_query_skips_corrupt_snapshot(self):
        """跳过坏快照、报出来，其余日期照常返回。"""
        self.cli("plan", now="2026-12-15T06:00:00+08:00")
        self.snapshot("2026-12-16").write_text("{不是 JSON", encoding="utf-8")
        rc, out, err = self.cli("schedule", "--month", "2026-12")
        self.assertEqual(rc, 0, err)
        self.assertIn("2026-12-15", out)
        self.assertIn("跳过 1 个损坏快照", err)
        self.assertIn("2026-12-16", err)

    def test_month_query_all_corrupt_exits_4(self):
        self.cli("plan", now="2026-12-15T06:00:00+08:00")
        self.snapshot("2026-12-15").write_text("{不是 JSON", encoding="utf-8")
        rc, _, err = self.cli("schedule", "--month", "2026-12")
        self.assertEqual(rc, 4)
        self.assertIn("没有可读的快照", err)

    def test_month_query_filtered_to_empty_still_succeeds(self):
        """坏快照被跳过、过滤器又把其余日期滤空：这是「没匹配」，不是「读不了」。"""
        self.cli("plan", now="2026-12-15T06:00:00+08:00")
        rc, out, err = self.cli("schedule", "--month", "2026-12", "--q", "no-such-window")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "")
        self.assertNotIn("没有可读的快照", err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
