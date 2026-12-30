#!/usr/bin/env python3
"""JSCalendar（RFC 8984）对象 + RFC 9557 单向字符串层（issue #182 P1/P2）。

三层分工（规范见 ``docs/time-model.md``）：

- **对象层**：``JSCalendarEvent``，``start``（本地时间）+ ``timeZone``（IANA 名）分离，
  身份与时区分开存，换算不漂瞬时；
- **字符串层**：``format_rfc9557`` 只由对象单向生成 ``<本地时间><偏移>[<IANA 名>]``，
  **不提供反向解析**——反向就是第二个真相源；
- **交换层**：ICS 由对象经 P3 转换出口，本模块不做 ``to_ics`` / ``from_ics``。

硬规则（违反即抛 ``JSCalendarError``，不静默取一侧）：

1. ``start`` 只存本地时间（或 UTC 的 ``Z`` 形式）；带偏移或 ``[...]`` 的 9557 字符串一律拒绝；
2. 输入偏移与 ``timeZone`` 在该墙钟上的偏移不一致 → 拒绝（``+08:00[America/New_York]`` 这类）；
3. DST 春切空档（墙钟不存在）与秋切重复（同一墙钟出现两次）→ 拒绝，不按 ``fold`` 猜；
4. 等于默认值的属性不写回（``duration`` 的 ``PT0S``、空 ``title`` 不进 JSON）。

运行时零第三方依赖（只用标准库 ``zoneinfo``）；``jsonschema`` 只出现在测试层，
用来对 ``contract/jscalendar.schema.json`` 跑一遍契约，确保「代码判断」与「schema 判断」同源。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any, Literal, Required, TypedDict, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = [
    "DEFAULTS",
    "JSCalendarEvent",
    "JSCalendarError",
    "format_rfc9557",
    "from_window",
    "load_event",
    "serialize_event",
    "strip_defaults",
    "to_jscalendar",
    "validate_event",
]

JSCalendarEvent = TypedDict(
    "JSCalendarEvent",
    {
        "@type": Required[Literal["Event"]],
        "uid": Required[str],
        "start": Required[str],
        "timeZone": str,
        "duration": str,
        "title": str,
        "description": str,
        "status": Literal["confirmed", "cancelled", "tentative"],
        "privacy": Literal["public", "private", "secret"],
        "created": str,
        "updated": str,
        "recurrenceRules": list[dict[str, Any]],
    },
    total=False,
)
"""RFC 8984 Event 子集的静态形状。``x-rtc:*`` 扩展键不在字形里，运行时以 ``dict`` 承载。"""

#: 必填属性永远序列化；其余属性等于默认值时不写回（#182 P2）。
_REQUIRED_KEYS: tuple[str, ...] = ("@type", "uid", "start")

#: 默认值表：等于默认值 = 不写回。``@type`` 虽是默认值但属必填，故不会被裁掉。
#: ``title`` 不在表里：显式空串是「缺信息」，按 schema 拒绝，不当成默认值悄悄裁掉。
DEFAULTS: Mapping[str, object] = MappingProxyType({"@type": "Event", "duration": "PT0S"})

#: 本层自有的可选属性：``None`` 视为缺省，序列化时裁掉；未知属性不在此列。
_OWNED_OPTIONAL: frozenset[str] = frozenset(
    {
        "timeZone",
        "duration",
        "title",
        "description",
        "status",
        "privacy",
        "created",
        "updated",
        "recurrenceRules",
        "alerts",
        "alertOverrides",
        "recurrenceOverrides",
    }
)

#: RTC 自有扩展前缀：``None`` 同样视为缺省，裁掉。
_EXTENSION_PREFIX = "x-rtc:"

#: 序列化时的字段顺序，其余（含 ``x-rtc:*``）按字典序追加，保证内容可复现。
_FIELD_ORDER: tuple[str, ...] = (
    "@type",
    "uid",
    "start",
    "timeZone",
    "duration",
    "title",
    "description",
    "status",
    "privacy",
    "created",
    "updated",
    "recurrenceRules",
)

_UTC_ZONES: frozenset[str] = frozenset({"Etc/UTC", "UTC", "Etc/GMT", "GMT"})
_START_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z?$")
_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z$")
_ANNOTATION_RE = re.compile(r"[\[\]()]")
_DURATION_RE = re.compile(r"^-?P(?:\d+W|(?:\d+Y)?(?:\d+M)?(?:\d+D)?(?:T(?:\d+H)?(?:\d+M)?(?:\d+S)?)?)$")
_EXTENSION_RE = re.compile(r"^x-rtc:[A-Za-z0-9][A-Za-z0-9_-]*$")
_RECURRENCE_FREQUENCIES = frozenset(
    {"yearly", "monthly", "weekly", "daily", "hourly", "minutely", "secondly"}
)
_BYDAY_RE = re.compile(r"^([+-]?[0-9]{1,2})?(MO|TU|WE|TH|FR|SA|SU)$")


_ALERT_ACTIONS = frozenset({"display"})


#: 稳定拒绝码：宿主 Python 核与 OpenPrism JS 核共用同一套词汇，黄金样本按码钉住，
#: 不按自然语言消息文本匹配。形状类错误不带码（``code is None``）。
E_UNKNOWN_ZONE = "E_UNKNOWN_ZONE"
E_OFFSET_SECONDS = "E_OFFSET_SECONDS"
E_GAP = "E_GAP"
E_OVERLAP = "E_OVERLAP"
E_OFFSET_ZONE_MISMATCH = "E_OFFSET_ZONE_MISMATCH"


class JSCalendarError(ValueError):
    """对象或 RFC 9557 生成被契约拒绝：冲突与歧义必须显式失败，禁止静默兜底。

    ``code`` 是稳定拒绝码（见上方常量）；形状类错误为 ``None``。
    """

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


def _zone(name: object) -> ZoneInfo:
    """取 IANA 时区；加载不到直接报错（与旧账本「回退固定偏移」口径刻意不同）。"""
    if not isinstance(name, str) or not name:
        raise JSCalendarError(f"timeZone 必须是非空 IANA 时区名：{name!r}")
    if _ANNOTATION_RE.search(name) or any(ch.isspace() for ch in name):
        raise JSCalendarError(f"timeZone 含非法字符（注解/空白）：{name!r}")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, KeyError, ValueError, OSError) as exc:
        raise JSCalendarError(
            f"timeZone 无法加载（名字拼错或缺 tzdata）：{name!r}", code=E_UNKNOWN_ZONE
        ) from exc


def _is_utc_zone(name: str) -> bool:
    return name in _UTC_ZONES


def _parse_dt(value: object, *, what: str) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        if _ANNOTATION_RE.search(value):
            raise JSCalendarError(f"{what} 不能携带 [...] 注解（那是 RFC 9557 字符串形态）：{value!r}")
        try:
            return datetime.fromisoformat(value)
        except ValueError as exc:
            raise JSCalendarError(f"{what} 不是合法 ISO 8601：{value!r}") from exc
    raise JSCalendarError(f"{what} 必须是 datetime 或 ISO 8601 字符串：{type(value).__name__}")


def _format_offset(offset: timedelta) -> str:
    total = int(offset.total_seconds())
    if total % 60:
        raise JSCalendarError("偏移含秒，RFC 9557 的 offset 只到分钟，拒绝静默截断", code=E_OFFSET_SECONDS)
    sign = "-" if total < 0 else "+"
    total = abs(total)
    return f"{sign}{total // 3600:02d}:{total % 3600 // 60:02d}"


def _format_duration(value: timedelta) -> str:
    total = int(value.total_seconds())
    if total < 0:
        raise JSCalendarError("duration 不接受负时长（由 RTC 生成的事件一律向后）")
    if value.microseconds:
        raise JSCalendarError("duration 含亚秒，本层只支持整秒，拒绝静默取整")
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    body = f"{days}D" if days else ""
    clock = f"{hours}H" if hours else ""
    if minutes:
        clock += f"{minutes}M"
    if seconds:
        clock += f"{seconds}S"
    if clock:
        body = f"{body}T{clock}"
    return f"P{body or 'T0S'}"


def _valid_duration(text: object) -> bool:
    return (
        isinstance(text, str)
        and bool(_DURATION_RE.match(text))
        and not text.endswith(("P", "T"))
        and any(ch.isdigit() for ch in text)
    )


def _resolve_wall(wall: datetime, zone: ZoneInfo, *, what: str) -> timedelta:
    """把无偏移墙钟放进时区：空档 / 重复一律报错，返回唯一偏移。"""
    early = wall.replace(tzinfo=zone, fold=0)
    late = wall.replace(tzinfo=zone, fold=1)
    early_off = early.utcoffset()
    late_off = late.utcoffset()
    if early_off is None or late_off is None:
        raise JSCalendarError(f"{what} 在该时区取不到偏移：{wall.isoformat()}[{zone.key}]")
    if early_off != late_off:
        if early.astimezone(UTC).astimezone(zone).replace(tzinfo=None) == wall:
            raise JSCalendarError(
                f"{what} 落在 DST 秋切重复段（同一墙钟出现两次）："
                f"{wall.isoformat()}[{zone.key}]；需显式消歧，本层拒绝按 fold 猜",
                code=E_OVERLAP,
            )
        raise JSCalendarError(
            f"{what} 落在 DST 春切空档（该墙钟不存在）：{wall.isoformat()}[{zone.key}]；拒绝向前平移",
            code=E_GAP,
        )
    return early_off


def _wall(value: object, zone: ZoneInfo, *, what: str) -> datetime:
    """解析输入并把墙钟放进 ``zone``：偏移与时区名冲突、空档、重复都报错。"""
    moment = _parse_dt(value, what=what)
    given = None if moment.tzinfo is None else moment.utcoffset()
    wall = moment.replace(tzinfo=None)
    if given is not None and given.total_seconds() % 60:
        raise JSCalendarError(
            f"{what} 偏移含秒：该输入的 offset 带秒，RFC 9557 offset 只到分钟，拒绝静默截断",
            code=E_OFFSET_SECONDS,
        )
    offset = _resolve_wall(wall, zone, what=what)
    if given is not None and given != offset:
        raise JSCalendarError(
            f"{what} 的偏移与时区名冲突：{_format_offset(given)}[{zone.key}] 在该墙钟上是 "
            f"{_format_offset(offset)}；拒绝静默换算，也不取一侧",
            code=E_OFFSET_ZONE_MISMATCH,
        )
    return wall


def _format_start(wall: datetime, zone: ZoneInfo) -> str:
    text = wall.isoformat()
    return f"{text}Z" if _is_utc_zone(zone.key) else text


def _check_extension_key(key: object) -> None:
    if not isinstance(key, str) or not _EXTENSION_RE.match(key):
        raise JSCalendarError(f"私有扩展必须写成 x-rtc:<名字>（字母数字开头）：{key!r}")


def _check_alerts(value: object, what: str) -> None:
    """RFC 8984 alerts 的运行期薄校验（与 schema 同口径，不展开实例）。"""
    if value is None:
        return
    if not isinstance(value, list):
        raise JSCalendarError(f"{what} 必须是数组")
    for alert in value:
        if not isinstance(alert, Mapping):
            raise JSCalendarError(f"{what} 项必须是对象：{alert!r}")
        if alert.get("action") not in _ALERT_ACTIONS:
            raise JSCalendarError(f"{what} action 只支持 display：{alert.get('action')!r}")
        trigger = alert.get("trigger")
        if not isinstance(trigger, str) or not _valid_duration(trigger):
            raise JSCalendarError(f"{what} trigger 必须是 ISO 8601 时长：{trigger!r}")
        related = alert.get("relatedTo")
        if related is not None and related not in ("start", "end"):
            raise JSCalendarError(f"{what} relatedTo 只能是 start / end：{related!r}")


def _check_partial_event(value: Mapping[str, Any], what: str, zone: ZoneInfo) -> None:
    """recurrenceOverrides 的值只写要改的字段；形状或 DST 边界错了当场拒绝。

    覆盖的 ``start`` 与主事件同属一个 ``timeZone``，同样按 ``_resolve_wall`` 消歧，
    不允许借 PatchObject 绕过春切空档 / 秋切重复的硬规则（time-model §6）。
    """
    if "start" in value:
        start = value["start"]
        if not isinstance(start, str):
            raise JSCalendarError(f"{what}.start 必须是字符串")
        if _ANNOTATION_RE.search(start):
            raise JSCalendarError(f"{what}.start 不能携带 [...] 注解（那是 RFC 9557 字符串形态）：{start!r}")
        if not _START_RE.match(start):
            raise JSCalendarError(
                f"{what}.start 只能是本地时间 YYYY-MM-DDTHH:MM:SS 或 UTC 的 ...Z 形式（不带偏移）：{start!r}"
            )
        wall = start[:-1] if start.endswith("Z") else start
        try:
            local = datetime.fromisoformat(wall)
        except ValueError as exc:
            raise JSCalendarError(f"{what}.start 不是合法时间：{start!r}") from exc
        _resolve_wall(local, zone, what=f"{what}.start")
    if "duration" in value and not _valid_duration(str(value["duration"])):
        raise JSCalendarError(f"{what}.duration 不是合法时长：{value['duration']!r}")
    if "status" in value and value["status"] not in ("confirmed", "cancelled", "tentative"):
        raise JSCalendarError(f"{what}.status 不在 RFC 8984 枚举内：{value['status']!r}")
    if "alerts" in value:
        _check_alerts(value["alerts"], f"{what}.alerts")


def strip_defaults(obj: Mapping[str, Any]) -> dict[str, Any]:
    """序列化前整理：必填永远保留；自有可选与 ``x-rtc:*`` 的 ``None``/默认值裁掉；未知属性原样保留。

    「``None`` ≡ 缺省」只对本层自己读写的键成立；未知键（含其它厂商前缀）连同 ``None``
    一并原样吞吐，不递归进值内部。
    """
    out: dict[str, Any] = {}
    for key, value in obj.items():
        if key in _REQUIRED_KEYS:
            out[key] = value
        elif key in _OWNED_OPTIONAL or key.startswith(_EXTENSION_PREFIX):
            if value is None:
                continue
            if key in DEFAULTS and DEFAULTS[key] == value:
                continue
            out[key] = value
        else:
            out[key] = value
    return out


def validate_event(obj: Mapping[str, Any]) -> None:
    """按 ``contract/jscalendar.schema.json`` 的同一套规则做运行期校验（纯标准库）。

    不返回、不改写入参：校验只做判断，默认值只由 ``serialize_event`` / ``strip_defaults`` 处理。
    """
    if not isinstance(obj, Mapping):
        raise JSCalendarError(f"JSCalendar 事件必须是对象：{type(obj).__name__}")
    if obj.get("@type") != "Event":
        raise JSCalendarError('@type 必须显式写成 "Event"')
    uid = obj.get("uid")
    if not isinstance(uid, str) or not uid:
        raise JSCalendarError("uid 必填且必须是非空字符串")
    start = obj.get("start")
    if not isinstance(start, str):
        raise JSCalendarError("start 必填且必须是字符串")
    if _ANNOTATION_RE.search(start):
        raise JSCalendarError(f"start 不能携带 [...] 注解（那是 RFC 9557 字符串形态）：{start!r}")
    if not _START_RE.match(start):
        raise JSCalendarError(
            f"start 只能是本地时间 YYYY-MM-DDTHH:MM:SS 或 UTC 的 ...Z 形式（不带偏移）：{start!r}"
        )
    wall = start[:-1] if start.endswith("Z") else start
    try:
        local = datetime.fromisoformat(wall)
    except ValueError as exc:
        raise JSCalendarError(f"start 不是合法时间：{start!r}") from exc
    time_zone = obj.get("timeZone")
    if start.endswith("Z"):
        if time_zone is not None and (not isinstance(time_zone, str) or not _is_utc_zone(time_zone)):
            raise JSCalendarError(f"UTC 形式 start 的 timeZone 只能是 UTC 别名：{time_zone!r}")
        override_zone = _zone(time_zone or "Etc/UTC")
    else:
        if time_zone is None:
            raise JSCalendarError("本地时间 start 必须带 timeZone；UTC 事件请写成 ...Z 并显式声明")
        override_zone = _zone(time_zone)
        _resolve_wall(local, override_zone, what="start")
    duration = obj.get("duration")
    if duration is not None and not _valid_duration(duration):
        raise JSCalendarError(f"duration 不是合法 ISO 8601 时长：{duration!r}")
    title = obj.get("title")
    if title is not None and (not isinstance(title, str) or not title):
        raise JSCalendarError("title 必须是非空字符串")
    description = obj.get("description")
    if description is not None and not isinstance(description, str):
        raise JSCalendarError("description 必须是字符串")
    status = obj.get("status")
    if status is not None and status not in ("confirmed", "cancelled", "tentative"):
        raise JSCalendarError(f"status 不在 RFC 8984 枚举内：{status!r}")
    privacy = obj.get("privacy")
    if privacy is not None and privacy not in ("public", "private", "secret"):
        raise JSCalendarError(f"privacy 不在 RFC 8984 枚举内：{privacy!r}")
    for field in ("created", "updated"):
        stamp = obj.get(field)
        if stamp is not None and (not isinstance(stamp, str) or not _UTC_RE.match(stamp)):
            raise JSCalendarError(f"{field} 必须是 UTCDateTime（以 Z 结尾）：{stamp!r}")
        if stamp is not None:
            try:
                datetime.fromisoformat(stamp[:-1])
            except ValueError as exc:
                raise JSCalendarError(f"{field} 不是合法 UTCDateTime：{stamp!r}") from exc
    rules = obj.get("recurrenceRules")
    if rules is not None:
        if not isinstance(rules, list):
            raise JSCalendarError("recurrenceRules 必须是数组")
        for rule in rules:
            if not isinstance(rule, Mapping) or rule.get("frequency") not in _RECURRENCE_FREQUENCIES:
                raise JSCalendarError(f"recurrenceRules 项缺少合法 frequency：{rule!r}")
            by_day = rule.get("byDay")
            if by_day is not None:
                if not isinstance(by_day, list):
                    raise JSCalendarError("recurrenceRules.byDay 必须是数组")
                for item in by_day:
                    if not isinstance(item, str) or not _BYDAY_RE.match(item):
                        raise JSCalendarError(f"recurrenceRules.byDay 项非法：{item!r}")
                    match = _BYDAY_RE.match(item)
                    assert match is not None
                    ordinal = int(match.group(1)) if match.group(1) else None
                    if ordinal is not None and (ordinal == 0 or not -53 <= ordinal <= 53):
                        raise JSCalendarError(f"recurrenceRules.byDay 序号越界：{item!r}")
    _check_alerts(obj.get("alerts"), "alerts")
    for name in ("alertOverrides", "recurrenceOverrides"):
        raw = obj.get(name)
        if raw is None:
            continue
        if not isinstance(raw, Mapping):
            raise JSCalendarError(f"{name} 必须是按 recurrenceId 索引的对象")
        for key, value in raw.items():
            if not isinstance(key, str) or not key:
                raise JSCalendarError(f"{name} 的 recurrenceId 必须是非空字符串：{key!r}")
            if not isinstance(value, Mapping):
                raise JSCalendarError(f"{name}[{key}] 必须是对象")
            if name == "alertOverrides":
                _check_alerts([value], f"{name}[{key}]")
            else:
                _check_partial_event(value, f"{name}[{key}]", override_zone)
    for key in obj:
        if isinstance(key, str) and key.startswith("x-"):
            _check_extension_key(key)


def to_jscalendar(
    *,
    uid: str,
    start: str | datetime,
    time_zone: str,
    duration: str | timedelta | None = None,
    end: str | datetime | None = None,
    title: str | None = None,
    extensions: Mapping[str, object] | None = None,
) -> JSCalendarEvent:
    """生成 JSCalendar 对象：从现有窗口/事件字段（uid、start/end、label）投影。

    ``start`` / ``end`` 可给带偏移的 ISO 8601（旧账本口径），此时偏移必须等于 ``time_zone``
    在该墙钟上的偏移；不一致即报错，**不把偏移当身份、也不静默换算**。
    ``duration`` 与 ``end`` 二选一：``end`` 按墙钟差折成 ISO 时长（DST 日按名义时长）。
    """
    if not isinstance(uid, str) or not uid:
        raise JSCalendarError(f"uid 必须是非空字符串：{uid!r}")
    zone = _zone(time_zone)
    start_wall = _wall(start, zone, what="start")
    if end is not None and duration is not None:
        raise JSCalendarError("duration 与 end 只能给一个")
    if end is not None:
        end_wall = _wall(end, zone, what="end")
        span = end_wall - start_wall
        if span <= timedelta(0):
            raise JSCalendarError(f"end 必须晚于 start：{end_wall.isoformat()} <= {start_wall.isoformat()}")
        duration_text = _format_duration(span)
    elif isinstance(duration, timedelta):
        duration_text = _format_duration(duration)
    elif duration is None:
        duration_text = "PT0S"
    elif _valid_duration(duration):
        duration_text = duration
    else:
        raise JSCalendarError(f"duration 必须是 ISO 8601 时长或 timedelta：{duration!r}")

    event: dict[str, Any] = {
        "@type": "Event",
        "uid": uid,
        "start": _format_start(start_wall, zone),
        "timeZone": zone.key,
        "duration": duration_text,
    }
    if title is not None:
        if not isinstance(title, str) or not title:
            raise JSCalendarError(f"title 必须是非空字符串：{title!r}")
        event["title"] = title
    if extensions:
        for key, value in extensions.items():
            _check_extension_key(key)
            event[key] = value
    canonical = strip_defaults(event)
    validate_event(canonical)
    return cast(JSCalendarEvent, canonical)


def from_window(window: Mapping[str, Any], *, time_zone: str, uid: str | None = None) -> JSCalendarEvent:
    """把**账本窗口 / 事件影子副本**（带偏移 ISO 的 start/end）投影成 JSCalendar 对象。

    只搬运本来就有语义的字段：``uid``/``id`` → uid，``title``/``label``/``summary`` → title，
    ``start``/``end`` → start + duration，``expectFires`` → ``x-rtc:expectFires``。
    缺字段不补默认值——补出来的默认值会变成第二份真相。
    """
    identifier = uid or window.get("uid") or window.get("id")
    if not isinstance(identifier, str) or not identifier:
        raise JSCalendarError("窗口缺少 uid / id，无法生成稳定身份")
    title = window.get("title") or window.get("label") or window.get("summary")
    extensions: dict[str, object] = {}
    expect = window.get("expectFires")
    if isinstance(expect, int) and not isinstance(expect, bool):
        extensions["x-rtc:expectFires"] = expect
    return to_jscalendar(
        uid=identifier,
        start=cast("str | datetime", window.get("start")),
        time_zone=time_zone,
        end=cast("str | datetime", window.get("end")),
        title=cast("str | None", title),
        extensions=extensions,
    )


def format_rfc9557(obj: Mapping[str, Any]) -> str:
    """由对象单向生成 RFC 9557 字符串：``2026-12-07T20:19:00+08:00[Asia/Shanghai]``。

    本模块**不提供**反向解析函数；要读字符串请先拿到 JSCalendar 对象（见 docs/time-model.md §3）。
    """
    validate_event(obj)
    start = cast(str, obj["start"])
    time_zone = obj.get("timeZone")
    if start.endswith("Z"):
        name = time_zone if isinstance(time_zone, str) and time_zone else "Etc/UTC"
        return f"{start}[{name}]"
    zone = _zone(time_zone)
    offset = _resolve_wall(datetime.fromisoformat(start), zone, what="start")
    return f"{start}{_format_offset(offset)}[{zone.key}]"


def serialize_event(obj: Mapping[str, Any]) -> str:
    """校验 + 裁掉默认值 + 按固定字段顺序输出 JSON（读→写→读幂等）。"""
    canonical = strip_defaults(obj)
    validate_event(canonical)
    ordered: dict[str, Any] = {key: canonical[key] for key in _FIELD_ORDER if key in canonical}
    for key in sorted(canonical):
        if key not in ordered:
            ordered[key] = canonical[key]
    return json.dumps(ordered, ensure_ascii=False, indent=2)


def load_event(text: str) -> JSCalendarEvent:
    """读回对象：只收 JSON 文本，校验后同样裁掉默认值，保证写回内容一致。"""
    if not isinstance(text, str):
        raise JSCalendarError(f"load_event 只接受 JSON 文本：{type(text).__name__}")
    try:
        parsed: Any = json.loads(text)
    except json.JSONDecodeError as exc:
        raise JSCalendarError(f"不是合法 JSON：{exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise JSCalendarError(f"JSCalendar 事件必须是 JSON 对象：{type(parsed).__name__}")
    canonical = strip_defaults(cast("dict[str, Any]", parsed))
    validate_event(canonical)
    return cast(JSCalendarEvent, canonical)
