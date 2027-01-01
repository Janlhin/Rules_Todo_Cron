#!/usr/bin/env python3
"""issue #208：时基回读审计（``state/time-read.jsonl``）的回归测试。

覆盖：
- ``rtc.py now`` 每次调用追加一条 schema 固定的记录（source=rtc_now、stale_ms=0）；
- ``--caller`` 落痕；`--now` 假时间回归；
- ``time-read`` 登记 system_date / context_inferred；context_inferred 偏差为 0 被拒；
- 偏差计算与排版（±、时 / 分、超 5 分钟才亮告警）；
- ``status`` 人读 + JSON 当日违规计数；缺文件 / 坏行不崩；
- 晚报时基自检行正常 / 违规两种形态；早报与跟进不出该行。
"""

from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_core as core  # noqa: E402
import rtc_timeread as timeread  # noqa: E402
from test_rtc import RtcCase, base_routine, db_insert_events, db_rows  # noqa: E402

NOW = "2026-12-07T20:08:00+08:00"
YESTERDAY = "2026-12-06T20:08:00+08:00"
CONTEXT_TODAY = "2026-12-07T07:35:00+08:00"
CONTEXT_YESTERDAY = "2026-12-06T07:35:00+08:00"


class TestNowAppendsLog(RtcCase):
    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())

    def _rows(self) -> list[dict]:
        return db_rows(self.ws, "time_read_events")

    def test_now_appends_one_line_per_call(self):
        rc1, out1, err1 = self.cli("now", now=NOW)
        rc2, out2, err2 = self.cli("now", now=NOW)
        self.assertEqual(rc1, 0, err1)
        self.assertEqual(rc2, 0, err2)
        rows = self._rows()
        self.assertEqual(len(rows), 2, "每次 rtc.py now 必须追加一条记录")
        expected = {
            "schemaVersion",
            "id",
            "timestamp",
            "severityText",
            "severityNumber",
            "body",
            "component",
            "attributes",
            "at",
            "source",
            "value",
            "stale_ms",
            "caller",
        }
        for row in rows:
            self.assertEqual(set(row), expected, "schema 字段必须恰好信封 + 旧键投影")
            self.assertEqual(row["source"], "rtc_now")
            self.assertEqual(row["stale_ms"], 0)
            self.assertEqual(row["caller"], timeread.CALLER_ADHOC)
            self.assertEqual(row["value"], NOW)
            self.assertEqual(row["at"], NOW)

    def test_now_caller_recorded(self):
        rc, _, err = self.cli("now", "--caller", "evening-report", now=NOW)
        self.assertEqual(rc, 0, err)
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["caller"], "evening-report")

    def test_now_fake_time_regression(self):
        rc, out, err = self.cli("now", "--json", now=NOW)
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertIn("clock", data)
        rows = self._rows()
        self.assertEqual(rows[0]["value"], NOW, "假时间必须原样落痕，不被本机时钟覆盖")

    def test_now_without_frozen_time_still_records(self):
        # 不喂 --now：走真实时钟路径，记录仍要落一条，写失败也不许崩。
        rc, _, err = self.cli("now")
        self.assertEqual(rc, 0, err)


class TestTimeReadCommand(RtcCase):
    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())

    def _rows(self) -> list[dict]:
        return db_rows(self.ws, "time_read_events")

    def test_system_date_recorded(self):
        rc, _, err = self.cli(
            "time-read",
            "--source",
            "system_date",
            "--value",
            NOW,
            "--caller",
            "early-report",
            "--now",
            NOW,
        )
        self.assertEqual(rc, 0, err)
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "system_date")
        self.assertEqual(rows[0]["stale_ms"], 0)
        self.assertEqual(rows[0]["caller"], "early-report")

    def test_context_inferred_zero_stale_rejected(self):
        rc, _, err = self.cli(
            "time-read",
            "--source",
            "context_inferred",
            "--value",
            CONTEXT_TODAY,
            "--stale-ms",
            "0",
            "--now",
            NOW,
        )
        self.assertEqual(rc, 3, "context_inferred 偏差为 0 必须拒绝")
        self.assertIn("非零", err)
        self.assertEqual(self._rows(), [], "拒绝时不得留下半截记录")

    def test_context_inferred_nonzero_stale_accepted(self):
        rc, _, err = self.cli(
            "time-read",
            "--source",
            "context_inferred",
            "--value",
            CONTEXT_TODAY,
            "--stale-ms",
            "45180000",
            "--now",
            NOW,
        )
        self.assertEqual(rc, 0, err)
        rows = self._rows()
        self.assertEqual(rows[0]["stale_ms"], 45180000)

    def test_self_check_computes_deviation(self):
        rc, _, err = self.cli(
            "time-read",
            "--source",
            "context_inferred",
            "--value",
            CONTEXT_TODAY,
            "--self-check",
            "--now",
            NOW,
        )
        self.assertEqual(rc, 0, err)
        rows = self._rows()
        stale = rows[0]["stale_ms"]
        self.assertGreater(stale, 0)
        self.assertEqual(timeread.format_deviation(stale), "+12h33m")

    def test_unknown_source_rejected(self):
        rc, _, err = self.cli("time-read", "--source", "bogus", "--value", NOW, "--now", NOW)
        self.assertNotEqual(rc, 0)
        self.assertEqual(self._rows(), [])


