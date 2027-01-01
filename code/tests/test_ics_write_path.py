#!/usr/bin/env python3
"""L2 P7：事件 / 窗口写路径与 ``calendar/<YYYY>.ics`` 同步真相源回归。

覆盖验收口径 A–G：

- A 双写：事件 create/edit/complete/cancel/undo 与窗口级时刻表改动后，
  ``calendar/<YYYY>.ics`` 立即反映，沿用原 uid / 别名，不重生、不换 uid。
- B SUMMARY 取值顺序：``title`` → ``summary`` → uid，不再把 UUID 写进标题。
- C 时区：写出的 DTSTART/DTEND 带 ``TZID=<IANA>``；本机加载不了时区时按固定
  偏移换算成正确的 UTC ``Z``，不落地「墙钟 + Z」（导入手机日历不再偏 8 小时）。
- D 语义分离：周期事件（``kind=recurring``）的 VEVENT 只表达定义，不带当日
  ``STATUS`` / ``X-RTC-STATUS``；一次性事件的 done / cancelled 语义不变。
- E 条数对账：export 与 list 同源；影子账本与 .ics 条数 / 字段对不上时显式报错
  （非零退出 + stderr），不静默少导；提供幂等重建 .ics 入口。
- F 原子与幂等：临时文件 + ``os.replace``；中途失败不留半截 .ics；同命令重跑幂等。
- G 索引：calendar 索引可删可重建，重建后与直扫 ``calendar/*.ics`` 逐条一致。

零外部依赖，全部跑在临时工作区。运行：
    python -m unittest code.tests.test_ics_write_path -v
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
from datetime import date
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_core as core  # noqa: E402
import rtc_db  # noqa: E402
import rtc_events as events  # noqa: E402
import rtc_ics as ics  # noqa: E402
import rtc_ics_sync as sync  # noqa: E402
import rtc_jscalendar_store as store  # noqa: E402
import rtc_migrate as calindex  # noqa: E402
import rtc_migrate as jsc_migrate  # noqa: E402
import rtc_migrate as migrate  # noqa: E402

RTC = REPO / "code" / "rtc.py"
ENV = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")

NOW = "2026-11-30T06:00:00+08:00"
START = "2026-12-01T15:00:00+08:00"
END = "2026-12-01T15:30:00+08:00"


def _run(cmd: list[str]) -> tuple[int, str, str]:
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=ENV)
    return p.returncode, p.stdout, p.stderr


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


def _event(**over: object) -> dict:
    ev: dict[str, object] = {
        "uid": "aaaaaaaa-1111-4aaa-8aaa-000000000001@rtc-kit",
        "kind": "once",
        "start": "2026-12-01T15:00:00+08:00",
        "end": "2026-12-01T15:30:00+08:00",
        "rrule": None,
        "owner": "self",
        "deadline": None,
        "status": "scheduled",
        "reminderPolicy": {"preRemind": None, "ddlLadder": None, "snooze": None},
        "aliases": [],
        "dtstamp": "20261201T070000Z",
    }
    ev.update(over)
    return ev


def _summary_line(vevent: list[str]) -> str:
    for line in vevent:
        if line.startswith("SUMMARY:"):
            return line[len("SUMMARY:") :]
    raise AssertionError("VEVENT 里没有 SUMMARY 行")


def _prop_line(vevent: list[str], prefix: str) -> str:
    for line in vevent:
        if line.startswith(prefix + ":") or line.startswith(prefix + ";"):
            return line
    raise AssertionError(f"VEVENT 里没有 {prefix} 行")


def _zone_loadable(name: str) -> bool:
    try:
        ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return False
    return True


class _WorkspaceCase(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-ics-write-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()
        self.old_ws = core.WORKSPACE
        core.WORKSPACE = self.ws

    def tearDown(self) -> None:
        core.WORKSPACE = self.old_ws
        shutil.rmtree(self.ws, ignore_errors=True)

    def cli(self, *args: str) -> tuple[int, str, str]:
        return _run([sys.executable, str(RTC), "--workspace", str(self.ws), *args])

    def ics_events(self) -> list[dict]:
        return ics.load_all_events(self.ws)

    def ledger_events(self) -> list[dict]:
        """事件账本（旧字典形状）：L1 #414 起真相是 rtc.db 的 ``events`` 表。"""
        return events.all_events(events.load_events(self.ws))

    def write_routine(self, routine: dict | None = None) -> None:
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(routine or _fixture_routine(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def create_once(self, title: str = "看牙") -> tuple[int, str, str, str]:
        rc, out, err = self.cli("create", "--title", title, "--start", START, "--end", END, "--now", NOW)
        envelope = events.load_events(self.ws)
        uid = events.all_events(envelope)[0]["uid"] if events.all_events(envelope) else ""
        return rc, out, err, uid


class TestSummaryOrder(_WorkspaceCase):
    """B：SUMMARY 取值 title → summary → uid。"""

    def test_title_wins_over_summary(self):
        ev = _event(title="看牙", summary="旧投影标题")
        self.assertEqual(_summary_line(ics.event_to_vevent(ev)), "看牙")

    def test_summary_fallback_without_title(self):
        ev = _event(summary="起床")
        self.assertEqual(_summary_line(ics.event_to_vevent(ev)), "起床")

    def test_uid_last_resort(self):
        ev = _event()
        self.assertEqual(
            _summary_line(ics.event_to_vevent(ev)),
            "aaaaaaaa-1111-4aaa-8aaa-000000000001@rtc-kit",
        )


class TestTimezoneWrite(_WorkspaceCase):
    """C：时区写出两条路径——可加载 IANA 写 TZID；加载不了按偏移正确换算 UTC Z。"""

    def test_loadable_zone_emits_tzid(self):
        if not _zone_loadable("Asia/Shanghai"):
            self.skipTest("本机缺 tzdata，跳过 TZID 路径")
        ev = _event(
            start="2026-12-01T15:00:00+08:00",
            end="2026-12-01T15:30:00+08:00",
            tzid="Asia/Shanghai",
        )
        ve = ics.event_to_vevent(ev)
        self.assertEqual(_prop_line(ve, "DTSTART"), "DTSTART;TZID=Asia/Shanghai:20261201T150000")
        self.assertEqual(_prop_line(ve, "DTEND"), "DTEND;TZID=Asia/Shanghai:20261201T153000")

    def test_unloadable_zone_aware_event_converts_to_utc_z(self):
        ev = _event(
            start="2026-12-01T15:00:00+08:00",
            end="2026-12-01T15:30:00+08:00",
            tzid="Mars/Olympus",
        )
        with mock.patch.object(core, "_load_zoneinfo", return_value=None):
            ve = ics.event_to_vevent(ev)
        # 15:00 +08:00 = 07:00Z，不能落墙钟 150000Z。
        self.assertEqual(_prop_line(ve, "DTSTART"), "DTSTART:20261201T070000Z")
        self.assertEqual(_prop_line(ve, "DTEND"), "DTEND:20261201T073000Z")

    def test_naive_wall_clock_pinned_by_offset_then_utc(self):
        ev = _event(
            start="2026-12-01T15:00:00",
            end="2026-12-01T15:30:00",
            tzOffset="+08:00",
        )
        ve = ics.event_to_vevent(ev)
        self.assertEqual(_prop_line(ve, "DTSTART"), "DTSTART:20261201T070000Z")
        self.assertEqual(_prop_line(ve, "DTEND"), "DTEND:20261201T073000Z")

    def test_unloadable_zone_naive_uses_offset_not_wall_clock(self):
        ev = _event(
            start="2026-12-01T15:00:00",
            end="2026-12-01T15:30:00",
            tzid="Mars/Olympus",
            tzOffset="+08:00",
        )
        with mock.patch.object(core, "_load_zoneinfo", return_value=None):
            ve = ics.event_to_vevent(ev)
        self.assertEqual(_prop_line(ve, "DTSTART"), "DTSTART:20261201T070000Z")


class TestEventDoubleWrite(_WorkspaceCase):
    """A（L1 #414）：事件 create/edit/complete/cancel/undo 落 JSCalendar 账本，uid 不换；
    默认路径不再双写 ``calendar/*.ics``（``.ics`` 只是导出出口）。"""

    def test_create_lands_in_jsc_ledger_without_ics(self):
        rc, _, err, _ = self.create_once()
        self.assertEqual(rc, 0, err)
        stored = self.ledger_events()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["summary"], "看牙")
        self.assertFalse((self.ws / "calendar").exists(), "默认路径不得再写 calendar/*.ics")

    def test_edit_updates_ledger_and_keeps_uid(self):
        rc, _, err, uid = self.create_once()
        self.assertEqual(rc, 0, err)
        rc, _, err = self.cli(
            "edit",
            "--uid",
            uid,
            "--title",
            "拔牙",
            "--start",
            "2026-12-02T09:00:00+08:00",
            "--end",
            "2026-12-02T09:30:00+08:00",
            "--now",
            NOW,
        )
        self.assertEqual(rc, 0, err)
        stored = self.ledger_events()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["uid"], uid)
        self.assertEqual(stored[0]["title"], "拔牙")
        self.assertIn("2026-12-02", stored[0]["start"])
        raw = store.get_event(store.load_store(self.ws), uid)
        self.assertIsNotNone(raw)
        self.assertEqual(raw["title"], "拔牙")

    def test_move_to_next_year_updates_ledger(self):
        rc, _, err, uid = self.create_once()
        self.assertEqual(rc, 0, err)
        self.assertIn("2026", self.ledger_events()[0]["start"])

        rc, _, err = self.cli(
            "edit",
            "--uid",
            uid,
            "--start",
            "2027-01-05T09:00:00+08:00",
            "--end",
            "2027-01-05T09:30:00+08:00",
            "--now",
            NOW,
        )
        self.assertEqual(rc, 0, err)
        stored = self.ledger_events()
        self.assertEqual([e["uid"] for e in stored], [uid])
        self.assertIn("2027-01-05", stored[0]["start"])
        self.assertFalse((self.ws / "calendar").exists(), "运行时不写 .ics 年份文件")

    def test_complete_reflects_done(self):
        rc, _, err, uid = self.create_once()
        self.assertEqual(rc, 0, err)
        rc, _, err = self.cli("complete", "--uid", uid, "--now", NOW)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.ledger_events()[0]["status"], "done")

    def test_cancel_reflects_cancelled(self):
        rc, _, err, uid = self.create_once()
        self.assertEqual(rc, 0, err)
        rc, _, err = self.cli("cancel", "--uid", uid, "--now", NOW)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.ledger_events()[0]["status"], "cancelled")

    def test_cancel_undo_restores_ledger(self):
        rc, _, err, uid = self.create_once()
        self.assertEqual(rc, 0, err)
        self.cli("cancel", "--uid", uid, "--now", NOW)
        rc, _, err = self.cli("cancel", "--uid", uid, "--undo", "--now", NOW)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.ledger_events()[0]["status"], "scheduled")

    def test_cross_year_event_persists_in_ledger(self):
        rc, _, err = self.cli(
            "create",
            "--title",
            "跨年夜",
            "--start",
            "2026-12-31T23:00:00+08:00",
            "--end",
            "2027-01-01T00:30:00+08:00",
            "--now",
            NOW,
        )
        self.assertEqual(rc, 0, err)
        stored = self.ledger_events()
        self.assertEqual(len(stored), 1)
        self.assertIn("2026-12-31T23:00:00", stored[0]["start"])
        self.assertIn("2027-01-01T00:30:00", stored[0]["end"])
        self.assertFalse((self.ws / "calendar").exists(), "跨年不再写交叉年份 .ics")

    def test_sync_rerun_ledger_unchanged(self):
        rc, _, err, _ = self.create_once()
        self.assertEqual(rc, 0, err)
        before = self.ledger_events()
        sync.sync_envelope_to_ics(self.ws, events.load_events(self.ws))
        sync.sync_envelope_to_ics(self.ws, events.load_events(self.ws))
        self.assertEqual(self.ledger_events(), before)
        self.assertFalse((self.ws / "calendar").exists())

    def test_write_failure_leaves_no_half_file_and_heals(self):
        rc, _, err, _ = self.create_once()
        self.assertEqual(rc, 0, err)
        sync.rebuild_ics_from_shadow(self.ws)
        cal = ics.calendar_dir(self.ws)
        good = next(cal.glob("*.ics")).read_bytes()

        def boom(*_args: object, **_kwargs: object) -> list[Path]:
            raise OSError("disk full")

        with mock.patch.object(ics, "write_events", side_effect=boom), self.assertRaises(OSError):
            sync.rebuild_ics_from_shadow(self.ws)

        self.assertEqual(list(cal.glob("*.tmp")), [])
        self.assertEqual(next(cal.glob("*.ics")).read_bytes(), good)
        # 下一次重建重读账本后自愈。
        sync.rebuild_ics_from_shadow(self.ws)
        self.assertEqual(len(self.ics_events()), 1)


