#!/usr/bin/env python3
"""NTP 时钟接线回归：门禁、子命令转发、来源/健康计数展示、dry-run 零写缓存。

这些用例不打公网：时钟层一律用 ``mock.patch`` 替身，只读临时工作区；
唯一的子进程用例只测「门禁在碰时钟之前就拒绝」，不产生任何网络请求。

运行：
    python -m unittest code.tests.test_clock_wiring -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_clock  # noqa: E402
import rtc_core as core  # noqa: E402
from test_rtc import RTC, RtcCase, base_routine  # noqa: E402

# 进程内直调 core.main：--now 门禁只认进程环境里的 RTC_TEST。
os.environ.setdefault("RTC_TEST", "1")

FIXTURE_NOW = "2026-11-18T06:00:00+08:00"
_FIXTURE_DT = datetime(2026, 11, 18, 6, 0, tzinfo=timezone(timedelta(hours=8)))

FAKE_INFO = {
    "source": "cache",
    "cache": True,
    "offset": 0.012,
    "sourceIp": "203.0.113.10",
    "syncedAt": "2026-11-18T05:59:55+08:00",
    "staleSec": 3,
    "ok": 78,
    "fail": 2,
    "backoff": 0,
}


def _run_main(argv: list[str]) -> tuple[int, str, str]:
    """进程内跑 main，捕获 stdout / stderr。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = core.main(argv)
    return rc, out.getvalue(), err.getvalue()


