#!/usr/bin/env python3
"""L2 P5：事件级 CRUD（create / edit / complete / cancel / undo）+ owner/deadline/reminderPolicy。

覆盖：

- 全链路：create → edit → complete → cancel → undo，字段持久化、审计 old/new、history 留痕。
- 幂等：同 uid 重复 create 不产生第二条，不涨审计 / history。
- 撤销口径：只当天有效；跨日拒绝；无痕迹失败；当前非 cancelled 不复活。
- 并发：摘要守卫命中别人写入 → ``Conflict``，磁盘文件不被覆盖。
- 校验：owner / 时刻顺序 / deadline / 分钟数 / 空标题拒绝（退出 3）；找不到事件退出 4。
- 旧命令零变化：事件命令跑完后，五条旧命令 stdout+stderr+退出码 SHA256 逐字节一致。

运行：
    python code/tests/test_events_p5.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_audit as audit  # noqa: E402
import rtc_core as core  # noqa: E402
import rtc_event_cmd as event_cmd  # noqa: E402
import rtc_events as events  # noqa: E402
import rtc_history as hist  # noqa: E402
import rtc_jscalendar_store as jsc_store  # noqa: E402
import rtc_migrate as jsc_migrate  # noqa: E402

RTC = REPO / "code" / "rtc.py"
REPORT = REPO / "code" / "rtc_report.py"
ENV = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")

FIXTURE_DAY = "2026-11-30"
FIXTURE_NOW = f"{FIXTURE_DAY}T06:00:00+08:00"
DUE_NOW = f"{FIXTURE_DAY}T06:30:00+08:00"
CREATE_NOW = "2026-11-28T10:00:00+08:00"
NEXT_DAY_NOW = "2026-11-29T10:06:00+08:00"
START_ISO = "2026-12-01T15:00:00+08:00"
END_ISO = "2026-12-01T15:30:00+08:00"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _norm_status(name: str, out: str) -> str:
    """黄金快照比对前剥掉 status JSON 的 clock 遥测块（口径同 P1 快照助手）。"""
    if name != "status":
        return out
    try:
        data = json.loads(out)
    except ValueError:
        return out
    if isinstance(data, dict):
        data.pop("clock", None)
        return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)
    return out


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


class _WorkspaceCase(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-p5-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()
        self.old_ws = core.WORKSPACE
        core.WORKSPACE = self.ws

    def tearDown(self):
        core.WORKSPACE = self.old_ws
        shutil.rmtree(self.ws, ignore_errors=True)

    def write_routine(self, routine: dict | None = None):
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(routine or _fixture_routine(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def cli(self, *args: str) -> tuple[int, str, str]:
        return _run([sys.executable, str(RTC), "--workspace", str(self.ws), *args])

    def load(self) -> dict:
        return events.load_events(self.ws)

    def first_uid(self) -> str:
        envelope = self.load()
        self.assertEqual(len(events.all_events(envelope)), 1)
        return events.all_events(envelope)[0]["uid"]

    def audit_records(self) -> list[dict]:
        return audit.read_events(self.ws / "state" / "audit.jsonl")

    def create_event(self, *extra: str, title: str = "看牙") -> tuple[int, str, str, str]:
        rc, out, err = self.cli(
            "create",
            "--title",
            title,
            "--start",
            "2026-12-01T15:00:00+08:00",
            "--end",
            "2026-12-01T15:30:00+08:00",
            "--now",
            CREATE_NOW,
            *extra,
        )
        uid = self.first_uid() if rc == 0 else ""
        return rc, out, err, uid


class TestEventCreate(_WorkspaceCase):
    def test_corrupt_legacy_ledger_refuses_write_without_overwrite(self):
        self.write_routine()
        path = events.events_path(self.ws)
        path.write_text("{ not json", encoding="utf-8")
        before = path.read_bytes()

        rc, _, err = self.cli(
            "create",
            "--title",
            "新事件",
            "--start",
            START_ISO,
            "--end",
            END_ISO,
            "--now",
            CREATE_NOW,
        )
        self.assertEqual(rc, 3, err)
        self.assertIn("事件账本损坏", err)
        self.assertEqual(path.read_bytes(), before, "损坏账本不得被空信封覆盖")
        self.assertFalse((self.ws / "calendar").exists(), "拒绝写入后不得产生派生日历")

    def test_corrupt_migrated_ledger_refuses_write_without_overwrite(self):
        self.write_routine()
        rc, _, err, _ = self.create_event(title="迁移前事件")
        self.assertEqual(rc, 0, err)
        jsc_migrate.jsc_apply_migration(self.ws, dry_run=False)
        path = jsc_store.store_path(self.ws)
        path.write_text("{ not json", encoding="utf-8")
        before = path.read_bytes()

        rc, _, err = self.cli(
            "create",
            "--title",
            "新事件",
            "--start",
            START_ISO,
            "--end",
            END_ISO,
            "--now",
            CREATE_NOW,
        )
        self.assertEqual(rc, 3, err)
        self.assertIn("事件账本损坏", err)
        self.assertEqual(path.read_bytes(), before, "损坏的 JSCalendar 账本不得被覆盖")

    def test_create_persists_owner_deadline_and_policy(self):
        rc, _, err, uid = self.create_event(
            "--owner",
            "other:牙医",
            "--deadline",
            "2026-12-01",
            "--pre-remind",
            "30",
            "--ddl-ladder",
            "120",
            "--ddl-ladder",
            "60",
            "--snooze",
            "10",
        )
        self.assertEqual(rc, 0, err)
        ev = events.get_event(self.load(), uid)
        self.assertEqual(ev["owner"], "other:牙医")
        self.assertEqual(ev["deadline"], "2026-12-01")
        self.assertEqual(ev["kind"], "once")
        self.assertIsNone(ev["rrule"])
        self.assertEqual(ev["reminderPolicy"]["preRemind"], {"minutesBefore": 30})
        self.assertEqual(ev["reminderPolicy"]["ddlLadder"], [60, 120])
        self.assertEqual(ev["reminderPolicy"]["snooze"], {"minutes": 10})
        self.assertEqual(ev["status"], "scheduled")

    def test_recurring_kind_from_rrule(self):
        rc, _, err, uid = self.create_event("--rrule", "FREQ=WEEKLY;BYDAY=MO,WE,FR")
        self.assertEqual(rc, 0, err)
        ev = events.get_event(self.load(), uid)
        self.assertEqual(ev["kind"], "recurring")
        self.assertEqual(ev["rrule"], "FREQ=WEEKLY;BYDAY=MO,WE,FR")

    def test_idempotent_create_same_uid_keeps_single_record(self):
        uid = events.new_uid()
        rc, _, err, _ = self.create_event("--uid", uid, title="第一次")
        self.assertEqual(rc, 0, err)
        rc, _, err = self.cli(
            "create",
            "--uid",
            uid,
            "--title",
            "第二次",
            "--start",
            "2026-12-02T09:00:00+08:00",
            "--end",
            "2026-12-02T09:30:00+08:00",
            "--now",
            CREATE_NOW,
        )
        self.assertEqual(rc, 0, err)
        envelope = self.load()
        self.assertEqual(len(events.all_events(envelope)), 1)
        ev = events.get_event(envelope, uid)
        self.assertEqual(ev["title"], "第一次", "同 uid 重复 create 不得覆盖原事件")
        creates = [r for r in self.audit_records() if r["action"] == "create"]
        self.assertEqual(len(creates), 1)

    def test_audit_and_history_written_on_create(self):
        rc, _, err, uid = self.create_event()
        self.assertEqual(rc, 0, err)
        records = self.audit_records()
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["action"], "create")
        self.assertEqual(rec["target"], uid)
        self.assertEqual(rec["actor"], "user")
        self.assertEqual(rec["source"], "event:create")
        self.assertIsNone(rec["old"])
        self.assertIn("event", rec["new"])
        rows = hist.events(uid)
        self.assertEqual([r["kind"] for r in rows], ["create"])
        self.assertEqual(rows[0]["actor"], "user")
        self.assertEqual(rows[0]["source"], "event-cli")

    def test_validation_rejections_exit_3(self):
        base = ["--start", START_ISO, "--end", END_ISO]
        cases: list[list[str]] = [
            ["--title", "", *base],
            ["--title", "x", "--start", END_ISO, "--end", START_ISO],
            ["--title", "x", *base, "--owner", "principal"],
            ["--title", "x", *base, "--deadline", "12/01/2026"],
            ["--title", "x", *base, "--pre-remind", "0"],
            ["--title", "x", *base, "--snooze", "-5"],
        ]
        for i, extra in enumerate(cases):
            with self.subTest(case=i):
                rc, _, err = self.cli("create", "--now", CREATE_NOW, *extra)
                self.assertEqual(rc, 3, err)
                self.assertEqual(self.load()["events"], [])

    def test_create_bad_iso_rejected(self):
        rc, _, err = self.cli(
            "create",
            "--title",
            "x",
            "--start",
            "not-a-time",
            "--end",
            "2026-12-01T15:30:00+08:00",
            "--now",
            CREATE_NOW,
        )
        self.assertEqual(rc, 3, err)

    def test_create_racing_absent_ledger_does_not_drop_first_event(self):
        """读取时账本不存在、保存前别人已建首条：必须冲突，不能空账本覆盖。"""
        stale = events.empty_envelope()
        winner = events.empty_envelope()
        events.upsert_event(
            winner,
            events.map_window(
                {"id": "writer-b", "start": "09:00", "end": "09:05"},
                as_of=date(2026, 11, 30),
            ),
        )
        events.save_events(self.ws, winner)

        with self.assertRaises(core.Conflict):
            event_cmd._save_envelope(self.ws, stale, None)

        disk = self.load()
        self.assertEqual(len(events.all_events(disk)), 1)
        self.assertEqual(events.all_events(disk)[0]["source"]["routineId"], "writer-b")


class TestEventCreateFromPhrase(_WorkspaceCase):
    """P4 接线：``create --when`` 中文短语落账；解析口径复用 rtc_nlu 既有单测。"""

    _WINDOW = timedelta(minutes=4)

    def latest_uid(self) -> str:
        return events.all_events(self.load())[-1]["uid"]

    def create_when(self, phrase: str, *extra: str, title: str = "提醒") -> tuple[int, str, str, str]:
        rc, out, err = self.cli("create", "--title", title, "--when", phrase, "--now", CREATE_NOW, *extra)
        uid = self.latest_uid() if rc == 0 else ""
        return rc, out, err, uid

    def _assert_offset_window(self, ev: dict) -> None:
        start = datetime.fromisoformat(ev["start"])
        end = datetime.fromisoformat(ev["end"])
        self.assertIsNotNone(start.tzinfo, "start 必须带偏移")
        self.assertIsNotNone(end.tzinfo, "end 必须带偏移")
        self.assertEqual(end - start, self._WINDOW, "NLU 派生窗口默认 4 分钟")

    def test_recurring_phrases_persist_rrule_and_first_slot(self):
        cases: list[tuple[str, str]] = [
            ("每周三晚上八点", "FREQ=WEEKLY;BYDAY=WE"),
            ("每周一三五", "FREQ=WEEKLY;BYDAY=MO,WE,FR"),
            ("每天早上八点", "FREQ=DAILY"),
            ("每年11月5日", "FREQ=YEARLY;BYMONTH=11;BYMONTHDAY=5"),
            ("每月1号", "FREQ=MONTHLY;BYMONTHDAY=1"),
            ("每3天", "FREQ=DAILY;INTERVAL=3"),
            ("每2周", "FREQ=WEEKLY;INTERVAL=2"),
            ("每4个月", "FREQ=MONTHLY;INTERVAL=4"),
            ("隔周锻炼", "FREQ=WEEKLY;INTERVAL=2"),
            ("隔周周三下午三点", "FREQ=WEEKLY;INTERVAL=2;BYDAY=WE"),
            ("每个工作日", "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"),
            (
                "每月最后一个工作日",
                "FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR,SA,SU;BYSETPOS=-1;X-RTC-CALENDAR=CN-WORKDAY",
            ),
            ("每年第3周的周三", "FREQ=YEARLY;BYDAY=WE;BYSETPOS=3"),
        ]
        for phrase, rrule in cases:
            with self.subTest(phrase=phrase):
                rc, _, err, uid = self.create_when(phrase)
                self.assertEqual(rc, 0, err)
                ev = events.get_event(self.load(), uid)
                self.assertEqual(ev["kind"], "recurring")
                self.assertEqual(ev["rrule"], rrule)
                self._assert_offset_window(ev)

    def test_recurring_first_slot_pinned_for_two_cases(self):
        rc, _, err, uid = self.create_when("每月1号")
        self.assertEqual(rc, 0, err)
        ev = events.get_event(self.load(), uid)
        self.assertEqual(ev["start"], "2026-12-01T09:00:00+08:00")

        rc, _, err, uid = self.create_when("每天早上八点", title="喝水")
        self.assertEqual(rc, 0, err)
        ev = events.get_event(self.load(), uid)
        self.assertEqual(ev["start"], "2026-11-29T08:00:00+08:00")

    def test_once_phrases_persist_null_rrule(self):
        phrases = ["明天早上八点", "明天下午三点", "下周三下午3点", "半小时后"]
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                rc, _, err, uid = self.create_when(phrase)
                self.assertEqual(rc, 0, err)
                ev = events.get_event(self.load(), uid)
                self.assertEqual(ev["kind"], "once")
                self.assertIsNone(ev["rrule"])
                self._assert_offset_window(ev)

    def test_default_time_notice_confirm_and_override(self):
        # 确认路径：缺时刻短语显式提示默认 09:00，并照此落账。
        rc, out, err, uid = self.create_when("下周三", title="周会")
        self.assertEqual(rc, 0, err)
        self.assertIn("未指定时刻，已按默认 09:00", out)
        self.assertIn("改时刻", out)
        self.assertEqual(events.get_event(self.load(), uid)["start"], "2026-12-02T09:00:00+08:00")

        # 改时刻路径：短语写明时刻后不再提示，start 采用新时刻。
        rc, out, err, uid = self.create_when("下周三下午3点", title="周会")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("未指定时刻，已按默认 09:00", out)
        self.assertEqual(events.get_event(self.load(), uid)["start"], "2026-12-02T15:00:00+08:00")

    def test_when_conflicts_with_structured_args_exit_3(self):
        cases = [
            ["--start", START_ISO],
            ["--end", END_ISO],
            ["--rrule", "FREQ=DAILY"],
        ]
        for extra in cases:
            with self.subTest(extra=extra):
                rc, _, err = self.cli(
                    "create",
                    "--title",
                    "x",
                    "--when",
                    "明天八点",
                    "--now",
                    CREATE_NOW,
                    *extra,
                )
                self.assertEqual(rc, 3, err)
                self.assertEqual(self.load()["events"], [])

    def test_unsupported_phrases_exit_2_and_leave_ledger_empty(self):
        phrases = ["每月最后一个周五", "工作日", "节假日", "嘀嘀嗒嗒"]
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                rc, _, err = self.cli("create", "--title", "x", "--when", phrase, "--now", CREATE_NOW)
                self.assertEqual(rc, 2, err)
                self.assertEqual(self.load()["events"], [])

    def test_create_once_event_lands_in_ledger_and_plan_sees_it(self):
        self.write_routine()
        rc, _, err = self.cli(
            "create",
            "--title",
            "交材料",
            "--start",
            "2026-11-30T09:00:00+08:00",
            "--end",
            "2026-11-30T09:04:00+08:00",
            "--now",
            FIXTURE_NOW,
        )
        self.assertEqual(rc, 0, err)
        catalog = events.all_events(events.load_events(self.ws))
        self.assertEqual(len(catalog), 1, "create 必须落事件账本（JSC 真相 / 未迁移回退影子）")
        self.assertEqual(catalog[0].get("title") or catalog[0].get("summary"), "交材料")
        rc, _, err = self.cli("plan", "--now", FIXTURE_NOW)
        self.assertEqual(rc, 0, err)
        state = json.loads((self.ws / "state" / "alarms.json").read_text(encoding="utf-8"))
        labels = [w["label"] for w in state["windows"]]
        self.assertIn("交材料", labels, "新建的一次性事件必须被 plan 调度")


class TestEventEditCompleteCancel(_WorkspaceCase):
    def test_edit_partial_update_persists_old_new_audit(self):
        rc, _, err, uid = self.create_event(title="看牙")
        self.assertEqual(rc, 0, err)
        prior = events.get_event(self.load(), uid)

        rc, _, err = self.cli(
            "edit",
            "--uid",
            uid,
            "--title",
            "洗牙",
            "--owner",
            "other:牙医",
            "--pre-remind",
            "15",
            "--now",
            "2026-11-28T10:05:00+08:00",
        )
        self.assertEqual(rc, 0, err)
        ev = events.get_event(self.load(), uid)
        self.assertEqual(ev["title"], "洗牙")
        self.assertEqual(ev["owner"], "other:牙医")
        self.assertEqual(ev["reminderPolicy"]["preRemind"], {"minutesBefore": 15})
        # 未改字段保持原样
        self.assertEqual(ev["start"], prior["start"])
        self.assertEqual(ev["deadline"], prior["deadline"])

        edit_records = [r for r in self.audit_records() if r["action"] == "edit"]
        self.assertEqual(len(edit_records), 1)
        self.assertEqual(edit_records[0]["old"]["event"]["title"], "看牙")
        self.assertEqual(edit_records[0]["new"]["event"]["title"], "洗牙")
        self.assertEqual([r["kind"] for r in hist.events(uid) if r["kind"] == "edit"], ["edit"])

    def test_edit_by_alias_after_migration(self):
        # 旧 id 别名命中：手工塞一条带别名的投影事件。
        envelope = self.load()
        projected = events.map_window(
            {"id": "wake", "start": "07:00", "end": "07:25", "dateTypes": ["workday"]},
            as_of=date.fromisoformat(FIXTURE_DAY),
        )
        events.upsert_event(envelope, projected)
        events.save_events(self.ws, envelope)

        rc, _, err = self.cli("edit", "--alias", "wake", "--title", "晨练", "--now", CREATE_NOW)
        self.assertEqual(rc, 0, err)
        ev = events.get_event(self.load(), projected["uid"])
        self.assertEqual(ev["title"], "晨练")

    def test_edit_not_found_exit_4(self):
        rc, _, err = self.cli("edit", "--uid", "nobody@rtc-kit", "--title", "x", "--now", CREATE_NOW)
        self.assertEqual(rc, 4, err)

    def test_complete_marks_done(self):
        rc, _, err, uid = self.create_event()
        self.assertEqual(rc, 0, err)
        rc, _, err = self.cli("complete", "--uid", uid, "--now", "2026-11-28T10:10:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(events.get_event(self.load(), uid)["status"], "done")
        records = [r for r in self.audit_records() if r["action"] == "complete"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["old"]["event"]["status"], "scheduled")
        self.assertEqual(records[0]["new"]["event"]["status"], "done")

    def test_complete_already_done_is_noop(self):
        rc, _, err, uid = self.create_event()
        self.cli("complete", "--uid", uid, "--now", CREATE_NOW)
        rc, _, err = self.cli("complete", "--uid", uid, "--now", CREATE_NOW)
        self.assertEqual(rc, 0, err)
        self.assertEqual(len([r for r in self.audit_records() if r["action"] == "complete"]), 1)

    def test_cancel_and_undo_restores_snapshot(self):
        rc, _, err, uid = self.create_event(title="取快递")
        self.assertEqual(rc, 0, err)
        prior = events.get_event(self.load(), uid)

        rc, _, err = self.cli("cancel", "--uid", uid, "--now", "2026-11-28T10:05:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(events.get_event(self.load(), uid)["status"], "cancelled")

        rc, _, err = self.cli("cancel", "--uid", uid, "--undo", "--now", "2026-11-28T10:06:00+08:00")
        self.assertEqual(rc, 0, err)
        ev = events.get_event(self.load(), uid)
        self.assertEqual(ev["status"], "scheduled")
        self.assertEqual(ev["title"], prior["title"])
        self.assertEqual(ev["start"], prior["start"])
        self.assertEqual(ev["reminderPolicy"], prior["reminderPolicy"])
        undo = [r for r in self.audit_records() if r["action"] == "cancel-undo"]
        self.assertEqual(len(undo), 1)
        self.assertEqual([r["kind"] for r in hist.events(uid) if r["kind"] == "cancel-undo"], ["cancel-undo"])

    def test_cross_day_undo_rejected(self):
        rc, _, err, uid = self.create_event()
        self.cli("cancel", "--uid", uid, "--now", "2026-11-28T10:05:00+08:00")
        rc, _, err = self.cli("cancel", "--uid", uid, "--undo", "--now", NEXT_DAY_NOW)
        self.assertEqual(rc, 4, err)
        self.assertEqual(events.get_event(self.load(), uid)["status"], "cancelled")

    def test_undo_without_trace_fails_cleanly(self):
        rc, _, err, uid = self.create_event()
        rc, _, err = self.cli("cancel", "--uid", uid, "--undo", "--now", CREATE_NOW)
        self.assertEqual(rc, 4, err)
        self.assertEqual(events.get_event(self.load(), uid)["status"], "scheduled")

    def test_cancel_not_found_exit_4(self):
        rc, _, err = self.cli("cancel", "--uid", "nobody@rtc-kit", "--now", CREATE_NOW)
        self.assertEqual(rc, 4, err)

    def test_cancel_terminal_state_rejected(self):
        rc, _, err, uid = self.create_event()
        self.cli("complete", "--uid", uid, "--now", CREATE_NOW)
        rc, _, err = self.cli("cancel", "--uid", uid, "--now", CREATE_NOW)
        self.assertEqual(rc, 4, err)

    def test_concurrent_edit_conflict_does_not_overwrite(self):
        rc, _, err, uid = self.create_event()
        self.assertEqual(rc, 0, err)
        original = events.get_event(self.load(), uid)

        real_digest = core.file_digest
        calls = {"n": 0}

        def fake_digest(p):
            calls["n"] += 1
            if calls["n"] == 1:
                return real_digest(p)
            return "stale-digest-injected"

        core.file_digest = fake_digest
        self.addCleanup(setattr, core, "file_digest", real_digest)

        args = argparse.Namespace(
            uid=uid,
            alias=None,
            title="并发改名",
            start=None,
            end=None,
            rrule=None,
            owner=None,
            deadline=None,
            pre_remind=None,
            ddl_ladder=None,
            snooze=None,
            now=CREATE_NOW,
        )
        with self.assertRaises(core.Conflict):
            event_cmd.cmd_event_edit(args)
        disk = events.get_event(self.load(), uid)
        self.assertEqual(disk["title"], original["title"], "冲突写入不得覆盖磁盘内容")


def _capture_five(ws: Path) -> dict[str, dict[str, str]]:
    commands: dict[str, list[str]] = {
        "status": [sys.executable, str(RTC), "--workspace", str(ws), "status", "--json"],
        "history": [sys.executable, str(RTC), "--workspace", str(ws), "history", FIXTURE_DAY],
        "schedule": [sys.executable, str(RTC), "--workspace", str(ws), "schedule", FIXTURE_DAY],
        "due": [sys.executable, str(RTC), "--workspace", str(ws), "due", "--now", DUE_NOW],
        "report": [sys.executable, str(REPORT), "--workspace", str(ws), "--date", FIXTURE_DAY],
    }
    snap: dict[str, dict[str, str]] = {}
    for name, cmd in commands.items():
        rc, out, err = _run(cmd)
        snap[name] = {
            "rc": _sha(str(rc)),
            "stdout": _sha(_norm_status(name, out)),
            "stderr": _sha(err),
            "rc_value": str(rc),
        }
    return snap


class TestGoldenRegression(_WorkspaceCase):
    def test_old_commands_byte_identical_after_event_writes(self):
        self.write_routine()
        _run([sys.executable, str(RTC), "--workspace", str(self.ws), "plan", "--now", FIXTURE_NOW])

        before = _capture_five(self.ws)

        ws2 = Path(tempfile.mkdtemp(prefix="rtc-p5-golden-"))
        shutil.copytree(self.ws, ws2, dirs_exist_ok=True)
        try:
            rc, out, err = _run(
                [
                    sys.executable,
                    str(RTC),
                    "--workspace",
                    str(ws2),
                    "create",
                    "--title",
                    "事件命令",
                    "--start",
                    "2026-12-01T15:00:00+08:00",
                    "--end",
                    "2026-12-01T15:30:00+08:00",
                    "--now",
                    CREATE_NOW,
                ]
            )
            self.assertEqual(rc, 0, err or out)
            uid = events.all_events(events.load_events(ws2))[0]["uid"]
            _run(
                [
                    sys.executable,
                    str(RTC),
                    "--workspace",
                    str(ws2),
                    "edit",
                    "--uid",
                    uid,
                    "--title",
                    "改名",
                    "--now",
                    CREATE_NOW,
                ]
            )
            _run(
                [
                    sys.executable,
                    str(RTC),
                    "--workspace",
                    str(ws2),
                    "cancel",
                    "--uid",
                    uid,
                    "--now",
                    CREATE_NOW,
                ]
            )

            after = _capture_five(ws2)
            for name in before:
                with self.subTest(command=name):
                    self.assertEqual(before[name]["rc_value"], after[name]["rc_value"], "退出码变了")
                    self.assertEqual(before[name]["stdout"], after[name]["stdout"], "stdout 不一致")
                    self.assertEqual(before[name]["stderr"], after[name]["stderr"], "stderr 不一致")
        finally:
            shutil.rmtree(ws2, ignore_errors=True)


class TestHotPathGuard(unittest.TestCase):
    TICK_MODULES = [
        "rtc.py",
        "rtc_core.py",
        "rtc_plan.py",
        "rtc_due_wake.py",
        "rtc_once.py",
        "rtc_brief.py",
        "rtc_report.py",
        "rtc_wake.py",
        "rtc_recovery.py",
        "rtc_metrics.py",
        "rtc_history.py",
        "rtc_archive.py",
        "rtc_ics.py",
    ]

    def test_tick_modules_do_not_import_events_stack(self):
        code_dir = REPO / "code"
        for name in self.TICK_MODULES:
            src = (code_dir / name).read_text(encoding="utf-8")
            for line in src.splitlines():
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                self.assertNotIn("rtc_events", stripped, f"{name} 热路径不得 import rtc_events")
                self.assertNotIn("rtc_migrate", stripped, f"{name} 热路径不得 import rtc_migrate")


class TestStructuredTimeGuard(_WorkspaceCase):
    """#263：结构化 --start/--end 防呆警告 + RFC 9557 回显；自然语言时间优先 --when。"""

    def setUp(self):
        super().setUp()
        self.write_routine()

    def test_create_echoes_rfc9557_local_time_and_uid(self):
        rc, out, err, uid = self.create_event()
        self.assertEqual(rc, 0, err)
        self.assertIn(uid, out)
        self.assertIn("2026-12-01T15:00:00+08:00[Asia/Shanghai]", out)
        self.assertIn("2026-12-01T15:30:00+08:00[Asia/Shanghai]", out)

    def test_edit_echoes_updated_rfc9557_and_uid(self):
        rc, _, err, uid = self.create_event()
        self.assertEqual(rc, 0, err)
        rc, out, err = self.cli(
            "edit",
            "--uid",
            uid,
            "--start",
            "2026-12-02T09:00:00+08:00",
            "--end",
            "2026-12-02T09:30:00+08:00",
            "--now",
            "2026-11-28T10:05:00+08:00",
        )
        self.assertEqual(rc, 0, err)
        self.assertIn(uid, out)
        self.assertIn("2026-12-02T09:00:00+08:00[Asia/Shanghai]", out)
        self.assertIn("2026-12-02T09:30:00+08:00[Asia/Shanghai]", out)

    def test_naive_iso_rejected_on_create_and_edit(self):
        rc, _, err = self.cli(
            "create",
            "--title",
            "x",
            "--start",
            "2026-12-01T15:00:00",
            "--end",
            "2026-12-01T15:30:00",
            "--now",
            CREATE_NOW,
        )
        self.assertEqual(rc, 3, err)
        self.assertIn("--when", err)
        self.assertEqual(self.load()["events"], [])
        rc, _, err, uid = self.create_event()
        self.assertEqual(rc, 0, err)
        rc, _, err = self.cli("edit", "--uid", uid, "--start", "2026-12-02T09:00:00", "--now", CREATE_NOW)
        self.assertEqual(rc, 3, err)
        self.assertIn("--when", err)

    def test_past_structured_start_warns_but_succeeds(self):
        rc, out, err = self.cli(
            "create",
            "--title",
            "过去的事",
            "--start",
            "2026-11-01T09:00:00+08:00",
            "--end",
            "2026-11-01T09:30:00+08:00",
            "--now",
            CREATE_NOW,
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("⚠️", err)
        self.assertIn("早于当前时刻", err)
        self.assertEqual(len(events.all_events(self.load())), 1)
        self.assertIn("2026-11-01T09:00:00+08:00[Asia/Shanghai]", out)

    def test_offset_mismatch_warns_and_echoes_workspace_local_time(self):
        rc, out, err = self.cli(
            "create",
            "--title",
            "跨时区写法",
            "--start",
            "2026-12-01T15:00:00+00:00",
            "--end",
            "2026-12-01T15:30:00+00:00",
            "--now",
            CREATE_NOW,
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("不一致", err)
        self.assertIn("2026-12-01T23:00:00+08:00[Asia/Shanghai]", out)

    def test_far_future_structured_start_warns(self):
        rc, _, err = self.cli(
            "create",
            "--title",
            "太远了",
            "--start",
            "2040-01-01T09:00:00+08:00",
            "--end",
            "2040-01-01T09:30:00+08:00",
            "--now",
            CREATE_NOW,
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("超过 10 年", err)

    def test_when_path_has_no_guard_noise_and_echoes_rfc9557(self):
        rc, out, err = self.cli("create", "--title", "开会", "--when", "明天下午三点", "--now", CREATE_NOW)
        self.assertEqual(rc, 0, err)
        self.assertNotIn("⚠️", err)
        self.assertIn("2026-11-29T15:00:00+08:00[Asia/Shanghai]", out)


class TestMigratedWritePreservesJscFields(_WorkspaceCase):
    """#373：已迁移工作区事件写命令不得经 legacy 往返清空 JSCalendar 标准字段。"""

    def setUp(self):
        super().setUp()
        self.write_routine()
        self.manifest = jsc_store.manifest_path(self.ws)
        self.manifest.parent.mkdir(parents=True, exist_ok=True)
        self.manifest.write_text("{}", encoding="utf-8")
        self.rich_uid = "550e8400-e29b-41d4-a716-446655440000@rtc-kit"
        self.utc_uid = "550e8400-e29b-41d4-a716-446655440001@rtc-kit"
        self.rich = {
            "@type": "Event",
            "uid": self.rich_uid,
            "start": "2026-12-01T09:00:00",
            "timeZone": "Asia/Shanghai",
            "duration": "P1M",
            "title": "月度复盘",
            "status": "confirmed",
            "privacy": "private",
            "alerts": [{"action": "display", "trigger": "-PT15M", "relatedTo": "start"}],
            "alertOverrides": {
                "2026-12-08T09:00:00": {"action": "display", "trigger": "-PT5M", "relatedTo": "start"}
            },
            "recurrenceOverrides": {"2026-12-15T09:00:00": {"status": "cancelled"}},
            "excludedRecurrenceRules": ["2026-12-25T09:00:00"],
            "x-rtc:status": "scheduled",
            "x-rtc:summary": "月度复盘",
            "x-rtc:aliases": ["monthly"],
        }
        self.utc_event = {
            "@type": "Event",
            "uid": self.utc_uid,
            "start": "2026-12-02T10:00:00Z",
            "duration": "PT30M",
            "title": "UTC 例会",
            "privacy": "secret",
            "x-rtc:status": "scheduled",
        }
        env = jsc_store.empty_envelope()
        jsc_store.upsert_event(env, dict(self.rich))
        jsc_store.upsert_event(env, dict(self.utc_event))
        jsc_store.save_store(self.ws, env)

    def _jsc(self) -> dict[str, dict]:
        return {e["uid"]: e for e in jsc_store.all_events(jsc_store.load_store(self.ws, strict=True))}

    def _assert_rich_intact(self, current: dict) -> None:
        for key in (
            "privacy",
            "alerts",
            "alertOverrides",
            "recurrenceOverrides",
            "excludedRecurrenceRules",
            "timeZone",
            "duration",
        ):
            self.assertEqual(current.get(key), self.rich[key], key)

    def test_create_does_not_rewrite_existing_jsc_objects(self):
        rc, _, err = self.cli(
            "create",
            "--title",
            "新事件",
            "--start",
            START_ISO,
            "--end",
            END_ISO,
            "--now",
            CREATE_NOW,
        )
        self.assertEqual(rc, 0, err)
        stored = self._jsc()
        self.assertEqual(len(stored), 3)
        self.assertEqual(stored[self.rich_uid], self.rich)
        self.assertEqual(stored[self.utc_uid], self.utc_event)

    def test_edit_complete_cancel_keep_standard_fields_and_p1m_duration(self):
        rc, _, err = self.cli("edit", "--uid", self.rich_uid, "--title", "改标题", "--now", CREATE_NOW)
        self.assertEqual(rc, 0, err)
        stored = self._jsc()
        self.assertEqual(stored[self.rich_uid]["title"], "改标题")
        self._assert_rich_intact(stored[self.rich_uid])
        self.assertEqual(stored[self.utc_uid], self.utc_event)

        for command in ("cancel", "complete"):
            rc, _, err = self.cli(command, "--uid", self.rich_uid, "--now", CREATE_NOW)
            self.assertEqual(rc, 0, err)
            stored = self._jsc()
            self._assert_rich_intact(stored[self.rich_uid])
            self.assertEqual(stored[self.utc_uid], self.utc_event)

    def test_edit_start_end_recomputes_duration_but_keeps_timezone(self):
        rc, _, err = self.cli(
            "edit",
            "--uid",
            self.rich_uid,
            "--start",
            "2026-12-03T09:00:00+08:00",
            "--end",
            "2026-12-03T10:15:00+08:00",
            "--now",
            CREATE_NOW,
        )
        self.assertEqual(rc, 0, err)
        current = self._jsc()[self.rich_uid]
        self.assertEqual(current["start"], "2026-12-03T09:00:00")
        self.assertEqual(current["duration"], "PT1H15M")
        self.assertEqual(current["timeZone"], "Asia/Shanghai")
        for key in ("privacy", "alerts", "alertOverrides", "recurrenceOverrides", "excludedRecurrenceRules"):
            self.assertEqual(current.get(key), self.rich[key], key)


class TestContractValidationVisibility(_WorkspaceCase):
    """#446：契约校验降级必须可观测；契约文件缺失属部署损坏，显式失败而非跳过。"""

    SKIP_WARNING = "contract validation skipped: jsonschema unavailable"

    def setUp(self):
        super().setUp()
        self.write_routine()

    def _without_jsonschema(self) -> dict[str, str]:
        """影子模块让 ``import jsonschema`` 必然 ImportError：模拟运行时无 dev 依赖。"""
        shim = self.ws / "_shim"
        shim.mkdir(exist_ok=True)
        (shim / "jsonschema.py").write_text(
            'raise ImportError("simulated: jsonschema unavailable")\n', encoding="utf-8"
        )
        parts = [str(shim), ENV.get("PYTHONPATH", "")]
        return dict(ENV, PYTHONPATH=os.pathsep.join(p for p in parts if p))

    def _run_without_jsonschema(self, *args: str) -> tuple[int, str, str]:
        proc = subprocess.run(
            [sys.executable, str(RTC), "--workspace", str(self.ws), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=self._without_jsonschema(),
        )
        return proc.returncode, proc.stdout, proc.stderr

    def test_missing_jsonschema_skip_is_visible_on_stderr(self):
        rc, out, err = self._run_without_jsonschema(
            "create",
            "--title",
            "无依赖降级",
            "--start",
            START_ISO,
            "--end",
            END_ISO,
            "--now",
            CREATE_NOW,
        )
        self.assertEqual(rc, 0, err)  # 退出码不变
        self.assertIn(self.SKIP_WARNING, err)
        self.assertIn("2026-12-01T15:00:00+08:00[Asia/Shanghai]", out)
        self.assertEqual(len(events.all_events(self.load())), 1)

    def test_missing_jsonschema_skip_is_visible_on_every_write_path(self):
        rc, _, err = self._run_without_jsonschema(
            "create",
            "--title",
            "五条写路径",
            "--start",
            START_ISO,
            "--end",
            END_ISO,
            "--now",
            CREATE_NOW,
        )
        self.assertEqual(rc, 0, err)
        uid = self.first_uid()
        rest = [
            ("edit", ("--title", "改个名")),
            ("cancel", ()),
            ("cancel", ("--undo",)),
            ("complete", ()),
        ]
        for command, extra in rest:
            with self.subTest(command=command, extra=extra):
                rc, _, err = self._run_without_jsonschema(command, "--uid", uid, *extra, "--now", CREATE_NOW)
                self.assertEqual(rc, 0, err)
                self.assertIn(self.SKIP_WARNING, err)
        self.assertEqual(events.all_events(self.load())[0]["status"], "done")

    def test_missing_contract_file_is_explicit_error_not_silent_skip(self):
        missing = self.ws / "contract-missing" / "event.schema.json"
        with (
            mock.patch.object(event_cmd, "EVENT_SCHEMA", missing),
            self.assertRaises(core.Validation) as ctx,
        ):
            event_cmd._validate_envelope({"events": []})
        message = str(ctx.exception)
        self.assertIn("contract file missing or unreadable", message)
        self.assertIn(str(missing), message)

    def test_malformed_contract_file_is_explicit_error_not_silent_skip(self):
        broken = self.ws / "event.schema.json"
        broken.write_text("{not json", encoding="utf-8")
        with (
            mock.patch.object(event_cmd, "EVENT_SCHEMA", broken),
            self.assertRaises(core.Validation) as ctx,
        ):
            event_cmd._validate_envelope({"events": []})
        self.assertIn("contract file invalid", str(ctx.exception))

    def test_missing_contract_file_blocks_write_with_exit_3(self):
        missing = self.ws / "contract-missing" / "event.schema.json"
        script = (
            "import sys; from pathlib import Path; "
            f"sys.path.insert(0, {str(REPO / 'code')!r}); "
            "import rtc_core, rtc_event_cmd; "
            f"rtc_event_cmd.EVENT_SCHEMA = Path({str(missing)!r}); "
            "raise SystemExit(rtc_core.main(sys.argv[1:]))"
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                script,
                "--workspace",
                str(self.ws),
                "create",
                "--title",
                "契约丢了",
                "--start",
                START_ISO,
                "--end",
                END_ISO,
                "--now",
                CREATE_NOW,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=ENV,
        )
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertIn("契约", proc.stderr)
        self.assertIn("contract file missing or unreadable", proc.stderr)
        self.assertEqual(self.load()["events"], [])


if __name__ == "__main__":
    unittest.main()
