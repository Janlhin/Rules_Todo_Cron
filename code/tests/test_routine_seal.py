import argparse
import contextlib
import copy
import io
import json
import threading
import unittest
from unittest.mock import patch

from test_rtc import RtcCase, base_routine, rtc


class _SealCase(RtcCase):
    """推迟/改时刻都算「程序写出的版本」，都必须盖章。issue #87 第 1 条。"""

    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())
        rc, _, err = self.cli("plan", now="2026-11-18T06:00:00+08:00")
        self.assertEqual(rc, 0, err)

    def routine_file(self):
        return self.ws / "rules" / "routines.json"

    def seal(self) -> dict:
        p = self.ws / "state" / "routine-seal.json"
        return json.loads(p.read_text(encoding="utf-8"))

    def program_last(self) -> dict:
        p = self.ws / "state" / "backups" / "routines.program-last.json"
        return json.loads(p.read_text(encoding="utf-8"))

    def assert_sealed(self):
        self.assertEqual(
            self.seal()["digest"],
            rtc.file_digest(self.routine_file()),
            "印章摘要必须等于当前 routines.json 的摘要，否则下次 plan 必报手改",
        )
        self.assertEqual(self.program_last(), json.loads(self.routine_file().read_text(encoding="utf-8")))

    def assert_next_plan_quiet(self):
        rc, _, err = self.cli("plan", now="2026-11-19T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("被 RTC 之外的东西改过", err, "程序自己写的改动不能报成手改")


class TestPostponeSeal(_SealCase):
    """issue #87 第 1 条：推迟成功却没盖章——次日 plan 把程序自己当成「手改」。"""

    def test_postpone_reseals_so_next_plan_is_quiet(self):
        """推迟成功 = 程序写出的版本，次日的 plan 不许把它报成外部编辑。"""
        rc, out, err = self.cli(
            "postpone", "--window", "wake", "--to", "2026-11-21", now="2026-11-18T06:00:00+08:00"
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "")
        self.assert_sealed()
        self.assertEqual(
            self.program_last()["alarmWindows"][0]["skipDates"],
            ["2026-11-18", "2026-11-19", "2026-11-20"],
            "底稿副本必须带上这次推迟——坏文件恢复时不该把推迟丢掉",
        )

        rc, _, err = self.cli("plan", now="2026-11-19T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("被 RTC 之外的东西改过", err, "程序自己写的改动不能报成手改")

    def test_rollback_reseals_too(self):
        """回滚后的内容也得盖章：不然「回滚成功」反而留下一条假手改。"""
        rtc.set_workspace(self.ws)
        orig = rtc.atomic_write

        def conflict(path, *a, **kw):
            if path == rtc.STATE:
                raise rtc.Conflict("injected: state changed concurrently")
            return orig(path, *a, **kw)

        with patch.object(rtc, "atomic_write", conflict):
            rc = rtc.cmd_postpone(
                argparse.Namespace(
                    window="wake",
                    to="2026-11-21",
                    days=None,
                    deadline=False,
                    now="2026-11-18T06:00:00+08:00",
                )
            )
        self.assertEqual(rc, 2, "状态冲突且回滚成功，应是 2")
        self.assert_sealed()
        self.assertNotIn("skipDates", self.program_last()["alarmWindows"][0], "回滚要回到原样")

        rc, _, err = self.cli("plan", now="2026-11-19T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("被 RTC 之外的东西改过", err)


class TestDisableTransaction(_SealCase):
    """disable 同时改 routines 与账本：账本失败时，routines 必须退回原样。"""

    def test_disable_rolls_back_routine_on_state_conflict(self):
        rtc.set_workspace(self.ws)
        before = json.loads(self.routine_file().read_text(encoding="utf-8"))
        orig = rtc.atomic_write

        def conflict(path, *a, **kw):
            if path == rtc.STATE:
                raise rtc.Conflict("injected: state changed concurrently")
            return orig(path, *a, **kw)

        err = io.StringIO()
        with patch.object(rtc, "atomic_write", conflict), contextlib.redirect_stderr(err):
            rc = rtc.cmd_disable(argparse.Namespace(window="wake", now="2026-11-18T08:00:00+08:00"))
        self.assertEqual(rc, 2)
        self.assertIn("已回滚", err.getvalue())
        self.assertEqual(
            json.loads(self.routine_file().read_text(encoding="utf-8")), before, "disable 回滚不彻底"
        )
        self.assertNotIn("disabled", self.program_last()["alarmWindows"][0], "盖章底稿也要退回")
        self.assert_sealed()


class TestSetTimeSeal(_SealCase):
    """同一个坑的另一处：set-time 也是直接 atomic_write，写完同样不盖章。"""

    def test_set_time_reseals_so_next_plan_is_quiet(self):
        rc, out, err = self.cli("set-time", "--window", "wake", "--start", "07:10")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "")
        self.assertEqual(self.seal()["windows"], 1, "盖章里的窗口数也要跟着重算")
        self.assert_sealed()
        self.assert_next_plan_quiet()


class TestConcurrentWriteSeal(_SealCase):
    """写时刻表与盖章之间不许插进另一个写入者，否则摘要和窗口数/底稿会来自不同版本。"""

    def test_concurrent_writer_does_not_mix_seal(self):
        rtc.set_workspace(self.ws)
        writer_a = copy.deepcopy(base_routine())
        writer_a["alarmWindows"][0]["label"] = "Writer A"
        writer_b = copy.deepcopy(base_routine())
        writer_b["alarmWindows"] = [
            writer_b["alarmWindows"][0],
            {**writer_b["alarmWindows"][0], "id": "bed", "label": "Writer B"},
        ]
        original_seal = rtc.seal_routine
        injected = False
        rival = None

        def rival_seal(digest=None):
            nonlocal injected, rival
            if digest is not None and not injected:
                injected = True
                # 盖章那一刻另一个写入者试图抢锁写出 2 个窗口的版本
                expected = rtc.file_digest(rtc.ROUTINE)
                rival = threading.Thread(target=rtc._write_routine, args=(writer_b, expected))
                rival.start()
            return original_seal(digest)

        with patch.object(rtc, "seal_routine", rival_seal):
            rtc._write_routine(writer_a, rtc.file_digest(rtc.ROUTINE))
        rival.join(rtc._LOCK_WAIT_S + 5)
        self.assertFalse(rival.is_alive(), "并发写入者未能完成")

        self.assertEqual(json.loads(self.routine_file().read_text(encoding="utf-8")), writer_b)
        self.assertEqual(self.program_last(), writer_b)
        self.assertEqual(self.seal()["digest"], rtc.file_digest(self.routine_file()))
        self.assertEqual(self.seal()["windows"], 2)
        self.assertEqual(rtc.audit_routine(writer_b), [], "并发写入后不该报成手改")


class TestForceHandeditGate(_SealCase):
    """#384：手改未确认时写命令退 3 并指明 --force-handedit；显式带才重新盖章放行。"""

    def hand_edit(self, label: str = "手改过的起床"):
        r = base_routine()
        r["alarmWindows"][0]["label"] = label
        self.write_routine(r)
        return r

    def test_write_command_refuses_handedit_without_flag(self):
        before_seal = self.seal()
        hand = self.hand_edit()
        rc, out, err = self.cli("set-time", "--window", "wake", "--start", "07:10")
        self.assertEqual(rc, 3, err)
        self.assertIn("被 RTC 之外的东西改过", err)
        self.assertIn("--force-handedit", err, "拒绝时必须告诉用户怎么显式确认手改")
        self.assertEqual(
            json.loads(self.routine_file().read_text(encoding="utf-8")), hand, "拒绝时不许动手改后的文件"
        )
        self.assertEqual(self.seal(), before_seal, "拒绝时不许重新盖章")

    def test_force_handedit_reseals_and_applies_the_write(self):
        self.hand_edit()
        rc, out, err = self.cli("set-time", "--window", "wake", "--start", "07:10", "--force-handedit")
        self.assertEqual(rc, 0, err)
        after = json.loads(self.routine_file().read_text(encoding="utf-8"))
        self.assertEqual(after["alarmWindows"][0]["label"], "手改过的起床", "手改内容被显式采纳为新基线")
        self.assertEqual(after["alarmWindows"][0]["start"], "07:10")
        self.assert_sealed()
        self.assert_next_plan_quiet()

    def test_all_routine_writers_refuse_until_force_handedit(self):
        cmds = [
            ("disable", "--window", "wake"),
            ("enable", "--window", "wake"),
            ("postpone", "--window", "wake"),
            ("cancel", "--window", "wake"),
            ("complete", "--window", "wake"),
            ("set-time", "--window", "wake", "--start", "07:10"),
            (
                "add-window",
                "--id",
                "bed",
                "--label",
                "睡前",
                "--start",
                "22:00",
                "--end",
                "22:30",
                "--interval",
                "5",
                "--repeat",
                "3",
            ),
            ("remove-window", "--window", "wake"),
        ]
        hand = self.hand_edit()
        for argv in cmds:
            rc, out, err = self.cli(*argv)
            self.assertEqual(rc, 3, f"{argv[0]} 应被手改闸门拒绝：{err}")
            self.assertIn("--force-handedit", err, argv[0])
            self.assertEqual(
                json.loads(self.routine_file().read_text(encoding="utf-8")),
                hand,
                f"{argv[0]} 被拒绝时不许改动 routines.json",
            )

    def test_add_window_dry_run_stays_read_only_under_handedit(self):
        hand = self.hand_edit()
        rc, out, err = self.cli(
            "add-window",
            "--id",
            "bed",
            "--label",
            "睡前",
            "--start",
            "22:00",
            "--end",
            "22:30",
            "--interval",
            "5",
            "--repeat",
            "3",
            "--dry-run",
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(self.routine_file().read_text(encoding="utf-8")), hand)

    def test_plan_skips_expired_oneoff_prune_under_handedit(self):
        """手改未确认时 plan 不能顺手写回：否则盖章会把手改内容当成新基线。"""
        r = base_routine()
        r["alarmWindows"].append(
            {
                "id": "old-once",
                "label": "过期的一次性",
                "start": "09:00",
                "end": "09:05",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["知道了"],
                "oneOff": True,
                "validFrom": "2026-11-01",
                "validUntil": "2026-11-01",
            }
        )
        self.write_routine(r)
        hand_bytes = self.routine_file().read_bytes()

        rc, out, err = self.cli("plan", "--force", now="2026-11-18T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("跳过过期一次性提醒清理", err)
        self.assertEqual(self.routine_file().read_bytes(), hand_bytes, "手改未确认时不许写回")


if __name__ == "__main__":
    unittest.main(verbosity=2)
