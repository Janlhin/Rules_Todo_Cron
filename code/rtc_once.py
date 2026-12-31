#!/usr/bin/env python3
"""rtc_once.py — 宿主侧的确定性「一次性提醒」入口，不调用任何模型。

用法:
    python rtc_once.py 11:30 "出门"                  # 今天 11:30 响一次
    python rtc_once.py 09:00 "交材料" --date 2026-11-15
    python rtc_once.py "明天下午三点" "看牙"          # NLU L0/L1 中文短语（确定性解析）
    python rtc_once.py 23:45 --workspace <dir>       # 在副本上试跑

做三件事，全部由宿主完成:
  1. 往 routines.json 追加一个 oneOff 窗口（结构化字段）
  2. 调 rtc.py plan --force 重新生成当天计划
  3. 打印确认信息

时间入口两条路径:
  - ``HH:MM``：既有 24 小时制路径，行为逐字未改；
  - 中文短语：交 ``rtc_nlu`` 做封闭词表确定性解析（零模型、零第三方），
    周期 / 集合类表达明确拒绝，不偷偷降级。

不会跑 due（跑一次就会把响铃消耗掉）；到点由 cron 的 rtc-due 投递。

精确触发（方案 E，#296/#297；口径见 ``docs/host-oneshot.md``）:
  - 登记成功后按显式开关（``RTC_ONESHOT=1`` 或 ``rules/host.json`` 的
    ``oneshot.enabled: true``）调用 ``rtc_oneshot_host`` 安排宿主一次性定点任务；
  - 默认关闭，未配置宿主时行为与原有逐字一致；宿主调用失败一律 fail-open，
    不影响退出码 0，也不回滚已写入的 routines.json。

延迟策略（issue #173；口径见 ``docs/behavior-contract.md`` §2.2）:
  - 窗口宽度最小 5 分钟（= 一个 due tick），比它窄的窗口会在 tick 抖动时整条错过；
  - 结束点另有 90 秒宽限（``rtc_core.ONCE_GRACE_SEC``），只对 ``oneOff`` 生效；
  - 已知限制：23:5x 的终点被钳到 23:59（窗口不跨午夜），钳短后不足一个 tick 的窗口
    只靠日内最后一个 tick 的宽限命中，跨午夜不补响。
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import date, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import rtc_clock
import rtc_core as core
import rtc_db as state_db
import rtc_nlu
import rtc_oneshot_host

if hasattr(sys.stdout, "reconfigure"):
    # 标准库类型里 TextIO 没有 reconfigure；实际解释器上是 TextIOWrapper。
    cast(Any, sys.stdout).reconfigure(encoding="utf-8", errors="replace")
    cast(Any, sys.stderr).reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
RT = HERE / "rtc.py"
DEFAULT_WS = Path(os.environ.get("RTC_WORKSPACE") or (Path.home() / "RTC"))

# 一次性窗口的最小宽度（分钟）= 一个调度 tick（issue #173）。
# 宿主每 5 分钟才跑一次 due，窄于一个 tick 的窗口整条都可能落在两个 tick 之间：
# 例如 11:31–11:35 的 4 分钟窗口，tick 若从 11:35:00.5 起步，`now <= end` 必然失败，
# 窗口永不投递、以 missed / fireCount=0 收场。结束点另有 ONCE_GRACE_SEC 宽限兜底。
ONCE_MIN_WINDOW_MIN = 5


def seal_routine(ws: Path, routines: Path) -> None:
    """写完时刻表要盖章，否则下一次 plan 会把这条提醒报成「有人手改」。

    我们也是「程序」——只有 RTC 自己写的文件才不该触发手改告警。
    """
    try:
        payload = {
            "digest": hashlib.sha256(routines.read_bytes()).hexdigest(),
            "windows": len(
                (json.loads(routines.read_text(encoding="utf-8")) or {}).get("alarmWindows") or []
            ),
            "at": rtc_clock.now().astimezone().isoformat(timespec="seconds"),
        }
        seal = ws / "state" / "routine-seal.json"
        seal.parent.mkdir(parents=True, exist_ok=True)
        seal.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
        last = ws / "state" / "backups" / "routines.program-last.json"
        last.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(routines, last)
    except (OSError, ValueError, TypeError):
        pass  # 盖章失败不影响提醒本身


def fail(msg: str) -> int:
    print(f"拒绝执行：{msg}", file=sys.stderr)
    return 2


def _atomic_restore_bytes(path: Path, payload: bytes, expected_digest: str) -> None:
    """按摘要 CAS + sidecar 锁原字节回滚；Windows 共享冲突统一转 Conflict。"""
    try:
        with core._exclusive_file_lock(path):
            if core._wait_out_sharing(lambda: core.file_digest(path)) != expected_digest:
                raise core.Conflict(f"{path.name} 在回滚期间被并发修改，拒绝覆盖")
            fd, tmp_name = tempfile.mkstemp(
                dir=str(path.parent), prefix=f".{path.name}.", suffix=".rollback.tmp"
            )
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                core._wait_out_sharing(lambda: os.replace(tmp_name, path))
            except BaseException:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise
    except OSError as exc:
        raise core.Conflict(f"{path.name} 回滚失败（{exc}）") from exc


def _fixed_offset(offset: str) -> timezone:
    sign = 1 if offset[0] == "+" else -1
    hh, mm = offset[1:].split(":")
    return timezone(sign * timedelta(hours=int(hh), minutes=int(mm)))


def _resolve_tz(routine: dict[str, Any]) -> tzinfo:
    """与 ``rtc_core.resolve_tz`` 同一条回退链：IANA 名 → 旧固定偏移 → 默认 +08:00。"""
    name = str(routine.get("timezone") or "").strip()
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, KeyError, ValueError, OSError):
            pass
    offset = routine.get("tzOffset")
    if isinstance(offset, str) and offset:
        return _fixed_offset(offset)
    return _fixed_offset("+08:00")


def _main() -> int:
    ap = argparse.ArgumentParser(description="添加一个一次性提醒（纯确定性，无模型）")
    ap.add_argument("at", help="触发时刻 HH:MM，24 小时制")
    ap.add_argument("label", nargs="?", default="提醒", help="提醒文案")
    ap.add_argument("--date", default=None, help="生效日期 YYYY-MM-DD，默认今天")
    ap.add_argument(
        "--window-min",
        type=int,
        default=ONCE_MIN_WINDOW_MIN,
        help=f"触发窗口宽度（分钟），默认 {ONCE_MIN_WINDOW_MIN}，不能小于它",
    )
    ap.add_argument("--workspace", default=str(DEFAULT_WS), help="RTC 工作区（测试时可指向副本）")
    ap.add_argument("--ack", default="知道了", help="确认词，默认「知道了」")
    ap.add_argument(
        "--force-handedit",
        dest="force_handedit",
        action="store_true",
        help="确认以手改后的 rules/routines.json 为新基线（先重新盖章）后再登记",
    )
    args = ap.parse_args()

    ws = Path(args.workspace)
    core.set_workspace(ws)
    routines = ws / "rules" / "routines.json"
    if not routines.is_file():
        return fail(f"找不到时刻表 {routines}")
    if not RT.is_file():
        return fail(f"找不到 rtc.py {RT}")
    if core.handedit_pending():
        if not args.force_handedit:
            print(
                "拒绝执行：rules/routines.json 被 RTC 之外的东西改过（与上次程序写出的摘要对不上）；"
                "确认以手改内容为准请加 --force-handedit（会先重新盖章），"
                "否则先从 state/backups/routines.program-last.json 恢复",
                file=sys.stderr,
            )
            return 3
        seal_routine(ws, routines)
    if not ONCE_MIN_WINDOW_MIN <= args.window_min <= 30:
        return fail(
            f"--window-min 必须在 {ONCE_MIN_WINDOW_MIN}..30 之间：宿主每 5 分钟才检查一次，"
            f"窗口窄于 {ONCE_MIN_WINDOW_MIN} 分钟会在 tick 抖动时整条错过"
            f"（例如 {args.label} 到点那一分钟刚好落在两个 tick 之间）"
        )

    try:
        routine_data = json.loads(routines.read_bytes().decode("utf-8"))
    except (OSError, ValueError) as exc:
        return fail(f"时刻表读不出来：{exc}")
    tz = _resolve_tz(routine_data)

    hh: int
    mm: int
    target: date
    clock_str: str
    date_iso: str
    used_default_clock = False
    if re.fullmatch(r"\d{1,2}:\d{2}", args.at):
        # 既有 HH:MM 路径。「今天」按工作区时区算，与 plan 的清理口径一致；
        # 进程本地是 UTC 时不能用 date.today()，否则跨午夜后会被当成过期清掉。
        try:
            hh, mm = (int(x) for x in args.at.split(":"))
            if not (0 <= hh <= 23 and 0 <= mm <= 59):
                raise ValueError
        except ValueError:
            return fail("时间必须是 24 小时制 HH:MM，例如 11:30")
        target = date.fromisoformat(args.date) if args.date is not None else rtc_clock.now(tz).date()
        clock_str = f"{hh:02d}:{mm:02d}"
        date_iso = target.isoformat()
    else:
        # NLU L0/L1 路径：中文短语 → 结构化日期 + 时刻。
        if args.date is not None:
            return fail("自然语言短语与 --date 不能同时指定；日期已包含在短语里")
        now = rtc_clock.now(tz)
        try:
            parsed = rtc_nlu.parse_phrase(args.at, now, tz)
        except rtc_nlu.UnsupportedExpression as exc:
            return fail(exc.reason)
        except rtc_nlu.NluError as exc:
            return fail(str(exc))
        target = parsed.date
        hh, mm = parsed.clock.hour, parsed.clock.minute
        clock_str = parsed.hhmm
        date_iso = parsed.date_iso
        used_default_clock = parsed.used_default_clock
        if parsed.crosses_midnight:
            print("提示：该提醒落在另一个日历日（跨天）。", file=sys.stderr)

    start_min = hh * 60 + mm
    end_min = min(start_min + args.window_min, 23 * 60 + 59)
    start = clock_str
    end = f"{end_min // 60:02d}:{end_min % 60:02d}"
    wid = f"once-{hh:02d}{mm:02d}-{target.strftime('%Y%m%d')}"
    iso = date_iso

    state_path = ws / "state" / "alarms.json"
    before = None
    try:
        raw_state = state_db.read_alarm_state(ws, "current")
        before = raw_state if isinstance(raw_state, dict) else None
    except (OSError, ValueError, UnicodeDecodeError):
        before = None

    raw = routines.read_bytes()
    data = json.loads(raw.decode("utf-8"))
    windows = data.setdefault("alarmWindows", [])
    if any(w.get("id") == wid for w in windows):
        return fail(f"窗口 {wid} 已存在，如需修改请先删除 routines.json 里对应条目")

    windows.append(
        {
            "id": wid,
            "label": args.label,
            "start": start,
            "end": end,
            "intervalMin": 5,
            "expectFires": 1,
            "oneOff": True,
            "ackHints": [args.ack],
            "validFrom": iso,
            "validUntil": iso,
        }
    )
    base_digest = hashlib.sha256(raw).hexdigest()
    written_digest = core.atomic_write(routines, data, expected_rev=None, expected_digest=base_digest)
    # 先盖章再跑 plan：否则 plan 会把我们刚写的文件当成「RTC 之外的人手改」，
    # 每次新增提醒都多一条假告警 + 一份 handedit 备份。
    seal_routine(ws, routines)

    proc = subprocess.run(
        [sys.executable, str(RT), "--workspace", str(ws), "plan", "--force"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        # 回滚配置写入，避免留下未生效的脏配置；印章也要跟着退回旧内容。
        # 带 CAS：若期间有人并发写入，宁可报冲突，绝不覆盖别人的提交。
        _atomic_restore_bytes(routines, raw, written_digest)
        seal_routine(ws, routines)
        print((proc.stderr or proc.stdout or "plan 失败").strip(), file=sys.stderr)
        return fail("plan --force 失败，已回滚 routines.json")

    # 审计留痕：一次性窗口进时刻表。审计写失败不影响提醒本身（与盖章同一口径）。
    try:
        sys.path.insert(0, str(HERE))
        import rtc_audit as audit  # noqa: E402

        core.set_workspace(ws)
        audit.record("add", wid, actor=audit.ACTOR_PROGRAM, source="once", new=windows[-1])
    except (OSError, ValueError, TypeError, ImportError):
        pass

    if proc.stdout.strip():
        print(proc.stdout.strip())
    if proc.stderr.strip():
        print(proc.stderr.strip(), file=sys.stderr)

    # plan --force 会重建当天状态。只有「同一天」才需要把旧窗口的运行时字段
    # 合并回来，否则已送达/已确认的提醒会被复活成 pending（违反不复活 / 不误消）。
    # 跨日时账本属于昨天：昨天的 acked/missed 绝不能盖到今天同名窗口上——
    # 那会让今天所有日常提醒被静默吞掉（plan 自己已经在跨日时重建了状态）。
    if before and isinstance(before.get("windows"), list):
        runtime_keys = (
            "fireCount",
            "state",
            "lastFiredAt",
            "ackedAt",
            "ackText",
            "missedAt",
            "missedReason",
            "checked",
            "disabled",
            "cancelledAt",
        )
        old_by_id = {w.get("id"): w for w in before["windows"]}
        try:
            current = state_db.read_alarm_state(ws, "current")
            if not isinstance(current, dict):
                raise ValueError("当前账本不是对象或不存在")
            if before.get("planDate") == current.get("planDate"):
                old_rev = int(current.get("rev", 0))
                for w in current.get("windows", []):
                    old = old_by_id.get(w.get("id"))
                    # 一次性窗口换日期后 id 相同、ocid 不同，运行时状态不能串。
                    if old and old.get("ocid") == w.get("ocid"):
                        for key in runtime_keys:
                            if key in old:
                                w[key] = old[key]
                current["rev"] = old_rev + 1
                core.atomic_write(state_path, current, expected_rev=old_rev)
            else:
                print("提示：账本已跨日，今天的状态以本次重建为准，不合并昨天的确认。", file=sys.stderr)
        except core.Conflict as exc:
            print(f"警告：合并既有状态时账本被并发修改（{exc}），请检查 state/alarms.json", file=sys.stderr)
        except (OSError, ValueError) as exc:
            print(f"警告：合并既有状态失败（{exc}），请检查 state/alarms.json", file=sys.stderr)

    print(f"已登记：{iso} {start}–{end} 「{args.label}」一次性，id={wid}")
    if used_default_clock:
        print(
            "提示：未指定时刻，已按默认 09:00 登记；如需改时刻，请在短语中写明时刻"
            "（如「下周三下午3点」），或改用 HH:MM 位置参数配合 --date。"
        )
    print("到点由 cron 的 rtc-due 自动投递；此处不会手动触发 due。")

    # 方案 E（#296/#297）：登记成功后按显式开关安排宿主一次性定点任务，
    # 只做增强，不参与 plan / 账本写入，任何失败都 fail-open 且不影响退出码 0。
    host = rtc_oneshot_host.schedule(ws, wid, date_iso, start, routine_data)
    if host.status in ("created", "exists"):
        print(f"已安排宿主在 {start} 精确触发一次，主 rtc-due 每 5 分钟兜底。")
    else:
        # 90 秒宽限向上取整到分钟，给出「最迟约」而非精确承诺。
        latest_min = min(end_min + 2, 23 * 60 + 59)
        latest = f"{latest_min // 60:02d}:{latest_min % 60:02d}"
        print(f"窗口 {start}–{end}，最迟约 {latest} 前发出（rtc-due 每 5 分钟一次）。")
        if host.status != "disabled":
            print(
                f"精确触发未登记，仍由 rtc-due 的 5 分钟 tick 兜底（{host.detail}）",
                file=sys.stderr,
            )
    return 0


def main() -> int:
    try:
        return _main()
    except (core.Conflict, core.Validation) as exc:
        return fail(str(exc))
    except rtc_clock.ClockUnavailable as exc:
        print(f"rtc_once: 拒绝使用本机时间：外部 NTP 不可用（{exc}）", file=sys.stderr)
        return 3
    except OSError as exc:
        print(f"rtc_once: 磁盘/文件操作失败（{exc}）", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
