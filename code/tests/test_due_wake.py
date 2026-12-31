#!/usr/bin/env python3
"""零系统设置唤醒 + 费用护栏回归（issue #94）。

真实宿主证据（2026-12-20 20:10:45）：Hermes cron `rtc-due`（job 45b761d48ba6）
因外部 NTP 不可用退出 3，通知文案为「Script exited with code 3 stderr:
拒绝使用本机时间：外部 NTP 不可用」。同一脚本在 23:20–23:55 连续 completed/silent。
这里用 fake Hermes 可执行文件代替真实模型，验证：

  1. 健康工作区连续多次 due tick：0 次模型调用；
  2. 同一停摆身份：多次 tick / 重复进入只调用 1 次模型（沿用 .wake-material.json 幂等）；
  3. 新停摆身份：才允许再次调用（仍受单日硬上限约束）；
  4. 调用前先跑廉价本地 rtc_wake.py，空素材绝不启模型；
  5. 每次唤醒写元数据日志且不含 prompt / 素材 / 模型回复；失败不重试风暴；
  6. Hermes 非交互入口走 --query-file，不把 prompt 放 argv；隐藏子进程。

运行：python -m unittest code.tests.test_due_wake -v
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import rtc_due_wake as due_wake  # noqa: E402
from test_rtc import RtcCase, base_routine  # noqa: E402

os.environ.setdefault("RTC_TEST", "1")

DUE = REPO / "code" / "rtc_wake.py"
BASE_ENV = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")

FAKE_HERMES = r"""#!/usr/bin/env python3
import json, os, sys, time
argv = sys.argv[1:]
query = None
for i, a in enumerate(argv):
    if a == "--query-file" and i + 1 < len(argv):
        query = argv[i + 1]
prompt = ""
exists = False
if query:
    exists = os.path.exists(query)
    if exists:
        with open(query, encoding="utf-8") as fh:
            prompt = fh.read()
state = os.environ["FAKE_HERMES_STATE"]
with open(state, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": argv, "query": query, "query_exists": exists,
                         "prompt": prompt}, ensure_ascii=False) + "\n")
