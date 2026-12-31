"""任务清单：``state/rtc.db`` 是唯一真相，``state/tasks.db`` 是兼容镜像，``tasks.md`` 只是导出视图。

分工口径（与 ``docs/behavior-contract.md`` 同一份契约的代码侧渲染）：

- **真相在库**：任务的身份、标题、日期、时刻、分类、状态、完成时间全部落在
  统一账本 SQLite 表 ``tasks``；导出视图由代码每次写库后从库重新生成，落在
  **只读缓存目录** ``state/export/tasks.md``（#384：不再放工作区根，写完置只读），
  人可以读、**不要手改**——手改不会回写库，下次导出就被覆盖。
- **状态枚举**：``open`` / ``done`` / ``skipped``。``done`` 写 ``done_ts``；
  ``undo`` 恢复 ``open`` 并清空 ``done_ts``。
- **写入原子**：一次写操作一个 ``BEGIN IMMEDIATE`` 事务，失败整体回滚；
  审计走 ``rtc_audit`` 的只追加流（默认审计失败只打 stderr，不阻断主操作；
  ``prune`` 的不可逆清理要求留痕成功，失败时明确报错）。
  原子边界是「DB 事务提交」：先提交库，再补审计；审计不参与判定。
- **幂等**：重复 ``add`` 同 id 不产生重复行；重复 ``done`` / ``undo`` 不改坏状态；
  重复 ``prep`` / ``migrate`` 不重复插入。
- **只读不建库**：查询入口（``summary`` / ``load_all``）在库不存在时返回空结果，
  不建库、不写 WAL；写命令才会建库并跑 DDL。

兼容镜像：旧 ``state/tasks.db`` 由适配层 ``rtc_db`` 在每次写库提交并关闭后同步回去，
旧测试 / 外部脚本仍能直接只读它；旧库被外部直接改动时本次读旧库，下一次写再收编。
表结构沿用宿主既有字段与约束（id/title/due_date/start_time/end_time/
category/status/done_ts/source/created_ts/updated_ts）。

旧工作区根的 ``tasks.md``（#384 之前的工作区）：只作为 ``migrate`` 的导入来源；
解析出候选（或 ``--archive-legacy`` 显式确认）后归档到 ``state/legacy/``，
0 候选时保留原文件以免误搬手写清单；工作区根不再留可手写的导出清单。
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import shutil
import sqlite3
import sys
import uuid
from datetime import date, datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Any, cast

import rtc_audit as audit
import rtc_clock
import rtc_core as core
import rtc_db as state_db

TASKS_MD_NAME = "tasks.md"
# 只读缓存目录（相对工作区）：导出视图不再放工作区根（#384）。
EXPORT_DIR_PARTS = ("state", "export")
EXPORT_MODE = 0o444
WRITABLE_MODE = 0o644

STATUS_OPEN = "open"
STATUS_DONE = "done"
STATUS_SKIPPED = "skipped"
STATUSES = frozenset({STATUS_OPEN, STATUS_DONE, STATUS_SKIPPED})

# 每日固定模板身份：td-daily-<slug>；当天实例 td-YYYYMMDD-daily-<slug>。
DAILY_PREFIX = "td-daily-"
_ID_DATE_RE = re.compile(r"^td-(\d{8})(?:-\d{4})?-[a-z0-9-]+$")
_DUE_SUFFIX_RE = re.compile(r"（截止\s*(\d{4}-\d{2}-\d{2})）")
_ORIG_SUFFIX_RE = re.compile(r"（原定\s*\d{2}-\d{2}）")
_TIME_RANGE_RE = re.compile(r"（(\d{2}:\d{2})[–-](\d{2}:\d{2})）")
_ITEM_RE = re.compile(r"^\s*-\s*\[(?P<box>[ xX~])\]\s+(?P<id>td-\S+)\s+(?P<title>.*?)\s*$")
_SECTION_RE = re.compile(r"^##\s+(.*?)\s*$")

# tasks.md 导出视图的分区标题（对齐宿主现有 tasks.md）。
_SECTION_TODAY = "## Today"
_SECTION_OVERDUE = "## 遗留（早于今天，未完成）"
_SECTION_DUE = "## 待安排（有日期）"
_SECTION_BACKLOG = "## 待安排（没日期）"
_SECTION_DAILY = "## 每日固定"

_EXPORT_HEADER = (
    "# tasks\n"
    "\n"
    "> 本文件由 `rtc tasks export` 从 `state/rtc.db` 的任务库生成，并置为只读（缓存视图）；\n"
    "> 手工修改不会回写，下次导出即被覆盖。打勾请用 `rtc tasks done <id>`（会写库并进审计）。\n"
    "\n"
)


def tasks_md() -> Path:
    """导出视图路径：只读缓存目录 `state/export/tasks.md`（#384，不再放工作区根）。"""
    return core.WORKSPACE.joinpath(*EXPORT_DIR_PARTS, TASKS_MD_NAME)


def legacy_tasks_md() -> Path:
    """旧版工作区根的 `tasks.md`：只作 `migrate` 的导入来源与归档提示，不再是导出视图。"""
    return core.WORKSPACE / TASKS_MD_NAME


# ----------------------------------------------------------------- 数据库层


def _connect_read() -> sqlite3.Connection:
    """只读连接：统一库权威时读 rtc.db；旧库被外部改过 / rtc.db 不存在时回退 tasks.db。"""
    return state_db.tasks_read_connection(core.WORKSPACE)


def _connect_write() -> sqlite3.Connection:
    """可写连接（统一库 rtc.db）；旧 tasks.db 被外部直接改过会先收编进来。"""
    return state_db.tasks_write_connection(core.WORKSPACE)


def _mirror_tasks() -> None:
    """写库提交并关闭后，把统一库同步回旧 tasks.db 兼容镜像。"""
    state_db.mirror_tasks(core.WORKSPACE)


def _now_ts() -> str:
    return rtc_clock.now().astimezone().isoformat(timespec="seconds")


