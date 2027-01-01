#!/usr/bin/env python3
"""统一状态账本：``<workspace>/state/rtc.db``（SQLite 多表，唯一状态真相）。

按领域分表：

- ``alarm_slots``：当天 / 次日运行账本（完整 JSON 保真）；
- ``intents``：取消 / 确认意图；
- ``schedule_snapshots``：每日计划快照；
- ``delivery_receipts``：投递回执；
- ``audit_events``：只追加审计流；
- ``time_read_events``：时基回读留痕；
- ``events`` / ``event_aliases``：JSCalendar 对象模型（完整对象保存在 raw_json）；
- ``tasks``：待办（tasks.md 仍是导出视图）；
- ``history_*``：执行历史四张表（events 改名 history_events，避免与 JSC 对象表重名）；
- ``metrics_*``：统计索引。

口径（D-030）：

- ``rtc.db`` 是唯一状态真相；``alarms.json`` / ``alarms.next.json`` /
  ``intents.json`` / ``schedule/*.json`` / ``delivery.log`` / ``audit.jsonl``
  / ``time-read.jsonl`` 等旧镜像停写停读，不再有镜像指纹与外部改动收编机制。
- 只读命令不建库、不跑 DDL、不写 WAL sidecar。
- 数据库用默认 DELETE journal，提交后不留 ``-wal/-shm``，只读连接不会改字节。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
from collections.abc import Callable, Iterable
from datetime import date
from pathlib import Path
from typing import Any, TypeVar, cast

DB_REL = Path("state") / "rtc.db"
SCHEMA_VERSION = 1

JSC_REL = Path("state") / "jscalendar.json"
TASKS_REL = Path("state") / "tasks.db"
HISTORY_REL = Path("state") / "history.db"
METRICS_REL = Path("state") / "metrics.db"

TASKS_COLUMNS = (
    "id",
    "title",
    "due_date",
    "start_time",
    "end_time",
    "category",
    "status",
    "done_ts",
    "source",
    "created_ts",
    "updated_ts",
)

HISTORY_TABLES = {
    "windows": "history_windows",
    "daily": "history_daily",
    "checklist": "history_checklist",
    "events": "history_events",
}
METRICS_TABLES = {"daily": "metrics_daily", "schedule": "metrics_schedule"}

_T = TypeVar("_T")


class ConflictError(Exception):
    """CAS 校验失败（rev / digest 已变）。核心层会翻成 ``rtc_core.Conflict``。"""


# --------------------------------------------------------------------------- #
# 路径 / 连接 / schema
# --------------------------------------------------------------------------- #


def db_path(workspace: Path) -> Path:
    return workspace / DB_REL


def _state_dir(workspace: Path) -> Path:
    d = workspace / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _ro_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro"


def connect(workspace: Path, *, write: bool = False) -> sqlite3.Connection | None:
    """打开 rtc.db。只读时库不存在返回 None；写连接会自动建 schema。"""
    path = db_path(workspace)
    if not write:
        if not path.is_file():
            return None
        try:
            con = sqlite3.connect(_ro_uri(path), uri=True, timeout=5.0)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA busy_timeout=5000")
            return con
        except sqlite3.Error:
            return None
    _state_dir(workspace)
    con = sqlite3.connect(path, timeout=10.0, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=10000")
    con.execute("PRAGMA foreign_keys=ON")
    ensure_schema(con)
    return con


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alarm_slots (
    slot TEXT PRIMARY KEY CHECK (slot IN ('current', 'next')),
    rev INTEGER,
    plan_date TEXT,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS intents (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    window_id TEXT NOT NULL,
    date TEXT NOT NULL,
    requested_at TEXT,
    payload TEXT NOT NULL,
    UNIQUE (kind, window_id, date)
);

CREATE TABLE IF NOT EXISTS schedule_snapshots (
    date TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT,
    window TEXT,
    target TEXT,
    result TEXT,
    error TEXT,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_delivery_at ON delivery_receipts(at);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT,
    action TEXT,
    target TEXT,
    actor TEXT,
    source TEXT,
    reason TEXT,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_target ON audit_events(target, id);

CREATE TABLE IF NOT EXISTS time_read_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT,
    source TEXT,
    value TEXT,
    stale_ms INTEGER,
    caller TEXT,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_time_read_at ON time_read_events(at);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    due_date TEXT,
    start_time TEXT,
    end_time TEXT,
    category TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('open', 'done', 'skipped')),
    done_ts TEXT,
    source TEXT NOT NULL DEFAULT 'tasks.md',
    created_ts TEXT NOT NULL,
    updated_ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_due ON tasks(due_date, status);

CREATE TABLE IF NOT EXISTS events (
    uid TEXT PRIMARY KEY,
    kind TEXT,
    start TEXT,
    end TEXT,
    time_zone TEXT,
    title TEXT,
    status TEXT,
    raw_json TEXT NOT NULL,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_start ON events(start);

CREATE TABLE IF NOT EXISTS event_aliases (
    alias TEXT NOT NULL,
    uid TEXT NOT NULL,
    PRIMARY KEY (alias, uid)
);

CREATE TABLE IF NOT EXISTS history_windows (
    window_id TEXT PRIMARY KEY,
    routine_id TEXT NOT NULL,
    label TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    interval_min INTEGER NOT NULL,
    one_off INTEGER NOT NULL DEFAULT 0,
    valid_from TEXT,
    valid_until TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS history_daily (
    date TEXT NOT NULL,
    window_id TEXT NOT NULL,
    label TEXT NOT NULL,
    type TEXT,
    expect INTEGER NOT NULL,
    fired INTEGER NOT NULL DEFAULT 0,
    acked_at TEXT,
    missed TEXT,
    state TEXT NOT NULL,
    PRIMARY KEY (date, window_id)
);
CREATE INDEX IF NOT EXISTS idx_history_daily_date ON history_daily(date);

CREATE TABLE IF NOT EXISTS history_checklist (
    date TEXT NOT NULL,
    window_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    item_label TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    checked_at TEXT,
    PRIMARY KEY (date, window_id, item_id)
);
CREATE INDEX IF NOT EXISTS idx_history_checklist_item ON history_checklist(item_id, date);

CREATE TABLE IF NOT EXISTS history_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    date TEXT,
    window_id TEXT NOT NULL,
    item_id TEXT,
    kind TEXT NOT NULL,
    from_date TEXT,
    to_date TEXT,
    note TEXT,
    actor TEXT NOT NULL DEFAULT 'system',
    source TEXT NOT NULL DEFAULT 'cli'
);
CREATE INDEX IF NOT EXISTS idx_history_events_window ON history_events(window_id, date);

CREATE TABLE IF NOT EXISTS metrics_daily (
    date TEXT NOT NULL,
    window TEXT NOT NULL,
    label TEXT,
    expect INTEGER NOT NULL,
    fired INTEGER NOT NULL,
    acked_at TEXT,
    missed TEXT,
    PRIMARY KEY (date, window)
);

CREATE TABLE IF NOT EXISTS metrics_schedule (
    date TEXT NOT NULL,
    window TEXT NOT NULL,
    label TEXT,
    start TEXT,
    end TEXT,
    expect INTEGER NOT NULL,
    one_off INTEGER NOT NULL DEFAULT 0,
    valid_from TEXT,
    valid_until TEXT,
    PRIMARY KEY (date, window)
);
"""


