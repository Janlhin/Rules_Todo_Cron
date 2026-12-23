#!/usr/bin/env python3
"""rtc_wake.py — 重启唤醒素材生成器（issue #104，agent 模式入口素材）。

与 ``rtc_report.py`` 同构：只做确定性数据收集，**不调模型、不发消息、不写账本**。
宿主开机钩子先跑 ``due --bootstrap``（确定性修账本），再跑本脚本；本脚本的
stdout 作为恢复素材注入模型 prompt。

判定口径沿用 #103：心跳陈旧 **且** 账本滞后于今天才算停摆；健康运行（心跳
新鲜、账本当天）stdout 为空，宿主按「空输出即静默」处理，不叫醒模型。

同一停摆只出一次素材：身份 = 停摆前最后一次 ``attemptAt``（bootstrap 路径取
recovery 事件里记的同一身份），记在 ``state/.wake-material.json``；重复执行、
重复重启都不重复喂素材。

用法（宿主钩子调用，不带交互参数）：
    python rtc_wake.py --workspace <dir> [--now ISO]
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import rtc_brief as brief  # noqa: E402
import rtc_clock  # noqa: E402
import rtc_core as core  # noqa: E402
import rtc_history as hist  # noqa: E402
import rtc_recovery as recovery  # noqa: E402

ERRORS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}")
MARKER_NAME = ".wake-material.json"
# bootstrap 接力只认刚发生的 recovery 事件：超过这个窗口的旧事件不是本次唤醒依据，
# 避免删掉 marker 后把几天前的旧停摆重新喂给模型（费用护栏：只有新停摆才唤醒）。
RECOVERY_EVENT_HANDOFF_MAX_SEC = 3600


def _read_errors_open(workspace: Path) -> list[str]:
    """errors.md 里挂着的条目。

    仓库内尚无「已处理」标记（#68 故障闭环未落地）：这里把所有带时间戳的条目
    都列为待复盘素材；闭环由宿主模型复盘后走既有命令完成，本脚本不猜哪条已结。
    """
    path = workspace / "errors.md"
    if not path.exists():
        return []
    items: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if ERRORS_RE.match(stripped):
            items.append(stripped)
    return items


def _ledger_reconciliation(
    routine: dict[str, Any], state: dict[str, Any], now: datetime
) -> tuple[list[str], list[str]]:
    """返回 (积压 missed 行, 时刻表有但账本缺失的窗口行)。"""
    windows = state.get("windows") or []
    missed: list[str] = []
    for w in windows:
        if w.get("state") == "missed":
            label = str(w.get("label") or w.get("id") or "")
            missed.append(f"  - {label}（{brief._reason_text(w)}）")
    skipped: list[str] = []
    expected = core.expected_today_ids(routine, now, skipped)
    missing: list[str] = []
    if expected is not None:
        ledger_ids = {w.get("id") for w in windows}
        for wid in sorted(expected - ledger_ids):
            missing.append(f"  - {wid}")
    return missed, missing


def _read_marker(workspace: Path) -> dict[str, Any]:
    p = workspace / "state" / MARKER_NAME
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_marker(workspace: Path, identity: str | None, now: datetime) -> None:
    p = workspace / "state" / MARKER_NAME
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(
        json.dumps({"identity": identity, "at": now.isoformat()}, ensure_ascii=False),
        encoding="utf-8",
    )
    tmp.replace(p)


def _outage_identity(now: datetime, attempt_at: datetime | None, ledger_stale: bool) -> str | None:
    """本次是否有可喂素材的停摆；返回停摆身份，没有则 None。

    两条证据路径：
      1. 直连判定：心跳陈旧 + 账本滞后（wake 没跟在 bootstrap 后面跑时）；
      2. bootstrap 接力：``due --bootstrap`` 已归档并在 events 表记了 recovery
         事件，账本被补建后已是今天，直连判定会看不见停摆，这里按同一身份接回。
         只接最近一小时内的事件；更旧的是历史遗留，不能再次触发模型。
    上一 tick 因外部 NTP 不可用留下 ``clock-failures.json`` 待处理证据时，
    这不是宿主停摆：直连和接力都不算，不喂素材、不唤醒。
    """
    clock_fault = core.clock_failure_pending()
    direct = recovery.detect_outage(
        now,
        attempt_at,
        bootstrap=True,
        ledger_stale=ledger_stale,
        clock_fault=clock_fault,
    )
    if direct:
        return recovery.outage_identity(attempt_at)
    if clock_fault:
        return None
    try:
        recovery_events = [e for e in hist.events() if e.get("kind") == "recovery"]
    except (OSError, sqlite3.Error):
        return None
    for event in reversed(recovery_events):
        note = str(event.get("note") or "")
        if not note:
            continue
        raw_ts = event.get("ts")
        if not raw_ts:
            continue
        try:
            ev_dt = datetime.fromisoformat(str(raw_ts))
        except ValueError:
            continue
        if ev_dt.tzinfo is None:
            ev_dt = ev_dt.replace(tzinfo=now.tzinfo)
        age = (now - ev_dt).total_seconds()
        if 0 <= age <= RECOVERY_EVENT_HANDOFF_MAX_SEC:
            return note
    return None


def build_material(workspace: Path, now: datetime) -> list[str]:
    """产出注入模型 prompt 的恢复素材。只读账本；唯一写的是幂等标记。"""
    core.set_workspace(Path(workspace))
    routine = core.load_routine(read_only=True)
    state = core.load_state() or {}
    today = now.date().isoformat()
    ledger_stale = state.get("planDate") != today
    attempt_at = core.read_heartbeat_attempt()

    identity = _outage_identity(now, attempt_at, ledger_stale)
    if identity is None:
        return []

    marker = _read_marker(Path(workspace))
    if marker.get("identity") == identity:
        return []  # 同一停摆已喂过素材，幂等静默

    lines: list[str] = []
    lines.append(f"# 重启唤醒素材（{today} 生成）")
    lines.append("")

    lines.append("## errors.md 待复盘条目")
    errors = _read_errors_open(Path(workspace))
    lines.extend(errors or ["  （errors.md 没有挂着的条目）"])

    lines.append("")
    lines.append("## 账本对账")
    missed, missing = _ledger_reconciliation(routine, state, now)
    lines.append("  积压 missed：")
    lines.extend(missed or ["  （今天没有漏响的窗口）"])
    lines.append("  时刻表有、账本缺失：")
    lines.extend(missing or ["  （无缺失窗口）"])

    lines.append("")
    lines.append("## 未完成主动汇报")
    tasks = brief._tasks_today(now.date())
    lines.extend(f"  - {t}" for t in tasks)
    if not tasks:
        lines.append("  （Today 段没有未完成待办）")
    report_path = brief._report_path(now.date())
    if report_path.exists():
        lines.append(f"  当天汇报已写：{report_path.name}")
    else:
        lines.append(f"  当天汇报尚未写（state/reports/{today}.md）")

    lines.append("")
    lines.append("## 接手要求")
    lines.append("  这是重启后的第一次唤醒：先核对上面的积压与缺失，再回应用户。")
    lines.append("  不要手改 rules/routines.json 或 state/alarms.json，改动走 rtc.py 子命令。")

    _write_marker(Path(workspace), identity, now)
    return lines


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="生成重启唤醒素材（注入模型 prompt，只读）")
    p.add_argument("--workspace", required=True)
    p.add_argument("--now", help="覆盖当前时刻 ISO 8601（测试用）")
    args = p.parse_args(argv)

    core.set_workspace(Path(args.workspace))
    try:
        routine = core.load_routine(read_only=True)
        tz = core.resolve_tz(routine)
        now = core.parse_iso(args.now, tz) if args.now else rtc_clock.now(tz)
    except ValueError:
        print(f"rtc_wake: 时刻看不懂：{args.now}（要 ISO 8601）", file=sys.stderr)
        return 3
    except core.Validation as e:
        print(f"rtc_wake: {e}", file=sys.stderr)
        return 3
    except rtc_clock.ClockUnavailable as e:
        print(f"rtc_wake: 拒绝使用本机时间：外部 NTP 不可用（{e}）", file=sys.stderr)
        return 3

    if args.now is not None and not core.fake_time_allowed("wake"):
        print(core.FAKE_TIME_DENIED_MSG, file=sys.stderr)
        return 3
    if args.now is not None:
        rtc_clock.set_test_now(args.now, force=True)

    try:
        for line in build_material(Path(args.workspace), now):
            print(line)
    except core.Validation as e:
        print(f"校验失败：{e}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
