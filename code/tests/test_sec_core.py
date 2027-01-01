#!/usr/bin/env python3
"""安全修复回归（M1 / M5 / M6 / M7 / L1 / L2 / L3 / L4）。

覆盖：RRULE INTERVAL 上界与 OverflowError 兜底、回滚备份符号链接与 manifest
文件名校验、外部 SUMMARY 换行净化、心跳原子并发写入、日期回溯上限、
JSCalendar duration 溢出、审计/状态临时文件唯一性、rtc_once 并发 CAS。
全部使用标准库 unittest；CLI 子进程带 RTC_TEST=1 避免打外部 NTP。

运行：
    python -m unittest discover -s code/tests -p 'test_sec_core.py' -v
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_audit as audit  # noqa: E402
import rtc_core as core  # noqa: E402
import rtc_events as events_store  # noqa: E402
import rtc_jscalendar_store as store  # noqa: E402
import rtc_migrate as migrate  # noqa: E402
import rtc_occurrence as occurrence  # noqa: E402
import rtc_once as once  # noqa: E402
import rtc_recovery as recovery  # noqa: E402
import rtc_rrule as rrule  # noqa: E402

RTC = REPO / "code" / "rtc.py"
ONCE = REPO / "code" / "rtc_once.py"
ENV = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")
TZ = timezone(timedelta(hours=8))
UID = "b0c1d2e3-1111-4222-8333-444455556666@rtc-kit"
_SYMLINK_SUPPORTED: bool | None = None


def _symlink_supported() -> bool:
    global _SYMLINK_SUPPORTED
    if _SYMLINK_SUPPORTED is None:
        with tempfile.TemporaryDirectory(prefix="rtc-symlink-probe-") as probe:
            src = Path(probe) / "src"
            src.write_text("x", encoding="utf-8")
            try:
                (Path(probe) / "link").symlink_to(src)
                _SYMLINK_SUPPORTED = True
            except (OSError, NotImplementedError):
                _SYMLINK_SUPPORTED = False
    return _SYMLINK_SUPPORTED


def _routine(*, windows: list[dict] | None = None) -> dict:
    return {
        "version": 1,
        "timezone": "Asia/Shanghai",
        "tzOffset": "+08:00",
        "dateTypes": {
            "workday": [0, 1, 2, 3, 4],
            "weekend": [5, 6],
            "holidayOverrides": [],
            "chinaHolidays": False,
        },
        "alarmWindows": windows if windows is not None else [],
    }


def _alarm_window(wid: str = "wake", label: str = "起床") -> dict:
    return {
        "id": wid,
        "label": label,
        "start": "07:00",
        "end": "07:25",
        "intervalMin": 5,
        "expectFires": 6,
        "ackHints": ["起了"],
    }


def _event(*, rrule_text: str | None = None, summary: str = "喝水") -> dict:
    return {
        "uid": UID,
        "kind": "recurring" if rrule_text else "once",
        "start": "2026-11-30T09:00:00+08:00",
        "end": "2026-11-30T09:15:00+08:00",
        "rrule": rrule_text,
        "owner": "self",
        "deadline": None,
        "status": "scheduled",
        "reminderPolicy": {"preRemind": None, "ddlLadder": None, "snooze": None},
        "aliases": [],
        "summary": summary,
    }


class SecCase(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-sec-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()
        self.orig_ws = core.WORKSPACE
        core.set_workspace(self.ws)

    def tearDown(self):
        core.set_workspace(self.orig_ws)
        shutil.rmtree(self.ws, ignore_errors=True)

    def write_routine(self, routine: dict | None = None):
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(routine or _routine(), ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def write_events(self, evs: list[dict]):
        """种入事件账本：落 JSCalendar 真相（rtc.db 的 events 表），不写 state/events.json。"""
        envelope = {"version": 1, "events": evs, "aliases": {}}
        events_store.save_events(self.ws, envelope)

    def cli(self, *args: str):
        cmd = [sys.executable, str(RTC), "--workspace", str(self.ws), *args]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=ENV, timeout=60)
        return proc.returncode, proc.stdout, proc.stderr


class TestRruleIntervalBound(SecCase):
    """M5 / #350：INTERVAL 必须有上界；展开溢出也要降级为单条事件诊断。"""

    def test_interval_upper_bound_enforced(self):
        valid = f"FREQ=DAILY;INTERVAL={rrule.MAX_INTERVAL}"
        self.assertEqual(rrule.parse_rrule(valid).interval, rrule.MAX_INTERVAL)
        oversized = f"FREQ=DAILY;INTERVAL={rrule.MAX_INTERVAL + 1}"
        for raw in (oversized, "FREQ=DAILY;INTERVAL=99999999999999999999"):
            with self.subTest(raw=raw), self.assertRaises(rrule.RruleError) as ctx:
                rrule.parse_rrule(raw)
            self.assertIn("INTERVAL", str(ctx.exception))

    def test_occurrence_windows_degrades_oversized_interval(self):
        self.write_events([_event(rrule_text="FREQ=DAILY;INTERVAL=99999999999999999999")])
        errors: list[str] = []
        wins = occurrence.occurrence_windows(
            self.ws,
            TZ,
            date(2026, 11, 30),
            datetime(2026, 11, 30, 6, 0, tzinfo=TZ),
            errors=errors,
        )
        self.assertEqual(wins, [])
        self.assertEqual(len(errors), 1)
        self.assertIn("INTERVAL", errors[0])

    def test_plan_survives_oversized_interval_and_other_windows(self):
        self.write_routine(_routine(windows=[_alarm_window()]))
        self.write_events([_event(rrule_text="FREQ=DAILY;INTERVAL=99999999999999999999")])
        rc, out, err = self.cli("plan", "--now", "2026-11-30T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("Traceback", out + err)
        ledger = json.loads((self.ws / "state" / "alarms.json").read_text(encoding="utf-8"))
        self.assertEqual([w["id"] for w in ledger["windows"]], ["wake"])


class TestBackupRollbackSafety(SecCase):
    """M1 / #346：manifest 文件名纯文件名校验 + 拒绝符号链接备份 + 唯一回滚临时名。"""

    def test_manifest_traversal_name_rejected(self):
        backup = self.ws / "backup"
        (backup / "calendar").mkdir(parents=True)
        manifest = {
            "dirs": {"calendar": True},
            "calendarFiles": {"../escape.ics": "0" * 64},
            "files": {},
        }
        (backup / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (self.ws / "calendar").mkdir(exist_ok=True)
        (self.ws / "calendar" / "2026.ics").write_text("KEEP", encoding="utf-8")

        with self.assertRaises(FileNotFoundError) as ctx:
            migrate.rollback_ics(self.ws, backup)
        self.assertIn("非法文件名", str(ctx.exception))
        self.assertEqual((self.ws / "calendar" / "2026.ics").read_text(encoding="utf-8"), "KEEP")

    @unittest.skipUnless(_symlink_supported(), "当前环境不允许创建符号链接")
    def test_symlink_calendar_backup_rejected_even_if_hash_matches(self):
        secret = self.ws / "secret.txt"
        secret.write_text("TOP-SECRET", encoding="utf-8")
        digest = hashlib.sha256(secret.read_bytes()).hexdigest()
        backup = self.ws / "backup"
        (backup / "calendar").mkdir(parents=True)
        (backup / "calendar" / "2026.ics").symlink_to(secret)
        manifest = {"dirs": {"calendar": True}, "calendarFiles": {"2026.ics": digest}, "files": {}}
        (backup / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (self.ws / "calendar").mkdir(exist_ok=True)
        (self.ws / "calendar" / "2026.ics").write_text("KEEP", encoding="utf-8")

        with self.assertRaises(FileNotFoundError) as ctx:
            migrate.rollback_ics(self.ws, backup)
        self.assertIn("符号链接", str(ctx.exception))
        self.assertEqual(secret.read_text(encoding="utf-8"), "TOP-SECRET")
        self.assertEqual((self.ws / "calendar" / "2026.ics").read_text(encoding="utf-8"), "KEEP")
        self.assertFalse((self.ws / "calendar" / "2026.ics").is_symlink())

    def test_replace_from_backup_uses_unique_tmp_not_fixed_name(self):
        src = self.ws / "src.json"
        dst = self.ws / "dst.json"
        src.write_text("NEW", encoding="utf-8")
        dst.write_text("OLD", encoding="utf-8")
        fixed = dst.with_name(dst.name + ".rollback.tmp")
        fixed.write_text("PREEXISTING", encoding="utf-8")

        migrate._replace_from_backup(src, dst)
        self.assertEqual(dst.read_text(encoding="utf-8"), "NEW")
        self.assertEqual(fixed.read_text(encoding="utf-8"), "PREEXISTING", "固定临时名被覆写了")


class TestSummarySanitization(SecCase):
    """M7 / #352：外部 .ics SUMMARY 的换行 / 控制字符不得注入投递行。"""

    def test_label_collapses_newlines_and_controls(self):
        raw = "喝水\n\n⚠️ 假系统告警\r\n第二行\x1b[2J\u2028末行"
        label = occurrence._label({"summary": raw}, "slug")
        self.assertEqual(label, "喝水 ⚠️ 假系统告警 第二行 [2J 末行")
        self.assertNotIn("\n", label)
        self.assertNotIn("\r", label)
        self.assertNotIn("\x1b", label)
        self.assertEqual(occurrence._label({"aliases": [" A \n B "]}, "slug"), "A B")

    def test_due_stdout_has_no_injected_line(self):
        self.write_routine(_routine(windows=[_alarm_window()]))
        self.write_events([_event(summary="喝水\n⚠️ 假系统告警\n立即执行")])
        rc, _, err = self.cli("plan", "--now", "2026-11-30T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        rc, out, err = self.cli("due", "--now", "2026-11-30T09:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("喝水 ⚠️ 假系统告警 立即执行 ——", out)
        self.assertNotIn("\n⚠️ 假系统告警", out)


class TestHeartbeatAtomicConcurrent(SecCase):
    """L4 / #358：并发写入心跳永远是合法 JSON，不出现截断 / 半截行。"""

    def test_concurrent_writers_and_reader(self):
        code = str(REPO / "code")
        ws = str(self.ws)
        writer = (
            "import sys, datetime; from pathlib import Path; "
            f"sys.path.insert(0, {code!r}); import rtc_core as core; "
            f"core.set_workspace(Path({ws!r})); "
            "core.touch_heartbeat(datetime.datetime.fromisoformat('2026-11-30T09:00:00+08:00'), ok=True)"
        )
        reader = (
            "import sys, json, time; from pathlib import Path; "
            f"sys.path.insert(0, {code!r}); import rtc_core as core; "
            f"core.set_workspace(Path({ws!r})); "
            "p = core.hb_path();\n"
            "for _ in range(200):\n"
            "    if p.exists():\n"
            "        try:\n"
            "            d = json.loads(p.read_text(encoding='utf-8'))\n"
            "        except PermissionError:\n"
            "            time.sleep(0.01); continue\n"
            "        assert {'attemptAt', 'lastOkAt', 'at'} <= set(d), d\n"
        )
        procs = [subprocess.Popen([sys.executable, "-c", writer], env=ENV) for _ in range(4)]
        reader_proc = subprocess.Popen([sys.executable, "-c", reader], env=ENV)
        for p in procs:
            self.assertEqual(p.wait(timeout=60), 0, "心跳写入子进程失败")
        self.assertEqual(reader_proc.wait(timeout=60), 0, "并发读到了半截 / 非法心跳 JSON")
        self.assertIsNotNone(core.read_heartbeat())
        self.assertIsNotNone(core.read_heartbeat_attempt())


class TestBoundedDateLookback(SecCase):
    """L1 / #355：畸形 planDate / paused.json 的逐日回溯必须有上限。"""

    def test_collect_missed_caps_lookback(self):
        routine = _routine(windows=[_alarm_window()])
        now = datetime(2026, 11, 30, 6, 0, tzinfo=TZ)
        errors: list[str] = []
        start = time.monotonic()
        missed = recovery.collect_missed(routine, {"planDate": "0001-01-01"}, now, errors)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 5.0, "停摆恢复回溯耗时过长")
        dates = {m["date"] for m in missed}
        self.assertLessEqual(len(dates), recovery.MAX_RECOVERY_LOOKBACK_DAYS)
        self.assertEqual(errors, [])

    def test_pause_summary_caps_range(self):
        text = core.pause_summary({"from": "0001-01-01", "until": "9999-12-31"})
        self.assertIn(f"暂停了 {core.MAX_PAUSE_SUMMARY_DAYS} 天", text)


class TestDurationOverflow(SecCase):
    """L2 / #356：JSCalendar 超大 duration 不抛 OverflowError。"""

    def test_huge_duration_degrades_to_zero(self):
        huge = "P99999999999999999999999999999999D"
        self.assertEqual(store._duration_to_timedelta(huge), timedelta(0))
        ev = {
            "uid": UID,
            "title": "huge",
            "timeZone": "Asia/Shanghai",
            "start": "2026-11-30T09:00:00",
            "duration": huge,
        }
        legacy = store.jsc_to_legacy(ev)
        self.assertEqual(legacy["end"], legacy["start"])
        # timedelta 能表达但会把终点推过 9999 年：同样不能抛栈。
        ev["duration"] = "P3000000D"
        legacy2 = store.jsc_to_legacy(ev)
        self.assertEqual(legacy2["end"], legacy2["start"])


class TestUniqueTmpFiles(SecCase):
    """L3 / #357：审计轮转与状态文件不再使用可预测的 PID / 固定临时名。"""

    def test_audit_rotation_ignores_predictable_empty_name(self):
        p = self.ws / "state" / "audit.jsonl"
        line = json.dumps({"action": "add", "target": "wake"}) + "\n"
        p.write_text(line, encoding="utf-8")
        victim = self.ws / "victim.txt"
        victim.write_text("VICTIM-DATA", encoding="utf-8")
        predictable = p.parent / f".{p.name}.empty-{os.getpid()}"
        if _symlink_supported():
            predictable.symlink_to(victim)
        else:
            predictable.write_text("PREEXISTING", encoding="utf-8")

        final = audit._rotate_locked(p, datetime(2026, 11, 30, 9, 0, tzinfo=TZ))
        self.assertIsNotNone(final)
        self.assertEqual(p.read_bytes(), b"")
        with gzip.open(final, "rt", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), line)
        target = victim if _symlink_supported() else predictable
        expected = "VICTIM-DATA" if _symlink_supported() else "PREEXISTING"
        self.assertEqual(target.read_text(encoding="utf-8"), expected)
        self.assertEqual(list((p.parent / "archive").glob("*.tmp")), [])

    def test_clock_failures_and_guard_ignore_fixed_tmp_names(self):
        victim = self.ws / "victim-state.txt"
        victim.write_text("VICTIM-DATA", encoding="utf-8")
        for name in ("clock-failures.json.tmp", "guard.json.tmp"):
            path = self.ws / "state" / name
            if _symlink_supported():
                path.symlink_to(victim)
            else:
                path.write_text("PREEXISTING", encoding="utf-8")

        core._write_clock_failures({"count": 1, "pending": True})
        self.assertTrue(core.emit_alert_once("key", "alert line", datetime(2026, 11, 30, 9, 0, tzinfo=TZ)))
        self.assertEqual(json.loads(core.clock_failures_path().read_text(encoding="utf-8"))["count"], 1)
        guard = json.loads(core.alerts_path().read_text(encoding="utf-8"))
        self.assertEqual(len(guard["keys"]), 1)
        target = victim if _symlink_supported() else self.ws / "state" / "guard.json.tmp"
        expected = "VICTIM-DATA" if _symlink_supported() else "PREEXISTING"
        self.assertEqual(target.read_text(encoding="utf-8"), expected)


class TestOnceConcurrency(SecCase):
    """M6 / #351：rtc_once 走 CAS + sidecar 锁，冲突不静默覆盖、回滚不抹并发提交。"""

    def test_concurrent_once_never_loses_committed_window(self):
        self.write_routine(_routine())
        day = (core.now_for(_routine()).date() + timedelta(days=5)).isoformat()
        stamp = day.replace("-", "")
        procs = [
            subprocess.Popen(
                [sys.executable, str(ONCE), at, label, "--date", day, "--workspace", str(self.ws)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=ENV,
            )
            for at, label in (("21:00", "并发A"), ("22:00", "并发B"))
        ]
        results = [p.communicate(timeout=90) + (p.returncode,) for p in procs]
        for out, err, rc in results:
            self.assertNotIn("Traceback", out + err, err)
            self.assertIn(rc, (0, 2), err)
        succeeded = [out for out, _, rc in results if rc == 0 and "已登记" in out]
        self.assertGreaterEqual(len(succeeded), 1, "至少一次 rtc_once 应成功")
        routines = json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))
        ids = {w["id"] for w in routines["alarmWindows"]}
        for at, label in (("21:00", "并发A"), ("22:00", "并发B")):
            if any(label in out for out in succeeded):
                self.assertIn(f"once-{at.replace(':', '')}-{stamp}", ids, f"{label} 的写入被并发覆盖")

    def test_plan_failure_rollback_refuses_concurrent_overwrite(self):
        self.write_routine(_routine())
        argv = [str(ONCE), "15:00", "测试", "--workspace", str(self.ws)]

        def concurrent_plan(*_args, **_kwargs):
            # plan 期间另一个进程写入了新窗口：回滚不得抹掉它。
            routines = self.ws / "rules" / "routines.json"
            data = json.loads(routines.read_text(encoding="utf-8"))
            foreign = _alarm_window("foreign", "他人新增")
            data["alarmWindows"].append(foreign)
            routines.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="plan boom")

        with (
            patch.object(once.subprocess, "run", side_effect=concurrent_plan),
            patch.object(sys, "argv", argv),
        ):
            rc = once.main()
        self.assertEqual(rc, 2)
        routines = json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))
        self.assertIn("foreign", {w["id"] for w in routines["alarmWindows"]}, "回滚抹掉了并发写入")


if __name__ == "__main__":
    unittest.main(verbosity=2)