def ensure_schema(con: sqlite3.Connection) -> None:
    con.executescript(_SCHEMA_SQL)


# --------------------------------------------------------------------------- #
# 通用工具
# --------------------------------------------------------------------------- #


def _json_text(obj: Any, *, indent: int | None = None) -> str:
    if indent is None:
        return json.dumps(obj, ensure_ascii=False, default=str)
    return json.dumps(obj, ensure_ascii=False, indent=indent) + "\n"


class _suppress_rollback:
    def __init__(self, con: sqlite3.Connection) -> None:
        self._con = con

    def __enter__(self) -> None:
        return None

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> bool:
        with contextlib.suppress(sqlite3.Error):
            self._con.execute("ROLLBACK")
        return True


def _tmp_path(path: Path, prefix: str = ".") -> Path:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=prefix, suffix=".tmp")
    os.close(fd)
    return Path(tmp)


def _read_json_file(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _is_initialized(con: sqlite3.Connection) -> bool:
    row = con.execute("SELECT value FROM meta WHERE key='initialized'").fetchone()
    return bool(row and str(row[0]) == "1")


def _mark_initialized(con: sqlite3.Connection) -> None:
    con.execute(
        "INSERT INTO meta(key, value) VALUES('initialized','1') "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
    )
    con.execute(
        "INSERT INTO meta(key, value) VALUES('schema_version',?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(SCHEMA_VERSION),),
    )


def prepare_write(workspace: Path) -> sqlite3.Connection:
    """返回可写连接并确保首次建库时写好库级元数据（事务已提交）。"""
    con = connect(workspace, write=True)
    if con is None:  # pragma: no cover - write=True 永不返回 None
        raise sqlite3.Error("rtc.db 打不开")
    try:
        con.execute("BEGIN IMMEDIATE")
        if not _is_initialized(con):
            _mark_initialized(con)
        con.execute("COMMIT")
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        con.close()
        raise
    return con


def _set_meta(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute(
        "INSERT INTO meta(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def _get_meta(con: sqlite3.Connection, key: str) -> str | None:
    try:
        row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    except sqlite3.Error:
        return None
    return str(row[0]) if row else None


# --------------------------------------------------------------------------- #
# 运行账本：alarm_slots（当前 / 次日）
# --------------------------------------------------------------------------- #


def _select_alarm_row(con: sqlite3.Connection, slot: str) -> sqlite3.Row | None:
    row = con.execute("SELECT rev, plan_date, payload FROM alarm_slots WHERE slot=?", (slot,)).fetchone()
    return cast("sqlite3.Row | None", row)


def alarm_state_exists(workspace: Path, slot: str = "current") -> bool:
    """账本是否存在：按 ``alarm_slots`` 行判断，不看旧文件。"""
    con = connect(workspace)
    if con is None:
        return False
    try:
        return _select_alarm_row(con, slot) is not None
    finally:
        con.close()


def read_alarm_state(workspace: Path, slot: str = "current") -> Any:
    """读账本。库不存在或无对应行返回 None；payload 损坏时抛 ValueError。"""
    con = connect(workspace)
    try:
        if con is None:
            return None
        row = _select_alarm_row(con, slot)
        return json.loads(str(row["payload"])) if row is not None else None
    finally:
        if con is not None:
            con.close()


def _alarm_digest(payload_text: str) -> str:
    formatted = json.dumps(json.loads(payload_text), ensure_ascii=False, indent=2) + "\n"
    return hashlib.sha256(formatted.encode("utf-8")).hexdigest()


def write_alarm_state(
    workspace: Path,
    slot: str,
    data: dict[str, Any],
    *,
    expected_rev: int | None = None,
    expected_digest: str | None = None,
) -> str:
    """写账本到 ``alarm_slots``。CAS 口径与 ``core.atomic_write`` 保持一致。"""
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    new_digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()

    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        row = _select_alarm_row(con, slot)
        current_text = str(row["payload"]) if row is not None else None
        if expected_digest is not None:
            current_digest = _alarm_digest(current_text) if current_text is not None else None
            if current_digest != expected_digest:
                raise ConflictError(f"alarm_slots({slot}) 在读取之后被改动过")
        if expected_rev is not None and current_text is not None:
            # 与旧 atomic_write 同口径：畸形对手（[] / 坏 JSON）交给调用方按 partial
            # 失败处理，绝不覆盖。
            current = json.loads(current_text)
            if not isinstance(current, dict):
                raise ValueError(f"alarm_slots({slot}) 顶层不是对象，无法校验 rev")
            actual = int(current.get("rev", 0))
            if actual != expected_rev:
                raise ConflictError(f"rev 已变：期望 {expected_rev}，实际 {actual}")

        con.execute(
            "INSERT INTO alarm_slots(slot, rev, plan_date, payload) VALUES(?,?,?,?) "
            "ON CONFLICT(slot) DO UPDATE SET rev=excluded.rev, plan_date=excluded.plan_date, "
            "payload=excluded.payload",
            (
                slot,
                int(data["rev"]) if isinstance(data.get("rev"), (int, float)) else None,
                str(data.get("planDate")) if data.get("planDate") is not None else None,
                json.dumps(data, ensure_ascii=False),
            ),
        )
        con.execute("COMMIT")
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()
    return new_digest


def delete_alarm_state(workspace: Path, slot: str = "next") -> None:
    con = connect(workspace, write=True)
    if con is None:
        return
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM alarm_slots WHERE slot=?", (slot,))
        con.execute("COMMIT")
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# 意图 intents
# --------------------------------------------------------------------------- #


def read_intents(workspace: Path) -> dict[str, Any]:
    """读意图信封；库不存在按空处理，绝不抛栈。"""
    con = connect(workspace)
    try:
        if con is None:
            return {"intents": []}
        rows = con.execute("SELECT payload FROM intents ORDER BY seq").fetchall()
        top_date = _get_meta(con, "intents_date")
        entries: list[dict[str, Any]] = []
        for r in rows:
            try:
                parsed = json.loads(str(r[0]))
            except ValueError:
                continue
            if isinstance(parsed, dict):
                entries.append(parsed)
        out: dict[str, Any] = {"intents": entries}
        if top_date is not None:
            out["date"] = top_date
        return out
    finally:
        if con is not None:
            con.close()


def _parse_intents_entries(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, dict) and isinstance(data.get("intents"), list):
        return [i for i in data["intents"] if isinstance(i, dict)]
    return []


def _replace_intents(con: sqlite3.Connection, entries: Iterable[dict[str, Any]]) -> None:
    con.execute("DELETE FROM intents")
    for item in entries:
        kind = str(item.get("kind") or "cancel")
        window = str(item.get("window") or "")
        day = str(item.get("date") or "")
        req = item.get("requestedAt")
        con.execute(
            "INSERT OR REPLACE INTO intents(kind, window_id, date, requested_at, payload) VALUES(?,?,?,?,?)",
            (kind, window, day, str(req) if req is not None else None, _json_text(item)),
        )


def write_intents(workspace: Path, envelope: dict[str, Any]) -> None:
    entries = _parse_intents_entries(envelope)
    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        _replace_intents(con, entries)
        if isinstance(envelope.get("date"), str):
            _set_meta(con, "intents_date", envelope["date"])
        con.execute("COMMIT")
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# 每日快照 schedule_snapshots
# --------------------------------------------------------------------------- #


_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _valid_day(day_iso: str) -> str:
    """快照日期必须是真实 YYYY-MM-DD；挡掉 ../、绝对路径与盘符。"""
    text = str(day_iso or "")
    if not _DAY_RE.fullmatch(text):
        raise ValueError(f"非法快照日期：{day_iso!r}")
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"非法快照日期：{day_iso!r}") from exc
    return text


def schedule_dates(workspace: Path, month: str | None = None) -> list[str]:
    """快照日期集合：只读，不建库。"""
    con = connect(workspace)
    try:
        if con is None:
            return []
        if month:
            rows = con.execute(
                "SELECT date FROM schedule_snapshots WHERE substr(date,1,7)=?", (month,)
            ).fetchall()
        else:
            rows = con.execute("SELECT date FROM schedule_snapshots").fetchall()
        return sorted(str(r[0]) for r in rows)
    finally:
        if con is not None:
            con.close()


def schedule_snapshot_exists(workspace: Path, day_iso: str) -> bool:
    """只读存在性判断：非法日期视为「不存在」，不把 ValueError 冒泡给回填主链路。"""
    try:
        day = _valid_day(day_iso)
    except (ValueError, TypeError):
        return False
    con = connect(workspace)
    try:
        if con is None:
            return False
        return con.execute("SELECT 1 FROM schedule_snapshots WHERE date=?", (day,)).fetchone() is not None
    finally:
        if con is not None:
            con.close()


def read_schedule_snapshot(workspace: Path, day_iso: str) -> dict[str, Any] | None:
    """读单日快照；payload 损坏时抛出 ValueError（调用方按既有口径处理）。"""
    day = _valid_day(day_iso)
    con = connect(workspace)
    try:
        if con is None:
            return None
        row = con.execute("SELECT payload FROM schedule_snapshots WHERE date=?", (day,)).fetchone()
        return cast("dict[str, Any] | None", json.loads(str(row[0]))) if row is not None else None
    finally:
        if con is not None:
            con.close()


def write_schedule_snapshot(workspace: Path, snap: dict[str, Any]) -> None:
    """写快照到 ``schedule_snapshots`` 表。永久保留。"""
    day = _valid_day(str(snap.get("date") or ""))
    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "INSERT INTO schedule_snapshots(date, payload) VALUES(?,?) "
            "ON CONFLICT(date) DO UPDATE SET payload=excluded.payload",
            (day, _json_text(snap)),
        )
        con.execute("COMMIT")
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# 投递回执 delivery_receipts
# --------------------------------------------------------------------------- #


def _insert_delivery_row(con: sqlite3.Connection, row: dict[str, Any]) -> None:
    con.execute(
        "INSERT INTO delivery_receipts(at, window, target, result, error, payload) VALUES(?,?,?,?,?,?)",
        (
            row.get("at"),
            row.get("window"),
            row.get("target"),
            row.get("result"),
            row.get("error"),
            _json_text(row),
        ),
    )


def delivery_exists(workspace: Path) -> bool:
    con = connect(workspace)
    try:
        if con is None:
            return False
        return con.execute("SELECT 1 FROM delivery_receipts LIMIT 1").fetchone() is not None
    finally:
        if con is not None:
            con.close()


def read_delivery(workspace: Path) -> list[dict[str, Any]]:
    """读回执；DB 不存在返回空列表。"""
    con = connect(workspace)
    try:
        if con is None:
            return []
        rows = con.execute("SELECT payload FROM delivery_receipts ORDER BY id").fetchall()
        out: list[dict[str, Any]] = []
        for lineno, r in enumerate(rows, start=1):
            try:
                parsed = json.loads(str(r[0]))
            except ValueError as exc:
                print(f"rtc.db: 投递回执读取失败（第 {lineno} 行：{exc}），已跳过", file=sys.stderr)
                continue
            if isinstance(parsed, dict):
                out.append(parsed)
        return out
    finally:
        if con is not None:
            con.close()


def append_delivery(workspace: Path, row: dict[str, Any], lock_path: Path | None = None) -> None:
    """追加一条回执到 ``delivery_receipts``。调用方负责持文件锁。"""
    del lock_path  # 锁由核心层持有，保持统一锁协议
    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        _insert_delivery_row(con, row)
        con.execute("COMMIT")
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# 审计流 audit_events
# --------------------------------------------------------------------------- #


def _insert_audit_row(con: sqlite3.Connection, payload: dict[str, Any]) -> None:
    con.execute(
        "INSERT INTO audit_events(ts, action, target, actor, source, reason, payload) VALUES(?,?,?,?,?,?,?)",
        (
            payload.get("ts"),
            payload.get("action"),
            payload.get("target"),
            payload.get("actor"),
            payload.get("source"),
            payload.get("reason"),
            _json_text(payload),
        ),
    )


def read_audit(  # noqa - unified state DB API (CLI/future callers)
    workspace: Path,
) -> list[dict[str, Any]]:
    con = connect(workspace)
    try:
        if con is None:
            return []
        rows = con.execute("SELECT payload FROM audit_events ORDER BY id").fetchall()
        return [json.loads(str(r[0])) for r in rows]
    finally:
        if con is not None:
            con.close()


def append_audit_event(workspace: Path, payload: dict[str, Any]) -> None:
    """在 ``rtc_audit`` 持有写锁时把一条事件写入 ``audit_events``。"""
    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        _insert_audit_row(con, payload)
        con.execute("COMMIT")
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def append_audit(  # noqa - unified state DB API (CLI/future callers)
    workspace: Path, payload: dict[str, Any], lock_path: Path | None = None
) -> None:
    """追加一条审计记录。调用方持有 ``lock_path`` 互斥锁。"""
    del lock_path
    append_audit_event(workspace, payload)


# --------------------------------------------------------------------------- #
# 时基留痕 time_read_events
# --------------------------------------------------------------------------- #


def _insert_time_read_row(con: sqlite3.Connection, payload: dict[str, Any]) -> None:
    stale = payload.get("stale_ms")
    con.execute(
        "INSERT INTO time_read_events(at, source, value, stale_ms, caller, payload) VALUES(?,?,?,?,?,?)",
        (
            payload.get("at"),
            payload.get("source"),
            payload.get("value"),
            int(stale) if isinstance(stale, (int, float)) else None,
            payload.get("caller"),
            _json_text(payload),
        ),
    )


def read_time_read(  # noqa - unified state DB API (CLI/future callers)
    workspace: Path,
) -> list[dict[str, Any]]:
    con = connect(workspace)
    try:
        if con is None:
            return []
        rows = con.execute("SELECT payload FROM time_read_events ORDER BY id").fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                parsed = json.loads(str(row[0]))
            except ValueError:
                continue
            if isinstance(parsed, dict):
                out.append(parsed)
        return out
    finally:
        if con is not None:
            con.close()


def append_time_read(  # noqa - unified state DB API (CLI/future callers)
    workspace: Path, payload: dict[str, Any], lock_path: Path | None = None
) -> None:
    del lock_path
    append_time_read_event(workspace, payload)


def append_time_read_event(workspace: Path, payload: dict[str, Any]) -> None:
    """在 ``rtc_timeread`` 持有写锁时把一条记录写入 ``time_read_events``。"""
    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        _insert_time_read_row(con, payload)
        con.execute("COMMIT")
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def _replace_jsc_store(con: sqlite3.Connection, envelope: dict[str, Any]) -> None:
    con.execute("DELETE FROM events")
    con.execute("DELETE FROM event_aliases")
    computed_aliases: dict[str, str] = {}
    events = envelope.get("events")
    for ev in events if isinstance(events, list) else []:
        if not isinstance(ev, dict) or not ev.get("uid"):
            continue
        uid = str(ev["uid"])
        raw_aliases = ev.get("x-rtc:aliases")
        aliases = [str(a) for a in raw_aliases] if isinstance(raw_aliases, list) else []
        con.execute(
            "INSERT OR REPLACE INTO events(uid, kind, start, end, time_zone, title, status, "
            "raw_json, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                uid,
                ev.get("x-rtc:kind") or "once",
                ev.get("start"),
                None if ev.get("duration") in (None, "PT0S") else ev.get("end"),
                ev.get("timeZone"),
                ev.get("title"),
                ev.get("status"),
                _json_text(ev),
                ev.get("updatedAt") or ev.get("x-rtc:updatedAt") or ev.get("x-rtc:createdAt"),
            ),
        )
        for alias in aliases:
            con.execute("INSERT OR IGNORE INTO event_aliases(alias, uid) VALUES(?,?)", (alias, uid))
            computed_aliases[alias] = uid
    env_aliases = envelope.get("aliases")
    if isinstance(env_aliases, dict):
        for alias, uid in env_aliases.items():
            if alias and uid:
                con.execute(
                    "INSERT OR IGNORE INTO event_aliases(alias, uid) VALUES(?,?)", (str(alias), str(uid))
                )
                computed_aliases[str(alias)] = str(uid)


