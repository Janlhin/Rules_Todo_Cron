#!/usr/bin/env python3
"""issue #94 停摆恢复的确定性回归：写入冲突下的契约与提示可投递性。

复用 test_rtc.py 的工作区夹具思路，但只聚焦恢复路径。
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
import rtc  # noqa: E402
from test_rtc import db_ledger_file  # noqa: E402


def routine() -> dict:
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
            },
            {
                "id": "tea",
                "label": "喝水",
                "start": "12:30",
                "end": "12:40",
                "intervalMin": 5,
                "expectFires": 3,
            },
        ],
        "rollcalls": [],
        "phases": [],
    }


class RecoveryRegression(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-recovery-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(routine(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        rtc.set_workspace(self.ws)

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def prepare_outage(self):
        rtc.cmd_plan(argparse.Namespace(now="2026-11-09T06:00:00+08:00", force=False, for_date=None))
        (self.ws / "state" / "heartbeat.json").write_text(
            json.dumps(
                {
                    "attemptAt": "2026-11-09T12:40:00+08:00",
                    "lastOkAt": "2026-11-09T12:40:00+08:00",
                    "at": "2026-11-09T12:40:00+08:00",
                }
            ),
            encoding="utf-8",
        )

    def run_due(self, now: str, *, bootstrap: bool = False) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = rtc.cmd_due(argparse.Namespace(now=now, bootstrap=bootstrap))
        return rc, out.getvalue(), err.getvalue()

    def events(self, kind: str) -> list[tuple]:
        con = sqlite3.connect(self.ws / "state" / "history.db")
        try:
            return con.execute("SELECT kind, note FROM events WHERE kind=?", (kind,)).fetchall()
        finally:
            con.close()

    def test_recovery_write_conflict_keeps_due_contract(self):
        """恢复归档写入撞 rev 冲突时，due 仍应静默退出 0，不能冒出 exit 2。"""
        self.prepare_outage()
        orig = rtc.write_alarm_slot

        def fake(slot, data, *, expected_rev=None, expected_digest=None, on_published=None):
            if slot == "current" and any(
                h.get("missedReason") == "host_outage" for h in data.get("history", [])
            ):
                raise rtc.Conflict("injected: recovery write conflict")
            return orig(
                slot,
                data,
                expected_rev=expected_rev,
                expected_digest=expected_digest,
                on_published=on_published,
            )

        rtc.write_alarm_slot = fake
        self.addCleanup(lambda: setattr(rtc, "write_alarm_slot", orig))

        rc, out, err = self.run_due("2026-11-11T09:00:00+08:00")
        self.assertEqual(rc, 0, "冲突时 due 必须退出 0，不能把 Conflict 冒到 main 变成 exit 2")
        self.assertEqual(out, "", "冲突时不得投递恢复提示")
        self.assertIn("写入冲突", err)
        self.assertEqual(self.events("recovery"), [], "没写成就不要记 recovery 事件")

    def test_recovery_retries_after_archive_conflict(self):
        """归档冲突时账本尚未推进，下一 tick 仍能重试，不能永久丢掉停摆记录。"""
        self.prepare_outage()
        orig = rtc.write_alarm_slot

        def fake(slot, data, *, expected_rev=None, expected_digest=None, on_published=None):
            if slot == "current" and any(
                h.get("missedReason") == "host_outage" for h in data.get("history", [])
            ):
                raise rtc.Conflict("injected: recovery write conflict")
            return orig(
                slot,
                data,
                expected_rev=expected_rev,
                expected_digest=expected_digest,
                on_published=on_published,
            )

        rtc.write_alarm_slot = fake
        self.addCleanup(lambda: setattr(rtc, "write_alarm_slot", orig))
        rc, out, err = self.run_due("2026-11-11T09:00:00+08:00")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertEqual(self.events("recovery"), [])
        stale = json.loads(db_ledger_file(self.ws).read_text(encoding="utf-8"))
        self.assertEqual(stale["planDate"], "2026-11-09", "归档冲突时 planDate 不应推进")

        # 冲突路径不推进 lastOkAt 之外的账本；下一 tick（超过两个 tick）重试成功
        rtc.write_alarm_slot = orig
        rc, out, err = self.run_due("2026-11-11T09:15:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("刚恢复", out)
        self.assertEqual(len(self.events("recovery")), 1)
        state = json.loads(db_ledger_file(self.ws).read_text(encoding="utf-8"))
        self.assertEqual(state["planDate"], "2026-11-11")
        self.assertTrue(any(h.get("missedReason") == "host_outage" for h in state["history"]))

    def test_recovery_notice_survives_later_write_conflict(self):
        """归档已提交后，后续 fire 写入冲突不应吞掉已经落盘的恢复提示。"""
        self.prepare_outage()
        orig = rtc.write_alarm_slot

        def fake(slot, data, *, expected_rev=None, expected_digest=None, on_published=None):
            if slot == "current" and any(w.get("state") == "ringing" for w in data.get("windows", [])):
                raise rtc.Conflict("injected: fire write conflict")
            return orig(
                slot,
                data,
                expected_rev=expected_rev,
                expected_digest=expected_digest,
                on_published=on_published,
            )

        rtc.write_alarm_slot = fake
        self.addCleanup(lambda: setattr(rtc, "write_alarm_slot", orig))

        rc, out, err = self.run_due("2026-11-11T12:35:00+08:00")
        self.assertEqual(rc, 0)
        self.assertIn("写入冲突", err)
        # 恢复归档确实写成了：事件在、history.db 有 host_outage 行
        self.assertEqual(len(self.events("recovery")), 1)
        con = sqlite3.connect(self.ws / "state" / "history.db")
        try:
            missed = con.execute(
                "SELECT COUNT(*) FROM daily WHERE date='2026-11-10' AND missed='host_outage'"
            ).fetchone()[0]
        finally:
            con.close()
        self.assertEqual(missed, 2, "恢复归档已落盘")
        # 已落盘的恢复提示必须投递；没写成的 fire 不得投递
        self.assertIn("刚恢复", out, "恢复提示已落盘，不能被后续 fire 冲突吞掉")
        self.assertNotIn("喝水 —— 12:35", out, "fire 没写成，不得投递提醒文案")


if __name__ == "__main__":
    unittest.main()
