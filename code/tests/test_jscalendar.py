#!/usr/bin/env python3
"""#182 P1/P2 回归：JSCalendar 对象契约、偏移/时区冲突、DST 空档与重复、RFC 9557 单向生成、默认值不写回。

零运行时依赖：被测模块只用标准库；`jsonschema`（dev 依赖）只在 schema 用例里用来跑
`contract/jscalendar.schema.json`，与 `validate_event` 互为独立拦截路径。运行：

    python code/tests/test_jscalendar.py
"""

from __future__ import annotations

import json
import sys
import unittest
from datetime import timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
import rtc_jscalendar as jsc  # noqa: E402

SCHEMA_PATH = REPO / "contract" / "jscalendar.schema.json"

try:
    import jsonschema
except ImportError:  # pragma: no cover - dev 依赖缺失时整类跳过
    HAVE_JSONSCHEMA = False
else:
    HAVE_JSONSCHEMA = True

NY = "America/New_York"
SH = "Asia/Shanghai"


def _errors(obj: object) -> list[object]:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    return list(validator.iter_errors(obj))


def _event(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "@type": "Event",
        "uid": "wake-20261207",
        "start": "2026-12-07T20:19:00",
        "timeZone": SH,
    }
    base.update(over)
    return base


@unittest.skipUnless(HAVE_JSONSCHEMA, "本解释器没有 jsonschema")
class SchemaContractCase(unittest.TestCase):
    """`contract/jscalendar.schema.json` 必须接受合法对象、拒绝错形状。"""

    def test_valid_event_passes(self):
        obj = _event(duration="PT25M", title="起床", **{"x-rtc:expectFires": 6})
        self.assertEqual(_errors(obj), [])

    def test_missing_required_rejected(self):
        for key in ("uid", "start", "timeZone"):
            obj = _event()
            obj.pop(key)
            self.assertTrue(_errors(obj), f"缺 {key} 必须被 schema 拒绝")

    def test_rfc9557_string_in_start_rejected(self):
        # 对象层不许嵌套字符串层：塞 9557 就是第二个真相源
        for bad in (
            "2026-12-07T20:19:00+08:00[Asia/Shanghai]",
            "2026-12-07T20:19:00+08:00",
            "2026-12-07T20:19:00[Asia/Shanghai]",
        ):
            self.assertTrue(_errors(_event(start=bad)), f"start={bad!r} 必须被拒")

    def test_utc_form_rules(self):
        self.assertEqual(_errors(_event(start="2026-12-07T12:00:00Z", timeZone="Etc/UTC")), [])
        utc_bare = _event(start="2026-12-07T12:00:00Z")
        utc_bare.pop("timeZone")
        self.assertEqual(_errors(utc_bare), [], "UTC 形式可省 timeZone（Z 本身就是显式声明）")
        # 借 UTC 写法挂非 UTC 时区：拒绝
        self.assertTrue(_errors(_event(start="2026-12-07T12:00:00Z", timeZone=SH)))

    def test_extension_prefix_and_unknown_properties(self):
        # 标准要求未知属性原样保留 → schema 放行；x- 命名细则由 validate_event 兜底
        obj = _event(color="#ffcc00", **{"x-rtc:ackPolicy": "required", "x-other:foo": 1})
        self.assertEqual(_errors(obj), [])

    def test_duration_shapes(self):
        for good in ("PT25M", "P1D", "PT1H30M", "P1Y2M3DT4H5M6S"):
            self.assertEqual(_errors(_event(duration=good)), [], f"{good} 应是合法时长")
        for bad in ("P", "PT", "25M", "PT0", "T30M", ""):
            self.assertTrue(_errors(_event(duration=bad)), f"{bad!r} 必须被拒")

    def test_wrong_type_or_status_rejected(self):
        self.assertTrue(_errors(_event(**{"@type": "Task"})))
        self.assertTrue(_errors(_event(status="done")))
        self.assertTrue(_errors(_event(privacy="friends")))
        self.assertTrue(_errors(_event(status="confirmed", privacy="private")) == [])


