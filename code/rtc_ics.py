#!/usr/bin/env python3
"""rtc_ics.py — RFC 5545 导出层（只写）。

D-030 起真相收在 ``state/rtc.db``，``.ics`` 只是单向出口：``export --ics``（VEVENT）
与 ``rtc tasks export --ics``（VTODO）；不解析、不回读、不写回 ``.ics``。
时区口径（#91 / D-012）：绝不输出浮动时间——UTC 用 ``Z``；可加载 IANA 时区用
``TZID=<名>`` + 本地墙钟并附 ``VTIMEZONE``；其余按偏移换算成 UTC ``Z``。
纯标准库；不在 ``plan`` / ``due`` / ``ack`` 热路径上。
"""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rtc_clock  # noqa: E402
import rtc_core as core  # noqa: E402
import rtc_rrule  # noqa: E402

__all__ = [
    "IcsError",
    "ics_escape",
    "_clean_prop_value",
    "fold",
    "local_to_ics",
    "_parse_aware",
    "_fmt_offset",
    "_obs_block",
    "_offset_at",
    "_transitions",
    "_month_last_day",
    "_transition_ordinal",
    "_rule_matches",
    "_vtimezone_lines",
    "_render_dt",
    "event_to_vevent",
    "_collect_vtz",
    "render_calendar",
    "_vtodo_stamp",
    "task_to_vtodo",
    "render_tasks_calendar",
]


class IcsError(ValueError):
    """日历流结构不完整或缺少必填字段；调用方必须保留旧索引并显式报错。"""


# RFC 5545 禁止除 TAB 外的 C0/C1 控制字符（含 U+2028/U+2029 行分隔符）；
# 单独剔除，避免任何字段拼出新的属性行（#342/#352 + F-005）。
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u2028\u2029]")
_PROP_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")
_PARAM_VALUE_RE = re.compile(r"^[A-Za-z0-9._/+:-]+$")
_TZID_RE = re.compile(r"^[A-Za-z0-9_+./:-]+$")
# RRULE 不是 TEXT 属性，不能转义 ';' / ','；只接受白名单字符并交给 rtc_rrule 做语法校验。
_RRULE_CHARS_RE = re.compile(r"^[A-Za-z0-9=;,:+\- \t]+$")
_STATUS_RE = re.compile(r"^[A-Z]+$")
# 外部 .ics 的 unknown 行只允许回灌安全 X-* 扩展属性，属性名限定 [A-Za-z0-9-]+。
_UNKNOWN_EXT_RE = re.compile(r"X-[A-Za-z0-9-]+", re.IGNORECASE)


def _assert_content_line(line: str, label: str = "ICS 属性行") -> None:
    """单行/控制字符守卫：``fold`` 与属性写出前都必须通过（#342/#352 注入防护）。"""
    if "\r" in line or "\n" in line or _CONTROL_RE.search(line):
        raise IcsError(f"{label} 含 CR/LF/NUL 或控制字符，拒绝写出（ICS 注入防护）")


def _clean_prop_value(value: Any) -> str:
    """属性值兜底净化：删掉 CR/LF 与控制字符，防止 CRLF 属性注入。"""
    raw = str(value or "").replace("\r\n", "").replace("\r", "").replace("\n", "")
    return _CONTROL_RE.sub("", raw)


def ics_escape(text: str) -> str:
    """旧导出路径的 TEXT 转义；与 ``escape_text`` 同口径（含 CR 归一化）。"""
    return escape_text(str(text))


def fold(line: str) -> str:
    """RFC 5545 折行：>75 字节折行，续行以空格开头；拒绝含 CR/LF/NUL 的多行输入。"""
    _assert_content_line(line)
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    out, cur = [], b""
    for ch in line:
        b = ch.encode("utf-8")
        if len(cur) + len(b) > 74:
            out.append(cur.decode("utf-8"))
            cur = b" " + b
        else:
            cur += b
    out.append(cur.decode("utf-8"))
    return "\r\n".join(out)


def local_to_ics(iso: str) -> str:
    """2026-11-20T15:00:00+08:00 -> 20261120T150000（本地墙钟，仅供旧版 UID 拼串用）。"""
    dt = datetime.fromisoformat(iso)
    return dt.strftime("%Y%m%dT%H%M%S")