class TestReconcileAndRebuild(_WorkspaceCase):
    """E：条数对账（不漏不旧）+ 幂等重建 .ics。"""

    def _append_shadow_event(self, ev: dict[str, object]) -> None:
        envelope = events.load_events(self.ws)
        events.upsert_event(envelope, ev)
        events.save_events(self.ws, envelope)

    def test_list_and_export_consistent_after_create(self):
        rc, _, err, _ = self.create_once()
        self.assertEqual(rc, 0, err)
        rc, out, err = self.cli("list", "--date", "2026-12-01", "--json")
        self.assertEqual(rc, 0, err)
        self.assertIn("看牙", out)
        rc, _, err = self.cli("export")
        self.assertEqual(rc, 0, err)

    def test_export_exports_ledger_without_ics_reconcile(self):
        # L0（D-030）：export 不再与 .ics 对账（退出码 3 的漂移分支下线），账本里的事件都导出。
        rc, _, err, _ = self.create_once()
        self.assertEqual(rc, 0, err)
        extra = _event(
            uid="bbbb-2222-4bbb-9bbb-000000000002@rtc-kit",
            title="第二件事",
            start="2026-12-03T10:00:00+08:00",
            end="2026-12-03T10:30:00+08:00",
        )
        self._append_shadow_event(extra)
        rc, out, err = self.cli("export")
        self.assertEqual(rc, 0, err)
        self.assertIn("SUMMARY:看牙", out)
        self.assertIn("SUMMARY:第二件事", out)
        self.assertNotIn("对账不一致", err)

    def test_diff_is_noop_when_jsc_is_truth(self):
        # JSC 账本是唯一真相；.ics 只是导出出口，旧影子 ↔ .ics 对账恒为空清单。
        rc, _, err, uid = self.create_once()
        self.assertEqual(rc, 0, err)
        envelope = events.load_events(self.ws)
        for ev in events.all_events(envelope):
            if ev["uid"] == uid:
                ev["start"] = "2026-12-05T09:00:00+08:00"
                ev["end"] = "2026-12-05T09:30:00+08:00"
        events.save_events(self.ws, envelope)
        self.assertEqual(sync.diff_shadow_vs_ics(self.ws), [])
        moved = next(e for e in self.ledger_events() if e["uid"] == uid)
        self.assertIn("2026-12-05", moved["start"])

    def test_rebuild_idempotent_bytes(self):
        rc, _, err, _ = self.create_once()
        self.assertEqual(rc, 0, err)
        sync.rebuild_ics_from_shadow(self.ws)
        cal = ics.calendar_dir(self.ws)
        first = {p.name: p.read_bytes() for p in cal.glob("*.ics")}
        sync.rebuild_ics_from_shadow(self.ws)
        second = {p.name: p.read_bytes() for p in cal.glob("*.ics")}
        self.assertEqual(first, second)

    def test_rebuild_matches_direct_scan(self):
        rc, _, err, uid = self.create_once()
        self.assertEqual(rc, 0, err)
        sync.rebuild_ics_from_shadow(self.ws)
        truth = {e["uid"] for e in ics.load_all_events(self.ws)}
        shadow = {e["uid"] for e in events.all_events(events.load_events(self.ws))}
        self.assertEqual(truth, shadow)
        self.assertIn(uid, truth)

    def test_rebuild_removes_stale_year_file(self):
        rc, _, err, _ = self.create_once()
        self.assertEqual(rc, 0, err)
        cal = ics.calendar_dir(self.ws)
        cal.mkdir(parents=True, exist_ok=True)
        stale = cal / "2025.ics"
        stale.write_text("BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n", encoding="utf-8", newline="")
        sync.rebuild_ics_from_shadow(self.ws)
        self.assertFalse(stale.exists())
        self.assertEqual(len(list(cal.glob("*.ics"))), 1)