class ValidateCase(unittest.TestCase):
    """运行期校验：纯标准库，判断口径与 schema 同源，命名细则更严。"""

    def _bad(self, obj: object, hint: str) -> None:
        with self.assertRaisesRegex(jsc.JSCalendarError, hint):
            jsc.validate_event(obj)  # type: ignore[arg-type]

    def test_valid_object_passes(self):
        jsc.validate_event(_event(duration="PT25M", title="起床", **{"x-rtc:expectFires": 6}))

    def test_missing_required(self):
        self._bad(_event(**{"@type": "Task"}), "Event")
        self._bad(_event(uid=""), "uid")
        obj = _event()
        obj.pop("start")
        self._bad(obj, "start")
        local = _event()
        local.pop("timeZone")
        self._bad(local, "timeZone")

    def test_9557_string_in_start(self):
        self._bad(_event(start="2026-12-07T20:19:00+08:00[Asia/Shanghai]"), "9557")
        self._bad(_event(start="2026-12-07T20:19:00+08:00"), "不带偏移")
        self._bad(_event(start="2026-13-07T20:19:00"), "不是合法时间")

    def test_utc_form_zone_rules(self):
        jsc.validate_event(_event(start="2026-12-07T12:00:00Z", timeZone="Etc/UTC"))
        self._bad(_event(start="2026-12-07T12:00:00Z", timeZone=SH), "UTC 别名")

    def test_field_shapes(self):
        self._bad(_event(duration="P"), "duration")
        self._bad(_event(title=""), "title")
        self._bad(_event(description=1), "description")
        self._bad(_event(status="done"), "status")
        self._bad(_event(privacy="friends"), "privacy")
        self._bad(_event(created="2026-12-07T20:19:00"), "created")
        self._bad(_event(recurrenceRules={"frequency": "daily"}), "recurrenceRules")
        self._bad(_event(recurrenceRules=[{"interval": 2}]), "frequency")

    def test_extension_naming_enforced(self):
        jsc.validate_event(_event(**{"x-rtc:expectFires": 6}))
        self._bad(_event(**{"x-other:foo": 1}), "x-rtc")
        self._bad(_event(**{"x-rtc:": 1}), "x-rtc")
        self._bad(_event(**{"x-rtc:bad name": 1}), "x-rtc")

    def test_not_an_object(self):
        self._bad([], "必须是对象")
        self._bad("2026-12-07T20:19:00", "必须是对象")


class ConflictCase(unittest.TestCase):
    """偏移与时区名冲突：明确报错，不静默换算、不取一侧。"""

    def test_matching_offset_passes(self):
        obj = jsc.to_jscalendar(uid="w", start="2026-12-07T20:19:00+08:00", time_zone=SH)
        self.assertEqual(obj["start"], "2026-12-07T20:19:00")
        self.assertEqual(obj["timeZone"], SH)

    def test_foreign_offset_rejected(self):
        # +08:00[America/New_York] 是典型缺陷：偏移被当成身份
        for start in ("2026-12-07T20:19:00+08:00", "2026-07-01T20:19:00+08:00"):
            with self.assertRaisesRegex(jsc.JSCalendarError, "冲突"):
                jsc.to_jscalendar(uid="w", start=start, time_zone=NY)

    def test_zone_offset_accepted_in_both_seasons(self):
        winter = jsc.to_jscalendar(uid="w", start="2026-01-05T08:00:00-05:00", time_zone=NY)
        summer = jsc.to_jscalendar(uid="w", start="2026-07-06T08:00:00-04:00", time_zone=NY)
        self.assertEqual(winter["start"], "2026-01-05T08:00:00")
        self.assertEqual(summer["start"], "2026-07-06T08:00:00")

    def test_unloadable_zone_rejected(self):
        with self.assertRaisesRegex(jsc.JSCalendarError, "无法加载"):
            jsc.to_jscalendar(uid="w", start="2026-12-07T20:19:00", time_zone="Mars/Olympus")
        with self.assertRaisesRegex(jsc.JSCalendarError, "timeZone"):
            jsc.to_jscalendar(uid="w", start="2026-12-07T20:19:00", time_zone="")
        with self.assertRaisesRegex(jsc.JSCalendarError, "非法字符"):
            jsc.to_jscalendar(uid="w", start="2026-12-07T20:19:00", time_zone="Asia/Shang hai")


