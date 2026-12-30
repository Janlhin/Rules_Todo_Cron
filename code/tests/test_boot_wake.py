#!/usr/bin/env python3
"""issue #104 回归：开机钩子生成物 + 重启唤醒素材命令。

覆盖：
- ``install.py --boot-hook`` 生成钩子生成物（顺序固定、占位符填死、无残留）；
- 健康运行 wake 静默；停摆后 wake 出素材；同一停摆幂等不重复喂；
- 真跑生成的 pwsh 钩子脚本（指向临时 workspace），记录退出码与输出。

运行：
    python -m unittest discover -s code/tests -p "test_boot_wake.py"
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from datetime import datetime
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "code"))

import rtc_wake as wake_mod  # noqa: E402
from test_rtc import RtcCase, base_routine  # noqa: E402

import install  # noqa: E402

RTC = REPO / "code" / "rtc.py"
WAKE = REPO / "code" / "rtc_wake.py"
ENV = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")
PWSH = shutil.which("pwsh") or shutil.which("powershell")


def _install(ws: Path, scripts: Path, skills: Path, *, boot_hook: bool) -> tuple[int, str]:
    args = Namespace(
        workspace=str(ws),
        harness_scripts_dir=str(scripts),
        harness_skills_dir=str(skills),
        code_src=None,
        tz_offset="+08:00",
        dry_run=False,
        setup_cron=False,
        no_ics=True,
        no_git=True,
        force=False,
        with_host=False,
        smoke=False,
        smoke_wait=1,
        skills_category="rtc",
        boot_hook=boot_hook,
    )
    out = io.StringIO()
    with mock.patch.object(install, "backup_targets_for", return_value=[]), contextlib.redirect_stdout(out):
        rc = install.run(args)
    return rc, out.getvalue()


def run_wake(ws: Path, now: str | None = None) -> tuple[int, str, str]:
    cmd = [sys.executable, str(WAKE), "--workspace", str(ws)]
    if now:
        cmd += ["--now", now]
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=ENV)
    return p.returncode, p.stdout, p.stderr


class TestWakeMaterial(RtcCase):
    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())

    def write_hb(self, attempt: str) -> None:
        (self.ws / "state" / "heartbeat.json").write_text(
            json.dumps({"attemptAt": attempt, "lastOkAt": attempt, "at": attempt}),
            encoding="utf-8",
        )

    def test_health_is_silent(self):
        self.cli("plan", now="2026-11-16T06:00:00+08:00")
        self.cli("due", now="2026-11-16T06:05:00+08:00")
        rc, out, err = run_wake(self.ws, now="2026-11-16T06:10:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "", "健康运行（心跳新鲜、账本当天）不该出唤醒素材")
        self.assertFalse((self.ws / "state" / ".wake-material.json").exists())

    def test_outage_emits_material_then_idempotent(self):
        self.cli("plan", now="2026-11-09T06:00:00+08:00")
        self.write_hb("2026-11-09T12:40:00+08:00")
        (self.ws / "errors.md").write_text(
            "# errors.md\n\n2026-11-09 12:30 闹钟没响 → 错过喝水 → 先查调度器\n",
            encoding="utf-8",
        )
        self.cli("tasks", "add", "--title", "补交昨天的复盘", "--due", "2026-11-11")

        rc, out, err = run_wake(self.ws, now="2026-11-11T09:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("闹钟没响", out, "素材要带 errors.md 待复盘条目")
        self.assertIn("补交昨天的复盘", out, "素材要带未完成主动汇报")
        self.assertIn("积压 missed", out)
        marker = json.loads((self.ws / "state" / ".wake-material.json").read_text(encoding="utf-8"))
        self.assertEqual(marker["identity"], "2026-11-09T12:40:00+08:00")

        rc, out2, err2 = run_wake(self.ws, now="2026-11-11T09:05:00+08:00")
        self.assertEqual(rc, 0, err2)
        self.assertEqual(out2.strip(), "", "同一停摆第二次不该重复出素材")

    def test_post_bootstrap_handoff_emits_once(self):
        self.cli("plan", now="2026-11-09T06:00:00+08:00")
        self.write_hb("2026-11-09T12:40:00+08:00")
        # 钩子第一步：确定性 bootstrap 修账本并记 recovery 事件（#103）
        rc, _, err = self.cli("due", "--bootstrap", now="2026-11-11T09:00:00+08:00")
        self.assertEqual(rc, 0, err)
        # 钩子第二步：wake 按同一 recovery 身份接出素材
        rc, out, err = run_wake(self.ws, now="2026-11-11T09:01:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("重启唤醒素材", out)
        rc, out2, _ = run_wake(self.ws, now="2026-11-11T09:02:00+08:00")
        self.assertEqual(out2.strip(), "", "bootstrap 接力路径同样只出一次")

    def test_ledger_reconciliation_lists_missed_and_missing(self):
        now = datetime.fromisoformat("2026-11-11T09:00:00+08:00")
        state = {
            "windows": [
                {"id": "w1", "label": "喝水", "state": "missed", "missedReason": "host_outage"},
                {"id": "w2", "label": "散步", "state": "pending"},
            ]
        }
        missed, missing = wake_mod._ledger_reconciliation(base_routine(), state, now)
        self.assertTrue(any("喝水" in m for m in missed), "积压 missed 要列出来")
        self.assertIn("wake", "\n".join(missing), "时刻表有、账本缺的窗口要列出来")

    def test_corrupt_marker_treated_as_empty(self):
        self.cli("plan", now="2026-11-09T06:00:00+08:00")
        self.write_hb("2026-11-09T12:40:00+08:00")
        (self.ws / "state" / ".wake-material.json").write_text("{not json", encoding="utf-8")
        rc, out, err = run_wake(self.ws, now="2026-11-11T09:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("重启唤醒素材", out, "损坏标记按空处理，不该把素材吞掉")


class TestBootHookArtifacts(RtcCase):
    def test_hook_generated_with_order_and_no_placeholders(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-i104-art-"))
        ws, scripts, skills = base / "ws", base / "scripts", base / "skills"
        rc, out = _install(ws, scripts, skills, boot_hook=True)
        self.assertEqual(rc, 0, out)

        ps1 = ws / "hooks" / "rtc-boot-wake.ps1"
        self.assertTrue(ps1.is_file(), "--boot-hook 应生成启动脚本")
        text = ps1.read_text(encoding="utf-8")
        bootstrap_idx = text.index("due --bootstrap")
        wake_idx = text.index("rtc_wake.py")
        self.assertLess(bootstrap_idx, wake_idx, "钩子必须先 bootstrap 后 wake")
        self.assertEqual(install.remaining_placeholders(text), [], "脚本里不该留路径占位符")

        schtasks = (ws / "hooks" / "rtc-boot-wake.schtasks.txt").read_text(encoding="utf-8")
        self.assertIn("rtc-boot-wake.ps1", schtasks)
        self.assertEqual(install.remaining_placeholders(schtasks), [])

        unit = (ws / "hooks" / "rtc-boot-wake.service").read_text(encoding="utf-8")
        self.assertIn("due --bootstrap", unit)
        self.assertIn("rtc_wake.py", unit)
        self.assertEqual(install.remaining_placeholders(unit), [])

    def test_without_flag_no_hook_dir(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-i104-noflag-"))
        ws, scripts, skills = base / "ws", base / "scripts", base / "skills"
        rc, _ = _install(ws, scripts, skills, boot_hook=False)
        self.assertEqual(rc, 0)
        self.assertFalse((ws / "hooks").exists(), "默认关：不开 --boot-hook 不该生成钩子目录")


@unittest.skipUnless(
    PWSH and sys.platform == "win32", "钩子脚本是 Windows 生成物，仅在本机 PowerShell 下真跑"
)
class TestHookScriptRealRun(RtcCase):
    def test_generated_hook_runs_against_temp_workspace(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-i104-e2e-"))
        ws, scripts, skills = base / "ws", base / "scripts", base / "skills"
        rc, out = _install(ws, scripts, skills, boot_hook=True)
        self.assertEqual(rc, 0, out)

        env = dict(ENV)
        # 钩子脚本里裸 `python` 按 PATH 解析；这里把同一份解释器排到最前，保证真跑通
        env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env["PATH"]
        for cmd in (
            [str(RTC), "--workspace", str(ws), "plan", "--now", "2026-11-16T06:00:00+08:00"],
            [str(RTC), "--workspace", str(ws), "due", "--now", "2026-11-16T06:05:00+08:00"],
        ):
            prep = subprocess.run(
                [sys.executable] + cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            self.assertEqual(prep.returncode, 0, f"{cmd}\n{(prep.stderr or '')[-400:]}")

        ps1 = ws / "hooks" / "rtc-boot-wake.ps1"
        proc = subprocess.run(
            ["pwsh", "-NoLogo", "-NoProfile", "-File", str(ps1)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        # 命令原文（脚本路径）+ 退出码 + 输出都留在本用例日志里
        self.assertEqual(
            proc.returncode, 0, f"钩子脚本退出非 0：\nstdout={proc.stdout}\nstderr={proc.stderr}"
        )
        hb = json.loads((ws / "state" / "heartbeat.json").read_text(encoding="utf-8"))
        self.assertIn("attemptAt", hb, "bootstrap 真的跑过才会刷新心跳")


class TestBootHookPathEscaping(unittest.TestCase):
    """#354 / #19：开机钩子路径按目标语言转义，含引号/空格也不破坏语法或注入。"""

    def test_escapers_quote_for_each_target_language(self):
        tricky = Path('/tmp/O\'Brien "quoted" dir')
        ps = install.substitute_skill(
            "$Workspace = '{{WORKSPACE_DIR}}'",
            tricky,
            tricky,
            escape=install._escape_ps_single_quote,
        )
        self.assertIn("O''Brien", ps, "PowerShell 单引号应翻倍")
        self.assertIn("$Workspace = '", ps)

        unit = install.substitute_skill(
            'WorkingDirectory="{{WORKSPACE_DIR}}"\nExecStart=python3 "{{CODE_DIR}}/rtc.py"',
            tricky,
            tricky,
            escape=install._escape_systemd_value,
        )
        self.assertIn('\\"quoted\\"', unit, "systemd 双引号值应转义内部引号")
        self.assertIn('WorkingDirectory="', unit)

        schtasks = install.substitute_skill(
            '/TR "pwsh -File \\"{{WORKSPACE_DIR}}\\hooks\\rtc-boot-wake.ps1\\""',
            tricky,
            tricky,
            escape=install._escape_schtasks_arg,
        )
        self.assertIn('\\\\\\"', schtasks, "schtasks /TR 内引号需按两层命令行规则转义")

    def test_generated_hooks_with_quote_and_space_in_workspace(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-i354-")) / "O'Brien ws"
        ws, scripts, skills = base / "ws", base / "scripts", base / "skills"
        with mock.patch.object(install, "backup_targets_for", return_value=[]):
            rc, out = _install(ws, scripts, skills, boot_hook=True)
        self.assertEqual(rc, 0, out)

        ps1 = (ws / "hooks" / "rtc-boot-wake.ps1").read_text(encoding="utf-8")
        self.assertIn("O''Brien ws", ps1, "PowerShell 单引号未转义会导致语法错误/命令注入")
        self.assertNotIn(f"'{ws}'", ps1)
        self.assertIn("$env:RTC_WORKSPACE", ps1, "支持环境变量覆盖路径")
        self.assertIn("$env:RTC_CODE_DIR", ps1)
        self.assertEqual(install.remaining_placeholders(ps1), [])

        unit = (ws / "hooks" / "rtc-boot-wake.service").read_text(encoding="utf-8")
        esc_ws = install._escape_systemd_value(str(ws))
        esc_scripts = install._escape_systemd_value(str(scripts))
        self.assertIn(f'WorkingDirectory="{esc_ws}"', unit, "含空格的 systemd 路径必须加引号")
        sep = "\\" if os.sep == "\\" else "/"
        self.assertIn(f'"{esc_scripts}{sep}rtc.py"', unit, "ExecStart 可执行路径必须加引号")
        self.assertEqual(install.remaining_placeholders(unit), [])

        schtasks = (ws / "hooks" / "rtc-boot-wake.schtasks.txt").read_text(encoding="utf-8")
        self.assertIn("rtc-boot-wake.ps1", schtasks)
        self.assertEqual(install.remaining_placeholders(schtasks), [])


if __name__ == "__main__":
    unittest.main()
