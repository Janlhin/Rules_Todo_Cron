#!/usr/bin/env python3
"""Rules_Todo_Cron 回归测试：进程级 E2E。

每个用例在临时工作区里用真实 CLI 调用 code/rtc.py，断言退出码、stdout
（投递内容）与状态文件。零外部依赖——只用标准库。

运行：
    python -m unittest discover -s code/tests -v
    python code/tests/test_rtc.py
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
import rtc  # noqa: E402  (回滚竞态测试直接调 cmd_postpone)
import rtc_db as state_db  # noqa: E402

RTC = REPO / "code" / "rtc.py"
SCHEMA = REPO / "contract" / "routine.schema.json"
ENV = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")

# 时钟层在 state/ 落的基础设施文件（NTP 缓存 / 健康台账），不算业务账本；
# 只读命令的「不写盘」断言比对时要把它们剔除。
_CLOCK_STATE_FILES = {"ntp-cache.json", "ntp-health.json"}


# --------------------------------------------------------------------------- #
# rtc.db 断言 / 夹具助手（L3a：六组旧镜像停写停读后统一查表）
# --------------------------------------------------------------------------- #


def db_path(ws: Path) -> Path:
    return ws / "state" / "rtc.db"


def db_connect(ws: Path) -> sqlite3.Connection:
    return sqlite3.connect(db_path(ws))


def db_rows(ws: Path, table: str, *, payload: bool = True) -> list:
    if not db_path(ws).is_file():
        return []
    con = db_connect(ws)
    con.row_factory = sqlite3.Row
    try:
        try:
            cur = con.execute(f"SELECT * FROM {table} ORDER BY rowid")
        except sqlite3.OperationalError:
            return []
        cols = [c[0] for c in cur.description]
        rows = cur.fetchall()
        if payload and "payload" in cols:
            return [json.loads(str(r["payload"])) for r in rows]
        return [dict(zip(cols, r, strict=False)) for r in rows]
    finally:
        con.close()


def db_state(ws: Path, slot: str = "current") -> dict:
    """读 alarm_slots 槽位的账本；无行返回空 dict。"""
    if not db_path(ws).is_file():
        return {}
    con = db_connect(ws)
    try:
        try:
            row = con.execute("SELECT payload FROM alarm_slots WHERE slot=?", (slot,)).fetchone()
        except sqlite3.OperationalError:
            return {}
        return json.loads(str(row[0])) if row else {}
    finally:
        con.close()


def db_write_state(ws: Path, data: dict, slot: str = "current") -> None:
    """在测试夹具里直接写 alarm_slots 槽位（跳过 CLI）。"""
    import rtc_db as state_db

    state_db.prepare_write(ws).close()
    con = db_connect(ws)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "INSERT INTO alarm_slots(slot, rev, plan_date, payload) VALUES(?,?,?,?) "
            "ON CONFLICT(slot) DO UPDATE SET rev=excluded.rev, plan_date=excluded.plan_date, "
            "payload=excluded.payload",
            (
                slot,
                int(data["rev"]) if isinstance(data.get("rev"), (int, float)) else None,
                str(data.get("planDate")) if data.get("planDate") is not None else None,
                json.dumps(data, ensure_ascii=False),
            ),
        )
        con.execute("COMMIT")
    finally:
        con.close()


def db_delete_state(ws: Path, slot: str = "current") -> None:
    if not db_path(ws).is_file():
        return
    con = db_connect(ws)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM alarm_slots WHERE slot=?", (slot,))
        con.execute("COMMIT")
    finally:
        con.close()


def db_snapshot(ws: Path, day: str) -> dict | None:
    if not db_path(ws).is_file():
        return None
    con = db_connect(ws)
    try:
        try:
            row = con.execute("SELECT payload FROM schedule_snapshots WHERE date=?", (day,)).fetchone()
        except sqlite3.OperationalError:
            return None
        return json.loads(str(row[0])) if row else None
    finally:
        con.close()


def db_write_snapshot(ws: Path, snap: dict) -> None:
    import rtc_db as state_db

    state_db.prepare_write(ws).close()
    con = db_connect(ws)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "INSERT INTO schedule_snapshots(date, payload) VALUES(?,?) "
            "ON CONFLICT(date) DO UPDATE SET payload=excluded.payload",
            (str(snap["date"]), json.dumps(snap, ensure_ascii=False)),
        )
        con.execute("COMMIT")
    finally:
        con.close()


class DbSlotFile:
    """测试夹具：把旧账本文件读写映射成 ``rtc.db`` 表读写（非镜像文件）。

    仅用于把既有回归断言迁到唯一真相源，断言对象仍是真实的 DB 行内容；
    支持写入非法 JSON 载荷以复现损坏账本的容错路径。
    """

    def __init__(self, ws: Path, kind: str, key: str = "") -> None:
        self.ws = Path(ws)
        self.kind = kind  # "alarm" | "snapshot" | "events" | "intents"
        self.key = key

    def _raw_payloads(self) -> list[str]:
        import rtc_db as state_db

        con = db_connect(self.ws)
        try:
            if self.kind == "alarm":
                row = con.execute("SELECT payload FROM alarm_slots WHERE slot=?", (self.key,)).fetchone()
                return [str(row[0])] if row else []
            if self.kind == "snapshot":
                row = con.execute(
                    "SELECT payload FROM schedule_snapshots WHERE date=?", (self.key,)
                ).fetchone()
                return [str(row[0])] if row else []
            if self.kind == "intents":
                env = state_db.read_intents(self.ws)
                if not env.get("intents") and "date" not in env:
                    return []
                return [json.dumps(env, ensure_ascii=False, indent=2)]
            return [str(r[0]) for r in con.execute(f"SELECT payload FROM {self.key} ORDER BY id")]
        except sqlite3.Error:
            return []
        finally:
            con.close()

    def read_text(self, encoding: str = "utf-8") -> str:
        assert encoding == "utf-8"
        if self.kind == "events":
            return "".join(p if p.endswith("\n") else p + "\n" for p in self._raw_payloads())
        return "".join(self._raw_payloads())

    def is_relative_to(self, other: Path) -> bool:
        return self.ws.is_relative_to(other)

    def read_bytes(self) -> bytes:
        return self.read_text().encode("utf-8")

    def exists(self) -> bool:
        return bool(self._raw_payloads())

    def is_file(self) -> bool:
        return self.exists()

    def unlink(self, missing_ok: bool = False) -> None:
        import rtc_db as state_db

        state_db.prepare_write(self.ws).close()
        con = db_connect(self.ws)
        try:
            con.execute("BEGIN IMMEDIATE")
            if self.kind == "alarm":
                con.execute("DELETE FROM alarm_slots WHERE slot=?", (self.key,))
            elif self.kind == "snapshot":
                con.execute("DELETE FROM schedule_snapshots WHERE date=?", (self.key,))
            else:
                con.execute(f"DELETE FROM {self.key}")
            con.execute("COMMIT")
        finally:
            con.close()

    def write_text(self, text: str, encoding: str = "utf-8") -> None:
        import rtc_db as state_db

        assert encoding == "utf-8"
        raw = text.rstrip("\n")
        state_db.prepare_write(self.ws).close()
        con = db_connect(self.ws)
        try:
            con.execute("BEGIN IMMEDIATE")
            if self.kind in ("alarm", "snapshot"):
                try:
                    data = json.loads(raw)
                except ValueError:
                    data = {}
                if not isinstance(data, dict):
                    data = {}
                if self.kind == "alarm":
                    con.execute(
                        "INSERT INTO alarm_slots(slot, rev, plan_date, payload) VALUES(?,?,?,?) "
                        "ON CONFLICT(slot) DO UPDATE SET rev=excluded.rev, "
                        "plan_date=excluded.plan_date, payload=excluded.payload",
                        (
                            self.key,
                            int(data["rev"]) if isinstance(data.get("rev"), (int, float)) else None,
                            str(data.get("planDate")) if data.get("planDate") is not None else None,
                            raw,
                        ),
                    )
                else:
                    day = str(data.get("date") or self.key)
                    con.execute(
                        "INSERT INTO schedule_snapshots(date, payload) VALUES(?,?) "
                        "ON CONFLICT(date) DO UPDATE SET payload=excluded.payload",
                        (day, raw),
                    )
            elif self.kind == "intents":
                con.execute("COMMIT")
                con.close()
                state_db.write_intents(self.ws, json.loads(raw))
                return
            else:
                con.execute(f"DELETE FROM {self.key}")
                cols = {
                    "audit_events": ("ts", "action", "target", "actor", "source", "reason"),
                    "time_read_events": ("at", "source", "value", "stale_ms", "caller"),
                    "delivery_receipts": ("at", "window", "target", "result", "error"),
                }[self.key]
                for line in text.splitlines():
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        row = {}
                    vals = [row.get(c) if isinstance(row, dict) else None for c in cols]
                    col_sql = ",".join(cols)
                    placeholders = ",".join("?" for _ in range(len(cols) + 1))
                    con.execute(
                        f"INSERT INTO {self.key}({col_sql}, payload) VALUES({placeholders})",
                        [*vals, line],
                    )
            con.execute("COMMIT")
        finally:
            con.close()

    def write_bytes(self, data: bytes) -> None:
        if self.kind == "events":
            import rtc_db as state_db

            state_db.prepare_write(self.ws).close()
            con = db_connect(self.ws)
            try:
                con.execute("BEGIN IMMEDIATE")
                con.execute(f"DELETE FROM {self.key}")
                con.execute(
                    f"INSERT INTO {self.key}(payload) VALUES(?)",
                    (data.decode("utf-8", errors="replace"),),
                )
                con.execute("COMMIT")
            finally:
                con.close()
            return
        self.write_text(data.decode("utf-8"))


def db_ledger_file(ws: Path, slot: str = "current") -> DbSlotFile:
    return DbSlotFile(ws, "alarm", slot)


def db_snapshot_file(ws: Path, day: str) -> DbSlotFile:
    return DbSlotFile(ws, "snapshot", day)


def db_events_file(ws: Path, table: str) -> DbSlotFile:
    return DbSlotFile(ws, "events", table)


def db_intents_file(ws: Path) -> DbSlotFile:
    return DbSlotFile(ws, "intents")


def db_insert_events(ws: Path, table: str, rows: list[dict]) -> None:
    """把原始事件 dict 直接插进审计 / 时基 / 投递表（供读取与校验测试种数据）。"""
    import rtc_db as state_db

    state_db.prepare_write(ws).close()
    cols = {
        "audit_events": ("ts", "action", "target", "actor", "source", "reason", "payload"),
        "time_read_events": ("at", "source", "value", "stale_ms", "caller", "payload"),
        "delivery_receipts": ("at", "window", "target", "result", "error", "payload"),
    }[table]
    con = db_connect(ws)
    try:
        con.execute("BEGIN IMMEDIATE")
        for row in rows:
            payload = json.dumps(row, ensure_ascii=False)
            values = []
            for col in cols:
                if col == "payload":
                    values.append(payload)
                elif table == "audit_events":
                    values.append(row.get(col))
                elif table == "time_read_events":
                    val = row.get(col)
                    values.append(int(val) if col == "stale_ms" and isinstance(val, (int, float)) else val)
                else:
                    values.append(row.get(col))
            con.execute(
                f"INSERT INTO {table}({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",
                values,
            )
        con.execute("COMMIT")
    finally:
        con.close()


try:
    import jsonschema  # noqa: F401

    HAVE_JSONSCHEMA = True
except ImportError:
    HAVE_JSONSCHEMA = False


def base_routine(**over) -> dict:
    r = {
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
            },
        ],
        "rollcalls": [],
        "phases": [],
    }
    r.update(over)
    return r


class RtcCase(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-test-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def write_routine(self, routine: dict):
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(routine, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def cli(self, *args, now=None):
        cmd = [sys.executable, str(RTC), "--workspace", str(self.ws)] + list(args)
        if now:
            cmd += ["--now", now]
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=ENV)
        return p.returncode, p.stdout, p.stderr

    def state(self) -> dict:
        return db_state(self.ws)

    def window(self, wid: str) -> dict:
        for w in self.state().get("windows", []):
            if w["id"] == wid:
                return w
        return {}


class TestOneOff(RtcCase):
    """一次性提醒（oneOff）"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "travel",
                "label": "旅游",
                "start": "09:00",
                "end": "09:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-11-10",
                "validUntil": "2026-11-10",
            }
        ]
        self.write_routine(r)

    def test_fires_once_then_delivered(self):
        rc, out, _ = self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "", "plan 正常时必须静默")

        rc, out, _ = self.cli("due", now="2026-11-10T09:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("旅游", out, "一次性提醒必须产出投递文案")
        w = self.window("travel")
        self.assertEqual(w["state"], "delivered", "送达即完成，不需要等确认")
        self.assertEqual(w["fireCount"], 1)
        self.assertEqual(w["expectFires"], 1)

    def test_does_not_fire_twice(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T09:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-11-10T09:05:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "", "一次性提醒不能响第二次")

    def test_oneoff_message_has_no_ack_hint(self):
        """一次性提醒送达即完成，还教「回复就不响了」等于告诉用户一件不存在的事。"""
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-11-10T09:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(self.window("travel")["state"], "delivered")
        self.assertNotIn("就不响了", out, f"一次性提醒不该带确认提示：{out!r}")

    def test_repeating_message_hints_only_first_and_last(self):
        """会反复响的窗口：只在第 1 次和最后一次提怎么停，中途别每句都念。"""
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "meds",
                "label": "吃药",
                "start": "09:00",
                "end": "09:20",
                "intervalMin": 5,
                "expectFires": 5,
                "ackHints": ["吃了"],
            }
        ]
        self.write_routine(r)
        self.cli("plan", now="2026-11-10T06:00:00+08:00")

        outs = []
        for hhmm in ("09:00", "09:05", "09:10", "09:15", "09:20"):
            rc, out, _ = self.cli("due", now=f"2026-11-10T{hhmm}:00+08:00")
            self.assertEqual(rc, 0)
            outs.append(out)

        self.assertIn("就不响了", outs[0], "第一次该教怎么停")
        self.assertIn("就不响了", outs[-1], "最后一次该再提一遍")
        for mid in outs[1:-1]:
            if mid.strip():
                self.assertNotIn("就不响了", mid, f"中途不该再念：{mid!r}")
        for i, out in enumerate(outs[1:], start=2):
            if out.strip():
                self.assertIn(f"第 {i} 次", out, f"第 {i} 次没标次数：{out!r}")

    def test_force_after_delivery_keeps_delivered(self):
        """实机事故：16:35 那条已投递（日志有 delivered to weixin），
        之后任何一次 plan --force 重建时窗口已过期 → 被写成 skipped 0/1，
        「一年后查」看到的是「没响过」。

        delivered 是终态，重建不许覆盖它。
        """
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T09:00:00+08:00")
        self.assertEqual(self.window("travel")["state"], "delivered")

        rc, _, _ = self.cli("plan", "--force", now="2026-11-10T21:00:00+08:00")
        self.assertEqual(rc, 0)
        w = self.window("travel")
        self.assertEqual(w["state"], "delivered", "已送达的记录被重建冲成 skipped")
        self.assertEqual(w["fireCount"], 1, "fireCount 被清零")
        self.assertIsNone(w.get("missedReason"), "已送达的窗口不该带 missedReason")

    def test_tolerates_missing_start_minute(self):
        """cron 恰好错过 start 那一分钟时，在 end 之前仍应送达。"""
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-11-10T09:03:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("旅游", out, "错过 start 那一分钟不应导致漏送")

    def test_gone_next_day(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T09:00:00+08:00")
        rc, out, _ = self.cli("plan", now="2026-11-11T06:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertNotIn("旅游", out, "有效期过后不应再有提醒文案")
        self.assertEqual(self.state().get("windows"), [], "有效期过后不再生成窗口")
        self.assertEqual(self.state().get("planDate"), "2026-11-11", "空日也要落盘 state")

    def test_ack_on_delivered_has_no_match(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T09:00:00+08:00")
        rc, _, _ = self.cli("ack", "--window", "trip", "--text", "好了", now="2026-11-10T09:05:00+08:00")
        self.assertEqual(rc, 4, "已送达的一次性窗口没有可确认的匹配")


class TestValidity(RtcCase):
    """有效期（validFrom / validUntil）"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "season",
                "label": "版本限时任务",
                "start": "10:00",
                "end": "10:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
                "validFrom": "2026-11-10",
                "validUntil": "2026-11-12",
            }
        ]
        self.write_routine(r)

    def test_generated_inside_range(self):
        for d in ("2026-11-10", "2026-11-11", "2026-11-12"):
            rc, _, _ = self.cli("plan", "--force", now=f"{d}T06:00:00+08:00")
            self.assertEqual(rc, 0, d)
            self.assertEqual(len(self.state()["windows"]), 1, d)

    def test_quiet_before_start(self):
        # 专门挑周日：周一是「周报日」，plan 会额外打一段周报，静默断言就测不到空日本身了
        rc, out, err = self.cli("plan", now="2026-11-08T06:00:00+08:00")
        self.assertEqual(rc, 0, "有效期内没有窗口 = 合法空日，不该报配置错误")
        self.assertEqual(out, "")
        self.assertEqual(self.state().get("windows"), [])

    def test_quiet_after_end(self):
        rc, out, _ = self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.assertEqual(rc, 0, "过期后 = 合法空日")
        self.assertEqual(out, "")
        self.assertEqual(self.state().get("windows"), [])

    def test_empty_day_still_touches_heartbeat(self):
        self.cli("plan", now="2026-11-09T06:00:00+08:00")
        self.cli("due", now="2026-11-09T09:00:00+08:00")
        hb = self.ws / "state" / "heartbeat.json"
        self.assertTrue(hb.exists(), "空日也必须写心跳，否则次日自检会误报调度器停过")


class TestEmptyDaySemantics(RtcCase):
    """合法空日 vs 意外空配置"""

    def test_explicitly_disabled_day_is_quiet(self):
        r = base_routine(weekendAlarms=False)
        self.write_routine(r)
        rc, out, err = self.cli("plan", now="2026-11-14T06:00:00+08:00")  # 周六
        self.assertEqual(rc, 0, "显式禁用的日期类型 = 合法空日")
        self.assertEqual(out, "")
        self.assertEqual(self.state().get("planKind"), "weekend")
        self.assertEqual(self.state().get("windows"), [])

    def test_holiday_disabled_is_quiet(self):
        r = base_routine(holidayAlarms=False)
        r["dateTypes"]["holidayOverrides"] = [{"date": "2026-11-10", "type": "holiday"}]
        self.write_routine(r)
        rc, out, _ = self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(self.state().get("planKind"), "holiday")
        self.assertEqual(self.state().get("windows"), [])

    def test_unexpected_empty_is_configuration_error(self):
        r = base_routine()
        r["alarmWindows"][0]["dateTypes"] = ["weekend"]
        self.write_routine(r)
        rc, out, err = self.cli("plan", now="2026-11-10T06:00:00+08:00")  # 工作日
        self.assertEqual(rc, 3, "有窗口在有效期内却被 dateTypes 全排除 = 配置错误")
        self.assertEqual(out, "")
        self.assertIn("dateTypes", err)


class TestSchema(unittest.TestCase):
    @unittest.skipUnless(HAVE_JSONSCHEMA, "本解释器没有 jsonschema")
    def test_oneoff_requires_expect_fires_one(self):
        import jsonschema

        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        bad = base_routine()
        bad["alarmWindows"][0].update({"oneOff": True, "expectFires": 6})
        errs = list(
            jsonschema.Draft202012Validator(
                schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
            ).iter_errors(bad)
        )
        self.assertTrue(errs, "oneOff=true 但 expectFires≠1 必须被契约拒绝")

    @unittest.skipUnless(HAVE_JSONSCHEMA, "本解释器没有 jsonschema")
    def test_report_formats_accepted_by_routine_schema(self):
        """routine.schema 必须接受运行时已支持的两种早报模式，别让规范比实现慢。"""
        import jsonschema

        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(
            schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
        )
        for fmt in ("report", "report-fallback"):
            with self.subTest(format=fmt):
                good = base_routine()
                good["alarmWindows"][0]["format"] = fmt
                self.assertEqual(list(validator.iter_errors(good)), [], f"{fmt} 不该被契约拒绝")

    @unittest.skipUnless(HAVE_JSONSCHEMA, "本解释器没有 jsonschema")
    def test_new_fields_accepted(self):
        import jsonschema

        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        good = base_routine()
        good["alarmWindows"][0].update(
            {"oneOff": True, "expectFires": 1, "validFrom": "2026-11-10", "validUntil": "2026-11-10"}
        )
        errs = list(
            jsonschema.Draft202012Validator(
                schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
            ).iter_errors(good)
        )
        self.assertEqual(errs, [], f"合法配置不该被拒：{errs[:1]}")


class TestContractExamples(unittest.TestCase):
    """契约示例必须被「同一把尺子」判定（issue #3：统一校验口径）。

    examples/ 里是**模板**，填占位符之前不能通过校验；否则「通过校验」就没有意义。
    这里用 jsonschema Draft 2020-12 + format 断言，等价于 CI 与 README 里写的
    ajv-cli --spec=draft2020 -c ajv-formats。
    """

    CASES = {
        "alarms.example.json": "alarm-state.schema.json",
        "routines.example.json": "routine.schema.json",
        "tasks.example.json": "task.schema.json",
    }

    @unittest.skipUnless(HAVE_JSONSCHEMA, "本解释器没有 jsonschema")
    def test_examples_are_rejected_before_placeholders_are_filled(self):
        import jsonschema

        for example, schema_name in self.CASES.items():
            with self.subTest(example=example):
                schema = json.loads((REPO / "contract" / schema_name).read_text(encoding="utf-8"))
                data = json.loads((REPO / "contract" / "examples" / example).read_text(encoding="utf-8"))
                validator = jsonschema.Draft202012Validator(
                    schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
                )
                errs = list(validator.iter_errors(data))
                self.assertTrue(errs, f"{example} 含占位符，必须被 {schema_name} 拒绝")

    @unittest.skipUnless(HAVE_JSONSCHEMA, "本解释器没有 jsonschema")
    def test_real_routine_from_cli_is_accepted(self):
        """代码生成的配置必须通过契约——两支尺子的另一端。"""
        import jsonschema

        schema = json.loads((REPO / "contract" / "routine.schema.json").read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(
            schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
        )
        self.assertEqual(list(validator.iter_errors(base_routine())), [])


class TestMainlineRegression(RtcCase):
    """既有主线行为不得回退"""

    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())

    def test_plan_due_ack_cycle(self):
        rc, out, err = self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertIn("4 次", err) if "expectFires" in err else None

        rc, out, _ = self.cli("due", now="2026-11-10T07:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("起床", out)

        rc, out, err = self.cli("due", now="2026-11-10T07:02:00+08:00")
        self.assertEqual(out, "", "未到间隔必须静默")

        rc, out, _ = self.cli("due", now="2026-11-10T07:05:00+08:00")
        self.assertIn("第 2 次", out)

        rc, _, _ = self.cli("ack", "--window", "wake", "--text", "起了", now="2026-11-10T07:06:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(self.window("wake")["state"], "acked")

        rc, out, _ = self.cli("due", now="2026-11-10T07:10:00+08:00")
        self.assertEqual(out, "", "已确认后不得再响")

    def test_plan_is_idempotent_same_day(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, out, err = self.cli("plan", now="2026-11-10T06:30:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertIn("跳过", err)

    def test_never_fired_after_window(self):
        """整窗一次都没响 → never_fired（不是 missed，那是「响过没确认」）。"""
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T09:00:00+08:00")
        self.assertEqual(self.window("wake")["state"], "never_fired")
        self.assertEqual(self.window("wake")["missedReason"], "window_expired")

    def test_rollover_archives_history(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T07:00:00+08:00")
        self.cli("ack", "--window", "wake", "--text", "起了", now="2026-11-10T07:06:00+08:00")
        self.cli("plan", now="2026-11-11T06:00:00+08:00")
        hist = self.state().get("history", [])
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["id"], "wake")
        self.assertEqual(hist[0]["state"], "acked")
        self.assertIsNotNone(hist[0]["ackedAt"], "归档要保留 ackedAt")


class TestScheduleArchive(RtcCase):
    """每日日程快照与历史查询"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["rollcalls"] = [
            {
                "hour": 20,
                "minute": 0,
                "kindByDateType": {"workday": "summary", "holiday": "summary", "weekend": "summary"},
            }
        ]
        r["weeklyChores"] = [{"dayOfWeek": 6, "label": "洗衣服", "attachToRollcallHour": 14}]
        self.write_routine(r)

    def snapshot(self, day: str) -> DbSlotFile:
        return db_snapshot_file(self.ws, day)

    def test_snapshot_written_into_workspace(self):
        self.cli("plan", now="2026-12-15T06:00:00+08:00")
        sp = self.snapshot("2026-12-15")
        self.assertTrue(sp.exists(), "plan 必须写每日快照")
        self.assertTrue(
            sp.is_relative_to(self.ws), "快照必须落在 --workspace 指定的目录里，不能写到进程 cwd 下"
        )
        snap = json.loads(sp.read_text(encoding="utf-8"))
        self.assertEqual(snap["date"], "2026-12-15")
        self.assertEqual(snap["planKind"], "workday")
        self.assertEqual(len(snap["windows"]), 1)
        self.assertEqual(snap["windows"][0]["label"], "起床")
        self.assertEqual(snap["windows"][0]["expectFires"], 6)
        self.assertEqual(len(snap["rollcalls"]), 1)
        self.assertEqual(snap["rollcalls"][0]["kind"], "summary")

    def test_snapshot_records_weekly_chore(self):
        self.cli("plan", now="2026-12-19T06:00:00+08:00")  # 周六
        snap = json.loads(self.snapshot("2026-12-19").read_text(encoding="utf-8"))
        self.assertEqual(len(snap["weeklyChores"]), 1)
        self.assertEqual(snap["weeklyChores"][0]["label"], "洗衣服")

    def test_snapshot_records_one_off_and_validity(self):
        r = base_routine()
        r["alarmWindows"][0].update(
            {"oneOff": True, "expectFires": 1, "validFrom": "2026-12-15", "validUntil": "2026-12-15"}
        )
        self.write_routine(r)
        self.cli("plan", now="2026-12-15T06:00:00+08:00")
        w = json.loads(self.snapshot("2026-12-15").read_text(encoding="utf-8"))["windows"][0]
        self.assertTrue(w["oneOff"])
        self.assertEqual(w["validFrom"], "2026-12-15")
        self.assertEqual(w["validUntil"], "2026-12-15")

    def test_query_day_and_month(self):
        self.cli("plan", now="2026-12-15T06:00:00+08:00")
        self.cli("plan", now="2026-12-16T06:00:00+08:00")
        rc, out, _ = self.cli("schedule", "2026-12-15")
        self.assertEqual(rc, 0)
        self.assertIn("2026-12-15", out)
        self.assertIn("起床", out)
        rc, out, _ = self.cli("schedule", "--month", "2026-12")
        self.assertEqual(rc, 0)
        self.assertIn("2026-12-15", out)
        self.assertIn("2026-12-16", out)

    def test_query_without_snapshot_falls_back_to_preview(self):
        """没有快照的日期按配置推算，而不是报「没有」。"""
        self.cli("plan", now="2026-12-15T06:00:00+08:00")
        rc, out, _ = self.cli("schedule", "2026-12-20")
        self.assertEqual(rc, 0, "没有快照时应推算，而不是报错")
        self.assertIn("按配置推算", out)

    def test_query_disabled_day_has_no_preview(self):
        """被显式禁用的日期类型推算不出安排 → 退出码 4。"""
        self.write_routine(base_routine(weekendAlarms=False))
        rc, _, err = self.cli("schedule", "2026-11-14")  # 周六
        self.assertEqual(rc, 4)
        self.assertIn("没有", err)

    def test_snapshots_survive_many_days(self):
        days = ["2026-12-14", "2026-12-15", "2026-12-16", "2027-01-11"]
        for d in days:
            self.cli("plan", now=f"{d}T06:00:00+08:00")
        for d in days:
            self.assertTrue(self.snapshot(d).exists(), f"{d} 的快照必须永久保留")

    def test_future_date_is_previewed_from_config(self):
        """未来日期没有快照时，按配置推算——能看见自己预约了什么。"""
        r = base_routine()
        r["alarmWindows"].append(
            {
                "id": "travel",
                "label": "旅游",
                "start": "09:00",
                "end": "23:45",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2028-01-01",
                "validUntil": "2028-01-01",
            }
        )
        self.write_routine(r)
        rc, out, _ = self.cli("schedule", "2028-01-01")
        self.assertEqual(rc, 0, "未来日期应能推算出安排")
        self.assertIn("旅游", out)
        self.assertIn("按配置推算", out, "推算结果必须标明来源，不与快照混淆")
        rc, out, _ = self.cli("schedule", "2027-06-15")
        self.assertEqual(rc, 0)
        self.assertNotIn("旅游", out, "不在有效期内，不该出现该窗口")

    def test_wide_window_oneoff_still_delivers_late_in_day(self):
        """宽容错窗口时，当天晚些开机也能收到。"""
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "travel",
                "label": "旅游",
                "start": "09:00",
                "end": "23:45",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-12-15",
                "validUntil": "2026-12-15",
            }
        ]
        self.write_routine(r)
        self.cli("plan", now="2026-12-15T09:30:00+08:00")
        rc, out, _ = self.cli("due", now="2026-12-15T09:31:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("旅游", out, "宽容错窗口时，晚开机也应当天收到")

    def test_metrics_indexes_schedule_table(self):
        self.cli("plan", now="2026-12-15T06:00:00+08:00")
        rc, _, err = self.cli("metrics", "sync")
        self.assertEqual(rc, 0)
        rc, out, _ = self.cli("metrics", "schedule", "--date", "2026-12-15")
        self.assertEqual(rc, 0)
        self.assertIn("起床", out)


class TestCountdown(RtcCase):
    """倒计时提醒（dueDate）：剩余天数由代码算，不由模型判断"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "zzz",
                "label": "限时活动",
                "start": "20:00",
                "end": "20:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "dueDate": "2026-05-10",
                "validFrom": "2026-05-08",
                "validUntil": "2026-05-10",
            }
        ]
        self.write_routine(r)

    def test_counts_down_in_text(self):
        self.cli("plan", now="2026-05-08T06:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-05-08T20:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("限时活动", out)
        self.assertIn("距截止还有 2 天", out)

    def test_tomorrow_and_last_day(self):
        self.cli("plan", now="2026-05-09T06:00:00+08:00")
        _, out, _ = self.cli("due", now="2026-05-09T20:00:00+08:00")
        self.assertIn("明天截止", out)
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        _, out, _ = self.cli("due", now="2026-05-10T20:00:00+08:00")
        self.assertIn("最后一天", out)

    def test_fires_once_per_day(self):
        self.cli("plan", now="2026-05-08T06:00:00+08:00")
        self.cli("due", now="2026-05-08T20:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-05-08T20:05:00+08:00")
        self.assertEqual(out, "", "倒计时窗口每天只提醒一次")

    def test_reminds_again_next_day_after_ack(self):
        """确认过这次提醒 ≠ 事情做完了：次日仍要提醒。"""
        self.cli("plan", now="2026-05-08T06:00:00+08:00")
        self.cli("due", now="2026-05-08T20:00:00+08:00")
        self.cli("ack", "--window", "zzz", "--text", "好了", now="2026-05-08T20:06:00+08:00")
        self.cli("plan", now="2026-05-09T06:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-05-09T20:00:00+08:00")
        self.assertIn("限时活动", out, "倒计时任务次日仍应提醒")

    def test_stops_after_valid_until(self):
        self.cli("plan", now="2026-05-11T06:00:00+08:00")
        self.assertEqual(self.state().get("windows"), [], "有效期过后不再生成窗口")
        rc, out, _ = self.cli("due", now="2026-05-11T20:00:00+08:00")
        self.assertEqual(out, "")

    def test_snapshot_records_due_date(self):
        self.cli("plan", now="2026-05-08T06:00:00+08:00")
        snap = state_db.read_schedule_snapshot(self.ws, "2026-05-08")
        self.assertEqual(snap["windows"][0]["dueDate"], "2026-05-10")


class TestChecklist(RtcCase):
    """带清单的提醒：逐项打勾"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "pack",
                "label": "清点并带走",
                "start": "20:00",
                "end": "20:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "checklist": ["电饭煲", "电脑", "被子枕头", "牙膏"],
            }
        ]
        self.write_routine(r)

    def test_due_lists_all_items(self):
        self.cli("plan", now="2026-05-12T06:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-05-12T20:00:00+08:00")
        self.assertIn("清点并带走", out)
        self.assertIn("还剩 4 项", out)
        for label in ["电饭煲", "电脑", "被子枕头", "牙膏"]:
            self.assertIn(label, out, "提醒里必须列出全部清单项")

    def test_check_by_label_or_index(self):
        self.cli("plan", now="2026-05-12T06:00:00+08:00")
        rc, out, err = self.cli(
            "check", "--window", "pack", "--item", "电饭煲", now="2026-05-12T20:05:00+08:00"
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, "", "check 的 stdout 必须为空——它由用户交互触发，不该被投递")
        rc, _, _ = self.cli("check", "--window", "pack", "--item", "2", now="2026-05-12T20:06:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.state()["windows"][0]["checked"],
            sorted([rtc._item_id("电饭煲"), rtc._item_id("电脑")]),
            "勾选存稳定 id，不存序号",
        )

    def test_checked_survives_next_day(self):
        self.cli("plan", now="2026-05-12T06:00:00+08:00")
        self.cli("due", now="2026-05-12T20:00:00+08:00")
        self.cli("check", "--window", "pack", "--item", "电饭煲", now="2026-05-12T20:05:00+08:00")
        self.cli("plan", now="2026-05-13T06:00:00+08:00")
        w = self.state()["windows"][0]
        self.assertEqual(w["checked"], [rtc._item_id("电饭煲")], "清单不因日切重置")
        rc, out, _ = self.cli("due", now="2026-05-13T20:00:00+08:00")
        self.assertIn("还剩 3 项", out)
        self.assertIn("☑ 电饭煲", out, "已勾的项要显示 ☑")

    def test_all_checked_completes_window(self):
        self.cli("plan", now="2026-05-12T06:00:00+08:00")
        for i in range(1, 5):
            self.cli("check", "--window", "pack", "--item", str(i), now="2026-05-12T20:05:00+08:00")
        w = self.state()["windows"][0]
        self.assertEqual(w["state"], "acked", "全部打完即视为完成")
        self.assertEqual(len(w["checked"]), 4)

    def test_completed_list_stops_reminding(self):
        self.cli("plan", now="2026-05-12T06:00:00+08:00")
        for i in range(1, 5):
            self.cli("check", "--window", "pack", "--item", str(i), now="2026-05-12T20:05:00+08:00")
        self.cli("plan", now="2026-05-13T06:00:00+08:00")
        self.assertEqual(self.state()["windows"][0]["state"], "acked")
        rc, out, _ = self.cli("due", now="2026-05-13T20:00:00+08:00")
        self.assertEqual(out, "", "清单打完就不再提醒")

    def test_unknown_item(self):
        self.cli("plan", now="2026-05-12T06:00:00+08:00")
        rc, _, err = self.cli(
            "check", "--window", "pack", "--item", "不存在的东西", now="2026-05-12T20:05:00+08:00"
        )
        self.assertEqual(rc, 4)
        self.assertIn("没有", err)

    def test_undo(self):
        self.cli("plan", now="2026-05-12T06:00:00+08:00")
        self.cli("check", "--window", "pack", "--item", "电饭煲", now="2026-05-12T20:05:00+08:00")
        rc, _, _ = self.cli(
            "check", "--window", "pack", "--item", "电饭煲", "--undo", now="2026-05-12T20:06:00+08:00"
        )
        self.assertEqual(rc, 0)
        self.assertEqual(self.state()["windows"][0]["checked"], [])

    def test_undo_after_all_checked_restores_reminder(self):
        """撤销打勾不能留下「窗口已确认、清单没勾完」的矛盾状态（审计 #8）。"""
        self.cli("plan", now="2026-05-12T06:00:00+08:00")
        for i in range(1, 5):
            self.cli("check", "--window", "pack", "--item", str(i), now="2026-05-12T20:05:00+08:00")
        self.assertEqual(self.state()["windows"][0]["state"], "acked")
        rc, _, _ = self.cli(
            "check", "--window", "pack", "--item", "4", "--undo", now="2026-05-12T20:06:00+08:00"
        )
        self.assertEqual(rc, 0)
        w = self.state()["windows"][0]
        self.assertEqual(w["state"], "pending", "撤销后窗口要退回未完成")
        self.assertIsNone(w["ackedAt"])
        rc, out, _ = self.cli("due", now="2026-05-12T20:10:00+08:00")
        self.assertIn("还剩 1 项", out, "没勾完的项应当继续提醒")

    def test_undo_keeps_explicit_ack_but_reverts_checklist_ack(self):
        """显式 ack --window 的窗口不能被撤销打勾重开；清单全勾完确认的仍要退回。"""
        self.cli("plan", now="2026-05-12T06:00:00+08:00")
        self.cli("check", "--window", "pack", "--item", "1", now="2026-05-12T20:05:00+08:00")
        rc, _, _ = self.cli("ack", "--window", "pack", "--text", "好了", now="2026-05-12T20:06:00+08:00")
        self.assertEqual(rc, 0)
        acked_at = self.state()["windows"][0]["ackedAt"]
        self.assertIsNotNone(acked_at)
        rc, _, _ = self.cli(
            "check", "--window", "pack", "--item", "1", "--undo", now="2026-05-12T20:07:00+08:00"
        )
        self.assertEqual(rc, 0)
        w = self.state()["windows"][0]
        self.assertEqual(w["state"], "acked", "显式确认过的窗口不该被撤销打勾重开")
        self.assertEqual(w["ackedAt"], acked_at, "显式确认的时刻不得被清空")
        rc, out, _ = self.cli("due", now="2026-05-12T20:10:00+08:00")
        self.assertNotIn("还剩", out, "已确认窗口不该再次发出清单提醒")

        for i in range(1, 5):
            self.cli("check", "--window", "pack", "--item", str(i), now="2026-05-12T20:11:00+08:00")
        rc, _, _ = self.cli(
            "check", "--window", "pack", "--item", "4", "--undo", now="2026-05-12T20:12:00+08:00"
        )
        self.assertEqual(rc, 0)
        w = self.state()["windows"][0]
        self.assertEqual(w["state"], "pending", "清单全勾完确认的窗口撤销后仍要退回未完成")
        self.assertIsNone(w["ackedAt"])