class DstCase(unittest.TestCase):
    """春切空档 / 秋切重复：至少各一条，行为必须是「明确拒绝」。"""

    def test_spring_forward_gap_rejected(self):
        # 2026-03-08 02:00 拨快到 03:00：本地 02:30 不存在
        for start in ("2026-03-08T02:30:00", "2026-03-08T02:30:00-05:00"):
            with self.assertRaisesRegex(jsc.JSCalendarError, "空档"):
                jsc.to_jscalendar(uid="w", start=start, time_zone=NY)

    def test_fall_back_overlap_rejected(self):
        # 2026-11-01 02:00 拨慢到 01:00：本地 01:30 出现两次
        for start in ("2026-11-01T01:30:00", "2026-11-01T01:30:00-04:00"):
            with self.assertRaisesRegex(jsc.JSCalendarError, "重复"):
                jsc.to_jscalendar(uid="w", start=start, time_zone=NY)

    def test_wall_clock_after_transition_is_unambiguous(self):
        obj = jsc.to_jscalendar(uid="w", start="2026-03-08T09:00:00", time_zone=NY)
        self.assertEqual(obj["start"], "2026-03-08T09:00:00")
        self.assertEqual(jsc.format_rfc9557(obj), "2026-03-08T09:00:00-04:00[America/New_York]")

    def test_gap_and_overlap_rejected_by_validate_event_too(self):
        for start in ("2026-03-08T02:30:00", "2026-11-01T01:30:00"):
            with self.assertRaises(jsc.JSCalendarError):
                jsc.validate_event(_event(start=start, timeZone=NY))


class Rfc9557Case(unittest.TestCase):
    """字符串只能由对象单向生成，且没有反向入口。"""

    def test_local_time_rendering(self):
        obj = jsc.to_jscalendar(
            uid="wake-20261207",
            start="2026-12-07T20:19:00+08:00",
            time_zone=SH,
            duration="PT25M",
            title="起床",
        )
        self.assertEqual(jsc.format_rfc9557(obj), "2026-12-07T20:19:00+08:00[Asia/Shanghai]")

    def test_utc_rendering_keeps_explicit_zone(self):
        obj = jsc.to_jscalendar(uid="u", start="2026-12-07T12:00:00+00:00", time_zone="Etc/UTC")
        self.assertEqual(jsc.format_rfc9557(obj), "2026-12-07T12:00:00Z[Etc/UTC]")
        bare = _event(start="2026-12-07T12:00:00Z")
        bare.pop("timeZone")
        self.assertEqual(jsc.format_rfc9557(bare), "2026-12-07T12:00:00Z[Etc/UTC]")

    def test_negative_offset_rendering(self):
        obj = jsc.to_jscalendar(uid="w", start="2026-01-05T08:00:00-05:00", time_zone=NY)
        self.assertEqual(jsc.format_rfc9557(obj), "2026-01-05T08:00:00-05:00[America/New_York]")

    def test_no_reverse_api(self):
        for name in ("parse_rfc9557", "from_rfc9557", "parse_9557", "load_rfc9557"):
            self.assertFalse(hasattr(jsc, name), f"不许有反向入口 {name}")

    def test_9557_string_cannot_enter_object_layer(self):
        text = "2026-12-07T20:19:00+08:00[Asia/Shanghai]"
        with self.assertRaises(jsc.JSCalendarError):
            jsc.to_jscalendar(uid="w", start=text, time_zone=SH)
        with self.assertRaises(jsc.JSCalendarError):
            jsc.validate_event(_event(start=text))
        with self.assertRaises(jsc.JSCalendarError):
            jsc.load_event(json.dumps(_event(start=text)))


