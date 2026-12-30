#!/usr/bin/env python3
"""部署/安装器安全修复回归（H4 / M8 / M9，对应 #343 / #353 / #354）。

覆盖：
- ``_write_text`` 不跟随预置符号链接、临时文件名不可预测、异常时清理临时文件；
- ``install_skills`` 拒绝写入最终路径符号链接；
- 开机钩子模板按 PowerShell / schtasks / systemd 上下文转义路径中的引号；
- systemd unit 含非 root ``User=``、``NoNewPrivileges``、``ProtectSystem``、``ReadWritePaths``
  与带引号的 ``ExecStart``，且拒绝 root 运行用户。
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
import install  # noqa: E402


def _can_symlink() -> bool:
    base = Path(tempfile.mkdtemp(prefix="rtc-sym-probe-"))
    try:
        os.symlink(base / "target", base / "link")
        return True
    except OSError:
        return False
    finally:
        shutil.rmtree(base, ignore_errors=True)


CAN_SYMLINK = _can_symlink()


class TestWriteTextNoSymlink(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="rtc-sec-write-"))
        self.addCleanup(shutil.rmtree, self.base, True)

    @unittest.skipUnless(CAN_SYMLINK, "当前平台/权限无法创建符号链接")
    def test_preexisting_tmp_symlink_is_not_followed(self):
        """M8：预置 <file>.tmp -> victim 时，victim 内容不变且目标文件正确落盘。"""
        target = self.base / "state" / "installed.json"
        target.parent.mkdir(parents=True)
        victim = self.base / "victim.txt"
        victim.write_text("DO NOT TOUCH", encoding="utf-8")
        os.symlink(victim, target.with_name(target.name + ".tmp"))

        install._write_text(target, '{"ok": true}\n')

        self.assertEqual(victim.read_text(encoding="utf-8"), "DO NOT TOUCH")
        self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}\n')
        self.assertFalse(target.is_symlink())

    @unittest.skipUnless(CAN_SYMLINK, "当前平台/权限无法创建符号链接")
    def test_install_skills_does_not_follow_dst_symlink(self):
        """M8/#378：技能目标本身是符号链接时直接拒绝，绝不写穿到链接指向的文件。"""
        repo = self.base / "repo"
        src = repo / "skills" / "alarm-clock" / "SKILL.md"
        src.parent.mkdir(parents=True)
        src.write_text("ORIGINAL SKILL", encoding="utf-8")
        victim = self.base / "victim-skill.md"
        victim.write_text("ORIGINAL", encoding="utf-8")
        skills_dir = self.base / "skills"
        dst = skills_dir / "rtc" / "alarm-clock" / "SKILL.md"
        dst.parent.mkdir(parents=True)
        os.symlink(victim, dst)

        with (
            mock.patch.object(install, "substitute_skill", return_value="NEW SKILL"),
            self.assertRaises(install.InstallPathError),
        ):
            install.install_skills(repo, skills_dir, self.base / "scripts", self.base / "ws", False)

        self.assertEqual(victim.read_text(encoding="utf-8"), "ORIGINAL")
        self.assertTrue(dst.is_symlink())

    def test_existing_fixed_tmp_file_is_preserved(self):
        """M8：即使目录里已存在旧的固定 <name>.tmp，也不会被覆盖或复用。"""
        target = self.base / "c.txt"
        stale = target.with_name(target.name + ".tmp")
        stale.write_text("OLD TMP", encoding="utf-8")
        install._write_text(target, "NEW")
        self.assertEqual(stale.read_text(encoding="utf-8"), "OLD TMP")
        self.assertEqual(target.read_text(encoding="utf-8"), "NEW")

    def test_tmp_name_is_random_and_not_fixed(self):
        """M8：临时名含随机部分，不是固定 <name>.tmp。"""
        target = self.base / "a.txt"
        seen: list[str] = []
        real_mkstemp = install.tempfile.mkstemp

        def spy(*args, **kwargs):
            seen.append(kwargs.get("prefix", args[0] if args else ""))
            return real_mkstemp(*args, **kwargs)

        with mock.patch.object(install.tempfile, "mkstemp", side_effect=spy):
            install._write_text(target, "hello")
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].startswith("a."), seen[0])
        self.assertNotEqual(seen[0], "a.txt")
        self.assertEqual(target.read_text(encoding="utf-8"), "hello")

    def test_tmp_is_cleaned_on_write_failure(self):
        """写入异常时清理临时文件，不留 .tmp 残留。"""
        target = self.base / "b.txt"
        with (
            mock.patch.object(install.os, "replace", side_effect=OSError("boom")),
            self.assertRaises(OSError),
        ):
            install._write_text(target, "hello")
        self.assertEqual(list(self.base.glob("*.tmp")), [])