class TestStatusViolationCount(RtcCase):
    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())
        self.cli("plan", now=NOW)

    def _seed(self) -> None:
        # 今日两条违规 + 昨天一条违规 + 今日一条 system_date（不计入违规）。
        self.cli(
            "time-read",
            "--source",
            "context_inferred",
            "--value",
            CONTEXT_TODAY,
            "--self-check",
            "--now",
            NOW,
        )
        self.cli(
            "time-read",
            "--source",
            "context_inferred",
            "--value",
            CONTEXT_TODAY,
            "--self-check",
            "--now",
            NOW,
        )
        self.cli(
            "time-read",
            "--source",
            "context_inferred",
            "--value",
            CONTEXT_YESTERDAY,
            "--self-check",
            "--now",
            YESTERDAY,
        )
        self.cli(
            "time-read",
            "--source",
            "system_date",
            "--value",
            NOW,
            "--now",
            NOW,
        )

    def test_status_json_and_human_count_today_violations(self):
        self._seed()
        rc, out, err = self.cli("status", "--json", now=NOW)
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["time_read_violations_today"], 2)

        rc, out, err = self.cli("status", now=NOW)
        self.assertEqual(rc, 0, err)
        self.assertIn("当日上下文推断 2 次", out)

    def test_missing_log_does_not_crash(self):
        rc, out, err = self.cli("status", "--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["time_read_violations_today"], 0)

    def test_malformed_log_lines_skipped(self):
        import rtc_db as state_db

        state_db.prepare_write(self.ws).close()
        con = state_db.connect(self.ws, write=True)
        assert con is not None
        con.execute(
            "INSERT INTO time_read_events(payload) VALUES(?)",
            ("这不是 JSON",),
        )
        con.execute(
            "INSERT INTO time_read_events(payload) VALUES(?)",
            (json.dumps({"source": "context_inferred", "at": NOW}),),
        )
        con.execute("INSERT INTO time_read_events(payload) VALUES(?)", ("{bad",))
        con.close()
        rc, out, err = self.cli("status", "--json", now=NOW)
        self.assertEqual(rc, 0, err)
        # 坏行跳过；唯一可解析的今日违规计入 1 条。
        self.assertEqual(json.loads(out)["time_read_violations_today"], 1)


class TestDeviationFormat(unittest.TestCase):
    def test_deviation_sign_and_value(self):
        now = datetime.fromisoformat(NOW)
        old = datetime.fromisoformat(CONTEXT_TODAY)
        self.assertEqual(timeread.deviation_ms(old, now), 45180000)
        # 被判断的时刻比权威时间新 → 偏差为负。
        future = datetime.fromisoformat("2026-12-07T20:16:00+08:00")
        self.assertEqual(timeread.deviation_ms(future, now), -480000)

    def test_format_deviation(self):
        self.assertEqual(timeread.format_deviation(45180000), "+12h33m")
        self.assertEqual(timeread.format_deviation(-480000), "-8m")
        self.assertEqual(timeread.format_deviation(300000), "+5m")


class TestEveningDigestLines(RtcCase):
    def _routine(self) -> dict:
        r = base_routine()
        r["alarmWindows"] = [
            {
                "id": "follow",
                "label": "助理跟进",
                "start": "15:00",
                "end": "15:04",
                "intervalMin": 5,
                "expectFires": 1,
                "format": "follow",
            },
            {
                "id": "evening",
                "label": "助理总结",
                "start": "19:00",
                "end": "19:04",
                "intervalMin": 5,
                "expectFires": 1,
                "format": "summary",
            },
        ]
        return r

    def test_follow_digest_has_no_timebase_line(self):
        self.write_routine(self._routine())
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-17T15:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("时基", out, "跟进播报不允许出时基自检行")

    def test_summary_digest_has_timebase_before_selfcheck(self):
        self.write_routine(self._routine())
        self.cli("plan", now="2026-11-17T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2026-11-17T19:00:00+08:00")
        self.assertEqual(rc, 0, err)
        lines = out.splitlines()
        tb = next(i for i, line in enumerate(lines) if "时基" in line)
        sc = next(i for i, line in enumerate(lines) if line.startswith("⏰ 今日闹钟："))
        self.assertLess(tb, sc, "时基行必须排在「今日闹钟」自检行之前")
        self.assertIn("本次已回读", lines[tb])
        self.assertIn("当日违规 0 次", lines[tb])

    def test_evening_timebase_normal_line_exact(self):
        now = datetime.fromisoformat(NOW)
        line = timeread.evening_timebase_line(now=now, recalled=True, violation_count=0)
        self.assertEqual(
            line,
            "🕐 时基：rtc now = 2026-12-07 20:08（本次已回读）｜当日违规 0 次",
        )

    def test_evening_timebase_violation_line_exact(self):
        now = datetime.fromisoformat(NOW)
        ctx = datetime.fromisoformat(CONTEXT_TODAY)
        line = timeread.evening_timebase_line(
            now=now, recalled=False, violation_count=2, context_value=ctx, stale_ms=45180000
        )
        self.assertEqual(
            line,
            "🕐 时基：⚠️ 本次未回读权威时间，沿用上下文时间 2026-12-07 07:35（偏差 +12h33m）｜当日违规 2 次",
        )

    def test_violation_line_under_threshold_omits_warning(self):
        now = datetime.fromisoformat(NOW)
        ctx = datetime.fromisoformat("2026-12-07T20:05:00+08:00")
        line = timeread.evening_timebase_line(
            now=now, recalled=False, violation_count=1, context_value=ctx, stale_ms=180000
        )
        self.assertNotIn("⚠️", line)
        self.assertNotIn("偏差", line)
        self.assertIn("沿用上下文时间 2026-12-07 20:05", line)


class TestRecordValidation(RtcCase):
    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())
        core.set_workspace(self.ws)

    def test_invalid_source_rejected(self):
        with self.assertRaises(core.Validation):
            timeread.record(
                at=datetime.fromisoformat(NOW),
                source="bogus",
                value=datetime.fromisoformat(NOW),
                stale_ms=0,
                caller="ad-hoc",
            )
        self.assertEqual(db_rows(self.ws, "time_read_events"), [])

    def test_invalid_caller_rejected(self):
        with self.assertRaises(core.Validation):
            timeread.record(
                at=datetime.fromisoformat(NOW),
                source="system_date",
                value=datetime.fromisoformat(NOW),
                stale_ms=0,
                caller="nobody",
            )

    def test_context_inferred_zero_rejected(self):
        with self.assertRaises(core.Validation):
            timeread.record(
                at=datetime.fromisoformat(NOW),
                source="context_inferred",
                value=datetime.fromisoformat(CONTEXT_TODAY),
                stale_ms=0,
                caller="evening-report",
            )

    def test_violation_line_without_context_value_rejected(self):
        with self.assertRaises(core.Validation):
            timeread.evening_timebase_line(now=datetime.fromisoformat(NOW), recalled=False, violation_count=1)