class DefaultCase(unittest.TestCase):
    """默认值不写回；读 → 写 → 读幂等。"""

    def test_zero_duration_omitted(self):
        obj = jsc.to_jscalendar(uid="w", start="2026-12-07T20:19:00", time_zone=SH)
        self.assertNotIn("duration", obj)
        self.assertNotIn("PT0S", jsc.serialize_event(obj))

    def test_explicit_default_dropped_on_serialize(self):
        obj = _event(duration="PT0S", title="起床")
        text = jsc.serialize_event(obj)
        self.assertNotIn("PT0S", text)
        self.assertIn("起床", text)

    def test_none_extensions_dropped(self):
        obj = jsc.to_jscalendar(
            uid="w",
            start="2026-12-07T20:19:00",
            time_zone=SH,
            extensions={"x-rtc:repeatGroup": None, "x-rtc:ackPolicy": "required"},
        )
        self.assertNotIn("x-rtc:repeatGroup", obj)
        self.assertEqual(obj["x-rtc:ackPolicy"], "required")

    def test_read_write_read_is_idempotent(self):
        obj = jsc.to_jscalendar(
            uid="wake-20261207",
            start="2026-12-07T20:19:00+08:00",
            time_zone=SH,
            end="2026-12-07T20:44:00+08:00",
            title="起床",
            extensions={"x-rtc:expectFires": 6},
        )
        first = jsc.serialize_event(obj)
        again = jsc.load_event(first)
        self.assertEqual(again, obj)
        self.assertEqual(jsc.serialize_event(again), first)
        # 二次写回不会多出默认值字段
        self.assertNotIn("PT0S", first)

    def test_extensions_survive_round_trip(self):
        obj = jsc.to_jscalendar(
            uid="w",
            start="2026-12-07T20:19:00",
            time_zone=SH,
            extensions={"x-rtc:expectFires": 6, "x-rtc:repeatGroup": "morning"},
        )
        again = jsc.load_event(jsc.serialize_event(obj))
        self.assertEqual(again["x-rtc:expectFires"], 6)
        self.assertEqual(again["x-rtc:repeatGroup"], "morning")

    def test_duration_and_end_are_exclusive(self):
        with self.assertRaisesRegex(jsc.JSCalendarError, "只能给一个"):
            jsc.to_jscalendar(
                uid="w",
                start="2026-12-07T20:19:00",
                time_zone=SH,
                duration="PT25M",
                end="2026-12-07T20:44:00",
            )
        with self.assertRaisesRegex(jsc.JSCalendarError, "晚于 start"):
            jsc.to_jscalendar(uid="w", start="2026-12-07T20:19:00", time_zone=SH, end="2026-12-07T20:00:00")

    def test_duration_from_timedelta(self):
        obj = jsc.to_jscalendar(
            uid="w", start="2026-12-07T20:19:00", time_zone=SH, duration=timedelta(hours=1, minutes=30)
        )
        self.assertEqual(obj["duration"], "PT1H30M")
        with self.assertRaisesRegex(jsc.JSCalendarError, "负时长"):
            jsc.to_jscalendar(
                uid="w", start="2026-12-07T20:19:00", time_zone=SH, duration=timedelta(minutes=-5)
            )
        with self.assertRaisesRegex(jsc.JSCalendarError, "亚秒"):
            jsc.to_jscalendar(
                uid="w",
                start="2026-12-07T20:19:00",
                time_zone=SH,
                duration=timedelta(seconds=1, microseconds=5),
            )
        with self.assertRaisesRegex(jsc.JSCalendarError, "duration"):
            jsc.to_jscalendar(uid="w", start="2026-12-07T20:19:00", time_zone=SH, duration="25 分钟")

    def test_bad_inputs(self):
        with self.assertRaisesRegex(jsc.JSCalendarError, "uid"):
            jsc.to_jscalendar(uid="", start="2026-12-07T20:19:00", time_zone=SH)
        with self.assertRaisesRegex(jsc.JSCalendarError, "title"):
            jsc.to_jscalendar(uid="w", start="2026-12-07T20:19:00", time_zone=SH, title="")
        with self.assertRaisesRegex(jsc.JSCalendarError, "必须是 datetime"):
            jsc.to_jscalendar(uid="w", start=12345, time_zone=SH)  # type: ignore[arg-type]
        with self.assertRaisesRegex(jsc.JSCalendarError, "x-rtc"):
            jsc.to_jscalendar(uid="w", start="2026-12-07T20:19:00", time_zone=SH, extensions={"x-foo:bar": 1})
        with self.assertRaisesRegex(jsc.JSCalendarError, "JSON"):
            jsc.load_event("{not json")
        with self.assertRaisesRegex(jsc.JSCalendarError, "JSON 对象"):
            jsc.load_event("[]")
        with self.assertRaisesRegex(jsc.JSCalendarError, "JSON 文本"):
            jsc.load_event(123)  # type: ignore[arg-type]


