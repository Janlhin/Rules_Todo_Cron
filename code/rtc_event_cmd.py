#!/usr/bin/env python3
"""rtc_event_cmd.py — L2 P5 事件级 CRUD 命令层。

覆盖事件一等公民的写命令：``create`` / ``edit`` / ``complete`` / ``cancel``
（含 ``--undo`` 当天撤销）。存储读写复用 P1 ``rtc_events`` 公开 API，审计复用
``rtc_audit``，执行历史复用 ``rtc_history``；本模块**不进** ``plan`` / ``due`` /
``ack`` tick 热路径（热路径守卫见 ``test_events_p1.py``）。

边界（P5，不越界到其它 phase）：

- 落事件账本：已迁移工作区的事件定义真相是 JSCalendar 对象账本（#182 P4；现统一收
  ``state/rtc.db``，``state/jscalendar.json`` 为兼容镜像），未迁移回退 ``state/events.json``
  影子视图；写后刷新派生日历索引。
  ``calendar/*.ics`` 只是按需再生成的导出出口，运行时不双写。occurrence 展开
  仍归 P3。NLU 短语经 ``--when`` 交 ``rtc_nlu`` 确定性解析（零模型、零第三方），
  解析器模块按函数内惰性 import 加载，不进 tick 链路依赖图。
- 旧 ``rules/routines.json`` / ``state/alarms.json`` 全程只读；事件命令只碰
  事件账本（JSC 对象 / 影子视图），不写 ``.ics`` 真相层。
- 并发：读账本时记内容摘要，写盘前在排他锁内复核摘要，被别人改过就抛
  ``Conflict``（退出 2），绝不静默覆盖。
- 审计 / history 失败不阻断主流程，沿用 #110 口径：只打 stderr 一行。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from copy import deepcopy
from datetime import date, datetime, timedelta, tzinfo
from functools import lru_cache
from pathlib import Path
from typing import Any

import rtc_audit as audit
import rtc_core as core
import rtc_events as events
import rtc_history as hist
import rtc_ics as ics
import rtc_ics_sync as ics_sync
import rtc_rrule

REPO = Path(__file__).resolve().parents[1]
EVENT_SCHEMA = REPO / "contract" / "event.schema.json"

# 审计动作名（与 history events.kind 同名，便于对账）。
ACTION_CREATE = "create"
ACTION_EDIT = "edit"
ACTION_COMPLETE = "complete"
ACTION_CANCEL = "cancel"
ACTION_CANCEL_UNDO = "cancel-undo"

# 撤销恢复时保持现状的身份字段：uid 改期 / 取消 / 撤销都不换。
_UNDO_KEEP_KEYS = frozenset({"uid", "aliases", "createdAt"})

# NLU 短语落账时的默认窗口宽度（分钟），沿用 rtc_once 既有 4 分钟口径；
# 精确窗口宽度与 occurrence 时刻展开归 P3 / 后续交互确认（T-015）。
_NLU_WINDOW_MINUTES = 4

# 结构化 --start/--end 的防呆警告阈值（issue #263）：超过当前时刻这么多年 → 疑似年份写错。
_FAR_FUTURE_YEARS = 10

# ICS 属性注入防护：RRULE 不能转义 ';' / ','，只能在入口做字符白名单 + 语法校验；
# UID 与 event.schema.json 的 pattern 保持一致（UUIDv4@rtc-kit）。
_RRULE_RE = re.compile(r"^[A-Za-z0-9=;,:+\- \t]+$")
_UID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}@rtc-kit$")


def _validate_rrule(raw: str | None) -> str | None:
    if raw is None or not raw.strip():
        return None
    value = raw.strip()
    if not _RRULE_RE.fullmatch(value):
        raise core.Validation("--rrule 含非法字符")
    try:
        rtc_rrule.parse_rrule(value)
    except rtc_rrule.RruleError as exc:
        raise core.Validation(f"--rrule 非法：{exc}") from exc
    return value


def _validate_uid(raw: str | None) -> str | None:
    if raw is None:
        return None
    value = raw.strip()
    if not _UID_RE.fullmatch(value):
        raise core.Validation("--uid 必须是 UUIDv4@rtc-kit")
    return value


# ---------------------------------------------------------------- 基础工具


def _load_routine_raw() -> dict[str, Any]:
    """只读时刻表取时区；坏文件 / 缺失都回退空 dict，绝不借自愈改写旧真相源。"""
    p = core.ROUTINE
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _resolve_now(args: argparse.Namespace, tz: tzinfo) -> datetime:
    return core.parse_iso(args.now, tz) if getattr(args, "now", None) else core.now_for(_load_routine_raw())


def _parse_owner(raw: str | None) -> str:
    owner = (raw or events.DEFAULT_OWNER).strip()
    if owner == events.DEFAULT_OWNER or owner.startswith("other:") and len(owner) > len("other:"):
        return owner
    raise core.Validation(f"owner 应为 self 或 other:<name>，收到 {raw!r}")


def _parse_iso_arg(raw: str, what: str, tz: tzinfo) -> datetime:
    """结构化时间入口（#263）：只收带偏移的 ISO 8601；无偏移 / 非法格式退出 3。"""
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as e:
        raise core.Validation(
            f"--{what} 应为带偏移的 ISO 8601 时刻（例：2026-12-21T17:50:00+08:00），收到 {raw!r}；"
            "自然语言时间请改用 --when 传中文短语"
        ) from e
    if dt.tzinfo is None:
        raise core.Validation(
            f"--{what} 缺少时区偏移：{raw!r}；结构化路径只收带偏移的 ISO 8601"
            "（例：2026-12-21T17:50:00+08:00），自然语言时间请改用 --when 传中文短语"
        )
    return dt