class TestRecurringSemantics(_WorkspaceCase):
    """D：周期定义不带当日状态；一次性事件 done / cancelled 语义保留。"""

    def test_recurring_done_definition_has_no_status_lines(self):
        ve = ics.event_to_vevent(_event(kind="recurring", rrule="FREQ=WEEKLY;BYDAY=MO", status="done"))
        self.assertFalse(any(line.startswith("STATUS:") for line in ve), ve)
        self.assertFalse(any(line.startswith("X-RTC-STATUS:") for line in ve), ve)
        self.assertIn("X-RTC-KIND:recurring", ve)

    def test_recurring_cancelled_definition_has_no_status_lines(self):
        ve = ics.event_to_vevent(_event(kind="recurring", rrule="FREQ=DAILY", status="cancelled"))
        self.assertFalse(any(line.startswith("STATUS:") for line in ve), ve)
        self.assertFalse(any(line.startswith("X-RTC-STATUS:") for line in ve), ve)

    def test_once_cancelled_keeps_status_lines(self):
        ve = ics.event_to_vevent(_event(kind="once", status="cancelled"))
        self.assertIn("STATUS:CANCELLED", ve)
        self.assertIn("X-RTC-STATUS:cancelled", ve)

    def test_once_done_keeps_status_lines(self):
        ve = ics.event_to_vevent(_event(kind="once", status="done"))
        self.assertIn("STATUS:CONFIRMED", ve)
        self.assertIn("X-RTC-STATUS:done", ve)


