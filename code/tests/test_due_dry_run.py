#!/usr/bin/env python3
"""#170 回归：``due --dry-run`` 完整跑判定，但真实工作区一个字节都不落盘。

覆盖两条分支：

- 开火命中：推演本应把窗口置 ringing / fireCount+1，真实账本保持 pending；
- 过期未确认：推演本应记 missed / window_expired，真实账本不写 missedReason、rev 不动。

断言用 SHA256 前后比对整份工作区，不只看「没抛异常」。

运行：
    python code/tests/test_due_dry_run.py
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_core as core  # noqa: E402
from test_rtc import ENV, RTC, RtcCase, base_routine, db_ledger_file  # noqa: E402


def _snapshot(ws: Path) -> dict[str, str | None]:
    """工作区每个文件的相对路径 → SHA256；目录不存在时返回空表。"""
    snap: dict[str, str | None] = {}
    if not ws.exists():
        return snap
    for p in sorted(ws.rglob("*")):
        if p.is_file():
            snap[str(p.relative_to(ws))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return snap


def _changed(before: dict[str, str | None], after: dict[str, str | None]) -> list[str]:
    names = set(before) | set(after)
    return sorted(n for n in names if before.get(n) != after.get(n))


class TestDueDryRun(RtcCase):
    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "wake",
                "label": "起床",
                "start": "07:00",
                "end": "07:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["起了"],
            }
        ]
        self.write_routine(r)
        # 先 plan 出今天账本：这是真实写入一次，作为 dry-run 的推演基线。
        rc, _, err = self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.assertEqual(rc, 0, err)

    def test_dry_run_fire_writes_nothing(self):
        before = _snapshot(self.ws)
        rc, out, err = self.cli("due", "--dry-run", now="2026-11-10T07:05:00+08:00")
        self.assertEqual(rc, 0, err)
        after = _snapshot(self.ws)
        self.assertEqual(_changed(before, after), [], f"dry-run 改了真实文件：{_changed(before, after)}")

        # 推演结论仍要从 stdout 说出来：本来会响哪条、本来会写什么。
        self.assertIn("起床", out)
        self.assertIn("[dry-run]", out)
        self.assertIn("本来会开火", out)

        # 真实账本没被推演改掉：仍是 pending、fireCount 0、rev 不动。
        w = self.window("wake")
        self.assertEqual(w["state"], "pending")
        self.assertEqual(w["fireCount"], 0)
        self.assertIsNone(w.get("missedReason"))
        self.assertEqual(self.state()["rev"], 1)

    def test_dry_run_expired_writes_nothing(self):
        before = _snapshot(self.ws)
        rc, out, err = self.cli("due", "--dry-run", now="2026-11-10T08:00:00+08:00")
        self.assertEqual(rc, 0, err)
        after = _snapshot(self.ws)
        self.assertEqual(_changed(before, after), [], f"dry-run 改了真实文件：{_changed(before, after)}")

        self.assertIn("never_fired", out)
        w = self.window("wake")
        self.assertEqual(w["state"], "pending")
        self.assertIsNone(w.get("missedReason"))
        self.assertEqual(self.state()["rev"], 1)

    def test_real_due_still_writes(self):
        # 对照：不带 --dry-run 的 due 仍是可写路径（cron 与回溯需要），语义不变。
        rc, out, err = self.cli("due", now="2026-11-10T07:05:00+08:00")
        self.assertEqual(rc, 0, err)
        w = self.window("wake")
        self.assertIn(w["state"], {"ringing", "delivered"})
        self.assertEqual(w["fireCount"], 1)
        self.assertEqual(self.state()["rev"], 2)

    def _seed_heavy_history(self) -> Path:
        """铺一份「判定不读、但真实工作区里很占地方」的历史，返回程序底稿路径。"""
        old = self.ws / "archive" / "2026-01-01"
        old.mkdir(parents=True)
        (old / "alarms.snapshot.json").write_text("{}", encoding="utf-8")
        (old / "tasks.md").write_text("# 旧归档", encoding="utf-8")
        backups = self.ws / "state" / "backups"
        backups.mkdir(parents=True, exist_ok=True)
        (backups / "tasks.2026-01-01.md").write_text("# 底稿", encoding="utf-8")
        (backups / "routines.corrupt-20260101-000000.json").write_text("{", encoding="utf-8")
        (backups / "routines.handedit-20260101-000000.json").write_text("{}", encoding="utf-8")
        # 自愈要读的那份底稿：内容与当前时刻表一致，模拟 plan 封存后的状态。
        keep = backups / "routines.program-last.json"
        keep.write_text((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"), encoding="utf-8")
        (self.ws / ".git").mkdir()
        (self.ws / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        cache = self.ws / "rules" / "__pycache__"
        cache.mkdir()
        (cache / "rtc_core.cpython-313.pyc").write_bytes(b"\x00")
        (self.ws / "rules" / "stray.pyc").write_bytes(b"\x00")
        return keep

    def test_shadow_skips_archive_git_and_caches(self):
        keep = self._seed_heavy_history()
        before = _snapshot(self.ws)
        core.set_workspace(self.ws)
        shadow = core._dry_run_shadow()
        try:
            self.assertFalse((shadow / "archive").exists(), "archive/ 不该进影子副本")
            self.assertFalse((shadow / ".git").exists(), ".git/ 不该进影子副本")
            self.assertEqual(list(shadow.rglob("__pycache__")), [], "__pycache__ 不该进影子副本")
            self.assertEqual(list(shadow.rglob("*.pyc")), [], "*.pyc 不该进影子副本")
            kept_dir = shadow / "state" / "backups"
            self.assertEqual(
                sorted(p.name for p in kept_dir.iterdir()),
                ["routines.program-last.json"],
                "state/backups 只该留下时刻表自愈要读的那份底稿",
            )
            self.assertEqual(
                (kept_dir / keep.name).read_text(encoding="utf-8"),
                keep.read_text(encoding="utf-8"),
                "底稿内容要原样搬进副本",
            )
            self.assertEqual(
                (shadow / "rules" / "routines.json").read_text(encoding="utf-8"),
                (self.ws / "rules" / "routines.json").read_text(encoding="utf-8"),
                "判定输入（时刻表）必须原样搬进副本",
            )
            self.assertTrue(db_ledger_file(shadow).is_file(), "账本必须原样搬进副本")
        finally:
            shutil.rmtree(shadow, ignore_errors=True)
        self.assertEqual(_changed(before, _snapshot(self.ws)), [], "造影子副本不该改真实工作区")

    def test_shadow_keeps_self_heal_backup(self):
        # 时刻表被写坏时 dry-run 仍要在副本里自愈：证明那份底稿是判定输入，不能一起排掉。
        keep = self._seed_heavy_history()
        corrupt = self.ws / "rules" / "routines.json"
        corrupt.write_text("{ 坏掉的时刻表", encoding="utf-8")
        before = _snapshot(self.ws)
        rc, out, err = self.cli("due", "--dry-run", now="2026-11-10T07:05:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("从程序底稿自动恢复", out + err)
        self.assertIn("[dry-run]", out)
        self.assertEqual(
            corrupt.read_text(encoding="utf-8"), "{ 坏掉的时刻表", "真实坏文件不该被 dry-run 修掉"
        )
        self.assertEqual(_changed(before, _snapshot(self.ws)), [], "dry-run 不该写真实工作区")
        self.assertTrue(keep.is_file())


class PreviewIsolationCase(RtcCase):
    """预演的副作用不许带孩子出门：外部目标、临时目录、真实工作区都算。"""

    def test_preview_clears_external_backup_routes(self):
        # 备份配置只决定「写到工作区外面哪里」，不是判定输入；副本里必须是空的。
        self.write_routine(base_routine())
        cfg = self.ws / "rules" / "backup.json"
        cfg.write_text(
            json.dumps(
                {
                    "targets": ["synthetic-target"],
                    "cloud": "synthetic-cloud",
                    "nas": "synthetic-nas",
                    "git": {"dir": "synthetic-git"},
                    "remotes": [{"enabled": True}],
                }
            ),
            encoding="utf-8",
        )
        previous = core.WORKSPACE
        core.set_workspace(self.ws)
        shadow = core._dry_run_shadow()
        try:
            mirrored = shadow / "rules" / "backup.json"
            self.assertEqual(
                json.loads(mirrored.read_text(encoding="utf-8")), {}, "副本里的备份配置必须是空的"
            )
            self.assertIn("synthetic-target", cfg.read_text(encoding="utf-8"), "真实备份配置不该被预演改写")
        finally:
            shutil.rmtree(shadow, ignore_errors=True)
            core.set_workspace(previous)

    def test_shadow_removed_and_workspace_restored_on_all_exits(self):
        # 判定中途抛错也必须还原工作区、删掉影子目录，不能把进程留在副本上。
        self.write_routine(base_routine())
        previous = core.WORKSPACE
        seen: list[Path] = []

        def boom(args):
            seen.append(core.WORKSPACE)
            raise core.Validation("synthetic failure")

        core.set_workspace(self.ws)
        try:
            with patch.object(core, "_cmd_due", side_effect=boom), self.assertRaises(core.Validation):
                core.cmd_due(Namespace(dry_run=True))
            self.assertEqual(core.WORKSPACE, self.ws, "异常出口也必须还原真实工作区")
            self.assertEqual(len(seen), 1)
            self.assertFalse(seen[0].exists(), "影子目录必须随预演结束一起消失")
        finally:
            core.set_workspace(previous)

    def test_dry_run_leaves_no_new_files_in_workspace_or_temp(self):
        # 判据是差集：开工前给工作区与临时目录各拍一张快照，收工后逐文件比。
        self.write_routine(base_routine())
        rc, _, err = self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.assertEqual(rc, 0, err)

        sandbox = Path(tempfile.mkdtemp(prefix="rtc-tempdiff-"))
        self.addCleanup(shutil.rmtree, sandbox, ignore_errors=True)
        env = dict(ENV, TEMP=str(sandbox), TMP=str(sandbox), TMPDIR=str(sandbox))
        before_ws = _snapshot(self.ws)
        before_temp = _snapshot(sandbox)

        cmd = [
            sys.executable,
            str(RTC),
            "--workspace",
            str(self.ws),
            "due",
            "--dry-run",
            "--now",
            "2026-11-10T07:05:00+08:00",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[dry-run]", proc.stdout)

        left_in_ws = _changed(before_ws, _snapshot(self.ws))
        left_in_temp = _changed(before_temp, _snapshot(sandbox))
        self.assertEqual(left_in_ws, [], f"dry-run 在真实工作区留下了改动：{left_in_ws}")
        self.assertEqual(left_in_temp, [], f"dry-run 在临时目录留下了残留：{left_in_temp}")


if __name__ == "__main__":
    unittest.main()