def _rfc9557_text(dt: datetime, tz: tzinfo) -> str:
    """回显用 RFC 9557 文本：本地墙钟 + 偏移 [+ IANA 名]；固定偏移没有 IANA 名时只带偏移。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    local = dt.astimezone(tz)
    name = getattr(tz, "key", None)
    return f"{local.isoformat()}[{name}]" if isinstance(name, str) and name else local.isoformat()


def _echo_times(action: str, uid: str, start: datetime, end: datetime, tz: tzinfo) -> None:
    """成功后 stdout 立即回显：uid + 完整本地时间 + 时区，供模型与用户当场核对（#263）。"""
    print(f"{action}: {uid} {_rfc9557_text(start, tz)} → {_rfc9557_text(end, tz)}")


def _guard_structured_times(
    action: str,
    start: datetime,
    end: datetime,
    *,
    now: datetime,
    tz: tzinfo,
    routine: dict[str, Any],
) -> None:
    """结构化 --start/--end 的防呆警告（stderr，醒目但不阻断；#263）。

    自然语言时间应走 ``--when``（``rtc_nlu`` 用注入的权威 now + IANA 时区确定性解析）；
    这里只提示“明显是手算 / 手写错了”的信号：已过去、偏移与工作区时区不一致、超出 10 年。
    """
    zone_name = str(routine.get("timezone") or "").strip() or getattr(tz, "key", "") or "工作区时区"
    if start < now:
        print(
            f"⚠️ {action}: --start {start.isoformat()} 早于当前时刻 {now.isoformat()}（已过去），"
            "事件不会响；请核对日期/时区，自然语言时间请改用 --when",
            file=sys.stderr,
        )
    for what, dt in (("start", start), ("end", end)):
        local = dt.astimezone(tz)
        if dt.utcoffset() != local.utcoffset():
            print(
                f"⚠️ {action}: --{what} 偏移 {core.utc_offset_text(dt)} 与工作区时区 {zone_name} "
                f"在该时刻的偏移 {core.utc_offset_text(local)} 不一致；"
                "疑似把其它时区（如 UTC）当成当地时间，请核对（自然语言时间请改用 --when）",
                file=sys.stderr,
            )
    try:
        far_limit = now.replace(year=now.year + _FAR_FUTURE_YEARS)
    except ValueError:  # 2 月 29 日加年越界，退到当月 28 日
        far_limit = now.replace(year=now.year + _FAR_FUTURE_YEARS, day=28)
    if start > far_limit:
        print(
            f"⚠️ {action}: --start {start.isoformat()} 距当前超过 {_FAR_FUTURE_YEARS} 年，"
            "疑似年份写错；请核对（自然语言时间请改用 --when）",
            file=sys.stderr,
        )


def _parse_date_arg(raw: str, what: str) -> str:
    try:
        date.fromisoformat(raw)
    except ValueError as e:
        raise core.Validation(f"--{what} 应为 YYYY-MM-DD，收到 {raw!r}") from e
    return raw


