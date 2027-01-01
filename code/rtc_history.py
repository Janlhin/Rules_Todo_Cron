"""执行历史的唯一真相源：统一账本 ``state/rtc.db``，旧 ``state/history.db`` 为兼容镜像。

现在的历史靠两层：`state/alarms.json` 里 14 天的摘要 + `state/schedule/*.json` 快照。
删了 schedule 目录，这些天就查不到了；快照还只是「文件在就一定在」的运气。
这个模块把四张表落进 SQLite：

    windows    窗口定义（跨天不变）
    daily      每天每个窗口的执行结果
    checklist  清单项的逐日打勾状态
    events     所有状态迁移的审计轨迹

写入方是 plan / due / ack / check / postpone / cancel / complete / disable /
enable —— 它们各自在自己成功之后调 `sync_state()` 与 `log_event()`。
迁移期快照仍然照旧生成（人读、可 diff），但它不再是唯一的历史来源。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

import rtc_clock
import rtc_core as core
import rtc_db as state_db

# 窗口类型集合，与 contract/alarm-state.schema.json 的 window.type enum 一一对应；
# 不新造类型名（cancelled 是覆盖在类型之上的粘性状态，不是类型）。
WINDOW_TYPES: tuple[str, ...] = ("fixed", "oneoff", "appointment")


def escape_like(value: str) -> str:
    """把用户输入转成 SQLite LIKE 的字面量：% 与 _ 不再当通配符。"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def history_db() -> Path:
    """旧兼容镜像路径（旧测试 / 外部脚本直接只读它）。"""
    return core.WORKSPACE / "state" / "history.db"


def _read() -> tuple[sqlite3.Connection | None, bool]:
    """只读连接：返回 (连接, 是否统一库)；两边都没有时连接为 None。"""
    return state_db.history_read_connection(core.WORKSPACE)


def _htab(unified: bool, name: str) -> str:
    return state_db.history_table(unified, name)


def _connect() -> sqlite3.Connection:
    """统一库可写连接；旧 history.db 被外部直接改过会先收编进来。"""
    return state_db.history_write_connection(core.WORKSPACE)


def _mirror_history() -> None:
    """写库提交并关闭后，把统一库同步回旧 history.db 兼容镜像。"""
    state_db.mirror_history(core.WORKSPACE)


def routine_id(routine: dict[str, Any] | None) -> str:
    """时刻表的稳定身份。老文件没有顶层 id 时给一个固定占位，不编随机值。"""
    value = str((routine or {}).get("id") or "").strip()
    return value or "default"


def _hhmm(iso: str | None) -> str:
    return (iso or "")[11:16] or (iso or "")


def sync_state(state: dict[str, Any], routine: dict[str, Any] | None = None) -> None:
    """把当天状态灌进 DB。幂等：同一份状态重复同步结果相同。"""
    if not state:
        return
    day = str(state.get("planDate") or "")
    if not day:
        return
    rid = routine_id(routine)
    windows_t = _htab(True, "windows")
    daily_t = _htab(True, "daily")
    checklist_t = _htab(True, "checklist")
    con = _connect()
    try:
        for w in state.get("windows") or []:
            con.execute(
                f"""INSERT INTO {windows_t} (window_id, routine_id, label, start, end,
                       interval_min, one_off, valid_from, valid_until, first_seen, last_seen)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(window_id) DO UPDATE SET
                     label=excluded.label, start=excluded.start, end=excluded.end,
                     interval_min=excluded.interval_min, one_off=excluded.one_off,
                     valid_from=excluded.valid_from, valid_until=excluded.valid_until,
                     last_seen=excluded.last_seen""",
                (
                    w["id"],
                    rid,
                    w.get("label") or w["id"],
                    _hhmm(w.get("start")),
                    _hhmm(w.get("end")),
                    int(w.get("intervalMin") or 1),
                    1 if w.get("oneOff") else 0,
                    w.get("validFrom"),
                    w.get("validUntil"),
                    day,
                    day,
                ),
            )
            con.execute(
                f"""INSERT INTO {daily_t} (
                        date, window_id, label, type, expect, fired, acked_at, missed, state)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(date, window_id) DO UPDATE SET
                     label=excluded.label, type=excluded.type, expect=excluded.expect,
                     fired=excluded.fired, acked_at=excluded.acked_at, missed=excluded.missed,
                     state=excluded.state""",
                (
                    day,
                    w["id"],
                    w.get("label") or w["id"],
                    w.get("type"),
                    int(w.get("expectFires") or 0),
                    int(w.get("fireCount") or 0),
                    w.get("ackedAt"),
                    w.get("missedReason"),
                    str(w.get("state") or "pending"),
                ),
            )
            items = w.get("checklist") or []
            done = {str(x) for x in (w.get("checked") or [])}
            for idx, item in enumerate(items, start=1):
                item_id = str(item.get("id") if isinstance(item, dict) else item)
                label = str(item.get("label") if isinstance(item, dict) else item)
                # Phase 2 之前勾选里存的是序号（"1"），之后是稳定 id；两者都认，
                # 免得换语义那天历史里出现「明明勾了却记成没勾」。
                hit = item_id in done or str(idx) in done or label in done
                con.execute(
                    f"""INSERT INTO {checklist_t} (date, window_id, item_id, item_label, ordinal, checked_at)
                       VALUES (?,?,?,?,?,?)
                       ON CONFLICT(date, window_id, item_id) DO UPDATE SET
                         item_label=excluded.item_label, ordinal=excluded.ordinal,
                         checked_at=COALESCE(excluded.checked_at, {checklist_t}.checked_at)""",
                    (day, w["id"], item_id, label, idx, day if hit else None),
                )
        con.commit()
    finally:
        con.close()
    _mirror_history()