class TestBootHookEscaping(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="rtc-sec-hook-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.code = self.base / "scripts"
        self.ws = self.base / "ws"

    def test_powershell_single_quote_escaped(self):
        """M9：PowerShell 单引号模板中的 ' 必须加倍，不产生额外命令。"""
        ws = self.base / "it's a workspace"
        out = install.substitute_boot_hook("$Workspace = '{{WORKSPACE_DIR}}'", self.code, ws, "rtcuser")
        self.assertEqual(out, "$Workspace = '" + str(ws).replace("'", "''") + "'")
        self.assertEqual(out.count("''"), 1)

    def test_schtasks_rejects_quote_and_percent(self):
        """M9：schtasks /TR 内层引号中的 \" 与 % 无法安全转义，直接拒绝。"""
        tpl = 'schtasks /Create /TR "pwsh -File \\"{{WORKSPACE_DIR}}\\hooks\\rtc-boot-wake.ps1\\""'
        out = install.substitute_boot_hook(tpl, self.code, self.ws, "rtcuser")
        self.assertIn(str(self.ws), out)
        for bad in (self.base / 'a"b', self.base / "a%TEMP%b"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                install.substitute_boot_hook(tpl, self.code, bad, "rtcuser")

    def test_systemd_quoted_paths_and_run_user(self):
        """H4 + M9：systemd 模板路径加引号并转义，User= 填非 root 用户。"""
        tpl = (REPO / "platform" / "boot-wake.service.tmpl").read_text(encoding="utf-8")
        out = install.substitute_boot_hook(tpl, self.code, self.ws, "rtcuser")
        self.assertIn("User=rtcuser", out)
        self.assertIn(f'WorkingDirectory="{self.ws}"', out)
        self.assertIn(f'"{self.code / "rtc.py"}"', out)
        self.assertIn(f'"{self.code / "rtc_wake.py"}"', out)
        self.assertEqual(install.remaining_placeholders(out), [])
        for directive in ("NoNewPrivileges=true", "ProtectSystem=strict", "ReadWritePaths="):
            self.assertIn(directive, out)

    def test_systemd_escapes_quotes_in_path(self):
        """M9：路径含引号时 systemd 双引号字符串被正确转义。"""
        ws = self.base / 'ws"x'
        out = install.substitute_boot_hook('WorkingDirectory="{{WORKSPACE_DIR}}"', self.code, ws, "rtcuser")
        self.assertEqual(out, 'WorkingDirectory="' + str(ws).replace('"', '\\"') + '"')

    def test_boot_hook_template_has_user_and_sandbox(self):
        """H4：模板本身含 User= 与非特权沙箱指令，ExecStart 路径带引号。"""
        tpl = (REPO / "platform" / "boot-wake.service.tmpl").read_text(encoding="utf-8")
        self.assertIn("User={{RTC_RUN_USER}}", tpl)
        self.assertIn("NoNewPrivileges=true", tpl)
        self.assertIn("ProtectSystem=strict", tpl)
        self.assertIn('ReadWritePaths="{{WORKSPACE_DIR}}"', tpl)
        self.assertIn('ExecStart=python3 "{{CODE_DIR}}/rtc.py"', tpl)
        self.assertIn('ExecStart=python3 "{{CODE_DIR}}/rtc_wake.py"', tpl)

    def test_install_boot_hook_refuses_root_user(self):
        """H4：显式 root 运行用户时拒绝生成 systemd unit，避免提权。"""
        with mock.patch.object(install, "substitute_boot_hook", wraps=install.substitute_boot_hook) as sub:
            out = io.StringIO()
            with contextlib.redirect_stderr(out):
                generated = install.install_boot_hook(REPO, self.code, self.ws, False, run_user="root")
        self.assertNotIn("rtc-boot-wake.service", generated)
        self.assertIn("拒绝非法/root", out.getvalue())
        self.assertFalse((self.ws / "hooks" / "rtc-boot-wake.service").exists())
        self.assertIn("rtc-boot-wake.ps1", generated)
        self.assertEqual(sub.call_count, len(install.BOOT_HOOK_TEMPLATES))

    def test_valid_systemd_user_rejects_root(self):
        self.assertFalse(install._valid_systemd_user("root"))
        self.assertFalse(install._valid_systemd_user("0"))
        self.assertFalse(install._valid_systemd_user(""))
        self.assertTrue(install._valid_systemd_user("rtcuser"))
        self.assertTrue(install._valid_systemd_user("1000"))


if __name__ == "__main__":
    unittest.main()