class TestChecklistRepeat(RtcCase):
    """#147：清单窗口可以显式按窗口节奏重复，旧配置仍保持一天一次。"""

    def _add_repeat(self, *extra):
        r = base_routine()
        r["alarmWindows"] = []
        self.write_routine(r)
        return self.cli(
            "add-window",
            "--id",
            "sim-card",
            "--label",
            "SIM 卡套餐换了吗",
            "--start",
            "12:30",
            "--end",
            "22:30",
            "--interval",
            "60",
            "--checklist",
            "SIM 卡改全球通",
            "--checklist",
            "取消宽带",
            "--checklist-repeat",
            *extra,
        )

    def test_add_window_writes_checklist_and_arithmetic(self):
        rc, out, err = self._add_repeat()
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "")
        w = next(
            x
            for x in json.loads((self.ws / "rules" / "routines.json").read_text("utf-8"))["alarmWindows"]
            if x["id"] == "sim-card"
        )
        self.assertEqual(w["expectFires"], 11)
        self.assertEqual(w["checklist"], ["SIM 卡改全球通", "取消宽带"])
        self.assertTrue(w["checklistRepeat"])

        self.cli("plan", now="2026-12-05T06:00:00+08:00")
        win = self.window("sim-card")
        self.assertEqual(win["expectFires"], 11, "清单不能把重复窗口压成一天一次")

    def test_due_repeats_until_checked(self):
        self.assertEqual(self._add_repeat()[0], 0)
        self.cli("plan", now="2026-12-05T06:00:00+08:00")
        rc, first, _ = self.cli("due", now="2026-12-05T13:30:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("SIM 卡套餐换了吗", first)
        self.assertIn("还剩 2 项", first)
        rc, second, _ = self.cli("due", now="2026-12-05T14:30:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("第 2 次", second)
        self.assertIn("还剩 2 项", second)

    def test_all_checked_stops_repeat(self):
        self.assertEqual(self._add_repeat()[0], 0)
        self.cli("plan", now="2026-12-05T06:00:00+08:00")
        for item in ("SIM 卡改全球通", "取消宽带"):
            rc, _, err = self.cli(
                "check", "--window", "sim-card", "--item", item, now="2026-12-05T13:31:00+08:00"
            )
            self.assertEqual(rc, 0, err)
        self.assertEqual(self.window("sim-card")["state"], "acked")
        rc, out, _ = self.cli("due", now="2026-12-05T14:30:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "", "全部勾完就不该再响")

    def test_repeat_requires_checklist(self):
        r = base_routine()
        r["alarmWindows"] = []
        self.write_routine(r)
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "bad",
            "--label",
            "坏",
            "--start",
            "12:30",
            "--end",
            "13:30",
            "--interval",
            "60",
            "--checklist-repeat",
        )
        self.assertEqual(rc, 3)
        self.assertIn("--checklist", err)

    def test_default_checklist_still_once(self):
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "pack",
                "label": "清点",
                "start": "20:00",
                "end": "20:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "checklist": ["电饭煲"],
            }
        ]
        self.write_routine(r)
        self.cli("plan", now="2026-12-05T06:00:00+08:00")
        self.assertEqual(self.window("pack")["expectFires"], 1)
        self.cli("due", now="2026-12-05T20:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-12-05T20:05:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")

    def test_force_reset_ringing_only_with_explicit_flag(self):
        self.assertEqual(self._add_repeat()[0], 0)
        self.cli("plan", now="2026-12-05T06:00:00+08:00")
        self.cli("due", now="2026-12-05T13:30:00+08:00")
        self.assertEqual(self.window("sim-card")["state"], "ringing")
        self.assertEqual(self.window("sim-card")["fireCount"], 1)

        r = json.loads((self.ws / "rules" / "routines.json").read_text("utf-8"))
        w = next(x for x in r["alarmWindows"] if x["id"] == "sim-card")
        w["end"] = "14:30"
        w["expectFires"] = 3
        self.write_routine(r)

        rc, out, err = self.cli("plan", "--force", now="2026-12-05T13:35:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window("sim-card")["fireCount"], 1, "默认 --force 不能重置正在响的窗口")

        rc, out, err = self.cli("plan", "--force", "--reset-ringing", now="2026-12-05T13:35:00+08:00")
        self.assertEqual(rc, 0, err)
        win = self.window("sim-card")
        self.assertEqual(win["state"], "pending")
        self.assertEqual(win["fireCount"], 0)
        self.assertEqual(win["expectFires"], 3)


class TestRepeatGroup(RtcCase):
    """#154 方案 A：组提醒（联播）原生支持——一个窗口响 N 次，ack 一次整组停。"""

    def _add(self, *extra):
        r = base_routine()
        r["alarmWindows"] = []
        self.write_routine(r)
        return self.cli(
            "add-window",
            "--id",
            "nap",
            "--label",
            "午睡起床",
            "--start",
            "17:00",
            "--end",
            "17:30",
            "--interval",
            "10",
            "--repeat",
            "3",
            *extra,
        )

    def test_add_window_persists_repeat_budget(self):
        rc, out, err = self._add()
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "")
        r = json.loads((self.ws / "rules" / "routines.json").read_text("utf-8"))
        w = next(x for x in r["alarmWindows"] if x["id"] == "nap")
        self.assertTrue(w["repeatGroup"])
        self.assertEqual(w["intervalMin"], 10)
        self.assertEqual(w["expectFires"], 3)

    def test_due_fires_repeat_times_then_stops(self):
        self.assertEqual(self._add()[0], 0)
        self.cli("plan", now="2026-12-05T06:00:00+08:00")
        self.assertEqual(self.window("nap")["expectFires"], 3)

        rc, first, _ = self.cli("due", now="2026-12-05T17:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("午睡起床", first)
        self.assertEqual(self.window("nap")["fireCount"], 1)

        rc, early, _ = self.cli("due", now="2026-12-05T17:05:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(early, "", "未到间隔必须静默")

        rc, second, _ = self.cli("due", now="2026-12-05T17:10:00+08:00")
        self.assertIn("第 2 次", second)
        self.assertEqual(self.window("nap")["fireCount"], 2)

        rc, third, _ = self.cli("due", now="2026-12-05T17:20:00+08:00")
        self.assertIn("第 3 次", third)
        self.assertEqual(self.window("nap")["fireCount"], 3)

        rc, after, _ = self.cli("due", now="2026-12-05T17:30:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(after, "", "响满 N 次后不再触发")

    def test_ack_once_stops_remaining(self):
        self.assertEqual(self._add()[0], 0)
        self.cli("plan", now="2026-12-05T06:00:00+08:00")
        self.cli("due", now="2026-12-05T17:00:00+08:00")
        self.assertEqual(self.window("nap")["state"], "ringing")

        rc, _, err = self.cli("ack", "--text", "起了", now="2026-12-05T17:01:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window("nap")["state"], "acked")

        for moment in ("17:10:00", "17:20:00"):
            rc, out, _ = self.cli("due", now=f"2026-12-05T{moment}+08:00")
            self.assertEqual(rc, 0)
            self.assertEqual(out, "", "ack 一次后剩余次数不得再触发")

    def test_repeat_rejects_oneoff(self):
        rc, _, err = self._add("--oneoff")
        self.assertEqual(rc, 3)
        self.assertIn("--oneoff", err)

    def test_repeat_rejects_checklist(self):
        rc, _, err = self._add("--checklist", "喝水")
        self.assertEqual(rc, 3)
        self.assertIn("清单", err)

    def test_repeat_rejects_bad_fit(self):
        r = base_routine()
        r["alarmWindows"] = []
        self.write_routine(r)
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "bad",
            "--label",
            "排不下",
            "--start",
            "17:00",
            "--end",
            "17:30",
            "--interval",
            "30",
            "--repeat",
            "5",
        )
        self.assertEqual(rc, 3)
        self.assertIn("排不进", err)

    def test_repeat_requires_positive_count(self):
        r = base_routine()
        r["alarmWindows"] = []
        self.write_routine(r)
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "bad",
            "--label",
            "零次",
            "--start",
            "17:00",
            "--end",
            "17:30",
            "--interval",
            "10",
            "--repeat",
            "0",
        )
        self.assertEqual(rc, 3)
        self.assertIn("--repeat", err)

    def test_plain_window_keeps_span_arithmetic(self):
        # 不带 --repeat：expectFires 仍按跨度/间隔算术算（07:00–07:25 / 5 = 6 次）
        self.write_routine(base_routine())
        self.cli("plan", now="2026-12-05T06:00:00+08:00")
        self.assertEqual(self.window("wake")["expectFires"], 6)

    @unittest.skipUnless(HAVE_JSONSCHEMA, "本解释器没有 jsonschema")
    def test_repeat_group_accepted_by_routine_schema(self):
        import jsonschema

        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(
            schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
        )
        good = base_routine()
        good["alarmWindows"][0].update({"repeatGroup": True, "intervalMin": 10, "expectFires": 3})
        self.assertEqual(list(validator.iter_errors(good)), [])


class TestAckAutoPick(RtcCase):
    """#154：省略 --window 时的自动挑选——ringing > 最近触发 > 拒绝。"""

    def _two_windows(self):
        r = base_routine()
        # 09:00–10:25 跨度 25 分钟 / 5 分钟 = 6 次，与 expectFires 算术自洽
        r["alarmWindows"] = [
            {
                "id": "early",
                "label": "早间",
                "start": "10:00",
                "end": "10:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            },
            {
                "id": "later",
                "label": "晚间",
                "start": "10:00",
                "end": "10:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            },
        ]
        self.write_routine(r)
        self.cli("plan", now="2026-12-05T06:00:00+08:00")

    def _patch_window(self, wid, **patch):
        state = self.state()
        for w in state["windows"]:
            if w["id"] == wid:
                w.update(patch)
        db_ledger_file(self.ws).write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    def test_ringing_picks_most_recent_last_fired(self):
        self._two_windows()
        self._patch_window("early", state="ringing", fireCount=1, lastFiredAt="2026-12-05T10:05:00+08:00")
        self._patch_window("later", state="ringing", fireCount=1, lastFiredAt="2026-12-05T10:20:00+08:00")
        rc, _, err = self.cli("ack", "--text", "好了", now="2026-12-05T10:21:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window("later")["state"], "acked")
        self.assertEqual(self.window("early")["state"], "ringing", "不该挑更早响过的")

    def test_picks_recently_fired_over_never_fired_without_ringing(self):
        self._two_windows()
        # 都不在响：early 从未触发（pending + lastFiredAt 空），later 10:15 响过一次
        self._patch_window("early", state="pending", fireCount=0, lastFiredAt=None)
        self._patch_window("later", state="pending", fireCount=1, lastFiredAt="2026-12-05T10:15:00+08:00")
        rc, _, err = self.cli("ack", "--text", "好了", now="2026-12-05T10:20:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window("later")["state"], "acked")
        self.assertEqual(self.window("early")["state"], "pending", "未触发的不该压过刚响过的")

    def test_rejects_when_nothing_operable(self):
        self._two_windows()
        self._patch_window("early", state="acked", ackedAt="2026-12-05T09:05:00+08:00")
        self._patch_window("later", state="acked", ackedAt="2026-12-05T10:05:00+08:00")
        rc, _, err = self.cli("ack", "--text", "好了", now="2026-12-05T10:21:00+08:00")
        self.assertEqual(rc, 4)
        self.assertIn("现在没有在响的提醒", err)


class TestDueMultiHit(RtcCase):
    """#152：同一 tick 命中的多个窗口要一起发，不能互相排队。"""

    def _two_windows(self, a_expect=3, b_expect=3):
        r = base_routine()
        a = {
            "id": "a",
            "label": "提醒 A",
            "start": "17:00",
            "end": "17:10",
            "intervalMin": 5,
            "expectFires": a_expect,
            "ackHints": ["好了"],
        }
        if a_expect == 1:
            # 用旧清单窗口拿到合法的 expectFires=1，同时保持 ringing 而不是
            # oneOff 的 delivered，专门覆盖「已达上限的窗口不能挡住后面」。
            a["checklist"] = ["A 项"]
        r["alarmWindows"] = [
            a,
            {
                "id": "b",
                "label": "提醒 B",
                "start": "17:00",
                "end": "17:10",
                "intervalMin": 5,
                "expectFires": b_expect,
                "ackHints": ["好了"],
            },
        ]
        self.write_routine(r)

    def test_same_tick_fires_both_and_writes_once(self):
        self._two_windows()
        self.cli("plan", now="2026-12-05T06:00:00+08:00")
        rev_before = self.state()["rev"]
        rc, out, _ = self.cli("due", now="2026-12-05T17:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("提醒 A", out)
        self.assertIn("提醒 B", out)
        self.assertEqual(self.window("a")["fireCount"], 1)
        self.assertEqual(self.window("b")["fireCount"], 1)
        self.assertEqual(self.state()["rev"], rev_before + 1, "同刻多条只该 rev +1")

    def test_limit_window_does_not_block_later_window(self):
        self._two_windows(a_expect=1, b_expect=3)
        self.cli("plan", now="2026-12-05T06:00:00+08:00")
        self.cli("due", now="2026-12-05T17:00:00+08:00")
        self.assertEqual(self.window("a")["fireCount"], 1)
        self.assertEqual(self.window("b")["fireCount"], 1)
        rc, out, _ = self.cli("due", now="2026-12-05T17:05:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("提醒 B", out)
        self.assertIn("第 2 次", out)
        self.assertEqual(self.window("b")["fireCount"], 2, "A 到上限不能挡住 B")

    def test_single_hit_output_has_no_extra_blank_line(self):
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "one",
                "label": "单条",
                "start": "17:00",
                "end": "17:10",
                "intervalMin": 5,
                "expectFires": 2,
                "ackHints": ["好了"],
            }
        ]
        self.write_routine(r)
        self.cli("plan", now="2026-12-05T06:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-12-05T17:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertNotIn("\n\n", out.strip(), "单条命中不能因为批量路径多出空行")


class TestPostpone(RtcCase):
    """推迟：今天不响，明天同一时间自动重新创建并提醒"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "thermos",
                "label": "洗保温杯",
                "start": "20:00",
                "end": "20:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-05-10",
                "validUntil": "2026-05-10",
            }
        ]
        self.write_routine(r)

    def test_today_is_skipped_and_tomorrow_fires_at_same_time(self):
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        rc, out, err = self.cli("postpone", "--window", "thermos", now="2026-05-10T08:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "", "postpone 由用户触发，stdout 不该被投递出去")

        rc, out, _ = self.cli("due", now="2026-05-10T20:00:00+08:00")
        self.assertEqual(out, "", "推迟后今天不该再响")

        self.cli("plan", now="2026-05-11T06:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-05-11T20:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("洗保温杯", out, "明天同一时间应自动创建并提醒")
        self.assertIn("20:00", out, "时刻不变")

    def test_state_records_postponed_reason(self):
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        self.cli("postpone", "--window", "thermos", now="2026-05-10T08:00:00+08:00")
        w = self.window("thermos")
        self.assertEqual(w["state"], "skipped")
        self.assertEqual(w["missedReason"], "postponed")

    def test_history_keeps_postponed_reason(self):
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        self.cli("postpone", "--window", "thermos", now="2026-05-10T08:00:00+08:00")
        self.cli("plan", now="2026-05-11T06:00:00+08:00")
        hist = self.state().get("history", [])
        entry = next((h for h in hist if h["id"] == "thermos"), None)
        self.assertIsNotNone(entry, "推迟的窗口也要进归档")
        self.assertEqual(entry["state"], "skipped")
        self.assertEqual(entry["missedReason"], "postponed", "归档要保留推迟原因，不能丢")

    def test_does_not_repeat_next_day(self):
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        self.cli("postpone", "--window", "thermos", now="2026-05-10T08:00:00+08:00")
        self.cli("plan", now="2026-05-11T06:00:00+08:00")
        self.cli("due", now="2026-05-11T20:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-05-11T20:05:00+08:00")
        self.assertEqual(out, "", "一次性提醒推迟后仍只响一次")

    def test_disappears_after_target_day(self):
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        self.cli("postpone", "--window", "thermos", now="2026-05-10T08:00:00+08:00")
        self.cli("plan", now="2026-05-12T06:00:00+08:00")
        self.assertEqual(self.state().get("windows"), [], "目标日过后不再生成窗口")

    def test_days_moves_further(self):
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        rc, _, err = self.cli(
            "postpone", "--window", "thermos", "--days", "3", now="2026-05-10T08:00:00+08:00"
        )
        self.assertEqual(rc, 0)
        routine = json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))
        w = next(x for x in routine["alarmWindows"] if x["id"] == "thermos")
        self.assertEqual(w["validFrom"], "2026-05-13")
        self.assertEqual(w["validUntil"], "2026-05-13")

    def test_unknown_window(self):
        rc, _, err = self.cli("postpone", "--window", "nope", now="2026-05-10T08:00:00+08:00")
        self.assertEqual(rc, 4)
        self.assertIn("没有", err)

    def test_target_not_later_than_today(self):
        for target in ("2026-05-09", "2026-05-10"):
            rc, _, err = self.cli(
                "postpone", "--window", "thermos", "--to", target, now="2026-05-10T08:00:00+08:00"
            )
            self.assertEqual(rc, 3, target)
            self.assertIn("不晚于今天", err)

    def test_bad_date_format(self):
        rc, _, err = self.cli(
            "postpone", "--window", "thermos", "--to", "05-11", now="2026-05-10T08:00:00+08:00"
        )
        self.assertEqual(rc, 3)
        self.assertIn("YYYY-MM-DD", err)

    def test_target_conflicting_with_date_types(self):
        """推迟到该窗口不生效的日期类型 → 拒绝，而不是明天静默不响。"""
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "thermos",
                "label": "洗保温杯",
                "start": "20:00",
                "end": "20:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "dateTypes": ["workday"],
                "validFrom": "2026-05-10",
                "validUntil": "2026-05-10",
            }
        ]
        self.write_routine(r)
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        # 2026-05-16 是周六，dateTypes=["workday"] 不生效
        rc, _, err = self.cli(
            "postpone", "--window", "thermos", "--to", "2026-05-16", now="2026-05-10T08:00:00+08:00"
        )
        self.assertEqual(rc, 3)
        self.assertIn("dateTypes", err)


class TestPostponePeriodic(RtcCase):
    """周期窗口的推迟：跳过某一天，之后照常"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "wake",
                "label": "起床",
                "start": "07:00",
                "end": "07:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["起了"],
            }
        ]
        self.write_routine(r)

    def test_skips_today_only(self):
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        rc, _, err = self.cli("postpone", "--window", "wake", now="2026-05-10T08:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("跳过", err)

        rc, out, _ = self.cli("due", now="2026-05-10T07:00:00+08:00")
        self.assertEqual(out, "", "今天应被跳过")

        self.cli("plan", now="2026-05-11T06:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-05-11T07:00:00+08:00")
        self.assertIn("起床", out, "明天应照常响")

    def test_skip_dates_recorded(self):
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        self.cli("postpone", "--window", "wake", now="2026-05-10T08:00:00+08:00")
        routine = json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))
        w = next(x for x in routine["alarmWindows"] if x["id"] == "wake")
        self.assertEqual(w.get("skipDates"), ["2026-05-10"])

    def test_skipped_day_does_not_trigger_self_check(self):
        """被推迟的窗口不算「整段没响」，不该触发次日告警。"""
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        self.cli("postpone", "--window", "wake", now="2026-05-10T08:00:00+08:00")
        rc, out, _ = self.cli("plan", now="2026-05-11T06:00:00+08:00")
        self.assertNotIn("一次都没响过", out, "推迟不等于漏响，不该告警")


class TestPostponeCountdown(RtcCase):
    """倒计时窗口的推迟：截止日平移，天数由代码重算"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "zzz",
                "label": "限时活动",
                "start": "20:00",
                "end": "20:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "dueDate": "2026-05-12",
                "validFrom": "2026-05-10",
                "validUntil": "2026-05-12",
            }
        ]
        self.write_routine(r)

    def test_deadline_moves_and_countdown_recomputes(self):
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        rc, _, err = self.cli(
            "postpone", "--window", "zzz", "--to", "2026-05-13", now="2026-05-10T21:00:00+08:00"
        )
        self.assertEqual(rc, 0)

        for day, expect in (
            ("2026-05-11", "距截止还有 2 天"),
            ("2026-05-12", "明天截止"),
            ("2026-05-13", "最后一天"),
        ):
            self.cli("plan", now=f"{day}T06:00:00+08:00")
            _, out, _ = self.cli("due", now=f"{day}T20:00:00+08:00")
            self.assertIn(expect, out, day)

    def test_stops_after_new_deadline(self):
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        self.cli("postpone", "--window", "zzz", "--to", "2026-05-13", now="2026-05-10T21:00:00+08:00")
        self.cli("plan", now="2026-05-14T06:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-05-14T20:00:00+08:00")
        self.assertEqual(out, "")


class TestCancelCompleteDisable(RtcCase):
    """取消 / 完成 / 永不提醒"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "meeting",
                "label": "临时会议",
                "start": "11:00",
                "end": "11:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-11-13",
                "validUntil": "2026-11-13",
            },
            {
                "id": "tea",
                "label": "喝茶",
                "start": "15:00",
                "end": "15:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            },
        ]
        self.write_routine(r)

    def routine(self) -> dict:
        return json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))

    def window_def(self, wid):
        return next(w for w in self.routine()["alarmWindows"] if w["id"] == wid)

    # ---------- cancel ----------

    def test_cancel_one_off_stops_it_forever(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        rc, out, err = self.cli("cancel", "--window", "meeting", now="2026-11-13T08:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "", "cancel 由用户触发，stdout 不该被投递出去")

        rc, out, _ = self.cli("due", now="2026-11-13T11:00:00+08:00")
        self.assertEqual(out, "", "取消后今天不该响")

        self.cli("plan", now="2026-11-14T06:00:00+08:00")
        self.assertNotIn(
            "meeting", [w["id"] for w in self.state().get("windows", [])], "一次性窗口取消后不该再生成"
        )

    def test_cancel_marks_state_cancelled(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("cancel", "--window", "meeting", now="2026-11-13T08:00:00+08:00")
        w = self.window("meeting")
        self.assertEqual(w["state"], "cancelled")
        self.assertEqual(w["missedReason"], "cancelled")
        self.assertIsNotNone(w.get("cancelledAt"))

    def test_cancel_keeps_reason_in_history(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("cancel", "--window", "meeting", now="2026-11-13T08:00:00+08:00")
        self.cli("plan", now="2026-11-14T06:00:00+08:00")
        hist = self.state().get("history", [])
        entry = next((h for h in hist if h["id"] == "meeting"), None)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["state"], "cancelled")
        self.assertEqual(entry["missedReason"], "cancelled", "取消的原因要进归档，不能丢")

    def test_cancel_recurring_only_today(self):
        """周期窗口没有「这件事」可取消，只取消今天这一次。"""
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        rc, _, err = self.cli("cancel", "--window", "tea", now="2026-11-13T08:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("明天照常", err, "周期窗口的取消语义要说清")

        rc, out, _ = self.cli("due", now="2026-11-13T15:00:00+08:00")
        self.assertEqual(out, "", "今天不该响")

        self.cli("plan", now="2026-11-14T06:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-11-14T15:00:00+08:00")
        self.assertIn("喝茶", out, "明天照常响")

    def test_cancel_future_date(self):
        """取消还没到的一次性安排。"""
        r = json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))
        r["alarmWindows"].append(
            {
                "id": "future",
                "label": "季度汇报",
                "start": "09:00",
                "end": "09:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2027-03-01",
                "validUntil": "2027-03-01",
            }
        )
        self.write_routine(r)
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        rc, _, err = self.cli(
            "cancel", "--window", "future", "--date", "2027-03-01", now="2026-11-13T08:00:00+08:00"
        )
        self.assertEqual(rc, 0)
        self.assertTrue(self.window_def("future").get("disabled"), "取消未来那次 = 那个窗口不再生成")

    def test_cancel_date_window_does_not_exist(self):
        """那天根本没有这个窗口 → 退 4 并说明，不静默无效。"""
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        rc, _, err = self.cli(
            "cancel", "--window", "meeting", "--date", "2026-11-20", now="2026-11-13T08:00:00+08:00"
        )
        self.assertEqual(rc, 4)
        self.assertIn("不存在", err)
        self.assertFalse(self.window_def("meeting").get("disabled"), "取消失败就不该改动配置")

    def test_cancel_unknown_window(self):
        rc, _, err = self.cli("cancel", "--window", "nope", now="2026-11-13T08:00:00+08:00")
        self.assertEqual(rc, 4)
        self.assertIn("没有", err)

    def test_cancel_twice(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("cancel", "--window", "meeting", now="2026-11-13T08:00:00+08:00")
        rc, _, err = self.cli("cancel", "--window", "meeting", now="2026-11-13T08:05:00+08:00")
        self.assertEqual(rc, 4)
        self.assertIn("已经", err)

    # ---------- complete ----------

    def test_complete_acknowledges_and_disables(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        rc, out, err = self.cli(
            "complete", "--window", "tea", "--text", "喝完了", now="2026-11-13T08:00:00+08:00"
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")
        w = self.window("tea")
        self.assertEqual(w["state"], "acked")
        self.assertEqual(w["ackText"], "喝完了")
        self.assertTrue(self.window_def("tea").get("disabled"), "完成 = 以后不再提醒")

        self.cli("plan", now="2026-11-14T06:00:00+08:00")
        self.assertNotIn("tea", [w["id"] for w in self.state().get("windows", [])])

    def test_complete_vs_ack_difference(self):
        """complete 与 ack 的区别：ack 只停今天，complete 连以后也停。"""
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("ack", "--window", "tea", "--text", "好了", now="2026-11-13T08:00:00+08:00")
        self.assertFalse(self.window_def("tea").get("disabled"), "ack 不该停用窗口")
        self.cli("plan", now="2026-11-14T06:00:00+08:00")
        self.assertIn("tea", [w["id"] for w in self.state().get("windows", [])], "ack 之后明天照常响")

    # ---------- disable / enable ----------

    def test_disable_stops_forever(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        rc, out, err = self.cli("disable", "--window", "tea", now="2026-11-13T08:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertTrue(self.window_def("tea").get("disabled"))

        self.cli("plan", now="2026-11-14T06:00:00+08:00")
        self.assertNotIn("tea", [w["id"] for w in self.state().get("windows", [])])
        rc, out, _ = self.cli("due", now="2026-11-14T15:00:00+08:00")
        # 自检告警（⚠️ 开头）不是提醒本身：这条用例只关心窗口静默
        body = "\n".join(x for x in out.splitlines() if not x.startswith("⚠️"))
        self.assertEqual(body.strip(), "")

    def test_disable_marks_today_occurrence_cancelled(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("disable", "--window", "tea", now="2026-11-13T08:00:00+08:00")
        w = self.window("tea")
        self.assertEqual(w["state"], "cancelled", "停用时今天这次也不该再响")
        rc, out, _ = self.cli("due", now="2026-11-13T15:00:00+08:00")
        self.assertEqual(out, "")

    def test_enable_restores(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("disable", "--window", "tea", now="2026-11-13T08:00:00+08:00")
        rc, _, err = self.cli("enable", "--window", "tea")
        self.assertEqual(rc, 0)
        self.assertFalse(self.window_def("tea").get("disabled"))
        self.cli("plan", now="2026-11-14T06:00:00+08:00")
        self.assertIn("tea", [w["id"] for w in self.state().get("windows", [])])

    def test_enable_already_enabled(self):
        rc, _, err = self.cli("enable", "--window", "tea")
        self.assertEqual(rc, 4)
        self.assertIn("本来就是", err)

    def test_all_disabled_is_legal_empty_day(self):
        """全部窗口被停用 = 合法空日，不是配置错误。"""
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("disable", "--window", "tea", now="2026-11-13T08:00:00+08:00")
        self.cli("disable", "--window", "meeting", now="2026-11-13T08:00:00+08:00")
        rc, out, err = self.cli("plan", now="2026-11-14T06:00:00+08:00")
        self.assertEqual(rc, 0, "全部停用不该报配置错误")
        self.assertEqual(self.state().get("windows"), [])

    def test_disabled_window_not_counted_in_plan(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("disable", "--window", "tea", now="2026-11-13T08:00:00+08:00")
        self.cli("plan", now="2026-11-14T06:00:00+08:00")
        ids = [w["id"] for w in self.state().get("windows", [])]
        self.assertNotIn("tea", ids)


class TestSevenOpsSameDay(RtcCase):
    """七种操作挤在同一天：创建一次性 / 取消 / 推迟 / 倒计时 / 预约 / 完成 / 永不提醒"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "travel",
                "label": "旅游",
                "start": "09:00",
                "end": "09:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-11-13",
                "validUntil": "2026-11-13",
            },
            {
                "id": "cancel-me",
                "label": "临时会议",
                "start": "11:00",
                "end": "11:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-11-13",
                "validUntil": "2026-11-13",
            },
            {
                "id": "postpone-me",
                "label": "取件",
                "start": "14:00",
                "end": "14:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-11-13",
                "validUntil": "2026-11-13",
            },
            {
                "id": "zzz",
                "label": "限时活动",
                "start": "20:00",
                "end": "20:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "dueDate": "2026-11-15",
                "validFrom": "2026-11-13",
                "validUntil": "2026-11-15",
            },
            {
                "id": "future",
                "label": "季度汇报",
                "start": "09:00",
                "end": "09:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2027-03-01",
                "validUntil": "2027-03-01",
            },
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
                "id": "tea",
                "label": "喝茶",
                "start": "15:00",
                "end": "15:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            },
        ]
        self.write_routine(r)

    def test_all_seven_ops_in_one_day(self):
        T = "2026-11-13"
        self.cli("plan", now=f"{T}T06:00:00+08:00")

        # ⑥ 完成
        self.cli("complete", "--window", "wake", "--text", "起了", now=f"{T}T07:05:00+08:00")
        # ② 取消
        self.cli("cancel", "--window", "cancel-me", now=f"{T}T08:10:00+08:00")
        # ③ 推迟
        self.cli("postpone", "--window", "postpone-me", "--to", "2026-11-14", now=f"{T}T08:20:00+08:00")
        # ⑦ 永不提醒
        self.cli("disable", "--window", "tea", now=f"{T}T08:50:00+08:00")
        # ⑤ 取消未来的预约
        self.cli("cancel", "--window", "future", "--date", "2027-03-01", now=f"{T}T08:55:00+08:00")

        # 当天：只有旅游（09:00）和倒计时（20:00）该响
        expected = {
            "07:00": "",  # wake 已完成
            "09:00": "旅游",  # travel 一次性
            "11:00": "",  # cancel-me 已取消
            "14:00": "",  # postpone-me 已推迟
            "15:00": "",  # tea 已停用
            "20:00": "限时活动",  # zzz 倒计时
        }
        for t, want in expected.items():
            rc, out, _ = self.cli("due", now=f"{T}T{t}:00+08:00")
            if want:
                self.assertIn(want, out, t)
            else:
                # 自检告警（⚠️ 开头）不是提醒本身：这里只验证窗口不响
                body = "\n".join(x for x in out.splitlines() if not x.startswith("⚠️"))
                self.assertEqual(body.strip(), "", f"{t} 应静默")

        # 次日：只有取件（推迟过来的）与倒计时
        self.cli("plan", now="2026-11-14T06:00:00+08:00")
        ids = [w["id"] for w in self.state().get("windows", [])]
        self.assertEqual(sorted(ids), ["postpone-me", "zzz"])
        rc, out, _ = self.cli("due", now="2026-11-14T14:00:00+08:00")
        self.assertIn("取件", out, "推迟的那次在明天同一时间响")
        rc, out, _ = self.cli("due", now="2026-11-14T20:00:00+08:00")
        self.assertIn("明天截止", out)

        # 倒计时走到最后一天
        self.cli("plan", now="2026-11-15T06:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-11-15T20:00:00+08:00")
        self.assertIn("最后一天", out)
        # 之后彻底消失
        self.cli("plan", now="2026-11-16T06:00:00+08:00")
        self.assertEqual(self.state().get("windows"), [])

    def test_seven_ops_keep_state_contract_valid(self):
        """七操作之后，状态文件仍要符合契约（additionalProperties: false）。"""
        import jsonschema

        schema = json.loads((REPO / "contract" / "alarm-state.schema.json").read_text(encoding="utf-8"))
        T = "2026-11-13"
        self.cli("plan", now=f"{T}T06:00:00+08:00")
        self.cli("complete", "--window", "wake", now=f"{T}T07:05:00+08:00")
        self.cli("cancel", "--window", "cancel-me", now=f"{T}T08:10:00+08:00")
        self.cli("postpone", "--window", "postpone-me", "--to", "2026-11-14", now=f"{T}T08:20:00+08:00")
        self.cli("disable", "--window", "tea", now=f"{T}T08:50:00+08:00")
        errs = list(
            jsonschema.Draft202012Validator(
                schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
            ).iter_errors(self.state())
        )
        self.assertEqual(errs, [], f"状态文件违反契约：{errs[:1]}")

    def test_cancelled_does_not_trigger_self_check_alarm(self):
        """被取消的窗口不算「整段没响」；确实没响过的窗口仍要报。"""
        T = "2026-11-13"
        self.cli("plan", now=f"{T}T06:00:00+08:00")
        self.cli("cancel", "--window", "cancel-me", now=f"{T}T08:10:00+08:00")
        self.cli("plan", now="2026-11-14T06:00:00+08:00")
        # 自检已随 #78 移到 due：这里要的是 due 的那条「整段没响」告警
        rc, out, _ = self.cli("due", now="2026-11-14T08:00:00+08:00")
        self.assertNotIn("cancel-me", out, "取消 ≠ 漏响，不该触发「整段没响」告警")
        self.assertIn("旅游", out, "确实整段没响过的窗口仍要报出来——否则真漏了就没人知道")


class TestExecutionArchive(RtcCase):
    """推迟 / 取消 / 未完成 的记录留档——一年后查得到"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "postponed",
                "label": "取件",
                "start": "14:00",
                "end": "14:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-11-13",
                "validUntil": "2026-11-13",
            },
            {
                "id": "cancelled",
                "label": "临时会议",
                "start": "11:00",
                "end": "11:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-11-13",
                "validUntil": "2026-11-13",
            },
            {
                "id": "unfinished",
                "label": "没做完的事",
                "start": "16:00",
                "end": "16:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-11-13",
                "validUntil": "2026-11-13",
            },
            {
                "id": "ok",
                "label": "正常响的",
                "start": "09:00",
                "end": "09:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-11-13",
                "validUntil": "2026-11-13",
            },
        ]
        self.write_routine(r)

    def snapshot(self, day: str) -> dict:
        return db_snapshot(self.ws, day) or {}

    def make_day(self):
        """跑出四种结局：推迟 / 取消 / 未完成 / 正常。"""
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("postpone", "--window", "postponed", "--to", "2026-11-14", now="2026-11-13T08:00:00+08:00")
        self.cli("cancel", "--window", "cancelled", now="2026-11-13T08:10:00+08:00")
        self.cli("due", now="2026-11-13T09:00:00+08:00")
        self.cli("due", now="2026-11-13T20:00:00+08:00")
        self.cli("plan", now="2026-11-14T06:00:00+08:00")

    def test_snapshot_records_execution_results(self):
        """快照要有 results 层：那天实际怎么了。"""
        self.make_day()
        snap = self.snapshot("2026-11-13")
        res = snap.get("results")
        self.assertIsNotNone(res, "快照必须记录执行结果")
        self.assertEqual(sorted(res.keys()), ["cancelled", "ok", "postponed", "unfinished"])
        self.assertEqual(res["postponed"]["state"], "skipped")
        self.assertEqual(res["postponed"]["missedReason"], "postponed")
        self.assertEqual(res["cancelled"]["state"], "cancelled")
        self.assertEqual(res["cancelled"]["missedReason"], "cancelled")
        self.assertEqual(res["unfinished"]["state"], "never_fired")
        self.assertEqual(res["unfinished"]["missedReason"], "window_expired")
        self.assertEqual(res["ok"]["state"], "delivered")
        self.assertEqual(res["ok"]["fires"], 1)

    def test_snapshot_result_has_label(self):
        self.make_day()
        res = self.snapshot("2026-11-13")["results"]
        self.assertEqual(res["postponed"]["label"], "取件")
        self.assertEqual(res["cancelled"]["label"], "临时会议")

    def test_history_command_lists_outcomes(self):
        self.make_day()
        rc, out, _ = self.cli("history", "2026-11-13")
        self.assertEqual(rc, 0)
        self.assertIn("推迟到别处", out)
        self.assertIn("被取消", out)
        self.assertIn("窗口过期", out)
        self.assertIn("已送达", out)

    def test_history_month_summary(self):
        self.make_day()
        rc, out, _ = self.cli("history", "--month", "2026-11")
        self.assertEqual(rc, 0)
        self.assertIn("2026-11-13", out)

    def test_schedule_shows_results_inline(self):
        """schedule 查那天，窗口行后面要带结果。"""
        self.make_day()
        rc, out, _ = self.cli("schedule", "2026-11-13")
        self.assertEqual(rc, 0)
        self.assertIn("已取消", out)
        self.assertIn("未响过", out)
        self.assertIn("推迟到别处", out, "被推迟走的窗口也要出现在结果里")

    def test_history_for_day_without_results(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        rc, out, err = self.cli("history", "2026-11-13")
        self.assertEqual(rc, 0)
        self.assertIn("还没有归档", out + err)

    def test_history_missing_snapshot(self):
        rc, _, err = self.cli("history", "2026-11-30")
        self.assertEqual(rc, 4)
        self.assertIn("没有", err)

    def test_results_survive_beyond_history_window(self):
        """快照是永久的，不受 14 天截断影响。"""
        self.make_day()
        snap = self.snapshot("2026-11-13")
        self.assertIn("results", snap)
        # state 的 history 只有 14 天，但快照一直在
        self.assertIsNotNone(db_snapshot(self.ws, "2026-11-13"))

    def test_metrics_label_and_reason_are_real(self):
        """metrics.daily 的 label 要是真实名字，missed 要是真实原因。"""
        self.make_day()
        self.cli("metrics", "sync")
        import sqlite3

        con = sqlite3.connect(self.ws / "state" / "metrics.db")
        rows = dict(con.execute("SELECT window, label FROM daily WHERE date='2026-11-13'").fetchall())
        reasons = dict(con.execute("SELECT window, missed FROM daily WHERE date='2026-11-13'").fetchall())
        con.close()
        self.assertEqual(rows.get("cancelled"), "临时会议", "label 不该是 id")
        self.assertEqual(rows.get("unfinished"), "没做完的事")
        self.assertEqual(reasons.get("postponed"), "postponed", "原因要真实")
        self.assertEqual(reasons.get("cancelled"), "cancelled")
        self.assertEqual(reasons.get("unfinished"), "window_expired")

    def test_metrics_schedule_indexes_postponed_entry(self):
        """被推迟走的窗口也要进索引，否则查历史时凭空消失。"""
        self.make_day()
        self.cli("metrics", "sync")
        rc, out, _ = self.cli("metrics", "schedule", "--date", "2026-11-13")
        self.assertEqual(rc, 0)
        self.assertIn("postponed", out)
        self.assertIn("已移出计划", out)

    def test_results_backfilled_on_late_plan(self):
        """机器关机跨过日切，次日才开机——补跑 plan 也要把结果回填上。"""
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("cancel", "--window", "cancelled", now="2026-11-13T08:10:00+08:00")
        # 直接跳到 11-15，跨了两天
        self.cli("plan", now="2026-11-15T06:00:00+08:00")
        snap = self.snapshot("2026-11-13")
        res = snap.get("results") or {}
        self.assertIn("cancelled", res, "跨多天开机也要回填前一天的快照")
        self.assertEqual(res["cancelled"]["state"], "cancelled")


class TestPostponeRollbackPreservesConcurrentEdit(RtcCase):
    """回归：推迟失败回滚时，不得覆盖并发改过的另一个窗口（审计发现 ①）。

    真实竞态：推迟先写时刻表（第 1 步成功），随后另一个进程改了别的窗口；
    再写状态时冲突，触发回滚。回滚若用「当前磁盘摘要」当守卫，会把别人的
    改动一起抹掉；但用「推迟前摘要」也不行——推迟自己已经写过文件，
    那个摘要必然不匹配，回滚永远失败却谎报成功。正确做法是用
    「本次操作第 1 步写入后的版本摘要」做 CAS，冲突即如实报部分应用。
    """

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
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
                "id": "report",
                "label": "助理汇报",
                "start": "14:00",
                "end": "14:30",
                "intervalMin": 5,
                "expectFires": 7,
                "ackHints": ["好了"],
            },
        ]
        self.write_routine(r)
        rtc.set_workspace(self.ws)

    def test_rollback_keeps_concurrent_edit(self):
        # 先把今天排出来，让 wake 处于 pending（推迟才会走「写状态」那一步）
        self.cli("plan", now="2026-05-10T06:00:00+08:00")

        calls = {"n": 0}
        orig = rtc.atomic_write
        orig_slot = rtc.write_alarm_slot

        def fake(path, data, expected_rev=None, expected_digest=None):
            calls["n"] += 1
            if calls["n"] == 1:
                # 第 1 步：时刻表写入成功；随后模拟「另一个进程」改了 report
                res = orig(path, data, expected_rev, expected_digest)
                rb = json.loads(rtc.ROUTINE.read_text(encoding="utf-8"))
                for x in rb["alarmWindows"]:
                    if x["id"] == "report":
                        x["start"] = "15:00"
                rtc.ROUTINE.write_text(json.dumps(rb, ensure_ascii=False, indent=2), encoding="utf-8")
                return res
            # 第 3 步（回滚写时刻表）：交给真实代码，由 fix 决定成败
            return orig(path, data, expected_rev, expected_digest)

        def conflicting(slot, data, **kwargs):
            # 第 2 步：强制状态写入冲突 -> 触发回滚分支
            raise rtc.Conflict("injected: state changed concurrently")

        rtc.atomic_write = fake
        rtc.write_alarm_slot = conflicting
        self.addCleanup(lambda: setattr(rtc, "atomic_write", orig))
        self.addCleanup(lambda: setattr(rtc, "write_alarm_slot", orig_slot))

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = rtc.cmd_postpone(
                argparse.Namespace(
                    window="wake", to=None, days=1, deadline=False, now="2026-05-10T08:00:00+08:00"
                )
            )
        self.assertEqual(rc, 3, "并发编辑使回滚 CAS 失败，应报『部分应用』(rc=3)")
        self.assertIn("部分应用", err.getvalue(), "诊断不得谎报『已回滚』")

        rb = json.loads(rtc.ROUTINE.read_text(encoding="utf-8"))
        report = next(x for x in rb["alarmWindows"] if x["id"] == "report")
        self.assertEqual(report["start"], "15:00", "回滚不得覆盖并发改过的『助理汇报』（15:00）")
        wake = next(x for x in rb["alarmWindows"] if x["id"] == "wake")
        self.assertEqual(
            wake.get("skipDates"), ["2026-05-10"], "部分应用：推迟确实留在时刻表里，必须如实告知"
        )

    def test_rollback_restores_without_concurrent_edit(self):
        """审计发现 ②：没有并发编辑时，回滚必须真的把推迟撤销。

        旧实现用推迟前 digest 做回滚守卫，而推迟本身已改过文件，
        摘要必然不匹配 -> 回滚被拒却被吞掉 -> 报『已回滚』而推迟残留。
        """
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        state_before = json.loads(db_ledger_file(self.ws).read_text(encoding="utf-8"))

        real_slot = rtc.write_alarm_slot

        def fake(slot, data, *, expected_rev=None, expected_digest=None, on_published=None):
            # 账本写入走 rtc.db 后，这里第一次 current 写入即注入冲突。
            raise rtc.Conflict("injected: state changed concurrently")

        rtc.write_alarm_slot = fake
        self.addCleanup(lambda: setattr(rtc, "write_alarm_slot", real_slot))

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = rtc.cmd_postpone(
                argparse.Namespace(
                    window="wake", to=None, days=1, deadline=False, now="2026-05-10T08:00:00+08:00"
                )
            )
        self.assertEqual(rc, 2, "状态冲突且无并发编辑时应成功回滚")
        self.assertIn("已回滚", err.getvalue())

        rb = json.loads(rtc.ROUTINE.read_text(encoding="utf-8"))
        wake = next(x for x in rb["alarmWindows"] if x["id"] == "wake")
        self.assertNotIn("skipDates", wake, "推迟必须被撤销，不能残留")
        self.assertEqual(
            json.loads(db_ledger_file(self.ws).read_text(encoding="utf-8")),
            state_before,
            "今日状态不应被改动",
        )

    def test_cas_rejects_edit_between_check_and_replace(self):
        """审计要求：临门再验必须抓出 check 与 replace 之间的外部改写。

        旧测试直接传错 digest，只命中第一道守卫（读取后即比对），没触及
        「写临时文件 -> 原子改名」之间的窗口。这里让 file_digest 在第二次
        调用（临门再验）时真去改一次磁盘文件，模拟一次并发编辑，断言
        atomic_write 抛 Conflict、且磁盘文件保留外部编辑而非被覆盖。
        """
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        real_digest = rtc.file_digest
        orig_digest = real_digest(rtc.ROUTINE)
        calls = {"n": 0}

        def fake_digest(p):
            calls["n"] += 1
            if calls["n"] == 2:
                # 临门再验前，模拟另一进程改了时刻表（真实的磁盘写入）
                rb = json.loads(p.read_text(encoding="utf-8"))
                for x in rb["alarmWindows"]:
                    if x["id"] == "report":
                        x["start"] = "16:00"
                p.write_text(json.dumps(rb, ensure_ascii=False, indent=2), encoding="utf-8")
            return real_digest(p)

        rtc.file_digest = fake_digest
        self.addCleanup(lambda: setattr(rtc, "file_digest", real_digest))

        data = json.loads(rtc.ROUTINE.read_text(encoding="utf-8"))
        with self.assertRaises(rtc.Conflict):
            rtc.atomic_write(rtc.ROUTINE, data, expected_rev=None, expected_digest=orig_digest)

        # 磁盘文件必须保留外部编辑，而非被 data 覆盖
        rb = json.loads(rtc.ROUTINE.read_text(encoding="utf-8"))
        report = next(x for x in rb["alarmWindows"] if x["id"] == "report")
        self.assertEqual(report["start"], "16:00", "临门再验必须拒绝把并发编辑覆盖掉")


@unittest.skipUnless(os.name == "nt", "只有 Windows 的强制共享模式会让读写互相挡住")
class TestLedgerSharingViolation(unittest.TestCase):
    """别的进程正好开着 atomic_write 的目标文件时，读写要等它放手，不能让写入崩掉。

    Windows 上 Python 打开的文件不允许被替换：`os.replace` 报 WinError 5；替换进行
    的瞬间去读则报 EACCES。两者都只持续几毫秒。等的只是这一次文件操作，不重新判定，
    所以 rev / 摘要冲突照旧拒绝，也不会多投一次。
    """

    def setUp(self):
        d = tempfile.mkdtemp(prefix="rtc-share-")
        self.addCleanup(shutil.rmtree, d, True)
        self.path = Path(d) / "ledger.json"
        self.path.write_text('{"rev": 1}', encoding="utf-8")

    def _release_later(self, release, delay=0.2):
        import threading

        timer = threading.Timer(delay, release)
        self.addCleanup(timer.join)
        timer.start()

    def _leftovers(self):
        return list(self.path.parent.glob("*.tmp"))

    def test_write_waits_for_a_reader(self):
        reader = self.path.open(encoding="utf-8")
        self.addCleanup(reader.close)
        self._release_later(reader.close)
        rtc.atomic_write(self.path, {"rev": 2}, expected_rev=1)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {"rev": 2})
        self.assertEqual(self._leftovers(), [])

    def test_read_waits_for_an_exclusive_holder(self):
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        # GENERIC_READ、共享模式 0（谁都不许再开）、OPEN_EXISTING
        handle = kernel32.CreateFileW(str(self.path), 0x80000000, 0, None, 3, 0, None)
        self.assertNotEqual(handle, ctypes.c_void_p(-1).value, "没能独占打开")
        self._release_later(lambda: kernel32.CloseHandle(handle))
        self.assertEqual(rtc.load_json(self.path), {"rev": 1})

    def test_change_made_while_waiting_is_not_overwritten(self):
        """等待期间内容被不守锁的工具改了：必须按冲突拒绝，不能等到了就盖上去。"""
        real_replace = rtc.os.replace
        for guard in ("rev", "digest"):
            with self.subTest(guard):
                self.path.write_text('{"rev": 1}', encoding="utf-8")
                rev = 1 if guard == "rev" else None
                digest = rtc.file_digest(self.path) if guard == "digest" else None
                state = {"failed": False, "edited": False}

                def first_replace_fails(src, dst, *args, st=state, **kwargs):
                    if not st["failed"]:
                        st["failed"] = True
                        # 第一次发布撞共享冲突，让写入进入重试等待窗口
                        raise PermissionError(13, "被其他进程占用", str(dst))
                    return real_replace(src, dst, *args, **kwargs)

                def edit_during_wait(_seconds, st=state):
                    if st["failed"] and not st["edited"]:
                        # 在等待窗口内同步落盘外部改动，不依赖定时线程与句柄共享语义
                        st["edited"] = True
                        self.path.write_text('{"rev": 7}', encoding="utf-8")

                with (
                    unittest.mock.patch.object(rtc.os, "replace", first_replace_fails),
                    unittest.mock.patch.object(rtc._time, "sleep", edit_during_wait),
                    self.assertRaises(rtc.Conflict),
                ):
                    rtc.atomic_write(self.path, {"rev": 2}, expected_rev=rev, expected_digest=digest)
                self.assertTrue(state["edited"], "外部改动必须在等待窗口内发生")
                self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {"rev": 7})
                self.assertEqual(self._leftovers(), [])

    def test_gives_up_when_the_file_stays_open(self):
        with self.path.open(encoding="utf-8"), self.assertRaises(PermissionError):
            rtc.atomic_write(self.path, {"rev": 2}, expected_rev=1)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {"rev": 1})
        self.assertEqual(self._leftovers(), [])


class TestLockOwnership(unittest.TestCase):
    """锁协议：持久 sidecar + 操作系统持锁。

    审计发现 ① 的原始形态是「按 mtime 判陈旧、把锁抢过来接管」，重叠期会丢写入。
    本类锁定替换后的协议，逐条对应审计的六项针对性检查：

    - sidecar 常驻，进出临界区都不删（不再有「陈旧」这个概念）
    - mtime 再旧也不接管，第二个写入者必须等第一个真的退出
    - 跨进程互斥成立（不是同进程内的线程假象）
    - 持有者被强杀后立刻可获取，不需要等任何超时
    - 多写入者并发不丢更新
    - POSIX：sidecar 被删除/替换后能被 inode 守卫自检出来
    """

    def _lock_for(self, name):
        d = tempfile.mkdtemp(prefix="rtc-lock-")
        p = Path(d) / name
        return p, p.with_name(p.name + ".lock")

    def _spawn_holder(self, target, hold_s):
        """起一个子进程拿锁并保持 hold_s 秒，读到 HELD 才返回，保证锁确实已在别人手里。"""
        d = tempfile.mkdtemp(prefix="rtc-child-")
        script = Path(d) / "hold.py"
        script.write_text(
            "import pathlib, sys, time\n"
            f"sys.path.insert(0, {str(RTC.parent)!r})\n"
            "import rtc\n"
            "p = pathlib.Path(sys.argv[1])\n"
            "with rtc._exclusive_file_lock(p):\n"
            "    print('HELD', flush=True)\n"
            "    time.sleep(float(sys.argv[2]))\n",
            encoding="utf-8",
        )
        child = subprocess.Popen(
            [sys.executable, str(script), str(target), str(hold_s)],
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=ENV,
        )

        def cleanup():
            if child.poll() is None:
                child.kill()
                child.wait()
            child.stdout.close()

        self.addCleanup(cleanup)
        self.assertEqual(child.stdout.readline().strip(), "HELD", "子进程未能拿到锁")
        return child

    def test_sidecar_persists_after_release(self):
        """sidecar 常驻：进出临界区后它仍然在盘上，可重复获取。"""
        p, lock = self._lock_for("a.json")
        with rtc._exclusive_file_lock(p):
            self.assertTrue(lock.exists(), "进入临界区时 sidecar 必须存在")
        self.assertTrue(lock.exists(), "释放时不得删除 sidecar（删了就等于换协议）")
        with rtc._exclusive_file_lock(p):
            pass
        self.assertTrue(lock.exists())

    def test_no_stale_threshold_constant(self):
        """「按年龄判陈旧」的实现痕迹必须消失，否则两种协议会再次混在一起。"""
        self.assertFalse(hasattr(rtc, "_LOCK_STALE_S"), "陈旧阈值概念应已移除")
        self.assertFalse(hasattr(rtc, "_try_acquire_lock"), "按 mtime 接管的入口应已移除")

    def test_no_age_based_takeover(self):
        """sidecar 的 mtime 是一小时前，也不许接管：必须等持有者真的退出。"""
        import threading
        import time

        p, lock = self._lock_for("a.json")
        lock.write_bytes(b"")
        old = time.time() - 3600
        os.utime(str(lock), (old, old))
        entered = []

        def holder():
            with rtc._exclusive_file_lock(p):
                entered.append(time.monotonic())
                time.sleep(0.4)

        th = threading.Thread(target=holder)
        th.start()
        while not entered:
            time.sleep(0.01)
        t0 = time.monotonic()
        with rtc._exclusive_file_lock(p):
            waited = time.monotonic() - t0
        th.join()
        self.assertGreaterEqual(waited, 0.3, f"陈旧 sidecar 被提前接管了（只等了 {waited:.2f}s）")

    def test_exclusive_across_processes(self):
        """跨进程互斥：子进程持锁 0.5s，父进程必须等它退出才进得去。"""
        import time

        p, lock = self._lock_for("a.json")
        child = self._spawn_holder(p, 0.5)
        t0 = time.monotonic()
        with rtc._exclusive_file_lock(p):
            waited = time.monotonic() - t0
        child.wait(timeout=10)
        self.assertGreaterEqual(waited, 0.3, f"两个进程同时进入临界区（只等了 {waited:.2f}s）")
        self.assertTrue(lock.exists(), "子进程退出也不得删除 sidecar")

    def test_lock_released_when_holder_dies(self):
        """持有者被强杀 → 锁立刻释放，不依赖任何超时。"""
        import time

        p, lock = self._lock_for("a.json")
        child = self._spawn_holder(p, 60)
        child.kill()
        child.wait(timeout=10)
        t0 = time.monotonic()
        with rtc._exclusive_file_lock(p):
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0, f"持有者死亡后仍等了 {elapsed:.2f}s，说明还在按超时判死")

    def test_windows_sidecar_not_unlinkable_while_held(self):
        """Windows 的锁是强制锁：持锁期间别人删不掉 sidecar，旧写者只会空等。"""
        if os.name != "nt":
            self.skipTest("POSIX 上 sidecar 可被删除，由 inode 守卫兜底")
        p, lock = self._lock_for("a.json")
        with rtc._exclusive_file_lock(p), self.assertRaises(PermissionError):
            os.unlink(str(lock))

    def test_posix_inode_guard_detects_replaced_sidecar(self):
        """POSIX：flock 锁的是 inode，sidecar 被替换后必须能自检出来。"""
        if os.name == "nt":
            self.skipTest("Windows 持锁期间文件删不掉，此洞只在 POSIX 存在")
        p, lock = self._lock_for("a.json")
        lock.write_bytes(b"")
        fd = os.open(str(lock), os.O_RDWR)
        try:
            self.assertTrue(rtc._sidecar_is_our_inode(lock, fd))
            os.unlink(str(lock))  # 删掉旧 inode（fd 仍开着）
            lock.write_bytes(b"new")  # 同名重建，inode 已变
            self.assertFalse(
                rtc._sidecar_is_our_inode(lock, fd), "sidecar 被替换后必须判定为「不是我的 inode」"
            )
        finally:
            os.close(fd)

    def test_concurrent_writers_no_lost_update(self):
        import threading

        counter_path = Path(tempfile.mkdtemp(prefix="rtc-cnt-")) / "counter.json"
        counter_path.write_text(json.dumps({"n": 0}))
        n_threads, per = 8, 20
        conflicts = {"n": 0}

        def worker():
            done = 0
            while done < per:
                try:
                    with rtc._exclusive_file_lock(counter_path):
                        d = json.loads(counter_path.read_text())
                        d["n"] += 1
                        counter_path.write_text(json.dumps(d))
                    done += 1
                except rtc.Conflict:
                    # 极少发生（锁等待超时）；重试以保证最终计数正确，
                    # 同时不掩盖「两个写入者同时进入临界区」这类真正的丢失更新。
                    conflicts["n"] += 1

        threads = [threading.Thread(target=worker) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        final = json.loads(counter_path.read_text())["n"]
        self.assertEqual(final, n_threads * per, f"并发写入丢失更新：期望 {n_threads * per}，实际 {final}")
        # 冲突重试只是环境兜底：正常情况下几乎不应触发，确保我们测的是锁本身
        self.assertLessEqual(conflicts["n"], n_threads * per, "冲突次数异常偏高，锁可能未正常串行化")

    def test_dual_process_concurrent_write_same_alarm_slots(self):
        """T-012 实机验收：两个进程持同一基线并发写 alarm_slots，一成一败且无静默丢写。"""
        import time

        d = tempfile.mkdtemp(prefix="rtc-lock-alarms-")
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        ws = Path(d)
        (ws / "rules").mkdir()
        (ws / "state").mkdir()
        (ws / "rules" / "routines.json").write_text(
            json.dumps(base_routine(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        plan = subprocess.run(
            [sys.executable, str(RTC), "--workspace", str(ws), "plan", "--now", "2026-11-10T06:00:00+08:00"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=ENV,
        )
        self.assertEqual(plan.returncode, 0, plan.stderr)
        sidecar = ws / "state" / "rtc.db.lock"
        base_rev = int(db_state(ws)["rev"])

        child = Path(d) / "writer.py"
        child.write_text(
            "import json, os, sys, time\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import rtc_core as core\n"
            "ws_arg, tag, ready, go = Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4]), Path(sys.argv[5])\n"
            "core.set_workspace(ws_arg)\n"
            "base = core.load_state()\n"
            "rev = int(base['rev'])\n"
            "ready.write_text(str(os.getpid()), encoding='utf-8')\n"
            "while not go.exists():\n"
            "    time.sleep(0.005)\n"
            "base['rev'] = rev + 1\n"
            "base['writerTag'] = tag\n"
            "try:\n"
            "    core.write_alarm_slot('current', base, expected_rev=rev)\n"
            "except core.Conflict as exc:\n"
            "    print(f'CONFLICT {tag}: {exc}', flush=True)\n"
            "    raise SystemExit(2)\n"
            "print(f'OK {tag}: rev {rev} -> {rev + 1}', flush=True)\n",
            encoding="utf-8",
        )
        ready = [Path(d) / "ready-a", Path(d) / "ready-b"]
        go = Path(d) / "go"
        procs = [
            subprocess.Popen(
                [sys.executable, str(child), str(RTC.parent), str(ws), tag, str(r), str(go)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=ENV,
            )
            for tag, r in zip(("A", "B"), ready, strict=True)
        ]

        def cleanup():
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        stream.close()

        self.addCleanup(cleanup)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not all(p.exists() for p in ready):
            time.sleep(0.01)
        self.assertTrue(all(p.exists() for p in ready), "两个写入进程未能在同一基线上就绪")
        go.write_text("go", encoding="utf-8")
        outputs = [proc.communicate(timeout=30) for proc in procs]
        self.assertEqual(sorted(p.returncode for p in procs), [0, 2], f"未出现一成一败：{outputs}")
        self.assertTrue(any("CONFLICT" in out for out, _ in outputs), "失败方必须显式报冲突，不得静默丢写")
        final = db_state(ws)
        self.assertEqual(final["rev"], base_rev + 1, "两次并发写只能落地一次 rev 递增")
        self.assertIn(final.get("writerTag"), ("A", "B"), "最终内容必须是某一方完整写入，不能是覆盖混合")
        self.assertTrue(sidecar.exists(), "持久 sidecar 不得在释放后删除")


class TestAlertOnceConcurrent(unittest.TestCase):
    """并发 tick 也要守住「同一问题同一天只投递一次」。

    `emit_alert_once` 以前在锁外「读 guard.json → 判重 → 写回」：两个 due 同时读到
    旧名单就会各投一遍；两条不同告警同时落账，后写的会抹掉先写的，下一 tick 重报。
    这里把两个写入者都按在「读完、还没写」的位置，让竞态每次必现。
    """

    NOW = datetime(2026, 5, 11, 0, 5, tzinfo=ZoneInfo("Asia/Shanghai"))

    def setUp(self):
        previous = rtc.WORKSPACE
        self.addCleanup(rtc.set_workspace, previous)
        ws = Path(tempfile.mkdtemp(prefix="rtc-alert-"))
        self.addCleanup(shutil.rmtree, ws, True)
        rtc.set_workspace(ws)
        self.assertEqual(self.emit("earlier"), ["earlier"])

    def emit(self, *keys, now=NOW):
        """每个 key 一个线程，同时投递；返回实际投递出去的行。"""
        import threading

        barrier = threading.Barrier(len(keys))
        orig = rtc.load_json

        def held(path):
            data = orig(path)
            # 修复后第二个写入者还在等锁，走不到这里：超时放行即可，不会死等。
            with contextlib.suppress(threading.BrokenBarrierError):
                barrier.wait(timeout=0.5)
            return data

        out = io.StringIO()
        rtc.load_json = held
        try:
            with contextlib.redirect_stdout(out):
                threads = [threading.Thread(target=rtc.emit_alert_once, args=(key, key, now)) for key in keys]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
        finally:
            rtc.load_json = orig
        return sorted(out.getvalue().split())

    def test_same_alert_is_sent_once(self):
        self.assertEqual(self.emit("same", "same"), ["same"])

    def test_distinct_alerts_are_both_sent_and_remembered(self):
        self.assertEqual(self.emit("a", "b"), ["a", "b"])
        later = self.NOW + timedelta(minutes=5)
        for key in ("earlier", "a", "b"):
            self.assertEqual(self.emit(key, now=later), [], f"{key} 当天不该再报")

    def test_next_day_is_unaffected(self):
        self.emit("same", "same")
        self.assertEqual(self.emit("same", "same", now=self.NOW + timedelta(days=1)), ["same"])


class TestDueConflictSilent(RtcCase):
    """审计发现 ②：due 写入冲突必须保持静默（空 stdout、退出 0），
    诊断走 stderr，绝不重复投递文案（issue #4 §11）。"""

    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())
        rtc.set_workspace(self.ws)

    def test_due_conflict_is_silent(self):
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        orig = rtc.write_alarm_slot

        def fake(slot, data, *, expected_rev=None, expected_digest=None, on_published=None):
            # 只在「本次 fire 写入」上注入冲突：有窗口处于 ringing/delivered 即视为 fire
            if slot == "current" and any(
                w.get("state") in ("ringing", "delivered") for w in data.get("windows", [])
            ):
                raise rtc.Conflict("injected: due state conflict")
            return orig(
                slot,
                data,
                expected_rev=expected_rev,
                expected_digest=expected_digest,
                on_published=on_published,
            )

        rtc.write_alarm_slot = fake
        self.addCleanup(lambda: setattr(rtc, "write_alarm_slot", orig))

        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = rtc.cmd_due(argparse.Namespace(now="2026-05-10T07:05:00+08:00"))
        self.assertEqual(rc, 0, "due 冲突应退出 0")
        self.assertEqual(out.getvalue(), "", "due 冲突必须空 stdout（不投递）")
        self.assertIn("写入冲突", err.getvalue(), "诊断必须留在 stderr")

        # 状态未被本次写入破坏：fireCount 仍为 0（下一次 due 会重试并成功）
        st = json.loads(db_ledger_file(self.ws).read_text(encoding="utf-8"))
        wake = next(w for w in st["windows"] if w["id"] == "wake")
        self.assertEqual(wake["fireCount"], 0, "冲突那次不得记录 fire")

    def test_rollover_plan_conflict_is_silent(self):
        """跨日没有预排账本时 due 会现场 plan；这次写入撞锁同样按 due 口径静默退 0。"""
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        db_ledger_file(self.ws, "next").unlink()
        before = db_ledger_file(self.ws).read_bytes()
        orig = rtc.write_alarm_slot

        def fake(slot, data, *args, **kwargs):
            if slot == "current" and data.get("planDate") == "2026-05-11":
                raise rtc.Conflict("injected: rollover conflict")
            return orig(slot, data, *args, **kwargs)

        rtc.write_alarm_slot = fake
        self.addCleanup(lambda: setattr(rtc, "write_alarm_slot", orig))

        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = rtc.cmd_due(argparse.Namespace(now="2026-05-11T00:00:00+08:00"))
        self.assertEqual(rc, 0, "due 冲突应退出 0")
        self.assertEqual(out.getvalue(), "", "due 冲突必须空 stdout（不投递）")
        self.assertIn("写入冲突", err.getvalue(), "诊断必须留在 stderr")
        self.assertEqual(db_ledger_file(self.ws).read_bytes(), before, "旧账本原样保留，下一 tick 重试")


class TestPlanConflictSilent(RtcCase):
    """plan 写入冲突必须静默（空 stdout、退出 0、stderr 诊断）。"""

    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())
        rtc.set_workspace(self.ws)

    def test_plan_conflict_is_silent(self):
        orig = rtc.write_alarm_slot

        def fake(slot, data, *, expected_rev=None, expected_digest=None, on_published=None):
            if slot == "current":
                raise rtc.Conflict("injected: plan state conflict")
            return orig(
                slot,
                data,
                expected_rev=expected_rev,
                expected_digest=expected_digest,
                on_published=on_published,
            )

        rtc.write_alarm_slot = fake
        self.addCleanup(lambda: setattr(rtc, "write_alarm_slot", orig))

        out = io.StringIO()
        err = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"RTC_TEST": "1"}),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = rtc.main(["--workspace", str(self.ws), "plan", "--now", "2026-05-10T06:00:00+08:00"])
        self.assertEqual(rc, 0, "plan 冲突应退出 0，不能触发失败投递")
        self.assertEqual(out.getvalue(), "", "plan 冲突必须空 stdout")
        self.assertIn("写入冲突", err.getvalue(), "诊断必须留在 stderr")
        self.assertFalse(db_ledger_file(self.ws).exists(), "冲突那次不得落盘账本")


class TestSetTime(RtcCase):
    """set-time：模型改窗口时刻走命令，而不是手改 JSON"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "wake",
                "label": "起床",
                "start": "08:10",
                "end": "08:40",
                "intervalMin": 5,
                "expectFires": 7,
                "ackHints": ["起了"],
            },
            {
                "id": "meds",
                "label": "吃药",
                "start": "09:00",
                "end": "09:20",
                "intervalMin": 5,
                "expectFires": 5,
                "ackHints": ["好了"],
            },
        ]
        self.write_routine(r)

    def _routine(self):
        return json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))

    def test_set_time_changes_start_and_keeps_length(self):
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        rc, out, err = self.cli("set-time", "--window", "wake", "--start", "07:30", "--end", "08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "", "set-time 由用户触发，stdout 不该被投递出去")
        w = next(x for x in self._routine()["alarmWindows"] if x["id"] == "wake")
        self.assertEqual(w["start"], "07:30")
        self.assertEqual(w["end"], "08:00")
        self.assertEqual(w["expectFires"], 7, "长度不变，expectFires 仍应为 7")

    def test_set_time_recomputes_expectFires_when_length_changes(self):
        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        rc, out, err = self.cli("set-time", "--window", "meds", "--start", "09:00", "--end", "09:30")
        self.assertEqual(rc, 0)
        w = next(x for x in self._routine()["alarmWindows"] if x["id"] == "meds")
        # 09:30-09:00=30 分钟 -> (30/5)+1 = 7
        self.assertEqual(w["expectFires"], 7)

    def test_set_time_rejects_end_not_later_than_start(self):
        rc, out, err = self.cli("set-time", "--window", "wake", "--start", "09:00", "--end", "08:00")
        self.assertEqual(rc, 3, "end 不晚于 start 应拒绝")
        self.assertIn("end", err)

    def test_set_time_rejects_missing_window(self):
        rc, out, err = self.cli("set-time", "--window", "nope", "--start", "07:30")
        self.assertEqual(rc, 4, "不存在的窗口应返回 4")

    def test_set_time_rejects_bad_format(self):
        rc, out, err = self.cli("set-time", "--window", "wake", "--start", "730")
        self.assertEqual(rc, 3, "非法 HH:MM 应返回 3")


class TestExternalAck(RtcCase):
    """外部回调：日期绑定 + 来源 + 幂等键，重复回调不重复写。"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "noon",
                "label": "午间",
                "start": "12:00",
                "end": "12:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            },
            {
                "id": "afternoon",
                "label": "下午",
                "start": "13:00",
                "end": "13:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            },
        ]
        self.write_routine(r)
        self.cli("plan", now="2026-05-10T11:59:00+08:00")

    def _ack(self, *args, now="2026-05-10T12:01:00+08:00"):
        return self.cli("ack", *args, now=now)

    def test_external_ack_binds_date_and_event(self):
        rc, out, err = self._ack(
            "--window",
            "noon",
            "--date",
            "2026-05-10",
            "--source",
            "external",
            "--event-id",
            "evt-1",
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "")
        w = next(x for x in self.state()["windows"] if x["id"] == "noon")
        self.assertEqual(w["state"], "acked")
        self.assertEqual(w["ackSource"], "external")
        self.assertEqual(w["ackEventId"], "evt-1")

    def test_duplicate_event_is_noop(self):
        args = ("--window", "noon", "--date", "2026-05-10", "--source", "external", "--event-id", "evt-1")
        self.assertEqual(self._ack(*args)[0], 0)
        rev = self.state()["rev"]
        rc, out, err = self._ack(*args)
        self.assertEqual(rc, 0, "同一事件重复回调应成功")
        self.assertIn("已处理", err)
        self.assertEqual(self.state()["rev"], rev, "重复回调不应再写 rev")

    def test_wrong_date_rejected_before_write(self):
        rc, _, err = self._ack(
            "--window", "noon", "--date", "2026-05-09", "--source", "external", "--event-id", "evt-1"
        )
        self.assertEqual(rc, 4, err)
        w = next(x for x in self.state()["windows"] if x["id"] == "noon")
        self.assertEqual(w["state"], "pending")

    def test_same_event_cannot_move_to_another_window(self):
        self.assertEqual(
            self._ack(
                "--window", "noon", "--date", "2026-05-10", "--source", "external", "--event-id", "evt-1"
            )[0],
            0,
        )
        rc, _, err = self._ack(
            "--window", "afternoon", "--date", "2026-05-10", "--source", "external", "--event-id", "evt-1"
        )
        self.assertEqual(rc, 4, err)
        self.assertIn("已绑定", err)

    def test_external_requires_date_and_event_id(self):
        rc, _, err = self._ack("--window", "noon", "--source", "external")
        self.assertEqual(rc, 3)
        self.assertIn("--date", err)
        rc, _, err = self._ack("--window", "noon", "--date", "2026-05-10", "--source", "external")
        self.assertEqual(rc, 3)
        self.assertIn("--event-id", err)


class TestAckCurrentDay(RtcCase):
    """外部回调 --date 必须落在配置时区当天：跨日拒绝（rc=4），同日放行，带偏移 now 按配置时区换算日期。"""

    def _plan(self, now: str, tz: str = "Asia/Shanghai", offset: str = "+08:00"):
        r = base_routine()
        r["timezone"] = tz
        r["tzOffset"] = offset
        r["alarmWindows"] = [
            {
                "id": "noon",
                "label": "午间",
                "start": "12:00",
                "end": "12:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            }
        ]
        self.write_routine(r)
        self.cli("plan", now=now)

    def _ack(self, *args, now: str):
        return self.cli("ack", *args, now=now)

    def test_cross_day_rejected_before_write(self):
        # 昨天的账本按昨天日期配今天 now：当日校验挡下，rc=4，状态不被改写
        self._plan("2026-05-10T11:59:00+08:00")
        rc, _, err = self._ack(
            "--window",
            "noon",
            "--date",
            "2026-05-10",
            "--source",
            "external",
            "--event-id",
            "evt-1",
            now="2026-05-11T09:10:00+08:00",
        )
        self.assertEqual(rc, 4, err)
        self.assertIn("2026-05-11", err)
        self.assertEqual(self.window("noon")["state"], "pending")

    def test_same_day_ack_succeeds(self):
        self._plan("2026-05-10T11:59:00+08:00")
        rc, out, err = self._ack(
            "--window",
            "noon",
            "--date",
            "2026-05-10",
            "--source",
            "external",
            "--event-id",
            "evt-1",
            now="2026-05-10T12:01:00+08:00",
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "")
        self.assertEqual(self.window("noon")["state"], "acked")

    def test_offset_now_date_resolved_in_configured_zone(self):
        # now 带 +00:00 偏移：04:01Z 折成 Asia/Shanghai 是 12:01，当日 11-19，按配置时区放行
        self._plan("2026-11-19T04:01:00+00:00")
        rc, _, err = self._ack(
            "--window",
            "noon",
            "--date",
            "2026-11-19",
            "--source",
            "external",
            "--event-id",
            "evt-1",
            now="2026-11-19T04:01:00+00:00",
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window("noon")["state"], "acked")

    def test_offset_now_not_judged_by_utc_date(self):
        # UTC 日期 05-10、配置时区（+08）当地已是 05-11：当日按配置时区算，拒绝 05-10，账本不改写
        self._plan("2026-05-10T23:30:00+08:00")
        before = self.state()
        rc, _, err = self._ack(
            "--window",
            "noon",
            "--date",
            "2026-05-10",
            "--source",
            "external",
            "--event-id",
            "evt-1",
            now="2026-05-10T17:30:00+00:00",
        )
        self.assertEqual(rc, 4, err)
        self.assertIn("2026-05-11", err)
        self.assertEqual(self.state(), before)

    def test_manual_ack_without_date_unaffected(self):
        # 手动 ack 不传 --date，不走当日校验，行为不变
        self._plan("2026-05-10T11:59:00+08:00")
        rc, _, err = self._ack("--window", "noon", now="2026-05-10T12:01:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window("noon")["state"], "acked")


class TestAckSnooze(RtcCase):
    """FR-1.6：ack --snooze 只平移今天这一次，不重排整个重复事件。"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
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
                "id": "late",
                "label": "夜猫",
                "start": "23:40",
                "end": "23:55",
                "intervalMin": 5,
                "expectFires": 4,
                "ackHints": ["睡了"],
            },
        ]
        self.write_routine(r)

    def audit_events(self) -> list[dict]:
        import rtc_db as state_db

        return state_db.read_audit(self.ws)

    def snooze_events(self) -> list[tuple]:
        con = sqlite3.connect(self.ws / "state" / "history.db")
        try:
            return con.execute(
                "SELECT kind, note FROM events WHERE window_id=? ORDER BY id", ("wake",)
            ).fetchall()
        finally:
            con.close()

    def test_snooze_shifts_only_todays_occurrence(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T07:00:00+08:00")
        rc, out, err = self.cli(
            "ack",
            "--window",
            "wake",
            "--snooze",
            "30",
            "--text",
            "再躺会",
            now="2026-11-10T07:06:00+08:00",
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "", "交互命令 stdout 必须为空")
        w = self.window("wake")
        self.assertEqual(w["state"], "pending", "推迟后新时刻必须还能再响，不能直接终态 acked")
        self.assertEqual(w["start"], "2026-11-10T07:30:00+08:00")
        self.assertEqual(w["end"], "2026-11-10T07:55:00+08:00")
        # 已投递的这一次不回退：fireCount / lastFiredAt 保留
        self.assertEqual(w["fireCount"], 1)
        self.assertEqual(w["lastFiredAt"], "2026-11-10T07:00:00+08:00")
        self.assertIsNotNone(w["ackedAt"])
        # 账本痕迹：次数 / 累计分钟 / 最近一次时间
        self.assertEqual(w["snoozeCount"], 1)
        self.assertEqual(w["snoozeMinutes"], 30)
        self.assertEqual(w["snoozeStep"], 30)
        self.assertIsNotNone(w["snoozedAt"])
        # 时刻表一字未动：其他日子由下次 plan 从时刻表重建
        routine = json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))
        wake_def = next(x for x in routine["alarmWindows"] if x["id"] == "wake")
        self.assertEqual((wake_def["start"], wake_def["end"]), ("07:00", "07:25"))

    def test_next_day_occurrence_is_byte_identical_to_baseline(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T07:00:00+08:00")
        self.cli("ack", "--window", "wake", "--snooze", "30", now="2026-11-10T07:06:00+08:00")
        # 次日 plan：窗口回到时刻表基线，不带今天的平移痕迹
        self.cli("plan", now="2026-11-11T06:00:00+08:00")
        w = self.window("wake")
        self.assertEqual(w["start"], "2026-11-11T07:00:00+08:00")
        self.assertEqual(w["end"], "2026-11-11T07:25:00+08:00")
        self.assertEqual(w["fireCount"], 0)
        self.assertNotIn("snoozeMinutes", w)
        self.assertNotIn("snoozeCount", w)

    def test_snooze_is_idempotent_on_repeat(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T07:00:00+08:00")
        rc, _, err = self.cli("ack", "--window", "wake", "--snooze", "30", now="2026-11-10T07:06:00+08:00")
        self.assertEqual(rc, 0, err)
        before = self.window("wake")
        rev_before = self.state()["rev"]

        rc, out, err = self.cli("ack", "--window", "wake", "--snooze", "30", now="2026-11-10T07:07:00+08:00")
        self.assertEqual(rc, 0, "同一窗口 + 同一天 + 同一 snooze 值重复调用应成功")
        self.assertEqual(out, "")
        self.assertIn("未重复平移", err)
        after = self.window("wake")
        # 累计值 / 次数 / 步长 / 起止时刻全部不变，rev 不涨
        self.assertEqual(after["snoozeMinutes"], before["snoozeMinutes"])
        self.assertEqual(after["snoozeCount"], before["snoozeCount"])
        self.assertEqual(after["snoozeStep"], before["snoozeStep"])
        self.assertEqual(after["start"], before["start"])
        self.assertEqual(after["end"], before["end"])
        self.assertEqual(self.state()["rev"], rev_before)
        # 不重复留痕：审计流 / history 各只有一条 snooze
        snooze_audit = [e for e in self.audit_events() if e["action"] == "snooze"]
        self.assertEqual(len(snooze_audit), 1)
        self.assertEqual([k for k, _ in self.snooze_events()], ["snooze"])

    def test_snoozed_slot_fires_at_new_time_once(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T07:00:00+08:00")
        self.cli("ack", "--window", "wake", "--snooze", "30", now="2026-11-10T07:06:00+08:00")

        rc, out, err = self.cli("due", now="2026-11-10T07:30:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotEqual(out, "", "推迟到的新时刻必须重新投递")
        w = self.window("wake")
        self.assertEqual(w["fireCount"], 2, "新槽再响一次，旧投递证据保留")

        rc, out2, _ = self.cli("due", now="2026-11-10T07:31:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(out2, "", "同一新槽不得重复投递")

    def test_old_slot_does_not_refire_after_snooze(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T07:00:00+08:00")
        self.cli("ack", "--window", "wake", "--snooze", "30", now="2026-11-10T07:06:00+08:00")
        fired_before = self.window("wake")["fireCount"]
        # 拨回旧开火点 07:10：窗口已平移到 07:30–07:55，旧槽必须静默、不重复计数
        rc, out, _ = self.cli("due", now="2026-11-10T07:10:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "", "旧时间点不得再次投递")
        self.assertEqual(self.window("wake")["fireCount"], fired_before)

    def test_cross_midnight_snooze_rejected(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T23:40:00+08:00")
        rc, _, err = self.cli("ack", "--window", "late", "--snooze", "30", now="2026-11-10T23:41:00+08:00")
        self.assertEqual(rc, 3, err)
        w = self.window("late")
        self.assertEqual(w["state"], "ringing")
        self.assertEqual(w["start"], "2026-11-10T23:40:00+08:00")
        self.assertEqual(w["end"], "2026-11-10T23:55:00+08:00")
        self.assertNotIn("snoozeMinutes", w)
        self.assertFalse(any(e["action"] == "snooze" for e in self.audit_events()))

    def test_non_positive_snooze_rejected(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, _, _ = self.cli("ack", "--window", "wake", "--snooze", "0", now="2026-11-10T07:06:00+08:00")
        self.assertEqual(rc, 3)
        rc, _, _ = self.cli("ack", "--window", "wake", "--snooze", "-5", now="2026-11-10T07:06:00+08:00")
        self.assertEqual(rc, 3)
        self.assertEqual(self.window("wake")["state"], "pending")

    def test_plain_ack_leaves_no_snooze_trace(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T07:00:00+08:00")
        rc, out, _ = self.cli("ack", "--window", "wake", "--text", "起了", now="2026-11-10T07:06:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")
        w = self.window("wake")
        self.assertEqual(w["state"], "acked")
        for key in ("snoozeCount", "snoozeMinutes", "snoozeStep", "snoozedAt"):
            self.assertNotIn(key, w, f"不带 --snooze 的 ack 不得留下 {key}")
        self.assertFalse(any(e["action"] == "snooze" for e in self.audit_events()))

    def test_snooze_writes_audit_and_history_records(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T07:00:00+08:00")
        self.cli(
            "ack", "--window", "wake", "--snooze", "30", "--text", "再躺会", now="2026-11-10T07:06:00+08:00"
        )
        events = self.audit_events()
        snooze = [e for e in events if e["action"] == "snooze"]
        self.assertEqual(len(snooze), 1)
        rec = snooze[0]
        self.assertEqual(rec["target"], "wake")
        self.assertEqual(rec["old"]["window"]["start"], "2026-11-10T07:00:00+08:00")
        self.assertEqual(rec["new"]["window"]["start"], "2026-11-10T07:30:00+08:00")
        self.assertEqual(rec["reason"], "snooze 30 分钟")
        hist = self.snooze_events()
        self.assertEqual([k for k, _ in hist], ["snooze"])
        self.assertIn("+30", hist[0][1])

    def test_snooze_on_pending_window_keeps_fire_count_zero(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, _, err = self.cli("ack", "--window", "wake", "--snooze", "10", now="2026-11-10T06:55:00+08:00")
        self.assertEqual(rc, 0, err)
        w = self.window("wake")
        self.assertEqual(w["state"], "pending", "从未响过的窗口推迟后仍应等待新时刻")
        self.assertEqual(w["start"], "2026-11-10T07:10:00+08:00")
        self.assertEqual(w["end"], "2026-11-10T07:35:00+08:00")
        self.assertEqual(w["fireCount"], 0)
        self.assertIsNone(w["lastFiredAt"])

    @unittest.skipUnless(HAVE_JSONSCHEMA, "本解释器没有 jsonschema")
    def test_snoozed_state_still_matches_contract(self):
        import jsonschema

        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T07:00:00+08:00")
        self.cli("ack", "--window", "wake", "--snooze", "30", now="2026-11-10T07:06:00+08:00")
        schema = json.loads((REPO / "contract" / "alarm-state.schema.json").read_text(encoding="utf-8"))
        errs = list(
            jsonschema.Draft202012Validator(
                schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
            ).iter_errors(self.state())
        )
        self.assertEqual(errs, [], f"snooze 后的状态违反契约：{errs[:1]}")


class TestAddWindow(RtcCase):
    """add-window：新增/更新周期窗口走命令，不再手改 routines.json。"""

    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())

    def _routine(self):
        return json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))

    def test_adds_new_window_and_plan_sees_it(self):
        rc, out, err = self.cli(
            "add-window",
            "--id",
            "cjy",
            "--label",
            "催 cjy",
            "--start",
            "19:00",
            "--end",
            "23:00",
            "--interval",
            "60",
            "--ack",
            "回了",
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "", "配置命令的 stdout 不该被投递出去")
        w = next(x for x in self._routine()["alarmWindows"] if x["id"] == "cjy")
        self.assertEqual(w["expectFires"], 5)
        self.assertEqual(w["ackHints"], ["回了"])

        self.cli("plan", now="2026-05-10T06:00:00+08:00")
        win = next(x for x in self.state()["windows"] if x["id"] == "cjy")
        self.assertEqual(win["state"], "pending")

    def test_duplicate_id_requires_update(self):
        args = (
            "add-window",
            "--id",
            "dup",
            "--label",
            "重复",
            "--start",
            "19:00",
            "--end",
            "20:00",
            "--interval",
            "30",
        )
        self.assertEqual(self.cli(*args)[0], 0)
        rc, _, err = self.cli(*args)
        self.assertEqual(rc, 4, err)
        self.assertIn("--update", err)

    def test_update_merges_fields_and_recomputes(self):
        self.cli(
            "add-window",
            "--id",
            "cjy",
            "--label",
            "催 cjy",
            "--start",
            "19:00",
            "--end",
            "23:00",
            "--interval",
            "60",
            "--ack",
            "回了",
        )
        rc, _, err = self.cli("add-window", "--id", "cjy", "--update", "--start", "19:30", "--end", "22:30")
        self.assertEqual(rc, 0, err)
        w = next(x for x in self._routine()["alarmWindows"] if x["id"] == "cjy")
        self.assertEqual(w["label"], "催 cjy", "未提到的字段必须保留")
        self.assertEqual(w["ackHints"], ["回了"])
        self.assertEqual(w["expectFires"], 4, "19:30–22:30 / 60 分钟 = 4 次")

    def test_dry_run_does_not_write(self):
        rc, out, err = self.cli(
            "add-window",
            "--id",
            "dry",
            "--label",
            "试跑",
            "--start",
            "19:00",
            "--end",
            "23:00",
            "--interval",
            "60",
            "--dry-run",
        )
        self.assertEqual(rc, 0, err)
        self.assertIn('"id": "dry"', out)
        self.assertFalse(any(x["id"] == "dry" for x in self._routine()["alarmWindows"]))

    def test_rejects_bad_time_and_report_mode_conflict(self):
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "bad",
            "--label",
            "坏",
            "--start",
            "19:00",
            "--end",
            "18:00",
            "--interval",
            "60",
        )
        self.assertEqual(rc, 3, err)
        self.assertFalse(any(x["id"] == "bad" for x in self._routine()["alarmWindows"]))

        self.assertEqual(
            self.cli(
                "add-window",
                "--id",
                "r1",
                "--label",
                "report",
                "--start",
                "09:00",
                "--end",
                "09:04",
                "--interval",
                "5",
                "--format",
                "report",
            )[0],
            0,
        )
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "r2",
            "--label",
            "fallback",
            "--start",
            "09:10",
            "--end",
            "09:14",
            "--interval",
            "5",
            "--format",
            "report-fallback",
        )
        self.assertEqual(rc, 3, "report 与 report-fallback 不能同时启用")
        self.assertIn("二选一", err)

    def test_dry_run_never_repairs_broken_routine(self):
        """dry-run 是只读预览：坏时刻表直说，不能借自愈顺手改盘。"""
        bdir = self.ws / "state" / "backups"
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / "routines.program-last.json").write_text(
            json.dumps(base_routine(), ensure_ascii=False), encoding="utf-8"
        )
        routine = self.ws / "rules" / "routines.json"
        bad = "{ 这不是 JSON"
        routine.write_text(bad, encoding="utf-8")

        rc, out, err = self.cli(
            "add-window",
            "--id",
            "dry",
            "--label",
            "试跑",
            "--start",
            "19:00",
            "--end",
            "20:00",
            "--interval",
            "60",
            "--dry-run",
        )
        self.assertEqual(rc, 3, "坏时刻表的 dry-run 必须报错，不能靠自愈")
        self.assertIn("校验失败", err)
        self.assertEqual(routine.read_text(encoding="utf-8"), bad, "dry-run 绝不能改写时刻表")
        self.assertEqual(
            [p.name for p in bdir.iterdir() if p.name.startswith("routines.corrupt-")],
            [],
            "dry-run 不该留下「我把坏文件备份了」的痕迹",
        )

    def test_rejects_compact_date(self):
        """紧凑日期 20261118 能过 fromisoformat，但排程按字符串比会认不出来。"""
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "cd",
            "--label",
            "紧凑",
            "--start",
            "19:00",
            "--end",
            "20:00",
            "--interval",
            "60",
            "--valid-from",
            "20261118",
        )
        self.assertEqual(rc, 3, err)
        self.assertIn("YYYY-MM-DD", err)
        self.assertFalse(any(x["id"] == "cd" for x in self._routine()["alarmWindows"]), "被拒的窗口不该落盘")

    def test_valid_from_window_appears_on_first_day(self):
        """规范日期写的窗口，必须在生效第一天真的进账本。"""
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "vf",
            "--label",
            "生效首日",
            "--start",
            "19:00",
            "--end",
            "20:00",
            "--interval",
            "60",
            "--valid-from",
            "2026-11-18",
        )
        self.assertEqual(rc, 0, err)
        self.cli("plan", "--force", now="2026-11-18T06:00:00+08:00")
        win = next((x for x in self.state()["windows"] if x["id"] == "vf"), None)
        self.assertIsNotNone(win, "生效首日必须进账本")
        self.assertEqual(win["state"], "pending")

    def test_default_ack_hints_keeps_candidate_valid(self):
        """不传 --ack 也要写显式合法默认，别让候选配置带着洞过门。"""
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "noack",
            "--label",
            "无确认词",
            "--start",
            "19:00",
            "--end",
            "20:00",
            "--interval",
            "60",
        )
        self.assertEqual(rc, 0, err)
        w = next(x for x in self._routine()["alarmWindows"] if x["id"] == "noack")
        self.assertEqual(w["ackHints"], ["知道了"], "schema 要求 ackHints 必填")
        if HAVE_JSONSCHEMA:
            jsonschema.validate(self._routine(), json.loads(SCHEMA.read_text(encoding="utf-8")))

    def test_update_oneoff_keeps_single_fire(self):
        """只改文案时，不按时刻算术重写一次性窗口的响铃次数。"""
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "travel",
                "label": "旅游",
                "start": "09:00",
                "end": "09:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-11-18",
                "validUntil": "2026-11-18",
            }
        ]
        self.write_routine(r)
        rc, _, err = self.cli("add-window", "--id", "travel", "--update", "--label", "旅游（改）")
        self.assertEqual(rc, 0, err)
        w = next(x for x in self._routine()["alarmWindows"] if x["id"] == "travel")
        self.assertEqual(w["label"], "旅游（改）")
        self.assertEqual(w["expectFires"], 1, "只改文案不该把一次性提醒改成一天五次")

    def test_disabled_report_update_does_not_conflict(self):
        """禁用的 report 窗口不参与「早报二选一」，改它不应被误判冲突。"""
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "report-old",
                "label": "旧早报",
                "start": "09:00",
                "end": "09:04",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["知道了"],
                "format": "report",
                "disabled": True,
            },
            {
                "id": "report-fb",
                "label": "兜底",
                "start": "09:10",
                "end": "09:14",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["知道了"],
                "format": "report-fallback",
            },
        ]
        self.write_routine(r)
        rc, _, err = self.cli("add-window", "--id", "report-old", "--update", "--label", "旧早报（改名）")
        self.assertEqual(rc, 0, f"禁用的 report 窗口不参与冲突：{err}")
        w = next(x for x in self._routine()["alarmWindows"] if x["id"] == "report-old")
        self.assertEqual(w["label"], "旧早报（改名）")
        self.assertTrue(w["disabled"], "禁用状态必须保留")


class TestRemoveWindow(RtcCase):
    """remove-window：彻底删除窗口定义，今日未响过的账本条目一并移除。"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "tea",
                "label": "喝茶",
                "start": "08:00",
                "end": "08:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            }
        ]
        self.write_routine(r)

    def _routine(self):
        return json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))

    def test_removes_definition_and_pending_ledger_entry(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        rc, out, err = self.cli("remove-window", "--window", "tea", now="2026-11-13T06:05:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "", "配置命令的 stdout 不该被投递出去")
        self.assertFalse(any(w["id"] == "tea" for w in self._routine()["alarmWindows"]))
        self.assertFalse(any(w.get("id") == "tea" for w in self.state().get("windows", [])))
        self.assertIn("已删除", err)
        self.assertEqual(rtc.audit_routine(self._routine()), [], "删除走正常印章，不留手改痕迹")

    def test_missing_window_returns_4(self):
        rc, _, err = self.cli("remove-window", "--window", "nope")
        self.assertEqual(rc, 4, err)
        self.assertIn("没有窗口", err)

    def test_removes_cancelled_entry_from_ledger(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("cancel", "--window", "tea", now="2026-11-13T06:05:00+08:00")
        rc, _, err = self.cli("remove-window", "--window", "tea", now="2026-11-13T06:10:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertFalse(any(w.get("id") == "tea" for w in self.state().get("windows", [])))

    def test_keeps_history_when_today_already_fired(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("due", now="2026-11-13T08:00:00+08:00")
        self.assertEqual(self.window("tea")["fireCount"], 1)
        rc, _, err = self.cli("remove-window", "--window", "tea", now="2026-11-13T08:01:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertFalse(any(w["id"] == "tea" for w in self._routine()["alarmWindows"]))
        self.assertEqual(self.window("tea")["fireCount"], 1, "已响过的账本历史不能被抹掉")
        self.assertIn("保留历史", err)


class TestAckGrace(RtcCase):
    """ack 宽限：当天刚过期的 missed 窗口也应能被确认（模型晚一点回『好了』也有效）。"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "noon",
                "label": "午间",
                "start": "12:00",
                "end": "12:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            }
        ]
        self.write_routine(r)

    def test_ack_never_fired_same_day_auto_pick(self):
        # 1) 生成当天计划
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        # 2) 窗口整段没响 -> due 把它标为 never_fired（零触发终态）
        self.cli("due", now="2026-11-10T12:30:00+08:00")
        self.assertEqual(self.window("noon")["state"], "never_fired")
        # 3) 晚于宽限(12:40)但同日内，省略 --window 自动挑到它（补确认仍要能做）
        rc, _, _ = self.cli("ack", "--text", "好了", now="2026-11-10T13:00:00+08:00")
        self.assertEqual(rc, 0, "当天未响过的窗口应在宽限外仍可被 ack")
        self.assertEqual(self.window("noon")["state"], "acked")

    def test_ack_missed_prev_day_rejected(self):
        # 计划生成在前一天
        self.cli("plan", now="2026-11-09T06:00:00+08:00")
        self.cli("due", now="2026-11-09T12:30:00+08:00")
        # 第二天再回『好了』不应 ack 到昨天的 missed
        rc, _, _ = self.cli("ack", "--text", "好了", now="2026-11-10T09:00:00+08:00")
        self.assertEqual(rc, 4, "跨日的 missed 窗口不应被误 ack")

    def test_ack_active_window_auto_pick_still_works(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T12:05:00+08:00")
        rc, _, _ = self.cli("ack", "--text", "好了", now="2026-11-10T12:06:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(self.window("noon")["state"], "acked")

    def test_ack_prefers_active_over_missed(self):
        # 当天更早的窗口已零触发（never_fired），但 later 正在响；回复应绑到正在响的
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "early",
                "label": "早间",
                "start": "08:00",
                "end": "08:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            },
            {
                "id": "later",
                "label": "晚间",
                "start": "18:00",
                "end": "18:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            },
        ]
        self.write_routine(r)
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        # early 过期 -> never_fired；later 当前在响
        self.cli("due", now="2026-11-10T08:30:00+08:00")
        self.cli("due", now="2026-11-10T18:05:00+08:00")
        self.assertEqual(self.window("early")["state"], "never_fired")
        self.assertEqual(self.window("later")["state"], "ringing")
        # 省略 --window，应优先确认正在响的 later，而非更早的 never_fired early
        rc, _, _ = self.cli("ack", "--text", "好了", now="2026-11-10T18:06:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(self.window("later")["state"], "acked")
        self.assertEqual(self.window("early")["state"], "never_fired", "更早的零触发窗口不应被误绑")


class TestStateCorruption(RtcCase):
    """状态文件坏掉时必须优雅退出：一行诊断、退出码 3、原文件不被覆盖。

    回归自实机自检（F4）：以前 `alarms.json` 写成 `{oops` 之后，
    `status` 与 `due` 都直接抛 Traceback 退 1——而 `rtc-due` 每 5 分钟
    跑一次，等于每 5 分钟给宿主留一条看不懂的失败记录。
    """

    def test_corrupt_state_status_is_readable_error(self):
        self.write_routine(base_routine())
        db_ledger_file(self.ws).write_text("{oops", encoding="utf-8")
        rc, out, err = self.cli("status", "--json")
        self.assertEqual(rc, 3, f"应退 3（校验失败），实际 {rc}")
        self.assertNotIn("Traceback", err, "不该抛 Traceback")
        self.assertIn("不是合法 JSON", err)
        self.assertIn("rtc.db", err)

    def test_corrupt_state_due_keeps_silent_and_file_intact(self):
        self.write_routine(base_routine())
        p = db_ledger_file(self.ws)
        p.write_text("{oops", encoding="utf-8")
        rc, out, err = self.cli("due", now="2026-11-10T07:00:00+08:00")
        self.assertEqual(rc, 3)
        self.assertEqual(out, "", "坏文件时该静默，不得输出半截提醒")
        self.assertNotIn("Traceback", err)
        self.assertEqual(p.read_text(encoding="utf-8"), "{oops", "坏文件不得被覆盖")

    def test_corrupt_routine_is_readable_error(self):
        (self.ws / "rules" / "routines.json").write_text("[]", encoding="utf-8")
        rc, _, err = self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.assertEqual(rc, 3)
        self.assertNotIn("Traceback", err, "时刻表结构不对时也不该甩 Traceback")


class TestPlanForceKeepsRinging(RtcCase):
    """同日重建（plan --force）不得把正在响的窗口重置。

    回归自实机自检（A3b）：rtc_once.py 每加一条提醒都跑 `plan --force`，
    若此时正好有窗口在响，fireCount 会被清零、状态回 pending，
    下一 tick 再响一轮——响的次数上限就形同虚设。
    """

    def test_force_preserves_ringing_window(self):
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T07:00:00+08:00")
        w = self.window("wake")
        self.assertEqual(w["fireCount"], 1)
        self.assertEqual(w["state"], "ringing")

        rc, _, _ = self.cli("plan", "--force", now="2026-11-10T07:01:00+08:00")
        self.assertEqual(rc, 0)
        w = self.window("wake")
        self.assertEqual(w["state"], "ringing", "正在响的窗口被打回 pending")
        self.assertEqual(w["fireCount"], 1, "fireCount 被清零")
        self.assertIn("lastFiredAt", w, "丢失 lastFiredAt → 间隔判断失效")

    def test_force_then_due_continues_cadence(self):
        """重建后再响一次：计数应连续（2），而不是从 1 重来。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T07:00:00+08:00")
        self.cli("plan", "--force", now="2026-11-10T07:01:00+08:00")
        rc, out, _ = self.cli("due", now="2026-11-10T07:05:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("第 2 次", out, f"重建后计数没接上：{out!r}")
        self.assertEqual(self.window("wake")["fireCount"], 2)


class TestPruneExpiredOneOff(RtcCase):
    """过期的一次性提醒条目要被 plan 清掉，周期窗口一个都不能动。

    回归自实机自检：routines.json 里还留着几天前的一次性窗口，只增不删。
    """

    def test_expired_oneoff_is_pruned(self):
        r = base_routine()
        r["alarmWindows"].append(
            {
                "id": "once-old-1400-20261114",
                "label": "旧提醒",
                "start": "14:00",
                "end": "14:04",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["知道了"],
                "oneOff": True,
                "validFrom": "2026-11-14",
                "validUntil": "2026-11-14",
            }
        )
        r["alarmWindows"].append(
            {
                "id": "once-today-1500",
                "label": "今天的",
                "start": "15:00",
                "end": "15:04",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["知道了"],
                "oneOff": True,
                "validFrom": "2026-11-18",
                "validUntil": "2026-11-18",
            }
        )
        self.write_routine(r)
        rc, _, err = self.cli("plan", now="2026-11-18T06:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("已清理过期的一次性提醒", err)

        saved = json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))
        ids = [w["id"] for w in saved["alarmWindows"]]
        self.assertNotIn("once-old-1400-20261114", ids, "过期的 oneOff 没被清掉")
        self.assertIn("once-today-1500", ids, "今天的 oneOff 被误删")
        self.assertIn("wake", ids, "周期窗口被误删")

    def test_future_oneoff_untouched(self):
        r = base_routine()
        r["alarmWindows"].append(
            {
                "id": "once-future",
                "label": "以后的",
                "start": "09:00",
                "end": "09:04",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["知道了"],
                "oneOff": True,
                "validFrom": "2026-12-01",
                "validUntil": "2026-12-01",
            }
        )
        self.write_routine(r)
        self.cli("plan", now="2026-11-18T06:00:00+08:00")
        saved = json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))
        self.assertIn("once-future", [w["id"] for w in saved["alarmWindows"]])


class TestBrief(RtcCase):
    """行程简报：模型不跑命令也能知道今天排了什么。

    回归自实机问题：模型只在用户开口时被调用，它看不到今天的时间表，
    于是用户每次都得重讲一遍「我现在要干嘛」。解法是把简报写进 AGENTS.md。
    """

    def agents_md(self) -> Path:
        return self.ws / "AGENTS.md"

    def write_agents(self, extra: str = "用户原文，不能被动。"):
        self.agents_md().write_text(
            "# 入口\n\n" + extra + "\n\n"
            "<!-- RTC:BRIEF:BEGIN 自动生成，勿手改本区块；改时刻表请用 rtc.py -->\n"
            "旧内容\n"
            "<!-- RTC:BRIEF:END -->\n\n## 红线\n- 不建 cron\n",
            encoding="utf-8",
        )

    def test_brief_lists_next_window(self):
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, out, _ = self.cli("brief", now="2026-11-10T06:30:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("今日行程", out)
        self.assertIn("接下来：07:00 起床", out, out)
        self.assertIn("30 分钟", out, "应给出到点还有多久")

    def test_plan_syncs_agents_block(self):
        self.write_routine(base_routine())
        self.write_agents()
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        text = self.agents_md().read_text(encoding="utf-8")
        self.assertIn("今日行程", text, "简报没写进 AGENTS.md")
        self.assertIn("用户原文，不能被动。", text, "区块外的原文被改动了")
        self.assertIn("## 红线", text, "区块后的内容丢了")
        self.assertNotIn("旧内容", text, "旧区块没被替换")

    def test_no_block_leaves_file_untouched(self):
        self.write_routine(base_routine())
        p = self.agents_md()
        p.write_text("# 入口\n没有标记\n", encoding="utf-8")
        rc, _, err = self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.assertEqual(rc, 0, "没有标记不该让 plan 失败")
        self.assertEqual(p.read_text(encoding="utf-8"), "# 入口\n没有标记\n", "无标记时不该改文件")

    def test_ack_refreshes_block(self):
        self.write_routine(base_routine())
        self.write_agents()
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T07:05:00+08:00")
        self.cli("ack", "--window", "wake", "--text", "起了", now="2026-11-10T07:06:00+08:00")
        text = self.agents_md().read_text(encoding="utf-8")
        self.assertIn("起床 已确认", text, "确认后简报没刷新")

    def test_brief_lists_unsettled(self):
        """响过但没确认的必须点名，别让模型以为「没事了」。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T07:05:00+08:00")
        self.cli("due", now="2026-11-10T07:35:00+08:00")  # 过了 end，标 missed
        rc, out, _ = self.cli("brief", now="2026-11-10T08:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("欠着的：", out, out)
        self.assertIn("起床", out, out)
        self.assertIn("已过期", out, out)

    def test_brief_daily_accounting(self):
        """一行账：计划几条、响几次、确认几条、漏几条。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T07:05:00+08:00")
        self.cli("ack", "--window", "wake", "--text", "起了", now="2026-11-10T07:06:00+08:00")
        rc, out, _ = self.cli("brief", now="2026-11-10T08:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("今天的账：计划 1 条 · 响 1 次 · 确认 1 条 · 漏 0 条", out, out)
        self.assertNotIn("欠着的：", out, "已确认不该再列进欠着的")

    def test_brief_warns_one_off_only_timetable(self):
        """表里只剩一次性窗口时，简报第一行就得提醒：明天不会响。"""
        r = base_routine(
            alarmWindows=[
                {
                    "id": "once-2000",
                    "label": "回家",
                    "start": "20:00",
                    "end": "20:04",
                    "intervalMin": 5,
                    "expectFires": 1,
                    "ackHints": ["知道了"],
                    "oneOff": True,
                    "validFrom": "2026-11-10",
                    "validUntil": "2026-11-10",
                }
            ]
        )
        self.write_routine(r)
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, out, _ = self.cli("brief", now="2026-11-10T07:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("时刻表里只有一次性提醒", out, out)

    def test_plan_warns_when_only_one_offs(self):
        """表里只剩一次性提醒时，plan 的 stderr 要说一句，免得「计划成功」被当成「明天还会响」。"""
        self.write_routine(
            base_routine(
                alarmWindows=[
                    {
                        "id": "once-1300",
                        "label": "出门",
                        "start": "13:00",
                        "end": "13:04",
                        "intervalMin": 5,
                        "expectFires": 1,
                        "ackHints": ["知道了"],
                        "oneOff": True,
                        "validFrom": "2026-11-10",
                        "validUntil": "2026-11-10",
                    }
                ]
            )
        )
        rc, _, err = self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("时刻表里只有一次性提醒", err, err)

    def test_status_reports_timetable(self):
        """status 要能一眼看出「今天几个日常窗口」，JSON 与文字都要有。"""
        self.write_routine(
            base_routine(
                alarmWindows=[
                    {
                        "id": "once-1300",
                        "label": "出门",
                        "start": "13:00",
                        "end": "13:04",
                        "intervalMin": 5,
                        "expectFires": 1,
                        "ackHints": ["知道了"],
                        "oneOff": True,
                        "validFrom": "2026-11-10",
                        "validUntil": "2026-11-10",
                    }
                ]
            )
        )
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, out, err = self.cli("status", "--json")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["timetable"], {"total": 1, "recurring": 0, "oneOff": 1}, out)
        rc, out, err = self.cli("status")
        self.assertEqual(rc, 0, err)
        self.assertIn("没有日常窗口", out, out)

    def _write_backup_mark(self, **fields):
        mark = self.ws / "state" / ".backup-last.json"
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text(json.dumps(fields, ensure_ascii=False), encoding="utf-8")

    def test_status_says_never_backed_up(self):
        """没备份过也要明说，不能留白让用户猜。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, out, err = self.cli("status")
        self.assertEqual(rc, 0, err)
        self.assertIn("尚未备份", out, out)
        rc, out, err = self.cli("status", "--json")
        self.assertEqual(rc, 0, err)
        self.assertIsNone(json.loads(out)["backup"], out)

    def test_status_shows_last_backup(self):
        """备份成功一行读完：什么时候、几处、git 推没推、有没有错。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self._write_backup_mark(
            date="2026-11-10", at="2026-11-10T17:51:38+08:00", written=2, git=True, errors=[]
        )
        rc, out, err = self.cli("status")
        self.assertEqual(rc, 0, err)
        self.assertIn("本地 2 处 · git 已推送 · 最近无错误", out, out)
        self.assertIn("11-10 17:51", out, out)
        rc, out, err = self.cli("status", "--json")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)["backup"]
        self.assertEqual(data["at"], "2026-11-10T17:51:38+08:00", out)
        self.assertEqual(data["written"], 2, out)
        self.assertTrue(data["git"], out)
        self.assertEqual(data["errors"], [], out)

    def test_status_explains_weekly_zip_skipped(self):
        """非 zip 日也要说清楚：Git 在走，只是冷备未到期。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self._write_backup_mark(
            date="2026-11-10",
            at="2026-11-10T17:51:38+08:00",
            written=0,
            git=True,
            errors=[],
            zip="skipped",
        )
        rc, out, err = self.cli("status")
        self.assertEqual(rc, 0, err)
        self.assertIn("git 已推送 · zip 未到期", out, out)
        self.assertNotIn("本地 0 处", out, out)

    def test_status_shows_backup_errors(self):
        """部分失败要写清哪一处、为什么，别只说「备份」两个字。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self._write_backup_mark(
            date="2026-11-10",
            at="2026-11-10T17:51:38+08:00",
            written=1,
            git=False,
            errors=["E: 盘不可写"],
        )
        rc, out, err = self.cli("status")
        self.assertEqual(rc, 0, err)
        self.assertIn("本地 1 处 · git 无变化 · 错误 1：E: 盘不可写", out, out)
        rc, out, err = self.cli("status", "--json")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)["backup"]
        self.assertEqual(data["at"], "2026-11-10T17:51:38+08:00", out)
        self.assertEqual(data["written"], 1, out)
        self.assertFalse(data["git"], out)
        self.assertEqual(data["errors"], ["E: 盘不可写"], out)

    def test_manual_backup_records_itself(self):
        """手动 backup 也要记账：15:09 跑完，status 不能还报凌晨那次。

        实机上就是这么被坑的：跑了一次 `rtc.py backup`，zip 写好了，
        status 那行却还停在 00:00，看着像没备份。
        """
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        out_dir = self.ws / "backup-target"
        rc, out, err = self.cli("backup", "--to", str(out_dir))
        self.assertEqual(rc, 0, err)
        self.assertTrue(list(out_dir.glob("RTC-*.zip")), err)
        mark = json.loads((self.ws / "state" / ".backup-last.json").read_text(encoding="utf-8"))
        self.assertEqual(mark["written"], 1, mark)
        self.assertIsNone(mark["git"], mark)
        # 备份记账按时刻表时区（Asia/Shanghai）取“今天”，不再跟宿主机/UTC 日期。
        self.assertEqual(datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat(), mark["date"], mark)
        rc, out, err = self.cli("status")
        self.assertEqual(rc, 0, err)
        self.assertIn("本地 1 处 · git 未跑", out, out)


class TestSimulate(RtcCase):
    """预演：只读地回答「那天会怎样」。

    硬约束只有一条：预演和真跑必须是同一套判定。所以断言方式不是「看起来对」，
    而是把 plan 真跑出来的窗口逐条拿来对比 id / 起止 / expectFires。
    """

    def test_matches_real_plan(self):
        self.write_routine(
            base_routine(
                alarmWindows=[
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
                        "id": "meds-am",
                        "label": "吃药（早）",
                        "start": "08:00",
                        "end": "08:04",
                        "intervalMin": 5,
                        "expectFires": 1,
                        "ackHints": ["吃了"],
                    },
                ]
            )
        )
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        rc, out, err = self.cli("simulate", "--date", "2026-11-17")
        self.assertEqual(rc, 0, err)
        real = {w["id"]: w for w in self.state()["windows"]}
        self.assertEqual(set(real), {"wake", "meds-am"}, out)
        self.assertIn("起床", out)
        self.assertIn("6 次", out)
        self.assertIn("预计响 7 次", out)
        rc, out, err = self.cli("simulate", "--date", "2026-11-17", "--json")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["date"], "2026-11-17")
        self.assertEqual(data["kind"], "workday")
        self.assertEqual(data["totalFires"], 7)
        for w in data["windows"]:
            self.assertEqual(w["start"], real[w["id"]]["start"], w)
            self.assertEqual(w["end"], real[w["id"]]["end"], w)
            self.assertEqual(w["expectFires"], real[w["id"]]["expectFires"], w)

    def test_one_off_only_on_its_day(self):
        self.write_routine(
            base_routine(
                alarmWindows=[
                    {
                        "id": "once-1525",
                        "label": "出门",
                        "start": "15:25",
                        "end": "15:29",
                        "intervalMin": 5,
                        "expectFires": 1,
                        "ackHints": ["知道了"],
                        "oneOff": True,
                        "validFrom": "2026-11-17",
                        "validUntil": "2026-11-17",
                    }
                ]
            )
        )
        rc, out, err = self.cli("simulate", "--date", "2026-11-17")
        self.assertEqual(rc, 0, err)
        self.assertIn("出门", out)
        rc, out, err = self.cli("simulate", "--date", "2026-11-18")
        self.assertEqual(rc, 0, err)
        self.assertIn("不会响", out)
        self.assertIn("不在有效期", out)

    def test_disabled_window_is_listed_as_skipped(self):
        self.write_routine(
            base_routine(
                alarmWindows=[
                    {
                        "id": "meds-pm",
                        "label": "吃药（晚）",
                        "start": "19:00",
                        "end": "19:04",
                        "intervalMin": 5,
                        "expectFires": 1,
                        "ackHints": ["吃了"],
                        "disabled": True,
                    }
                ]
            )
        )
        rc, out, err = self.cli("simulate", "--date", "2026-11-17")
        self.assertEqual(rc, 0, err)
        self.assertIn("已停用", out)

    def test_bad_date_exits_3_without_traceback(self):
        self.write_routine(base_routine())
        rc, out, err = self.cli("simulate", "--date", "2026-13-45")
        self.assertEqual(rc, 3, out + err)
        self.assertIn("日期看不懂", err)
        self.assertNotIn("Traceback", out + err)

    def test_writes_nothing(self):
        """只读是硬约束：跑完 state/ 下不能有任何文件被碰过。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        before = {p.name: p.stat().st_mtime_ns for p in (self.ws / "state").iterdir()}
        rc, out, err = self.cli("simulate", "--date", "2026-11-18")
        self.assertEqual(rc, 0, err)
        after = {p.name: p.stat().st_mtime_ns for p in (self.ws / "state").iterdir()}
        before = {k: v for k, v in before.items() if k not in _CLOCK_STATE_FILES}
        after = {k: v for k, v in after.items() if k not in _CLOCK_STATE_FILES}
        self.assertEqual(before, after, "--simulate 动了 state/")

    def test_works_without_any_state(self):
        """还没跑过 plan 的新工作区也能预演——不该顺手创建 state 目录。"""
        self.write_routine(base_routine())
        state_dir = self.ws / "state"
        shutil.rmtree(state_dir)
        rc, out, err = self.cli("simulate", "--date", "2026-11-17")
        self.assertEqual(rc, 0, err)
        # 只读命令不得建业务账本；state/ 里最多允许时钟层的缓存与健康台账。
        leftover = (
            [p.name for p in state_dir.iterdir() if p.name not in _CLOCK_STATE_FILES]
            if state_dir.exists()
            else []
        )
        self.assertEqual(leftover, [], "simulate 建了业务状态文件")


class TestWeeklyReport(RtcCase):
    """周报：周一早上用 metrics 现成数据回答「上周靠谱吗」。

    这里直接往 metrics.db 里灌固定的一周数据——周报读的是库，不是现场状态，
    所以用真实表结构造数据比连跑七天 plan 更接近它实际面对的输入。
    """

    def seed(self, days: list[str], per_day: list[str], acked_every: int = 0, missed_every: int = 0):
        import rtc_db as state_db

        state_db.prepare_write(self.ws).close()
        con = sqlite3.connect(self.ws / "state" / "rtc.db")
        n = 0
        for day in days:
            for wid, label in per_day:
                acked = f"{day}T08:00:00+08:00" if acked_every and n % acked_every == 0 else None
                missed = "user_ack_timeout" if missed_every and n % missed_every == 0 else None
                con.execute(
                    "INSERT INTO metrics_daily VALUES (?,?,?,?,?,?,?)",
                    (day, wid, label, 6, 6, acked, missed),
                )
                con.execute(
                    "INSERT INTO metrics_schedule (date, window, label, start, end, expect, one_off)"
                    " VALUES (?,?,?,?,?,?,0)",
                    (day, wid, label, f"{day}T07:00:00+08:00", f"{day}T07:25:00+08:00", 6),
                )
                n += 1
        con.commit()
        con.close()

    def test_monday_plan_prints_weekly(self):
        self.write_routine(base_routine())
        labels = [
            ("wake", "起床"),
            ("meds-am", "吃药（早）"),
            ("meds-pm", "吃药（晚）"),
            ("brief-morning", "早报"),
            ("brief-follow", "跟进"),
            ("brief-night", "晚总结"),
        ]
        self.seed(
            [f"2026-11-{d:02d}" for d in range(9, 16)],
            labels,
            acked_every=0,
            missed_every=9,
        )
        # 再单独给 9 条确认，凑出 9/42 的确认率
        con = sqlite3.connect(self.ws / "state" / "rtc.db")
        for i in range(9):
            day = f"2026-11-{9 + i % 7:02d}"
            wid = labels[i % 3][0]
            con.execute(
                "UPDATE metrics_daily SET acked_at=? WHERE date=? AND window=?",
                (f"{day}T08:00:00+08:00", day, wid),
            )
        con.commit()
        con.close()
        rc, out, err = self.cli("plan", now="2026-11-16T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("📊 上周（11-09 ~ 11-15）", out)
        self.assertIn("提醒 42 次 · 确认 9 次（21%）· 漏响", out)
        self.assertIn("最常漏：", out)

    def test_only_monday(self):
        self.write_routine(base_routine())
        labels = [("wake", "起床")]
        self.seed(["2026-11-09", "2026-11-10", "2026-11-11"], labels)
        rc, out, err = self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("📊", out)
        self.assertNotIn("上周", out)

    def test_weekly_once_a_week(self):
        self.write_routine(base_routine())
        labels = [("wake", "起床")]
        self.seed([f"2026-11-{d:02d}" for d in range(9, 16)], labels)
        rc, out, err = self.cli("plan", now="2026-11-16T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("📊", out)
        rc, out2, err = self.cli("plan", now="2026-11-16T07:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("📊", out2, out2)

    def test_too_few_records(self):
        self.write_routine(base_routine())
        self.seed(["2026-11-09", "2026-11-10"], [("wake", "起床")])
        rc, out, err = self.cli("plan", now="2026-11-16T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("上周记录太少", out)
        self.assertNotIn("确认率", out)
        self.assertNotIn("0%", out)

    def test_no_records_does_not_crash(self):
        """新工作区：plan 会先建出空的 metrics.db，周报只能走「没数据」分支。"""
        self.write_routine(base_routine())
        rc, out, err = self.cli("plan", now="2026-11-16T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("上周记录太少", out)
        self.assertIn("先看这周", out)
        self.assertNotIn("Traceback", out + err)


class TestPause(RtcCase):
    """休假模式：一句话停、一句话恢复，恢复时说清「跳过多少」。"""

    def test_pause_empties_today_and_stays_quiet(self):
        self.write_routine(base_routine())
        # 先让心跳存在，否则 plan 会额外打一条「调度器可能没跑过」的提醒，
        # 那行是真心跳告警，不是暂停造成的噪音
        (self.ws / "state" / "heartbeat.json").write_text(
            json.dumps({"at": "2026-11-17T08:55:00+08:00"}), encoding="utf-8"
        )
        rc, out, err = self.cli("pause", "--days", "3", now="2026-11-17T08:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.state()["windows"], [], "暂停当天就必须收掉窗口")
        rc, out, err = self.cli("plan", "--force", now="2026-11-17T09:00:00+08:00")
        self.assertEqual(rc, 0, "暂停期 plan 不能因为「没有窗口」报错")
        self.assertEqual(out.strip(), "", "暂停期 plan 一个字都不该输出")
        self.assertEqual(self.state()["windows"], [])

    def test_due_silent_while_paused(self):
        self.write_routine(base_routine())
        self.cli("pause", "--days", "3", now="2026-11-17T08:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-18T07:05:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "", out)

    def test_auto_resume_on_until_day(self):
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.cli("pause", "--days", "2", now="2026-11-17T08:00:00+08:00")
        rc, out, err = self.cli("plan", now="2026-11-19T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.state()["windows"]), 1, "until 当天应自动恢复")
        self.assertIn("暂停了 2 天", out, out)
        self.assertFalse((self.ws / "state" / "paused.json").exists())

    def test_resume_restores_windows_and_reports(self):
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.cli("pause", "--days", "2", now="2026-11-17T08:00:00+08:00")
        rc, out, err = self.cli("resume", now="2026-11-18T20:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("暂停了 2 天", out, out)
        self.assertIn("跳过 1 次提醒", out, out)
        self.assertFalse((self.ws / "state" / "paused.json").exists())
        rc, out, err = self.cli("plan", "--force", now="2026-11-18T21:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.state()["windows"]), 1)
        rc, out, err = self.cli("status")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("已暂停", out)

    def test_seal_untouched(self):
        """暂停是临时静音，不是手改时刻表——印章摘要必须不变。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        seal = self.ws / "state" / "routine-seal.json"
        before = seal.read_text(encoding="utf-8")
        self.cli("pause", "--days", "2", now="2026-11-17T08:00:00+08:00")
        self.cli("resume", now="2026-11-17T09:00:00+08:00")
        self.assertEqual(before, seal.read_text(encoding="utf-8"), "暂停动了印章")

    def test_corrupt_marker_treated_as_no_pause(self):
        self.write_routine(base_routine())
        (self.ws / "state" / "paused.json").write_text("{ 不是 json", encoding="utf-8")
        rc, out, err = self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.state()["windows"]), 1, "标记坏了也要照常响")
        self.assertIn("当作没暂停", err)
        self.assertNotIn("Traceback", err)

    def test_status_reports_pause(self):
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.cli("pause", "--days", "3", now="2026-11-17T08:00:00+08:00")
        rc, out, err = self.cli("status")
        self.assertEqual(rc, 0, err)
        self.assertIn("已暂停至 2026-11-20", out)
        rc, out, err = self.cli("status", "--json")
        data = json.loads(out)
        self.assertEqual(data["paused"]["until"], "2026-11-20")


class TestTasksSnapshot(RtcCase):
    """任务导出视图 state/export/tasks.md 的底稿（#384：导出视图在只读缓存目录）。"""

    def export_md(self):
        return self.ws / "state" / "export" / "tasks.md"

    def add_task(self, text: str):
        p = self.export_md()
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(text + "\n")

    def snapshots(self):
        return sorted((self.ws / "state" / "backups").glob("tasks.*.md"))

    def test_three_edits_three_snapshots(self):
        self.add_task("- [ ] 第一条")
        for i in range(3):
            rc, out, err = self.cli("touch-tasks")
            self.assertEqual(rc, 0, err)
            self.assertIn("已留底稿", out)
            if i < 2:
                self.add_task(f"- [ ] 第{i + 2}条")
        self.assertEqual(len(self.snapshots()), 3, [p.name for p in self.snapshots()])

    def test_same_content_writes_nothing(self):
        self.add_task("- [ ] 只有这一条")
        self.cli("touch-tasks")
        before = len(self.snapshots())
        rc, out, err = self.cli("touch-tasks")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.snapshots()), before, "内容没变还写新底稿")
        self.assertIn("一样", out)

    def test_restore_after_truncation(self):
        self.write_routine(base_routine())
        self.add_task("- [ ] 交周报（截止 11-20）")
        self.add_task("- [ ] 买药")
        self.cli("touch-tasks")
        (self.export_md()).write_text("", encoding="utf-8")
        latest = self.snapshots()[-1]
        (self.export_md()).write_text(latest.read_text(encoding="utf-8"), encoding="utf-8")
        self.assertIn("交周报", self.export_md().read_text(encoding="utf-8"))
        rc, out, err = self.cli("status")
        self.assertEqual(rc, 0, err)

    def test_keep_limit_prunes_oldest(self):
        (self.ws / "rules" / "backup.json").write_text(
            json.dumps({"targets": [], "keep": 2}), encoding="utf-8"
        )
        self.add_task("- [ ] a")
        self.cli("touch-tasks")
        for t in ("b", "c"):
            self.add_task(f"- [ ] {t}")
            self.cli("touch-tasks")
            import time as _t

            _t.sleep(1.1)  # 时间戳按秒，隔开一秒才能产生不同文件名
        self.assertEqual(len(self.snapshots()), 2, [p.name for p in self.snapshots()])
        self.assertIn("c", self.snapshots()[-1].read_text(encoding="utf-8"))

    def test_snapshots_go_into_zip(self):
        target = Path(tempfile.mkdtemp(prefix="rtc-taskzip-"))
        try:
            self.write_routine(base_routine())
            (self.ws / "rules" / "backup.json").write_text(
                json.dumps({"targets": [str(target)], "keep": 5}), encoding="utf-8"
            )
            self.add_task("- [ ] 会被打包")
            self.cli("touch-tasks")
            rc, out, err = self.cli("backup")
            self.assertEqual(rc, 0, err)
            zips = list(target.glob("RTC-*.zip"))
            self.assertTrue(zips, err)
            import zipfile

            with zipfile.ZipFile(zips[0]) as z:
                names = z.namelist()
            self.assertTrue(any(n.startswith("state/backups/tasks.") for n in names), names)
        finally:
            shutil.rmtree(target, ignore_errors=True)


class TestTasksPrep(RtcCase):
    """每日固定模板落成当天实例；DB 为真相，tasks.md 为导出视图，幂等、只补当天。"""

    def db_rows(self) -> list[dict]:
        con = sqlite3.connect(self.ws / "state" / "tasks.db")
        con.row_factory = sqlite3.Row
        rows = [dict(r) for r in con.execute("SELECT * FROM tasks ORDER BY id")]
        con.close()
        return rows

    def add_daily(self, slug: str, title: str) -> None:
        rc, out, err = self.cli("tasks", "add", "--id", f"td-daily-{slug}", "--title", title, "--daily")
        self.assertEqual(rc, 0, err)

    def test_materializes_today_instance_and_keeps_template(self):
        self.add_daily("meds", "吃药")
        self.add_daily("review", "复盘")
        rc, out, err = self.cli("tasks-prep", "--date", "2026-12-05")
        self.assertEqual(rc, 0, err)
        ids = {r["id"] for r in self.db_rows()}
        self.assertIn("td-20261205-daily-meds", ids)
        self.assertIn("td-20261205-daily-review", ids)
        self.assertIn("td-daily-meds", ids, "模板被误删")
        md = (self.ws / "state" / "export" / "tasks.md").read_text(encoding="utf-8")
        self.assertIn("- [ ] td-20261205-daily-meds 吃药", md)

    def test_same_day_twice_is_idempotent(self):
        self.add_daily("meds", "吃药")
        for _ in range(2):
            rc, out, err = self.cli("tasks-prep", "--date", "2026-12-05")
            self.assertEqual(rc, 0, err)
        rows = [r for r in self.db_rows() if r["id"] == "td-20261205-daily-meds"]
        self.assertEqual(len(rows), 1)

    def test_next_day_gets_new_instance(self):
        self.add_daily("meds", "吃药")
        self.cli("tasks-prep", "--date", "2026-12-05")
        self.cli("tasks-prep", "--date", "2026-12-06")
        ids = {r["id"] for r in self.db_rows()}
        self.assertIn("td-20261205-daily-meds", ids)
        self.assertIn("td-20261206-daily-meds", ids)

    def test_skipped_template_is_not_materialized(self):
        self.add_daily("meds", "吃药")
        rc, out, err = self.cli("tasks", "edit", "td-daily-meds", "--status", "skipped")
        self.assertEqual(rc, 0, err)
        rc, out, err = self.cli("tasks-prep", "--date", "2026-12-05")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("td-20261205-daily-meds", {r["id"] for r in self.db_rows()})

    def test_archived_same_day_not_recreated(self):
        self.add_daily("meds", "吃药")
        self.cli("tasks-prep", "--date", "2026-12-05")
        self.cli("tasks", "done", "td-20261205-daily-meds")
        self.cli("tasks-prep", "--date", "2026-12-05")
        rows = [r for r in self.db_rows() if r["id"] == "td-20261205-daily-meds"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "done")

    def test_invalid_date_exits_3_without_traceback(self):
        self.add_daily("meds", "吃药")
        rc, out, err = self.cli("tasks-prep", "--date", "2026-13-45")
        self.assertEqual(rc, 3, out + err)
        self.assertIn("日期看不懂", err)
        self.assertNotIn("Traceback", out + err)

    @unittest.skipUnless(HAVE_JSONSCHEMA, "本解释器没有 jsonschema")
    def test_contract_accepts_daily_template_id(self):
        import jsonschema

        schema = json.loads((REPO / "contract" / "task.schema.json").read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(
            schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
        )
        doc = {
            "version": 1,
            "updatedAt": "2026-12-05T00:00:00+08:00",
            "sections": [
                {
                    "id": "recurring",
                    "title": "每天固定",
                    "tasks": [
                        {"id": "td-daily-meds", "title": "吃药", "state": "open"},
                        {"id": "td-20261205-daily-meds", "title": "吃药", "state": "open"},
                    ],
                }
            ],
        }
        self.assertEqual(list(validator.iter_errors(doc)), [])


class TestDeliveryReceipt(RtcCase):
    """投递回执：脚本看不见「你收到没有」，只能靠这一行账。"""

    def record(self, *args):
        return self.cli("delivery-record", *args)

    def test_records_and_summarises_a_day(self):
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        rc, out, err = self.record(
            "--window",
            "wake",
            "--target",
            "weixin",
            "--result",
            "ok",
            "--at",
            "2026-11-17T07:00:00+08:00",
        )
        self.assertEqual(rc, 0, err)
        rc, out, err = self.record(
            "--window",
            "wake",
            "--target",
            "weixin",
            "--result",
            "fail",
            "--error",
            "iLink session not ready ret=-2",
            "--at",
            "2026-11-17T07:05:00+08:00",
        )
        self.assertEqual(rc, 0, err)
        rc, out, err = self.cli("delivery", "--date", "2026-11-17")
        self.assertEqual(rc, 0, err)
        self.assertIn("投递 2 条：成功 1 · 失败 1", out)
        self.assertIn("iLink session not ready", out)
        rc, out, err = self.cli("delivery", "--date", "2026-11-17", "--json")
        data = json.loads(out)
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["failed"], 1)
        self.assertEqual(data["failures"][0]["window"], "wake")

    def test_no_log_says_so_instead_of_zero(self):
        rc, out, err = self.cli("delivery")
        self.assertEqual(rc, 4, "没回执要明确退出码，不能假装 0 条都成功")
        self.assertIn("还没有投递回执", err)

    def test_status_shows_failure(self):
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.record(
            "--target", "weixin", "--result", "fail", "--error", "boom", "--at", "2026-11-17T09:00:00+08:00"
        )
        rc, out, err = self.cli("status")
        self.assertEqual(rc, 0, err)
        self.assertIn("投递  1 条 · 成功 0 · 失败 1", out)
        self.assertIn("boom", out)

    def test_bad_result_rejected(self):
        rc, out, err = self.cli("delivery-record", "--target", "weixin", "--result", "maybe")
        self.assertEqual(rc, 3, out + err)
        self.assertIn("ok / fail", err)

    def test_broken_line_does_not_break_the_rest(self):
        path = db_events_file(self.ws, "delivery_receipts")
        path.write_text(
            '{"at":"2026-11-17T07:00:00+08:00","window":"wake","target":"x","result":"ok"}\n'
            "不是 json 的一行\n"
            '{"at":"2026-11-17T08:00:00+08:00","window":"wake","target":"x","result":"fail"}\n',
            encoding="utf-8",
        )
        rc, out, err = self.cli("delivery", "--date", "2026-11-17")
        self.assertEqual(rc, 0, err)
        self.assertIn("投递 2 条", out)


class TestDigestWindow(RtcCase):
    """摘要窗口：文案由代码在到点那一刻用本地数据算，模型零参与。"""

    def digest_routine(self):
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "wake",
                "label": "起床",
                "start": "07:00",
                "end": "07:04",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["起了"],
            },
            {
                "id": "morning",
                "label": "早报",
                "start": "09:00",
                "end": "09:04",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["知道了"],
            },
            {
                "id": "noon",
                "label": "午间提醒",
                "start": "12:00",
                "end": "12:04",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["知道了"],
            },
            {
                "id": "follow",
                "label": "助理跟进",
                "start": "15:00",
                "end": "15:04",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["知道了"],
                "format": "follow",
            },
            {
                "id": "evening",
                "label": "助理总结",
                "start": "19:00",
                "end": "19:04",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["知道了"],
                "format": "summary",
            },
        ]
        return r

    def seed_day(self):
        """一天 5 个窗口：3 确认 / 1 漏响 / 1 未到（未到的是正在响的这一条）。

        15:00 的跟进在这里就响一次并确认——同一天再跑一次 due 不会再命中。
        """
        self.write_routine(self.digest_routine())
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.cli("due", now="2026-11-17T07:00:00+08:00")
        self.cli("ack", "--window", "wake", now="2026-11-17T07:01:00+08:00")
        self.cli("due", now="2026-11-17T09:00:00+08:00")
        self.cli("ack", "--window", "morning", now="2026-11-17T09:01:00+08:00")
        # 12:10 才跑：午间那条已过期未确认 → 判 missed
        self.cli("due", now="2026-11-17T12:10:00+08:00")
        follow = self.cli("due", now="2026-11-17T15:00:00+08:00")
        self.cli("ack", "--window", "follow", now="2026-11-17T15:01:00+08:00")
        return follow

    def test_follow_format_first_line(self):
        rc, out, err = self.seed_day()
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.splitlines()[0], "🔔 助理跟进 — 2026-11-17 15:00")
        self.assertIn("📋 今日待办：", out)
        self.assertIn("📈 进展：", out)
        self.assertIn("🙋 需要做什么：", out)

    def test_summary_selfcheck_numbers(self):
        self.seed_day()
        rc, out, err = self.cli("due", now="2026-11-17T19:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.splitlines()[0], "🌙 助理总结 — 2026-11-17")
        self.assertIn("今日闹钟：5 个窗口，响 4 次，确认 3 / 漏 1 / 未到 1", out)
        self.assertIn("📅 明日预告：", out)
        self.assertIn("12:00 午间提醒", out)  # 漏的那条要出现在「未完成」
        self.assertIn("（未响过）", out, "零触发要说不响过，别把 window_expired 丢给用户")
        self.assertNotIn("window_expired", out, "内部原因码不该出现在给人看的文案里")

    def test_label_with_its_own_icon_is_not_doubled(self):
        r = self.digest_routine()
        r["alarmWindows"][4]["label"] = "🌙晚总结"  # 实机里的写法
        self.write_routine(r)
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-17T19:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.splitlines()[0], "🌙 晚总结 — 2026-11-17")

    def test_tasks_today_feeds_the_digest(self):
        # 任务真相在 state/tasks.db；tasks.md 只是导出视图。
        self.cli("tasks", "add", "--title", "交周报", "--due", "2026-11-17")
        self.cli("tasks", "add", "--title", "换灯泡")  # 无日期 → 待安排，不进 Today
        rc, out, err = self.seed_day()
        self.assertEqual(rc, 0, err)
        self.assertIn("- 交周报", out)
        self.assertNotIn("换灯泡", out, "只列 Today，不该把待安排混进来")

    def test_digest_failure_degrades_to_plain_reminder(self):
        # 任务库读不动（目录占位）→ 摘要退化为空素材，照常响，不抛 Traceback。
        (self.ws / "state" / "tasks.db").mkdir()
        self.write_routine(self.digest_routine())
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-17T19:00:00+08:00")
        self.assertEqual(rc, 0, "摘要算不出也必须照常响")
        self.assertNotIn("Traceback", out + err)

    def test_same_data_same_text(self):
        self.seed_day()
        first = self.cli("due", now="2026-11-17T19:00:00+08:00")[1]
        self.setUp()
        self.seed_day()
        second = self.cli("due", now="2026-11-17T19:00:00+08:00")[1]
        self.assertEqual(first, second, "同一份数据必须算出同一段文字")