def _read_jsc_db(con: sqlite3.Connection) -> dict[str, Any]:
    rows = con.execute("SELECT uid, raw_json FROM events ORDER BY rowid").fetchall()
    events = [json.loads(str(r["raw_json"])) for r in rows]
    aliases: dict[str, str] = {}
    for r in con.execute("SELECT alias, uid FROM event_aliases ORDER BY rowid").fetchall():
        aliases.setdefault(str(r["alias"]), str(r["uid"]))
    version_raw = _get_meta(con, "jsc_version")
    generated = _get_meta(con, "jsc_generated_at") or ""
    return {
        "version": int(version_raw) if version_raw and version_raw.isdigit() else 1,
        "generatedAt": generated,
        "events": events,
        "aliases": aliases,
    }


def jsc_store_exists(workspace: Path) -> bool:
    path = workspace / JSC_REL
    con = connect(workspace)
    try:
        if con is None:
            return path.exists()
        row = con.execute("SELECT 1 FROM events LIMIT 1").fetchone()
        return row is not None or _get_meta(con, "jsc_initialized") == "1"
    finally:
        if con is not None:
            con.close()


def _jsc_from_file(path: Path) -> dict[str, Any]:
    """读旧镜像文件；顶层不是对象时抛 ``ValueError``，不把损坏账本当空账本。"""
    raw = _read_json_file(path)
    if not isinstance(raw, dict):
        raise ValueError(f"{JSC_REL.as_posix()} 顶层不是对象")
    return raw


