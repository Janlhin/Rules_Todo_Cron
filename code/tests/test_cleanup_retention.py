#!/usr/bin/env python3
"""#255 清理/保留策略回归：state/backups 底稿按 keep 保留 + >24h 临时文件清理。"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_archive as archive  # noqa: E402
import rtc_core as core  # noqa: E402


class CleanupCase(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-cleanup-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state" / "backups").mkdir(parents=True)
        (self.ws / "state" / "schedule").mkdir()
        (self.ws / "calendar").mkdir()
        self.old_ws = getattr(core, "WORKSPACE", None)
        core.WORKSPACE = self.ws

    def tearDown(self):
        if self.old_ws is not None:
            core.WORKSPACE = self.old_ws
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_prune_state_backups_keeps_latest_by_name(self):
        bdir = self.ws / "state" / "backups"
        for stamp in ("20260101-000001", "20260101-000002", "20260101-000003", "20260101-000004"):
            (bdir / f"routines.handedit-{stamp}.json").write_text("{}", encoding="utf-8")
        for stamp in ("20260101-000001", "20260101-000002", "20260101-000003"):
            (bdir / f"routines.corrupt-{stamp}.json").write_text("{", encoding="utf-8")
        keep_task = bdir / "tasks.20260101-000001.md"
        keep_task.write_text("- [ ] x\n", encoding="utf-8")
        program_last = bdir / "routines.program-last.json"
        program_last.write_text("{}", encoding="utf-8")
        removed = archive.prune_state_backups(keep=2)
        self.assertEqual(len(removed), 3)
        self.assertEqual(
            sorted(p.name for p in bdir.glob("routines.handedit-*.json")),
            ["routines.handedit-20260101-000003.json", "routines.handedit-20260101-000004.json"],
        )
        self.assertEqual(
            sorted(p.name for p in bdir.glob("routines.corrupt-*.json")),
            ["routines.corrupt-20260101-000002.json", "routines.corrupt-20260101-000003.json"],
        )
        self.assertTrue(keep_task.exists(), "tasks.*.md 由 snapshot_tasks 管，不归本函数删")
        self.assertTrue(program_last.exists(), "routines.program-last.json 不应被清理")

    def test_cleanup_stale_temps_only_removes_old_tmp_files(self):
        old_ts = time.time() - 48 * 3600
        old_root = self.ws / "old.tmp"
        old_state = self.ws / "state" / ".hidden.tmp"
        old_sched = self.ws / "state" / "schedule" / "x.tmp"
        nested = self.ws / "state" / "backups" / "nested.tmp"
        fresh = self.ws / "fresh.tmp"
        not_tmp = self.ws / "old.txt"
        for p in (old_root, old_state, old_sched, nested, not_tmp):
            p.write_text("x", encoding="utf-8")
            os.utime(p, (old_ts, old_ts))
        fresh.write_text("x", encoding="utf-8")
        removed = archive.cleanup_stale_temps()
        self.assertIn(old_root, removed)
        self.assertIn(old_state, removed)
        self.assertIn(old_sched, removed)
        self.assertFalse(old_root.exists())
        self.assertFalse(old_state.exists())
        self.assertFalse(old_sched.exists())
        self.assertNotIn(nested, removed)
        self.assertTrue(nested.exists(), "五个目录之外的嵌套 tmp 不在清理范围内")
        self.assertTrue(fresh.exists(), "24h 内的新 tmp 不能删")
        self.assertTrue(not_tmp.exists(), "非 .tmp 文件不能碰")

    def test_daily_backup_runs_cleanup_even_when_nothing_configured(self):
        old = self.ws / "state" / "leftover.tmp"
        old.write_text("x", encoding="utf-8")
        os.utime(old, (time.time() - 48 * 3600,) * 2)
        self.assertEqual(archive.daily_backup(datetime.now()), [])
        self.assertFalse(old.exists(), "daily_backup 进入即应清理过期 tmp")


if __name__ == "__main__":
    unittest.main()
