#!/usr/bin/env python3
"""#182 P4：JSCalendar 对象运行时账本（事件定义真相）。

三层分工（``docs/time-model.md``）：**JSCalendar 对象是唯一真相**，RFC 9557 只做
单向展示，ICS(RFC 5545) 只做导出出口。本模块是事件定义在运行时的持久化账本：

- 真相账本：统一库 ``rtc.db`` 的 ``events`` 表（完整对象存 ``raw_json``）；
  ``<workspace>/state/jscalendar.json`` 只是同步回写的兼容镜像，信封里每条都是
  通过契约校验的 RFC 8984 Event 对象；
- 旧影子账本（``state/events.json``）与旧导出层（``calendar/*.ics``）在迁移后归档到
  ``state/legacy/``，运行时不再读、不再双写；
- 执行态（ack / missed / fireCount / 当天窗口）属运行账本与审计，不进事件定义对象，
  仍留在既有 ``state/alarms.json`` / history.db / audit.jsonl（见 time-model §9）。

边界：纯标准库 + 既有 ``rtc_jscalendar`` 校验层；不在 ``plan`` / ``due`` / ``ack``
tick 热路径上。
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

import rtc_clock
import rtc_db as state_db
import rtc_jscalendar as jsc

JSC_REL = Path("state") / "jscalendar.json"
LEGACY_DIR_REL = Path("state") / "legacy"
MANIFEST_REL = LEGACY_DIR_REL / "MANIFEST.json"

__all__ = [
    "JSC_REL",
    "LEGACY_DIR_REL",
    "MANIFEST_REL",
    "store_path",
    "legacy_dir",
    "manifest_path",
    "empty_envelope",
    "load_store",
    "save_store",
    "all_events",
    "get_event",
    "find_uid",
    "upsert_event",
    "uid_index",
    "upsert_indexed",
    "is_migrated",
    "legacy_to_jsc",
    "jsc_to_legacy",
    "legacy_projection_key",
    "legacy_dict_key",
]

#: 旧账本状态枚举 → JSC status 枚举（RFC 8984：confirmed / cancelled / tentative）。
_LEGACY_STATUS_TO_JSC: dict[str, str] = {
    "scheduled": "confirmed",
    "ringing": "confirmed",
    "done": "confirmed",
    "missed": "confirmed",
    "cancelled": "cancelled",
}


def store_path(workspace: Path) -> Path:
    return workspace / JSC_REL


def legacy_dir(workspace: Path) -> Path:
    return workspace / LEGACY_DIR_REL


def manifest_path(workspace: Path) -> Path:
    return workspace / MANIFEST_REL


def empty_envelope(now: datetime | None = None) -> dict[str, Any]:
    return {
        "version": 1,
        "generatedAt": (now or rtc_clock.now().astimezone()).isoformat(),
        "events": [],
        "aliases": {},
    }


def load_store(workspace: Path, *, strict: bool = False) -> dict[str, Any]:
    """读 JSC 账本：统一库 ``events`` 表为真相，旧 JSON 镜像作兜底/兼容。

    ``strict=True`` 供写路径使用：文件存在但 JSON 损坏、形状不对或含非法事件时
    抛 ``ValueError``，避免把损坏账本当成空账本随后落盘覆盖原文件。
    """
    path = store_path(workspace)
    try:
        raw = state_db.read_jsc_store(workspace)
    except (OSError, ValueError, TypeError, UnicodeDecodeError) as e:
        if strict:
            raise ValueError(f"JSCalendar 账本 {path.name} 读取失败：{e}") from e
        raw = None
    if not isinstance(raw, dict):
        if strict:
            raise ValueError(f"JSCalendar 账本 {path.name} 顶层不是对象")
        return empty_envelope()
    events_raw = raw.get("events", [])
    aliases_raw = raw.get("aliases", {})
    if not isinstance(events_raw, list) or not isinstance(aliases_raw, dict):
        if strict:
            raise ValueError(f"JSCalendar 账本 {path.name} 的 events/aliases 形状不对")
        return empty_envelope()
    raw.setdefault("version", 1)
    raw.setdefault("events", [])
    raw.setdefault("aliases", {})
    # 逐条过契约校验；默认读路径丢弃坏对象，严格写路径直接拒绝，不让脏数据进真相层。
    cleaned: list[dict[str, Any]] = []
    for ev in events_raw:
        if isinstance(ev, dict) and ev.get("x-rtc:unknown") == []:
            # 旧 ICS 往返留下的空列表：schema 要求 object|null（#243），读时归一成 null
            ev["x-rtc:unknown"] = None
        try:
            jsc.validate_event(ev)
            cleaned.append(ev)
        except (jsc.JSCalendarError, AttributeError, TypeError, ValueError) as e:
            if strict:
                raise ValueError(f"JSCalendar 账本 {path.name} 含非法事件：{e}") from e
            continue
    raw["events"] = cleaned
    return raw


def save_store(workspace: Path, envelope: dict[str, Any]) -> None:
    """落 JSC 账本：统一库 ``events`` 表为真相，同步回写旧 JSON 镜像兼容。

    信封 ``generatedAt`` 刷新；原子性由 ``rtc_db.write_jsc_store`` 保证
    （库内事务 + 临时文件 fsync + ``os.replace``）。
    """
    for ev in envelope.get("events") or []:
        if isinstance(ev, dict) and ev.get("x-rtc:unknown") == []:
            ev["x-rtc:unknown"] = None
    envelope["generatedAt"] = rtc_clock.now().astimezone().isoformat()
    state_db.write_jsc_store(workspace, envelope)


def all_events(envelope: dict[str, Any]) -> list[dict[str, Any]]:
    return list(envelope.get("events") or [])


def get_event(envelope: dict[str, Any], uid: str) -> dict[str, Any] | None:
    for ev in all_events(envelope):
        if ev.get("uid") == uid:
            return ev
    return None


def find_uid(envelope: dict[str, Any], alias: str) -> str | None:
    hit = (envelope.get("aliases") or {}).get(alias)
    return str(hit) if hit else None


def _event_aliases(ev: dict[str, Any]) -> list[str]:
    raw = ev.get("x-rtc:aliases")
    return [str(a) for a in (raw or [])] if isinstance(raw, list) else []


def upsert_event(envelope: dict[str, Any], event: dict[str, Any]) -> None:
    """按 uid 落一条 JSC 对象，并刷新旧身份 → uid 正向别名索引。"""
    jsc.validate_event(event)
    events = envelope.setdefault("events", [])
    uid = str(event["uid"])
    for i, existing in enumerate(events):
        if existing.get("uid") == uid:
            events[i] = event
            break
    else:
        events.append(event)
    aliases = envelope.setdefault("aliases", {})
    for alias in _event_aliases(event):
        aliases[alias] = uid


def uid_index(envelope: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """按 uid 为账本建一次索引；供批量写路径 O(1) 定位事件。"""
    return {str(ev["uid"]): ev for ev in all_events(envelope) if isinstance(ev, dict) and "uid" in ev}


def upsert_indexed(index: dict[str, dict[str, Any]], envelope: dict[str, Any], event: dict[str, Any]) -> None:
    """按 uid 索引 O(1) 落一条 JSC 对象，并刷新旧身份 → uid 正向别名索引。

    已存在的 uid 原地更新对象（保持 ``events`` 列表位置与 ``index`` 引用有效）；
    不存在则追加进 ``events`` 并登记索引。校验与别名口径同 ``upsert_event``。
    """
    jsc.validate_event(event)
    uid = str(event["uid"])
    existing = index.get(uid)
    if existing is not None:
        if existing is not event:
            existing.clear()
            existing.update(event)
    else:
        envelope.setdefault("events", []).append(event)
        index[uid] = event
    aliases = envelope.setdefault("aliases", {})
    for alias in _event_aliases(event):
        aliases[alias] = uid


def is_migrated(workspace: Path) -> bool:
    """已迁移：归档 manifest 在位，且统一库（或旧 JSON 镜像）里有 JSC 账本。"""
    if not manifest_path(workspace).exists():
        return False
    return state_db.jsc_store_exists(workspace) or store_path(workspace).exists()


def load_catalog(workspace: Path, *, strict: bool = False) -> list[dict[str, Any]]:
    """目录事件统一读入口：已迁移读 JSC 账本（还原旧字典形状），未迁移回退旧目录。

    迁移后不再读 ``state/events.json`` 与 ``calendar/*.ics`` 旧真相文件。
    """
    if is_migrated(workspace):
        env = load_store(workspace, strict=strict)
        return [jsc_to_legacy(ev) for ev in all_events(env)]
    import rtc_events as events
    import rtc_ics as ics

    if ics.calendar_dir(workspace).exists():
        return ics.load_all_events(workspace)
    return events.all_events(events.load_events(workspace))


# --------------------------------------------------------------------------- #
# 旧事件字典 ↔ JSCalendar 对象 边界桥接
# --------------------------------------------------------------------------- #


def _ext(event: dict[str, Any], key: str) -> Any:
    return event.get(f"x-rtc:{key}")


def _aware_wall_to_iso(wall: str, time_zone: str) -> str:
    """JSC 墙钟 + IANA 时区 → 旧账本口径的带偏移 ISO 时刻。"""
    from zoneinfo import ZoneInfo

    zone = ZoneInfo(time_zone)
    dt = datetime.fromisoformat(wall).replace(tzinfo=zone)
    return dt.isoformat()


def _instant_to_wall_iso(value: str, time_zone: str) -> str:
    """带偏移的旧瞬时 → 目标时区的朴素墙钟字符串（供 to_jscalendar 落墙钟 + 时区）。

    `.ics` 来源的事件 start/end 是 UTC 瞬时；直接带偏移传给对象层会和时区名
    撞偏移。先归一到目标时区墙钟，再交给对象层按时区解析，避免「偏移 vs 时区」
    误判。
    """
    from zoneinfo import ZoneInfo

    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return value
    zone = ZoneInfo(time_zone)
    return dt.astimezone(zone).replace(tzinfo=None).isoformat()


def _legacy_status_to_jsc(status: str | None) -> str:
    return _LEGACY_STATUS_TO_JSC.get(str(status or ""), "confirmed")


def legacy_to_jsc(legacy: dict[str, Any], *, time_zone: str) -> dict[str, Any]:
    """把旧 Event 字典（``rtc_events`` 影子账本形状）投影成 JSCalendar 对象。

    只搬运本来就有语义的字段；执行态旧枚举整体保留进 ``x-rtc:status``，不丢。
    缺字段不补第二份真相。
    """
    uid = str(legacy["uid"])
    start = str(legacy["start"])
    end = legacy.get("end")
    title = legacy.get("title") or legacy.get("summary")

    # `.ics` 来源是 UTC 瞬时；先归一到时刻表时区墙钟，再交给对象层。
    start_wall = _instant_to_wall_iso(start, time_zone)

    extensions: dict[str, Any] = {}
    for ext_key, legacy_key in (
        ("owner", "owner"),
        ("deadline", "deadline"),
        ("reminderPolicy", "reminderPolicy"),
        ("aliases", "aliases"),
        ("categories", "categories"),
        ("kind", "kind"),
        ("rrule", "rrule"),
        ("expectFires", "expectFires"),
        ("unknown", "unknown"),
        ("rev", "rev"),
        ("source", "source"),
        ("summary", "summary"),
        ("createdAt", "createdAt"),
        ("updatedAt", "updatedAt"),
        ("dtstamp", "dtstamp"),
        ("crossYear", "crossYear"),
        ("tzid", "tzid"),
    ):
        value = legacy.get(legacy_key)
        if value is not None:
            extensions[f"x-rtc:{ext_key}"] = value

    # 旧状态枚举原样留痕；JSC 状态按映射落标准枚举。
    extensions["x-rtc:status"] = legacy.get("status") or "scheduled"
    status_jsc = _legacy_status_to_jsc(legacy.get("status"))

    # end 与 start 同刻视为零时长，不传 end，避免「end 必须晚于 start」误判。
    end_arg: str | None = None
    if end and str(end) != start:
        end_arg = _instant_to_wall_iso(str(end), time_zone)

    event: dict[str, Any] = cast(
        "dict[str, Any]",
        jsc.to_jscalendar(
            uid=uid,
            start=start_wall,
            time_zone=time_zone,
            end=end_arg,
            title=str(title) if title else None,
            extensions=extensions,
        ),
    )
    event["status"] = status_jsc

    # 周期规则：旧 RRULE 字符串能解析就落成 recurrenceRules，原文仍留 x-rtc:rrule。
    rrule_text = legacy.get("rrule")
    if isinstance(rrule_text, str) and rrule_text.strip():
        rule = _rrule_string_to_rule(rrule_text)
        if rule:
            event["recurrenceRules"] = [rule]

    description = legacy.get("description")
    if description:
        event["description"] = str(description)
    return event


def _rrule_string_to_rule(rrule_text: str) -> dict[str, Any] | None:
    """复用 ``rtc_rrule`` 解析，落成 RFC 8984 recurrenceRule 对象（保留 BYDAY 序号）。

    含 WKST 等无法无损表达的规则显式拒绝，绝不降级为更宽的规则。
    """
    import rtc_rrule as rrule

    try:
        parsed = rrule.parse_rrule(rrule_text)
    except (ValueError, AttributeError):
        return None
    if parsed.wkst != 0:
        raise ValueError("RRULE 含 WKST：无法无损表达成 JSCalendar recurrenceRule，拒绝降级放宽")
    freq_map = {
        "YEARLY": "yearly",
        "MONTHLY": "monthly",
        "WEEKLY": "weekly",
        "DAILY": "daily",
        "HOURLY": "hourly",
        "MINUTELY": "minutely",
        "SECONDLY": "secondly",
    }
    rule: dict[str, Any] = {"frequency": freq_map.get(parsed.freq, "daily")}
    if parsed.interval != 1:
        rule["interval"] = parsed.interval
    if parsed.count is not None:
        rule["count"] = parsed.count
    if parsed.until is not None:
        rule["until"] = parsed.until.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if parsed.byday:
        rule["byDay"] = [
            f"{spec.ordinal}{('MO', 'TU', 'WE', 'TH', 'FR', 'SA', 'SU')[spec.weekday]}"
            if spec.ordinal is not None
            else ("MO", "TU", "WE", "TH", "FR", "SA", "SU")[spec.weekday]
            for spec in parsed.byday
        ]
    if parsed.bymonthday:
        rule["byMonthDay"] = list(parsed.bymonthday)
    if parsed.bymonth:
        rule["byMonth"] = list(parsed.bymonth)
    return rule


def _native_rrule(event: dict[str, Any]) -> str | None:
    """只还原旧引擎能无损表达的单条规则，不能丢掉限制条件后扩大提醒范围。"""
    rules = event.get("recurrenceRules")
    if not isinstance(rules, list) or len(rules) != 1 or not isinstance(rules[0], dict):
        return None
    if event.get("recurrenceOverrides") or event.get("excludedRecurrenceRules"):
        return None

    import rtc_jscalendar_ics as bridge

    rule = rules[0]
    try:
        text = bridge._rule_to_rrule(rule)
        restored = bridge._rrule_to_rule(text)
    except (ValueError, OverflowError):
        return None
    return text if {"interval": 1, **restored} == {"interval": 1, **rule} else None


#: JSC 对象内容指纹 → 不可变旧字典投影键的有界缓存。读路径投影过的对象，写路径
#: 重新加载后仍可按内容命中，O(1) 判定「未变更」并跳过，无需重建全库 baseline。
_PROJECTION_KEY_CACHE_MAX = 2048
_PROJECTION_KEY_CACHE: OrderedDict[Any, str] = OrderedDict()


def _freeze(value: Any) -> Any:
    """把嵌套 dict/list 归一成不可变元组，用作内容指纹（杜绝可变引用串味）。"""
    if isinstance(value, dict):
        return tuple(sorted((k, _freeze(v)) for k, v in value.items()))
    if isinstance(value, list):
        return tuple(_freeze(v) for v in value)
    return value


def _legacy_key_text(legacy: dict[str, Any]) -> str:
    """旧字典投影的不可变可比较键；字段覆盖 ``_legacy_projection`` 与 ``_patch_jsc_event``。"""
    import json

    return json.dumps(
        (
            legacy.get("uid"),
            legacy.get("kind"),
            legacy.get("start"),
            legacy.get("end"),
            legacy.get("rrule"),
            legacy.get("owner"),
            legacy.get("deadline"),
            legacy.get("status"),
            legacy.get("reminderPolicy"),
            legacy.get("aliases"),
            legacy.get("summary"),
            legacy.get("expectFires"),
            legacy.get("categories"),
            legacy.get("tzid"),
            legacy.get("dtstamp"),
            legacy.get("unknown"),
            legacy.get("rev"),
            legacy.get("crossYear"),
            legacy.get("createdAt"),
            legacy.get("updatedAt"),
            legacy.get("title"),
            legacy.get("description"),
            legacy.get("source"),
        ),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _cache_projection_key(fingerprint: Any, legacy: dict[str, Any]) -> None:
    _PROJECTION_KEY_CACHE[fingerprint] = _legacy_key_text(legacy)
    _PROJECTION_KEY_CACHE.move_to_end(fingerprint)
    if len(_PROJECTION_KEY_CACHE) > _PROJECTION_KEY_CACHE_MAX:
        _PROJECTION_KEY_CACHE.popitem(last=False)


def legacy_projection_key(event: dict[str, Any]) -> str:
    """JSC 对象的旧字典投影键；命中缓存时不调用 ``jsc_to_legacy``。

    缓存未命中时才走唯一投影实现 ``_legacy_projection``，语义与 ``jsc_to_legacy`` 同源。
    """
    fingerprint = _freeze(event)
    hit = _PROJECTION_KEY_CACHE.get(fingerprint)
    if hit is not None:
        _PROJECTION_KEY_CACHE.move_to_end(fingerprint)
        return hit
    legacy = _legacy_projection(event)
    _cache_projection_key(fingerprint, legacy)
    return _PROJECTION_KEY_CACHE[fingerprint]


def legacy_dict_key(legacy: dict[str, Any]) -> str:
    """旧字典的同序可比较键；缺失字段与 ``None`` 归一，口径同 ``legacy_projection_key``。"""
    return _legacy_key_text(legacy)


def jsc_to_legacy(event: dict[str, Any]) -> dict[str, Any]:
    """把 JSC 对象还原成旧 Event 字典形状（兼容既有读取 / 导出路径）。"""
    legacy = _legacy_projection(event)
    # 只缓存不可变投影键，绝不共享可变字典给调用方；写路径据此跳过未变更对象。
    _cache_projection_key(_freeze(event), legacy)
    return legacy


def _legacy_projection(event: dict[str, Any]) -> dict[str, Any]:
    """``jsc_to_legacy`` 的实现体：旧字典投影的唯一真相。"""
    time_zone = str(event.get("timeZone") or "Etc/UTC")
    wall = event["start"]
    start_iso = _aware_wall_to_iso(wall, time_zone)

    duration = event.get("duration") or "PT0S"
    end_iso = start_iso
    if duration != "PT0S":
        span = _duration_to_timedelta(duration)
        try:
            end_dt = datetime.fromisoformat(start_iso) + span
        except OverflowError:
            # 合法但未溢出 timedelta 的超长时长仍可能把终点推过 9999 年；降级为零时长，
            # 不能让单条目录事件拖垮 load_catalog / jsc_to_legacy。
            end_dt = datetime.fromisoformat(start_iso)
        end_iso = end_dt.isoformat()

    rrule = _ext(event, "rrule") or _native_rrule(event)
    legacy: dict[str, Any] = {
        "uid": event["uid"],
        "kind": _ext(event, "kind") or ("recurring" if rrule else "once"),
        "start": start_iso,
        "end": end_iso,
        "rrule": rrule,
        "owner": _ext(event, "owner") or "self",
        "deadline": _ext(event, "deadline"),
        "status": _ext(event, "status")
        or ("cancelled" if event.get("status") == "cancelled" else "scheduled"),
        "reminderPolicy": _ext(event, "reminderPolicy")
        or {"preRemind": None, "ddlLadder": None, "snooze": None},
        "aliases": _ext(event, "aliases") or [],
        "summary": _ext(event, "summary"),
        "categories": _ext(event, "categories"),
        "tzid": _ext(event, "tzid") or time_zone,
        "dtstamp": _ext(event, "dtstamp"),
        "unknown": _ext(event, "unknown"),
        "rev": _ext(event, "rev") or 0,
        "crossYear": _ext(event, "crossYear"),
        "createdAt": _ext(event, "createdAt") or start_iso,
        "updatedAt": _ext(event, "updatedAt") or start_iso,
    }
    title = event.get("title")
    if title:
        legacy["title"] = title
    description = event.get("description")
    if description:
        legacy["description"] = description
    source = _ext(event, "source")
    if source:
        legacy["source"] = source
    return legacy


def _unit(part: str, unit: str) -> int:
    import re

    match = re.search(rf"(\d+){re.escape(unit)}", part)
    return int(match.group(1)) if match else 0


@lru_cache(maxsize=512)
def _duration_to_timedelta(duration: str) -> timedelta:
    """名义时长口径：年按 365 天、月按 30 天，与 ICS 桥接 ``_parse_duration`` 一致。"""
    if not jsc._valid_duration(duration):
        return timedelta(0)
    body = duration.lstrip("-")
    date_part, _, time_part = body.partition("T")
    try:
        return timedelta(
            days=(
                _unit(date_part, "W") * 7
                + _unit(date_part, "Y") * 365
                + _unit(date_part, "M") * 30
                + _unit(date_part, "D")
            ),
            hours=_unit(time_part, "H"),
            minutes=_unit(time_part, "M"),
            seconds=_unit(time_part, "S"),
        )
    except (OverflowError, ValueError):
        # 超大天数 / 超长数字串无法表达为 timedelta，按零时长降级，不抛未捕获异常（#356）。
        return timedelta(0)
