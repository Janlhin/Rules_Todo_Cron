#!/usr/bin/env python3
"""备份冗余回归测试：cloud/nas 可选异地层。

运行：
    python code/tests/test_backup_layers.py
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from datetime import date, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
import rtc_archive as archive  # noqa: E402
import rtc_core as core  # noqa: E402
from test_rtc import db_events_file  # noqa: E402


class BackupLayerCase(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-bkl-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()
        self.old_ws = getattr(core, "WORKSPACE", None)
        core.WORKSPACE = self.ws

    def tearDown(self):
        if self.old_ws is not None:
            core.WORKSPACE = self.old_ws
        shutil.rmtree(self.ws, ignore_errors=True)

    def write_cfg(self, data):
        (self.ws / "rules" / "backup.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_legacy_targets_only(self):
        """老格式 targets 数组照常工作。"""
        self.write_cfg({"targets": ["D:/bk", "E:/bk"], "keep": 30})
        targets, keep = archive.backup_config()
        self.assertEqual(targets, [Path("D:/bk"), Path("E:/bk")])
        self.assertEqual(keep, 30)

    def test_cloud_and_nas_added(self):
        """cloud/nas 填了就加入目标列表。"""
        self.write_cfg(
            {
                "targets": ["D:/bk"],
                "cloud": "C:/Users/me/OneDrive/RTC",
                "nas": "//nas/share/RTC",
                "keep": 30,
            }
        )
        targets, _ = archive.backup_config()
        self.assertIn(Path("D:/bk"), targets)
        self.assertIn(Path("C:/Users/me/OneDrive/RTC"), targets)
        self.assertTrue(any("nas" in str(p).lower() for p in targets))

    def test_empty_layers_skipped(self):
        """cloud/nas 为 null 或空串时跳过，不报错。"""
        self.write_cfg({"targets": ["D:/bk"], "cloud": None, "nas": "", "keep": 30})
        targets, _ = archive.backup_config()
        self.assertEqual(targets, [Path("D:/bk")])

    def test_no_duplicate_path(self):
        """同一路径在 targets 和 cloud 都写了，只保留一份。"""
        self.write_cfg({"targets": ["D:/bk"], "cloud": "D:/bk", "keep": 30})
        targets, _ = archive.backup_config()
        self.assertEqual(len(targets), 1)

    def test_no_config_returns_empty(self):
        """没配置文件返回空，不猜盘。"""
        targets, keep = archive.backup_config()
        self.assertEqual(targets, [])
        self.assertGreater(keep, 0)

    def test_default_keep_is_14(self):
        """没有 backup.json 时代码默认每盘留 14 份（issue #183 ⑤）。"""
        _, keep = archive.backup_config()
        self.assertEqual(keep, 14)

    # ------------------------------------------------------------ prune 安全

    def _target(self) -> Path:
        target = Path(tempfile.mkdtemp(prefix="rtc-prune-"))
        self.addCleanup(shutil.rmtree, target, True)
        (self.ws / "rules" / "routines.json").write_text('{"version": 1}\n', encoding="utf-8")
        return target

    def _touch(self, target: Path, prefix: str, days: list[date]) -> None:
        for d in days:
            (target / f"{prefix}-{d.strftime('%Y%m%d')}.zip").write_bytes(b"old")

    def test_prune_keeps_today_and_latest(self):
        """保留份数到上限时只删最旧的：今天的包与最近一份绝不能被 prune 掉。"""
        target = self._target()
        start = date(2026, 1, 1)
        old_days = [start + timedelta(days=i) for i in range(20)]
        self._touch(target, "RTC", old_days)

        written, _, errors = archive.backup_now([target], 14, "2026-01-25")
        self.assertEqual(errors, [])
        self.assertEqual(len(written), 1)

        names = sorted(p.name for p in target.glob("RTC-*.zip"))
        self.assertEqual(len(names), 14, f"应只留 14 份：{names}")
        self.assertIn("RTC-20260125.zip", names, "今天的冷备被删了")
        self.assertIn("RTC-20260120.zip", names, "最近一份旧包被删了")
        self.assertNotIn("RTC-20260101.zip", names, "最旧的包没被滚动删除")

    def test_prune_never_follows_string_order_across_prefixes(self):
        """改过 zipPrefix 后盘里有两组前缀；按字符串排序会删掉比它新的包。"""
        target = self._target()
        (self.ws / "rules" / "backup.json").write_text(
            json.dumps({"targets": [], "keep": 3, "zipPrefix": "Hermes"}), encoding="utf-8"
        )
        self._touch(target, "RTC", [date(2025, 12, d) for d in (1, 2, 3)])
        self._touch(target, "Hermes", [date(2026, 1, d) for d in (1, 2, 3, 4, 5)])

        written, _, errors = archive.backup_now([target], 3, "2026-01-06")
        self.assertEqual(errors, [])
        self.assertEqual(len(written), 1)

        names = sorted(p.name for p in target.glob("*.zip"))
        self.assertEqual(names, ["Hermes-20260104.zip", "Hermes-20260105.zip", "Hermes-20260106.zip"], names)
        self.assertTrue((target / "Hermes-20260106.zip").is_file(), "今天的包必须留下")

    def test_archive_includes_l2_truth_and_audit(self):
        """L2 的 .ics / history.db / tasks.db / rtc.db（含审计表）必须进同一个 zip。

        实机缺口：备份白名单停在旧账本，calendar/ 与 L2 数据一直没被收走；
        本用例把「哪些是真相」钉死在回归里，避免下次再漏。
        """
        calendar = self.ws / "calendar"
        calendar.mkdir()
        (calendar / "2026.ics").write_bytes(b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n")
        db_events_file(self.ws, "audit_events").write_text(
            '{"action":"plan","target":"-"}\n', encoding="utf-8"
        )

        history = self.ws / "state" / "history.db"
        con = sqlite3.connect(history)
        self.addCleanup(con.close)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA wal_autocheckpoint=0")
        con.execute("CREATE TABLE probe (value TEXT)")
        con.execute("INSERT INTO probe VALUES ('wal-only')")
        con.commit()
        self.assertTrue(Path(str(history) + "-wal").exists(), "测试前提：WAL 里必须还有未 checkpoint 的数据")

        tasks = self.ws / "state" / "tasks.db"
        tcon = sqlite3.connect(tasks)
        self.addCleanup(tcon.close)
        tcon.execute("PRAGMA journal_mode=WAL")
        tcon.execute("PRAGMA wal_autocheckpoint=0")
        tcon.execute(
            """CREATE TABLE tasks (
                 id TEXT PRIMARY KEY, title TEXT NOT NULL, due_date TEXT,
                 start_time TEXT, end_time TEXT, category TEXT NOT NULL DEFAULT '',
                 status TEXT NOT NULL CHECK (status IN ('open','done','skipped')),
                 done_ts TEXT, source TEXT NOT NULL DEFAULT 'tasks.md',
                 created_ts TEXT NOT NULL, updated_ts TEXT NOT NULL)"""
        )
        tcon.execute(
            "INSERT INTO tasks (id,title,status,source,created_ts,updated_ts) VALUES (?,?,?,?,?,?)",
            (
                "td-wal-only",
                "WAL 里的任务",
                "open",
                "tasks.md",
                "2026-12-05T00:00:00+08:00",
                "2026-12-05T00:00:00+08:00",
            ),
        )
        tcon.commit()
        self.assertTrue(
            Path(str(tasks) + "-wal").exists(), "测试前提：tasks.db WAL 里必须还有未 checkpoint 的数据"
        )

        target = Path(tempfile.mkdtemp(prefix="rtc-bk-"))
        self.addCleanup(shutil.rmtree, target, True)
        written, existing, errors = archive.backup_now([target], 30, "2026-12-05")
        self.assertEqual(errors, [])
        self.assertEqual(len(written), 1)
        self.assertEqual(existing, [])

        with zipfile.ZipFile(written[0]) as z:
            names = set(z.namelist())
            for rel in (
                "calendar/2026.ics",
                "state/history.db",
                "state/tasks.db",
                "state/rtc.db",
            ):
                self.assertIn(rel, names, f"{rel} 不在备份里")
            (target / "rtc.snapshot.db").write_bytes(z.read("state/rtc.db"))
            rcon = sqlite3.connect(target / "rtc.snapshot.db")
            self.assertEqual(rcon.execute("SELECT count(*) FROM audit_events").fetchone()[0], 1)
            rcon.close()
            snapshot = target / "history.snapshot.db"
            snapshot.write_bytes(z.read("state/history.db"))
            tsnapshot = target / "tasks.snapshot.db"
            tsnapshot.write_bytes(z.read("state/tasks.db"))

        # 不是只把主文件塞进去：WAL 里那条也要在快照里读得到。
        restored = sqlite3.connect(snapshot)
        try:
            value = restored.execute("SELECT value FROM probe").fetchone()[0]
        finally:
            restored.close()
        self.assertEqual(value, "wal-only")
        trestored = sqlite3.connect(tsnapshot)
        try:
            tid = trestored.execute("SELECT id FROM tasks WHERE title = 'WAL 里的任务'").fetchone()[0]
        finally:
            trestored.close()
        self.assertEqual(tid, "td-wal-only")

    def test_rtc_db_snapshot_failure_aborts_zip_and_cleans_tmp(self):
        """#368：唯一真相 rtc.db 快照失败禁止裸复制降级，须报错并清掉半成品 zip。"""
        from unittest import mock

        import rtc_db as state_db

        (self.ws / "rules" / "routines.json").write_text('{"version":1}\n', encoding="utf-8")
        con = state_db.prepare_write(self.ws)
        con.close()
        target = Path(tempfile.mkdtemp(prefix="rtc-bk-strict-"))
        self.addCleanup(shutil.rmtree, target, True)
        real_snapshot = archive._snapshot_sqlite

        def broken(src: Path, dst: Path) -> None:
            if src.name == "rtc.db":
                raise sqlite3.OperationalError("database is locked")
            real_snapshot(src, dst)

        with mock.patch.object(archive, "_snapshot_sqlite", broken):
            written, existing, errors = archive.backup_now([target], 30, "2026-12-05")
        self.assertEqual(written, [])
        self.assertEqual(existing, [])
        self.assertTrue(errors)
        self.assertIn("rtc.db", errors[0])
        self.assertEqual(list(target.glob("*.zip")), [], "失败不得产出冷备 zip")
        self.assertEqual(list(target.glob("*.tmp")), [], "半成品 zip 必须删除")

    def test_derived_db_fallback_warns_and_keeps_zip(self):
        """#368：派生库仍可降级裸复制，但必须在告警里明示，不可静默。"""
        (self.ws / "rules" / "routines.json").write_text('{"version":1}\n', encoding="utf-8")
        (self.ws / "state" / "history.db").write_bytes(b"not a sqlite database")
        target = Path(tempfile.mkdtemp(prefix="rtc-bk-derived-"))
        self.addCleanup(shutil.rmtree, target, True)

        with archive.archive_members() as members:
            warnings = archive.snapshot_warnings()
        self.assertTrue(any("history.db" in w and "裸文件复制" in w for w in warnings), warnings)
        self.assertTrue(any(rel == "state/history.db" for _, rel in members))
        written, _, errors = archive.backup_now([target], 30, "2026-12-05")
        self.assertEqual(len(written), 1)
        self.assertTrue(any("history.db" in e for e in errors))

    def test_git_unavailable_does_not_suppress_zip_cold_backup(self):
        """#369：git 不可用须记失败而非成功，当天与后续 zip 冷备不得被跳过。"""
        from datetime import datetime
        from unittest import mock

        target = Path(tempfile.mkdtemp(prefix="rtc-bk-gitfail-"))
        self.addCleanup(shutil.rmtree, target, True)
        (self.ws / "rules" / "routines.json").write_text('{"version":1}\n', encoding="utf-8")
        self.write_cfg(
            {
                "targets": [str(target)],
                "keep": 30,
                "zipEveryDays": 1,
                "git": {"dir": str(self.ws / "gitvault"), "remotes": []},
            }
        )
        now = datetime(2026, 12, 5, 8, 0, 0)
        with mock.patch.object(archive, "_git", return_value=(127, "git 不可用")):
            did_git, git_errors = archive.git_archive(now)
            self.assertFalse(did_git, "git 尝试失败不能返回成功")
            self.assertTrue(git_errors)
            lines = archive.daily_backup(now)
        self.assertTrue(any("git" in x for x in lines), lines)
        zip_path = target / "RTC-20261205.zip"
        self.assertTrue(zip_path.is_file(), "git 不可用时当天 zip 冷备必须照常产出")
        mark = json.loads((self.ws / "state" / ".backup-last.json").read_text(encoding="utf-8"))
        self.assertFalse(mark["git"])
        self.assertEqual(mark["zip"], "written")

        zip_path.unlink()  # 目标盘当天包丢失，同一天再次调用仍须补打
        with mock.patch.object(archive, "_git", return_value=(127, "git 不可用")):
            archive.daily_backup(now)
        self.assertTrue(zip_path.is_file(), "git 失败记录不得让当天后续调用提前返回")


if __name__ == "__main__":
    unittest.main()
