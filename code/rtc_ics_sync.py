#!/usr/bin/env python3
"""rtc_ics_sync.py — 写路径与 ``calendar/<YYYY>.ics`` 真相层同步（P7）。

事件命令（create / edit / complete / cancel / undo）与窗口级时刻表命令
（set-time / add-window / disable / enable / postpone / cancel）落账后，
把当前视图合并进 ``.ics``。序列化直接复用 ``rtc_ics`` 既有口径：按年分组、
跨年交叉段、sidecar 锁、临时文件 ``os.replace``、快照 CAS——不另写一套。

口径：

- 影子账本 ``state/events.json`` 是命令直接落的派生视图；``.ics`` 是源真相。
  事件双写以影子为准合并进 ``.ics``；同名 uid 保留身份（uid / 别名 / 扩展字段），
  不重生、不换 uid。
- 窗口投影按旧 id 别名命中已有 ``.ics`` 记录，沿用原 uid；时刻表里已消失的旧
  投影记录从 ``.ics`` 摘掉；CLI 手建事件（影子账本带 ``source.routineId`` 之外
  的）原样保留。
- 旧工作区（既无 ``calendar/`` 也无 ``events.json``）不主动造真相层，同步 no-op。
- 同步失败不回滚已落账的影子账本 / 时刻表：``write_events`` 走临时文件 +
  ``os.replace``，失败不留半截 ``.ics``；下一次写命令重读后自愈。
"""

from __future__ import annotations

import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rtc_calindex as calindex  # noqa: E402
import rtc_events as events  # noqa: E402
import rtc_ics as ics  # noqa: E402
import rtc_migrate as migrate  # noqa: E402

ROUTINE_REL = migrate.ROUTINE_REL
STATE_REL = migrate.STATE_REL


def _truth_layer_present(workspace: Path) -> bool:
    """工作区是否已经进入 .ics 真相层（迁移过，或已有影子账本）。"""
    return ics.calendar_dir(workspace).exists() or events.events_path(workspace).exists()


def _shadow_to_ics(ev: dict[str, Any], existing: dict[str, Any] | None) -> dict[str, Any]:
    """影子事件 → ``.ics`` 真相层字典；已有记录保留身份与扩展字段。"""
    prior = existing or {}
    summary = ev.get("title") or ev.get("summary") or prior.get("summary")
    out: dict[str, Any] = {
        "uid": str(ev["uid"]),
        "kind": ev.get("kind") or "once",
        "start": str(ev["start"]),
        "end": str(ev.get("end") or ev["start"]),
        "rrule": ev.get("rrule"),
        "owner": ev.get("owner") or "self",
        "deadline": ev.get("deadline"),
        "status": ev.get("status") or "scheduled",
        "reminderPolicy": ev.get("reminderPolicy"),
        "aliases": list(ev.get("aliases") or []),
        "summary": summary,
        "categories": list(prior.get("categories") or []),
        "tzid": prior.get("tzid") or ev.get("tzid"),
        "tzOffset": prior.get("tzOffset") or ev.get("tzOffset"),
        "dtstamp": prior.get("dtstamp") or ev.get("updatedAt") or ev.get("createdAt"),
        "unknown": list(prior.get("unknown") or []),
        "rev": prior.get("rev", 0),
    }
    cross = prior.get("crossYear")
    if cross:
        out["crossYear"] = cross
    return out


def sync_envelope_to_ics(workspace: Path, envelope: dict[str, Any]) -> int:
    """事件命令落账后，把影子信封合并进 ``.ics``；返回 ``.ics`` 事件条数。"""
    existing, snapshot = ics.load_all_events_with_snapshot(workspace)
    by_uid = {str(e["uid"]): e for e in existing}
    merged = [_shadow_to_ics(ev, by_uid.get(str(ev["uid"]))) for ev in events.all_events(envelope)]
    ics.write_events(workspace, merged, expected_snapshot=snapshot)
    calindex.rebuild(workspace)
    return len(merged)


def _project_routine(workspace: Path, ref_day: date) -> tuple[list[dict[str, Any]], ics.CalendarSnapshot]:
    """把当前 routine 窗口投影合并进现有 ``.ics``；返回 (待写事件列表, 读取时快照)。"""
    routine = migrate._read_json(workspace / ROUTINE_REL)
    state = migrate._read_json(workspace / STATE_REL)
    ledger = migrate._ledger_index(state)
    tz_offset = str((routine or {}).get("tzOffset") or events.DEFAULT_OFFSET)
    tzid_raw = str((routine or {}).get("timezone") or "").strip() or None
    effective_tzid = tzid_raw if events._load_zone(tzid_raw) is not None else None
    ledger_date = str(state.get("planDate")) if state and state.get("planDate") else None

    existing, snapshot = ics.load_all_events_with_snapshot(workspace)
    by_alias: dict[str, dict[str, Any]] = {}
    for e in existing:
        for alias in e.get("aliases") or []:
            by_alias.setdefault(str(alias), e)

    merged: list[dict[str, Any]] = []
    projected_uids: set[str] = set()
    for w in (routine or {}).get("alarmWindows") or []:
        if not isinstance(w, dict) or not w.get("id"):
            continue
        old_id = str(w["id"])
        prior = by_alias.get(old_id)
        ev = events.map_window(
            w,
            ledger.get(old_id),
            as_of=ref_day,
            tz_offset=tz_offset,
            tzid=effective_tzid,
            ledger_date=ledger_date,
            existing_uid=(prior or {}).get("uid"),
        )
        ev["summary"] = str(w.get("label") or ev["uid"])
        ev["tzid"] = effective_tzid
        ev["tzOffset"] = tz_offset
        if prior is not None:
            ev = _shadow_to_ics(ev, prior)
            ev["uid"] = prior["uid"]
        merged.append(ev)
        projected_uids.add(str(ev["uid"]))

    # CLI 手建事件（影子账本里不带 source.routineId）原样保留；旧投影窗口已从
    # 时刻表消失的，从 .ics 摘掉。
    shadow = events.load_events(workspace)
    routine_uids = {
        str(e["uid"]) for e in events.all_events(shadow) if (e.get("source") or {}).get("routineId")
    }
    for e in existing:
        uid = str(e["uid"])
        if uid not in projected_uids and uid not in routine_uids:
            merged.append(e)
    return merged, snapshot


def sync_routine_windows_to_ics(workspace: Path, *, as_of: date | None = None) -> int:
    """窗口级时刻表改动后，把当前窗口投影同步进 ``.ics``；返回事件条数。

    旧工作区（真相层还没建）直接 no-op，不主动造 ``calendar/``。
    """
    if not _truth_layer_present(workspace):
        return 0
    ref_day = as_of or datetime.now().date()
    merged, snapshot = _project_routine(workspace, ref_day)
    ics.write_events(workspace, merged, expected_snapshot=snapshot)
    calindex.rebuild(workspace)
    migrate.rebuild_shadow_from_ics(workspace)
    return len(merged)
