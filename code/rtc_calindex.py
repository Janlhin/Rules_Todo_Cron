#!/usr/bin/env python3
"""rtc_calindex.py — L2 P2 日历索引：统一库派生缓存，可删可从 .ics 全量重建。

分工（与 ``docs/architecture.md`` §5 同一口径）：

- **源真相**：``<workspace>/calendar/<YYYY>.ics``（RFC 5545 纯文本，跨代可读）。
- **本索引**：派生索引数据收进统一库 ``<workspace>/state/rtc.db`` 的
  ``calendar_events`` / ``calendar_aliases`` 表；``<workspace>/state/calendar-index.db``
  只是留给旧测试 / 外部脚本只读的**兼容镜像**。删掉整个索引，``rebuild()`` 能从
  全部 ``.ics`` 零成本重建（先落统一库，再同步镜像）。
- **冲突口径**：索引与 ``.ics`` 不一致时**以 ``.ics`` 为准**；查询路径发现索引
  里有、``.ics`` 里没有的陈旧记录，只剔除并往 stderr 留一行可读告警，不反向
  改写 ``.ics``（沿用「派生永不反向写入真相」硬规则）。

纯标准库；不在 ``plan`` / ``due`` / ``ack`` 热路径上。
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import rtc_db as state_db
import rtc_ics as ics

INDEX_NAME = "calendar-index.db"

__all__ = [
    "INDEX_NAME",
    "index_path",
    "rebuild",
    "all_events",
    "get_event",
    "events_for_year",
    "find_uid",
    "diff_with_source",
    "warn_stale",
]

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


def rebuild(workspace: Path) -> int:
    """从零扫描全部事件定义重建索引，返回灌入的事件条数。

    先在一个事务里清空统一库旧表再灌入；提交后把统一库同步到兼容镜像。
    旧索引损坏 / 删除都不影响真相层。
    """
    events = _source_events(workspace)
    con = state_db.calendar_write_connection(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM calendar_events")
        con.execute("DELETE FROM calendar_aliases")
        for ev in events:
            uid = str(ev["uid"])
            con.execute(
                """INSERT INTO calendar_events
                   (uid, kind, start, end, rrule, owner, deadline, status, summary,
                    categories, aliases, tzid, dtstamp, rev, cross_year, raw_json, source_year)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    uid,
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
                ),
            )
            for alias in ev.get("aliases") or []:
                con.execute(
                    "INSERT OR IGNORE INTO calendar_aliases (alias, uid) VALUES (?,?)",
                    (str(alias), uid),
                )
        con.execute("COMMIT")
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()
    state_db.mirror_calendar_index(workspace)
    return len(events)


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
