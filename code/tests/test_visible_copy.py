#!/usr/bin/env python3
"""用户可见文案与实现之间的**关系**断言。

文案写错不会让门禁变红，除非有人把断言钉在关系上，而不是抄一遍整句字面量：

- 提示里点名的子命令，必须真的存在于子命令注册表；
- 文案里点的文件名，必须等于运行时真正读写的那一份。

两条关系都不写字面量：子命令集合从 ``--help`` 的注册表渲染结果里取，文件名从
运行时路径常量取。文案与实现分叉时，这里会以「文案与实现不一致」报红。

运行：
    python code/tests/test_visible_copy.py
"""

from __future__ import annotations

import contextlib
import io
import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_brief as brief  # noqa: E402
import rtc_core as core  # noqa: E402
from test_rtc import RtcCase, base_routine  # noqa: E402

# 提示里的命令面写法：「python rtc.py <子命令> ...」
_HINT_CMD = re.compile(r"rtc\.py\s+([a-z][a-z0-9-]*)")
_NOW = "2026-11-10T06:00:00+08:00"


def registered_subcommands() -> set[str]:
    """从 argparse 的注册表取子命令集合：跑一次 ``--help``，读 usage 里的花括号集合。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.suppress(SystemExit):
        core.main(["--help"])
    usage = buf.getvalue()
    match = re.search(r"\{([a-z0-9,-]+)\}", usage)
    if match is None:
        raise AssertionError(f"--help 里找不到子命令集合：{usage[:200]}")
    return set(match.group(1).split(","))


def routine_rel_path() -> str:
    """时刻表的相对路径，取自运行时路径常量（不抄文件名）。"""
    return core.ROUTINE.relative_to(core.WORKSPACE).as_posix()


class BackupHintCase(RtcCase):
    """清单里的备份兜底提示点名的手动命令，必须是真能跑的子命令。"""

    def test_hint_names_a_registered_subcommand(self):
        line = brief._backup_line(None)
        named = _HINT_CMD.findall(line)
        self.assertTrue(named, f"备份提示里没写出子命令：{line}")
        self.assertIn(
            named[0],
            registered_subcommands(),
            f"文案与实现不一致：提示叫人跑 `{named[0]}`，但注册表里没有这个子命令（原文：{line.strip()}）",
        )


class PlanRoutineHintCase(RtcCase):
    """时刻表只剩一次性提醒时，plan 的提示必须指向运行时真正读写的那份时刻表。"""

    def test_hint_names_the_real_routine_file(self):
        routine = base_routine()
        routine["alarmWindows"] = []
        self.write_routine(routine)

        rc, _, err = self.cli("plan", now=_NOW)
        self.assertEqual(rc, 0, err)
        line = next((x for x in err.splitlines() if "改时刻表见" in x), "")
        self.assertTrue(line, f"plan 没给出改时刻表的提示：{err}")
        self.assertIn(
            routine_rel_path(),
            line,
            f"文案与实现不一致：提示点的不是运行时读写的那份时刻表（原文：{line.strip()}）",
        )


class StatusRoutineHintCase(RtcCase):
    """`status` 里同一句提示，同样必须指向运行时真正读写的那份时刻表。"""

    def test_hint_names_the_real_routine_file(self):
        # 先把当天的账本排出来，再把时刻表里的日常窗口删空：账本在、日常窗口没了，
        # 正是这句提示要提醒的状态。
        self.write_routine(base_routine())
        rc, _, err = self.cli("plan", now=_NOW)
        self.assertEqual(rc, 0, err)
        emptied = base_routine()
        emptied["alarmWindows"] = []
        self.write_routine(emptied)

        rc, out, err = self.cli("status", now=_NOW)
        self.assertEqual(rc, 0, err)
        line = next((x for x in out.splitlines() if "改时刻表见" in x), "")
        self.assertTrue(line, f"status 没给出改时刻表的提示：{out}")
        self.assertIn(
            routine_rel_path(),
            line,
            f"文案与实现不一致：提示点的不是运行时读写的那份时刻表（原文：{line.strip()}）",
        )


if __name__ == "__main__":
    unittest.main()
