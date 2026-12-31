#!/usr/bin/env python3
"""#181 回归：投递面跟工作区时区走，三入口的 RTC_NOW 同口径。

钉住四件事：

1. `delivery` 不带 `--date` 时取的是**工作区时区**的今天，不是硬编码 +08:00；
2. `delivery-record --at` 不带偏移时按工作区时区解释（DST 跟随），带了就原样保留；
3. `RTC_NOW` 在 rtc_plan / rtc_wake（due 入口）/ rtc_report 三入口行为一致：正常值同日期，非法值退 3；
4. 东八区（旧口径）下输出逐字节不变。

运行：
    python -m unittest code.tests.test_delivery_tz -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
import rtc_core as core  # noqa: E402

RTC = REPO / "code" / "rtc.py"
ENV = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")
NY = ZoneInfo("America/New_York")
SH = ZoneInfo("Asia/Shanghai")


def _routine(**over: object) -> dict[str, object]:
    r: dict[str, object] = {
        "version": 1,
        "timezone": "Asia/Shanghai",
        "tzOffset": "+08:00",
        "dateTypes": {"workday": [1, 2, 3, 4, 5], "weekend": [0, 6], "holidayOverrides": []},
        "alarmWindows": [],
        "rollcalls": [],
        "phases": [],
    }
    r.update(over)
    return r


class _Workspace(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-delivery-tz-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()
        self._prev_ws = core.WORKSPACE

    def tearDown(self) -> None:
        core.set_workspace(self._prev_ws)
        shutil.rmtree(self.ws, ignore_errors=True)

    def write_routine(self, routine: dict[str, object]) -> None:
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(routine, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def write_log(self, rows: list[dict[str, object]]) -> None:
        (self.ws / "state" / "delivery.log").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
        )

    def log_rows(self) -> list[dict[str, object]]:
        path = self.ws / "state" / "delivery.log"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def cli(self, *args: str, env: dict[str, str] | None = None) -> tuple[int, str, str]:
        p = subprocess.run(
            [sys.executable, str(RTC), "--workspace", str(self.ws), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=ENV if env is None else env,
        )
        return p.returncode, p.stdout, p.stderr


class DeliveryDefaultDateCase(_Workspace):
    """`delivery` 的默认「今天」必须跟工作区时区。"""

    def setUp(self) -> None:
        super().setUp()
        self.write_routine(_routine(timezone="America/New_York", tzOffset=None))
        self.write_log(
            [
                {"at": "2026-12-05T23:10:00-05:00", "window": "late", "target": "wx", "result": "ok"},
                {"at": "2026-12-06T08:00:00-05:00", "window": "wake", "target": "wx", "result": "ok"},
            ]
        )

    def _run(self, *args: str, at: datetime) -> tuple[int, str, str]:
        """固定注入时刻：真实时钟跑不出稳定断言。"""
        core.set_workspace(self.ws)
        with patch.object(core, "now_for", lambda routine: at):
            buf, errbuf = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(errbuf):
                rc = core.cmd_delivery(argparse.Namespace(date=None, json="--json" in args))
        return rc, buf.getvalue(), errbuf.getvalue()

    def test_named_zone_takes_local_today(self):
        # 纽约 12-05 23:30 = 上海 12-06 12:30：硬编码 +08:00 会取到 12-06，错一天
        rc, out, err = self._run(at=datetime(2026, 12, 5, 23, 30, tzinfo=NY))
        self.assertEqual(rc, 0, err)
        self.assertIn("2026-12-05  投递 1 条", out)
        self.assertNotIn("2026-12-06", out, "默认日期跟着工作区时区，不是东八区")

    def test_json_view_uses_local_today(self):
        rc, out, err = self._run("--json", at=datetime(2026, 12, 5, 23, 30, tzinfo=NY))
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["date"], "2026-12-05")
        self.assertEqual(data["total"], 1)

    def test_explicit_date_wins_over_clock(self):
        core.set_workspace(self.ws)
        with patch.object(core, "now_for", lambda routine: datetime(2026, 12, 5, 23, 30, tzinfo=NY)):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = core.cmd_delivery(argparse.Namespace(date="2026-12-06", json=False))
        self.assertEqual(rc, 0)
        self.assertIn("2026-12-06  投递 1 条", buf.getvalue())


class DeliveryRecordAtCase(_Workspace):
    """回执的 at 偏移必须与 due 同源：没有偏移就按工作区时区解释。"""

    def setUp(self) -> None:
        super().setUp()
        self.write_routine(_routine(timezone="America/New_York", tzOffset=None))

    def test_at_without_offset_uses_workspace_tz_and_follows_dst(self):
        rc, out, err = self.cli(
            "delivery-record", "--target", "wx", "--result", "ok", "--at", "2026-12-05T07:00"
        )
        self.assertEqual(rc, 0, err)
        expected = "2026-12-05T07:00:00-05:00[America/New_York]"
        self.assertEqual(self.log_rows()[0]["at"], expected, "12 月按 EST")

        rc, out, err = self.cli(
            "delivery-record", "--target", "wx", "--result", "ok", "--at", "2026-07-05T07:00"
        )
        self.assertEqual(rc, 0, err)
        expected = "2026-07-05T07:00:00-04:00[America/New_York]"
        self.assertEqual(self.log_rows()[1]["at"], expected, "7 月按 EDT，不是固定偏移")

    def test_at_with_offset_is_preserved(self):
        rc, out, err = self.cli(
            "delivery-record", "--target", "wx", "--result", "fail", "--at", "2026-12-05T07:00:00+08:00"
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.log_rows()[0]["at"], "2026-12-05T07:00:00+08:00")

    def test_explicit_offset_does_not_require_routine(self):
        """时刻表坏了也要能记回执：显式偏移不依赖工作区时区。"""
        (self.ws / "rules" / "routines.json").unlink()
        rc, out, err = self.cli(
            "delivery-record", "--target", "wx", "--result", "ok", "--at", "2026-12-05T07:00:00+08:00"
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.log_rows()[0]["at"], "2026-12-05T07:00:00+08:00")


class RtcNowCase(_Workspace):
    """RTC_NOW 三入口同口径：正常值同日期，非法值都退 3。"""

    NOW = "2026-12-05T23:20:00-05:00"

    def setUp(self) -> None:
        super().setUp()
        self.write_routine(
            _routine(
                timezone="America/New_York",
                tzOffset=None,
                alarmWindows=[
                    {
                        "id": "late",
                        "label": "晚点提醒",
                        "start": "23:30",
                        "end": "23:45",
                        "intervalMin": 5,
                        "expectFires": 1,
                        "oneOff": True,
                        "validFrom": "2026-12-05",
                        "validUntil": "2026-12-05",
                        "ackHints": ["知道了"],
                    }
                ],
            )
        )

    def _run(self, script: str, *args: str, now: str) -> tuple[int, str, str]:
        env = dict(ENV, RTC_WORKSPACE=str(self.ws), RTC_NOW=now)
        # rtc_wake.py 现在是 due 入口 + 唤醒素材双入口（原 rtc_due.py 并入）：
        # due tick 用显式 --due（必须放 argv 首位），唤醒素材才用 --workspace。
        prefix = ["--due"] if script == "rtc_wake.py" else ["--workspace", str(self.ws)]
        p = subprocess.run(
            [sys.executable, str(REPO / "code" / script), *prefix, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )
        return p.returncode, p.stdout, p.stderr

    def test_three_entries_agree_on_date(self):
        rc, out, err = self._run("rtc_plan.py", now=self.NOW)
        self.assertEqual(rc, 0, err)
        state = json.loads((self.ws / "state" / "alarms.json").read_text(encoding="utf-8"))
        self.assertEqual(state["planDate"], "2026-12-05", "plan 按 RTC_NOW 的日期排")

        rc, out, err = self._run("rtc_wake.py", now="2026-12-05T23:31:00-05:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("晚点提醒", out, "due 用同一口径判到期")

        rc, out, err = self._run("rtc_report.py", now=self.NOW)
        self.assertEqual(rc, 0, err)
        self.assertIn("# 早报素材（2026-12-05 生成", out, "report 的「今天」与 plan/due 同日")
        self.assertIn("Yesterday = 2026-12-04", out)

    def test_report_explicit_date_wins_over_rtc_now(self):
        rc, out, err = self._run("rtc_report.py", "--date", "2026-12-01", now=self.NOW)
        self.assertEqual(rc, 0, err)
        self.assertIn("# 早报素材（2026-12-01 生成", out)

    def test_invalid_rtc_now_exits_3_on_all_entries(self):
        for script in ("rtc_plan.py", "rtc_wake.py", "rtc_report.py"):
            for bad in ("abc", "2026-13-99T99:99", "2026-12-05T09:00:00+99:00"):
                with self.subTest(script=script, bad=bad):
                    rc, out, err = self._run(script, now=bad)
                    self.assertEqual(rc, 3, f"{script}: {err}")
                    self.assertEqual(out, "")
                    self.assertNotIn("Traceback", err)
                    self.assertTrue(err.strip(), "非法值要留一句诊断，不能静默")


class ShanghaiByteIdenticalCase(_Workspace):
    """东八区旧口径：输出逐字节不变（#181 不得改文案与格式）。"""

    def setUp(self) -> None:
        super().setUp()
        self.write_routine(_routine())
        self.write_log(
            [
                {"at": "2026-11-17T07:00:00+08:00", "window": "wake", "target": "weixin", "result": "ok"},
                {
                    "at": "2026-11-17T09:00:00+08:00",
                    "window": "report",
                    "target": "hermes",
                    "result": "fail",
                    "error": "boom",
                },
                {"at": "2026-11-18T07:00:00+08:00", "window": "wake", "target": "weixin", "result": "ok"},
            ]
        )

    def test_plain_text_output_unchanged(self):
        core.set_workspace(self.ws)
        with patch.object(core, "now_for", lambda routine: datetime(2026, 11, 17, 9, 30, tzinfo=SH)):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = core.cmd_delivery(argparse.Namespace(date=None, json=False))
        self.assertEqual(rc, 0)
        self.assertEqual(
            buf.getvalue(),
            "2026-11-17  投递 2 条：成功 1 · 失败 1\n  09:00  report → hermes  boom\n",
        )

    def test_record_at_without_offset_keeps_plus_0800(self):
        rc, out, err = self.cli(
            "delivery-record", "--target", "wx", "--result", "ok", "--at", "2026-11-17T07:00"
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.log_rows()[-1]["at"], "2026-11-17T07:00:00+08:00[Asia/Shanghai]")


class LegacyFixedOffsetCase(_Workspace):
    """只有 tzOffset 的旧配置：仍按该固定偏移解释，不因改造而漂移。"""

    def setUp(self) -> None:
        super().setUp()
        self.write_routine(_routine(timezone=None, tzOffset="-05:00"))

    def test_at_without_offset_uses_legacy_offset(self):
        rc, out, err = self.cli(
            "delivery-record", "--target", "wx", "--result", "ok", "--at", "2026-12-05T07:00"
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.log_rows()[0]["at"], "2026-12-05T07:00:00-05:00")


if __name__ == "__main__":
    unittest.main(verbosity=2)