class TestWindowDoubleWrite(_WorkspaceCase):
    """A（L1 #414）：窗口级时刻表改动后投影进 JSCalendar 账本，沿用原 uid / 别名。"""

    def _migrate(self) -> str:
        self.write_routine()
        sync.sync_routine_windows_to_ics(self.ws)
        return self.ledger_events()[0]["uid"]

    def test_set_time_reflects_in_ledger(self):
        old_uid = self._migrate()
        rc, _, err = self.cli("set-time", "--window", "wake", "--start", "08:05", "--end", "08:30")
        self.assertEqual(rc, 0, err)
        stored = self.ledger_events()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["uid"], old_uid)
        self.assertIn("08:05", stored[0]["start"])
        self.assertFalse((self.ws / "calendar").exists(), "默认路径不得再写 calendar/*.ics")

    def test_disable_then_enable_keeps_uid(self):
        old_uid = self._migrate()
        rc, _, err = self.cli("disable", "--window", "wake", "--now", NOW)
        self.assertEqual(rc, 0, err)
        rc, _, err = self.cli("enable", "--window", "wake", "--now", NOW)
        self.assertEqual(rc, 0, err)
        stored = self.ledger_events()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["uid"], old_uid)

    def test_complete_oneoff_window_reflects_cancelled_and_keeps_uid(self):
        routine = _fixture_routine()
        routine["alarmWindows"].append(
            {
                "id": "dentist",
                "label": "看牙",
                "start": "15:00",
                "end": "15:30",
                "intervalMin": 30,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-11-20",
                "validUntil": "2026-11-20",
            }
        )
        self.write_routine(routine)
        sync.sync_routine_windows_to_ics(self.ws, as_of=date(2026, 11, 20))
        old = next(e for e in self.ledger_events() if e["summary"] == "看牙")
        rc, _, err = self.cli("complete", "--window", "dentist", "--now", NOW)
        self.assertEqual(rc, 0, err)
        stored = next(e for e in self.ledger_events() if e["uid"] == old["uid"])
        self.assertEqual(stored["status"], "cancelled")

    def test_window_sync_switches_year_keeps_uid(self):
        routine = _fixture_routine()
        routine["alarmWindows"] = [
            {
                "id": "wake",
                "label": "起床",
                "start": "07:00",
                "end": "07:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["起了"],
                "dateTypes": ["workday"],
                "oneOff": True,
                "validFrom": "2026-12-01",
                "validUntil": "2026-12-01",
            }
        ]
        self.write_routine(routine)
        sync.sync_routine_windows_to_ics(self.ws, as_of=date(2026, 12, 1))
        first = self.ledger_events()
        self.assertEqual(len(first), 1)
        self.assertIn("2026-12-01", first[0]["start"])

        routine["alarmWindows"][0]["validFrom"] = "2027-01-05"
        routine["alarmWindows"][0]["validUntil"] = "2027-01-05"
        self.write_routine(routine)
        sync.sync_routine_windows_to_ics(self.ws, as_of=date(2027, 1, 5))
        stored = self.ledger_events()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["uid"], first[0]["uid"])
        self.assertIn("2027-01-05", stored[0]["start"])
        self.assertFalse((self.ws / "calendar").exists(), "窗口投影不再写 .ics 年份文件")


