#!/usr/bin/env python3
"""L2 P2：.ics 源真相层回归——序列化/解析往返、折行转义、分年文件、跨年事件。

零外部依赖，临时工作区。运行：
    python -m unittest code.tests.test_ics_p2 -v
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from datetime import datetime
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


def _parse_one(text: str) -> dict:
    events = ics.parse_events(text)
    assert len(events) == 1, f"期望 1 条事件，实际 {len(events)}"
    return events[0]


class RoundtripCase(unittest.TestCase):
    def test_roundtrip_all_fields(self):
        ev = make_event(
            kind="recurring",
            rrule="FREQ=WEEKLY;BYDAY=MO,WE,FR",
            owner="other:alice",
            deadline="2026-12-01",
            status="done",
            aliases=["standup", "ocid-1"],
            categories=["work", "standup"],
            tzid="Asia/Shanghai",
        )
        text = ics.render_calendar([ev], year=2026)
        back = _parse_one(text)

        self.assertEqual(back["uid"], ev["uid"])
        self.assertEqual(back["kind"], ev["kind"])
        self.assertEqual(back["rrule"], ev["rrule"])
        self.assertEqual(back["owner"], ev["owner"])
        self.assertEqual(back["deadline"], ev["deadline"])
        # 周期定义 VEVENT 不再携带当日执行状态（#160 第 3 条），状态不参与回读对账；
        # 一次性事件的 done / cancelled 仍随定义往返。
        if ev["kind"] != "recurring":
            self.assertEqual(back["status"], ev["status"])
        self.assertEqual(back["aliases"], ev["aliases"])
        self.assertEqual(back["categories"], ev["categories"])
        self.assertEqual(back["tzid"], ev["tzid"])
        self.assertEqual(back["summary"], ev["summary"])
        self.assertEqual(datetime.fromisoformat(back["start"]), datetime.fromisoformat(ev["start"]))
        self.assertEqual(datetime.fromisoformat(back["end"]), datetime.fromisoformat(ev["end"]))
        self.assertEqual(back["reminderPolicy"], ev["reminderPolicy"])

    def test_roundtrip_categories_with_escaped_comma(self):
        ev = make_event(categories=["工作,生活", "学习"])
        text = ics.render_calendar([ev], year=2026)
        self.assertIn("CATEGORIES:工作\\,生活,学习", text)
        back = _parse_one(text)
        self.assertEqual(back["categories"], ["工作,生活", "学习"])

    def test_status_mapping_to_ics_and_back(self):
        for status, ics_status in [
            ("done", "CONFIRMED"),
            ("cancelled", "CANCELLED"),
            ("scheduled", "CONFIRMED"),
            ("ringing", "CONFIRMED"),
            ("missed", "CONFIRMED"),
        ]:
            text = ics.render_calendar([make_event(status=status)], year=2026)
            self.assertIn(f"STATUS:{ics_status}", text, status)
            back = _parse_one(text)
            self.assertEqual(back["status"], status, "X-RTC-STATUS 必须保住原枚举")

    def test_vevent_never_emits_todo_status_values(self):
        """VEVENT 的 STATUS 不许出现 COMPLETED —— 那是 VTODO 语义（RFC 5545 §3.8.1.11）。"""
        for status in ("done", "cancelled", "scheduled", "ringing", "missed", "unknown"):
            text = ics.render_calendar([make_event(status=status)], year=2026)
            self.assertNotIn("STATUS:COMPLETED", text, f"{status} 不该写出 VTODO 的状态值")
            self.assertNotIn("STATUS:NEEDS-ACTION", text, status)
            self.assertNotIn("STATUS:IN-PROCESS", text, status)

    def test_unknown_properties_preserved(self):
        ev = make_event(unknown=["X-RTC-EXTRA:keep-me", "X-OTHER:42"])
        text = ics.render_calendar([ev], year=2026)
        back = _parse_one(text)
        self.assertIn("X-RTC-EXTRA:keep-me", back["unknown"])
        self.assertIn("X-OTHER:42", back["unknown"])


class EscapingFoldingCase(unittest.TestCase):
    def test_special_chars_escaped_and_restored(self):
        ev = make_event(summary="开会, 讨论; 项目\n第二行内容")
        text = ics.render_calendar([ev], year=2026)
        self.assertIn(r"SUMMARY:开会\, 讨论\; 项目\n第二行内容", text)
        back = _parse_one(text)
        self.assertEqual(back["summary"], "开会, 讨论; 项目\n第二行内容")

    def test_long_summary_folded_at_75_octets(self):
        # 中文 3 字节/字；28 个字远超 75 octet，必然触发折行。
        ev = make_event(summary="日程" * 28)
        text = ics.render_calendar([ev], year=2026)
        lines = text.split("\r\n")
        folded = [ln for ln in lines if ln[:1] in (" ", "\t")]
        self.assertTrue(folded, "长 SUMMARY 必须被折行，续行以空格开头")
        back = _parse_one(text)
        self.assertEqual(back["summary"], "日程" * 28)

    def test_crlf_no_bom_and_vcalendar_header(self):
        text = ics.render_calendar([make_event()], year=2026)
        self.assertNotEqual(text.encode("utf-8")[:3], b"\xef\xbb\xbf", "不允许 UTF-8 BOM")
        self.assertIn("\r\n", text, "行尾必须是 CRLF")
        self.assertTrue(text.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertIn("VERSION:2.0", text)
        self.assertIn(f"PRODID:{ics.PRODID}", text)
        self.assertIn("CALSCALE:GREGORIAN", text)
        self.assertTrue(text.rstrip("\r\n").endswith("END:VCALENDAR"))


class TimezoneSerializationCase(unittest.TestCase):
    def test_dtstamp_always_utc_compact(self):
        """DTSTAMP 必须是 RFC 5545 的 UTC 紧凑格式，不能带小数秒或 +08:00 偏移。"""
        ev = make_event(dtstamp="2026-12-05T08:25:00.147658+08:00")
        text = ics.render_calendar([ev], year=2026)
        self.assertIn("DTSTAMP:20261205T002500Z", text)
        self.assertNotIn("+08:00\r\n", text.split("DTSTAMP:", 1)[1].split("\r\n", 1)[0])
        self.assertEqual(_parse_one(text)["dtstamp"], "20261205T002500Z")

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


class YearSplitCase(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-ics-year-"))

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_events_split_by_start_year(self):
        ev_2026 = make_event(uid="aaaaaaaa-1111-4aaa-8aaa-000000000001@rtc-kit")
        ev_2027 = make_event(
            uid="aaaaaaaa-1111-4aaa-8aaa-000000000002@rtc-kit",
            start="2027-03-01T09:00:00+08:00",
            end="2027-03-01T09:30:00+08:00",
        )
        written = ics.write_events(self.ws, [ev_2026, ev_2027])
        self.assertTrue((self.ws / "calendar" / "2026.ics").exists())
        self.assertTrue((self.ws / "calendar" / "2027.ics").exists())

        y2026 = {e["uid"] for e in ics.read_file(self.ws / "calendar" / "2026.ics")}
        y2027 = {e["uid"] for e in ics.read_file(self.ws / "calendar" / "2027.ics")}
        self.assertEqual(y2026, {ev_2026["uid"]})
        self.assertEqual(y2027, {ev_2027["uid"]})
        self.assertEqual({p.name for p in written}, {"2026.ics", "2027.ics"})

    def test_cross_year_event_has_segment_in_both_files(self):
        ev = make_event(
            uid="cccccccc-1111-4ccc-8ccc-000000000003@rtc-kit",
            start="2026-12-31T23:00:00+08:00",
            end="2027-01-01T00:30:00+08:00",
        )
        ics.write_events(self.ws, [ev])

        main_year = ics.read_file(self.ws / "calendar" / "2026.ics")
        cross_year = ics.read_file(self.ws / "calendar" / "2027.ics")
        self.assertEqual({e["uid"] for e in main_year}, {ev["uid"]})
        self.assertEqual({e["uid"] for e in cross_year}, {ev["uid"]})
        self.assertEqual(cross_year[0]["crossYear"], "2026")

        # 直扫合并去重：跨年事件只算一条，主记录字段完整。
        all_events = ics.load_all_events(self.ws)
        self.assertEqual(len(all_events), 1)
        self.assertEqual(all_events[0]["uid"], ev["uid"])
        self.assertIsNone(all_events[0].get("crossYear"))

    def test_missing_dir_loads_empty(self):
        self.assertEqual(ics.load_all_events(self.ws), [])


class ConcurrentSnapshotCase(unittest.TestCase):
    """#125：读全部 → 改 → 写回时，旧快照不得静默覆盖另一个写入者的事件。"""

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-ics-cas-"))

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_stale_snapshot_conflicts_and_keeps_other_writer(self):
        ev_a = make_event(uid="aaaaaaaa-0000-4000-8000-000000000001@rtc-kit", summary="A 的事件")
        ics.write_events(self.ws, [ev_a])

        # A 读全部事件，并抓同一时刻的摘要作为回写基线。
        a_events, a_snapshot = ics.load_all_events_with_snapshot(self.ws)
        self.assertEqual(a_snapshot, {"2026.ics": ics.core.file_digest(ics.ics_path(self.ws, 2026))})

        # B 在 A 之后提交：全量写回 A 的事件 + 自己的事件。
        ev_b = make_event(uid="aaaaaaaa-0000-4000-8000-000000000002@rtc-kit", summary="B 的事件")
        ics.write_events(self.ws, a_events + [ev_b])

        # A 拿旧快照写回自己的修改 → 明确冲突，且一个字节都没落盘。
        stale = [{**ev, "summary": "A 改过的"} if ev["uid"] == ev_a["uid"] else ev for ev in a_events]
        with self.assertRaises(ics.IcsConflict):
            ics.write_events(self.ws, stale, expected_snapshot=a_snapshot)

        after = {ev["uid"]: ev for ev in ics.load_all_events(self.ws)}
        self.assertEqual(set(after), {ev_a["uid"], ev_b["uid"]}, "B 的事件不得被旧快照吞掉")
        self.assertEqual(after[ev_a["uid"]]["summary"], "A 的事件", "冲突时不得部分写入 A 的修改")

        # A 重读后重试：双方事件都在，A 的修改才生效。
        fresh, fresh_snapshot = ics.load_all_events_with_snapshot(self.ws)
        retry = [{**ev, "summary": "A 改过的"} if ev["uid"] == ev_a["uid"] else ev for ev in fresh]
        ics.write_events(self.ws, retry, expected_snapshot=fresh_snapshot)
        final = {ev["uid"]: ev for ev in ics.load_all_events(self.ws)}
        self.assertEqual(final[ev_a["uid"]]["summary"], "A 改过的")
        self.assertEqual(final[ev_b["uid"]]["summary"], "B 的事件")

    def test_conflict_on_one_year_writes_no_year(self):
        ev_26 = make_event(
            uid="bbbbbbbb-0000-4000-8000-000000000001@rtc-kit",
            start="2026-05-01T09:00:00+08:00",
            end="2026-05-01T09:30:00+08:00",
        )
        ev_27 = make_event(
            uid="bbbbbbbb-0000-4000-8000-000000000002@rtc-kit",
            start="2027-05-01T09:00:00+08:00",
            end="2027-05-01T09:30:00+08:00",
        )
        ics.write_events(self.ws, [ev_26, ev_27])
        a_events, a_snapshot = ics.load_all_events_with_snapshot(self.ws)

        # B 只改 2027：A 的快照对 2026 仍「看着没变」，对 2027 已过期。
        ev_b27 = make_event(
            uid="bbbbbbbb-0000-4000-8000-000000000003@rtc-kit",
            start="2027-06-01T09:00:00+08:00",
            end="2027-06-01T09:30:00+08:00",
        )
        ics.write_events(self.ws, a_events + [ev_b27])
        after_b = {p.name: p.read_bytes() for p in ics.calendar_dir(self.ws).glob("*.ics")}

        with self.assertRaises(ics.IcsConflict):
            ics.write_events(self.ws, a_events, expected_snapshot=a_snapshot)

        now = {p.name: p.read_bytes() for p in ics.calendar_dir(self.ws).glob("*.ics")}
        self.assertEqual(now, after_b, "跨年任一年冲突时不得先写另一年")

    def test_legacy_write_without_snapshot_still_replaces_year(self):
        """没传 expected_snapshot 的老调用方保持整年覆盖语义。"""
        old = make_event(uid="cccccccc-0000-4000-8000-000000000001@rtc-kit")
        new = make_event(uid="cccccccc-0000-4000-8000-000000000002@rtc-kit")
        ics.write_events(self.ws, [old])
        ics.write_events(self.ws, [new])
        self.assertEqual([ev["uid"] for ev in ics.load_all_events(self.ws)], [new["uid"]])

    def test_new_file_since_snapshot_is_detected(self):
        """快照里缺失的年份后来出现，也必须当作冲突，不能当空文件覆盖。"""
        snapshot = ics.calendar_snapshot(self.ws)
        self.assertEqual(snapshot, {})
        ev_b = make_event(uid="dddddddd-0000-4000-8000-000000000001@rtc-kit")
        ics.write_events(self.ws, [ev_b])
        ev_a = make_event(uid="dddddddd-0000-4000-8000-000000000002@rtc-kit")
        with self.assertRaises(ics.IcsConflict):
            ics.write_events(self.ws, [ev_a], expected_snapshot=snapshot)
        self.assertEqual([e["uid"] for e in ics.load_all_events(self.ws)], [ev_b["uid"]])


