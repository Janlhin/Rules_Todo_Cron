#!/usr/bin/env python3
"""rtc_report.py — 早报素材生成器（方案 B：09:00 现场叫模型）。

宿主按 agent 模式跑本脚本时，stdout 会被注入模型的 prompt，模型据此写「汇报」。
所以这里只做三件事，全部是确定性数据，不判断、不措辞：

1. 昨日执行结果（`state/alarms.json` 的 history 里 `date == 昨天`）
2. 今日待办（任务库 `state/tasks.db` 的 Today 段未完成项；`tasks.md` 为导出视图）
   # TODO(#388 后续): 待黄金基线更新后指向 state/export/tasks.md
3. 用户口述（`state/notes/<昨天>.md`，模型据此写「备注」段）

输出是一段紧凑的 Key-Value 素材；模型拿它 + `rules/formats.md` 的「汇报」版式
就能写出人话。**本脚本失败时退出码非 0，由宿主的 failure-deliver 兜底**；
模型没写文件时，`brief-morning-fallback` 窗口照常发静态汇报（见 rtc_brief）。

用法（宿主 cron 的 --script 直接调用，不带参数）：
    python rtc_report.py --workspace <dir> [--date YYYY-MM-DD]

调试/回放时可用环境变量 RTC_NOW 覆盖「现在」（与 rtc_plan.py / rtc_wake.py 的 due 入口同口径，
仅本地手工测试用）；`--date` 显式给出时优先于 RTC_NOW。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import rtc_brief as brief  # noqa: E402
import rtc_clock  # noqa: E402
import rtc_core as core  # noqa: E402

# 早报素材会注入模型 prompt；任务标题 / label / 备注等不可信文本先滤掉 C0/C1 控制字符。
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029]")
_WS_RE = re.compile(r"\s+")


def _sanitize_untrusted(text: str) -> str:
    return _CONTROL_RE.sub("", str(text))


def _sanitize_inline(text: str) -> str:
    """单行字段（label / 状态 / 任务标题）：再折叠换行与连续空白，防伪造素材行。"""
    return _WS_RE.sub(" ", _CONTROL_RE.sub("", str(text or ""))).strip()


def _yesterday_entries(state: dict[str, Any], day: str) -> list[dict[str, Any]]:
    """取 history 里指定日期的条目；没有就返回空列表（合法空日，不是错误）。"""
    return [h for h in (state.get("history") or []) if str(h.get("date")) == day]


def _render_entries(entries: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for h in entries:
        label = _sanitize_inline(str(h.get("label") or h.get("id") or ""))
        st = _sanitize_inline(str(h.get("state") or ""))
        fires = int(h.get("fires") or 0)
        reason = h.get("missedReason")
        word = _sanitize_inline(brief._REASON_WORD.get(str(reason), str(reason or ""))) if reason else ""
        extra = f"（{word}）" if word else ""
        lines.append(f"  - {label} = {st}，响 {fires} 次{extra}")
    return lines


def build_material(workspace: Path, day: date) -> list[str]:
    """产出注入模型 prompt 的素材。只读，绝不写任何文件。"""
    core.set_workspace(Path(workspace))
    # report 是只读命令：时钟锚点 / 健康台账只留内存，不写工作区磁盘（#226 F2）。
    rtc_clock.set_persist_cache(False)
    core.load_routine(read_only=True)  # 只校验可读：坏文件在这里报 Validation，且绝不写盘自愈
    state = core.load_state() or {}
    yesterday = (day - timedelta(days=1)).isoformat()

    lines: list[str] = []
    lines.append(f"# 早报素材（{day.isoformat()} 生成，供写「汇报」）")
    lines.append("")
    lines.append(f"##  Yesterday = {yesterday}")
    entries = _yesterday_entries(state, yesterday)
    if entries:
        lines.extend(_render_entries(entries))
    else:
        lines.append("  （昨日没有任何执行记录）")

    lines.append("")
    # TODO(#388 后续): 待黄金基线更新后指向 state/export/tasks.md
    lines.append("## Today 待办（tasks.md 的 Today 段，未完成）")
    tasks = brief._tasks_today(day)
    if tasks:
        for t in tasks:
            lines.append(f"  - {_sanitize_inline(str(t))}")
    else:
        lines.append("  （今天没有未完成的待办）")

    notes_path = core.WORKSPACE / "state" / "notes" / f"{yesterday}.md"
    lines.append("")
    lines.append(f"## 用户口述（state/notes/{yesterday}.md，可为空）")
    if notes_path.exists():
        try:
            text = _sanitize_untrusted(notes_path.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeDecodeError):
            text = "  （备注文件读不出来，已跳过）"
        lines.append(text if text else "  （文件存在但为空）")
    else:
        lines.append("  （没有当天备注）")

    lines.append("")
    lines.append("## 写入要求")
    lines.append(f"  把「汇报」正文写到 state/reports/{day.isoformat()}.md，正文首行为")
    header = f"  `🌅 早报 · 昨日汇报 — {yesterday}`；段序固定："
    header += "✅ 已完成 / ❌ 未完成 / 📝 备注 / 💬 遗留建议。"
    lines.append(header)
    lines.append("  写不出就什么都别写——9:10 的兜底窗口会发静态汇报，绝不影响你收到。")
    lines.append("")
    lines.append("## 投递回执（必须）")
    lines.append("  投出去之后记一条回执，9:10 的兜底窗口只认它：")
    lines.append("  `python rtc.py --workspace <WORKSPACE> delivery-record --window report --result ok`")
    lines.append('  失败就记 `--result fail --error "原因"`，兜底窗口会接手补发。')
    return lines


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="生成早报素材（注入模型 prompt）")
    p.add_argument("--workspace", required=True)
    p.add_argument("--date", help="覆盖「今天」，默认取系统当天（测试用）")
    args = p.parse_args(argv)
    core.set_workspace(Path(args.workspace))
    # report 是只读命令：时钟锚点 / 健康台账只留内存，不写工作区磁盘（#226 F2）。
    rtc_clock.set_persist_cache(False)

    try:
        if args.date:
            # 显式 --date 优先于 RTC_NOW：回放指定日期时不该被环境变量改写。
            day = date.fromisoformat(args.date)
        else:
            # 早报按工作区时区算「今天」，不能跟着宿主机系统时区跑。
            routine = core.load_routine(read_only=True)
            tz = core.resolve_tz(routine)
            # RTC_NOW 与 plan / due 同一个解析口径：带偏移就照它，不带就按工作区时区解释。
            raw_now = os.environ.get("RTC_NOW")
            now = core.parse_iso(raw_now, tz) if raw_now else rtc_clock.now(tz)
            day = now.date()
    except ValueError:
        print(f"rtc_report: 日期看不懂：{args.date}（要 YYYY-MM-DD）", file=sys.stderr)
        return 3
    except core.Validation as e:
        print(f"rtc_report: {e}", file=sys.stderr)
        return 3
    except rtc_clock.ClockUnavailable as e:
        print(f"rtc_report: 拒绝使用本机时间：外部 NTP 不可用（{e}）", file=sys.stderr)
        return 3

    try:
        for line in build_material(Path(args.workspace), day):
            print(line)
    except core.Validation as e:
        print(f"校验失败：{e}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
