#!/usr/bin/env python3
"""#248 复核：ny-dst 重复事件 / 闰日 / DST 凌晨 02:30 的确定性回归用例。

三个疑点逐一钉死在当前 main 上的真实行为（全部在隔离临时工作区运行，不碰真实状态）：

1. L2 常驻重复事件（WEEKLY / MONTHLY / YEARLY）在 America/New_York 跨日、跨月、
   跨年以及春/秋 DST 切换前后按本地墙钟持续复发，``list`` / ``plan`` / ``due`` 一致；
   已迁移（JSCalendar 真相）与无 X-RTC 扩展的普通 ICS 迁移同样保留规则。
2. 闰日纪念（2028-02-29、2032-02-29、2036-02-29）只在真实闰日出现，不平移到
   2/28 或 3/1；RRULE 展开与 occurrence 投影口径一致。
3. DST 凌晨 02:30：春切空档墙钟在 JSCalendar 对象层按 time-model §6 明确拒绝
   （E_GAP），RRULE 跳过空档且不消耗 COUNT；非跳变日的 02:30 一次性预约与
   一次性窗口都正常落库并投递。旧时刻表一次性窗口沿用 timezone.md §6 的
   ``fold=0`` 口径（墙钟保留、按切换后偏移投递），与对象层口径分开钉死。

运行：
    python -m unittest discover -s code/tests -p "test_issue248_recurrence_dst.py" -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_events as events  # noqa: E402
import rtc_jscalendar as jsc  # noqa: E402
import rtc_migrate as migrate  # noqa: E402
import rtc_occurrence as occurrence  # noqa: E402
import rtc_rrule as rrule  # noqa: E402

NY_NAME = "America/New_York"
RTC = REPO / "code" / "rtc.py"
ENV = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")
U_LEAP = "43dda72e-7771-4bb2-9e55-294f4ea58bd1@rtc-kit"


def _uid() -> str:
    return f"{uuid.uuid4()}@rtc-kit"


def _routine() -> dict[str, object]:
    return {
        "version": 1,
        "timezone": NY_NAME,
        "tzOffset": None,
        "dateTypes": {"workday": [1, 2, 3, 4, 5], "weekend": [0, 6], "holidayOverrides": []},
        "alarmWindows": [],
        "rollcalls": [],
        "phases": [],
    }


class Issue248Case(unittest.TestCase):
    def setUp(self) -> None:
        try:
            self.ny = ZoneInfo(NY_NAME)
        except ZoneInfoNotFoundError:
            self.skipTest("需要 tzdata 才能验证真实 DST 切换")
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-issue248-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(_routine(), ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.ws, ignore_errors=True)

    def cli(self, *args: str) -> tuple[int, str, str]:
        p = subprocess.run(
            [sys.executable, str(RTC), "--workspace", str(self.ws), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=ENV,
        )
        return p.returncode, p.stdout, p.stderr

    def create(
        self, uid: str, title: str, start: str, end: str, rrule_text: str, now: str
    ) -> tuple[int, str, str]:
        return self.cli(
            "create",
            "--uid",
            uid,
            "--title",
            title,
            "--start",
            start,
            "--end",
            end,
            "--rrule",
            rrule_text,
            "--now",
            now,
        )

    def listed(self, day: str, uid: str) -> list[str]:
        """统一折算到事件所在纽约时区再比（一次性事件在 list 出口以 UTC 渲染）。"""
        rc, out, err = self.cli("list", "--date", day, "--json")
        self.assertEqual(rc, 0, err)
        return [
            datetime.fromisoformat(str(item["start"])).astimezone(self.ny).isoformat()
            for item in json.loads(out)["items"]
            if item.get("uid") == uid
        ]

    def plan(self, now: str) -> list[dict[str, object]]:
        rc, _, err = self.cli("plan", "--now", now)
        self.assertEqual(rc, 0, err)
        path = self.ws / "state" / "alarms.json"
        return list(json.loads(path.read_text(encoding="utf-8")).get("windows", []))

    def due(self, now: str) -> tuple[int, str, str]:
        return self.cli("due", "--now", now)

    def assert_fires(self, day: str, expected: str, label: str, plan_now: str, uid: str) -> None:
        with self.subTest(day=day):
            self.assertEqual(self.listed(day, uid), [expected], "list 未按本地墙钟展开该次 occurrence")
            wins = [w for w in self.plan(plan_now) if w.get("label") == label]
            self.assertEqual([w["start"] for w in wins], [expected], "plan 未把该次 occurrence 落账")
            rc, out, err = self.due(expected)
            self.assertEqual(rc, 0, err)
            self.assertIn(label, out, "due 未投递该次 occurrence")


class TestRecurringL2NY(Issue248Case):
    """疑点 1：L2 常驻重复事件首次出现后未再复发。"""

    def test_weekly_recurs_across_both_dst_switches_and_new_year(self) -> None:
        uid = _uid()
        rc, _, err = self.create(
            uid,
            "周会",
            "2026-03-02T09:00:00-05:00",
            "2026-03-02T09:15:00-05:00",
            "FREQ=WEEKLY;BYDAY=MO",
            "2026-03-01T00:00:00-05:00",
        )
        self.assertEqual(rc, 0, err)
        cases = [
            ("2026-03-02", "2026-03-02T09:00:00-05:00", "2026-03-02T06:00:00-05:00"),
            ("2026-03-09", "2026-03-09T09:00:00-04:00", "2026-03-09T06:00:00-04:00"),
            ("2026-10-26", "2026-10-26T09:00:00-04:00", "2026-10-26T06:00:00-04:00"),
            ("2026-11-02", "2026-11-02T09:00:00-05:00", "2026-11-02T06:00:00-05:00"),
            ("2027-01-04", "2027-01-04T09:00:00-05:00", "2027-01-04T06:00:00-05:00"),
        ]
        for day, expected, plan_now in cases:
            self.assert_fires(day, expected, "周会", plan_now, uid)

    def test_monthly_recurs_across_months_and_dst(self) -> None:
        uid = _uid()
        rc, _, err = self.create(
            uid,
            "月会",
            "2026-12-01T09:00:00-05:00",
            "2026-12-01T09:15:00-05:00",
            "FREQ=MONTHLY;BYMONTHDAY=1",
            "2026-11-30T00:00:00-05:00",
        )
        self.assertEqual(rc, 0, err)
        cases = [
            ("2027-01-01", "2027-01-01T09:00:00-05:00", "2027-01-01T06:00:00-05:00"),
            ("2027-03-01", "2027-03-01T09:00:00-05:00", "2027-03-01T06:00:00-05:00"),
            ("2027-04-01", "2027-04-01T09:00:00-04:00", "2027-04-01T06:00:00-04:00"),
            ("2027-11-01", "2027-11-01T09:00:00-04:00", "2027-11-01T06:00:00-04:00"),
            ("2027-12-01", "2027-12-01T09:00:00-05:00", "2027-12-01T06:00:00-05:00"),
            ("2028-02-01", "2028-02-01T09:00:00-05:00", "2028-02-01T06:00:00-05:00"),
        ]
        for day, expected, plan_now in cases:
            self.assert_fires(day, expected, "月会", plan_now, uid)

    def test_yearly_recurs_across_years(self) -> None:
        uid = _uid()
        rc, _, err = self.create(
            uid,
            "周年纪念",
            "2028-02-29T11:00:00-05:00",
            "2028-02-29T11:15:00-05:00",
            "FREQ=YEARLY",
            "2028-02-01T00:00:00-05:00",
        )
        self.assertEqual(rc, 0, err)
        for year in (2028, 2032, 2036):
            self.assert_fires(
                f"{year}-02-29",
                f"{year}-02-29T11:00:00-05:00",
                "周年纪念",
                f"{year}-02-29T06:00:00-05:00",
                uid,
            )

    def test_migrated_workspace_keeps_recurrence_and_local_wall_clock(self) -> None:
        weekly, monthly = _uid(), _uid()
        self.assertEqual(
            self.create(
                weekly,
                "周会",
                "2026-03-02T09:00:00-05:00",
                "2026-03-02T09:15:00-05:00",
                "FREQ=WEEKLY;BYDAY=MO",
                "2026-03-01T00:00:00-05:00",
            )[0],
            0,
        )
        self.assertEqual(
            self.create(
                monthly,
                "月会",
                "2026-12-01T09:00:00-05:00",
                "2026-12-01T09:15:00-05:00",
                "FREQ=MONTHLY;BYMONTHDAY=1",
                "2026-11-30T00:00:00-05:00",
            )[0],
            0,
        )
        migrate.jsc_apply_migration(self.ws, dry_run=False)
        self.assert_fires(
            "2027-01-04", "2027-01-04T09:00:00-05:00", "周会", "2027-01-04T06:00:00-05:00", weekly
        )
        self.assert_fires(
            "2027-04-01", "2027-04-01T09:00:00-04:00", "月会", "2027-04-01T06:00:00-04:00", monthly
        )

    def test_plain_ics_without_rtc_kind_keeps_leap_day_recurrence_after_migration(self) -> None:
        calendar = self.ws / "calendar"
        calendar.mkdir()
        (calendar / "2028.ics").write_text(
            "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\n"
            f"UID:{U_LEAP}\nSUMMARY:leap\n"
            "DTSTART;TZID=America/New_York:20280229T110000\n"
            "DTEND;TZID=America/New_York:20280229T111500\n"
            "RRULE:FREQ=YEARLY;COUNT=3\nEND:VEVENT\nEND:VCALENDAR\n",
            encoding="utf-8",
            newline="\r\n",
        )
        migrate.jsc_apply_migration(self.ws, dry_run=False)
        for year in (2028, 2032, 2036, 2040):
            with self.subTest(year=year):
                wins = [
                    w
                    for w in self.plan(f"{year}-02-29T06:00:00-05:00")
                    if w.get("id") == U_LEAP.split("@")[0]
                ]
                self.assertEqual(len(wins), int(year in (2028, 2032, 2036)))
                if year in (2028, 2032, 2036):
                    self.assertEqual(wins[0]["start"], f"{year}-02-29T11:00:00-05:00")


class TestLeapDay(Issue248Case):
    """疑点 2：闰日纪念在 RRULE 展开与 occurrence 投影中的行为。"""

    def test_rrule_expands_only_real_leap_days_in_new_york(self) -> None:
        dtstart = datetime(2028, 2, 29, 11, 0, tzinfo=self.ny)
        out = rrule.expand_occurrences(
            dtstart,
            rrule.parse_rrule("FREQ=YEARLY"),
            datetime(2028, 1, 1, tzinfo=self.ny),
            datetime(2037, 1, 1, tzinfo=self.ny),
        )
        self.assertEqual(
            [o.isoformat() for o in out],
            [
                "2028-02-29T11:00:00-05:00",
                "2032-02-29T11:00:00-05:00",
                "2036-02-29T11:00:00-05:00",
            ],
        )

    def test_occurrence_projection_on_2028_2032_2036_only(self) -> None:
        ev = {
            "uid": U_LEAP,
            "kind": "recurring",
            "start": "2028-02-29T11:00:00-05:00",
            "end": "2028-02-29T11:15:00-05:00",
            "rrule": "FREQ=YEARLY",
            "tzid": NY_NAME,
            "status": "scheduled",
            "aliases": ["leap"],
        }
        # L1 #414：事件账本是 state/rtc.db 的 events 表（旧 state/events.json 已不读）。
        events.save_events(self.ws, {"version": 1, "events": [ev], "aliases": {"leap": U_LEAP}})
        days = [
            ("2028-02-28", []),
            ("2028-02-29", ["2028-02-29T11:00:00-05:00"]),
            ("2029-02-28", []),
            ("2032-02-28", []),
            ("2032-02-29", ["2032-02-29T11:00:00-05:00"]),
            ("2036-02-29", ["2036-02-29T11:00:00-05:00"]),
        ]
        for day, expected in days:
            with self.subTest(day=day):
                d = date.fromisoformat(day)
                now = datetime.combine(d, datetime.min.time(), tzinfo=self.ny)
                wins = occurrence.occurrence_windows(self.ws, self.ny, d, now)
                self.assertEqual([w["start"] for w in wins], expected)


class TestDst0230Appointment(Issue248Case):
    """疑点 3：DST 凌晨 02:30 预约与一次性窗口。"""

    def test_spring_gap_rejected_with_e_gap_by_object_layer(self) -> None:
        for wall in ("2026-03-08T02:30:00", "2027-03-14T02:30:00"):
            with self.subTest(wall=wall):
                ev = {
                    "@type": "Event",
                    "uid": _uid(),
                    "start": wall,
                    "timeZone": NY_NAME,
                    "title": "春切空档预约",
                }
                for call in (jsc.validate_event, jsc.format_rfc9557):
                    with self.assertRaises(jsc.JSCalendarError) as ctx:
                        call(ev)
                    self.assertEqual(ctx.exception.code, jsc.E_GAP)
                with self.assertRaises(jsc.JSCalendarError) as ctx2:
                    jsc.to_jscalendar(uid=str(ev["uid"]), start=wall, time_zone=NY_NAME)
                self.assertEqual(ctx2.exception.code, jsc.E_GAP)

    def test_fall_back_overlap_rejected_with_e_overlap(self) -> None:
        ev = {"@type": "Event", "uid": _uid(), "start": "2027-11-07T01:30:00", "timeZone": NY_NAME}
        with self.assertRaises(jsc.JSCalendarError) as ctx:
            jsc.validate_event(ev)
        self.assertEqual(ctx.exception.code, jsc.E_OVERLAP)

    def test_recurring_0230_skips_gap_without_consuming_count(self) -> None:
        start = datetime(2027, 3, 7, 2, 30, tzinfo=self.ny)
        out = rrule.expand_occurrences(start, rrule.parse_rrule("FREQ=WEEKLY;COUNT=3"))
        self.assertEqual(
            [o.isoformat() for o in out],
            [
                "2027-03-07T02:30:00-05:00",
                "2027-03-21T02:30:00-04:00",
                "2027-03-28T02:30:00-04:00",
            ],
        )

    def test_once_0230_appointment_on_non_transition_days_lands_and_delivers(self) -> None:
        cases = [
            ("2027-03-07", "-05:00", "2027-03-07T02:30:00-05:00"),
            ("2027-03-21", "-04:00", "2027-03-21T02:30:00-04:00"),
        ]
        for day, off, expected in cases:
            with self.subTest(day=day):
                uid = _uid()
                rc, out, err = self.cli(
                    "create",
                    "--uid",
                    uid,
                    "--title",
                    "凌晨预约",
                    "--start",
                    f"{day}T02:30:00{off}",
                    "--end",
                    f"{day}T03:00:00{off}",
                    "--now",
                    "2027-03-01T10:00:00-05:00",
                )
                self.assertEqual(rc, 0, err)
                self.assertIn(f"{expected}[{NY_NAME}]", out)
                self.assertEqual(self.listed(day, uid), [expected])
                d = date.fromisoformat(day)
                projected = occurrence.occurrence_windows(
                    self.ws, self.ny, d, datetime.combine(d, datetime.min.time(), tzinfo=self.ny)
                )
                self.assertEqual([w["start"] for w in projected], [expected])
                wins = [w for w in self.plan(f"{day}T01:00:00{off}") if w.get("label") == "凌晨预约"]
                self.assertEqual([w["start"] for w in wins], [expected])
                rc2, out2, err2 = self.due(expected)
                self.assertEqual(rc2, 0, err2)
                self.assertIn("凌晨预约", out2)

    def test_once_window_0230_non_transition_day_lands_and_delivers(self) -> None:
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "oneoff-0230",
            "--label",
            "一次性凌晨窗口",
            "--start",
            "02:30",
            "--end",
            "02:40",
            "--interval",
            "5",
            "--oneoff",
            "--date",
            "2027-03-21",
            "--ack",
            "知道了",
        )
        self.assertEqual(rc, 0, err)
        wins = [w for w in self.plan("2027-03-21T01:00:00-04:00") if w.get("label") == "一次性凌晨窗口"]
        self.assertEqual([w["start"] for w in wins], ["2027-03-21T02:30:00-04:00"])
        rc2, out2, err2 = self.due("2027-03-21T02:30:00-04:00")
        self.assertEqual(rc2, 0, err2)
        self.assertIn("一次性凌晨窗口", out2)

    def test_once_window_gap_day_follows_legacy_fold0_contract(self) -> None:
        # 旧时刻表一次性窗口沿用 docs/timezone.md §6 的 fold=0 口径（墙钟保留），
        # 与对象层 time-model §6 的 E_GAP 明确拒绝是两条并存口径。
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "oneoff-gap",
            "--label",
            "空档凌晨窗口",
            "--start",
            "02:30",
            "--end",
            "02:40",
            "--interval",
            "5",
            "--oneoff",
            "--date",
            "2027-03-14",
            "--ack",
            "知道了",
        )
        self.assertEqual(rc, 0, err)
        wins = [w for w in self.plan("2027-03-14T01:00:00-05:00") if w.get("label") == "空档凌晨窗口"]
        self.assertEqual([w["start"] for w in wins], ["2027-03-14T02:30:00-05:00"])
        rc2, out2, err2 = self.due("2027-03-14T03:30:00-04:00")
        self.assertEqual(rc2, 0, err2)
        self.assertIn("空档凌晨窗口", out2)


if __name__ == "__main__":
    unittest.main()
