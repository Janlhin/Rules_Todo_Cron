#!/usr/bin/env python3
"""#198：RFC 5546 安全子集回归。

运行：
    python code/tests/test_ics_contract.py
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
import rtc_ics as ics  # noqa: E402


def _workspace() -> Path:
    base = Path(tempfile.mkdtemp(prefix="rtc-ics-contract-"))
    (base / "rules").mkdir()
    (base / "state").mkdir()
    routine = {
        "version": 1,
        "timezone": "Asia/Shanghai",
        "tzOffset": "+08:00",
        "dateTypes": {"workday": [1, 2, 3, 4, 5], "weekend": [0, 6], "holidayOverrides": []},
        "alarmWindows": [],
    }
    (base / "rules" / "routines.json").write_text(json.dumps(routine), encoding="utf-8")
    return base


class IcsSafeSubsetCase(unittest.TestCase):
    def test_export_uses_publish_uid_dtstamp_sequence(self):
        ws = _workspace()
        state = {
            "planDate": "2026-12-08",
            "timezone": "Asia/Shanghai",
            "windows": [
                {
                    "id": "wake",
                    "label": "起床",
                    "ocid": "wake-ocid",
                    "start": "2026-12-08T08:00:00+08:00",
                    "end": "2026-12-08T08:25:00+08:00",
                    "state": "pending",
                    "seq": 3,
                }
            ],
        }
        (ws / "state" / "alarms.json").write_text(json.dumps(state), encoding="utf-8")
        text = ics.export_calendar(ws)
        normalized = text.replace("\r\n", "\n")

        self.assertIn("METHOD:PUBLISH", text)
        self.assertTrue(re.search(r"^DTSTAMP:\d{8}T\d{6}Z$", normalized, re.M))
        self.assertIn("UID:wake-ocid", text)
        self.assertIn("SEQUENCE:3", text)
        self.assertNotIn("METHOD:REQUEST", text)

    def test_uid_survives_reschedule(self):
        w = {"id": "wake", "ocid": "wake-ocid", "start": "2026-12-08T08:00:00+08:00"}
        again = {**w, "start": "2026-12-08T09:30:00+08:00"}
        self.assertEqual(ics.uid_for(w, w["start"]), ics.uid_for(again, again["start"]))

    def test_non_publish_method_is_rejected(self):
        raw = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nMETHOD:REQUEST\r\n"
            "BEGIN:VEVENT\r\nUID:x\r\nDTSTART:20261208T080000Z\r\nEND:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        with self.assertRaisesRegex(ics.IcsError, "PUBLISH"):
            ics.parse_calendar(raw)

    def test_missing_method_stays_compatible(self):
        raw = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nUID:x\r\nDTSTART:20261208T080000Z\r\nEND:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        parsed = ics.parse_calendar(raw)
        self.assertEqual(len(parsed["events"]), 1)
        self.assertNotIn("METHOD", parsed["headers"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
