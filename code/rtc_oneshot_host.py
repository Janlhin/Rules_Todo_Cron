#!/usr/bin/env python3
"""rtc_oneshot_host.py — 宿主一次性定点任务适配层（方案 E，宿主无关边界）。

只负责「检测宿主开关 → 构造 one-shot 命令 → 调用 → 解析/降级」，不写 RTC 账本、
不改任何既有 cron job、不回滚已登记的一次性窗口。``rtc_once.py`` 在登记成功后
按显式开关调用本模块；开关默认关闭，未配置宿主的场景与既有行为逐字不变。

开关（满足任一即启用）：
  - 环境变量 ``RTC_ONESHOT=1``；
  - ``<workspace>/rules/host.json`` 中 ``oneshot.enabled: true``。

``host.json`` 可选字段（均在 ``oneshot`` 下，仓库内不写死个人路径 / 账号 / 凭据）：
  - ``cli``：宿主机命令行，默认 ``hermes``；
  - ``deliver``：投递目标，默认 ``weixin``（与主 ``rtc-due`` 任务一致）；
  - ``script``：宿主脚本名，默认 ``rtc_wake.py``（原 rtc_due.py 的 due 入口，已并入）。

时区只认 ``routines.json`` 的 IANA 名（如 ``Asia/Shanghai``）；只有固定偏移
``tzOffset`` 时明确跳过，不伪造时区。所有宿主调用失败均 fail-open，返回
``Result(status="degraded", detail=...)``，由调用方打一行提示并继续退出 0。
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import rtc_clock

LIST_TIMEOUT = 20
CREATE_TIMEOUT = 30

Runner = Callable[[list[str], Mapping[str, str], int], subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class Result:
    """一次宿主适配尝试的结果：status ∈ created / exists / disabled / expired / no_iana_tz / degraded。"""

    status: str
    detail: str = ""


def host_config(workspace: Path) -> dict[str, Any]:
    """读取 ``rules/host.json``；不存在或损坏时按空配置处理（默认关闭）。"""
    path = workspace / "rules" / "host.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return cast(dict[str, Any], data) if isinstance(data, dict) else {}


def is_enabled(workspace: Path, env: Mapping[str, str] | None = None) -> bool:
    """显式开关：``RTC_ONESHOT=1`` 或 ``rules/host.json`` 的 ``oneshot.enabled: true``。"""
    environ = os.environ if env is None else env
    if str(environ.get("RTC_ONESHOT") or "").strip() == "1":
        return True
    oneshot = host_config(workspace).get("oneshot")
    return isinstance(oneshot, dict) and oneshot.get("enabled") is True


def _iana_tz(routine: Mapping[str, Any]) -> ZoneInfo | None:
    """只接受 IANA 名；固定偏移 / 缺失 / 无效一律返回 None，不伪造时区。"""
    name = str(routine.get("timezone") or "").strip()
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, KeyError, ValueError, OSError):
        return None


def _run(cmd: list[str], env: Mapping[str, str], timeout: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        env=dict(env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def schedule(
    workspace: Path,
    wid: str,
    date_iso: str,
    start: str,
    routine: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    now: datetime | None = None,
    runner: Runner | None = None,
) -> Result:
    """为已登记的 ``wid`` 创建宿主一次性定点任务；任何失败只降级，不抛异常。

    ``now`` 用于测试注入权威时间；生产走 ``rtc_clock.now(tz)``。
    ``runner`` 用于单元测试替换子进程调用；生产走 ``_run``。
    """
    environ = os.environ if env is None else env
    if not is_enabled(workspace, environ):
        return Result("disabled")

    tz = _iana_tz(routine)
    if tz is None:
        return Result("no_iana_tz", "时刻表没有可用的 IANA 时区名（仅有固定偏移）")

    at_iso = f"{date_iso}T{start}:00"
    try:
        target = datetime.fromisoformat(at_iso).replace(tzinfo=tz)
    except ValueError as exc:
        return Result("degraded", f"目标时刻非法：{exc}")

    try:
        authoritative = now if now is not None else rtc_clock.now(tz)
    except rtc_clock.ClockUnavailable as exc:
        return Result("degraded", f"权威时间不可用：{exc}")
    if target <= authoritative:
        return Result("expired", "目标时刻已过或早于当前权威时间")

    oneshot = host_config(workspace).get("oneshot")
    cfg = oneshot if isinstance(oneshot, dict) else {}
    cli = str(cfg.get("cli") or "hermes").strip() or "hermes"
    deliver = str(cfg.get("deliver") or "weixin").strip() or "weixin"
    script = str(cfg.get("script") or "rtc_wake.py").strip() or "rtc_wake.py"
    tz_name = str(routine.get("timezone")).strip()
    job_name = f"rtc-once-{wid}"
    invoke = runner or _run

    try:
        listed = invoke([cli, "cron", "list"], environ, LIST_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Result("degraded", f"cron list 失败：{exc}")
    if listed.returncode != 0:
        return Result("degraded", f"cron list 退出 {listed.returncode}")

    if job_name in (listed.stdout or ""):
        return Result("exists", "宿主已有同名一次性任务")

    cmd = [
        cli,
        "cron",
        "create",
        at_iso,
        "--name",
        job_name,
        "--no-agent",
        "--script",
        script,
        "--deliver",
        deliver,
        "--catch-up",
        "off",
        "--timezone",
        tz_name,
    ]
    try:
        created = invoke(cmd, environ, CREATE_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Result("degraded", f"cron create 失败：{exc}")
    if created.returncode != 0:
        return Result("degraded", f"cron create 退出 {created.returncode}")
    return Result("created")