class FakeClockMixin:
    """把时钟层换成替身：不读缓存、不探网络、不写缓存。"""

    def patch_clock(self, info: dict | None = None):
        patches = [
            mock.patch.object(rtc_clock, "set_workspace", lambda path: None),
            mock.patch.object(rtc_clock, "set_test_now", lambda iso, **kw: None),
            mock.patch.object(rtc_clock, "now", lambda tz=None: _FIXTURE_DT),
            mock.patch.object(rtc_clock, "utcnow", lambda: _FIXTURE_DT.astimezone(UTC)),
            mock.patch.object(rtc_clock, "timestamp", lambda: _FIXTURE_DT.timestamp()),
            mock.patch.object(rtc_clock, "state_info", lambda: dict(FAKE_INFO if info is None else info)),
            mock.patch.object(rtc_clock, "sync", lambda *, force=False: {}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return patches


class TestFakeTimeGate(RtcCase):
    """--now 门禁：非测试环境、又没显式放行，必须在碰时钟之前拒绝。"""

    def test_now_rejected_without_test_mode_or_flag(self):
        env = dict(os.environ)
        env.pop("RTC_TEST", None)
        cmd = [
            sys.executable,
            str(RTC),
            "--workspace",
            str(self.ws),
            "plan",
            "--now",
            FIXTURE_NOW,
        ]
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=env)
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("拒绝使用伪造时间", p.stderr)
        self.assertEqual(p.stdout, "")
        # 拒绝路径零写入：账本 / 历史 / 审计都不该落盘。
        self.assertFalse((self.ws / "state" / "alarms.json").exists())
        self.assertFalse((self.ws / "state" / "history.db").exists())


class TestClockSubcommand(RtcCase, FakeClockMixin):
    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())
        self.patch_clock()

    def test_clock_forwards_json_refresh_all(self):
        captured: dict[str, bool] = {}

        def fake_cmd_clock(args: argparse.Namespace) -> int:
            captured["json"] = bool(getattr(args, "json", False))
            captured["refresh"] = bool(getattr(args, "refresh", False))
            captured["all"] = bool(getattr(args, "all", False))
            return 0

        with mock.patch.object(rtc_clock, "cmd_clock", side_effect=fake_cmd_clock):
            rc, out, err = _run_main(["clock", "--json", "--refresh", "--all"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(captured, {"json": True, "refresh": True, "all": True})

    def test_clock_default_is_read_cache(self):
        captured: dict[str, bool] = {}

        def fake_cmd_clock(args: argparse.Namespace) -> int:
            captured["json"] = bool(getattr(args, "json", False))
            captured["refresh"] = bool(getattr(args, "refresh", False))
            captured["all"] = bool(getattr(args, "all", False))
            return 0

        with mock.patch.object(rtc_clock, "cmd_clock", side_effect=fake_cmd_clock):
            rc, _, err = _run_main(["clock"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(captured, {"json": False, "refresh": False, "all": False})


class TestClockDisplay(RtcCase, FakeClockMixin):
    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())
        self.patch_clock()

    def test_now_json_always_carries_calibrated_flag(self):
        """缝 B 契约（OpenPrism#266 /api/tzinfo 消费）：now --json 的 clock.calibrated 必含不缺省。

        校准态正常时恒为 True（state_info 缺 calibrated 由 _clock_info setdefault 兜底）；
        降级路径（时钟层不可用 → False + local-clock）已在 TestFailClose 单独覆盖。
        """
        rc, out, err = _run_main(["--workspace", str(self.ws), "now", "--json", "--now", FIXTURE_NOW])
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertIsInstance(data["clock"]["calibrated"], bool)
        self.assertIs(data["clock"]["calibrated"], True)

    def test_now_json_reports_source_offset_and_health(self):
        rc, out, err = _run_main(["--workspace", str(self.ws), "now", "--json", "--now", FIXTURE_NOW])
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        clock = data["clock"]
        self.assertEqual(clock["source"], "cache")
        self.assertIs(clock["cache"], True)
        self.assertEqual(clock["offset"], 0.012)
        self.assertEqual(clock["ok"], 78)
        self.assertEqual(clock["fail"], 2)
        self.assertEqual(clock["backoff"], 0)

    def test_status_json_reports_clock_block(self):
        ws = ["--workspace", str(self.ws)]
        rc, _, err = _run_main([*ws, "plan", "--now", FIXTURE_NOW])
        self.assertEqual(rc, 0, err)
        rc, out, err = _run_main([*ws, "status", "--json"])
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["clock"]["source"], "cache")
        self.assertEqual(data["clock"]["offset"], 0.012)

    def test_now_text_shows_clock_line(self):
        rc, out, err = _run_main(["--workspace", str(self.ws), "now", "--now", FIXTURE_NOW])
        self.assertEqual(rc, 0, err)
        self.assertIn("时钟  cache", out)
        self.assertIn("offset 0.012", out)
        self.assertIn("ok=78", out)
        self.assertIn("fail=2", out)
        self.assertIn("backoff=0", out)

    def test_missing_health_counts_do_not_crash(self):
        lean = {"source": "ntp", "offset": -0.004}
        self.patch_clock(info=lean)
        rc, out, err = _run_main(["--workspace", str(self.ws), "now", "--json", "--now", FIXTURE_NOW])
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["clock"]["source"], "ntp")
        self.assertEqual(data["clock"]["offset"], -0.004)
        for key in ("ok", "fail", "backoff"):
            self.assertNotIn(key, data["clock"])
        rc, out, err = _run_main(["--workspace", str(self.ws), "now", "--now", FIXTURE_NOW])
        self.assertEqual(rc, 0, err)
        self.assertIn("时钟  ntp", out)
        self.assertNotIn("ok=", out)


class TestFailClose(RtcCase, FakeClockMixin):
    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())
        self.patch_clock()

    def test_now_read_degrades_uncalibrated_when_clock_unavailable(self):
        with mock.patch.object(rtc_clock, "now", side_effect=rtc_clock.ClockUnavailable("no source")):
            rc, out, err = _run_main(["--workspace", str(self.ws), "now", "--json"])
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertFalse(data["clock"]["calibrated"])
        self.assertEqual(data["clock"]["source"], "local-clock")
        self.assertTrue(any("未校准" in w for w in data["warnings"]))

    def test_write_plan_fails_closed_when_clock_unavailable(self):
        alarms = self.ws / "state" / "alarms.json"
        before = alarms.read_bytes() if alarms.exists() else None
        with mock.patch.object(rtc_clock, "now", side_effect=rtc_clock.ClockUnavailable("no source")):
            rc, _, err = _run_main(["--workspace", str(self.ws), "plan"])
        self.assertEqual(rc, 3)
        self.assertIn("拒绝使用本机时间", err)
        after = alarms.read_bytes() if alarms.exists() else None
        self.assertEqual(after, before)


class TestDryRunCacheUntouched(RtcCase, FakeClockMixin):
    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())
        self.patch_clock()

    def test_due_dry_run_does_not_rewrite_cache(self):
        cache = self.ws / "state" / "ntp-cache.json"
        sentinel = b'{"sentinel": true}'
        cache.write_bytes(sentinel)
        before = cache.read_bytes()
        rc, _, err = _run_main(["--workspace", str(self.ws), "due", "--dry-run", "--now", FIXTURE_NOW])
        self.assertEqual(rc, 0, err)
        self.assertEqual(cache.read_bytes(), before)
        self.assertEqual(cache.read_bytes(), sentinel)


class TestNoProductionNowResidue(unittest.TestCase):
    """静态口径：生产 code/ 根目录不得再残留 datetime.now(（时钟本体除外）。"""

    def test_no_datetime_now_in_production(self):
        code_dir = REPO / "code"
        leftovers: list[str] = []
        for f in code_dir.glob("*.py"):
            if f.name == "rtc_clock.py":
                continue
            text = f.read_text(encoding="utf-8")
            if "datetime.now(" in text:
                leftovers.append(f.name)
        self.assertEqual(leftovers, [], f"残留 datetime.now(：{leftovers}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
