"""不可变操作审计日志：``state/audit.jsonl``（JSON Lines，只追加）。

与 ``state/history.db`` 的分工：

- ``history.db`` 是执行历史的**派生索引**（可删可重建，参与统计聚合）；
- ``audit.jsonl`` 是只追加的**事件溯源流**：谁（``actor``）从哪个子命令
  （``source``）把哪个逻辑目标（``target``）从旧值（``old``）改成新值
  （``new``），何时（``ts``）、为什么（``reason``）。

语义口径（与 ``docs/behavior-contract.md`` 同一份契约的两处渲染）：

- **append-only**：本模块只暴露追加与读取，没有任何重写 / 删除 / 截断接口；
  既有行落盘后字节不变。
- **原子单行**：一条记录 = 一次 ``O_APPEND`` 写完整行 + 换行；多进程并发追加
  不允许出现半截行或撕裂缝。
- **失败不阻断**：默认写日志失败只打 stderr 一行，绝不冒泡成 Traceback，不影响主
  操作——审计不参与判定（与心跳、history.db 同一口径）；调用方显式要求
  ``strict=True`` 时改为上抛异常，供不可逆操作确认留痕成功。
- **隐私**：``target`` 只用逻辑 id（窗口 id / 命令作用对象），不记绝对路径、
  token、投递正文。
- **不是唯一真相源**：本批账本仍以 ``state/alarms.json`` /
  ``rules/routines.json`` 为准；审计流用于事后追溯与按时点回放重建。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
from collections.abc import Iterator
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

import rtc_clock
import rtc_core as core
import rtc_db as state_db
import rtc_logcontract as logcontract
import rtc_profile as profile

__all__ = [
    "AUDIT_NAME",
    "ACTOR_USER",
    "ACTOR_PROGRAM",
    "ACTOR_MODEL",
    "audit_path",
    "record",
    "read_events",
    "replay_state",
    "replay_routine",
]

AUDIT_NAME = "audit.jsonl"

# 当前审计文件超过该字节数时，在下一次追加前轮转压缩到 state/archive/。
# 环境变量 RTC_AUDIT_MAX_BYTES 可覆盖（测试用小阈值）；0 表示禁用自动轮转。
AUDIT_MAX_BYTES_DEFAULT = 8 * 1024 * 1024
AUDIT_ARCHIVE_DIR = "archive"
AUDIT_ARCHIVE_PREFIX = "audit-"

# 轮转名格式：audit-<墙钟>-<单调序号>-<内容哈希>.jsonl.gz；序号保证同秒多次轮转不撞名。
_ARCHIVE_NAME_RE = re.compile(r"^audit-\d{8}T\d{6}-(\d{6})-[0-9a-f]{8}\.jsonl\.gz$")

# actor 取值：谁做的。
# - program：确定性 cron / 程序自动写（plan / due / recovery / 预排激活…）
# - user：本机交互命令直接调用（ack / check / cancel / postpone / set-time…）
# - model：模型或外部适配器代操作（如 ack --source external）
ACTOR_USER = "user"
ACTOR_PROGRAM = "program"
ACTOR_MODEL = "model"
ACTORS = frozenset({ACTOR_USER, ACTOR_PROGRAM, ACTOR_MODEL})


def audit_path() -> Path:
    """审计日志路径（跟随当前工作区）。"""
    return core.WORKSPACE / "state" / AUDIT_NAME


def _normalize_actor(actor: str) -> str:
    """未知 actor 归到 program，既不抛栈也不塞进非法枚举值。"""
    return actor if actor in ACTORS else ACTOR_PROGRAM


def _audit_max_bytes() -> int:
    raw = os.environ.get("RTC_AUDIT_MAX_BYTES")
    if raw is None:
        return AUDIT_MAX_BYTES_DEFAULT
    try:
        return max(0, int(raw))
    except ValueError:
        return AUDIT_MAX_BYTES_DEFAULT


def _archive_paths_for(p: Path) -> list[Path]:
    d = p.parent / AUDIT_ARCHIVE_DIR
    if not d.is_dir():
        return []
    return sorted(x for x in d.glob(f"{AUDIT_ARCHIVE_PREFIX}*.jsonl.gz") if x.is_file())


def archive_paths() -> list[Path]:
    """已轮转压缩的审计分片，按文件名（时间戳）升序。"""
    return _archive_paths_for(audit_path())


def _unique_tmp(parent: Path, prefix: str, suffix: str = ".tmp") -> tuple[int, Path]:
    """创建 O_EXCL 唯一临时文件，返回 (fd, path)，避免可预测名称与符号链接跟随。"""
    parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=str(parent), prefix=prefix, suffix=suffix)
    return fd, Path(name)


def _next_archive_seq(archive_dir: Path) -> int:
    """从既有分片推导下一个单调序号，避免同秒撞名或覆盖旧分片。"""
    seq = 0
    for p in archive_dir.glob(f"{AUDIT_ARCHIVE_PREFIX}*.jsonl.gz"):
        m = _ARCHIVE_NAME_RE.match(p.name)
        if m:
            seq = max(seq, int(m.group(1)))
    return seq + 1


def _rotate_locked(p: Path, stamp: datetime) -> Path | None:
    """在持有写锁的前提下，把当前审计文件压缩归档并清空当前文件。

    归档名用轮转墙钟 + 单调序号 + 内容哈希，保证排序稳定且同秒重复轮转不撞名；
    压缩失败时保留当前文件不动，绝不丢审计行。
    """
    try:
        raw = p.read_bytes()
    except OSError:
        return None
    if not raw.strip():
        return None
    archive_dir = p.parent / AUDIT_ARCHIVE_DIR
    archive_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(raw).hexdigest()[:8]
    seq = _next_archive_seq(archive_dir)
    name = f"{AUDIT_ARCHIVE_PREFIX}{stamp.astimezone().strftime('%Y%m%dT%H%M%S')}-{seq:06d}-{digest}.jsonl.gz"
    final = archive_dir / name
    if not final.exists():
        fd, tmp = _unique_tmp(archive_dir, f".{name}.")
        try:
            with (
                os.fdopen(fd, "wb") as raw_fh,
                gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, compresslevel=6) as fh,
            ):
                fh.write(raw)
            os.replace(tmp, final)
        finally:
            tmp.unlink(missing_ok=True)
    # 用同目录唯一空文件原子替换当前文件：读方要么读到旧内容，要么读到空文件，不会看到半截。
    fd, empty = _unique_tmp(p.parent, f".{p.name}.", suffix=".empty")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(empty, p)
    finally:
        empty.unlink(missing_ok=True)
    return final


def _append_line(payload: dict[str, Any]) -> None:
    """把一条记录原子追加到日志：持 sidecar 互斥锁后，一次 O_APPEND 写完整行 + 换行。

    单行负载很小（几十到几百字节）。Windows 上 ``O_APPEND`` 跨进程不保证原子
    追加，因此先走核心同一套 sidecar + OS 锁协议把写入者串行化；临界区内单次
    ``os.write`` 写完整行，再 ``fsync``。既有行不会被打开后重写——本函数只以
    追加方式打开，模块也不提供任何重写 / 删除接口。
    """
    p = audit_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, ensure_ascii=False, default=str) + "\n").encode("utf-8")
    limit = _audit_max_bytes()
    with core._exclusive_file_lock(p):
        if limit and p.exists() and p.stat().st_size >= limit:
            # 用轮转墙钟而非事件时间命名，避免历史事件时间造成归档名乱序。
            try:
                _rotate_locked(p, rtc_clock.now())
            except OSError as e:
                print(f"audit: 轮转失败（{type(e).__name__}: {e}），本轮继续写当前文件", file=sys.stderr)
        fd = os.open(
            str(p),
            os.O_CREAT | os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0),
            0o600,
        )
        try:
            n = os.write(fd, data)
            if n != len(data):
                raise OSError(f"审计日志短写：{n}/{len(data)} 字节")
            os.fsync(fd)
        finally:
            os.close(fd)
        # 同一把锁内同步落 rtc.db：轮转分片与统一库都保留完整事件流（#367）。
        # rtc_db 只依赖 rtc_logcontract（无环），不会引入循环导入；失败由 record() 统一兜底不阻断主操作。
        state_db.append_audit_event(core.WORKSPACE, payload)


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
    elapsed_ms: int | None = None,
) -> None:
    """追加一条审计记录。默认任何失败都只打 stderr，不阻断主操作；``strict=True`` 时上抛。

    ``action``：动作名（plan / due-fire / due-pre-remind / due-ladder /
    due-missed / due-policy-close / due-receipt-close / ack / snooze / check /
    cancel / cancel-undo / complete / disable / enable / postpone / set-time /
    add / edit / prune-expired / recovery / restore-backup …）。
    ``target``：逻辑作用对象（窗口 id；账本级事件用 ``"-"``）。
    ``old`` / ``new``：变更前后的关键值（窗口定义 / 窗口运行时字段 / 账本摘要）。
    ``reason``：可空备注（如撤销打勾、冲突回滚），不写投递正文与个人信息。
    ``elapsed_ms``：可选耗时；未传时取当前命令计时器的 elapsed_ms（无计时上下文则省略）。

    新记录走统一信封（见 ``docs/logging-contract.md``）：域字段落在 ``attributes``，
    同时投影到旧顶层键；既有读取路径不受影响。
    """
    try:
        stamp = ts or rtc_clock.now().astimezone()
        if elapsed_ms is None:
            timing = profile.current_timing()
            if timing is not None:
                elapsed_ms = timing.elapsed_ms()
        attributes: dict[str, Any] = {
            "target": target,
            "actor": _normalize_actor(actor),
            "source": source,
            "old": deepcopy(old),
            "new": deepcopy(new),
            "reason": reason,
        }
        if elapsed_ms is not None:
            attributes["elapsed_ms"] = elapsed_ms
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
        if elapsed_ms is not None:
            payload["elapsed_ms"] = elapsed_ms
        _append_line(payload)
    except (OSError, ValueError, TypeError, sqlite3.Error, core.Conflict) as e:
        if strict:
            raise
        print(f"audit: 写入失败（{type(e).__name__}: {e}），本轮审计可能少一条", file=sys.stderr)


def _read_lines(p: Path) -> list[str]:
    if not p.exists():
        return []
    try:
        if p.suffix == ".gz":
            with gzip.open(p, "rt", encoding="utf-8") as fh:
                text = fh.read()
        else:
            text = p.read_text(encoding="utf-8")
    except (OSError, EOFError, UnicodeDecodeError) as e:
        # 坏 gzip / 截断分片不拖垮整条回放流，留一行诊断。
        print(f"audit: 分片 {p.name} 读取失败（{type(e).__name__}: {e}），已跳过", file=sys.stderr)
        return []
    # 只按 \n 分行：splitlines() 会切开合法 JSON 字符串里的 U+2028/U+2029（#381）。
    return logcontract.split_lines(text)


def read_events(path: Path | None = None) -> list[dict[str, Any]]:
    """读回全部审计记录，按落盘顺序返回（旧分片在前、当前文件在后）。

    不传 ``path`` 或传当前 ``audit.jsonl`` 时，会自动串上 ``state/archive/`` 里
    已轮转的压缩分片，回放/追溯不因轮转断档。空文件 / 不存在返回空列表。
    容错读取：坏行 / 半截行 / 非对象跳过，不让一条坏记录拖垮回放；严格结构校验
    走 ``rtc.py logs verify``（见 ``docs/logging-contract.md``）。
    """
    if path is None:
        p = audit_path()
        files = [*archive_paths(), p]
    else:
        p = path
        files = [p] if p.suffix == ".gz" else [*_archive_paths_for(p), p]
    out: list[dict[str, Any]] = []
    for f in files:
        for raw in _read_lines(f):
            if not raw.strip():
                continue
            try:
                row: Any = json.loads(raw)
            except json.JSONDecodeError:
                continue
            normalized = logcontract.normalize(row, component=logcontract.COMPONENT_AUDIT)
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
    """按时间回放审计流，重建某时点的账本（``alarms.json`` 形态）。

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
