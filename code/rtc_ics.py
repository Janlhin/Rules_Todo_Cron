#!/usr/bin/env python3
"""rtc_ics.py — iCalendar（RFC 5545）序列化 / 解析，L2 P2 的源真相文件层。

本模块分两段，互不影响：

1. **旧只读导出**（``export_calendar`` / ``main``）：把当天 ``alarms.json`` 渲染成
   标准日历流到 stdout / 文件。这是跨代可读的出口，行为由 ``test_ics.py`` 既有
   用例守住，P2 不改它。
2. **P2 双向层**（文件层 + 事件映射）：``.ics`` 是 L2 行程本的**源真相**；
   D-030 起事件定义真相已迁至 JSCalendar 账本，``.ics`` 仅作导出出口。一年一个文件：
   ``<workspace>/calendar/<YYYY>.ics``，按事件 ``DTSTART`` 年份归文件；跨年事件
   （12/31 起、次日结束）在相邻年份文件里各留一段交叉引用。

时区口径（#91 / D-012）：每条事件都必须带时区，绝不输出浮动时间：

- 瞬时是 UTC（偏移 0）→ ``DTSTART:...Z``；
- 事件带可加载的 IANA 时区名 → ``DTSTART;TZID=<名>:<本地墙钟>``，文件内附
  对应 ``VTIMEZONE``；
- 其余（固定偏移、缺时区信息）→ 换算成 UTC 瞬时，用 ``Z`` 后缀输出。

纯标准库；不在 ``plan`` / ``due`` / ``ack`` 热路径上。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import tempfile
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rtc_clock  # noqa: E402
import rtc_core as core  # noqa: E402
import rtc_rrule  # noqa: E402

# L2b（#416）把目录导出的按年分组挪到 rtc_query；以下两个旧写栈入口已无生产调用，
# 按 #417 L2c 的范围保留到下一层统一删除，显式列进 __all__ 以免被死代码门禁误报。
__all__ = ["write_events", "load_all_events_with_snapshot"]


class IcsError(ValueError):
    """日历流结构不完整或缺少必填字段；调用方必须保留旧索引并显式报错。"""


class IcsConflict(Exception):
    """写入时的日历快照已过期：另一个写入者抢先改了同一年份文件。

    与 ``rtc_core.Conflict`` 同口径（写冲突，放弃本次写入），但独立定义以免
    ``rtc_core → rtc_query → rtc_ics → rtc_core`` 的循环导入在模块加载期
    取不到 core.Conflict。它不是 IcsError（日历内容本身没问题），
    更不能被当成成功写入；调用方要么重读重试，要么显式报错。
    """


#: 外部 .ics 单文件大小上限（10 MiB）；超限抛 IcsError，避免畸形/膨胀文件耗尽内存（#375 / 🟡7）。
MAX_ICS_BYTES = 10 * 1024 * 1024

# RFC 5545 禁止除 TAB 外的 C0/C1 控制字符（含 U+2028/U+2029 行分隔符）；
# 单独剔除，避免任何字段拼出新的属性行（#342/#352 + F-005）。
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u2028\u2029]")
_CONTROL_CHARS_RE = _CONTROL_RE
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


def uid_for(w: dict[str, Any], start: str) -> str:
    """日历 UID：优先用窗口的 ocid，这样推迟/改时刻只是「同一条的新版本」。

    老账本没有 ocid 时退回旧算法（id + 开始时间）——它会在改期后换 UID，
    但那种账本本来就是老版本导出的，一致性只能这样保。
    """
    ocid = w.get("ocid")
    # UID 域保留旧名 `rtc-kit`：已导出的日历事件靠它保持身份稳定，
    # 不随仓库改名而变，否则同一事件会被客户端当成新事件。
    if ocid:
        return f"{ocid}@rtc-kit"
    return f"{w.get('id', 'win')}-{local_to_ics(start)}@rtc-kit"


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
    """一条 STANDARD/DAYLIGHT 观测记录；规律稳定时带 RRULE，客户端才能年复一年地算。

    `onset` 是切换前的本地墙钟（RFC 5545 要求用 TZOFFSETFROM 表示这个时刻），
    不是时钟跳完之后的时刻。
    """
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
    """扫出某年的偏移切换点：(切换前本地墙钟, 切换前偏移, 切换后偏移, 新 TZNAME)。

    在 UTC 轴上逐小时找边界，再二分到分钟，避免用切换后的墙钟当 DTSTART
    （春季跳钟时会晚一小时）。返回的 onset 是 naive 本地时间，专供 VTIMEZONE。
    """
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
    """为某个 IANA 时区生成 VTIMEZONE 块。

    用当年真实切换点，而不是 1 月/7 月两个死采样：南半球的标准/夏令标签
    不会反，摩洛哥这类「1 月和 7 月同偏移、但中间仍有切换」的时区也不会被
    误判成固定区。规律稳定的切换（如美国「11 月第 1 个周日」）带 RRULE；
    不稳定的时区退化成单年显式观测。
    """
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


def export_calendar(workspace: Path) -> str:
    """读当天状态，产出标准 VCALENDAR。源真相仍在 routines.json + alarms.json。"""
    try:
        import rtc_db as state_db  # 延迟导入，避免旧只读导出的导入期耦合

        raw = state_db.read_alarm_state(workspace, "current")
        state = raw if isinstance(raw, dict) else None
    except (OSError, ValueError, UnicodeDecodeError):
        state = None

    label = str((state or {}).get("timezone") or "").strip()
    zi = core._load_zoneinfo(label) if label else None
    tzid = label if zi is not None else None

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Rules_Todo_Cron//Archive Export//ZH",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:RTC 行程归档",
    ]
    uncalibrated = False
    try:
        clock_stamp = rtc_clock.utcnow()
    except rtc_clock.ClockUnavailable as exc:
        clock_stamp = rtc_clock.local_now()
        uncalibrated = True
        print(f"rtc_ics: ⚠ 未校准：外部 NTP 不可用（{exc}），导出时间戳降级使用本机时钟", file=sys.stderr)
    stamp = clock_stamp.strftime("%Y%m%dT%H%M%SZ")
    lines.append(f"DTSTAMP:{stamp}")
    if uncalibrated:
        lines.append("X-RTC-CLOCK-CALIBRATED:FALSE")

    windows = (state or {}).get("windows") or []
    vtz: dict[str, list[str]] = {}
    events: list[list[str]] = []
    for w in windows:
        start, end = w.get("start"), w.get("end")
        if not start:
            continue
        start_dt = _parse_aware(str(start))
        start_line, used_tz = _render_dt("DTSTART", start_dt, zi, tzid)
        ve = [
            "BEGIN:VEVENT",
            _prop("UID", uid_for(w, start)),
            _prop("DTSTAMP", stamp, escape=False),
            _prop("SEQUENCE", str(int(w.get("seq") or 0)), escape=False),
            start_line,
        ]
        if end:
            end_dt = _parse_aware(str(end))
            end_line, end_tz = _render_dt("DTEND", end_dt, zi, tzid)
            ve.append(end_line)
            used_tz = used_tz or end_tz
        if used_tz and used_tz not in vtz:
            vtz[used_tz] = _vtimezone_lines(used_tz, start_dt.year)
        ve.append(_prop("SUMMARY", str(w.get("label") or w.get("id", "提醒"))))
        status = w.get("state", "")
        # VEVENT 的 STATUS 只有 TENTATIVE / CONFIRMED / CANCELLED 三个值。
        # COMPLETED 是 VTODO（待办）的语义，日历客户端会当成陌生值。
        # 所以「已响过」不能写进 STATUS，改用自定义字段保住原状态。
        ve.append(_prop("STATUS", "CANCELLED" if status == "cancelled" else "CONFIRMED", escape=False))
        ve.append(_prop("X-RTC-STATE", _clean_prop_value(status or "unknown")))
        note = f"RTC 状态: {status}; 响铃 {w.get('fireCount', 0)} 次"
        if w.get("missedReason"):
            note += f"; 漏响原因: {w['missedReason']}"
        ve.append(_prop("DESCRIPTION", note))
        ve.append("END:VEVENT")
        events.append(ve)

    for block in vtz.values():
        lines.extend(fold(x) for x in block)
    for ve in events:
        lines.extend(fold(x) for x in ve)

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rtc_ics", description="导出标准 iCalendar")
    ap.add_argument("--workspace", default=str(core.WORKSPACE))
    ap.add_argument("-o", "--output", help="输出文件；不填则 stdout")
    args = ap.parse_args(argv)

    ws = Path(args.workspace)
    try:
        content = export_calendar(ws)
    except rtc_clock.ClockUnavailable as exc:
        print(f"rtc_ics: 拒绝使用本机时间：外部 NTP 不可用（{exc}）", file=sys.stderr)
        return 3
    if args.output:
        Path(args.output).write_text(content, encoding="utf-8")
        print(f"已导出 {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(content)
    return 0


# ===========================================================================
# L2 P2 双向层：.ics 源真相文件（序列化 / 解析 / 一年一文件落盘）
# ===========================================================================

CALENDAR_DIR = Path("calendar")
PRODID = "-//Rules_Todo_Cron//CN"

# Event status 枚举 → VEVENT STATUS。RFC 5545 §3.8.1.11 只认 TENTATIVE /
# CONFIRMED / CANCELLED；COMPLETED 是 VTODO 语义，写进 VEVENT 属非法值，
# 严格客户端会当陌生值忽略甚至拒绝整个事件（issue #160）。
# 所以 `done` 也映射 CONFIRMED，原枚举继续留在 X-RTC-STATUS——导入侧本来就
# 优先读 X-RTC-STATUS，往返不丢（见 _parse_vevent）。
_STATUS_TO_ICS: dict[str, str] = {
    "done": "CONFIRMED",
    "cancelled": "CANCELLED",
}
# 读旧的导出文件仍然认 COMPLETED：老文件里已经写成这样，不能一读就丢状态。
_ICS_TO_STATUS: dict[str, str] = {
    "CONFIRMED": "scheduled",
    "CANCELLED": "cancelled",
    "COMPLETED": "done",
    "TENTATIVE": "scheduled",
}

# 本模块认识的 VEVENT 属性名；其余属性原样进 ``unknown`` 带回，不丢。
_KNOWN_PROPS = frozenset(
    {
        "UID",
        "DTSTAMP",
        "DTSTART",
        "DTEND",
        "SUMMARY",
        "RRULE",
        "STATUS",
        "CATEGORIES",
        "X-RTC-KIND",
        "X-RTC-OWNER",
        "X-RTC-DEADLINE",
        "X-RTC-STATUS",
        "X-RTC-REMINDERPOLICY",
        "X-RTC-ALIASES",
        "X-RTC-REV",
        "X-RTC-TZID",
        "X-RTC-CROSS-YEAR",
    }
)


def calendar_dir(workspace: Path) -> Path:
    """源真相日历目录：``<workspace>/calendar``。"""
    return workspace / CALENDAR_DIR


def ics_path(workspace: Path, year: int) -> Path:
    """某一年对应的日历文件：``<workspace>/calendar/<YYYY>.ics``。"""
    return calendar_dir(workspace) / f"{year:04d}.ics"


def escape_text(text: str) -> str:
    """RFC 5545 §3.3.11 文本转义：反斜杠、分号、逗号、CR/LF（归一化后转义）。

    CR/LF 按标准转义为 ``\\n``；其余 C0/C1 控制字符（NUL/ESC/U+2028 等）
    直接拒绝写出，避免畸形文本污染 ICS 流（#342/#352 + F-005）。
    """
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


def unescape_text(value: str) -> str:
    """``escape_text`` 的逆运算；逐字符扫转义序列，未知反斜杠序列原样保留反斜杠。"""
    out: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        if ch != "\\" or i + 1 >= n:
            out.append(ch)
            i += 1
            continue
        nxt = value[i + 1]
        if nxt == "n":
            out.append("\n")
        elif nxt in ("\\", ";", ","):
            out.append(nxt)
        else:
            out.append(ch)
            out.append(nxt)
        i += 2
    return "".join(out)


def split_text_list(value: str) -> list[str]:
    """按 RFC 5545 TEXT 列表语义拆分：只认未转义逗号，逐项 unescape。"""
    if not value:
        return []
    parts: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in value:
        if escaped:
            buf.append("\\")
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ",":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if escaped:
        buf.append("\\")
    parts.append("".join(buf))
    return [unescape_text(part) for part in parts]


def unfold(text: str) -> list[str]:
    """折行还原：CRLF 归一为 LF；续行（行首空格 / tab）并入上一行。

    Windows 下 ``Path.write_text`` 默认会把 CRLF 再转一次成 ``CRCRLF``，
    这里把连续 CR 一并归一，避免折行续行被误拆成孤立属性行。
    """
    norm = re.sub(r"\r+\n|\r", "\n", text)
    lines: list[str] = []
    for raw in norm.split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        else:
            lines.append(raw)
    return lines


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
    """拆一条属性行：``NAME[;PARAM=VALUE]*:VALUE``（引号感知，RFC 5545 §3.1）。

    只在引号外按 ``;`` / ``:`` 切分，避免 ``TZID="America/New_York"``、带引号
    分号参数或 ``ATTACH;VALUE=URI:http://...`` 被误拆；参数值去掉包裹引号。
    """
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
_DATETIME_RE = re.compile(r"^([0-9]{8})T([0-9]{6})(Z?)$")


def _parse_dt(value: str, params: dict[str, str]) -> datetime:
    """解析 ICS DATE / DATE-TIME（RFC 5545 §3.3.4 / §3.3.5）。

    - ``VALUE=DATE``：``YYYYMMDD`` → 当日 00:00；``DTEND;VALUE=DATE`` 为排他
      边界（次日 00:00），由调用方按 RFC 语义保留为 ``end``。
    - ``VALUE=DATE-TIME``（或缺省）：``YYYYMMDDTHHMMSS[Z]``。
    - ``Z`` 为 UTC；``TZID=...`` 用 IANA 时区还原；裸本地时间钉 UTC。
    非法值统一抛 ``IcsError``，不允许裸 ``ValueError`` / ``OverflowError`` 穿透。
    """
    value_type = str(params.get("VALUE") or "").strip().upper()
    if value_type and value_type not in ("DATE", "DATE-TIME"):
        raise IcsError(f"不支持的 ICS 日期值类型 VALUE={value_type!r}")
    tzid = str(params.get("TZID") or "").strip() or None
    if tzid is not None:
        _validate_tzid(tzid)
    try:
        if value_type == "DATE":
            if not _DATE_RE.fullmatch(value):
                raise ValueError(f"VALUE=DATE 需为 YYYYMMDD：{value!r}")
            dt = datetime.strptime(value, "%Y%m%d")
        else:
            match = _DATETIME_RE.fullmatch(value)
            if not match:
                raise ValueError(f"ICS DATE-TIME 格式非法：{value!r}")
            day, clock, zulu = match.groups()
            dt = datetime.strptime(f"{day}T{clock}", "%Y%m%dT%H%M%S")
            if zulu:
                return dt.replace(tzinfo=UTC)
    except (ValueError, OverflowError) as exc:
        raise IcsError(f"无法解析 ICS 日期时间 {value!r}：{exc}") from exc
    if tzid:
        zi = core._load_zoneinfo(tzid)
        if zi is not None:
            return dt.replace(tzinfo=zi)
    return dt.replace(tzinfo=UTC)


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
    """渲染 DTSTART/DTEND。返回 (属性值串, 用到的 TZID；Z 形式为 None)。绝不浮动时间。

    - 瞬时 UTC → ``Z`` 后缀；
    - IANA 时区本机可加载 → ``TZID=<名>`` + 本地墙钟；
    - 其余先按事件自带的固定偏移（``offset``，``+HH:MM``）把裸墙钟钉住，再换算成
      UTC ``Z``。不能直接把墙钟当 UTC 写出去——旧版「墙钟 + Z」导入手机日历会整体
      偏 8 小时（#160）。
    """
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
    """DTSTAMP 必须是 RFC 5545 的 UTC DATE-TIME（``YYYYMMDDTHHMMSSZ``）。

    账本里可能存的是 ISO 8601（``2026-12-05T08:25:00.147658+08:00``），
    原样写进 .ics 会被严格客户端当成非法值。这里统一转 UTC 压缩格式。
    """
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
    """渲染单条 ICS 属性行（#342/#352 注入防护）。

    所有属性值统一走 ``escape_text``（TEXT 语义）；``escape=False`` 仅用于
    DATE/DATE-TIME/RECUR/枚举等结构化值，调用方需先过对应白名单，且本函数仍
    强制断言单行无 CR/LF/NUL。参数名/值同样走白名单，防止通过参数注入新属性。
    """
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

    # 标题取值顺序：CLI 落账的 ``title`` → 真相层扩展字段 ``summary`` → 最后才退 uid。
    # 旧投影窗口只带 ``summary``，CLI 新事件只带 ``title``；直接退 uid 会把 SUMMARY
    # 写成一串 UUID（issue #160 之一）。
    summary = str(event.get("title") or event.get("summary") or event.get("uid"))
    lines.append(_prop("SUMMARY", summary))

    rrule = event.get("rrule")
    if rrule:
        lines.append(_prop("RRULE", _safe_rrule(rrule), escape=False))

    status = str(event.get("status") or "scheduled")
    kind = str(event.get("kind") or "once")
    # 语义分离（#160 第 3 条）：周期事件的 VEVENT 只表达「定义」，当天做没做完是
    # 执行状态，留在 alarms.json / history，不写进日程定义；一次性事件的
    # done / cancelled 仍允许表达。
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
        # 仅带回安全 X-* 扩展属性；BEGIN/END/RRULE/UID/DTSTART/ACTION/TRIGGER/
        # DESCRIPTION/URL/ATTACH 等结构与敏感属性一律丢弃（防止外部 .ics 结构行注入）。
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
    # 落盘入口 fail-closed：unknown 原始行若含 CR/LF/控制字符或结构行，直接拒绝写出
    # （#342/#352）；单事件投影 event_to_vevent 则按 F-005 只回灌安全 X-* 扩展属性。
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


def parse_calendar(text: str) -> dict[str, Any]:
    """解析日历流。返回 ``{"headers": dict, "events": list[dict]}``。

    每个事件含 ``props``（结构化属性：属性名 → [(参数, 值)]）与 ``raw``
    （折行还原后的原始属性行）；未知属性不丢，原样留在 ``raw``。
    """
    headers: dict[str, list[str]] = {}
    events: list[dict[str, Any]] = []
    in_cal = False
    current: dict[str, list[tuple[dict[str, str], str]]] | None = None
    raw_current: list[str] = []

    for line in unfold(text):
        if not line:
            continue
        name, params, value = _split_property(line)
        if name == "BEGIN":
            if value == "VCALENDAR":
                in_cal = True
            elif value == "VEVENT":
                current = {}
                raw_current = []
            continue
        if name == "END":
            if value == "VEVENT":
                if current is None:
                    raise IcsError("日历流出现孤立的 END:VEVENT，缺少对应的 BEGIN:VEVENT")
                events.append({"props": current, "raw": raw_current})
                current = None
                raw_current = []
            elif value == "VCALENDAR":
                in_cal = False
            continue
        if not in_cal:
            continue
        if current is None:
            headers.setdefault(name, []).append(value)
        else:
            current.setdefault(name, []).append((params, value))
            raw_current.append(line)

    if current is not None:
        raise IcsError("VEVENT 未闭合：日历流在 END:VEVENT 之前结束，拒绝按空日历处理")
    if in_cal:
        raise IcsError("VCALENDAR 未闭合：日历流在 END:VCALENDAR 之前结束")
    methods = {str(value).strip().upper() for value in headers.get("METHOD", [])}
    if methods - {"PUBLISH"}:
        found = ", ".join(sorted(methods - {"PUBLISH"}))
        raise IcsError(
            f"日历 METHOD={found} 不受支持：RTC 只接受 PUBLISH（RFC 5546 安全子集）；"
            "REQUEST / REPLY / COUNTER / CANCEL 需要多方调度状态机，不能当普通事件读入"
        )
    return {"headers": headers, "events": events}


def _first(props: dict[str, list[tuple[dict[str, str], str]]], name: str) -> str | None:
    hits = props.get(name)
    if not hits:
        return None
    return hits[0][1]


def event_from_vevent(vevent: dict[str, Any]) -> dict[str, Any]:
    """把一个 VEVENT 还原成 Event 字典；未识别属性进 ``unknown`` 原样带回。"""
    props: dict[str, list[tuple[dict[str, str], str]]] = vevent["props"]

    start_raw = _first(props, "DTSTART")
    if not start_raw:
        raise IcsError("VEVENT 缺少必填字段 DTSTART")
    end_raw = _first(props, "DTEND")
    start_params = props["DTSTART"][0][0] if "DTSTART" in props else {}
    end_params = props["DTEND"][0][0] if "DTEND" in props else {}
    start = _parse_dt(start_raw or "", start_params)
    if end_raw:
        end = _parse_dt(end_raw, end_params)
    elif str(start_params.get("VALUE") or "").strip().upper() == "DATE":
        # RFC 5545：VALUE=DATE 且无 DTEND/DURATION 时持续一天。
        end = start + timedelta(days=1)
    else:
        end = start

    tzid = start_params.get("TZID") or _first(props, "X-RTC-TZID")
    if tzid:
        _validate_tzid(str(tzid))
    status_raw = _first(props, "X-RTC-STATUS")
    if not status_raw:
        status_raw = _ICS_TO_STATUS.get(_first(props, "STATUS") or "", "scheduled")

    aliases_raw = _first(props, "X-RTC-ALIASES")
    aliases = split_text_list(aliases_raw) if aliases_raw else []

    categories_raw = _first(props, "CATEGORIES")
    categories = split_text_list(categories_raw) if categories_raw else []

    policy_raw = _first(props, "X-RTC-REMINDERPOLICY")
    policy: Any = None
    if policy_raw:
        try:
            policy = json.loads(unescape_text(policy_raw))
        except json.JSONDecodeError:
            policy = None

    rev_raw = _first(props, "X-RTC-REV")
    cross = _first(props, "X-RTC-CROSS-YEAR")

    unknown = [
        _validate_unknown_line(line) for line in vevent["raw"] if _split_property(line)[0] not in _KNOWN_PROPS
    ]

    rrule = _first(props, "RRULE")
    # 普通日历没有 X-RTC-KIND；有例外或多条规则时不能只展开第一条。
    simple_series = (
        rrule
        and len(props["RRULE"]) == 1
        and not (props.keys() & {"EXDATE", "EXRULE", "RDATE", "RECURRENCE-ID"})
    )
    event: dict[str, Any] = {
        "uid": unescape_text(_first(props, "UID") or ""),
        "kind": _first(props, "X-RTC-KIND") or ("recurring" if simple_series else "once"),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "rrule": rrule,
        "owner": _first(props, "X-RTC-OWNER") or "self",
        "deadline": _first(props, "X-RTC-DEADLINE"),
        "status": status_raw or "scheduled",
        "reminderPolicy": policy,
        "aliases": aliases,
        "summary": unescape_text(_first(props, "SUMMARY") or ""),
        "categories": categories,
        "tzid": tzid,
        "dtstamp": _first(props, "DTSTAMP"),
        "unknown": unknown,
    }
    if rev_raw is not None:
        # str.isdigit() 对 "²"、全角数字等为真但 int() 抛 ValueError（#375）；仅认 ASCII 数字。
        if re.fullmatch(r"[0-9]+", rev_raw):
            try:
                event["rev"] = int(rev_raw)
            except ValueError as exc:
                raise IcsError(f"X-RTC-REV 数值超出可解析范围：{rev_raw!r}") from exc
        else:
            event["rev"] = rev_raw
    if cross:
        event["crossYear"] = cross
    return event


def parse_events(text: str) -> list[dict[str, Any]]:
    """解析日历流，返回 Event 字典列表；畸形输入统一抛 ``IcsError``。"""
    try:
        calendar = parse_calendar(text)
    except (ValueError, OverflowError) as exc:
        raise IcsError(f"日历流解析失败：{exc}") from exc
    out: list[dict[str, Any]] = []
    for idx, vevent in enumerate(calendar["events"], 1):
        try:
            out.append(event_from_vevent(vevent))
        except (ValueError, OverflowError) as exc:
            raise IcsError(f"第 {idx} 个 VEVENT 解析失败：{exc}") from exc
    return out


def read_file(path: Path) -> list[dict[str, Any]]:
    """读一个年份 .ics 文件；文件缺失返回空列表；坏文件受控抛 ``IcsError``。"""
    if not path.exists():
        return []
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise IcsError(f"无法读取日历文件 {path}：{exc}") from exc
    if size > MAX_ICS_BYTES:
        raise IcsError(f"日历文件 {path.name} 大小 {size} 字节超过上限 {MAX_ICS_BYTES}，拒绝读取")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise IcsError(f"无法读取日历文件 {path}：{exc}") from exc
    if len(raw) > MAX_ICS_BYTES:
        raise IcsError(f"日历文件 {path.name} 超过上限 {MAX_ICS_BYTES} 字节，拒绝读取")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise IcsError(f"日历文件 {path.name} 非 UTF-8 编码：{exc}") from exc
    try:
        return parse_events(text)
    except (ValueError, OverflowError) as exc:
        raise IcsError(f"日历文件 {path.name} 解析失败：{exc}") from exc


def _year_of(iso: str) -> int:
    try:
        return datetime.fromisoformat(iso).year
    except (ValueError, OverflowError) as exc:
        raise IcsError(f"事件时间 ISO 格式非法：{iso!r}") from exc


# 文件名 -> 内容摘要；None 表示「当时该文件不存在」。
CalendarSnapshot = dict[str, str | None]


def write_events(
    workspace: Path,
    events: list[dict[str, Any]],
    *,
    expected_snapshot: CalendarSnapshot | None = None,
) -> list[Path]:
    """按 DTSTART 年份分组落盘；跨年事件在结束年份文件里留一段交叉引用。

    旧文件不删：本函数只写 ``calendar/`` 目录下的年份文件；写入走临时文件 +
    ``os.replace`` 原子改名。返回本次写出的文件路径列表。

    ``expected_snapshot`` 是调用方读取事件那刻抓到的日历摘要（见
    ``load_all_events_with_snapshot``）。给定后，任一本次要写的年份文件在磁盘上
    的摘要与快照不符就抛 ``IcsConflict``，且**一个文件都不写**；调用方必须重读
    后重试，不能把旧快照再写一遍。不给时保持旧行为（整年覆盖写），老调用方与
    CLI 不受影响。
    """
    by_year: dict[int, list[dict[str, Any]]] = {}
    cross: dict[int, list[dict[str, Any]]] = {}
    for ev in events:
        start_year = _year_of(str(ev["start"]))
        by_year.setdefault(start_year, []).append(ev)
        end_year = _year_of(str(ev["end"]))
        if end_year > start_year:
            cross.setdefault(end_year, []).append({**ev, "crossYear": str(start_year)})

    written: list[Path] = []
    cal_dir = calendar_dir(workspace)
    cal_dir.mkdir(parents=True, exist_ok=True)

    years = sorted(set(by_year) | set(cross))
    paths = [ics_path(workspace, year) for year in years]
    # 所有目标年份按文件名排序持有 sidecar 写锁：check 与 replace 在同一把锁内，
    # 多文件写入也固定顺序加锁，避免两个写入者交叉持锁。
    with contextlib.ExitStack() as stack:
        for path in paths:
            stack.enter_context(core._exclusive_file_lock(path))

        if expected_snapshot is not None:
            for path in paths:
                current = core.file_digest(path)
                expected = expected_snapshot.get(path.name)
                if current != expected:
                    raise IcsConflict(
                        f"{path.name} 在读取之后被改动过：期望摘要 {expected or '无文件'}，"
                        f"实际 {current or '无文件'}；请重读后重试"
                    )

        for year, path in zip(years, paths, strict=True):
            merged = list(by_year.get(year, []))
            merged.extend(cross.get(year, []))
            payload = render_calendar(merged, year=year)
            fd, tmp = tempfile.mkstemp(dir=str(cal_dir), prefix=f".{year:04d}.", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                # 临门再验：把 check 与 replace 的窗口缩到一次原子系统调用。
                if expected_snapshot is not None:
                    current = core.file_digest(path)
                    expected = expected_snapshot.get(path.name)
                    if current != expected:
                        raise IcsConflict(f"{path.name} 在写入期间被改动过；请重读后重试")
                os.replace(tmp, path)
            except BaseException:
                if os.path.exists(tmp):
                    os.unlink(tmp)
                raise
            written.append(path)
    return written


def load_all_events(workspace: Path) -> list[dict[str, Any]]:
    """直扫 ``calendar/*.ics`` 全部事件；按 uid 合并去重，交叉段不重复计数。

    这是「直接扫 .ics」的基准读路径；索引查询必须与它逐条一致。
    """
    cal_dir = calendar_dir(workspace)
    merged: dict[str, dict[str, Any]] = {}
    if not cal_dir.exists():
        return []
    for path in sorted(cal_dir.glob("*.ics")):
        for ev in read_file(path):
            uid = str(ev.get("uid") or "")
            if not uid:
                continue
            if ev.get("crossYear"):
                # 交叉段只作次年文件可检索；主记录在 start 年份文件里，不覆盖它。
                merged.setdefault(uid, ev)
                continue
            merged[uid] = ev
    return list(merged.values())


def calendar_snapshot(workspace: Path) -> CalendarSnapshot:
    """抓一份 ``calendar/*.ics`` 内容摘要：文件名 → sha256，缺失文件记 None。

    单独调用只能保证这次摘要是完整的；要和事件列表配成 CAS 基线，请用
    ``load_all_events_with_snapshot``——先读事件后补摘要之间若有别的写入者
    插进来，旧事件列表就会拿着对方的新摘要写出去。
    """
    cal_dir = calendar_dir(workspace)
    if not cal_dir.exists():
        return {}
    return {p.name: core.file_digest(p) for p in sorted(cal_dir.glob("*.ics"))}


def load_all_events_with_snapshot(workspace: Path) -> tuple[list[dict[str, Any]], CalendarSnapshot]:
    """在同一次锁定的读取里返回全部事件与对应摘要，供 CAS 回写。

    「读全部事件 → 修改 → 写回」的调用方应当用这里的两个值：

        events, snapshot = load_all_events_with_snapshot(ws)
        # ... 修改 events ...
        write_events(ws, events, expected_snapshot=snapshot)  # 冲突时重读重试

    只锁本次实际存在的年份文件；于是两次读取之间不会有合规写入者插队，
    CAS 也不会把对方的新版本当成自己的基线。
    """
    cal_dir = calendar_dir(workspace)
    paths = sorted(cal_dir.glob("*.ics")) if cal_dir.exists() else []
    with contextlib.ExitStack() as stack:
        for path in paths:
            stack.enter_context(core._exclusive_file_lock(path))
        snapshot = calendar_snapshot(workspace)
        events = load_all_events(workspace)
    return events, snapshot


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


if __name__ == "__main__":
    raise SystemExit(main())