class UnknownPropertyCase(unittest.TestCase):
    """裁剪四类边界：必填保留；自有可选与 ``x-rtc:*`` 的 null 裁掉；未知/厂商属性原样保留（含 null）。"""

    def test_required_null_still_rejected(self):
        # 必填字段被置 null：行为与改动前一致——裁剪保留，校验拒绝。
        for key in ("@type", "uid", "start"):
            obj = _event()
            obj[key] = None
            with self.assertRaises(jsc.JSCalendarError):
                jsc.validate_event(obj)

    def test_owned_optional_null_dropped(self):
        obj = _event(title=None, duration=None, description=None)
        stripped = jsc.strip_defaults(obj)
        self.assertNotIn("title", stripped)
        self.assertNotIn("duration", stripped)
        self.assertNotIn("description", stripped)
        self.assertEqual(stripped["timeZone"], SH)

    def test_extension_null_dropped(self):
        obj = _event(**{"x-rtc:repeatGroup": None, "x-rtc:ackPolicy": "required"})
        stripped = jsc.strip_defaults(obj)
        self.assertNotIn("x-rtc:repeatGroup", stripped)
        self.assertEqual(stripped["x-rtc:ackPolicy"], "required")

    def test_unknown_null_property_preserved(self):
        # 回归：未知/厂商属性的 null 不再被一刀切抹掉。
        obj = _event(**{"example.com:flag": None, "vendor:tag": "alpha"})
        stripped = jsc.strip_defaults(obj)
        self.assertIn("example.com:flag", stripped)
        self.assertIsNone(stripped["example.com:flag"])
        self.assertEqual(stripped["vendor:tag"], "alpha")

    def test_unknown_properties_round_trip_unchanged(self):
        unknown = {"nested": None, "tags": ["alpha", None], "flag": True}
        obj = _event(**{"example.com:meta": unknown, "example.com:flag": None})
        again = jsc.load_event(jsc.serialize_event(obj))
        self.assertEqual(again, obj)
        self.assertEqual(again["example.com:meta"], unknown)
        self.assertIsNone(again["example.com:flag"])
        # 读 → 写 → 读 → 写：二次序列化与首次逐字符一致
        self.assertEqual(jsc.serialize_event(again), jsc.serialize_event(obj))


class OwnedOptionalCoverageCase(unittest.TestCase):
    """_OWNED_OPTIONAL must cover every optional Event property the schema declares.

    Otherwise a null on that property is kept as if it were an unknown property.
    """

    def test_owned_list_covers_schema_event_properties(self):
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        declared = set(schema["$defs"]["event"]["properties"])
        optional = declared - set(jsc._REQUIRED_KEYS)
        missing = sorted(optional - set(jsc._OWNED_OPTIONAL))
        self.assertEqual(missing, [], f"declared in the schema but not listed as owned optional: {missing}")

    def test_alert_and_override_nulls_dropped(self):
        obj = _event(alerts=None, alertOverrides=None, recurrenceOverrides=None)
        out = json.loads(jsc.serialize_event(obj))
        for key in ("alerts", "alertOverrides", "recurrenceOverrides"):
            self.assertNotIn(key, out)

    def test_alert_and_override_values_kept(self):
        alerts = [{"action": "display", "trigger": "-PT15M"}]
        overrides = {"2026-12-13T09:00:00": {"status": "cancelled"}}
        obj = _event(alerts=alerts, recurrenceOverrides=overrides)
        again = jsc.load_event(jsc.serialize_event(obj))
        self.assertEqual(again["alerts"], alerts)
        self.assertEqual(again["recurrenceOverrides"], overrides)

    @unittest.skipUnless(HAVE_JSONSCHEMA, "本解释器没有 jsonschema")
    def test_serialized_owned_nulls_pass_schema(self):
        # timeZone excluded: a local start without timeZone is rejected by design (time-model §5).
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        optional = set(schema["$defs"]["event"]["properties"]) - set(jsc._REQUIRED_KEYS)
        nulls = {key: None for key in sorted(optional) if key != "timeZone"}
        out = json.loads(jsc.serialize_event(_event(**nulls)))
        self.assertEqual(_errors(out), [])


class WindowProjectionCase(unittest.TestCase):
    """从现有账本窗口字段投影，缺字段不补默认值。"""

    def test_ledger_window_projection(self):
        window = {
            "id": "wake",
            "label": "起床",
            "start": "2026-12-07T07:00:00+08:00",
            "end": "2026-12-07T07:25:00+08:00",
            "expectFires": 6,
            "state": "pending",
        }
        obj = jsc.from_window(window, time_zone=SH)
        self.assertEqual(obj["uid"], "wake")
        self.assertEqual(obj["title"], "起床")
        self.assertEqual(obj["duration"], "PT25M")
        self.assertEqual(obj["x-rtc:expectFires"], 6)
        self.assertNotIn("state", obj, "账本运行态不属于事件模型")
        self.assertEqual(window["state"], "pending", "投影只读，不改源对象")
        self.assertNotIn("timeZone", window, "投影不回写源对象")

    def test_uid_override_and_missing_identity(self):
        obj = jsc.from_window(
            {"id": "wake", "start": "2026-12-07T07:00:00+08:00", "end": "2026-12-07T07:25:00+08:00"},
            time_zone=SH,
            uid="deadbeef@rtc-kit",
        )
        self.assertEqual(obj["uid"], "deadbeef@rtc-kit")
        self.assertNotIn("title", obj)
        with self.assertRaisesRegex(jsc.JSCalendarError, "稳定身份"):
            jsc.from_window({"start": "2026-12-07T07:00:00+08:00"}, time_zone=SH)


