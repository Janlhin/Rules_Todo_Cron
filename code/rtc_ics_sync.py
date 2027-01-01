#!/usr/bin/env python3
"""rtc_ics_sync.py — 写路径与日历真相层同步。

迁移后只更新 JSCalendar 账本和派生索引，不再从旧 ICS 重建账本。
以下双写口径仅适用于未迁移工作区。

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

import json
import sys
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any
from zoneinfo import ZoneInfo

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


def _truth_layer_present(workspace: Path) -> bool:
    """工作区是否已经进入 .ics 真相层（迁移过，或已有影子账本）。"""
    return ics.calendar_dir(workspace).exists() or events.events_path(workspace).exists()


def _calendar_present(workspace: Path) -> bool:
    """``calendar/`` 下确实有至少一个 ``.ics`` 文件；空目录不算真相层在。"""
    cal = ics.calendar_dir(workspace)
    return cal.exists() and any(cal.glob("*.ics"))


def load_view(workspace: Path) -> list[dict[str, Any]]:
    """list / export 共用读路径。

    已迁移（#182 P4）读 JSCalendar 对象账本；未迁移沿用旧口径：真相层在就直扫
    ``.ics``，否则回退影子账本。
    """
    if store.is_migrated(workspace):
        return store.load_catalog(workspace)
    if _calendar_present(workspace):
        return ics.load_all_events(workspace)
    return events.all_events(events.load_events(workspace))


def _instant(raw: Any) -> datetime | None:
    """把 ISO 时刻钉到 UTC 瞬时；裸墙钟按 +08:00 兜住。解析不了返回 None。"""
    try:
        dt = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
    return dt.astimezone(UTC)


def _title(ev: dict[str, Any]) -> str:
    return str(ev.get("title") or ev.get("summary") or "")


def diff_shadow_vs_ics(workspace: Path) -> list[str]:
    """影子账本与 ``.ics`` 真相层逐条对账；返回漂移说明清单，空清单表示一致。

    只在真相层已落地（``calendar/*.ics`` 存在）时对账；纯旧工作区回退影子账本，
    不制造假漂移。比较口径：uid 集合、起止瞬时、标题、kind、别名；周期事件的
    当日状态不进定义，不参与对账。

    已迁移（#182 P4）工作区：JSC 账本是唯一真相，``.ics`` 是按需再生成的出口，
    不与归档旧层对账，直接视为无漂移。
    """
    if store.is_migrated(workspace):
        return []
    if not _calendar_present(workspace):
        return []
    shadow = {str(e["uid"]): e for e in events.all_events(events.load_events(workspace))}
    truth = {str(e["uid"]): e for e in ics.load_all_events(workspace)}
    issues: list[str] = []

    for uid in sorted(set(shadow) - set(truth)):
        issues.append(f".ics 缺事件 {uid}（影子账本有 {_title(shadow[uid])}）")
    for uid in sorted(set(truth) - set(shadow)):
        issues.append(f"影子账本缺事件 {uid}（.ics 有 {_title(truth[uid])}）")

    for uid in sorted(set(shadow) & set(truth)):
        shadow_ev, truth_ev = shadow[uid], truth[uid]
        for label, key in (("start", "start"), ("end", "end")):
            s_inst = _instant(shadow_ev.get(key))
            t_inst = _instant(truth_ev.get(key))
            if s_inst and t_inst and s_inst != t_inst:
                issues.append(
                    f"事件 {uid} {label} 时刻不一致：影子 {shadow_ev.get(key)} / .ics {truth_ev.get(key)}"
                )
        # 旧工作区的影子账本（2026-12 之前）没有 title/summary：标题只存在 .ics 的
        # SUMMARY 里。空影子标题视为 legacy，交给 rebuild-ics 回填，不当漂移报错。
        shadow_title = _title(shadow_ev)
        if shadow_title and shadow_title != _title(truth_ev):
            issues.append(f"事件 {uid} 标题不一致：影子 {shadow_title} / .ics {_title(truth_ev)}")
        if str(shadow_ev.get("kind") or "once") != str(truth_ev.get("kind") or "once"):
            issues.append(
                f"事件 {uid} kind 不一致：影子 {shadow_ev.get('kind')} / .ics {truth_ev.get('kind')}"
            )
        shadow_aliases = sorted(map(str, shadow_ev.get("aliases") or []))
        truth_aliases = sorted(map(str, truth_ev.get("aliases") or []))
        if shadow_aliases != truth_aliases:
            issues.append(f"事件 {uid} 别名不一致：影子 {shadow_aliases} / .ics {truth_aliases}")
    return issues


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
    """事件命令落账后刷新派生索引；返回事件定义条数。

    已迁移（#182 P4）后 JSC 账本是事件定义真相，``.ics`` 只是按需再生成的出口，
    运行时不再双写真相层；这里从 JSC 账本重建日历索引（派生缓存），不写 ``.ics``。
    未迁移工作区沿用旧口径：把信封合并进 ``.ics`` 真相层再重建索引。
    """
    if store.is_migrated(workspace):
        catalog = store.load_catalog(workspace)
        _calindex().rebuild(workspace)
        return len(catalog)
    existing, snapshot = ics.load_all_events_with_snapshot(workspace)
    by_uid = {str(e["uid"]): e for e in existing}
    merged = [_shadow_to_ics(ev, by_uid.get(str(ev["uid"]))) for ev in events.all_events(envelope)]
    written = ics.write_events(workspace, merged, expected_snapshot=snapshot)
    _remove_stale_year_files(workspace, written)
    _calindex().rebuild(workspace)
    return len(merged)


def _routine_events(
    workspace: Path,
    routine: dict[str, Any],
    ref_day: date,
    by_alias: dict[str, dict[str, Any]],
    *,
    zone: ZoneInfo | None = None,
) -> Iterator[tuple[dict[str, Any], dict[str, Any] | None]]:
    """两种存储共用窗口投影，沿用已匹配的 uid。"""
    state = _read_json(workspace / STATE_REL)
    ledger = _ledger_index(state)
    tz_offset = str(routine.get("tzOffset") or events.DEFAULT_OFFSET)
    tzid_raw = str(routine.get("timezone") or "").strip() or None
    if zone is None and tzid_raw is not None:
        zone = events._load_zone(tzid_raw)
    effective_tzid = tzid_raw if zone is not None else None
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
            zone=zone,
        )
        ev["summary"] = str(w.get("label") or ev["uid"])
        ev["tzid"] = effective_tzid
        ev["tzOffset"] = tz_offset
        # 单次执行状态不写入整个系列；停用窗口则作用于整个系列。
        if ev["kind"] == "recurring":
            ev["status"] = "cancelled" if w.get("disabled") or w.get("canceled") else "scheduled"
        yield ev, prior


def _reuse_projection_timestamps(ev: dict[str, Any], prior: dict[str, Any] | None) -> None:
    """沿用既有窗口记录的创建/更新/dtstamp，使无变化投影与账本逐字段一致。"""
    if prior is None:
        return
    for key in ("createdAt", "updatedAt", "dtstamp"):
        value = prior.get(f"x-rtc:{key}")
        if value is not None:
            ev[key] = value


def _sync_routine_to_jsc(
    workspace: Path,
    routine: dict[str, Any],
    ref_day: date,
    *,
    zone_name: str | None = None,
    zone: ZoneInfo | None = None,
) -> int:
    """只替换窗口投影。其他事件不经旧格式转换，保留原生字段和扩展。

    投影与既有窗口事件逐字段一致时整次同步 no-op：不重写账本、不重建索引。
    有变更时仅替换变更窗口的 uid / 别名，并增量刷新日历索引。
    """
    # 函数内懒加载 core，避免 core → ics_sync → core 的模块级环。
    import rtc_core as core  # noqa: PLC0415

    if zone_name is None:
        zone_name = str(routine.get("timezone") or "").strip() or "Asia/Shanghai"
    if zone is None:
        zone = events._load_zone(zone_name)

    path = store.store_path(workspace)
    # 与事件写路径共用同一把排他锁：读账本、构建投影、复核摘要、落盘全程在锁内，
    # 不让并发 create 在读取之后、写回之前把事件落进账本却被整份覆盖。
    with core._exclusive_file_lock(path):
        # 读路径允许跳过坏记录，写回时不能用过滤后的结果覆盖原件。
        # 无变化路径不落盘，先做轻量形状校验；真正写回前再逐条过契约校验。
        try:
            envelope = _read_json(path)
            if not envelope or not isinstance(envelope.get("events"), list):
                raise ics.IcsError("JSCalendar 账本格式错误，停止同步")
            for event in envelope["events"]:
                if not isinstance(event, dict) or "uid" not in event or "start" not in event:
                    raise ics.IcsError("JSCalendar 账本含缺 uid/start 的事件")
        except (json.JSONDecodeError, jsc.JSCalendarError) as exc:
            raise ics.IcsError(f"JSCalendar 账本无效，停止同步：{exc}") from exc
        sig = path.stat()
        stat_sig = (sig.st_size, sig.st_mtime_ns, sig.st_ctime_ns)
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
        live_uids: set[str] = set()
        changed_objs: list[dict[str, Any]] = []
        replaced: dict[str, dict[str, Any]] = {}
        for ev, prior in _routine_events(workspace, routine, ref_day, by_alias, zone=zone):
            try:
                _reuse_projection_timestamps(ev, prior)
                obj = store.legacy_to_jsc(ev, time_zone=zone_name)
                store.upsert_event(projected, obj)
            except jsc.JSCalendarError as exc:
                # 秋季重复时刻等不能无歧义投影，保留原记录，不影响其他窗口。
                routine_uids.discard(ev["uid"])
                print(f"routine: {ev['uid']} 无法投影到 JSCalendar：{exc}", file=sys.stderr)
                continue
            live_uids.add(obj["uid"])
            if prior is not None:
                routine_uids.add(prior["uid"])
                if obj == prior:
                    continue
                replaced[prior["uid"]] = prior
            changed_objs.append(obj)

        removed_uids = routine_uids - live_uids
        # 仍做一致性复核：文件大小或时间戳变动（含 os.replace）即判并发写入，
        # 复用读取时的内容摘要，避免无变化路径再读一遍整份账本。
        try:
            after = path.stat()
        except OSError as exc:
            raise core.Conflict(f"{path.name} 在读取之后被改动过") from exc
        if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != stat_sig:
            raise core.Conflict(f"{path.name} 在读取之后被改动过")
        if not changed_objs and not removed_uids:
            return len(existing)

        try:
            for event in envelope["events"]:
                jsc.validate_event(event)
        except jsc.JSCalendarError as exc:
            raise ics.IcsError(f"JSCalendar 账本无效，停止同步：{exc}") from exc
        envelope["events"] = [e for e in existing if e["uid"] not in routine_uids] + store.all_events(
            projected
        )
        # 只调整受影响 uid 的别名，不重建整份 aliases 全表。
        aliases = envelope.get("aliases")
        if isinstance(aliases, dict):
            for uid in removed_uids | set(replaced):
                for alias in [a for a, target in aliases.items() if target == uid]:
                    del aliases[alias]
            for event in changed_objs:
                for alias in store._event_aliases(event):
                    aliases[alias] = str(event["uid"])
        else:
            envelope["aliases"] = {
                alias: e["uid"] for e in envelope["events"] for alias in e.get("x-rtc:aliases") or []
            }
        store.save_store(workspace, envelope)
    return int(
        _calindex().update(
            workspace,
            [store.jsc_to_legacy(e) for e in changed_objs],
            sorted(removed_uids),
        )
    )


def _project_routine(
    workspace: Path,
    routine: dict[str, Any],
    ref_day: date,
    *,
    zone: ZoneInfo | None = None,
) -> tuple[list[dict[str, Any]], ics.CalendarSnapshot]:
    """把当前 routine 窗口投影合并进现有 ``.ics``；返回 (待写事件列表, 读取时快照)。"""
    existing, snapshot = ics.load_all_events_with_snapshot(workspace)
    by_alias: dict[str, dict[str, Any]] = {}
    for e in existing:
        for alias in e.get("aliases") or []:
            by_alias.setdefault(str(alias), e)

    merged: list[dict[str, Any]] = []
    projected_uids: set[str] = set()
    for ev, prior in _routine_events(workspace, routine, ref_day, by_alias, zone=zone):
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
    """窗口级时刻表改动后，同步到当前工作区的日历真相层；返回事件条数。

    旧工作区（真相层还没建）直接 no-op，不主动造 ``calendar/``。
    """
    migrated = store.is_migrated(workspace)
    if not migrated and not _truth_layer_present(workspace):
        return 0
    routine = _read_json(workspace / ROUTINE_REL)
    if not routine:
        return 0
    # 一次窗口同步只解析一次 routines.json 与一次 ZoneInfo，后续投影全程复用。
    zone_name = str(routine.get("timezone") or "").strip() or "Asia/Shanghai"
    zone = events._load_zone(zone_name)
    ref_day = as_of or rtc_clock.now(events.resolve_tz(routine, zone=zone)).date()
    if migrated:
        return _sync_routine_to_jsc(workspace, routine, ref_day, zone_name=zone_name, zone=zone)
    merged, snapshot = _project_routine(workspace, routine, ref_day, zone=zone)
    written = ics.write_events(workspace, merged, expected_snapshot=snapshot)
    _remove_stale_year_files(workspace, written)
    _calindex().rebuild(workspace)
    # 函数内懒加载 migrate：模块级 import 会走 migrate → ics → core →
    # event_cmd → sync 的环。
    import rtc_migrate as migrate  # noqa: PLC0415

    migrate.rebuild_shadow_from_ics(workspace)
    return len(merged)
