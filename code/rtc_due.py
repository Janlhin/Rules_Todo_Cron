#!/usr/bin/env python3
"""Hermes cron 入口：每 5 分钟判断该不该响。

工作区写在这里，不靠 cwd——Hermes 从 scripts 目录执行脚本。
stdout 非空 = 要投递的提醒文案；stdout 为空 = Hermes 视为静默，不投递。
调试时可用环境变量 RTC_NOW 覆盖当前时间；仅在 RTC_TEST=1 下透传成 --now（本地手工测试用）。

零系统设置唤醒（#94）：due 本次**新产生 recovery 事件**（停摆恢复 tick）时，
再调只读 ``rtc_wake.py`` 出恢复素材；素材非空才用 Hermes 非交互入口唤醒模型。
健康 tick 不产生 recovery 事件，不会调用模型。唤醒失败 fail-open，不改 due 的
stdout / 退出码；模型回复成功时追加到同一 stdout 一起投递。

NTP 瞬时不可用静默（#94 补充）：宿主 `rtc-due` 的 `failure_deliver` 是微信，
`rtc.py due` 因 `ClockUnavailable` 退 3 会触发 Hermes 失败通知。这里只把
「拒绝使用本机时间：外部 NTP 不可用」这一类 rc=3 精确改判为静默退出 0：
stdout 为空（Hermes 记 silent/ok，不投微信），本地 stderr 保留诊断，并且
`rtc_core` 已落的 `state/clock-failures.json` 证据不变（下一成功 tick 仍按
「时钟故障不算停摆」处理）。其他真实脚本错误照常非 0，继续走失败通知。
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rtc  # noqa: E402
import rtc_core as core  # noqa: E402
import rtc_due_wake as due_wake  # noqa: E402

NTP_UNAVAILABLE_LINE = "拒绝使用本机时间：外部 NTP 不可用"


def main() -> int:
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
