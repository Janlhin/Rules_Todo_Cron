#!/usr/bin/env python3
"""rtc_events.py — L2 行程本事件模型：存储、旧窗口投影、双向别名表（P1）。

定位：本模块是事件字典形状与既有读写路径的适配层。**#182 P4 起**，已迁移
工作区的事件定义真相是 JSCalendar 对象账本（见 ``rtc_jscalendar_store.py``；
2026-12-21 并库后统一收 ``state/rtc.db``，``state/jscalendar.json`` 为兼容镜像，
见 ``rtc_db.py`` 与 ``docs/state-rtc-db.md``）；本模块在迁移后把读写委派到该账本，
旧 ``state/events.json`` 影子文件归档到 ``state/legacy/``，不再读、不再双写。
执行态账本同样统一收 ``state/rtc.db``（``state/alarms.json`` 为兼容镜像）。

边界：

- 纯标准库；**不被** ``plan`` / ``due`` / ``ack`` 热路径 import（有静态断言测试守住）。
- 不修改旧 ``routines.json`` / ``alarms.json``；派生永不反写真相
  （``docs/architecture.md`` §5 规则 1）。
- RRULE 只生成标准字符串，不做实例展开（展开属 P3）。
- 事件级时区、提醒策略、投递渠道沿用既有各自字段，本模块不重复建模。
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from collections import OrderedDict
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import rtc_clock

UID_DOMAIN = "rtc-kit"
DEFAULT_OWNER = "self"
DEFAULT_OFFSET = "+08:00"
EVENTS_RELATIVE = Path("state") / "events.json"

__all__ = [
    "UID_DOMAIN",
    "DEFAULT_OWNER",
    "DEFAULT_OFFSET",
    "EVENTS_RELATIVE",
    "events_path",
    "new_uid",
    "compose_local_iso",
    "resolve_tz",
    "recurrence_start",
    "rrule_for_window",
    "map_window",
    "empty_envelope",
    "load_events",
    "save_events",
    "all_events",
    "find_uid",
    "get_event",
    "upsert_event",
]

# 旧账本 state 枚举 → 事件 status 枚举（口径见 ADR D-013 五维映射表）。
# skipped 是生成期派生状态，不进目标枚举，回退 scheduled。
_LEDGER_STATUS: dict[str, str] = {
    "pending": "scheduled",
    "ringing": "ringing",
    "acked": "done",
    "delivered": "done",
    "cancelled": "cancelled",
    "missed": "missed",
    # 零触发（整窗没响）在事件投影里同样是「该响没响」，落到 missed 口径（#180）。
    "never_fired": "missed",
    "skipped": "scheduled",
}

# 窗口 dateTypes（字符串枚举）→ RRULE BYDAY。holiday 走外挂日期类型表，不进 RRULE。
_DATE_TYPE_DAYS: dict[str, list[str]] = {
    "workday": ["MO", "TU", "WE", "TH", "FR"],
    "weekend": ["SA", "SU"],
}

_ALL_WEEK = {"MO", "TU", "WE", "TH", "FR", "SA", "SU"}


def events_path(workspace: Path) -> Path:
    """影子账本路径：``<workspace>/state/events.json``。"""
    return workspace / EVENTS_RELATIVE


def new_uid() -> str:
    """生成 RFC 5545 §3.8.4.7 风格稳定 UID：UUIDv4 + ``@rtc-kit`` 后缀。"""
    return f"{uuid.uuid4()}@{UID_DOMAIN}"


def _parse_offset(offset: str) -> timezone:
    """把 ``+HH:MM`` 固定偏移解析成 timezone；非法值回退 ``+08:00``。"""
    text = (offset or DEFAULT_OFFSET).strip() or DEFAULT_OFFSET
    try:
        sign = 1 if text[0] == "+" else -1
        hh, mm = int(text[1:3]), int(text[4:6])
        return timezone(sign * timedelta(hours=hh, minutes=mm))
    except (ValueError, IndexError):
        return timezone(timedelta(hours=8))


def compose_local_iso(day: str, hhmm: str, offset: str = DEFAULT_OFFSET) -> str:
    """把 ``YYYY-MM-DD`` + ``HH:MM`` 拼成带固定偏移的 ISO 8601 时刻。

    模板级投影拿不到账本实例时刻时用；账本实例自带的 ISO 时刻原样保留，不走这里。
    """
    d = date.fromisoformat(day)
    t = time.fromisoformat(hhmm)
    return datetime.combine(d, t, tzinfo=_parse_offset(offset)).isoformat()


def _load_zone(tzid: str | None) -> ZoneInfo | None:
    if not tzid:
        return None
    try:
        return ZoneInfo(tzid)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def recurrence_start(start: datetime, tzid: str | None) -> datetime:
    """按事件时区展开，保留首个瞬时；旧账本缺少时区时继续沿用原偏移。"""
    zone = _load_zone(tzid)
    return start.astimezone(zone) if zone else start


def resolve_tz(routine: dict[str, Any] | None) -> tzinfo:
    """按时刻表解析运行时区：优先 IANA 名，回退固定偏移，最后 ``+08:00``。

    与 ``rtc_core.resolve_tz`` 保持同一口径，但这里不产生 NOTICES，方便
    迁移 / ICS 投影在只读路径上复用。
    """
    data = routine if isinstance(routine, dict) else {}
    zone = _load_zone(str(data.get("timezone") or "").strip() or None)
    if zone is not None:
        return zone
    return _parse_offset(str(data.get("tzOffset") or DEFAULT_OFFSET))


def _compose_template_iso(
    day: str, hhmm: str, offset: str, tzid: str | None = None
) -> tuple[str, str | None]:
    """模板投影时刻：配置了可加载 IANA 时区时按其当日偏移计算，否则退回固定偏移。"""
    zi = _load_zone(tzid)
    if zi is not None:
        d = date.fromisoformat(day)
        t = time.fromisoformat(hhmm)
        return datetime.combine(d, t, tzinfo=zi).isoformat(), tzid
    return compose_local_iso(day, hhmm, offset), None


def _until_date_time(until: str, offset: str, tzid: str | None = None) -> str:
    """``validUntil``（``YYYY-MM-DD``）→ 当日 23:59:59 带偏移的 RRULE UNTIL 时刻。

    P3 展开器只认 date-time；date-only ``UNTIL=YYYYMMDD`` 会被兜成当天 00:00:00，
    截止日当天的晚间实例会被误判过期。取当日收尾时刻，保证截止日当天实例仍落在
    窗口内、次日实例起不再排。日期解析失败时退回旧的 date-only 形态，不抛栈。
    """
    try:
        d = date.fromisoformat(until)
    except ValueError:
        return until.replace("-", "")
    zi = _load_zone(tzid)
    tz = zi if zi is not None else _parse_offset(offset)
    dt = datetime.combine(d, time(23, 59, 59), tzinfo=tz)
    return dt.strftime("%Y%m%dT%H%M%S%z")


def rrule_for_window(
    w: dict[str, Any], *, tz_offset: str = DEFAULT_OFFSET, tzid: str | None = None
) -> str | None:
    """旧窗口 → RFC 5545 RRULE 字符串；一次性窗口返回 ``None``。

    覆盖旧模型能表达的 DAILY / WEEKLY + BYDAY / MONTHLY + BYMONTHDAY（``byMonthDay``）；
    YEARLY / INTERVAL / BYSETPOS 等由后续 phase 接入。``validUntil`` 收敛为 ``UNTIL``，
    且按事件时区产出 date-time（当日 23:59:59 + 偏移），不用 date-only。
    """
    if w.get("oneOff"):
        return None

    byday: list[str] = []
    for dt in w.get("dateTypes") or []:
        byday.extend(_DATE_TYPE_DAYS.get(str(dt), []))
    seen: list[str] = []
    for day_code in byday:
        if day_code not in seen:
            seen.append(day_code)
    month_days = sorted({int(d) for d in (w.get("byMonthDay") or [])})

    parts: list[str]
    if month_days:
        # 每月固定日（#185）：FREQ=MONTHLY;BYMONTHDAY=n[,m...]。
        # dateTypes 仍生效时按 RFC 5545 叠加 BYDAY 过滤（两个 BYxxx 是交集语义）。
        parts = ["FREQ=MONTHLY", f"BYMONTHDAY={','.join(str(d) for d in month_days)}"]
        if seen and set(seen) < _ALL_WEEK:
            parts.append(f"BYDAY={','.join(seen)}")
    elif not seen or set(seen) >= _ALL_WEEK:
        parts = ["FREQ=DAILY"]
    else:
        parts = ["FREQ=WEEKLY", f"BYDAY={','.join(seen)}"]

    until = w.get("validUntil")
    if until:
        parts.append(f"UNTIL={_until_date_time(str(until), tz_offset, tzid)}")
    return ";".join(parts)


def _kind(w: dict[str, Any], ledger: dict[str, Any] | None) -> str:
    if w.get("oneOff"):
        return "once"
    ledger_type = str((ledger or {}).get("type") or "")
    if ledger_type in ("oneoff", "appointment"):
        return "once"
    return "recurring"


def _status(w: dict[str, Any], ledger: dict[str, Any] | None) -> str:
    if ledger and ledger.get("state"):
        return _LEDGER_STATUS.get(str(ledger["state"]), "scheduled")
    if w.get("canceled") or w.get("disabled"):
        return "cancelled"
    return "scheduled"


def _aliases(w: dict[str, Any], ledger: dict[str, Any] | None) -> list[str]:
    out: list[str] = []
    for cand in (w.get("id"), (ledger or {}).get("ocid"), (ledger or {}).get("id")):
        if cand and str(cand) not in out:
            out.append(str(cand))
    return out


def map_window(
    w: dict[str, Any],
    ledger: dict[str, Any] | None = None,
    *,
    as_of: date,
    tz_offset: str = DEFAULT_OFFSET,
    tzid: str | None = None,
    ledger_date: str | None = None,
    existing_uid: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """把一条旧 routine 窗口（可叠加当天账本实例）投影成 Event 字典。

    - ``as_of``：模板级投影缺 ``validFrom`` 时取的参考日期（幂等由调用方保证：
      已存在的别名命中旧 uid，不重新生成）。
    - ``ledger``：当天账本里同 id 的实例；缺省时按模板投影。
    - ``existing_uid``：别名表命中的旧 uid；不传则新生成一个。
    """
    stamp = (now or rtc_clock.now().astimezone()).isoformat()
    kind = _kind(w, ledger)
    event_tzid: str | None = None

    if ledger and ledger.get("start"):
        start = str(ledger["start"])
        end = str(ledger.get("end") or ledger["start"])
    else:
        day = str(w.get("validFrom") or as_of.isoformat())
        start_hhmm = str(w.get("start") or "09:00")
        end_hhmm = str(w.get("end") or start_hhmm)
        start, event_tzid = _compose_template_iso(day, start_hhmm, tz_offset, tzid)
        end_day = day
        # validUntil 是循环寿命，不是每次 occurrence 的结束日；跨夜才顺延一天。
        if end_hhmm < start_hhmm:
            end_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
        end, _ = _compose_template_iso(end_day, end_hhmm, tz_offset, tzid)

    deadline = w.get("dueDate") or (ledger or {}).get("dueDate") or None

    event: dict[str, Any] = {
        "uid": existing_uid or new_uid(),
        "kind": kind,
        "start": start,
        "end": end,
        "rrule": None if kind == "once" else rrule_for_window(w, tz_offset=tz_offset, tzid=tzid),
        "owner": DEFAULT_OWNER,
        "deadline": str(deadline) if deadline else None,
        "status": _status(w, ledger),
        "reminderPolicy": {"preRemind": None, "ddlLadder": None, "snooze": None},
        "aliases": _aliases(w, ledger),
        "summary": str(w.get("label") or w.get("id") or "") or None,
        "categories": None,
        "tzid": event_tzid,
        "dtstamp": stamp,
        "unknown": None,
        "rev": 0,
        "crossYear": None,
        "createdAt": stamp,
        "updatedAt": stamp,
        "source": {"routineId": str(w.get("id") or ""), "ledgerDate": ledger_date},
    }
    return event


def empty_envelope(now: datetime | None = None) -> dict[str, Any]:
    """空影子账本信封；``events`` 与 ``aliases`` 双向索引就位。"""
    return {
        "version": 1,
        "generatedAt": (now or rtc_clock.now().astimezone()).isoformat(),
        "events": [],
        "aliases": {},
    }


def _routine_timezone(workspace: Path) -> str:
    raw_path = workspace / Path("rules") / "routines.json"
    try:
        data = json.loads(raw_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        data = None
    if isinstance(data, dict) and str(data.get("timezone") or "").strip():
        return str(data["timezone"]).strip()
    return "Asia/Shanghai"


#: 严格读 → 写回的账本交接缓存（#432）：``load_events(strict=True)`` 已经过
#: ``load_store(strict=True)`` 全库校验与旧字典投影，``save_events`` 在库/镜像
#: 指纹未变时复用该结果，避免同一调用链重复读库、重复校验与重复建投影键。
_LOADED_SNAPSHOT_MAX = 4
_LOADED_SNAPSHOTS: OrderedDict[
    int, tuple[dict[str, Any], tuple[tuple[int, int], ...], dict[str, Any], dict[str, str]]
] = OrderedDict()


def _store_sig(workspace: Path) -> tuple[tuple[int, int], ...]:
    """统一库与 JSON 镜像的轻量指纹（大小 + mtime_ns），变了就回退严格重读。"""
    import rtc_db as state_db
    import rtc_jscalendar_store as store

    sig: list[tuple[int, int]] = []
    for path in (state_db.db_path(workspace), store.store_path(workspace)):
        try:
            st = path.stat()
            sig.append((st.st_size, st.st_mtime_ns))
        except OSError:
            sig.append((-1, -1))
    return tuple(sig)


def load_events(workspace: Path, *, strict: bool = False) -> dict[str, Any]:
    """读影子账本；文件缺失 / 损坏 / 形状不对时返回空信封，绝不抛栈给调用方。

    已迁移（#182 P4）工作区改读 JSCalendar 对象账本，旧影子文件归档后不再回读。
    ``strict=True`` 供写路径使用：文件存在但读不懂 / 形状不对时抛 ``ValueError``，
    防止把损坏账本当空信封落盘覆盖。
    """
    import rtc_jscalendar_store as store

    if store.is_migrated(workspace):
        jsc_env = store.load_store(workspace, strict=strict)
        env = empty_envelope()
        env["events"] = [store.jsc_to_legacy(ev) for ev in store.all_events(jsc_env)]
        for ev in env["events"]:
            for alias in ev.get("aliases") or []:
                env["aliases"][str(alias)] = str(ev["uid"])
        if strict:
            keys = {str(ev["uid"]): store.legacy_dict_key(ev) for ev in env["events"]}
            _LOADED_SNAPSHOTS[id(env)] = (env, _store_sig(workspace), jsc_env, keys)
            _LOADED_SNAPSHOTS.move_to_end(id(env))
            while len(_LOADED_SNAPSHOTS) > _LOADED_SNAPSHOT_MAX:
                _LOADED_SNAPSHOTS.popitem(last=False)
        return env

    path = events_path(workspace)
    if not path.exists():
        return empty_envelope()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as e:
        if strict:
            raise ValueError(f"事件账本 {path.name} 读取失败：{e}") from e
        return empty_envelope()
    if not isinstance(raw, dict):
        if strict:
            raise ValueError(f"事件账本 {path.name} 顶层不是对象")
        return empty_envelope()
    if not isinstance(raw.get("events", []), list) or not isinstance(raw.get("aliases", {}), dict):
        if strict:
            raise ValueError(f"事件账本 {path.name} 的 events/aliases 形状不对")
        return empty_envelope()
    raw.setdefault("version", 1)
    raw.setdefault("events", [])
    raw.setdefault("aliases", {})
    return raw


def all_events(envelope: dict[str, Any]) -> list[dict[str, Any]]:
    return list(envelope.get("events") or [])


def find_uid(envelope: dict[str, Any], alias: str) -> str | None:
    hit = (envelope.get("aliases") or {}).get(alias)
    return str(hit) if hit else None


def get_event(envelope: dict[str, Any], uid: str) -> dict[str, Any] | None:
    for ev in all_events(envelope):
        if ev.get("uid") == uid:
            return ev
    return None


def upsert_event(envelope: dict[str, Any], event: dict[str, Any]) -> None:
    """按 uid 落一条事件，并刷新旧 id → uid 正向别名索引。

    同一 uid 再次写入视为一次修订：``rev`` 在旧值上 +1；新事件 ``rev`` 缺省 0。
    """
    events = envelope.setdefault("events", [])
    uid = str(event["uid"])
    for i, existing in enumerate(events):
        if existing.get("uid") == uid:
            event["rev"] = int(existing.get("rev") or 0) + 1
            events[i] = event
            break
    else:
        event.setdefault("rev", 0)
        events.append(event)
    aliases = envelope.setdefault("aliases", {})
    for alias in event.get("aliases") or []:
        aliases[str(alias)] = uid


#: 旧事件字典中可以经 ``x-rtc:*`` 无损回写的字段（不含 start/end/status/rrule/title/description）。
_LEGACY_EXT_KEYS: tuple[str, ...] = (
    "kind",
    "owner",
    "deadline",
    "reminderPolicy",
    "aliases",
    "categories",
    "expectFires",
    "unknown",
    "rev",
    "source",
    "summary",
    "createdAt",
    "updatedAt",
    "dtstamp",
    "crossYear",
    "tzid",
)


def _patch_jsc_event(orig: dict[str, Any], base: dict[str, Any], old: dict[str, Any]) -> dict[str, Any]:
    """#373：仅按旧字典差异修补目标 JSC 对象，不重建全库、不丢标准字段与时区。

    ``orig`` 是账本里的 JSC 对象，``base`` 是它投影出的旧字典基线，``old`` 是调用方
    修改后的旧字典。未变动的标准字段（``privacy`` / ``alerts`` / ``alertOverrides`` /
    ``recurrenceOverrides`` / ``excludedRecurrenceRules`` / 原始 ``duration`` / ``timeZone``）
    原样保留；只有 start/end 真变了才重算名义 duration。
    """
    import rtc_jscalendar as jsc
    import rtc_jscalendar_store as store

    patched = dict(orig)
    time_zone = str(orig.get("timeZone") or "Etc/UTC")
    utc_form = str(orig["start"]).endswith("Z")

    if old.get("start") != base.get("start") or old.get("end") != base.get("end"):
        start_wall = store._instant_to_wall_iso(str(old["start"]), time_zone)
        end_wall = store._instant_to_wall_iso(str(old.get("end") or old["start"]), time_zone)
        start_dt = datetime.fromisoformat(start_wall)
        end_dt = datetime.fromisoformat(end_wall)
        if end_dt <= start_dt:
            raise ValueError("end 必须晚于 start")
        patched["start"] = f"{start_wall}Z" if utc_form else start_wall
        patched["duration"] = jsc._format_duration(end_dt - start_dt)

    if old.get("title") != base.get("title") or old.get("summary") != base.get("summary"):
        title = old.get("title") or old.get("summary")
        if title:
            patched["title"] = str(title)
        else:
            patched.pop("title", None)
    if old.get("description") != base.get("description"):
        if old.get("description"):
            patched["description"] = str(old["description"])
        else:
            patched.pop("description", None)

    if old.get("status") != base.get("status"):
        patched["status"] = store._legacy_status_to_jsc(old.get("status"))
        patched["x-rtc:status"] = old.get("status") or "scheduled"

    if old.get("rrule") != base.get("rrule"):
        rrule_text = old.get("rrule")
        if rrule_text:
            patched["x-rtc:rrule"] = rrule_text
            if not (patched.get("recurrenceOverrides") or patched.get("excludedRecurrenceRules")):
                rule = store._rrule_string_to_rule(str(rrule_text))
                patched["recurrenceRules"] = [rule] if rule is not None else []
        else:
            patched.pop("x-rtc:rrule", None)
            patched.pop("recurrenceRules", None)

    for key in _LEGACY_EXT_KEYS:
        if old.get(key) != base.get(key):
            ext_key = f"x-rtc:{key}"
            value = old.get(key)
            if value is None:
                patched.pop(ext_key, None)
            else:
                patched[ext_key] = value

    jsc.validate_event(patched)
    return patched


def save_events(workspace: Path, envelope: dict[str, Any]) -> None:
    """原子落盘影子账本：临时文件 + fsync + ``os.replace``。只碰自己的影子文件。

    已迁移（#182 P4）工作区把事件定义落进 JSCalendar 对象账本；旧影子文件不再双写。
    #373：读原账本后只修补 / 新增目标对象，不做 ``jsc_to_legacy`` → ``legacy_to_jsc``
    全库往返，避免静默清空 JSCalendar 标准字段、吞掉 ``P1M`` 时长并重写时区。
    """
    import rtc_jscalendar_store as store

    if store.is_migrated(workspace):
        # 命中严格读交接缓存且库/镜像未变：复用已校验账本与投影键（#432）。
        hit = _LOADED_SNAPSHOTS.get(id(envelope))
        if hit is not None and hit[0] is envelope and hit[1] == _store_sig(workspace):
            _, _, jsc_env, known_keys = _LOADED_SNAPSHOTS.pop(id(envelope))
        else:
            jsc_env = store.load_store(workspace, strict=True)
            known_keys = None
        # 一次建 uid 索引，替代逐条 get_event / upsert_event 的线性扫描（#432）。
        by_uid = store.uid_index(jsc_env)
        dirty = known_keys is None
        for old in all_events(envelope):
            uid = str(old["uid"])
            orig = by_uid.get(uid)
            if orig is not None:
                # 未变更事件直接跳过，baseline 只在实际变更 uid 上计算（#432）。
                old_key = store.legacy_dict_key(old)
                expected = known_keys.get(uid) if known_keys is not None else None
                if old_key == (expected if expected is not None else store.legacy_projection_key(orig)):
                    continue
                base = store.jsc_to_legacy(orig)
                try:
                    patched = _patch_jsc_event(orig, base, old)
                except Exception as e:
                    raise ValueError(f"事件 {uid!r} 写回 JSCalendar 失败：{e}") from e
                store.upsert_indexed(by_uid, jsc_env, patched)
                dirty = True
            else:
                time_zone = str(old.get("tzid") or _routine_timezone(workspace))
                try:
                    created = store.legacy_to_jsc(old, time_zone=time_zone)
                except Exception as e:
                    raise ValueError(f"事件 {uid!r} 转 JSCalendar 失败：{e}") from e
                store.upsert_indexed(by_uid, jsc_env, created)
                dirty = True
        # 严格交接命中且无任何事件变更：账本与镜像已是最新，跳过空事务与镜像重写（#432）。
        if dirty:
            store.save_store(workspace, jsc_env)
        return

    envelope["generatedAt"] = rtc_clock.now().astimezone().isoformat()
    path = events_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(envelope, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".events.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
