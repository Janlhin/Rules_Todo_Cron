"""时刻表窗口会投影一份事件副本；副本不能替已经停用、今天不该响的窗口响铃。"""

from __future__ import annotations

import json

from test_rtc import RtcCase, base_routine


class TestWindowCopiesStaySilent(RtcCase):
    def setUp(self):
        super().setUp()
        r = base_routine()
        wake = r["alarmWindows"][0]
        r["alarmWindows"] = [
            {**wake, "id": "work", "label": "上班", "dateTypes": ["workday"]},
            {**wake, "id": "pill", "label": "吃药", "start": "21:00", "end": "21:25"},
        ]
        self.write_routine(r)
        self.plan("2026-09-30")
        rc, _, err = self.cli(
            *("create", "--title", "体检", "--start", "2026-10-02T16:00:00+08:00"),
            *("--end", "2026-10-02T16:05:00+08:00"),
            now="2026-09-30T09:00:00+08:00",
        )
        self.assertEqual(rc, 0, err)
        # 有了事件之后，任何一次时刻表改动都会投影副本。
        self.change("set-time", "--window", "work", "--start", "07:10", "--end", "07:25")

    def change(self, *args):
        rc, _, err = self.cli(*args)
        self.assertEqual(rc, 0, err)

    def plan(self, day):
        """当天和次日预排里的窗口名。"""
        rc, _, err = self.cli("plan", "--force", now=day + "T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        slot = json.loads((self.ws / "state" / "alarms.next.json").read_text(encoding="utf-8"))
        return [[w["label"] for w in s["windows"]] for s in (self.state(), slot)]

    def test_workday_window_is_silent_on_a_public_holiday(self):
        self.assertEqual(self.plan("2026-10-01"), [["吃药"], ["吃药", "体检"]])

    def test_disabled_window_is_silent(self):
        self.change("disable", "--window", "pill")
        self.assertEqual(self.plan("2026-10-08"), [["上班"], ["上班"]])

    def test_windows_ring_as_usual_otherwise(self):
        self.assertEqual(self.plan("2026-10-08"), [["上班", "吃药"], ["上班", "吃药"]])
