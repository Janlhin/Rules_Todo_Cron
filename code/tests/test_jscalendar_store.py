#!/usr/bin/env python3
"""#182 P4 回归：JSCalendar 运行时账本。

覆盖：账本存取往返、旧字典 ↔ JSC 对象桥接、未知属性保留。

运行：

    python code/tests/test_jscalendar_store.py
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_events as ev  # noqa: E402
import rtc_jscalendar_store as store  # noqa: E402

UID = "550e8400-e29b-41d4-a716-446655440000@rtc-kit"


def _legacy_event(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "uid": UID,
        "kind": "recurring",
        "start": "2026-11-18T07:00:00+08:00",
        "end": "2026-11-18T07:25:00+08:00",
        "rrule": "FREQ=DAILY;COUNT=30",
        "owner": "self",
        "deadline": "2026-12-01",
        "status": "scheduled",
        "reminderPolicy": {"preRemind": {"minutesBefore": 15}, "ddlLadder": None, "snooze": None},
        "aliases": ["wake"],
        "summary": "起床",
        "categories": ["routine"],
        "tzid": "Asia/Shanghai",
        "createdAt": "2026-11-18T00:00:00+08:00",
        "updatedAt": "2026-11-18T00:00:00+08:00",
    }
    base.update(over)
    return base


class StoreRoundtripCase(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp())

    def test_upsert_load_find(self) -> None:
        env = store.empty_envelope()
        jsc_event = store.legacy_to_jsc(_legacy_event(), time_zone="Asia/Shanghai")
        store.upsert_event(env, jsc_event)
        store.save_store(self.ws, env)

        loaded = store.load_store(self.ws)
        self.assertEqual(len(store.all_events(loaded)), 1)
        self.assertEqual(store.get_event(loaded, UID)["uid"], UID)
        self.assertEqual(store.find_uid(loaded, "wake"), UID)

    def test_corrupt_store_returns_empty_envelope(self) -> None:
        path = store.store_path(self.ws)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        self.assertEqual(store.all_events(store.load_store(self.ws)), [])

    def test_strict_store_load_rejects_corrupt_and_bad_event(self) -> None:
        path = store.store_path(self.ws)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            store.load_store(self.ws, strict=True)

        env = store.empty_envelope()
        env["events"] = [{"uid": UID}]
        path.write_text(json.dumps(env, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(ValueError):
            store.load_store(self.ws, strict=True)

    def test_strict_events_load_rejects_corrupt_db_ledger(self) -> None:
        # L0 决策：新鲜工作区默认读 rtc.db 的 events 表，旧 state/events.json 不再被读。
        env = store.empty_envelope()
        store.upsert_event(env, store.legacy_to_jsc(_legacy_event(), time_zone="Asia/Shanghai"))
        store.save_store(self.ws, env)
        legacy = self.ws / "state" / "events.json"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text("{not json", encoding="utf-8")
        self.assertEqual([e["uid"] for e in ev.all_events(ev.load_events(self.ws))], [UID])

        con = sqlite3.connect(self.ws / "state" / "rtc.db")
        try:
            con.execute("UPDATE events SET raw_json = ?", ("{not json",))
            con.commit()
        finally:
            con.close()
        with self.assertRaises(ValueError):
            ev.load_events(self.ws, strict=True)
        self.assertEqual(ev.all_events(ev.load_events(self.ws)), [])

    def test_empty_unknown_list_is_normalized_to_null(self) -> None:
        # #243：旧 ICS 往返留下的 x-rtc:unknown: [] 违反 event.schema（object|null）。
        env = store.empty_envelope()
        jsc_event = store.legacy_to_jsc(_legacy_event(), time_zone="Asia/Shanghai")
        jsc_event["x-rtc:unknown"] = []
        store.upsert_event(env, jsc_event)
        store.save_store(self.ws, env)
        loaded = store.load_store(self.ws)
        ev = store.get_event(loaded, UID)
        self.assertIsNotNone(ev)
        self.assertIsNone(ev["x-rtc:unknown"])


class BridgeRoundtripCase(unittest.TestCase):
    def test_native_recurrence_preserves_limits_and_cancellation(self) -> None:
        rule = {"frequency": "weekly", "interval": 1, "byDay": ["MO"], "count": 3}
        native = {
            "uid": UID,
            "start": "2028-01-03T09:00:00",
            "timeZone": "Etc/UTC",
            "status": "cancelled",
            "recurrenceRules": [rule],
        }
        back = store.jsc_to_legacy(native)
        self.assertEqual(back["kind"], "recurring")
        self.assertEqual(back["rrule"], "FREQ=WEEKLY;COUNT=3;BYDAY=MO")
        self.assertEqual(back["status"], "cancelled")
        for extra in (
            {"recurrenceRules": [rule, rule]},
            {"recurrenceRules": [dict(rule, bySetPosition=[1])]},
            {"recurrenceRules": [{"frequency": "weekly", "until": "bad"}]},
            {"recurrenceOverrides": {"2028-01-10T09:00:00": {"excluded": True}}},
        ):
            with self.subTest(extra=extra):
                self.assertIsNone(store.jsc_to_legacy({**native, **extra})["rrule"])

    def test_legacy_to_jsc_to_legacy_preserves_fields(self) -> None:
        legacy = _legacy_event()
        jsc_event = store.legacy_to_jsc(legacy, time_zone="Asia/Shanghai")
        back = store.jsc_to_legacy(jsc_event)

        self.assertEqual(back["start"], legacy["start"])
        self.assertEqual(back["end"], legacy["end"])
        self.assertEqual(back["aliases"], ["wake"])
        self.assertEqual(back["status"], "scheduled")
        self.assertEqual(back["kind"], "recurring")
        self.assertEqual(back["owner"], "self")
        self.assertEqual(back["deadline"], "2026-12-01")
        self.assertEqual(back["reminderPolicy"], legacy["reminderPolicy"])
        self.assertEqual(back["summary"], "起床")
        self.assertEqual(jsc_event["recurrenceRules"], [{"frequency": "daily", "count": 30}])

    def test_utc_instant_ics_source_normalizes_to_zone_wall(self) -> None:
        # `.ics` 来源的 start/end 是 UTC 瞬时；桥接须归一到时刻表时区墙钟，
        # 不能让偏移 00:00 与时区名 +08:00 撞偏移（#125 P7 回归）。
        legacy = _legacy_event(
            start="2026-12-02T12:00:00+00:00",
            end="2026-12-02T12:30:00+00:00",
        )
        jsc_event = store.legacy_to_jsc(legacy, time_zone="Asia/Shanghai")
        self.assertEqual(jsc_event["start"], "2026-12-02T20:00:00")
        self.assertEqual(jsc_event["timeZone"], "Asia/Shanghai")
        back = store.jsc_to_legacy(jsc_event)
        self.assertEqual(back["start"], "2026-12-02T20:00:00+08:00")
        self.assertEqual(back["end"], "2026-12-02T20:30:00+08:00")

    def test_unknown_property_preserved(self) -> None:
        legacy = _legacy_event(unknown={"X-OTHER": "42"})
        jsc_event = store.legacy_to_jsc(legacy, time_zone="Asia/Shanghai")
        back = store.jsc_to_legacy(jsc_event)
        self.assertEqual(back["unknown"], {"X-OTHER": "42"})

    def test_byday_ordinal_preserved_and_wkst_rejected(self) -> None:
        rule = store._rrule_string_to_rule("FREQ=MONTHLY;BYDAY=1MO,-1FR")
        assert rule is not None
        self.assertEqual(rule["byDay"], ["1MO", "-1FR"])
        with self.assertRaises(ValueError):
            store._rrule_string_to_rule("FREQ=WEEKLY;BYDAY=MO;WKST=SU")

    def test_duration_to_timedelta_nominal_year_month(self) -> None:
        from datetime import timedelta

        self.assertEqual(store._duration_to_timedelta("P1M"), timedelta(days=30))
        self.assertEqual(store._duration_to_timedelta("P1Y"), timedelta(days=365))
        self.assertEqual(store._duration_to_timedelta("PT1H30M"), timedelta(hours=1, minutes=30))


if __name__ == "__main__":
    unittest.main()
