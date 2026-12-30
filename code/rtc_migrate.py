#!/usr/bin/env python3
"""rtc_migrate.py — L2 P1 迁移骨架：旧窗口 → 事件影子账本。

定位：**只做投影落盘，不改旧真相源**。``rules/routines.json`` 与
``state/alarms.json`` 全程只读；产出物是派生影子副本 ``state/events.json``
（口径见 ``contract/event.schema.json`` 头注，P2 起 ``.ics`` 为准）。

四条硬性质：

- **默认 dry-run**：不带 ``--apply`` 只打印将做什么，不写任何文件。
- **写前备份**：真跑前把现有影子账本（及旧文件快照）拷到备份目录，manifest 留哈希。
- **幂等**：旧 id / uid 已存在的事件原样跳过，重跑不产生第二份、不换 uid。
- **可回滚**：``--rollback <备份目录>`` 按 manifest 恢复影子账本；迁移前没有影子
  账本的，回滚时删除本次产物。

本脚本是离线迁移工具，**不在** ``plan`` / ``due`` 热路径上；纯标准库。

用法：

    python rtc_migrate.py --workspace <dir>                      # dry-run
    python rtc_migrate.py --workspace <dir> --backup-dir <dir> --apply
    python rtc_migrate.py --workspace <dir> --rollback <备份目录>
    python rtc_migrate.py --workspace <dir> --as-of 2026-11-28  # 模板投影参考日
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rtc_calindex as calindex  # noqa: E402
import rtc_clock  # noqa: E402
import rtc_db as state_db  # noqa: E402
import rtc_events as events  # noqa: E402
import rtc_ics as ics  # noqa: E402

__all__ = [
    "plan_migration",
    "apply_migration",
    "rollback",
    "plan_migration_to_ics",
    "apply_migration_to_ics",
    "rollback_ics",
    "rebuild_shadow_from_ics",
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

    idx = calindex.index_path(workspace)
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
    indexed = calindex.rebuild(workspace)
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

    idx = calindex.index_path(workspace)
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
    ap.add_argument("--as-of", help="模板级投影参考日 YYYY-MM-DD（默认今天）")
    args = ap.parse_args(argv)

    workspace = Path(args.workspace)
    try:
        as_of = date.fromisoformat(args.as_of) if args.as_of else None
        if args.to_ics:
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