def _workspace_tz() -> tzinfo:
    """工作区时区；作息缺失/损坏时退回 core 的默认固定偏移。"""
    try:
        routine = core.load_routine(read_only=True)
    except core.Validation:
        routine = {}
    return core.resolve_tz(routine)


def _scheduled_point(task: dict[str, Any], tz: tzinfo) -> datetime | None:
    """定时定点待办在当天约定时刻；有开始用开始，没开始退回结束。"""
    due = task.get("due_date")
    point = task.get("start_time") or task.get("end_time")
    if not due or not point:
        return None
    try:
        day = date.fromisoformat(str(due))
        hour, minute = (int(part) for part in str(point).split(":"))
        return datetime.combine(day, time(hour, minute)).replace(tzinfo=tz)
    except (TypeError, ValueError):
        return None


def _parse_done_at(value: str, *, now: datetime, tz: tzinfo) -> str:
    """解析用户事后给的准确完成时间，归一成工作区时区 ISO 8601。"""
    raw = value.strip()
    if not raw:
        raise core.Validation("完成时间不能为空")
    if re.fullmatch(r"\d{2}:\d{2}", raw):
        point = _validate_hhmm(raw, "完成")
        assert point is not None
        hour, minute = (int(part) for part in point.split(":"))
        dt = datetime.combine(now.date(), time(hour, minute)).replace(tzinfo=tz)
    else:
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise core.Validation(
                f"完成时间看不懂：{value!r}（要 HH:MM、YYYY-MM-DD HH:MM 或 ISO 8601）"
            ) from exc
        dt = dt.replace(tzinfo=tz) if dt.tzinfo is None else dt.astimezone(tz)
    if dt > now:
        raise core.Validation(f"完成时间不能晚于当前时间：{dt.isoformat(timespec='seconds')}")
    return dt.isoformat(timespec="seconds")


def _resolve_done_ts(task: dict[str, Any], *, at: str | None, now: datetime, tz: tzinfo) -> tuple[str, str]:
    """完成时间口径：显式 --at > 已到的约定时刻 > 当前时刻。返回 (时间戳, 来源)。"""
    if at is not None:
        return _parse_done_at(at, now=now, tz=tz), "explicit"
    point = _scheduled_point(task, tz)
    if point is not None and point <= now:
        return point.isoformat(timespec="seconds"), "scheduled"
    return now.isoformat(timespec="seconds"), "now"


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def load_all() -> list[dict[str, Any]]:
    """读全部任务（只读，不建库）。库不存在 / 损坏返回空列表。"""
    try:
        con = _connect_read()
    except (FileNotFoundError, sqlite3.Error):
        return []
    try:
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT id, title, due_date, start_time, end_time, category, status,"
            " done_ts, source, created_ts, updated_ts FROM tasks ORDER BY due_date, id"
        ).fetchall()
        return [_row_to_dict(r) for r in rows]
    except sqlite3.Error:
        return []
    finally:
        con.close()


