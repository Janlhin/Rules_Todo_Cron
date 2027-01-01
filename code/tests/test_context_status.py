#!/usr/bin/env python3
"""issue #94：`status --context` 每轮注入状态块的回归。

覆盖：今日概况 / 欠账 / 下一档、坏账本与无账本 fail-open、delivery.log 最新有效
回执（坏行跳过 / 无回执）、恢复三态（正常 / 停摆待 bootstrap / 最近已恢复）、
权威口径与行序、只读保证。

运行：
    python -m unittest discover -s code/tests -p "test_context_status.py" -v
"""

from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

from test_rtc import _CLOCK_STATE_FILES, RtcCase, base_routine, db_insert_events, db_ledger_file  # noqa: E402


class TestContextStatus(RtcCase):
    def _plan_two_windows(self, now: str = "2026-12-05T06:00:00+08:00"):
        routine = base_routine()
        routine["alarmWindows"].append(
            {
                "id": "tea",
                "label": "喝水",
                "start": "12:30",
                "end": "12:40",
                "intervalMin": 5,
                "expectFires": 3,
            }
        )
        self.write_routine(routine)
        self.cli("plan", now=now)

    def _insert_recovery_event(self, ts: str) -> None:
        con = sqlite3.connect(self.ws / "state" / "rtc.db")
        try:
            con.execute(
                "INSERT INTO history_events (ts, date, window_id, item_id, kind, from_date, to_date, "
                "note, actor, source) VALUES (?, ?, ?, ?, 'recovery', NULL, NULL, ?, ?, ?)",
                (ts, ts[:10], "system", None, "host outage recovered", "system", "recovery"),
            )
            con.commit()
        finally:
            con.close()

    def _context(self, now: str = "2026-12-05T09:30:00+08:00"):
        return self.cli("status", "--context", now=now)

    def test_today_profile_owing_and_next(self):
        self._plan_two_windows()
        rc, out, err = self._context()
        self.assertEqual(rc, 0, err)
        self.assertIn("[RTC 概况] 今天 2 个窗口", out)
        self.assertIn("07:00 起床", out)  # 已过未确认
        self.assertIn("12:30 喝水", out)  # 下一档
        self.assertIn("还有", out)

    def test_owing_includes_expired_missed_windows(self):
        self._plan_two_windows()
        state = self.state()
        morning = state["windows"][0]
        morning["state"] = "missed"
        morning["fireCount"] = 2
        morning["missedReason"] = "window_expired"
        db_ledger_file(self.ws).write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        rc, out, err = self._context()
        self.assertEqual(rc, 0, err)
        self.assertIn("[RTC 欠账] 1 条未确认", out)
        self.assertIn("07:00 起床（响 2 次）", out)

    def test_missing_ledger_still_answers_time(self):
        self.write_routine(base_routine())
        rc, out, err = self._context()
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.splitlines()[0].startswith("[RTC 时间]"))
        self.assertIn("无账本", out)

    def test_corrupt_ledger_still_answers_time(self):
        self.write_routine(base_routine())
        from test_rtc import db_write_state

        db_write_state(self.ws, {"rev": 1, "windows": []})
        con = sqlite3.connect(self.ws / "state" / "rtc.db")
        try:
            con.execute("UPDATE alarm_slots SET payload='{ broken' WHERE slot='current'")
            con.commit()
        finally:
            con.close()
        rc, out, err = self._context()
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.splitlines()[0].startswith("[RTC 时间]"))
        self.assertIn("[RTC 告警]", out)

    def test_delivery_latest_valid_and_bad_row_skipped(self):
        self._plan_two_windows()
        ok_row = {
            "at": "2026-12-05T08:00:00+08:00",
            "window": "wake",
            "target": "hermes",
            "result": "ok",
            "error": None,
        }
        fail_row = {
            "at": "2026-12-05T08:05:00+08:00",
            "window": "tea",
            "target": "hermes",
            "result": "fail",
            "error": "iLink ret=-2 session not ready",
        }
        db_insert_events(self.ws, "delivery_receipts", [ok_row, fail_row])
        con = sqlite3.connect(self.ws / "state" / "rtc.db")
        try:
            con.execute("INSERT INTO delivery_receipts(payload) VALUES('{ this is not json')")
            con.commit()
        finally:
            con.close()
        rc, out, err = self._context()
        self.assertEqual(rc, 0, err)
        self.assertIn("2026-12-05T08:05:00+08:00", out)
        self.assertIn("tea", out)
        self.assertIn("result=fail", out)
        self.assertIn("session not ready", out)
        self.assertIn("回执可能过期", out)

    def test_delivery_no_receipt(self):
        self._plan_two_windows()
        rc, out, err = self._context()
        self.assertEqual(rc, 0, err)
        self.assertIn("无回执", out)

    def test_recovery_normal(self):
        self._plan_two_windows()
        (self.ws / "state" / "heartbeat.json").write_text(
            json.dumps(
                {
                    "attemptAt": "2026-12-05T09:25:00+08:00",
                    "lastOkAt": "2026-12-05T09:25:00+08:00",
                    "at": "2026-12-05T09:25:00+08:00",
                }
            ),
            encoding="utf-8",
        )
        rc, out, err = self._context()
        self.assertEqual(rc, 0, err)
        self.assertIn("正常：心跳新鲜，无停摆记录", out)

    def test_recovery_stale_outage(self):
        self._plan_two_windows()
        state = self.state()
        state["planDate"] = "2026-12-03"
        db_ledger_file(self.ws).write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        (self.ws / "state" / "heartbeat.json").write_text(
            json.dumps(
                {
                    "attemptAt": "2026-12-03T12:40:00+08:00",
                    "lastOkAt": "2026-12-03T12:40:00+08:00",
                    "at": "2026-12-03T12:40:00+08:00",
                }
            ),
            encoding="utf-8",
        )
        rc, out, err = self._context()
        self.assertEqual(rc, 0, err)
        self.assertIn("检测到停摆待 bootstrap", out)
        self.assertIn("账本停在 2026-12-03", out)

    def test_recovery_recent(self):
        self._plan_two_windows()
        self._insert_recovery_event("2026-12-05T09:00:00+08:00")
        rc, out, err = self._context()
        self.assertEqual(rc, 0, err)
        self.assertIn("最近已恢复（2026-12-05T09:00:00+08:00）", out)

    def test_recovery_current_ledger_without_heartbeat_not_fresh_claim(self):
        self._plan_two_windows()
        (self.ws / "state" / "heartbeat.json").unlink(missing_ok=True)
        rc, out, err = self._context()
        self.assertEqual(rc, 0, err)
        self.assertIn("账本已是今天，无心跳记录", out)
        self.assertNotIn("心跳新鲜", out)

    def test_recovery_current_ledger_with_stale_heartbeat_is_not_outage(self):
        self._plan_two_windows()
        (self.ws / "state" / "heartbeat.json").write_text(
            json.dumps(
                {
                    "attemptAt": "2026-12-05T06:00:00+08:00",
                    "lastOkAt": "2026-12-05T06:00:00+08:00",
                    "at": "2026-12-05T06:00:00+08:00",
                }
            ),
            encoding="utf-8",
        )
        rc, out, err = self._context()
        self.assertEqual(rc, 0, err)
        self.assertIn("账本已是今天（心跳较旧，同日稀疏 tick 不算停摆）", out)
        self.assertNotIn("检测到停摆待 bootstrap", out)
        self.assertNotIn("心跳新鲜", out)

    def test_context_readonly_after_plan(self):
        self._plan_two_windows()
        readonly_row = {
            "at": "2026-12-05T08:00:00+08:00",
            "window": "wake",
            "target": "hermes",
            "result": "ok",
            "error": None,
        }
        db_insert_events(self.ws, "delivery_receipts", [readonly_row])
        self._insert_recovery_event("2026-12-05T09:00:00+08:00")
        before = {
            str(p.relative_to(self.ws)): p.read_bytes()
            for p in self.ws.rglob("*")
            if p.is_file() and p.name not in _CLOCK_STATE_FILES
        }
        rc, out, err = self._context()
        self.assertEqual(rc, 0, err)
        after = {
            str(p.relative_to(self.ws)): p.read_bytes()
            for p in self.ws.rglob("*")
            if p.is_file() and p.name not in _CLOCK_STATE_FILES
        }
        self.assertEqual(before, after)

    def test_authority_lines_and_order(self):
        self._plan_two_windows()
        rc, out, err = self._context()
        self.assertEqual(rc, 0, err)
        lines = [ln for ln in out.strip().splitlines() if ln]
        self.assertTrue(lines[0].startswith("[RTC 时间]"))
        self.assertTrue(lines[-1].startswith("[RTC 规则]"))
        self.assertIn("本块为实时权威", out)
        self.assertIn("禁止凭对话历史或长期记忆回答", out)
        self.assertIn("RTC 易变状态不得写入长期记忆，旧记忆失效", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