class NoExpansionCase(unittest.TestCase):
    """不预展开长周期：只存规则。"""

    def test_long_recurrence_stays_one_rule(self):
        obj = jsc.to_jscalendar(uid="daily", start="2026-12-07T07:00:00", time_zone=SH)
        obj["recurrenceRules"] = [{"frequency": "daily", "count": 3650}]
        jsc.validate_event(obj)
        text = jsc.serialize_event(obj)
        self.assertEqual(len(json.loads(text)["recurrenceRules"]), 1)
        self.assertNotIn("recurrenceOverrides", text)
        for name in ("expand_recurrence", "expand", "instances"):
            self.assertFalse(hasattr(jsc, name), f"模型层不做展开：{name}")


class DefaultsConstantCase(unittest.TestCase):
    def test_defaults_are_read_only_and_minimal(self):
        self.assertEqual(jsc.DEFAULTS["duration"], "PT0S")
        with self.assertRaises(TypeError):
            jsc.DEFAULTS["duration"] = "P1D"  # type: ignore[index]


@unittest.skipUnless(HAVE_JSONSCHEMA, "本解释器没有 jsonschema")
class SchedulingContractCase(unittest.TestCase):
    """#199：RTC 提醒/周期语义映射到 JSCalendar 标准属性，schema 与运行时同口径。"""

    def _scheduled(self, **extra: object) -> dict[str, object]:
        obj = _event(
            recurrenceRules=[{"frequency": "daily", "count": 10}],
            alerts=[{"action": "display", "trigger": "-PT15M", "relatedTo": "start"}],
            **{"x-rtc:expectFires": 10},
        )
        obj.update(extra)
        return obj

    def test_schema_accepts_alerts_and_overrides(self):
        obj = self._scheduled(
            recurrenceOverrides={"2026-12-08T07:00:00": {"status": "cancelled"}},
            alertOverrides={"2026-12-09T07:00:00": {"action": "display", "trigger": "-PT5M"}},
        )
        self.assertEqual(_errors(obj), [])
        jsc.validate_event(obj)

    def test_schema_rejects_bad_alert_shape(self):
        for bad in (
            {"action": "email", "trigger": "-PT15M"},
            {"action": "display", "trigger": "15M"},
            {"action": "display", "trigger": "-PT15M", "relatedTo": "middle"},
        ):
            obj = self._scheduled(alerts=[bad])
            self.assertTrue(_errors(obj), f"schema 应拒绝 alert={bad!r}")

    def test_runtime_validator_rejects_bad_alert_shape(self):
        with self.assertRaisesRegex(jsc.JSCalendarError, "action"):
            jsc.validate_event(self._scheduled(alerts=[{"action": "email", "trigger": "-PT15M"}]))
        with self.assertRaisesRegex(jsc.JSCalendarError, "trigger"):
            jsc.validate_event(self._scheduled(alerts=[{"action": "display", "trigger": "PT"}]))

    def test_runtime_validator_rejects_bad_overrides(self):
        with self.assertRaisesRegex(jsc.JSCalendarError, "recurrenceId"):
            jsc.validate_event(self._scheduled(recurrenceOverrides={"": {"status": "cancelled"}}))
        with self.assertRaisesRegex(jsc.JSCalendarError, "status"):
            jsc.validate_event(self._scheduled(recurrenceOverrides={"2026-12-08": {"status": "done"}}))

    def test_private_expect_fires_survives_standard_mapping(self):
        obj = self._scheduled()
        jsc.validate_event(obj)
        self.assertEqual(obj["x-rtc:expectFires"], 10)
        self.assertIn("alerts", jsc.serialize_event(obj))


if __name__ == "__main__":
    unittest.main()