def read_jsc_store(workspace: Path) -> dict[str, Any] | None:
    """读 JSC 信封。库与旧镜像里都没有账本时返回 None（由调用方兜空信封）。

    账本存在但读不懂（库内 ``raw_json`` 损坏 / 旧镜像 JSON 坏掉或形状不对）时抛
    ``ValueError``，让写路径 fail-closed，不把损坏账本当成空账本随后覆盖。
    """
    path = workspace / JSC_REL
    con = connect(workspace)
    try:
        if con is None:
            if not path.is_file():
                return None
            return _jsc_from_file(path)
        if _get_meta(con, "jsc_initialized") != "1":
            row = con.execute("SELECT 1 FROM events LIMIT 1").fetchone()
            if row is None:
                if path.is_file():
                    return _jsc_from_file(path)
                return None
        return _read_jsc_db(con)
    finally:
        if con is not None:
            con.close()


def write_jsc_store(workspace: Path, envelope: dict[str, Any]) -> None:
    path = workspace / JSC_REL
    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        _replace_jsc_store(con, envelope)
        if isinstance(envelope.get("generatedAt"), str):
            _set_meta(con, "jsc_generated_at", envelope["generatedAt"])
        if isinstance(envelope.get("version"), (int, str)):
            _set_meta(con, "jsc_version", str(envelope["version"]))
        _set_meta(con, "jsc_initialized", "1")
        payload = json.dumps(envelope, ensure_ascii=False, indent=2) + "\n"
        tmp = _tmp_path(path, prefix=".jsc.")
        try:
            with tmp.open("wb") as fh:
                fh.write(payload.encode("utf-8"))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            con.execute("COMMIT")
        except BaseException:
            if tmp.exists():
                tmp.unlink()
            raise
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# 待办 tasks 表 + tasks.db 兼容镜像
# --------------------------------------------------------------------------- #