def _positive_minutes(value: int | None, what: str) -> int | None:
    if value is None:
        return None
    if value < 1:
        raise core.Validation(f"--{what} 必须是正整数分钟，收到 {value}")
    return value


def _nonnegative_ladder(values: list[int] | None) -> list[int] | None:
    if not values:
        return None
    for n in values:
        if n < 0:
            raise core.Validation(f"--ddl-ladder 必须 ≥ 0 分钟，收到 {n}")
    return sorted(set(values))


def _policy_from_args(args: argparse.Namespace) -> dict[str, Any]:
    """把 CLI 提醒参数落成 reminderPolicy 形状（与 event.schema.json 对齐）。"""
    pre = _positive_minutes(getattr(args, "pre_remind", None), "pre-remind")
    ladder = _nonnegative_ladder(getattr(args, "ddl_ladder", None))
    snooze = _positive_minutes(getattr(args, "snooze", None), "snooze")
    return {
        "preRemind": {"minutesBefore": pre} if pre else None,
        "ddlLadder": ladder,
        "snooze": {"minutes": snooze} if snooze else None,
    }


@lru_cache(maxsize=4)
def _event_validator(_stat_key: tuple[str, int, int]) -> Any:
    """按契约文件指纹缓存编译后的 validator；文件变化自动失效。"""
    import jsonschema

    schema = json.loads(EVENT_SCHEMA.read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(
        schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
    )


def _validate_envelope(envelope: dict[str, Any], *, changed_uids: set[str] | None = None) -> None:
    """过 event schema；解释器没装 jsonschema / 宿主没带契约文件时跳过。

    写命令的 ``changed_uids`` 只含本轮新增 / 修改的 uid：顶层字段与别名表仍整包校验，
    ``events`` 只校验变更项，其余事件在严格读账本时已逐条校验过（#430）。
    """
    try:
        st = EVENT_SCHEMA.stat()
    except OSError:
        return
    try:
        validator = _event_validator((str(EVENT_SCHEMA), st.st_mtime_ns, st.st_size))
    except (ImportError, OSError):
        return
    target = envelope
    if changed_uids is not None:
        target = {
            **envelope,
            "events": [ev for ev in (envelope.get("events") or []) if str(ev.get("uid")) in changed_uids],
        }
    errs = list(validator.iter_errors(target))
    if errs:
        raise core.Validation(f"事件不符合契约：{errs[0].message}")


def _resolve_event(envelope: dict[str, Any], uid: str | None, alias: str | None) -> dict[str, Any] | None:
    """按 uid 命中；否则按旧 id / 别名查反向索引。"""
    if uid:
        return events.get_event(envelope, uid)
    if alias:
        hit = events.find_uid(envelope, alias)
        return events.get_event(envelope, hit) if hit else None
    return None


def _truth_path(ws: Path) -> Path:
    """事件定义真相文件：已迁移工作区是 JSC 账本，未迁移是旧影子账本。"""
    import rtc_jscalendar_store as store

    if store.is_migrated(ws):
        return store.store_path(ws)
    return events.events_path(ws)


def _load_envelope_for_write(ws: Path) -> dict[str, Any]:
    """写命令读事件账本：损坏必须 fail-closed，绝不能拿空信封覆盖原文件。"""
    try:
        return events.load_events(ws, strict=True)
    except ValueError as e:
        raise core.Validation(f"事件账本损坏，已拒绝写入：{e}") from e


def _save_envelope(
    ws: Path, envelope: dict[str, Any], digest: str | None, *, changed_uids: set[str] | None = None
) -> None:
    """排他锁内复核摘要后原子落盘；摘要对不上抛 Conflict，不覆盖别人写入。

    ``digest is None`` 表示读取时账本还不存在；保存前若文件已被别的进程创建，
    同样必须冲突，不能把空信封覆盖到别人的首条事件上。
    """
    path = _truth_path(ws)
    with core._exclusive_file_lock(path):
        if digest is None:
            if path.exists():
                raise core.Conflict(f"{path.name} 在读取时不存在，保存前已被并发创建")
        elif not path.exists() or core.file_digest(path) != digest:
            raise core.Conflict(f"{path.name} 在读取之后被改动过")
        try:
            events.save_events(ws, envelope, changed_uids=changed_uids)
        except ValueError as e:
            raise core.Validation(f"事件账本写入失败：{e}") from e


def _sync_ics(ws: Path, envelope: dict[str, Any], *, changed_uids: set[str] | None = None) -> None:
    """事件账本落账后按变更 uid 增量刷新派生索引；失败不回滚账本，下一次写命令自愈。

    已迁移（#182 P4）工作区：JSC 账本是真相，``.ics`` 只是按需再生成的出口，
    运行时不再双写 ``.ics``；这里只增量刷新日历索引（派生缓存）。未迁移工作区沿用
    旧口径：把信封合并进 ``.ics`` 真相层再增量刷新索引。
    """
    try:
        ics_sync.sync_envelope_to_ics(ws, envelope, changed_uids=changed_uids)
    except (ics.IcsError, ics.IcsConflict, OSError) as e:
        print(f"event: 索引/ICS 同步失败（{type(e).__name__}: {e}），下次写命令自愈", file=sys.stderr)


def _audit_record(
    action: str, target: str, old: Any, new: Any, now: datetime, reason: str | None = None
) -> None:
    """审计留痕；失败不阻断主流程（#110 口径）。"""
    audit.record(
        action,
        target,
        actor=audit.ACTOR_USER,
        source=f"event:{action}",
        old=old,
        new=new,
        reason=reason,
        ts=now,
    )


def _history(kind: str, target: str, now: datetime, note: str | None = None) -> None:
    try:
        hist.log_event(kind, target, actor="user", source="event-cli", note=note, ts=now)
    except (sqlite3.Error, OSError, ValueError, TypeError) as e:
        print(f"history: 写库失败（{type(e).__name__}: {e}），本轮历史可能少一条", file=sys.stderr)


# ---------------------------------------------------------------- create


def _create_from_phrase(
    args: argparse.Namespace, now: datetime, tz: tzinfo
) -> tuple[datetime, datetime, str | None, bool]:
    """``--when`` 中文短语 → (start, end, rrule, used_default_clock)。

    映射口径（D-021 ⓪）：``event.start = parsed.dtstart.isoformat()``；``end`` 按
    默认窗口宽度派生；``rrule`` 原样存解析器产出的 RFC 5545 字符串，一次性为 None。
    不支持 / 词表外短语沿用解析器既有失败出口，退出 2，不接 LLM、不降级。
    """
    import rtc_nlu  # 惰性 import：tick 链路不依赖解析器（静态 + 运行时双重断言）

    parsed = rtc_nlu.parse_phrase(args.when, now, tz, recurring=True)
    start = parsed.dtstart if parsed.dtstart is not None else parsed.moment
    end = start + timedelta(minutes=_NLU_WINDOW_MINUTES)
    return start, end, parsed.rrule, parsed.used_default_clock


def cmd_event_create(args: argparse.Namespace) -> int:
    """新建一条事件；写 events.json，``.ics`` 接管留 P2。"""
    routine = _load_routine_raw()
    tz = core.resolve_tz(routine)
    now = _resolve_now(args, tz)

    title = (args.title or "").strip()
    if not title:
        raise core.Validation("create: --title 不能为空")

    when = getattr(args, "when", None)
    if when:
        if args.start or args.end or args.rrule:
            raise core.Validation("create: --when 与 --start / --end / --rrule 不能同时指定；二选一")
        import rtc_nlu

        try:
            start, end, rrule, used_default_clock = _create_from_phrase(args, now, tz)
        except rtc_nlu.UnsupportedExpression as exc:
            print(f"create: {exc.reason}", file=sys.stderr)
            return 2
        except rtc_nlu.NluError as exc:
            print(f"create: 短语解析失败：{exc}", file=sys.stderr)
            return 2
        rrule = _validate_rrule(rrule)
    else:
        if not args.start or not args.end:
            raise core.Validation("create: 结构化路径必须给 --start 与 --end；或用 --when 传中文短语")
        start = _parse_iso_arg(args.start, "start", tz)
        end = _parse_iso_arg(args.end, "end", tz)
        if end <= start:
            raise core.Validation("create: --end 必须晚于 --start")
        _guard_structured_times("create", start, end, now=now, tz=tz, routine=routine)
        rrule = _validate_rrule(args.rrule)
        used_default_clock = False

    owner = _parse_owner(args.owner)
    deadline = _parse_date_arg(args.deadline, "deadline") if args.deadline else None
    kind = "recurring" if rrule else "once"
    _positive_minutes(getattr(args, "pre_remind", None), "pre-remind")
    _positive_minutes(getattr(args, "snooze", None), "snooze")
    _nonnegative_ladder(getattr(args, "ddl_ladder", None))

    ws = core.WORKSPACE
    envelope = _load_envelope_for_write(ws)
    digest = core.file_digest(_truth_path(ws))

    uid = _validate_uid(args.uid) if args.uid is not None else events.new_uid()
    assert uid is not None
    if events.get_event(envelope, uid) is not None:
        # 幂等：同 uid 重复 create 不产生第二条，rev / 审计 / history 都不涨。
        print(f"create: {uid} 已存在，未重复创建", file=sys.stderr)
        return 0

    stamp = now.isoformat()
    event: dict[str, Any] = {
        "uid": uid,
        "title": title,
        "summary": title,
        "kind": kind,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "rrule": rrule,
        "owner": owner,
        "deadline": deadline,
        "status": "scheduled",
        "reminderPolicy": _policy_from_args(args),
        "aliases": [],
        "createdAt": stamp,
        "updatedAt": stamp,
    }

    # ISO 偏移只描述首个瞬时；本地周期事件还要保存时刻表的 IANA 时区。
    zone_key = getattr(tz, "key", None)
    if rrule and zone_key and start.utcoffset() == start.astimezone(tz).utcoffset():
        event["tzid"] = zone_key

    # 只浅拷外层容器：uid 已确认不存在，upsert 不会改动已有事件对象（#430）。
    candidate = {
        **envelope,
        "events": list(events.all_events(envelope)),
        "aliases": dict(envelope.get("aliases") or {}),
    }
    events.upsert_event(candidate, event)
    _validate_envelope(candidate, changed_uids={uid})

    events.upsert_event(envelope, event)
    _save_envelope(ws, envelope, digest, changed_uids={uid})
    _sync_ics(ws, envelope, changed_uids={uid})

    _history(ACTION_CREATE, uid, now, note=title)
    _audit_record(ACTION_CREATE, uid, None, {"event": event}, now, reason=title)
    _echo_times("create", uid, start, end, tz)
    if used_default_clock:
        print(
            "提示：--when 未指定时刻，已按默认 09:00 登记；如需改时刻，请在短语中写明时刻"
            "（如「下周三下午3点」），或改用 --start / --end。"
        )
    print(f"create: 已记录「{title}」（{uid}）", file=sys.stderr)
    return 0


# ----------------------------------------------------------------- edit


def _apply_policy_edit(policy: dict[str, Any], args: argparse.Namespace) -> None:
    """局部合并提醒策略：给了的参数才改；显式传空串 / 空列表表示清除。"""
    if getattr(args, "pre_remind", None) is not None:
        minutes = _positive_minutes(args.pre_remind, "pre-remind")
        policy["preRemind"] = {"minutesBefore": minutes} if minutes else None
    if getattr(args, "ddl_ladder", None) is not None:
        policy["ddlLadder"] = _nonnegative_ladder(args.ddl_ladder)
    if getattr(args, "snooze", None) is not None:
        minutes = _positive_minutes(args.snooze, "snooze")
        policy["snooze"] = {"minutes": minutes} if minutes else None


def cmd_event_edit(args: argparse.Namespace) -> int:
    """按 uid 或旧 id 局部更新；只改给了的参数，rev / 摘要冲突退出 2。"""
    routine = _load_routine_raw()
    tz = core.resolve_tz(routine)
    now = _resolve_now(args, tz)

    ws = core.WORKSPACE
    envelope = _load_envelope_for_write(ws)
    digest = core.file_digest(_truth_path(ws))

    ev = _resolve_event(envelope, args.uid, args.alias)
    if ev is None:
        print("edit: 找不到对应事件（--uid 或旧 id）", file=sys.stderr)
        return 4
    prior = deepcopy(ev)

    if args.title is not None:
        title = args.title.strip()
        if not title:
            raise core.Validation("edit: --title 不能为空")
        ev["title"] = title
    if args.owner is not None:
        ev["owner"] = _parse_owner(args.owner)
    if args.deadline is not None:
        ev["deadline"] = _parse_date_arg(args.deadline, "deadline") if args.deadline else None
    if args.rrule is not None:
        rrule = _validate_rrule(args.rrule)
        ev["rrule"] = rrule
        ev["kind"] = "recurring" if rrule else "once"

    start_dt = _parse_iso_arg(args.start, "start", tz) if args.start else None
    end_dt = _parse_iso_arg(args.end, "end", tz) if args.end else None
    if start_dt is not None:
        ev["start"] = start_dt.isoformat()
    if end_dt is not None:
        ev["end"] = end_dt.isoformat()
    if start_dt is not None or end_dt is not None:
        cur_start = datetime.fromisoformat(ev["start"])
        cur_end = datetime.fromisoformat(ev["end"])
        if cur_end <= cur_start:
            raise core.Validation("edit: --end 必须晚于 --start")
        _guard_structured_times("edit", cur_start, cur_end, now=now, tz=tz, routine=routine)

    _apply_policy_edit(
        ev.setdefault("reminderPolicy", {"preRemind": None, "ddlLadder": None, "snooze": None}), args
    )
    ev["updatedAt"] = now.isoformat()

    _validate_envelope(envelope, changed_uids={str(ev["uid"])})
    _save_envelope(ws, envelope, digest, changed_uids={str(ev["uid"])})
    _sync_ics(ws, envelope, changed_uids={str(ev["uid"])})

    _history(ACTION_EDIT, ev["uid"], now, note=ev.get("title"))
    _audit_record(ACTION_EDIT, ev["uid"], {"event": prior}, {"event": ev}, now)
    _echo_times("edit", ev["uid"], datetime.fromisoformat(ev["start"]), datetime.fromisoformat(ev["end"]), tz)
    print(f"edit: 已更新事件 {ev['uid']}", file=sys.stderr)
    return 0


# --------------------------------------------------------------- complete


def cmd_event_complete(args: argparse.Namespace) -> int:
    """把事件标 ``done``；occurrence 粒度的完成留 P3 接线。"""
    routine = _load_routine_raw()
    tz = core.resolve_tz(routine)
    now = _resolve_now(args, tz)

    ws = core.WORKSPACE
    envelope = _load_envelope_for_write(ws)
    digest = core.file_digest(_truth_path(ws))

    ev = _resolve_event(envelope, args.uid, args.alias)
    if ev is None:
        print("complete: 找不到对应事件（--uid 或旧 id）", file=sys.stderr)
        return 4
    if ev["status"] == "done":
        print(f"complete: {ev['uid']} 已经是完成状态", file=sys.stderr)
        return 0

    prior = deepcopy(ev)
    ev["status"] = "done"
    ev["updatedAt"] = now.isoformat()

    _validate_envelope(envelope, changed_uids={str(ev["uid"])})
    _save_envelope(ws, envelope, digest, changed_uids={str(ev["uid"])})
    _sync_ics(ws, envelope, changed_uids={str(ev["uid"])})

    _history(ACTION_COMPLETE, ev["uid"], now, note=ev.get("title"))
    _audit_record(ACTION_COMPLETE, ev["uid"], {"event": prior}, {"event": ev}, now)
    print(f"complete: 已完成事件 {ev['uid']}", file=sys.stderr)
    return 0


# ---------------------------------------------------------------- cancel


def cmd_event_cancel(args: argparse.Namespace) -> int:
    """取消事件（``--uid`` / ``--alias``）；``--undo`` 走当天撤销恢复。"""
    if getattr(args, "undo", False):
        return _cmd_event_cancel_undo(args)

    routine = _load_routine_raw()
    tz = core.resolve_tz(routine)
    now = _resolve_now(args, tz)

    ws = core.WORKSPACE
    envelope = _load_envelope_for_write(ws)
    digest = core.file_digest(_truth_path(ws))

    ev = _resolve_event(envelope, args.uid, args.alias)
    if ev is None:
        print("cancel: 找不到对应事件（--uid 或旧 id）", file=sys.stderr)
        return 4
    if ev["status"] == "cancelled":
        print(f"cancel: {ev['uid']} 已经是取消状态", file=sys.stderr)
        return 4
    if ev["status"] in {"done", "missed"}:
        print(f"cancel: {ev['uid']} 已是终态 {ev['status']}，不能再取消", file=sys.stderr)
        return 4

    prior = deepcopy(ev)
    ev["status"] = "cancelled"
    ev["updatedAt"] = now.isoformat()

    _validate_envelope(envelope, changed_uids={str(ev["uid"])})
    _save_envelope(ws, envelope, digest, changed_uids={str(ev["uid"])})
    _sync_ics(ws, envelope, changed_uids={str(ev["uid"])})

    _history(ACTION_CANCEL, ev["uid"], now, note=ev.get("title"))
    _audit_record(ACTION_CANCEL, ev["uid"], {"event": prior}, {"event": ev}, now)
    print(f"cancel: 已取消事件 {ev['uid']}", file=sys.stderr)
    return 0


def _trace_day(event: dict[str, Any], tz: tzinfo) -> str | None:
    """审计时间戳换算成运行时区日历日；坏时间戳返回 None。"""
    stamp = event.get("ts")
    if not isinstance(stamp, str):
        return None
    try:
        dt = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(tz).date().isoformat()


def _find_cancel_trace(
    events_log: list[dict[str, Any]], uid: str, today_iso: str, tz: tzinfo
) -> tuple[str, dict[str, Any] | None]:
    """找该事件最近一次事件级 cancel 痕迹，取取消前快照。

    只认 ``source="event:cancel"`` 的事件级记录；返回 ``found`` / ``expired`` /
    ``absent``。跨日痕迹不拿来复活（口径同窗口级 #113）。
    """
    expired: dict[str, Any] | None = None
    for record in reversed(events_log):
        if record.get("action") != ACTION_CANCEL or record.get("target") != uid:
            continue
        if record.get("source") != f"event:{ACTION_CANCEL}":
            continue
        old = record.get("old")
        if not isinstance(old, dict) or not isinstance(old.get("event"), dict):
            continue
        snap = old["event"]
        day = _trace_day(record, tz)
        if day == today_iso:
            return "found", snap
        if expired is None:
            expired = snap
    return ("expired", expired) if expired is not None else ("absent", None)


def _cmd_event_cancel_undo(args: argparse.Namespace) -> int:
    """撤销今天那次事件取消：按审计快照逐字段还原；跨日拒绝、无痕迹失败。"""
    routine = _load_routine_raw()
    tz = core.resolve_tz(routine)
    now = _resolve_now(args, tz)
    today = now.date().isoformat()

    ws = core.WORKSPACE
    envelope = _load_envelope_for_write(ws)
    digest = core.file_digest(_truth_path(ws))

    ev = _resolve_event(envelope, args.uid, args.alias)
    if ev is None:
        print("cancel: 找不到对应事件（--uid 或旧 id），不能撤销", file=sys.stderr)
        return 4

    try:
        records = audit.read_events()
    except (OSError, ValueError, TypeError) as e:
        print(f"cancel: 审计痕迹读不出来（{type(e).__name__}: {e}），按无痕迹处理", file=sys.stderr)
        return 4

    status, snapshot = _find_cancel_trace(records, ev["uid"], today, tz)
    if status == "absent":
        print(f"cancel: {ev['uid']} 今天没有可撤销的取消记录", file=sys.stderr)
        return 4
    if status == "expired":
        print(f"cancel: {ev['uid']} 的取消发生在昨天及更早，撤销痕迹只在当天有效", file=sys.stderr)
        return 4
    assert snapshot is not None

    if ev["status"] != "cancelled":
        print(f"cancel: {ev['uid']} 当前状态 {ev['status']}，不是取消状态，没有可撤销的取消", file=sys.stderr)
        return 4

    prior = deepcopy(ev)
    for key, value in snapshot.items():
        if key in _UNDO_KEEP_KEYS:
            continue
        ev[key] = deepcopy(value)
    ev["updatedAt"] = now.isoformat()

    _validate_envelope(envelope, changed_uids={str(ev["uid"])})
    _save_envelope(ws, envelope, digest, changed_uids={str(ev["uid"])})
    _sync_ics(ws, envelope, changed_uids={str(ev["uid"])})

    _history(ACTION_CANCEL_UNDO, ev["uid"], now, note="undo 撤销今天的取消")
    _audit_record(
        ACTION_CANCEL_UNDO,
        ev["uid"],
        {"event": prior},
        {"event": ev},
        now,
        reason="undo 撤销今天的取消",
    )
    print(f"cancel: {ev['uid']} 已撤销今天的取消，恢复到取消前状态", file=sys.stderr)
    return 0
