#!/usr/bin/env python3
"""#182 P3：JSCalendar（RFC 8984）对象 ↔ ICS（RFC 5545）双向转换薄层。

三层分工（见 ``docs/time-model.md``）：**对象是唯一真相，ICS 只是出口**。本模块是
对象层与既有 ICS 序列化层（``rtc_ics.py``）之间的适配器，不新增第二套真相源：

- ``to_ics(events)``：JSCalendar Event 对象列表 → 完整 VCALENDAR 文本（CRLF、75 octet
  折行、UTF-8 无 BOM、``DTSTART;TZID=...`` + ``VTIMEZONE``）；
- ``from_ics(text)``：ICS 日历流 → JSCalendar Event 对象列表，未知属性原样保留进
  ``x-rtc:unknown``，不丢。

映射口径（与 ``rtc_ics.py`` 既有导出契约对齐）：

| JSCalendar | ICS |
|---|---|
| ``uid`` | ``UID`` |
| ``start`` + ``timeZone`` | ``DTSTART``（本地墙钟带 ``TZID``；UTC 形式 ``...Z``） |
| ``duration`` | ``DTEND``（名义墙钟差；``PT0S`` 不写回） |
| ``title`` / ``description`` | ``SUMMARY`` / ``DESCRIPTION``（RFC 5545 文本转义） |
| ``status`` | ``STATUS``：三态映射到 ``CONFIRMED``/``CANCELLED``/``TENTATIVE`` |
| ``recurrenceRules`` | ``RRULE``（FREQ/INTERVAL/COUNT/UNTIL/BYDAY/BYMONTHDAY/BYMONTH） |
| ``created`` / ``updated`` | ``CREATED`` / ``LAST-MODIFIED``；``DTSTAMP`` 取 ``updated`` 或 ``created`` |
| ``x-rtc:*`` | ``X-RTC-*`` 属性；非字符串值按 JSON 序列化 |
| 未识别属性 | ``X-RTC-UNKNOWN``（JSON 数组，逐条原始属性行） |

边界：

- 本层不做 RFC 9557 字符串解析（那是第二真相源，见 time-model §3）；
- ``recurrenceOverrides`` / ``alertOverrides`` / ``alerts`` 作为标准例外对象暂存于
  ``x-rtc:*`` JSON，不在本层展开成 ``EXDATE`` / ``VALARM``（属后续分期）；
- 纯标准库 + 既有 ``rtc_ics`` 原语；不在 ``plan`` / ``due`` / ``ack`` 热路径上。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import rtc_clock as clock
import rtc_core as core
import rtc_ics as ics
import rtc_jscalendar as jsc
import rtc_rrule as rrule

__all__ = ["to_ics", "from_ics", "jsc_to_vevent_lines", "vevent_to_jsc"]

#: RFC 8984 frequency 小写 ↔ RFC 5545 FREQ 大写。
_FREQ_TO_ICS: dict[str, str] = {
    "yearly": "YEARLY",
    "monthly": "MONTHLY",
    "weekly": "WEEKLY",
    "daily": "DAILY",
    "hourly": "HOURLY",
    "minutely": "MINUTELY",
    "secondly": "SECONDLY",
}
_FREQ_FROM_ICS: dict[str, str] = {v: k for k, v in _FREQ_TO_ICS.items()}

#: JSCalendar status → VEVENT STATUS（RFC 5545 §3.8.1.11）。
_STATUS_TO_ICS: dict[str, str] = {
    "confirmed": "CONFIRMED",
    "cancelled": "CANCELLED",
    "tentative": "TENTATIVE",
}
_STATUS_FROM_ICS: dict[str, str] = {v: k for k, v in _STATUS_TO_ICS.items()}

_WEEKDAY_CODES = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")


class IcsConversionError(jsc.JSCalendarError):
    """对象 / ICS 流在转换中被契约拒绝：形状错、时区冲突或时长非法。"""


# --------------------------------------------------------------------------- #
# 时长（duration）↔ timedelta
# --------------------------------------------------------------------------- #


def _unit(part: str, unit: str) -> int:
    match = re.search(rf"(\d+){re.escape(unit)}", part)
    return int(match.group(1)) if match else 0


def _parse_duration(text: str) -> timedelta:
    """把 ISO 8601 时长解析成 ``timedelta``；年/月按 365/30 天名义折算（名义时长口径）。"""
    if not jsc._valid_duration(text):
        raise IcsConversionError(f"duration 不是合法 ISO 8601 时长：{text!r}")
    body = text.lstrip("-")
    date_part, sep, time_part = body.partition("T")
    total_days = _unit(date_part, "W") * 7 + _unit(date_part, "Y") * 365 + _unit(date_part, "M") * 30
    total_days += _unit(date_part, "D")
    minutes = _unit(time_part, "M") if sep else 0
    return timedelta(
        days=total_days,
        hours=_unit(time_part, "H") if sep else 0,
        minutes=minutes,
        seconds=_unit(time_part, "S") if sep else 0,
    )


def _format_duration(delta: timedelta) -> str:
    total = int(delta.total_seconds())
    if total < 0:
        raise IcsConversionError("duration 不接受负时长")
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    body = f"{days}D" if days else ""
    clock = f"{hours}H" if hours else ""
    clock += f"{minutes}M" if minutes else ""
    clock += f"{seconds}S" if seconds else ""
    if clock:
        body = f"{body}T{clock}"
    return f"P{body or 'T0S'}"


# --------------------------------------------------------------------------- #
# recurrenceRules ↔ RRULE
# --------------------------------------------------------------------------- #


_RRULE_ITEM_RE = re.compile(r"^[A-Za-z0-9+-]+$")


def _safe_rule_item(value: Any, field: str) -> str:
    """RRULE 列表项字符白名单：拒绝 CRLF / 分号 / 逗号等属性注入字符。"""
    text = str(value or "").strip()
    if not _RRULE_ITEM_RE.fullmatch(text):
        raise IcsConversionError(f"recurrenceRules {field} 含非法项：{text!r}")
    return text


def _rule_to_rrule(rule: Mapping[str, Any]) -> str:
    """单条 RFC 8984 recurrenceRule 对象 → RFC 5545 RRULE 字符串。"""
    frequency = str(rule.get("frequency") or "")
    if frequency not in _FREQ_TO_ICS:
        raise IcsConversionError(f"recurrenceRules frequency 非法：{frequency!r}")
    parts = [f"FREQ={_FREQ_TO_ICS[frequency]}"]
    interval = rule.get("interval")
    if isinstance(interval, int) and not isinstance(interval, bool) and interval != 1:
        parts.append(f"INTERVAL={interval}")
    count = rule.get("count")
    if isinstance(count, int) and not isinstance(count, bool) and count >= 1:
        parts.append(f"COUNT={count}")
    until = rule.get("until")
    if until:
        parts.append(f"UNTIL={_compact_utc(str(until))}")
    by_day = rule.get("byDay")
    if isinstance(by_day, list) and by_day:
        parts.append(f"BYDAY={','.join(_safe_rule_item(d, 'byDay') for d in by_day)}")
    by_month_day = rule.get("byMonthDay")
    if isinstance(by_month_day, list) and by_month_day:
        parts.append(f"BYMONTHDAY={','.join(_safe_rule_item(d, 'byMonthDay') for d in by_month_day)}")
    by_month = rule.get("byMonth")
    if isinstance(by_month, list) and by_month:
        parts.append(f"BYMONTH={','.join(_safe_rule_item(d, 'byMonth') for d in by_month)}")
    result = ";".join(parts)
    try:
        rrule.parse_rrule(result)
    except rrule.RruleError as exc:
        raise IcsConversionError(f"recurrenceRules 非法：{exc}") from exc
    return result


def _rrule_to_rule(text: str) -> dict[str, Any]:
    """RFC 5545 RRULE 字符串 → RFC 8984 recurrenceRule 对象。"""
    parsed = rrule.parse_rrule(text)
    rule: dict[str, Any] = {"frequency": _FREQ_FROM_ICS[parsed.freq]}
    if parsed.interval != 1:
        rule["interval"] = parsed.interval
    if parsed.count is not None:
        rule["count"] = parsed.count
    if parsed.until is not None:
        rule["until"] = parsed.until.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if parsed.byday:
        rule["byDay"] = [_WEEKDAY_CODES[spec.weekday] for spec in parsed.byday]
    if parsed.bymonthday:
        rule["byMonthDay"] = list(parsed.bymonthday)
    if parsed.bymonth:
        rule["byMonth"] = list(parsed.bymonth)
    return rule


def _compact_utc(stamp: str) -> str:
    """把 UTCDateTime 压成 RFC 5545 ``YYYYMMDDTHHMMSSZ``。"""
    if re.fullmatch(r"\d{8}T\d{6}Z", stamp):
        return stamp
    dt = datetime.fromisoformat(stamp)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


# --------------------------------------------------------------------------- #
# 时刻渲染 / 解析
# --------------------------------------------------------------------------- #


def _start_wall(event: Mapping[str, Any]) -> datetime:
    start = str(event["start"])
    return datetime.fromisoformat(start[:-1] if start.endswith("Z") else start)


def _render_dtstart(event: Mapping[str, Any]) -> tuple[str, str | None]:
    """返回 ``(DTSTART 属性行, 用到的 TZID；UTC 形式为 None)``。绝不输出浮动时间。"""
    start = str(event["start"])
    if start.endswith("Z"):
        return f"DTSTART:{_compact(start)}Z", None
    tzid = str(event.get("timeZone") or "").strip()
    if not tzid:
        raise IcsConversionError("本地时间 start 必须带 timeZone（模型层硬规则，见 time-model §5）")
    return f"DTSTART;TZID={tzid}:{_compact(start)}", tzid


def _compact(iso: str) -> str:
    return (
        iso[:-1].replace("-", "").replace(":", "")
        if iso.endswith("Z")
        else iso.replace("-", "").replace(":", "")
    )


def _render_dtend(event: Mapping[str, Any], start_wall: datetime, tzid: str | None) -> str | None:
    """按名义时长算 DTEND；``PT0S`` 不写回。返回属性行或 None。"""
    duration = str(event.get("duration") or "PT0S")
    if duration == "PT0S":
        return None
    end_wall = start_wall + _parse_duration(duration)
    stamp = end_wall.strftime("%Y%m%dT%H%M%S")
    if tzid is None:
        return f"DTEND:{stamp}Z"
    return f"DTEND;TZID={tzid}:{stamp}"


def _wall_from_raw(raw: str) -> datetime:
    """ICS 紧凑日期时间（``YYYYMMDDTHHMMSS[Z]``）→ naive 墙钟 datetime。"""
    body = raw[:-1] if raw.endswith("Z") else raw
    return datetime.strptime(body, "%Y%m%dT%H%M%S")


# --------------------------------------------------------------------------- #
# x-rtc:* ↔ X-RTC-*
# --------------------------------------------------------------------------- #

#: 既有 rtc_ics 约定的专用 X-RTC 属性名（与旧导出兼容）；其余 ``x-rtc:*`` 不单独落地，
#: 聚合进一条 ``X-RTC-EXTENSIONS`` JSON，避免大小写/驼峰在大写属性名里丢失。
_X_RTC_NAMES = {
    "kind": "X-RTC-KIND",
    "owner": "X-RTC-OWNER",
    "deadline": "X-RTC-DEADLINE",
    "reminderPolicy": "X-RTC-REMINDERPOLICY",
    "aliases": "X-RTC-ALIASES",
    "categories": "X-RTC-CATEGORIES",
}
_X_RTC_TO_KEY = {v: k for k, v in _X_RTC_NAMES.items()}
_EXTENSIONS_PROP = "X-RTC-EXTENSIONS"
_UNKNOWN_PROP = "X-RTC-UNKNOWN"
_SIDECAR_KEY = "sidecar"

#: 标准 JSC 键在 ICS 出口暂无原生属性，整体暂存进 sidecar JSON，往返不丢。
_SIDECAR_KEYS = ("privacy", "alerts", "alertOverrides", "recurrenceOverrides")


def _extension_value(value: Any) -> str:
    """扩展值序列化：字符串原样；其余按 JSON（与 X-RTC-REMINDERPOLICY 口径一致）。"""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _emit_x_rtc(event: Mapping[str, Any], out: list[str]) -> None:
    aggregated: dict[str, Any] = {}
    sidecar: dict[str, Any] = {}
    for key, value in event.items():
        if key in _SIDECAR_KEYS:
            sidecar[key] = value
            continue
        if not key.startswith(jsc._EXTENSION_PREFIX):
            continue
        name = key[len(jsc._EXTENSION_PREFIX) :]
        if name == "unknown":
            out.append(f"{_UNKNOWN_PROP}:{ics.escape_text(_extension_value(value))}")
        elif name in _X_RTC_NAMES:
            prop = "CATEGORIES" if name == "categories" else _X_RTC_NAMES[name]
            if name in ("aliases", "categories"):
                items = [str(item) for item in (value or [])]
                out.append(f"{prop}:{','.join(ics.escape_text(item) for item in items)}")
            else:
                out.append(f"{prop}:{ics.escape_text(_extension_value(value))}")
        else:
            aggregated[name] = value
    if sidecar:
        aggregated[_SIDECAR_KEY] = sidecar
    if aggregated:
        out.append(f"{_EXTENSIONS_PROP}:{ics.escape_text(json.dumps(aggregated, ensure_ascii=False))}")


def _collect_x_rtc(props: dict[str, list[tuple[dict[str, str], str]]]) -> dict[str, Any]:
    """从已解析属性里回收扩展；返回待并入 JSC 对象的字典（含顶层 sidecar 键）。"""
    extensions: dict[str, Any] = {}

    aggregated = props.get(_EXTENSIONS_PROP)
    if aggregated:
        try:
            decoded = json.loads(ics.unescape_text(aggregated[0][1]))
            if isinstance(decoded, dict):
                sidecar = decoded.get(_SIDECAR_KEY)
                if isinstance(sidecar, dict):
                    for name, value in sidecar.items():
                        extensions[name] = value
                for name, value in decoded.items():
                    if name != _SIDECAR_KEY:
                        extensions[f"x-rtc:{name}"] = value
        except (json.JSONDecodeError, IndexError):
            pass

    # 既有 rtc_ics 用标准 CATEGORIES 属性落地分类；与 X-RTC-CATEGORIES 一并回收。
    categories = props.get("CATEGORIES")
    if categories:
        extensions["x-rtc:categories"] = [
            item for _p, value in categories for item in ics.split_text_list(value)
        ]

    for prop, raw in props.items():
        if not prop.startswith("X-RTC-") or prop in (_EXTENSIONS_PROP, _UNKNOWN_PROP):
            continue
        key = _X_RTC_TO_KEY.get(prop, prop[len("X-RTC-") :].lower())
        if key in ("aliases", "categories"):
            extensions[f"x-rtc:{key}"] = [item for _p, value in raw for item in ics.split_text_list(value)]
        elif key == "reminderPolicy":
            try:
                extensions["x-rtc:reminderPolicy"] = json.loads(ics.unescape_text(raw[0][1]))
            except (json.JSONDecodeError, IndexError):
                extensions["x-rtc:reminderPolicy"] = ics.unescape_text(raw[0][1])
        else:
            extensions[f"x-rtc:{key}"] = ics.unescape_text(raw[0][1])
    return extensions


# --------------------------------------------------------------------------- #
# 正向：JSCalendar → VEVENT / VCALENDAR
# --------------------------------------------------------------------------- #


def jsc_to_vevent_lines(event: Mapping[str, Any], *, dtstamp: str | None = None) -> list[str]:
    """把一个 JSCalendar Event 对象投影成 VEVENT 属性行（未折行）。

    先过 ``validate_event`` 契约校验；形状错、时区冲突或时长非法即抛
    :class:`IcsConversionError`，不静默兜底。
    """
    jsc.validate_event(event)
    start_wall = _start_wall(event)
    dtstart_line, tzid = _render_dtstart(event)

    stamp = dtstamp or str(event.get("updated") or event.get("created") or "")
    stamp = _compact_utc(stamp) if stamp else rtc_clock_stamp()

    lines: list[str] = ["BEGIN:VEVENT"]
    lines.append(f"UID:{ics.escape_text(str(event['uid']))}")
    lines.append(f"DTSTAMP:{stamp}")
    lines.append(dtstart_line)

    dtend = _render_dtend(event, start_wall, tzid)
    if dtend:
        lines.append(dtend)

    title = event.get("title")
    if title:
        lines.append(f"SUMMARY:{ics.escape_text(str(title))}")
    description = event.get("description")
    if description:
        lines.append(f"DESCRIPTION:{ics.escape_text(str(description))}")

    status = str(event.get("status") or "confirmed")
    if status in _STATUS_TO_ICS:
        lines.append(f"STATUS:{_STATUS_TO_ICS[status]}")

    created = event.get("created")
    if created:
        lines.append(f"CREATED:{_compact_utc(str(created))}")
    updated = event.get("updated")
    if updated:
        lines.append(f"LAST-MODIFIED:{_compact_utc(str(updated))}")

    rules = event.get("recurrenceRules")
    if isinstance(rules, list):
        for rule in rules:
            lines.append(f"RRULE:{_rule_to_rrule(rule)}")

    _emit_x_rtc(event, lines)
    lines.append("END:VEVENT")
    return lines


def rtc_clock_stamp() -> str:
    """当前 UTC 紧凑时间戳；抽出便于测试钉住。时钟走 ``rtc_clock``，不碰本机 now。"""
    return clock.utcnow().strftime("%Y%m%dT%H%M%SZ")


def to_ics(events: list[Mapping[str, Any]], *, year: int | None = None) -> str:
    """JSCalendar Event 对象列表 → 完整 VCALENDAR 文本。

    ``year`` 指定 ``VTIMEZONE`` 取切换点的年份；缺省取最早一条事件的开始年份。
    输出 CRLF、75 octet 折行、UTF-8 无 BOM。
    """
    if not events:
        return (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            f"PRODID:{ics.PRODID}\r\n"
            "CALSCALE:GREGORIAN\r\n"
            "END:VCALENDAR\r\n"
        )

    if year is None:
        year = min(_start_wall(ev).year for ev in events)

    lines: list[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{ics.PRODID}",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
    ]

    vtz: dict[str, list[str]] = {}
    for ev in events:
        _, tzid = _render_dtstart(ev)
        if tzid and tzid not in vtz and core._load_zoneinfo(tzid) is not None:
            vtz[tzid] = ics._vtimezone_lines(tzid, year)
    for block in vtz.values():
        lines.extend(block)

    for ev in events:
        lines.extend(jsc_to_vevent_lines(ev))

    lines.append("END:VCALENDAR")
    return "\r\n".join(ics.fold(x) for x in lines) + "\r\n"


# --------------------------------------------------------------------------- #
# 反向：ICS → JSCalendar
# --------------------------------------------------------------------------- #


def _parse_dtprops(props: dict[str, list[tuple[dict[str, str], str]]]) -> tuple[str, str | None]:
    """从 DTSTART 解析回 ``(start, timeZone)``；UTC 形式 timeZone 为 None。"""
    start_raw = ics._first(props, "DTSTART")
    if not start_raw:
        raise IcsConversionError("VEVENT 缺少必填字段 DTSTART")
    params = props["DTSTART"][0][0] if "DTSTART" in props else {}
    if start_raw.endswith("Z"):
        return _wall_from_raw(start_raw).strftime("%Y-%m-%dT%H:%M:%SZ"), None
    tzid = params.get("TZID")
    if not tzid:
        raise IcsConversionError("DTSTART 缺 TZID：浮动时间不允许进入对象层（time-model §1）")
    return _wall_from_raw(start_raw).strftime("%Y-%m-%dT%H:%M:%S"), tzid


def _duration_from_dtend(props: dict[str, list[tuple[dict[str, str], str]]], start_wall: datetime) -> str:
    end_raw = ics._first(props, "DTEND")
    if not end_raw:
        return "PT0S"
    end_wall = _wall_from_raw(end_raw)
    return _format_duration(end_wall - start_wall)


def vevent_to_jsc(vevent: dict[str, Any]) -> dict[str, Any]:
    """把一个已解析 VEVENT 还原成 JSCalendar Event 对象；未知属性进 ``x-rtc:unknown``。"""
    props: dict[str, list[tuple[dict[str, str], str]]] = vevent["props"]
    start, tzid = _parse_dtprops(props)
    start_wall = datetime.fromisoformat(start[:-1] if start.endswith("Z") else start)

    event: dict[str, Any] = {"@type": "Event", "uid": ics._first(props, "UID") or "", "start": start}
    if tzid:
        event["timeZone"] = tzid

    duration = _duration_from_dtend(props, start_wall)
    if duration != "PT0S":
        event["duration"] = duration

    summary = ics._first(props, "SUMMARY")
    if summary:
        event["title"] = ics.unescape_text(summary)
    description = ics._first(props, "DESCRIPTION")
    if description:
        event["description"] = ics.unescape_text(description)

    # 状态：优先 X-RTC-STATUS 保住旧枚举；标准 STATUS 映射回 RFC 8984 枚举。
    legacy_status = ics._first(props, "X-RTC-STATUS")
    if legacy_status:
        event["x-rtc:status"] = ics.unescape_text(legacy_status)
    status_raw = ics._first(props, "STATUS")
    if status_raw in _STATUS_FROM_ICS:
        event["status"] = _STATUS_FROM_ICS[status_raw]
    elif legacy_status == "cancelled":
        event["status"] = "cancelled"

    rules: list[dict[str, Any]] = []
    for _p, raw in props.get("RRULE", []):
        rules.append(_rrule_to_rule(raw))
    if rules:
        event["recurrenceRules"] = rules

    created = ics._first(props, "CREATED")
    if created:
        event["created"] = _compact_utc(created)
    updated = ics._first(props, "LAST-MODIFIED")
    if updated:
        event["updated"] = _compact_utc(updated)

    event.update(_collect_x_rtc(props))

    # 未被任何已知属性认领的原始行，原样保留进 x-rtc:unknown，不丢。
    known = set(ics._KNOWN_PROPS) | {
        "CREATED",
        "LAST-MODIFIED",
        "DESCRIPTION",
        "SUMMARY",
        "STATUS",
        "RRULE",
        "DTSTART",
        "DTEND",
        "UID",
        "DTSTAMP",
        _EXTENSIONS_PROP,
        _UNKNOWN_PROP,
        "CATEGORIES",
    }
    unknown = [line for line in vevent["raw"] if ics._split_property(line)[0] not in known]
    if unknown:
        event["x-rtc:unknown"] = unknown

    jsc.validate_event(event)
    return event


def from_ics(text: str) -> list[dict[str, Any]]:
    """ICS 日历流 → JSCalendar Event 对象列表；复用既有解析器的 METHOD PUBLISH 校验。"""
    parsed = ics.parse_calendar(text)
    return [vevent_to_jsc(vevent) for vevent in parsed["events"]]
