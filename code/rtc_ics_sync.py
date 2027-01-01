#!/usr/bin/env python3
"""rtc_ics_sync.py — 窗口 → JSC 事件投影。

D-030（L1 #414）起事件定义唯一真相是 JSCalendar 对象账本（``rtc.db`` 的
``events`` / ``event_aliases`` 表）：窗口级时刻表命令把 ``rules/routines.json``
的窗口投影进 JSC 账本（``list`` / ``show`` / ``export`` 依赖它看到窗口）。

- 只投影窗口，不读写 ``state/events.json`` 影子账本，也不写 ``calendar/*.ics``；
  ``.ics`` 只是按需再生成的导出出口（``export --ics``）。
- 窗口投影按旧 id 别名命中已有 JSC 记录，沿用原 uid；时刻表里已消失的旧投影
  记录从账本摘掉；CLI 手建事件原样保留。
- 同步失败不回滚已落账的事件账本 / 时刻表：下一次写命令重读后自愈。
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rtc_clock  # noqa: E402
import rtc_db as state_db  # noqa: E402
import rtc_events as events  # noqa: E402
import rtc_ics as ics  # noqa: E402
import rtc_jscalendar as jsc  # noqa: E402
import rtc_jscalendar_store as store  # noqa: E402

ROUTINE_REL = Path("rules") / "routines.json"


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else None


def _ledger_index(state: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for w in (state or {}).get("windows") or []:
        if isinstance(w, dict) and w.get("id"):
            out[str(w["id"])] = w
    return out


def _routine_events(
    workspace: Path, routine: dict[str, Any], ref_day: date, by_alias: dict[str, dict[str, Any]]
) -> Iterator[tuple[dict[str, Any], dict[str, Any] | None]]:
    """窗口投影：按旧 id 别名沿用已匹配的 uid，叠加当天账本实例。"""
    try:
        state = state_db.read_alarm_state(workspace, "current")
    except (OSError, ValueError):
        state = None
    if not isinstance(state, dict):
        state = None
    ledger = _ledger_index(state)
    tz_offset = str(routine.get("tzOffset") or events.DEFAULT_OFFSET)
    tzid_raw = str(routine.get("timezone") or "").strip() or None
    effective_tzid = tzid_raw if events._load_zone(tzid_raw) is not None else None
    ledger_date = str(state.get("planDate")) if state and state.get("planDate") else None

    for w in routine.get("alarmWindows") or []:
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
        # 单次执行状态不写入整个系列；停用窗口则作用于整个系列。
        if ev["kind"] == "recurring":
            ev["status"] = "cancelled" if w.get("disabled") or w.get("canceled") else "scheduled"
        yield ev, prior


def _sync_routine_to_jsc(workspace: Path, routine: dict[str, Any], ref_day: date) -> int:
    """只替换窗口投影：其他事件不经旧格式转换，保留原生字段和扩展。"""
    # 函数内懒加载 core，避免 core → ics_sync → core 的模块级环。
    import rtc_core as core  # noqa: PLC0415

    path = store.store_path(workspace)
    # 与事件写路径共用同一把排他锁：读账本、构建投影、复核摘要、落盘全程在锁内，
    # 不让并发 create 在读取之后、写回之前把事件落进账本却被整份覆盖。
    with core._exclusive_file_lock(path):
        # 全新 / 空工作区读到空信封起步，不报错也不打 stderr 噪声；损坏账本仍
        # fail-closed（写回时不能用过滤后的结果覆盖原件）。
        try:
            envelope = store.load_store(workspace, strict=True)
        except (OSError, ValueError, TypeError, UnicodeDecodeError) as exc:
            raise ics.IcsError(f"JSCalendar 账本无效，停止同步：{exc}") from exc
        digest = core.file_digest(path)
        existing = store.all_events(envelope)
        by_alias: dict[str, dict[str, Any]] = {}
        routine_uids: set[str] = set()
        for event in existing:
            rid = (event.get("x-rtc:source") or {}).get("routineId")
            if rid:
                routine_uids.add(event["uid"])
                by_alias[rid] = event
            elif aliases := event.get("x-rtc:aliases"):
                # 从旧 ICS 迁入的窗口可能只有首个别名，没有 source。
                by_alias.setdefault(aliases[0], event)

        projected = store.empty_envelope()
        zone = events._routine_timezone(workspace)
        for ev, prior in _routine_events(workspace, routine, ref_day, by_alias):
            try:
                obj = store.legacy_to_jsc(ev, time_zone=zone)
                store.upsert_event(projected, obj)
            except jsc.JSCalendarError as exc:
                # 秋季重复时刻等不能无歧义投影，保留原记录，不影响其他窗口。
                routine_uids.discard(ev["uid"])
                print(f"routine: {ev['uid']} 无法投影到 JSCalendar：{exc}", file=sys.stderr)
                continue
            if prior is not None:
                routine_uids.add(prior["uid"])

        envelope["events"] = [e for e in existing if e["uid"] not in routine_uids] + store.all_events(
            projected
        )
        envelope["aliases"] = {
            alias: e["uid"] for e in envelope["events"] for alias in e.get("x-rtc:aliases") or []
        }
        # 全新工作区（镜像还不存在）摘要为 None；只有读后文件被改动才报冲突。
        if core.file_digest(path) != digest:
            raise core.Conflict(f"{path.name} 在读取之后被改动过")
        store.save_store(workspace, envelope)
        return len(envelope["events"])


def sync_routine_windows_to_ics(workspace: Path, *, as_of: date | None = None) -> int:
    """窗口级时刻表改动后，把窗口投影同步进 JSCalendar 账本；返回事件条数。

    全新空工作区从空信封起步直接投影，不报错、不写 stderr 噪声。
    """
    routine = _read_json(workspace / ROUTINE_REL)
    if not routine:
        return 0
    ref_day = as_of or rtc_clock.now(events.resolve_tz(routine)).date()
    return _sync_routine_to_jsc(workspace, routine, ref_day)
