#!/usr/bin/env python3
"""周报暂停天数统计回归：读取 paused.json 的 until，按左闭右开求交集。"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_core as core  # noqa: E402
import rtc_metrics as metrics  # noqa: E402


class PausedDaysCase(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-paused-"))
        (self.ws / "state").mkdir()
        self.old_ws = core.WORKSPACE
        core.WORKSPACE = self.ws

    def tearDown(self) -> None:
        core.WORKSPACE = self.old_ws
        shutil.rmtree(self.ws, ignore_errors=True)

    def _write_pause(self, data: object) -> None:
        (self.ws / "state" / "paused.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_reads_until_and_counts_right_open_days(self) -> None:
        self._write_pause({"from": "2026-11-02", "until": "2026-11-06"})
        # 11-02 ~ 11-05 共 4 天；11-06（until 当天）已恢复，不算暂停。
        self.assertEqual(metrics._paused_days(date(2026, 11, 2), date(2026, 11, 8)), 4)

    def test_intersects_week_boundaries(self) -> None:
        self._write_pause({"from": "2026-10-30", "until": "2026-11-04"})
        self.assertEqual(metrics._paused_days(date(2026, 11, 2), date(2026, 11, 8)), 2)

    def test_legacy_to_key_and_bad_file_return_zero(self) -> None:
        self._write_pause({"from": "2026-11-02", "to": "2026-11-04"})
        self.assertEqual(metrics._paused_days(date(2026, 11, 2), date(2026, 11, 8)), 2)
        self._write_pause("{ not json")
        self.assertEqual(metrics._paused_days(date(2026, 11, 2), date(2026, 11, 8)), 0)


if __name__ == "__main__":
    unittest.main()