def _parse_aware(iso: str) -> datetime:
    """解析 ISO 时间；裸本地时间（理论上不该出现）先按 UTC 兜住，不落成浮动时间。"""
    try:
        dt = datetime.fromisoformat(iso)
    except (ValueError, OverflowError) as exc:
        raise IcsError(f"非法 ISO 时刻：{iso!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


_WEEKDAY_CODES = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")


def _fmt_offset(off: timedelta) -> str:
    total = int(off.total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"{sign}{total // 3600:02d}{(total % 3600) // 60:02d}"


def _obs_block(
    kind: str,
    onset: datetime,
    from_off: timedelta,
    to_off: timedelta,
    tzname: str,
    rrule: str | None = None,
) -> list[str]:
    """一条 STANDARD/DAYLIGHT 观测；onset 是切换前本地墙钟，稳定规律带 RRULE。"""
    lines = [
        f"BEGIN:{kind}",
        f"DTSTART:{onset.strftime('%Y%m%dT%H%M%S')}",
        f"TZOFFSETFROM:{_fmt_offset(from_off)}",
        f"TZOFFSETTO:{_fmt_offset(to_off)}",
        f"TZNAME:{tzname}",
    ]
    if rrule:
        lines.append(f"RRULE:{rrule}")
    lines.append(f"END:{kind}")
    return lines


def _offset_at(zi: ZoneInfo, instant: datetime) -> timedelta:
    return instant.astimezone(zi).utcoffset() or timedelta(0)


def _transitions(zi: ZoneInfo, year: int) -> list[tuple[datetime, timedelta, timedelta, str]]:
    """扫某年切换点：(切换前本地墙钟, 前偏移, 后偏移, 新 TZNAME)；UTC 轴逐小时+二分到分钟。"""
    start = datetime(year, 1, 1, tzinfo=UTC)
    end = datetime(year + 1, 1, 1, tzinfo=UTC)
    prev_t = start
    prev_off = _offset_at(zi, start)
    out: list[tuple[datetime, timedelta, timedelta, str]] = []
    t = start + timedelta(hours=1)
    while t < end:
        off = _offset_at(zi, t)
        if off != prev_off:
            lo, hi = prev_t, t
            while hi - lo > timedelta(minutes=1):
                mid = lo + (hi - lo) / 2
                if mid <= lo:
                    break
                if _offset_at(zi, mid) == prev_off:
                    lo = mid
                else:
                    hi = mid
            trans = hi.replace(second=0, microsecond=0)
            onset = (trans + prev_off).replace(tzinfo=None)
            out.append((onset, prev_off, off, trans.astimezone(zi).tzname() or ""))
            prev_off = off
        prev_t = t
        t += timedelta(hours=1)
    return out


def _month_last_day(year: int, month: int) -> int:
    return (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)).day


def _transition_ordinal(dt: datetime) -> int:
    """切换日在该月是第几个同 weekday；落在最后一周就返回 -1（RFC 常用写法）。"""
    last = _month_last_day(dt.year, dt.month)
    ordinal = (dt.day - 1) // 7 + 1
    return -1 if dt.day + 7 > last else ordinal


def _rule_matches(dt: datetime, month: int, weekday: int, ordinal: int) -> bool:
    if dt.month != month or dt.weekday() != weekday:
        return False
    if ordinal > 0:
        return (dt.day - 1) // 7 + 1 == ordinal
    return dt.day + 7 > _month_last_day(dt.year, dt.month)


def _vtimezone_lines(tzname: str, year: int) -> list[str]:
    """为 IANA 时区生成 VTIMEZONE：按当年真实切换点，规律稳定带 RRULE，否则单年显式观测。"""
    _validate_tzid(tzname)
    zi = ZoneInfo(tzname)
    jan = datetime(year, 1, 15, 12, tzinfo=zi).utcoffset() or timedelta(0)
    jul = datetime(year, 7, 15, 12, tzinfo=zi).utcoffset() or timedelta(0)
    std_off = min(jan, jul)
    transitions = _transitions(zi, year)
    if not transitions:
        dt = datetime(year, 1, 1, 0, 0, tzinfo=zi)
        return [
            "BEGIN:VTIMEZONE",
            f"TZID:{tzname}",
            *_obs_block("STANDARD", dt.replace(tzinfo=None), jan, jan, dt.tzname() or ""),
            "END:VTIMEZONE",
        ]

    next_transitions = _transitions(zi, year + 1)
    blocks: list[list[str]] = []
    for onset, from_off, to_off, tz_name in transitions:
        kind = "STANDARD" if to_off == std_off else "DAYLIGHT"
        ordinal = _transition_ordinal(onset)
        rule = f"FREQ=YEARLY;BYMONTH={onset.month};BYDAY={ordinal}{_WEEKDAY_CODES[onset.weekday()]}"
        # 只有下一年确实落在同一条规律上才写 RRULE，避免给摩洛哥这类
        # 「每年日期都变」的时区编一条错误规则。
        if not any(
            _rule_matches(next_onset, onset.month, onset.weekday(), ordinal)
            for next_onset, _, _, _ in next_transitions
        ):
            rule = ""
        blocks.append(_obs_block(kind, onset, from_off, to_off, tz_name, rule or None))
    return ["BEGIN:VTIMEZONE", f"TZID:{tzname}", *[x for b in blocks for x in b], "END:VTIMEZONE"]


def _render_dt(prefix: str, dt: datetime, zi: ZoneInfo | None, tzid: str | None) -> tuple[str, str | None]:
    """渲染 DTSTART/DTEND。返回 (属性行, 用到的 TZID；Z 形式为 None)。绝不输出浮动时间。"""
    if dt.utcoffset() == timedelta(0):
        return _prop(prefix, dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ"), escape=False), None
    if zi is not None and tzid:
        local = dt.astimezone(zi)
        safe_tzid = _validate_tzid(tzid)
        return _prop(prefix, local.strftime("%Y%m%dT%H%M%S"), {"TZID": safe_tzid}, escape=False), safe_tzid
    return _prop(prefix, dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ"), escape=False), None


# RFC 5545 导出栈（单向：JSCalendar / 任务行 → .ics）
PRODID = "-//Rules_Todo_Cron//CN"

# VEVENT STATUS 只认 TENTATIVE/CONFIRMED/CANCELLED；COMPLETED 属 VTODO（#160），
# 故 done 映射 CONFIRMED，原枚举留在 X-RTC-STATUS。
_STATUS_TO_ICS: dict[str, str] = {
    "done": "CONFIRMED",
    "cancelled": "CANCELLED",
}


def escape_text(text: str) -> str:
    """RFC 5545 §3.3.11 TEXT 转义（含 CR/LF→``\\n``）；其余 C0/C1 控制字符拒绝写出。"""
    raw = str(text)
    if _CONTROL_RE.search(raw.replace("\r", "").replace("\n", "")):
        raise IcsError("ICS TEXT 含 NUL/控制字符，拒绝写出（注入防护）")
    return (
        raw.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
    )


def _safe_rrule(raw: Any) -> str:
    """输出 RRULE 前的最后一道校验：拒绝控制字符与非法语法，绝不转义分号逗号。"""
    return _validate_rrule(str(raw or "").strip())


def _validate_tzid(value: str) -> str:
    """TZID 白名单（IANA 名与常见扩展）：拒绝 CR/LF/NUL、参数分隔符与引号。"""
    if not _TZID_RE.fullmatch(value):
        raise IcsError(f"TZID 含非法字符，拒绝解析/写出：{value!r}")
    return value


def _validate_rrule(value: str) -> str:
    """RRULE 是 RECUR 值而非 TEXT，不能做 TEXT 转义；字符白名单 + RFC 5545 语法校验。"""
    if not _RRULE_CHARS_RE.fullmatch(value):
        raise IcsError(f"RRULE 含非法字符（CR/LF/NUL/引号等），拒绝写出：{value!r}")
    try:
        rtc_rrule.parse_rrule(value)
    except rtc_rrule.RruleError as exc:
        raise IcsError(f"RRULE 非法：{exc}") from exc
    return value


def _validate_unknown_line(line: str) -> str:
    """unknown 原始行只允许单条合法属性行，禁止 BEGIN/END 成分注入。"""
    _assert_content_line(line, "unknown 原始属性行")
    name, _params, _value = _split_property(line)
    if not _PROP_NAME_RE.fullmatch(name) or name in ("BEGIN", "END"):
        raise IcsError(f"unknown 原始行不是合法 ICS 属性：{line!r}")
    return line


def _split_property(line: str) -> tuple[str, dict[str, str], str]:
    """引号感知拆属性行 ``NAME[;PARAM=VALUE]*:VALUE``（RFC 5545 §3.1）。"""
    in_quote = False
    colon = -1
    for idx, ch in enumerate(line):
        if ch == '"':
            in_quote = not in_quote
        elif ch == ":" and not in_quote:
            colon = idx
            break
    if colon < 0:
        if in_quote:
            raise IcsError(f"ICS 属性行引号未闭合：{line!r}")
        return line.upper(), {}, ""
    head, value = line[:colon], line[colon + 1 :]
    parts: list[str] = []
    buf: list[str] = []
    in_quote = False
    for ch in head:
        if ch == '"':
            in_quote = not in_quote
            buf.append(ch)
        elif ch == ";" and not in_quote:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if in_quote:
        raise IcsError(f"ICS 属性参数引号未闭合：{line!r}")
    parts.append("".join(buf))
    name = parts[0].upper()
    params: dict[str, str] = {}
    for param in parts[1:]:
        if "=" in param:
            k, v = param.split("=", 1)
            params[k.upper()] = v.strip('"')
    return name, params, value


_DATE_RE = re.compile(r"^[0-9]{8}$")


def _fixed_offset_tz(offset: str | None) -> timezone | None:
    """把 ``+HH:MM`` / ``-HH:MM`` 解析成固定偏移时区；非法或缺省返回 None。"""
    if not offset:
        return None
    try:
        sign = 1 if offset[0] == "+" else -1
        hh, mm = int(offset[1:3]), int(offset[4:6])
        return timezone(sign * timedelta(hours=hh, minutes=mm))
    except (ValueError, IndexError):
        return None


def _format_dt(dt: datetime, tzid: str | None, offset: str | None = None) -> tuple[str, str | None]:
    """返回 (DTSTART/DTEND 值串, 使用的 TZID)；裸墙钟先按固定偏移钉住再转 UTC（#160）。"""
    if dt.utcoffset() == timedelta(0):
        return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ"), None
    if tzid:
        zi = core._load_zoneinfo(tzid)
        if zi is not None:
            local = dt.astimezone(zi)
            return local.strftime("%Y%m%dT%H%M%S"), tzid
    if dt.tzinfo is None:
        fixed = _fixed_offset_tz(offset)
        if fixed is not None:
            dt = dt.replace(tzinfo=fixed)
    return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ"), None


def _dt_prop(
    prefix: str, dt: datetime, tzid: str | None, offset: str | None = None
) -> tuple[str, str | None]:
    val, used = _format_dt(dt, tzid, offset)
    if used:
        return _prop(prefix, val, {"TZID": _validate_tzid(used)}, escape=False), used
    return _prop(prefix, val, escape=False), None


def _normalize_dtstamp(raw: Any) -> str:
    """把 ISO 8601 DTSTAMP 归一成 RFC 5545 UTC 紧凑格式 ``YYYYMMDDTHHMMSSZ``。"""
    if isinstance(raw, str) and re.fullmatch(r"\d{8}T\d{6}Z", raw):
        return raw
    if raw:
        try:
            text = str(raw).strip()
            if text.endswith(("Z", "z")):
                text = text[:-1] + "+00:00"
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        except (TypeError, ValueError):
            pass
    return rtc_clock.utcnow().strftime("%Y%m%dT%H%M%SZ")


def _prop(name: str, value: str, params: dict[str, str] | None = None, *, escape: bool = True) -> str:
    """渲染单条 ICS 属性行（#342/#352）：TEXT 走 ``escape_text``，结构化值需先过白名单。"""
    if not _PROP_NAME_RE.fullmatch(name):
        raise IcsError(f"非法 ICS 属性名：{name!r}")
    param_str = ""
    if params:
        pieces: list[str] = []
        for k, v in params.items():
            if not _PROP_NAME_RE.fullmatch(k) or not _PARAM_VALUE_RE.fullmatch(v):
                raise IcsError(f"非法 ICS 参数：{k}={v!r}")
            pieces.append(f"{k}={v}")
        param_str = ";" + ";".join(pieces)
    if escape:
        value = escape_text(value)
    _assert_content_line(value, f"{name} 属性值")
    return f"{name}{param_str}:{value}"


def event_to_vevent(event: dict[str, Any]) -> list[str]:
    """Event 字典 → VEVENT 属性行（未折行；落盘前统一过 ``fold``）。"""
    try:
        start = datetime.fromisoformat(str(event["start"]))
        end = datetime.fromisoformat(str(event["end"]))
    except (ValueError, OverflowError) as exc:
        raise IcsError(f"事件 {event.get('uid')!r} 起止时间非法：{exc}") from exc
    tzid = str(event.get("tzid") or "").strip() or None
    offset = str(event.get("tzOffset") or "").strip() or None

    lines = ["BEGIN:VEVENT"]
    lines.append(_prop("UID", str(event["uid"])))
    dtstamp = _normalize_dtstamp(event.get("dtstamp"))
    lines.append(_prop("DTSTAMP", _clean_prop_value(dtstamp), escape=False))

    start_line, used_tz = _dt_prop("DTSTART", start, tzid, offset)
    lines.append(start_line)
    end_line, end_tz = _dt_prop("DTEND", end, tzid, offset)
    lines.append(end_line)
    used_tz = used_tz or end_tz

    # SUMMARY 取值：title → summary → uid（#160，避免把 UUID 写成标题）。
    summary = str(event.get("title") or event.get("summary") or event.get("uid"))
    lines.append(_prop("SUMMARY", summary))

    rrule = event.get("rrule")
    if rrule:
        lines.append(_prop("RRULE", _safe_rrule(rrule), escape=False))

    status = str(event.get("status") or "scheduled")
    kind = str(event.get("kind") or "once")
    # 语义分离（#160）：周期事件只表达定义，不带当日执行状态；一次性事件保留 done/cancelled。
    if kind != "recurring":
        ics_status = _STATUS_TO_ICS.get(status, "CONFIRMED")
        if not _STATUS_RE.fullmatch(ics_status):
            raise IcsError(f"非法 VEVENT STATUS：{ics_status!r}")
        lines.append(_prop("STATUS", ics_status, escape=False))
        lines.append(_prop("X-RTC-STATUS", status))

    categories = event.get("categories") or []
    if categories:
        cat_value = ",".join(escape_text(str(c)) for c in categories)
        lines.append(_prop("CATEGORIES", cat_value, escape=False))

    lines.append(_prop("X-RTC-KIND", _clean_prop_value(event.get("kind") or "once")))
    lines.append(_prop("X-RTC-OWNER", _clean_prop_value(event.get("owner") or "self")))

    deadline = event.get("deadline")
    if deadline:
        lines.append(_prop("X-RTC-DEADLINE", _clean_prop_value(deadline)))

    policy = event.get("reminderPolicy")
    if policy is not None:
        lines.append(_prop("X-RTC-REMINDERPOLICY", json.dumps(policy, ensure_ascii=False)))

    aliases = event.get("aliases") or []
    if aliases:
        alias_value = ",".join(escape_text(str(a)) for a in aliases)
        lines.append(_prop("X-RTC-ALIASES", alias_value, escape=False))

    rev = event.get("rev")
    if rev is not None:
        lines.append(_prop("X-RTC-REV", _clean_prop_value(rev)))

    if used_tz:
        lines.append(_prop("X-RTC-TZID", _validate_tzid(_clean_prop_value(used_tz)), escape=False))

    cross = event.get("crossYear")
    if cross:
        lines.append(_prop("X-RTC-CROSS-YEAR", _clean_prop_value(cross)))

    for raw in event.get("unknown") or []:
        text = str(raw)
        # 原始行含换行就已经是多条属性，不能拆开回灌（会拼出伪造 VEVENT）。
        if "\r" in text or "\n" in text or _CONTROL_RE.search(text):
            continue
        line = _clean_prop_value(text)
        if not line or ":" not in line:
            continue
        # 只回灌安全 X-* 扩展属性；结构与敏感属性一律丢弃（防注入）。
        if not _UNKNOWN_EXT_RE.fullmatch(_split_property(line)[0]):
            continue
        lines.append(_validate_unknown_line(line))

    lines.append("END:VEVENT")
    return lines


def _collect_vtz(events: list[dict[str, Any]], year: int) -> dict[str, list[str]]:
    """收集事件用到的 IANA 时区，生成最小 VTIMEZONE 块（复用旧导出口径）。"""
    vtz: dict[str, list[str]] = {}
    for ev in events:
        tzid = str(ev.get("tzid") or "").strip()
        if tzid and tzid not in vtz and core._load_zoneinfo(tzid) is not None:
            vtz[tzid] = _vtimezone_lines(tzid, year)
    return vtz


def render_calendar(events: list[dict[str, Any]], *, year: int) -> str:
    """把一年的事件渲染成完整 VCALENDAR 文本（CRLF、75 octet 折行、UTF-8 无 BOM）。"""
    # fail-closed：unknown 原始行含 CR/LF/控制字符或结构行直接拒绝写出（#342/#352）。
    for ev in events:
        for raw in ev.get("unknown") or []:
            _validate_unknown_line(str(raw))
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{PRODID}",
        "CALSCALE:GREGORIAN",
    ]
    for block in _collect_vtz(events, year).values():
        lines.extend(block)
    for ev in events:
        lines.extend(event_to_vevent(ev))
    lines.append("END:VCALENDAR")
    folded = [fold(x) for x in lines]
    return "\r\n".join(folded) + "\r\n"


# ---------------------------------------------------------------- 待办 VTODO 导出（#275）


def _vtodo_stamp(iso: Any) -> str:
    """RFC 5545 UTC 时间戳；解析失败退回当前 UTC（只影响 DTSTAMP）。"""
    try:
        dt = datetime.fromisoformat(str(iso))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    except (ValueError, TypeError):
        return rtc_clock.now().astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def task_to_vtodo(row: dict[str, Any]) -> list[str]:
    """把一条待办行（state/tasks.db 口径）转成 VTODO 行（只读派生，#275）。"""
    lines = [
        "BEGIN:VTODO",
        _prop("UID", f"{row['id']}@rtc-kit"),
        _prop("SUMMARY", str(row.get("title") or "")),
        _prop("DTSTAMP", _vtodo_stamp(row.get("updated_ts")), escape=False),
    ]
    status = row.get("status")
    if status == "done":
        lines.append("STATUS:COMPLETED")
        if row.get("done_ts"):
            lines.append(f"COMPLETED:{_vtodo_stamp(row['done_ts'])}")
    elif status == "skipped":
        lines.append("STATUS:CANCELLED")
    else:
        lines.append("STATUS:NEEDS-ACTION")
    if row.get("due_date"):
        due = str(row["due_date"]).replace("-", "")
        if not _DATE_RE.fullmatch(due):
            raise IcsError(f"DUE;VALUE=DATE 非法：{row['due_date']!r}")
        lines.append(_prop("DUE", due, {"VALUE": "DATE"}, escape=False))
    if row.get("category"):
        lines.append(_prop("CATEGORIES", str(row["category"])))
    if str(row.get("id", "")).startswith("td-daily-"):
        lines.append("RRULE:FREQ=DAILY")
    lines.append("END:VTODO")
    return lines


def render_tasks_calendar(rows: list[dict[str, Any]]) -> str:
    """把待办行渲染成完整 VCALENDAR（全 VTODO，CRLF、75 octet 折行、UTF-8 无 BOM）。"""
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{PRODID}",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
    ]
    for row in rows:
        lines.extend(task_to_vtodo(row))
    lines.append("END:VCALENDAR")
    folded = [fold(x) for x in lines]
    return "\r\n".join(folded) + "\r\n"