def _calendar(body: str) -> str:
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n" + body + "END:VCALENDAR\r\n"


class MalformedAndInjectionCase(unittest.TestCase):
    """#375 RFC 5545 解析边界 + #342/#352 CRLF 注入防护。"""

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-ics-malformed-"))

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_value_date_start_and_exclusive_end(self):
        raw = _calendar(
            "BEGIN:VEVENT\r\nUID:allday-1\r\n"
            "DTSTART;VALUE=DATE:20261225\r\nDTEND;VALUE=DATE:20261226\r\n"
            "SUMMARY:Christmas\r\nEND:VEVENT\r\n"
        )
        ev = _parse_one(raw)
        self.assertEqual(ev["start"], "2026-12-25T00:00:00+00:00")
        self.assertEqual(ev["end"], "2026-12-26T00:00:00+00:00")

    def test_value_date_without_dtend_defaults_one_day(self):
        raw = _calendar(
            "BEGIN:VEVENT\r\nUID:allday-2\r\nDTSTART;VALUE=DATE:20261225\r\nEND:VEVENT\r\n"
        )
        ev = _parse_one(raw)
        self.assertEqual(ev["start"], "2026-12-25T00:00:00+00:00")
        self.assertEqual(ev["end"], "2026-12-26T00:00:00+00:00")

    def test_value_date_time_and_quoted_tzid(self):
        raw = _calendar(
            "BEGIN:VEVENT\r\nUID:quoted-1\r\n"
            'DTSTART;VALUE=DATE-TIME;TZID="Asia/Shanghai":20261225T090000\r\n'
            'DTEND;VALUE=DATE-TIME;TZID="Asia/Shanghai":20261225T100000\r\n'
            "END:VEVENT\r\n"
        )
        ev = _parse_one(raw)
        self.assertEqual(ev["start"], "2026-12-25T09:00:00+08:00")
        self.assertEqual(ev["end"], "2026-12-25T10:00:00+08:00")
        self.assertEqual(ev["tzid"], "Asia/Shanghai")

    def test_quoted_param_with_semicolon_and_colon_in_value(self):
        name, params, value = ics._split_property(
            'ATTACH;FMTTYPE="text/plain;charset=utf-8";VALUE=URI:https://example.com/a.ics'
        )
        self.assertEqual(name, "ATTACH")
        self.assertEqual(params["FMTTYPE"], "text/plain;charset=utf-8")
        self.assertEqual(params["VALUE"], "URI")
        self.assertEqual(value, "https://example.com/a.ics")

    def test_rev_ascii_digit_and_non_ascii_digits(self):
        for raw_rev, expected in (("42", 42), ("²", "²"), ("１２３", "１２３")):
            with self.subTest(rev=raw_rev):
                raw = _calendar(
                    "BEGIN:VEVENT\r\nUID:rev-1\r\nDTSTART:20261225T090000Z\r\n"
                    f"X-RTC-REV:{raw_rev}\r\nEND:VEVENT\r\n"
                )
                self.assertEqual(_parse_one(raw)["rev"], expected)

    def test_rev_huge_ascii_digits_raises_controlled_ics_error(self):
        raw = _calendar(
            "BEGIN:VEVENT\r\nUID:rev-huge\r\nDTSTART:20261225T090000Z\r\n"
            f"X-RTC-REV:{'9' * 5000}\r\nEND:VEVENT\r\n"
        )
        with self.assertRaises(ics.IcsError):
            ics.parse_events(raw)

    def test_malformed_dt_raises_ics_error_with_vevent_index(self):
        for bad in ("20261340T090000Z", "20261225T999999Z", "202612"):
            with self.subTest(dt=bad):
                raw = _calendar(
                    "BEGIN:VEVENT\r\nUID:bad-dt\r\nDTSTART:20261224T090000Z\r\n"
                    f"DTEND:{bad}\r\nEND:VEVENT\r\n"
                )
                with self.assertRaisesRegex(ics.IcsError, "第 1 个 VEVENT"):
                    ics.parse_events(raw)
        raw = _calendar(
            "BEGIN:VEVENT\r\nUID:bad-type\r\nDTSTART;VALUE=PERIOD:20261225T090000Z\r\nEND:VEVENT\r\n"
        )
        with self.assertRaises(ics.IcsError):
            ics.parse_events(raw)

    def test_read_file_bad_date_non_utf8_and_oversize(self):
        cal = self.ws / "calendar"
        cal.mkdir()
        path = cal / "2026.ics"
        path.write_text(
            _calendar("BEGIN:VEVENT\r\nUID:bad\r\nDTSTART:20261225T990000Z\r\nEND:VEVENT\r\n"),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ics.IcsError, "2026.ics"):
            ics.read_file(path)

        path.write_bytes(b"\xff\xfe\x00not-utf8")
        with self.assertRaisesRegex(ics.IcsError, "UTF-8"):
            ics.read_file(path)

        path.write_bytes(b"X" * (ics.MAX_ICS_BYTES + 1))
        with self.assertRaisesRegex(ics.IcsError, "上限"):
            ics.read_file(path)

    def test_uid_crlf_is_escaped_not_injected(self):
        ev = make_event(uid="u1\r\nBEGIN:VEVENT\r\nUID:injected")
        text = ics.render_calendar([ev], year=2026)
        lines = ics.unfold(text)
        self.assertEqual(lines.count("BEGIN:VEVENT"), 1)
        self.assertEqual(lines.count("END:VEVENT"), 1)
        back = _parse_one(text)
        self.assertEqual(back["uid"], ev["uid"].replace("\r\n", "\n"))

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

    def test_windows_crcrlf_fold_continuation_survives_roundtrip(self):
        """Windows 下 Path.write_text 会把 CRLF 写成 CRCRLF，折行续行不得被拆坏。"""
        ev = make_event(reminderPolicy={"preRemind": None, "ddlLadder": None, "snooze": None})
        text = ics.render_calendar([ev], year=2026).replace("\r\n", "\r\r\n")
        back = _parse_one(text)
        self.assertEqual(back["reminderPolicy"], ev["reminderPolicy"])

    def test_unknown_line_with_control_char_in_external_ics_is_rejected(self):
        raw = _calendar(
            "BEGIN:VEVENT\r\nUID:x\r\nDTSTART:20261225T090000Z\r\n"
            "X-OTHER:ok\x00evil\r\nEND:VEVENT\r\n"
        )
        with self.assertRaises(ics.IcsError):
            ics.parse_events(raw)


if __name__ == "__main__":
    unittest.main()
