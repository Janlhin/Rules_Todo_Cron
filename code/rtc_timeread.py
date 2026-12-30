"""时基回读审计：``state/time-read.jsonl``（issue #208）。

模型在会话里不回读权威时间、直接沿用上下文历史时间做判断，会导致日期与提醒
窗口整体错位。本模块把「每一次时间判断依据的是哪个时刻、从哪来、偏差多少、
谁触发的」追加留痕到一条只追加的 JSONL：

- ``rtc_now``：本次判断来自 ``rtc.py now`` 回读到的权威时刻；
- ``system_date``：来自宿主系统日期（非权威时钟）；
- ``context_inferred``：沿用会话上下文里的历史时间——**记一条即违规**。

口径与 ``rtc_audit`` 同源：

- **append-only**：只暴露追加与读取，没有重写 / 删除 / 截断接口；
- **原子单行**：一条记录 = 一次 ``O_APPEND`` 写完整行 + 换行；
- **失败不阻断**：写日志失败只打 stderr 一行，绝不冒泡成 Traceback，不参与判定；
- **容错读取**：缺失 / 坏行跳过，统计与播报都不许因为日志坏掉而崩。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any

import rtc_clock
import rtc_core as core
import rtc_db as state_db
import rtc_logcontract as logcontract

TIME_READ_NAME = "time-read.jsonl"

SOURCE_RTC_NOW = "rtc_now"
SOURCE_SYSTEM_DATE = "system_date"
SOURCE_CONTEXT = "context_inferred"
SOURCES = frozenset({SOURCE_RTC_NOW, SOURCE_SYSTEM_DATE, SOURCE_CONTEXT})

CALLER_EARLY = "early-report"
CALLER_FOLLOW = "follow-up"
CALLER_EVENING = "evening-report"
CALLER_ADHOC = "ad-hoc"
CALLERS = frozenset({CALLER_EARLY, CALLER_FOLLOW, CALLER_EVENING, CALLER_ADHOC})

VIOLATION_SOURCE = SOURCE_CONTEXT

# 偏差超过 5 分钟才在晚报时基线里亮 ⚠️ 并写出偏差量（issue #208 规则）。
WARN_THRESHOLD_MS = 5 * 60 * 1000


def log_path() -> Path:
    """时基审计日志路径（跟随当前工作区）。"""
    return core.WORKSPACE / "state" / TIME_READ_NAME


def _append_line(payload: dict[str, Any]) -> None:
    """把一条记录原子追加到日志：持 sidecar 互斥锁后一次 O_APPEND 写完整行 + 换行。"""
    p = log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, ensure_ascii=False, default=str) + "\n").encode("utf-8")
    with core._exclusive_file_lock(p):
        fd = os.open(
            str(p),
            os.O_CREAT | os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0),
            0o600,
        )
        try:
            written = os.write(fd, data)
            if written != len(data):
                raise OSError(f"time-read 日志短写：{written}/{len(data)} 字节")
            os.fsync(fd)
        finally:
            os.close(fd)
        # 同一把锁内同步落 rtc.db；rtc_db 无项目内依赖，不引入循环导入（#367）。
        state_db.append_time_read_event(core.WORKSPACE, payload)


def record(
    *,
    at: datetime,
    source: str,
    value: datetime,
    stale_ms: int,
    caller: str,
) -> dict[str, Any]:
    """追加一条时基记录。参数非法抛 ``core.Validation``，由命令层翻成退出码 3。"""
    if source not in SOURCES:
        raise core.Validation(f"未知 time-read 来源 {source!r}（可选：{'/'.join(sorted(SOURCES))}）")
    if caller not in CALLERS:
        raise core.Validation(f"未知 caller {caller!r}（可选：{'/'.join(sorted(CALLERS))}）")
    if source == SOURCE_CONTEXT and stale_ms == 0:
        raise core.Validation("context_inferred 记录必须是非零偏差（--stale-ms 或 --self-check）")
    attributes: dict[str, Any] = {
        "source": source,
        "value": value.isoformat(),
        "stale_ms": stale_ms,
        "caller": caller,
    }
    payload = logcontract.build_record(
        component=logcontract.COMPONENT_TIME_READ,
        body="time-read",
        attributes=attributes,
        at=at,
    )
    # 旧顶层键投影到磁盘：既有读取路径直接取 source/value/...；域字段权威落点在
    # attributes（投影键的契约说明见 docs/logging-contract.md §4）。
    payload.update(logcontract.project_legacy(payload["component"], payload["attributes"]))
    payload["at"] = payload["timestamp"]
    _append_line(payload)
    return payload


def record_now(now: datetime, caller: str) -> None:
    """``rtc.py now`` 每调用一次留痕一条；写失败不阻断回答时间。"""
    try:
        record(at=now, source=SOURCE_RTC_NOW, value=now, stale_ms=0, caller=caller)
    except (OSError, ValueError, TypeError, core.Validation) as e:
        print(
            f"time-read: 写入失败（{type(e).__name__}: {e}），本轮时基记录可能少一条",
            file=sys.stderr,
        )


def deviation_ms(value: datetime, now: datetime) -> int:
    """权威时刻减被判断依据的时刻：值偏旧为正、偏新为负，取整到毫秒。"""
    return round((now - value).total_seconds() * 1000)


def format_deviation(stale_ms: int) -> str:
    """偏差排版：``+12h33m`` / `-8m``；符号与量级分离。"""
    sign = "+" if stale_ms >= 0 else "-"
    minutes = round(abs(stale_ms) / 60000)
    hours, mins = divmod(minutes, 60)
    return f"{sign}{hours}h{mins}m" if hours else f"{sign}{mins}m"


def _as_datetime(raw: Any) -> datetime | None:
    """解析本模块自身写入的 RFC 3339/9557 时间戳（含 ``[IANA]`` 注解）。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = logcontract.parse_timestamp(raw)
    except ValueError:
        print(f"time-read: 记录时间戳无法解析（{raw!r}），统计时跳过该条", file=sys.stderr)
        return None
    if parsed.tzinfo is None:
        print(f"time-read: 记录时间戳缺少时区偏移（{raw!r}），统计时跳过该条", file=sys.stderr)
        return None
    return parsed


def _read_rows() -> list[dict[str, Any]]:
    """容错读回全部记录：坏行 / 半截行跳过，绝不抛栈。"""
    p = log_path()
    if not p.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        lines = p.read_text(encoding="utf-8").split("\n")
    except OSError:
        return []
    for raw in lines:
        if raw.endswith("\r"):
            raw = raw[:-1]
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        normalized = logcontract.normalize(row, component=logcontract.COMPONENT_TIME_READ)
        if normalized is not None:
            out.append(normalized)
    return out


def violation_count_today(now: datetime) -> int:
    """统计今天（工作区时区）``source=context_inferred`` 的违规条数。

    「今天」按记录的写入时刻 ``at`` 换算到 ``now`` 所在时区的日历日；
    日志缺失 / 损坏一律返回 0，不让一个坏文件拖住状态播报。
    """
    today = now.date()
    tz: tzinfo | None = now.tzinfo
    count = 0
    for row in _read_rows():
        if row.get("source") != VIOLATION_SOURCE:
            continue
        at = _as_datetime(row.get("at") or row.get("timestamp"))
        if at is None:
            continue
        if tz is not None and at.astimezone(tz).date() != today:
            continue
        count += 1
    return count


def evening_timebase_line(
    *,
    now: datetime,
    recalled: bool,
    violation_count: int,
    context_value: datetime | None = None,
    stale_ms: int | None = None,
) -> str:
    """晚报末尾的时基自检行（仅 20:00 总结；早报 / 跟进不输出本行）。

    ``recalled=True``：本轮回读了权威时间，走正常行；
    ``recalled=False``：本轮沿用上下文时间，走违规行——偏差超过 5 分钟才亮
    ⚠️ 并写出偏差量。
    """
    n = violation_count
    if recalled:
        return f"🕐 时基：rtc now = {now:%Y-%m-%d %H:%M}（本次已回读）｜当日违规 {n} 次"
    if context_value is None:
        raise core.Validation("违规行需要给出沿用的上下文时间 context_value")
    dev = stale_ms if stale_ms is not None else 0
    if abs(dev) > WARN_THRESHOLD_MS:
        return (
            f"🕐 时基：⚠️ 本次未回读权威时间，沿用上下文时间 "
            f"{context_value:%Y-%m-%d %H:%M}（偏差 {format_deviation(dev)}）"
            f"｜当日违规 {n} 次"
        )
    return f"🕐 时基：本次未回读权威时间，沿用上下文时间 {context_value:%Y-%m-%d %H:%M}｜当日违规 {n} 次"


def cmd_time_read(args: argparse.Namespace) -> int:
    """``rtc.py time-read``：确定性登记一条非 rtc_now 时间事实（含违规）。"""
    routine = core.load_routine(read_only=True)
    tz = core.resolve_tz(routine)
    if getattr(args, "now", None):
        now = core.parse_iso(args.now, tz)
    else:
        now, _calibrated = rtc_clock.now_read(tz)

    source = str(args.source)
    caller = str(getattr(args, "caller", None) or CALLER_ADHOC)
    value = core.parse_iso(str(args.value), tz)

    if getattr(args, "self_check", False):
        stale_ms = deviation_ms(value, now)
    elif getattr(args, "stale_ms", None) is not None:
        stale_ms = int(args.stale_ms)
    else:
        stale_ms = 0

    record(at=now, source=source, value=value, stale_ms=stale_ms, caller=caller)
    return 0