class TestRealRecordTimestampAndDbSync(RtcCase):
    """#370 真实 record() 写入的 RFC 9557 [IANA] 违规统计；#367 rtc.db 同步。"""

    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())
        core.set_workspace(self.ws)

    def test_violation_count_today_with_real_record_iana_annotation(self):
        import io
        from contextlib import redirect_stderr
        from zoneinfo import ZoneInfo

        import rtc_db as state_db

        tz = ZoneInfo("Asia/Shanghai")
        now = datetime(2026, 12, 7, 20, 8, 0, tzinfo=tz)
        value = datetime(2026, 12, 7, 7, 35, 0, tzinfo=tz)
        payload = timeread.record(
            at=now,
            source=timeread.SOURCE_CONTEXT,
            value=value,
            stale_ms=45180000,
            caller=timeread.CALLER_EVENING,
        )
        self.assertIn("[Asia/Shanghai]", payload["timestamp"])
        self.assertEqual(timeread.violation_count_today(now), 1)
        db_rows = state_db.read_time_read(self.ws)
        self.assertEqual(len(db_rows), 1)
        self.assertEqual(db_rows[0]["source"], timeread.SOURCE_CONTEXT)

        from test_rtc import db_events_file

        db_events_file(self.ws, "time_read_events").unlink()
        db_insert_events(self.ws, "time_read_events", [dict(payload, at="not-a-timestamp")])
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(timeread.violation_count_today(now), 0)
        self.assertIn("无法解析", err.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
