#!/usr/bin/env python3
"""#182：`recurrenceOverrides` PatchObject 与 DST 边界专项测试。

覆盖 JSCalendar（RFC 8984）对象 ↔ ICS（RFC 5545）转换中的单实例覆盖：
PatchObject 字段级改写 / 取消、跨 DST 春切空档与秋切重复、``TZID`` /
``VTIMEZONE`` / ``UID`` / ``RECURRENCE-ID`` 口径，以及 ``to_ics → from_ics →
to_ics`` 幂等。当前 ICS 薄层把 ``recurrenceOverrides`` 整体存进
``X-RTC-EXTENSIONS`` 的 ``sidecar`` JSON（见 ``rtc_jscalendar_ics.py:29-30,248``），
不展开成 ``EXDATE`` / ``RECURRENCE-ID`` 覆盖 VEVENT；本模块钉住这一既有契约，
确保覆盖实例不丢、不重、墙钟不漂。

运行：

    python code/tests/test_jscalendar_overrides_dst.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
import rtc_ics as ics  # noqa: E402
import rtc_jscalendar as jsc  # noqa: E402
import rtc_jscalendar_ics as conv  # noqa: E402

NY = "America/New_York"
FIXED_STAMP = "20261201T000000Z"
# America/New_York 2026 年真实切换点：03-08 02:00→03:00（空档），11-01 02:00→01:00（重复）。
SPRING_GAP = "2026-03-08T02:30:00"
FALL_OVERLAP = "2026-11-01T01:30:00"


def _require_tzdata() -> None:
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(NY)
    except Exception:  # pragma: no cover - 本机缺 tzdata 时跳过
        raise unittest.SkipTest("需要 tzdata 才能验证真实 DST 切换") from None


def _event(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "@type": "Event",
        "uid": "dst-series@rtc-kit",
        "start": "2026-03-07T02:30:00",
        "timeZone": NY,
        "duration": "PT30M",
        "title": "每日例会",
        "status": "confirmed",
        "recurrenceRules": [{"frequency": "daily", "count": 5}],
    }
    base.update(over)
    return base


def _vevent_count(text: str) -> int:
    return sum(1 for line in text.splitlines() if line == "BEGIN:VEVENT")


class OverridesDstTestBase(unittest.TestCase):
    """钉住 DTSTAMP，保证 ICS 文本逐字节可复现，不读系统时钟 / 网络。"""

    def setUp(self) -> None:
        _require_tzdata()
        stamp = patch.object(conv, "rtc_clock_stamp", return_value=FIXED_STAMP)
        stamp.start()
        self.addCleanup(stamp.stop)

    def _round_trip(self, ev: dict[str, object]) -> tuple[str, dict[str, Any], str]:
        first = conv.to_ics([ev])
        back = conv.from_ics(first)
        self.assertEqual(len(back), 1, "单条 JSCalendar 事件不得展开成多个 VEVENT")
        second = conv.to_ics(back)
        return first, back[0], second

    def _assert_sidecar_contract(self, text: str, uid: str) -> None:
        self.assertEqual(_vevent_count(text), 1)
        self.assertIn(f"UID:{uid}", text)
        self.assertIn("X-RTC-EXTENSIONS:", text)
        self.assertNotIn("EXDATE", text)
        self.assertNotIn("RECURRENCE-ID", text)
        vevent_head = text.split("BEGIN:VEVENT", 1)[1].split("X-RTC-EXTENSIONS", 1)[0]
        self.assertIn("DTSTART;TZID=", vevent_head)
        self.assertNotIn("\r\nDTSTART:", vevent_head, "不允许浮动时间")


class PatchObjectRoundTripCase(OverridesDstTestBase):
    def test_cancellation_patch_survives_object_ics_object_round_trip(self):
        overrides = {SPRING_GAP: {"status": "cancelled"}}
        ev = _event(recurrenceOverrides=overrides)
        first, back, second = self._round_trip(ev)

        self._assert_sidecar_contract(first, str(ev["uid"]))
        self.assertEqual(back["uid"], ev["uid"])
        self.assertEqual(back["start"], ev["start"])
        self.assertEqual(back["timeZone"], NY)
        self.assertEqual(back["status"], "confirmed")
        self.assertEqual(back["recurrenceRules"], ev["recurrenceRules"])
        self.assertEqual(back["recurrenceOverrides"], overrides)
        self.assertEqual(first, second, "to_ics → from_ics → to_ics 必须逐字节幂等")

    def test_field_level_patches_survive_round_trip_and_escaping(self):
        overrides = {
            "2026-03-08T02:30:00": {"status": "cancelled"},
            "2026-03-09T02:30:00": {
                "start": "2026-03-09T03:30:00",
                "duration": "PT45M",
                "title": "改期, 加长; 说明",
                "description": "第一行\n第二行",
            },
            "2026-03-10T02:30:00": {
                "status": "tentative",
                "alerts": [{"action": "display", "trigger": "-PT5M", "relatedTo": "start"}],
            },
        }
        ev = _event(recurrenceOverrides=overrides)
        first, back, second = self._round_trip(ev)

        self._assert_sidecar_contract(first, str(ev["uid"]))
        self.assertEqual(back["recurrenceOverrides"], overrides)
        self.assertEqual(back["status"], "confirmed")
        self.assertEqual(back["duration"], "PT30M")
        self.assertEqual(back["title"], "每日例会")
        vevent_head = first.split("BEGIN:VEVENT", 1)[1].split("X-RTC-EXTENSIONS", 1)[0]
        self.assertIn("STATUS:CONFIRMED", vevent_head)
        self.assertNotIn("STATUS:CANCELLED", vevent_head)
        self.assertIn('"status": "cancelled"', "\n".join(ics.unfold(first)))
        self.assertEqual(first, second)

    def test_event_cancellation_and_instance_reconfirmation_coexist(self):
        overrides = {"2026-03-09T02:30:00": {"status": "confirmed"}}
        ev = _event(status="cancelled", recurrenceOverrides=overrides)
        first, back, second = self._round_trip(ev)

        self.assertIn("STATUS:CANCELLED", first)
        self.assertEqual(back["status"], "cancelled")
        self.assertEqual(back["recurrenceOverrides"], overrides)
        self.assertEqual(first, second)

    def test_malformed_patch_objects_rejected_by_validator_and_converter(self):
        bad_overrides = (
            {"": {"status": "cancelled"}},
            {"2026-03-08T02:30:00": "cancelled"},
            {"2026-03-08T02:30:00": {"status": "done"}},
            {"2026-03-08T02:30:00": {"duration": "PT"}},
            {"2026-03-08T02:30:00": {"start": 123}},
            {"2026-03-09T02:30:00": {"start": "2026-03-09T03:30:00-04:00"}},
            {"2026-03-09T02:30:00": {"start": "2026-03-09T03:30:00[America/New_York]"}},
            {"2026-03-09T02:30:00": {"start": "2026-03-09T99:30:00"}},
            {"2026-03-08T02:30:00": {"alerts": [{"action": "email", "trigger": "-PT5M"}]}},
        )
        for overrides in bad_overrides:
            with self.subTest(overrides=overrides):
                ev = _event(recurrenceOverrides=overrides)
                with self.assertRaises(jsc.JSCalendarError):
                    jsc.validate_event(ev)
                with self.assertRaises(jsc.JSCalendarError):
                    conv.to_ics([ev])


class DstBoundaryOverrideCase(OverridesDstTestBase):
    def test_spring_forward_gap_override_keeps_wall_time_tzid_and_vtimezone(self):
        overrides = {
            SPRING_GAP: {"status": "cancelled"},
            "2026-03-09T02:30:00": {"start": "2026-03-09T03:30:00", "duration": "PT45M", "title": "改期"},
        }
        ev = _event(recurrenceOverrides=overrides)
        first, back, second = self._round_trip(ev)

        self._assert_sidecar_contract(first, str(ev["uid"]))
        self.assertIn("DTSTART;TZID=America/New_York:20260307T023000", first)
        self.assertIn("RRULE:FREQ=DAILY;COUNT=5", first)
        self.assertIn("BEGIN:VTIMEZONE", first)
        self.assertIn("TZID:America/New_York", first)
        self.assertIn("BEGIN:DAYLIGHT", first)
        self.assertIn("DTSTART:20260308T020000", first)
        self.assertIn("TZOFFSETFROM:-0500", first)
        self.assertIn("TZOFFSETTO:-0400", first)
        self.assertIn("TZNAME:EDT", first)
        self.assertIn("BEGIN:STANDARD", first)
        self.assertIn("DTSTART:20261101T020000", first)

        self.assertEqual(back["start"], "2026-03-07T02:30:00")
        self.assertEqual(back["timeZone"], NY)
        self.assertEqual(back["recurrenceRules"], [{"frequency": "daily", "count": 5}])
        self.assertEqual(back["recurrenceOverrides"], overrides)
        self.assertEqual(set(back["recurrenceOverrides"]), set(overrides), "覆盖实例不得丢失或重复")
        self.assertEqual(first, second)
        # 春切前后的墙钟不因偏移变化被平移：仅 RFC 9557 展示偏移随 DST 变化。
        self.assertEqual(jsc.format_rfc9557(back), "2026-03-07T02:30:00-05:00[America/New_York]")
        self.assertEqual(
            jsc.format_rfc9557(_event(start="2026-03-09T03:30:00")),
            "2026-03-09T03:30:00-04:00[America/New_York]",
        )

    def test_fall_back_overlap_override_keeps_wall_time_tzid_and_vtimezone(self):
        overrides = {
            FALL_OVERLAP: {"status": "cancelled"},
            "2026-11-02T01:30:00": {"start": "2026-11-02T03:00:00", "duration": "PT30M", "title": "消歧改期"},
        }
        ev = _event(
            uid="fall-series@rtc-kit",
            start="2026-10-31T01:30:00",
            recurrenceOverrides=overrides,
        )
        first, back, second = self._round_trip(ev)

        self._assert_sidecar_contract(first, "fall-series@rtc-kit")
        self.assertIn("DTSTART;TZID=America/New_York:20261031T013000", first)
        self.assertIn("BEGIN:DAYLIGHT", first)
        self.assertIn("BEGIN:STANDARD", first)
        self.assertIn("DTSTART:20261101T020000", first)
        self.assertIn("TZOFFSETFROM:-0400", first)
        self.assertIn("TZOFFSETTO:-0500", first)
        self.assertIn("TZNAME:EST", first)

        self.assertEqual(back["start"], "2026-10-31T01:30:00")
        self.assertEqual(back["timeZone"], NY)
        self.assertEqual(back["recurrenceOverrides"], overrides)
        self.assertEqual(set(back["recurrenceOverrides"]), set(overrides))
        self.assertEqual(first, second)
        self.assertEqual(jsc.format_rfc9557(back), "2026-10-31T01:30:00-04:00[America/New_York]")
        self.assertEqual(
            jsc.format_rfc9557(_event(start="2026-11-02T03:00:00")),
            "2026-11-02T03:00:00-05:00[America/New_York]",
        )

    def test_master_start_in_dst_gap_or_overlap_rejected_with_stable_codes(self):
        for wall, code in ((SPRING_GAP, jsc.E_GAP), (FALL_OVERLAP, jsc.E_OVERLAP)):
            with self.subTest(wall=wall, code=code):
                ev = _event(start=wall, recurrenceOverrides={wall: {"status": "cancelled"}})
                with self.assertRaises(jsc.JSCalendarError) as ctx:
                    jsc.validate_event(ev)
                self.assertEqual(ctx.exception.code, code)
                with self.assertRaises(jsc.JSCalendarError) as conv_ctx:
                    conv.to_ics([ev])
                self.assertEqual(conv_ctx.exception.code, code)
                with self.assertRaises(jsc.JSCalendarError) as fmt_ctx:
                    jsc.format_rfc9557(ev)
                self.assertEqual(fmt_ctx.exception.code, code)

    def test_override_start_in_dst_gap_or_overlap_rejected_with_stable_codes(self):
        """#325：PatchObject.start 与主事件同走 _resolve_wall，空档/重复不得绕过。"""
        for wall, code in ((SPRING_GAP, jsc.E_GAP), (FALL_OVERLAP, jsc.E_OVERLAP)):
            with self.subTest(wall=wall, code=code):
                ev = _event(recurrenceOverrides={wall: {"start": wall}})
                with self.assertRaises(jsc.JSCalendarError) as ctx:
                    jsc.validate_event(ev)
                self.assertEqual(ctx.exception.code, code)
                with self.assertRaises(jsc.JSCalendarError) as conv_ctx:
                    conv.to_ics([ev])
                self.assertEqual(conv_ctx.exception.code, code)

    def test_utc_form_override_start_is_accepted(self):
        overrides = {"2026-03-09T02:30:00": {"start": "2026-03-09T03:30:00Z"}}
        ev = _event(recurrenceOverrides=overrides)
        jsc.validate_event(ev)
        first, back, second = self._round_trip(ev)
        self.assertEqual(back["recurrenceOverrides"], overrides)
        self.assertEqual(first, second)

    def test_many_overrides_across_both_transitions_fold_without_loss(self):
        keys = [
            "2026-03-07T02:30:00",
            SPRING_GAP,
            "2026-03-09T02:30:00",
            "2026-10-31T01:30:00",
            FALL_OVERLAP,
            "2026-11-02T01:30:00",
        ]
        overrides = {
            key: (
                {"status": "cancelled"}
                if index % 2 == 0
                else {"status": "tentative", "title": f"实例 {index}：改期; 备注"}
            )
            for index, key in enumerate(keys)
        }
        ev = _event(uid="long-ov@rtc-kit", recurrenceOverrides=overrides)
        first, back, second = self._round_trip(ev)

        self.assertIn("X-RTC-EXTENSIONS:", first)
        self.assertTrue(
            any(line.startswith(" ") for line in first.splitlines()),
            "长覆盖表必须按 RFC 5545 折行",
        )
        self.assertEqual(back["recurrenceOverrides"], overrides)
        self.assertEqual(len(back["recurrenceOverrides"]), len(keys))
        self.assertEqual(first, second)


