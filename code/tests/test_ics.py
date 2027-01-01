#!/usr/bin/env python3
"""RFC 5545 导出原语回归（只写导出层，#417）。

覆盖转义 / 75 字节折行 / 时间戳与属性行守卫；运行：
    python -m unittest code.tests.test_ics -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
import rtc_ics as ics  # noqa: E402


class IcsExportPrimitivesCase(unittest.TestCase):
    def test_text_escape_comma_semicolon_backslash_and_newline(self):
        raw = "开会, 讨论; 路径\\tmp\n第二行\r\n第三行"
        self.assertEqual(
            ics.escape_text(raw),
            r"开会\, 讨论\; 路径\\tmp\n第二行\n第三行",
        )
        self.assertEqual(ics.ics_escape(raw), ics.escape_text(raw))

    def test_text_escape_rejects_control_chars(self):
        for bad in ("含 NUL\x00字符", "含 ESC\x1b字符", "含 U+2028\u2028字符"):
            with self.subTest(bad=bad), self.assertRaises(ics.IcsError):
                ics.escape_text(bad)

    def test_fold_75_octets_and_continuation_space(self):
        long_line = "SUMMARY:" + "日程" * 28
        folded = ics.fold(long_line)
        lines = folded.split("\r\n")
        self.assertGreater(len(lines), 1)
        self.assertTrue(lines[0].startswith("SUMMARY:"))
        for ln in lines[1:]:
            self.assertTrue(ln.startswith(" "), f"续行必须以空格开头：{ln!r}")
        for ln in lines:
            self.assertLessEqual(len(ln.encode("utf-8")), 75)
        self.assertEqual("".join(ln[1:] if i else ln for i, ln in enumerate(lines)), long_line)

    def test_fold_short_line_and_injection_guard(self):
        short = "SUMMARY:起床"
        self.assertEqual(ics.fold(short), short)
        for bad in ("UID:x\r\nBEGIN:VEVENT", "UID:x\nBEGIN:VEVENT", "UID:x\x00evil"):
            with self.subTest(bad=bad), self.assertRaises(ics.IcsError):
                ics.fold(bad)

    def test_local_to_ics_and_parse_aware(self):
        self.assertEqual(ics.local_to_ics("2026-11-20T15:00:00+08:00"), "20261120T150000")
        self.assertEqual(ics._parse_aware("2026-11-20T15:00:00+08:00").utcoffset().total_seconds(), 28800)
        # 裸本地时间兜底按 UTC 钉住，不落浮动时间
        self.assertEqual(ics._parse_aware("2026-11-20T15:00:00").utcoffset().total_seconds(), 0)
        with self.assertRaises(ics.IcsError):
            ics._parse_aware("not-a-time")

    def test_prop_renders_and_guards_injection(self):
        self.assertEqual(ics._prop("SUMMARY", "开会, 讨论"), r"SUMMARY:开会\, 讨论")
        self.assertEqual(ics._prop("DTSTART", "20261120T150000Z", escape=False), "DTSTART:20261120T150000Z")
        self.assertEqual(
            ics._prop("DUE", "20261220", {"VALUE": "DATE"}, escape=False), "DUE;VALUE=DATE:20261220"
        )
        with self.assertRaises(ics.IcsError):
            ics._prop("BAD NAME", "x")
        with self.assertRaises(ics.IcsError):
            ics._prop("X-A", "x", {"BAD=PARAM": "y"})
        with self.assertRaises(ics.IcsError):
            ics._prop("SUMMARY", "x\r\nBEGIN:VEVENT", escape=False)

    def test_tzid_rrule_and_unknown_line_guards(self):
        self.assertEqual(ics._validate_tzid("Asia/Shanghai"), "Asia/Shanghai")
        self.assertEqual(ics._validate_rrule("FREQ=DAILY;INTERVAL=2"), "FREQ=DAILY;INTERVAL=2")
        self.assertEqual(ics._validate_unknown_line("X-EXTRA:1"), "X-EXTRA:1")
        self.assertEqual(
            ics._split_property('DTSTART;TZID="America/New_York":20261120T150000')[1]["TZID"],
            "America/New_York",
        )
        with self.assertRaises(ics.IcsError):
            ics._validate_tzid("Asia/Shanghai\r\nBEGIN:VEVENT")
        with self.assertRaises(ics.IcsError):
            ics._validate_rrule("FREQ=DAILY\r\nBEGIN:VEVENT")
        with self.assertRaises(ics.IcsError):
            ics._validate_unknown_line("BEGIN:VEVENT")

    def test_vtodo_stamp_and_fixed_offset_tz(self):
        self.assertEqual(ics._vtodo_stamp("2026-12-01T01:02:03+08:00"), "20261130T170203Z")
        self.assertEqual(ics._vtodo_stamp("20261201T010203Z"), "20261201T010203Z")
        self.assertRegex(ics._vtodo_stamp(None), r"^\d{8}T\d{6}Z$")
        self.assertEqual(str(ics._fixed_offset_tz("+08:00")), "UTC+08:00")
        self.assertIsNone(ics._fixed_offset_tz(None))
        self.assertIsNone(ics._fixed_offset_tz("bad"))


if __name__ == "__main__":
    unittest.main()