class TestMigratedWindowWrites(_WorkspaceCase):
    """#248：窗口写入不能用旧 ICS 覆盖迁移后的日历。"""

    def test_add_window_preserves_calendar_only_events(self):
        self.write_routine()
        migrate.apply_migration_to_ics(self.ws, self.ws / "_bak")
        old_uid = self.ics_events()[0]["uid"]
        jsc_migrate.jsc_apply_migration(self.ws)
        rc, _, err = self.cli("set-time", "--window", "wake", "--start", "08:05", "--end", "08:30")
        self.assertEqual(rc, 0, err)
        calendar = self.ws / "calendar"
        before = {p.name: p.read_bytes() for p in calendar.glob("*.ics")}

        for title, extra in [("看牙", []), ("周会", ["--rrule", "FREQ=WEEKLY"])]:
            rc, _, err = self.cli(
                "create", "--title", title, "--start", START, "--end", END, "--now", NOW, *extra
            )
            self.assertEqual(rc, 0, err)
        env = store.load_store(self.ws)
        created = [e for e in store.all_events(env) if e["uid"] != old_uid]
        self.assertEqual(len(created), 2)
        created[0]["x-rtc:note"] = "保留原始扩展"
        store.save_store(self.ws, env)

        rc, _, err = self.cli(
            "add-window",
            "--id",
            "once",
            "--label",
            "提醒",
            "--start",
            "10:00",
            "--end",
            "10:10",
            "--interval",
            "5",
            "--oneoff",
            "--date",
            "2027-01-20",
            "--ack",
            "知道了",
        )
        self.assertEqual(rc, 0, err)
        after = store.load_store(self.ws)
        for event in created:
            self.assertEqual(store.get_event(after, event["uid"]), event)
        self.assertEqual(store.find_uid(after, "wake"), old_uid)
        self.assertIsNotNone(store.find_uid(after, "once"))
        self.assertEqual(len(store.all_events(after)), 4)
        self.assertEqual(calindex.diff_with_source(self.ws), [])
        self.assertEqual({p.name: p.read_bytes() for p in calendar.glob("*.ics")}, before)

    def test_window_update_without_legacy_files_keeps_uid(self):
        self.write_routine()
        jsc_migrate.jsc_apply_migration(self.ws)
        rc, _, err, uid = self.create_once()
        self.assertEqual(rc, 0, err)
        wake_uids = []
        for start in ("08:05", "08:10"):
            rc, _, err = self.cli("set-time", "--window", "wake", "--start", start, "--end", "08:30")
            self.assertEqual(rc, 0, err)
            env = store.load_store(self.ws)
            self.assertEqual(len(store.all_events(env)), 2)
            self.assertIsNotNone(store.get_event(env, uid))
            wake_uid = store.find_uid(env, "wake")
            self.assertIsNotNone(wake_uid)
            wake_uids.append(wake_uid)
            self.assertIn(start, store.get_event(env, wake_uid)["start"])
        self.assertEqual(wake_uids[0], wake_uids[1])
        self.assertFalse((self.ws / "calendar").exists())

    def test_invalid_calendar_cannot_be_replaced_by_partial_view(self):
        self.write_routine()
        jsc_migrate.jsc_apply_migration(self.ws)
        path = store.store_path(self.ws)
        path.write_bytes(b'{"events":[{"uid":"missing-start"}]}')
        before = path.read_bytes()
        with self.assertRaises(ics.IcsError):
            sync.sync_routine_windows_to_ics(self.ws)
        self.assertEqual(path.read_bytes(), before)

    def test_failed_projection_keeps_previous_event(self):
        self.write_routine()
        jsc_migrate.jsc_apply_migration(self.ws)
        sync.sync_routine_windows_to_ics(self.ws)
        before = store.load_store(self.ws)
        routine = _fixture_routine()
        routine["timezone"] = "America/New_York"
        routine["alarmWindows"][0].update(
            oneOff=True, validFrom="2027-11-07", validUntil="2027-11-07", start="01:30", end="01:40"
        )
        self.write_routine(routine)
        with mock.patch("sys.stderr") as err:
            sync.sync_routine_windows_to_ics(self.ws)
        err.write.assert_called()
        after = store.load_store(self.ws)
        self.assertEqual(after["events"], before["events"])
        self.assertEqual(after["aliases"], before["aliases"])

    def test_concurrent_event_write_between_read_and_save_raises_conflict(self):
        self.write_routine()
        jsc_migrate.jsc_apply_migration(self.ws)
        rc, _, err, uid = self.create_once()
        self.assertEqual(rc, 0, err)
        env = store.load_store(self.ws)
        concurrent = store.get_event(env, uid)
        self.assertIsNotNone(concurrent)
        # 回退到并发 create 之前，再由注入点在读取之后把这条事件落盘。
        env["events"] = [e for e in store.all_events(env) if e["uid"] != uid]
        env["aliases"] = {a: u for a, u in (env.get("aliases") or {}).items() if u != uid}
        store.save_store(self.ws, env)
        before = store.load_store(self.ws)

        real_routine_events = sync._routine_events

        def inject_concurrent_write(*args, **kwargs):
            later = store.load_store(self.ws)
            store.upsert_event(later, concurrent)
            store.save_store(self.ws, later)
            return real_routine_events(*args, **kwargs)

        with (
            mock.patch.object(sync, "_routine_events", side_effect=inject_concurrent_write),
            self.assertRaises(core.Conflict),
        ):
            sync.sync_routine_windows_to_ics(self.ws)
        after = store.load_store(self.ws)
        self.assertEqual(store.get_event(after, uid), concurrent)
        self.assertEqual(
            [e["uid"] for e in store.all_events(after)],
            [e["uid"] for e in store.all_events(before)] + [uid],
        )

        # 时刻表写命令的同步兜底必须把冲突报出来，且不能抹掉并发事件。
        with (
            mock.patch.object(sync, "_routine_events", side_effect=inject_concurrent_write),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            core._sync_routine_truth_if_writer(core.cmd_add_window, argparse.Namespace())
        self.assertIn("Conflict", err.getvalue())
        self.assertEqual(store.get_event(store.load_store(self.ws), uid), concurrent)

    def test_routine_sync_holds_exclusive_lock_across_read_and_save(self):
        self.write_routine()
        jsc_migrate.jsc_apply_migration(self.ws)
        calls: list[str] = []
        real_lock = core._exclusive_file_lock
        real_read = rtc_db.read_jsc_store
        real_save = store.save_store

        @contextlib.contextmanager
        def tracking_lock(path: Path):
            calls.append("lock")
            with real_lock(path):
                yield

        def tracking_read(ws: Path):
            calls.append("read")
            return real_read(ws)

        def tracking_save(ws: Path, envelope: dict):
            calls.append("save")
            return real_save(ws, envelope)

        with (
            mock.patch.object(core, "_exclusive_file_lock", side_effect=tracking_lock),
            mock.patch.object(rtc_db, "read_jsc_store", side_effect=tracking_read),
            mock.patch.object(store, "save_store", side_effect=tracking_save),
        ):
            sync.sync_routine_windows_to_ics(self.ws)
        self.assertLess(calls.index("lock"), calls.index("read"))
        self.assertLess(calls.index("read"), calls.index("save"))


class TestCalindexConsistency(_WorkspaceCase):
    """G：索引可删可重建，重建后与直扫 ``calendar/*.ics`` 逐条一致。"""

    def test_index_refreshed_after_event_create(self):
        rc, _, err, _ = self.create_once()
        self.assertEqual(rc, 0, err)
        self.assertEqual(calindex.diff_with_source(self.ws), [])
        indexed = {e["uid"] for e in calindex.all_events(self.ws)}
        truth = {e["uid"] for e in self.ledger_events()}
        self.assertEqual(indexed, truth)

    def test_deleted_index_rebuild_matches_source(self):
        rc, _, err, _ = self.create_once()
        self.assertEqual(rc, 0, err)
        for side in calindex.index_path(self.ws).parent.glob("calendar-index.db*"):
            side.unlink()
        self.assertFalse(calindex.index_path(self.ws).exists())
        sync.rebuild_ics_from_shadow(self.ws)
        self.assertEqual(calindex.diff_with_source(self.ws), [])
        indexed = {e["uid"] for e in calindex.all_events(self.ws)}
        truth = {e["uid"] for e in self.ledger_events()}
        self.assertEqual(indexed, truth)

    def test_index_consistent_after_window_sync(self):
        self.write_routine()
        migrate.apply_migration_to_ics(self.ws, self.ws / "_bak")
        rc, _, err = self.cli("set-time", "--window", "wake", "--start", "08:05", "--end", "08:30")
        self.assertEqual(rc, 0, err)
        self.assertEqual(calindex.diff_with_source(self.ws), [])


class TestLedgerTitles(_WorkspaceCase):
    """L1 #414：标题以 JSCalendar 账本为准，旧 ``.ics`` 只是导出出口不再参与对账。

    - ``export`` 按账本渲染 SUMMARY，不为旧 ``.ics`` 的差异报漂移（历史「影子空标题」口径
      随影子账本一起退役）。
    - ``rebuild-ics`` 只在账本标题为空时从 ``.ics`` 的 SUMMARY 回填，已有标题一律不动。
    """

    UID = "bbbbbbbb-2222-4bbb-8bbb-000000000002@rtc-kit"

    def _seed(self, title: str | None = None) -> None:
        self.write_routine()
        ics.write_events(self.ws, [_event(uid=self.UID, summary="起床")])
        event = _event(uid=self.UID) if title is None else _event(uid=self.UID, title=title)
        events.save_events(self.ws, {"version": 1, "events": [event], "aliases": {}})

    def test_export_uses_ledger_not_stale_ics_title(self):
        self._seed()
        rc, out, err = self.cli("export")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("标题不一致", err)
        # 账本里这条事件没有标题：导出按账本兜底成 uid，不采用旧 .ics 的「起床」。
        self.assertIn(f"SUMMARY:{self.UID}", out)
        self.assertNotIn("SUMMARY:起床", out)
        self.assertEqual(sync.diff_shadow_vs_ics(self.ws), [])

    def test_rebuild_backfills_title_into_ledger(self):
        self._seed()
        rc, _, err = self.cli("rebuild-ics")
        self.assertEqual(rc, 0, err)
        stored = events.all_events(events.load_events(self.ws))
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0].get("title"), "起床")
        self.assertEqual(sync.diff_shadow_vs_ics(self.ws), [])

    def test_existing_title_never_overwritten(self):
        self.write_routine()
        ics.write_events(self.ws, [_event(uid=self.UID, summary="旧标题")])
        events.save_events(
            self.ws, {"version": 1, "events": [_event(uid=self.UID, title="新标题")], "aliases": {}}
        )
        rc, _, err = self.cli("rebuild-ics")
        self.assertEqual(rc, 0, err)
        stored = events.all_events(events.load_events(self.ws))
        self.assertEqual(stored[0].get("title"), "新标题")


if __name__ == "__main__":
    unittest.main()