def tasks_read_connection(workspace: Path) -> sqlite3.Connection:
    """读任务的连接：读 rtc.db；DB 不存在时回退旧 tasks.db（L3b 删除）。"""
    legacy = workspace / TASKS_REL
    con = connect(workspace)
    if con is not None:
        return con
    if not legacy.is_file():
        if con is not None:
            con.close()
        raise FileNotFoundError(str(legacy))
    lcon = sqlite3.connect(_ro_uri(legacy), uri=True, timeout=5.0)
    lcon.row_factory = sqlite3.Row
    return lcon


def tasks_write_connection(workspace: Path) -> sqlite3.Connection:
    """返回可写 rtc.db 连接。"""
    return prepare_write(workspace)


def _sqlite_mirror_write(path: Path, builder: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # 保留 mkstemp 的 0600 权限：不 unlink 后让 sqlite 重建文件（权限会回落到 0644）。
    tmp = _tmp_path(path, prefix=f".{path.name}.")
    con = sqlite3.connect(tmp)
    try:
        builder(con)
        con.commit()
    finally:
        con.close()
    os.replace(tmp, path)


def _mirror_under_write_lock(
    workspace: Path,
    path: Path,
    reader: Callable[[sqlite3.Connection], _T],
    builder: Callable[[_T, sqlite3.Connection], None],
) -> None:
    """在单个 ``BEGIN IMMEDIATE`` 事务内完成「读 rtc.db → 建镜像 → os.replace → 打指纹」。

    持锁期间并发写进程无法提交 rtc.db，因此旧快照不可能覆盖较新镜像，
    也不会给陈旧镜像打上「已同步」指纹（#366）。
    """
    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        data = reader(con)
        _sqlite_mirror_write(path, lambda mcon: builder(data, mcon))
        con.execute("COMMIT")
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def mirror_tasks(workspace: Path) -> None:
    """把统一库 tasks 表同步到旧 ``state/tasks.db``（旧测试 / 外部脚本仍能只读它）。"""
    path = workspace / TASKS_REL

    def reader(con: sqlite3.Connection) -> list[dict[str, Any]]:
        return [dict(r) for r in con.execute("SELECT * FROM tasks ORDER BY id").fetchall()]

    def build(rows: list[dict[str, Any]], con: sqlite3.Connection) -> None:
        con.execute(
            """CREATE TABLE tasks (
                 id TEXT PRIMARY KEY, title TEXT NOT NULL, due_date TEXT,
                 start_time TEXT, end_time TEXT, category TEXT NOT NULL DEFAULT '',
                 status TEXT NOT NULL CHECK (status IN ('open', 'done', 'skipped')),
                 done_ts TEXT, source TEXT NOT NULL DEFAULT 'tasks.md',
                 created_ts TEXT NOT NULL, updated_ts TEXT NOT NULL)"""
        )
        con.execute("CREATE INDEX idx_tasks_due ON tasks(due_date, status)")
        for r in rows:
            con.execute(
                f"INSERT INTO tasks({','.join(TASKS_COLUMNS)}) "
                f"VALUES({','.join('?' for _ in TASKS_COLUMNS)})",
                [r.get(c) for c in TASKS_COLUMNS],
            )

    _mirror_under_write_lock(workspace, path, reader, build)


# --------------------------------------------------------------------------- #
# 执行历史 history_* 表 + history.db 兼容镜像
# --------------------------------------------------------------------------- #


def history_read_connection(workspace: Path) -> tuple[sqlite3.Connection | None, bool]:
    """返回 (连接, 是否统一库)。连接为 None 表示没有旧库也没建 rtc.db。"""
    legacy = workspace / HISTORY_REL
    con = connect(workspace)
    if con is not None:
        return con, True
    if not legacy.is_file():
        return None, False
    lcon = sqlite3.connect(_ro_uri(legacy), uri=True, timeout=5.0)
    lcon.row_factory = sqlite3.Row
    return lcon, False


def history_table(unified: bool, name: str) -> str:
    return HISTORY_TABLES[name] if unified else name


def history_write_connection(workspace: Path) -> sqlite3.Connection:
    """统一库写连接。"""
    return prepare_write(workspace)


def mirror_history(workspace: Path) -> None:
    path = workspace / HISTORY_REL

    def reader(con: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
        tabs: dict[str, list[dict[str, Any]]] = {}
        for src in HISTORY_TABLES:
            tabs[src] = [dict(r) for r in con.execute(f"SELECT * FROM {HISTORY_TABLES[src]}").fetchall()]
        return tabs

    def build(tabs: dict[str, list[dict[str, Any]]], con: sqlite3.Connection) -> None:
        con.execute(
            """CREATE TABLE windows (
                 window_id TEXT PRIMARY KEY, routine_id TEXT NOT NULL, label TEXT NOT NULL,
                 start TEXT NOT NULL, end TEXT NOT NULL, interval_min INTEGER NOT NULL,
                 one_off INTEGER NOT NULL DEFAULT 0, valid_from TEXT, valid_until TEXT,
                 first_seen TEXT NOT NULL, last_seen TEXT NOT NULL)"""
        )
        con.execute(
            """CREATE TABLE daily (
                 date TEXT NOT NULL, window_id TEXT NOT NULL, label TEXT NOT NULL, type TEXT,
                 expect INTEGER NOT NULL, fired INTEGER NOT NULL DEFAULT 0, acked_at TEXT,
                 missed TEXT, state TEXT NOT NULL, PRIMARY KEY (date, window_id))"""
        )
        con.execute(
            """CREATE TABLE checklist (
                 date TEXT NOT NULL, window_id TEXT NOT NULL, item_id TEXT NOT NULL,
                 item_label TEXT NOT NULL, ordinal INTEGER NOT NULL, checked_at TEXT,
                 PRIMARY KEY (date, window_id, item_id))"""
        )
        con.execute(
            """CREATE TABLE events (
                 id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, date TEXT,
                 window_id TEXT NOT NULL, item_id TEXT, kind TEXT NOT NULL,
                 from_date TEXT, to_date TEXT, note TEXT,
                 actor TEXT NOT NULL DEFAULT 'system', source TEXT NOT NULL DEFAULT 'cli')"""
        )
        con.execute("CREATE INDEX idx_events_window ON events(window_id, date)")
        con.execute("CREATE INDEX idx_daily_date ON daily(date)")
        con.execute("CREATE INDEX idx_checklist_item ON checklist(item_id, date)")
        for row in tabs["windows"]:
            con.execute(
                "INSERT INTO windows VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                [
                    row.get("window_id"),
                    row.get("routine_id"),
                    row.get("label"),
                    row.get("start"),
                    row.get("end"),
                    row.get("interval_min"),
                    row.get("one_off"),
                    row.get("valid_from"),
                    row.get("valid_until"),
                    row.get("first_seen"),
                    row.get("last_seen"),
                ],
            )
        for row in tabs["daily"]:
            con.execute(
                "INSERT INTO daily VALUES(?,?,?,?,?,?,?,?,?)",
                [
                    row.get("date"),
                    row.get("window_id"),
                    row.get("label"),
                    row.get("type"),
                    row.get("expect"),
                    row.get("fired"),
                    row.get("acked_at"),
                    row.get("missed"),
                    row.get("state"),
                ],
            )
        for row in tabs["checklist"]:
            con.execute(
                "INSERT INTO checklist VALUES(?,?,?,?,?,?)",
                [
                    row.get("date"),
                    row.get("window_id"),
                    row.get("item_id"),
                    row.get("item_label"),
                    row.get("ordinal"),
                    row.get("checked_at"),
                ],
            )
        for row in tabs["events"]:
            con.execute(
                "INSERT INTO events(id, ts, date, window_id, item_id, kind, from_date, to_date, "
                "note, actor, source) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                [
                    row.get("id"),
                    row.get("ts"),
                    row.get("date"),
                    row.get("window_id"),
                    row.get("item_id"),
                    row.get("kind"),
                    row.get("from_date"),
                    row.get("to_date"),
                    row.get("note"),
                    row.get("actor"),
                    row.get("source"),
                ],
            )

    _mirror_under_write_lock(workspace, path, reader, build)


