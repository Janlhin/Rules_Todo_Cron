import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from test_rtc import RtcCase, base_routine, rtc  # noqa: E402


class TestInvalidNow(RtcCase):
    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())

    def test_invalid_now_commands(self):
        commands = [
            ["plan"],
            ["due"],
            ["simulate"],
            ["pause", "--days", "1"],
            ["resume"],
            ["ack", "--window", "wake"],
            ["check", "--window", "wake", "--item", "1"],
            ["postpone", "--window", "wake"],
            ["cancel", "--window", "wake"],
            ["complete", "--window", "wake"],
            ["create", "--title", "Synthetic", "--when", "明天九点"],
            ["edit", "--uid", "synthetic@rtc"],
            ["disable", "--window", "wake"],
            ["enable", "--window", "wake"],
            ["brief"],
        ]
        for cmd in commands:
            for bad in ["abc", "2026-13-99T99:99", "2026-12-05T09:00:00+99:00"]:
                with self.subTest(cmd=cmd[0], bad=bad):
                    rc, out, err = self.cli(*cmd, now=bad)
                    self.assertEqual(rc, 3, err)
                    self.assertEqual(out, "")
                    self.assertIn("校验失败", err)
                    self.assertNotIn("Traceback", err)

    def test_explicit_empty_now_is_rejected_without_writes(self):
        for command in [["plan"], ["resume"], ["enable", "--window", "wake"]]:
            for value in ["", " ", "\t"]:
                with self.subTest(command=command, value=value):
                    before = {
                        str(p.relative_to(self.ws)): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()
                    }
                    # Pass the empty argument directly: cli(now="") omits it.
                    rc, out, err = self.cli(*command, "--now", value)
                    self.assertEqual(rc, 3, err)
                    self.assertEqual(out, "")
                    self.assertIn("校验失败", err)
                    self.assertNotIn("Traceback", err)
                    after = {
                        str(p.relative_to(self.ws)): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()
                    }
                    self.assertEqual(before, after)

    def test_invalid_now_wrappers(self):
        repo = Path(__file__).resolve().parents[2]
        for name in ["rtc_plan.py", "rtc_wake.py"]:
            with self.subTest(script=name):
                result = subprocess.run(
                    [sys.executable, str(repo / "code" / name)],
                    env=dict(
                        os.environ,
                        RTC_TEST="1",
                        RTC_WORKSPACE=str(self.ws),
                        RTC_NOW="abc",
                        PYTHONIOENCODING="utf-8",
                    ),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                )
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("校验失败", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_invalid_rtc_now_report_wrapper(self):
        """rtc_report 与 plan / due 同口径：非法 RTC_NOW 退 3，且不抛栈（#181）。"""
        repo = Path(__file__).resolve().parents[2]
        for bad in ("abc", "2026-13-99T99:99", "2026-12-05T09:00:00+99:00"):
            with self.subTest(bad=bad):
                result = subprocess.run(
                    [sys.executable, str(repo / "code" / "rtc_report.py"), "--workspace", str(self.ws)],
                    env=dict(os.environ, RTC_NOW=bad, PYTHONIOENCODING="utf-8"),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                )
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("Traceback", result.stderr)
                self.assertIn("rtc_report:", result.stderr)

    def test_valid_parse_semantics(self):
        tz = timezone(timedelta(hours=8))
        for value in ["2026-12-05T09:00:00+08:00", "2026-12-05T09:00:00", "2026-12-05T01:00:00Z"]:
            with self.subTest(value=value):
                expected = datetime.fromisoformat(value)
                if expected.tzinfo is None:
                    expected = expected.replace(tzinfo=tz)
                self.assertEqual(rtc.parse_iso(value, tz).isoformat(), expected.isoformat())

    def test_write_commands_reject_fake_time_without_test_env(self):
        """生产环境：--now 只允许只读与预演；写命令带假时刻一律退 3 且不落盘。"""
        repo = Path(__file__).resolve().parents[2]
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        env.pop("RTC_TEST", None)
        now = "2026-12-05T06:00:00+08:00"
        write_commands = [
            ["plan"],
            ["ack", "--window", "wake"],
            ["postpone", "--window", "wake"],
            ["cancel", "--window", "wake"],
            ["complete", "--window", "wake"],
        ]
        for cmd in write_commands:
            with self.subTest(cmd=cmd[0]):
                before = {
                    str(p.relative_to(self.ws)): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()
                }
                result = subprocess.run(
                    [
                        sys.executable,
                        str(repo / "code" / "rtc.py"),
                        "--workspace",
                        str(self.ws),
                        *cmd,
                        "--now",
                        now,
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                )
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("拒绝使用伪造时间", result.stderr)
                after = {
                    str(p.relative_to(self.ws)): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()
                }
                self.assertEqual(before, after)

    def test_read_commands_allow_fake_time_without_test_env(self):
        """生产环境：只读查询带 --now 正常作答，不需要测试标记。"""
        repo = Path(__file__).resolve().parents[2]
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        env.pop("RTC_TEST", None)
        now = "2026-12-05T06:00:00+08:00"
        for cmd in (["now"], ["status"], ["simulate"]):
            with self.subTest(cmd=cmd[0]):
                result = subprocess.run(
                    [
                        sys.executable,
                        str(repo / "code" / "rtc.py"),
                        "--workspace",
                        str(self.ws),
                        *cmd,
                        "--now",
                        now,
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("拒绝使用伪造时间", result.stderr)

    def test_dry_run_allows_fake_time_without_test_env(self):
        """生产环境：due --dry-run 在影子副本预演，带 --now 放行且不写真账本。"""
        repo = Path(__file__).resolve().parents[2]
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        env.pop("RTC_TEST", None)
        now = "2026-12-05T06:00:00+08:00"
        before = {str(p.relative_to(self.ws)): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()}
        result = subprocess.run(
            [
                sys.executable,
                str(repo / "code" / "rtc.py"),
                "--workspace",
                str(self.ws),
                "due",
                "--dry-run",
                "--now",
                now,
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("拒绝使用伪造时间", result.stderr)
        after = {str(p.relative_to(self.ws)): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_standalone_wake_entry_rejects_fake_time_without_test_env(self):
        """独立入口 rtc_wake.py 同样接入 --now 门禁；只有 RTC_TEST=1 才放行写标记。"""
        repo = Path(__file__).resolve().parents[2]
        self.cli("plan", now="2026-11-09T06:00:00+08:00")
        hb = {
            "attemptAt": "2026-11-09T12:40:00+08:00",
            "lastOkAt": "2026-11-09T12:40:00+08:00",
            "at": "2026-11-09T12:40:00+08:00",
        }
        (self.ws / "state" / "heartbeat.json").write_text(json.dumps(hb), encoding="utf-8")
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        env.pop("RTC_TEST", None)
        before = {str(p.relative_to(self.ws)): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()}
        cmd = [
            sys.executable,
            str(repo / "code" / "rtc_wake.py"),
            "--workspace",
            str(self.ws),
            "--now",
            "2026-11-11T09:00:00+08:00",
        ]
        result = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("拒绝使用伪造时间", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        after = {str(p.relative_to(self.ws)): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertFalse((self.ws / "state" / ".wake-material.json").exists())

        # 隔离测试环境放行，停摆素材与标记照常生成
        result = subprocess.run(
            cmd, env=dict(env, RTC_TEST="1"), capture_output=True, text=True, encoding="utf-8"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("重启唤醒素材", result.stdout)
        self.assertTrue((self.ws / "state" / ".wake-material.json").exists())
