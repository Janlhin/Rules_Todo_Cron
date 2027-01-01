#!/usr/bin/env python3
"""RFC 5545 导出栈回归（只写：VEVENT / VTODO、折行转义、VTIMEZONE，#417）。

零外部依赖，临时工作区。运行：
    python -m unittest code.tests.test_ics_p2 -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
import rtc_ics as ics  # noqa: E402


def make_event(**over: object) -> dict:
    ev: dict = {
        "uid": "11111111-2222-4333-8888-999999999999@rtc-kit",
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
        "tzid": None,
        "dtstamp": "20261118T000000Z",
    }
    ev.update(over)
    return ev


def _unfold(text: str) -> list[str]:
    """测试侧折行还原（仅断言导出文本用，不属生产解析栈）。"""
    lines: list[str] = []
    for raw in text.replace("\r\r\n", "\r\n").split("\r\n"):
        if raw[:1] == " " and lines:
            lines[-1] += raw[1:]
        else:
            lines.append(raw)
    return lines


def _prop_line(vevent: list[str], prefix: str) -> str:
    for line in vevent:
        if line.startswith(prefix + ":"):
            return line
    raise AssertionError(f"VEVENT 里没有 {prefix} 行")


class EscapingFoldingCase(unittest.TestCase):
    def test_special_chars_escaped(self):
        ev = make_event(summary="开会, 讨论; 项目\\路径\n第二行内容")
        text = ics.render_calendar([ev], year=2026)
        self.assertIn(r"SUMMARY:开会\, 讨论\; 项目\\路径\n第二行内容", text)
        self.assertNotIn("BEGIN:VEVENT\r\nUID:injected", text)

    def test_categories_and_aliases_escaped(self):
        ev = make_event(categories=["工作,生活", "学习;甲"], aliases=["a,b", "c;d"])
        text = ics.render_calendar([ev], year=2026)
        self.assertIn("CATEGORIES:工作\\,生活,学习\\;甲", text)
        self.assertIn("X-RTC-ALIASES:a\\,b,c\\;d", text)

    def test_status_mapping_to_ics(self):
        for status, ics_status in [
            ("done", "CONFIRMED"),
            ("cancelled", "CANCELLED"),
            ("scheduled", "CONFIRMED"),
            ("ringing", "CONFIRMED"),
            ("missed", "CONFIRMED"),
        ]:
            text = ics.render_calendar([make_event(status=status)], year=2026)
            self.assertIn(f"STATUS:{ics_status}", text, status)
            self.assertIn(f"X-RTC-STATUS:{status}", text)

    def test_vevent_never_emits_todo_status_values(self):
        """VEVENT 的 STATUS 不许出现 COMPLETED —— 那是 VTODO 语义（RFC 5545 §3.8.1.11）。"""
        for status in ("done", "cancelled", "scheduled", "ringing", "missed", "unknown"):
            text = ics.render_calendar([make_event(status=status)], year=2026)
            self.assertNotIn("STATUS:COMPLETED", text, f"{status} 不该写出 VTODO 的状态值")
            self.assertNotIn("STATUS:NEEDS-ACTION", text, status)
            self.assertNotIn("STATUS:IN-PROCESS", text, status)

    def test_unknown_properties_only_safe_x_lines(self):
        ev = make_event(unknown=["X-RTC-EXTRA:keep-me", "X-OTHER:42", "BEGIN:VEVENT", "UID:fake"])
        lines = ics.event_to_vevent(ev)
        self.assertIn("X-RTC-EXTRA:keep-me", lines)
        self.assertIn("X-OTHER:42", lines)
        self.assertEqual(lines.count("BEGIN:VEVENT"), 1)
        self.assertNotIn("UID:fake", lines)
        # 整日历渲染对结构行 fail-closed（#342/#352）。
        with self.assertRaises(ics.IcsError):
            ics.render_calendar([ev], year=2026)

    def test_long_summary_folded_at_75_octets(self):
        # 中文 3 字节/字；28 个字远超 75 octet，必然触发折行。
        ev = make_event(summary="日程" * 28)
        text = ics.render_calendar([ev], year=2026)
        lines = text.split("\r\n")
        folded = [ln for ln in lines if ln[:1] in (" ", "\t")]
        self.assertTrue(folded, "长 SUMMARY 必须被折行，续行以空格开头")
        for ln in lines:
            self.assertLessEqual(len(ln.encode("utf-8")), 75, ln)
        self.assertIn("SUMMARY:" + "日程" * 28, _unfold(text))

    def test_crlf_no_bom_and_vcalendar_header(self):
        text = ics.render_calendar([make_event()], year=2026)
        self.assertNotEqual(text.encode("utf-8")[:3], b"\xef\xbb\xbf", "不允许 UTF-8 BOM")
        self.assertIn("\r\n", text, "行尾必须是 CRLF")
        self.assertTrue(text.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertIn("VERSION:2.0", text)
        self.assertIn(f"PRODID:{ics.PRODID}", text)
        self.assertIn("CALSCALE:GREGORIAN", text)
        self.assertTrue(text.rstrip("\r\n").endswith("END:VCALENDAR"))

    def test_uid_crlf_is_escaped_not_injected(self):
        ev = make_event(uid="u1\r\nBEGIN:VEVENT\r\nUID:injected")
        text = ics.render_calendar([ev], year=2026)
        lines = _unfold(text)
        self.assertEqual(lines.count("BEGIN:VEVENT"), 1)
        self.assertEqual(lines.count("END:VEVENT"), 1)
        self.assertIn(r"UID:u1\nBEGIN:VEVENT\nUID:injected", lines)

    def test_structural_fields_reject_crlf_and_nul(self):
        with self.assertRaises(ics.IcsError):
            ics.render_calendar([make_event(rrule="FREQ=DAILY\r\nBEGIN:VEVENT\r\nUID:injected")], year=2026)
        with self.assertRaises(ics.IcsError):
            bad_unknown = ["X-OTHER:ok\r\nBEGIN:VEVENT\r\nUID:injected"]
            ics.render_calendar([make_event(unknown=bad_unknown)], year=2026)
        with self.assertRaises(ics.IcsError):
            ics.render_calendar([make_event(summary="含 NUL\x00字符")], year=2026)
        with self.assertRaises(ics.IcsError):
            ics.fold("UID:x\r\nBEGIN:VEVENT")
        with self.assertRaises(ics.IcsError):
            ics._validate_tzid("Asia/Shanghai\r\nBEGIN:VEVENT")

    def test_quoted_param_split(self):
        name, params, value = ics._split_property(
            'ATTACH;FMTTYPE="text/plain;charset=utf-8";VALUE=URI:https://example.com/a.ics'
        )
        self.assertEqual(name, "ATTACH")
        self.assertEqual(params["FMTTYPE"], "text/plain;charset=utf-8")
        self.assertEqual(params["VALUE"], "URI")
        self.assertEqual(value, "https://example.com/a.ics")


class TimezoneSerializationCase(unittest.TestCase):
    def test_dtstamp_always_utc_compact(self):
        """DTSTAMP 必须是 RFC 5545 的 UTC 紧凑格式，不能带小数秒或 +08:00 偏移。"""
        ev = make_event(dtstamp="2026-12-05T08:25:00.147658+08:00")
        text = ics.render_calendar([ev], year=2026)
        self.assertIn("DTSTAMP:20261205T002500Z", text)
        self.assertNotRegex(text, r"^DTSTAMP:.*\+08:00$", text)

    def test_vtimezone_matches_real_dst_direction(self):
        """南北半球的 STANDARD/DAYLIGHT 不能写反，偏移必须与真实切换一致。"""
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo("America/New_York")
            ZoneInfo("Australia/Sydney")
            ZoneInfo("Africa/Casablanca")
        except Exception:  # pragma: no cover - 本机缺 tzdata 时跳过
            self.skipTest("需要 tzdata 才能验证真实 DST 切换")

        ny = "\n".join(ics._vtimezone_lines("America/New_York", 2026))
        self.assertIn("BEGIN:DAYLIGHT", ny)
        # 春季是 02:00 EST 跳到 03:00 EDT；DTSTART 必须写切换前的 02:00，
        # 配合 TZOFFSETFROM:-0500 才是 07:00Z。写 03:00 会晚一小时。
        self.assertIn("DTSTART:20260308T020000", ny)
        self.assertIn("TZOFFSETFROM:-0500", ny)
        self.assertIn("TZOFFSETTO:-0400", ny)
        self.assertIn("RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU", ny)
        self.assertIn("BEGIN:STANDARD", ny)
        self.assertIn("DTSTART:20261101T020000", ny)
        self.assertIn("RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU", ny)

        syd = "\n".join(ics._vtimezone_lines("Australia/Sydney", 2026))
        self.assertIn("BEGIN:STANDARD", syd)
        self.assertIn("DTSTART:20260405T030000", syd)
        self.assertIn("TZOFFSETFROM:+1100", syd)
        self.assertIn("TZOFFSETTO:+1000", syd)
        self.assertIn("BEGIN:DAYLIGHT", syd)
        # 南半球春季同样是 02:00 AEST 跳到 03:00 AEDT。
        self.assertIn("DTSTART:20261004T020000", syd)
        self.assertIn("TZOFFSETFROM:+1000", syd)
        self.assertIn("TZOFFSETTO:+1100", syd)

        # 摩洛哥 1 月和 7 月都是 +01:00，但 2/3/9 月各有一次真实切换；
        # 不能用「1 月 == 7 月」把它当成固定区。
        mor = "\n".join(ics._vtimezone_lines("Africa/Casablanca", 2026))
        self.assertIn("DTSTART:20260215T030000", mor)
        self.assertIn("DTSTART:20260322T020000", mor)
        self.assertIn("DTSTART:20260920T020000", mor)
        self.assertNotIn("DTSTART:20260101T000000", mor, "摩洛哥被误判成固定 +01:00 时区")
        self.assertGreaterEqual(mor.count("BEGIN:STANDARD") + mor.count("BEGIN:DAYLIGHT"), 3)

    def test_vtimezone_in_render_calendar_and_tzid_properties(self):
        ev = make_event(tzid="Asia/Shanghai")
        text = ics.render_calendar([ev], year=2026)
        self.assertIn("BEGIN:VTIMEZONE", text)
        self.assertIn("TZID:Asia/Shanghai", text)
        self.assertIn("DTSTART;TZID=Asia/Shanghai:20261118T070000", text)
        self.assertIn("DTEND;TZID=Asia/Shanghai:20261118T072500", text)
        self.assertIn("X-RTC-TZID:Asia/Shanghai", text)

    def test_utc_and_fixed_offset_dt_paths(self):
        ev = make_event(
            start="2026-11-18T07:00:00+00:00",
            end="2026-11-18T07:15:00+00:00",
            tzid="UTC",
        )
        lines = ics.event_to_vevent(ev)
        self.assertEqual(_prop_line(lines, "DTSTART"), "DTSTART:20261118T070000Z")
        self.assertEqual(_prop_line(lines, "DTEND"), "DTEND:20261118T071500Z")

        ev = make_event(
            start="2026-11-18T15:00:00",
            end="2026-11-18T15:30:00",
            tzOffset="+08:00",
        )
        lines = ics.event_to_vevent(ev)
        self.assertEqual(_prop_line(lines, "DTSTART"), "DTSTART:20261118T070000Z")
        self.assertEqual(_prop_line(lines, "DTEND"), "DTEND:20261118T073000Z")


class VtodoExportCase(unittest.TestCase):
    def test_task_to_vtodo_statuses_due_category_and_rrule(self):
        rows = [
            {
                "id": "td-1",
                "title": "开会, 讨论; 项目",
                "status": "open",
                "due_date": "2026-12-20",
                "category": "工作;甲",
                "updated_ts": "2026-12-01T01:02:03+08:00",
            },
            {
                "id": "td-2",
                "title": "完成",
                "status": "done",
                "done_ts": "2026-12-01T02:03:04+08:00",
                "updated_ts": "2026-12-01T02:03:04+08:00",
            },
            {"id": "td-3", "title": "跳过", "status": "skipped", "updated_ts": "2026-12-01T01:02:03+08:00"},
            {
                "id": "td-daily-standup",
                "title": "站会",
                "status": "open",
                "updated_ts": "2026-12-01T01:02:03+08:00",
            },
        ]
        text = ics.render_tasks_calendar(rows)
        lines = _unfold(text)
        self.assertTrue(text.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertIn("METHOD:PUBLISH", lines)
        self.assertIn("UID:td-1@rtc-kit", lines)
        self.assertIn(r"SUMMARY:开会\, 讨论\; 项目", lines)
        self.assertIn("DUE;VALUE=DATE:20261220", lines)
        self.assertIn(r"CATEGORIES:工作\;甲", lines)
        self.assertIn("STATUS:COMPLETED", lines)
        self.assertIn("COMPLETED:20261130T180304Z", lines)
        self.assertIn("STATUS:CANCELLED", lines)
        self.assertIn("STATUS:NEEDS-ACTION", lines)
        self.assertIn("RRULE:FREQ=DAILY", lines)
        self.assertTrue(text.rstrip("\r\n").endswith("END:VCALENDAR"))

    def test_vtodo_folds_long_title_and_rejects_bad_due(self):
        row = {"id": "td-long", "title": "待办" * 40, "status": "open", "updated_ts": "2026-12-01T01:02:03Z"}
        text = ics.render_tasks_calendar([row])
        lines = text.split("\r\n")
        self.assertTrue(any(ln.startswith(" ") for ln in lines))
        for ln in lines:
            self.assertLessEqual(len(ln.encode("utf-8")), 75)
        self.assertIn("SUMMARY:" + "待办" * 40, _unfold(text))

        with self.assertRaises(ics.IcsError):
            ics.task_to_vtodo({"id": "td-bad", "title": "坏日期", "status": "open", "due_date": "2026/12/20"})


class RenderCalendarCase(unittest.TestCase):
    def test_cross_year_recurring_and_special_chars(self):
        events = [
            make_event(
                uid="cross@rtc-kit",
                start="2026-12-31T23:00:00+08:00",
                end="2027-01-01T00:30:00+08:00",
                summary="跨年, 复盘; 总结\\完成\n下一行",
            ),
            make_event(
                uid="daily@rtc-kit",
                kind="recurring",
                rrule="FREQ=DAILY;INTERVAL=2;COUNT=5",
                start="2026-12-30T09:00:00+08:00",
                end="2026-12-30T09:30:00+08:00",
                status="done",
            ),
        ]
        text = ics.render_calendar(events, year=2026)
        lines = _unfold(text)
        self.assertIn("UID:cross@rtc-kit", lines)
        self.assertIn(r"SUMMARY:跨年\, 复盘\; 总结\\完成\n下一行", lines)
        self.assertIn("DTSTART:20261231T150000Z", lines)
        self.assertIn("DTEND:20261231T163000Z", lines)
        self.assertIn("RRULE:FREQ=DAILY;INTERVAL=2;COUNT=5", lines)
        self.assertIn("X-RTC-KIND:recurring", lines)
        self.assertEqual(sum(1 for ln in lines if ln.startswith("STATUS:")), 1, "周期事件不写 VEVENT STATUS")


if __name__ == "__main__":
    unittest.main()
