#!/usr/bin/env python3
"""rtc_wake.py — due 触发入口 + 重启唤醒素材生成器（原 ``rtc_due.py`` 已并入）。

两个入口共用本模块：

1. **Hermes cron 入口**（无参数或显式 ``--due`` 调用，即原 ``rtc_due.py``）：每 5 分钟判断该不该响。
   工作区写在这里，不靠 cwd——Hermes 从 scripts 目录执行脚本。
   stdout 非空 = 要投递的提醒文案；stdout 为空 = Hermes 视为静默，不投递。
   调试时可用环境变量 RTC_NOW 覆盖当前时间；仅在 RTC_TEST=1 下透传成 --now（本地手工测试用）。

   零系统设置唤醒（#94）：due 本次**新产生 recovery 事件**（停摆恢复 tick）时，
   再调 ``rtc_due_wake`` 出恢复素材；素材非空才用 Hermes 非交互入口唤醒模型。
   健康 tick 不产生 recovery 事件，不会调用模型。唤醒失败 fail-open，不改 due 的
   stdout / 退出码；模型回复成功时追加到同一 stdout 一起投递。

   NTP 瞬时不可用静默（#94 补充）：宿主 `rtc-due` 的 `failure_deliver` 是微信，
   `rtc.py due` 因 `ClockUnavailable` 退 3 会触发 Hermes 失败通知。这里只把
   「拒绝使用本机时间：外部 NTP 不可用」这一类 rc=3 精确改判为静默退出 0：
   stdout 为空（Hermes 记 silent/ok，不投微信），本地 stderr 保留诊断，并且
   `rtc_core` 已落的 `state/clock-failures.json` 证据不变（下一成功 tick 仍按
   「时钟故障不算停摆」处理）。其他真实脚本错误照常非 0，继续走失败通知。

2. **重启唤醒素材生成器**（带 ``--workspace`` 参数调用，issue #104，agent 模式入口素材）。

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
import contextlib
import io
import json
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import rtc  # noqa: E402
import rtc_brief as brief  # noqa: E402
import rtc_clock  # noqa: E402
import rtc_core as core  # noqa: E402
import rtc_due_wake as due_wake  # noqa: E402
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
    payload = json.dumps({"identity": identity, "at": now.isoformat()}, ensure_ascii=False).encode("utf-8")
    core.atomic_write_bytes(p, payload)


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
    if argv is None:
        argv = sys.argv[1:]
    if not argv or argv[0] == "--due":
        # 无参数（或显式 --due）= Hermes cron 的 due tick（原 rtc_due.py 入口）；
        # 带 --workspace 的调用一律按唤醒素材 CLI 解析（两种入口共用本模块，避免歧义）。
        return due_main()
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


# ---------------------------------------------------------------------------
# due 触发入口（原 rtc_due.py 并入）：每 5 分钟的 cron tick 走这里。
# ---------------------------------------------------------------------------

NTP_UNAVAILABLE_LINE = "拒绝使用本机时间：外部 NTP 不可用"


def due_main() -> int:
    ws = Path(os.environ.get("RTC_WORKSPACE") or str(Path.home() / "RTC"))
    argv = ["--workspace", str(ws), "due"]
    now: str | None = None
    # RTC_NOW 只在测试模式下透传成 --now；生产 cron 不允许伪造时间。
    if os.environ.get("RTC_TEST") == "1" and os.environ.get("RTC_NOW"):
        now = os.environ["RTC_NOW"]
        argv += ["--now", now]

    before = due_wake.recovery_event_count(ws)
    out_buf, err_buf = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        rc = rtc.main(argv)
    out_text = out_buf.getvalue()
    err_text = err_buf.getvalue()

    ntp_unavailable = rc == 3 and any(line.strip() == NTP_UNAVAILABLE_LINE for line in err_text.splitlines())
    if ntp_unavailable:
        # 瞬时时钟不可用：Hermes 侧按静默成功处理（stdout 必须为空，不投微信）。
        # rtc_core._cmd_due 已先落 clock-failures.json；这里只做兜底确保证据在。
        try:
            if not core.clock_failure_pending():
                core.record_clock_failure()
        except Exception:
            pass
        sys.stderr.write(err_text)
        sys.stderr.write(
            "rtc-due: 外部 NTP 暂不可用，已记录时钟故障证据；本次静默退出（exit 0），"
            "不触发 Hermes failure 通知\n"
        )
        sys.stderr.flush()
        return 0

    # 非 NTP 静默路径：原样透出 due 的 stdout/stderr 与退出码（真实故障仍会通知）。
    sys.stdout.write(out_text)
    sys.stdout.flush()
    sys.stderr.write(err_text)
    sys.stderr.flush()

    if rc == 0:
        try:
            after = due_wake.recovery_event_count(ws)
            if after > before:
                reply = due_wake.maybe_wake(ws, now=now)
                if reply:
                    sys.stdout.write("\n" + reply + "\n")
                    sys.stdout.flush()
        except Exception:
            # 唤醒永远不能影响 due 的既有 stdout 投递 / 退出码。
            pass
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
