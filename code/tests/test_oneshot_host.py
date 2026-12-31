#!/usr/bin/env python3
"""方案 E（#296/#297）：宿主一次性定点任务的适配层与 rtc_once.py 联动用例。

fake hermes CLI 落在临时目录（Windows 写 .cmd + Python 脚本，POSIX 写可执行 shell），
HERMES_HOME 指向另一个临时目录；所有调用逐条记入 JSONL，绝不碰真实宿主配置。

运行：
    python -m unittest discover -s code/tests -p "test_oneshot_host.py" -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_clock  # noqa: E402
import rtc_oneshot_host as host  # noqa: E402
from test_rtc import ENV, base_routine  # noqa: E402

ONCE = REPO / "code" / "rtc_once.py"
TZ = ZoneInfo("Asia/Shanghai")
DEGRADE = "精确触发未登记，仍由 rtc-due 的 5 分钟 tick 兜底"


class FakeHermes:
    """隔离的假 hermes CLI：记录 argv / HERMES_HOME，按配置返回成功或失败。"""

    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="fake-hermes-"))
        self.bin = self.root / "bin"
        self.home = self.root / "home"
        self.bin.mkdir()
        self.home.mkdir()
        self.log = self.root / "calls.jsonl"
        self.jobs = self.root / "jobs.txt"
        self.script = self.root / "_fake_hermes.py"
        self.script.write_text(
            "\n".join(
                [
                    "import json, os, sys",
                    "argv = sys.argv[1:]",
                    "log = os.environ['FAKE_HERMES_LOG']",
                    "with open(log, 'a', encoding='utf-8') as f:",
                    "    f.write(json.dumps({'argv': argv, 'hermes_home': "
                    "os.environ.get('HERMES_HOME')}, ensure_ascii=False) + '\\n')",
                    "jobs = os.environ['FAKE_HERMES_JOBS']",
                    "if argv[:2] == ['cron', 'list']:",
                    "    rc = int(os.environ.get('FAKE_HERMES_RC_LIST', '0'))",
                    "    if rc == 0 and os.path.exists(jobs):",
                    "        print(open(jobs, encoding='utf-8').read(), end='')",
                    "    raise SystemExit(rc)",
                    "if argv[:2] == ['cron', 'create']:",
                    "    rc = int(os.environ.get('FAKE_HERMES_RC_CREATE', '0'))",
                    "    if rc == 0:",
                    "        name = argv[argv.index('--name') + 1]",
                    "        with open(jobs, 'a', encoding='utf-8') as f:",
                    "            f.write(name + '\\n')",
                    "    raise SystemExit(rc)",
                    "raise SystemExit(9)",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        py = sys.executable.replace("\\", "/")
        self.cli_path = str(self.bin / ("hermes.cmd" if os.name == "nt" else "hermes"))
        if os.name == "nt":
            (self.bin / "hermes.cmd").write_text(
                f'@echo off\n"{py}" "{self.script.as_posix()}" %*\n', encoding="utf-8"
            )
        else:
            sh = self.bin / "hermes"
            sh.write_text(f'#!/bin/sh\nexec "{py}" "{self.script.as_posix()}" "$@"\n', encoding="utf-8")
            sh.chmod(0o755)

    def env(self, **extra: str) -> dict[str, str]:
        env = dict(ENV)
        env.update(
            {
                "HERMES_HOME": str(self.home),
                "FAKE_HERMES_LOG": str(self.log),
                "FAKE_HERMES_JOBS": str(self.jobs),
            }
        )
        env.update(extra)
        return env

    def calls(self) -> list[dict[str, Any]]:
        if not self.log.exists():
            return []
        return [
            json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()
        ]

    def close(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


class TestOneshotHost(unittest.TestCase):
    """适配层 + rtc_once.py 联动：全部在隔离假 CLI / HERMES_HOME 下跑。"""

    def setUp(self) -> None:
        self.fake = FakeHermes()
        self.reset_ws()
        self.future = (rtc_clock.now(TZ).date() + timedelta(days=2)).isoformat()
        self.yesterday = (rtc_clock.now(TZ).date() - timedelta(days=1)).isoformat()

    def tearDown(self) -> None:
        self.fake.close()
        shutil.rmtree(self.ws, ignore_errors=True)

    def reset_ws(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-oneshot-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()
        self.write_routine(base_routine())

    def write_routine(self, routine: dict[str, Any]) -> None:
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(routine, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def enable(self, **oneshot: Any) -> None:
        cfg: dict[str, Any] = {"enabled": True, "cli": self.fake.cli_path}
        cfg.update(oneshot)
        (self.ws / "rules" / "host.json").write_text(
            json.dumps({"oneshot": cfg}, ensure_ascii=False), encoding="utf-8"
        )

    def run_once(self, env: dict[str, str], *argv: str) -> tuple[int, str, str]:
        proc = subprocess.run(
            [sys.executable, str(ONCE), *argv, "--workspace", str(self.ws)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def window(self, wid: str) -> dict[str, Any] | None:
        routine = json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))
        return next((w for w in routine["alarmWindows"] if w["id"] == wid), None)

    def test_success_passes_exact_command_args(self):
        """成功路径：逐项断言 one-shot 命令参数；stdout 给精确触发口径。"""
        self.enable()
        env = self.fake.env(RTC_ONESHOT="1")
        wid = f"once-1500-{self.future.replace('-', '')}"
        rc, out, err = self.run_once(env, "15:00", "寄材料", "--date", self.future)
        self.assertEqual(rc, 0, err)
        self.assertNotIn(DEGRADE, err)
        self.assertIn("已安排宿主在 15:00 精确触发一次，主 rtc-due 每 5 分钟兜底", out)
        self.assertIn("不会手动触发 due", out)
        self.assertNotIn("最迟约", out)
        self.assertIsNotNone(self.window(wid), "登记窗口不得被回滚")

        calls = self.fake.calls()
        self.assertEqual(
            [c["argv"] for c in calls],
            [
                ["cron", "list"],
                [
                    "cron",
                    "create",
                    f"{self.future}T15:00:00",
                    "--name",
                    f"rtc-once-{wid}",
                    "--no-agent",
                    "--script",
                    "rtc_wake.py",
                    "--deliver",
                    "weixin",
                    "--catch-up",
                    "off",
                    "--timezone",
                    "Asia/Shanghai",
                ],
            ],
        )
        for c in calls:
            self.assertEqual(c["hermes_home"], str(self.fake.home), "必须隔离 HERMES_HOME")

    def test_repeat_registration_is_idempotent(self):
        """重复登记：宿主已有同名 one-shot 时只查不建，不产生第二条任务。"""
        self.enable()
        env = self.fake.env(RTC_ONESHOT="1")
        wid = f"once-1500-{self.future.replace('-', '')}"
        routine = base_routine()
        rc, out, err = self.run_once(env, "15:00", "寄材料", "--date", self.future)
        self.assertEqual(rc, 0, err)
        self.assertIn("已安排宿主在 15:00 精确触发一次", out)
        self.assertEqual(len([c for c in self.fake.calls() if c["argv"][:2] == ["cron", "create"]]), 1)

        # 再次直接调用适配层（已有窗口的幂等重入）：只做只读 list。
        before = len(self.fake.calls())
        result = host.schedule(self.ws, wid, self.future, "15:00", routine, env=env)
        self.assertEqual(result.status, "exists")
        self.assertEqual(len(self.fake.calls()), before + 1)
        self.assertEqual(self.fake.calls()[-1]["argv"], ["cron", "list"])

    def test_expired_target_not_created(self):
        """已过期目标：不创建 one-shot，退出码 0，给 5 分钟 tick 兜底口径。"""
        self.enable()
        env = self.fake.env(RTC_ONESHOT="1")
        rc, out, err = self.run_once(env, "15:00", "过期", "--date", self.yesterday)
        self.assertEqual(rc, 0, err)
        self.assertIn("窗口 15:00–15:05，最迟约 15:07 前发出（rtc-due 每 5 分钟一次）", out)
        self.assertIn(DEGRADE, err)
        self.assertIn("已过", err)
        self.assertEqual(self.fake.calls(), [], "过期不该调用宿主 CLI")

    def test_cli_missing_degrades_and_never_rolls_back(self):
        """CLI 不存在：一行降级提示，已写入的 routines.json 保住，退出码仍为 0。"""
        self.enable(cli="hermes-no-such-cli-296")
        env = self.fake.env(RTC_ONESHOT="1")
        wid = f"once-1500-{self.future.replace('-', '')}"
        rc, out, err = self.run_once(env, "15:00", "降级", "--date", self.future)
        self.assertEqual(rc, 0, err)
        self.assertIn(DEGRADE, err)
        self.assertEqual(len([line for line in err.splitlines() if DEGRADE in line]), 1)
        self.assertIn("窗口 15:00–15:05", out)
        self.assertIsNotNone(self.window(wid), "one-shot 失败绝不能回滚已写入的 routines.json")

    def test_create_and_list_failures_degrade_with_rc_zero(self):
        """cron create / cron list 非零退出都只降级，不影响登记成功。"""
        for key, extra in (
            ("FAKE_HERMES_RC_CREATE", {"FAKE_HERMES_RC_CREATE": "1"}),
            ("FAKE_HERMES_RC_LIST", {"FAKE_HERMES_RC_LIST": "2"}),
        ):
            with self.subTest(failure=key):
                self.reset_ws()
                self.enable()
                wid = f"once-1500-{self.future.replace('-', '')}"
                env = self.fake.env(RTC_ONESHOT="1", **extra)
                rc, out, err = self.run_once(env, "15:00", "故障", "--date", self.future)
                self.assertEqual(rc, 0, err)
                self.assertIn(DEGRADE, err)
                self.assertIn("最迟约", out)
                self.assertIsNotNone(self.window(wid))

    def test_timeout_degrades_without_raising(self):
        """宿主调用超时：适配层降级，不抛异常。"""
        self.enable()
        env = self.fake.env(RTC_ONESHOT="1")

        def slow(_cmd: list[str], _env: Any, _timeout: int) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(cmd="hermes", timeout=1)

        result = host.schedule(
            self.ws,
            "once-1500-20261231",
            self.future,
            "15:00",
            base_routine(),
            env=env,
            runner=slow,
        )
        self.assertEqual(result.status, "degraded")
        self.assertIn("cron list 失败", result.detail)

    def test_missing_iana_tz_degrades_without_faking_timezone(self):
        """只有固定偏移 tzOffset 而无 IANA 名：跳过 one-shot，不伪造时区。"""
        routine = base_routine()
        routine.pop("timezone", None)
        self.write_routine(routine)
        self.enable()
        env = self.fake.env(RTC_ONESHOT="1")
        rc, out, err = self.run_once(env, "15:00", "无时区", "--date", self.future)
        self.assertEqual(rc, 0, err)
        self.assertIn(DEGRADE, err)
        self.assertIn("IANA", err)
        self.assertIn("最迟约", out)
        self.assertEqual(self.fake.calls(), [], "无 IANA 时区不该调用宿主 CLI")

    def test_default_off_makes_zero_cli_calls(self):
        """默认关闭：不调 CLI，输出 5 分钟 tick 兜底口径。"""
        env = self.fake.env()
        env.pop("RTC_ONESHOT", None)
        rc, out, err = self.run_once(env, "15:00", "默认", "--date", self.future)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.fake.calls(), [])
        self.assertNotIn(DEGRADE, err)
        self.assertIn("窗口 15:00–15:05，最迟约 15:07 前发出（rtc-due 每 5 分钟一次）", out)

    def test_env_switch_enables_without_host_json(self):
        """仅设 RTC_ONESHOT=1（无 host.json）也能启用，默认 cli/deliver/timezone。"""
        env = self.fake.env(RTC_ONESHOT="1")
        seen: list[list[str]] = []

        def capture(cmd: list[str], _env: Any, _timeout: int) -> subprocess.CompletedProcess[str]:
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        result = host.schedule(
            self.ws,
            "once-1500-20261231",
            self.future,
            "15:00",
            base_routine(),
            env=env,
            runner=capture,
        )
        self.assertEqual(result.status, "created")
        self.assertEqual(
            seen,
            [
                ["hermes", "cron", "list"],
                [
                    "hermes",
                    "cron",
                    "create",
                    f"{self.future}T15:00:00",
                    "--name",
                    "rtc-once-once-1500-20261231",
                    "--no-agent",
                    "--script",
                    "rtc_wake.py",
                    "--deliver",
                    "weixin",
                    "--catch-up",
                    "off",
                    "--timezone",
                    "Asia/Shanghai",
                ],
            ],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
