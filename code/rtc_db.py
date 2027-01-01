#!/usr/bin/env python3
"""统一状态账本：``<workspace>/state/rtc.db``（SQLite 多表）。

旧工作区把账本拆在多个文件里：``alarms.json``、``alarms.next.json``、
``intents.json``、``schedule/*.json``、``delivery.log``、``audit.jsonl``、
``time-read.jsonl``、``jscalendar.json``、``history.db``、``metrics.db``、
``calendar-index.db``、``tasks.db``。这里把它们收进一个 SQLite 库，按领域分表：

- ``alarm_slots``：当天 / 次日运行账本（完整 JSON 保真）；
- ``intents``：取消 / 确认意图；
- ``schedule_snapshots``：每日计划快照；
- ``delivery_receipts``：投递回执；
- ``audit_events``：只追加审计流；
- ``time_read_events``：时基回读留痕；
- ``events`` / ``event_aliases``：JSCalendar 对象模型（完整对象保存在 raw_json）；
- ``tasks``：待办（tasks.md 仍是导出视图）；
- ``history_*``：执行历史四张表（events 改名 history_events，避免与 JSC 对象表重名）；
- ``metrics_*``：统计索引；
- ``calendar_*``：日历派生索引；
- ``legacy_mirrors``：兼容镜像的指纹，用于识别旧文件被外部直接改动。

兼容边界（必须保留，旧测试与外部脚本直接读写旧路径）：

- 旧文件仍是可读 / 可校验的“镜像”，但 **rtc.db 是唯一真相**；写入先落 DB，
  再同步镜像。读路径在镜像指纹与上次写入一致时读 DB；镜像被外部直接改过
  （例如旧测试种入坏 JSON、直接往 history.db 插一行）时，本次按旧文件读，
  不回写、不覆盖——下一次写操作再把外部改动收编进 DB。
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
import time
from collections.abc import Callable, Iterable
from datetime import date
from pathlib import Path
from typing import Any, TypeVar, cast

import rtc_logcontract as logcontract

DB_REL = Path("state") / "rtc.db"
SCHEMA_VERSION = 1

ALARMS_REL = Path("state") / "alarms.json"
NEXT_ALARMS_REL = Path("state") / "alarms.next.json"
INTENTS_REL = Path("state") / "intents.json"
DELIVERY_REL = Path("state") / "delivery.log"
AUDIT_REL = Path("state") / "audit.jsonl"
AUDIT_ARCHIVE_REL = Path("state") / "archive"
TIME_READ_REL = Path("state") / "time-read.jsonl"
JSC_REL = Path("state") / "jscalendar.json"
SCHEDULE_REL = Path("state") / "schedule"
TASKS_REL = Path("state") / "tasks.db"
HISTORY_REL = Path("state") / "history.db"
METRICS_REL = Path("state") / "metrics.db"
CALINDEX_REL = Path("state") / "calendar-index.db"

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

TASK_DEFAULTS: dict[str, Any] = {
    "due_date": None,
    "start_time": None,
    "end_time": None,
    "category": "",
    "status": "open",
    "done_ts": None,
    "source": "tasks.md",
    "created_ts": "",
    "updated_ts": "",
}

HISTORY_TABLES = {
    "windows": "history_windows",
    "daily": "history_daily",
    "checklist": "history_checklist",
    "events": "history_events",
}
METRICS_TABLES = {"daily": "metrics_daily", "schedule": "metrics_schedule"}
CALENDAR_TABLES = {"events": "calendar_events", "aliases": "calendar_aliases"}

_T = TypeVar("_T")


class ConflictError(Exception):
    """CAS 校验失败（rev / digest 已变）。核心层会翻成 ``rtc_core.Conflict``。"""


# --------------------------------------------------------------------------- #
# 路径 / 连接 / schema
# --------------------------------------------------------------------------- #


def db_path(workspace: Path) -> Path:
    return workspace / DB_REL


def db_exists(workspace: Path) -> bool:
    return db_path(workspace).is_file()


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

CREATE TABLE IF NOT EXISTS legacy_mirrors (
    rel TEXT PRIMARY KEY,
    sig TEXT NOT NULL,
    updated_at TEXT NOT NULL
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

CREATE TABLE IF NOT EXISTS calendar_events (
    uid TEXT PRIMARY KEY,
    kind TEXT,
    start TEXT NOT NULL,
    end TEXT,
    rrule TEXT,
    owner TEXT,
    deadline TEXT,
    status TEXT,
    summary TEXT,
    categories TEXT,
    aliases TEXT,
    tzid TEXT,
    dtstamp TEXT,
    rev TEXT,
    cross_year TEXT,
    raw_json TEXT NOT NULL,
    source_year INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cal_events_start ON calendar_events(start);
CREATE INDEX IF NOT EXISTS idx_cal_events_year ON calendar_events(source_year);

CREATE TABLE IF NOT EXISTS calendar_aliases (
    alias TEXT NOT NULL,
    uid TEXT NOT NULL,
    PRIMARY KEY (alias, uid)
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


def _path_sig(path: Path) -> str:
    """镜像指纹：主文件 + 可能存在的 -wal 的大小与 mtime。"""
    parts: list[str] = []
    for suffix in ("", "-wal"):
        p = Path(str(path) + suffix)
        try:
            st = p.stat()
        except OSError:
            parts.append("-")
        else:
            parts.append(f"{st.st_size}:{st.st_mtime_ns}")
    return "|".join(parts)


def _mark_mirror(con: sqlite3.Connection, rel: Path, path: Path) -> None:
    con.execute(
        "INSERT INTO legacy_mirrors(rel, sig, updated_at) VALUES(?,?,?) "
        "ON CONFLICT(rel) DO UPDATE SET sig=excluded.sig, updated_at=excluded.updated_at",
        (rel.as_posix(), _path_sig(path), time.strftime("%Y-%m-%dT%H:%M:%S%z")),
    )


def _drop_mirror_mark(con: sqlite3.Connection, rel: Path) -> None:
    con.execute("DELETE FROM legacy_mirrors WHERE rel=?", (rel.as_posix(),))


def _mirror_sig(con: sqlite3.Connection, rel: Path) -> str | None:
    try:
        row = con.execute("SELECT sig FROM legacy_mirrors WHERE rel=?", (rel.as_posix(),)).fetchone()
    except sqlite3.Error:
        return None
    return str(row[0]) if row else None


def _mirror_changed(con: sqlite3.Connection | None, rel: Path, path: Path) -> bool:
    """旧镜像是否在程序上次写入后被外部改动过。"""
    if not path.exists():
        return False
    if con is None:
        return True
    sig = _mirror_sig(con, rel)
    if sig is None:
        return True
    return sig != _path_sig(path)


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


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_path(path, prefix=f".{path.name}.")
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise


def _read_json_file(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _safe_json_loads(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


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
    """返回可写连接并确保首次建库时把旧账本迁进来（事务已提交）。"""
    con = connect(workspace, write=True)
    if con is None:  # pragma: no cover - write=True 永不返回 None
        raise sqlite3.Error("rtc.db 打不开")
    try:
        con.execute("BEGIN IMMEDIATE")
        if not _is_initialized(con):
            _import_all_legacy(workspace, con)
            _mark_initialized(con)
        con.execute("COMMIT")
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        con.close()
        raise
    return con


# --------------------------------------------------------------------------- #
# 旧账本 → rtc.db 首次导入
# --------------------------------------------------------------------------- #


def _import_all_legacy(workspace: Path, con: sqlite3.Connection) -> None:
    _import_alarm_file(workspace, con, "current", workspace / ALARMS_REL)
    _import_alarm_file(workspace, con, "next", workspace / NEXT_ALARMS_REL)
    _import_intents_file(workspace, con)
    _import_schedule_files(workspace, con)
    _import_jsc_file(workspace, con)
    _import_audit_file(workspace, con)
    _import_timeread_file(workspace, con)
    _import_delivery_file(workspace, con)
    _import_tasks_db(workspace, con)
    _import_history_db(workspace, con)
    _import_metrics_db(workspace, con)
    _import_calindex_db(workspace, con)


def _import_alarm_file(workspace: Path, con: sqlite3.Connection, slot: str, path: Path) -> None:
    if not path.is_file():
        return
    try:
        data = _read_json_file(path)
    except (OSError, ValueError, UnicodeDecodeError):
        return
    if not isinstance(data, dict):
        return
    con.execute(
        "INSERT INTO alarm_slots(slot, rev, plan_date, payload) VALUES(?,?,?,?) "
        "ON CONFLICT(slot) DO UPDATE SET rev=excluded.rev, plan_date=excluded.plan_date, "
        "payload=excluded.payload",
        (
            slot,
            int(data["rev"]) if isinstance(data.get("rev"), (int, float)) else None,
            str(data.get("planDate")) if data.get("planDate") is not None else None,
            _json_text(data),
        ),
    )
    _mark_mirror(con, path.relative_to(workspace), path)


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


def _import_intents_file(workspace: Path, con: sqlite3.Connection) -> None:
    path = workspace / INTENTS_REL
    if not path.is_file():
        return
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return
    data = _safe_json_loads(raw)
    entries = _parse_intents_entries(data)
    _replace_intents(con, entries)
    top_date = data.get("date") if isinstance(data, dict) else None
    if top_date is not None:
        _set_meta(con, "intents_date", str(top_date))
    _mark_mirror(con, INTENTS_REL, path)


def _import_schedule_files(workspace: Path, con: sqlite3.Connection) -> None:
    d = workspace / SCHEDULE_REL
    if not d.is_dir():
        return
    for path in sorted(d.glob("*.json")):
        if not path.is_file():
            continue
        try:
            snap = _read_json_file(path)
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if not isinstance(snap, dict):
            continue
        day = str(snap.get("date") or path.stem)
        con.execute(
            "INSERT INTO schedule_snapshots(date, payload) VALUES(?,?) "
            "ON CONFLICT(date) DO UPDATE SET payload=excluded.payload",
            (day, _json_text(snap)),
        )
        _mark_mirror(con, SCHEDULE_REL / path.name, path)


def _import_jsc_file(workspace: Path, con: sqlite3.Connection) -> None:
    path = workspace / JSC_REL
    if not path.is_file():
        return
    try:
        env = _read_json_file(path)
    except (OSError, ValueError, UnicodeDecodeError):
        return
    if not isinstance(env, dict):
        return
    _replace_jsc_store(con, env)
    if isinstance(env.get("generatedAt"), str):
        _set_meta(con, "jsc_generated_at", env["generatedAt"])
    if isinstance(env.get("version"), (int, str)):
        _set_meta(con, "jsc_version", str(env["version"]))
    _set_meta(con, "jsc_initialized", "1")
    _mark_mirror(con, JSC_REL, path)


def _import_jsonl_records(path: Path) -> tuple[list[dict[str, Any]], bool]:
    raw = path.read_text(encoding="utf-8")
    rows: list[dict[str, Any]] = []
    all_valid = True
    for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            all_valid = False
            continue
        if isinstance(obj, dict):
            rows.append(obj)
        else:
            all_valid = False
    return rows, all_valid


def _audit_shard_paths(workspace: Path) -> list[Path]:
    d = workspace / AUDIT_ARCHIVE_REL
    if not d.is_dir():
        return []
    return sorted(p for p in d.glob("audit-*.jsonl.gz") if p.is_file())


def _audit_source_paths(workspace: Path) -> list[Path]:
    """旧分片在前、当前 audit.jsonl 在后，按落盘顺序串读。"""
    return [*_audit_shard_paths(workspace), workspace / AUDIT_REL]


def _import_audit_sources(workspace: Path, con: sqlite3.Connection) -> None:
    """把轮转分片与当前审计文件全量收编到 audit_events。"""
    con.execute("DELETE FROM audit_events")
    for path in _audit_source_paths(workspace):
        if not path.is_file():
            continue
        try:
            rows, all_valid = _import_jsonl_records(path)
        except (OSError, UnicodeDecodeError, EOFError) as e:
            print(f"rtc.db: 审计分片 {path.name} 读取失败（{type(e).__name__}: {e}）", file=sys.stderr)
            continue
        if path.suffix == ".jsonl" and not all_valid:
            # 与既有口径一致：当前文件含坏行时整体跳过该文件，坏行留在镜像里。
            continue
        for row in rows:
            _insert_audit_row(con, row)
    _set_meta(con, "audit_shards_migrated", "1")


def _import_audit_file(workspace: Path, con: sqlite3.Connection) -> None:
    _import_audit_sources(workspace, con)
    _mark_mirror(con, AUDIT_REL, workspace / AUDIT_REL)


def _import_timeread_file(workspace: Path, con: sqlite3.Connection) -> None:
    path = workspace / TIME_READ_REL
    con.execute("DELETE FROM time_read_events")
    if not path.is_file():
        return
    try:
        rows, _ = _import_jsonl_records(path)
    except (OSError, UnicodeDecodeError):
        return
    for row in rows:
        _insert_time_read_row(con, row)
    _mark_mirror(con, TIME_READ_REL, path)


def _import_delivery_file(workspace: Path, con: sqlite3.Connection) -> None:
    path = workspace / DELIVERY_REL
    if not path.is_file():
        return
    try:
        rows, _ = _import_jsonl_records(path)
    except (OSError, UnicodeDecodeError):
        return
    for row in rows:
        if "result" not in row:
            continue
        _insert_delivery_row(con, row)
    _mark_mirror(con, DELIVERY_REL, path)


def _legacy_db_rows(path: Path, table: str) -> tuple[list[dict[str, Any]], list[str]] | None:
    if not path.is_file():
        return None
    try:
        con = sqlite3.connect(_ro_uri(path), uri=True, timeout=5.0)
        con.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    try:
        exists = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        if not exists:
            return [], []
        cols = [str(r[1]) for r in con.execute(f"PRAGMA table_info({table})").fetchall()]
        rows = [dict(r) for r in con.execute(f"SELECT * FROM {table}").fetchall()]
        return rows, cols
    except sqlite3.Error:
        return None
    finally:
        con.close()


def _import_tasks_db(workspace: Path, con: sqlite3.Connection) -> None:
    path = workspace / TASKS_REL
    got = _legacy_db_rows(path, "tasks")
    if got is None:
        return
    rows, _cols = got
    for row in rows:
        tid = row.get("id")
        if not tid:
            continue
        values = []
        for col in TASKS_COLUMNS:
            val = row.get(col, TASK_DEFAULTS.get(col))
            if col == "title" and val is None:
                val = ""
            if col in ("category", "status", "source") and val is None:
                val = TASK_DEFAULTS[col]
            if col in ("created_ts", "updated_ts") and val is None:
                val = ""
            values.append(val)
        con.execute(
            f"INSERT OR REPLACE INTO tasks({','.join(TASKS_COLUMNS)}) "
            f"VALUES({','.join('?' for _ in TASKS_COLUMNS)})",
            values,
        )
    _mark_mirror(con, TASKS_REL, path)


def _import_history_db(workspace: Path, con: sqlite3.Connection) -> None:
    path = workspace / HISTORY_REL
    if not path.is_file():
        return
    # 任一表读失败就整体跳过本次导入，避免半份历史污染新库。
    loaded: dict[str, list[dict[str, Any]]] = {}
    for src, _dst in HISTORY_TABLES.items():
        got = _legacy_db_rows(path, src)
        if got is None:
            return
        loaded[src], _ = got

    for row in loaded["windows"]:
        con.execute(
            "INSERT OR REPLACE INTO history_windows(window_id, routine_id, label, start, end, "
            "interval_min, one_off, valid_from, valid_until, first_seen, last_seen) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                row.get("window_id"),
                row.get("routine_id") or "default",
                row.get("label") or row.get("window_id") or "",
                row.get("start") or "",
                row.get("end") or "",
                int(row.get("interval_min") or 1),
                int(row.get("one_off") or 0),
                row.get("valid_from"),
                row.get("valid_until"),
                row.get("first_seen") or "",
                row.get("last_seen") or "",
            ),
        )
    for row in loaded["daily"]:
        con.execute(
            "INSERT OR REPLACE INTO history_daily(date, window_id, label, type, expect, fired, "
            "acked_at, missed, state) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                row.get("date"),
                row.get("window_id"),
                row.get("label") or row.get("window_id") or "",
                row.get("type"),
                int(row.get("expect") or 0),
                int(row.get("fired") or 0),
                row.get("acked_at"),
                row.get("missed"),
                row.get("state") or "pending",
            ),
        )
    for row in loaded["checklist"]:
        con.execute(
            "INSERT OR REPLACE INTO history_checklist(date, window_id, item_id, item_label, "
            "ordinal, checked_at) VALUES(?,?,?,?,?,?)",
            (
                row.get("date"),
                row.get("window_id"),
                row.get("item_id"),
                row.get("item_label") or "",
                int(row.get("ordinal") or 0),
                row.get("checked_at"),
            ),
        )
    for row in loaded["events"]:
        con.execute(
            "INSERT OR REPLACE INTO history_events(id, ts, date, window_id, item_id, kind, "
            "from_date, to_date, note, actor, source) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                row.get("id"),
                row.get("ts") or "",
                row.get("date"),
                row.get("window_id") or "",
                row.get("item_id"),
                row.get("kind") or "",
                row.get("from_date"),
                row.get("to_date"),
                row.get("note"),
                row.get("actor") if row.get("actor") is not None else "system",
                row.get("source") if row.get("source") is not None else "cli",
            ),
        )
    _mark_mirror(con, HISTORY_REL, path)


def _import_metrics_db(workspace: Path, con: sqlite3.Connection) -> None:
    path = workspace / METRICS_REL
    if not path.is_file():
        return
    got_daily = _legacy_db_rows(path, "daily")
    got_sched = _legacy_db_rows(path, "schedule")
    if got_daily is None or got_sched is None:
        return
    for row in got_daily[0]:
        con.execute(
            "INSERT OR REPLACE INTO metrics_daily(date, window, label, expect, fired, acked_at, missed) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                row.get("date"),
                row.get("window"),
                row.get("label"),
                int(row.get("expect") or 0),
                int(row.get("fired") or 0),
                row.get("acked_at"),
                row.get("missed"),
            ),
        )
    for row in got_sched[0]:
        con.execute(
            "INSERT OR REPLACE INTO metrics_schedule(date, window, label, start, end, expect, "
            "one_off, valid_from, valid_until) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                row.get("date"),
                row.get("window"),
                row.get("label"),
                row.get("start"),
                row.get("end"),
                int(row.get("expect") or 0),
                int(row.get("one_off") or 0),
                row.get("valid_from"),
                row.get("valid_until"),
            ),
        )
    _mark_mirror(con, METRICS_REL, path)


def _import_calindex_db(workspace: Path, con: sqlite3.Connection) -> None:
    path = workspace / CALINDEX_REL
    if not path.is_file():
        return
    got_ev = _legacy_db_rows(path, "events")
    got_al = _legacy_db_rows(path, "aliases")
    if got_ev is None:
        return
    for row in got_ev[0]:
        con.execute(
            "INSERT OR REPLACE INTO calendar_events(uid, kind, start, end, rrule, owner, deadline, "
            "status, summary, categories, aliases, tzid, dtstamp, rev, cross_year, raw_json, source_year) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                row.get("uid"),
                row.get("kind"),
                row.get("start") or "",
                row.get("end"),
                row.get("rrule"),
                row.get("owner"),
                row.get("deadline"),
                row.get("status"),
                row.get("summary"),
                row.get("categories"),
                row.get("aliases"),
                row.get("tzid"),
                row.get("dtstamp"),
                row.get("rev"),
                row.get("cross_year"),
                row.get("raw_json") or "{}",
                int(row.get("source_year") or 0),
            ),
        )
    if got_al is not None:
        for row in got_al[0]:
            con.execute(
                "INSERT OR IGNORE INTO calendar_aliases(alias, uid) VALUES(?,?)",
                (row.get("alias"), row.get("uid")),
            )
    _mark_mirror(con, CALINDEX_REL, path)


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
# 运行账本：alarms.json / alarms.next.json
# --------------------------------------------------------------------------- #


def _alarm_rel(slot: str) -> Path:
    if slot == "current":
        return ALARMS_REL
    if slot == "next":
        return NEXT_ALARMS_REL
    raise ValueError(f"未知 alarm slot: {slot}")


def _alarm_file(workspace: Path, slot: str) -> Path:
    return workspace / _alarm_rel(slot)


def _select_alarm_row(con: sqlite3.Connection, slot: str) -> sqlite3.Row | None:
    row = con.execute("SELECT rev, plan_date, payload FROM alarm_slots WHERE slot=?", (slot,)).fetchone()
    return cast("sqlite3.Row | None", row)


def alarm_state_exists(workspace: Path, slot: str = "current") -> bool:
    """账本是否存在。旧镜像就是可见的存在性契约（删掉 alarms.json = 没账本）。"""
    return _alarm_file(workspace, slot).exists()


def read_alarm_state(workspace: Path, slot: str = "current") -> Any:
    """读账本。DB 为真相；旧镜像决定存在性，被外部改过时按旧文件读（不回写）。"""
    path = _alarm_file(workspace, slot)
    rel = _alarm_rel(slot)
    con = connect(workspace)
    try:
        if con is None:
            return _read_json_file(path) if path.exists() else None
        if not path.exists():
            # 兼容旧语义：删掉 legacy 账本即视为没有账本（旧测试会 unlink STATE）。
            return None
        if _mirror_changed(con, rel, path):
            return _read_json_file(path)
        row = _select_alarm_row(con, slot)
        if row is not None:
            return json.loads(str(row["payload"]))
        return _read_json_file(path)
    finally:
        if con is not None:
            con.close()


def write_alarm_state(
    workspace: Path,
    slot: str,
    data: dict[str, Any],
    *,
    expected_rev: int | None = None,
    expected_digest: str | None = None,
) -> str:
    """写账本到 rtc.db 并同步旧镜像。CAS 口径与 ``core.atomic_write`` 保持一致。"""
    path = _alarm_file(workspace, slot)
    rel = _alarm_rel(slot)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    payload_bytes = payload.encode("utf-8")
    new_digest = hashlib.sha256(payload_bytes).hexdigest()

    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        if expected_digest is not None:
            current_digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
            if current_digest != expected_digest:
                raise ConflictError(f"{path.name} 在读取之后被改动过")
        if expected_rev is not None and path.exists():
            # 与旧 atomic_write 同口径：CAS 读磁盘镜像；畸形对手（[] / 坏 JSON）
            # 交给调用方按 partial 失败处理，绝不覆盖。
            current = _read_json_file(path)
            if not isinstance(current, dict):
                raise ValueError(f"{path} 顶层不是对象，无法校验 rev")
            actual = int(current.get("rev", 0))
            if actual != expected_rev:
                raise ConflictError(f"rev 已变：期望 {expected_rev}，实际 {actual}")

        tmp = _tmp_path(path, prefix=f".{path.stem}.")
        try:
            with tmp.open("wb") as fh:
                fh.write(payload_bytes)
                fh.flush()
                os.fsync(fh.fileno())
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
            os.replace(tmp, path)
            _mark_mirror(con, rel, path)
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
    return new_digest


def delete_alarm_state(workspace: Path, slot: str = "next") -> None:
    path = _alarm_file(workspace, slot)
    rel = _alarm_rel(slot)
    con = connect(workspace, write=True)
    if con is None:
        return
    try:
        if db_exists(workspace):
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM alarm_slots WHERE slot=?", (slot,))
            _drop_mirror_mark(con, rel)
            con.execute("COMMIT")
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# 意图 intents.json
# --------------------------------------------------------------------------- #


def read_intents(workspace: Path) -> dict[str, Any]:
    """读意图信封；坏文件 / 坏条目按空处理，绝不抛栈。"""
    path = workspace / INTENTS_REL
    con = connect(workspace)
    try:
        if con is None:
            if not path.is_file():
                return {"intents": []}
            return _read_intents_legacy(path)
        if path.is_file() and _mirror_changed(con, INTENTS_REL, path):
            return _read_intents_legacy(path)
        rows = con.execute("SELECT payload FROM intents ORDER BY seq").fetchall()
        top_date = _get_meta(con, "intents_date")
        out: dict[str, Any] = {"intents": [json.loads(str(r["payload"])) for r in rows]}
        if top_date is not None:
            out["date"] = top_date
        return out
    finally:
        if con is not None:
            con.close()


def _read_intents_legacy(path: Path) -> dict[str, Any]:
    try:
        data = _read_json_file(path)
    except (OSError, ValueError, TypeError, UnicodeDecodeError):
        return {"intents": []}
    entries = _parse_intents_entries(data)
    out: dict[str, Any] = {"intents": entries}
    if isinstance(data, dict) and isinstance(data.get("date"), str):
        out["date"] = data["date"]
    return out


def write_intents(workspace: Path, envelope: dict[str, Any]) -> None:
    path = workspace / INTENTS_REL
    entries = _parse_intents_entries(envelope)
    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        _replace_intents(con, entries)
        if isinstance(envelope.get("date"), str):
            _set_meta(con, "intents_date", envelope["date"])
        payload = json.dumps(envelope, ensure_ascii=False, indent=2) + "\n"
        tmp = _tmp_path(path, prefix=".intents.")
        try:
            with tmp.open("wb") as fh:
                fh.write(payload.encode("utf-8"))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            _mark_mirror(con, INTENTS_REL, path)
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
# 每日快照 schedule/*.json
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


def _snapshot_file(workspace: Path, day_iso: str) -> Path:
    return workspace / SCHEDULE_REL / f"{_valid_day(day_iso)}.json"


def schedule_dates(workspace: Path, month: str | None = None) -> list[str]:
    """快照日期集合：DB 行 ∪ 旧镜像文件名；只读，不建库。"""
    out: set[str] = set()
    d = workspace / SCHEDULE_REL
    if d.is_dir():
        for p in d.glob("*.json"):
            if p.is_file():
                out.add(p.stem)
    con = connect(workspace)
    if con is not None:
        try:
            if month:
                rows = con.execute(
                    "SELECT date FROM schedule_snapshots WHERE substr(date,1,7)=?", (month,)
                ).fetchall()
            else:
                rows = con.execute("SELECT date FROM schedule_snapshots").fetchall()
            out.update(str(r[0]) for r in rows)
        except sqlite3.Error:
            pass
        finally:
            con.close()
    return sorted(x for x in out if not month or x.startswith(month + "-"))


def schedule_snapshot_exists(workspace: Path, day_iso: str) -> bool:
    """只读存在性判断：非法日期视为「不存在」，不把 ValueError 冒泡给回填主链路。"""
    try:
        day = _valid_day(day_iso)
    except (ValueError, TypeError):
        return False
    path = _snapshot_file(workspace, day)
    con = connect(workspace)
    try:
        if con is None:
            return path.exists()
        row = con.execute("SELECT 1 FROM schedule_snapshots WHERE date=?", (day,)).fetchone()
        return row is not None or path.exists()
    finally:
        if con is not None:
            con.close()


def read_schedule_snapshot(workspace: Path, day_iso: str) -> dict[str, Any] | None:
    """读单日快照；文件损坏时抛出 ValueError（调用方按既有口径处理）。"""
    day = _valid_day(day_iso)
    path = _snapshot_file(workspace, day)
    rel = SCHEDULE_REL / path.name
    con = connect(workspace)
    try:
        if con is None:
            if not path.exists():
                return None
            return cast("dict[str, Any] | None", _read_json_file(path))
        row = con.execute("SELECT payload FROM schedule_snapshots WHERE date=?", (day,)).fetchone()
        if path.exists() and _mirror_changed(con, rel, path):
            return cast("dict[str, Any] | None", _read_json_file(path))
        if row is not None:
            return cast("dict[str, Any]", json.loads(str(row[0])))
        if path.exists():
            return cast("dict[str, Any] | None", _read_json_file(path))
        return None
    finally:
        if con is not None:
            con.close()


def write_schedule_snapshot(workspace: Path, snap: dict[str, Any]) -> Path:
    """写快照到 rtc.db + 旧镜像，返回旧镜像路径（供调用方兼容）。"""
    day = _valid_day(str(snap.get("date") or ""))
    path = _snapshot_file(workspace, day)
    rel = SCHEDULE_REL / path.name
    path.parent.mkdir(parents=True, exist_ok=True)
    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "INSERT INTO schedule_snapshots(date, payload) VALUES(?,?) "
            "ON CONFLICT(date) DO UPDATE SET payload=excluded.payload",
            (day, _json_text(snap)),
        )
        payload = json.dumps(snap, ensure_ascii=False, indent=2) + "\n"
        tmp = _tmp_path(path, prefix=".schedule.")
        try:
            with tmp.open("wb") as fh:
                fh.write(payload.encode("utf-8"))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            _mark_mirror(con, rel, path)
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
    return path


# --------------------------------------------------------------------------- #
# 投递回执 delivery.log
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


def _parse_delivery_legacy(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in logcontract.split_lines(path.read_text(encoding="utf-8")):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and "result" in row:
            rows.append(row)
    return rows


def delivery_exists(workspace: Path) -> bool:
    path = workspace / DELIVERY_REL
    con = connect(workspace)
    try:
        if con is None:
            return path.exists()
        row = con.execute("SELECT 1 FROM delivery_receipts LIMIT 1").fetchone()
        return row is not None or path.exists()
    finally:
        if con is not None:
            con.close()


def read_delivery(workspace: Path) -> list[dict[str, Any]]:
    """读回执；坏行跳过，但坏编码 / IO 错误向上抛（与旧口径一致）。"""
    path = workspace / DELIVERY_REL
    con = connect(workspace)
    try:
        if con is None:
            return _parse_delivery_legacy(path) if path.exists() else []
        if path.exists() and _mirror_changed(con, DELIVERY_REL, path):
            return _parse_delivery_legacy(path)
        rows = con.execute("SELECT payload FROM delivery_receipts ORDER BY id").fetchall()
        return [json.loads(str(r[0])) for r in rows]
    finally:
        if con is not None:
            con.close()


def append_delivery(workspace: Path, row: dict[str, Any], lock_path: Path | None = None) -> None:
    """追加一条回执（DB + 旧日志镜像）。调用方负责持文件锁。"""
    del lock_path  # 锁由核心层持有，保持统一锁协议
    path = workspace / DELIVERY_REL
    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        override = path.exists() and _mirror_changed(con, DELIVERY_REL, path)
        if override:
            rows = _parse_delivery_legacy(path)
            con.execute("DELETE FROM delivery_receipts")
            for r in rows:
                _insert_delivery_row(con, r)
        _insert_delivery_row(con, row)
        line = (json.dumps(row, ensure_ascii=False, default=str) + "\n").encode("utf-8")
        if path.exists():
            with path.open("ab") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
        else:
            all_rows = con.execute("SELECT payload FROM delivery_receipts ORDER BY id").fetchall()
            data = b"".join(
                (json.dumps(json.loads(str(r[0])), ensure_ascii=False, default=str) + "\n").encode("utf-8")
                for r in all_rows
            )
            _atomic_write_bytes(path, data)
        _mark_mirror(con, DELIVERY_REL, path)
        con.execute("COMMIT")
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# 审计流 audit.jsonl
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


def _insert_audit_row_once(con: sqlite3.Connection, payload: dict[str, Any]) -> None:
    """首次建库时 prepare_write 可能已从 JSONL 收编过同一行，按 payload 幂等去重。"""
    raw = _json_text(payload)
    if con.execute("SELECT 1 FROM audit_events WHERE payload=?", (raw,)).fetchone() is None:
        _insert_audit_row(con, payload)


def _parse_audit_legacy(path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for lineno, raw in enumerate(logcontract.split_lines(path.read_text(encoding="utf-8")), start=1):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ValueError(f"audit.jsonl 第 {lineno} 行不是合法 JSON：{e}") from None
        out.append(obj)
    return out


def _read_audit_legacy_with_archives(workspace: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for path in _audit_source_paths(workspace):
        if not path.exists():
            continue
        try:
            out.extend(_parse_audit_legacy(path))
        except (OSError, UnicodeDecodeError, EOFError) as e:
            print(f"rtc.db: 审计分片 {path.name} 读取失败（{type(e).__name__}: {e}）", file=sys.stderr)
            continue
        except ValueError:
            raise
    return out


def read_audit(  # noqa - unified state DB API (CLI/future callers)
    workspace: Path,
) -> list[dict[str, Any]]:
    path = workspace / AUDIT_REL
    con = connect(workspace)
    try:
        if con is None:
            return _read_audit_legacy_with_archives(workspace)
        if path.exists() and _mirror_changed(con, AUDIT_REL, path):
            return _read_audit_legacy_with_archives(workspace)
        rows = con.execute("SELECT payload FROM audit_events ORDER BY id").fetchall()
        return [json.loads(str(r[0])) for r in rows]
    finally:
        if con is not None:
            con.close()


def append_audit_event(workspace: Path, payload: dict[str, Any]) -> None:
    """在 rtc_audit 持有 JSONL 写锁时把同一条事件同步进 rtc.db（不再写 JSONL 镜像）。

    轮转分片与旧库补齐后，``audit_events`` 保留跨轮转的完整事件溯源；
    ``payload`` 由调用方先追加到 ``audit.jsonl``（故全量收编时不会重复插入）。
    """
    path = workspace / AUDIT_REL
    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        if _mirror_sig(con, AUDIT_REL) is None:
            _import_audit_sources(workspace, con)
        elif _get_meta(con, "audit_shards_migrated") != "1":
            # 老库已有当前文件的行，只需补收编历史轮转分片。
            for shard in _audit_shard_paths(workspace):
                try:
                    rows, _ = _import_jsonl_records(shard)
                except (OSError, UnicodeDecodeError, EOFError) as e:
                    print(
                        f"rtc.db: 审计分片 {shard.name} 读取失败（{type(e).__name__}: {e}）",
                        file=sys.stderr,
                    )
                    continue
                for row in rows:
                    _insert_audit_row(con, row)
            _set_meta(con, "audit_shards_migrated", "1")
            _insert_audit_row_once(con, payload)
        else:
            _insert_audit_row_once(con, payload)
        _mark_mirror(con, AUDIT_REL, path)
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
    """追加一条审计记录（DB + 旧 JSONL 镜像）。调用方持有 ``lock_path`` 互斥锁。"""
    del lock_path
    path = workspace / AUDIT_REL
    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        if path.exists() and _mirror_changed(con, AUDIT_REL, path):
            # 外部手改 / 补写：把能解析的旧行收编，坏行留在镜像里（读取仍会报错）。
            try:
                old_rows = _parse_audit_legacy(path)
            except (ValueError, OSError, UnicodeDecodeError):
                old_rows = []
            con.execute("DELETE FROM audit_events")
            for r in old_rows:
                _insert_audit_row(con, r)
        _insert_audit_row(con, payload)
        line = (json.dumps(payload, ensure_ascii=False, default=str) + "\n").encode("utf-8")
        if path.exists():
            with path.open("ab") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
        else:
            all_rows = con.execute("SELECT payload FROM audit_events ORDER BY id").fetchall()
            data = b"".join(
                (json.dumps(json.loads(str(r[0])), ensure_ascii=False, default=str) + "\n").encode("utf-8")
                for r in all_rows
            )
            _atomic_write_bytes(path, data)
        _mark_mirror(con, AUDIT_REL, path)
        con.execute("COMMIT")
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# 时基留痕 time-read.jsonl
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


def _insert_time_read_row_once(con: sqlite3.Connection, payload: dict[str, Any]) -> None:
    raw = _json_text(payload)
    if con.execute("SELECT 1 FROM time_read_events WHERE payload=?", (raw,)).fetchone() is None:
        _insert_time_read_row(con, payload)


def _parse_timeread_legacy(path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    for raw in logcontract.split_lines(text):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def read_time_read(  # noqa - unified state DB API (CLI/future callers)
    workspace: Path,
) -> list[dict[str, Any]]:
    path = workspace / TIME_READ_REL
    con = connect(workspace)
    try:
        if con is None:
            return _parse_timeread_legacy(path) if path.exists() else []
        if path.exists() and _mirror_changed(con, TIME_READ_REL, path):
            return _parse_timeread_legacy(path)
        rows = con.execute("SELECT payload FROM time_read_events ORDER BY id").fetchall()
        return [json.loads(str(r[0])) for r in rows]
    finally:
        if con is not None:
            con.close()


def append_time_read(  # noqa - unified state DB API (CLI/future callers)
    workspace: Path, payload: dict[str, Any], lock_path: Path | None = None
) -> None:
    del lock_path
    path = workspace / TIME_READ_REL
    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        if path.exists() and _mirror_changed(con, TIME_READ_REL, path):
            old_rows = _parse_timeread_legacy(path)
            con.execute("DELETE FROM time_read_events")
            for r in old_rows:
                _insert_time_read_row(con, r)
        _insert_time_read_row(con, payload)
        line = (json.dumps(payload, ensure_ascii=False, default=str) + "\n").encode("utf-8")
        if path.exists():
            with path.open("ab") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
        else:
            all_rows = con.execute("SELECT payload FROM time_read_events ORDER BY id").fetchall()
            data = b"".join(
                (json.dumps(json.loads(str(r[0])), ensure_ascii=False, default=str) + "\n").encode("utf-8")
                for r in all_rows
            )
            _atomic_write_bytes(path, data)
        _mark_mirror(con, TIME_READ_REL, path)
        con.execute("COMMIT")
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def append_time_read_event(workspace: Path, payload: dict[str, Any]) -> None:
    """在 rtc_timeread 持有 JSONL 写锁时把同一条记录同步进 time_read_events。"""
    path = workspace / TIME_READ_REL
    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        if _mirror_sig(con, TIME_READ_REL) is None:
            _import_timeread_file(workspace, con)
        else:
            _insert_time_read_row_once(con, payload)
        _mark_mirror(con, TIME_READ_REL, path)
        con.execute("COMMIT")
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# JSCalendar 对象账本 events 表
# --------------------------------------------------------------------------- #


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
        if path.exists() and _mirror_changed(con, JSC_REL, path):
            return True
        row = con.execute("SELECT 1 FROM events LIMIT 1").fetchone()
        return row is not None or _get_meta(con, "jsc_initialized") == "1"
    finally:
        if con is not None:
            con.close()


def read_jsc_store(workspace: Path) -> dict[str, Any] | None:
    """读 JSC 信封。DB 不存在 / 无数据且无旧文件时返回 None（由调用方兜空信封）。"""
    path = workspace / JSC_REL
    con = connect(workspace)
    try:
        if con is None:
            if not path.is_file():
                return None
            try:
                raw = _read_json_file(path)
            except (OSError, ValueError, UnicodeDecodeError):
                return None
            return raw if isinstance(raw, dict) else None
        if path.is_file() and _mirror_changed(con, JSC_REL, path):
            try:
                raw = _read_json_file(path)
            except (OSError, ValueError, UnicodeDecodeError):
                return None
            return raw if isinstance(raw, dict) else None
        if _get_meta(con, "jsc_initialized") != "1":
            row = con.execute("SELECT 1 FROM events LIMIT 1").fetchone()
            if row is None:
                if path.is_file():
                    raw = _read_json_file(path)
                    return raw if isinstance(raw, dict) else None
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
            _mark_mirror(con, JSC_REL, path)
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


def write_jsc_store_delta(workspace: Path, envelope: dict[str, Any], changed_uids: Iterable[str]) -> None:
    """只把变更 uid 写进 ``events`` / ``event_aliases`` 表，再同步 JSON 兼容镜像。

    签名不匹配（镜像缺失或被外部改动）时退回 ``write_jsc_store`` 全量重建；
    事务 / fsync / ``os.replace`` 的持久化口径与全量写完全一致（#430）。
    """
    path = workspace / JSC_REL
    if not path.is_file():
        write_jsc_store(workspace, envelope)
        return
    by_uid = {
        str(ev["uid"]): ev for ev in (envelope.get("events") or []) if isinstance(ev, dict) and ev.get("uid")
    }
    uids = list(dict.fromkeys(str(uid) for uid in changed_uids if str(uid) in by_uid))
    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        if _mirror_changed(con, JSC_REL, path):
            con.execute("ROLLBACK")
            con.close()
            write_jsc_store(workspace, envelope)
            return
        for uid in uids:
            con.execute("DELETE FROM event_aliases WHERE uid=?", (uid,))
            con.execute("DELETE FROM events WHERE uid=?", (uid,))
        for uid in uids:
            ev = by_uid[uid]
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
        env_aliases = envelope.get("aliases")
        if isinstance(env_aliases, dict) and uids:
            uid_set = set(uids)
            for alias, uid in env_aliases.items():
                if alias and uid and str(uid) in uid_set:
                    con.execute(
                        "INSERT OR IGNORE INTO event_aliases(alias, uid) VALUES(?,?)",
                        (str(alias), str(uid)),
                    )
        if isinstance(envelope.get("generatedAt"), str):
            _set_meta(con, "jsc_generated_at", envelope["generatedAt"])
        if isinstance(envelope.get("version"), (int, str)):
            _set_meta(con, "jsc_version", str(envelope["version"]))
        _set_meta(con, "jsc_initialized", "1")
        payload = _json_text(_read_jsc_db(con), indent=2)
        tmp = _tmp_path(path, prefix=".jsc.")
        try:
            with tmp.open("wb") as fh:
                fh.write(payload.encode("utf-8"))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            _mark_mirror(con, JSC_REL, path)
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
    """读任务的连接：DB 权威时读 rtc.db；旧库被外部改过 / DB 不存在时读 tasks.db。"""
    legacy = workspace / TASKS_REL
    con = connect(workspace)
    if con is not None:
        if legacy.is_file() and _mirror_changed(con, TASKS_REL, legacy):
            con.close()
        else:
            return con
    if not legacy.is_file():
        if con is not None:
            con.close()
        raise FileNotFoundError(str(legacy))
    lcon = sqlite3.connect(_ro_uri(legacy), uri=True, timeout=5.0)
    lcon.row_factory = sqlite3.Row
    return lcon


def tasks_write_connection(workspace: Path) -> sqlite3.Connection:
    """返回可写 rtc.db 连接；若旧 tasks.db 被外部改过，先收编其行。"""
    legacy = workspace / TASKS_REL
    con = prepare_write(workspace)
    if legacy.is_file() and _mirror_changed(con, TASKS_REL, legacy):
        got = _legacy_db_rows(legacy, "tasks")
        if got is not None:
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM tasks")
            for row in got[0]:
                if not row.get("id"):
                    continue
                vals = []
                for col in TASKS_COLUMNS:
                    val = row.get(col, TASK_DEFAULTS.get(col))
                    if col in ("category", "status", "source") and val is None:
                        val = TASK_DEFAULTS[col]
                    if col in ("created_ts", "updated_ts") and val is None:
                        val = ""
                    vals.append(val)
                con.execute(
                    f"INSERT OR REPLACE INTO tasks({','.join(TASKS_COLUMNS)}) "
                    f"VALUES({','.join('?' for _ in TASKS_COLUMNS)})",
                    vals,
                )
            _drop_mirror_mark(con, TASKS_REL)
            con.execute("COMMIT")
    return con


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
    rel: Path,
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
        _mark_mirror(con, rel, path)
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

    _mirror_under_write_lock(workspace, TASKS_REL, path, reader, build)


# --------------------------------------------------------------------------- #
# 执行历史 history_* 表 + history.db 兼容镜像
# --------------------------------------------------------------------------- #


def history_read_connection(workspace: Path) -> tuple[sqlite3.Connection | None, bool]:
    """返回 (连接, 是否统一库)。连接为 None 表示没有旧库也没建 rtc.db。"""
    legacy = workspace / HISTORY_REL
    con = connect(workspace)
    if con is not None:
        if legacy.is_file() and _mirror_changed(con, HISTORY_REL, legacy):
            con.close()
        else:
            return con, True
    if not legacy.is_file():
        return None, False
    lcon = sqlite3.connect(_ro_uri(legacy), uri=True, timeout=5.0)
    lcon.row_factory = sqlite3.Row
    return lcon, False


def history_table(unified: bool, name: str) -> str:
    return HISTORY_TABLES[name] if unified else name


def history_write_connection(workspace: Path) -> sqlite3.Connection:
    """统一库写连接；旧 history.db 被外部改过时先把四张表收编进来。"""
    legacy = workspace / HISTORY_REL
    con = prepare_write(workspace)
    if legacy.is_file() and _mirror_changed(con, HISTORY_REL, legacy):
        loaded: dict[str, list[dict[str, Any]]] = {}
        ok = True
        for src in HISTORY_TABLES:
            got = _legacy_db_rows(legacy, src)
            if got is None:
                ok = False
                break
            loaded[src] = got[0]
        if ok:
            con.execute("BEGIN IMMEDIATE")
            for dst in HISTORY_TABLES.values():
                con.execute(f"DELETE FROM {dst}")
            for row in loaded["windows"]:
                con.execute(
                    "INSERT OR REPLACE INTO history_windows VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        row.get("window_id"),
                        row.get("routine_id") or "default",
                        row.get("label") or row.get("window_id") or "",
                        row.get("start") or "",
                        row.get("end") or "",
                        int(row.get("interval_min") or 1),
                        int(row.get("one_off") or 0),
                        row.get("valid_from"),
                        row.get("valid_until"),
                        row.get("first_seen") or "",
                        row.get("last_seen") or "",
                    ),
                )
            for row in loaded["daily"]:
                con.execute(
                    "INSERT OR REPLACE INTO history_daily VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        row.get("date"),
                        row.get("window_id"),
                        row.get("label") or row.get("window_id") or "",
                        row.get("type"),
                        int(row.get("expect") or 0),
                        int(row.get("fired") or 0),
                        row.get("acked_at"),
                        row.get("missed"),
                        row.get("state") or "pending",
                    ),
                )
            for row in loaded["checklist"]:
                con.execute(
                    "INSERT OR REPLACE INTO history_checklist VALUES(?,?,?,?,?,?)",
                    (
                        row.get("date"),
                        row.get("window_id"),
                        row.get("item_id"),
                        row.get("item_label") or "",
                        int(row.get("ordinal") or 0),
                        row.get("checked_at"),
                    ),
                )
            for row in loaded["events"]:
                con.execute(
                    "INSERT OR REPLACE INTO history_events VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        row.get("id"),
                        row.get("ts") or "",
                        row.get("date"),
                        row.get("window_id") or "",
                        row.get("item_id"),
                        row.get("kind") or "",
                        row.get("from_date"),
                        row.get("to_date"),
                        row.get("note"),
                        row.get("actor") if row.get("actor") is not None else "system",
                        row.get("source") if row.get("source") is not None else "cli",
                    ),
                )
            _drop_mirror_mark(con, HISTORY_REL)
            con.execute("COMMIT")
    return con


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

    _mirror_under_write_lock(workspace, HISTORY_REL, path, reader, build)


_HISTORY_EVENT_COLUMNS = (
    "id",
    "ts",
    "date",
    "window_id",
    "item_id",
    "kind",
    "from_date",
    "to_date",
    "note",
    "actor",
    "source",
)


def mirror_history_event(workspace: Path, row: dict[str, Any]) -> None:
    """``events`` 表只追加一行时同步兼容镜像，不整库重建（#430）。

    镜像缺失或被外部改动时退回 ``mirror_history`` 全量同步；签名与事务口径同
    ``apply_calendar_index_delta``。
    """
    path = workspace / HISTORY_REL
    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        if not path.is_file() or _mirror_changed(con, HISTORY_REL, path):
            con.execute("ROLLBACK")
            con.close()
            mirror_history(workspace)
            return
        mcon = sqlite3.connect(path, timeout=10.0)
        try:
            mcon.execute("BEGIN IMMEDIATE")
            mcon.execute(
                "INSERT INTO events(id, ts, date, window_id, item_id, kind, from_date, to_date, "
                "note, actor, source) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                [row.get(c) for c in _HISTORY_EVENT_COLUMNS],
            )
            mcon.execute("COMMIT")
        except BaseException:
            mcon.rollback()
            raise
        finally:
            mcon.close()
        _mark_mirror(con, HISTORY_REL, path)
        con.execute("COMMIT")
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# 统计 metrics_* 表 + metrics.db 兼容镜像
# --------------------------------------------------------------------------- #


def metrics_read_connection(workspace: Path) -> tuple[sqlite3.Connection | None, bool]:
    legacy = workspace / METRICS_REL
    con = connect(workspace)
    if con is not None:
        if legacy.is_file() and _mirror_changed(con, METRICS_REL, legacy):
            con.close()
        else:
            return con, True
    if not legacy.is_file():
        return None, False
    lcon = sqlite3.connect(_ro_uri(legacy), uri=True, timeout=5.0)
    lcon.row_factory = sqlite3.Row
    return lcon, False


def metrics_table(unified: bool, name: str) -> str:
    return METRICS_TABLES[name] if unified else name


def metrics_write_connection(workspace: Path) -> sqlite3.Connection:
    legacy = workspace / METRICS_REL
    con = prepare_write(workspace)
    if legacy.is_file() and _mirror_changed(con, METRICS_REL, legacy):
        got_d = _legacy_db_rows(legacy, "daily")
        got_s = _legacy_db_rows(legacy, "schedule")
        if got_d is not None and got_s is not None:
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM metrics_daily")
            con.execute("DELETE FROM metrics_schedule")
            for row in got_d[0]:
                con.execute(
                    "INSERT OR REPLACE INTO metrics_daily VALUES(?,?,?,?,?,?,?)",
                    [
                        row.get("date"),
                        row.get("window"),
                        row.get("label"),
                        int(row.get("expect") or 0),
                        int(row.get("fired") or 0),
                        row.get("acked_at"),
                        row.get("missed"),
                    ],
                )
            for row in got_s[0]:
                con.execute(
                    "INSERT OR REPLACE INTO metrics_schedule VALUES(?,?,?,?,?,?,?,?,?)",
                    [
                        row.get("date"),
                        row.get("window"),
                        row.get("label"),
                        row.get("start"),
                        row.get("end"),
                        int(row.get("expect") or 0),
                        int(row.get("one_off") or 0),
                        row.get("valid_from"),
                        row.get("valid_until"),
                    ],
                )
            _drop_mirror_mark(con, METRICS_REL)
            con.execute("COMMIT")
    return con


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

    _mirror_under_write_lock(workspace, METRICS_REL, path, reader, build)


# --------------------------------------------------------------------------- #
# 日历派生索引 calendar_* 表 + calendar-index.db 兼容镜像
# --------------------------------------------------------------------------- #


def calendar_read_connection(workspace: Path) -> tuple[sqlite3.Connection | None, bool]:
    legacy = workspace / CALINDEX_REL
    con = connect(workspace)
    if con is not None:
        if legacy.is_file() and _mirror_changed(con, CALINDEX_REL, legacy):
            con.close()
        else:
            return con, True
    if not legacy.is_file():
        return None, False
    lcon = sqlite3.connect(_ro_uri(legacy), uri=True, timeout=5.0)
    lcon.row_factory = sqlite3.Row
    return lcon, False


def calendar_table(unified: bool, name: str) -> str:
    return CALENDAR_TABLES[name] if unified else name


def calendar_write_connection(workspace: Path) -> sqlite3.Connection:
    return prepare_write(workspace)


def mirror_calendar_index(workspace: Path) -> None:
    path = workspace / CALINDEX_REL

    def reader(
        con: sqlite3.Connection,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        rows = [dict(r) for r in con.execute("SELECT * FROM calendar_events ORDER BY start, uid").fetchall()]
        aliases = [dict(r) for r in con.execute("SELECT * FROM calendar_aliases").fetchall()]
        return rows, aliases

    def build(data: tuple[list[dict[str, Any]], list[dict[str, Any]]], con: sqlite3.Connection) -> None:
        rows, aliases = data
        con.execute(
            """CREATE TABLE events (
                 uid TEXT PRIMARY KEY, kind TEXT, start TEXT NOT NULL, end TEXT, rrule TEXT,
                 owner TEXT, deadline TEXT, status TEXT, summary TEXT, categories TEXT,
                 aliases TEXT, tzid TEXT, dtstamp TEXT, rev TEXT, cross_year TEXT,
                 raw_json TEXT NOT NULL, source_year INTEGER NOT NULL)"""
        )
        con.execute(
            """CREATE TABLE aliases (
                 alias TEXT NOT NULL, uid TEXT NOT NULL, PRIMARY KEY (alias, uid))"""
        )
        con.execute("CREATE INDEX idx_events_start ON events(start)")
        con.execute("CREATE INDEX idx_events_year ON events(source_year)")
        for r in rows:
            con.execute(
                """INSERT INTO events(uid, kind, start, end, rrule, owner, deadline, status, summary,
                       categories, aliases, tzid, dtstamp, rev, cross_year, raw_json, source_year)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                [
                    r.get("uid"),
                    r.get("kind"),
                    r.get("start"),
                    r.get("end"),
                    r.get("rrule"),
                    r.get("owner"),
                    r.get("deadline"),
                    r.get("status"),
                    r.get("summary"),
                    r.get("categories"),
                    r.get("aliases"),
                    r.get("tzid"),
                    r.get("dtstamp"),
                    r.get("rev"),
                    r.get("cross_year"),
                    r.get("raw_json"),
                    r.get("source_year"),
                ],
            )
        for r in aliases:
            con.execute("INSERT INTO aliases(alias, uid) VALUES(?,?)", [r.get("alias"), r.get("uid")])

    _mirror_under_write_lock(workspace, CALINDEX_REL, path, reader, build)