class TestHistoryDB(RtcCase):
    """#9 Phase 1：state/history.db 是执行历史的唯一真相源。

    快照（schedule_snapshots 表）继续生成，但它只是一份历史视图；
    删掉整个目录，历史照样查得到——这条是 issue #9 §4 的验收条款 1。
    """

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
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
                "id": "pack",
                "label": "清点",
                "start": "20:00",
                "end": "20:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "checklist": ["电饭煲", "电脑"],
            },
        ]
        self.write_routine(r)

    def q(self, sql: str, params: tuple = ()) -> list[tuple]:
        con = sqlite3.connect(self.ws / "state" / "history.db")
        try:
            return con.execute(sql, params).fetchall()
        finally:
            con.close()

    def test_plan_creates_windows_daily_and_checklist(self):
        rc, _, err = self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        rows = self.q("SELECT window_id FROM windows ORDER BY window_id")
        self.assertEqual([r[0] for r in rows], ["pack", "wake"])
        daily = self.q("SELECT date, window_id, expect, state FROM daily ORDER BY window_id")
        self.assertEqual([(d, w) for d, w, *_ in daily], [("2026-11-17", "pack"), ("2026-11-17", "wake")])
        items = self.q("SELECT item_label, ordinal, checked_at FROM checklist ORDER BY ordinal")
        self.assertEqual([(label, ordinal) for label, ordinal, _ in items], [("电饭煲", 1), ("电脑", 2)])

    def test_history_still_answers_after_schedule_dir_is_deleted(self):
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.cli("due", now="2026-11-17T07:00:00+08:00")
        rc, _, err = self.cli("ack", now="2026-11-17T07:01:00+08:00")
        self.assertEqual(rc, 0, err)
        shutil.rmtree(self.ws / "state" / "schedule", ignore_errors=True)
        rc, out, err = self.cli("history", "2026-11-17")
        self.assertEqual(rc, 0, err)
        self.assertIn("已确认", out, out)

    def test_ack_writes_daily_state_and_event(self):
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.cli("due", now="2026-11-17T07:00:00+08:00")
        self.cli("ack", "--text", "起了", now="2026-11-17T07:01:00+08:00")
        state = self.q("SELECT state, fired, acked_at FROM daily WHERE window_id='wake'")[0]
        self.assertEqual(state[0], "acked")
        self.assertEqual(state[1], 1)
        self.assertIsNotNone(state[2])
        kinds = [r[0] for r in self.q("SELECT kind FROM events ORDER BY id")]
        self.assertEqual(kinds, ["plan", "ack"])

    def test_check_writes_checklist_state_and_event(self):
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        rc, _, err = self.cli("check", "--window", "pack", "--item", "电饭煲")
        self.assertEqual(rc, 0, err)
        checked = self.q("SELECT checked_at FROM checklist WHERE window_id='pack' AND item_label='电饭煲'")[
            0
        ][0]
        self.assertEqual(checked, "2026-11-17")
        ev = self.q("SELECT window_id, item_id, kind FROM events WHERE kind='check'")[0]
        self.assertEqual(ev[0], "pack")
        self.assertEqual(ev[2], "check")

    def test_postpone_writes_event(self):
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        rc, _, err = self.cli("postpone", "--window", "wake", "--days", "1", now="2026-11-17T07:10:00+08:00")
        self.assertEqual(rc, 0, err)
        ev = self.q("SELECT window_id, kind FROM events WHERE kind='postpone'")
        self.assertEqual(ev[0], ("wake", "postpone"))

    def test_cancel_and_disable_write_events(self):
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.cli("cancel", "--window", "wake", now="2026-11-17T07:10:00+08:00")
        kinds = [r[0] for r in self.q("SELECT kind FROM events ORDER BY id")]
        self.assertIn("cancel", kinds)

    def test_stats_and_range(self):
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.cli("due", now="2026-11-17T07:00:00+08:00")
        self.cli("ack", now="2026-11-17T07:01:00+08:00")
        rc, out, err = self.cli("stats", "--json")
        self.assertEqual(rc, 0, err)
        rows = json.loads(out)
        self.assertEqual({r["grp"] for r in rows}, {"wake", "pack"})
        self.assertTrue(any(r["acked"] == 1 for r in rows), out)
        rc, out, err = self.cli("history", "--range", "2026-11-17..2026-11-17")
        self.assertEqual(rc, 0, err)
        self.assertIn("2026-11-17", out)

    def test_backfill_pulls_old_snapshots_into_db(self):
        db_write_snapshot(
            self.ws,
            {
                "date": "2026-11-16",
                "planKind": "workday",
                "results": {"wake": {"state": "acked", "fires": 2, "ackedAt": "2026-11-16T07:01:00+08:00"}},
                "windows": [
                    {
                        "id": "wake",
                        "label": "起床",
                        "start": "2026-11-16T07:00:00+08:00",
                        "end": "2026-11-16T07:25:00+08:00",
                        "intervalMin": 5,
                        "expectFires": 6,
                    }
                ],
            },
        )
        rc, _, err = self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        days = [r[0] for r in self.q("SELECT DISTINCT date FROM daily ORDER BY date")]
        self.assertIn("2026-11-16", days)
        rc, out, _ = self.cli("history", "2026-11-16")
        self.assertEqual(rc, 0, out)
        self.assertIn("已确认", out)