class IdempotencyCase(OverridesDstTestBase):
    def test_multi_event_to_ics_from_ics_to_ics_byte_identical(self):
        spring = _event(recurrenceOverrides={SPRING_GAP: {"status": "cancelled"}})
        fall = _event(
            uid="fall-series@rtc-kit",
            start="2026-10-31T01:30:00",
            recurrenceOverrides={FALL_OVERLAP: {"status": "cancelled"}},
        )
        first = conv.to_ics([spring, fall])
        back = conv.from_ics(first)
        second = conv.to_ics(back)

        self.assertEqual(_vevent_count(first), 2)
        self.assertEqual(len(back), 2)
        self.assertEqual(first.count("BEGIN:VTIMEZONE"), 1, "同 TZID 只输出一个 VTIMEZONE")
        self.assertEqual(back[0]["recurrenceOverrides"], spring["recurrenceOverrides"])
        self.assertEqual(back[1]["recurrenceOverrides"], fall["recurrenceOverrides"])
        self.assertEqual(back[0]["uid"], spring["uid"])
        self.assertEqual(back[1]["uid"], fall["uid"])
        self.assertEqual(first, second)

    def test_object_layer_serialize_load_serialize_preserves_overrides(self):
        overrides = {
            SPRING_GAP: {"status": "cancelled"},
            "2026-03-09T02:30:00": {"start": "2026-03-09T03:30:00", "duration": "PT45M"},
        }
        ev = _event(recurrenceOverrides=overrides)
        first = jsc.serialize_event(ev)
        loaded = jsc.load_event(first)
        second = jsc.serialize_event(loaded)

        self.assertEqual(loaded["recurrenceOverrides"], overrides)
        self.assertEqual(loaded["start"], ev["start"])
        self.assertEqual(loaded["timeZone"], NY)
        self.assertEqual(first, second)

    def test_overrides_survive_alongside_extensions_and_unknown_properties(self):
        ev = _event(
            recurrenceOverrides={SPRING_GAP: {"status": "cancelled"}},
            **{"x-rtc:expectFires": 5},
        )
        first, back, second = self._round_trip(ev)

        self.assertEqual(back["recurrenceOverrides"], ev["recurrenceOverrides"])
        self.assertEqual(back["x-rtc:expectFires"], 5)
        raw = ics.parse_calendar(first)
        self.assertEqual(len(raw["events"]), 1)
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
