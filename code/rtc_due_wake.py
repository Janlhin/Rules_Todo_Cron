#!/usr/bin/env python3
"""rtc_due_wake.py — 在 rtc-due 的停摆恢复 tick 后，零系统设置地唤醒模型。

为什么放在 rtc-due 里（不装 schtasks / 启动项 / 新 cron）：
  每 5 分钟已有的 Hermes cron `rtc-due` 会在停摆后第一次 tick 由 #103 自动
  归档 missed、重建当天计划并打印恢复提示。本模块只在**本次 due 新产生了一条
  recovery 事件**时工作：
    1. 调只读 ``rtc_wake.py`` 生成恢复素材（健康/同停摆已喂过 → 空输出）；
    2. 素材为空 → 绝不启模型；
    3. 素材非空 → 用 Hermes 自带非交互入口 ``hermes chat --query-file ... --oneshot -Q``
       以隐藏、带超时的子进程唤醒模型；失败 fail-open，不影响 due 的 stdout。

费用护栏：
  - 同一停摆身份（``.wake-material.json`` 的 identity）只允许一次模型调用；
  - 每次调用写入 ``state/wake-calls.jsonl``（只记元数据，不记 prompt/reply）；
  - 单日硬上限默认 3 次（``RTC_WAKE_DAILY_CAP`` 可调，0 = 关闭唤醒）；
  - 失败不自动重试：标记已由 rtc_wake 落盘，且同一 identity 在日志里已有一条
    model_call 记录时直接跳过，避免每 5 分钟重试风暴；
  - ``state/.due-wake.lock`` 防止与下一 tick 重叠；超时/异常都会释放锁。
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import contextlib

import rtc_core as core  # noqa: E402
import rtc_history as hist  # noqa: E402

WAKE_TIMEOUT_SEC = 45
HERMES_TIMEOUT_SEC = 120
LOCK_STALE_SEC = 600
DAILY_CAP_DEFAULT = 3
MAX_TURNS = 8
MAX_REPLY_CHARS = 4000

LOCK_NAME = ".due-wake.lock"
LOG_NAME = "wake-calls.jsonl"
MARKER_NAME = ".wake-material.json"
PROMPT_PREFIX = "你是 RTC 的重启恢复唤醒会话。"


def _wall_now() -> datetime:
    """唤醒日志/单日上限用的本地墙钟（只记成本元数据，绝不参与账本时间判定）。"""
    return datetime.fromtimestamp(time.time(), UTC).astimezone()


def _now_local_iso() -> str:
    return _wall_now().isoformat(timespec="seconds")


def _today_local() -> str:
    return _wall_now().date().isoformat()


def _append_log(workspace: Path, record: dict[str, Any]) -> None:
    """追加一条唤醒元数据日志；绝不写 prompt / 模型回复 / 原始错误文本。"""
    try:
        path = workspace / "state" / LOG_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"at": _now_local_iso(), **record}
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _log(workspace: Path, event: str, result: str, **fields: Any) -> None:
    record: dict[str, Any] = {"event": event, "result": result}
    for key, value in fields.items():
        if value is not None:
            record[key] = value
    _append_log(workspace, record)


def _read_logs(workspace: Path) -> list[dict[str, Any]]:
    path = workspace / "state" / LOG_NAME
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                out.append(item)
    except OSError:
        return []
    return out


def _count_model_calls(workspace: Path, today: str) -> int:
    return sum(
        1
        for r in _read_logs(workspace)
        if r.get("event") == "model_call" and str(r.get("at") or "").startswith(today)
    )


def _already_called_identity(workspace: Path, identity: str) -> bool:
    if not identity:
        return False
    return any(
        r.get("event") == "model_call" and str(r.get("identity") or "") == identity
        for r in _read_logs(workspace)
    )


def _read_marker_identity(workspace: Path) -> str:
    path = workspace / "state" / MARKER_NAME
    if not path.exists():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(data.get("identity") or "") if isinstance(data, dict) else ""


def _daily_cap() -> int:
    raw = os.environ.get("RTC_WAKE_DAILY_CAP", "").strip()
    if not raw:
        return DAILY_CAP_DEFAULT
    try:
        cap = int(raw)
    except ValueError:
        return DAILY_CAP_DEFAULT
    return max(0, cap)


def _acquire_lock(workspace: Path) -> Path | None:
    lock = workspace / "state" / LOCK_NAME
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"pid": os.getpid(), "at": _now_local_iso()}))
            return lock
        except FileExistsError:
            try:
                age = time.time() - lock.stat().st_mtime
            except OSError:
                return None
            if age > LOCK_STALE_SEC:
                try:
                    lock.unlink()
                except OSError:
                    return None
                continue
            return None
        except OSError:
            return None
    return None


def _run_hidden(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
    """隐藏执行子进程（Windows CREATE_NO_WINDOW），不弹任何控制台窗口。"""
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            creationflags=flags,
            check=False,
        )
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        start_new_session=True,
        check=False,
    )


def _hermes_prefix() -> list[str]:
    """返回 Hermes 命令前缀；测试模式未显式指定时绝不自动摸真宿主 CLI。"""
    raw = os.environ.get("RTC_WAKE_HERMES_BIN", "").strip()
    if raw:
        parts = [p.strip('"') for p in shlex.split(raw, posix=False)] if os.name == "nt" else shlex.split(raw)
        if parts:
            return parts
    if os.environ.get("RTC_TEST") == "1":
        return []
    found = shutil.which("hermes")
    if found:
        return [found]
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        cand = Path(local) / "Microsoft" / "WindowsApps" / "hermes.exe"
        if cand.exists():
            return [str(cand)]
    return []


def build_prompt(material: str) -> str:
    return (
        f"{PROMPT_PREFIX}\n"
        "下面是 rtc_wake.py 生成的只读恢复素材。请先核对账本与待办，按素材要求处理，"
        "只输出给用户的简洁恢复说明，不要复述本提示。\n\n"
        f"{material.strip()}\n"
    )


def recovery_event_count(workspace: Path) -> int:
    """只读统计 history 里的 recovery 事件数；失败返回 0（fail-open 不触发）。"""
    try:
        core.set_workspace(Path(workspace))
        return sum(1 for e in hist.events_readonly() if e.get("kind") == "recovery")
    except Exception:
        return 0


def run_wake_material(workspace: Path, now: str | None = None) -> tuple[int, str]:
    """调用只读 rtc_wake.py；返回 (rc, stdout)。"""
    wake = Path(__file__).with_name("rtc_wake.py")
    cmd = [sys.executable, str(wake), "--workspace", str(workspace)]
    if now:
        cmd += ["--now", now]
    proc = _run_hidden(cmd, WAKE_TIMEOUT_SEC)
    return proc.returncode, proc.stdout.decode("utf-8", errors="replace")


def build_hermes_cmd(query_file: Path, workspace: Path, timeout: float) -> list[str]:
    prefix = _hermes_prefix()
    if not prefix:
        return []
    budget = max(1, int(timeout) - 5)
    return prefix + [
        "chat",
        "--query-file",
        str(query_file),
        "--oneshot",
        "-Q",
        "--source",
        "tool",
        "--in",
        str(workspace),
        "--max-turns",
        str(MAX_TURNS),
        "--run-budget",
        str(budget),
    ]


def run_hermes_process(query_file: Path, workspace: Path, timeout: float) -> tuple[int, str]:
    """用 Hermes 非交互入口唤醒模型（隐藏、超时、不把 prompt 放命令行）。"""
    cmd = build_hermes_cmd(query_file, workspace, timeout)
    if not cmd:
        return 127, ""
    proc = _run_hidden(cmd, timeout)
    return proc.returncode, proc.stdout.decode("utf-8", errors="replace")


def maybe_wake(workspace: Path, *, now: str | None = None) -> str:
    """停摆恢复后的唤醒入口；成功返回模型回复（可追加到 due stdout），否则空串。"""
    ws = Path(workspace)
    lock = _acquire_lock(ws)
    if lock is None:
        _log(ws, "gate", "skipped_locked")
        return ""
    try:
        if core.clock_failure_pending():
            # 时钟不可用 ≠ 宿主停摆：不跑素材、不启模型。
            _log(ws, "gate", "clock_fault")
            return ""
        try:
            rc, material = run_wake_material(ws, now)
        except subprocess.TimeoutExpired:
            _log(ws, "gate", "wake_timeout", timeout_sec=WAKE_TIMEOUT_SEC)
            return ""
        except OSError as exc:
            _log(ws, "gate", "wake_error", reason=type(exc).__name__)
            return ""
        if rc != 0:
            _log(ws, "gate", "wake_failed", rc=rc)
            return ""
        material = material.strip()
        if not material:
            _log(ws, "gate", "empty_material")
            return ""

        identity = _read_marker_identity(ws)
        if _already_called_identity(ws, identity):
            _log(ws, "gate", "duplicate_identity", identity=identity)
            return ""

        cap = _daily_cap()
        today = _today_local()
        used = _count_model_calls(ws, today)
        if used >= cap:
            _log(ws, "gate", "daily_cap", used=used, cap=cap, identity=identity or None)
            return ""

        query_path: Path | None = None
        try:
            fd, raw_path = tempfile.mkstemp(prefix="rtc-wake-prompt-", suffix=".txt")
            query_path = Path(raw_path)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(build_prompt(material))
            started = time.monotonic()
            try:
                mrc, reply = run_hermes_process(query_path, ws, HERMES_TIMEOUT_SEC)
            except subprocess.TimeoutExpired:
                elapsed = int((time.monotonic() - started) * 1000)
                _log(
                    ws,
                    "model_call",
                    "timeout",
                    elapsed_ms=elapsed,
                    identity=identity or None,
                    timeout_sec=HERMES_TIMEOUT_SEC,
                )
                return ""
            except OSError as exc:
                elapsed = int((time.monotonic() - started) * 1000)
                _log(
                    ws,
                    "model_call",
                    "failed",
                    elapsed_ms=elapsed,
                    identity=identity or None,
                    reason=type(exc).__name__,
                )
                return ""
            elapsed = int((time.monotonic() - started) * 1000)
            ok = mrc == 0
            _log(
                ws,
                "model_call",
                "ok" if ok else "failed",
                rc=mrc,
                elapsed_ms=elapsed,
                identity=identity or None,
                timeout_sec=HERMES_TIMEOUT_SEC,
            )
            if not ok:
                return ""
            return reply.strip()[:MAX_REPLY_CHARS]
        except OSError as exc:
            _log(ws, "gate", "prompt_file_error", reason=type(exc).__name__)
            return ""
        finally:
            if query_path is not None:
                with contextlib.suppress(OSError):
                    query_path.unlink(missing_ok=True)
    finally:
        with contextlib.suppress(OSError):
            lock.unlink(missing_ok=True)