sys.stderr.write("fake hermes stderr\n")
sys.stdout.write(os.environ.get("FAKE_HERMES_REPLY", "FAKE_HERMES_OK"))
raise SystemExit(int(os.environ.get("FAKE_HERMES_RC", "0")))
"""


def _hidden_kwargs() -> dict:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _bin_prefix(py: str, script: str) -> str:
    if os.name == "nt":
        return f'"{py}" "{script}"'
    return f"{shlex.quote(py)} {shlex.quote(script)}"


class DueWakeCase(RtcCase):
    def setUp(self):
        super().setUp()
        routine = base_routine()
        routine["alarmWindows"] = [
            {
                "id": "standup",
                "label": "站会",
                "start": "09:00",
                "end": "09:05",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["到了"],
            }
        ]
        self.write_routine(routine)
        self.fake_script = self.ws / "fake_hermes.py"
        self.fake_script.write_text(FAKE_HERMES, encoding="utf-8")
        self.fake_state = self.ws / "fake-hermes-calls.jsonl"
        self.hermes_bin = _bin_prefix(sys.executable, str(self.fake_script))

    # ---------- helpers
    def _plan(self, day: str = "2026-11-10"):
        rc, _, err = self.cli("plan", now=f"{day}T06:00:00+08:00")
        self.assertEqual(rc, 0, err)

    def _set_heartbeat(self, iso: str):
        data = {"attemptAt": iso, "lastOkAt": iso, "at": iso}
        (self.ws / "state" / "heartbeat.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )

    def _write_errors(self, marker: str):
        (self.ws / "errors.md").write_text(f"2026-11-10 10:00 {marker}\n", encoding="utf-8")

    def _env(self, now: str, **over) -> dict:
        env = dict(
            BASE_ENV,
            RTC_WORKSPACE=str(self.ws),
            RTC_NOW=now,
            RTC_WAKE_HERMES_BIN=self.hermes_bin,
            FAKE_HERMES_STATE=str(self.fake_state),
        )
        env.update(over)
        return env

    def _due(self, now: str, **over) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(DUE)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self._env(now, **over),
            timeout=60,
            check=False,
            **_hidden_kwargs(),
        )

    def _fake_calls(self) -> list[dict]:
        if not self.fake_state.exists():
            return []
        return [
            json.loads(line)
            for line in self.fake_state.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _wake_logs(self) -> list[dict]:
        p = self.ws / "state" / "wake-calls.jsonl"
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _model_calls(self) -> list[dict]:
        return [r for r in self._wake_logs() if r.get("event") == "model_call"]

    def _call_maybe_wake(self, now: str, **env_over) -> str:
        env = self._env(now, **env_over)
        with mock.patch.dict(os.environ, env, clear=False):
            return due_wake.maybe_wake(self.ws, now=now)


class TestCostGuards(DueWakeCase):
    def test_healthy_workspace_ticks_never_call_model(self):
        self._plan("2026-11-10")
        self._set_heartbeat("2026-11-10T07:55:00+08:00")
        for hhmm in ("08:00", "08:05", "08:10", "08:15"):
            p = self._due(f"2026-11-10T{hhmm}:00+08:00")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(p.stdout.strip(), "", f"{hhmm} 健康 tick 应静默")
        self.assertEqual(self._fake_calls(), [], "健康工作区连续 tick 不得调用模型")
        self.assertEqual(self._model_calls(), [], "日志里不应有 model_call")
        self.assertFalse((self.ws / "state" / "wake-calls.jsonl").exists())

    def test_old_recovery_event_does_not_reawaken_after_marker_removed(self):
        """只有新停摆才唤醒：删 marker 后超过 1 小时的旧 recovery 事件不得再喂模型。"""
        self._plan("2026-11-10")
        self._set_heartbeat("2026-11-10T09:00:00+08:00")
        p = self._due("2026-11-11T09:00:00+08:00")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(self._fake_calls()), 1)
        (self.ws / "state" / ".wake-material.json").unlink(missing_ok=True)

        # 同一天 12:00：账本已是 11-11（不触发直连停摆），旧 recovery 事件已 3 小时
        reply = self._call_maybe_wake("2026-11-11T12:00:00+08:00")
        self.assertEqual(reply, "")
        self.assertEqual(len(self._fake_calls()), 1, "旧停摆事件不得再次调用模型")
        gates = [r for r in self._wake_logs() if r.get("event") == "gate"]
        self.assertTrue(any(r.get("result") == "empty_material" for r in gates), gates)

    def test_empty_material_never_starts_model(self):
        self._plan("2026-11-10")
        self._set_heartbeat("2026-11-10T07:55:00+08:00")
        reply = self._call_maybe_wake("2026-11-10T08:00:00+08:00")
        self.assertEqual(reply, "")
        self.assertEqual(self._fake_calls(), [])
        gates = [r for r in self._wake_logs() if r.get("event") == "gate"]
        self.assertTrue(any(r.get("result") == "empty_material" for r in gates), gates)

    def test_same_outage_repeated_ticks_and_repeat_entry_call_once(self):
        self._plan("2026-11-10")
        self._set_heartbeat("2026-11-10T09:00:00+08:00")

        p1 = self._due("2026-11-11T09:00:00+08:00")
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertIn("RTC 刚恢复", p1.stdout)
        self.assertEqual(len(self._fake_calls()), 1, "首次停摆恢复应调用 1 次模型")
        self.assertEqual(len(self._model_calls()), 1)

        # 后续同一天 tick 不再产生 recovery 事件 → 不再调模型
        for hhmm in ("09:05", "09:10"):
            p = self._due(f"2026-11-11T{hhmm}:00+08:00")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(p.stdout.strip(), "")
        self.assertEqual(len(self._fake_calls()), 1)

        # 模拟重复登录/重复进入：删掉 marker 让 rtc_wake 重新出素材，
        # 但同一 identity 日志里已有 model_call → 仍不得再次调用模型。
        marker = self.ws / "state" / ".wake-material.json"
        marker.unlink(missing_ok=True)
        reply = self._call_maybe_wake("2026-11-11T09:15:00+08:00")
        self.assertEqual(reply, "")
        self.assertEqual(len(self._fake_calls()), 1, "同一停摆身份只能调用 1 次模型")
        results = [r.get("result") for r in self._wake_logs() if r.get("event") == "gate"]
        self.assertIn("duplicate_identity", results, results)

    def test_new_outage_allows_second_model_call(self):
        self._plan("2026-11-10")
        self._set_heartbeat("2026-11-10T09:00:00+08:00")
        p1 = self._due("2026-11-11T09:00:00+08:00")
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertEqual(len(self._fake_calls()), 1)

        # 第二次停摆：账本停在 11-11，心跳停在 11-11T09:00，tick 到 11-12T09:00
        p2 = self._due("2026-11-12T09:00:00+08:00")
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertIn("RTC 刚恢复", p2.stdout)
        self.assertEqual(len(self._fake_calls()), 2, "只有新的停摆身份才允许再次调用")
        identities = [r.get("identity") for r in self._model_calls()]
        self.assertEqual(len(set(identities)), 2, identities)
        self.assertEqual(identities[0], "2026-11-10T09:00:00+08:00")
        self.assertEqual(identities[1], "2026-11-11T09:00:00+08:00")

    def test_failed_model_call_is_not_retried_in_storm(self):
        self._plan("2026-11-10")
        self._set_heartbeat("2026-11-10T09:00:00+08:00")
        p = self._due("2026-11-11T09:00:00+08:00", FAKE_HERMES_RC="7")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("RTC 刚恢复", p.stdout, "唤醒失败不能吞 due 的恢复提示")
        self.assertEqual(len(self._fake_calls()), 1)
        self.assertEqual(self._model_calls()[0].get("result"), "failed")

        # 删 marker 重置 rtc_wake 幂等，但失败也记了 model_call → 不重试
        (self.ws / "state" / ".wake-material.json").unlink(missing_ok=True)
        reply = self._call_maybe_wake("2026-11-11T09:10:00+08:00", FAKE_HERMES_RC="7")
        self.assertEqual(reply, "")
        self.assertEqual(len(self._fake_calls()), 1, "失败后不得每个 tick 重试模型")
        self.assertIn(
            "duplicate_identity",
            [r.get("result") for r in self._wake_logs() if r.get("event") == "gate"],
        )

    def test_daily_cap_blocks_further_model_calls(self):
        self._plan("2026-11-10")
        self._set_heartbeat("2026-11-10T09:00:00+08:00")
        p1 = self._due("2026-11-11T09:00:00+08:00", RTC_WAKE_DAILY_CAP="1")
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertEqual(len(self._fake_calls()), 1)

        p2 = self._due("2026-11-12T09:00:00+08:00", RTC_WAKE_DAILY_CAP="1")
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertIn("RTC 刚恢复", p2.stdout, "due 恢复提示照常投递")
        self.assertEqual(len(self._fake_calls()), 1, "单日硬上限必须拦住第二次模型调用")
        gates = [r for r in self._wake_logs() if r.get("event") == "gate"]
        self.assertTrue(any(r.get("result") == "daily_cap" for r in gates), gates)

    def test_lock_prevents_overlap(self):
        self._plan("2026-11-10")
        self._set_heartbeat("2026-11-10T09:00:00+08:00")
        # 另一个进程实际持有内核文件锁（.due-wake.lock sidecar）：本次必须跳过。
        holder_code = (
            "import sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import rtc_core as core\n"
            "with core._exclusive_file_lock(Path(sys.argv[2]), wait_s=1):\n"
            "    print('locked', flush=True)\n"
            "    sys.stdin.readline()\n"
        )
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                holder_code,
                str(REPO / "code"),
                str(self.ws / "state" / ".due-wake"),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        try:
            assert holder.stdout is not None and holder.stdin is not None
            self.assertEqual(holder.stdout.readline().strip(), "locked")
            reply = self._call_maybe_wake("2026-11-11T09:00:00+08:00")
            self.assertEqual(reply, "")
            self.assertEqual(self._fake_calls(), [])
            self.assertIn(
                "skipped_locked",
                [r.get("result") for r in self._wake_logs() if r.get("event") == "gate"],
            )
        finally:
            if holder.stdin is not None:
                holder.stdin.write("\n")
                holder.stdin.flush()
                holder.stdin.close()
            try:
                holder.wait(timeout=10)
            except subprocess.TimeoutExpired:
                holder.kill()
                holder.wait(timeout=5)
            for stream in (holder.stdout, holder.stderr):
                if stream is not None:
                    stream.close()
        self.assertTrue((self.ws / "state" / due_wake.LOCK_NAME).exists(), "持久 sidecar 不删除")

    def test_stale_lock_file_without_os_lock_does_not_block(self):
        self._plan("2026-11-10")
        self._set_heartbeat("2026-11-10T09:00:00+08:00")
        lock = self.ws / "state" / due_wake.LOCK_NAME
        lock.write_text(json.dumps({"pid": 999999}), encoding="utf-8")
        os.utime(lock, (1_000_000_000, 1_000_000_000))
        reply = self._call_maybe_wake("2026-11-11T09:00:00+08:00")
        self.assertTrue(reply, "无进程持锁的陈旧锁文件不得阻挡唤醒")
        self.assertEqual(len(self._fake_calls()), 1)

    def test_prompt_and_reply_not_leaked_to_logs(self):
        self._plan("2026-11-10")
        self._write_errors("SECRET_ERROR_MARKER")
        self._set_heartbeat("2026-11-10T09:00:00+08:00")
        p = self._due(
            "2026-11-11T09:00:00+08:00",
            FAKE_HERMES_REPLY="SECRET_REPLY_MARKER",
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("SECRET_REPLY_MARKER", p.stdout)
        calls = self._fake_calls()
        self.assertEqual(len(calls), 1)
        rec = calls[0]
        self.assertTrue(rec["query_exists"], "Hermes 运行时 query-file 必须存在")
        self.assertIn("SECRET_ERROR_MARKER", rec["prompt"], "素材应通过 query-file 传给模型")
        self.assertNotIn("SECRET_ERROR_MARKER", " ".join(rec["argv"]))
        self.assertNotIn(due_wake.PROMPT_PREFIX, " ".join(rec["argv"]))
        self.assertFalse(Path(rec["query"]).exists(), "调用后必须删除 prompt 临时文件")

        raw_log = (self.ws / "state" / "wake-calls.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("SECRET_ERROR_MARKER", raw_log)
        self.assertNotIn("SECRET_REPLY_MARKER", raw_log)
        self.assertNotIn(due_wake.PROMPT_PREFIX, raw_log)
        self.assertIn("model_call", raw_log)


class TestHermesInvocation(unittest.TestCase):
    def test_build_hermes_cmd_uses_query_file_and_no_prompt_in_argv(self):
        query = Path("/tmp/rtc-wake-prompt-test.txt")
        ws = Path("/tmp/rtc-ws")
        with mock.patch.dict(
            os.environ,
            {"RTC_TEST": "1", "RTC_WAKE_HERMES_BIN": '"C:/hermes.exe" --profile default'},
            clear=False,
        ):
            cmd = due_wake.build_hermes_cmd(query, ws, 120)
        self.assertEqual(cmd[0], "C:/hermes.exe")
        self.assertIn("chat", cmd)
        self.assertIn("--query-file", cmd)
        self.assertEqual(cmd[cmd.index("--query-file") + 1], str(query))
        self.assertIn("--oneshot", cmd)
        self.assertIn("-Q", cmd)
        self.assertIn("--source", cmd)
        self.assertIn("tool", cmd)
        self.assertNotIn("重启恢复", " ".join(cmd))

    def test_run_hidden_flags_no_window_and_pipes(self):
        fake = subprocess.CompletedProcess(["x"], 0, b"", b"")
        with mock.patch.object(due_wake.subprocess, "run", return_value=fake) as run:
            due_wake._run_hidden(["echo"], 5)
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["timeout"], 5)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        if os.name == "nt":
            self.assertEqual(kwargs["creationflags"], 0x08000000)
        else:
            self.assertTrue(kwargs["start_new_session"])

    def test_hermes_not_found_fails_open(self):
        with mock.patch.dict(os.environ, {"RTC_TEST": "1"}, clear=False):
            cmd = due_wake.build_hermes_cmd(Path("/tmp/q"), Path("/tmp/w"), 120)
        self.assertEqual(cmd, [])
        self.assertEqual(due_wake.run_hermes_process(Path("/tmp/q"), Path("/tmp/w"), 120), (127, ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
