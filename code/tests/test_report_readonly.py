#!/usr/bin/env python3
"""#226 F2 / D3=3a 回归：``report`` 是只读命令，不得在工作区写持久时钟台账。

口径：正常模式跑 ``report`` 前后，工作区字节必须逐字节不变；时钟层拿到的
NTP 锚点与健康计数只留进程内存，不落地 ``state/ntp-cache.json`` /
``state/ntp-health.json``。

运行：
    python code/tests/test_report_readonly.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_clock  # noqa: E402
from test_rtc import RtcCase, base_routine  # noqa: E402

REPORT = REPO / "code" / "rtc_report.py"
ENV = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")

CACHE_NAME = "ntp-cache.json"
HEALTH_NAME = "ntp-health.json"


def _workspace_bytes(ws: Path) -> dict[str, bytes]:
    """整份工作区快照（相对路径 → 字节），供只读前后逐字节比对。"""
    return {str(p.relative_to(ws)): p.read_bytes() for p in ws.rglob("*") if p.is_file()}


class TestReportDoesNotWriteLedger(RtcCase):
    """子进程跑真实 ``rtc_report.py`` CLI：前后工作区字节不变，无时钟台账落盘。"""

    def report_cli(self, *args: str) -> tuple[int, str, str]:
        cmd = [sys.executable, str(REPORT), "--workspace", str(self.ws), *args]
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=ENV)
        return p.returncode, p.stdout, p.stderr

    def test_report_leaves_workspace_bytes_unchanged(self):
        self.write_routine(base_routine())
        before = _workspace_bytes(self.ws)

        rc, out, err = self.report_cli("--date", "2026-12-05")
        self.assertEqual(rc, 0, err)
        self.assertIn("早报素材", out)

        after = _workspace_bytes(self.ws)
        self.assertEqual(before, after, "report 改了工作区字节")
        state_dir = self.ws / "state"
        if state_dir.exists():
            self.assertFalse((state_dir / CACHE_NAME).exists(), "report 写了 ntp-cache.json")
            self.assertFalse((state_dir / HEALTH_NAME).exists(), "report 写了 ntp-health.json")

    def test_report_without_state_dir_creates_no_clock_ledger(self):
        self.write_routine(base_routine())
        state_dir = self.ws / "state"
        shutil.rmtree(state_dir, ignore_errors=True)

        rc, _, err = self.report_cli("--date", "2026-12-05")
        self.assertEqual(rc, 0, err)

        leftover = [p.name for p in state_dir.iterdir()] if state_dir.exists() else []
        self.assertNotIn(CACHE_NAME, leftover)
        self.assertNotIn(HEALTH_NAME, leftover)
        # 只读命令也不该顺手建业务账本。
        self.assertNotIn("alarms.json", leftover)

    def test_report_bad_date_does_not_create_ledger(self):
        self.write_routine(base_routine())
        rc, _, err = self.report_cli("--date", "2026-13-45")
        self.assertEqual(rc, 3)
        state_dir = self.ws / "state"
        if state_dir.exists():
            names = [p.name for p in state_dir.iterdir()]
            self.assertNotIn(CACHE_NAME, names)
            self.assertNotIn(HEALTH_NAME, names)


class TestClockPersistToggle(RtcCase):
    """时钟层开关：关掉落盘后，缓存 / 健康台账只留内存，不碰磁盘。"""

    def setUp(self):
        super().setUp()
        rtc_clock.set_workspace(self.ws)
        self.addCleanup(rtc_clock.set_persist_cache, True)

    def test_disabled_persist_keeps_cache_and_health_in_memory(self):
        rtc_clock.set_persist_cache(False)
        self.assertFalse(rtc_clock._persist_enabled())

        health = {"cursor": 1, "servers": {"ntp.aliyun.com": {"failCount": 0}}}
        rtc_clock._write_health(health)
        self.assertEqual(rtc_clock._read_health(), health)
        self.assertFalse((self.ws / "state" / HEALTH_NAME).exists())

        cache = {
            "anchorUtc": "2026-12-05T00:00:00+00:00",
            "anchorMonotonic": 1000.0,
            "bootTime": 900.0,
            "offset": 0.012,
            "sourceIp": "203.0.113.10",
            "serverIp": "203.0.113.11",
            "syncedAt": "2026-12-05T00:00:00+00:00",
            "regions": ["mainland"],
            "quorum": 3,
            "samples": [],
        }
        rtc_clock._write_cache(cache)
        self.assertEqual(rtc_clock._read_cache(), cache)
        self.assertFalse((self.ws / "state" / CACHE_NAME).exists())

    def test_enabled_persist_writes_to_disk(self):
        rtc_clock.set_persist_cache(True)
        self.assertTrue(rtc_clock._persist_enabled())
        rtc_clock._write_health({"cursor": 0, "servers": {}})
        self.assertTrue((self.ws / "state" / HEALTH_NAME).is_file())


if __name__ == "__main__":
    unittest.main()
