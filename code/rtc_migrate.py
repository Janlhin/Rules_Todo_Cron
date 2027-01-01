#!/usr/bin/env python3
"""rtc_migrate.py — 离线迁移与日历索引（原 ``rtc_calindex.py`` / ``rtc_jscalendar_migrate.py`` 已并入）。

本模块收拢全部离线迁移 / 派生索引职责，**不在** ``plan`` / ``due`` 热路径上；纯标准库。
四个子职责：

1. **P1 迁移骨架**（默认入口）：旧窗口 → 事件影子账本。

定位：**只做投影落盘，不改旧真相源**。``rules/routines.json`` 与
``state/alarms.json`` 全程只读；产出物是派生影子副本 ``state/events.json``
（口径见 ``contract/event.schema.json`` 头注，P2 起 ``.ics`` 为准）。

四条硬性质：

- **默认 dry-run**：不带 ``--apply`` 只打印将做什么，不写任何文件。
- **写前备份**：真跑前把现有影子账本（及旧文件快照）拷到备份目录，manifest 留哈希。
- **幂等**：旧 id / uid 已存在的事件原样跳过，重跑不产生第二份、不换 uid。
- **可回滚**：``--rollback <备份目录>`` 按 manifest 恢复影子账本；迁移前没有影子
  账本的，回滚时删除本次产物。

用法：

    python rtc_migrate.py --workspace <dir>                      # dry-run
    python rtc_migrate.py --workspace <dir> --backup-dir <dir> --apply
    python rtc_migrate.py --workspace <dir> --rollback <备份目录>
    python rtc_migrate.py --workspace <dir> --as-of 2026-11-28  # 模板投影参考日

2. **P2 旧数据 → .ics 源真相**（``--to-ics``；.ics + SQLite 索引；旧文件留在原地作只读历史）。

3. **日历索引**（原 ``rtc_calindex.py``）：L2 P2 日历索引——统一库派生缓存，可删可从
   ``.ics`` 全量重建。分工（与 ``docs/architecture.md`` §5 同一口径）：

   - **源真相**：``<workspace>/calendar/<YYYY>.ics``（RFC 5545 纯文本，跨代可读）。
   - **本索引**：派生索引数据收进统一库 ``<workspace>/state/rtc.db`` 的
     ``calendar_events`` / ``calendar_aliases`` 表；``<workspace>/state/calendar-index.db``
     只是留给旧测试 / 外部脚本只读的**兼容镜像**。删掉整个索引，``rebuild()`` 能从
     全部 ``.ics`` 零成本重建（先落统一库，再同步镜像）。
   - **冲突口径**：索引与 ``.ics`` 不一致时**以 ``.ics`` 为准**；查询路径发现索引
     里有、``.ics`` 里没有的陈旧记录，只剔除并往 stderr 留一行可读告警，不反向
     改写 ``.ics``（沿用「派生永不反向写入真相」硬规则）。

4. **JSCalendar 迁移**（``--jsc``，即原 ``rtc_jscalendar_migrate.py``，#182 P4：旧目录真相 →
   JSCalendar 对象账本 一次性迁移）。

迁移口径（``docs/time-model.md``）：

- **对象是唯一真相**：把旧影子账本 ``state/events.json`` 与旧导出层 ``calendar/*.ics``
  里的事件定义投影成 JSCalendar Event 对象，落进 JSCalendar 对象账本（迁移时点为
  ``state/jscalendar.json``；2026-12-21 并库后统一收 ``state/rtc.db``，
  ``state/jscalendar.json`` 为兼容镜像，见 ``docs/state-rtc-db.md``）；
- **旧文件归档不删**：归档到 ``state/legacy/``，保留相对目录布局，manifest 留哈希；
  迁移后运行时不再读、不再双写这些旧真相文件；
- **执行态不进对象**：``state/alarms.json`` 当天窗口与 ack/missed 属运行账本 / 审计，
  不在本次迁移范围（time-model §9）；``rules/routines.json`` 仍是时刻表运行真相，原样保留。

四条硬性质（沿用既有迁移工具口径）：

- **默认 dry-run**：不带 ``--apply`` 只报告将迁移 / 归档什么，一字节不写；
- **幂等可重跑**：已归档的来源不重复拷贝，JSC 账本重跑产物稳定；
- **归档非破坏**：只复制不删除，旧文件原样留在原位供回滚核对；
- **失败留痕**：manifest 记录每条来源的哈希与归档位置，便于对账 / 回滚。

用法：

    python rtc_migrate.py --workspace <dir> --jsc              # dry-run
    python rtc_migrate.py --workspace <dir> --jsc --apply      # 真跑
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any, cast

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rtc_clock  # noqa: E402
import rtc_db as state_db  # noqa: E402
import rtc_events as events  # noqa: E402
import rtc_ics as ics  # noqa: E402
import rtc_jscalendar_store as store  # noqa: E402

__all__ = [
    "plan_migration",
    "apply_migration",
    "rollback",
    "plan_migration_to_ics",
    "apply_migration_to_ics",
    "rollback_ics",
    "rebuild_shadow_from_ics",
    "INDEX_NAME",
    "index_path",
    "rebuild",
    "update",
    "all_events",
    "get_event",
    "events_for_year",
    "find_uid",
    "diff_with_source",
    "warn_stale",
    "jsc_plan_migration",
    "jsc_apply_migration",
    "jsc_main",
    "main",
]

ROUTINE_REL = Path("rules") / "routines.json"
STATE_REL = Path("state") / "alarms.json"


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else None


def _sha256(path: Path) -> str | None:
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _ledger_index(state: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for w in (state or {}).get("windows") or []:
        if isinstance(w, dict) and w.get("id"):
            out[str(w["id"])] = w
    return out


def _routine_ref_day(workspace: Path, as_of: date | None) -> date:
    """迁移参考日：显式传入优先；否则按时刻表时区取“今天”。"""
    if as_of is not None:
        return as_of
    routine = _read_json(workspace / ROUTINE_REL)
    return rtc_clock.now(events.resolve_tz(routine)).date()


def plan_migration(workspace: Path, *, as_of: date | None = None) -> dict[str, Any]:
    """投影计划：只读旧文件，算出将新增 / 已存在跳过 / 账本孤儿清单，不写盘。"""
    ref_day = _routine_ref_day(workspace, as_of)
    routine = _read_json(workspace / ROUTINE_REL)
    state = state_db.read_alarm_state(workspace, "current")
    envelope = events.load_events(workspace)
    ledger = _ledger_index(state)
    tz_offset = str((routine or {}).get("tzOffset") or events.DEFAULT_OFFSET)
    tzid = str((routine or {}).get("timezone") or "") or None
    ledger_date = str(state.get("planDate")) if state and state.get("planDate") else None

    planned: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    routine_ids: set[str] = set()

    for w in (routine or {}).get("alarmWindows") or []:
        if not isinstance(w, dict) or not w.get("id"):
            continue
        old_id = str(w["id"])
        routine_ids.add(old_id)
        existing_uid = events.find_uid(envelope, old_id)
        if existing_uid and events.get_event(envelope, existing_uid):
            existing = events.get_event(envelope, existing_uid)
            skipped.append({"alias": old_id, "uid": existing_uid, "kind": (existing or {}).get("kind")})
            continue
        ledger_w = ledger.get(old_id)
        ev = events.map_window(
            w,
            ledger_w,
            as_of=ref_day,
            tz_offset=tz_offset,
            tzid=tzid,
            ledger_date=ledger_date,
            existing_uid=existing_uid,
        )
        planned.append({"alias": old_id, "uid": ev["uid"], "kind": ev["kind"], "rrule": ev["rrule"]})

    unmatched = sorted(set(ledger) - routine_ids)
    return {
        "dry_run": True,
        "as_of": ref_day.isoformat(),
        "planned": planned,
        "skipped_existing": skipped,
        "unmatched_ledger": unmatched,
    }


def _backup(workspace: Path, backup_dir: Path) -> Path:
    """真跑前备份：影子账本原样拷走，旧文件留快照与哈希；manifest 供回滚对账。"""
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = rtc_clock.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")
    dest = backup_dir / f"{stamp}-migrate"
    dest.mkdir()

    events_file = events.events_path(workspace)
    manifest: dict[str, Any] = {
        "createdAt": rtc_clock.now().astimezone().isoformat(),
        "workspace": str(workspace),
        "files": {},
        "restored": False,
    }
    if events_file.exists():
        shutil.copyfile(events_file, dest / "events.json.bak")
        manifest["files"]["events.json"] = _sha256(events_file)
    else:
        manifest["files"]["events.json"] = None

    for rel, name in ((ROUTINE_REL, "routines.json.snapshot"), (STATE_REL, "alarms.json.snapshot")):
        p = workspace / rel
        if p.exists():
            shutil.copyfile(p, dest / name)
            manifest["files"][rel.as_posix()] = _sha256(p)

    (dest / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return dest


def apply_migration(workspace: Path, backup_dir: Path, *, as_of: date | None = None) -> dict[str, Any]:
    """真跑：先备份，再按计划投影；已存在别名/uid 的事件跳过，不重生。"""
    plan = plan_migration(workspace, as_of=as_of)
    backup = _backup(workspace, backup_dir)

    routine = _read_json(workspace / ROUTINE_REL)
    state = state_db.read_alarm_state(workspace, "current")
    envelope = events.load_events(workspace)
    ledger = _ledger_index(state)
    tz_offset = str((routine or {}).get("tzOffset") or events.DEFAULT_OFFSET)
    tzid = str((routine or {}).get("timezone") or "") or None
    ledger_date = str(state.get("planDate")) if state and state.get("planDate") else None

    for w in (routine or {}).get("alarmWindows") or []:
        if not isinstance(w, dict) or not w.get("id"):
            continue
        old_id = str(w["id"])
        existing_uid = events.find_uid(envelope, old_id)
        if existing_uid and events.get_event(envelope, existing_uid):
            continue
        ev = events.map_window(
            w,
            ledger.get(old_id),
            as_of=date.fromisoformat(plan["as_of"]),
            tz_offset=tz_offset,
            tzid=tzid,
            ledger_date=ledger_date,
            existing_uid=existing_uid,
        )
        events.upsert_event(envelope, ev)

    events.save_events(workspace, envelope)
    plan["dry_run"] = False
    plan["backup_dir"] = str(backup)
    return plan


def _reject_symlinks(root: Path) -> None:
    """备份树内禁止任何符号链接，防止回滚把备份外文件带进工作区。"""
    if root.is_symlink():
        raise FileNotFoundError(f"备份含符号链接，拒绝恢复：{root}")
    if root.is_dir():
        for p in root.rglob("*"):
            if p.is_symlink():
                raise FileNotFoundError(f"备份含符号链接，拒绝恢复：{p}")


def _replace_from_backup(src: Path, dst: Path) -> None:
    if src.is_symlink():
        raise FileNotFoundError(f"备份含符号链接，拒绝恢复：{src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    with open(src, "rb") as fsrc:
        fd, tmp_name = tempfile.mkstemp(dir=str(dst.parent), prefix=f".{dst.name}.", suffix=".rollback.tmp")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fdst:
                shutil.copyfileobj(fsrc, fdst)
            os.replace(tmp, dst)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise


_BACKUP_COMPONENTS_LEGACY = {
    "events.json": "events.json.bak",
    ROUTINE_REL.as_posix(): "routines.json.snapshot",
    STATE_REL.as_posix(): "alarms.json.snapshot",
}


def _validate_backup(backup_dir: Path, manifest: dict[str, Any]) -> None:
    """删除/替换任何目标之前先校验：manifest 说存在但备份缺失或哈希不符 → 中止。"""
    files = manifest.get("files")
    if not isinstance(files, dict):
        raise ValueError(f"备份 manifest 结构不完整：{backup_dir / 'manifest.json'}")
    _reject_symlinks(backup_dir)
    problems: list[str] = []
    for key, digest in files.items():
        if digest is None:
            continue
        name = _BACKUP_COMPONENTS_LEGACY.get(str(key))
        if name is None:
            problems.append(f"manifest 含未知备份组件 {key!r}")
            continue
        src = backup_dir / name
        if not src.is_file():
            problems.append(f"manifest 记录 {key} 存在，但备份缺 {name}")
            continue
        if _sha256(src) != digest:
            problems.append(f"备份 {name} 哈希与 manifest 不符")
    if problems:
        raise FileNotFoundError("备份不完整，已中止回滚；当前文件未改动：" + "；".join(problems))


def rollback(workspace: Path, backup_dir: Path) -> dict[str, Any]:
    """按备份目录恢复影子账本；迁移前没有影子账本的，删除本次产物。

    旧 ``routines.json`` / ``alarms.json`` 本工具从未改写，回滚不触碰它们。
    """
    manifest_p = backup_dir / "manifest.json"
    if not manifest_p.exists():
        raise FileNotFoundError(f"备份目录缺少 manifest.json：{backup_dir}")
    manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    _validate_backup(backup_dir, manifest)

    events_file = events.events_path(workspace)
    bak = backup_dir / "events.json.bak"
    if bak.exists():
        _replace_from_backup(bak, events_file)
        restored = True
    elif events_file.exists():
        events_file.unlink()
        restored = False
    else:
        restored = False

    manifest["restored"] = True
    manifest_p.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return {"restored": True, "events_existed": restored, "backup_dir": str(backup_dir)}


# ---------------------------------------------------------------------------
# P2：旧数据 → .ics 源真相（.ics + SQLite 索引；旧文件留在原地作只读历史）
# ---------------------------------------------------------------------------


def _existing_alias_index(workspace: Path) -> dict[str, str]:
    """现有 ``.ics`` 事件的 旧id → uid 别名映射；幂等重跑命中后保留原 uid。"""
    index: dict[str, str] = {}
    for ev in ics.load_all_events(workspace):
        uid = str(ev["uid"])
        for alias in ev.get("aliases") or []:
            index[str(alias)] = uid
    return index


def _project_to_ics(workspace: Path, as_of: date | None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """把旧 routine 窗口 + 当天账本投影成 Event 列表（不写盘）。

    补齐 ``.ics`` 需要的 ``summary``（旧窗口 label）与 ``tzid``（IANA 时区名）。
    已在现有 ``.ics`` 里按别名命中的事件跳过，不重生、不换 uid。
    """
    routine = _read_json(workspace / ROUTINE_REL)
    state = state_db.read_alarm_state(workspace, "current")
    ledger = _ledger_index(state)
    tz_offset = str((routine or {}).get("tzOffset") or events.DEFAULT_OFFSET)
    tzid = str((routine or {}).get("timezone") or "").strip() or None
    # 模板投影必须用同一个时区口径算瞬时：只拿到 IANA 名字不够，本机得能加载
    # （Windows 默认没有 tzdata）。加载不了还硬挂 TZID，会把 09:00 算成 +08:00
    # 的 09:00，再贴上纽约标签——整份迁移结果偏 13 小时。
    effective_tzid = tzid if (tzid and events._load_zone(tzid) is not None) else None
    if tzid and effective_tzid is None:
        if not (routine or {}).get("tzOffset"):
            raise ValueError(
                f"时区 {tzid} 在这台机器上无法加载（缺 tzdata 或不是合法 IANA 名），"
                "无法按该时区投影到 .ics；请先安装 tzdata，或在 routines.json 里显式配置 tzOffset"
            )
        print(
            f"rtc_migrate: 时区 {tzid} 无法加载，按固定偏移 {tz_offset} 投影（不写 TZID）",
            file=sys.stderr,
        )
    ledger_date = str(state.get("planDate")) if state and state.get("planDate") else None
    ref_day = _routine_ref_day(workspace, as_of)
    existing = _existing_alias_index(workspace)

    projected: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    routine_ids: set[str] = set()
    for w in (routine or {}).get("alarmWindows") or []:
        if not isinstance(w, dict) or not w.get("id"):
            continue
        old_id = str(w["id"])
        routine_ids.add(old_id)
        existing_uid = existing.get(old_id)
        if existing_uid:
            skipped.append({"alias": old_id, "uid": existing_uid})
            continue
        ev = events.map_window(
            w,
            ledger.get(old_id),
            as_of=ref_day,
            tz_offset=tz_offset,
            tzid=effective_tzid,
            ledger_date=ledger_date,
            existing_uid=existing_uid,
        )
        ev["summary"] = str(w.get("label") or ev["uid"])
        ev["tzid"] = effective_tzid
        # 固定偏移随投影带上：本机缺 tzdata 加载不了 IANA 名时，序列化层按它把裸墙钟
        # 正确换算成 UTC Z，不再退化成「墙钟 + Z」（#160）。
        ev["tzOffset"] = tz_offset
        projected.append(ev)

    unmatched = sorted(set(ledger) - routine_ids)
    return projected, {"skipped_existing": skipped, "unmatched_ledger": unmatched}


def plan_migration_to_ics(workspace: Path, *, as_of: date | None = None) -> dict[str, Any]:
    """dry-run：只读旧文件，算出将写入 ``.ics`` 的事件清单，不写任何文件。"""
    ref_day = _routine_ref_day(workspace, as_of)
    projected, meta = _project_to_ics(workspace, ref_day)
    planned = [
        {
            "alias": ev["aliases"][0] if ev.get("aliases") else None,
            "uid": ev["uid"],
            "kind": ev["kind"],
            "rrule": ev["rrule"],
            "year": datetime.fromisoformat(str(ev["start"])).year,
        }
        for ev in projected
    ]
    return {"dry_run": True, "target": "ics", "as_of": ref_day.isoformat(), "planned": planned, **meta}


def _backup_ics(workspace: Path, backup_dir: Path) -> Path:
    """真跑前备份：calendar/ 目录、索引 db、影子账本原样拷走，旧文件留快照与哈希。"""
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = rtc_clock.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")
    dest = backup_dir / f"{stamp}-to-ics"
    dest.mkdir()

    manifest: dict[str, Any] = {
        "createdAt": rtc_clock.now().astimezone().isoformat(),
        "workspace": str(workspace),
        "files": {},
        "dirs": {},
        "calendarFiles": {},
        "restored": False,
    }

    cal = ics.calendar_dir(workspace)
    if cal.exists():
        shutil.copytree(cal, dest / "calendar")
        manifest["dirs"]["calendar"] = True
        manifest["calendarFiles"] = {p.name: _sha256(p) for p in sorted(cal.glob("*.ics")) if p.is_file()}
    else:
        manifest["dirs"]["calendar"] = False

    idx = index_path(workspace)
    if idx.exists():
        shutil.copyfile(idx, dest / "calendar-index.db.bak")
        manifest["files"]["calendar-index.db"] = _sha256(idx)
    else:
        manifest["files"]["calendar-index.db"] = None

    events_file = events.events_path(workspace)
    if events_file.exists():
        shutil.copyfile(events_file, dest / "events.json.bak")
        manifest["files"]["events.json"] = _sha256(events_file)
    else:
        manifest["files"]["events.json"] = None

    for rel, name in ((ROUTINE_REL, "routines.json.snapshot"), (STATE_REL, "alarms.json.snapshot")):
        p = workspace / rel
        if p.exists():
            shutil.copyfile(p, dest / name)
            manifest["files"][rel.as_posix()] = _sha256(p)

    (dest / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return dest


# 影子账本（events.json）契约允许的字段；.ics 专有扩展（summary / categories /
# tzid / unknown / crossYear / rev / dtstamp）留在真相层，不进派生视图。
_SHADOW_FIELDS = (
    "uid",
    "kind",
    "start",
    "end",
    "rrule",
    "owner",
    "deadline",
    "status",
    "reminderPolicy",
    "aliases",
)

_DEFAULT_POLICY = {"preRemind": None, "ddlLadder": None, "snooze": None}
_VALID_STATUS = {"scheduled", "ringing", "done", "cancelled", "missed"}
_VALID_KIND = {"once", "recurring"}


def _shadow_event_from_ics(ev: dict[str, Any]) -> dict[str, Any]:
    """把一条 ``.ics`` 事件裁剪成影子账本契约形状；扩展字段不进派生视图。"""
    aliases = [str(a) for a in (ev.get("aliases") or [])]
    policy_in = ev.get("reminderPolicy") or {}
    policy = {**_DEFAULT_POLICY, **{k: v for k, v in policy_in.items() if k in _DEFAULT_POLICY}}
    status = ev.get("status") or "scheduled"
    if status not in _VALID_STATUS:
        status = "scheduled"
    kind = ev.get("kind") if ev.get("kind") in _VALID_KIND else "once"
    stamp = rtc_clock.now().astimezone().isoformat()
    event: dict[str, Any] = {
        "uid": str(ev["uid"]),
        "title": ev.get("title") or ev.get("summary"),
        "kind": kind,
        "start": str(ev["start"]),
        "end": str(ev.get("end") or ev["start"]),
        "rrule": ev.get("rrule"),
        "owner": ev.get("owner") or "self",
        "deadline": ev.get("deadline"),
        "status": status,
        "reminderPolicy": policy,
        "aliases": aliases,
        "createdAt": stamp,
        "updatedAt": stamp,
        "source": {"routineId": aliases[0] if aliases else "", "ledgerDate": None},
    }
    return event


def rebuild_shadow_from_ics(workspace: Path) -> int:
    """从 ``.ics`` 真相重建 ``events.json`` 派生影子视图；幂等，事件集合与 `.ics` 逐条一致。

    派生视图只背契约字段；P3 适配器读影子账本时看到的核心判定字段与 `.ics` 对齐，
    不读到迁移前的陈旧快照。
    """
    envelope = events.empty_envelope()
    for ev in ics.load_all_events(workspace):
        events.upsert_event(envelope, _shadow_event_from_ics(ev))
    events.save_events(workspace, envelope)
    return len(events.all_events(envelope))


def apply_migration_to_ics(workspace: Path, backup_dir: Path, *, as_of: date | None = None) -> dict[str, Any]:
    """真跑：先备份，再投影写 ``.ics``，重建索引，最后从 ``.ics`` 重建影子视图；旧文件不删不改。"""
    plan = plan_migration_to_ics(workspace, as_of=as_of)
    backup = _backup_ics(workspace, backup_dir)

    projected, _meta = _project_to_ics(workspace, _routine_ref_day(workspace, as_of))
    existing, snapshot = ics.load_all_events_with_snapshot(workspace)
    by_uid: dict[str, dict[str, Any]] = {str(ev["uid"]): ev for ev in existing}
    for ev in projected:
        by_uid[str(ev["uid"])] = ev

    written = ics.write_events(workspace, list(by_uid.values()), expected_snapshot=snapshot)
    indexed = rebuild(workspace)
    shadow = rebuild_shadow_from_ics(workspace)

    plan["dry_run"] = False
    plan["backup_dir"] = str(backup)
    plan["written_files"] = [str(p) for p in written]
    plan["indexed"] = indexed
    plan["shadow_events"] = shadow
    return plan


_BACKUP_COMPONENTS_ICS = {
    "calendar-index.db": "calendar-index.db.bak",
    "events.json": "events.json.bak",
    ROUTINE_REL.as_posix(): "routines.json.snapshot",
    STATE_REL.as_posix(): "alarms.json.snapshot",
}


def _validate_backup_for_rollback(backup_dir: Path, manifest: dict[str, Any]) -> bool:
    """在任何删除/替换之前校验备份完整性；返回迁移前 calendar 是否存在。

    manifest 记录某组件曾经存在（哈希非 null）但备份里缺失或哈希不符时，
    说明备份被截断/篡改，必须中止并保留当前文件，不能把「备份缺失」当成
    「原来就没有」。
    """
    dirs = manifest.get("dirs")
    files = manifest.get("files")
    if not isinstance(dirs, dict) or not isinstance(files, dict):
        raise ValueError(f"备份 manifest 结构不完整：{backup_dir / 'manifest.json'}")
    _reject_symlinks(backup_dir)

    problems: list[str] = []
    if "calendar" not in dirs:
        problems.append("manifest 未记录 calendar 是否存在")
    calendar_existed = bool(dirs.get("calendar"))
    backup_cal = backup_dir / "calendar"
    if calendar_existed and not backup_cal.is_dir():
        problems.append("manifest 记录 calendar 存在，但备份缺 calendar/ 目录")
    calendar_files = manifest.get("calendarFiles")
    if "calendarFiles" not in manifest:
        print(
            f"rtc_migrate: 警告：旧版备份 {backup_dir / 'manifest.json'} 未记录 calendar 文件哈希，"
            "仅按目录/文件存在性与其它哈希做有限校验，无法完全验证备份完整性",
            file=sys.stderr,
        )
    elif not isinstance(calendar_files, dict):
        problems.append("manifest 的 calendar 文件哈希结构无效，无法校验备份完整性")
    elif calendar_existed:
        if backup_cal.is_dir():
            actual_names = sorted(p.name for p in backup_cal.glob("*.ics") if p.is_file())
            expected_names = sorted(calendar_files)
            if actual_names != expected_names:
                missing = sorted(set(expected_names) - set(actual_names))
                extra = sorted(set(actual_names) - set(expected_names))
                detail = []
                if missing:
                    detail.append("缺 " + ", ".join(missing))
                if extra:
                    detail.append("多 " + ", ".join(extra))
                problems.append("备份 calendar 文件清单与 manifest 不符（" + "；".join(detail) + "）")
            for name, expected in calendar_files.items():
                if (
                    not isinstance(name, str)
                    or not name
                    or name in (".", "..")
                    or "/" in name
                    or "\\" in name
                    or Path(name).name != name
                ):
                    problems.append(f"备份 calendarFiles 含非法文件名：{name!r}")
                    continue
                src = backup_cal / name
                if src.is_symlink():
                    problems.append(f"备份 calendar/{name} 为符号链接，拒绝恢复")
                    continue
                if src.is_file() and _sha256(src) != expected:
                    problems.append(f"备份 calendar/{name} 哈希与 manifest 不符")
    elif calendar_files:
        problems.append("manifest 记录 calendar 原本不存在，却记录了 calendar 文件哈希")

    for key, digest in files.items():
        if digest is None:
            continue
        name = _BACKUP_COMPONENTS_ICS.get(str(key))
        if name is None:
            problems.append(f"manifest 含未知备份组件 {key!r}")
            continue
        src = backup_dir / name
        if not src.is_file():
            problems.append(f"manifest 记录 {key} 存在，但备份缺 {name}")
            continue
        if _sha256(src) != digest:
            problems.append(f"备份 {name} 哈希与 manifest 不符")

    if problems:
        raise FileNotFoundError("备份不完整，已中止回滚；当前文件未改动：" + "；".join(problems))
    return calendar_existed


def rollback_ics(workspace: Path, backup_dir: Path) -> dict[str, Any]:
    """按备份目录恢复 ``calendar/`` 与索引；迁移前没有的，删除本次产物。

    旧 ``routines.json`` / ``alarms.json`` 本工具从未改写，回滚不触碰它们。
    """
    manifest_p = backup_dir / "manifest.json"
    if not manifest_p.exists():
        raise FileNotFoundError(f"备份目录缺少 manifest.json：{backup_dir}")
    manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    calendar_existed = _validate_backup_for_rollback(backup_dir, manifest)

    cal = ics.calendar_dir(workspace)
    cal_bak = backup_dir / "calendar"
    if calendar_existed:
        stage = workspace / ".calendar.rollback-stage"
        previous = workspace / ".calendar.rollback-old"
        shutil.rmtree(stage, ignore_errors=True)
        if previous.exists():
            raise FileExistsError(f"发现上次回滚残留 {previous}，请先确认并清理后再试")
        for p in cal_bak.rglob("*"):
            if p.is_symlink():
                raise FileNotFoundError(f"备份含符号链接，拒绝恢复：{p}")
        shutil.copytree(cal_bak, stage, symlinks=True)
        if cal.exists():
            cal.rename(previous)
        try:
            stage.rename(cal)
        except BaseException:
            if not cal.exists() and previous.exists():
                previous.rename(cal)
            raise
        if previous.exists():
            shutil.rmtree(previous)
    elif cal.exists():
        shutil.rmtree(cal)

    # 回滚先清统一库索引并删兼容镜像；备份里曾有旧索引的再按备份还原镜像。
    state_db.clear_calendar_index(workspace)

    idx = index_path(workspace)
    idx_bak = backup_dir / "calendar-index.db.bak"
    if idx_bak.exists():
        _replace_from_backup(idx_bak, idx)
    elif idx.exists():
        idx.unlink()
        for suffix in ("-wal", "-shm"):
            side = Path(f"{idx}{suffix}")
            if side.exists():
                side.unlink()

    events_file = events.events_path(workspace)
    ev_bak = backup_dir / "events.json.bak"
    if ev_bak.exists():
        _replace_from_backup(ev_bak, events_file)
    elif events_file.exists():
        events_file.unlink()

    manifest["restored"] = True
    manifest_p.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return {"restored": True, "calendar_existed": calendar_existed, "backup_dir": str(backup_dir)}


# ---------------------------------------------------------------------------
# 日历索引（原 rtc_calindex.py 并入）：统一库派生缓存，可删可从 .ics 全量重建
# ---------------------------------------------------------------------------

INDEX_NAME = "calendar-index.db"

# 索引与直扫逐条比对时逐字段对齐的键；raw_json 另作整包对账。
_COMPARE_KEYS = (
    "uid",
    "kind",
    "start",
    "end",
    "rrule",
    "owner",
    "deadline",
    "status",
    "summary",
    "categories",
    "aliases",
    "tzid",
)


def index_path(workspace: Path) -> Path:
    """兼容镜像路径：``<workspace>/state/calendar-index.db``。"""
    return workspace / "state" / INDEX_NAME


def _year_of(iso: str) -> int:
    return datetime.fromisoformat(iso).year


def _source_events(workspace: Path) -> list[dict[str, Any]]:
    """索引灌入/对账的事件来源：已迁移读 JSC 账本，未迁移直扫 ``.ics``。"""
    import rtc_jscalendar_store as store

    if store.is_migrated(workspace):
        return store.load_catalog(workspace)
    return ics.load_all_events(workspace)


def _event_index_values(ev: dict[str, Any]) -> tuple[Any, ...]:
    """旧事件字典 → ``calendar_events`` / 镜像 ``events`` 的 17 列参数。"""
    return (
        str(ev["uid"]),
        ev.get("kind"),
        str(ev["start"]),
        str(ev.get("end") or ""),
        ev.get("rrule"),
        ev.get("owner"),
        ev.get("deadline"),
        ev.get("status"),
        ev.get("summary"),
        json.dumps(ev.get("categories") or [], ensure_ascii=False),
        json.dumps(ev.get("aliases") or [], ensure_ascii=False),
        ev.get("tzid"),
        ev.get("dtstamp"),
        str(ev.get("rev")) if ev.get("rev") is not None else None,
        str(ev.get("crossYear")) if ev.get("crossYear") else None,
        json.dumps(ev, ensure_ascii=False),
        _year_of(str(ev["start"])),
    )


_EVENT_COLS = (
    "uid, kind, start, end, rrule, owner, deadline, status, summary, "
    "categories, aliases, tzid, dtstamp, rev, cross_year, raw_json, source_year"
)


def _apply_index_changes(
    con: sqlite3.Connection,
    events_table: str,
    aliases_table: str,
    changed: list[dict[str, Any]],
    removed: list[str],
) -> None:
    """在单个连接里按 uid 删除旧行/别名并写入新行，不触碰未变更事件。"""
    affected = set(removed) | {str(ev["uid"]) for ev in changed}
    for uid in affected:
        con.execute(f"DELETE FROM {aliases_table} WHERE uid=?", (uid,))
        con.execute(f"DELETE FROM {events_table} WHERE uid=?", (uid,))
    params = ",".join("?" for _ in range(17))
    for ev in changed:
        con.execute(
            f"INSERT INTO {events_table} ({_EVENT_COLS}) VALUES ({params})",
            _event_index_values(ev),
        )
        uid = str(ev["uid"])
        for alias in ev.get("aliases") or []:
            con.execute(
                f"INSERT OR IGNORE INTO {aliases_table} (alias, uid) VALUES (?,?)",
                (str(alias), uid),
            )


def rebuild(workspace: Path) -> int:
    """从零扫描全部事件定义重建索引，返回灌入的事件条数。

    先在一个事务里清空统一库旧表再灌入；提交后把统一库同步到兼容镜像。
    旧索引损坏 / 删除都不影响真相层。
    """
    events_list = _source_events(workspace)
    con = state_db.calendar_write_connection(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM calendar_events")
        con.execute("DELETE FROM calendar_aliases")
        for ev in events_list:
            con.execute(
                f"INSERT INTO calendar_events ({_EVENT_COLS}) VALUES ({','.join('?' for _ in range(17))})",
                _event_index_values(ev),
            )
            for alias in ev.get("aliases") or []:
                con.execute(
                    "INSERT OR IGNORE INTO calendar_aliases (alias, uid) VALUES (?,?)",
                    (str(alias), str(ev["uid"])),
                )
        con.execute("COMMIT")
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()
    state_db.mirror_calendar_index(workspace)
    return len(events_list)


def update(workspace: Path, changed: list[dict[str, Any]], removed: list[str]) -> int:
    """只增量刷新变更事件的日历索引与兼容镜像，返回索引事件总数。

    与 ``rebuild`` 同一口径：统一库 ``calendar_*`` 表与兼容镜像在
    ``rtc.db`` 的 ``BEGIN IMMEDIATE`` 事务内同步更新；镜像缺失 / 被外部改动
    时回退全量 ``rebuild``，绝不把陈旧镜像标成已同步。
    """
    if not changed and not removed:
        return len(_source_events(workspace))
    mirror = index_path(workspace)
    con = state_db.prepare_write(workspace)
    tmp: Path | None = None
    try:
        con.execute("BEGIN IMMEDIATE")
        if not mirror.is_file() or state_db._mirror_changed(con, state_db.CALINDEX_REL, mirror):
            con.rollback()
            con.close()
            return rebuild(workspace)
        _apply_index_changes(con, "calendar_events", "calendar_aliases", changed, removed)
        fd, tmp_name = tempfile.mkstemp(dir=str(mirror.parent), prefix=".calendar-index.", suffix=".tmp")
        os.close(fd)
        tmp = Path(tmp_name)
        shutil.copyfile(mirror, tmp)
        mcon = sqlite3.connect(tmp)
        try:
            _apply_index_changes(mcon, "events", "aliases", changed, removed)
            mcon.commit()
        finally:
            mcon.close()
        os.replace(tmp, mirror)
        tmp = None
        state_db._mark_mirror(con, state_db.CALINDEX_REL, mirror)
        count = con.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0]
        con.execute("COMMIT")
        return int(count)
    except BaseException:
        with state_db._suppress_rollback(con):
            con.execute("ROLLBACK")
        raise
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        con.close()


def _row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    return cast("dict[str, Any]", json.loads(row["raw_json"]))


def _read_session(workspace: Path) -> tuple[sqlite3.Connection | None, bool]:
    """打开索引读连接：返回 (连接, 是否统一库)；都没有时连接为 None。"""
    return state_db.calendar_read_connection(workspace)


def all_events(workspace: Path) -> list[dict[str, Any]]:
    """从索引读全部事件；索引缺失 / 损坏时返回空列表（不抛栈）。"""
    con, unified = _read_session(workspace)
    if con is None:
        return []
    try:
        table = state_db.calendar_table(unified, "events")
        rows = con.execute(f"SELECT raw_json FROM {table} ORDER BY start, uid").fetchall()
        return [_row_to_event(r) for r in rows]
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        return []
    finally:
        con.close()


def get_event(workspace: Path, uid: str) -> dict[str, Any] | None:
    con, unified = _read_session(workspace)
    if con is None:
        return None
    try:
        table = state_db.calendar_table(unified, "events")
        row = con.execute(f"SELECT raw_json FROM {table} WHERE uid = ?", (uid,)).fetchone()
        return _row_to_event(row) if row else None
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        return None
    finally:
        con.close()


def events_for_year(workspace: Path, year: int) -> list[dict[str, Any]]:
    con, unified = _read_session(workspace)
    if con is None:
        return []
    try:
        table = state_db.calendar_table(unified, "events")
        rows = con.execute(
            f"SELECT raw_json FROM {table} WHERE source_year = ? ORDER BY start, uid",
            (year,),
        ).fetchall()
        return [_row_to_event(r) for r in rows]
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        return []
    finally:
        con.close()


def find_uid(workspace: Path, alias: str) -> str | None:
    con, unified = _read_session(workspace)
    if con is None:
        return None
    try:
        table = state_db.calendar_table(unified, "aliases")
        row = con.execute(f"SELECT uid FROM {table} WHERE alias = ?", (alias,)).fetchone()
        return str(row[0]) if row else None
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        return None
    finally:
        con.close()


def diff_with_source(workspace: Path) -> list[str]:
    """比对索引与直扫 ``.ics``，返回不一致描述列表；空列表 = 逐条一致。"""
    source = {str(ev["uid"]): ev for ev in _source_events(workspace)}
    indexed = {str(ev["uid"]): ev for ev in all_events(workspace)}
    problems: list[str] = []

    for uid in sorted(set(indexed) - set(source)):
        problems.append(f"索引存在但 .ics 缺失（陈旧记录，以 .ics 为准）：{uid}")
    for uid in sorted(set(source) - set(indexed)):
        problems.append(f".ics 存在但索引缺失（需 rebuild）：{uid}")
    for uid in sorted(set(source) & set(indexed)):
        s, i = source[uid], indexed[uid]
        for key in _COMPARE_KEYS:
            if s.get(key) != i.get(key):
                problems.append(f"{uid} 字段 {key} 不一致：索引={i.get(key)!r}，.ics={s.get(key)!r}")
    return problems


def warn_stale(workspace: Path) -> None:
    """发现索引与 ``.ics`` 不一致时往 stderr 留一行可读告警；不修复、不反写真相。"""
    problems = diff_with_source(workspace)
    for problem in problems:
        print(f"calindex: 索引与 .ics 不一致，以 .ics 为准 —— {problem}", file=sys.stderr)


# ---------------------------------------------------------------------------
# JSCalendar 迁移（原 rtc_jscalendar_migrate.py 并入，#182 P4）：旧目录真相 → JSC 对象账本
# ---------------------------------------------------------------------------

EVENTS_REL = Path("state") / "events.json"
CAL_DIR_REL = Path("calendar")


def _jsc_read_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _legacy_sources(workspace: Path) -> list[Path]:
    """需要归档的旧真相文件：影子账本 + 整年 .ics 导出层。"""
    sources: list[Path] = []
    events_path = workspace / EVENTS_REL
    if events_path.exists():
        sources.append(events_path)
    cal_dir = workspace / CAL_DIR_REL
    if cal_dir.exists():
        sources.extend(sorted(p for p in cal_dir.glob("*.ics") if p.is_file()))
    return sources


def _catalog_legacy(workspace: Path) -> list[dict[str, Any]]:
    """读待迁移事件：已迁移工作区读当前 JSCalendar 账本，不回头读归档旧层。

    未迁移时沿用旧口径：优先 .ics 真相层，缺省回退影子账本。
    """
    if store.is_migrated(workspace):
        return store.load_catalog(workspace)
    if ics.calendar_dir(workspace).exists():
        return ics.load_all_events(workspace)
    return events.all_events(events.load_events(workspace))


def _routine_timezone(workspace: Path) -> str:
    routine = _jsc_read_json(workspace / Path("rules") / "routines.json") or {}
    tz = str(routine.get("timezone") or "").strip()
    return tz or "Asia/Shanghai"


def _rel_posix(path: Path, workspace: Path) -> str:
    """workspace 内相对路径，统一用 POSIX 斜杠（跨平台一致）。"""
    return path.relative_to(workspace).as_posix()


def jsc_plan_migration(workspace: Path) -> dict[str, Any]:
    """只读计划：算出将迁移的事件与将归档的旧文件，不写盘。"""
    legacy = _catalog_legacy(workspace)
    sources = _legacy_sources(workspace)
    archived = [
        {"source": _rel_posix(p, workspace), "sha256": _sha256(p), "exists": p.exists()} for p in sources
    ]
    return {
        "dryRun": True,
        "legacyEvents": len(legacy),
        "jscEvents": len(legacy),
        "archived": archived,
        "migrated": store.is_migrated(workspace),
    }


def _load_manifest(workspace: Path) -> dict[str, Any]:
    path = store.manifest_path(workspace)
    data = _jsc_read_json(path)
    return data if isinstance(data, dict) else {"entries": []}


def _save_manifest(workspace: Path, manifest: dict[str, Any]) -> None:
    path = store.manifest_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    path.write_text(payload, encoding="utf-8", newline="\n")


def jsc_apply_migration(workspace: Path, *, dry_run: bool = False) -> dict[str, Any]:
    """投影旧目录事件到 JSC 账本，并归档旧真相文件。

    ``dry_run=True`` 只返回计划，不写任何文件。已迁移工作区重跑不改写账本，
    仅补拷缺失的归档来源并刷新归档清单，保留迁移后的编辑与新增事件。
    """
    plan = jsc_plan_migration(workspace)
    if dry_run:
        return plan

    already_migrated = store.is_migrated(workspace)
    legacy = _catalog_legacy(workspace)
    time_zone = _routine_timezone(workspace)

    if already_migrated:
        # 已迁移：当前 JSCalendar 账本才是真相，重跑只补归档，绝不拿旧 .ics / 旧影子
        # 重建覆盖迁移后的编辑。
        converted = len(legacy)
    else:
        envelope = store.empty_envelope()
        converted = 0
        for old in legacy:
            try:
                jsc_event = store.legacy_to_jsc(old, time_zone=time_zone)
            except Exception:
                # 单条投影失败不阻断整批；坏对象不进真相层，留痕到审计由调用方补。
                continue
            store.upsert_event(envelope, jsc_event)
            converted += 1
        store.save_store(workspace, envelope)

    # 归档：复制不删除；已在 manifest 里的来源跳过，保证幂等。
    manifest = _load_manifest(workspace)
    entries: list[dict[str, Any]] = list(manifest.get("entries") or [])
    seen = {e["source"] for e in entries}
    legacy_root = store.legacy_dir(workspace)

    for source in _legacy_sources(workspace):
        rel = _rel_posix(source, workspace)
        if rel in seen:
            continue
        target = legacy_root / source.relative_to(workspace)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        entries.append(
            {
                "source": rel,
                "sha256": _sha256(source),
                "archived": target.relative_to(workspace).as_posix(),
                "archivedAt": rtc_clock.now().astimezone().isoformat(),
            }
        )
        seen.add(rel)

    manifest["entries"] = entries
    manifest["migratedAt"] = rtc_clock.now().astimezone().isoformat()
    manifest["version"] = 1
    _save_manifest(workspace, manifest)

    return {
        "dryRun": False,
        "legacyEvents": len(legacy),
        "jscEvents": converted,
        "archived": [
            {"source": e["source"], "archived": e["archived"], "sha256": e["sha256"]} for e in entries
        ],
        "migrated": True,
    }


def jsc_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Migrate legacy catalog to JSCalendar ledger (#182 P4)")
    parser.add_argument("--workspace", required=True, help="工作区目录")
    parser.add_argument("--apply", action="store_true", help="真跑；缺省为 dry-run")
    args = parser.parse_args(argv)

    workspace = Path(args.workspace).resolve()
    report = jsc_apply_migration(workspace, dry_run=not args.apply)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rtc_migrate", description="L2 P1 迁移骨架：旧窗口投影到事件影子账本")
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--backup-dir", help="真跑前备份目录；缺省 <workspace>/state/migrate-backup")
    ap.add_argument("--apply", action="store_true", help="真跑；默认 dry-run 只打印计划")
    ap.add_argument("--rollback", metavar="BACKUP_DIR", help="按备份目录恢复影子账本 / .ics")
    ap.add_argument(
        "--to-ics",
        action="store_true",
        help="P2：迁移到 .ics 源真相 + 索引（默认仍投影 events.json 影子账本）",
    )
    ap.add_argument(
        "--jsc",
        action="store_true",
        help="#182 P4：旧目录真相 → JSCalendar 对象账本迁移（原 rtc_jscalendar_migrate.py 入口）",
    )
    ap.add_argument("--as-of", help="模板级投影参考日 YYYY-MM-DD（默认今天）")
    args = ap.parse_args(argv)

    workspace = Path(args.workspace)
    try:
        as_of = date.fromisoformat(args.as_of) if args.as_of else None
        if args.jsc:
            # --jsc：原 rtc_jscalendar_migrate.py 入口；--apply 真跑，缺省 dry-run。
            result = jsc_apply_migration(workspace.resolve(), dry_run=not args.apply)
        elif args.to_ics:
            backup_dir = Path(args.backup_dir) if args.backup_dir else workspace / "state" / "migrate-backup"
            if args.rollback:
                result = rollback_ics(workspace, Path(args.rollback))
            elif args.apply:
                result = apply_migration_to_ics(workspace, backup_dir, as_of=as_of)
            else:
                result = plan_migration_to_ics(workspace, as_of=as_of)
        elif args.rollback:
            result = rollback(workspace, Path(args.rollback))
        else:
            backup_dir = Path(args.backup_dir) if args.backup_dir else workspace / "state" / "migrate-backup"
            if args.apply:
                result = apply_migration(workspace, backup_dir, as_of=as_of)
            else:
                result = plan_migration(workspace, as_of=as_of)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as e:
        print(f"rtc_migrate: {e}", file=sys.stderr)
        return 3
    except rtc_clock.ClockUnavailable as e:
        print(f"rtc_migrate: 拒绝使用本机时间：外部 NTP 不可用（{e}）", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
