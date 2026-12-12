#!/usr/bin/env python3
"""git 可执行文件的定位（宿主 cron 的 PATH 常常不含 git）。

运行：
    python -m unittest test_git_resolution -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_archive as archive  # noqa: E402


class GitResolutionCase(unittest.TestCase):
    def test_path_hit_wins(self):
        with mock.patch.object(archive.shutil, "which", return_value="/fake/bin/git"):
            self.assertEqual(archive.git_exe(), "/fake/bin/git")

    def test_falls_back_to_known_absolute_path(self):
        """PATH 里没有 git 时，按常见安装路径兜底——这正是宿主 cron 的实况。"""
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "git.exe"
            fake.write_text("", encoding="utf-8")
            with (
                mock.patch.object(archive.shutil, "which", return_value=None),
                mock.patch.object(archive, "_GIT_CANDIDATES", (str(fake),)),
            ):
                self.assertEqual(archive.git_exe(), str(fake))

    def test_bare_name_when_nothing_found(self):
        with (
            mock.patch.object(archive.shutil, "which", return_value=None),
            mock.patch.object(archive, "_GIT_CANDIDATES", ()),
        ):
            self.assertEqual(archive.git_exe(), "git", "真没有就退回裸名，报错交给调用方")

    def test_git_probe_still_reports_127_when_missing(self):
        """完全找不到 git 时，_git 仍要返回非 0 且不抛栈。"""
        with (
            mock.patch.object(archive.shutil, "which", return_value=None),
            mock.patch.object(archive, "_GIT_CANDIDATES", ()),
            mock.patch.object(archive.subprocess, "run", side_effect=FileNotFoundError("git")),
        ):
            rc, msg = archive._git(["--version"], Path.cwd())
        self.assertEqual(rc, 127)
        self.assertIn("git 调用失败", msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