def _get(con: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _row_to_dict(row) if row else None


# ----------------------------------------------------------------- 校验工具


def _validate_status(status: str) -> str:
    if status not in STATUSES:
        raise core.Validation(f"状态只能是 open / done / skipped，收到：{status!r}")
    return status


def _validate_date(value: str | None, field: str) -> str | None:
    if value is None or value == "":
        return None
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise core.Validation(f"{field} 日期看不懂：{value!r}（要 YYYY-MM-DD）") from exc
    return value


def _validate_hhmm(value: str | None, field: str) -> str | None:
    if value is None or value == "":
        return None
    if not re.fullmatch(r"\d{2}:\d{2}", value):
        raise core.Validation(f"{field} 时刻看不懂：{value!r}（要 HH:MM）")
    hour, minute = value.split(":")
    if not (0 <= int(hour) <= 23 and 0 <= int(minute) <= 59):
        raise core.Validation(f"{field} 时刻越界：{value!r}（要 HH:MM，00–23 / 00–59）")
    return value


_MAX_SLUG_LEN = 30
_TASK_ID_RE = re.compile(r"^td-[a-z0-9]+(?:-[a-z0-9]+)*$")
_ID_SLUG_RE = re.compile(r"^td-(?:(?:daily|\d{8}(?:-\d{4})?)-)?(.+)$")


def _slugify(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return slug[:_MAX_SLUG_LEN].strip("-")


def _fallback_slug() -> str:
    return f"task-{uuid.uuid4().hex[:6]}"


def _validate_task_id(task_id: str) -> str:
    """校验任务 id：td- 前缀、小写字母/数字/单连字符、slug ≤30、禁中文（#256）。"""
    if not _TASK_ID_RE.fullmatch(task_id):
        raise core.Validation(
            f"任务 id 不合规：{task_id!r}（要求 td- 开头，只允许小写字母、数字和单个连字符，禁中文）"
        )
    match = _ID_SLUG_RE.fullmatch(task_id)
    slug = match.group(1) if match else task_id.removeprefix("td-")
    if len(slug) > _MAX_SLUG_LEN:
        raise core.Validation(f"任务 id 的 slug 超过 {_MAX_SLUG_LEN} 字符：{task_id!r}")
    return task_id


def _id_from_title(title: str, due: str | None, daily: bool) -> str:
    slug = _slugify(title) or _fallback_slug()
    if daily:
        return f"{DAILY_PREFIX}{slug}"
    day = due or resolve_today().isoformat()
    compact = day.replace("-", "")
    return f"td-{compact}-{slug}"


def resolve_today() -> date:
    """按工作区时区取任务日期；只读作息，不触发修复，也不退回宿主日期。"""
    try:
        routine = core.load_routine(read_only=True)
    except core.Validation:
        routine = core._fallback_routine()
    return core.now_for(routine).date()


# ----------------------------------------------------------------- 写操作


def _audit(
    action: str,
    target: str,
    old: dict[str, Any] | None,
    new: dict[str, Any] | None,
    reason: str | None = None,
    *,
    strict: bool = False,
) -> None:
    audit.record(
        action,
        target,
        actor=audit.ACTOR_USER,
        source="tasks",
        old=old,
        new=new,
        reason=reason,
        strict=strict,
    )


def add_task(
    *,
    title: str,
    task_id: str | None = None,
    due_date: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    category: str = "",
    status: str = STATUS_OPEN,
    daily: bool = False,
    source: str = "cli",
) -> tuple[str, bool]:
    """新增任务。返回 (id, inserted)；id 已存在则幂等跳过，不覆盖旧行。"""
    title = title.strip()
    if not title:
        raise core.Validation("任务标题不能为空")
    status = _validate_status(status)
    due_date = _validate_date(due_date, "截止")
    start_time = _validate_hhmm(start_time, "开始")
    end_time = _validate_hhmm(end_time, "结束")
    task_id = _validate_task_id((task_id or "").strip() or _id_from_title(title, due_date, daily))

    con = _connect_write()
    try:
        con.execute("BEGIN IMMEDIATE")
        existing = _get(con, task_id)
        if existing is not None:
            con.commit()
        else:
            now = _now_ts()
            con.execute(
                """INSERT INTO tasks
                     (id, title, due_date, start_time, end_time, category, status,
                      done_ts, source, created_ts, updated_ts)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    task_id,
                    title,
                    due_date,
                    start_time,
                    end_time,
                    category or "",
                    status,
                    now if status == STATUS_DONE else None,
                    source,
                    now,
                    now,
                ),
            )
            con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    _mirror_tasks()

    if existing is not None:
        return task_id, False

    _audit("tasks-add", task_id, None, {"title": title, "due_date": due_date, "status": status})
    return task_id, True


def set_done(task_id: str, *, at: str | None = None) -> str:
    """标记完成；重复 done 幂等，带 ``at`` 可更正已完成任务的完成时间。

    返回动作结果：done / updated / already-done / not-found。
    """
    result = "done"
    source = "now"
    reason: str | None = None
    tz = _workspace_tz()
    now_dt = rtc_clock.now(tz)
    now_ts = now_dt.isoformat(timespec="seconds")
    stamp = now_ts
    con = _connect_write()
    try:
        con.execute("BEGIN IMMEDIATE")
        row = _get(con, task_id)
        if row is None:
            con.commit()
            return "not-found"
        if row["status"] == STATUS_DONE:
            if at is None:
                con.commit()
                return "already-done"
            stamp, source = _resolve_done_ts(row, at=at, now=now_dt, tz=tz)
            if row["done_ts"] == stamp:
                con.commit()
                return "already-done"
            con.execute(
                "UPDATE tasks SET done_ts = ?, updated_ts = ? WHERE id = ?",
                (stamp, now_ts, task_id),
            )
            con.commit()
            result = "updated"
            reason = "更正完成时间"
        else:
            stamp, source = _resolve_done_ts(row, at=at, now=now_dt, tz=tz)
            con.execute(
                "UPDATE tasks SET status = ?, done_ts = ?, updated_ts = ? WHERE id = ?",
                (STATUS_DONE, stamp, now_ts, task_id),
            )
            con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    _mirror_tasks()

    _audit(
        "tasks-done",
        task_id,
        row,
        {"status": STATUS_DONE, "done_ts": stamp, "done_ts_source": source},
        reason=reason,
    )
    return result


def undo_done(task_id: str) -> str:
    """撤销完成，恢复 open 并清 done_ts；已 open 则幂等。"""
    con = _connect_write()
    try:
        con.execute("BEGIN IMMEDIATE")
        row = _get(con, task_id)
        now: str | None = None
        if row is not None and row["status"] != STATUS_OPEN:
            now = _now_ts()
            con.execute(
                "UPDATE tasks SET status = ?, done_ts = NULL, updated_ts = ? WHERE id = ?",
                (STATUS_OPEN, now, task_id),
            )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    _mirror_tasks()

    if row is None:
        return "not-found"
    if row["status"] == STATUS_OPEN:
        return "already-open"
    _audit("tasks-undo", task_id, row, {"status": STATUS_OPEN, "done_ts": None})
    return "undone"


def edit_task(
    task_id: str,
    *,
    title: str | None = None,
    due_date: str | None = "__keep__",
    start_time: str | None = "__keep__",
    end_time: str | None = "__keep__",
    category: str | None = "__keep__",
    status: str | None = None,
) -> str:
    """局部编辑；未传的字段保留。返回 edited / not-found / unchanged。"""
    con = _connect_write()
    try:
        con.execute("BEGIN IMMEDIATE")
        row = _get(con, task_id)
        if row is None:
            con.commit()
            return "not-found"
        new = dict(row)
        if title is not None:
            title = title.strip()
            if not title:
                raise core.Validation("任务标题不能为空")
            new["title"] = title
        if due_date != "__keep__":
            new["due_date"] = _validate_date(due_date, "截止")
        if start_time != "__keep__":
            new["start_time"] = _validate_hhmm(start_time, "开始")
        if end_time != "__keep__":
            new["end_time"] = _validate_hhmm(end_time, "结束")
        if category != "__keep__":
            new["category"] = category or ""
        if status is not None:
            new["status"] = _validate_status(status)
            if new["status"] == STATUS_DONE and not new["done_ts"]:
                tz = _workspace_tz()
                now_dt = rtc_clock.now(tz)
                new["done_ts"], _source = _resolve_done_ts(new, at=None, now=now_dt, tz=tz)
            if new["status"] != STATUS_DONE:
                new["done_ts"] = None
        unchanged = all(
            row[k] == new[k]
            for k in ("title", "due_date", "start_time", "end_time", "category", "status", "done_ts")
        )
        if unchanged:
            con.commit()
            return "unchanged"
        now = _now_ts()
        con.execute(
            """UPDATE tasks SET title = ?, due_date = ?, start_time = ?, end_time = ?,
                 category = ?, status = ?, done_ts = ?, updated_ts = ? WHERE id = ?""",
            (
                new["title"],
                new["due_date"],
                new["start_time"],
                new["end_time"],
                new["category"],
                new["status"],
                new["done_ts"],
                now,
                task_id,
            ),
        )
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    _mirror_tasks()

    if row is None:
        return "not-found"
    if unchanged:
        return "unchanged"
    _audit("tasks-edit", task_id, row, new)
    return "edited"


def delete_task(task_id: str) -> str:
    """硬删除（不保留墓碑）。契约：delete 即从库中移除；想留痕迹请用 ``skipped``。"""
    con = _connect_write()
    try:
        con.execute("BEGIN IMMEDIATE")
        row = _get(con, task_id)
        if row is not None:
            con.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    _mirror_tasks()

    if row is None:
        return "not-found"
    _audit("tasks-delete", task_id, row, None, reason="硬删除，不保留墓碑")
    return "deleted"


# 单条 prune 审计记录最多携带的任务数，保证 JSONL 单行大小有上界。
_PRUNE_AUDIT_BATCH = 64


def _prune_victims(rows: list[dict[str, Any]], cutoff: date) -> list[dict[str, Any]]:
    victims: list[dict[str, Any]] = []
    for row in rows:
        if row["status"] not in (STATUS_DONE, STATUS_SKIPPED):
            continue
        stamp = str(row.get("done_ts") or row.get("updated_ts") or "")
        try:
            stamp_day = date.fromisoformat(stamp[:10])
        except ValueError:
            continue
        if stamp_day < cutoff:
            victims.append(row)
    return victims


def prune_tasks(older_than_days: int, *, dry_run: bool = False) -> list[dict[str, Any]]:
    """清理 N 天前的 done / skipped 任务；open 一律不动。返回将被/已被清理的行。"""
    if older_than_days < 1:
        raise core.Validation("--older-than 必须 ≥ 1（天）")
    cutoff = resolve_today() - timedelta(days=older_than_days)
    if dry_run:
        return _prune_victims(load_all(), cutoff)

    con = _connect_write()
    try:
        con.execute("BEGIN IMMEDIATE")
        # 选 victims 与删除必须在同一写事务内：并发 undo 若先拿到写锁，
        # 这里的 SELECT 会看到 open 状态，绝不会删掉已恢复的任务。
        rows = [
            dict(r)
            for r in con.execute(
                "SELECT id, title, due_date, start_time, end_time, category, status,"
                " done_ts, source, created_ts, updated_ts FROM tasks"
                " WHERE status IN (?, ?) ORDER BY due_date, id",
                (STATUS_DONE, STATUS_SKIPPED),
            ).fetchall()
        ]
        victims = _prune_victims(rows, cutoff)
        cur = con.executemany(
            "DELETE FROM tasks WHERE id = ? AND status IN (?, ?)",
            [(r["id"], STATUS_DONE, STATUS_SKIPPED) for r in victims],
        )
        if cur.rowcount != len(victims):
            raise core.Conflict("tasks prune: 有任务在删除前状态已变化，事务回滚")
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    if not victims:
        return []
    _mirror_tasks()

    reason = f"清理早于 {cutoff.isoformat()} 的 done/skipped（保留最近 {older_than_days} 天）"
    try:
        for start in range(0, len(victims), _PRUNE_AUDIT_BATCH):
            batch = victims[start : start + _PRUNE_AUDIT_BATCH]
            _audit(
                "tasks-prune",
                "-",
                {
                    "cutoff": cutoff.isoformat(),
                    "older_than_days": older_than_days,
                    "count": len(batch),
                    "offset": start,
                    "total": len(victims),
                    "tasks": [{"id": r["id"], "status": r["status"], "done_ts": r["done_ts"]} for r in batch],
                },
                None,
                reason=reason,
                strict=True,
            )
    except (OSError, ValueError, TypeError, sqlite3.Error, core.Conflict) as e:
        raise core.Validation(
            f"tasks: prune 审计写入失败，已清理 {len(victims)} 条但无法完整追溯：{e}"
        ) from e
    return victims


# ----------------------------------------------------------------- 每日固定


def _daily_templates(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if r["id"].startswith(DAILY_PREFIX) and r["status"] == STATUS_OPEN]


def materialize_daily(*, day: date | None = None, dry_run: bool = False) -> list[str]:
    """把每日固定模板落成当天实例；同日幂等。返回本次新建的实例 id 列表。"""
    day = day or resolve_today()
    compact = day.strftime("%Y%m%d")
    existing = {r["id"]: r for r in load_all()}
    created: list[str] = []

    for tpl in _daily_templates(list(existing.values())):
        slug = tpl["id"].removeprefix(DAILY_PREFIX)
        instance = f"td-{compact}-daily-{slug}"
        if instance in existing:
            continue
        created.append(instance)
        if dry_run:
            continue
        con = _connect_write()
        try:
            con.execute("BEGIN IMMEDIATE")
            if _get(con, instance) is None:
                now = _now_ts()
                con.execute(
                    """INSERT INTO tasks
                         (id, title, due_date, start_time, end_time, category, status,
                          done_ts, source, created_ts, updated_ts)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        instance,
                        tpl["title"],
                        day.isoformat(),
                        tpl["start_time"],
                        tpl["end_time"],
                        tpl["category"],
                        STATUS_OPEN,
                        None,
                        "tasks-prep",
                        now,
                        now,
                    ),
                )
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()
        _mirror_tasks()
        existing[instance] = {"id": instance, "status": STATUS_OPEN}

    if not dry_run and created:
        _audit("tasks-prep", "-", None, {"instances": created})
    return created


# ----------------------------------------------------------------- 迁移导入


def _parse_legacy_markdown(text: str) -> list[dict[str, Any]]:
    """把旧 tasks.md 解析成候选行；只解析，不写库。

    分区决定 due_date；行内 `（截止 YYYY-MM-DD）` 优先，否则取 ID 里的日期。
    模板（td-daily-*）due_date 置空。
    """
    candidates: list[dict[str, Any]] = []
    section = ""
    for raw in text.splitlines():
        sec = _SECTION_RE.match(raw)
        if sec:
            section = sec.group(1)
            continue
        m = _ITEM_RE.match(raw)
        if not m:
            continue
        tid = m.group("id")
        title = m.group("title").strip()
        box = m.group("box").strip()
        status = STATUS_DONE if box in ("x", "X") else STATUS_SKIPPED if box == "~" else STATUS_OPEN

        title = _ORIG_SUFFIX_RE.sub("", title).strip()
        start_time = end_time = None
        tr = _TIME_RANGE_RE.search(title)
        if tr:
            start_time, end_time = tr.group(1), tr.group(2)
            title = _TIME_RANGE_RE.sub("", title).strip()
        due: str | None = None
        if not tid.startswith(DAILY_PREFIX):
            dm = _DUE_SUFFIX_RE.search(title)
            if dm:
                due = dm.group(1)
                title = _DUE_SUFFIX_RE.sub("", title).strip()
            else:
                idm = _ID_DATE_RE.match(tid)
                due = f"{idm.group(1)[:4]}-{idm.group(1)[4:6]}-{idm.group(1)[6:]}" if idm else None
            if "遗留" in section:
                due = due  # 遗留段沿用 ID/截止日期
        candidates.append(
            {
                "id": tid,
                "title": title,
                "due_date": due,
                "start_time": start_time,
                "end_time": end_time,
                "category": "",
                "status": status,
                "done_ts": _now_ts() if status == STATUS_DONE else None,
                "source": "tasks.md",
            }
        )
    return candidates


def _archive_legacy_md(src: Path) -> Path:
    """把旧工作区根的 tasks.md 移进 state/legacy/（不删内容，只换位置，幂等）。

    目标已存在（之前归档过）时用带时间戳的名字，不覆盖旧档案；移动失败返回前抛 OSError。
    """
    legacy_dir = core.WORKSPACE / "state" / "legacy"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    target = legacy_dir / TASKS_MD_NAME
    if target.exists():
        stamp = rtc_clock.now().astimezone().strftime("%Y%m%d-%H%M%S")
        target = legacy_dir / f"tasks.{stamp}.md"
        n = 2
        while target.exists():
            target = legacy_dir / f"tasks.{stamp}-{n}.md"
            n += 1
    shutil.move(str(src), str(target))
    return target


def migrate(*, dry_run: bool = False, confirm_archive: bool = False) -> dict[str, Any]:
    """把旧工作区根 tasks.md 里缺失的任务幂等导入 DB；不删除任何既有行。

    - 库已有同 id：跳过，保留 DB 行（尤其 3 条 done 不被覆盖）；
    - 重复执行：第二次不再插入；
    - dry-run：只汇报将导入哪些，不建库不写库，也不动旧文件；
    - 非 dry-run 且解析出候选（或 ``confirm_archive=True`` 显式确认）时，
      导入成功后把旧工作区根 tasks.md 归档到 ``state/legacy/``（#384：
      工作区根不再留可手写的清单；导出视图改在只读缓存 ``state/export/tasks.md``）；
    - 解析出 0 条候选且未显式确认时，保留旧根文件并提示，避免误搬手写格式不同的清单。
    """
    md = legacy_tasks_md()
    if not md.is_file():
        return {
            "existing": 0,
            "inserted": [],
            "skipped": [],
            "dry_run": dry_run,
            "archived": None,
            "unparsed": False,
        }
    candidates = _parse_legacy_markdown(md.read_text(encoding="utf-8"))

    existing: dict[str, dict[str, Any]] = {}
    if not dry_run:
        existing = {r["id"]: r for r in load_all()}

    inserted: list[str] = []
    skipped: list[str] = []
    now = _now_ts()
    con = None
    try:
        if not dry_run:
            con = _connect_write()
            con.execute("BEGIN IMMEDIATE")
        for cand in candidates:
            if cand["id"] in existing:
                skipped.append(cand["id"])
                continue
            inserted.append(cand["id"])
            if dry_run:
                continue
            assert con is not None
            con.execute(
                """INSERT INTO tasks
                     (id, title, due_date, start_time, end_time, category, status,
                      done_ts, source, created_ts, updated_ts)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    cand["id"],
                    cand["title"],
                    cand["due_date"],
                    cand["start_time"],
                    cand["end_time"],
                    cand["category"],
                    cand["status"],
                    cand["done_ts"],
                    cand["source"],
                    now,
                    now,
                ),
            )
        if not dry_run:
            assert con is not None
            con.commit()
    except Exception:
        if con is not None:
            con.rollback()
        raise
    finally:
        if con is not None:
            con.close()
    if not dry_run:
        _mirror_tasks()

    if inserted and not dry_run:
        _audit("tasks-migrate", "-", None, {"inserted": inserted, "skipped": skipped})

    archived: str | None = None
    if not dry_run and md.is_file() and (candidates or confirm_archive):
        try:
            archived = _archive_legacy_md(md).relative_to(core.WORKSPACE).as_posix()
        except OSError:
            archived = None  # 归档失败不丢数据：旧文件原样留着，导出时会给出提示
    return {
        "existing": len(existing),
        "inserted": inserted,
        "skipped": skipped,
        "dry_run": dry_run,
        "archived": archived,
        "unparsed": not candidates,
    }


# ----------------------------------------------------------------- 导出视图


def _section_rows(rows: list[dict[str, Any]], today: date) -> dict[str, list[dict[str, Any]]]:
    buckets: dict[str, list[dict[str, Any]]] = {
        _SECTION_TODAY: [],
        _SECTION_OVERDUE: [],
        _SECTION_DUE: [],
        _SECTION_BACKLOG: [],
        _SECTION_DAILY: [],
    }
    for r in rows:
        if r["id"].startswith(DAILY_PREFIX):
            if r["status"] == STATUS_OPEN:
                buckets[_SECTION_DAILY].append(r)
            continue
        if r["status"] != STATUS_OPEN:
            continue  # done / skipped 保留在库，不进导出视图
        due = r["due_date"]
        if due is None:
            buckets[_SECTION_BACKLOG].append(r)
        elif due == today.isoformat():
            buckets[_SECTION_TODAY].append(r)
        elif due < today.isoformat():
            buckets[_SECTION_OVERDUE].append(r)
        else:
            buckets[_SECTION_DUE].append(r)
    return buckets


def _render_item(r: dict[str, Any], today: date) -> str:
    box = {STATUS_OPEN: " ", STATUS_DONE: "x", STATUS_SKIPPED: "~"}[r["status"]]
    title = r["title"]
    if r["status"] == STATUS_OPEN and r["due_date"] and r["due_date"] < today.isoformat():
        title = f"{title}（原定 {r['due_date'][5:]}）"
    return f"- [{box}] {r['id']} {title}"


def render_markdown(rows: list[dict[str, Any]] | None = None, *, today: date | None = None) -> str:
    """从 DB 行渲染 tasks.md 导出视图。"""
    today = today or resolve_today()
    rows = rows if rows is not None else load_all()
    buckets = _section_rows(rows, today)
    out: list[str] = [_EXPORT_HEADER]

    def emit(heading: str, items: list[dict[str, Any]], *, empty: str) -> None:
        out.append(f"{heading}\n")
        if items:
            out.extend(_render_item(r, today) + "\n" for r in items)
        else:
            out.append(f"{empty}\n")
        out.append("")

    emit(f"## Today（{today.isoformat()}）", buckets[_SECTION_TODAY], empty="（无）")
    emit(_SECTION_OVERDUE, buckets[_SECTION_OVERDUE], empty="（无）")
    emit(_SECTION_DUE, buckets[_SECTION_DUE], empty="（无）")
    emit(_SECTION_BACKLOG, buckets[_SECTION_BACKLOG], empty="（无）")
    out.append(_SECTION_DAILY + "\n")
    out.append("\n（模板：`td-daily-slug` 跨日稳定，`tasks-prep` 每天生成当天实例）\n\n")
    if buckets[_SECTION_DAILY]:
        out.extend(_render_item(r, today) + "\n" for r in buckets[_SECTION_DAILY])
    else:
        out.append("（无）\n")
    return "".join(out)


def _write_export_view(md: Path, content: str) -> None:
    """原子替换只读导出视图；每次写用独立临时文件，失败时清理。

    写完置只读（#384）：导出缓存人可读、不可顺手改。下次要覆盖时先临时去掉
    只读位（Windows 不允许替换只读目标文件），替换成功后重新置只读。
    """
    tmp = md.with_name(f".{md.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    unlocked = False
    try:
        tmp.write_text(content, encoding="utf-8")
        if md.exists():
            with contextlib.suppress(OSError):
                os.chmod(md, WRITABLE_MODE)
                unlocked = True
        os.replace(tmp, md)
        os.chmod(md, EXPORT_MODE)
    except BaseException:
        # 覆盖失败时把临时可写位恢复回来，避免旧视图被留在可手写状态。
        if unlocked and md.exists():
            with contextlib.suppress(OSError):
                os.chmod(md, EXPORT_MODE)
        tmp.unlink(missing_ok=True)
        raise


def export_markdown() -> Path:
    """把 DB 重新生成到只读缓存 `state/export/tasks.md`；写失败抛错由命令层兜底。"""
    md = tasks_md()
    md.parent.mkdir(parents=True, exist_ok=True)
    with core._exclusive_file_lock(md):
        _write_export_view(md, render_markdown())
    if legacy_tasks_md().is_file():
        print(
            "tasks: 注意工作区根还有旧的 tasks.md（已不再使用，导出视图在 state/export/tasks.md）；"
            "请运行 rtc tasks migrate 导入并归档，或确认无用后用 rtc tasks migrate --archive-legacy "
            "归档 / 手动删除",
            file=sys.stderr,
        )
    return md


def render_vtodo_ics(rows: list[dict[str, Any]] | None = None) -> str:
    """把任务清单渲染为 VTODO .ics（只读派生出口，#275）。

    每日固定模板输出 RRULE:FREQ=DAILY；已有模板的当天实例不重复导出。
    """
    import rtc_ics

    rows = rows if rows is not None else load_all()
    templates = {r["id"].removeprefix(DAILY_PREFIX) for r in rows if r["id"].startswith(DAILY_PREFIX)}
    picked: list[dict[str, Any]] = []
    for row in rows:
        match = re.fullmatch(r"td-\d{8}-daily-(.+)", row["id"])
        if match and match.group(1) in templates:
            continue
        picked.append(row)
    return rtc_ics.render_tasks_calendar(picked)


def _remove_export_line(task_id: str) -> bool:
    """done 的增量导出：从现有 tasks.md 移除该任务行，不重读全表（#246）。

    前提不满足（文件缺失 / Today 标题不是今天 / 找不到该行 / 无前置分区标题）返回 False，
    调用方回退到全量 export_markdown，不静默留下过期视图。
    """
    md = tasks_md()
    with core._exclusive_file_lock(md):
        if not md.exists():
            return False
        try:
            text = md.read_text(encoding="utf-8")
        except OSError:
            return False
        if f"## Today（{resolve_today().isoformat()}）" not in text:
            return False
        prefix = f"- [ ] {task_id} "
        lines = text.splitlines(keepends=True)
        idx = next((i for i, line in enumerate(lines) if line.startswith(prefix)), None)
        if idx is None:
            return False
        del lines[idx]
        sec_start = next((i for i in range(idx - 1, -1, -1) if lines[i].startswith("## ")), None)
        if sec_start is None:
            return False
        sec_end = next(
            (i for i in range(sec_start + 1, len(lines)) if lines[i].startswith("## ")), len(lines)
        )
        if not any(line.startswith("- [") for line in lines[sec_start:sec_end]) and not any(
            "（无）" in line for line in lines[sec_start:sec_end]
        ):
            last = max(i for i in range(sec_start, sec_end) if lines[i].strip())
            lines.insert(last + 1, "（无）\n")
        _write_export_view(md, "".join(lines))
        return True


# ----------------------------------------------------------------- 摘要注入


def summary(*, today: date | None = None) -> dict[str, Any] | None:
    """供状态注入读的只读摘要；库不存在 / 损坏返回 None（不崩、不建库）。"""
    rows = load_all()
    if not rows:
        return None
    today = today or resolve_today()
    buckets = _section_rows(rows, today)
    items = [f"{r['id']} {r['title']}" for r in buckets[_SECTION_TODAY][:5]]
    return {
        "today": len(buckets[_SECTION_TODAY]),
        "overdue": len(buckets[_SECTION_OVERDUE]),
        "daily": len(buckets[_SECTION_DAILY]),
        "items": items,
    }


# ----------------------------------------------------------------- 命令面


def _print_rows(rows: list[dict[str, Any]], as_json: bool) -> None:
    if as_json:
        print(__import__("json").dumps(rows, ensure_ascii=False, indent=2))
        return
    for r in rows:
        due = r["due_date"] or "无日期"
        print(f"{r['status']:<8} {r['id']}  {r['title']}  截止 {due}")


def run(args: argparse.Namespace) -> int:
    action = args.tasks_action
    # 位置参数与 --id 同口径：--id 优先，缺省退回位置参数。
    if not getattr(args, "id", None) and getattr(args, "pos_id", None):
        args.id = args.pos_id
    # 测试 / 回溯时刻：冻结锚点，保证导出与分组按同一受控时钟当天算。
    prev_test_now = None
    froze_test_now = False
    if getattr(args, "now", None):
        prev_test_now = rtc_clock._TEST_NOW
        rtc_clock.set_test_now(args.now, force=True)
        froze_test_now = True
    try:
        if action == "list":
            rows = load_all()
            if getattr(args, "status", None):
                rows = [r for r in rows if r["status"] == args.status]
            _print_rows(rows, getattr(args, "json", False))
            return 0

        if action == "export":
            ics_target = getattr(args, "ics", None)
            if ics_target is not None:
                rows = load_all()
                if not rows:
                    print("tasks: 没有可导出的任务", file=sys.stderr)
                    return 4
                text = render_vtodo_ics(rows)
                target = str(ics_target).strip()
                if target:
                    out = Path(target)
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_text(text, encoding="utf-8", newline="")
                    print(f"tasks: 已导出 VTODO ICS 到 {out}", file=sys.stderr)
                else:
                    stream = cast(Any, sys.stdout)
                    buf = getattr(stream, "buffer", None)
                    if buf is not None:
                        buf.write(text.encode("utf-8"))
                        buf.flush()
                    else:
                        stream.write(text)
                return 0
            export_markdown()
            print(
                "tasks: 导出视图已更新：state/export/tasks.md（只读缓存，来自 state/rtc.db 任务库）",
                file=sys.stderr,
            )
            return 0

        if action == "show":
            rows = [r for r in load_all() if r["id"] == args.id]
            if not rows:
                print(f"tasks: 找不到 {args.id}", file=sys.stderr)
                return 4
            _print_rows(rows, getattr(args, "json", False))
            return 0

        if action == "add":
            task_id, inserted = add_task(
                title=args.title,
                task_id=args.id,
                due_date=args.due,
                start_time=args.start,
                end_time=args.end,
                category=args.category or "",
                status=args.status or STATUS_OPEN,
                daily=args.daily,
            )
            export_markdown()
            print(f"tasks: {'已新增' if inserted else '已存在，跳过'} {task_id}", file=sys.stderr)
            return 0

        if action == "done":
            result = set_done(args.id, at=getattr(args, "at", None))
            if result == "not-found":
                print(f"tasks: 找不到 {args.id}", file=sys.stderr)
                return 4
            if result == "done":
                if not _remove_export_line(args.id):
                    export_markdown()
                msg = f"tasks: {args.id} 已完成"
            elif result == "updated":
                export_markdown()
                msg = f"tasks: {args.id} 完成时间已更正"
            else:
                export_markdown()
                msg = f"tasks: {args.id} 已是完成态"
            print(msg, file=sys.stderr)
            return 0

        if action == "undo":
            result = undo_done(args.id)
            if result == "not-found":
                print(f"tasks: 找不到 {args.id}", file=sys.stderr)
                return 4
            export_markdown()
            print(
                f"tasks: {args.id} 已恢复未完成" if result == "undone" else f"tasks: {args.id} 已是未完成态",
                file=sys.stderr,
            )
            return 0

        if action == "edit":
            result = edit_task(
                args.id,
                title=args.title,
                due_date=args.due if args.due is not None else "__keep__",
                start_time=args.start if args.start is not None else "__keep__",
                end_time=args.end if args.end is not None else "__keep__",
                category=args.category if args.category is not None else "__keep__",
                status=args.status,
            )
            if result == "not-found":
                print(f"tasks: 找不到 {args.id}", file=sys.stderr)
                return 4
            export_markdown()
            print(
                f"tasks: {args.id} 已更新" if result == "edited" else f"tasks: {args.id} 无变化",
                file=sys.stderr,
            )
            return 0

        if action == "delete":
            result = delete_task(args.id)
            if result == "not-found":
                print(f"tasks: 找不到 {args.id}", file=sys.stderr)
                return 4
            export_markdown()
            print(f"tasks: {args.id} 已删除", file=sys.stderr)
            return 0

        if action == "prep":
            day = None
            if args.date:
                try:
                    day = date.fromisoformat(args.date)
                except ValueError:
                    print(f"tasks: 日期看不懂：{args.date}（要 YYYY-MM-DD）", file=sys.stderr)
                    return 3
            days = int(getattr(args, "days", 1) if getattr(args, "days", None) is not None else 1)
            if days < 1:
                print("tasks: --days 必须 ≥ 1", file=sys.stderr)
                return 3
            if day is not None and days > 1:
                print("tasks: --date 与 --days>1 不能同时使用", file=sys.stderr)
                return 3
            base_day = day or resolve_today()
            created: list[str] = []
            for offset in range(days):
                created.extend(materialize_daily(day=base_day + timedelta(days=offset), dry_run=args.dry_run))
            if args.dry_run:
                for tid in created:
                    print(tid)
                return 0
            export_markdown()
            open_today = [
                r for r in load_all() if r["status"] == STATUS_OPEN and r["due_date"] == base_day.isoformat()
            ]
            if len(open_today) > 12:
                print(
                    f"tasks: Today 已有 {len(open_today)} 条，超过 12 条建议上限（未截断）", file=sys.stderr
                )
            suffix = f"（{days} 天）" if days > 1 else ""
            print(f"tasks: 已生成 {len(created)} 条每日固定项{suffix}", file=sys.stderr)
            return 0

        if action == "prune":
            older = getattr(args, "older_than", None)
            if older is None:
                print("tasks: prune 需要 --older-than N（天）", file=sys.stderr)
                return 3
            victims = prune_tasks(int(older), dry_run=args.dry_run)
            if args.dry_run:
                for row in victims:
                    print(row["id"])
                print(f"tasks: dry-run 将清理 {len(victims)} 条旧任务", file=sys.stderr)
                return 0
            print(f"tasks: 已清理 {len(victims)} 条超过 {older} 天的 done/skipped 任务", file=sys.stderr)
            return 0

        if action == "migrate":
            mig = migrate(dry_run=args.dry_run, confirm_archive=args.archive_legacy)
            if mig["unparsed"] and legacy_tasks_md().is_file():
                print(
                    "tasks: 旧根 tasks.md 未解析出可导入的任务，已保留原文件（未归档）；"
                    "请核对格式，或确认无用后用 rtc tasks migrate --archive-legacy 归档 / 手动删除",
                    file=sys.stderr,
                )
            if args.dry_run:
                print(f"tasks: dry-run 将导入 {len(mig['inserted'])} 条，跳过 {len(mig['skipped'])} 条")
                for tid in mig["inserted"]:
                    print(f"  + {tid}")
                return 0
            export_markdown()
            if mig.get("archived"):
                print(
                    f"tasks: 旧工作区根 tasks.md 已归档到 {mig['archived']}；"
                    "导出视图在 state/export/tasks.md（只读）",
                    file=sys.stderr,
                )
            print(
                f"tasks: 迁移完成：导入 {len(mig['inserted'])} 条，"
                f"保留既有 {mig['existing']} 条（跳过 {len(mig['skipped'])} 条）",
                file=sys.stderr,
            )
            return 0

        print(f"tasks: 未知动作 {action!r}", file=sys.stderr)
        return 3
    except core.Validation as e:
        print(f"tasks: {e}", file=sys.stderr)
        return 3
    except (sqlite3.Error, OSError) as e:
        print(f"tasks: 写入失败（{type(e).__name__}: {e}）", file=sys.stderr)
        return 3
    finally:
        # --now 只作用于本次调用；进程内连续调用不能污染后续命令/测试。
        if froze_test_now:
            prev_iso = prev_test_now.isoformat() if prev_test_now is not None else None
            rtc_clock.set_test_now(prev_iso, force=True)


def register(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """在 rtc_core 的子命令表里注册 ``tasks`` 命令面。"""
    st = sub.add_parser("tasks", help="任务清单：DB 为唯一真相，导出视图 state/export/tasks.md（只读缓存）")
    st.add_argument(
        "tasks_action",
        choices=[
            "list",
            "export",
            "show",
            "add",
            "done",
            "undo",
            "edit",
            "delete",
            "prep",
            "migrate",
            "prune",
        ],
        help="子动作",
    )
    st.add_argument("pos_id", nargs="?", default=None, help="任务 id（位置参数）")
    st.add_argument("--id", dest="id", default=None, help="任务 id（等价位置参数）")
    st.add_argument("--title", help="任务标题（add/edit）")
    st.add_argument("--due", help="截止日期 YYYY-MM-DD（add/edit）")
    st.add_argument("--start", help="开始时刻 HH:MM（add/edit）")
    st.add_argument("--end", help="结束时刻 HH:MM（add/edit）")
    st.add_argument("--category", help="分类（add/edit）")
    st.add_argument("--status", choices=sorted(STATUSES), help="状态（add/edit）")
    st.add_argument("--at", help="done：事后补/更正准确完成时间（HH:MM、YYYY-MM-DD HH:MM 或 ISO 8601）")
    st.add_argument("--daily", action="store_true", help="新增为每日固定模板（td-daily-slug）")
    st.add_argument("--date", help="prep：生成哪一天 YYYY-MM-DD（默认今天）")
    st.add_argument("--days", type=int, default=1, help="prep：从当天起预生成未来 N 天（默认 1；2 = 含明天）")
    st.add_argument(
        "--older-than", dest="older_than", type=int, help="prune：清理多少天前的 done/skipped（天，≥1）"
    )
    st.add_argument("--now", help="覆盖当前时刻（ISO 8601，测试 / 回溯用；缺省取本机时钟）")
    st.add_argument("--dry-run", action="store_true", help="只预演，不落盘")
    st.add_argument(
        "--archive-legacy",
        action="store_true",
        help="migrate：即使未解析出可导入任务也归档旧根 tasks.md（已确认该文件无需导入）",
    )
    st.add_argument("--json", action="store_true", help="list/show 输出 JSON")
    st.add_argument(
        "--ics",
        nargs="?",
        const="",
        default=None,
        metavar="路径",
        help="export：导出 VTODO .ics；给路径写文件，省略路径写 stdout",
    )
    st.set_defaults(func=run)


# 供旧入口兼容调用：tasks-prep 委托到 DB 路径。
def run_prep(args: argparse.Namespace) -> int:
    args.tasks_action = "prep"
    return run(args)
