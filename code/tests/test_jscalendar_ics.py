#!/usr/bin/env python3
"""#182 P3 回归：JSCalendar（RFC 8984）↔ ICS（RFC 5545）双向转换。

覆盖：字段往返、跨时区 / DST 偏移、未知属性保留、与既有 ``rtc_ics`` 导出契约兼容、
UTC 事件、STATUS 映射、RRULE 往返、折行 / CRLF / 无 BOM、契约拒绝路径。

零第三方运行时依赖；复用 ``rtc_ics`` 既有折行 / 转义 / VTIMEZONE 原语。运行：

    python code/tests/test_jscalendar_ics.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
import rtc_ics as ics  # noqa: E402
import rtc_jscalendar as jsc  # noqa: E402
import rtc_jscalendar_ics as conv  # noqa: E402

NY = "America/New_York"
SH = "Asia/Shanghai"


def _event(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "@type": "Event",
        "uid": "wake-20261207@rtc-kit",
        "start": "2026-12-07T07:00:00",
        "timeZone": SH,
    }
    base.update(over)
    return base


def _parse_one(text: str) -> dict[str, object]:
    events = conv.from_ics(text)
    assert len(events) == 1, f"期望 1 条事件，实际 {len(events)}"
    return events[0]


class RoundtripFieldsCase(unittest.TestCase):
    def test_core_fields_survive_round_trip(self):
        ev = _event(
            duration="PT25M",
            title="起床例会",
            description="站着开，过一遍昨天遗留",
            status="tentative",
            recurrenceRules=[{"frequency": "weekly", "byDay": ["MO", "WE", "FR"]}],
            **{"x-rtc:expectFires": 6, "x-rtc:ackPolicy": "required"},
        )
        back = _parse_one(conv.to_ics([ev]))

        self.assertEqual(back["uid"], ev["uid"])
        self.assertEqual(back["start"], ev["start"])
        self.assertEqual(back["timeZone"], ev["timeZone"])
        self.assertEqual(back["duration"], ev["duration"])
        self.assertEqual(back["title"], ev["title"])
        self.assertEqual(back["description"], ev["description"])
        self.assertEqual(back["status"], ev["status"])
        self.assertEqual(back["recurrenceRules"], ev["recurrenceRules"])
        self.assertEqual(back["x-rtc:expectFires"], 6)
        self.assertEqual(back["x-rtc:ackPolicy"], "required")

    def test_sidecar_standard_keys_survive_round_trip(self):
        ev = _event(
            privacy="private",
            alerts=[{"action": "display", "trigger": "-PT15M", "relatedTo": "start"}],
            recurrenceOverrides={"2026-12-08T07:00:00": {"status": "cancelled"}},
        )
        back = _parse_one(conv.to_ics([ev]))
        self.assertEqual(back["privacy"], "private")
        self.assertEqual(back["alerts"], ev["alerts"])
        self.assertEqual(back["recurrenceOverrides"], ev["recurrenceOverrides"])

    def test_zero_duration_omits_dtend(self):
        text = conv.to_ics([_event()])
        self.assertNotIn("DTEND:", text)
        back = _parse_one(text)
        self.assertNotIn("duration", back)


class DstTimezoneCase(unittest.TestCase):
    def test_vtimezone_carries_real_dst_offsets(self):
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo(NY)
        except Exception:  # pragma: no cover - 本机缺 tzdata 时跳过
            self.skipTest("需要 tzdata 才能验证真实 DST 切换")

        winter = _event(uid="w-ny-winter", start="2026-01-05T08:00:00", timeZone=NY)
        summer = _event(uid="w-ny-summer", start="2026-07-06T08:00:00", timeZone=NY)
        text = conv.to_ics([winter, summer])

        self.assertIn("TZID:America/New_York", text)
        # 冬季 EST -05:00，夏季 EDT -04:00：标准 / 夏令标签不能写反。
        self.assertIn("TZOFFSETTO:-0500", text)
        self.assertIn("TZOFFSETTO:-0400", text)
        self.assertIn("BEGIN:DAYLIGHT", text)
        self.assertIn("BEGIN:STANDARD", text)

    def test_wall_clock_and_tzid_preserved_across_seasons(self):
        for start in ("2026-01-05T08:00:00", "2026-07-06T08:00:00"):
            ev = _event(start=start, timeZone=NY, duration="PT30M")
            back = _parse_one(conv.to_ics([ev]))
            self.assertEqual(back["start"], start)
            self.assertEqual(back["timeZone"], NY)
            self.assertEqual(back["duration"], "PT30M")

    def test_shanghai_no_dst_offset_stable(self):
        ev = _event(duration="PT25M")
        text = conv.to_ics([ev])
        self.assertIn("DTSTART;TZID=Asia/Shanghai:20261207T070000", text)
        self.assertIn("DTEND;TZID=Asia/Shanghai:20261207T072500", text)


class UnknownPropertyCase(unittest.TestCase):
    def test_foreign_property_preserved_in_unknown(self):
        old = {
            "uid": "foreign-1@rtc-kit",
            "kind": "once",
            "start": "2026-11-18T07:00:00+08:00",
            "end": "2026-11-18T07:25:00+08:00",
            "rrule": None,
            "owner": "self",
            "deadline": None,
            "status": "scheduled",
            "reminderPolicy": {"preRemind": None, "ddlLadder": None, "snooze": None},
            "aliases": ["wake"],
            "summary": "起床",
            "categories": ["routine"],
            "tzid": SH,
            "dtstamp": "20261118T000000Z",
            "unknown": ["X-OTHER:42", "X-VENDOR:keep"],
        }
        text = ics.render_calendar([old], year=2026)
        back = _parse_one(text)
        unknown = back["x-rtc:unknown"]
        self.assertIn("X-OTHER:42", unknown)
        self.assertIn("X-VENDOR:keep", unknown)


class CompatIcsCase(unittest.TestCase):
    def test_to_ics_output_parses_with_existing_ics_parser(self):
        ev = _event(duration="PT25M", title="起床", recurrenceRules=[{"frequency": "daily", "count": 30}])
        text = conv.to_ics([ev])
        legacy = ics.parse_events(text)
        self.assertEqual(len(legacy), 1)
        self.assertEqual(legacy[0]["uid"], ev["uid"])
        self.assertEqual(legacy[0]["summary"], "起床")
        self.assertIn("DTSTART;TZID=Asia/Shanghai:20261207T070000", text)

    def test_categories_keep_list_items_and_escaped_commas(self):
        ev = _event(**{"x-rtc:categories": ["工作,生活", "学习"]})
        back = _parse_one(conv.to_ics([ev]))
        self.assertEqual(back["x-rtc:categories"], ["工作,生活", "学习"])

    def test_existing_ics_render_reads_back_via_converter(self):
        old = {
            "uid": "legacy-1@rtc-kit",
            "kind": "once",
            "start": "2026-11-18T07:00:00+08:00",
            "end": "2026-11-18T07:25:00+08:00",
            "rrule": None,
            "owner": "other:alice",
            "deadline": "2026-12-01",
            "status": "done",
            "reminderPolicy": {"preRemind": 15, "ddlLadder": None, "snooze": None},
            "aliases": ["standup"],
            "summary": "站会",
            "categories": ["work"],
            "tzid": SH,
            "dtstamp": "20261118T000000Z",
        }
        text = ics.render_calendar([old], year=2026)
        back = _parse_one(text)
        self.assertEqual(back["uid"], old["uid"])
        self.assertEqual(back["title"], "站会")
        self.assertEqual(back["start"], "2026-11-18T07:00:00")
        self.assertEqual(back["timeZone"], SH)
        self.assertEqual(back["x-rtc:owner"], "other:alice")
        self.assertEqual(back["x-rtc:deadline"], "2026-12-01")
        self.assertEqual(back["x-rtc:aliases"], ["standup"])
        self.assertEqual(back["x-rtc:categories"], ["work"])


class UtcCase(unittest.TestCase):
    def test_utc_event_round_trips_without_timezone(self):
        ev = _event(uid="u-utc", start="2026-12-07T12:00:00Z")
        ev.pop("timeZone")
        text = conv.to_ics([ev])
        self.assertIn("DTSTART:20261207T120000Z", text)
        back = _parse_one(text)
        self.assertEqual(back["start"], "2026-12-07T12:00:00Z")
        self.assertNotIn("timeZone", back)


class CreatedUpdatedCase(unittest.TestCase):
    def test_created_updated_round_trip_and_idempotence(self):
        ev = _event(
            created="2026-01-01T00:00:00Z",
            updated="2026-01-02T03:04:05Z",
        )
        text = conv.to_ics([ev])
        # RFC 5545 ICS 出口：紧凑 UTC；JSCalendar 对象层：扩展 UTCDateTime。
        self.assertIn("CREATED:20260101T000000Z", text)
        self.assertIn("LAST-MODIFIED:20260102T030405Z", text)
        self.assertIn("DTSTAMP:20260102T030405Z", text)
        back = _parse_one(text)
        self.assertEqual(back["created"], ev["created"])
        self.assertEqual(back["updated"], ev["updated"])
        self.assertEqual(conv.to_ics([back]), text)

    def test_created_updated_read_from_external_ics(self):
        text = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//R//C\r\nCALSCALE:GREGORIAN\r\n"
            "BEGIN:VEVENT\r\nUID:ext-stamp@rtc-kit\r\nDTSTAMP:20260102T030405Z\r\n"
            "DTSTART;TZID=Asia/Shanghai:20261207T070000\r\n"
            "CREATED:20260101T000000Z\r\nLAST-MODIFIED:20260102T030405Z\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        back = _parse_one(text)
        self.assertEqual(back["created"], "2026-01-01T00:00:00Z")
        self.assertEqual(back["updated"], "2026-01-02T03:04:05Z")
        jsc.validate_event(back)


class StatusMappingCase(unittest.TestCase):
    def test_status_to_ics_and_back(self):
        for status, ics_status in [
            ("confirmed", "CONFIRMED"),
            ("cancelled", "CANCELLED"),
            ("tentative", "TENTATIVE"),
        ]:
            text = conv.to_ics([_event(status=status)])
            self.assertIn(f"STATUS:{ics_status}", text, status)
            back = _parse_one(text)
            self.assertEqual(back["status"], status)

    def test_legacy_cancelled_status_recovered(self):
        old = {
            "uid": "c-1@rtc-kit",
            "kind": "once",
            "start": "2026-11-18T07:00:00+08:00",
            "end": "2026-11-18T07:25:00+08:00",
            "rrule": None,
            "owner": "self",
            "deadline": None,
            "status": "cancelled",
            "reminderPolicy": {"preRemind": None, "ddlLadder": None, "snooze": None},
            "aliases": [],
            "summary": "取消的事",
            "categories": [],
            "tzid": SH,
            "dtstamp": "20261118T000000Z",
        }
        back = _parse_one(ics.render_calendar([old], year=2026))
        self.assertEqual(back["status"], "cancelled")
        self.assertEqual(back["x-rtc:status"], "cancelled")


class RruleRoundtripCase(unittest.TestCase):
    def test_weekly_by_day(self):
        ev = _event(recurrenceRules=[{"frequency": "weekly", "byDay": ["MO", "WE", "FR"]}])
        text = conv.to_ics([ev])
        self.assertIn("RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR", text)
        back = _parse_one(text)
        self.assertEqual(back["recurrenceRules"], [{"frequency": "weekly", "byDay": ["MO", "WE", "FR"]}])

    def test_monthly_by_month_day(self):
        ev = _event(recurrenceRules=[{"frequency": "monthly", "byMonthDay": [1, -1], "interval": 2}])
        back = _parse_one(conv.to_ics([ev]))
        self.assertEqual(
            back["recurrenceRules"],
            [{"frequency": "monthly", "byMonthDay": [1, -1], "interval": 2}],
        )

    def test_daily_count_until(self):
        ev = _event(recurrenceRules=[{"frequency": "daily", "count": 30}])
        back = _parse_one(conv.to_ics([ev]))
        self.assertEqual(back["recurrenceRules"], [{"frequency": "daily", "count": 30}])


class FoldingCase(unittest.TestCase):
    def test_long_summary_folded_crlf_no_bom(self):
        ev = _event(title="日程" * 28)
        text = conv.to_ics([ev])
        self.assertNotEqual(text.encode("utf-8")[:3], b"\xef\xbb\xbf", "不允许 UTF-8 BOM")
        self.assertIn("\r\n", text, "行尾必须是 CRLF")
        lines = text.split("\r\n")
        folded = [ln for ln in lines if ln[:1] in (" ", "\t")]
        self.assertTrue(folded, "长 SUMMARY 必须被折行，续行以空格开头")
        back = _parse_one(text)
        self.assertEqual(back["title"], "日程" * 28)

    def test_empty_calendar_header(self):
        text = conv.to_ics([])
        self.assertTrue(text.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertIn("VERSION:2.0", text)
        self.assertTrue(text.rstrip("\r\n").endswith("END:VCALENDAR"))


class ValidationFailureCase(unittest.TestCase):
    def test_local_start_without_timezone_rejected(self):
        ev = _event()
        ev.pop("timeZone")
        with self.assertRaisesRegex(conv.IcsConversionError, "timeZone"):
            conv.to_ics([ev])

    def test_floating_dtstart_rejected_on_read(self):
        text = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//R//C\r\nCALSCALE:GREGORIAN\r\n"
            "BEGIN:VEVENT\r\nUID:x@rtc-kit\r\nDTSTAMP:20261118T000000Z\r\n"
            "DTSTART:20261118T070000\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        with self.assertRaisesRegex(conv.IcsConversionError, "TZID"):
            conv.from_ics(text)

    def test_invalid_event_does_not_serialize(self):
        ev = _event(title="")
        with self.assertRaises(jsc.JSCalendarError):
            conv.to_ics([ev])


if __name__ == "__main__":
    unittest.main()