# --------------------------------------------------------------------------- #
# 统计 metrics_* 表 + metrics.db 兼容镜像
# --------------------------------------------------------------------------- #


def metrics_read_connection(workspace: Path) -> tuple[sqlite3.Connection | None, bool]:
    legacy = workspace / METRICS_REL
    con = connect(workspace)
    if con is not None:
        return con, True
    if not legacy.is_file():
        return None, False
    lcon = sqlite3.connect(_ro_uri(legacy), uri=True, timeout=5.0)
    lcon.row_factory = sqlite3.Row
    return lcon, False


def metrics_table(unified: bool, name: str) -> str:
    return METRICS_TABLES[name] if unified else name


def metrics_write_connection(workspace: Path) -> sqlite3.Connection:
    """统一库写连接。"""
    return prepare_write(workspace)


def mirror_metrics(workspace: Path) -> None:
    path = workspace / METRICS_REL

    def reader(
        con: sqlite3.Connection,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        daily = [dict(r) for r in con.execute("SELECT * FROM metrics_daily").fetchall()]
        schedule = [dict(r) for r in con.execute("SELECT * FROM metrics_schedule").fetchall()]
        return daily, schedule

    def build(data: tuple[list[dict[str, Any]], list[dict[str, Any]]], con: sqlite3.Connection) -> None:
        daily, schedule = data
        con.execute(
            """CREATE TABLE daily (
                 date TEXT NOT NULL, window TEXT NOT NULL, label TEXT,
                 expect INTEGER NOT NULL, fired INTEGER NOT NULL, acked_at TEXT, missed TEXT,
                 PRIMARY KEY (date, window))"""
        )
        con.execute(
            """CREATE TABLE schedule (
                 date TEXT NOT NULL, window TEXT NOT NULL, label TEXT,
                 start TEXT, end TEXT, expect INTEGER NOT NULL,
                 one_off INTEGER NOT NULL DEFAULT 0, valid_from TEXT, valid_until TEXT,
                 PRIMARY KEY (date, window))"""
        )
        for r in daily:
            con.execute(
                "INSERT INTO daily VALUES(?,?,?,?,?,?,?)",
                [
                    r.get("date"),
                    r.get("window"),
                    r.get("label"),
                    r.get("expect"),
                    r.get("fired"),
                    r.get("acked_at"),
                    r.get("missed"),
                ],
            )
        for r in schedule:
            con.execute(
                "INSERT INTO schedule VALUES(?,?,?,?,?,?,?,?,?)",
                [
                    r.get("date"),
                    r.get("window"),
                    r.get("label"),
                    r.get("start"),
                    r.get("end"),
                    r.get("expect"),
                    r.get("one_off"),
                    r.get("valid_from"),
                    r.get("valid_until"),
                ],
            )

    _mirror_under_write_lock(workspace, path, reader, build)
