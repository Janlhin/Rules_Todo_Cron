#!/usr/bin/env python3
"""#198：RFC 5546 安全子集导出断言（只写导出层，#417）。

运行：
    python code/tests/test_ics_contract.py
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
import rtc_ics as ics  # noqa: E402


def _event(**over: object) -> dict:
    ev: dict[str, object] = {
        "uid": "wake-ocid@rtc-kit",
        "kind": "once",
        "start": "2026-12-08T08:00:00+08:00",
        "end": "2026-12-08T08:25:00+08:00",
        "title": "起床",
        "status": "scheduled",
        "dtstamp": "20261208T000000Z",
    }
    ev.update(over)
    return ev


class IcsSafeSubsetCase(unittest.TestCase):
    def test_vevent_export_uses_stable_uid_utc_dtstamp_and_no_itip_method(self):
        text = ics.render_calendar([_event()], year=2026)
        normalized = text.replace("\r\n", "\n")
        self.assertTrue(re.search(r"^DTSTAMP:\d{8}T\d{6}Z$", normalized, re.M))
        self.assertIn("UID:wake-ocid@rtc-kit", text)
        self.assertNotIn("METHOD:REQUEST", text)
        self.assertNotIn("METHOD:REPLY", text)
        self.assertNotIn("METHOD:CANCEL", text)

    def test_vtodo_export_uses_publish_only(self):
        text = ics.render_tasks_calendar([{"id": "td-1", "title": "待办", "status": "open"}])
        self.assertIn("METHOD:PUBLISH", text)
        self.assertNotIn("METHOD:REQUEST", text)
        self.assertIn("BEGIN:VTODO", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
