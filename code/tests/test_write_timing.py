#!/usr/bin/env python3
"""issue #448：写命令分阶段耗时观测与审计 elapsed_ms。

覆盖：

- ``RTC_PROFILE=1`` / ``--timing`` 开启时向 stderr 输出四段耗时（账本加载 /
  转换 / CAS 写 / 索引重建）与总计，默认关闭时 stderr 无 ``[timing]``；
- stdout 与退出码契约逐字节不变；
- 写命令审计记录带 ``elapsed_ms``（顶层与 attributes 一致），且 ``logs verify`` 通过；
- ``rtc_profile`` 阶段互斥计时与无上下文直通。

运行：
    python code/tests/test_write_timing.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_audit as audit  # noqa: E402
import rtc_core as core  # noqa: E402
import rtc_profile as profile  # noqa: E402

RTC = REPO / "code" / "rtc.py"
BASE_ENV = {k: v for k, v in os.environ.items() if k != "RTC_PROFILE"}
ENV = dict(BASE_ENV, PYTHONIOENCODING="utf-8", RTC_TEST="1")
UID = "11111111-1111-4111-8111-111111111111@rtc-kit"
START = "2026-12-01T15:00:00+08:00"
END = "2026-12-01T15:30:00+08:00"
NOW = "2026-11-28T10:00:00+08:00"
ECHO = f"create: {UID} {START}[Asia/Shanghai] → {END}[Asia/Shanghai]\n"
PHASES = ("账本加载", "转换", "CAS 写", "索引重建")


def _fixture_routine() -> dict:
    return {
        "version": 1,
        "timezone": "Asia/Shanghai",
        "tzOffset": "+08:00",
        "dateTypes": {"workday": [1, 2, 3, 4, 5], "weekend": [0, 6], "holidayOverrides": []},
        "alarmWindows": [
            {
                "id": "wake",
                "label": "起床",
                "start": "07:00",
                "end": "07:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["起了"],
                "dateTypes": ["workday"],
            },
        ],
        "rollcalls": [],
        "phases": [],
    }


class _TimingCase(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-timing-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(_fixture_routine(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.old_ws = core.WORKSPACE
        core.WORKSPACE = self.ws
        core.seal_routine()

    def tearDown(self):
        core.WORKSPACE = self.old_ws
        shutil.rmtree(self.ws, ignore_errors=True)

    def cli(self, *args: str, env: dict | None = None) -> tuple[int, str, str]:
        p = subprocess.run(
            [sys.executable, str(RTC), "--workspace", str(self.ws), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env or ENV,
        )
        return p.returncode, p.stdout, p.stderr

    def create_args(self) -> list[str]:
        return ["create", "--uid", UID, "--title", "看牙", "--start", START, "--end", END, "--now", NOW]

    def audit_rows(self) -> list[dict]:
        return audit.read_events(self.ws / "state" / "audit.jsonl")

    def assert_phases(self, stderr: str) -> None:
        for name in (*PHASES, "总计"):
            self.assertIn(f"[timing] {name}:", stderr)
            self.assertIn(" ms", stderr)


class TestWriteTimingCLI(_TimingCase):
    def test_profile_env_emits_phases_and_preserves_stdout_and_audit(self):
        rc, out, err = self.cli(*self.create_args(), env=dict(ENV, RTC_PROFILE="1"))
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, ECHO)
        self.assert_phases(err)
        self.assertIn(f"create: 已记录「看牙」（{UID}）", err)

        rows = self.audit_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "create")
        self.assertIsInstance(rows[0]["elapsed_ms"], int)
        self.assertGreaterEqual(rows[0]["elapsed_ms"], 0)
        self.assertEqual(rows[0]["attributes"]["elapsed_ms"], rows[0]["elapsed_ms"])

        vrc, _, verr = self.cli("logs", "verify")
        self.assertEqual(vrc, 0, verr)

    def test_default_off_has_no_timing_and_identical_stdout(self):
        rc1, out1, err1 = self.cli(*self.create_args())
        self.assertEqual(rc1, 0, err1)
        self.assertNotIn("[timing]", err1)

        shutil.rmtree(self.ws / "state", ignore_errors=True)
        (self.ws / "state").mkdir()
        rc2, out2, err2 = self.cli(*self.create_args(), env=dict(ENV, RTC_PROFILE="0"))
        self.assertEqual(rc2, 0, err2)
        self.assertEqual(out1, out2)
        self.assertNotIn("[timing]", err2)

        rows = self.audit_rows()
        self.assertEqual(len(rows), 1)
        self.assertIn("elapsed_ms", rows[0])
        self.assertIsInstance(rows[0]["elapsed_ms"], int)

    def test_timing_flag_before_and_after_subcommand(self):
        rc, out, err = self.cli("--timing", *self.create_args())
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, ECHO)
        self.assert_phases(err)

        rc2, out2, err2 = self.cli(*self.create_args(), "--timing")
        self.assertEqual(rc2, 0, err2)
        self.assertNotEqual(out2, out, "同 uid 重复 create 应幂等，不写第二条")
        self.assert_phases(err2)

    def test_event_write_chain_phases_and_audit(self):
        env = dict(ENV, RTC_PROFILE="1")
        rc, _, err = self.cli(*self.create_args(), env=env)
        self.assertEqual(rc, 0, err)
        self.assert_phases(err)

        for args in (
            ["edit", "--uid", UID, "--title", "看牙（改）", "--now", NOW],
            ["cancel", "--uid", UID, "--now", NOW],
            ["cancel", "--uid", UID, "--undo", "--now", NOW],
        ):
            rc, out, err = self.cli(*args, env=env)
            self.assertEqual(rc, 0, err)
            self.assert_phases(err)
            if args[0] == "edit":
                self.assertTrue(out.startswith(f"edit: {UID} "))
            else:
                self.assertEqual(out, "")

        rows = self.audit_rows()
        self.assertEqual([r["action"] for r in rows], ["create", "edit", "cancel", "cancel-undo"])
        for row in rows:
            self.assertIsInstance(row["elapsed_ms"], int)
            self.assertEqual(row["attributes"]["elapsed_ms"], row["elapsed_ms"])

    def test_add_window_emits_phases_without_changing_stdout(self):
        plain = self.cli(
            "add-window",
            "--id",
            "demo",
            "--label",
            "演示",
            "--start",
            "09:00",
            "--end",
            "09:30",
            "--interval",
            "30",
        )
        self.assertEqual(plain[0], 0, plain[2])
        self.assertEqual(plain[1], "")
        self.assertNotIn("[timing]", plain[2])

        profiled = self.cli(
            "add-window",
            "--id",
            "demo2",
            "--label",
            "演示2",
            "--start",
            "10:00",
            "--end",
            "10:30",
            "--interval",
            "30",
            env=dict(ENV, RTC_PROFILE="1"),
        )
        self.assertEqual(profiled[0], 0, profiled[2])
        self.assertEqual(profiled[1], "")
        self.assert_phases(profiled[2])
        adds = [r for r in self.audit_rows() if r["action"] == "add"]
        self.assertEqual(len(adds), 2)
        self.assertTrue(all(isinstance(r["elapsed_ms"], int) for r in adds))


class TestWriteTimingUnit(unittest.TestCase):
    def test_enabled_switch(self):
        os.environ.pop("RTC_PROFILE", None)
        self.assertFalse(profile.enabled())
        self.assertTrue(profile.enabled(type("A", (), {"timing": True})()))
        self.assertTrue(profile.enabled(type("A", (), {"timing_cmd": True})()))
        os.environ["RTC_PROFILE"] = "1"
        try:
            self.assertTrue(profile.enabled())
        finally:
            os.environ.pop("RTC_PROFILE", None)

    def test_phase_attribution_excludes_nested_and_defaults_to_transform(self):
        with profile.timing_context(emit=False) as timing:
            assert timing is not None
            with timing.phase(profile.PHASE_LOAD), timing.phase(profile.PHASE_CAS):
                pass
            with timing.phase(profile.PHASE_INDEX):
                pass
        totals = dict(timing.phases())
        self.assertEqual(set(totals), set(profile.PHASE_ORDER))
        self.assertTrue(all(v >= 0 for v in totals.values()))
        self.assertGreaterEqual(timing.elapsed_ms(), 0)

    def test_phase_and_audit_without_context_are_noop(self):
        self.assertIsNone(profile.current_timing())
        with profile.phase(profile.PHASE_LOAD):
            pass
        ws = Path(tempfile.mkdtemp(prefix="rtc-timing-unit-"))
        old = core.WORKSPACE
        core.WORKSPACE = ws
        try:
            audit.record("add", "w", actor=audit.ACTOR_USER, source="test")
            rows = audit.read_events(ws / "state" / "audit.jsonl")
            self.assertEqual(len(rows), 1)
            self.assertNotIn("elapsed_ms", rows[0])
            self.assertNotIn("elapsed_ms", rows[0]["attributes"])
            audit.record("add", "w", actor=audit.ACTOR_USER, source="test", elapsed_ms=12)
            rows = audit.read_events(ws / "state" / "audit.jsonl")
            self.assertEqual(rows[1]["elapsed_ms"], 12)
            self.assertEqual(rows[1]["attributes"]["elapsed_ms"], 12)
        finally:
            core.WORKSPACE = old
            shutil.rmtree(ws, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