def log_event(
    kind: str,
    window_id: str,
    *,
    ts: datetime | None = None,
    day: str | None = None,
    item_id: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    note: str | None = None,
    actor: str = "system",
    source: str = "cli",
) -> None:
    """记一条事件。审计不参与判定，写失败也只是少一条轨迹，不该让命令失败。

    actor: 谁做的——user / model / external / system（默认 system，兼容老调用）
    source: 从哪来——cli / wechat / mcp / cron（默认 cli）
    """
    stamp = (ts or rtc_clock.utcnow()).isoformat()
    events_t = _htab(True, "events")
    con = _connect()
    try:
        cols_sql = "ts, date, window_id, item_id, kind, from_date, to_date, note, actor, source"
        cur = con.execute(
            f"""INSERT INTO {events_t} ({cols_sql})
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (stamp, day, window_id, item_id, kind, from_date, to_date, note, actor, source),
        )
        row_id = cur.lastrowid
        con.commit()
    finally:
        con.close()
    state_db.mirror_history_event(
        core.WORKSPACE,
        {
            "id": row_id,
            "ts": stamp,
            "date": day,
            "window_id": window_id,
            "item_id": item_id,
            "kind": kind,
            "from_date": from_date,
            "to_date": to_date,
            "note": note,
            "actor": actor,
            "source": source,
        },
    )


def rows_for_day(day: str) -> list[dict[str, Any]]:
    con, unified = _read()
    if con is None:
        return []
    try:
        daily_t = _htab(unified, "daily")
        cur = con.execute(
            f"""SELECT date, window_id, label, type, expect, fired, acked_at, missed, state
               FROM {daily_t} WHERE date=? ORDER BY window_id""",
            (day,),
        )
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r, strict=False)) for r in cur.fetchall()]
    finally:
        con.close()


def rows_for_range(start: str, end: str) -> list[dict[str, Any]]:
    con, unified = _read()
    if con is None:
        return []
    try:
        daily_t = _htab(unified, "daily")
        cur = con.execute(
            f"""SELECT date, window_id, label, type, expect, fired, acked_at, missed, state
               FROM {daily_t} WHERE date BETWEEN ? AND ? ORDER BY date, window_id""",
            (start, end),
        )
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r, strict=False)) for r in cur.fetchall()]
    finally:
        con.close()


def events(
    window_id: str | None = None, since: str | None = None, until: str | None = None
) -> list[dict[str, Any]]:
    con, unified = _read()
    if con is None:
        return []
    events_t = _htab(unified, "events")
    sql = (
        f"SELECT ts, date, window_id, item_id, kind, from_date, to_date, note, actor, source "
        f"FROM {events_t} WHERE 1=1"
    )
    params: list[str] = []
    if window_id:
        sql += " AND window_id=?"
        params.append(window_id)
    if since:
        sql += " AND ts>=?"
        params.append(since)
    if until:
        sql += " AND ts<=?"
        params.append(until)
    sql += " ORDER BY id"
    try:
        cur = con.execute(sql, params)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r, strict=False)) for r in cur.fetchall()]
    finally:
        con.close()


def events_readonly() -> list[dict[str, Any]]:
    """只读打开历史库查 events；库不存在 / 读不动时返回空列表。

    与 ``events()`` 不同：这条路径**绝不**建库、不跑 DDL、不写 WAL——供
    ``status --context`` 这类每轮只读入口使用，避免把空工作区戳出一个 history.db。
    """
    try:
        con, unified = _read()
        if con is None:
            return []
        events_t = _htab(unified, "events")
        try:
            cur = con.execute(
                f"SELECT ts, date, window_id, item_id, kind, from_date, to_date, note, actor, source "
                f"FROM {events_t} ORDER BY id"
            )
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r, strict=False)) for r in cur.fetchall()]
        finally:
            con.close()
    except sqlite3.Error:
        return []


def has_day(day: str) -> bool:
    return bool(rows_for_day(day))


def window_matches(row: dict[str, Any], query: str | None, kind: str | None) -> bool:
    """关键词 + 类型的 AND 过滤。

    `query` 是大小写不敏感的子串匹配，中文按原字符匹配、不分词；`kind` 按窗口类型
    精确匹配。两个条件都给时必须同时命中。
    """
    if kind and str(row.get("type") or "") != kind:
        return False
    if query:
        hay = " ".join(str(row.get(k) or "") for k in ("window_id", "label", "missed")).lower()
        if query.lower() not in hay:
            return False
    return True


def results_from_rows(
    rows: list[dict[str, Any]], query: str | None = None, kind: str | None = None
) -> dict[str, Any]:
    """把 daily 行整理成快照 `results` 形状（单日查询与区间查询共用）。

    只有「真的有结果」的窗口才算：计划刚生成、一条都没响的 pending 行不算——
    否则 history 会把「今天还没发生」说成一堆「没响成」。
    """
    out = {}
    for row in rows:
        if (
            int(row["fired"] or 0) == 0
            and row["acked_at"] is None
            and row["missed"] is None
            and row["state"] == "pending"
        ):
            continue
        if not window_matches(row, query, kind):
            continue
        out[row["window_id"]] = {
            "state": row["state"],
            "fires": row["fired"],
            "ackedAt": row["acked_at"],
            "missedReason": row["missed"],
            "label": row["label"],
        }
    return out


def results_for_day(day: str, query: str | None = None, kind: str | None = None) -> dict[str, Any]:
    """按快照 `results` 的形状返回某天的结果，供 history 命令直接复用渲染。"""
    return results_from_rows(rows_for_day(day), query, kind)


def days_in_month(month: str) -> list[str]:
    con, unified = _read()
    if con is None:
        return []
    try:
        daily_t = _htab(unified, "daily")
        cur = con.execute(
            f"SELECT DISTINCT date FROM {daily_t} WHERE substr(date, 1, 7) = ? ORDER BY date",
            (month,),
        )
        return [r[0] for r in cur.fetchall()]
    finally:
        con.close()


def stats(
    group_by: str = "window",
    missed_only: bool = False,
    query: str | None = None,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    """按窗口 / 日期 / 月份聚合：响了多少次、确认多少、漏多少。

    `query` / `kind` 是 AND 过滤，先在底层 daily 行上筛掉再聚合；输出行形状不变。
    """
    key = {"window": "window_id", "date": "date", "month": "substr(date, 1, 7)"}.get(group_by)
    if key is None:
        raise ValueError(f"不认识的分组 {group_by}")
    clauses: list[str] = []
    params: list[str] = []
    if missed_only:
        clauses.append(
            "(missed IS NOT NULL OR (fired < expect AND state NOT IN ('skipped','cancelled','postponed')))"
        )
    if kind:
        clauses.append("type = ?")
        params.append(kind)
    if query:
        clauses.append("LOWER(window_id || ' ' || label || COALESCE(missed, '')) LIKE ? ESCAPE '\\'")
        params.append(f"%{escape_like(query.lower())}%")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    con, unified = _read()
    if con is None:
        return []
    daily_t = _htab(unified, "daily")
    sql = f"""SELECT {key} AS grp,
                     COUNT(*) AS days,
                     SUM(expect) AS expect,
                     SUM(fired) AS fired,
                     SUM(CASE WHEN acked_at IS NOT NULL THEN 1 ELSE 0 END) AS acked,
                     SUM(CASE WHEN missed IS NOT NULL THEN 1 ELSE 0 END) AS missed
              FROM {daily_t}{where}
              GROUP BY grp ORDER BY grp"""
    try:
        cur = con.execute(sql, params)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r, strict=False)) for r in cur.fetchall()]
    finally:
        con.close()


def backfill_from_snapshots() -> int:
    """把已有的 schedule/*.json 灌进 DB——老工作区第一次跑 plan 时用，历史不丢。"""
    if not core.SCHEDULE_DIR.exists():
        return 0
    filled = 0
    windows_t = _htab(True, "windows")
    daily_t = _htab(True, "daily")
    con = _connect()
    try:
        for path in sorted(core.SCHEDULE_DIR.glob("*.json")):
            try:
                snap = core.load_json(path)
            except (ValueError, TypeError, OSError):
                continue
            if not isinstance(snap, dict):
                continue
            day = str(snap.get("date") or path.stem)
            for w in snap.get("windows") or []:
                con.execute(
                    f"""INSERT INTO {windows_t} (window_id, routine_id, label, start, end,
                           interval_min, one_off, valid_from, valid_until, first_seen, last_seen)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(window_id) DO NOTHING""",
                    (
                        w["id"],
                        "default",
                        w.get("label") or w["id"],
                        _hhmm(w.get("start")),
                        _hhmm(w.get("end")),
                        int(w.get("intervalMin") or 1),
                        1 if w.get("oneOff") else 0,
                        w.get("validFrom"),
                        w.get("validUntil"),
                        day,
                        day,
                    ),
                )
                result = (snap.get("results") or {}).get(w["id"]) or {}
                con.execute(
                    f"""INSERT INTO {daily_t} (date, window_id, label, expect, fired, acked_at, missed, state)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(date, window_id) DO NOTHING""",
                    (
                        day,
                        w["id"],
                        w.get("label") or w["id"],
                        int(w.get("expectFires") or 0),
                        int(result.get("fires") or 0),
                        result.get("ackedAt"),
                        result.get("missedReason"),
                        str(result.get("state") or "pending"),
                    ),
                )
            filled += 1
        con.commit()
    finally:
        con.close()
    _mirror_history()
    return filled


def import_state_history(state: dict[str, Any], routine: dict[str, Any] | None = None) -> None:
    """`state.alarms.json` 里那 14 天的摘要也进 DB——它是老工作区唯一的历史。"""
    if not state:
        return
    rid = routine_id(routine)
    windows_t = _htab(True, "windows")
    daily_t = _htab(True, "daily")
    con = _connect()
    try:
        for h in state.get("history") or []:
            day = str(h.get("date") or "")
            if not day:
                continue
            wid = str(h.get("id") or "")
            if not wid:
                continue
            con.execute(
                f"""INSERT INTO {windows_t} (window_id, routine_id, label, start, end,
                       interval_min, one_off, valid_from, valid_until, first_seen, last_seen)
                   VALUES (?,?,?,?,?,?,0,NULL,NULL,?,?)
                   ON CONFLICT(window_id) DO NOTHING""",
                (wid, rid, h.get("label") or wid, "", "", 1, day, day),
            )
            con.execute(
                f"""INSERT INTO {daily_t} (date, window_id, label, expect, fired, acked_at, missed, state)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(date, window_id) DO NOTHING""",
                (
                    day,
                    wid,
                    h.get("label") or wid,
                    int(h.get("expect") or 0),
                    int(h.get("fires") or 0),
                    h.get("ackedAt"),
                    h.get("missedReason"),
                    str(h.get("state") or "missed"),
                ),
            )
        con.commit()
    finally:
        con.close()
    _mirror_history()