class TestQueryFilters(RtcCase):
    """FR-2.3：history / schedule / stats 的 --q 关键词与 --kind 类型筛选。"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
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
                "id": "milk",
                "label": "买牛奶",
                "start": "20:00",
                "end": "20:15",
                "intervalMin": 5,
                "expectFires": 1,
                "oneOff": True,
                "ackHints": ["好了"],
            },
        ]
        self.write_routine(r)
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.cli("due", now="2026-11-17T07:00:00+08:00")
        self.cli("ack", "--text", "起了", now="2026-11-17T07:01:00+08:00")

    # ---- history

    def test_history_q_hit_filters_results(self):
        rc, out, err = self.cli("history", "2026-11-17", "--q", "起床")
        self.assertEqual(rc, 0, err)
        self.assertIn("起床", out)
        self.assertNotIn("买牛奶", out)

    def test_history_q_miss_is_empty_ok(self):
        rc, out, err = self.cli("history", "2026-11-17", "--q", "不存在的词")
        self.assertEqual(rc, 0)
        self.assertNotIn("错误", err)
        self.assertEqual(out.strip(), "2026-11-17 的执行结果（0 项）：")
        rc, out, err = self.cli("history", "2026-11-17", "--q", "不存在的词", "--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out), {"date": "2026-11-17", "results": {}})

    def test_history_kind_invalid_rejects_without_crash(self):
        rc, _, err = self.cli("history", "2026-11-17", "--kind", "bogus")
        self.assertEqual(rc, 4)
        self.assertIn("fixed/oneoff/appointment", err)
        self.assertNotIn("Traceback", err)

    def test_history_and_semantics(self):
        rc, out, _ = self.cli("history", "2026-11-17", "--q", "起床", "--kind", "fixed", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(list(json.loads(out)["results"]), ["wake"])
        rc, out, _ = self.cli("history", "2026-11-17", "--q", "起床", "--kind", "oneoff", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["results"], {})

    def test_history_json_entry_shape_unchanged(self):
        rc, out, err = self.cli("history", "2026-11-17", "--json")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(set(data), {"date", "results"})
        entry = data["results"]["wake"]
        self.assertEqual(set(entry), {"state", "fires", "ackedAt", "missedReason", "label"})

    # ---- stats

    def test_stats_q_and_kind(self):
        rc, out, err = self.cli("stats", "--q", "起床", "--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual({r["grp"] for r in json.loads(out)}, {"wake"})
        rc, out, _ = self.cli("stats", "--kind", "fixed", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual({r["grp"] for r in json.loads(out)}, {"wake"})
        rc, out, _ = self.cli("stats", "--kind", "oneoff", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual({r["grp"] for r in json.loads(out)}, {"milk"})

    def test_stats_miss_is_empty_array_ok(self):
        rc, out, err = self.cli("stats", "--q", "zzz", "--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out), [])
        self.assertNotIn("错误", err)

    def test_stats_like_wildcards_are_literal(self):
        for q in ("%", "_"):
            rc, out, err = self.cli("stats", "--q", q, "--json")
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out), [], f"查询 {q!r} 不应被当成通配符")

    def test_history_filter_does_not_resurrect_snapshot_only_result(self):
        snap = db_snapshot(self.ws, "2026-11-17") or {}
        snap["windows"].append({"id": "ghost", "label": "幽灵"})
        snap["results"]["ghost"] = {
            "state": "acked",
            "fires": 1,
            "ackedAt": "2026-11-17T07:10:00+08:00",
            "missedReason": None,
            "label": "幽灵",
        }
        db_write_snapshot(self.ws, snap)

        rc, out, err = self.cli("history", "2026-11-17", "--q", "幽灵", "--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out), {"date": "2026-11-17", "results": {}})

    def test_stats_kind_invalid(self):
        rc, _, err = self.cli("stats", "--kind", "nope")
        self.assertEqual(rc, 4)
        self.assertIn("fixed/oneoff/appointment", err)

    # ---- schedule

    def test_schedule_q_hit(self):
        rc, out, err = self.cli("schedule", "2026-11-17", "--q", "起床")
        self.assertEqual(rc, 0, err)
        self.assertIn("起床", out)
        self.assertNotIn("买牛奶", out)

    def test_schedule_kind_filters_windows(self):
        rc, out, _ = self.cli("schedule", "2026-11-17", "--kind", "oneoff")
        self.assertEqual(rc, 0)
        self.assertIn("买牛奶", out)
        self.assertNotIn("起床", out)
        rc, out, _ = self.cli("schedule", "2026-11-17", "--kind", "fixed")
        self.assertEqual(rc, 0)
        self.assertIn("起床", out)
        self.assertNotIn("买牛奶", out)

    def test_schedule_kind_invalid(self):
        rc, _, err = self.cli("schedule", "2026-11-17", "--kind", "nope")
        self.assertEqual(rc, 4)
        self.assertIn("fixed/oneoff/appointment", err)

    def test_schedule_json_window_shape_unchanged(self):
        rc, out, err = self.cli("schedule", "2026-11-17", "--kind", "oneoff", "--json")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(
            set(data["windows"][0]),
            {
                "id",
                "label",
                "type",
                "review",
                "start",
                "end",
                "intervalMin",
                "expectFires",
                "oneOff",
                "dueDate",
                "ackHint",
                "format",
                "validFrom",
                "validUntil",
            },
        )

    def test_no_filter_keeps_full_output(self):
        rc, out, err = self.cli("stats", "--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual({r["grp"] for r in json.loads(out)}, {"wake", "milk"})


class TestStableIds(RtcCase):
    """#12 Phase 2：清单项有跨日不变的稳定 id，序号只用于显示。"""

    def pack_routine(self, items) -> dict:
        r = base_routine()
        r["id"] = "main"
        r["alarmWindows"] = [
            {
                "id": "pack",
                "label": "清点并带走",
                "start": "20:00",
                "end": "20:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "checklist": items,
            }
        ]
        return r

    def ids(self) -> list[str]:
        return [it["id"] for it in self.state()["windows"][0]["checklist"]]

    def test_items_get_stable_ids(self):
        self.write_routine(self.pack_routine(["电饭煲", "电脑"]))
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        day1 = self.ids()
        self.assertEqual(day1, [rtc._item_id("电饭煲"), rtc._item_id("电脑")])
        self.cli("plan", now="2026-11-18T06:00:00+08:00")
        self.assertEqual(self.ids(), day1, "同一份清单第二天必须还是同一批 id")

    def test_explicit_id_survives_relabel(self):
        self.write_routine(self.pack_routine([{"id": "rice-cooker", "label": "电饭煲"}]))
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.assertEqual(self.ids(), ["rice-cooker"])
        self.write_routine(self.pack_routine([{"id": "rice-cooker", "label": "电饭锅（新的）"}]))
        self.cli("plan", "--force", now="2026-11-17T06:05:00+08:00")
        self.assertEqual(self.ids(), ["rice-cooker"], "改了文案，id 不能变")

    def test_check_by_index_maps_to_stable_id(self):
        self.write_routine(self.pack_routine(["电饭煲", "电脑", "被子枕头"]))
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        rc, _, err = self.cli("check", "--window", "pack", "--item", "2", now="2026-11-17T20:05:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.state()["windows"][0]["checked"], [rtc._item_id("电脑")])

    def test_removed_item_is_orphaned_not_silently_dropped(self):
        self.write_routine(self.pack_routine(["电饭煲", "电脑"]))
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.cli("check", "--window", "pack", "--item", "电饭煲", now="2026-11-17T20:05:00+08:00")
        self.write_routine(self.pack_routine(["电脑"]))
        rc, _, err = self.cli("plan", now="2026-11-18T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.state()["windows"][0]["checked"], [])
        con = sqlite3.connect(self.ws / "state" / "history.db")
        try:
            rows = con.execute("SELECT kind, item_id FROM events WHERE kind='orphaned'").fetchall()
        finally:
            con.close()
        self.assertEqual(rows, [("orphaned", rtc._item_id("电饭煲"))])

    def test_routine_id_is_recorded(self):
        self.write_routine(self.pack_routine(["电饭煲"]))
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        con = sqlite3.connect(self.ws / "state" / "history.db")
        try:
            rows = con.execute("SELECT DISTINCT routine_id FROM windows").fetchall()
        finally:
            con.close()
        self.assertEqual(rows, [("main",)])


class TestScheduleTypes(RtcCase):
    """#9 §10：类型显式化 + 倒计时「最后一天 → 次日复盘 → 永停」。"""

    def countdown(self, **over) -> dict:
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "event",
                "label": "限时活动",
                "start": "20:00",
                "end": "20:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "validFrom": "2026-01-01",
                "dueDate": "2026-01-15",
                **over,
            }
        ]
        return r

    def test_three_types_are_explicit(self):
        r = base_routine()
        r["alarmWindows"] = [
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
                "id": "once",
                "label": "一次性",
                "start": "09:00",
                "end": "09:04",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-11-17",
                "validUntil": "2026-11-17",
            },
            {
                "id": "appt",
                "label": "预约",
                "start": "10:00",
                "end": "10:04",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-11-17",
                "validUntil": "2026-11-17",
                "dueDate": "2026-11-17",
            },
        ]
        self.write_routine(r)
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        types = {w["id"]: w["type"] for w in self.state()["windows"]}
        self.assertEqual(types, {"wake": "fixed", "once": "oneoff", "appt": "appointment"})

    def test_last_day_then_review_then_gone(self):
        self.write_routine(self.countdown())
        self.cli("plan", now="2026-01-15T06:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-01-15T20:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("最后一天", out)
        self.cli("plan", now="2026-01-16T06:00:00+08:00")
        w = self.state()["windows"][0]
        self.assertTrue(w["review"], "截止日次日是复盘日")
        self.assertIn("复盘", w["label"])
        rc, out, _ = self.cli("due", now="2026-01-16T20:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("复盘", out)
        self.cli("plan", now="2026-01-17T06:00:00+08:00")
        self.assertEqual(self.state().get("windows"), [], "复盘日之后永不重生")

    def test_cancelled_countdown_has_no_review(self):
        self.write_routine(self.countdown())
        self.cli("plan", now="2026-01-14T06:00:00+08:00")
        rc, _, err = self.cli("cancel", "--window", "event", now="2026-01-14T08:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.cli("plan", now="2026-01-16T06:00:00+08:00")
        self.assertEqual(self.state().get("windows"), [], "取消了就整段停，复盘日也不响")


class TestOneOffNoRegen(RtcCase):
    """#12 Phase 4：一次性只活在指定那一天，跨天不重生（I1 / I3）。"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "thermos",
                "label": "洗保温杯",
                "start": "20:00",
                "end": "20:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-11-17",
                "validUntil": "2026-11-17",
            }
        ]
        self.write_routine(r)

    def test_fires_on_its_day(self):
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-11-17T20:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("洗保温杯", out)

    def test_unacked_does_not_regenerate_next_day(self):
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.cli("due", now="2026-11-17T20:00:00+08:00")  # 响了，但没确认
        self.cli("plan", now="2026-11-18T06:00:00+08:00")
        self.assertEqual(self.state().get("windows"), [], "没确认也不许次日重生")
        rc, out, _ = self.cli("due", now="2026-11-18T20:00:00+08:00")
        body = "\n".join(x for x in out.splitlines() if not x.startswith("⚠️"))
        self.assertEqual(body.strip(), "")
        routine = json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))
        self.assertNotIn("thermos", [w["id"] for w in routine["alarmWindows"]], "过期的一次性条目要清理掉")

    def test_acked_also_gone_next_day(self):
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.cli("due", now="2026-11-17T20:00:00+08:00")
        self.cli("ack", "--window", "thermos", "--text", "好了", now="2026-11-17T20:05:00+08:00")
        self.cli("plan", now="2026-11-18T06:00:00+08:00")
        self.assertEqual(self.state().get("windows"), [])

    def test_history_keeps_the_record(self):
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.cli("due", now="2026-11-17T20:00:00+08:00")
        self.cli("ack", "--window", "thermos", "--text", "好了", now="2026-11-17T20:05:00+08:00")
        rc, out, _ = self.cli("history", "--range", "2026-11-17..2026-11-17")
        self.assertEqual(rc, 0, "响过的事要查得到，不随窗口清理消失")
        self.assertIn("2026-11-17 1 项", out)
        _, js, _ = self.cli("history", "--range", "2026-11-17..2026-11-17", "--json")
        self.assertIn("洗保温杯", js)


class TestHandEditedRoutine(RtcCase):
    """文字约束拦不住手写；摘要守卫要能当场抓住并留原件。

    实机上发生过：模型照着技能里的 JSON 模板，把宿主目录那份 routines.json
    从 4 个窗口改写成 1 个自己编的一次性提醒——没人发现，也没人被告知。
    """

    def test_external_edit_is_reported_and_backed_up(self):
        self.write_routine(base_routine())
        rc, out, err = self.cli("plan", now="2026-11-16T08:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("被 RTC 之外", out, "第一次 plan 只是建印章，不该报警")
        # 窗口数从印章里取，别写死——不同基线的时刻表窗口数并不一样
        sealed = json.loads((self.ws / "state" / "routine-seal.json").read_text(encoding="utf-8"))
        was = sealed["windows"]

        hand = {
            "version": 1,
            "timezone": "Asia/Shanghai",
            "tzOffset": "+08:00",
            "dateTypes": {"workday": [1, 2, 3, 4, 5], "weekend": [0, 6]},
            "alarmWindows": [
                {
                    "id": "go-out-1535",
                    "label": "今天 15:35 出门",
                    "start": "15:35",
                    "end": "15:40",
                    "intervalMin": 5,
                    "expectFires": 1,
                    "ackHints": ["知道了"],
                    "oneOff": True,
                    "validFrom": "2026-11-16",
                    "validUntil": "2026-11-16",
                },
            ],
        }
        self.write_routine(hand)
        rc, out, err = self.cli("plan", "--force", now="2026-11-16T08:01:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("被 RTC 之外的东西改过", out)
        self.assertIn(f"上次程序写出 {was} 个窗口", out)
        self.assertIn("现在是 1", out)

        backups = sorted((self.ws / "state" / "backups").glob("routines.handedit-*.json"))
        self.assertEqual(len(backups), 1, "手改的原件必须留一份")
        self.assertIn("go-out-1535", backups[0].read_text(encoding="utf-8"))

    def test_program_writes_stay_quiet(self):
        self.write_routine(base_routine())
        for i in range(3):
            rc, out, err = self.cli("plan", "--force", now=f"2026-11-16T08:0{i}:00+08:00")
            self.assertEqual(rc, 0, err)
            self.assertNotIn("被 RTC 之外", out, f"第 {i + 1} 次程序写入被误报成手改")

    def test_minimal_handwritten_file_gets_a_clean_error(self):
        """模型实机写的那份只有 version + alarmWindows：要报错，不要抛栈。"""
        self.write_routine({"version": 1, "alarmWindows": []})
        rc, out, err = self.cli("plan", now="2026-11-16T08:00:00+08:00")
        self.assertEqual(rc, 3, f"形状不对应当是退出码 3，不是栈：{err[-300:]}")
        self.assertIn("dateTypes", err)
        self.assertNotIn("Traceback", err)

    def test_truncated_routine_self_heals_from_last_good(self):
        """实机事故：文件被写空 → 当天所有提醒全哑。程序手里有好文件就该自己长回来。"""
        self.write_routine(base_routine())
        rc, out, err = self.cli("plan", now="2026-11-16T08:00:00+08:00")
        self.assertEqual(rc, 0, err)
        last = self.ws / "state" / "backups" / "routines.program-last.json"
        self.assertTrue(last.exists(), "程序写完必须留一份底稿")

        (self.ws / "rules" / "routines.json").write_text("", encoding="utf-8")
        rc, out, err = self.cli("plan", "--force", now="2026-11-16T08:05:00+08:00")
        self.assertEqual(rc, 0, f"文件坏了不该让整天停摆：{err[-300:]}")
        self.assertIn("自动恢复", out)
        restored = json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))
        self.assertGreater(len(restored["alarmWindows"]), 0)
        self.assertTrue(
            list((self.ws / "state" / "backups").glob("routines.corrupt-*.json")),
            "坏件也要留一份，便于追是谁写坏的",
        )


class TestBackup(RtcCase):
    """每日快照是永久档案，只存在一块盘上；盘坏了就什么都没了。"""

    def _zip_names(self, target: Path) -> list[str]:

        return sorted(p.name for p in Path(target).glob("RTC-*.zip"))

    def test_backup_writes_zip_with_archive_members(self):
        import zipfile

        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T08:00:00+08:00")
        target = Path(tempfile.mkdtemp(prefix="rtc-bk-"))
        try:
            rc, out, err = self.cli("backup", "--to", str(target))
            self.assertEqual(rc, 0, err)
            zips = self._zip_names(target)
            self.assertEqual(len(zips), 1, f"应当只写一份：{zips}")
            with zipfile.ZipFile(target / zips[0]) as z:
                names = z.namelist()
                self.assertIn("rules/routines.json", names)
                self.assertIn("state/rtc.db", names)

            # 同一天再跑一次：不重写（否则每天都在覆盖，滚动保留就失效了）
            before = (target / zips[0]).stat().st_mtime_ns
            rc2, _, _ = self.cli("backup", "--to", str(target))
            self.assertEqual(rc2, 0)
            self.assertEqual((target / zips[0]).stat().st_mtime_ns, before, "同日重复备份不该重写")
        finally:
            shutil.rmtree(target, ignore_errors=True)

    def test_backup_uses_configured_zip_prefix(self):
        """本地冷备文件名要能跟仓库名一致，而不是永远叫 RTC-*.zip。"""
        self.write_routine(base_routine())
        cfg = self.ws / "rules" / "backup.json"
        cfg.write_text(
            json.dumps({"targets": [], "keep": 30, "zipPrefix": "Hermes_RTC_Backup"}),
            encoding="utf-8",
        )
        self.cli("plan", now="2026-11-16T08:00:00+08:00")
        target = Path(tempfile.mkdtemp(prefix="rtc-bk-"))
        try:
            rc, out, err = self.cli("backup", "--to", str(target))
            self.assertEqual(rc, 0, err)
            names = sorted(p.name for p in target.glob("Hermes_RTC_Backup-*.zip"))
            today = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
            self.assertEqual(names, [f"Hermes_RTC_Backup-{today}.zip"], out)
        finally:
            shutil.rmtree(target, ignore_errors=True)

    def test_backup_ignores_handmade_copies_in_state_backups(self):
        """实机事故：模型/人 `cp` 出来的 routines.<时间>.json 被当成档案收走，
        归档里于是出现两份 routines（一份 10 窗口一份 7 窗口），没人分得清哪份是真的。
        只认程序自己写的那三类。"""
        import zipfile

        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T08:00:00+08:00")
        bdir = self.ws / "state" / "backups"
        bdir.mkdir(parents=True, exist_ok=True)
        self.assertTrue((bdir / "routines.program-last.json").is_file(), "程序底稿没生成")
        # 模拟模型手抄 + 程序的手改证据
        (bdir / "routines.20261116_180845.json").write_text("{}", encoding="utf-8")
        (bdir / "routines.handedit-20261116-161521.json").write_text("{}", encoding="utf-8")
        (bdir / "notes.json").write_text("{}", encoding="utf-8")

        target = Path(tempfile.mkdtemp(prefix="rtc-bk-"))
        try:
            rc, out, err = self.cli("backup", "--to", str(target))
            self.assertEqual(rc, 0, err)
            with zipfile.ZipFile(target / self._zip_names(target)[0]) as z:
                names = z.namelist()
            self.assertIn("state/backups/routines.program-last.json", names, "程序底稿必须进归档")
            self.assertIn("state/backups/routines.handedit-20261116-161521.json", names, "手改证据必须进归档")
            self.assertNotIn("state/backups/routines.20261116_180845.json", names, "手抄副本不该进归档")
            self.assertNotIn("state/backups/notes.json", names, "无关 json 不该进归档")
        finally:
            shutil.rmtree(target, ignore_errors=True)

    def test_backup_keeps_only_latest_n(self):
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T08:00:00+08:00")
        target = Path(tempfile.mkdtemp(prefix="rtc-bk-"))
        try:
            for day in ("20200101", "20200102", "20200103"):
                (target / f"RTC-{day}.zip").write_bytes(b"old")
            rc, out, err = self.cli("backup", "--to", str(target), "--keep", "2")
            self.assertEqual(rc, 0, err)
            self.assertLessEqual(len(self._zip_names(target)), 2, "超出 keep 的旧档案要被删掉")
        finally:
            shutil.rmtree(target, ignore_errors=True)

    def test_backup_failure_is_reported_not_swallowed(self):
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T08:00:00+08:00")
        # 目标是一个「文件」而不是目录 → 建不出来，必须给退出码 3 而不是假装成功
        bad = self.ws / "state" / "not-a-dir"
        bad.write_text("x", encoding="utf-8")
        rc, out, err = self.cli("backup", "--to", str(bad))
        self.assertEqual(rc, 3, f"没有一份写成功就不能返回 0：{out} {err}")
        self.assertIn("失败", err)

    def test_no_config_means_no_backup_and_no_disk_scanning(self):
        """没有 rules/backup.json 时绝不自己扫盘：
        扫盘会在别人机器上往不认识的盘写字，测试也会污染真实磁盘。"""
        self.write_routine(base_routine())
        self.assertFalse((self.ws / "rules" / "backup.json").exists())
        rc, out, err = self.cli("plan", now="2026-11-17T08:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "", "没有备份配置时 plan 不该多说什么")
        self.assertFalse((self.ws / "state" / ".backup-last.json").exists(), "没配置就不该留下备份标记")

    def test_plan_runs_backup_once_per_day(self):
        """cron 每天只调 plan，所以备份必须挂在 plan 上，且一天只跑一次。"""
        target = Path(tempfile.mkdtemp(prefix="rtc-bk-"))
        try:
            (self.ws / "rules" / "backup.json").write_text(
                json.dumps({"targets": [str(target)], "keep": 30}), encoding="utf-8"
            )
            self.write_routine(base_routine())
            self.cli("plan", now="2026-11-16T08:00:00+08:00")
            self.assertEqual(len(self._zip_names(target)), 1, "plan 应当顺手备份一次")
            first = self._zip_names(target)[0]
            stamp = (target / first).stat().st_mtime_ns
            self.cli("plan", "--force", now="2026-11-16T12:00:00+08:00")
            self.assertEqual((target / first).stat().st_mtime_ns, stamp, "同一天不该备份第二次")
        finally:
            shutil.rmtree(target, ignore_errors=True)

    def test_zip_cold_backup_is_weekly_not_daily(self):
        """Git 每天记变更；完整 zip 默认只按间隔打，不是每天都重复打。"""
        target = Path(tempfile.mkdtemp(prefix="rtc-bk-"))
        try:
            (self.ws / "rules" / "backup.json").write_text(
                json.dumps({"targets": [str(target)], "keep": 30, "zipEveryDays": 7}),
                encoding="utf-8",
            )
            self.write_routine(base_routine())
            self.cli("plan", now="2026-11-16T08:00:00+08:00")
            self.assertEqual(self._zip_names(target), ["RTC-20261116.zip"])

            self.cli("plan", now="2026-11-17T08:00:00+08:00")
            self.assertEqual(self._zip_names(target), ["RTC-20261116.zip"], "第二天不该再打整天 zip")

            self.cli("plan", now="2026-11-23T08:00:00+08:00")
            self.assertEqual(
                self._zip_names(target),
                ["RTC-20261116.zip", "RTC-20261123.zip"],
                "满 7 天才该补下一份冷备",
            )
        finally:
            shutil.rmtree(target, ignore_errors=True)

    def test_zip_fills_a_target_that_missed_today(self):
        """一盘成功一盘失败时，下一次要补缺的那盘，不能因为“总有一份”就不管。"""
        first = Path(tempfile.mkdtemp(prefix="rtc-bk-a-"))
        second = Path(tempfile.mkdtemp(prefix="rtc-bk-b-"))
        try:
            (self.ws / "rules" / "backup.json").write_text(
                json.dumps({"targets": [str(first), str(second)], "keep": 30, "zipEveryDays": 7}),
                encoding="utf-8",
            )
            (first / "RTC-20261116.zip").write_bytes(b"already there")
            self.write_routine(base_routine())
            self.cli("plan", now="2026-11-16T08:00:00+08:00")
            self.assertEqual(self._zip_names(second), ["RTC-20261116.zip"], "缺的那盘没补上")
            self.assertEqual((first / "RTC-20261116.zip").read_bytes(), b"already there")
        finally:
            shutil.rmtree(first, ignore_errors=True)
            shutil.rmtree(second, ignore_errors=True)


class TestMetricsAutoSync(RtcCase):
    """metrics.db 以前是个摆设：命令在，但没有任何东西去调它。
    结果「一年后想统计」时库里一行都没有。现在 plan 每天顺手同步一次。"""

    def test_plan_builds_and_dumps_metrics(self):
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T08:00:00+08:00")

        db = self.ws / "state" / "metrics.db"
        self.assertTrue(db.is_file(), "plan 没生成 metrics.db")
        import sqlite3

        con = sqlite3.connect(db)
        try:
            daily = con.execute("SELECT COUNT(*) FROM daily").fetchone()[0]
            schedule = con.execute("SELECT COUNT(*) FROM schedule").fetchone()[0]
        finally:
            con.close()
        self.assertGreater(daily, 0, "daily 表是空的")
        self.assertGreater(schedule, 0, "schedule 表是空的")

        dump = self.ws / "state" / "metrics.sql"
        self.assertTrue(dump.is_file(), "没有文本导出，git 里没法看出每天多了什么")
        text = dump.read_text(encoding="utf-8")
        self.assertIn("INSERT INTO", text, "导出里没有数据行")
        self.assertIn("daily", text)

    def test_dump_is_stable_when_nothing_changed(self):
        """没有新数据时导出内容要一致，否则 git 里天天一堆噪声提交。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T08:00:00+08:00")
        first = (self.ws / "state" / "metrics.sql").read_text(encoding="utf-8")
        self.cli("plan", "--force", now="2026-11-16T08:01:00+08:00")
        second = (self.ws / "state" / "metrics.sql").read_text(encoding="utf-8")
        self.assertEqual(first, second, "数据没变，导出却变了")


class TestGitArchive(RtcCase):
    """压缩包只防「盘坏」，不防「机器没了」：档案要能进私人 git 仓库。"""

    def _bare(self) -> Path:
        d = Path(tempfile.mkdtemp(prefix="rtc-bare-")) / "data.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(d)], check=True, capture_output=True)
        self.addCleanup(shutil.rmtree, d.parent, True)
        return d

    def _config(self, bare: Path) -> Path:
        # 每个用例独立的镜像目录：共用 %TEMP%/vault 会让上一次的残留污染下一次。
        vault = self.ws.parent / f"vault-{self.ws.name}"
        self.addCleanup(shutil.rmtree, vault, True)
        (self.ws / "rules" / "backup.json").write_text(
            json.dumps(
                {
                    "targets": [],
                    "keep": 30,
                    "git": {"dir": str(vault), "remotes": [str(bare)], "branch": "main"},
                }
            ),
            encoding="utf-8",
        )
        return vault

    def test_commits_locally_without_remote(self):
        """默认 Git 层没有异地远端：本地提交要成功，且不能假装 push。"""
        vault = self.ws.parent / f"vault-local-{self.ws.name}"
        self.addCleanup(shutil.rmtree, vault, True)
        (self.ws / "rules" / "backup.json").write_text(
            json.dumps({"targets": [], "keep": 30, "git": {"dir": str(vault), "remotes": []}}),
            encoding="utf-8",
        )
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T08:00:00+08:00")

        rc, out, err = self.cli("gitarchive")
        self.assertEqual(rc, 0, f"{out} {err}")
        self.assertIn("已提交到本地镜像", out, out)
        rc, out, err = self.cli("status")
        self.assertIn("git 已提交", out, out)
        log = subprocess.run(
            ["git", "-C", str(vault), "log", "--oneline"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertIn("state 2026-11-16", log.stdout, "本地镜像没有收到提交")

    def test_commits_and_pushes_today_archive(self):
        bare = self._bare()
        self._config(bare)
        self.write_routine(base_routine())
        (self.ws / "calendar").mkdir()
        (self.ws / "calendar" / "2026.ics").write_bytes(
            b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
        )
        self.cli("plan", now="2026-11-16T08:00:00+08:00")

        rc, out, err = self.cli("gitarchive")
        self.assertEqual(rc, 0, f"{out} {err}")

        log = subprocess.run(
            ["git", "--git-dir", str(bare), "log", "--oneline"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertIn("state", log.stdout, "远端没有收到提交")
        tree = subprocess.run(
            ["git", "--git-dir", str(bare), "ls-tree", "-r", "--name-only", "main"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertIn("rules/routines.json", tree.stdout)
        self.assertIn("state/rtc.db", tree.stdout)
        self.assertIn("calendar/2026.ics", tree.stdout)
        self.assertIn("state/history.db", tree.stdout)

        # 再跑一次：没有变化就不该再产生提交，也不该报错
        rc2, out2, _ = self.cli("gitarchive")
        self.assertEqual(rc2, 0)
        log2 = subprocess.run(
            ["git", "--git-dir", str(bare), "log", "--oneline"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(
            len(log2.stdout.strip().splitlines()),
            len(log.stdout.strip().splitlines()),
            "内容没变却又提交了一次",
        )

    def test_plan_drives_git_archive_daily(self):
        bare = self._bare()
        self._config(bare)
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T08:00:00+08:00")

        log = subprocess.run(
            ["git", "--git-dir", str(bare), "log", "--oneline"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertIn("state", log.stdout, "plan 没把档案推进 git")

    def test_unpushed_remote_is_reported(self):
        """远端写错不能假装成功——否则用户以为有备份，其实一个字节都没出去。"""
        self._config(Path(tempfile.mkdtemp(prefix="rtc-nope-")) / "no-such-repo.git")
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T08:00:00+08:00")
        rc, out, err = self.cli("gitarchive")
        self.assertNotEqual(rc, 0, "推不上去还返回 0，等于假成功")
        self.assertIn("失败", err)

    def test_root_tree_tracks_real_changes_not_date_copies(self):
        """Git 主账本要能看出“今天改了哪一行”，不是每天复制一棵日期树。"""
        bare = self._bare()
        vault = self._config(bare)
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T08:00:00+08:00")

        tree = subprocess.run(
            ["git", "-C", str(vault), "ls-tree", "-r", "--name-only", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout
        self.assertIn("rules/routines.json", tree)
        self.assertIn("state/history.db", tree)
        self.assertNotIn("archive/2026-11-16/rules/routines.json", tree, "新布局不该再复制日期目录")

        routine = self.ws / "rules" / "routines.json"
        data = json.loads(routine.read_text(encoding="utf-8"))
        data["alarmWindows"][0]["start"] = "07:30"
        routine.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        rc, out, err = self.cli("gitarchive")
        self.assertEqual(rc, 0, f"{out} {err}")
        changed = subprocess.run(
            ["git", "-C", str(vault), "show", "--name-only", "--pretty=format:", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout
        self.assertIn("rules/routines.json", changed, "commit 没记录真实改动")
        self.assertNotIn("archive/", changed, "commit 仍在复制日期树")


class TestOnceScriptSeals(RtcCase):
    """rtc_once.py 是我们自己的写入口，不能让自己的文件被报成「有人手改」。"""

    def test_once_seals_so_plan_does_not_cry_hand_edit(self):
        import hashlib

        self.write_routine(base_routine())
        once = Path(__file__).resolve().parents[1] / "rtc_once.py"
        proc = subprocess.run(
            [sys.executable, str(once), "15:00", "一次性-测试", "--workspace", str(self.ws)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])

        routines = self.ws / "rules" / "routines.json"
        seal = json.loads((self.ws / "state" / "routine-seal.json").read_text(encoding="utf-8"))
        self.assertEqual(
            seal["digest"],
            hashlib.sha256(routines.read_bytes()).hexdigest(),
            "rtc_once 写完没盖章 → 下次 plan 会误报手改",
        )
        self.assertTrue((self.ws / "state" / "backups" / "routines.program-last.json").is_file())

        rc, out, err = self.cli("plan", now="2026-11-16T08:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("手改", out + err, "自己写的文件被当成人手改")


class TestHeartbeatOk(RtcCase):
    """心跳拆分（issue #25）：attemptAt 证明调过，lastOkAt 证明判定完整走完。"""

    def hb(self) -> dict:
        p = self.ws / "state" / "heartbeat.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

    def test_successful_due_writes_both_timestamps(self):
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T06:00:00+08:00")
        rc, _, err = self.cli("due", now="2026-11-16T07:02:00+08:00")
        self.assertEqual(rc, 0, err)
        hb = self.hb()
        self.assertIn("attemptAt", hb)
        self.assertEqual(hb["lastOkAt"], "2026-11-16T07:02:00+08:00")
        self.assertEqual(hb["at"], hb["lastOkAt"], "旧字段 at 应与 lastOkAt 一致，兼容旧读者")

    def test_silent_due_still_marks_ok(self):
        """判为静默（无命中窗口）也算判定完整走完，必须推进 lastOkAt。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T06:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-11-16T09:00:00+08:00")  # wake 窗口早已过
        self.assertEqual(rc, 0)
        hb = self.hb()
        self.assertEqual(hb["lastOkAt"], "2026-11-16T09:00:00+08:00")

    def test_conflict_due_still_marks_ok(self):
        """写入冲突时 due 静默退 0，也是完整判定，lastOkAt 应推进。"""
        import rtc as rtcmod

        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T06:00:00+08:00")
        real = rtcmod.write_alarm_slot

        def boom(*a, **k):
            raise rtcmod.Conflict("test conflict")

        rtcmod.write_alarm_slot = boom
        try:
            # 进程级调用替换不到，改用同进程直接调 cmd_due
            rtcmod.set_workspace(self.ws)
            rc = rtcmod.cmd_due(argparse.Namespace(now="2026-11-16T07:02:00+08:00"))
        finally:
            rtcmod.write_alarm_slot = real
        self.assertEqual(rc, 0)
        self.assertEqual(self.hb()["lastOkAt"], "2026-11-16T07:02:00+08:00")

    def test_broken_state_marks_only_attempt(self):
        """状态文件损坏 → due 退 3，只留 attemptAt，lastOkAt 不推进。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T06:00:00+08:00")
        self.cli("due", now="2026-11-16T07:02:00+08:00")  # 先留一个成功的 lastOkAt
        good = self.hb()["lastOkAt"]

        db_ledger_file(self.ws).write_text("{坏掉的 JSON", encoding="utf-8")
        rc, _, err = self.cli("due", now="2026-11-16T07:07:00+08:00")
        self.assertEqual(rc, 3, err)
        hb = self.hb()
        self.assertEqual(hb["attemptAt"], "2026-11-16T07:07:00+08:00", "失败也要留下被调用的痕迹")
        self.assertEqual(hb["lastOkAt"], good, "失败路径绝不推进 lastOkAt")

    def test_self_check_warns_when_attempt_but_never_ok(self):
        """只有 attempt、从无 lastOkAt：自检要报「没有成功判定」。"""
        self.write_routine(base_routine())
        hbpath = self.ws / "state" / "heartbeat.json"
        hbpath.write_text(
            json.dumps({"attemptAt": "2026-11-16T07:02:00+08:00", "lastOkAt": None, "at": None}),
            encoding="utf-8",
        )
        self.cli("plan", now="2026-11-16T06:00:00+08:00")
        # 自检已随 #78 移到 due，并用「本次刷新前」的心跳判定
        rc, out, _ = self.cli("due", now="2026-11-17T06:00:00+08:00")
        self.assertIn("没有成功判定心跳", out)

    def test_self_check_silence_on_healthy_day(self):
        """正常成功判定后，次日自检不该报心跳异常。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T06:00:00+08:00")
        self.cli("due", now="2026-11-16T07:02:00+08:00")
        rc, out, _ = self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.assertNotIn("心跳", out)
        self.assertNotIn("判定完整走完", out)

    def test_legacy_heartbeat_at_field(self):
        """旧格式只有 at 的心跳文件仍能被 self_check 识别为一次成功判定。"""
        self.write_routine(base_routine())
        (self.ws / "state" / "heartbeat.json").write_text(
            json.dumps({"at": "2026-11-16T08:55:00+08:00"}), encoding="utf-8"
        )
        rc, out, _ = self.cli("plan", now="2026-11-16T09:00:00+08:00")
        self.assertNotIn("心跳", out, "旧格式 at 应被当作成功判定")

    def test_self_check_warns_called_but_not_finished(self):
        """attemptAt 新鲜、lastOkAt 陈旧：判「反复被调用却没跑完」，与整体停摆分开报。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T06:00:00+08:00")
        (self.ws / "state" / "heartbeat.json").write_text(
            json.dumps(
                {
                    "attemptAt": "2026-11-16T07:05:00+08:00",
                    "lastOkAt": "2026-11-15T07:00:00+08:00",
                    "at": "2026-11-15T07:00:00+08:00",
                }
            ),
            encoding="utf-8",
        )
        rc, out, err = self.cli("due", now="2026-11-16T07:10:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("反复被调用", out)
        self.assertNotIn("最近一次成功判定", out)

    def test_self_check_warns_scheduler_not_called(self):
        """attemptAt 与 lastOkAt 都陈旧：按「调度器很久没被调过」报，不套用崩溃循环文案。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T06:00:00+08:00")
        (self.ws / "state" / "heartbeat.json").write_text(
            json.dumps(
                {
                    "attemptAt": "2026-11-15T07:00:00+08:00",
                    "lastOkAt": "2026-11-15T07:00:00+08:00",
                    "at": "2026-11-15T07:00:00+08:00",
                }
            ),
            encoding="utf-8",
        )
        rc, out, err = self.cli("due", now="2026-11-16T07:10:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("调度器最近一次成功判定", out)
        self.assertNotIn("反复被调用", out)

    def test_legacy_at_falls_back_to_attempt(self):
        """旧格式只有 at：停摆恢复也能把它当「被调过」的 attempt 证据读到。"""
        import rtc_core as core

        old_ws = core.WORKSPACE
        core.WORKSPACE = self.ws
        try:
            (self.ws / "state" / "heartbeat.json").write_text(
                json.dumps({"at": "2026-11-16T06:55:00+08:00"}), encoding="utf-8"
            )
            self.assertEqual(
                core.read_heartbeat_attempt().isoformat(),
                "2026-11-16T06:55:00+08:00",
            )
            self.assertEqual(
                core.read_heartbeat().isoformat(),
                "2026-11-16T06:55:00+08:00",
            )
        finally:
            core.WORKSPACE = old_ws


class TestMorningReport(RtcCase):
    """单窗口模式（format=report）：due 直接出稿，模型文件优先，读不到就静态兜底。"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "brief-morning",
                "label": "☀️早报",
                "start": "09:00",
                "end": "09:04",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["知道了"],
                "format": "report",
            }
        ]
        self.write_routine(r)
        self.reports = self.ws / "state" / "reports"
        self.reports.mkdir(parents=True, exist_ok=True)

    def write_report(self, day: str, text: str):
        (self.reports / f"{day}.md").write_text(text, encoding="utf-8")

    def test_report_window_uses_model_file(self):
        """有 reports 文件时，9:00 窗口原文输出模型写的内容。"""
        body = (
            "🌅 早报 · 昨日汇报 — 2026-11-16\n"
            "✅ 已完成：\n- 跑了 3 公里\n"
            "❌ 未完成：\n- 无\n"
            "📝 备注：\n- 下午去医院\n"
            "💬 遗留建议：\n- 无"
        )
        self.write_report("2026-11-17", body)
        rc, out, err = self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        rc, out, err = self.cli("due", now="2026-11-17T09:01:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("跑了 3 公里", out)
        self.assertIn("下午去医院", out)

    def test_report_window_falls_back_to_static(self):
        """没有 reports 文件时，9:00 窗口必须发静态汇报，不能空着不响。"""
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-17T09:01:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("🌅 早报 · 昨日汇报 — 2026-11-16", out)
        self.assertIn("✅ 已完成", out)
        self.assertIn("📝 备注", out)

    def test_empty_report_file_falls_back(self):
        """模型写了空文件 = 没写成功，仍要静态兜底。"""
        self.write_report("2026-11-17", "   \n  ")
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-17T09:01:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("🌅 早报 · 昨日汇报 — 2026-11-16", out)

    def test_invalid_utf8_report_does_not_block_other_windows(self):
        """乱码文件只让这一窗退回静态，不能让整天的提醒全挂（审计 2026-11）。"""
        r = base_routine()
        r["alarmWindows"] = [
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
                "id": "brief-morning",
                "label": "☀️早报",
                "start": "09:00",
                "end": "09:04",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["知道了"],
                "format": "report",
            },
            {
                "id": "tea",
                "label": "泡茶",
                "start": "20:00",
                "end": "20:04",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
            },
        ]
        self.write_routine(r)
        (self.reports / "2026-11-17.md").write_bytes(b"\xff\xfe\x00bad")
        rc, out, err = self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        rc, out, err = self.cli("due", now="2026-11-17T09:01:00+08:00")
        self.assertEqual(rc, 0, f"乱码不该让 due 退出非 0：{err}")
        self.assertIn("🌅 早报 · 昨日汇报 — 2026-11-16", out, "读不动就发静态，不能失声")
        rc, out, err = self.cli("due", now="2026-11-17T20:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("泡茶", out, "其它窗口照常响")


class TestMorningFallback(RtcCase):
    """双窗口模式（format=report-fallback）：只有「送达回执」能压住兜底。"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "brief-morning-fallback",
                "label": "早报兜底",
                "start": "09:10",
                "end": "09:14",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["知道了"],
                "format": "report-fallback",
            }
        ]
        self.write_routine(r)
        self.reports = self.ws / "state" / "reports"
        self.reports.mkdir(parents=True, exist_ok=True)

    def write_report(self, day: str, text: str):
        (self.reports / f"{day}.md").write_text(text, encoding="utf-8")

    def test_fallback_silent_only_with_delivery_receipt(self):
        """回执 result=ok 才是「已送达」；文件存在不算。"""
        self.write_report("2026-11-17", "🌅 早报 · 昨日汇报 — 2026-11-16\n模型写的")
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.cli(
            "delivery-record",
            "--window",
            "report",
            "--target",
            "hermes",
            "--result",
            "ok",
            "--at",
            "2026-11-17T09:05:00+08:00",
        )
        rc, out, err = self.cli("due", now="2026-11-17T09:11:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "", f"有回执就不该再发：{out}")
        self.assertEqual(self.window("brief-morning-fallback")["state"], "skipped")
        self.assertEqual(
            self.window("brief-morning-fallback")["missedReason"],
            "covered_by_receipt",
            "压住兜底要留下原因：是「已送达所以没发」，不是「漏响」",
        )

    def test_fallback_resends_report_file_without_receipt(self):
        """写好了但没送达（无回执）→ 兜底要把文件内容补发出去，而不是静默判 delivered。"""
        self.write_report("2026-11-17", "🌅 早报 · 昨日汇报 — 2026-11-16\n模型写的")
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-17T09:11:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("模型写的", out, "没回执就必须补发，内容用模型写的正文")
        self.assertFalse(db_events_file(self.ws, "delivery_receipts").exists())

    def test_fallback_static_when_nothing_written(self):
        """模型没写 → 静态汇报，保证有声音。"""
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-17T09:11:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("🌅 早报 · 昨日汇报 — 2026-11-16", out)
        self.assertEqual(self.window("brief-morning-fallback")["fireCount"], 1)

    def test_fallback_expired_with_receipt_is_skipped_not_missed(self):
        """过了点的兜底窗口：有回执 = 无需再响（skipped），不是漏响（missed）。"""
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.cli(
            "delivery-record",
            "--window",
            "report",
            "--target",
            "hermes",
            "--result",
            "ok",
            "--at",
            "2026-11-17T09:05:00+08:00",
        )
        rc, out, err = self.cli("due", now="2026-11-17T12:00:00+08:00")
        self.assertEqual(rc, 0, err)
        w = self.window("brief-morning-fallback")
        self.assertEqual(w["state"], "skipped")
        self.assertEqual(w["missedReason"], "covered_by_receipt")
        self.assertEqual(out.strip(), "")

    def test_fallback_not_counted_in_tally(self):
        """兜底窗口是技术守卫，不该出现在「今日闹钟 N 个窗口」里。"""
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        from rtc_brief import _window_tally

        tally = _window_tally(self.state())
        self.assertEqual(tally["windows"], 0)

    def test_bad_encoding_receipt_log_does_not_block_other_reminders(self):
        """回执日志读不动 → 按未送达处理：兜底照发，10:00 的无关提醒也照响。"""
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "brief-morning-fallback",
                "label": "早报兜底",
                "start": "09:10",
                "end": "09:14",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["知道了"],
                "format": "report-fallback",
            },
            {
                "id": "ten",
                "label": "十点提醒",
                "start": "10:00",
                "end": "10:04",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["知道了"],
            },
        ]
        self.write_routine(r)
        db_events_file(self.ws, "delivery_receipts").write_bytes(b"\xff\xfe\x00broken")
        self.cli("plan", now="2026-11-17T06:00:00+08:00")

        rc, out, err = self.cli("due", now="2026-11-17T09:11:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("🌅 早报 · 昨日汇报 — 2026-11-16", out, "坏日志不能让兜底失声")
        self.assertIn("投递回执读取失败", err, "读取失败要留诊断")

        rc, out, err = self.cli("due", now="2026-11-17T10:01:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("十点提醒", out, "坏日志不能连带压住无关提醒")

    def test_late_receipt_does_not_relabel_emitted_fallback(self):
        """兜底已经响过（fireCount>0），迟到回执只能止损，不能把它改成 skipped。"""
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-17T09:11:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("🌅 早报 · 昨日汇报 — 2026-11-16", out)
        self.assertEqual(self.window("brief-morning-fallback")["fireCount"], 1)

        self.cli(
            "delivery-record",
            "--window",
            "report",
            "--target",
            "hermes",
            "--result",
            "ok",
            "--at",
            "2026-11-17T09:12:00+08:00",
        )
        rc, out, err = self.cli("due", now="2026-11-17T09:13:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "", "回执到了就不要再发第二条")
        w = self.window("brief-morning-fallback")
        self.assertEqual(w["state"], "delivered", "已经响过的兜底不能记成 skipped")
        self.assertNotEqual(w.get("missedReason"), "covered_by_receipt")

    def test_both_report_formats_are_rejected(self):
        """两种输出方式同时启用会让同一份汇报发两次——plan 直接拒绝。"""
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "brief-morning",
                "label": "早报",
                "start": "09:00",
                "end": "09:04",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["知道了"],
                "format": "report",
            },
            {
                "id": "brief-morning-fallback",
                "label": "早报兜底",
                "start": "09:10",
                "end": "09:14",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["知道了"],
                "format": "report-fallback",
            },
        ]
        self.write_routine(r)
        rc, out, err = self.cli("plan", now="2026-11-17T06:00:00+08:00")
        self.assertEqual(rc, 3, "同时配置两种早报输出方式必须被拒")
        self.assertIn("不能同时配置", err)
        self.assertEqual(out, "")


class TestReportMaterial(RtcCase):
    """早报素材脚本（rtc_report.py）：给模型喂料，只读不写。"""

    def run_material(self, day="2026-11-17"):
        script = Path(__file__).resolve().parents[1] / "rtc_report.py"
        p = subprocess.run(
            [sys.executable, str(script), "--workspace", str(self.ws), "--date", day],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return p.returncode, p.stdout, p.stderr

    def test_material_workspace_precedes_date_lookup(self):
        """显式工作区优先于 cwd / RTC_WORKSPACE；不带 --date 也必须成功。"""
        self.write_routine(base_routine(timezone=None, tzOffset="+00:00"))
        # 种子日期固定，避免跟进程内测试时钟 / 子进程真实时钟错位导致 Today 过滤不到。
        material_day = "2026-11-17"
        self.cli("tasks", "add", "--title", "workspace-marker", "--due", material_day)
        before = {p.relative_to(self.ws): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()}
        script = REPO / "code" / "rtc_report.py"
        env = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")
        # 保留覆盖率汇总路径；子进程换 cwd 后不能把探针文件写进待检目录。
        if "COVERAGE_PROCESS_START" in env:
            env["COVERAGE_FILE"] = str(Path(env.get("COVERAGE_FILE", ".coverage")).resolve())
        env.pop("RTC_WORKSPACE", None)
        with tempfile.TemporaryDirectory(prefix="rtc-report-cwd-") as other:
            for inherited in (None, other):
                with self.subTest(inherited_workspace=inherited):
                    sub_env = dict(env)
                    if inherited is not None:
                        sub_env["RTC_WORKSPACE"] = inherited
                    result = subprocess.run(
                        [
                            sys.executable,
                            str(script),
                            "--workspace",
                            os.path.relpath(self.ws, other),
                            "--date",
                            material_day,
                        ],
                        cwd=other,
                        env=sub_env,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("workspace-marker", result.stdout)
                    self.assertEqual(list(Path(other).iterdir()), [])
        # 默认解析（不带 --date）也必须成功，不抛栈。
        default = subprocess.run(
            [sys.executable, str(script), "--workspace", str(self.ws)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self.assertEqual(default.returncode, 0, default.stderr)
        after = {p.relative_to(self.ws): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()}
        self.assertEqual(after, before, "素材生成不得修改任何工作区文件")

    def test_material_contains_three_sources(self):
        self.write_routine(base_routine())
        self.cli("tasks", "add", "--title", "写周报", "--due", "2026-11-17")
        notes = self.ws / "state" / "notes"
        notes.mkdir(parents=True, exist_ok=True)
        (notes / "2026-11-16.md").write_text("- 下午去医院了\n", encoding="utf-8")
        self.cli("plan", now="2026-11-16T06:00:00+08:00")

        rc, out, err = self.run_material()
        self.assertEqual(rc, 0, err)
        self.assertIn("写周报", out, "今日待办要进素材")
        self.assertIn("下午去医院了", out, "用户口述要进素材")
        self.assertIn("state/reports/2026-11-17.md", out, "要告诉模型写到哪")

    def test_material_missing_files_is_not_error(self):
        """没有 tasks.md / notes 也不能报错——素材可以缺，早报不能因此不发。"""
        self.write_routine(base_routine())
        rc, out, err = self.run_material()
        self.assertEqual(rc, 0, err)
        self.assertIn("早报素材", out)
        self.assertNotIn("Traceback", out + err)

    def test_material_never_writes(self):
        """素材脚本只读：跑完不能在 state/ 里留下 reports/notes。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T06:00:00+08:00")
        before = {p.name for p in (self.ws / "state").iterdir()}
        self.run_material()
        after = {p.name for p in (self.ws / "state").iterdir()}
        self.assertEqual(before, after, f"素材脚本不该写文件，却多了：{after - before}")

    def test_material_does_not_repair_broken_routine(self):
        """坏时刻表只报错，不顺手恢复：修复是 plan / 用户命令的职责（审计 2026-11）。"""
        self.write_routine(base_routine())
        bdir = self.ws / "state" / "backups"
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / "routines.program-last.json").write_text(
            json.dumps(base_routine(), ensure_ascii=False), encoding="utf-8"
        )
        routine = self.ws / "rules" / "routines.json"
        bad = "{ 这不是 JSON"
        routine.write_text(bad, encoding="utf-8")

        rc, out, err = self.run_material()
        self.assertEqual(rc, 3, "坏时刻表要报错退出")
        self.assertIn("校验失败", err)
        self.assertEqual(routine.read_text(encoding="utf-8"), bad, "素材脚本绝不能改写时刻表")
        self.assertEqual(
            [p.name for p in bdir.iterdir() if p.name.startswith("routines.corrupt-")],
            [],
            "素材脚本不该留下「我把坏文件备份了」的痕迹",
        )


class TestWindowContract(RtcCase):
    """未知字段不再当空气：写错字段要报错，且不能拿底稿覆盖用户的意图。"""

    def _routine(self):
        return json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))

    def test_unknown_field_is_rejected_without_repair(self):
        r = base_routine()
        r["alarmWindows"][0]["status"] = "done"
        self.write_routine(r)
        bdir = self.ws / "state" / "backups"
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / "routines.program-last.json").write_text(
            json.dumps(base_routine(), ensure_ascii=False), encoding="utf-8"
        )

        rc, _, err = self.cli("plan", now="2026-11-18T06:00:00+08:00")
        self.assertEqual(rc, 3, "未知字段必须让 plan 失败，不能静默继续响")
        self.assertIn("status", err)
        self.assertIn("未定义字段", err)
        self.assertIn("disable", err, "报错要点名合法的停机命令")
        self.assertEqual(
            self._routine()["alarmWindows"][0].get("status"),
            "done",
            "契约违规不是文件损坏：不能拿底稿把用户刚写的配置覆盖掉",
        )
        self.assertEqual(
            [p.name for p in bdir.iterdir() if p.name.startswith("routines.corrupt-")],
            [],
            "不该留下「我把坏文件备份了」的痕迹",
        )

    def test_known_optional_fields_not_flagged(self):
        r = base_routine()
        r["alarmWindows"].append(
            {
                "id": "legal",
                "label": "合法字段",
                "start": "19:00",
                "end": "19:04",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "oneOff": True,
                "validFrom": "2026-11-18",
                "validUntil": "2026-11-18",
                "disabled": False,
                "skipDates": [],
                "dateTypes": ["workday"],
                "checklist": ["带清单"],
            }
        )
        self.write_routine(r)
        rc, _, err = self.cli("plan", now="2026-11-18T06:00:00+08:00")
        self.assertEqual(rc, 0, f"合法字段不该被误报：{err}")

    def test_whitelist_matches_contract_schema(self):
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        props = set(schema["$defs"]["alarmWindow"]["properties"])
        self.assertEqual(props, set(rtc._WINDOW_KEYS), "白名单必须与 routine.schema.json 同步")


class TestSchedulerGuard(RtcCase):
    """#78：心跳不能替账本撒谎，自检要跟着 due 走。"""

    def test_plan_failure_is_delivered_once(self):
        r = base_routine()
        # 今天是工作日，窗口却只在节假日响 → 整份计划一个窗口都排不出来（不是单窗口写错，
        # 那种已在 #75 里降级为跳过 + 告警）
        r["alarmWindows"][0]["dateTypes"] = ["holiday"]
        self.write_routine(r)
        db_ledger_file(self.ws).write_text(
            json.dumps(
                {
                    "version": 1,
                    "rev": 5,
                    "timezone": "Asia/Shanghai",
                    "planDate": "2026-11-18",
                    "planKind": "workday",
                    "generatedBy": "rtc-plan",
                    "generatedAt": "2026-11-18T06:00:00+08:00",
                    "windows": [],
                    "history": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        rc, out, _ = self.cli("due", now="2026-11-19T06:00:00+08:00")
        self.assertEqual(rc, 0, "due 自己不能崩")
        self.assertIn("计划没生成", out, "计划失败必须投递，不能静默空跑")
        rc2, out2, _ = self.cli("due", now="2026-11-19T06:05:00+08:00")
        self.assertEqual(rc2, 0)
        self.assertEqual(out2, "", "同一问题同一天只投一次")

    def test_missing_window_visible_in_due_and_status(self):
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-19T06:00:00+08:00")
        r = base_routine()
        r["alarmWindows"].append(
            {
                "id": "night",
                "label": "夜间",
                "start": "22:00",
                "end": "22:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            }
        )
        self.write_routine(r)
        rc, out, _ = self.cli("due", now="2026-11-19T12:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("night", out, "时刻表有、账本没有，必须告警")
        data = json.loads(self.cli("status", "--json")[1])
        self.assertIn("night", data["missing_window_ids"])

    def test_heartbeat_check_moves_to_due(self):
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-19T06:00:00+08:00")
        (self.ws / "state" / "heartbeat.json").write_text(
            json.dumps(
                {
                    "attemptAt": "2026-11-19T03:00:00+08:00",
                    "lastOkAt": "2026-11-19T03:00:00+08:00",
                    "at": "2026-11-19T03:00:00+08:00",
                }
            ),
            encoding="utf-8",
        )
        rc, out, _ = self.cli("due", now="2026-11-19T06:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("调度器最近一次成功判定", out, "自检要跟着 due 跑")


class TestPlanDegrade(RtcCase):
    """#75：一条写错的窗口不该把一整天的账本清空。"""

    def test_bad_window_skipped_not_fatal(self):
        r = base_routine()
        r["alarmWindows"][0]["expectFires"] = 99  # wake 算错
        r["alarmWindows"].append(
            {
                "id": "meds",
                "label": "吃药",
                "start": "09:00",
                "end": "09:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            }
        )
        self.write_routine(r)
        rc, out, err = self.cli("plan", now="2026-11-19T06:00:00+08:00")
        self.assertEqual(rc, 0, f"一条坏配置不该让整份计划失败：{err}")
        self.assertIn("wake", out, "被跳过的窗口必须在可投递输出里点名")
        self.assertIn("被跳过", out)
        ids = [w["id"] for w in self.state()["windows"]]
        self.assertEqual(ids, ["meds"], "好的窗口必须照常进账本")

    def test_all_bad_windows_still_alert(self):
        r = base_routine()
        r["alarmWindows"][0]["expectFires"] = 99
        self.write_routine(r)
        rc, out, _ = self.cli("plan", now="2026-11-19T06:00:00+08:00")
        self.assertEqual(rc, 0, "plan 本身要成功落盘，告警走 stdout")
        self.assertIn("被跳过", out, "全部被跳过时更要说，否则一整天静默无声")
        self.assertEqual(self.state()["windows"], [])

    def test_other_commands_still_fail_fast(self):
        r = base_routine()
        r["alarmWindows"][0]["expectFires"] = 99
        self.write_routine(r)
        rc, _, _ = self.cli("simulate")
        self.assertEqual(rc, 3, "只读预演保持严格：要修，不要静默跳过")


class TestStateTrustReview(RtcCase):
    """#79 复审的三条：冲突静默、坏窗口不连坐、零间隔不炸整份计划。"""

    def setUp(self):
        super().setUp()
        rtc.set_workspace(self.ws)

    def _routine_with(self, windows: list[dict]) -> dict:
        r = base_routine()
        r["alarmWindows"] = windows
        return r

    def test_conflict_stays_silent_even_with_missing_window(self):
        """复审 1：对账告警不得抢在状态写入之前投递。

        冲突时契约（#4 §11）要求空 stdout、退出 0：先喊「有事」再发现没写成，
        比不喊更糟——用户以为系统知道了，账本其实一个字没动。
        """
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-19T06:00:00+08:00")
        # 账本不动，时刻表多一条 22:00 —— 对账本来会喊「night 缺失」
        r = base_routine()
        r["alarmWindows"].append(
            {
                "id": "night",
                "label": "夜间",
                "start": "22:00",
                "end": "22:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            }
        )
        self.write_routine(r)

        orig = rtc.write_alarm_slot

        def conflict_write(slot, data, *, expected_rev=None, expected_digest=None, on_published=None):
            if slot == "current":
                raise rtc.Conflict("injected: state changed concurrently")
            return orig(
                slot,
                data,
                expected_rev=expected_rev,
                expected_digest=expected_digest,
                on_published=on_published,
            )

        rtc.write_alarm_slot = conflict_write
        self.addCleanup(lambda: setattr(rtc, "write_alarm_slot", orig))

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = rtc.cmd_due(argparse.Namespace(now="2026-11-19T07:05:00+08:00"))
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), "", "冲突时必须空 stdout")
        self.assertIn("冲突", err.getvalue(), "诊断走 stderr，不能连诊断一起吞掉")
        guard = self.ws / "state" / "guard.json"
        self.assertFalse(guard.exists(), "没写成的 tick 不该记『已告警过』")

    def test_conflict_skips_self_check_and_guard(self):
        """复审 4：冲突时自检不能借机投递告警，guard 也不能记这笔账。

        场景（nqble 复现口径）：心跳停在 03:00，09:10 跑 due 且状态写入冲突。
        修前 _due_eval 静默返回 0，cmd_due 接着跑 self_check——它读到的是冲突前的
        旧心跳，于是往 stdout 打出「调度器 6 小时没成功判定」，还给 guard 记了账。
        """
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-19T06:00:00+08:00")
        stale = "2026-11-19T03:00:00+08:00"
        hb = self.ws / "state" / "heartbeat.json"
        hb.write_text(json.dumps({"attemptAt": stale, "lastOkAt": stale, "at": stale}), encoding="utf-8")

        orig = rtc.write_alarm_slot

        def conflict_write(slot, data, *, expected_rev=None, expected_digest=None, on_published=None):
            if slot == "current":
                raise rtc.Conflict("injected: state changed concurrently")
            return orig(
                slot,
                data,
                expected_rev=expected_rev,
                expected_digest=expected_digest,
                on_published=on_published,
            )

        rtc.write_alarm_slot = conflict_write
        self.addCleanup(lambda: setattr(rtc, "write_alarm_slot", orig))

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = rtc.cmd_due(argparse.Namespace(now="2026-11-19T09:10:00+08:00"))
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), "", "冲突时必须空 stdout（自检也不许抢跑）")
        self.assertIn("冲突", err.getvalue())
        guard = self.ws / "state" / "guard.json"
        self.assertFalse(guard.exists(), "没写成的 tick 不该留下任何告警去重记录")
        after = json.loads(hb.read_text(encoding="utf-8"))
        # #67 口径不变：冲突也是完整判定，lastOkAt 照常推进（心跳问的是「还活着吗」）。
        self.assertEqual(after["lastOkAt"], "2026-11-19T09:10:00+08:00")

    def test_bad_window_does_not_disable_reconciliation(self):
        """复审 2：一条算错的窗口不该把整本对账关掉。"""
        r = self._routine_with(
            [
                {**base_routine()["alarmWindows"][0], "expectFires": 99},  # wake 算错
                {
                    "id": "meds",
                    "label": "吃药",
                    "start": "09:00",
                    "end": "09:25",
                    "intervalMin": 5,
                    "expectFires": 6,
                    "ackHints": ["好了"],
                },
            ]
        )
        self.write_routine(r)
        self.cli("plan", now="2026-11-19T06:00:00+08:00")  # 降级：只有 meds 进账本

        r["alarmWindows"].append(
            {
                "id": "night",
                "label": "夜间",
                "start": "22:00",
                "end": "22:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            }
        )
        self.write_routine(r)
        rc, out, _ = self.cli("due", now="2026-11-19T06:55:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("night", out, "坏窗口被跳过，不证明别的窗口没缺失")

    def test_zero_interval_degrades_instead_of_crashing(self):
        """复审 3：intervalMin=0 是配置错，不该让整份 plan 除零崩掉。"""
        r = self._routine_with(
            [
                {**base_routine()["alarmWindows"][0], "intervalMin": 0},
                {
                    "id": "meds",
                    "label": "吃药",
                    "start": "09:00",
                    "end": "09:25",
                    "intervalMin": 5,
                    "expectFires": 6,
                    "ackHints": ["好了"],
                },
            ]
        )
        self.write_routine(r)
        rc, out, err = self.cli("plan", now="2026-11-19T06:00:00+08:00")
        self.assertEqual(rc, 0, f"零间隔不该炸掉整份计划（stderr={err}）")
        self.assertIn("必须是正整数", out, "被跳过的窗口要能投递出原因")
        ids = [w["id"] for w in self.state()["windows"]]
        self.assertEqual(ids, ["meds"], "健康窗口必须照常进账本")


class TestScheduleDegrade(RtcCase):
    """#82：#75 的降级只盖了 plan，只读视图被坏窗口抛栈。"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            # 手改事故的形态：把日期塞进了 start
            {
                "id": "send-package",
                "label": "寄件",
                "start": "2026-11-20 15:00",
                "end": "15:10",
                "intervalMin": 5,
                "ackHints": ["好了"],
            },
            {
                "id": "wake",
                "label": "起床",
                "start": "09:00",
                "end": "09:10",
                "intervalMin": 5,
                "expectFires": 3,
                "ackHints": ["起了"],
            },
            {
                "id": "noon",
                "label": "午间",
                "start": "12:00",
                "end": "12:10",
                "intervalMin": 5,
                "expectFires": 3,
                "ackHints": ["好了"],
            },
        ]
        self.write_routine(r)

    def test_schedule_skips_bad_window_and_names_it(self):
        rc, out, err = self.cli("schedule", "2026-11-20")
        self.assertEqual(rc, 0, f"查询视图不该抛栈：{err}")
        self.assertIn("跳过", out, "少算的窗口必须点名，不能悄悄少一条")
        self.assertIn("send-package", out)
        self.assertIn("09:00", out, "好窗口照常推算出来")
        self.assertNotIn("Traceback", err)

    def test_schedule_json_stdout_stays_parsable(self):
        rc, out, err = self.cli("schedule", "2026-11-20", "--json")
        self.assertEqual(rc, 0)
        data = json.loads(out)  # 告警不许污染 JSON
        self.assertEqual([w["id"] for w in data["windows"]], ["wake", "noon"])
        self.assertIn("跳过", err, "JSON 模式下告警走 stderr")

    def test_simulate_reports_clean_validation_not_traceback(self):
        rc, _, err = self.cli("simulate", "--date", "2026-11-20")
        self.assertEqual(rc, 3, "预演保持严格：要修，不要静默跳过")
        self.assertIn("格式不对", err)
        self.assertNotIn("Traceback", err, "报错必须是人话，不是栈")


class TestAddWindowOneOff(RtcCase):
    """#80：用法说明藏参数 + 缺 --oneoff，导致「明天 9 点」被写成坏窗口。"""

    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())

    def routine(self) -> dict:
        return json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))

    def test_oneoff_with_date_is_a_single_fire_window(self):
        rc, out, err = self.cli(
            "add-window",
            "--id",
            "send-package",
            "--label",
            "寄东西",
            "--start",
            "09:00",
            "--end",
            "09:05",
            "--oneoff",
            "--date",
            "2026-11-20",
        )
        self.assertEqual(rc, 0, err)
        w = next(x for x in self.routine()["alarmWindows"] if x["id"] == "send-package")
        self.assertTrue(w["oneOff"])
        self.assertEqual(w["validFrom"], "2026-11-20")
        self.assertEqual(w["validUntil"], "2026-11-20")
        self.assertEqual(w["expectFires"], 1, "一次性窗口必须固定 1 次")
        rc, out, _ = self.cli("schedule", "2026-11-20")
        self.assertEqual(rc, 0)
        self.assertIn("[一次性]", out)
        self.assertIn("× 1 次", out, "不能按算术写成 2 次")

    def test_oneoff_may_omit_interval(self):
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "send-package",
            "--label",
            "寄东西",
            "--start",
            "09:00",
            "--end",
            "09:05",
            "--oneoff",
            "--date",
            "2026-11-20",
        )
        self.assertEqual(rc, 0, err)
        w = next(x for x in self.routine()["alarmWindows"] if x["id"] == "send-package")
        self.assertEqual(w["intervalMin"], 1, "一次性窗口不该逼调用方瞎填间隔")

    def test_date_without_oneoff_is_rejected(self):
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "bad-date",
            "--label",
            "错用",
            "--start",
            "09:00",
            "--end",
            "09:05",
            "--interval",
            "5",
            "--date",
            "2026-11-20",
        )
        self.assertEqual(rc, 3, err)
        self.assertIn("--oneoff", err, "错误信息要指向正确写法")
        ids = [x["id"] for x in self.routine()["alarmWindows"]]
        self.assertNotIn("bad-date", ids, "被拒的窗口不能半途落盘")

    def test_compact_date_is_rejected(self):
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "compact",
            "--label",
            "紧凑日期",
            "--start",
            "09:00",
            "--end",
            "09:05",
            "--oneoff",
            "--date",
            "20261120",
        )
        self.assertEqual(rc, 3)
        self.assertIn("YYYY-MM-DD", err)

    def test_period_window_keeps_arithmetic(self):
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "period",
            "--label",
            "周期",
            "--start",
            "09:00",
            "--end",
            "09:05",
            "--interval",
            "5",
            "--valid-from",
            "2026-11-20",
        )
        self.assertEqual(rc, 0, err)
        w = next(x for x in self.routine()["alarmWindows"] if x["id"] == "period")
        self.assertEqual(w["expectFires"], 2, "没给 --oneoff 就照算术，不静默改语义")
        self.assertNotIn("oneOff", w)

    def test_usage_docstring_lists_every_flag(self):
        # 参数存在但藏起来 = 等于没有（#80 的根因）。这条测试守住用法行。
        # 注意 rtc 模块被换成 rtc_core（单一命名空间），所以直接读源文件。
        usage = (Path(__file__).resolve().parents[1] / "rtc.py").read_text(encoding="utf-8")
        for flag in (
            "--valid-from",
            "--valid-until",
            "--oneoff",
            "--date",
            "--ack",
            "--format",
            "--expect-fires",
            "--update",
            "--dry-run",
        ):
            self.assertIn(flag, usage, f"用法说明漏了 {flag}")


class TestOccurrenceIdentity(RtcCase):
    """每次提醒的身份（ocid）：日历 UID 靠它，推迟/改时刻都不许换。

    身份规则见 `rtc_core.occurrence_id`：oneOff 跟模板走，其余跟当天走。
    """

    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())

    def test_recurring_ocid_is_per_day_and_survives_same_day_replan(self):
        rc, _, err = self.cli("plan", now="2026-11-18T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        w = self.window("wake")
        self.assertEqual(w["ocid"], "wake@2026-11-18")
        self.assertEqual(w["seq"], 0)

        rc, _, err = self.cli("set-time", "--window", "wake", "--start", "07:10")
        self.assertEqual(rc, 0, err)
        rc, _, err = self.cli("plan", "--force", now="2026-11-18T06:30:00+08:00")
        self.assertEqual(rc, 0, err)
        w = self.window("wake")
        self.assertEqual(w["ocid"], "wake@2026-11-18", "同一天重建不许换身份")
        self.assertEqual(w["seq"], 1, "开始时间变了，日历要知道这是同一条的新版本")
        self.assertIn("07:10", w["start"])

    def test_unchanged_replan_does_not_bump_seq(self):
        rc, _, err = self.cli("plan", now="2026-11-18T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        rc, _, err = self.cli("plan", "--force", now="2026-11-18T06:05:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window("wake")["seq"], 0, "内容没变就不该报「有新版本」")

    def test_next_day_occurrence_gets_its_own_ocid(self):
        rc, _, err = self.cli("plan", now="2026-11-18T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        rc, _, err = self.cli("plan", now="2026-11-19T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window("wake")["ocid"], "wake@2026-11-19")

    def test_one_off_keeps_identity_when_its_date_moves(self):
        routine = base_routine()
        routine["alarmWindows"][0].update(oneOff=True, validFrom="2026-11-20", validUntil="2026-11-21")
        self.write_routine(routine)
        rc, _, err = self.cli("plan", now="2026-11-20T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        first = self.window("wake")
        self.assertEqual(first["ocid"], "wake@rtc", "一次性提醒的身份跟着模板，不跟日期")

        rc, _, err = self.cli("plan", now="2026-11-21T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        second = self.window("wake")
        self.assertEqual(second["ocid"], first["ocid"], "换了日期仍是同一条提醒")
        self.assertEqual(second["seq"], 1)

    def test_postpone_across_gap_bumps_seq(self):
        routine = base_routine()
        routine["alarmWindows"][0].update(oneOff=True, validFrom="2026-11-20", validUntil="2026-11-20")
        self.write_routine(routine)
        rc, _, err = self.cli("plan", now="2026-11-20T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        first = self.window("wake")
        self.assertEqual(first["seq"], 0)

        rc, _, err = self.cli(
            "postpone",
            "--window",
            "wake",
            "--to",
            "2026-11-23",
            now="2026-11-20T06:30:00+08:00",
        )
        self.assertEqual(rc, 0, err)

        # 21、22 两天没有这个窗口（有效期已跳到 23）；seq 不能因此清零
        rc, _, err = self.cli("plan", now="2026-11-21T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        rc, _, err = self.cli("plan", now="2026-11-23T06:00:00+08:00")
        self.assertEqual(rc, 0, err)

        w = self.window("wake")
        self.assertEqual(w["ocid"], first["ocid"], "改期不换身份")
        self.assertEqual(w["seq"], 1, "改期后重排，日历要知道这是同一条的新版本")


class TestRecovery(RtcCase):
    """issue #94：宿主停摆恢复——识别、补 planDate、过期窗口归档、一条恢复提示。"""

    def two_window_routine(self) -> dict:
        r = base_routine()
        r["alarmWindows"].append(
            {
                "id": "tea",
                "label": "喝水",
                "start": "12:30",
                "end": "12:40",
                "intervalMin": 5,
                "expectFires": 3,
            }
        )
        return r

    def write_hb(self, attempt: str) -> None:
        (self.ws / "state" / "heartbeat.json").write_text(
            json.dumps({"attemptAt": attempt, "lastOkAt": attempt, "at": attempt}), encoding="utf-8"
        )

    def q(self, sql: str, params: tuple = ()) -> list[tuple]:
        con = sqlite3.connect(self.ws / "state" / "history.db")
        try:
            return con.execute(sql, params).fetchall()
        finally:
            con.close()

    def test_recovery_archives_missed_and_rebuilds_plan(self):
        self.write_routine(self.two_window_routine())
        self.cli("plan", now="2026-11-09T06:00:00+08:00")
        self.write_hb("2026-11-09T12:40:00+08:00")

        rc, out, err = self.cli("due", now="2026-11-11T09:00:00+08:00")
        self.assertEqual(rc, 0, err)

        state = self.state()
        self.assertEqual(state["planDate"], "2026-11-11")
        missed = [h for h in state["history"] if h["date"] == "2026-11-10"]
        self.assertEqual({h["id"] for h in missed}, {"wake", "tea"})
        self.assertTrue(all(h["state"] == "missed" for h in missed))
        self.assertTrue(all(h["missedReason"] == "host_outage" for h in missed))
        self.assertTrue(all(h["fires"] == 0 for h in missed))

        daily = self.q("SELECT window_id, state, missed, fired FROM daily WHERE date='2026-11-10'")
        self.assertEqual({r[0] for r in daily}, {"wake", "tea"})
        self.assertTrue(all(r[1] == "missed" and r[2] == "host_outage" and r[3] == 0 for r in daily))

        events = self.q("SELECT kind, note FROM events WHERE kind='recovery'")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][1], "2026-11-09T12:40:00+08:00")

        self.assertEqual(out.count("刚恢复"), 1, out)
        self.assertIn("未送达", out)

    def test_normal_ticks_never_enter_recovery(self):
        self.write_routine(self.two_window_routine())
        self.cli("plan", now="2026-11-16T06:00:00+08:00")
        outs: list[str] = []
        for ts in ("07:00", "07:06", "07:12"):
            rc, out, err = self.cli("due", now=f"2026-11-16T{ts}:00+08:00")
            self.assertEqual(rc, 0, err)
            outs.append(out)
        self.assertTrue(all("刚恢复" not in o for o in outs))
        self.assertEqual(self.q("SELECT kind FROM events WHERE kind='recovery'"), [])
        self.assertFalse(any(h.get("missedReason") == "host_outage" for h in self.state().get("history", [])))

    def test_same_day_stale_heartbeat_is_not_recovery(self):
        # 同一天里稀疏地手动跑 due，心跳陈旧但账本是今天：不算停摆，不归档不投递
        self.write_routine(self.two_window_routine())
        self.cli("plan", now="2026-11-16T06:00:00+08:00")
        self.write_hb("2026-11-16T09:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-16T12:10:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("刚恢复", out)
        self.assertEqual(self.q("SELECT kind FROM events WHERE kind='recovery'"), [])
        self.assertFalse(any(h.get("missedReason") == "host_outage" for h in self.state().get("history", [])))

    def test_bootstrap_on_fresh_heartbeat_is_silent(self):
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-16T06:00:00+08:00")
        self.cli("due", now="2026-11-16T06:05:00+08:00")  # 先留下新鲜心跳
        rc, out, err = self.cli("due", "--bootstrap", now="2026-11-16T06:10:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("刚恢复", out)
        self.assertEqual(self.q("SELECT kind FROM events WHERE kind='recovery'"), [])

    def test_recovery_skips_paused_days(self):
        self.write_routine(self.two_window_routine())
        self.cli("plan", now="2026-11-09T06:00:00+08:00")
        (self.ws / "state" / "paused.json").write_text(
            json.dumps({"from": "2026-11-09", "until": "2026-11-11"}), encoding="utf-8"
        )
        self.write_hb("2026-11-09T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-11T09:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertFalse(any(h["date"] == "2026-11-10" for h in self.state().get("history", [])))

    def test_recovery_skips_disabled_weekend(self):
        routine = self.two_window_routine()
        routine["weekendAlarms"] = False
        self.write_routine(routine)
        self.cli("plan", now="2026-11-13T06:00:00+08:00")  # 周五
        self.write_hb("2026-11-13T12:40:00+08:00")
        rc, _, err = self.cli("due", now="2026-11-16T09:00:00+08:00")  # 周一
        self.assertEqual(rc, 0, err)
        weekend = [h for h in self.state().get("history", []) if h["date"] in ("2026-11-14", "2026-11-15")]
        self.assertEqual(weekend, [])

    def test_recovery_is_idempotent_for_same_outage(self):
        self.write_routine(self.two_window_routine())
        self.cli("plan", now="2026-11-09T06:00:00+08:00")
        self.write_hb("2026-11-09T12:40:00+08:00")
        self.cli("due", now="2026-11-11T09:00:00+08:00")
        before = json.dumps(self.state()["history"], ensure_ascii=False)
        # 心跳又被拨回停摆前的同一身份：同一停摆已处理过，不重复归档、不重复投递
        self.write_hb("2026-11-09T12:40:00+08:00")
        rc, out, err = self.cli("due", "--bootstrap", now="2026-11-11T09:15:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.dumps(self.state()["history"], ensure_ascii=False), before)
        self.assertNotIn("刚恢复", out)
        self.assertEqual(len(self.q("SELECT id FROM events WHERE kind='recovery'")), 1)

    def test_detect_outage_threshold(self):
        import rtc_recovery as recovery

        now = datetime.fromisoformat("2026-11-11T09:00:00+08:00")
        fresh = now - timedelta(minutes=5)
        stale = now - timedelta(minutes=120)
        # 账本滞后（跨日）才是确定性证据
        self.assertFalse(recovery.detect_outage(now, fresh, bootstrap=False, ledger_stale=True))
        self.assertTrue(recovery.detect_outage(now, stale, bootstrap=False, ledger_stale=True))
        self.assertFalse(recovery.detect_outage(now, None, bootstrap=False, ledger_stale=True))
        self.assertTrue(recovery.detect_outage(now, None, bootstrap=True, ledger_stale=True))
        self.assertFalse(recovery.detect_outage(now, fresh, bootstrap=True, ledger_stale=True))
        # 账本是今天的：心跳再陈旧也不判停摆（同日稀疏 tick / 有意静默不算停摆）
        self.assertFalse(recovery.detect_outage(now, stale, bootstrap=False, ledger_stale=False))
        self.assertFalse(recovery.detect_outage(now, stale, bootstrap=True, ledger_stale=False))
        self.assertFalse(recovery.detect_outage(now, None, bootstrap=True, ledger_stale=False))

    def test_human_span_and_message_variants(self):
        import rtc_recovery as recovery

        self.assertEqual(recovery.human_span(8), "8 分钟")
        self.assertEqual(recovery.human_span(65), "1 小时 5 分")
        self.assertEqual(recovery.human_span(1500), "1 天 1 小时")
        attempt = datetime.fromisoformat("2026-11-11T08:00:00+08:00")
        rep = recovery.RecoveryReport(True, attempt, 60)
        rep.missed = [
            {"date": "2026-11-10", "id": "wake", "label": "起床"},
            {"date": "2026-11-10", "id": "tea", "label": "喝水"},
            {"date": "2026-11-10", "id": "run", "label": "跑步"},
            {"date": "2026-11-10", "id": "read", "label": "阅读"},
        ]
        msg = recovery.format_message(rep, rebuilt=True)
        self.assertIn("等 4 个", msg)
        self.assertIn("计划已补建", msg)
        bare = recovery.RecoveryReport(True, None, 0)
        self.assertIn("显式唤醒", recovery.format_message(bare, rebuilt=False))

    def test_build_report_tolerates_missing_or_bad_state(self):
        import rtc_recovery as recovery

        routine = self.two_window_routine()
        now = datetime.fromisoformat("2026-11-11T09:00:00+08:00")
        attempt = datetime.fromisoformat("2026-11-09T12:40:00+08:00")
        missing = recovery.build_report(
            routine, None, now, attempt, bootstrap=False, ledger_stale=True, errors=[]
        )
        self.assertEqual(missing.missed, [])
        bad = recovery.build_report(
            routine, {"planDate": "坏日期"}, now, attempt, bootstrap=False, ledger_stale=True, errors=[]
        )
        self.assertEqual(bad.missed, [])


class TestIntentGuard(RtcCase):
    """#83：意图 vs 账本核对——取消意图的登记 / 幂等 / TTL。"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "tea",
                "label": "喝茶",
                "start": "15:00",
                "end": "15:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            }
        ]
        self.write_routine(r)
        rtc.set_workspace(self.ws)

    def intents(self) -> dict:
        import rtc_db as state_db

        return state_db.read_intents(self.ws)

    def _register(self, window: str, day: str, at: str) -> None:
        rtc.register_cancel_intent(window, day, datetime.fromisoformat(at))

    def test_register_writes_intent(self):
        self._register("tea", "2026-11-13", "2026-11-13T08:00:00+08:00")
        entries = self.intents()["intents"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["window"], "tea")
        self.assertEqual(entries[0]["date"], "2026-11-13")
        self.assertEqual(entries[0]["kind"], "cancel")
        self.assertIsNotNone(entries[0].get("requestedAt"))

    def test_register_idempotent_same_day(self):
        self._register("tea", "2026-11-13", "2026-11-13T08:00:00+08:00")
        first = self.intents()["intents"][0]["requestedAt"]
        self._register("tea", "2026-11-13", "2026-11-13T08:05:00+08:00")
        entries = self.intents()["intents"]
        self.assertEqual(len(entries), 1, "同日重复登记只留一条")
        self.assertEqual(entries[0]["requestedAt"], first, "重复登记不刷新请求时间")

    def test_register_reregistered_next_day(self):
        self._register("tea", "2026-11-13", "2026-11-13T08:00:00+08:00")
        self._register("tea", "2026-11-14", "2026-11-14T08:00:00+08:00")
        dates = sorted(i["date"] for i in self.intents()["intents"])
        self.assertEqual(dates, ["2026-11-13", "2026-11-14"], "跨日同窗口另记一条")

    def test_register_tolerates_corrupt_file(self):
        import rtc_db as state_db

        state_db.prepare_write(self.ws).close()
        con = db_connect(self.ws)
        con.execute(
            "INSERT INTO intents(kind, window_id, date, payload) VALUES(?,?,?,?)",
            ("cancel", "bad", self.ws.name, "{坏 json"),
        )
        con.commit()
        con.close()
        self._register("tea", "2026-11-13", "2026-11-13T08:00:00+08:00")
        entries = self.intents()["intents"]
        self.assertEqual(len(entries), 1, "坏文件清空后重记一条，不崩")

    def test_due_skips_window_with_unlanded_intent(self):
        """未落地意图 → due 不响（rc=0、零提醒正文），只投一条人工确认告警。"""
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self._register("tea", "2026-11-13", "2026-11-13T08:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-11-13T15:00:00+08:00")
        self.assertEqual(rc, 0)
        body = "\n".join(x for x in out.splitlines() if not x.startswith("⚠️"))
        self.assertEqual(body.strip(), "", "未落地意图的窗口本次不响（零提醒正文）")
        self.assertIn("取消没生效", out, "必须投一条人工确认告警")
        w = self.window("tea")
        self.assertEqual(w["state"], "pending", "核对不改账本")
        self.assertEqual(int(w["fireCount"]), 0, "被跳过的窗口不递增 fireCount")

    def test_due_stuck_alert_throttled_same_day(self):
        """节流计数断言：同一窗口连续多次 due，告警只出现一次。"""
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self._register("tea", "2026-11-13", "2026-11-13T08:00:00+08:00")
        alerts: list[str] = []
        for tick in ("15:00", "15:05", "15:10"):
            rc, out, _ = self.cli("due", now=f"2026-11-13T{tick}:00+08:00")
            self.assertEqual(rc, 0)
            alerts += [line for line in out.splitlines() if "取消没生效" in line]
        self.assertEqual(len(alerts), 1, "同一窗口同一天告警只投一次")

    def test_stale_intent_does_not_suppress_next_day(self):
        """TTL：昨天的意图今天自动失效，窗口照常响（时间注入，不 sleep）。"""
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self._register("tea", "2026-11-12", "2026-11-12T08:00:00+08:00")
        self.assertEqual(rtc.load_intents("2026-11-13", ("cancel",)), [], "读侧按当天 TTL 过滤")
        rc, out, _ = self.cli("due", now="2026-11-13T15:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("喝茶", out, "跨日意图已失效，窗口照常响")

    def test_intent_on_final_state_is_not_pending(self):
        """终态窗口不再响，对应意图不算未落地。"""
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self._register("tea", "2026-11-13", "2026-11-13T08:00:00+08:00")
        state = self.state()
        for w in state["windows"]:
            if w["id"] == "tea":
                w["state"] = "acked"
        db_ledger_file(self.ws).write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        self.assertEqual(rtc.pending_intents(self.state(), "2026-11-13", ("cancel",)), [])

    def test_load_intents_filters_kind_and_window(self):
        db_intents_file(self.ws).write_text(
            json.dumps(
                {
                    "date": "2026-11-13",
                    "intents": [
                        {"window": "tea", "date": "2026-11-13", "kind": "ack", "requestedAt": "x"},
                        {"date": "2026-11-13", "kind": "cancel", "requestedAt": "x"},
                        {"window": "tea", "date": "2026-11-13", "kind": "cancel", "requestedAt": "x"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual([i["window"] for i in rtc.load_intents("2026-11-13", ("cancel",))], ["tea"])

    def test_load_intents_rejects_non_string_window(self):
        db_intents_file(self.ws).write_text(
            json.dumps(
                {
                    "date": "2026-11-13",
                    "intents": [
                        {"window": ["tea"], "date": "2026-11-13", "kind": "cancel", "requestedAt": "x"},
                        {"window": {"id": "tea"}, "date": "2026-11-13", "kind": "cancel", "requestedAt": "x"},
                        {"window": "tea", "date": "2026-11-13", "kind": "cancel", "requestedAt": "x"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual([i["window"] for i in rtc.load_intents("2026-11-13", ("cancel",))], ["tea"])
        self.assertEqual(
            [i["window"] for i in rtc.pending_intents({"windows": []}, "2026-11-13", ("cancel",))],
            ["tea"],
            "坏 window 类型被丢弃，合法条目仍参与核对",
        )

    def test_concurrent_register_does_not_lose_intents(self):
        """两个进程同时读到空文件再追加，不能后写的覆盖先写的。"""
        import time

        go = self.ws / "go"
        child = f"""
import sys, time
sys.path.insert(0, r'{REPO / "code"}')
import rtc
from pathlib import Path
rtc.set_workspace(Path(r'{self.ws}'))
orig = rtc._read_intents_raw
def slow_read():
    while not Path(r'{go}').exists():
        time.sleep(0.005)
    data = orig()
    time.sleep(0.10)
    return data
rtc._read_intents_raw = slow_read
rtc.register_cancel_intent(
    WINDOW,
    '2026-11-13',
    __import__('datetime').datetime.fromisoformat('2026-11-13T08:00:00+08:00'),
)
"""
        procs = []
        for i in range(6):
            code = child.replace("WINDOW", repr(f"w{i}"))
            procs.append(subprocess.Popen([sys.executable, "-c", code], cwd=str(REPO)))
        time.sleep(0.35)
        go.write_text("", encoding="utf-8")
        for p in procs:
            self.assertEqual(p.wait(timeout=20), 0, "子进程登记意图失败")
        self.assertEqual(
            sorted(i["window"] for i in self.intents()["intents"]),
            [f"w{i}" for i in range(6)],
            "并发登记不应丢条目",
        )

    def test_pending_intent_window_missing_from_ledger(self):
        self._register("ghost", "2026-11-13", "2026-11-13T08:00:00+08:00")
        stuck = rtc.pending_intents({"windows": []}, "2026-11-13", ("cancel",))
        self.assertEqual([i["window"] for i in stuck], ["ghost"], "账本里没这个窗口也算未落地")

    def test_clear_intent_noop_when_empty_or_no_match(self):
        rtc.clear_cancel_intent("tea", "2026-11-13")  # 文件不存在 → 直接返回
        self._register("tea", "2026-11-13", "2026-11-13T08:00:00+08:00")
        rtc.clear_cancel_intent("other", "2026-11-13")  # 没有可删的 → 不落盘
        self.assertEqual(len(self.intents()["intents"]), 1)

    def test_register_and_clear_tolerate_write_oserror(self):
        orig = rtc.write_intents_envelope

        def oserror_write(envelope):
            raise OSError("injected: disk full")

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rtc.write_intents_envelope = oserror_write
            rtc.register_cancel_intent(
                "tea", "2026-11-13", datetime.fromisoformat("2026-11-13T08:00:00+08:00")
            )
            rtc.write_intents_envelope = orig
            rtc.register_cancel_intent(
                "tea", "2026-11-13", datetime.fromisoformat("2026-11-13T08:00:00+08:00")
            )
            rtc.write_intents_envelope = oserror_write
            rtc.clear_cancel_intent("tea", "2026-11-13")
        self.addCleanup(lambda: setattr(rtc, "write_intents_envelope", orig))
        self.assertIn("意图", err.getvalue())

    def test_status_lists_unlanded_intent(self):
        rc, _, err = self.cli("plan")
        self.assertEqual(rc, 0, err)
        # The scenario needs an unfinished window, even after its real end time.
        state = self.state()
        self.assertEqual([w["id"] for w in state["windows"]], ["tea"])
        state["windows"][0]["state"] = "pending"
        db_ledger_file(self.ws).write_text(json.dumps(state), encoding="utf-8")
        # 当天以时刻表时区的账本日期为准（runner 时区可能与时刻表不同，
        # 不能用宿主机 date.today()，否则跨时区夜里会错位）。
        today = self.state()["planDate"]
        self._register("tea", today, f"{today}T08:00:00+08:00")
        rc, out, _ = self.cli("status")
        self.assertEqual(rc, 0)
        self.assertIn("未落地的意图：1", out)
        self.assertIn("tea", out)
        data = json.loads(self.cli("status", "--json")[1])
        self.assertEqual(data["pending_intent_ids"], ["tea"])

    def test_status_clean_has_no_intent_line(self):
        self.cli("plan")
        _, out, _ = self.cli("status")
        self.assertNotIn("未落地的意图", out)
        data = json.loads(self.cli("status", "--json")[1])
        self.assertEqual(data["pending_intent_ids"], [])

    def test_cancel_unknown_window_leaves_no_intent(self):
        rc, _, _ = self.cli("cancel", "--window", "nope", now="2026-11-13T08:00:00+08:00")
        self.assertEqual(rc, 4)
        self.assertFalse(db_intents_file(self.ws).exists(), "无匹配窗口不落意图")

    def test_cancel_success_clears_intent(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("cancel", "--window", "tea", now="2026-11-13T08:00:00+08:00")
        self.assertEqual(self.intents()["intents"], [], "账本落地取消后意图应清掉")

    def test_cancel_conflict_keeps_intent(self):
        """状态写冲突（rc=2）时意图必须保留——这正是 #83 要留下的证据。"""
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        orig = rtc.write_alarm_slot

        def conflict_write(slot, data, *, expected_rev=None, expected_digest=None, on_published=None):
            if slot == "current":
                raise rtc.Conflict("injected: state changed concurrently")
            return orig(
                slot,
                data,
                expected_rev=expected_rev,
                expected_digest=expected_digest,
                on_published=on_published,
            )

        rtc.write_alarm_slot = conflict_write
        self.addCleanup(lambda: setattr(rtc, "write_alarm_slot", orig))

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = rtc.cmd_cancel(argparse.Namespace(window="tea", date=None, now="2026-11-13T08:00:00+08:00"))
        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "", "cancel 的 stdout 必须为空")
        self.assertEqual(len(self.intents()["intents"]), 1, "冲突回滚时意图不能丢")

    def test_cancel_not_planned_keeps_intent(self):
        """账本里压根没这个窗口（plan 没跑 / 没排上）→ 意图保留，留给 due 核对。"""
        rc, _, _ = self.cli("cancel", "--window", "tea", now="2026-11-13T08:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.intents()["intents"]), 1, "未落地的 cancel 必须留痕")

    # ---- ack 侧意图（#83）----

    def _register_ack(self, window: str, day: str, at: str) -> None:
        rtc.register_ack_intent(window, day, datetime.fromisoformat(at))

    def test_register_ack_intent_idempotent_same_day(self):
        self._register_ack("tea", "2026-11-13", "2026-11-13T08:00:00+08:00")
        first = self.intents()["intents"][0]["requestedAt"]
        self._register_ack("tea", "2026-11-13", "2026-11-13T08:05:00+08:00")
        entries = self.intents()["intents"]
        self.assertEqual(len(entries), 1, "同日重复 ack 登记只留一条")
        self.assertEqual(entries[0]["kind"], "ack")
        self.assertEqual(entries[0]["requestedAt"], first, "重复登记不刷新请求时间")

    def test_ack_success_clears_intent(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        rc, _, err = self.cli("ack", "--window", "tea", "--text", "好了", now="2026-11-13T15:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.intents()["intents"], [], "账本落地确认后意图应清掉")

    def test_ack_snooze_success_clears_intent(self):
        """snooze 是主动推迟、pending 为设计内状态：成功平移后不留卡住的确认意图。"""
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        rc, _, err = self.cli("ack", "--window", "tea", "--snooze", "30", now="2026-11-13T15:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.intents()["intents"], [], "snooze 成功平移后意图清掉")

    def test_ack_conflict_keeps_intent(self):
        """ack 写冲突（rc=2）时确认意图必须保留——这是 #83 要留下的证据。"""
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        orig = rtc.write_alarm_slot

        def conflict_write(slot, data, *, expected_rev=None, expected_digest=None, on_published=None):
            if slot == "current":
                raise rtc.Conflict("injected: state changed concurrently")
            return orig(
                slot,
                data,
                expected_rev=expected_rev,
                expected_digest=expected_digest,
                on_published=on_published,
            )

        rtc.write_alarm_slot = conflict_write
        self.addCleanup(lambda: setattr(rtc, "write_alarm_slot", orig))

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = rtc.cmd_ack(
                argparse.Namespace(
                    window="tea",
                    text="好了",
                    now="2026-11-13T15:00:00+08:00",
                    date=None,
                    source=None,
                    event_id=None,
                    snooze=None,
                )
            )
        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "", "ack 的 stdout 必须为空")
        entries = self.intents()["intents"]
        self.assertEqual(len(entries), 1, "冲突回滚时确认意图不能丢")
        self.assertEqual(entries[0]["kind"], "ack")

    def test_ack_no_match_leaves_no_intent(self):
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        rc, _, _ = self.cli("ack", "--window", "ghost", now="2026-11-13T15:00:00+08:00")
        self.assertEqual(rc, 4)
        self.assertFalse(db_intents_file(self.ws).exists(), "无匹配窗口不落意图")

    def test_due_skips_window_with_unlanded_ack_intent(self):
        """未落地确认意图 → due 不响（rc=0、零提醒正文），只投一条人工确认告警。"""
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self._register_ack("tea", "2026-11-13", "2026-11-13T15:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-11-13T15:00:00+08:00")
        self.assertEqual(rc, 0)
        body = "\n".join(x for x in out.splitlines() if not x.startswith("⚠️"))
        self.assertEqual(body.strip(), "", "未落地确认意图的窗口本次不响（零提醒正文）")
        self.assertIn("确认没生效", out, "必须投一条人工确认告警")
        w = self.window("tea")
        self.assertEqual(w["state"], "pending", "核对不改账本")
        self.assertEqual(int(w["fireCount"]), 0, "被跳过的窗口不递增 fireCount")

    def test_ack_stuck_alert_throttled_same_day(self):
        """节流：同一 ack 意图连续多次 due，告警只出现一次。"""
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self._register_ack("tea", "2026-11-13", "2026-11-13T15:00:00+08:00")
        alerts: list[str] = []
        for tick in ("15:00", "15:05", "15:10"):
            rc, out, _ = self.cli("due", now=f"2026-11-13T{tick}:00+08:00")
            self.assertEqual(rc, 0)
            alerts += [line for line in out.splitlines() if "确认没生效" in line]
        self.assertEqual(len(alerts), 1, "同一窗口同一种意图当天告警只投一次")

    def test_stale_ack_intent_does_not_suppress_next_day(self):
        """TTL：昨天的 ack 意图今天自动失效，窗口照常响。"""
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self._register_ack("tea", "2026-11-12", "2026-11-12T15:00:00+08:00")
        self.assertEqual(rtc.load_intents("2026-11-13", ("ack",)), [], "读侧按当天 TTL 过滤")
        rc, out, _ = self.cli("due", now="2026-11-13T15:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("喝茶", out, "跨日意图已失效，窗口照常响")

    def test_status_lists_unlanded_ack_intent(self):
        self.cli("plan")
        state = self.state()
        state["windows"][0]["state"] = "pending"
        db_ledger_file(self.ws).write_text(json.dumps(state), encoding="utf-8")
        today = self.state()["planDate"]
        self._register_ack("tea", today, f"{today}T08:00:00+08:00")
        rc, out, _ = self.cli("status")
        self.assertEqual(rc, 0)
        self.assertIn("未落地的意图：1", out)
        self.assertIn("tea", out)
        data = json.loads(self.cli("status", "--json")[1])
        self.assertEqual(data["pending_intent_ids"], ["tea"])

    def test_pending_intents_separate_kinds(self):
        """cancel 与 ack 意图各自独立；通用查询两类都收，旧 cancel 查询只收 cancel。"""
        self._register("tea", "2026-11-13", "2026-11-13T08:00:00+08:00")
        self._register_ack("milk", "2026-11-13", "2026-11-13T08:01:00+08:00")
        state = {"windows": []}
        all_pending = rtc.pending_intents(state, "2026-11-13")
        self.assertEqual(sorted(i["window"] for i in all_pending), ["milk", "tea"])
        self.assertEqual(
            [i["window"] for i in rtc.pending_intents(state, "2026-11-13", ("cancel",))], ["tea"]
        )

    def test_pending_intents_tolerates_corrupt_file(self):
        import rtc_db as state_db

        state_db.prepare_write(self.ws).close()
        con = db_connect(self.ws)
        con.execute(
            "INSERT INTO intents(kind, window_id, date, payload) VALUES(?,?,?,?)",
            ("cancel", "bad", self.ws.name, "{坏 json"),
        )
        con.commit()
        con.close()
        self.assertEqual(rtc.pending_intents({"windows": []}, "2026-11-13"), [])


class TestPreRemind(RtcCase):
    """FR-4.2 提前提醒：到 preRemind 时点响一次，不占普通到点次数。"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "wake",
                "label": "起床",
                "start": "07:00",
                "end": "07:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["起了"],
                "preRemind": "30m",
            }
        ]
        self.write_routine(r)

    def audit(self) -> list[dict]:
        import rtc_db as state_db

        return state_db.read_audit(self.ws)

    def test_pre_remind_fires_once_then_normal_fire(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")

        rc, out, err = self.cli("due", now="2026-11-10T06:30:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("提前提醒", out)
        self.assertIn("30 分钟", out)
        w = self.window("wake")
        self.assertTrue(w["preRemindFiredAt"], "提前提醒标记要落账")
        self.assertEqual(w["fireCount"], 0, "提前提醒不占普通到点次数")

        rc, out, _ = self.cli("due", now="2026-11-10T06:35:00+08:00")
        self.assertEqual(out, "", "同一提前点只响一次")

        rc, out, err = self.cli("due", now="2026-11-10T07:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("提前提醒", out, "到点提醒不能再挂提前提醒的后缀")
        self.assertEqual(self.window("wake")["fireCount"], 1)

        actions = [a["action"] for a in self.audit()]
        self.assertEqual(actions.count("due-pre-remind"), 1)
        self.assertEqual(actions.count("due-fire"), 1)
        kinds = [
            r[0]
            for r in sqlite3.connect(self.ws / "state" / "history.db").execute(
                "SELECT kind FROM events WHERE kind='pre-remind'"
            )
        ]
        self.assertEqual(len(kinds), 1, "history 里 kind 要能区别提前提醒")

    def test_ack_same_day_suppresses_pre_remind(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, _, err = self.cli("ack", "--window", "wake", "--text", "起了", now="2026-11-10T06:05:00+08:00")
        self.assertEqual(rc, 0, err)

        rc, out, _ = self.cli("due", now="2026-11-10T06:30:00+08:00")
        self.assertEqual(out, "", "已确认的窗口当天不再补提前提醒")
        self.assertEqual(self.window("wake")["state"], "acked")
        self.assertEqual([a for a in self.audit() if a["action"] == "due-pre-remind"], [])

    def test_pre_remind_does_not_fire_after_start(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-10T07:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("提前提醒", out, "过了 start 就不再补发提前提醒")


class TestPreRemindSameTick(RtcCase):
    """预提醒与同 tick 的普通命中一并投递，互不吞没。"""

    def _routine(self, with_pre=True, with_normal=True):
        r = base_routine()
        wins = []
        if with_pre:
            wins.append(
                {
                    "id": "early",
                    "label": "提前提醒项",
                    "start": "23:00",
                    "end": "23:25",
                    "intervalMin": 5,
                    "expectFires": 6,
                    "ackHints": ["好了"],
                    "preRemind": "30m",
                }
            )
        if with_normal:
            wins.append(
                {
                    "id": "due",
                    "label": "到点提醒项",
                    "start": "22:30",
                    "end": "22:31",
                    "intervalMin": 1,
                    "expectFires": 2,
                    "ackHints": ["好了"],
                }
            )
        r["alarmWindows"] = wins
        self.write_routine(r)

    def audit(self) -> list[dict]:
        import rtc_db as state_db

        return state_db.read_audit(self.ws)

    def test_pre_remind_and_normal_hit_same_tick(self):
        self._routine()
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-10T22:30:00+08:00")
        self.assertEqual(rc, 0, err)
        blocks = [b for b in out.split("\n\n") if b.strip()]
        self.assertEqual(len(blocks), 2, f"同一 tick 两类都要出：{out!r}")
        self.assertTrue(any("提前提醒" in b for b in blocks), out)
        self.assertTrue(any("到点提醒项" in b for b in blocks), out)

        early = self.window("early")
        due = self.window("due")
        self.assertEqual(early["fireCount"], 0, "预提醒不占 fireCount")
        self.assertTrue(early["preRemindFiredAt"], "预提醒标记要落账")
        self.assertEqual(due["fireCount"], 1, "普通命中正常 fireCount+1")

        actions = [a["action"] for a in self.audit()]
        self.assertEqual(actions.count("due-pre-remind"), 1)
        self.assertEqual(actions.count("due-fire"), 1)

        con = sqlite3.connect(self.ws / "state" / "history.db")
        try:
            pre_events = con.execute(
                "SELECT COUNT(*) FROM events WHERE kind='pre-remind' AND window_id='early'"
            ).fetchone()[0]
            daily = dict(con.execute("SELECT window_id, fired FROM daily WHERE date='2026-11-10'").fetchall())
        finally:
            con.close()
        self.assertEqual(pre_events, 1)
        self.assertEqual(daily.get("early"), 0)
        self.assertEqual(daily.get("due"), 1)

    def test_only_pre_remind(self):
        self._routine(with_normal=False)
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-10T22:30:00+08:00")
        self.assertEqual(rc, 0, err)
        lines = [x for x in out.splitlines() if x.strip()]
        self.assertEqual(len(lines), 1)
        self.assertIn("提前提醒", out)
        self.assertNotIn("到点提醒项", out)
        self.assertEqual(self.window("early")["fireCount"], 0)

    def test_only_normal_hit(self):
        self._routine(with_pre=False)
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-10T22:30:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("到点提醒项", out)
        self.assertEqual(self.window("due")["fireCount"], 1)


class TestDdlLadder(RtcCase):
    """FR-1.5 截止阶梯：24h/12h 各响一次，跨日不补响，重复 due 不重复投递。"""

    def setUp(self):
        super().setUp()
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "draft",
                "label": "写报告",
                "start": "20:00",
                "end": "20:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "dueDate": "2026-12-02",
                "validFrom": "2026-11-30",
                "validUntil": "2026-12-02",
                "ddlLadder": ["24h", "12h"],
            }
        ]
        self.write_routine(r)

    def audit(self) -> list[dict]:
        import rtc_db as state_db

        return state_db.read_audit(self.ws)

    def test_non_overlapping_36h_ladder_does_not_consume_regular_slot(self):
        # 截止 12-02 20:00 的 36h 点 = 12-01 08:00，与当天 20:00 常规槽不重叠。
        r = json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))
        r["alarmWindows"][0]["ddlLadder"] = ["36h"]
        (self.ws / "rules" / "routines.json").write_text(json.dumps(r, ensure_ascii=False), encoding="utf-8")

        self.cli("plan", now="2026-12-01T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-12-01T08:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("截止前 36h", out)
        self.assertEqual(self.window("draft")["fireCount"], 0, "非重叠阶梯不能提前吃掉常规槽")

        rc, out, err = self.cli("due", now="2026-12-01T20:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotEqual(out, "", "20:00 常规槽必须照常响")
        self.assertEqual(self.window("draft")["fireCount"], 1)
        self.assertEqual([a["action"] for a in self.audit()].count("due-fire"), 1)

    def test_ladder_two_points_once_each_cross_day(self):
        # 截止日 2026-12-02 20:00；24h 点 = 12-01 20:00，12h 点 = 12-02 08:00。
        self.cli("plan", now="2026-12-01T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-12-01T20:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("截止前 24h", out)

        for hhmm in ("20:05", "20:10"):
            rc, out, _ = self.cli("due", now=f"2026-12-01T{hhmm}:00+08:00")
            self.assertEqual(out, "", f"{hhmm} 不该再投 24h 阶梯")

        self.cli("plan", now="2026-12-02T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-12-02T08:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("截止前 12h", out)
        rc, out, _ = self.cli("due", now="2026-12-02T08:05:00+08:00")
        self.assertEqual(out, "", "12h 阶梯只响一次")

        rc, out, err = self.cli("due", now="2026-12-02T20:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("最后一天", out, "阶梯不含到点本身，截止日晚到点照常")

        ladder = [a for a in self.audit() if a["action"] == "due-ladder"]
        self.assertEqual(len(ladder), 2, "每个阶梯点恰好一条投递记录")
        self.assertEqual(sorted(a["reason"] for a in ladder), ["12h", "24h"])
        self.assertEqual([a["action"] for a in self.audit()].count("due-fire"), 1)
        con = sqlite3.connect(self.ws / "state" / "history.db")
        kinds = [r[0] for r in con.execute("SELECT kind FROM events WHERE kind='ladder'")]
        self.assertEqual(len(kinds), 2, "history 里阶梯事件要可区分")

    def test_stale_ladder_point_not_refired_next_day(self):
        self.cli("plan", now="2026-12-01T06:00:00+08:00")
        self.cli("due", now="2026-12-01T20:00:00+08:00")
        self.cli("plan", now="2026-12-02T06:00:00+08:00")
        rc, out, _ = self.cli("due", now="2026-12-02T07:00:00+08:00")
        self.assertNotIn("截止前", out, "昨天的 24h 点不在今天补响")

    def test_ladder_requires_due_date(self):
        r = base_routine()
        r["alarmWindows"][0]["ddlLadder"] = ["24h", "12h"]
        self.write_routine(r)
        rc, _, err = self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.assertEqual(rc, 3, err)


class TestPolicyValidation(RtcCase):
    """提前量 / 阶梯时长的形状校验。"""

    def _plan(self, window: dict) -> tuple[int, str]:
        r = base_routine()
        r["alarmWindows"] = [window]
        self.write_routine(r)
        rc, _, err = self.cli("plan", now="2026-11-10T06:00:00+08:00")
        return rc, err

    def test_bad_pre_remind_shape_rejected(self):
        rc, err = self._plan(
            {
                "id": "w",
                "label": "x",
                "start": "07:00",
                "end": "07:25",
                "intervalMin": 5,
                "expectFires": 6,
                "preRemind": "30",
            }
        )
        self.assertEqual(rc, 3, err)

    def test_day_unit_rejected(self):
        rc, err = self._plan(
            {
                "id": "w",
                "label": "x",
                "start": "07:00",
                "end": "07:25",
                "intervalMin": 5,
                "expectFires": 6,
                "preRemind": "1d",
            }
        )
        self.assertEqual(rc, 3, err)

    def test_duplicate_ladder_labels_rejected(self):
        rc, err = self._plan(
            {
                "id": "w",
                "label": "x",
                "start": "20:00",
                "end": "20:15",
                "intervalMin": 5,
                "expectFires": 1,
                "dueDate": "2026-12-02",
                "ddlLadder": ["12h", "12h"],
            }
        )
        self.assertEqual(rc, 3, err)

    @unittest.skipUnless(HAVE_JSONSCHEMA, "本解释器没有 jsonschema")
    def test_schema_accepts_policy_fields(self):
        import jsonschema

        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        good = base_routine()
        good["alarmWindows"][0].update({"preRemind": "1h"})
        errs = list(jsonschema.Draft202012Validator(schema).iter_errors(good))
        self.assertEqual(errs, [], f"合法 preRemind 不该被拒：{errs[:1]}")


class TestOldConfigUnchanged(RtcCase):
    """旧配置（不含新字段）：账本形状与输出都不允许变。"""

    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())

    def test_state_has_no_policy_keys(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        w = self.window("wake")
        for key in ("preRemind", "ddlLadder", "preRemindFiredAt", "ladderFired"):
            self.assertNotIn(key, w, f"旧配置窗口不该出现 {key}")

    def test_normal_output_has_no_policy_suffix(self):
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-10T07:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("提前提醒", out)
        self.assertNotIn("截止前", out)


class TestNowContext(RtcCase):
    """每轮权威时间注入（issue #143）：重启后不许拿历史里的旧日期当今天。"""

    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())

    def test_context_reports_now_and_plan(self):
        self.cli("plan", now="2026-12-05T06:00:00+08:00")
        rc, out, err = self.cli("status", "--context", now="2026-12-05T09:30:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("2026-12-05T09:30:00+08:00", out)
        self.assertIn("周六", out, "注入必须带星期，模型不能自己数")
        self.assertIn("planDate=2026-12-05", out)
        self.assertIn("planKind=weekend", out)
        self.assertIn("禁止从对话历史", out, "注入必须附硬规则，否则历史旧日期照样能盖过它")
        self.assertNotIn("跨日", out, "账本不是今天的才提示跨日")

    def test_cross_day_notice_when_ledger_stale(self):
        self.cli("plan", now="2026-12-05T06:00:00+08:00")
        rc, out, err = self.cli("status", "--context", now="2026-12-06T09:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("planDate=2026-12-05（已过期）", out)
        self.assertIn("[RTC 跨日]", out)
        self.assertIn("今天已是 2026-12-06", out)

    def test_context_without_ledger_still_answers_time(self):
        rc, out, err = self.cli("status", "--context", now="2026-12-05T09:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("planDate=无账本", out)
        self.assertIn("2026-12-05T09:00:00+08:00", out)

    def test_context_with_corrupt_ledger_still_answers_time(self):
        bad = db_ledger_file(self.ws)
        bad.write_text("{ broken", encoding="utf-8")
        rc, out, err = self.cli("status", "--context", now="2026-12-05T09:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("2026-12-05T09:00:00+08:00", out)
        self.assertIn("[RTC 告警]", out, "账本坏了要显式标注计划不可用，不能静默冒充有效计划")
        self.assertEqual(bad.read_text(encoding="utf-8"), "{ broken", "坏账本原样保留，注入不许顺手修")

    def test_context_is_read_only(self):
        self.cli("plan", now="2026-12-05T06:00:00+08:00")
        before = db_ledger_file(self.ws).read_text(encoding="utf-8")
        self.cli("status", "--context", now="2026-12-05T23:59:00+08:00")
        after = db_ledger_file(self.ws).read_text(encoding="utf-8")
        self.assertEqual(before, after, "每轮都要跑的命令，绝不能写账本")

    def test_context_and_json_are_mutually_exclusive(self):
        rc, out, err = self.cli("status", "--context", "--json", now="2026-12-05T09:00:00+08:00")
        self.assertEqual(rc, 2, "两种输出格式同时给必须由 argparse 拒绝，不能按参数出现顺序静默取其一")
        self.assertIn("not allowed with", err)
        self.assertNotIn("[RTC 时间]", out, "拒绝时不该已经打印了注入块")


class TestRtcNowWarning(RtcCase):
    """RTC_NOW 是本地回放的调试开关，生产开着会让整条链路停在某一天且不报错。

    所以 `status` 必须喊出来（issue #183 ④），但**不许改判定、不许改退出码**。
    """

    TEST_NOW = "2026-11-10T06:00:00+08:00"

    def _cli_env(self, *args, **extra_env):
        env = dict(ENV)
        env.pop("RTC_NOW", None)  # 宿主环境里若残留，本用例自己控制
        env.update(extra_env)
        cmd = [sys.executable, str(RTC), "--workspace", str(self.ws)] + list(args)
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=env)
        return p.returncode, p.stdout, p.stderr

    def test_no_warning_without_rtc_now(self):
        self.write_routine(base_routine())
        self._cli_env("plan", "--now", self.TEST_NOW)
        rc, out, err = self._cli_env("status", "--json")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("rtc_now_warning", json.loads(out), "正常运行时 JSON 不多字段（保持逐字节兼容）")
        rc, out, err = self._cli_env("status")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("RTC_NOW", out)

    def test_json_reports_warning_and_keeps_output(self):
        self.write_routine(base_routine())
        self._cli_env("plan", "--now", self.TEST_NOW)
        rc, out, err = self._cli_env("status", "--json", RTC_NOW=self.TEST_NOW)
        self.assertEqual(rc, 0, "告警不影响退出码")
        data = json.loads(out)
        self.assertIn("调试开关", data["rtc_now_warning"])
        self.assertIn("生产不得开启", data["rtc_now_warning"])
        self.assertEqual(data["planDate"], "2026-11-10", "告警不该污染正常输出")
        self.assertTrue(data["windows"], "窗口列表照常输出")

    def test_text_status_warns_one_line(self):
        self.write_routine(base_routine())
        self._cli_env("plan", "--now", self.TEST_NOW)
        rc, out, err = self._cli_env("status", RTC_NOW="2026-11-10T07:00:00+08:00")
        self.assertEqual(rc, 0, err)
        warnings = [ln for ln in out.splitlines() if "RTC_NOW" in ln]
        self.assertEqual(len(warnings), 1, f"告警应只占一行：{warnings}")
        self.assertIn("生产不得开启", warnings[0])

    def test_status_without_ledger_still_warns(self):
        self.write_routine(base_routine())
        rc, out, err = self._cli_env("status", RTC_NOW=self.TEST_NOW)
        self.assertEqual(rc, 0, err)
        self.assertIn("尚无计划", out)
        self.assertIn("生产不得开启", out)

    def test_context_appends_warning_after_time_block(self):
        """注入块的第一行必须是时间，告警只能追加在最后，不能挤掉权威时间。"""
        self.write_routine(base_routine())
        rc, out, err = self._cli_env("status", "--context", RTC_NOW=self.TEST_NOW)
        self.assertEqual(rc, 0, err)
        lines = [ln for ln in out.strip().splitlines() if ln]
        self.assertTrue(lines[0].startswith("[RTC 时间]"), lines[0])
        self.assertIn("[RTC 规则]", out)
        self.assertTrue(lines[-1].startswith("[RTC 告警]"), lines[-1])
        self.assertIn("生产不得开启", lines[-1])

    def test_context_unchanged_without_rtc_now(self):
        self.write_routine(base_routine())
        rc, out, err = self._cli_env("status", "--context", "--now", self.TEST_NOW)
        self.assertEqual(rc, 0, err)
        self.assertNotIn("RTC_NOW", out)
        self.assertTrue(out.strip().splitlines()[-1].startswith("[RTC 规则]"))


class TestCoreBlockingFixes(RtcCase):
    """#362–#365：due 投递通道隔离、ack 有界重读重试、snooze 未来槽、check 终态保护。"""

    def setUp(self):
        super().setUp()
        rtc.set_workspace(self.ws)

    def _write_tea_routine(self):
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "tea",
                "label": "喝茶",
                "start": "15:00",
                "end": "15:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            }
        ]
        self.write_routine(r)

    def _ack_args(self, **over) -> argparse.Namespace:
        base = dict(
            window=None,
            text="好了",
            now="2026-11-13T15:05:00+08:00",
            date=None,
            source=None,
            event_id=None,
            snooze=None,
        )
        base.update(over)
        return argparse.Namespace(**base)

    def _call_ack(self, **over):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = rtc.cmd_ack(self._ack_args(**over))
        return rc, out.getvalue(), err.getvalue()

    def audit_events(self) -> list[dict]:
        import rtc_db as state_db

        return state_db.read_audit(self.ws)

    def intents(self) -> dict:
        import rtc_db as state_db

        return state_db.read_intents(self.ws)

    # ---- #362 ----

    def test_due_cross_day_internal_plan_diagnostics_not_on_stdout(self):
        """#362：跨日 due 内部调用 cmd_plan，周报/备份/自愈诊断不得进投递通道。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-15T06:00:00+08:00")
        # 去掉预排账本，强制 _due_eval 现场调用 cmd_plan
        db_ledger_file(self.ws, "next").unlink(missing_ok=True)
        # 昨天窗口标成 acked，避免 due 自检按 #180 正常投递「昨天没响过」告警，
        # 让本用例只检验 cmd_plan 的诊断没有混进投递通道。
        state = self.state()
        for w in state.get("windows", []):
            w["state"] = "acked"
            w["ackedAt"] = "2026-11-15T07:05:00+08:00"
        db_ledger_file(self.ws).write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        rc, out, err = self.cli("due", now="2026-11-16T00:02:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "", f"due 无命中窗口时 stdout 必须为空，实际：{out!r}")
        self.assertEqual(self.state()["planDate"], "2026-11-16")

    def test_due_self_heal_notice_goes_to_stderr(self):
        """#362：_cmd_due 的自愈 notices 走 stderr，不能混进 due stdout。"""
        self.write_routine(base_routine())
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        rtc.NOTICES.append("⚠️ 自愈提示：昨天有窗口没响过")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = rtc.cmd_due(
                argparse.Namespace(now="2026-11-10T00:02:00+08:00", dry_run=False, bootstrap=False)
            )
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), "", "自愈提示不得投递给用户")
        self.assertIn("自愈提示", err.getvalue())

    # ---- #363 ----

    def test_ack_transient_conflict_retries_then_succeeds(self):
        """#363：瞬时写冲突重读重试后成功，确认不丢。"""
        self._write_tea_routine()
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        orig = rtc.write_alarm_slot
        calls: list[int] = []

        def flaky(slot, data, *, expected_rev=None, expected_digest=None, on_published=None):
            if slot == "current":
                calls.append(int(expected_rev or 0))
                if len(calls) <= 2:
                    raise rtc.Conflict("injected transient conflict")
            return orig(
                slot,
                data,
                expected_rev=expected_rev,
                expected_digest=expected_digest,
                on_published=on_published,
            )

        rtc.write_alarm_slot = flaky
        self.addCleanup(lambda: setattr(rtc, "write_alarm_slot", orig))
        rc, out, err = self._call_ack(window="tea")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "")
        self.assertEqual(len(calls), 3, "两次瞬时冲突后第三次写入成功")
        self.assertEqual(self.window("tea")["state"], "acked")
        self.assertIn("重试", err)
        self.assertEqual(self.intents()["intents"], [], "成功落地后意图清掉")

    def test_ack_conflict_then_concurrent_ack_is_idempotent(self):
        """#363：重试时目标已 acked → 幂等退 0，不 bump rev、不留第二条 history。"""
        self._write_tea_routine()
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        orig = rtc.write_alarm_slot
        calls: list[int] = []

        def concurrent(slot, data, *, expected_rev=None, expected_digest=None, on_published=None):
            if slot == "current":
                calls.append(int(expected_rev or 0))
                if len(calls) == 1:
                    landed = rtc.load_state()
                    assert landed is not None
                    for w in landed["windows"]:
                        if w["id"] == "tea":
                            w["state"] = "acked"
                            w["ackedAt"] = "2026-11-13T15:05:00+08:00"
                    landed["rev"] = int(landed["rev"]) + 1
                    orig("current", landed, expected_rev=expected_rev)
                    raise rtc.Conflict("rev 已变：期望 1，实际 2")
            return orig(
                slot,
                data,
                expected_rev=expected_rev,
                expected_digest=expected_digest,
                on_published=on_published,
            )

        rtc.write_alarm_slot = concurrent
        self.addCleanup(lambda: setattr(rtc, "write_alarm_slot", orig))
        rc, out, err = self._call_ack(window="tea")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "")
        self.assertEqual(len(calls), 1, "并发已确认后不得二次写入")
        self.assertEqual(self.state()["rev"], 2)
        self.assertEqual(self.window("tea")["state"], "acked")
        self.assertEqual(self.intents()["intents"], [], "幂等成功也要清掉确认意图")

    def test_ack_conflict_exhaustion_reports_attempts_and_rev(self):
        """#363：3 次有界重试耗尽 → 退 2，stderr 给尝试次数与最后的 rev，意图保留。"""
        self._write_tea_routine()
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        orig = rtc.write_alarm_slot
        calls: list[int] = []

        def always_conflict(slot, data, *, expected_rev=None, expected_digest=None, on_published=None):
            if slot == "current":
                calls.append(int(expected_rev or 0))
                raise rtc.Conflict("injected permanent conflict")
            return orig(
                slot,
                data,
                expected_rev=expected_rev,
                expected_digest=expected_digest,
                on_published=on_published,
            )

        rtc.write_alarm_slot = always_conflict
        self.addCleanup(lambda: setattr(rtc, "write_alarm_slot", orig))
        rc, out, err = self._call_ack(window="tea")
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertEqual(len(calls), 4, "首次 + 3 次有界重试")
        self.assertIn("最后 rev=1", err)
        self.assertIn("4", err, "诊断须给尝试次数")
        self.assertEqual(len(self.intents()["intents"]), 1)

    def test_ack_retry_pins_same_window_id(self):
        """#363：重试必须按同一 window id 重选，不能改确认到别的在响窗口。"""
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "tea",
                "label": "喝茶",
                "start": "15:00",
                "end": "15:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["好了"],
            },
            {
                "id": "coffee",
                "label": "咖啡",
                "start": "14:50",
                "end": "15:20",
                "intervalMin": 5,
                "expectFires": 7,
                "ackHints": ["好了"],
            },
        ]
        self.write_routine(r)
        self.cli("plan", now="2026-11-13T06:00:00+08:00")
        self.cli("due", now="2026-11-13T15:00:00+08:00")
        orig = rtc.write_alarm_slot
        calls: list[int] = []

        def shift_rank(slot, data, *, expected_rev=None, expected_digest=None, on_published=None):
            if slot == "current":
                calls.append(int(expected_rev or 0))
                if len(calls) == 1:
                    landed = rtc.load_state()
                    assert landed is not None
                    for w in landed["windows"]:
                        if w["id"] == "coffee":
                            w["lastFiredAt"] = "2026-11-13T15:04:00+08:00"
                    orig("current", landed, expected_rev=expected_rev)
                    raise rtc.Conflict("injected transient conflict")
            return orig(
                slot,
                data,
                expected_rev=expected_rev,
                expected_digest=expected_digest,
                on_published=on_published,
            )

        rtc.write_alarm_slot = shift_rank
        self.addCleanup(lambda: setattr(rtc, "write_alarm_slot", orig))
        rc, _, err = self._call_ack()  # 自动挑选，首次选中 tea
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window("tea")["state"], "acked", "重试仍应确认首次选中的 tea")
        self.assertEqual(self.window("coffee")["state"], "ringing", "不得改确认到排名更高的 coffee")

    # ---- #364 ----

    def test_snooze_to_expired_same_day_slot_rejected(self):
        """#364：终态窗口平移后仍已过期 → 退 3 且账本零写入。"""
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "wake",
                "label": "起床",
                "start": "07:00",
                "end": "07:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["起了"],
            }
        ]
        self.write_routine(r)
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T12:30:00+08:00")
        self.assertEqual(self.window("wake")["state"], "never_fired")
        ledger = db_ledger_file(self.ws).read_bytes()
        self.assertEqual(db_rows(self.ws, "intents"), [])

        rc, out, err = self.cli("ack", "--window", "wake", "--snooze", "30", now="2026-11-10T13:00:00+08:00")
        self.assertEqual(rc, 3, err)
        self.assertEqual(out, "")
        self.assertEqual(db_ledger_file(self.ws).read_bytes(), ledger, "拒绝时账本一字未改")
        self.assertFalse(db_intents_file(self.ws).exists(), "拒绝时不得登记确认意图")
        self.assertFalse(any(e["action"] == "snooze" for e in self.audit_events()))

    def test_snooze_accepts_slot_still_covering_future_tick(self):
        """#364：新槽的有效结束点（一次性含 90s 宽限）仍晚于 now 时允许平移。"""
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "wake",
                "label": "起床",
                "start": "07:00",
                "end": "07:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["起了"],
                "oneOff": True,
                "validFrom": "2026-11-10",
                "validUntil": "2026-11-10",
            }
        ]
        self.write_routine(r)
        self.cli("plan", now="2026-11-10T06:00:00+08:00")
        self.cli("due", now="2026-11-10T12:30:00+08:00")
        self.assertEqual(self.window("wake")["state"], "never_fired")
        # +30 分钟后 end=07:55；oneOff 宽限 90s → effective_end=07:56:30 > 07:56
        rc, _, err = self.cli("ack", "--window", "wake", "--snooze", "30", now="2026-11-10T07:56:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window("wake")["start"], "2026-11-10T07:30:00+08:00")

    # ---- #365 ----

    def test_check_all_items_on_cancelled_window_keeps_terminal_state(self):
        """#365：终态 cancelled 窗口不得被 check 复活为 acked / 补写 ackedAt。"""
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "pack",
                "label": "清点并带走",
                "start": "20:00",
                "end": "20:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "checklist": ["电饭煲", "电脑", "被子枕头", "牙膏"],
            }
        ]
        self.write_routine(r)
        self.cli("plan", now="2026-05-12T06:00:00+08:00")
        self.cli("cancel", "--window", "pack", now="2026-05-12T20:00:00+08:00")
        self.assertEqual(self.window("pack")["state"], "cancelled")
        for i in range(1, 5):
            rc, out, err = self.cli(
                "check", "--window", "pack", "--item", str(i), now="2026-05-12T20:05:00+08:00"
            )
            self.assertEqual(rc, 0, err)
            self.assertEqual(out, "")
        w = self.window("pack")
        self.assertEqual(w["state"], "cancelled", "终态不得被 check 改写")
        self.assertIsNone(w["ackedAt"], "终态不得补写 ackedAt")
        self.assertEqual(len(w["checked"]), 4, "勾选记录本身仍可更新")

    def test_check_all_items_on_never_fired_window_keeps_terminal_state(self):
        """#365：never_fired 漏响终态同样不能被全勾复活。"""
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "pack",
                "label": "清点并带走",
                "start": "20:00",
                "end": "20:15",
                "intervalMin": 5,
                "expectFires": 1,
                "ackHints": ["好了"],
                "checklist": ["电饭煲", "电脑", "被子枕头", "牙膏"],
            }
        ]
        self.write_routine(r)
        self.cli("plan", now="2026-05-12T06:00:00+08:00")
        self.cli("due", now="2026-05-12T20:20:00+08:00")
        self.assertEqual(self.window("pack")["state"], "never_fired")
        for i in range(1, 5):
            rc, _, err = self.cli(
                "check", "--window", "pack", "--item", str(i), now="2026-05-12T20:25:00+08:00"
            )
            self.assertEqual(rc, 0, err)
        w = self.window("pack")
        self.assertEqual(w["state"], "never_fired")
        self.assertIsNone(w["ackedAt"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
