#!/usr/bin/env python3
"""rtc_ics_sync.py — 写路径与日历真相层同步。

D-030（L1 #414）起事件定义唯一真相是 JSCalendar 对象账本（``rtc.db`` 的
``events`` / ``event_aliases`` 表）：事件命令落账后刷新派生日历索引，窗口级
时刻表命令把 ``rules/routines.json`` 的窗口投影进 JSC 账本（``list`` / ``show`` /
``export`` 依赖它看到窗口）。

- 默认路径不再读写 ``state/events.json`` 影子账本，也不再双写 ``calendar/*.ics``；
  ``.ics`` 只是按需再生成的导出出口（``export --ics``）。旧 ``.ics`` 同步分支与
  ``rebuild-ics`` 的重建逻辑待 L2b 删净。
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
from types import ModuleType
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rtc_clock  # noqa: E402
import rtc_events as events  # noqa: E402
import rtc_ics as ics  # noqa: E402
import rtc_jscalendar as jsc  # noqa: E402
import rtc_jscalendar_store as store  # noqa: E402

# 与 ``rtc_migrate`` 保持一致的相对路径；不在模块级 import migrate，避免
# migrate → ics → core → event_cmd → sync 的环（日历索引已并入 rtc_migrate，
# 同样只允许函数内懒加载）。
ROUTINE_REL = Path("rules") / "routines.json"
STATE_REL = Path("state") / "alarms.json"


def _calindex() -> ModuleType:
    """日历索引入口（已并入 rtc_migrate）：函数内懒加载，避免模块级 import 环。"""
    import rtc_migrate as calindex  # noqa: PLC0415

    return calindex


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


def load_view(workspace: Path) -> list[dict[str, Any]]:
    """list / export 共用读路径：只读 JSCalendar 对象账本（空库返回空列表）。"""
    return store.load_catalog(workspace)


def diff_shadow_vs_ics(workspace: Path) -> list[str]:
    """旧影子账本 ↔ ``.ics`` 对账入口：JSC 账本是唯一真相，运行时不再对账。

    ``.ics`` 只是导出出口，不再作为真相层参与对账，恒返回空清单；调用方（``export``）
    的旧对账分支随 L2b 一起删除。
    """
    return []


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


def _remove_stale_year_files(workspace: Path, written: list[Path]) -> None:
    """完整事件集合写回后，清掉不再有任何事件的旧年份 .ics，避免幽灵事件残留。"""
    written_names = {p.name for p in written}
    cal = ics.calendar_dir(workspace)
    if not cal.exists():
        return
    for stale in cal.glob("*.ics"):
        if stale.name not in written_names:
            stale.unlink()


def sync_envelope_to_ics(workspace: Path, envelope: dict[str, Any]) -> int:
    """事件命令落账后刷新派生日历索引；返回事件定义条数。

    JSC 账本是事件定义唯一真相，``.ics`` 只是按需再生成的导出出口，运行时不再
    双写 ``calendar/*.ics``；这里只重建日历索引（派生缓存）。
    """
    catalog = store.load_catalog(workspace)
    _calindex().rebuild(workspace)
    return len(catalog)


def _routine_events(
    workspace: Path, routine: dict[str, Any], ref_day: date, by_alias: dict[str, dict[str, Any]]
) -> Iterator[tuple[dict[str, Any], dict[str, Any] | None]]:
    """窗口投影：按旧 id 别名沿用已匹配的 uid，叠加当天账本实例。"""
    state = _read_json(workspace / STATE_REL)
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
    return int(_calindex().rebuild(workspace))


def _backfill_titles(envelope: dict[str, Any], truth_by_uid: dict[str, dict[str, Any]]) -> int:
    """把 ``.ics`` 的 SUMMARY 回填进 legacy 影子事件的 ``title``；返回回填条数。

    12-05 之前的影子账本不存标题，标题只在 ``.ics`` 的 SUMMARY 里。不同步回来，
    ``list`` 会长期空白，标题对账也没得比。只补空标题，已有标题一律不动。
    """
    filled = 0
    for ev in events.all_events(envelope):
        if ev.get("title") or ev.get("summary"):
            continue
        prior = truth_by_uid.get(str(ev.get("uid") or ""))
        summary = str((prior or {}).get("summary") or "").strip()
        if summary:
            ev["title"] = summary
            filled += 1
    return filled


def rebuild_ics_from_shadow(workspace: Path) -> int:
    """幂等：从影子账本整份重建 ``calendar/<YYYY>.ics``，清掉没有事件的陈旧年份文件。

    - 沿用既有 ``uid`` / 别名 / 扩展字段（按 uid 命中旧记录保留身份），不重生。
    - 序列化仍走 ``write_events``：临时文件 + ``os.replace`` + 快照 CAS；中途失败
      不留半截 ``.ics``。
    - 重建后刷新索引；连跑两次产出的年份文件字节完全一致。
    """
    envelope = events.load_events(workspace, strict=True)
    existing, snapshot = ics.load_all_events_with_snapshot(workspace)
    by_uid = {str(e["uid"]): e for e in existing}
    backfilled = _backfill_titles(envelope, by_uid)
    if backfilled:
        events.save_events(workspace, envelope)
    merged = [_shadow_to_ics(ev, by_uid.get(str(ev["uid"]))) for ev in events.all_events(envelope)]
    written = ics.write_events(workspace, merged, expected_snapshot=snapshot)
    _remove_stale_year_files(workspace, written)
    _calindex().rebuild(workspace)
    return len(merged)


def sync_routine_windows_to_ics(workspace: Path, *, as_of: date | None = None) -> int:
    """窗口级时刻表改动后，把窗口投影同步进 JSCalendar 账本；返回事件条数。

    全新空工作区从空信封起步直接投影，不报错、不写 stderr 噪声；旧 ``.ics`` 同步
    分支已在 L1（#414）停用，待 L2b 删净。
    """
    routine = _read_json(workspace / ROUTINE_REL)
    if not routine:
        return 0
    ref_day = as_of or rtc_clock.now(events.resolve_tz(routine)).date()
    return _sync_routine_to_jsc(workspace, routine, ref_day)
