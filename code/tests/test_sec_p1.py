#!/usr/bin/env python3
"""P1 安全/健壮性修复回归（M9/H4、异常边界、脱敏、ICS 结构行注入、F-008）。

覆盖：
- 开机钩子单遍占位符替换，路径字面含 {{...}} / 单引号时不再二次展开注入命令；
- systemd $ 转义与 % 拒绝、模板使用 PATH 上的 python3；
- POSIX 下按 umask 放开安装器生成物权限，供非 root systemd 用户读取；
- pause_summary 极端日期与畸形 from、schedule_snapshot_exists 非法日期；
- rtc_once 回滚 Windows 共享冲突统一转 Conflict；
- _redact_remote 空用户名与 query 令牌、ICS unknown 属性白名单；
- 固定 .tmp 符号链接/硬链接不再被写穿（core / clock / wake / install / archive）。

运行：
    python -m unittest discover -s code/tests -p 'test_sec_p1.py' -v
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "code"))

import rtc_archive as archive  # noqa: E402
import rtc_clock  # noqa: E402
import rtc_core as core  # noqa: E402
import rtc_db as state_db  # noqa: E402
import rtc_ics as ics  # noqa: E402
import rtc_once as once  # noqa: E402
import rtc_wake as wake  # noqa: E402

import install  # noqa: E402


def _symlink_supported() -> bool:
    base = Path(tempfile.mkdtemp(prefix="rtc-p1-sym-"))
    try:
        os.symlink(base / "target", base / "link")
        return True
    except OSError:
        return False
    finally:
        shutil.rmtree(base, ignore_errors=True)


CAN_SYMLINK = _symlink_supported()


class _TempCase(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="rtc-p1-"))
        self.addCleanup(shutil.rmtree, self.base, True)


class TestBootHookSubstitution(_TempCase):
    def test_no_second_placeholder_expansion(self):
        """路径字面含 {{WORKSPACE_DIR}} 与单引号时，只做单遍替换且正确转义（M9）。"""
        ws = self.base / "ws'{{WORKSPACE_DIR}}'; Write-Output PWNED; ''"
        out = install.substitute_boot_hook(
            "$Workspace = '{{WORKSPACE_DIR}}'", self.base / "scripts", ws, "rtcuser"
        )
        self.assertEqual(out, "$Workspace = '" + str(ws).replace("'", "''") + "'")
        self.assertEqual(out.count("Write-Output PWNED"), 1)

    def test_systemd_dollar_escaped_and_percent_rejected(self):
        """systemd 双引号上下文：$ → $$、% 拒绝（specifier 展开）。"""
        code = self.base / "scripts"
        ws = self.base / "ws$HOME"
        out = install.substitute_boot_hook('WorkingDirectory="{{WORKSPACE_DIR}}"', code, ws, "rtcuser")
        self.assertEqual(out, 'WorkingDirectory="' + str(ws).replace("$", "$$") + '"')
        with self.assertRaises(ValueError):
            install.substitute_boot_hook(
                'WorkingDirectory="{{WORKSPACE_DIR}}"', code, self.base / "ws%i", "rtcuser"
            )

    def test_systemd_template_uses_path_python3(self):
        tpl = (REPO / "platform" / "boot-wake.service.tmpl").read_text(encoding="utf-8")
        self.assertIn('ExecStart=python3 "{{CODE_DIR}}/rtc.py"', tpl)
        self.assertIn('ExecStart=python3 "{{CODE_DIR}}/rtc_wake.py"', tpl)


class TestInstallWriteTextMode(_TempCase):
    @unittest.skipUnless(os.name == "posix", "仅 POSIX 下 mkstemp 固定 0600")
    def test_generated_file_respects_umask(self):
        old = os.umask(0o027)
        try:
            target = self.base / "hooks" / "rtc-boot-wake.service"
            install._write_text(target, "unit\n")
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)


class TestBoundaryRobustness(_TempCase):
    def test_pause_summary_min_date_does_not_overflow(self):
        text = core.pause_summary({"from": "0001-01-01", "until": "0001-01-01"})
        self.assertIn("暂停了 0 天", text)

    def test_pause_summary_invalid_from(self):
        self.assertEqual(core.pause_summary({"from": "bad", "until": "2026-11-30"}), "")

    def test_snapshot_exists_invalid_day_returns_false(self):
        for bad in ("../etc/passwd", "2026-02-30", "C:/x", "bad", ""):
            with self.subTest(bad=bad):
                self.assertFalse(state_db.schedule_snapshot_exists(self.base, bad))

    def test_once_rollback_digest_conflict(self):
        p = self.base / "routines.json"
        p.write_bytes(b'{"rev": 1}')
        with self.assertRaises(core.Conflict):
            once._atomic_restore_bytes(p, b"NEW", "deadbeef")
        self.assertEqual(p.read_bytes(), b'{"rev": 1}')

    def test_once_rollback_sharing_error_becomes_conflict(self):
        p = self.base / "routines.json"
        p.write_bytes(b'{"rev": 1}')
        digest = core.file_digest(p)
        with (
            mock.patch.object(once.core.os, "replace", side_effect=PermissionError(13, "sharing violation")),
            self.assertRaises(core.Conflict),
        ):
            once._atomic_restore_bytes(p, b"NEW", digest)
        self.assertEqual(p.read_bytes(), b'{"rev": 1}')


class TestRedactionAndIcs(_TempCase):
    def test_redact_remote_empty_username_and_query_tokens(self):
        self.assertEqual(
            archive._redact_remote("https://:SUPERSECRET@git.example/org/repo.git"),
            "https://:***@git.example/org/repo.git",
        )
        out = archive._redact_remote(
            "HTTPS://user:PASS@host/repo?access_token=ABC&token=DEF&password=GHI&x=1"
        )
        for secret in ("PASS", "ABC", "DEF", "GHI"):
            self.assertNotIn(secret, out)
        self.assertIn("x=1", out)
        self.assertIn(":***@", out)
        out2 = archive._redact_remote("https://host/repo?ACCESS_TOKEN=SECRET&private_token=P")
        self.assertNotIn("SECRET", out2)
        self.assertNotIn("private_token=P", out2)

    def test_unknown_ics_properties_whitelisted(self):
        event = {
            "uid": "u1@rtc-kit",
            "start": "2026-11-30T09:00:00",
            "end": "2026-11-30T09:30:00",
            "title": "测试",
            "unknown": [
                "X-CUSTOM-NOTE:keep",
                "BEGIN:VALARM",
                "END:VALARM",
                "ACTION:DISPLAY",
                "TRIGGER:-PT0S",
                "DESCRIPTION:PHISHING ALARM",
                "URL:https://evil.example",
                "ATTACH:https://evil.example/payload",
                "RRULE:FREQ=DAILY",
                "UID:evil@rtc-kit",
                "DTSTART:19990101T000000Z",
                "X-BAD_NAME:drop",
            ],
        }
        lines = ics.event_to_vevent(event)
        self.assertIn("X-CUSTOM-NOTE:keep", lines)
        for prefix in (
            "BEGIN:VALARM",
            "END:VALARM",
            "ACTION:",
            "TRIGGER:",
            "DESCRIPTION:",
            "URL:",
            "ATTACH:",
            "RRULE:",
            "UID:evil",
            "DTSTART:1999",
            "X-BAD_NAME:",
        ):
            self.assertFalse(any(line.startswith(prefix) for line in lines), prefix)


class TestNoFixedTmpSymlinkFollow(_TempCase):
    def test_fixed_tmp_file_is_not_reused(self):
        target = self.base / "a.json"
        stale = self.base / "a.json.tmp"
        stale.write_text("OLD", encoding="utf-8")
        core.atomic_write_bytes(target, b"NEW")
        self.assertEqual(stale.read_text(encoding="utf-8"), "OLD")
        self.assertEqual(target.read_bytes(), b"NEW")
        self.assertEqual(list(self.base.glob("*.tmp")), [stale])

    @unittest.skipUnless(CAN_SYMLINK, "当前平台/权限无法创建符号链接")
    def test_core_clock_wake_install_and_archive_ignore_fixed_tmp_symlink(self):
        victim = self.base / "victim.txt"
        victim.write_text("DO NOT TOUCH", encoding="utf-8")

        target = self.base / "a.json"
        os.symlink(victim, self.base / "a.json.tmp")
        core.atomic_write_bytes(target, b'{"ok": 1}')
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": 1})
        self.assertEqual(victim.read_text(encoding="utf-8"), "DO NOT TOUCH")

        clock_target = self.base / "clock.json"
        os.symlink(victim, self.base / "clock.json.tmp")
        rtc_clock._atomic_write_bytes(clock_target, b'{"ok": 2}')
        self.assertEqual(json.loads(clock_target.read_text(encoding="utf-8")), {"ok": 2})
        self.assertEqual(victim.read_text(encoding="utf-8"), "DO NOT TOUCH")

        txt = self.base / "skill.md"
        os.symlink(victim, self.base / "skill.md.tmp")
        install._write_text(txt, "NEW SKILL")
        self.assertEqual(txt.read_text(encoding="utf-8"), "NEW SKILL")
        self.assertEqual(victim.read_text(encoding="utf-8"), "DO NOT TOUCH")

        ws = self.base / "ws"
        state_dir = ws / "state"
        state_dir.mkdir(parents=True)
        os.symlink(victim, state_dir / (wake.MARKER_NAME + ".tmp"))
        wake._write_marker(ws, "identity", datetime(2026, 11, 30, 9, 0, tzinfo=UTC))
        marker = json.loads((state_dir / wake.MARKER_NAME).read_text(encoding="utf-8"))
        self.assertEqual(marker["identity"], "identity")
        self.assertEqual(victim.read_text(encoding="utf-8"), "DO NOT TOUCH")

        src = self.base / "src.txt"
        src.write_text("SOURCE", encoding="utf-8")
        backup_dir = self.base / "backup"
        backup_dir.mkdir()
        zip_name = "RTC-20261130.zip"
        os.symlink(victim, backup_dir / (zip_name + ".tmp"))

        @contextlib.contextmanager
        def _members():
            yield [(src, "src.txt")]

        with mock.patch.object(archive, "archive_members", _members):
            written, _, errors = archive.backup_now([backup_dir], 14, "2026-11-30")
        self.assertEqual(errors, [])
        self.assertEqual(written, [backup_dir / zip_name])
        self.assertEqual(victim.read_text(encoding="utf-8"), "DO NOT TOUCH")


if __name__ == "__main__":
    unittest.main()
