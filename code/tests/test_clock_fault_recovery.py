#!/usr/bin/env python3
"""NTP 瞬时失败不得误报宿主停摆 / 不得误唤醒模型。

真实宿主证据：
  - 2026-12-19 00:00:33 rtc-due 因外部 NTP 不可用退出 3；00:05:34 下一 tick 恢复后
    因心跳已超 10 分钟 + 账本仍停在 12-18，被旧逻辑误判为 host_outage 并输出「刚恢复」。
  - 2026-12-20 20:10:45 Hermes cron `rtc-due`（job 45b761d48ba6）真实失败通知：
      Script exited with code 3
      stderr:
      拒绝使用本机时间：外部 NTP 不可用
    输出文件：~/AppData/Local/hermes/cron/output/45b761d48ba6/2026-12-20_20-10-45.md

要求：
  - 因 ClockUnavailable 退 3 的 tick 留下无墙钟时间戳的时钟故障证据，不改账本/心跳；
  - 恢复后正常补建当天计划，但不得输出「刚恢复」、不得触发 rtc_wake/模型唤醒；
  - 后续真正宿主停摆仍照常检测。

运行：python code/tests/test_clock_fault_recovery.py -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import rtc_clock  # noqa: E402
import rtc_core as core  # noqa: E402
import rtc_due_wake as due_wake  # noqa: E402
import rtc_recovery as recovery  # noqa: E402
import rtc_wake  # noqa: E402
from test_rtc import RtcCase, base_routine  # noqa: E402

os.environ.setdefault("RTC_TEST", "1")
TZ = timezone(timedelta(hours=8))
WAKE_SCRIPT = REPO / "code" / "rtc_wake.py"
REAL_201219_NOW = datetime(2026, 12, 19, 0, 5, tzinfo=TZ)


def _run_core(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = core.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _run_due_entry() -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = rtc_wake.due_main()
    return rc, out.getvalue(), err.getvalue()


class ClockFaultCase(RtcCase):
    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())
        rc, _, err = self.cli("plan", now="2026-12-18T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self._set_heartbeat("2026-12-18T23:54:00+08:00")

    def _set_heartbeat(self, iso: str):
        (self.ws / "state" / "heartbeat.json").write_text(
            json.dumps({"attemptAt": iso, "lastOkAt": iso, "at": iso}, ensure_ascii=False),
            encoding="utf-8",
        )

    def _clock_evidence(self) -> dict:
        p = self.ws / "state" / "clock-failures.json"
        self.assertTrue(p.exists(), "ClockUnavailable tick 必须留下时钟故障证据")
        return json.loads(p.read_text(encoding="utf-8"))

    def _run_wake_cli(self, now: str) -> subprocess.CompletedProcess[str]:
        env = dict(
            os.environ,
            PYTHONIOENCODING="utf-8",
            RTC_TEST="1",
            RTC_WORKSPACE=str(self.ws),
        )
        return subprocess.run(
            [sys.executable, str(WAKE_SCRIPT), "--workspace", str(self.ws), "--now", now],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=30,
            check=False,
        )


class TestClockFaultDoesNotLookLikeOutage(ClockFaultCase):
    def test_clock_unavailable_tick_leaves_evidence_without_touching_ledger(self):
        alarms = self.ws / "state" / "alarms.json"
        hb = self.ws / "state" / "heartbeat.json"
        alarms_before = alarms.read_bytes()
        hb_before = hb.read_bytes()

        with mock.patch.object(rtc_clock, "now", side_effect=rtc_clock.ClockUnavailable("no source")):
            rc, out, err = _run_core(["--workspace", str(self.ws), "due"])

        self.assertEqual(rc, 3)
        self.assertEqual(out, "")
        # 与真实宿主 2026-12-20 20:10:45 失败通知完全一致的关键行
        self.assertIn("拒绝使用本机时间：外部 NTP 不可用", err)
        self.assertEqual(alarms.read_bytes(), alarms_before, "不得用本机墙钟改账本")
        self.assertEqual(hb.read_bytes(), hb_before, "不得用本机墙钟刷心跳")

        ev = self._clock_evidence()
        self.assertIs(ev.get("pending"), True)
        self.assertEqual(ev.get("count"), 1)
        self.assertNotIn("resolvedAt", ev)
        self.assertNotIn("at", ev, "证据文件不得使用不可信本地墙钟时间戳")
        failures = ev.get("failures") or []
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0].get("lastHeartbeatAttemptAt"), "2026-12-18T23:54:00+08:00")

    def test_clock_fault_then_recovery_rebuilds_plan_without_recovery_or_wake(self):
        """复现 2026-12-19 00:00:33 失败 → 00:05:34 恢复（跨日旧 planDate）。"""
        # 先走一次真实的 rtc-due 入口，验证整条零设置唤醒链路不会触发模型
        fake = self.ws / "fake_hermes.py"
        fake.write_text("raise SystemExit('should not be called')\n", encoding="utf-8")
        state_file = self.ws / "fake-state.jsonl"
        env = dict(
            os.environ,
            RTC_WORKSPACE=str(self.ws),
            RTC_TEST="1",
            RTC_WAKE_HERMES_BIN=f'"{sys.executable}" "{fake}"',
            FAKE_HERMES_STATE=str(state_file),
        )
        with mock.patch.dict(os.environ, env, clear=False):
            # 00:00 tick：NTP 不可用 → rtc-due 入口静默成功退出 0（不触发 Hermes
            # failure_deliver=微信），留时钟故障证据，不改账本/心跳
            alarms_before = (self.ws / "state" / "alarms.json").read_bytes()
            hb_before = (self.ws / "state" / "heartbeat.json").read_bytes()
            with mock.patch.object(rtc_clock, "now", side_effect=rtc_clock.ClockUnavailable("no source")):
                rc, out, err = _run_due_entry()
            self.assertEqual(rc, 0, "rtc-due 入口应把 NTP 瞬时不可用改判为静默成功退出 0")
            self.assertEqual(out, "", "stdout 必须为空，Hermes 才会记 silent/ok 而不投微信")
            self.assertIn("拒绝使用本机时间：外部 NTP 不可用", err)
            self.assertIn("不触发 Hermes failure 通知", err, "本地 stderr 需留静默原因证据")
            self.assertEqual((self.ws / "state" / "alarms.json").read_bytes(), alarms_before)
            self.assertEqual((self.ws / "state" / "heartbeat.json").read_bytes(), hb_before)
            ev0 = self._clock_evidence()
            self.assertIs(ev0.get("pending"), True)
            self.assertEqual(ev0.get("count"), 1, "静默退出不得绕过时钟故障证据")

            # 独立 rtc_wake 在时钟故障待处理时也必须空输出、不落素材 marker
            p = self._run_wake_cli("2026-12-19T00:05:00+08:00")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(p.stdout.strip(), "")
            self.assertFalse(
                (self.ws / "state" / ".wake-material.json").exists(),
                "时钟故障不得触发 rtc_wake 素材",
            )

            # 00:05 tick：NTP 恢复。正常补建 12-19 计划，但不报「刚恢复」、不唤醒
            with mock.patch.object(rtc_clock, "now", return_value=REAL_201219_NOW):
                rc2, out2, err2 = _run_due_entry()

        self.assertEqual(rc2, 0, err2)
        self.assertNotIn("刚恢复", out2, "时钟故障恢复不得输出「刚恢复」提示")
        self.assertNotIn("⏰", out2)
        self.assertEqual(out2.strip(), "", "无命中提醒时 due 应静默，不投递假恢复提示")
        state = self.state()
        self.assertEqual(state.get("planDate"), "2026-12-19", "恢复后必须正常补建当天计划")
        self.assertTrue(any(w.get("id") == "wake" for w in state.get("windows", [])))
        self.assertEqual(
            json.loads((self.ws / "state" / "heartbeat.json").read_text(encoding="utf-8")).get("attemptAt"),
            "2026-12-19T00:05:00+08:00",
        )

        ev = self._clock_evidence()
        self.assertIs(ev.get("pending"), False)
        self.assertEqual(ev.get("resolvedAt"), "2026-12-19T00:05:00+08:00")
        self.assertEqual(ev.get("count"), 1)

        # 没有 recovery 事件；旧账本按普通日切归档，不标 host_outage
        self.assertEqual(due_wake.recovery_event_count(self.ws), 0)
        old_wake = [h for h in state.get("history", []) if h.get("date") == "2026-12-18"]
        self.assertTrue(old_wake, "12-18 旧账本应随日切归档")
        self.assertTrue(all(h.get("missedReason") != "host_outage" for h in old_wake), old_wake)
        self.assertFalse(state_file.exists(), "时钟故障场景绝不得启动 Hermes 模型")
        self.assertFalse((self.ws / "state" / "wake-calls.jsonl").exists())

    def test_real_host_failure_text_does_not_trigger_wake_gate(self):
        """真实 20:10:45 失败对应路径：时钟故障待处理时 maybe_wake 直接门禁跳过。"""
        with mock.patch.object(rtc_clock, "now", side_effect=rtc_clock.ClockUnavailable("no source")):
            rc, _, _ = _run_core(["--workspace", str(self.ws), "due"])
        self.assertEqual(rc, 3)
        self.assertIs(self._clock_evidence().get("pending"), True)

        env = dict(os.environ, RTC_TEST="1", RTC_WORKSPACE=str(self.ws))
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch.object(due_wake, "run_wake_material") as mat,
        ):
            reply = due_wake.maybe_wake(self.ws, now="2026-12-19T00:05:00+08:00")
        self.assertEqual(reply, "")
        mat.assert_not_called()
        logs = (self.ws / "state" / "wake-calls.jsonl").read_text(encoding="utf-8")
        self.assertIn("clock_fault", logs)
        self.assertNotIn("prompt", logs.lower())

    def test_detect_outage_flag_and_genuine_outage_still_works(self):
        now = REAL_201219_NOW
        attempt = datetime(2026, 12, 18, 20, 0, tzinfo=TZ)
        self.assertTrue(recovery.detect_outage(now, attempt, bootstrap=False, ledger_stale=True))
        self.assertFalse(
            recovery.detect_outage(now, attempt, bootstrap=False, ledger_stale=True, clock_fault=True)
        )

        # 没有时钟故障证据时，真实停摆仍照常恢复并输出「刚恢复」
        with mock.patch.object(rtc_clock, "now", return_value=now):
            rc, out, err = _run_core(["--workspace", str(self.ws), "due"])
        self.assertEqual(rc, 0, err)
        self.assertIn("RTC 刚恢复", out)
        self.assertEqual(self.state().get("planDate"), "2026-12-19")

    def test_other_script_errors_still_return_nonzero_for_failure_notify(self):
        """只有 NTP 不可用静默；账本损坏等其他真实脚本错误仍非 0，保留失败通知。"""
        env = dict(os.environ, RTC_WORKSPACE=str(self.ws), RTC_TEST="1")
        (self.ws / "state" / "alarms.json").write_text("{bad json", encoding="utf-8")
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch.object(rtc_clock, "now", return_value=REAL_201219_NOW),
        ):
            rc, out, err = _run_due_entry()
        self.assertEqual(rc, 3, "非时钟故障的 rc=3 必须保持失败，继续触发 Hermes 通知")
        self.assertEqual(out, "")
        self.assertIn("校验失败", err)
        self.assertNotIn("不触发 Hermes failure 通知", err)
        self.assertFalse((self.ws / "state" / "clock-failures.json").exists())

    def test_multiple_clock_failures_increment_evidence(self):
        for i in range(1, 4):
            with mock.patch.object(rtc_clock, "now", side_effect=rtc_clock.ClockUnavailable("no source")):
                rc, _, _ = _run_core(["--workspace", str(self.ws), "due"])
            self.assertEqual(rc, 3)
            ev = self._clock_evidence()
            self.assertEqual(ev.get("count"), i)
            self.assertIs(ev.get("pending"), True)
            self.assertEqual(len(ev.get("failures") or []), i)
        self.assertEqual(
            (self.ws / "state" / "heartbeat.json").read_text(encoding="utf-8"),
            json.dumps(
                {
                    "attemptAt": "2026-12-18T23:54:00+08:00",
                    "lastOkAt": "2026-12-18T23:54:00+08:00",
                    "at": "2026-12-18T23:54:00+08:00",
                },
                ensure_ascii=False,
            ),
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
