"""不可变操作审计日志：``state/rtc.db`` 的 ``audit_events`` 表（只追加）。

与 ``history.db`` 的分工：

- ``history.db`` 是执行历史的**派生索引**（可删可重建，参与统计聚合）；
- ``audit_events`` 是只追加的**事件溯源流**：谁（``actor``）从哪个子命令
  （``source``）把哪个逻辑目标（``target``）从旧值（``old``）改成新值
  （``new``），何时（``ts``）、为什么（``reason``）。

语义口径（与 ``docs/behavior-contract.md`` 同一份契约的两处渲染）：

- **append-only**：本模块只暴露追加与读取，没有任何重写 / 删除 / 截断接口；
  既有行落盘后不变。
- **原子单行**：写入由 SQLite 事务保证；多进程并发追加不出现半截记录。
- **失败不阻断**：默认写日志失败只打 stderr 一行，绝不冒泡成 Traceback，不影响主
  操作——审计不参与判定（与心跳、history.db 同一口径）；调用方显式要求
  ``strict=True`` 时改为上抛异常，供不可逆操作确认留痕成功。
- **隐私**：``target`` 只用逻辑 id（窗口 id / 命令作用对象），不记绝对路径、
  token、投递正文。
- **唯一真相源**：运行状态真相统一收在 ``state/rtc.db``；审计流用于事后追溯与
  按时点回放重建。
"""

from __future__ import annotations

import sqlite3
import sys
from collections.abc import Iterator
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

import rtc_clock
import rtc_core as core
import rtc_db as state_db
import rtc_logcontract as logcontract

__all__ = [
    "ACTOR_USER",
    "ACTOR_PROGRAM",
    "ACTOR_MODEL",
    "record",
    "read_events",
    "replay_state",
    "replay_routine",
]

# actor 取值：谁做的。
# - program：确定性 cron / 程序自动写（plan / due / recovery / 预排激活…）
# - user：本机交互命令直接调用（ack / check / cancel / postpone / set-time…）
# - model：模型或外部适配器代操作（如 ack --source external）
ACTOR_USER = "user"
ACTOR_PROGRAM = "program"
ACTOR_MODEL = "model"
ACTORS = frozenset({ACTOR_USER, ACTOR_PROGRAM, ACTOR_MODEL})


def _normalize_actor(actor: str) -> str:
    """未知 actor 归到 program，既不抛栈也不塞进非法枚举值。"""
    return actor if actor in ACTORS else ACTOR_PROGRAM


def record(
    action: str,
    target: str,
    *,
    actor: str,
    source: str,
    old: Any = None,
    new: Any = None,
    reason: str | None = None,
    ts: datetime | None = None,
    strict: bool = False,
) -> None:
    """追加一条审计记录。默认任何失败都只打 stderr，不阻断主操作；``strict=True`` 时上抛。

    ``action``：动作名（plan / due-fire / due-pre-remind / due-ladder /
    due-missed / due-policy-close / due-receipt-close / ack / snooze / check /
    cancel / cancel-undo / complete / disable / enable / postpone / set-time /
    add / edit / prune-expired / recovery / restore-backup …）。
    ``target``：逻辑作用对象（窗口 id；账本级事件用 ``"-"``）。
    ``old`` / ``new``：变更前后的关键值（窗口定义 / 窗口运行时字段 / 账本摘要）。
    ``reason``：可空备注（如撤销打勾、冲突回滚），不写投递正文与个人信息。

    新记录走统一信封（见 ``docs/logging-contract.md``）：域字段落在 ``attributes``，
    同时投影到旧顶层键；既有读取路径不受影响。
    """
    try:
        stamp = ts or rtc_clock.now().astimezone()
        attributes: dict[str, Any] = {
            "target": target,
            "actor": _normalize_actor(actor),
            "source": source,
            "old": deepcopy(old),
            "new": deepcopy(new),
            "reason": reason,
        }
        payload = logcontract.build_record(
            component=logcontract.COMPONENT_AUDIT,
            body=action,
            attributes=attributes,
            at=stamp,
        )
        # 旧顶层键投影到磁盘：既有读取路径直接取 action/target/...；域字段权威落点在
        # attributes（投影键的契约说明见 docs/logging-contract.md §4）。
        payload.update(logcontract.project_legacy(payload["component"], payload["attributes"]))
        payload["action"] = action
        payload["ts"] = payload["timestamp"]
        with core._exclusive_file_lock(state_db.db_path(core.WORKSPACE)):
            state_db.append_audit_event(core.WORKSPACE, payload)
    except (OSError, ValueError, TypeError, sqlite3.Error, core.Conflict) as e:
        if strict:
            raise
        print(f"audit: 写入失败（{type(e).__name__}: {e}），本轮审计可能少一条", file=sys.stderr)


def read_events(workspace: Path | None = None) -> list[dict[str, Any]]:
    """读回全部审计记录，按写库顺序返回（``audit_events`` 表）。

    ``workspace`` 为空时读当前工作区。容错读取：坏行 / 非对象跳过，不让一条坏
    记录拖垮回放；严格结构校验走 ``rtc.py logs verify``（见 ``docs/logging-contract.md``）。
    """
    ws = workspace if workspace is not None else core.WORKSPACE
    out: list[dict[str, Any]] = []
    for raw in state_db.read_audit(ws):
        normalized = logcontract.normalize(raw, component=logcontract.COMPONENT_AUDIT)
        if normalized is not None:
            out.append(normalized)
    return out


