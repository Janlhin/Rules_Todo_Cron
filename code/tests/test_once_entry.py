#!/usr/bin/env python3
"""rtc_once.py（一次性提醒入口）的边界与分派用例。

覆盖：plan/due 互斥（只登记 + 跑 plan --force，绝不跑 due）、参数与
文件缺失的拒绝分支、重复窗口、坏账本、plan 失败回滚、既有运行时字段合并。
用子进程跑真实 CLI；只有「plan 失败回滚」一条在进程内替身 subprocess。

运行：
    python -m unittest code.tests.test_once_entry -v
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_core as core  # noqa: E402
import rtc_once as once  # noqa: E402
from test_rtc import ENV, RtcCase, base_routine  # noqa: E402

ONCE = REPO / "code" / "rtc_once.py"


def invoke_once(ws: Path, *argv: str):
    """在给定工作区跑一次 rtc_once.py（子进程），返回 (rc, stdout, stderr)。"""
    cmd = [sys.executable, str(ONCE), *argv, "--workspace", str(ws)]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=ENV,
    )
    return proc.returncode, proc.stdout, proc.stderr


class _OnceCase(RtcCase):
    """rtc_once.py 用例的共同底座：子进程跑入口 + 读回时刻表窗口。"""

    def run_once(self, *argv: str):
        return invoke_once(self.ws, *argv)

    def routine_windows(self) -> list[dict]:
        routines = json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))
        return routines["alarmWindows"]

    def register(self, at: str, label: str, today: str, *extra: str) -> str:
        """用 rtc_once.py 登记一条一次性提醒，返回窗口 id。"""
        rc, out, err = self.run_once(at, label, "--date", today, *extra)
        self.assertEqual(rc, 0, err)
        self.assertIn("已登记", out)
        return f"once-{at.replace(':', '')}-{today.replace('-', '')}"


class TestOnceEntry(_OnceCase):
    """rtc_once.py 写入口：登记一条 oneOff，随后只跑 plan，不碰 due。"""

    def test_registers_oneoff_and_never_runs_due(self):
        """成功路径：写 oneOff 窗口、跑 plan --force；不触发 due，响铃计数不涨。"""
        routine = base_routine()
        self.write_routine(routine)

        # 日历日以时刻表时区为准（plan 也按此时区出账）；不能用 runner 本地 date.today()，
        # 否则跨时区 / 日界时会被 plan 当成过期窗口剪掉。
        app_today = core.now_for(routine).date()
        today = app_today.isoformat()
        rc, _, err = self.cli("plan", now=f"{today}T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        before = self.window("wake")
        wid = f"once-1500-{app_today.strftime('%Y%m%d')}"
        rc, out, err = self.run_once("15:00", "寄材料", "--ack", "知道了", "--date", today)
        self.assertEqual(rc, 0, err)
        self.assertIn("已登记", out)
        self.assertIn(wid, out)
        self.assertIn("不会手动触发 due", out, "入口必须声明不跑 due")
        self.assertIn(
            "窗口 15:00–15:05，最迟约 15:07 前发出（rtc-due 每 5 分钟一次）",
            out,
            "#296/#297 H：成功输出必须如实给出投递时延口径，不承诺准点",
        )
        self.assertNotIn("被 RTC 之外", err, "程序自己写完又盖章，不该报成手改")

        window = next(w for w in self.routine_windows() if w["id"] == wid)
        self.assertTrue(window["oneOff"])
        self.assertEqual(window["expectFires"], 1)
        self.assertEqual(window["ackHints"], ["知道了"])
        self.assertEqual((window["validFrom"], window["validUntil"]), (today, today))

        after = self.window("wake")
        self.assertEqual(after.get("fireCount"), before.get("fireCount"), "跑了 due 才会涨计数")
        self.assertEqual(after.get("state"), before.get("state"), "入口不许推进响铃状态")

    def test_bad_time_rejected(self):
        """非法时刻 / 非支持短语：拒绝，退出码 2，时刻表不动。"""
        self.write_routine(base_routine())
        raw = (self.ws / "rules" / "routines.json").read_bytes()
        for bad in ("25:00", "11:61", "abc"):
            with self.subTest(bad=bad):
                rc, _, err = self.run_once(bad, "测试")
                self.assertEqual(rc, 2)
                self.assertTrue(
                    "24 小时制" in err or "无法识别的时间短语" in err,
                    f"unexpected rejection message: {err}",
                )
                self.assertEqual((self.ws / "rules" / "routines.json").read_bytes(), raw)

    def test_missing_routine_rejected(self):
        """时刻表文件不存在：拒绝，退出码 2。"""
        rc, _, err = self.run_once("15:00", "测试")
        self.assertEqual(rc, 2)
        self.assertIn("找不到时刻表", err)

    def test_window_min_out_of_range_rejected(self):
        """--window-min 必须在 5..30 之间：窄于一个 tick（5 分钟）一律拒绝。"""
        self.write_routine(base_routine())
        for bad in ("0", "1", "4", "31"):
            with self.subTest(bad=bad):
                rc, _, err = self.run_once("15:00", "测试", "--window-min", bad)
                self.assertEqual(rc, 2)
                self.assertIn("window-min", err)

    def test_window_min_at_tick_width_accepted(self):
        """--window-min 5（= 一个 tick）是最小合法值：落地就是 5 分钟宽的窗口。"""
        self.write_routine(base_routine())
        today = core.now_for(base_routine()).date().isoformat()
        wid = self.register("15:00", "边界", today, "--window-min", "5")
        window = next(w for w in self.routine_windows() if w["id"] == wid)
        self.assertEqual((window["start"], window["end"]), ("15:00", "15:05"))

    def test_duplicate_window_rejected(self):
        """同一时刻同一日期的窗口已存在：拒绝，不重复追加。

        夹具按当前默认宽度（一个 tick = 5 分钟）写成 15:00–15:05；去重只看 id，
        宽度不参与判定，但夹具跟着默认值走，免得读用例的人以为默认还是 4 分钟。
        """
        routine = base_routine()
        routine["alarmWindows"].append(
            {
                "id": "once-1500-20261118",
                "label": "旧提醒",
                "start": "15:00",
                "end": "15:05",
                "intervalMin": 5,
                "expectFires": 1,
                "oneOff": True,
                "ackHints": ["知道了"],
                "validFrom": "2026-11-18",
                "validUntil": "2026-11-18",
            }
        )
        self.write_routine(routine)
        rc, _, err = self.run_once("15:00", "重复", "--date", "2026-11-18")
        self.assertEqual(rc, 2)
        self.assertIn("已存在", err)
        self.assertEqual(len(self.routine_windows()), 2, "重复窗口被追加了")

    def test_malformed_ledger_is_read_as_empty_then_plan_rejects(self):
        """坏账本：入口读旧状态失败按空处理；子进程 plan 不认坏账本，回滚时刻表。"""
        self.write_routine(base_routine())
        raw = (self.ws / "rules" / "routines.json").read_bytes()
        (self.ws / "state" / "alarms.json").write_text("{不是 JSON", encoding="utf-8")
        rc, _, err = self.run_once("15:00", "坏账本", "--date", "2026-11-18")
        self.assertEqual(rc, 2)
        self.assertIn("回滚", err)
        self.assertEqual((self.ws / "rules" / "routines.json").read_bytes(), raw, "坏账本场景回滚不彻底")

    def test_plan_failure_rolls_back_routine(self):
        """plan --force 失败：回滚时刻表，退出码 2，不留脏配置。"""
        self.write_routine(base_routine())
        raw = (self.ws / "rules" / "routines.json").read_bytes()
        fake = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="plan boom")
        argv = [str(ONCE), "15:00", "测试", "--workspace", str(self.ws)]
        with patch.object(once.subprocess, "run", return_value=fake), patch.object(sys, "argv", argv):
            rc = once.main()
        self.assertEqual(rc, 2)
        self.assertEqual((self.ws / "rules" / "routines.json").read_bytes(), raw, "plan 失败必须回滚")

    def test_rebuild_keeps_existing_runtime_fields(self):
        """plan --force 重建账本：旧窗口的计数 / 状态 / 确认时间要合并回来，不许复活成 pending。"""
        routine = base_routine()
        self.write_routine(routine)
        today = core.now_for(routine).date().isoformat()
        rc, _, err = self.cli("plan", now=f"{today}T06:00:00+08:00")
        self.assertEqual(rc, 0, err)

        state = self.state()
        for w in state["windows"]:
            w["fireCount"] = 2
            w["state"] = "ringing"
            w["ackedAt"] = f"{today}T07:01:00+08:00"
        (self.ws / "state" / "alarms.json").write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        rc, _, err = self.run_once("15:00", "合并测试", "--date", today)
        self.assertEqual(rc, 0, err)
        wake = self.window("wake")
        self.assertEqual(wake.get("fireCount"), 2, "重建把运行时计数清了")
        self.assertEqual(wake.get("state"), "ringing", "正在响的窗口被打回 pending")
        self.assertEqual(wake.get("ackedAt"), f"{today}T07:01:00+08:00")

    def test_cross_day_does_not_merge_yesterday_state(self):
        """账本停在昨天时，rtc_once 重建今天账本不许把昨天的 acked 盖到今天。"""
        routine = base_routine()
        self.write_routine(routine)
        today = core.now_for(routine).date()
        yesterday = (today - timedelta(days=1)).isoformat()

        rc, _, err = self.cli("plan", now=f"{yesterday}T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        rc, _, err = self.cli("ack", "--window", "wake", "--text", "起了", now=f"{yesterday}T08:01:00+08:00")
        self.assertEqual(rc, 0, err)

        rc, out, err = self.run_once("23:59", "跨日", "--date", today.isoformat())
        self.assertEqual(rc, 0, err)
        self.assertIn("账本已跨日", err)
        wake = self.window("wake")
        self.assertNotEqual(wake.get("state"), "acked", "昨天的确认被合并到了今天")
        self.assertFalse(wake.get("ackedAt"), "昨天的 ackedAt 被合并到了今天")


class TestOnceTickTolerance(_OnceCase):
    """issue #173：宿主 tick 晚半秒启动时，一次性窗口仍要投递；宽限只给 oneOff。

    链路固定为「rtc_once 登记 → plan（受控时刻）→ due（受控时刻）」，每个用例都在
    自己的 tempfile 工作区里跑，不碰真实 state。
    """

    def setUp(self):
        super().setUp()
        self.routine = base_routine()
        self.write_routine(self.routine)
        # rtc_once.py runs its own `plan --force` on the real clock. Put the controlled
        # window two days out so rolling over today's ledger can't feed yesterday's
        # zero-fire history into the due self-check (early morning flake).
        # 夹具用「后天」：若次日就跑受控 due，日切会把今天尚未到点的窗口记成
        # never_fired，触发「昨天起床没响过」的零触发告知，污染静默断言。
        # Skip Monday: plan prints the weekly report then, and plan_at expects silence.
        day = core.now_for(self.routine).date() + timedelta(days=2)
        if day.weekday() == 0:
            day += timedelta(days=1)
        self.today = day.isoformat()

    def plan_at(self, hhmmss: str) -> None:
        rc, out, err = self.cli("plan", "--force", now=f"{self.today}T{hhmmss}+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "", "plan 正常时必须静默")

    def due_at(self, hhmmss: str):
        return self.cli("due", now=f"{self.today}T{hhmmss}+08:00")

    def test_default_window_is_one_tick_and_fires_on_late_tick(self):
        """默认宽度 = 一个 tick（5 分钟）；tick 从 11:35:00.5 起步仍要投递。"""
        wid = self.register("11:31", "出门", self.today)
        window = next(w for w in self.routine_windows() if w["id"] == wid)
        self.assertEqual((window["start"], window["end"]), ("11:31", "11:36"), "默认宽度必须是一个 tick")

        self.plan_at("11:29:00")
        self.assertEqual(self.window(wid)["state"], "pending")

        rc, out, err = self.due_at("11:35:00.500000")
        self.assertEqual(rc, 0, err)
        self.assertIn("出门", out, "tick 晚半秒不能变成漏响")
        self.assertEqual(self.window(wid)["fireCount"], 1)
        self.assertEqual(self.window(wid)["state"], "delivered", "一次性送达即完成")

    def test_exact_end_tick_still_fires(self):
        """对照：tick 正好落在 end（11:35:00 整）时照旧命中。"""
        wid = self.register("11:30", "整点", self.today)
        self.plan_at("11:29:00")

        rc, out, err = self.due_at("11:35:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("整点", out)
        self.assertEqual(self.window(wid)["fireCount"], 1)

    def test_end_plus_half_second_fires_by_grace(self):
        """end 正好是 tick 那一分钟：晚 0.5 秒只能靠 90 秒宽限命中。"""
        wid = self.register("11:30", "宽限", self.today)
        self.plan_at("11:29:00")
        self.assertEqual(self.window(wid)["end"], f"{self.today}T11:35:00+08:00")

        rc, out, err = self.due_at("11:35:00.500000")
        self.assertEqual(rc, 0, err)
        self.assertIn("宽限", out, "结束点宽限没生效，窗口会以 missed/fireCount=0 收场")
        self.assertEqual(self.window(wid)["fireCount"], 1)
        self.assertEqual(self.window(wid)["state"], "delivered")

    def test_plan_just_past_end_keeps_window_pending(self):
        """11:35:01 才生成计划：结束点在宽限内，不能先标成 skipped / late_plan。"""
        wid = self.register("11:30", "宽限", self.today)
        self.plan_at("11:35:01")
        window = self.window(wid)
        self.assertEqual(window["state"], "pending", "宽限内生成的计划不该先判过期")
        self.assertIsNone(window["missedReason"])

        rc, out, err = self.due_at("11:36:00.500000")
        self.assertEqual(rc, 0, err)
        self.assertIn("宽限", out)

    def test_next_tick_is_never_fired_not_backfilled(self):
        """再下一个 tick（11:40:00.5）仍收口为零触发：宽限不是无限制追补。"""
        wid = self.register("11:31", "出门", self.today)
        self.plan_at("11:29:00")

        rc, out, err = self.due_at("11:40:00.500000")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "", "陈旧窗口不许补响")
        window = self.window(wid)
        self.assertEqual(window["state"], "never_fired")
        self.assertEqual(window["missedReason"], "window_expired")
        self.assertEqual(window["fireCount"], 0)

    def test_late_night_window_is_clamped_to_day_end(self):
        """23:5x 的终点被钳到 23:59（已知限制）：宽度不足一个 tick 时靠宽限兜底。

        钳制保留「窗口不跨午夜」的既有约束；代价是 23:56 这类起点落地只有 3 分钟。
        日内最后一个 tick（23:59:00.5）仍要能命中，别让钳制把深夜提醒变成必漏。
        """
        wid = self.register("23:56", "深夜", self.today)
        window = next(w for w in self.routine_windows() if w["id"] == wid)
        self.assertEqual((window["start"], window["end"]), ("23:56", "23:59"), "终点钳到当日末")

        self.plan_at("23:58:00")
        self.assertEqual(self.window(wid)["state"], "pending")

        rc, out, err = self.due_at("23:59:00.500000")
        self.assertEqual(rc, 0, err)
        self.assertIn("深夜", out, "钳短后的窗口在日内最后一个 tick 仍要靠宽限命中")
        self.assertEqual(self.window(wid)["state"], "delivered")

    def test_grace_does_not_apply_to_periodic_window(self):
        """同一 tick 下：到期后 30 秒，周期窗口判 missed，一次性窗口照常响。"""
        routine = base_routine()
        routine["alarmWindows"] = [
            {
                "id": "wake",
                "label": "起床",
                "start": "07:00",
                "end": "07:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["起了"],
            },
            {
                "id": "once-0720",
                "label": "出门",
                "start": "07:20",
                "end": "07:25",
                "intervalMin": 5,
                "expectFires": 1,
                "oneOff": True,
                "ackHints": ["知道了"],
                "validFrom": self.today,
                "validUntil": self.today,
            },
        ]
        self.write_routine(routine)

        rc, _, err = self.cli("plan", now=f"{self.today}T06:00:00+08:00")
        self.assertEqual(rc, 0, err)

        rc, out, err = self.due_at("07:25:00.500000")
        self.assertEqual(rc, 0, err)
        self.assertIn("出门", out, "一次性窗口应吃到 90 秒宽限")
        self.assertNotIn("起床", out, "周期窗口过了 end 就是过了，不能沾宽限")
        self.assertEqual(self.window("once-0720")["state"], "delivered")
        wake = self.window("wake")
        self.assertEqual(wake["state"], "never_fired", "周期窗口 end 之后 30 秒仍收口为零触发")
        self.assertEqual(wake["missedReason"], "window_expired")


class TestOnceHandeditGate(_OnceCase):
    """#384：routines.json 手改未确认时 rtc_once 拒绝登记；显式 --force-handedit 才放行。"""

    def test_once_refuses_handedit_until_force(self):
        routine = base_routine()
        self.write_routine(routine)
        today = core.now_for(routine).date().isoformat()
        rc, _, err = self.cli("plan", now=f"{today}T06:00:00+08:00")
        self.assertEqual(rc, 0, err)

        hand = base_routine()
        hand["alarmWindows"][0]["label"] = "手改过的起床"
        self.write_routine(hand)
        raw = (self.ws / "rules" / "routines.json").read_bytes()

        rc, out, err = self.run_once("15:00", "寄材料", "--date", today)
        self.assertEqual(rc, 3, err)
        self.assertIn("--force-handedit", err)
        self.assertEqual((self.ws / "rules" / "routines.json").read_bytes(), raw, "拒绝时不许动时刻表")

        rc, out, err = self.run_once("15:00", "寄材料", "--date", today, "--force-handedit")
        self.assertEqual(rc, 0, err)
        self.assertIn("已登记", out)
        windows = self.routine_windows()
        self.assertEqual(windows[0]["label"], "手改过的起床", "手改内容被显式采纳为新基线")
        self.assertTrue(any(w["id"].startswith("once-1500-") for w in windows))
        self.assertNotIn("被 RTC 之外", err, "显式确认后不该再报手改")

    def test_once_missing_routine_with_seal_reports_missing(self):
        """印章还在但时刻表被删：报「找不到时刻表」，不能报成外部手改。"""
        routine = base_routine()
        self.write_routine(routine)
        today = core.now_for(routine).date().isoformat()
        rc, _, err = self.cli("plan", now=f"{today}T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        (self.ws / "rules" / "routines.json").unlink()

        rc, _, err = self.run_once("15:00", "寄材料", "--date", today)
        self.assertEqual(rc, 2, err)
        self.assertIn("找不到时刻表", err)
        self.assertNotIn("被 RTC 之外", err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
