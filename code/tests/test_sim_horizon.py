#!/usr/bin/env python3
"""长期模拟人生回归 harness 的可控小规模验证（#269）。

只验证 10/30/50/100 年跨度推导、跨年/闰日/多年 DST 里程碑生成与 2 天冒烟实跑；
30/50/100 年全量逐日实跑属于手工压测，不进常规 CI（见 tools/sim/README.md）。

运行：
    python -m unittest discover -s code/tests -p 'test_sim*.py'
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
from datetime import date
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tools" / "sim"))

from test_rtc import db_ledger_file  # noqa: E402

import install  # noqa: E402


class SimHorizonTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # rtc10y 导入时会设 RTC_TEST=1；只记录它实际改动/删除的键，
        # 离开本测试模块时按差异还原，避免抹掉同进程其它用例新增的环境变量。
        before = dict(os.environ)
        import rtc10y

        cls.sim = rtc10y
        cls._env_restore: dict[str, str | None] = {}
        for key in set(os.environ) | set(before):
            if os.environ.get(key) != before.get(key):
                cls._env_restore[key] = before.get(key)  # None 表示原先不存在

    @classmethod
    def tearDownClass(cls) -> None:
        for key, old_value in cls._env_restore.items():
            if old_value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_value

    def test_teardown_class_only_reverts_env_keys_changed_on_import(self):
        marker = "RTC_SIM_HORIZON_MARKER"
        env_before = dict(os.environ)
        os.environ[marker] = "keep"
        try:
            type(self).tearDownClass()
            self.assertEqual(os.environ.get(marker), "keep", "tearDownClass 不得抹掉其它用例新增的环境变量")
        finally:
            os.environ.clear()
            os.environ.update(env_before)

    def test_sim_years_end_supports_long_horizons_and_leap_start(self):
        start = date(2026, 12, 22)
        self.assertEqual(self.sim.sim_years_end(start, 10), date(2036, 12, 21))
        self.assertEqual(self.sim.sim_years_end(start, 30), date(2056, 12, 21))
        self.assertEqual(self.sim.sim_years_end(start, 50), date(2076, 12, 21))
        self.assertEqual(self.sim.sim_years_end(start, 100), date(2126, 12, 21))
        self.assertEqual(self.sim.sim_years_end(date(2028, 2, 29), 1), date(2029, 2, 27))
        with self.assertRaises(ValueError):
            self.sim.sim_years_end(start, 0)

    def test_milestone_dates_cover_multiyear_dst_leap_and_new_year(self):
        start = date(2026, 12, 22)
        end = self.sim.sim_years_end(start, 30)
        m = self.sim.milestone_dates(start, end, dst_ny=True, limit_per_kind=0)
        self.assertEqual(set(m), {"new_year", "leap_day", "dst_gap", "dst_dup"})
        self.assertEqual(m["new_year"][0], "2027-01-01")
        self.assertEqual(m["new_year"][-1], "2056-01-01")
        self.assertEqual(len(m["new_year"]), 30)
        self.assertEqual(
            m["leap_day"],
            [f"{y}-02-29" for y in (2028, 2032, 2036, 2040, 2044, 2048, 2052, 2056)],
        )
        self.assertEqual(m["dst_gap"][0], self.sim._nth_sunday(2027, 3, 2).isoformat())
        self.assertEqual(m["dst_gap"][-1], self.sim._nth_sunday(2056, 3, 2).isoformat())
        self.assertEqual(m["dst_dup"][0], self.sim._nth_sunday(2027, 11, 1).isoformat())
        self.assertEqual(m["dst_dup"][-1], self.sim._nth_sunday(2056, 11, 1).isoformat())
        self.assertEqual(len(m["dst_gap"]), 30)
        self.assertEqual(len(m["dst_dup"]), 30)
        for kind, dates in m.items():
            self.assertTrue(all(start.isoformat() <= d <= end.isoformat() for d in dates), kind)

    def test_milestone_dates_skip_non_leap_century_and_respect_sample_limit(self):
        start = date(2026, 12, 22)
        end = self.sim.sim_years_end(start, 100)
        full = self.sim.milestone_dates(start, end, dst_ny=True, limit_per_kind=0)
        self.assertNotIn("2100-02-29", full["leap_day"])
        self.assertIn("2096-02-29", full["leap_day"])
        self.assertIn("2104-02-29", full["leap_day"])
        self.assertEqual(len(full["leap_day"]), 24)
        sampled = self.sim.milestone_dates(start, end, dst_ny=True, limit_per_kind=8)
        for kind, dates in sampled.items():
            self.assertLessEqual(len(dates), 8, kind)
            self.assertEqual(dates[0], full[kind][0], kind)
            self.assertEqual(dates[-1], full[kind][-1], kind)
        plain = self.sim.milestone_dates(start, end, dst_ny=False, limit_per_kind=4)
        self.assertEqual(set(plain), {"new_year", "leap_day"})

    def test_sim_years_for_end_matches_sim_years_end_and_validates_order(self):
        start = date(2026, 12, 22)
        for years in (1, 10, 30, 50, 100):
            self.assertEqual(self.sim.sim_years_for_end(start, self.sim.sim_years_end(start, years)), years)
        self.assertEqual(self.sim.sim_years_for_end(date(2028, 2, 29), date(2029, 2, 27)), 1)
        self.assertEqual(self.sim.sim_years_for_end(start, date(2036, 12, 22)), 11)
        self.assertEqual(self.sim.sim_years_for_end(start, start), 1)
        with self.assertRaises(ValueError):
            self.sim.sim_years_for_end(date(2036, 12, 21), start)

    def test_sample_dates_limit_contract(self):
        dates = [date(2027 + i, 1, 1) for i in range(30)]
        self.assertEqual(self.sim._sample_dates(dates, 0), dates)
        self.assertEqual(self.sim._sample_dates(dates, 100), dates)
        self.assertEqual(self.sim._sample_dates(dates, 1), [dates[0]])
        for limit in (2, 3, 8):
            sampled = self.sim._sample_dates(dates, limit)
            self.assertEqual(len(sampled), limit)
            self.assertEqual(sampled[0], dates[0])
            self.assertEqual(sampled[-1], dates[-1])
        milestone = self.sim.milestone_dates(
            date(2026, 12, 22), date(2056, 12, 21), dst_ny=True, limit_per_kind=1
        )
        for kind, values in milestone.items():
            self.assertEqual(len(values), 1, kind)
            self.assertEqual(
                values[0],
                self.sim.milestone_dates(
                    date(2026, 12, 22), date(2056, 12, 21), dst_ny=True, limit_per_kind=0
                )[kind][0],
                kind,
            )

    def test_cli_years_defaults_and_exclusivity(self):
        base = ["rtc10y.py", "--world", "w", "--profile", "baseline", "--src-ws", "unused"]
        with (
            patch.object(self.sim, "World") as world_cls,
            patch.object(sys, "argv", [*base, "--years", "30", "--start", "2026-12-22"]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            world_cls.return_value.name = "w"
            world_cls.return_value.sim_t0 = 0.0
            self.sim.main()
        args = world_cls.call_args.args[0]
        self.assertEqual((args.start, args.end, args.years), ("2026-12-22", "2056-12-21", 30))

        with (
            patch.object(self.sim, "World") as world_cls,
            patch.object(sys, "argv", [*base, "--start", "2026-12-22"]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            world_cls.return_value.name = "w"
            world_cls.return_value.sim_t0 = 0.0
            self.sim.main()
        args = world_cls.call_args.args[0]
        self.assertEqual((args.start, args.end, args.years), ("2026-12-22", "2036-12-21", 10))

        with (
            patch.object(sys, "argv", [*base, "--years", "30", "--end", "2056-12-21"]),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as cm:
                self.sim.main()
            self.assertEqual(cm.exception.code, 2)

    def test_cli_end_derives_years_and_validates_order(self):
        base = ["rtc10y.py", "--world", "w", "--profile", "baseline", "--src-ws", "unused"]
        for start, end, expected in (
            ("2026-12-22", "2036-12-21", 10),
            ("2028-02-29", "2029-02-27", 1),
            ("2026-12-22", "2056-12-21", 30),
        ):
            with (
                patch.object(self.sim, "World") as world_cls,
                patch.object(sys, "argv", [*base, "--start", start, "--end", end]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                world_cls.return_value.name = "w"
                world_cls.return_value.sim_t0 = 0.0
                self.sim.main()
            args = world_cls.call_args.args[0]
            self.assertEqual((args.start, args.end, args.years), (start, end, expected))

        err = io.StringIO()
        with (
            patch.object(sys, "argv", [*base, "--start", "2026-12-22", "--end", "2026-12-21"]),
            contextlib.redirect_stderr(err),
        ):
            with self.assertRaises(SystemExit) as cm:
                self.sim.main()
            self.assertEqual(cm.exception.code, 2)
            self.assertIn("不能早于", err.getvalue())

        with (
            patch.object(sys, "argv", [*base, "--start", "2026-12-22", "--end", "not-a-date"]),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as cm:
                self.sim.main()
            self.assertEqual(cm.exception.code, 2)

    def test_controlled_smoke_run_with_30_year_horizon(self):
        """2 天实跑 + 30 年跨度 setup / 里程碑收尾检查：覆盖 DST、闰日与跨年，不塞全量进 CI。"""
        base = Path(tempfile.mkdtemp(prefix="rtc-sim-horizon-"))
        try:
            ws = base / "src-ws"
            args = Namespace(
                workspace=str(ws),
                harness_scripts_dir=str(base / "scripts"),
                harness_skills_dir=str(base / "skills"),
                code_src=None,
                tz_offset="+08:00",
                dry_run=False,
                setup_cron=False,
                no_ics=True,
                no_git=True,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(install.run(args), 0, buf.getvalue())
            # 合成空账本，让全新脚手架也能跑长期模拟 harness（无需真实宿主工作区）。
            (ws / "state").mkdir(parents=True, exist_ok=True)
            (ws / "state" / "backups").mkdir(parents=True, exist_ok=True)
            (ws / "state" / "jscalendar.json").write_text(
                json.dumps({"events": []}, ensure_ascii=False), encoding="utf-8"
            )
            db_ledger_file(ws).write_text(json.dumps({"windows": []}, ensure_ascii=False), encoding="utf-8")
            routine_before = (ws / "rules" / "routines.json").read_bytes()
            out = base / "out"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO / "tools" / "sim" / "rtc10y.py"),
                    "--world",
                    "smoke",
                    "--profile",
                    "dst_ny",
                    "--seed",
                    "7",
                    "--start",
                    "2026-12-22",
                    "--years",
                    "30",
                    "--max-days",
                    "2",
                    "--milestone-limit",
                    "3",
                    "--src-ws",
                    str(ws),
                    "--out",
                    str(out),
                    "--backup-root",
                    str(base / "backups"),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=180,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout[-1500:] + proc.stderr[-1500:])
            self.assertEqual(
                (ws / "rules" / "routines.json").read_bytes(),
                routine_before,
                "模拟只读复制源工作区，不得改动源文件",
            )
            summary = json.loads((out / "smoke" / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["horizon_years"], 30)
            self.assertEqual(summary["horizon_end"], "2056-12-21")
            self.assertEqual(summary["days"], 2)
            self.assertTrue(summary["smoke_truncated"])
            self.assertIn("不构成长期行为证明", summary["milestone_checks_note"])
            self.assertIn("不构成行为证明", (out / "smoke" / "summary.md").read_text(encoding="utf-8"))
            self.assertEqual(set(summary["milestones"]), {"new_year", "leap_day", "dst_gap", "dst_dup"})
            for kind, dates in summary["milestones"].items():
                self.assertLessEqual(len(dates), 3, kind)
                self.assertTrue(dates, kind)
            bad_checks = [c for c in summary["checks"] if c["rc"] not in (0, 3)]
            self.assertEqual(bad_checks, [], f"收尾检查失败: {bad_checks[:3]}")
            bad_anoms = [
                a for a in summary["anomalies_sample"] if a["kind"] in ("fatal-day", "verify", "traceback")
            ]
            self.assertEqual(bad_anoms, [], f"冒烟出现致命异常: {bad_anoms[:3]}")
        finally:
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