def _apply_calendar_delta(
    con: sqlite3.Connection,
    *,
    upserts: list[tuple[Any, ...]],
    aliases: list[tuple[str, str]],
    deletes: list[str],
    events_table: str,
    aliases_table: str,
) -> None:
    """在统一库或镜像上只更新变更 uid 对应的行，不整表重写。"""
    for i in range(0, len(deletes), 400):
        chunk = deletes[i : i + 400]
        marks = ",".join("?" for _ in chunk)
        con.execute(f"DELETE FROM {events_table} WHERE uid IN ({marks})", chunk)
        con.execute(f"DELETE FROM {aliases_table} WHERE uid IN ({marks})", chunk)
    if upserts:
        con.executemany(
            f"""INSERT OR REPLACE INTO {events_table}(uid, kind, start, end, rrule, owner,
                   deadline, status, summary, categories, aliases, tzid, dtstamp, rev,
                   cross_year, raw_json, source_year)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            upserts,
        )
    if aliases:
        con.executemany(f"INSERT OR IGNORE INTO {aliases_table}(alias, uid) VALUES(?,?)", aliases)


def apply_calendar_index_delta(
    workspace: Path,
    *,
    upserts: list[tuple[Any, ...]],
    aliases: list[tuple[str, str]],
    deletes: list[str],
    require_existing: bool = False,
) -> bool:
    """把变更 uid 增量同步到统一库与兼容镜像；返回 True 表示需调用方退回全量重建。

    镜像缺失或签名不匹配时按既有指纹口径重建镜像（不重复扫描两张表做增量写）。
    """
    path = workspace / CALINDEX_REL
    con = prepare_write(workspace)
    try:
        con.execute("BEGIN IMMEDIATE")
        if require_existing and con.execute("SELECT 1 FROM calendar_events LIMIT 1").fetchone() is None:
            con.execute("ROLLBACK")
            return True
        if upserts or deletes:
            _apply_calendar_delta(
                con,
                upserts=upserts,
                aliases=aliases,
                deletes=deletes,
                events_table="calendar_events",
                aliases_table="calendar_aliases",
            )
            if not path.is_file() or _mirror_changed(con, CALINDEX_REL, path):
                con.execute("ROLLBACK")
                con.close()
                mirror_calendar_index(workspace)
                return False
            mcon = sqlite3.connect(path, timeout=10.0)
            try:
                mcon.execute("BEGIN IMMEDIATE")
                _apply_calendar_delta(
                    mcon,
                    upserts=upserts,
                    aliases=aliases,
                    deletes=deletes,
                    events_table="events",
                    aliases_table="aliases",
                )
                mcon.execute("COMMIT")
            except BaseException:
                mcon.rollback()
                raise
            finally:
                mcon.close()
            _mark_mirror(con, CALINDEX_REL, path)
        con.execute("COMMIT")
        return False
    except BaseException:
        with _suppress_rollback(con):
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def clear_calendar_index(workspace: Path) -> None:
    """清空派生索引并删掉兼容镜像（迁移回滚用）。"""
    con = connect(workspace, write=True)
    if con is not None:
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM calendar_events")
            con.execute("DELETE FROM calendar_aliases")
            _drop_mirror_mark(con, CALINDEX_REL)
            con.execute("COMMIT")
        except BaseException:
            with _suppress_rollback(con):
                con.execute("ROLLBACK")
            raise
        finally:
            con.close()
    (workspace / CALINDEX_REL).unlink(missing_ok=True)