# 账本级事件：回放时直接用 new 里的顶层字段与 windows 整份替换。
_LEDGER_EVENTS = frozenset({"plan", "prebuilt-promote", "recovery"})

_STATE_TOP_KEYS = (
    "version",
    "rev",
    "planDate",
    "planKind",
    "timezone",
    "generatedBy",
    "generatedAt",
)


def _as_datetime(value: Any) -> datetime | None:
    """解析本模块自身写入的 RFC 3339/9557 时间戳（含 ``[IANA]`` 注解）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else None
    try:
        parsed = logcontract.parse_timestamp(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _events_up_to(events: list[dict[str, Any]], at: datetime | str | None) -> Iterator[dict[str, Any]]:
    """按落盘顺序筛出 ``ts <= at`` 的事件；``at`` 为空表示全部回放。"""
    cutoff = _as_datetime(at)
    if at is not None and cutoff is None:
        print(f"audit: 回放时点无法解析（{at!r}），已放弃按时点过滤", file=sys.stderr)
        return
    for event in events:
        if cutoff is None:
            yield event
            continue
        raw_ts = event.get("ts") or event.get("timestamp")
        ts = _as_datetime(raw_ts)
        if ts is None:
            print(f"audit: 事件时间戳无法解析（{raw_ts!r}），回放跳过该事件", file=sys.stderr)
            continue
        if ts <= cutoff:
            yield event


def _find_window(state: dict[str, Any], wid: str) -> dict[str, Any] | None:
    for w in state.get("windows", []) or []:
        if isinstance(w, dict) and w.get("id") == wid:
            return w
    return None


def _apply_state_event(state: dict[str, Any], event: dict[str, Any]) -> None:
    action = str(event.get("action") or "")
    new = event.get("new")
    if action in _LEDGER_EVENTS:
        if not isinstance(new, dict):
            return
        for key in _STATE_TOP_KEYS:
            if key in new:
                state[key] = deepcopy(new[key])
        if isinstance(new.get("windows"), list):
            state["windows"] = deepcopy(new["windows"])
        if "history" in new:
            state["history"] = deepcopy(new["history"])
        return
    wid = event.get("target")
    if not isinstance(wid, str) or not wid:
        return
    win = _find_window(state, wid)
    if win is None:
        # 事件对应的窗口不在当前账本（早于基线 / 已归档）：不凭空造窗口。
        return
    if isinstance(new, dict) and "window" in new:
        # 账本侧事件：{"rev": 账本 rev, "window": 窗口快照}。
        if isinstance(new["window"], dict):
            win.update(deepcopy(new["window"]))
        if "rev" in new:
            state["rev"] = deepcopy(new["rev"])
    elif isinstance(new, dict):
        win.update(deepcopy(new))
        if "rev" in new:
            state["rev"] = deepcopy(new["rev"])


def replay_state(
    events: list[dict[str, Any]],
    *,
    base: dict[str, Any] | None = None,
    at: datetime | str | None = None,
) -> dict[str, Any]:
    """按时间回放审计流，重建某时点的账本（``alarm_slots`` 载荷形态）。

    ``base``：回放起点快照（通常是更早的一份真实账本）；为空时从空骨架起步。
    ``at``：只回放 ``ts <= at`` 的事件；为空回放全部。

    回放是纯函数：不读磁盘、不写文件、不改入参。
    """
    state: dict[str, Any] = (
        deepcopy(base)
        if isinstance(base, dict)
        else {
            "version": 1,
            "rev": 0,
            "windows": [],
            "history": [],
        }
    )
    if not isinstance(state.get("windows"), list):
        state["windows"] = []
    if not isinstance(state.get("history"), list):
        state["history"] = []
    for event in _events_up_to(events, at):
        _apply_state_event(state, event)
    return state


def replay_routine(
    events: list[dict[str, Any]],
    *,
    base: dict[str, Any] | None = None,
    at: datetime | str | None = None,
) -> dict[str, Any]:
    """按时间回放审计流，重建某时点的时刻表窗口集合（``routines.json`` 形态）。

    只重建 ``alarmWindows``；顶层其它字段沿用 ``base``。窗口顺序不保证与原表
    一致（事件溯源不保留列表位置），逐字段比对时按 id 索引。
    """
    routine: dict[str, Any] = deepcopy(base) if isinstance(base, dict) else {"version": 1}
    windows: dict[str, dict[str, Any]] = {}
    for w in routine.get("alarmWindows") or []:
        if isinstance(w, dict) and isinstance(w.get("id"), str):
            windows[w["id"]] = deepcopy(w)
    for event in _events_up_to(events, at):
        action = str(event.get("action") or "")
        wid = event.get("target")
        new = event.get("new")
        if not isinstance(wid, str) or not wid:
            continue
        if action in {"add", "edit"} and isinstance(new, dict):
            windows[wid] = deepcopy(new)
        elif action in {"set-time", "postpone", "cancel", "complete", "disable", "enable"}:
            if wid in windows and isinstance(new, dict):
                windows[wid].update(deepcopy(new))
        elif action == "remove-window":
            windows.pop(wid, None)
        elif action == "prune-expired" and isinstance(new, dict):
            for removed in new.get("removed") or []:
                windows.pop(str(removed), None)
    routine["alarmWindows"] = [windows[k] for k in sorted(windows)]
    return routine
