#!/usr/bin/env python3
"""Rules_Todo_Cron 确定性核心：契约校验、状态写入、计划生成、到点判断与各命令。

设计要点（与 rtc.py 拆分前一致，逐字未改）：
  1. 不调用模型。判断"该不该响"是纯布尔逻辑。
  2. 状态只有一份：<workspace>/state/alarms.json。
  3. 时刻表只有一份：<workspace>/rules/routines.json。
  4. 写入是原子的：临时文件 + os.replace，并在写入前比对 rev。
  5. plan 只增不改：已有 acked/missed/skipped 的窗口原样保留。
  6. 窗口可以是一次性（oneOff）或有有效期（validFrom/validUntil）。

宿主契约（与运行时唯一的耦合面）：
  - stdout 只有两种形态：要投递的正文，或空（空 = 静默）
  - stderr 承载全部诊断信息
  - 退出码 0 正常 / 2 状态冲突 / 3 校验失败或部分应用 / 4 无匹配窗口
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time as _time
from collections.abc import Callable, Iterator
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, TypeVar, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import rtc_archive as archive
import rtc_audit as audit
import rtc_brief as brief
import rtc_clock
import rtc_db as state_db
import rtc_event_cmd as event_cmd
import rtc_history as hist
import rtc_holidays as holidays
import rtc_ics as ics
import rtc_ics_sync as ics_sync
import rtc_logcontract as logcontract
import rtc_metrics as metrics
import rtc_occurrence as occurrence
import rtc_profile as profile
import rtc_query as query
import rtc_recovery as recovery
import rtc_remote_sync as remote_sync
import rtc_tasks as tasks
import rtc_timeread as timeread

if hasattr(sys.stdout, "reconfigure"):
    # 标准库类型里 TextIO 没有 reconfigure；实际解释器上是 TextIOWrapper。
    cast(Any, sys.stdout).reconfigure(encoding="utf-8", errors="replace")
    cast(Any, sys.stderr).reconfigure(encoding="utf-8", errors="replace")

WORKSPACE = Path(os.environ.get("RTC_WORKSPACE") or Path.cwd())

STATE = WORKSPACE / "state" / "alarms.json"

# 预排的次日账本：今天仍用 STATE，跨日第一轮 due 把它激活。
NEXT_STATE = WORKSPACE / "state" / "alarms.next.json"

ROUTINE = WORKSPACE / "rules" / "routines.json"

SCHEDULE_DIR = WORKSPACE / "state" / "schedule"

GRACE_MIN = 15

# 一次性窗口结束点的宽限（秒），只对 `oneOff` 生效（issue #173）。
# 宿主 tick 落在 :00.5 这种偏移上时，`now <= end` 的精确比较必然失败，
# 4~5 分钟的窄窗口就永远投不出去。90 秒覆盖 tick 抖动与进程启动开销，
# 又远小于一个 tick（5 分钟），陈旧窗口不会被追补响。
ONCE_GRACE_SEC = 90


class Conflict(Exception):
    """rev 不一致，放弃写入。"""


class Validation(Exception):
    """生成的计划不满足校验。"""


class ContractViolation(Validation):
    """配置与契约不符（未知字段等），不是文件损坏——不能拿底稿覆盖用户刚写的意图。"""


class _DueConflict(Exception):
    """内部信号：本次 due 撞上了状态写入冲突，账本没写成。

    不对外冒泡——cmd_due 接住它，按契约保持「空 stdout + 退出 0」，
    且**不跑自检、不投递告警**：自检读的是冲突前的旧账本，此时的告警是假的。
    """


# ---------------------------------------------------------------- 基础设施


DEFAULT_TZ_NAME = "Asia/Shanghai"
DEFAULT_OFFSET = "+08:00"


def _fixed_offset(offset: str) -> timezone:
    """旧格式：把 ``+HH:MM`` 解析成固定偏移时区。新配置走 IANA 名，这里只做回退兼容。"""
    sign = 1 if offset[0] == "+" else -1
    hh, mm = offset[1:].split(":")
    return timezone(sign * timedelta(hours=int(hh), minutes=int(mm)))


def parse_iso(s: str, fallback_tz: tzinfo) -> datetime:
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise Validation(f"无效的 ISO 8601 时刻：{s!r}（{exc}）") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=fallback_tz)
    return dt


def _load_zoneinfo(name: str) -> ZoneInfo | None:
    """按 IANA 名取时区；缺 tzdata / 键不存在 / 名字非法时返回 None，不抛栈。"""
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, KeyError, ValueError, OSError):
        return None


def zone_loadable(name: str) -> bool:
    """这台机器上能不能加载这个 IANA 名（缺 tzdata、名字非法都算不能）。

    「能写进配置」不等于「能算对」：装完才发现加载不了，就该当场说，
    而不是让它退成固定偏移后只在别处留一条 NOTICE。
    """
    return bool(name) and _load_zoneinfo(name) is not None


def resolve_tz(routine: dict[str, Any]) -> tzinfo:
    """解析时刻表运行时区：优先 IANA 名，回退旧固定偏移。

    回退链（顺序即优先级）：

    1. ``timezone``（IANA 名，如 ``America/New_York``）能加载 → 跟随 DST 的 ZoneInfo；
    2. 否则 ``tzOffset``（``+08:00`` 旧格式）→ 固定偏移，行为与改造前逐字节一致；
    3. 两者都缺 → 默认 ``+08:00``。

    Windows 等环境缺 tzdata 时 ZoneInfo 找不到键；此时不抛栈、也不静默吞掉：
    记一条 NOTICES（plan/brief 播一次），再回退到固定偏移。
    """
    name = str(routine.get("timezone") or "").strip()
    if name:
        zi = _load_zoneinfo(name)
        if zi is not None:
            return zi
        offset = routine.get("tzOffset")
        fallback = offset if isinstance(offset, str) and offset else DEFAULT_OFFSET
        NOTICES.append(f"时区 {name} 不可用（缺 tzdata 或不是合法 IANA 名），回退固定偏移 {fallback}")
        return _fixed_offset(fallback)
    offset = routine.get("tzOffset")
    if isinstance(offset, str) and offset:
        return _fixed_offset(offset)
    return _fixed_offset(DEFAULT_OFFSET)


def now_for(routine: dict[str, Any]) -> datetime:
    return rtc_clock.now(resolve_tz(routine))


def _fallback_routine() -> dict[str, Any]:
    """时刻表缺失/损坏时的最小作息——时间不该依赖业务文件在不在。

    与 plan / due 用的内置底稿同源：时区取 ``DEFAULT_TZ_NAME`` + ``DEFAULT_OFFSET``，
    日期类型按周一至周五工作日。放在核里而不是展示层，是为了让 `rtc now` 与
    `status --context` 在同一故障下拿到**同一份**兜底作息。
    """
    return {
        "timezone": DEFAULT_TZ_NAME,
        "tzOffset": DEFAULT_OFFSET,
        "dateTypes": {
            "workday": [1, 2, 3, 4, 5],
            "weekend": [0, 6],
            "holidayOverrides": [],
        },
        "alarmWindows": [],
    }


def effective_now(now_override: str | None = None) -> tuple[dict[str, Any], tzinfo, datetime, list[str]]:
    """全系统唯一的取时核：读作息、降级、解析时区、取「现在」。

    ``rtc now`` 与 ``status --context``（以及将来任何要回答「现在几点」的入口）
    都只经这里拿时刻与时区，降级逻辑只有这一份：作息缺失/损坏时按内置默认作息
    回答并返回一条告警，同一故障输入下两个入口必然得到同一个时刻与同一套时区
    文案（标注本身走 ``zone_badge``）。

    返回 ``(routine, tz, now, warnings)``——都是**实际算这个时刻用的那一份**。

    调用方后续算 plan_kind / 时区文案必须用返回的 routine 与 tz，不能自己再读
    一遍、再 resolve 一次：重复解析不仅可能给出不同结果，还会把「IANA 名加载
    不了」的 NOTICE 记两遍。

    非法 ``now_override`` 照常抛 ``Validation``（命令层翻成退出码 3），
    **绝不**悄悄降级成本机时钟：那会让「时间错了」变成无声事故。
    """
    warnings: list[str] = []
    try:
        routine = load_routine(read_only=True)
    except Validation as e:
        routine = _fallback_routine()
        warnings.append(
            f"作息读不出来（{e}），按默认 {DEFAULT_TZ_NAME}（UTC{DEFAULT_OFFSET}）回答；"
            "如果作息设置了其他时区，此处的日期和时间可能与之不同"
        )
    tz = resolve_tz(routine)
    if now_override is not None:
        now = parse_iso(now_override, tz)
    else:
        now, calibrated = rtc_clock.now_read(tz)
        if not calibrated:
            warnings.append(f"未校准：外部 NTP 不可用，已降级使用本机时钟 {now.isoformat()}")
    return routine, tz, now, warnings


def ledger_unavailable_warning(exc: Exception) -> str:
    """账本损坏时两个时间入口共用的告警文案（#178）。

    文件必须原样保留；告警只说「计划状态不可用」，不把时间回答也一起否掉。
    """
    return f"账本读不出来（{exc}），计划状态不可用；文件已原样保留"


def zone_label(routine: dict[str, Any]) -> str:
    """写进状态/快照的时区标识：优先 IANA 名，旧配置退回偏移字符串。"""
    return str(routine.get("timezone") or routine.get("tzOffset") or DEFAULT_TZ_NAME)


# 少数时区给一个人读的名字；没登记的就用 IANA 名，不猜。
_ZONE_FRIENDLY = {"Asia/Shanghai": "北京时间"}


def utc_offset_text(at: datetime) -> str:
    """``+0800`` → ``+08:00``；给人读的偏移一律带冒号。"""
    raw = at.strftime("%z")
    return f"{raw[:3]}:{raw[3:]}" if len(raw) == 5 else raw


def zone_badge(routine: dict[str, Any], at: datetime) -> str:
    """统一的时区标注，形如 ``北京时间 UTC+08:00``。

    四处人类可读输出（``status`` / ``now`` / ``status --context`` / 导出提示）
    都调它，同一时刻自然得到同一个字符串——各自拼一份迟早会各说各话。
    用户手动选过时区时追加「手动设定」，方便排查「为什么和本机不一样」。
    """
    name = zone_label(routine)
    off = utc_offset_text(at)
    base = f"{_ZONE_FRIENDLY.get(name, name)} UTC{off}" if "/" in name else f"固定偏移 UTC{off}"
    if str(routine.get("timezoneSource") or "") == "manual":
        return base + "（手动设定）"
    return base


_ZONE_KIND_HOW = {"iana": "IANA，夏令时自动跟随", "fixed_offset": "固定偏移（没有 IANA 名）"}


def zone_kind(tz: tzinfo) -> str:
    """时区是 IANA 名还是固定偏移——JSON 字段与人读文案共用这一个判定。"""
    return "iana" if getattr(tz, "key", None) else "fixed_offset"


def zone_how(tz: tzinfo) -> str:
    """给人读的时区来源说明；与 ``zone_kind`` 同一个判定，不各写一套。"""
    return _ZONE_KIND_HOW[zone_kind(tz)]


def tzdata_version() -> str | None:
    """本机 IANA 时区库版本（``tzdata`` 包）。用系统库时返回 None。

    tzdb 的版本决定历史换算对不对（例：中国 1986–1991 年实行过夏令时），
    所以 status 要把装的是哪一版打出来，而不是只说「能加载」。
    """
    try:
        return importlib.metadata.version("tzdata")
    except importlib.metadata.PackageNotFoundError:
        return None


def tzdata_label() -> str:
    version = tzdata_version()
    return f"tzdata {version}" if version else "tzdata 未安装（用系统时区库）"


def set_workspace(path: Path) -> None:
    """切换工作区。

    所有派生路径必须在这里一起更新——漏掉任何一个，命令就会写到别处
    （曾经踩过：快照目录漏更新，结果写到进程 cwd 下）。
    """
    global WORKSPACE, STATE, ROUTINE, SCHEDULE_DIR, NEXT_STATE
    WORKSPACE = path
    STATE = WORKSPACE / "state" / "alarms.json"
    NEXT_STATE = WORKSPACE / "state" / "alarms.next.json"
    ROUTINE = WORKSPACE / "rules" / "routines.json"
    SCHEDULE_DIR = WORKSPACE / "state" / "schedule"
    rtc_clock.set_workspace(path)


_SHARE_WAIT_S = 1.0
_T = TypeVar("_T")


def _wait_out_sharing(op: Callable[[], _T]) -> _T:
    """Windows 上文件正被别的进程占用时，等它放手再做这一次文件操作。

    Python 在 Windows 打开的文件不允许被替换：有人在读，``os.replace`` 就报
    WinError 5；替换进行的瞬间去读则报 EACCES。两者通常只有几毫秒，却会让整次
    ``due`` 崩掉、那一轮不响。这里只重做同一个文件操作，不重新判定；到时限仍
    不行就原样抛出，真正的权限问题不会被藏起来。
    """
    deadline = _time.monotonic() + _SHARE_WAIT_S
    while True:
        try:
            return op()
        except PermissionError:
            if os.name != "nt" or _time.monotonic() >= deadline:
                raise
        _time.sleep(0.005)


def load_json(path: Path) -> Any:
    """读 JSON；读坏了就给一行可读诊断，绝不抛 Traceback 给调度器。

    状态文件被手改坏、写到一半断电、编码被编辑器改掉，都会落到这里。以前
    `json.JSONDecodeError` 直接冒到 main 之上：`rtc-due` 每 5 分钟抛一次
    Traceback，宿主只看到「Script exited with code 1」，用户什么也看不懂。
    现在统一转成 Validation（退出码 3、stderr 一行说清哪个文件哪一行），
    并且只读不写——坏文件原样保留，留待人工或备份恢复。
    """
    try:
        return json.loads(_wait_out_sharing(lambda: path.read_text(encoding="utf-8")))
    except json.JSONDecodeError as e:
        raise Validation(
            f"{path} 不是合法 JSON（第 {e.lineno} 行第 {e.colno} 列：{e.msg}）；"
            f"该文件未被改动，请从备份恢复或核对是否有手改"
        ) from None
    except UnicodeDecodeError as e:
        raise Validation(f"{path} 不是 UTF-8 编码（{e.reason}）；该文件未被改动") from None


def file_digest(path: Path) -> str | None:
    """文件内容摘要。检测「读取之后被手改过」——比 rev 更严，适合人会编辑的文件。"""
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


_LOCK_WAIT_S = 10


def _sidecar_is_our_inode(lock: Path, fd: int) -> bool:
    """sidecar 是否仍是我们打开的那个 inode。

    POSIX 的 ``flock`` 锁的是 **inode**，不是路径。sidecar 被删掉再重建后，
    我们锁住的是旧 inode，对新文件没有任何约束——第二个写入者会毫无阻碍地
    进入临界区（审计补丁未覆盖的洞）。所以拿到锁后必须比对一次
    ``os.stat(path).st_ino`` 与 ``os.fstat(fd).st_ino``。

    Windows 上持锁期间文件根本删不掉（强制锁），且 st_ino 语义不同，
    因此不做比对；个别文件系统会返回 0，此时无法判定，按「是自己」处理，
    避免陷入无意义的空转。
    """
    if os.name == "nt":
        return True
    try:
        st_path = os.stat(str(lock))
        st_fd = os.fstat(fd)
    except OSError:
        return False
    if not st_path.st_ino or not st_fd.st_ino:
        return True
    return st_path.st_ino == st_fd.st_ino


def _unlock_fd(fd: int) -> None:
    """释放 fd 上的 OS 锁（与获取时的分支一一对应）。"""
    if os.name == "nt":
        import msvcrt

        # msvcrt 只在 Windows 存在；两平台都按实际运行环境取值，避开类型存根的裁剪。
        win = cast(Any, msvcrt)
        os.lseek(fd, 0, os.SEEK_SET)
        win.locking(fd, win.LK_UNLCK, 1)
    else:
        import fcntl

        posix = cast(Any, fcntl)
        posix.flock(fd, posix.LOCK_UN)


@contextlib.contextmanager
def _exclusive_file_lock(path: Path, *, wait_s: float | None = None) -> Iterator[None]:
    """持久 sidecar + 操作系统持锁：互斥由内核保证，文件本身不按年龄替换或删除。

    协议要点：

    - sidecar = ``<文件名>.lock``，**长期存在**，谁都不删、不按 mtime 判陈旧；
    - 进程活着就持锁，进程一死内核自动释放（不需要「陈旧阈值」这个概念）；
    - 所有写入者必须走本协议；不遵守协议的编辑器 / 其它工具不被覆盖，
      仍需 ``expected_rev`` / ``expected_digest`` 的 CAS 兜底；
    - ``wait_s=0`` 只尝试一次、拿不到立刻抛 ``Conflict``（供需要非阻塞跳过的调用方）；
    - 仅限本地文件系统。网络盘上的 ``flock`` / ``msvcrt.locking`` 语义未验证。
    """
    import errno

    lock = path.with_name(path.name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    retry_window = _LOCK_WAIT_S if wait_s is None else wait_s
    deadline = _time.monotonic() + retry_window
    fd = None
    acquired = False
    try:
        while True:
            fd = None
            try:
                fd = os.open(str(lock), os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0), 0o600)
                os.set_inheritable(fd, False)
                if os.name == "nt":
                    import msvcrt

                    win = cast(Any, msvcrt)
                    os.lseek(fd, 0, os.SEEK_SET)
                    # Windows 允许锁住 EOF 之外的字节，因此不需要写入标记；
                    # 真正要的是「这个句柄持有一把锁」，不是文件内容。
                    win.locking(fd, win.LK_NBLCK, 1)
                else:
                    import fcntl

                    posix = cast(Any, fcntl)
                    posix.flock(fd, posix.LOCK_EX | posix.LOCK_NB)
            except OSError as ex:
                # Windows 上别的进程持锁时 os.open(O_RDWR) 也可能撞 sharing
                # violation（PermissionError/EACCES），与 locking 失败一样要重试，
                # 否则会冒泡到审计边界被吞掉，导致并发追加少一条。
                if fd is not None:
                    os.close(fd)
                    fd = None
                if ex.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if _time.monotonic() >= deadline:
                    raise Conflict(f"{path.name} write-lock wait timed out") from ex
                _time.sleep(0.01)
                continue
            if _sidecar_is_our_inode(lock, fd):
                acquired = True
                break
            # sidecar 在 open 与加锁之间被删除/替换：锁的是旧 inode，等于没锁。
            _unlock_fd(fd)
            os.close(fd)
            fd = None
            if _time.monotonic() >= deadline:
                raise Conflict(f"{path.name} lock sidecar was replaced during acquire")
            _time.sleep(0.01)
        yield
    finally:
        if fd is not None:
            try:
                if acquired:
                    _unlock_fd(fd)
            finally:
                os.close(fd)


def _record_history(
    state: dict[str, Any] | None,
    routine: dict[str, Any] | None = None,
    *,
    kind: str | None = None,
    window: str | None = None,
    item: str | None = None,
    note: str | None = None,
    ts: datetime | None = None,
) -> None:
    """每次成功写状态之后，同步进 history.db。

    审计不参与判定，库写不进去也只是少一条轨迹——绝不能让提醒本身失败。
    """
    if not state:
        return
    try:
        hist.sync_state(state, routine)
        if kind:
            hist.log_event(
                kind,
                window or "-",
                ts=ts,
                day=state.get("planDate"),
                item_id=item,
                note=note,
            )
    except (sqlite3.Error, OSError, ValueError, TypeError) as e:
        print(f"history: 写库失败（{type(e).__name__}: {e}），本轮历史可能少一条", file=sys.stderr)


def _audit_window(w: dict[str, Any] | None) -> dict[str, Any] | None:
    """窗口留痕快照：深拷贝一份进审计流，避免后续原地修改污染已落盘的 old/new。"""
    return deepcopy(w) if w is not None else None


def _audit_state_change(state: dict[str, Any], hit: dict[str, Any] | None) -> dict[str, Any]:
    """账本侧变更留痕：窗口快照 + 当前账本 rev，供回放重建时把 rev 也对上。"""
    return {"rev": state.get("rev"), "window": _audit_window(hit)}


def _audit_state_summary(state: dict[str, Any] | None) -> dict[str, Any] | None:
    """账本留痕摘要：顶层字段 + 窗口列表 + history，供回放重建当时账本。"""
    if not state:
        return None
    return {
        "version": state.get("version"),
        "rev": state.get("rev"),
        "planDate": state.get("planDate"),
        "planKind": state.get("planKind"),
        "timezone": state.get("timezone"),
        "generatedBy": state.get("generatedBy"),
        "generatedAt": state.get("generatedAt"),
        "windows": deepcopy(state.get("windows") or []),
        "history": deepcopy(state.get("history") or []),
    }


def _apply_recovery(
    state: dict[str, Any],
    routine: dict[str, Any],
    now: datetime,
    report: recovery.RecoveryReport,
    *,
    rebuilt: bool,
) -> str:
    """把停摆期间错过的窗口归档进 history，落 history.db，返回恢复提示。

    归档是确定性的账本修复，不依赖模型在线；同一停摆身份只做一次（调用方已判
    ``already_handled``）。写冲突按 due 既有口径冒泡成 ``_DueConflict``，本函数
    不吞。
    """
    identity = recovery.outage_identity(report.attempt_at)
    if report.missed:
        rev = int(state["rev"])
        history = list(state.get("history") or [])
        known = {(h.get("date"), h.get("id")) for h in history}
        for m in report.missed:
            if (m["date"], m["id"]) not in known:
                history.append(m)
        cutoff = (now.date() - timedelta(days=14)).isoformat()
        state["history"] = [h for h in history if str(h.get("date", "")) >= cutoff]
        state["rev"] = rev + 1
        atomic_write(STATE, state, expected_rev=rev)
        _record_history(state, routine, kind="recovery", window="-", note=identity, ts=now)
        audit.record(
            "recovery",
            "-",
            actor=audit.ACTOR_PROGRAM,
            source="due:recovery",
            new=_audit_state_summary(state),
            reason=identity,
            ts=now,
        )
        hist.import_state_history(state, routine)
    else:
        # 停摆但没有可归档的窗口（同日恢复 / 合法空日）：仍留一条事件作为证据。
        try:
            hist.log_event("recovery", "-", ts=now, day=state.get("planDate"), note=identity)
        except (sqlite3.Error, OSError, ValueError, TypeError) as e:
            print(f"history: 写库失败（{type(e).__name__}: {e}），恢复事件可能少一条", file=sys.stderr)
    return recovery.format_message(report, rebuilt=rebuilt)


def atomic_write(
    path: Path,
    data: dict[str, Any],
    expected_rev: int | None,
    expected_digest: str | None = None,
    *,
    on_published: Callable[[], None] | None = None,
) -> str:
    """CAS 写入入口；分阶段计时把这一整个锁内提交记为「CAS 写」。"""
    with profile.phase(profile.PHASE_CAS):
        return _atomic_write_impl(path, data, expected_rev, expected_digest, on_published=on_published)


def _atomic_write_impl(
    path: Path,
    data: dict[str, Any],
    expected_rev: int | None,
    expected_digest: str | None = None,
    *,
    on_published: Callable[[], None] | None = None,
) -> str:
    """写入前比对 rev 与内容摘要；不一致则抛 Conflict，绝不覆盖别人的写入。

    rev 适合程序自己写的账本；摘要适合人会手改的配置文件（时刻表）。
    on_published 在 os.replace 成功后、释放锁之前调用；回调只能记录发布事实，不应抛异常。
    写 routines.json 时盖章也留在同一把锁内，摘要、窗口数和底稿副本才不会串版本。
    运行账本（alarms.json / alarms.next.json / intents.json）先落统一库 state/rtc.db，
    再同步旧路径镜像；时刻表等其它文件仍走原来的原子文件写入。
    返回本次写入内容的摘要——它是「这个操作写出的版本」，供调用方在
    后续回滚里做 CAS；不能改成重新读磁盘，那会把别人的改动当成自己的基线。
    """
    managed = path.parent.name == "state" and path.name in (
        "alarms.json",
        "alarms.next.json",
        "intents.json",
    )
    is_state = managed and path.name == "alarms.json"
    is_next = managed and path.name == "alarms.next.json"
    is_intents = managed and path.name == "intents.json"
    if is_state or is_next or is_intents:
        ws = path.parent.parent
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        new_digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        with _exclusive_file_lock(path):
            try:
                if is_intents:
                    state_db.write_intents(ws, data)
                else:
                    state_db.write_alarm_state(
                        ws,
                        "current" if is_state else "next",
                        data,
                        expected_rev=expected_rev,
                        expected_digest=expected_digest,
                    )
            except state_db.ConflictError as exc:
                raise Conflict(str(exc)) from exc
            if on_published is not None:
                on_published()
        return new_digest

    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    new_digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def publish() -> None:
        # 临门再验：把 check 与 replace 之间的窗口缩到一次原子系统调用。
        # 等别人放手期间每试一次都重验，等来的改动照样按冲突拒绝，绝不盖掉。
        if expected_digest is not None and file_digest(path) != expected_digest:
            raise Conflict(f"{path.name} 在写入期间被改动过")
        if path == ROUTINE and expected_digest is not None and handedit_pending():
            # 印章摘要对不上 = 时刻表在上次程序写出后被手改过（#384）。不给写：
            # 否则这次写会把手改内容顺手盖章成新基线。确认手改请走 --force-handedit
            # （命令入口的 _handedit_gate 已重新盖章，这里看到的摘要就是一致的）。
            # 时刻表缺失时上面的 expected_digest 校验已先报 Conflict，不会误报成手改。
            raise Validation(_HANDEDIT_REFUSAL)
        if expected_rev is not None and path.exists():
            found = load_json(path).get("rev", 0)
            if int(found) != expected_rev:
                raise Conflict(f"rev 在写入期间已变：期望 {expected_rev}，实际 {found}")
        os.replace(tmp, path)

    with _exclusive_file_lock(path):
        if expected_digest is not None and file_digest(path) != expected_digest:
            raise Conflict(f"{path.name} 在读取之后被改动过")
        if expected_rev is not None and path.exists():
            current = load_json(path)
            if int(current.get("rev", 0)) != expected_rev:
                raise Conflict(f"rev 已变：期望 {expected_rev}，实际 {current.get('rev')}")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.stem}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            _wait_out_sharing(publish)
            if on_published is not None:
                on_published()
            if path == ROUTINE:
                seal_routine(new_digest)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
    return new_digest


def atomic_write_bytes(path: Path, payload: bytes) -> None:
    """原子写原始字节：随机 O_EXCL 临时名 + os.replace，不跟随预置 .tmp 符号链接/硬链接（F-008）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.stem}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        _wait_out_sharing(lambda: os.replace(tmp, path))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


_ROUTINE_KEYS = ("version", "alarmWindows", "dateTypes")

# 窗口确认策略：
# - ``required``（默认）：响了必须确认，过期未确认记 missed，整窗零触发记 never_fired。
# - ``none``：广播送达即完成，不要求确认；零触发记 skipped（隐藏、不告警）。
# - ``optional``：响了可以不确认；零触发记 skipped（隐藏、不告警），响过未确认在
#   简报里单列「未确认」，不计入 missed / never_fired。
ACK_POLICIES = ("required", "none", "optional")


def ack_policy(w: dict[str, Any] | None) -> str:
    """窗口的确认策略；缺省 / 非法值按 ``required`` 兜底（旧配置行为不变）。"""
    if w:
        policy = w.get("ackPolicy")
        if policy in ACK_POLICIES:
            return str(policy)
    return "required"


# contract/routine.schema.json 的 alarmWindow.properties 全集（additionalProperties: false）。
# 运行时只认这些键：多出来的字段是「空气开关」——写了不报错、也永远不生效。
_WINDOW_KEYS = frozenset(
    {
        "ackHints",
        "ackPolicy",
        "byMonthDay",
        "canceled",
        "checklist",
        "checklistRepeat",
        "dateTypes",
        "ddlLadder",
        "disabled",
        "dueDate",
        "end",
        "expectFires",
        "format",
        "id",
        "intervalMin",
        "label",
        "oneOff",
        "preRemind",
        "repeatGroup",
        "seq",
        "skipDates",
        "start",
        "validFrom",
        "validUntil",
    }
)

# 提前量 / 阶梯时长：仅接受 Nm（分钟）/ Nh（小时），不接受天——
# 天边界涉及时区与作息，本批不把这种歧义写进契约。
_DURATION_RE = re.compile(r"^(\d+)([mh])$")


def parse_duration_minutes(value: Any, *, field: str, window_id: str | None = None) -> int:
    """把 ``"30m"`` / ``"1h"`` 解析成分钟数；非法形状抛 Validation。"""
    if not isinstance(value, str):
        raise Validation(
            f"窗口 {window_id or '?'} 的 {field} 应为时长字符串（如 30m / 1h），实际是 {value!r}"
        )
    m = _DURATION_RE.match(value)
    if not m:
        raise Validation(f"窗口 {window_id or '?'} 的 {field} 时长格式不对：{value!r}（应为 Nm 或 Nh）")
    n = int(m.group(1))
    if n <= 0:
        raise Validation(f"窗口 {window_id or '?'} 的 {field} 时长必须大于 0：{value!r}")
    return n if m.group(2) == "m" else n * 60


def _check_month_days(w: dict[str, Any]) -> None:
    """byMonthDay 的形状校验：1–31 的整数数组，不重复；空数组等同未设置。

    这里只拦「写错了」的形态。真正的生效判定在 `month_rule_allows`：
    不在名单里的日期是**合法空日**，不是配置错误——不能拿去告警。

    越界 / 重复 / 与 oneOff 并用都是契约级约束（`contract/routine.schema.json`
    已经声明），按「未知字段」同一口径退 ContractViolation：直接拒绝、不触发
    自愈，否则底稿会把用户刚写下的其它改动一起抹掉（issue #185）。
    """
    raw = w.get("byMonthDay")
    if raw is None:
        return
    wid = w.get("id") or "?"
    if not isinstance(raw, list):
        raise ContractViolation(f"窗口 {wid} 的 byMonthDay 应为日期数组（如 [1, 15]），实际是 {raw!r}")
    seen: set[int] = set()
    for value in raw:
        # bool 是 int 的子类：true/false 混进来必须是错误，不能悄悄当成 1/0
        if isinstance(value, bool) or not isinstance(value, int):
            raise ContractViolation(f"窗口 {wid} 的 byMonthDay 只接受 1–31 的整数，收到 {value!r}")
        if not 1 <= value <= 31:
            raise ContractViolation(f"窗口 {wid} 的 byMonthDay 只接受 1–31，收到 {value}")
        if value in seen:
            raise ContractViolation(f"窗口 {wid} 的 byMonthDay 有重复日期：{value}（同一月份日只该写一次）")
        seen.add(value)
    if raw and w.get("oneOff"):
        raise ContractViolation(
            f"窗口 {wid} 的 byMonthDay 不能与 oneOff 同时使用：一次性提醒只活一天，月规则在它身上没有意义"
        )


def _check_window_policy(w: dict[str, Any]) -> None:
    """提前提醒 / 阶梯 / 每月固定日的形状校验。缺省字段不参与判定，旧配置行为不变。"""
    wid = w.get("id")
    _check_month_days(w)
    if w.get("preRemind") is not None:
        parse_duration_minutes(w["preRemind"], field="preRemind", window_id=wid)
    ladder = w.get("ddlLadder")
    if ladder is not None:
        if not isinstance(ladder, list):
            raise Validation(f'窗口 {wid or "?"} 的 ddlLadder 应为时长数组（如 ["24h","12h"]）')
        seen: set[str] = set()
        for label in ladder:
            parse_duration_minutes(label, field="ddlLadder", window_id=wid)
            if label in seen:
                raise Validation(f"窗口 {wid or '?'} 的 ddlLadder 有重复阶梯：{label!r}")
            seen.add(label)
        if not w.get("dueDate"):
            raise Validation(
                f"窗口 {wid or '?'} 配了 ddlLadder 但没有 dueDate：阶梯锚定截止日，"
                "普通窗口请改用 preRemind，或补上 dueDate。"
            )
    policy = w.get("ackPolicy")
    if policy is not None and policy not in ACK_POLICIES:
        raise Validation(f"窗口 {wid or '?'} 的 ackPolicy 只能是 {' / '.join(ACK_POLICIES)}，收到 {policy!r}")


def _check_window_required(index: int, w: dict[str, Any]) -> None:
    """窗口的必填字段：没有它们，排程连「这条窗口叫什么」都说不出来。"""
    wid = w.get("id")
    if not isinstance(wid, str) or not wid.strip():
        raise Validation(f"alarmWindows[{index}] 缺 id（每条窗口都必须有稳定的英文 id）")
    for key in ("start", "end"):
        value = w.get(key)
        if not isinstance(value, str) or not value.strip():
            raise Validation(f"窗口 {wid} 缺 {key}（应为 HH:MM）")


def _check_window_keys(index: int, w: object) -> None:
    """未知字段一律拒绝：它们不会被排程读取，写了等于没写，比漏响更难查。"""
    if not isinstance(w, dict):
        raise ContractViolation(f"alarmWindows[{index}] 应是对象，实际是 {type(w).__name__}")
    unknown = sorted(set(w) - _WINDOW_KEYS)
    if not unknown:
        return
    raise ContractViolation(
        f"alarmWindows[{index}]（{w.get('id') or '无 id'}）含契约未定义字段：{', '.join(unknown)}。"
        "这些字段不会被排程读取——写了等于没写。"
        "合法字段：" + "、".join(sorted(_WINDOW_KEYS)) + "。"
        "要停止提醒请用命令：ack（今天结束）/ cancel（取消安排）/ disable（永久停用），不要自造 status 字段。"
    )


# 运行中攒下的「要跟人说一句」的话（自愈、手改），由 plan/due 播一次就清空
NOTICES: list[str] = []


def load_routine(read_only: bool = False) -> dict[str, Any]:
    """读时刻表并做最小形状校验；坏了就先想办法自愈。

    实机教训：模型把 routines.json 写成了 0 字节，plan/due 双双失败，
    用户一整天收不到任何提醒——而程序手里明明还留着上一份好文件。
    所以校验失败时先尝试从程序底稿恢复，恢复了就在输出里说明一句。

    `read_only=True` 用于「只读素材」类调用（早报素材生成）：坏文件照常报
    Validation，**绝不写任何文件**——修复时刻表是 plan / 用户交互命令的职责，
    一个被描述为只读的脚本不能顺手改配置。

    契约违规（未知字段）不触发自愈：那不是文件损坏，拿底稿覆盖只会把用户
    刚写下的意图一起抹掉，而用户还以为自己已经关掉了提醒。
    """
    with profile.phase(profile.PHASE_LOAD):
        try:
            return _validate_routine()
        except ContractViolation:
            raise
        except Validation:
            if read_only:
                raise
            notice = _restore_from_last_backup()
            if not notice:
                raise
            NOTICES.append(notice)
            return _validate_routine()


def _validate_routine() -> dict[str, Any]:
    """读时刻表并做最小形状校验。

    「JSON 合法但结构不对」（整个文件被写成 `[]`、缺时区标识）同样会让
    plan/due 在后续几行抛 KeyError/TypeError。这里提前拦下来，给一句
    能照着修的诊断，而不是一个栈。
    """
    if not ROUTINE.exists():
        raise Validation(f"找不到时刻表：{ROUTINE}")
    routine = load_json(ROUTINE)
    if not isinstance(routine, dict):
        raise Validation(
            f"{ROUTINE} 顶层应是对象（{{…}}），实际是 {type(routine).__name__}；"
            f"参考 rules/routines.example.md"
        )
    missing = [k for k in _ROUTINE_KEYS if k not in routine]
    if missing:
        raise Validation(f"{ROUTINE} 缺字段：{', '.join(missing)}；参考 rules/routines.example.md")
    if not routine.get("timezone") and not routine.get("tzOffset"):
        raise Validation(
            f"{ROUTINE} 缺时区：至少给 timezone（IANA 名，如 Asia/Shanghai）"
            "或 tzOffset（旧格式固定偏移，如 +08:00）；参考 rules/routines.example.md"
        )
    if not isinstance(routine.get("alarmWindows"), list):
        raise Validation(f"{ROUTINE} 的 alarmWindows 应是数组")
    for i, w in enumerate(routine["alarmWindows"]):
        _check_window_keys(i, w)
        _check_window_required(i, w)
        _check_window_policy(w)
    return routine


def _restore_from_last_backup() -> str | None:
    """从程序最后写出的那份底稿恢复时刻表。成功返回要说的话，否则 None。"""
    last = WORKSPACE / "state" / BACKUP_DIR / "routines.program-last.json"
    if not last.exists():
        return None
    try:
        data = load_json(last)
    except (Validation, ValueError, TypeError, OSError):
        return None
    if not isinstance(data, dict) or any(k not in data for k in _ROUTINE_KEYS):
        return None
    if not data.get("timezone") and not data.get("tzOffset"):
        return None

    bdir = WORKSPACE / "state" / BACKUP_DIR
    bad = None
    try:
        bdir.mkdir(parents=True, exist_ok=True)
        if ROUTINE.exists():
            stamp = rtc_clock.now().astimezone().strftime("%Y%m%d-%H%M%S")
            bad = bdir / f"routines.corrupt-{stamp}.json"
            shutil.copyfile(ROUTINE, bad)
    except OSError:
        bad = None

    try:
        atomic_write(ROUTINE, data, expected_rev=None, expected_digest=None)
    except (OSError, Validation, ValueError):
        return None
    audit.record(
        "restore-backup",
        "routines.json",
        actor=audit.ACTOR_PROGRAM,
        source="self-heal",
        new={"windows": len(data.get("alarmWindows") or [])},
        reason="时刻表损坏，从程序底稿恢复",
    )

    windows = len(data.get("alarmWindows") or [])
    msg = f"⚠️ {ROUTINE.name} 被写坏了，已从程序底稿自动恢复（{windows} 个窗口），提醒继续正常"
    if bad:
        msg += f"；坏件留在 {bad}"
    return msg


def take_notices() -> list[str]:
    """取走待播报的提示（自愈、手改等），只播一次。"""
    got = list(NOTICES)
    NOTICES.clear()
    return got


def _load_alarm_slot(slot: str, path: Path) -> Any:
    """读运行账本槽位；错误口径与 load_json 一致（坏文件给可读 Validation）。"""
    try:
        return state_db.read_alarm_state(WORKSPACE, slot)
    except json.JSONDecodeError as e:
        raise Validation(
            f"{path} 不是合法 JSON（第 {e.lineno} 行第 {e.colno} 列：{e.msg}）；"
            f"该文件未被改动，请从备份恢复或核对是否有手改"
        ) from None
    except UnicodeDecodeError as e:
        raise Validation(f"{path} 不是 UTF-8 编码（{e.reason}）；该文件未被改动") from None


def load_state() -> dict[str, Any] | None:
    with profile.phase(profile.PHASE_LOAD):
        if not _state_exists("current"):
            return None
        state = _load_alarm_slot("current", STATE)
        if not isinstance(state, dict):
            raise Validation(
                f"{STATE} 顶层应是对象（{{…}}），实际是 {type(state).__name__}；"
                f"该文件未被改动，请从 state 备份恢复"
            )
        if not isinstance(state.get("windows") or [], list):
            raise Validation(f"{STATE} 的 windows 应是数组；该文件未被改动")
        return state


def _state_exists(slot: str) -> bool:
    return state_db.alarm_state_exists(WORKSPACE, slot)


# ---------------------------------------------------------------- 心跳与自检

HEARTBEAT_STALE_MIN = 60


def hb_path() -> Path:
    return WORKSPACE / "state" / "heartbeat.json"


def touch_heartbeat(now: datetime, *, ok: bool = False) -> None:
    """写心跳。attemptAt 每次进入 due 都写；lastOkAt 只在判定完整走完后写。

    - ``attemptAt``：进程被调用过的证据（进入 due 即记，失败也留痕）。
    - ``lastOkAt``：判定完整走完（含正确判定为静默）的证据；失败路径不推进。
    - ``at``：lastOkAt 的镜像，兼容旧部署的 self_check / 读 ``at`` 的外部脚本。

    这样区分了「调过但没判完」（状态文件损坏时进程已失败退出，心跳却曾
    被刷成新鲜）和「判完了」两件事——前者不再冒充健康。写心跳失败只报
    stderr，绝不影响提醒本身。
    """
    p = hb_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with _exclusive_file_lock(p):
            prev: dict[str, Any] = {}
            if p.exists():
                try:
                    loaded = load_json(p)
                    if isinstance(loaded, dict):
                        prev = loaded
                except (Validation, ValueError, OSError, TypeError):
                    prev = {}
            attempt = now.isoformat()
            last_ok = attempt if ok else (prev.get("lastOkAt") or prev.get("at"))
            fd, tmp_name = tempfile.mkstemp(dir=str(p.parent), prefix=".heartbeat.", suffix=".tmp")
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(
                        json.dumps(
                            {"attemptAt": attempt, "lastOkAt": last_ok, "at": last_ok}, ensure_ascii=False
                        )
                    )
                    fh.flush()
                    os.fsync(fh.fileno())
                _wait_out_sharing(lambda: os.replace(tmp, p))
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
    except (OSError, Conflict) as e:
        print(f"heartbeat: 写入失败 {e}", file=sys.stderr)


def _read_heartbeat_data() -> dict[str, Any] | None:
    """读取心跳 JSON；Windows 原子替换瞬间可能触发短暂共享冲突，短重试避免误判停摆。"""
    p = hb_path()
    if not p.exists():
        return None
    for _ in range(5):
        try:
            data = load_json(p)
            return data if isinstance(data, dict) else None
        except PermissionError:
            _time.sleep(0.01)
        except (Validation, ValueError, KeyError, TypeError, OSError, AttributeError):
            return None
    return None


def read_heartbeat() -> datetime | None:
    """最后一次「判定完整走完」的时间（lastOkAt）；兼容旧格式的 ``at``。"""
    data = _read_heartbeat_data()
    if data is None:
        return None
    try:
        iso = data.get("lastOkAt") or data.get("at")
        return datetime.fromisoformat(iso) if iso else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def read_heartbeat_attempt() -> datetime | None:
    """最后一次「进入 due」的时间（attemptAt）；区分「没调过」与「调了没判完」。

    旧格式只有 ``at``：它记的是上次 due 运行时刻，停摆恢复把它当「被调过」
    的证据回退读取；新格式一律以 ``attemptAt`` 为准。
    """
    data = _read_heartbeat_data()
    if data is None:
        return None
    try:
        iso = data.get("attemptAt") or data.get("at")
        return datetime.fromisoformat(iso) if iso else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


CLOCK_FAILURES_NAME = "clock-failures.json"


def clock_failures_path() -> Path:
    """时钟故障证据文件；只供恢复判定区分「NTP 不可用」与「宿主停摆」。"""
    return WORKSPACE / "state" / CLOCK_FAILURES_NAME


def _read_clock_failures() -> dict[str, Any]:
    p = clock_failures_path()
    if not p.exists():
        return {}
    try:
        data = load_json(p)
    except (Validation, ValueError, OSError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_clock_failures(data: dict[str, Any]) -> None:
    p = clock_failures_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with _exclusive_file_lock(p):
            fd, tmp_name = tempfile.mkstemp(dir=str(p.parent), prefix=f".{p.stem}.", suffix=".tmp")
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                _wait_out_sharing(lambda: os.replace(tmp, p))
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
    except (OSError, Conflict) as e:
        print(f"clock-failures: 写入失败 {e}", file=sys.stderr)


def record_clock_failure() -> None:
    """记下一次 due 因外部 NTP 不可用（ClockUnavailable）而退 3 的证据。

    绝不使用本机墙钟：不写时间戳、不碰账本 / 心跳 / 审计。只递增失败计数并
    附上最后一次可信的 ``heartbeat.attemptAt``，供下一个成功取时的 tick 识别
    「心跳陈旧是时钟不可用导致的，不是宿主停摆」。写不进去只报 stderr，
    不能反过来掩盖 due 的退出码 3。
    """
    data = _read_clock_failures()
    try:
        count = int(data.get("count") or 0) + 1
    except (TypeError, ValueError):
        count = 1
    failures = data.get("failures")
    events: list[Any] = list(failures) if isinstance(failures, list) else []
    hb_attempt = read_heartbeat_attempt()
    hb_ok = read_heartbeat()
    events.append(
        {
            "seq": count,
            "lastHeartbeatAttemptAt": hb_attempt.isoformat() if hb_attempt else None,
            "lastHeartbeatOkAt": hb_ok.isoformat() if hb_ok else None,
        }
    )
    data.update(
        {
            "pending": True,
            "count": count,
            "failures": events[-20:],
        }
    )
    data.pop("resolvedAt", None)
    _write_clock_failures(data)


def clock_failure_pending() -> bool:
    """上一 tick 是否留下了尚未被成功取时 tick 消化的时钟故障证据。"""
    return _read_clock_failures().get("pending") is True


def clear_clock_failure(now: datetime) -> None:
    """时钟已恢复且 due 判定走完：保留证据、清除待处理标记。

    ``resolvedAt`` 用本次已校准的可信 ``now``，不是本机墙钟。
    """
    data = _read_clock_failures()
    if not data:
        return
    data["pending"] = False
    data["resolvedAt"] = now.isoformat()
    _write_clock_failures(data)


def self_check(
    state: dict[str, Any],
    now: datetime,
    first_run: bool = False,
    heartbeat: tuple[datetime | None, datetime | None] | None = None,
    *,
    skip_zero_fire: bool = False,
) -> list[str]:
    """只报告「任务在跑但可能没送达」的信号，正常时不输出任何东西。

    `heartbeat` 用于在 due 内部调用时传入「本次刷新之前」的心跳——否则
    due 刚写下的 attemptAt 会让「从没成功判定」这条检查永远看不到问题。
    `skip_zero_fire` 只用于预排账本激活轮：那一轮不对外投递，也不该夹带
    昨天的零触发告知，但心跳/自检告警仍要照常检查。
    """
    probs: list[str] = []
    if heartbeat is None:
        hb, hb_attempt = read_heartbeat(), read_heartbeat_attempt()
    else:
        hb, hb_attempt = heartbeat

    if hb is None:
        # attempt 新鲜 = due 正在判定中（它会在出口补写 lastOkAt）或持续被调用，
        # 此时不报——pause 期 due 每 tick 都在跑、只是判为静默，属健康。
        # 若 due 因状态损坏失败退出，lastOkAt 永远不写，attemptAt 会随时间变旧，
        # 次日这里就会告警——这正是要抓的场景。
        # attempt 也是空 = 全新部署的第一次运行：还没机会成功，不报噪音。
        if hb_attempt is not None:
            attempt_fresh = 0 <= (now - hb_attempt).total_seconds() / 60 <= HEARTBEAT_STALE_MIN
            if not first_run and not attempt_fresh:
                probs.append("⚠️ 没有成功判定心跳：rtc-due 可能从未完整跑完一次判定")
    else:
        gap_min = (now - hb).total_seconds() / 60
        if gap_min > HEARTBEAT_STALE_MIN:
            attempt_fresh = (
                hb_attempt is not None and 0 <= (now - hb_attempt).total_seconds() / 60 <= HEARTBEAT_STALE_MIN
            )
            if attempt_fresh:
                # lastOkAt 陈旧但 attemptAt 新鲜：due 一直在被唤起，却每次都没跑完
                # 判定（状态读取阶段就失败退出）。和「网关整体没被调过」是两种故障，
                # 文案分开，排查方向不同：前者查 state/ 损坏与崩溃，后者查宿主调度。
                probs.append(
                    "⚠️ 调度器反复被调用却一直没跑完判定：每次可能都在读状态阶段失败退出，"
                    "排查 state/ 损坏与错误日志——进过 due 不等于判定成功"
                )
            else:
                probs.append(
                    f"⚠️ 调度器最近一次成功判定在 {gap_min / 60:.1f} 小时前，这段时间里的窗口可能没响"
                )

    yesterday = (now.date() - timedelta(days=1)).isoformat()
    # 整窗一次都没响（零触发）是一个独立的终态（#180）：它说明那段时间设备多半在
    # 休眠，不是「响了没人理」。用户的动作完全不同——前者只需知道一声、不影响今天，
    # 后者才需要补确认。所以这里只告知一句，不和 missed（响过没确认）混为一谈。
    zero_fire: list[str] = []
    if not skip_zero_fire:
        for h in state.get("history", []):
            if h.get("date") != yesterday:
                continue
            st = str(h.get("state") or "")
            fires = int(h.get("fires", 0) or 0)
            # 旧账本没有 never_fired：那时零触发被记成 missed + fires==0，按同义兼容。
            if st == "never_fired" or (st == "missed" and fires == 0):
                zero_fire.append(str(h.get("label") or h.get("id") or "?"))
    if zero_fire:
        shown = "」「".join(zero_fire[:3])
        more = "" if len(zero_fire) <= 3 else f"，等 {len(zero_fire)} 个"
        probs.append(f"⚠️ 昨天「{shown}」那段时间没有响过（可能设备休眠），已记录，不影响今天{more}")
    return probs


def alerts_path() -> Path:
    return WORKSPACE / "state" / "guard.json"


def emit_alert_once(key: str, line: str, now: datetime) -> bool:
    """同一问题同一天只投递一次。

    due 每 5 分钟跑一趟：同一个毛病反复刷屏，用户会把它当噪音关掉，
    然后真的坏掉那次也看不见了。guard.json 写失败时按「不投递」处理——
    宁可少一条告警，也不在坏盘上反复尝试。

    整个「读 → 判重 → 写」持同一把锁：只锁写的话，并发的两个 tick 会同时读到
    旧名单，各投一遍，或互相抹掉对方刚记的那条。等锁超时同样按「不投递」处理。
    """
    p = alerts_path()
    today = now.date().isoformat()
    fp = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    try:
        with _exclusive_file_lock(p):
            keys: list[str] = []
            try:
                if p.exists():
                    data = load_json(p)
                    if (
                        isinstance(data, dict)
                        and data.get("date") == today
                        and isinstance(data.get("keys"), list)
                    ):
                        keys = [str(k) for k in data["keys"]]
            except (Validation, ValueError, TypeError, OSError):
                keys = []
            if fp in keys:
                return False
            fd, tmp_name = tempfile.mkstemp(dir=str(p.parent), prefix=f".{p.stem}.", suffix=".tmp")
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps({"date": today, "keys": (keys + [fp])[-200:]}, ensure_ascii=False))
                    fh.flush()
                    os.fsync(fh.fileno())
                _wait_out_sharing(lambda: os.replace(tmp, p))
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
    except (OSError, Conflict):
        return False
    print(line)
    return True


# ---------------------------------------------------------------- 意图旁路（#83）

# 账本终态：落到这些状态的窗口不会再响，对应意图视为已落地。
INTENT_FINAL_STATES = frozenset({"acked", "delivered", "cancelled", "missed", "never_fired", "skipped"})

# 意图种类：``cancel`` = 用户要求取消；``ack`` = 用户回复「知道了」要求确认完成。
INTENT_KINDS = ("cancel", "ack")


def intents_path() -> Path:
    return WORKSPACE / "state" / "intents.json"


def _read_intents_raw() -> dict[str, list[dict[str, Any]]]:
    """读意图旁路（统一库；兼容旧文件外部改动）；坏数据按空处理，绝不抛栈。"""
    data = state_db.read_intents(WORKSPACE)
    if isinstance(data, dict) and isinstance(data.get("intents"), list):
        return {"intents": [i for i in data["intents"] if isinstance(i, dict)]}
    return {"intents": []}


def load_intents(today: str, kinds: tuple[str, ...] = INTENT_KINDS) -> list[dict[str, Any]]:
    """读今天仍有效的指定种类意图；跨日条目按 TTL 丢弃（意图当天有效，不永久压制窗口）。"""
    out: list[dict[str, Any]] = []
    for item in _read_intents_raw()["intents"]:
        if str(item.get("date")) != today:
            continue
        kind = str(item.get("kind", "cancel"))
        if kind not in kinds:
            continue
        window = item.get("window")
        if not isinstance(window, str) or not window.strip():
            continue
        out.append(dict(item, window=window.strip(), kind=kind))
    return out


@contextlib.contextmanager
def _intents_serial_lock() -> Iterator[None]:
    """意图文件读-改-写专用串行锁。

    `atomic_write` 只锁「写」这一小段；如果读发生在锁外，两个 cancel 会同时读到
    旧文件、各自追加一条、后写的覆盖先写的。这里用独立 sidecar 把整个
    「读 → 合并 → 写」包起来，避免拿 `intents.json.lock` 再嵌套造成自锁。
    """
    with _exclusive_file_lock(WORKSPACE / "state" / "intents.serial"):
        yield


def _register_intent(kind: str, window: str, day_iso: str, now: datetime) -> None:
    """把一条用户意图落账，账本 / 时刻表后续成败都不抹掉。

    幂等键 = ``(window, date, kind)``：同日同种类重复请求只留一条；跨日同窗口
    另记一条。跨日旧条目留在文件里只作痕迹，读取侧按当天 TTL 过滤，不参与核对。
    写失败只报 stderr，不阻断原命令本身（与心跳同一口径）。
    """
    try:
        with _intents_serial_lock():
            entries = [dict(item) for item in _read_intents_raw()["intents"]]
            if not any(
                str(i.get("window")) == window
                and str(i.get("date")) == day_iso
                and str(i.get("kind", "cancel")) == kind
                for i in entries
            ):
                entries.append(
                    {"window": window, "date": day_iso, "kind": kind, "requestedAt": now.isoformat()}
                )
            atomic_write(intents_path(), {"date": day_iso, "intents": entries}, expected_rev=None)
    except (OSError, Conflict) as e:
        print(f"intent: {kind} 意图登记失败 {e}", file=sys.stderr)


def register_cancel_intent(window: str, day_iso: str, now: datetime) -> None:
    """cancel 第一件事：先把「用户要求取消」落账（#83）。"""
    _register_intent("cancel", window, day_iso, now)


def register_ack_intent(window: str, day_iso: str, now: datetime) -> None:
    """ack 命中候选窗口后先落一条「用户已确认」意图；写盘失败则留痕待核对（#83）。"""
    _register_intent("ack", window, day_iso, now)


def _clear_intent(kind: str, window: str, day_iso: str) -> None:
    """账本真正落地对应操作后删掉意图；文件缺失 / 损坏都按无事处理。"""
    try:
        with _intents_serial_lock():
            raw = _read_intents_raw()
            if not raw["intents"]:
                return
            entries = [
                dict(item)
                for item in raw["intents"]
                if not (
                    str(item.get("window")) == window
                    and str(item.get("date")) == day_iso
                    and str(item.get("kind", "cancel")) == kind
                )
            ]
            if len(entries) == len(raw["intents"]):
                return
            atomic_write(intents_path(), {"date": day_iso, "intents": entries}, expected_rev=None)
    except (OSError, Conflict) as e:
        print(f"intent: 意图清理失败 {e}", file=sys.stderr)


def clear_cancel_intent(window: str, day_iso: str) -> None:
    """账本落地取消后删掉对应取消意图。"""
    _clear_intent("cancel", window, day_iso)


def clear_ack_intent(window: str, day_iso: str) -> None:
    """账本落地确认（含 snooze 成功平移）后删掉对应确认意图。"""
    _clear_intent("ack", window, day_iso)


def pending_intents(
    state: dict[str, Any] | None, today: str, kinds: tuple[str, ...] = INTENT_KINDS
) -> list[dict[str, Any]]:
    """未落地的意图：意图是今天的，但账本对应窗口还在进行态（或压根没进账本）。

    窗口不在账本里也算未落地——命令当时就没写进去（#83 现场：坏 shim 退出 127，
    账本全程 pending/missed）。终态窗口不再响，对应意图不再列入。
    """
    ledger = {w.get("id"): w for w in (state or {}).get("windows", [])}
    pending: list[dict[str, Any]] = []
    for item in load_intents(today, kinds):
        w = ledger.get(item["window"])
        if w is None or w.get("state") not in INTENT_FINAL_STATES:
            pending.append(item)
    return pending


# ---------------------------------------------------------------- 日程快照


def schedule_snapshot(
    routine: dict[str, Any],
    kind: str,
    windows: list[dict[str, Any]],
    day_iso: str,
    generated_at: str,
    results: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """当天完整计划的快照。写一次，留永久——回答「那天到底是什么安排」。

    窗口的 start/end 用生成时的实际值（含日期），有效期从时刻表定义取回。

    `results` 是「实际怎么了」：窗口 id → {state, fires, ackedAt, missedReason}。
    plan 时还没有结果（空），rollover 归档时回填。
    两者合起来才回答得了「那天发生了什么」——只记计划，推迟/取消/未完成就永远查不出来。
    """
    defs = {w["id"]: w for w in routine.get("alarmWindows", [])}
    calls = []
    for r in routine.get("rollcalls") or []:
        act = (r.get("kindByDateType") or {}).get(kind)
        if not act or act == "none":
            continue
        calls.append({"hour": r["hour"], "minute": r.get("minute", 0), "kind": act})
    dow = (date.fromisoformat(day_iso).weekday() + 1) % 7
    chores = [
        {"label": c.get("label"), "attachToRollcallHour": c.get("attachToRollcallHour")}
        for c in (routine.get("weeklyChores") or [])
        if int(c.get("dayOfWeek", -1)) == dow
    ]
    return {
        "date": day_iso,
        "planKind": kind,
        "timezone": zone_label(routine),
        "generatedAt": generated_at,
        "results": results or {},
        "windows": [
            {
                "id": w["id"],
                "label": w["label"],
                "type": w.get("type"),
                "review": bool(w.get("review")),
                "start": w["start"],
                "end": w["end"],
                "intervalMin": w["intervalMin"],
                "expectFires": w["expectFires"],
                "oneOff": bool(w.get("oneOff")),
                "dueDate": w.get("dueDate"),
                "ackHint": w.get("ackHint"),
                "format": w.get("format"),
                "validFrom": defs.get(w["id"], {}).get("validFrom"),
                "validUntil": defs.get(w["id"], {}).get("validUntil"),
            }
            for w in windows
        ],
        "rollcalls": calls,
        "weeklyChores": chores,
    }


def fill_snapshot_results(day_iso: str, results: dict[str, Any]) -> bool:
    """把「实际结果」回填进某天的快照。返回是否写入成功。

    快照是永久存档：plan 时写计划、rollover 时补结果。
    回填失败不阻断主链路——快照补不回来，下次还能再试。
    """
    if not state_db.schedule_snapshot_exists(WORKSPACE, day_iso):
        return False
    try:
        snap = state_db.read_schedule_snapshot(WORKSPACE, day_iso)
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    if not isinstance(snap, dict):
        return False
    existing = snap.get("results") or {}
    merged = dict(existing)
    merged.update(results or {})
    if merged == existing:
        return True
    snap["results"] = merged
    try:
        write_schedule_snapshot(snap)
    except OSError:
        return False
    return True


def existing_snapshot_results(day_iso: str) -> dict[str, Any]:
    """读回当天快照已有的 results：重建剩余计划时不抹掉无关的执行结果。"""
    if not state_db.schedule_snapshot_exists(WORKSPACE, day_iso):
        return {}
    try:
        snap = state_db.read_schedule_snapshot(WORKSPACE, day_iso)
    except (OSError, ValueError, TypeError, UnicodeDecodeError):
        return {}
    if not isinstance(snap, dict):
        return {}
    results = snap.get("results")
    return results if isinstance(results, dict) else {}


def write_schedule_snapshot(snap: dict[str, Any]) -> Path:
    """写一份每日快照（rtc.db 为真相，state/schedule/*.json 同步兼容镜像）。永久保留。"""
    return state_db.write_schedule_snapshot(WORKSPACE, snap)


# ---------------------------------------------------------------- 计划生成


def plan_kind(d: date, routine: dict[str, Any]) -> str:
    date_types = routine.get("dateTypes", {})
    overrides = date_types.get("holidayOverrides", [])
    iso = d.isoformat()
    for o in overrides:
        if o.get("date") == iso:
            return cast(str, o["type"])
    # 内置中国法定节假日表（含调休补班）：用户显式覆盖优先，可用 chinaHolidays=false 关闭。
    if date_types.get("chinaHolidays", True):
        hit = holidays.china_override(d)
        if hit is not None:
            return hit[0]
    # 契约里 0=周日，Python 里 weekday() 0=周一，必须换算
    dow = (d.weekday() + 1) % 7
    if dow in date_types["workday"]:
        return "workday"
    if dow in date_types["weekend"]:
        return "weekend"
    return "holiday"


def expect_fires(start: time, end: time, interval: int) -> int:
    minutes = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
    if minutes < 0:
        raise Validation("窗口跨午夜，当前版本不支持")
    if interval <= 0:
        # 零/负间隔是配置错误，不是运行时意外：除零会把整份 plan 炸掉，
        # 连带旁边健康窗口一起不响。抛 Validation 让单窗口边界降级为
        # 「跳过该窗口 + 告警」，与 #75 的降级口径一致。
        raise Validation(f"intervalMin 必须是正整数，当前是 {interval}")
    return minutes // interval + 1


def in_valid_range(w: dict[str, Any], day_iso: str) -> bool:
    """窗口是否在有效期内（闭区间）。任一端省略 = 无限期。"""
    vf = w.get("validFrom")
    vu = w.get("validUntil")
    if vf and day_iso < vf:
        return False
    return not (vu and day_iso > vu)


def month_rule_allows(w: dict[str, Any], d: date) -> bool:
    """「每月固定日」是否允许这一天（issue #185）。

    省略 byMonthDay / 空数组 = 不限制，一律允许——旧配置走的还是这条，
    行为与引入该字段前逐字节一致。不在名单里的一个月日只是「今天不生成」，
    属于合法空日，不是配置错误。
    """
    days = w.get("byMonthDay") or []
    return not days or d.day in [int(x) for x in days]


def day_disabled(routine: dict[str, Any], kind: str) -> bool:
    """该日期类型被契约显式禁用（weekendAlarms / holidayAlarms = false）。

    禁用日 = 合法空日：静默，不报配置错误。
    """
    return (kind == "weekend" and routine.get("weekendAlarms") is False) or (
        kind == "holiday" and routine.get("holidayAlarms") is False
    )


def window_type(defn: dict[str, Any]) -> str:
    """四类日程的身份：预约 = 一次性 + 倒计时；倒计时不是独立类型，是 fixed 的一种活法。

    `cancelled` 不是第四种类型，是覆盖在任意类型之上的粘性状态（见 issue #9 §10.2）。
    """
    if defn.get("oneOff"):
        return "appointment" if defn.get("dueDate") else "oneoff"
    return "fixed"


def countdown_review_day(defn: dict[str, Any]) -> str | None:
    """倒计时（fixed + dueDate）的复盘日 = 截止日次日。

    截止日之后再无提醒（复盘日只响一次，响完永停）。显式给了 `validUntil` 且
    正好等于截止日的老配置保持旧行为——它们本来就不该多活一天。
    """
    due = defn.get("dueDate")
    if not due or defn.get("oneOff") or defn.get("canceled"):
        return None
    review = (date.fromisoformat(due) + timedelta(days=1)).isoformat()
    vu = defn.get("validUntil")
    if vu and vu < review:
        return None
    return review


def _window_bounds(w: dict[str, Any]) -> tuple[time, time]:
    """解析并校验单窗口的 start/end；格式或取值错统一转成 Validation。

    降级与严格两条路径都必须先过这里：裸 `int(x)` 抛的是 ValueError，
    既绕过了 errors 通道，也让 `schedule` 这类只读视图直接抛栈（issue #82）。
    """
    try:
        sh, sm = (int(x) for x in str(w["start"]).split(":"))
        eh, em = (int(x) for x in str(w["end"]).split(":"))
        return time(sh, sm), time(eh, em)
    except (KeyError, ValueError, TypeError) as e:
        raise Validation(f"start/end 格式不对（{e}）") from e


def one_off_effective_end(w: dict[str, Any], end: datetime) -> datetime:
    """一次性窗口的**生效**结束点 = `end + ONCE_GRACE_SEC`；其它窗口原样返回 `end`。

    三处判定必须共用这一份口径（issue #173）：`build_windows` 的过期判定、
    `due` 的「过期转 missed」、`due` 的命中收集。任何一处漏用都会让窄窗口
    「先被判 missed / skipped，再也没机会命中」，或不宽限的窗口被这条宽限
    顺手救回。

    宽限只加在结束点、不加在起点：一次性提醒的起点之前不该提前响。
    """
    if not w.get("oneOff"):
        return end
    return end + timedelta(seconds=ONCE_GRACE_SEC)


def _checklist_repeats(w: dict[str, Any]) -> bool:
    """清单窗口是否按窗口节奏重复响（#147）。

    旧行为是「带清单就一天只响一次」，很多已部署配置靠这个语义。新配置可以显式
    写 ``checklistRepeat: true`` 改成「按 start/end/interval 重复，直到勾完」，
    未写时保持旧语义，不能因为升级把老清单窗口改成一天响十几次。
    """
    return bool((w.get("checklist") or []) and w.get("checklistRepeat"))


def _check_window_arithmetic(w: dict[str, Any]) -> None:
    """单窗口的数值校验：只拦「算错」这类，避免一条坏配置拖垮整天。"""
    if w.get("oneOff") or w.get("dueDate") or ((w.get("checklist") or []) and not _checklist_repeats(w)):
        return
    start, end = _window_bounds(w)
    try:
        interval = int(w["intervalMin"])
    except (KeyError, ValueError, TypeError) as e:
        raise Validation(f"intervalMin 格式不对（{e}）") from e
    if interval <= 0:
        raise Validation(f"intervalMin 必须是正整数，当前是 {interval}")
    if w.get("repeatGroup"):
        # 组提醒：次数是显式预算（--repeat N），不按 start/end 跨度反推；
        # 这里只校验 N 次 × 间隔 M 分钟排得进窗口跨度。
        try:
            fires = int(w["expectFires"])
        except (KeyError, ValueError, TypeError) as e:
            raise Validation(f"expectFires 格式不对（{e}）") from e
        if fires < 1:
            raise Validation("repeatGroup 窗口 expectFires 必须是 ≥1 的整数")
        span = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
        if (fires - 1) * interval > span:
            raise Validation(
                f"repeatGroup 窗口 {fires} 次 × 间隔 {interval} 分钟排不进 {span} 分钟的窗口跨度"
            )
        return
    exp = expect_fires(start, end, interval)
    if w.get("expectFires") and int(w["expectFires"]) != exp:
        raise Validation(f"expectFires={w['expectFires']} 与算术值 {exp} 不符")


def occurrence_id(w: dict[str, Any], day_iso: str) -> str:
    """这一次提醒的稳定身份（ocid），日历导出拿它当 UID。

    两类窗口身份不同：

    - `oneOff`：整个模板只活一次，身份跟着模板走（`id@rtc`）。改日期是「同一条
      提醒换了时间」，日历里该是一次更新，而不是旧的消失、新的凭空出现。
    - 其余（周期 / 倒计时 / 清单）：每天都算一次独立事件，身份带日期
      （`id@YYYY-MM-DD`），否则日历会把昨天和今天当成同一条的后一次修订。

    身份只在 plan 生成时定一次，之后靠 `carry_forward` 带过去——推迟、改时刻都不换身份。
    """
    if w.get("oneOff"):
        return f"{w['id']}@rtc"
    return f"{w['id']}@{day_iso}"


def build_windows(
    routine: dict[str, Any],
    d: date,
    kind: str,
    now: datetime,
    strict: bool = True,
    errors: list[str] | None = None,
) -> list[dict[str, Any]]:
    """按时刻表生成某天的窗口。

    `errors` 传给「必须继续跑」的调用方（plan）：单个窗口的数值错误降级为
    「跳过该窗口 + 记一条告警」，而不是让整份计划校验失败——一条写错的
    提醒不该把一整天的账本都清空（issue #75）。其他调用方不传，保持 fail fast：
    抛的也是 Validation（不是裸 ValueError），所以只读视图只会「报错」不会抛栈。
    """
    tz = resolve_tz(routine)
    day_iso = d.isoformat()
    # 第一步：按有效期筛选。全部落空 = 这段时间本来就没有该响的东西（合法空日）
    # 永久停用的窗口：任何日期都不生成（「以后别提醒我了」/「这件事完成了」）
    enabled = [w for w in routine["alarmWindows"] if not w.get("disabled")]
    ranged = [w for w in enabled if in_valid_range(w, day_iso)]
    # 倒计时活到「截止日 + 1（复盘日）」为止：再往后就是已经收尾的过去，永不重生
    ranged = [
        w
        for w in ranged
        if not (
            w.get("dueDate")
            and not w.get("oneOff")
            and str(w["dueDate"]) < day_iso
            and countdown_review_day(w) != day_iso
        )
    ]

    # 显式跳过的日期（推迟产生的）——这一天不响
    skipped = [w for w in ranged if day_iso in (w.get("skipDates") or [])]
    dated = [w for w in ranged if day_iso not in (w.get("skipDates") or [])]
    # 每月固定日（byMonthDay）：今天不在名单里就不生成这个窗口。
    # 与有效期同一套降级口径——「今天本来就不该响」是合法空日，不抛错、不告警。
    # 只有「所有窗口都被月规则挡掉」才是合法空日；只要还有窗口过了月规则、
    # 只是被 dateTypes 排除，仍按既有的「今天没有任何窗口」报配置问题，别让
    # 一条月规则把另一条窗口的 dateTypes 写错静默盖住。
    on_month = [w for w in dated if month_rule_allows(w, d)]
    month_filtered = bool(dated) and not on_month
    out = []
    for w in on_month:
        allowed = w.get("dateTypes") or []
        if allowed and kind not in allowed:
            continue
        # 单窗口边界：解析/算术失败只跳它自己；调用方没给 errors 就 fail fast
        # （预演要「你必须修」，不能被静默跳过糊过去）。
        try:
            t_start, t_end = _window_bounds(w)
            try:
                interval = int(w["intervalMin"])
            except (KeyError, ValueError, TypeError) as e:
                raise Validation(f"intervalMin 格式不对（{e}）") from e
            _check_window_arithmetic(w)
        except Validation as e:
            if errors is None:
                raise
            errors.append(f"{w.get('id', '?')}：{e}")
            continue
        start = datetime.combine(d, t_start, tzinfo=tz)
        end = datetime.combine(d, t_end, tzinfo=tz)
        one_off = bool(w.get("oneOff"))
        due = w.get("dueDate")
        items_def = w.get("checklist") or []
        review_day = countdown_review_day(w)
        is_review = bool(review_day) and day_iso == review_day
        label = w.get("label") or w["id"]
        if is_review:
            label = f"{label}（复盘）"
        if w.get("repeatGroup"):
            # 组提醒：响铃次数是显式预算（--repeat N），不按 start/end 跨度反推。
            exp = int(w["expectFires"])
        elif due or is_review:
            # 倒计时 / 复盘：每天只提醒一次。
            # 倒计时的剩余天数由代码算，不该每 5 分钟响。
            exp = 1
        elif items_def and not _checklist_repeats(w):
            # 旧清单窗口：逐项打勾，一天只提醒一次（兼容既有配置）。
            exp = 1
        elif one_off:
            # 一次性提醒只响一次，不做算术校验（end 可比 start 晚，用于容忍错过 start 那一分钟）
            exp = 1
        else:
            exp = expect_fires(t_start, t_end, interval)
            if w.get("expectFires") and int(w["expectFires"]) != exp:
                raise Validation(f"窗口 {w['id']} 的 expectFires={w['expectFires']} 与算术值 {exp} 不符")
        expired = now > one_off_effective_end(w, end)
        entry: dict[str, Any] = {
            "id": w["id"],
            "ocid": occurrence_id(w, day_iso),
            "seq": int(w.get("seq") or 0) if one_off else 0,
            "label": label,
            "type": window_type(w),
            "review": is_review,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "intervalMin": interval,
            "expectFires": exp,
            "fireCount": 0,
            "state": "skipped" if expired else "pending",
            "lastFiredAt": None,
            "ackedAt": None,
            "ackText": None,
            "missedAt": None,
            "missedReason": "late_plan" if expired else None,
            "ackHint": (w.get("ackHints") or ["知道了"])[0],
            "format": w.get("format"),
            "oneOff": one_off or is_review,
            "dueDate": due,
            "disabled": False,
            "cancelledAt": None,
            "checklist": _checklist_defs(items_def),
            "checked": [],
        }
        # 策略字段只在配置了才落状态：旧配置的账本形状与旧版逐字节一致。
        if w.get("ackPolicy"):
            entry["ackPolicy"] = w["ackPolicy"]
        if w.get("preRemind"):
            entry["preRemind"] = w["preRemind"]
            entry["preRemindFiredAt"] = None
        if w.get("ddlLadder"):
            entry["ddlLadder"] = list(w["ddlLadder"])
            entry["ladderFired"] = {}
        out.append(entry)
    if not out:
        if errors:
            # 有窗口被跳过：账本为空这件事必须由调用方告警，不能被「空日」掩盖
            return []
        if not ranged and len(enabled) < len(routine["alarmWindows"]):
            # 所有窗口都被永久停用：合法空日，静默。
            return []
        if not dated:
            # 所有窗口都不在有效期内，或都被显式跳过：合法空日，静默。
            return []
        if month_filtered:
            # 今天的月日不在 byMonthDay 名单里：合法空日，静默（不是配置错误，
            # 不能报「今天没有任何窗口」——那会让 1 号之外每天都像坏了一样）。
            return []
        if skipped:
            # 今天有窗口被显式跳过，其余的又被 dateTypes 排除 → 合法空日
            return []
        # 有窗口在有效期内，却被 dateTypes 全部排除 → 多半是 dateTypes 写错了
        if strict:
            raise Validation("今天没有任何窗口：检查 routines.json 的 dateTypes")
        return []
    return out


def expected_today_ids(
    routine: dict[str, Any], now: datetime, errors: list[str] | None = None
) -> set[str] | None:
    """今天按时刻表应该出现在账本里的窗口 id；配置整份算不出来时返回 None。

    这是「设了提醒却没响」的入口检查：时刻表有、账本没有，due 就不可能响它。

    `errors` 传进来就按「单窗口坏了只跳过它」算：坏窗口进 errors，其余窗口的
    id 照常返回。否则一条写错的窗口会让整本对账关掉（`None`），把另一个真缺失
    的提醒一起掩盖——一个已知缺陷不该藏住另一个缺陷。

    只有「整份时刻表读不懂」（配置语法/结构错）才是 `None`：那种情况下连
    「今天该有哪几个窗口」都无从谈起。
    """
    try:
        kind = plan_kind(now.date(), routine)
        if day_disabled(routine, kind):
            return set()
        skipped: list[str] = []
        ids = {w["id"] for w in build_windows(routine, now.date(), kind, now, strict=False, errors=skipped)}
        if errors is not None:
            errors.extend(skipped)
        return ids
    except (Validation, KeyError, ValueError, TypeError):
        return None


TERMINAL = {"acked", "missed", "never_fired", "skipped", "cancelled", "delivered"}


def _item_id(label: str, explicit: str | None = None) -> str:
    """清单项的稳定身份：有显式 id 就用（不合规的退回内容哈希），否则用标签哈希。

    身份必须跨日不变——顺序会变、显示序号只是给人看的（issue #9 §9）。
    """
    if explicit:
        cand = str(explicit).strip()
        if re.fullmatch(r"[a-z0-9][a-z0-9._-]*", cand):
            return cand
    norm = " ".join(str(label).split())
    return "i" + hashlib.sha1(norm.encode("utf-8")).hexdigest()[:10]


def _checklist_defs(items_def: list[Any]) -> list[dict[str, Any]]:
    """把法则里的清单定义（字符串或 {id,label}）统一成 {id,label}。"""
    out: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for raw in items_def:
        if isinstance(raw, dict):
            label = str(raw.get("label") or raw.get("id") or "").strip()
            explicit = raw.get("id")
        else:
            label = str(raw).strip()
            explicit = None
        if not label:
            continue
        iid = _item_id(label, explicit)
        if iid in seen:
            seen[iid] += 1
            iid = f"{iid}-{seen[iid]}"
        else:
            seen[iid] = 1
        out.append({"id": iid, "label": label})
    return out


def _migrate_checklist(prev: dict[str, Any], w: dict[str, Any]) -> None:
    """把旧窗口的勾选状态与「已打完」终态迁移到新窗口上。

    清单不会因为日切而重置——昨天打了 3 项，今天还剩 15 项。
    迁移按**稳定 id** 对齐：老状态里存的可能还是序号（"1"），也认得出来；
    新清单里已经没有的项，勾选随之作废并记一条 `orphaned` 事件，不静默丢。
    """
    if not w.get("checklist"):
        return
    items = w["checklist"]
    by_id = {it["id"]: it for it in items}
    old = list(prev.get("checked") or [])
    keep: list[str] = []
    orphaned: list[str] = []
    for token in old:
        token = str(token)
        resolved: str | None = None
        if token in by_id:
            resolved = token
        elif token.isdigit():
            idx = int(token) - 1
            if 0 <= idx < len(items):
                resolved = items[idx]["id"]
        else:
            for it in items:
                if it["label"] == token:
                    resolved = it["id"]
                    break
        if resolved is None:
            orphaned.append(token)
        else:
            keep.append(resolved)
    w["checked"] = sorted(set(keep))
    if orphaned and prev.get("id"):
        try:
            for token in orphaned:
                hist.log_event(
                    "orphaned",
                    prev["id"],
                    item_id=token,
                    note="清单项已不存在，勾选作废",
                )
        except (sqlite3.Error, OSError, ValueError, TypeError):
            pass
    if prev.get("state") == "acked" and len(w["checked"]) >= len(items):
        # 已经全部打完 → 保持完成状态，之后不再提醒
        w["state"] = "acked"
        w["ackedAt"] = prev.get("ackedAt")
        w["fireCount"] = int(prev.get("fireCount", 0))


def carry_forward(
    old: dict[str, Any] | None,
    fresh: list[dict[str, Any]],
    reset_ringing: bool = False,
) -> list[dict[str, Any]]:
    """只增不改：同日同 id 的终态窗口原样带回，避免重建冲掉确认。

    `ringing`（正在响）也算：它带着 fireCount 与 lastFiredAt。
    同一天重建（`plan --force`）时若把它重置成 pending，下一次 tick 会
    再响一轮，而 fireCount 是从 0 重新数——上限形同虚设。
    `rtc_once.py` 每加一条提醒都跑一次 `plan --force`，这条路径是常走的。

    `reset_ringing=True` 只给显式 `plan --force --reset-ringing` 用：明确
    接受“正在响的窗口会重新按新 expectFires 计数”，不是默认行为。
    """
    if not old:
        return fresh
    prev = {w["id"]: w for w in old.get("windows", [])}
    merged = []
    for w in fresh:
        p = prev.get(w["id"])
        if p is None:
            _migrate_checklist({}, w)
            merged.append(w)
            continue
        pstate = p.get("state")
        if pstate == "ringing" and not reset_ringing:
            merged.append(p)
            continue
        keep = bool(pstate) and pstate in TERMINAL
        if keep and w.get("dueDate") and pstate != "cancelled":
            keep = False  # 倒计时：每天重新开始，直到截止日（但被取消的不重开）
        if keep and w.get("checklist"):
            # 清单：只有全部打完才保留终态；没打完就次日继续（勾选状态带过去）
            done = set(w.get("checked") or [])
            keep = pstate == "acked" and len(done) >= len(w["checklist"])
        if keep:
            merged.append(p)
        else:
            _migrate_checklist(p, w)
            _carry_occurrence_identity(p, w)
            _carry_pre_fire_marks(p, w)
            merged.append(w)
    return merged


def _carry_occurrence_identity(old: dict[str, Any], new: dict[str, Any]) -> None:
    """同日重建时把 ocid 带过去；开始时间变了就 seq+1（日历据此认「同一条的新版本」）。"""
    if not old.get("ocid"):
        return
    new["ocid"] = old["ocid"]
    seq = int(old.get("seq") or 0)
    if new.get("start") != old.get("start"):
        seq += 1
    new["seq"] = seq


def _carry_pre_fire_marks(old: dict[str, Any], new: dict[str, Any]) -> None:
    """同日重建时把提前类投递标记带过去，避免 plan --force 后同一阶梯/预提醒再响一遍。"""
    if old.get("preRemindFiredAt"):
        new["preRemindFiredAt"] = old["preRemindFiredAt"]
    old_ladder = old.get("ladderFired")
    if isinstance(old_ladder, dict) and old_ladder:
        new["ladderFired"] = deepcopy(old_ladder)


def rollover(old: dict[str, Any] | None, today_iso: str) -> list[dict[str, Any]]:
    """日切归档：每个窗口都进历史，不只是 pending/ringing。

    只压未终结的窗口会丢掉 acked 的记录，账本会永久缺一天（原设计的一处缺口）。
    """
    hist = list((old or {}).get("history", []))
    if not old:
        return hist
    plan_date = old.get("planDate", today_iso)
    for w in old.get("windows", []):
        state = w.get("state")
        reason = w.get("missedReason")
        if state in {"pending", "ringing"}:
            fired = int(w.get("fireCount", 0) or 0) > 0
            policy = ack_policy(w)
            if policy in ("none", "optional"):
                # 不要求确认：响过就算交付；一次都没响记 skipped（隐藏、不告警）。
                state = "delivered" if fired else "skipped"
                reason = None
            else:
                # 整窗一次都没响 → never_fired（#180）；响过但没确认才是 missed。
                state = "never_fired" if not fired else "missed"
                reason = reason or "day_rollover"
        hist.append(
            {
                "date": plan_date,
                "id": w["id"],
                "label": w.get("label"),
                "expect": w.get("expectFires", 0),
                "state": state,
                "fires": w.get("fireCount", 0),
                "ackedAt": w.get("ackedAt"),
                "missedReason": reason
                if state in {"missed", "never_fired", "skipped", "cancelled"}
                else None,
            }
        )
    # 同 date+id 去重，后写覆盖先写
    dedup: dict[tuple[Any, Any], dict[str, Any]] = {}
    for h in hist:
        dedup[(h.get("date"), h.get("id"))] = h
    cutoff = (date.fromisoformat(today_iso) - timedelta(days=14)).isoformat()

    # 回填前一天的快照：把「实际怎么了」写进永久存档。
    # 快照只有计划没有结果，推迟/取消/未完成就永远查不出来。
    if plan_date and plan_date != today_iso:
        results = {
            w["id"]: {
                "state": w.get("state"),
                "fires": w.get("fireCount", 0),
                "ackedAt": w.get("ackedAt"),
                "missedReason": w.get("missedReason"),
                "label": w.get("label"),
                "expect": w.get("expectFires", 0),
            }
            for w in old.get("windows", [])
        }
        if results:
            fill_snapshot_results(plan_date, results)

    return [h for k, h in sorted(dedup.items()) if h.get("date", "") >= cutoff]


def simulate_day(routine: dict[str, Any], d: date, paused: dict[str, Any] | None = None) -> dict[str, Any]:
    """预演某一天会怎样：只读，绝不落盘。

    判定全部复用 plan 的那一套（有效期 / skipDates / disabled / dateTypes / 算术校验），
    唯一差别是把"现在"钉在那天的 00:00——这样计划里的窗口不会被判成"已过期"。
    """
    kind = plan_kind(d, routine)
    tz = resolve_tz(routine)
    day_start = datetime.combine(d, time(0, 0), tzinfo=tz)
    day_iso = d.isoformat()

    windows: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    day_off = day_disabled(routine, kind)
    if pause_covers(paused, d):
        until = (paused or {}).get("until", "?")
        skipped.append({"id": "<paused>", "reason": f"这段时间已暂停（到 {until}）"})
    elif day_off:
        skipped.append({"id": f"<{kind}>", "reason": f"{kind} 在契约里被禁用（整天空日）"})
    else:
        for w in build_windows(routine, d, kind, day_start):
            windows.append(
                {
                    "id": w["id"],
                    "label": w["label"],
                    "start": w["start"],
                    "end": w["end"],
                    "expectFires": w["expectFires"],
                    "oneOff": w["oneOff"],
                }
            )
        for w in routine["alarmWindows"]:
            if any(x["id"] == w["id"] for x in windows):
                continue
            if w.get("disabled"):
                skipped.append({"id": w["id"], "reason": "已停用（disable）"})
            elif not in_valid_range(w, day_iso):
                skipped.append({"id": w["id"], "reason": "不在有效期"})
            elif day_iso in (w.get("skipDates") or []):
                skipped.append({"id": w["id"], "reason": "这一天被推迟（postpone）"})
            elif not month_rule_allows(w, d):
                # 与「不在有效期」同一套口径：合法空日，不是配置错误
                skipped.append(
                    {
                        "id": w["id"],
                        "reason": f"不在每月固定日（not_in_month_rule，byMonthDay={w['byMonthDay']}）",
                    }
                )
            elif w.get("dateTypes") and kind not in w["dateTypes"]:
                skipped.append({"id": w["id"], "reason": f"只在这些日期类型响：{'/'.join(w['dateTypes'])}"})
    windows.sort(key=lambda x: x["start"])
    return {
        "date": day_iso,
        "kind": kind,
        "dayDisabled": day_off,
        "windows": windows,
        "skipped": skipped,
        "totalFires": sum(x["expectFires"] for x in windows),
        "totalAttempts": sum(x["expectFires"] for x in windows),
    }


def render_simulate(data: dict[str, Any]) -> list[str]:
    """预演的人读版：几号、几次、几点、重叠、跳过。"""
    d = date.fromisoformat(data["date"])
    weekday = "一二三四五六日"[d.weekday()]
    lines = [f"{data['date']}（周{weekday}）预计响 {data['totalFires']} 次"]
    if data["dayDisabled"]:
        lines.append(f"  （{data['kind']} 按契约不响：整天空日）")
        return lines
    if not data["windows"]:
        lines.append("  没有任何窗口——这一天不会响")
    for w in data["windows"]:
        kind = "一次性" if w["oneOff"] else "每天"
        lines.append(f"  {w['start'][11:16]}–{w['end'][11:16]}  {w['label']}  {w['expectFires']} 次  {kind}")
    if data["windows"]:
        starts = [w["start"][11:16] for w in data["windows"]]
        dupes = sorted({s for s in starts if starts.count(s) > 1})
        overlap = "、".join(dupes) if dupes else "无"
        lines.append(f"最早 {min(starts)}   最晚 {max(starts)}   同一时刻重叠：{overlap}")
    if data["skipped"]:
        lines.append("跳过：" + "、".join(f"{s['id']}（{s['reason']}）" for s in data["skipped"]))
    return lines


def cmd_simulate(args: argparse.Namespace) -> int:
    routine = load_routine()
    tz = resolve_tz(routine)
    now = parse_iso(args.now, tz) if args.now else now_for(routine)
    if args.date:
        try:
            d = date.fromisoformat(args.date)
        except ValueError:
            print(f"simulate: 日期看不懂：{args.date}（要 YYYY-MM-DD）", file=sys.stderr)
            return 3
    else:
        d = now.date() + timedelta(days=1)
    try:
        data = simulate_day(routine, d, load_pause())
    except Validation as e:
        print(f"simulate: {e}", file=sys.stderr)
        return 3
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    for line in render_simulate(data):
        print(line)
    return 0


def pause_path() -> Path:
    """暂停标记放在独立文件，不碰 routines.json。

    时刻表是用户作息（有印章、有审计），临时静音是另一回事；混在一起，
    印章会把「暂停」当成「有人手改了时刻表」。
    """
    return WORKSPACE / "state" / "paused.json"


def load_pause() -> dict[str, Any] | None:
    """读暂停标记。坏文件当作没暂停——宁可按原样响，不能因为标记坏了集体静默。"""
    p = pause_path()
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        date.fromisoformat(data["until"])
        return cast(dict[str, Any], data)
    except (OSError, ValueError, TypeError, KeyError) as e:
        print(f"pause: 暂停标记看不懂（{type(e).__name__}: {e}），当作没暂停", file=sys.stderr)
        return None


def _pause_range(p: dict[str, Any]) -> tuple[date, date]:
    until = date.fromisoformat(p["until"])
    start = date.fromisoformat(p.get("from") or p["until"])
    return start, until


def pause_covers(p: dict[str, Any] | None, d: date) -> bool:
    """这一天是否落在暂停期（左闭右开：until 那天已经恢复）。"""
    if not p:
        return False
    try:
        f, t = _pause_range(p)
    except (ValueError, TypeError):
        return False
    return f <= d < t


MAX_PAUSE_SUMMARY_DAYS = 366


def pause_summary(p: dict[str, Any]) -> str:
    """恢复时说清「停了几天、跳过多少条」，数字从每日快照里数。

    畸形的暂停起点/终点（如 from=0001-01-01、until=9999-12-31）只统计最近
    MAX_PAUSE_SUMMARY_DAYS 天，避免逐日读快照拖垮 plan/due。
    """
    try:
        f, t = _pause_range(p)
    except (ValueError, TypeError):
        return ""
    floor = date.min + timedelta(days=MAX_PAUSE_SUMMARY_DAYS)
    f = max(f, max(t, floor) - timedelta(days=MAX_PAUSE_SUMMARY_DAYS))
    days = (t - f).days
    skipped = 0
    d = f
    while d < t:
        try:
            snap = state_db.read_schedule_snapshot(WORKSPACE, d.isoformat())
            if isinstance(snap, dict):
                skipped += len(snap.get("windows") or [])
        except (OSError, ValueError, UnicodeDecodeError):
            pass
        d += timedelta(days=1)
    end_shown = max(t, date.min + timedelta(days=1)) - timedelta(days=1)
    return f"{f:%m-%d} ~ {end_shown:%m-%d} 暂停了 {days} 天，跳过 {skipped} 次提醒"


def cmd_pause(args: argparse.Namespace) -> int:
    routine = load_routine()
    tz = resolve_tz(routine)
    now = parse_iso(args.now, tz) if args.now else now_for(routine)
    until = None
    if args.until:
        try:
            until = date.fromisoformat(args.until)
        except ValueError:
            print(f"pause: 日期看不懂：{args.until}（要 YYYY-MM-DD）", file=sys.stderr)
            return 3
    elif args.days:
        if args.days < 1:
            print("pause: --days 至少 1 天", file=sys.stderr)
            return 3
        until = now.date() + timedelta(days=args.days)
    if until is None:
        print("pause: 要说停到哪天：--days N 或 --until YYYY-MM-DD", file=sys.stderr)
        return 3
    if until <= now.date():
        print(f"pause: {until} 已经过去了（今天 {now.date()}）", file=sys.stderr)
        return 3
    data = {"from": now.date().isoformat(), "until": until.isoformat(), "since": now.isoformat()}
    if args.reason:
        data["reason"] = args.reason
    pause_path().parent.mkdir(parents=True, exist_ok=True)
    pause_path().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"pause: 已暂停到 {until.isoformat()}（{(until - now.date()).days} 天），期间不会响")
    # 今天已经排好的窗口要立刻收掉，否则暂停之后当天还会响
    cmd_plan(argparse.Namespace(now=now.isoformat(), force=True))
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    p = load_pause()
    if not p:
        print("resume: 本来就没暂停")
        return 0
    print(pause_summary(p))
    pause_path().unlink(missing_ok=True)
    print("resume: 已恢复，下一条 plan 会把窗口排回来")
    return 0


def delivery_log() -> Path:
    return WORKSPACE / "state" / "delivery.log"


def record_delivery(window: str, target: str, result: str, error: str | None, at: datetime) -> None:
    """宿主（或包装脚本）投完一条就在日志里补一行。

    RTC 脚本只能把话交给 stdout，投递发生在退出之后——「说出去了」和「收到了」
    之间有一段脚本看不见的路。这一行就是那段路的回执：没有它，昨天的提醒到底
    发出去没有，谁都答不上来。

    新记录走统一信封（见 ``docs/logging-contract.md``）；写失败由调用方隔离
    （网关逐路 try/except，不中断后续渠道），不向上冒泡成主操作崩溃。
    """

    path = delivery_log()
    path.parent.mkdir(parents=True, exist_ok=True)
    attributes: dict[str, Any] = {"window": window, "target": target, "result": result, "error": error}
    payload = logcontract.build_record(
        component=logcontract.COMPONENT_DELIVERY,
        body=f"delivery.{result}",
        attributes=attributes,
        at=at,
    )
    # 旧顶层键投影到磁盘：既有读取路径直接取 window/result/...；域字段权威落点在
    # attributes（投影键的契约说明见 docs/logging-contract.md §4）。
    payload.update(logcontract.project_legacy(payload["component"], payload["attributes"]))
    payload["at"] = payload["timestamp"]
    with _exclusive_file_lock(path):
        state_db.append_delivery(WORKSPACE, payload, lock_path=path)


def read_delivery(day: str | None = None) -> list[dict[str, Any]]:
    """读回执；坏行跳过，不让一行坏 JSON 毁掉整天的账。"""
    rows = []
    for row in state_db.read_delivery(WORKSPACE):
        if not isinstance(row, dict):
            continue
        normalized = logcontract.normalize(row, component=logcontract.COMPONENT_DELIVERY)
        if normalized is None or "result" not in normalized:
            continue
        stamp = str(normalized.get("at") or normalized.get("timestamp") or "")
        if day and stamp[:10] != day:
            continue
        rows.append(normalized)
    return rows


def delivery_summary(day: str) -> dict[str, Any]:
    rows = read_delivery(day)
    fails = [r for r in rows if r.get("result") != "ok"]
    return {
        "date": day,
        "total": len(rows),
        "ok": len(rows) - len(fails),
        "failed": len(fails),
        "failures": [
            {
                "at": r.get("at"),
                "window": r.get("window"),
                "target": r.get("target"),
                "error": r.get("error"),
            }
            for r in fails
        ],
    }


def _minutes_since(value: Any, now: datetime) -> float | None:
    try:
        dt = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=now.tzinfo or UTC)
    return (now - dt).total_seconds() / 60


# issue #250：异常超过 30 分钟未处理 → 在 status / brief 注入块里升级为持续提醒。
ESCALATION_AFTER_MIN = 30


def escalation_notices(
    state: dict[str, Any] | None, now: datetime, *, include_heartbeat: bool = True
) -> list[str]:
    """持续未处理的异常 → 告警升级行（只读，status / brief 每轮持续提醒）。

    覆盖：今日已响未确认（``missed``）超过 30 分钟；今日整窗漏响（``never_fired``，
    旧账本 ``missed`` 且 ``fireCount == 0`` 同义兼容）超过 30 分钟；今日投递失败超过 30 分钟；
    心跳停摆超过 ``HEARTBEAT_STALE_MIN``。异常消失后下一次输出自动恢复静默。

    措辞口径（issue #384 #6）：``missed`` = 响过了但没人确认（「已响未确认」）；
    ``never_fired`` = 一次都没响（「漏响（未响过）」）。两者分开计数、分开成句。
    """
    notes: list[str] = []
    if state:
        unacked: list[dict[str, Any]] = []
        never_fired: list[dict[str, Any]] = []
        for w in state.get("windows", []) or []:
            if not isinstance(w, dict):
                continue
            st = str(w.get("state") or "")
            if st not in {"missed", "never_fired"}:
                continue
            stamp = w.get("missedAt") or w.get("end")
            if str(stamp or "")[:10] != now.date().isoformat():
                continue
            age = _minutes_since(stamp, now)
            if age is None or age < ESCALATION_AFTER_MIN:
                continue
            if st == "never_fired" or int(w.get("fireCount", 0) or 0) == 0:
                never_fired.append(w)
            else:
                unacked.append(w)

        def _escalation_shown(items: list[dict[str, Any]]) -> str:
            shown = "、".join(
                f"{w.get('label') or w.get('id')}（{str(w.get('start') or '')[11:16] or '?'}）"
                for w in items[:5]
            )
            return shown if len(items) <= 5 else f"{shown}，等 {len(items)} 条"

        if unacked:
            notes.append(
                f"🔔 告警升级：今日 {len(unacked)} 条提醒已响未确认超过 {ESCALATION_AFTER_MIN} 分钟："
                f"{_escalation_shown(unacked)}；回复确认可止损"
            )
        if never_fired:
            notes.append(
                f"🔔 告警升级：今日 {len(never_fired)} 条提醒漏响（未响过）超过 {ESCALATION_AFTER_MIN} 分钟："
                f"{_escalation_shown(never_fired)}；请检查设备与调度是否正常"
            )

    day = now.date().isoformat()
    try:
        delivery = delivery_summary(day)
    except (OSError, UnicodeError, ValueError, Validation):
        delivery = None
    if delivery and delivery.get("failed"):
        stale_fails = []
        for f in delivery.get("failures", []):
            age = _minutes_since(f.get("at"), now)
            if age is not None and age >= ESCALATION_AFTER_MIN:
                stale_fails.append(f)
        if stale_fails:
            first = stale_fails[0]
            notes.append(
                f"🔔 告警升级：今日投递失败 {len(stale_fails)} 条超过 {ESCALATION_AFTER_MIN} 分钟未处理"
                f"（最近：{first.get('window')} → {first.get('target')}：{first.get('error') or '没说原因'}）"
            )

    hb = read_heartbeat() if include_heartbeat else None
    if hb is not None:
        age = (now - hb).total_seconds() / 60
        if age > HEARTBEAT_STALE_MIN:
            notes.append(
                f"🔔 告警升级：调度器最近一次成功判定在 {age / 60:.1f} 小时前，停摆期间的窗口可能没响"
            )
    return notes


def cmd_delivery(args: argparse.Namespace) -> int:
    # 先判「有没有回执」再换算今天：没回执是退出 4，与时刻表读不读得出来无关。
    if not state_db.delivery_exists(WORKSPACE):
        print(
            "delivery: 还没有投递回执（state/delivery.log 不存在）——"
            "宿主投完一条要调 delivery-record 写一行，见 docs/troubleshooting.md §2.2",
            file=sys.stderr,
        )
        return 4
    # 「今天」跟工作区时区走（#181）：硬编码 +08:00 会让非东八区默认日期错一天。
    day = args.date or now_for(load_routine()).date().isoformat()
    data = delivery_summary(day)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print(f"{day}  投递 {data['total']} 条：成功 {data['ok']} · 失败 {data['failed']}")
    for f in data["failures"]:
        when = str(f["at"] or "")[11:16]
        print(f"  {when}  {f['window']} → {f['target']}  {f['error'] or '（没说原因）'}")
    return 0


def cmd_delivery_record(args: argparse.Namespace) -> int:
    if args.result not in ("ok", "fail"):
        print(f"delivery-record: --result 只能是 ok / fail，收到 {args.result}", file=sys.stderr)
        return 3
    # at 的偏移必须与 due 同源：--at 没带偏移时按工作区时区解释（#181），
    # 否则回执落在别的日期/偏移上，delivery 与 due 对不上账。
    # 显式带偏移的 --at 不需要读时刻表：时刻表坏了也必须能记回执，不能因为
    # 一次配置故障把「已经发出去的消息」记成没发。
    if args.at:
        try:
            at = datetime.fromisoformat(args.at)
        except ValueError as exc:
            raise Validation(f"无效的 ISO 8601 时刻：{args.at!r}（{exc}）") from exc
        if at.tzinfo is None:
            at = at.replace(tzinfo=resolve_tz(load_routine()))
    else:
        at = now_for(load_routine())
    record_delivery(args.window or "-", args.target, args.result, args.error, at)
    print(f"delivery-record: 已记 {at.isoformat()} {args.result}")
    return 0


def cmd_logs_verify(args: argparse.Namespace) -> int:
    """校验三条只追加日志流的结构（只读；不写任何日志）。"""
    streams: list[tuple[str, Path]] = [
        (logcontract.COMPONENT_AUDIT, audit.audit_path()),
        (logcontract.COMPONENT_TIME_READ, timeread.log_path()),
        (logcontract.COMPONENT_DELIVERY, delivery_log()),
    ]
    if getattr(args, "stream", None):
        streams = [s for s in streams if s[0] == args.stream]
    failed = False
    for stream, path in streams:
        report = logcontract.verify_stream(path, stream)
        if report.ok:
            print(f"{stream}: ok（{report.records} 条 v1，{report.legacy} 条旧格式）")
        else:
            failed = True
            print(f"{stream}: {len(report.defects)} 处缺陷", file=sys.stderr)
            for defect in report.defects:
                print(f"  line {defect.lineno} [{defect.code}] {defect.message}", file=sys.stderr)
    return 1 if failed else 0


def _carry_windows_from_previous(
    old: dict[str, Any] | None, windows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """把昨天的清单勾选与一次性 seq 带到新一天的窗口上。"""
    prev_windows = {x["id"]: x for x in (old or {}).get("windows", [])}
    for w in windows:
        prev = prev_windows.get(w["id"]) or {}
        _migrate_checklist(prev, w)
        if prev.get("ocid") and prev["ocid"] == w.get("ocid"):
            w["seq"] = int(prev.get("seq") or 0) + (1 if prev.get("start") != w.get("start") else 0)
    return windows


def _drop_duplicate_event_windows(
    old_windows: list[dict[str, Any]],
    event_windows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """剔除与旧 routine 窗口同源重复的事件 occurrence。

    迁移期旧 ``routines.json`` 窗口与投影事件账本并存，同一事项两边各排一条会被
    响两次。去重键 =（旧 id / 别名, 本地日期）：事件窗口的 ``label``
    （= 事件 ``aliases[0]``）命中旧窗口 ``id`` / ``label``，且两者起点的墙钟日期相同，
    就认定是同一件事——保留旧窗口，丢弃事件 occurrence。

    不再比绝对时刻：切时区后旧窗口按新偏移重算起点，而事件 occurrence 仍带事件自己的
    偏移，同一件事的绝对时刻会差几个小时（issue #245）。
    """

    def _local_day(value: Any) -> date | None:
        try:
            return datetime.fromisoformat(str(value or "")).date()
        except ValueError:
            return None

    old_index: list[tuple[str, str, date | None]] = []
    for w in old_windows:
        start = str(w.get("start") or "")
        old_index.append((str(w.get("id") or ""), str(w.get("label") or ""), _local_day(start)))

    kept: list[dict[str, Any]] = []
    for w in event_windows:
        ident = {str(w.get("id") or ""), str(w.get("label") or "")}
        event_day = _local_day(w.get("start"))
        duplicate = any(
            (oid in ident or olabel in ident)
            and oday is not None
            and event_day is not None
            and oday == event_day
            for oid, olabel, oday in old_index
        )
        if not duplicate:
            kept.append(w)
    return kept


def _build_prebuilt_state(
    routine: dict[str, Any],
    target: date,
    now: datetime,
    old: dict[str, Any] | None,
    prev_prebuilt: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[str]]:
    """构造 D+1 的账本，但先不激活；激活发生在跨日第一轮 due。"""
    kind = plan_kind(target, routine)
    errors: list[str] = []
    fresh = [] if day_disabled(routine, kind) else build_windows(routine, target, kind, now, errors=errors)
    event_windows = occurrence.occurrence_windows(
        WORKSPACE, now.tzinfo or resolve_tz(routine), target, now, errors=errors
    )
    fresh += _drop_duplicate_event_windows(fresh, event_windows)
    windows = _carry_windows_from_previous(old, fresh)
    state = {
        "version": 1,
        "rev": int((prev_prebuilt or {}).get("rev", 0)) + 1,
        "timezone": routine.get("timezone", "Asia/Shanghai"),
        "planDate": target.isoformat(),
        "planKind": kind,
        "generatedBy": "rtc-plan:prebuilt",
        "generatedAt": now.isoformat(),
        "windows": windows,
        "history": list((old or {}).get("history", [])),
    }
    return state, errors


def _write_prebuilt_plan(routine: dict[str, Any], target: date, now: datetime, *, quiet: bool = False) -> int:
    """把 D+1 账本写到 NEXT_STATE；今天仍在用的 STATE 一根手指都不碰。"""
    old = load_state()
    prev_prebuilt = _load_alarm_slot("next", NEXT_STATE) if _state_exists("next") else None
    if prev_prebuilt is not None and not isinstance(prev_prebuilt, dict):
        raise Validation(f"{NEXT_STATE} 顶层应是对象")
    state, errors = _build_prebuilt_state(routine, target, now, old, prev_prebuilt)
    atomic_write(
        NEXT_STATE,
        state,
        expected_rev=int(prev_prebuilt["rev"]) if prev_prebuilt else None,
    )
    if not quiet:
        total = sum(int(w["expectFires"]) for w in state["windows"])
        print(
            f"plan: 已预排 {target.isoformat()} {state['planKind']} "
            f"{len(state['windows'])} 窗口 / {total} 次（跨日第一轮 due 激活）",
            file=sys.stderr,
        )
        for msg in errors:
            print(f"⚠️ 预排时跳过了窗口（{msg}）：修好后重跑 plan --for-date", file=sys.stderr)
    return 0


def _prebuild_tomorrow_safely(routine: dict[str, Any], now: datetime) -> None:
    """正常 plan 结束后顺手排明天；失败只留诊断，绝不影响今天。"""
    try:
        _write_prebuilt_plan(routine, now.date() + timedelta(days=1), now, quiet=True)
    except (Conflict, Validation, OSError, ValueError, TypeError) as e:
        print(f"plan: 预排次日失败（{type(e).__name__}: {e}），不影响今天", file=sys.stderr)


def _promote_prebuilt_plan(routine: dict[str, Any], now: datetime) -> bool:
    """跨日第一轮：把昨天的预排账本激活成今天的 STATE。"""
    if not _state_exists("next"):
        return False
    nxt = _load_alarm_slot("next", NEXT_STATE)
    if not isinstance(nxt, dict):
        raise Validation(f"{NEXT_STATE} 顶层应是对象")
    today = now.date().isoformat()
    nxt_date = nxt.get("planDate")
    if not isinstance(nxt_date, str):
        raise Validation(f"{NEXT_STATE} 的 planDate 不是字符串")
    if nxt_date < today:
        # 过期预排：留着只会挡住明天，直接丢掉。
        state_db.delete_alarm_state(WORKSPACE, "next")
        return False
    if nxt_date != today:
        return False

    old = load_state()
    if old and old.get("planDate") == today:
        # 今天已经有激活账本，预排是重复件，不覆盖。
        return False

    windows = _carry_windows_from_previous(old, list(nxt.get("windows") or []))
    planned = windows
    paused = pause_covers(load_pause(), now.date())
    if paused:
        windows = []

    history = (
        rollover(old, today) if old and old.get("planDate") != today else list((old or {}).get("history", []))
    )
    state = {
        "version": 1,
        "rev": int((old or {}).get("rev", 0)) + 1,
        "timezone": nxt.get("timezone") or routine.get("timezone", "Asia/Shanghai"),
        "planDate": today,
        "planKind": nxt.get("planKind") or plan_kind(now.date(), routine),
        "generatedBy": "rtc-plan:prebuilt",
        "generatedAt": now.isoformat(),
        "windows": windows,
        "history": history,
    }
    try:
        atomic_write(STATE, state, expected_rev=int(old["rev"]) if old else None)
    except Conflict as e:
        raise _DueConflict(str(e)) from e

    with contextlib.suppress(OSError):
        state_db.delete_alarm_state(WORKSPACE, "next")
    _record_history(state, routine, kind="plan", ts=now)
    audit.record(
        "plan",
        "-",
        actor=audit.ACTOR_PROGRAM,
        source="due:promote",
        old=_audit_state_summary(old),
        new=_audit_state_summary(state),
        ts=now,
    )

    if old and old.get("planDate") != today:
        prev_results = {
            w["id"]: {
                "state": w.get("state"),
                "fires": w.get("fireCount", 0),
                "ackedAt": w.get("ackedAt"),
                "missedReason": w.get("missedReason"),
                "label": w.get("label"),
                "expect": w.get("expectFires", 0),
            }
            for w in old.get("windows", [])
        }
        if prev_results:
            fill_snapshot_results(old["planDate"], prev_results)

    try:
        snap = schedule_snapshot(routine, state["planKind"], planned, today, now.isoformat())
        if paused:
            snap["paused"] = True
        write_schedule_snapshot(snap)
    except OSError as e:
        print(f"schedule: 预排快照写入失败 {e}", file=sys.stderr)
    return True


def cmd_plan(args: argparse.Namespace) -> int:
    routine = load_routine()
    # 早报只能选一种输出方式：单窗口（due 直接出稿）或双窗口（模型先写 + 兜底）。
    # 两种同时启用会让 9:00 和 9:10 各发一次同一份汇报——外部审计实测到过重复输出。
    fmts = {w.get("format") for w in routine["alarmWindows"] if not w.get("disabled")}
    if "report" in fmts and "report-fallback" in fmts:
        raise Validation(
            "早报只能启用一种输出方式：format=report（due 直接出稿）或 "
            "format=report-fallback（模型先写 + 回执兜底），不能同时配置"
        )
    hand_edit = audit_routine(routine)
    tz = resolve_tz(routine)
    now = parse_iso(args.now, tz) if args.now else now_for(routine)
    today = now.date().isoformat()

    for_date = getattr(args, "for_date", None)
    if for_date:
        try:
            target = date.fromisoformat(for_date)
        except ValueError:
            print(f"plan: --for-date 不是合法日期：{for_date}", file=sys.stderr)
            return 3
        if target != now.date() + timedelta(days=1):
            print("plan: --for-date 只支持预排明天（D+1），避免预排槽位被更远日期占住", file=sys.stderr)
            return 3
        return _write_prebuilt_plan(routine, target, now)

    old = load_state()
    if old and old.get("planDate") == today and not args.force:
        print(f"plan: {today} 已存在，跳过（rev={old.get('rev')}）", file=sys.stderr)
        _prebuild_tomorrow_safely(routine, now)
        return 0

    # 暂停到期（或当天已过 until）就自动恢复，并把「停了多少」补报一次
    paused = load_pause()
    if paused:
        try:
            if now.date() >= date.fromisoformat(paused["until"]):
                print(pause_summary(paused))
                pause_path().unlink(missing_ok=True)
                paused = None
        except (ValueError, TypeError):
            paused = None

    kind = plan_kind(now.date(), routine)
    # 契约里显式禁用的日期类型 → 合法空日：静默，但照常落盘 state
    # 单个窗口算错 → 跳过该窗口 + 记告警，而不是让整份计划失败（issue #75）
    plan_errors: list[str] = []
    fresh = (
        []
        if day_disabled(routine, kind)
        else build_windows(routine, now.date(), kind, now, errors=plan_errors)
    )
    event_windows = occurrence.occurrence_windows(WORKSPACE, tz, now.date(), now, errors=plan_errors)
    event_windows = _drop_duplicate_event_windows(fresh, event_windows)
    fresh += event_windows

    if old and old.get("planDate") == today:
        windows = carry_forward(old, fresh, reset_ringing=bool(getattr(args, "reset_ringing", False)))
    else:
        # 跨日：窗口全部重建，但清单的勾选状态要带过去
        prev_windows = {x["id"]: x for x in (old or {}).get("windows", [])}
        for w in fresh:
            prev = prev_windows.get(w["id"]) or {}
            _migrate_checklist(prev, w)
            # 一次性窗口跨日身份不变（id@rtc）：换了日期就是同一条的新版本，seq 要跟着涨
            if prev.get("ocid") and prev["ocid"] == w.get("ocid"):
                w["seq"] = int(prev.get("seq") or 0) + (1 if prev.get("start") != w.get("start") else 0)
        windows = fresh
    history = (
        rollover(old, today) if not (old and old.get("planDate") == today) else list(old.get("history", []))
    )
    if len(windows) != len(fresh):
        raise Validation(f"窗口数 {len(windows)} 与时刻表 {len(fresh)} 不符")

    # 暂停期：今天该响的都算出来（快照里留底，恢复时好数），但状态里一条也不排，
    # 于是 due 自然静默——不写 routines.json、不删窗口、不碰印章。
    paused_today = pause_covers(paused, now.date())
    planned = windows
    if paused_today:
        windows = []
    total = sum(w["expectFires"] for w in windows)

    state = {
        "version": 1,
        "rev": int((old or {}).get("rev", 0)) + 1,
        "timezone": zone_label(routine),
        "planDate": today,
        "planKind": kind,
        "generatedBy": "rtc-plan",
        "generatedAt": now.isoformat(),
        "windows": windows,
        "history": history,
    }
    old_plan_summary = _audit_state_summary(old)
    try:
        atomic_write(STATE, state, expected_rev=int((old or {}).get("rev", 0)) if old else None)
    except Conflict as e:
        # 与 due 一致：写冲突不是失败，留 stderr 诊断、空 stdout、退出 0，
        # 下一轮 plan 会重跑；绝不冒泡成退出 2 触发宿主失败投递。
        print(f"plan: 写入冲突（{e}），本次静默，下一轮重试", file=sys.stderr)
        return 0
    audit.record(
        "plan",
        "-",
        actor=audit.ACTOR_PROGRAM,
        source="plan",
        old=old_plan_summary,
        new=_audit_state_summary(state),
        ts=now,
    )
    # 第一次建库时把老快照与 alarms.json 里的历史摘要灌进去——换仓库形态，历史不丢。
    if not hist.history_db().exists():
        try:
            hist.backfill_from_snapshots()
            hist.import_state_history(state, routine)
        except (sqlite3.Error, OSError, ValueError, TypeError) as e:
            print(f"history: 回填失败（{type(e).__name__}: {e}），库从今天开始记", file=sys.stderr)
    _record_history(state, routine, kind="plan", ts=now)
    print(
        f"plan: {today} {kind} {len(windows)} 窗口 / {total} 次，rev={state['rev']}"
        + ("（已暂停）" if paused_today else ""),
        file=sys.stderr,
    )
    # 被跳过的窗口要吼一声：静默少一个提醒，比漏响更难查（issue #75）
    for msg in plan_errors:
        print(f"⚠️ 时刻表里有窗口被跳过（{msg}）：修好后跑 plan --force，才会补进今天的账本")

    # 表里只剩一次性提醒时，今天的计划会「生成成功但明天不再有日常窗口」——
    # 这类状态最容易被误判成脚本坏了，所以在这里显式报一句（退出码仍为 0）。
    recurring = sum(
        1
        for w in routine.get("alarmWindows") or []
        if not w.get("oneOff") and not str(w.get("id") or "").startswith("once-")
    )
    if recurring == 0 and not event_windows:
        print(
            "plan: 时刻表里只有一次性提醒，没有日常窗口——今天不会有日常提醒；改时刻表见 rules/routines.json",
            file=sys.stderr,
        )

    # 顺手清掉过期的一次性提醒：只删「oneOff 且 validUntil 已过」的。
    # 放在 state 写成功之后，且任何冲突都只提示不阻断——清理失败不影响今天照响。
    try:
        rdigest = file_digest(ROUTINE)
        rnow = load_routine()
        removed = _prune_expired_oneoffs(rnow, today)
        status = handedit_status()
        if removed and status == HANDEDIT_PENDING:
            # 手改未确认时不能顺手写回：盖章会把未经确认的手改内容当成新基线（#384）。
            print(
                "plan: 时刻表被 RTC 之外的东西改过，本次跳过过期一次性提醒清理（先处理手改）",
                file=sys.stderr,
            )
        elif removed and status == HANDEDIT_MISSING:
            print("plan: 找不到时刻表，本次跳过过期一次性提醒清理", file=sys.stderr)
        elif removed:
            _write_routine(rnow, rdigest)
            audit.record(
                "prune-expired",
                "-",
                actor=audit.ACTOR_PROGRAM,
                source="plan",
                new={"removed": removed},
                reason="过期一次性提醒自动清理",
                ts=now,
            )
            print(f"plan: 已清理过期的一次性提醒 {', '.join(removed)}", file=sys.stderr)
    except (Conflict, Validation) as e:
        print(f"plan: 清理过期一次性提醒失败（{e}），不影响本次计划", file=sys.stderr)

    # 每日快照：主链路写，写一次留永久。失败不阻断提醒，但必须留下诊断。
    # 暂停日写的是「本来会响的那些窗口」+ paused 标记——恢复时的「跳过 N 次」靠它数。
    try:
        snap = schedule_snapshot(routine, kind, planned, today, now.isoformat())
        if paused_today:
            snap["paused"] = True
        write_schedule_snapshot(snap)
    except OSError as e:
        print(f"schedule: 快照写入失败 {e}", file=sys.stderr)

    # 补跑 plan 时也把前一天的「实际结果」回填进它的快照。
    # 机器关机跨过日切、次日才第一次开机时，rollover 只发生一次；
    # 靠这里保证前一天的快照最终也带上结果。
    if old and old.get("planDate") and old.get("planDate") != today:
        prev_results = {
            w["id"]: {
                "state": w.get("state"),
                "fires": w.get("fireCount", 0),
                "ackedAt": w.get("ackedAt"),
                "missedReason": w.get("missedReason"),
                "label": w.get("label"),
                "expect": w.get("expectFires", 0),
            }
            for w in old.get("windows", [])
        }
        if prev_results:
            fill_snapshot_results(old["planDate"], prev_results)

    # SQL 索引：每天顺手同步一次，让「跨月统计」真的有数据可查。
    # 失败不阻断提醒——metrics.db 只是派生索引，丢了下次还能重建。
    try:
        metrics.metrics_sync(state)
        metrics.metrics_dump()
    except (OSError, ValueError, TypeError) as e:
        print(f"metrics: 自动同步失败 {type(e).__name__}: {e}", file=sys.stderr)

    # 每天跑一次本地多盘备份：真档案在 state/schedule/*.json，丢了就是永久丢失
    try:
        for line in archive.daily_backup(now):
            print(line)
    except Exception as e:  # 备份失败绝不能拖垮提醒本身
        print(f"backup: 备份异常 {type(e).__name__}: {e}")

    # 自检已随 #78 移到 due（plan 一天一次，崩了没人看；due 每 5 分钟活着）。
    # 这里只播自愈与手改的提示。
    for line in take_notices() + hand_edit:
        print(line)

    # 行程推到会话入口：模型不跑命令也知道今天排了什么
    res = brief.sync_brief_block(routine, state, now)
    if res.startswith(("read-failed", "write-failed")):
        print(f"brief: AGENTS.md 同步失败（{res}）", file=sys.stderr)

    # 周一早上那一页小账：用 metrics 现成数据回答「上周靠谱吗」。
    # 只挂在 plan 上——宿主定时任务条数必须恒定，不许为它多开一条 cron。
    try:
        for line in metrics.weekly_report(now) or []:
            print(line)
    except (OSError, ValueError, TypeError, sqlite3.Error) as e:
        print(f"weekly: 周报生成失败 {type(e).__name__}: {e}", file=sys.stderr)
    _prebuild_tomorrow_safely(routine, now)
    return 0


# ---------------------------------------------------------------- 到点判断


_PRE_FIRE_STATES = {"pending", "ringing"}


def _human_duration(mins: int) -> str:
    """分钟数转口语时长：90 → "1 小时 30 分钟"，30 → "30 分钟"。"""
    if mins < 60:
        return f"{mins} 分钟"
    hours, rest = divmod(mins, 60)
    return f"{hours} 小时 {rest} 分钟" if rest else f"{hours} 小时"


def _pre_fire_candidates(w: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    """已到点且未投递的提前类候选（提前提醒 / 截止阶梯）。

    候选锚点都在普通窗口区间 ``[start, end]`` 之外，所以走独立判定，不占
    ``fireCount``。返回项：``kind`` / ``label``（配置原值）/ ``moment`` / ``mins``。

    优先级：阶梯（临近截止，更紧急）> 提前提醒；同类里离 ``now`` 最近的排前。
    终态窗口不复活；摘要 / 早报 / 复盘日实例不参与。
    """
    cands: list[dict[str, Any]] = []
    if w.get("state") not in _PRE_FIRE_STATES:
        return cands
    if w.get("format") or w.get("review"):
        return cands
    start = datetime.fromisoformat(w["start"])

    today = now.date()
    pre = w.get("preRemind")
    if pre and not w.get("preRemindFiredAt"):
        mins = parse_duration_minutes(pre, field="preRemind", window_id=w.get("id"))
        moment = start - timedelta(minutes=mins)
        # 阶梯/预提醒点归属它自己那天的实例：跨日补建的账本不替昨天补响。
        if moment.date() == today and moment <= now < start:
            cands.append({"kind": "pre-remind", "label": pre, "moment": moment, "mins": mins})

    ladder = w.get("ddlLadder") or []
    due = w.get("dueDate")
    if due and ladder:
        deadline = datetime.combine(date.fromisoformat(due), start.time(), tzinfo=start.tzinfo)
        fired = w.get("ladderFired") or {}
        for label in ladder:
            if label in fired:
                continue
            mins = parse_duration_minutes(label, field="ddlLadder", window_id=w.get("id"))
            moment = deadline - timedelta(minutes=mins)
            if moment.date() == today and moment <= now < deadline:
                cands.append({"kind": "ladder", "label": label, "moment": moment, "mins": mins})

    cands.sort(key=lambda c: (0 if c["kind"] == "ladder" else 1, -c["moment"].timestamp()))
    return cands


# dry-run 影子副本不搬的目录：判定链路一行都不读它们，搬了只是白等 IO。
# ``archive/`` 是旧版按日期留的完整快照（只被备份工具清理/统计，不进 plan/due 判定）；
# ``.git/`` 是 gitarchive 的仓库；``__pycache__`` 与 ``*.pyc`` 是解释器缓存。
_DRY_RUN_IGNORE_DIRS = frozenset({".git", "__pycache__"})

# ``state/backups/`` 只保留这一份：时刻表被写坏时 ``_restore_from_last_backup``
# 会读它自愈，属于判定输入；同目录的 tasks 底稿 / 坏件 / 手改证据都只是留痕。
_DRY_RUN_KEEP_BACKUP = "routines.program-last.json"


def _dry_run_ignore(dir_path: str, names: list[str]) -> set[str]:
    """``shutil.copytree`` 的 ignore：甩掉判定不读的历史、版本库与缓存。"""
    try:
        rel = Path(dir_path).resolve().relative_to(WORKSPACE.resolve())
    except (OSError, ValueError):
        rel = Path()
    ignored = {n for n in names if n in _DRY_RUN_IGNORE_DIRS or n.endswith(".pyc")}
    if rel == Path("."):
        ignored.add("archive")
    elif rel == Path("state"):
        # 整目录先跳过，下面只把自愈要读的那份底稿补拷回来。
        ignored.add("backups")
    return ignored


def _dry_run_shadow(parent: str | None = None) -> Path:
    """把工作区复制到临时目录；``due --dry-run`` 的落盘动作全部落在副本里。

    副本与真实工作区对齐：判定读的是真实时刻表 / 账本，推演中要写出去的状态、
    历史、审计、心跳、简报块都只碰副本，真实文件一个字节不动。旧归档、git 仓库、
    Python 缓存这些判定不读的大块数据不搬（见 ``_dry_run_ignore``），但时刻表自愈
    依赖的 ``state/backups/routines.program-last.json`` 必须补进来。
    """
    shadow = Path(tempfile.mkdtemp(prefix="rtc-dryrun-", dir=parent))
    if WORKSPACE.exists():
        shutil.copytree(WORKSPACE, shadow, dirs_exist_ok=True, ignore=_dry_run_ignore)
        keep = WORKSPACE / "state" / BACKUP_DIR / _DRY_RUN_KEEP_BACKUP
        if keep.is_file():
            dest = shadow / "state" / BACKUP_DIR
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(keep, dest / _DRY_RUN_KEEP_BACKUP)
    # 备份配置只控制外部副作用，不是提醒判定输入；预演不得沿用绝对路径或远端。
    backup = shadow / "rules" / "backup.json"
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_text("{}", encoding="utf-8")
    return shadow


def _dry_run_diff(pre: dict[str, Any] | None, post: dict[str, Any] | None) -> list[str]:
    """对比推演前后的账本窗口，列出「本来会写什么、为什么」。"""
    lines: list[str] = []
    if not post:
        lines.append("本来不会生成账本变更（没有可推演的状态）。")
        return lines
    pre_wins = {w["id"]: w for w in (pre or {}).get("windows", [])}
    for w in post.get("windows", []):
        before = pre_wins.get(w["id"])
        label = w.get("label") or w["id"]
        fires = int(w.get("fireCount") or 0)
        state = str(w.get("state"))
        reason = str(w.get("missedReason") or "")
        if before is None:
            lines.append(f"本来会排进账本：{label}（{state}）")
            continue
        before_fires = int(before.get("fireCount") or 0)
        before_state = str(before.get("state"))
        if fires > before_fires:
            lines.append(f"本来会开火：{label}（第 {fires} 次）")
        elif state == "missed":
            lines.append(f"本来会记为 missed：{label}（{reason or 'window_expired'}）")
        elif state != before_state:
            lines.append(f"本来会收口：{label} {before_state} → {state}")
    return lines


def cmd_due(args: argparse.Namespace) -> int:
    if not getattr(args, "dry_run", False):
        return _cmd_due(args)
    real_ws = WORKSPACE
    with tempfile.TemporaryDirectory(prefix="rtc-preview-") as parent:
        try:
            set_workspace(_dry_run_shadow(parent))
            return _cmd_due(args)
        finally:
            set_workspace(real_ws)


def _cmd_due(args: argparse.Namespace) -> int:
    """due 入口：先进心跳 attemptAt，判定完整走完才补 lastOkAt。

    `_due_eval` 的所有 return 0（含「正确判定为静默」）都算判定完整走完；
    异常（Validation / Conflict 冒泡到 main 的非 0 退出）不会走到 ok 标记，
    于是 lastOkAt 停在最后一次真正成功的判定上——这正是外部看门狗要读的值。

    `--dry-run` 把整份工作区复制到临时影子目录再跑同一套判定：账本 / 历史 /
    审计 / 心跳 / 简报块的写入全部落在副本里，真实工作区字节不动，只在 stdout
    说明本来会写什么。切换与还原工作区由 ``cmd_due`` 的外层负责，这里只认当下
    的 ``WORKSPACE``。
    """
    dry_run = bool(getattr(args, "dry_run", False))
    routine = load_routine()
    # 自愈/手改提示属于诊断，不是投递正文：due 的 stdout 是投递通道（#362）。
    for line in take_notices():
        print(line, file=sys.stderr)
    tz = resolve_tz(routine)
    clock_fault_pending = clock_failure_pending()
    if args.now:
        now = parse_iso(args.now, tz)
    elif dry_run:
        # 只读预演可降级：NTP 不可用时用本机时钟，但必须显式标注「未校准」。
        now, calibrated = rtc_clock.now_read(tz)
        if not calibrated:
            print("[dry-run] ⚠ 未校准：外部 NTP 不可用，已降级使用本机时钟")
    else:
        try:
            now = now_for(routine)
        except rtc_clock.ClockUnavailable:
            # 不用本机墙钟硬算，也不改账本/心跳；只留一份无墙钟时间戳的故障证据。
            record_clock_failure()
            raise
    pre_state = deepcopy(load_state()) if dry_run else None
    # 先记下「本次刷新之前」的心跳：自检要看的是上一次到底有没有判完，
    # 不能拿自己刚写的 attemptAt 冒充证据。
    hb_before = read_heartbeat()
    hb_attempt_before = read_heartbeat_attempt()
    touch_heartbeat(now)  # attemptAt：进入即记，失败也留痕
    try:
        rc = _due_eval(
            args,
            routine,
            tz,
            now,
            outage_attempt=hb_attempt_before,
            clock_fault_pending=clock_fault_pending,
        )
    except _DueConflict:
        # 冲突时判定确实跑完了（只是账本没写成）：按 #67 口径，心跳仍记 ok——
        # 心跳回答的是「调度器还在不在判」，不是「这次写没写成」。
        # 但自检不能借这次机会投递告警：它对账的是旧账本，喊出来的多半是假警报。
        # 对外仍是空 stdout + 退出 0。
        touch_heartbeat(now, ok=True)
        if clock_fault_pending:
            clear_clock_failure(now)
        return 0
    if rc == 0:
        # 自检跟着 due 走：plan 一天只跑一次，崩了 due 还活着。
        # 同一问题每天只投一次，不刷屏。
        state = load_state()
        if state is not None:
            for line in self_check(
                state,
                now,
                heartbeat=(hb_before, hb_attempt_before),
                skip_zero_fire=getattr(args, "_promoted_now", False),
            ):
                emit_alert_once("self:" + line, line, now)
        touch_heartbeat(now, ok=True)  # lastOkAt：判定完整走完（含静默）
        if clock_fault_pending:
            clear_clock_failure(now)
    if dry_run:
        post_state = load_state()
        print(
            "[dry-run] 预演模式：以下判定在临时副本上推演；真实账本（alarms.json / "
            "history.db / audit.jsonl / 心跳 / 简报块）一字节未写。"
        )
        for line in _dry_run_diff(pre_state, post_state):
            print(f"[dry-run] {line}")
    return rc


def _due_message(
    hit: dict[str, Any], now: datetime, routine: dict[str, Any], state: dict[str, Any]
) -> list[str]:
    """生成一条到点提醒的投递文案。

    单条窗口的字节与旧实现保持一致；多条同刻命中时由调用方用空行拼接。
    """
    n = int(hit["fireCount"])
    if hit.get("format"):
        # 摘要窗口：文案现算（今天完成什么、还欠什么、响了几次），不靠模型在线。
        # 算不出来就退回普通提醒——宁可少一段内容，不能因此不响。
        try:
            lines = list(brief.build_digest(routine, state, hit, now))
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            print(f"digest: 摘要生成失败（{type(e).__name__}: {e}），本次用普通提醒", file=sys.stderr)
        else:
            if hit.get("expectFires", 1) > 1 and n < hit["expectFires"]:
                lines.append(f"回复「{hit['ackHint']}」就不响了。")
            return lines
    head = f"{hit['label']} —— {now.strftime('%H:%M')}"
    if hit.get("review"):
        head += "（复盘：昨天已结束）"
    if hit.get("dueDate"):
        days = (date.fromisoformat(hit["dueDate"]) - now.date()).days
        if days == 0:
            head += "（最后一天！）"
        elif days == 1:
            head += "（明天截止）"
        elif days > 1:
            head += f"（距截止还有 {days} 天）"
        else:
            head += f"（已过期 {-days} 天）"
    if n > 1:
        head += f"（第 {n} 次）"
    lines = [head]
    items = hit.get("checklist") or []
    if items:
        done = set(hit.get("checked") or [])
        left = [i for i in items if i["id"] not in done]
        head = lines[0]
        head += f"（还剩 {len(left)} 项）"
        lines[0] = head
        row = []
        for it in items:
            mark = "☑" if it["id"] in done else "☐"
            row.append(f"{mark} {it['label']}")
        for i in range(0, len(row), 6):
            lines.append(" ".join(row[i : i + 6]))
        # 清单只在第一次响时教一遍怎么勾，之后靠「还剩 N 项」自己看
        if n == 1:
            lines.append(f"逐项说「{items[0]['label']}拿到了」；全部打完说「{hit['ackHint']}」")
    elif hit.get("expectFires", 1) > 1 and (n == 1 or n == hit["expectFires"]):
        # 只响一次的提醒：送达即完成，说「回复就不响了」纯属添乱。
        # 会反复响的：第一次教一遍，最后一次再提醒一遍怎么停，中间靠「第 N 次」自己看。
        lines.append(f"回复「{hit['ackHint']}」就不响了。")
    return lines


def _due_eval(
    args: argparse.Namespace,
    routine: dict[str, Any],
    tz: tzinfo,
    now: datetime,
    *,
    outage_attempt: datetime | None = None,
    clock_fault_pending: bool = False,
) -> int:
    """due 的判定主体。返回 0 表示「判定完整走完」（含正确判为静默）。"""
    state = load_state()
    old = state
    today = now.date().isoformat()
    errors: list[str] = []
    ledger_stale = old is None or old.get("planDate") != today
    recovery_report = recovery.build_report(
        routine,
        old,
        now,
        outage_attempt,
        bootstrap=bool(getattr(args, "bootstrap", False)),
        ledger_stale=ledger_stale,
        clock_fault=clock_fault_pending,
        errors=errors,
    )
    rebuilt = old is None or old.get("planDate") != today
    # 停摆归档先落在旧账本上：一旦写入冲突，planDate 还没推进，下一 tick 仍会重试，
    # 错过的窗口不会因同一次 plan 补建而永久失去 host_outage 记录。
    # 归档写成后提示立即投递——它是已落盘的事实，不该被后续 fire 写入冲突吞掉。
    if recovery_report.outage and not recovery_report.already_handled:
        for line in errors:
            print(f"due: 恢复归档跳过坏窗口（{line}）", file=sys.stderr)
        try:
            recovery_line = _apply_recovery(old or {}, routine, now, recovery_report, rebuilt=rebuilt)
        except Conflict as e:
            print(f"due: 恢复归档写入冲突（{e}），本次静默，下一 tick 重试", file=sys.stderr)
            raise _DueConflict() from e
        if recovery_line:
            print(recovery_line)

    if not state or state.get("planDate") != today:
        # 昨天 06:00 的 plan 会把今天的账本先预排好；跨日第一轮直接激活，
        # 这样 00:xx 的窗口在 06:00 之前就已经存在（issue #75）。
        try:
            promoted = _promote_prebuilt_plan(routine, now)
        except Validation as e:
            print(f"due: 预排账本不可用（{e}），改为现场生成今天计划", file=sys.stderr)
            promoted = False
        if promoted:
            state = load_state()
            # 激活轮只负责把预排账本转正，不是「次日首次对外输出」：这一轮不投递
            # 当天窗口，也不该顺手把昨天的零触发告知塞进来（#180 回归）。
            # 标记只活在本次 args 上，下一次 due 会重新判定。
            vars(args)["_promoted_now"] = True
    if not state or state.get("planDate") != today:
        try:
            # cmd_plan 直接 print 备份/自愈/周报等到 stdout；这里复用它补建今日账本，
            # 必须把全部诊断重定向到 stderr，否则无命中窗口或冲突时也会误投递（#362）。
            with contextlib.redirect_stdout(sys.stderr):
                rc = cmd_plan(argparse.Namespace(now=now.isoformat(), force=False))
        except Validation as e:
            # 配置坏了 → plan 抛错。due 不能跟着静默：今天一条都不会响，
            # 用户必须收到一条可投递的告警（每天一次，诊断细节在 stderr）。
            print(f"due: 今日计划生成失败：{e}", file=sys.stderr)
            rc = 3
        except Conflict as e:
            # 另一个写入者（多半是同时启动的 plan）刚写过账本：按 due 冲突口径静默退 0。
            print(f"due: 跨日计划写入冲突（{e}），本次静默，下一 tick 重试", file=sys.stderr)
            raise _DueConflict() from e
        if rc != 0:
            emit_alert_once(
                "plan-failed",
                f"⚠️ 今天（{today}）的计划没生成，所有提醒都不会响；先按诊断修配置，再跑一次 plan",
                now,
            )
            return 0
        state = load_state()
        if state is not None and state.get("planDate") != today:
            # plan 已吞掉写冲突并静默退 0（#321），但今日账本仍未落盘：
            # due 这里必须按冲突静默处理，不能拿旧账本继续跑并写回。
            raise _DueConflict()
    if state is None:
        print("due: 计划生成后仍没有状态文件，本 tick 放弃", file=sys.stderr)
        emit_alert_once(
            "no-state",
            "⚠️ 今天的计划没有落盘，所有提醒都不会响；检查 state/alarms.json 与磁盘权限",
            now,
        )
        return 3

    # 对账：时刻表有、账本没有 → 这些提醒今天物理上不可能响
    #
    # 但告警先攒着、不立刻投递：状态写入可能冲突，而契约（#4 §11）要求冲突时
    # stdout 必须为空。先喊一嗓子「有事」再发现压根没写进账本，等于对用户撒谎。
    # 恢复提示不在这里攒：它对应的归档已经落盘，见上面的即时投递。
    pending: list[tuple[str, str]] = []

    def flush_alerts() -> None:
        """状态操作定论之后再投递；冲突路径不调用它（PR #79 复审 1）。"""
        for key, line in pending:
            emit_alert_once(key, line, now)
        pending.clear()

    if not pause_covers(load_pause(), now.date()):
        skipped: list[str] = []
        expected = expected_today_ids(routine, now, skipped)
        # 单窗口坏掉只跳过它，其余窗口的 id 照常对账——一条已知缺陷不该
        # 把另一个真缺失的提醒一起掩盖（PR #79 复审 2）。
        for line in skipped:
            print(f"due: 时刻表有窗口被跳过（{line}）", file=sys.stderr)
        if expected is not None:
            ledger_ids = {w["id"] for w in state.get("windows", [])}
            missing = sorted(expected - ledger_ids)
            if missing:
                pending.append(
                    (
                        "missing-" + ",".join(missing),
                        f"⚠️ 时刻表有 {'、'.join(missing)}，但今天账本里没有：这些提醒不会响；"
                        "检查 validFrom / dateTypes，或重建 plan",
                    )
                )

    # 意图 vs 账本：意图在、账本仍进行态 → 这一窗不响，攒一条节流告警（#83）。
    stuck = {it["window"]: it for it in pending_intents(state, today)}

    rev = int(state["rev"])
    changed = False
    missed_changes: list[tuple[str, dict[str, Any], str]] = []

    # 1) 过期未确认 → missed
    # 兜底窗口例外：过了点的兜底窗口，只要当天有「汇报已送达」的投递回执，
    # 就算交付完成（9:00 的 agent cron 已经把汇报发出去了），不该记成「漏响」。
    # 只认回执，不认文件存在——文件只能证明模型写了，不能证明用户收到了。
    for w in state["windows"]:
        end = datetime.fromisoformat(w["end"])
        if now > one_off_effective_end(w, end) and w["state"] in {"pending", "ringing"}:
            prior = deepcopy(w)
            if w.get("format") == "report-fallback" and brief.report_delivered(now.date()):
                # 没响过才叫 skipped；已经响过（fireCount>0）的兜底不能因为
                # 回执晚到就被抹成「从未投递」，否则历史会失真。
                if int(w.get("fireCount", 0)) > 0:
                    w["state"] = "delivered"
                    w.pop("missedReason", None)
                else:
                    w["state"] = "skipped"
                    w["missedReason"] = "covered_by_receipt"
                action = "due-receipt-close"
            elif ack_policy(w) in ("none", "optional"):
                # 不要求确认：响过就算交付；一次都没响记 skipped（隐藏、不告警）。
                fired = int(w.get("fireCount", 0) or 0) > 0
                w["state"] = "delivered" if fired else "skipped"
                w["missedAt"] = None
                w["missedReason"] = None
                action = "due-policy-close"
            else:
                # 零触发不走 missed：整窗一次都没响说明那段时间设备可能休眠，
                # 与「响了没人确认」是两件事，记成 never_fired 单独收口（#180）。
                fired = int(w.get("fireCount", 0) or 0) > 0
                w["state"] = "never_fired" if not fired else "missed"
                w["missedAt"] = now.isoformat()
                w["missedReason"] = "window_expired"
                action = "due-missed"
            missed_changes.append((w["id"], prior, action))
            changed = True

    # 1b) 提前提醒 / 截止阶梯：锚点在普通 [start, end] 区间之外，单独判定、
    # 单独去重；不占 fireCount，也不改窗口终态（响完仍是 pending，等到点再走普通链路）。
    pre_hit: dict[str, Any] | None = None
    pre_cand: dict[str, Any] | None = None
    for w in state["windows"]:
        cands = _pre_fire_candidates(w, now)
        if cands:
            pre_hit, pre_cand = w, cands[0]
            break

    pre_message: list[str] | None = None
    if pre_hit is not None and pre_cand is not None:
        prior_pre = deepcopy(pre_hit)
        if pre_cand["kind"] == "pre-remind":
            pre_hit["preRemindFiredAt"] = now.isoformat()
            audit_action = "due-pre-remind"
            hist_kind = "pre-remind"
        else:
            pre_hit.setdefault("ladderFired", {})[pre_cand["label"]] = now.isoformat()
            audit_action = "due-ladder"
            hist_kind = "ladder"
            # 只有阶梯点与当天普通 [start, end] 槽真正重叠时才顶替它；
            # 36h 这类落在 08:00、普通槽在 20:00 的阶梯不能吞掉常规提醒。
            if str(pre_hit.get("dueDate")) and now.date().isoformat() < str(pre_hit["dueDate"]):
                start_dt = datetime.fromisoformat(str(pre_hit["start"]))
                end_dt = datetime.fromisoformat(str(pre_hit["end"]))
                if start_dt <= pre_cand["moment"] <= end_dt:
                    pre_hit["fireCount"] = int(pre_hit.get("expectFires", 1))
        state["rev"] = rev + 1
        try:
            atomic_write(STATE, state, expected_rev=rev)
        except Conflict as e:
            print(f"due: 写入冲突（{e}），提前提醒本次静默，下一 tick 重试", file=sys.stderr)
            raise _DueConflict() from e
        # 这次写盘已把 rev 推进一格：局部 rev 同步跟上，后面普通命中链路再写盘
        # 才不会拿过期 rev 去撞 Conflict；本次待提交的改动也已随这次写盘落定。
        rev += 1
        changed = False
        _record_history(state, routine, kind=hist_kind, window=pre_hit["id"], note=pre_cand["label"], ts=now)
        # 同一 tick 里过期转 missed 的窗口已随这次写盘提交：也要留痕，否则回放会
        # 停在 ringing / pending（与下面普通链路的 PR #110 复审 P2 同一口径）。
        for wid, prior, action in missed_changes:
            after = next((x for x in state["windows"] if x["id"] == wid), None)
            audit.record(
                action,
                wid,
                actor=audit.ACTOR_PROGRAM,
                source="due",
                old={"window": prior},
                new=_audit_state_change(state, after),
                ts=now,
            )
        missed_changes.clear()
        audit.record(
            audit_action,
            pre_hit["id"],
            actor=audit.ACTOR_PROGRAM,
            source="due",
            old={"window": prior_pre},
            new=_audit_state_change(state, pre_hit),
            reason=pre_cand["label"],
            ts=now,
        )
        head = f"{pre_hit['label']} —— {now.strftime('%H:%M')}"
        if hist_kind == "pre-remind":
            head += f"（提前提醒：距开始还有 {_human_duration(pre_cand['mins'])}）"
        else:
            head += f"（截止前 {pre_cand['label']} 提醒）"
        pre_message = [head]

    # 2) 收集所有命中窗口（#152：同一 tick 可以多条一起发）
    # 早报兜底窗口（format=report-fallback）：当天已有「汇报送达」的回执时，
    # 这一窗不响、直接判 delivered（不是 skipped——它的任务确实完成了，只是由
    # 9:00 的 agent cron 完成）。必须在选 hit 之前处理，否则会重复投递。
    # 没有回执（写好了但没发出去 / 根本没写）→ 照常投递，内容见 build_digest。
    hits: list[dict[str, Any]] = []
    for w in state["windows"]:
        start, end = datetime.fromisoformat(w["start"]), datetime.fromisoformat(w["end"])
        if not (start <= now <= one_off_effective_end(w, end) and w["state"] in {"pending", "ringing"}):
            continue
        if w.get("format") == "report-fallback" and brief.report_delivered(now.date()):
            # 没响过才叫 skipped；已经响过（fireCount>0）的兜底不能因为
            # 回执晚到就被抹成「从未投递」，否则历史会失真。
            prior = deepcopy(w)
            if int(w.get("fireCount", 0)) > 0:
                w["state"] = "delivered"
                w.pop("missedReason", None)
            else:
                w["state"] = "skipped"
                w["missedReason"] = "covered_by_receipt"
            missed_changes.append((w["id"], prior, "due-receipt-close"))
            changed = True
            continue
        if w["id"] in stuck:
            # 意图没落地：这一窗本次不响；告警攒着，状态写定论后再投递，
            # 走 #78 的 guard.json 节流，同一窗口同一种意图当天只报一次。
            stuck_item = stuck[w["id"]]
            kind = str(stuck_item.get("kind", "cancel"))
            verb = "确认" if kind == "ack" else "取消"
            pending.append(
                (
                    f"intent-stuck:{kind}:{w['id']}",
                    f"⚠️ {w['id']} 的{verb}没生效，需人工确认：已登记{verb}意图，账本仍是 {w['state']}",
                )
            )
            continue
        if int(w["fireCount"]) >= int(w["expectFires"]):
            # 已达上限的窗口只跳过它自己；不能像旧实现那样直接 return，
            # 否则同一 tick 后面本该响的窗口会被它挡住（#152）。
            print(f"due: {w['id']} 已达上限 {w['expectFires']} 次，静默", file=sys.stderr)
            continue
        if w.get("lastFiredAt"):
            last = datetime.fromisoformat(w["lastFiredAt"])
            gap = (now - last).total_seconds() / 60
            if gap < w["intervalMin"] - 1:
                print(f"due: {w['id']} 距上次 {gap:.1f} 分钟，未到间隔，静默", file=sys.stderr)
                continue
        hits.append(w)

    if not hits:
        if changed:
            state["rev"] = rev + 1
            try:
                atomic_write(STATE, state, expected_rev=rev)
                _record_history(state, routine, ts=now)
                for wid, prior, action in missed_changes:
                    after = next((x for x in state["windows"] if x["id"] == wid), None)
                    audit.record(
                        action,
                        wid,
                        actor=audit.ACTOR_PROGRAM,
                        source="due",
                        old={"window": prior},
                        new=_audit_state_change(state, after),
                        ts=now,
                    )
                print("due: 已把过期窗口标记为 missed / never_fired", file=sys.stderr)
            except Conflict as e:
                # 契约（issue #4 §11）：due 冲突保持静默，诊断走 stderr，
                # 下一次 due 重试即可。攒着的告警也不投递——没写成的事不提。
                print(f"due: 写入冲突（{e}），missed 标记延后到下一 tick", file=sys.stderr)
                raise _DueConflict() from e
        flush_alerts()
        if pre_message is not None:
            res = brief.sync_brief_block(routine, state, now)
            if res.startswith(("read-failed", "write-failed")):
                print(f"brief: AGENTS.md 同步失败（{res}）", file=sys.stderr)
            print("\n".join(pre_message))
        return 0

    # 3) 所有命中窗口一起提交：一次 rev +1、一次状态写盘、每条各记一次审计
    prior_hits = [deepcopy(w) for w in hits]
    for w in hits:
        w["state"] = "ringing"
        w["fireCount"] = int(w["fireCount"]) + 1
        w["lastFiredAt"] = now.isoformat()
        if w.get("oneOff") or ack_policy(w) == "none":
            # 一次性提醒 / 不要求确认：送达即完成，不需要等确认（对应旧系统 deleteAfterRun 语义）
            w["state"] = "delivered"
    state["rev"] = rev + 1
    try:
        atomic_write(STATE, state, expected_rev=rev)
    except Conflict as e:
        # 契约（issue #4 §11）：due 冲突必须保持静默——空 stdout、退出 0，
        # 诊断走 stderr。下一次 due 会重试并由成功那次记录 fireCount，绝不重复
        # 投递文案（空 stdout 即「不投递」）。这是与旧实现「宁可重复响一次」的
        # 显式背离：重复投递比晚一 tick 响更糟，而宿主把空 stdout 当作不响。
        print(f"due: 写入冲突（{e}），本次静默，下一 tick 重试", file=sys.stderr)
        raise _DueConflict() from e
    _record_history(state, routine, ts=now)
    # 同一个 tick 里“过期转 missed”和“命中开火”都已提交：两边都要留痕，
    # 否则按审计回放会把 missed 的窗口退回 pending（PR #110 复审 P2）。
    for wid, prior, action in missed_changes:
        after = next((x for x in state["windows"] if x["id"] == wid), None)
        audit.record(
            action,
            wid,
            actor=audit.ACTOR_PROGRAM,
            source="due",
            old={"window": prior},
            new=_audit_state_change(state, after),
            ts=now,
        )
    for hit, prior_hit in zip(hits, prior_hits, strict=True):
        audit.record(
            "due-fire",
            hit["id"],
            actor=audit.ACTOR_PROGRAM,
            source="due",
            old={"window": prior_hit},
            new=_audit_state_change(state, hit),
            ts=now,
        )
    # 状态确实写下去了，才轮到投递攒着的对账告警
    flush_alerts()

    # 状态变了就连带刷新 AGENTS.md 里的行程：模型下次开口时读到的是刚响过什么，
    # 而不是 06:00 生成时的旧版本。写失败只提示，绝不影响这次投递。
    res = brief.sync_brief_block(routine, state, now)
    if res.startswith(("read-failed", "write-failed")):
        print(f"brief: AGENTS.md 同步失败（{res}）", file=sys.stderr)

    messages = [_due_message(hit, now, routine, state) for hit in hits]
    blocks = ["\n".join(m) for m in messages]
    if pre_message is not None:
        blocks.insert(0, "\n".join(pre_message))
    if len(blocks) == 1:
        print(blocks[0])
    else:
        # 多条同刻命中：空行分隔，不能把两条文案粘成一行。
        print("\n\n".join(blocks))
    return 0


# ---------------------------------------------------------------- 确认


def _ack_auto_pick(cands: list[dict[str, Any]]) -> dict[str, Any]:
    """省略 ``--window`` 时自动挑一个可确认窗口（#154）。

    优先级：正在响（``ringing``）> 其余候选；同层内最近触发过的优先
    （``lastFiredAt`` 最新），从未触发过的按 ``start`` 最近。旧实现按
    ``start`` 最早挑，会把几小时前的 missed 窗口压过刚响过的那条。
    """
    ringing = [w for w in cands if w["state"] == "ringing"]
    pool = ringing or cands

    def fired_at(w: dict[str, Any]) -> datetime | None:
        raw = w.get("lastFiredAt")
        if not raw:
            return None
        try:
            return datetime.fromisoformat(str(raw))
        except ValueError:
            return None

    def rank(w: dict[str, Any]) -> tuple[int, datetime, str]:
        fired = fired_at(w)
        if fired is not None:
            return (1, fired, str(w["start"]))
        return (0, datetime.fromisoformat(str(w["start"])), str(w["start"]))

    return sorted(pool, key=rank, reverse=True)[0]


# ack 写冲突后的有界重读重试退避（毫秒）：首次 + 3 次重试，见 docs/behavior-contract.md §4。
_ACK_RETRY_BACKOFF_MS = (10, 30, 50)


def cmd_ack(args: argparse.Namespace) -> int:
    """ack 入口：写冲突时按契约有界重读重试，最多 3 次（10/30/50ms 退避）。

    每次重试重读 state，并按首次选中的同一个 window id 重选窗口；若并发写入者
    已把目标窗口确认落地，则按幂等成功退 0。3 次重试耗尽退 2，stderr 报告尝试
    次数与最后读到的 rev，确认意图留在账本供 due 核对（#83）。
    """
    pinned: str | None = None
    last_error: Conflict | None = None
    last_rev: int | None = None
    retries = len(_ACK_RETRY_BACKOFF_MS)
    for attempt in range(retries + 1):
        chosen: list[str] = []
        try:
            return _cmd_ack_once(args, pinned_window_id=pinned, chosen=chosen)
        except Conflict as e:
            last_error = e
            if chosen:
                pinned = chosen[0]
            try:
                latest = load_state()
                last_rev = int(latest["rev"]) if latest is not None else None
            except (Validation, OSError, KeyError, TypeError, ValueError):
                pass
            if attempt < retries:
                print(
                    f"ack: 写入冲突（{e}），第 {attempt + 1}/{retries} 次重读重试"
                    + (f"（窗口 {pinned}）" if pinned else ""),
                    file=sys.stderr,
                )
                _time.sleep(_ACK_RETRY_BACKOFF_MS[attempt] / 1000)
                continue
            break
    print(
        f"ack: 写入冲突（{last_error}），重试 {retries} 次（共尝试 {retries + 1} 次）"
        f"后仍失败，最后 rev={last_rev}",
        file=sys.stderr,
    )
    return 2


def _cmd_ack_once(
    args: argparse.Namespace,
    *,
    pinned_window_id: str | None = None,
    chosen: list[str] | None = None,
) -> int:
    routine = load_routine()
    tz = resolve_tz(routine)
    now = parse_iso(args.now, tz) if args.now else now_for(routine)
    state = load_state()
    if not state:
        print("ack: 今天还没有计划", file=sys.stderr)
        return 4

    if args.source == "external":
        if not args.date:
            print("ack: 外部回调必须带 --date（只允许结束当天该窗口）", file=sys.stderr)
            return 3
        if not args.event_id:
            print("ack: 外部回调必须带 --event-id（重复回调要幂等）", file=sys.stderr)
            return 3
    elif args.event_id:
        print("ack: --event-id 只能配合 --source external", file=sys.stderr)
        return 3

    if args.date:
        if not args.window:
            print("ack: --date 需要配合 --window", file=sys.stderr)
            return 3
        try:
            date.fromisoformat(args.date)
        except ValueError:
            print(f"ack: --date 应为 YYYY-MM-DD，收到 {args.date}", file=sys.stderr)
            return 3
        if state.get("planDate") != args.date:
            print(
                f"ack: 当前计划日期是 {state.get('planDate')}，不能按 {args.date} 结束窗口",
                file=sys.stderr,
            )
            return 4
        today = now.astimezone(tz).date().isoformat()
        if args.date != today:
            print(
                f"ack: 配置时区今天是 {today}，不能按 {args.date} 结束窗口",
                file=sys.stderr,
            )
            return 4

    if args.event_id:
        for w in state["windows"]:
            if w.get("ackEventId") != args.event_id:
                continue
            if args.window and w["id"] != args.window:
                print(
                    f"ack: 事件 {args.event_id} 已绑定到窗口 {w['id']}，不能改绑到 {args.window}",
                    file=sys.stderr,
                )
                return 4
            print(f"ack: 事件 {args.event_id} 已处理，跳过", file=sys.stderr)
            return 0

    snooze_min = getattr(args, "snooze", None)
    if snooze_min is None:
        # 用户原话若含改期短语，确定性解析成同日 snooze 分钟数（不走 LLM）：
        # 没识别出意图 → 普通 ack；识别出但跨日/无法解析 → 明确拒绝，不静默。
        # 显式 --snooze N 始终优先，PR #114 既有行为逐字节不变。
        # 惰性 import：tick 判定链路不得加载前端翻译层 / NLU。
        import rtc_reschedule

        reply = rtc_reschedule.parse_reply(getattr(args, "text", None), now, tz)
        if reply.intent:
            if reply.minutes is None:
                print(f"ack: {reply.reason}", file=sys.stderr)
                return 3
            snooze_min = reply.minutes
    if snooze_min is not None and snooze_min <= 0:
        print(f"ack: --snooze 必须是正整数分钟，收到 {snooze_min}", file=sys.stderr)
        return 3

    rev = int(state["rev"])
    cands = []
    for w in state["windows"]:
        start, end = datetime.fromisoformat(w["start"]), datetime.fromisoformat(w["end"])
        grace_end = end + timedelta(minutes=GRACE_MIN)
        if pinned_window_id is not None or args.window:
            # 重试时按首次选中的同一个 window id 重选，不允许漂移别的窗口（§4）
            if w["id"] != (pinned_window_id or args.window):
                continue
        else:
            same_day = state.get("planDate") == now.date().isoformat()
            if not (start <= now <= grace_end or (w["state"] in {"missed", "never_fired"} and same_day)):
                continue
        if w["state"] in {"acked", "delivered"}:
            # snooze 重复回调：已收口的目标窗口仍要能被幂等命中，不二次平移
            already_snoozed = snooze_min is not None and int(w.get("snoozeStep") or -1) == snooze_min
            if not already_snoozed:
                continue
        cands.append(w)

    if not cands:
        if pinned_window_id is not None:
            # 幂等守卫：并发写入者已把同一个窗口确认落地 → 视为成功，不重复 bump rev / 写 history
            pinned = next((w for w in state["windows"] if w["id"] == pinned_window_id), None)
            if pinned is not None and (
                (snooze_min is None and pinned.get("state") == "acked")
                or (snooze_min is not None and int(pinned.get("snoozeStep") or -1) == snooze_min)
            ):
                clear_ack_intent(pinned_window_id, str(state["planDate"]))
                print(f"ack: {pinned_window_id} 已确认，未重复写入", file=sys.stderr)
                return 0
        print("ack: 现在没有在响的提醒", file=sys.stderr)
        return 4

    # 自动挑选：ringing 优先，其次最近触发过的；不再按 start 最早挑
    hit = _ack_auto_pick(cands)
    if chosen is not None and not chosen:
        chosen.append(hit["id"])

    # 幂等守卫：同一窗口 + 同一天 + 同一 --snooze 值已生效 → 无副作用，不再平移/投递/留痕
    if snooze_min is not None and int(hit.get("snoozeStep") or -1) == snooze_min:
        clear_ack_intent(hit["id"], str(state["planDate"]))
        print(f"ack: {hit['id']} 已生效，未重复平移", file=sys.stderr)
        return 0

    if hit["state"] not in {"pending", "ringing", "missed", "never_fired"}:
        print(f"ack: {hit['id']} 当前状态 {hit['state']}，不改写", file=sys.stderr)
        return 4

    prior_hit = deepcopy(hit)

    if snooze_min is not None:
        # 只平移今天这一次的账本窗口；时刻表不动，其他日子由下次 plan 从时刻表重建。
        base_start = datetime.fromisoformat(hit["start"])
        base_end = datetime.fromisoformat(hit["end"])
        shifted_start = base_start + timedelta(minutes=snooze_min)
        shifted_end = base_end + timedelta(minutes=snooze_min)
        plan_day = date.fromisoformat(state["planDate"])
        if shifted_start.date() != plan_day or shifted_end.date() != plan_day:
            print(
                f"ack: --snooze {snooze_min} 分钟会跨出 {state['planDate']}，当天内不允许跨夜平移",
                file=sys.stderr,
            )
            return 3
        # 至少再响一次（#174 / #364）：新槽的有效结束点必须仍在 now 之后，
        # 否则平移到已过期的同日槽位会得到「退 0 但零投递、终态回 pending」的假成功。
        # 校验在改动 hit / 登记意图之前完成，拒绝时账本一字未改。
        effective_end = one_off_effective_end(hit, shifted_end)
        if effective_end <= now:
            print(
                f"ack: --snooze {snooze_min} 分钟后的新槽已过期（有效结束 {effective_end.isoformat()}）"
                "，无法保证至少再响一次",
                file=sys.stderr,
            )
            return 3
        hit["start"] = shifted_start.isoformat()
        hit["end"] = shifted_end.isoformat()
        hit["snoozeCount"] = int(hit.get("snoozeCount") or 0) + 1
        hit["snoozeMinutes"] = int(hit.get("snoozeMinutes") or 0) + snooze_min
        hit["snoozeStep"] = snooze_min
        hit["snoozedAt"] = now.isoformat()
        # 推迟即承诺「至少再响一次」（#174）：fireCount 保留不清零，若它已耗尽
        # 旧预算，due 会以「已达上限」跳过新槽，窗口一路静默到 missed——那是假成功。
        # 所以本次被接受的 snooze 把预算抬到 fireCount+1；没耗尽时不动它。
        # 幂等的重复回调在上面已提前返回，不会借这条路径反复抬高预算。
        hit["expectFires"] = max(int(hit.get("expectFires") or 1), int(hit.get("fireCount") or 0) + 1)

    if snooze_min is not None:
        # 推迟不是“确认完成”：新时刻仍要再响一次，所以回到 pending；
        # 已发生的投递证据（fireCount / ackedAt / 历史 / 审计）原样保留，不清零。
        hit["state"] = "pending"
    else:
        hit["state"] = "acked"
    hit["ackedAt"] = now.isoformat()
    # heredoc / PowerShell here-string 会带来尾随换行与 CRLF：归一化后再入账（#374）
    hit["ackText"] = str(args.text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if args.source:
        hit["ackSource"] = args.source
    if args.event_id:
        hit["ackEventId"] = args.event_id
    # 意图先行：所有校验通过后、写盘前先把确认请求落账；写盘成败都不抹掉（#83）。
    # 以账本日期为准：外部回调 --date 已在上面校验过与 planDate 一致。
    intent_day = str(state["planDate"])
    register_ack_intent(hit["id"], intent_day, now)
    state["rev"] = rev + 1
    # Conflict 冒泡给 cmd_ack 做有界重读重试；重试耗尽退 2 时意图保留，留给 due 核对（#83）。
    atomic_write(STATE, state, expected_rev=rev)

    # 账本已真正落地（确认完成 / snooze 成功平移）→ 意图落地，删掉记录。
    clear_ack_intent(hit["id"], intent_day)

    if snooze_min is not None:
        note = f"+{snooze_min} 分钟"
        if args.text:
            note = f"{note}；{args.text}"
        print(f"ack: {hit['id']} 已确认并推迟 {snooze_min} 分钟", file=sys.stderr)
        _record_history(state, routine, kind="snooze", window=hit["id"], note=note, ts=now)
        audit.record(
            "snooze",
            hit["id"],
            actor=audit.ACTOR_MODEL if args.source == "external" else audit.ACTOR_USER,
            source="ack:snooze",
            old={"window": prior_hit},
            new=_audit_state_change(state, hit),
            reason=f"snooze {snooze_min} 分钟",
            ts=now,
        )
    else:
        print(f"ack: {hit['id']} 已确认", file=sys.stderr)
        _record_history(state, routine, kind="ack", window=hit["id"], note=args.text, ts=now)
        audit.record(
            "ack",
            hit["id"],
            actor=audit.ACTOR_MODEL if args.source == "external" else audit.ACTOR_USER,
            source="ack",
            old={"window": prior_hit},
            new=_audit_state_change(state, hit),
            ts=now,
        )
    res = brief.sync_brief_block(routine, state, now)
    if res.startswith(("read-failed", "write-failed")):
        print(f"brief: AGENTS.md 同步失败（{res}）", file=sys.stderr)
    return 0


# ---------------------------------------------------------------- 清单打勾


def cmd_check(args: argparse.Namespace) -> int:
    """勾选 / 取消勾选清单里的某一项。

    stdout 保持为空：它由用户交互触发，不是定时任务，不该被投递出去。
    结果看退出码（0 成功），细节在 stderr。
    """
    routine = load_routine()
    tz = resolve_tz(routine)
    now = parse_iso(args.now, tz) if args.now else now_for(routine)
    state = load_state()
    if not state:
        print("check: 今天还没有计划", file=sys.stderr)
        return 4
    hit = None
    for w in state["windows"]:
        if args.window and w["id"] == args.window:
            hit = w
            break
    if hit is None:
        print(f"check: 没有匹配的窗口 {args.window}", file=sys.stderr)
        return 4
    items = hit.get("checklist") or []
    if not items:
        print("check: 该窗口没有清单", file=sys.stderr)
        return 4

    target = None
    for it in items:
        if args.item == it["id"] or args.item == it["label"]:
            target = it
            break
    if target is None:
        try:
            idx = int(args.item) - 1
            if 0 <= idx < len(items):
                target = items[idx]
        except ValueError:
            pass
    if target is None:
        print(f"check: 清单里没有「{args.item}」", file=sys.stderr)
        return 4

    prior_hit = deepcopy(hit)
    checked = set(hit.get("checked") or [])
    if args.undo:
        checked.discard(target["id"])
    else:
        checked.add(target["id"])
    hit["checked"] = sorted(checked)

    rev = int(state["rev"])
    state["rev"] = rev + 1
    # 全部打完 → 该窗口视为完成；但只有进行态能转 acked，
    # cancelled / missed / never_fired / skipped / delivered 等终态不能被 check 复活（#365）。
    if len(checked) == len(items) and not args.undo and hit.get("state") in {"pending", "ringing"}:
        hit["state"] = "acked"
        hit["ackedAt"] = now.isoformat()
    elif (
        args.undo
        and hit.get("state") == "acked"
        and len(checked) < len(items)
        and len(prior_hit.get("checked") or []) >= len(items)
    ):
        # 只有「清单全勾完」自动确认的窗口，撤销打勾才一起退回「没完成」；
        # 否则会留下「已确认但清单没勾完」的矛盾状态（审计 #8 的遗留问题）。
        # 显式 ack / complete 确认的窗口不带全勾标记，不能被撤销打勾误重开。
        hit["state"] = "pending"
        hit["ackedAt"] = None
    atomic_write(STATE, state, expected_rev=rev)
    _record_history(
        state,
        routine,
        kind="check",
        window=hit["id"],
        item=target["id"],
        note="undo" if args.undo else None,
        ts=now,
    )
    audit.record(
        "check",
        hit["id"],
        actor=audit.ACTOR_USER,
        source="check",
        old={"window": prior_hit},
        new=_audit_state_change(state, hit),
        reason="undo" if args.undo else None,
        ts=now,
    )
    verb = "已取消" if args.undo else "已打勾"
    print(f"check: {target['label']} {verb}（{len(checked)}/{len(items)}）", file=sys.stderr)
    return 0


# ---------------------------------------------------------------- 推迟改期

POSTPONE_REASON = "postponed"


# 账本与今天的关系分类。postpone 只允许动「今天」的账本；口径见 cmd_postpone
# 的陈旧账本分支（issue #87 第 2 条，方案 A）。换备选方案 B 时只改这一段分类与出口。
_LEDGER_CURRENT = "current"
_LEDGER_STALE = "stale"
_LEDGER_INVALID = "invalid"


def _classify_postpone_ledger_day(state: dict[str, Any], today_iso: str) -> str:
    """账本属于今天、更早一天，还是日期字段不可用。

    缺失/空账本由调用方按 None 处理，不进这里。
    """
    plan_date = state.get("planDate")
    if not isinstance(plan_date, str) or not plan_date:
        return _LEDGER_INVALID
    try:
        date.fromisoformat(plan_date)
    except ValueError:
        return _LEDGER_INVALID
    if plan_date > today_iso:
        return _LEDGER_INVALID
    if plan_date < today_iso:
        return _LEDGER_STALE
    return _LEDGER_CURRENT


def _is_postponed_today(window: dict[str, Any]) -> bool:
    """当天被 postpone 推迟的窗口。

    快照的 windows 是「剩余计划」：推迟的窗口从这里统一排除；它的执行结果仍
    留在 results / history，证据不抹（issue #87 第 3 条）。只认 postponed 原因，
    其它 skipped（停用 / 日期类型 / 过期等）保持可见。
    """
    return window.get("state") == "skipped" and window.get("missedReason") == POSTPONE_REASON


def _load_postpone_state(today_iso: str | None = None) -> dict[str, Any] | None:
    """Validate only ledger fields postpone consumes; leave other commands unchanged.

    传 `today_iso` 时连带校验 `planDate`：缺字段 / 非法日期 / 相对今天是未来的账本，
    在时刻表写入之前就拒绝，绝不被当成「昨天的旧账」静默放过（issue #87 第 2 条）。
    """
    state = load_state()
    if not state:
        return None
    rev = state.get("rev")
    try:
        if isinstance(rev, bool) or not isinstance(rev, (int, str)) or int(rev) < 0:
            raise ValueError
    except ValueError as e:
        raise Validation("ledger rev must be a nonnegative integer") from e
    windows = state.get("windows")
    if not isinstance(windows, list):
        raise Validation("ledger windows must be a list")
    for window in windows:
        if (
            not isinstance(window, dict)
            or not isinstance(window.get("id"), str)
            or not window["id"]
            or not isinstance(window.get("state"), str)
        ):
            raise Validation("ledger windows require string id and state fields")
    if today_iso is not None:
        plan_date = state.get("planDate")
        if not isinstance(plan_date, str) or not plan_date:
            raise Validation("ledger planDate must be a YYYY-MM-DD string")
        try:
            date.fromisoformat(plan_date)
        except ValueError as e:
            raise Validation("ledger planDate must be YYYY-MM-DD") from e
        if plan_date > today_iso:
            raise Validation("ledger planDate is in the future relative to today")
    return state


def cmd_postpone(args: argparse.Namespace) -> int:
    """把一个窗口推迟到目标日期。

    一次做完三件事：
      1. 时刻表的日期字段平移到目标日 —— 时刻（HH:MM）不动，所以是「同一时间」
      2. 今天已生成的那一次标为 skipped —— 否则今天仍会响
      3. 明天由 plan 从时刻表重新生成 —— 自动创建，不需要动任何定时任务

    stdout 保持为空：它由用户交互触发，不是定时任务，不该被投递出去。
    """
    gate = _handedit_gate(args)
    if gate is not None:
        return gate
    # 摘要先取，再读内容：这样「读取之后被改过」一定会被发现
    digest = file_digest(ROUTINE)
    routine = load_routine()
    tz = resolve_tz(routine)
    now = parse_iso(args.now, tz) if args.now else now_for(routine)
    today = now.date()

    defs = routine.get("alarmWindows") or []
    w = next((x for x in defs if x["id"] == args.window), None)
    if w is None:
        print(f"postpone: 时刻表里没有窗口 {args.window}", file=sys.stderr)
        return 4

    # --- 目标日期
    if args.to:
        try:
            target = date.fromisoformat(args.to)
        except ValueError:
            print(f"postpone: --to 应为 YYYY-MM-DD，收到 {args.to}", file=sys.stderr)
            return 3
    else:
        target = today + timedelta(days=1 if args.days is None else int(args.days))
    if target <= today:
        print(f"postpone: 目标日期 {target.isoformat()} 不晚于今天", file=sys.stderr)
        return 3

    # --- 目标日该窗口会不会被过滤掉（否则明天它根本不会响）
    kind = plan_kind(target, routine)
    allowed = w.get("dateTypes") or []
    if allowed and kind not in allowed:
        names = {"workday": "工作日", "weekend": "周末", "holiday": "节假日"}
        print(
            f"postpone: {target.isoformat()} 是{names.get(kind, kind)}，"
            f"而该窗口的 dateTypes 只在 {'/'.join(allowed)} 生效",
            file=sys.stderr,
        )
        return 3
    if (kind == "weekend" and routine.get("weekendAlarms") is False) or (
        kind == "holiday" and routine.get("holidayAlarms") is False
    ):
        print(
            f"postpone: {target.isoformat()} 是"
            f"{'周末' if kind == 'weekend' else '节假日'}，该日期类型被显式禁用",
            file=sys.stderr,
        )
        return 3

    vf = w.get("validFrom")
    vu = w.get("validUntil")
    due = w.get("dueDate")
    changes: dict[str, Any] = {}

    def _shift(d: str, delta: int) -> str:
        return (date.fromisoformat(d) + timedelta(days=delta)).isoformat()

    def _too_early(what: str) -> int:
        print(f"postpone: 目标日期早于当前的{what}，这是提前不是推迟", file=sys.stderr)
        return 3

    if due:
        # 倒计时窗口：目标日期 = 新的截止日。剩余天数由代码重算。
        old_due = date.fromisoformat(due)
        if target < old_due:
            return _too_early("截止日")
        changes["dueDate"] = target.isoformat()
        if vu and date.fromisoformat(vu) == old_due:
            changes["validUntil"] = target.isoformat()
    elif vf and vu:
        # 一次性窗口（validFrom == validUntil）或区间窗口
        old_from, old_to = date.fromisoformat(vf), date.fromisoformat(vu)
        if args.deadline:
            # 移动截止日：整体平移，时长不变
            if target < old_to:
                return _too_early("截止日")
            delta = (target - old_to).days
            changes["validUntil"] = target.isoformat()
            changes["validFrom"] = _shift(vf, delta)
        else:
            # 移动生效日：整体平移，时长不变
            if target < old_from:
                return _too_early("生效日")
            delta = (target - old_from).days
            changes["validFrom"] = target.isoformat()
            changes["validUntil"] = _shift(vu, delta)
    elif vf:
        # 只有生效日：整个窗口挪过去
        if target < date.fromisoformat(vf):
            return _too_early("生效日")
        changes["validFrom"] = target.isoformat()
    else:
        # 周期窗口（每天都响）：推迟 = 跳过今天这几天，之后照常
        skip = set(w.get("skipDates") or [])
        for i in range((target - today).days):
            skip.add((today + timedelta(days=i)).isoformat())
        changes["skipDates"] = sorted(skip)

    if not changes:
        print(f"postpone: {args.window} 无需改动", file=sys.stderr)
        return 0

    # 一次性窗口换了日期 = 同一事件的新版本：seq 要写回时刻表。
    # 否则中间隔几天不排它，窗口重新出现时 seq 又从 0 开始，
    # 日历会当成「从没更新过」（复现 #90 发现的 SEQUENCE 不涨）。
    if w.get("oneOff") and ({"validFrom", "validUntil", "dueDate"} & set(changes)):
        changes["seq"] = int(w.get("seq") or 0) + 1

    # Validate the ledger before committing any schedule change.
    try:
        _load_postpone_state(today.isoformat())
    except (OSError, Validation) as e:
        print(f"postpone: ledger preflight failed; schedule unchanged: {e}", file=sys.stderr)
        return 3

    def partial_failure(error: Exception) -> int:
        mode = " --deadline" if args.deadline else ""
        print(
            f"postpone: partially applied: schedule moved to {target.isoformat()}, "
            f"but today's state update could not be confirmed ({error}); "
            "today's occurrence may still fire. Inspect state/alarms.json and repair "
            "storage/state first, then retry the same explicit target: "
            f"postpone --window {args.window} --to {target.isoformat()}{mode}",
            file=sys.stderr,
        )
        return 3

    old_values = {k: (k in w, w.get(k)) for k in changes}
    prior_routine = deepcopy(w)

    # --- 1. 改时刻表（先改这个：明天有没有提醒取决于它）
    for k, v in changes.items():
        w[k] = v
    try:
        post_digest = _write_routine(routine, digest)
    except Conflict as e:
        print(f"postpone: 时刻表已被改动（{e}），未写入", file=sys.stderr)
        return 2
    audit.record(
        "postpone",
        args.window,
        actor=audit.ACTOR_USER,
        source="postpone",
        old=prior_routine,
        new=deepcopy(w),
        reason=f"to {target.isoformat()}",
        ts=now,
    )

    # Reload after the routine commit: plan/due may have created or changed the ledger.
    try:
        state = _load_postpone_state(today.isoformat())
    except (OSError, Validation) as e:
        return partial_failure(e)

    # --- 2. 今天这一次不再响
    # 账本必须属于今天才允许改当日条目：更早一天的旧账连 occurrence 带它那天的快照
    # 都原样保留，不能把昨天的记录改成 skipped（issue #87 第 2 条）。
    # 没有当日账本时明确记为 no_ledger：只改时刻表，不碰 occurrence / 快照 / 历史，
    # stderr 必须说清楚「未更新任何当日 occurrence」（issue #87 第 2 条审计建议）。
    outcome = "no_ledger" if state is None else "not_planned"
    history_error: Exception | None = None
    prior_hit: dict[str, Any] | None = None
    ledger_day = (
        _classify_postpone_ledger_day(state, today.isoformat()) if state is not None else _LEDGER_CURRENT
    )
    if state is not None and ledger_day == _LEDGER_STALE:
        outcome = "stale_ledger"
    if state is not None and ledger_day == _LEDGER_CURRENT:
        srev = int(state["rev"])
        hit = next((x for x in state.get("windows", []) if x["id"] == args.window), None)
        if hit is None:
            outcome = "not_planned"
        elif hit["state"] in {"pending", "ringing"}:
            prior_hit = deepcopy(hit)
            hit["state"] = "skipped"
            hit["missedAt"] = now.isoformat()
            hit["missedReason"] = POSTPONE_REASON
            # 倒计时窗口：缓存里的截止日也要跟着改，否则今天的文案还写「最后一天」
            if "dueDate" in changes:
                hit["dueDate"] = changes["dueDate"]
            state["rev"] = srev + 1
            try:
                atomic_write(STATE, state, expected_rev=srev)
            except (OSError, Validation, ValueError, TypeError, AttributeError) as e:
                # A competing malformed replacement can fail the writer's rev read.
                return partial_failure(e)
            except Conflict as e:
                # 回滚时刻表：宁可今天照响，也不要明天没有。
                # 守卫必须是「本次第 1 步写入的那个版本」(post_digest)：
                # 推迟前的 digest 必然不匹配（回滚永远失败），回滚时重读的
                # 当前值又会把别人的并发改动当成自己的基线而覆盖掉。
                for k, (present, val) in old_values.items():
                    if present:
                        w[k] = val
                    else:
                        w.pop(k, None)
                try:
                    _write_routine(routine, post_digest)
                    audit.record(
                        "postpone",
                        args.window,
                        actor=audit.ACTOR_USER,
                        source="postpone:rollback",
                        old=prior_routine,
                        new=deepcopy(w),
                        reason="状态冲突回滚时刻表",
                        ts=now,
                    )
                except Conflict as rb_err:
                    # 部分应用（退出码 3，与「校验失败」共用 3，但语义不同）：
                    # 时刻表已成功推迟到 {target}，但今日状态因并发编辑回滚失败、
                    # 未更新——今日这一轮仍可能再响一次。
                    # 恢复：直接重跑同一条 postpone（时刻表已是目标日、幂等），
                    # 或对今日该窗口执行 ack/cancel 收口。诊断已在 stderr 点名冲突。
                    print(
                        f"postpone: 状态冲突（{e}），回滚被拒（{rb_err}）——"
                        f"部分应用：时刻表已推迟到 {target.isoformat()}，"
                        f"今日状态未更新；恢复：重跑同一条 postpone，"
                        f"或对今日该窗口 ack/cancel",
                        file=sys.stderr,
                    )
                    return 3
                print(f"postpone: 状态冲突（{e}），已回滚，未推迟", file=sys.stderr)
                return 2
            # The state write succeeded. A later audit error cannot undo that fact.
            outcome = "skipped"
            try:
                _record_history(
                    state,
                    routine,
                    kind="postpone",
                    window=args.window,
                    note=f"{args.to} <- {state.get('planDate')}",
                    ts=now,
                )
            except (OSError, Validation, ValueError, TypeError, AttributeError) as e:
                history_error = e
            audit.record(
                "postpone",
                args.window,
                actor=audit.ACTOR_USER,
                source="postpone:state",
                old={"window": prior_hit},
                new=_audit_state_change(state, hit),
                reason=outcome,
                ts=now,
            )
        else:
            outcome = "already_fired"

    # --- 3. 今天的快照同步：被跳过的那一次不再出现在当天安排里
    snapshot_error: OSError | None = None
    if outcome == "skipped":
        # skipped 只在「今天有计划且该窗口还在跑」时才出现
        assert state is not None
        try:
            rest = [x for x in state.get("windows", []) if not _is_postponed_today(x)]
            write_schedule_snapshot(
                schedule_snapshot(
                    routine,
                    state.get("planKind", "workday"),
                    rest,
                    state["planDate"],
                    now.isoformat(),
                    results=existing_snapshot_results(state["planDate"]),
                )
            )
        except OSError as e:
            snapshot_error = e
            print(f"postpone: 快照更新失败 {e}", file=sys.stderr)

    if history_error is not None:
        snapshot_status = (
            f"snapshot update failed ({snapshot_error})" if snapshot_error else "snapshot synchronized"
        )
        print(
            "postpone: partially applied: schedule moved and state committed as skipped; "
            f"history update failed ({history_error}); {snapshot_status}. "
            "Inspect and repair history/snapshot storage; verify the committed ledger "
            "before recovery. Repeating postpone alone does not repair missing history.",
            file=sys.stderr,
        )
        return 3

    stale_date = state.get("planDate") if state is not None else "?"
    notes = {
        "skipped": "今天这一次已跳过",
        "already_fired": "今天这一轮已经结束，明天会再提醒一次",
        "not_planned": "今天没有这一次的计划，明天第一次响",
        "no_ledger": ("没有当日账本，未更新任何当日 occurrence；仅调整时刻表，不隐式跑 plan、不造历史"),
        "stale_ledger": (
            f"今日账本还是 {stale_date} 的旧账，未改动当日条目；时刻表已调整，等 plan 生成今天的安排"
        ),
    }
    print(
        f"postpone: {args.window} → {target.isoformat()}（同一时刻），{notes[outcome]}",
        file=sys.stderr,
    )
    return 0


# ---------------------------------------------------------------- 取消 / 完成 / 停用

CANCELLED_REASON = "cancelled"

# 撤销今天那次取消的审计动作名。痕迹直接复用审计流里账本侧 cancel 事件的
# old.window 快照，不另造一份撤销底稿（见 docs/behavior-contract.md §5d）。
CANCEL_UNDO_ACTION = "cancel-undo"

# 撤销恢复时保持现状的身份字段：plan 分配之后不许改写（日历 UID 与版本号）。
_CANCEL_UNDO_KEEP_KEYS = frozenset({"id", "ocid", "seq"})


def _cancel_trace_day(event: dict[str, Any], tz: tzinfo) -> str | None:
    """把审计事件时间戳换算成运行时区下的日历日（YYYY-MM-DD）；坏时间戳返回 None。"""
    stamp = event.get("ts")
    if not isinstance(stamp, str):
        return None
    try:
        dt = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(tz).date().isoformat()


def _find_cancel_trace(
    events: list[dict[str, Any]], wid: str, today_iso: str, tz: tzinfo
) -> tuple[str, dict[str, Any] | None]:
    """找该窗口最近一次账本侧 cancel 痕迹，供撤销恢复取取消前快照。

    只认 ``source="cancel"`` 的账本侧事件：时刻表侧 ``cancel:routine`` 不带运行时
    快照；``disable`` 的账本侧事件 ``source="disable"``，不能拿来复活被永久停用的
    窗口。返回 ``(status, snapshot)``，status ∈ ``found`` / ``expired`` / ``absent``。
    """
    expired: dict[str, Any] | None = None
    for event in reversed(events):
        if event.get("action") != "cancel" or event.get("target") != wid:
            continue
        if event.get("source") != "cancel":
            continue
        old = event.get("old")
        if not isinstance(old, dict) or not isinstance(old.get("window"), dict):
            continue
        snap = old["window"]
        if "state" not in snap or "fireCount" not in snap:
            continue
        day = _cancel_trace_day(event, tz)
        if day == today_iso:
            return "found", snap
        if expired is None:
            expired = event
    if expired is not None:
        old = expired.get("old")
        snap = old.get("window") if isinstance(old, dict) else None
        return "expired", snap if isinstance(snap, dict) else None
    return "absent", None


def _restore_window_from_trace(hit: dict[str, Any], snapshot: dict[str, Any]) -> None:
    """按取消前快照还原窗口运行时字段；身份字段（id / ocid / seq）保持现状不动。

    快照里没有的取消痕迹字段（cancelledAt / missedAt / missedReason）一并清掉，
    不能留在还原后的窗口上冒充取消状态。
    """
    for key, value in snapshot.items():
        if key in _CANCEL_UNDO_KEEP_KEYS:
            continue
        hit[key] = deepcopy(value)
    for stale in ("cancelledAt", "missedAt", "missedReason"):
        if stale not in snapshot:
            hit.pop(stale, None)


def _write_routine(routine: dict[str, Any], digest: str | None) -> str:
    """写时刻表。内容摘要做守卫——routines.json 是人会手改的文件。

    写完必须顺手盖章（摘要 + 底稿副本）。盖章漏了，下一次 plan 就会把程序
    自己的改动当成「有人手改」来报警，手改真发生时反倒没人信了。
    返回本次写出的内容摘要，供调用方在回滚时当守卫用。

    手改闸门（#384）：印章对不上的文件，atomic_write 在锁内抛 Validation（退出 3），
    不把手改内容静默当成新基线；显式带 ``--force-handedit`` 由命令入口先重新盖章。
    """
    return atomic_write(ROUTINE, routine, expected_rev=None, expected_digest=digest)


def _commit_routine_then_state(
    prior_routine: dict[str, Any],
    routine: dict[str, Any],
    digest: str | None,
    state: dict[str, Any],
    state_rev: int,
    *,
    label: str,
) -> int | None:
    """两文件命令的提交顺序：先写时刻表，再写账本；账本写入失败时尝试以摘要守卫回滚时刻表。

    时刻表和账本是两个文件，没有跨文件事务。先写账本再写时刻表的话，第二个
    写失败会留下「今天已确认、但以后照常提醒」的半截状态，而用户只看到一句
    「状态冲突」。这里按 postpone 的口径做补偿；回滚被并发编辑或 I/O 错误阻止时明确报告部分生效。
    成功返回 None，失败返回退出码。
    """
    try:
        post_digest = _write_routine(routine, digest)
    except Conflict as e:
        print(f"{label}: 时刻表冲突（{e}），本次修改未生效", file=sys.stderr)
        return 2
    ledger_published = False

    def mark_published() -> None:
        nonlocal ledger_published
        ledger_published = True

    try:
        atomic_write(STATE, state, expected_rev=state_rev, on_published=mark_published)
    except (Conflict, Validation, OSError) as e:
        if ledger_published:
            print(
                f"{label}: 时刻表与账本已写入，但写入后清理失败（{e}）；未回滚。请核对两文件，勿直接重复执行",
                file=sys.stderr,
            )
            return 3
        failure_code = 2 if isinstance(e, Conflict) else 3
        try:
            _write_routine(prior_routine, post_digest)
        except (Conflict, Validation, OSError) as rollback_error:
            print(
                f"{label}: 账本写入失败（{e}）；修改可能部分生效：时刻表回滚失败"
                f"（{rollback_error}）。请核对 routines.json 与 alarms.json，确认后再重试",
                file=sys.stderr,
            )
            return 3
        if isinstance(e, OSError):
            print(
                f"{label}: 账本写入失败（{e}），时刻表已回滚；操作可能部分生效，请核对 alarms.json 后再重试",
                file=sys.stderr,
            )
        else:
            print(f"{label}: 账本写入失败（{e}），本次修改未生效（时刻表已回滚）", file=sys.stderr)
        return failure_code
    return None


# ---------------------------------------------------------------- 手改探测
# 为什么要这个：技能里写着「绝不手改 routines.json」，但那是**文字约束**。
# 弱模型会照着技能里给的 JSON 模板直接写文件（实机就这样把 4 个默认窗口
# 换成了 1 个自己编的），而文字约束拦不住它。这里给一条**可验证**的约束：
# 程序每次写完都记一份摘要，下次 plan 发现摘要对不上，就说明这文件被
# RTC 之外的东西改过——备份原件 + 当场说出来。不阻断提醒，但不再沉默。
# 发布前复盘（#384）补第二道闸：摘要对不上的文件，写命令不能静默当成新基线
# 继续写——默认退 3，显式带 --force-handedit 才重新盖章并放行。

ROUTINE_SEAL = "routine-seal.json"

BACKUP_DIR = "backups"


def seal_path() -> Path:
    return WORKSPACE / "state" / ROUTINE_SEAL


HANDEDIT_OK = "ok"
HANDEDIT_MISSING = "missing"
HANDEDIT_PENDING = "handedit"


def handedit_status() -> str:
    """时刻表相对印章的状态：ok / missing / handedit。

    先判 ``ROUTINE.exists()``：文件缺失是「找不到时刻表」，不能拿
    ``file_digest`` 的 None 与印章摘要比对，误报成「被 RTC 之外的东西改过」。
    没有印章（新工作区 / 老版本）时不算手改——首次 plan 会补盖。
    """
    if not ROUTINE.exists():
        return HANDEDIT_MISSING
    try:
        if not seal_path().exists():
            return HANDEDIT_OK
        seal = load_json(seal_path())
        want = seal.get("digest") if isinstance(seal, dict) else None
    except (Validation, ValueError, TypeError, OSError, AttributeError):
        return HANDEDIT_OK
    if not want:
        return HANDEDIT_OK
    try:
        got = file_digest(ROUTINE)
    except OSError:
        got = None
    if got is None:
        return HANDEDIT_MISSING
    return HANDEDIT_PENDING if got != str(want) else HANDEDIT_OK


def handedit_pending() -> bool:
    """routines.json 自上次程序写出后是否被外部改过（不含文件缺失）。"""
    return handedit_status() == HANDEDIT_PENDING


_HANDEDIT_REFUSAL = (
    "rules/routines.json 被 RTC 之外的东西改过（与上次程序写出的摘要对不上）；"
    "确认以手改内容为准请加 --force-handedit（会先重新盖章），"
    "否则先从 state/backups/routines.program-last.json 恢复"
)


def _routine_missing_refusal() -> str:
    return f"找不到时刻表 {ROUTINE}；请先恢复（例如从 state/backups/routines.program-last.json 复制回来）"


def _handedit_gate(args: argparse.Namespace) -> int | None:
    """写时刻表前的显式闸门（#384）：手改未确认或时刻表缺失 → 退 3。

    返回 None 表示放行：时刻表存在且没手改，或带了 --force-handedit（先把当前
    内容重新盖章）。时刻表缺失时即便带 --force-handedit 也不放行，避免给不
    存在的文件盖章后继续写。
    """
    status = handedit_status()
    if status == HANDEDIT_MISSING:
        print(f"校验失败：{_routine_missing_refusal()}", file=sys.stderr)
        return 3
    if status != HANDEDIT_PENDING:
        return None
    if getattr(args, "force_handedit", False):
        seal_routine()
        return None
    print(f"校验失败：{_HANDEDIT_REFUSAL}", file=sys.stderr)
    return 3


def seal_routine(digest: str | None = None) -> None:
    """记下「程序最后一次写出的 routines.json 长什么样」。

    除了摘要，还留一份内容副本：手改把文件写坏时，至少还有一份能照着修的底稿。
    写入路径在 atomic_write 持有 ROUTINE 独占锁期间调用，摘要、窗口数与
    底稿副本因此来自同一次写入；若摘要已落后于磁盘则直接放弃盖章。
    """
    if not ROUTINE.exists():
        return  # 文件不存在时不盖 digest=None 的空印章
    try:
        current = file_digest(ROUTINE)
        if digest is not None and current != digest:
            return
        data = {
            "digest": current,
            "windows": len((load_json(ROUTINE) or {}).get("alarmWindows") or []),
            "at": rtc_clock.now().astimezone().isoformat(timespec="seconds"),
        }
        p = seal_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
        last = WORKSPACE / "state" / BACKUP_DIR / "routines.program-last.json"
        last.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROUTINE, last)
    except (OSError, ValueError, TypeError):
        pass  # 印章写不进去不影响提醒本身


def audit_routine(routine: dict[str, Any]) -> list[str]:
    """时刻表被程序之外的东西改过吗？返回要报告给人的行（正常时为空）。"""
    if not ROUTINE.exists():
        return []  # 缺失是「找不到时刻表」，由 load_routine 报，不误报成外部篡改
    try:
        if not seal_path().exists():
            seal_routine()
            return []
        seal = load_json(seal_path())
        want = seal.get("digest")
        was = seal.get("windows")
    except (Validation, ValueError, TypeError, OSError, AttributeError):
        seal_routine()
        return []

    got = file_digest(ROUTINE)
    if want and got == want:
        return []

    now_windows = len(routine.get("alarmWindows") or [])
    backup = None
    try:
        bdir = WORKSPACE / "state" / BACKUP_DIR
        bdir.mkdir(parents=True, exist_ok=True)
        stamp = rtc_clock.now().astimezone().strftime("%Y%m%d-%H%M%S")
        backup = bdir / f"routines.handedit-{stamp}.json"
        shutil.copyfile(ROUTINE, backup)
    except OSError:
        backup = None

    msg = (
        f"⚠️ {ROUTINE.name} 被 RTC 之外的东西改过"
        f"（上次程序写出 {was if was is not None else '?'} 个窗口，现在是 {now_windows} 个）"
    )
    if backup:
        msg += f"；原件已备份到 {backup}"
    msg += "。改时刻表请用 set-time / postpone / disable 命令，别手写 JSON。"
    return [msg]


def _prune_expired_oneoffs(routine: dict[str, Any], today: str) -> list[str]:
    """删掉已经过期的一次性提醒条目，返回被删的 id。

    一次性窗口只存在于 validFrom~validUntil 那一天，过期后既不会再响、也不会
    自己消失——不清理就会一直躺在 routines.json 里（实机上还留着 11-14 的那条）。
    只认「oneOff 且 validUntil 早于今天」；周期窗口、倒计时窗口一律不碰。
    """
    defs = routine.get("alarmWindows") or []
    dead_ids = {
        w["id"] for w in defs if w.get("oneOff") and (w.get("validUntil") or w.get("validFrom") or "") < today
    }
    if not dead_ids:
        return []
    routine["alarmWindows"] = [w for w in defs if w.get("id") not in dead_ids]
    return sorted(dead_ids)


def _find_window(routine: dict[str, Any], wid: str) -> dict[str, Any] | None:
    for w in routine.get("alarmWindows", []) or []:
        if w["id"] == wid:
            return cast(dict[str, Any], w)
    return None


def _mark_state(state: dict[str, Any] | None, wid: str, new_state: str, now: datetime, reason: str) -> str:
    """把今天 state 里某个窗口改成给定终态。返回结果标记。"""
    if not state:
        return "not_planned"
    hit = next((w for w in state.get("windows", []) if w["id"] == wid), None)
    if hit is None:
        return "not_planned"
    if hit["state"] in {"acked", "delivered", "cancelled"}:
        return "already_final"
    if new_state == "cancelled":
        hit["state"] = "cancelled"
        hit["cancelledAt"] = now.isoformat()
        hit["missedAt"] = now.isoformat()
        hit["missedReason"] = reason
    elif new_state == "acked":
        hit["state"] = "acked"
        hit["ackedAt"] = now.isoformat()
        hit["ackText"] = reason or ""
        hit["missedAt"] = None
        hit["missedReason"] = None
    return "changed"


def cmd_set_time(args: argparse.Namespace) -> int:
    """改窗口的起止时刻（HH:MM）。只写时刻表，下次 plan 生效（默认次日）。

    stdout 保持为空：由用户交互触发，不是定时任务，不该被投递出去。
    改的是「时刻」不是「日期」，不会改变今天已经生成的窗口。
    """
    gate = _handedit_gate(args)
    if gate is not None:
        return gate
    digest = file_digest(ROUTINE)
    routine = load_routine()
    defs = routine.get("alarmWindows") or []
    w = next((x for x in defs if x["id"] == args.window), None)
    if w is None:
        print(f"set-time: 时刻表里没有窗口 {args.window}", file=sys.stderr)
        return 4

    def parse_hhmm(s: str, what: str) -> time | None:
        try:
            h, m = (int(x) for x in s.split(":"))
            if not (0 <= h <= 23 and 0 <= m <= 59):
                raise ValueError
            return time(h, m)
        except ValueError:
            print(f"set-time: --{what} 应为 HH:MM，收到 {s}", file=sys.stderr)
            return None

    start = parse_hhmm(args.start, "start")
    if start is None:
        return 3
    end: time | None
    if args.end is None:
        try:
            end = _window_bounds(w)[1]
        except Validation as e:
            print(f"set-time: 现有窗口 {args.window} 的 end 读不出来：{e}", file=sys.stderr)
            return 3
    else:
        end = parse_hhmm(args.end, "end")
        if end is None:
            return 3

    if end <= start:
        print(f"set-time: end ({args.end or w['end']}) 必须晚于 start ({args.start})", file=sys.stderr)
        return 3

    prior_w = deepcopy(w)
    w["start"] = args.start
    if args.end is not None:
        w["end"] = args.end

    # 窗口长度变化 -> 重算 expectFires（与 plan 的算术校验保持一致）；
    # 组提醒的次数是显式预算，改时刻不该按跨度反推覆盖掉。
    fixed_once = bool(
        w.get("dueDate")
        or w.get("oneOff")
        or w.get("repeatGroup")
        or ((w.get("checklist") or []) and not _checklist_repeats(w))
    )
    if not fixed_once:
        w["expectFires"] = expect_fires(start, end, int(w["intervalMin"]))

    try:
        _write_routine(routine, digest)
    except Conflict as e:
        print(f"set-time: 时刻表已被改动（{e}），未写入", file=sys.stderr)
        return 2
    audit.record(
        "set-time",
        args.window,
        actor=audit.ACTOR_USER,
        source="set-time",
        old=prior_w,
        new=deepcopy(w),
    )
    print(
        f"set-time: {args.window} 改为 {args.start}"
        + (f"–{args.end}" if args.end else "")
        + "，下次 plan 生效（默认次日）",
        file=sys.stderr,
    )
    return 0


def _parse_hhmm(value: str, what: str) -> time | None:
    try:
        h, m = (int(x) for x in value.split(":"))
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError
        return time(h, m)
    except ValueError:
        print(f"add-window: --{what} 应为 HH:MM，收到 {value}", file=sys.stderr)
        return None


def _parse_by_month_day(values: list[str]) -> tuple[list[int], str | None]:
    """把 `--by-month-day` 的多次取值 / 逗号写法统一成排序去重的 int 数组。

    `--by-month-day 1 --by-month-day 15` 与 `--by-month-day 1,15` 等价；
    全角逗号也认（用户从聊天里复制过来常常是「1，15」）。
    解析完为空 = 用户显式说「不限制」，返回空数组，由调用方按未设置处理。
    返回 `(数组, 错误说明)`；错误说明非 None 时数组为空、调用方应退 3。
    """
    days: set[int] = set()
    for raw in values:
        for token in str(raw).replace("，", ",").split(","):
            token = token.strip()
            if not token:
                continue
            try:
                n = int(token)
            except ValueError:
                return [], f"--by-month-day 只接受 1–31 的整数，收到 {token!r}"
            if not 1 <= n <= 31:
                return [], f"--by-month-day 只接受 1–31 的日期，收到 {n}"
            days.add(n)
    return sorted(days), None


def cmd_add_window(args: argparse.Namespace) -> int:
    """新增或更新一个周期窗口；写入走 digest 守卫 + 统一印章。

    只改 rules/routines.json，不碰 state/alarms.json。默认下次 plan 生效；
    `--dry-run` 只打印将要写入的窗口，不落盘。

    `--oneoff` 把窗口标成一次性（当天只响一次、expectFires 固定 1）；再配
    `--date YYYY-MM-DD` 就等价于「只在这一天生效」——这是「明天 9 点提醒我」
    这类一句话诉求的最短路径，日期不该混进 `--start`。
    """
    if not args.dry_run:
        gate = _handedit_gate(args)
        if gate is not None:
            return gate
    digest = file_digest(ROUTINE)
    # dry-run 是「预览」，必须是纯只读：时刻表坏了就直说，不能借自愈顺手改文件。
    # 否则用户以为只是看一眼，磁盘上的 routines.json / 印章 / 备份已经变了。
    routine = load_routine(read_only=bool(args.dry_run))
    defs = routine.get("alarmWindows") or []
    idx = next((i for i, x in enumerate(defs) if x.get("id") == args.id), None)

    if idx is not None and not args.update:
        print(f"add-window: 窗口 {args.id} 已存在；要改它请加 --update", file=sys.stderr)
        return 4
    if idx is None and args.update:
        print(f"add-window: 窗口 {args.id} 不存在，--update 不能凭空创建", file=sys.stderr)
        return 4

    prior_w = deepcopy(defs[idx]) if idx is not None else None
    w = dict(defs[idx]) if idx is not None else {"id": args.id}
    if args.label is not None:
        w["label"] = args.label
    if args.start is not None:
        w["start"] = args.start
    if args.end is not None:
        w["end"] = args.end
    if args.interval is not None:
        w["intervalMin"] = args.interval
    if args.ack:
        w["ackHints"] = list(args.ack)
    if getattr(args, "ack_policy", None) is not None:
        w["ackPolicy"] = args.ack_policy
    if getattr(args, "checklist", None) is not None:
        # 清单只能走命令写入：手改 routines.json 会触发 handedit 告警（#147）。
        w["checklist"] = [str(x).strip() for x in args.checklist if str(x).strip()]
    if getattr(args, "checklist_repeat", False):
        w["checklistRepeat"] = True
    if getattr(args, "checklist_once", False):
        w.pop("checklistRepeat", None)
    if w.get("checklistRepeat") and not (w.get("checklist") or []):
        print("add-window: --checklist-repeat 必须同时给 --checklist", file=sys.stderr)
        return 3
    repeat = getattr(args, "repeat", None)
    if repeat is not None:
        if repeat < 1:
            print("add-window: --repeat 必须是 ≥1 的整数", file=sys.stderr)
            return 3
        if w.get("oneOff") or getattr(args, "oneoff", False):
            print("add-window: --repeat 不能配 --oneoff（一次性窗口只响一次）", file=sys.stderr)
            return 3
        if w.get("checklist") or w.get("checklistRepeat"):
            print("add-window: --repeat 暂不支持清单窗口（#147 清单分支），请二选一", file=sys.stderr)
            return 3
        if getattr(args, "date", None) is not None:
            print("add-window: --repeat 不能配 --date（--date 只服务 --oneoff）", file=sys.stderr)
            return 3
    if args.format is not None:
        if args.format == "none":
            w.pop("format", None)
        else:
            w["format"] = args.format
    if args.valid_from is not None:
        w["validFrom"] = args.valid_from
    if args.valid_until is not None:
        w["validUntil"] = args.valid_until
    if getattr(args, "date_types", None) is not None:
        raw_dt = str(args.date_types).strip()
        parts = [x.strip() for x in raw_dt.split(",") if x.strip()]
        bad = [x for x in parts if x not in {"workday", "weekend", "holiday"}]
        if bad:
            print(
                f"add-window: --date-types 只接受 workday,weekend,holiday（收到 {raw_dt}）",
                file=sys.stderr,
            )
            return 3
        if parts:
            w["dateTypes"] = parts
        else:
            w.pop("dateTypes", None)
    if getattr(args, "oneoff", False):
        w["oneOff"] = True
    # 每月固定日（#185）：`--by-month-day 1` = 每月 1 号；与有效期/日期类型叠加。
    # 与一次性提醒互斥——一次性的身份就是「那一天」，月规则在它身上没有意义。
    if getattr(args, "by_month_day", None) is not None:
        month_days, why = _parse_by_month_day(args.by_month_day)
        if why:
            print(f"add-window: {why}", file=sys.stderr)
            return 3
        if month_days and (w.get("oneOff") or getattr(args, "oneoff", False)):
            print("add-window: --by-month-day 不能配 --oneoff（一次性窗口只活一天）", file=sys.stderr)
            return 3
        if month_days and getattr(args, "date", None) is not None:
            print("add-window: --by-month-day 不能配 --date（--date 只服务 --oneoff）", file=sys.stderr)
            return 3
        if month_days:
            w["byMonthDay"] = month_days
        else:
            # 空值 = 显式取消月规则（--update 时把旧字段清掉，否则它永远生效）
            w.pop("byMonthDay", None)
    # 「明天 9 点提醒我」这种一句话诉求：--oneoff + --date 就是它的最短写法。
    # 日期只能落到 validFrom/validUntil，绝不能混进 --start（那是 #80 的现场事故）。
    if getattr(args, "date", None) is not None:
        text = str(args.date).strip()
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
            print(f"add-window: --date 必须是 YYYY-MM-DD（带短横线），收到 {text}", file=sys.stderr)
            return 3
        try:
            date.fromisoformat(text)
        except ValueError:
            print(f"add-window: --date 不是有效日期：{text}", file=sys.stderr)
            return 3
        if not w.get("oneOff"):
            print(
                "add-window: --date 只能配 --oneoff（那天只响一次）；"
                "要限定一段日期请用 --valid-from / --valid-until",
                file=sys.stderr,
            )
            return 3
        w["validFrom"] = text
        w["validUntil"] = text

    for key in ("label", "start", "end", "intervalMin"):
        if not w.get(key):
            if key == "intervalMin" and w.get("oneOff"):
                # 一次性窗口的间隔没有意义（expectFires 固定 1），别逼调用方瞎填一个数
                w["intervalMin"] = 1
                continue
            print(f"add-window: 新窗口缺少 --{key}", file=sys.stderr)
            return 3

    start = _parse_hhmm(str(w["start"]), "start")
    end = _parse_hhmm(str(w["end"]), "end")
    if start is None or end is None:
        return 3
    if end <= start:
        print(f"add-window: end ({w['end']}) 必须晚于 start ({w['start']})", file=sys.stderr)
        return 3

    interval = int(w["intervalMin"])
    if interval <= 0:
        print("add-window: --interval 必须是正整数", file=sys.stderr)
        return 3
    # 一次性 / 倒计时 / 旧清单窗口每天只响一次，expectFires 由类型固定为 1；
    # 显式 checklistRepeat=true 的清单窗口才按 start/end/interval 算（#147）。
    fixed_once = bool(
        w.get("oneOff") or w.get("dueDate") or ((w.get("checklist") or []) and not _checklist_repeats(w))
    )
    if repeat is not None:
        # 组提醒：次数是显式预算，间隔由 --interval 给；校验 N 次能排进窗口跨度。
        span = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
        if (repeat - 1) * interval > span:
            print(
                f"add-window: --repeat {repeat} 次 × --interval {interval} 分钟排不进 {span} 分钟的窗口跨度",
                file=sys.stderr,
            )
            return 3
        w["repeatGroup"] = True
        computed = repeat
    else:
        computed = 1 if fixed_once else expect_fires(start, end, interval)
    if args.expect_fires is not None and int(args.expect_fires) != computed:
        why = "一次性/倒计时/清单窗口固定为 1" if fixed_once else f"应为 {computed}"
        print(
            f"add-window: --expect-fires={args.expect_fires} 与窗口类型不符（{why}）",
            file=sys.stderr,
        )
        return 3
    w["expectFires"] = computed

    for key in ("validFrom", "validUntil"):
        if w.get(key):
            text = str(w[key]).strip()
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
                print(
                    f"add-window: --{key} 必须是 YYYY-MM-DD（带短横线）；"
                    f"紧凑写法 {text} 存进去后排程按字符串比较，窗口会认不出来",
                    file=sys.stderr,
                )
                return 3
            try:
                date.fromisoformat(text)
            except ValueError:
                print(f"add-window: --{key} 不是有效日期：{text}", file=sys.stderr)
                return 3
            w[key] = text
    if w.get("validFrom") and w.get("validUntil") and w["validFrom"] > w["validUntil"]:
        print("add-window: validFrom 不能晚于 validUntil", file=sys.stderr)
        return 3

    # 规范要求 ackHints 必填；省略 --ack 时写显式合法默认，别让候选配置带着洞过门。
    if not w.get("ackHints"):
        w["ackHints"] = ["知道了"]

    active_formats = {
        str(x.get("format"))
        for x in defs
        if x.get("id") != args.id and not x.get("disabled") and x.get("format")
    }
    # 候选窗口自己若是停用状态，就不参与「早报二选一」——它今天本来就不会响。
    if w.get("format") and not w.get("disabled"):
        active_formats.add(str(w["format"]))
    if "report" in active_formats and "report-fallback" in active_formats:
        print(
            "add-window: report 与 report-fallback 只能二选一，不能同时启用",
            file=sys.stderr,
        )
        return 3

    if args.dry_run:
        print(json.dumps(w, ensure_ascii=False, indent=2))
        return 0

    if idx is None:
        defs.append(w)
    else:
        defs[idx] = w
    routine["alarmWindows"] = defs
    try:
        _write_routine(routine, digest)
    except Conflict as e:
        print(f"add-window: 时刻表已被改动（{e}），未写入", file=sys.stderr)
        return 2
    audit.record(
        "edit" if idx is not None else "add",
        args.id,
        actor=audit.ACTOR_USER,
        source="add-window",
        old=prior_w,
        new=deepcopy(w),
    )
    print(
        f"add-window: {args.id} 已写入（{w['start']}–{w['end']}，每 {interval} 分钟，"
        f"共 {computed} 次）"
        + (
            "；只在每月 " + "、".join(str(x) for x in w["byMonthDay"]) + " 号生效"
            if w.get("byMonthDay")
            else ""
        )
        + "；下次 plan 生效",
        file=sys.stderr,
    )
    return 0


def _cmd_cancel_undo(args: argparse.Namespace) -> int:
    """撤销今天那次取消：按审计流里的取消前快照，把今天账本实例还原回去。

    口径（见 docs/behavior-contract.md §5d）：
      - 只认今天（运行时区日历日）留下的账本侧 cancel 痕迹；昨天及更早拒绝；
      - 只还原今天账本里的这一次实例，不动时刻表截断、不动其它日期、不动
        `disable` 永久停用状态；
      - 找不到痕迹 / 当前不是 cancelled / 账本已无该实例 → 明确失败，不凭空复活；
      - 写入走既有 rev 乐观锁，冲突按既有口径退出 2，不覆盖别人的写入。

    stdout 保持为空：它由用户交互触发，不是定时任务，不该被投递出去。
    """
    routine = load_routine()
    tz = resolve_tz(routine)
    now = parse_iso(args.now, tz) if args.now else now_for(routine)
    today = now.date().isoformat()

    if args.date:
        print("cancel: --undo 只撤销今天的取消，不接受 --date", file=sys.stderr)
        return 3

    state = load_state()
    if not state:
        print("cancel: 今天还没有计划，没有可撤销的取消", file=sys.stderr)
        return 4
    if state.get("planDate") != today:
        print(
            f"cancel: 当前账本属于 {state.get('planDate')}，不是今天；跨日不能撤销取消",
            file=sys.stderr,
        )
        return 4

    try:
        events = audit.read_events()
    except (OSError, ValueError, TypeError) as e:
        print(f"cancel: 审计痕迹读不出来（{type(e).__name__}: {e}），按无痕迹处理", file=sys.stderr)
        return 4
    status, snapshot = _find_cancel_trace(events, args.window, today, tz)
    if status == "absent":
        print(
            f"cancel: {args.window} 今天没有可撤销的取消记录（从未取消过，或痕迹已过期）",
            file=sys.stderr,
        )
        return 4
    if status == "expired":
        print(
            f"cancel: {args.window} 的取消发生在昨天及更早，撤销痕迹只在当天有效",
            file=sys.stderr,
        )
        return 4
    assert snapshot is not None

    hit = next((w for w in state.get("windows", []) if w["id"] == args.window), None)
    if hit is None:
        print(f"cancel: 账本里已没有 {args.window} 这次提醒，不能凭空恢复", file=sys.stderr)
        return 4
    routine_w = next((w for w in routine.get("alarmWindows", []) if w.get("id") == args.window), None)
    if routine_w is None or routine_w.get("disabled"):
        print(
            f"cancel: {args.window} 已被 disable 永久停用或从时刻表移除；撤销取消不能复活它",
            file=sys.stderr,
        )
        return 4
    if hit.get("state") != "cancelled":
        print(
            f"cancel: {args.window} 当前状态 {hit.get('state')}，不是取消状态，没有可撤销的取消",
            file=sys.stderr,
        )
        return 4

    prior_hit = deepcopy(hit)
    _restore_window_from_trace(hit, snapshot)

    rev = int(state["rev"])
    state["rev"] = rev + 1
    try:
        atomic_write(STATE, state, expected_rev=rev)
    except Conflict as e:
        print(f"cancel: 状态冲突（{e}）", file=sys.stderr)
        return 2

    _record_history(state, routine, kind=CANCEL_UNDO_ACTION, window=args.window, ts=now)
    after_hit = next((x for x in state["windows"] if x["id"] == args.window), None)
    audit.record(
        CANCEL_UNDO_ACTION,
        args.window,
        actor=audit.ACTOR_USER,
        source="cancel",
        old={"window": prior_hit},
        new=_audit_state_change(state, after_hit),
        reason="undo 撤销今天的取消",
        ts=now,
    )
    print(f"cancel: {args.window} 已撤销今天的取消，恢复到取消前状态", file=sys.stderr)
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    """取消一个安排。

    两层含义，按窗口类型自动判断：
      - 有期限的窗口（一次性 / 倒计时 / 有效期区间）→ 取消整个安排：
        有效期截断到今天，今天这次标 `cancelled`，以后不再生成
      - 无限期的周期窗口 → 只取消今天这一次（明天照常）。
        周期窗口没有「结束」，想永久停用请用 `disable`。

    L2 扩展：``--uid`` / ``--alias`` 取消事件一等公民；``--undo`` 撤销当天的事件取消。
    ``--undo`` 也可按审计痕迹把窗口当天那次取消恢复到取消前状态；痕迹只在当天有效。

    stdout 保持为空：它由用户交互触发，不是定时任务，不该被投递出去。
    """
    if not (args.window or getattr(args, "uid", None) or getattr(args, "alias", None)):
        print("cancel: 需要 --window 或 --uid/--alias", file=sys.stderr)
        return 2
    if getattr(args, "uid", None) or getattr(args, "alias", None):
        return event_cmd.cmd_event_cancel(args)
    gate = _handedit_gate(args)
    if gate is not None:
        return gate
    if getattr(args, "undo", False):
        return _cmd_cancel_undo(args)

    digest = file_digest(ROUTINE)
    routine = load_routine()
    tz = resolve_tz(routine)
    now = parse_iso(args.now, tz) if args.now else now_for(routine)
    today = now.date().isoformat()

    w = _find_window(routine, args.window)
    if w is None:
        print(f"cancel: 时刻表里没有窗口 {args.window}", file=sys.stderr)
        return 4
    prior_w = deepcopy(w)
    if w.get("disabled"):
        print(f"cancel: {args.window} 已经停用了", file=sys.stderr)
        return 4

    # 未来某天的一次性安排 —— 直接停用那个窗口
    if args.date:
        try:
            target = date.fromisoformat(args.date)
        except ValueError:
            print(f"cancel: --date 应为 YYYY-MM-DD，收到 {args.date}", file=sys.stderr)
            return 3
        if target.isoformat() != today:
            # 先确认那天真的有这个窗口 —— 否则「取消」会静默无效
            if not in_valid_range(w, target.isoformat()):
                print(
                    f"cancel: {args.window} 在 {target.isoformat()} 不存在"
                    f"（有效期 {w.get('validFrom') or '不限'} ~ {w.get('validUntil') or '不限'}）",
                    file=sys.stderr,
                )
                return 4
            if w.get("oneOff") and w.get("validFrom") == target.isoformat():
                # 这个窗口只存在于那一天 → 整件事取消
                w["disabled"] = True
                _write_routine(routine, digest)
                audit.record(
                    "cancel",
                    args.window,
                    actor=audit.ACTOR_USER,
                    source="cancel",
                    old=prior_w,
                    new=deepcopy(w),
                    reason=f"date {target.isoformat()}",
                    ts=now,
                )
                print(f"cancel: {args.window} 在 {target.isoformat()} 的那次已取消", file=sys.stderr)
                return 0
            skip = set(w.get("skipDates") or [])
            skip.add(target.isoformat())
            w["skipDates"] = sorted(skip)
            _write_routine(routine, digest)
            audit.record(
                "cancel",
                args.window,
                actor=audit.ACTOR_USER,
                source="cancel",
                old=prior_w,
                new=deepcopy(w),
                reason=f"skip {target.isoformat()}",
                ts=now,
            )
            print(f"cancel: {args.window} 在 {target.isoformat()} 不再响", file=sys.stderr)
            return 0

    # 意图先行：账本 / 时刻表后续成败都不抹掉这条取消请求（#83）。
    register_cancel_intent(args.window, today, now)

    # 取消今天这一次
    state = load_state()
    prior_hit = None
    if state is not None:
        prior_hit = next(
            (deepcopy(x) for x in state.get("windows", []) if x.get("id") == args.window),
            None,
        )
    outcome = _mark_state(state, args.window, "cancelled", now, CANCELLED_REASON)
    rev = None
    if outcome == "changed":
        # _mark_state 只在 state 存在时返回 changed
        assert state is not None
        rev = int(state["rev"])
        state["rev"] = rev + 1

    # 安排本身的去留
    # 一次性窗口：取消 = 这件事不做了 → 彻底停用（它本来也只存在于某一天）
    # 有期限的安排（倒计时 / 有效期区间）：有效期截断到今天 → 以后不再生成
    # 无限期的周期窗口：没有「这件事」可取消，只取消今天这一次
    prior_routine = deepcopy(routine)
    truncated = False
    if w.get("oneOff"):
        w["disabled"] = True
        truncated = True
    elif w.get("dueDate"):
        # 倒计时：取消 = 整段停（含复盘日）——标记 canceled，次日不再生成复盘
        w["dueDate"] = today
        w["canceled"] = True
        if w.get("validUntil") and w["validUntil"] > today:
            w["validUntil"] = today
        truncated = True
    elif w.get("validUntil"):
        if w["validUntil"] > today:
            w["validUntil"] = today
            truncated = True
        else:
            truncated = True  # 已经到期的安排，截断后等于不再生成

    wrote_state = False
    if truncated and outcome == "changed":
        assert rev is not None
        assert state is not None
        rc = _commit_routine_then_state(prior_routine, routine, digest, state, rev, label="cancel")
        if rc is not None:
            return rc
        wrote_state = True
    elif truncated:
        _write_routine(routine, digest)
    elif outcome == "changed":
        assert state is not None
        try:
            atomic_write(STATE, state, expected_rev=rev)
        except Conflict as e:
            print(f"cancel: 状态冲突（{e}）", file=sys.stderr)
            return 2
        wrote_state = True

    if wrote_state:
        assert state is not None
        _record_history(state, routine, kind="cancel", window=args.window, ts=now)
        after_hit = next((x for x in state["windows"] if x.get("id") == args.window), None)
        audit.record(
            "cancel",
            args.window,
            actor=audit.ACTOR_USER,
            source="cancel",
            old={"window": prior_hit},
            new=_audit_state_change(state, after_hit),
            ts=now,
        )
    if truncated:
        audit.record(
            "cancel",
            args.window,
            actor=audit.ACTOR_USER,
            source="cancel:routine",
            old=prior_w,
            new=deepcopy(w),
            reason="有效期截断，以后不再生成",
            ts=now,
        )

    # 账本已真正落到终态（changed 写入成功 / 本来就是终态）→ 意图落地，删掉记录。
    # 冲突回 2、账本里没这个窗口（not_planned）时意图保留，留给 due 核对告警。
    if outcome in {"changed", "already_final"}:
        clear_cancel_intent(args.window, today)

    if outcome == "already_final":
        note = "这一轮已经结束了"
    elif truncated:
        note = "已取消，以后不再提醒"
    else:
        note = "今天这次已取消（明天照常；要永久停用请用 disable）"
    print(f"cancel: {args.window} {note}", file=sys.stderr)
    return 0


def cmd_complete(args: argparse.Namespace) -> int:
    """完成一件事。

    语义 = 「做完了，以后不用提醒我」：记录确认 + 永久停用这个窗口。
    这与 `ack` 的区别：`ack` 只停今天这一次，`complete` 连以后也不再提醒。

    L2 扩展：``--uid`` / ``--alias`` 把事件一等公民标成 `done`；occurrence 粒度
    的完成留 P3 接线。

    stdout 保持为空：它由用户交互触发，不是定时任务，不该被投递出去。
    """
    if not (args.window or getattr(args, "uid", None) or getattr(args, "alias", None)):
        print("complete: 需要 --window 或 --uid/--alias", file=sys.stderr)
        return 2
    if getattr(args, "uid", None) or getattr(args, "alias", None):
        return event_cmd.cmd_event_complete(args)
    gate = _handedit_gate(args)
    if gate is not None:
        return gate

    digest = file_digest(ROUTINE)
    routine = load_routine()
    tz = resolve_tz(routine)
    now = parse_iso(args.now, tz) if args.now else now_for(routine)

    w = _find_window(routine, args.window)
    if w is None:
        print(f"complete: 时刻表里没有窗口 {args.window}", file=sys.stderr)
        return 4
    prior_w = deepcopy(w)

    state = load_state()
    prior_hit = None
    if state is not None:
        prior_hit = next(
            (deepcopy(x) for x in state.get("windows", []) if x.get("id") == args.window),
            None,
        )
    outcome = _mark_state(state, args.window, "acked", now, args.text or "")
    rev = None
    if outcome == "changed":
        # _mark_state 只在 state 存在时返回 changed
        assert state is not None
        rev = int(state["rev"])
        state["rev"] = rev + 1

    # 先落地「永久停用」的时刻表，再写今天已确认的账本；账本冲突时回滚时刻表，
    # 不能出现「今天已确认但明天照常响」的半截状态。
    prior_routine = deepcopy(routine)
    w["disabled"] = True
    if outcome == "changed":
        assert rev is not None
        assert state is not None
        rc = _commit_routine_then_state(prior_routine, routine, digest, state, rev, label="complete")
        if rc is not None:
            return rc
        _record_history(
            state,
            routine,
            kind="complete",
            window=args.window,
            note=args.text,
            ts=now,
        )
        after_hit = next((x for x in state["windows"] if x.get("id") == args.window), None)
        audit.record(
            "complete",
            args.window,
            actor=audit.ACTOR_USER,
            source="complete",
            old={"window": prior_hit},
            new=_audit_state_change(state, after_hit),
            ts=now,
        )
    else:
        _write_routine(routine, digest)

    audit.record(
        "complete",
        args.window,
        actor=audit.ACTOR_USER,
        source="complete:routine",
        old=prior_w,
        new=deepcopy(w),
        reason="永久停用",
        ts=now,
    )

    notes = {
        "changed": "已完成，以后不再提醒",
        "already_final": "已完成（这一轮已结束），以后不再提醒",
        "not_planned": "已完成，以后不再提醒",
    }
    print(f"complete: {args.window} {notes[outcome]}", file=sys.stderr)
    return 0


def cmd_disable(args: argparse.Namespace) -> int:
    """永久停用一个窗口（「以后别提醒我了」）。

    与 `cancel` 的区别：cancel 取消一个安排，disable 关掉一类提醒。
    disable 可以随时用 `enable` 撤销。

    stdout 保持为空：它由用户交互触发，不是定时任务，不该被投递出去。
    """
    gate = _handedit_gate(args)
    if gate is not None:
        return gate
    digest = file_digest(ROUTINE)
    routine = load_routine()
    tz = resolve_tz(routine)
    now = parse_iso(args.now, tz) if args.now else now_for(routine)

    w = _find_window(routine, args.window)
    if w is None:
        print(f"disable: 时刻表里没有窗口 {args.window}", file=sys.stderr)
        return 4
    prior_w = deepcopy(w)
    if w.get("disabled"):
        print(f"disable: {args.window} 已经停用了", file=sys.stderr)
        return 4

    # 今天已生成的那次也不能再响
    state = load_state()
    prior_hit = None
    if state is not None:
        prior_hit = next(
            (deepcopy(x) for x in state.get("windows", []) if x.get("id") == args.window),
            None,
        )
    outcome = _mark_state(state, args.window, "cancelled", now, CANCELLED_REASON)
    rev = None
    if outcome == "changed":
        # _mark_state 只在 state 存在时返回 changed
        assert state is not None
        rev = int(state["rev"])
        state["rev"] = rev + 1

    prior_routine = deepcopy(routine)
    w["disabled"] = True
    if outcome == "changed":
        assert rev is not None
        assert state is not None
        rc = _commit_routine_then_state(prior_routine, routine, digest, state, rev, label="disable")
        if rc is not None:
            return rc
        _record_history(state, routine, kind="disable", window=args.window, ts=now)
        after_hit = next((x for x in state["windows"] if x.get("id") == args.window), None)
        audit.record(
            "disable",
            args.window,
            actor=audit.ACTOR_USER,
            source="disable",
            old={"window": prior_hit},
            new=_audit_state_change(state, after_hit),
            ts=now,
        )
    else:
        _write_routine(routine, digest)

    audit.record(
        "disable",
        args.window,
        actor=audit.ACTOR_USER,
        source="disable:routine",
        old=prior_w,
        new=deepcopy(w),
        reason="永久停用",
        ts=now,
    )
    print(f"disable: {args.window} 已停用，以后不再提醒", file=sys.stderr)
    return 0


def cmd_remove_window(args: argparse.Namespace) -> int:
    """从时刻表彻底删除一个窗口；当天尚未响过的账本条目一并移除。

    与 ``disable`` 的区别：disable 只是停用，定义仍留在 routines.json 里；
    remove-window 把定义删掉，适合「建错了、以后也不要」。若当天这一次已经
    响过或有终态记录（acked / delivered / missed / never_fired / ringing），
    则只删定义、保留账本里的历史，不抹掉已经发生的事实。
    """
    gate = _handedit_gate(args)
    if gate is not None:
        return gate
    digest = file_digest(ROUTINE)
    routine = load_routine()
    tz = resolve_tz(routine)
    now = parse_iso(args.now, tz) if args.now else now_for(routine)

    w = _find_window(routine, args.window)
    if w is None:
        print(f"remove-window: 时刻表里没有窗口 {args.window}", file=sys.stderr)
        return 4
    prior_w = deepcopy(w)
    prior_routine = deepcopy(routine)
    routine["alarmWindows"] = [x for x in routine.get("alarmWindows", []) or [] if x.get("id") != args.window]

    state = load_state()
    hit = None
    prior_hit = None
    if state is not None:
        hit = next((x for x in state.get("windows", []) if x.get("id") == args.window), None)
        prior_hit = deepcopy(hit) if hit is not None else None
    historical = bool(
        hit is not None
        and (
            hit.get("state") in {"acked", "delivered", "missed", "never_fired", "ringing"}
            or int(hit.get("fireCount") or 0) > 0
        )
    )

    dropped_from_ledger = False
    if hit is not None and not historical:
        assert state is not None
        rev = int(state["rev"])
        state["windows"] = [x for x in state.get("windows", []) if x.get("id") != args.window]
        state["rev"] = rev + 1
        rc = _commit_routine_then_state(prior_routine, routine, digest, state, rev, label="remove-window")
        if rc is not None:
            return rc
        dropped_from_ledger = True
    else:
        try:
            _write_routine(routine, digest)
        except Conflict as e:
            print(f"remove-window: 时刻表已被改动（{e}），未写入", file=sys.stderr)
            return 2

    audit.record(
        "remove-window",
        args.window,
        actor=audit.ACTOR_USER,
        source="remove-window",
        old={"window": prior_w, "state": prior_hit},
        new={"window": None, "state": None if dropped_from_ledger else prior_hit},
        reason="删除窗口定义",
        ts=now,
    )
    if historical:
        print(
            f"remove-window: {args.window} 已从时刻表删除；今天这次已有执行记录，账本保留历史",
            file=sys.stderr,
        )
    elif dropped_from_ledger:
        print(f"remove-window: {args.window} 已删除（时刻表与今日账本均已移除）", file=sys.stderr)
    else:
        print(f"remove-window: {args.window} 已删除", file=sys.stderr)
    return 0


def cmd_enable(args: argparse.Namespace) -> int:
    """重新启用一个被停用的窗口。"""
    gate = _handedit_gate(args)
    if gate is not None:
        return gate
    digest = file_digest(ROUTINE)
    routine = load_routine()
    # --now 接受但不使用：启用不涉及时间判断，留着是为了与其它命令的参数约定一致
    w = _find_window(routine, args.window)
    if w is None:
        print(f"enable: 时刻表里没有窗口 {args.window}", file=sys.stderr)
        return 4
    prior_w = deepcopy(w)
    if not w.get("disabled"):
        print(f"enable: {args.window} 本来就是启用的", file=sys.stderr)
        return 4
    w["disabled"] = False
    _write_routine(routine, digest)
    audit.record(
        "enable",
        args.window,
        actor=audit.ACTOR_USER,
        source="enable",
        old=prior_w,
        new=deepcopy(w),
    )
    with contextlib.suppress(sqlite3.Error, OSError, ValueError, TypeError):
        hist.log_event("enable", args.window)
    print(f"enable: {args.window} 已重新启用", file=sys.stderr)
    return 0


# --now 是测试 / 回溯参数：只读查询与 dry-run 预演放行，写命令默认拒绝。
# 这样假时刻不会落进用户真实账本（见 #170 的 12:30 SIM 卡事故）；
# 隔离测试环境用 RTC_TEST=1 显式放行写路径的确定性测试。
_NOW_READ_ONLY_CMDS = frozenset(
    {
        "simulate",
        "status",
        "now",
        "schedule",
        "history",
        "stats",
        "events",
        "list",
        "show",
        "export",
        "delivery",
        "brief",
        "checkup",
        "time-read",
        "logs",
    }
)


FAKE_TIME_DENIED_MSG = (
    "拒绝使用伪造时间：--now 只允许只读查询与预演；写命令会真实改账本，请在隔离环境设置 RTC_TEST=1 后使用"
)


def fake_time_allowed(cmd: str | None, *, dry_run: bool = False, sync: bool = False) -> bool:
    """带 --now 的命令是否放行：只读白名单 / dry-run / RTC_TEST=1。独立入口共用此判定。"""
    if cmd == "brief" and sync:
        return os.environ.get("RTC_TEST") == "1"
    if cmd in _NOW_READ_ONLY_CMDS:
        return True
    if dry_run:
        return True
    return os.environ.get("RTC_TEST") == "1"


def _now_allowed(args: argparse.Namespace) -> bool:
    if getattr(args, "now", None) is None:
        return True
    return fake_time_allowed(
        getattr(args, "cmd", None),
        dry_run=bool(getattr(args, "dry_run", False)),
        sync=bool(getattr(args, "sync", False)),
    )


def cmd_rebuild_ics(args: argparse.Namespace) -> int:
    """从影子账本幂等重建 ``calendar/<YYYY>.ics``；对账漂移或陈旧年份文件都用它收口。"""
    try:
        count = ics_sync.rebuild_ics_from_shadow(WORKSPACE)
    except (ics.IcsError, ics.IcsConflict, OSError, ValueError) as e:
        print(f"rebuild-ics: 重建失败（{type(e).__name__}: {e}）", file=sys.stderr)
        return 3
    print(f"rebuild-ics: 已从影子账本重建 {count} 条事件到 calendar/*.ics")
    return 0


# 时刻表写命令：成功落账后把窗口投影同步进 .ics 真相层（事件级命令由 event_cmd
# 自己同步信封，这里只兜窗口级）。
_ROUTINE_TRUTH_WRITERS = (
    cmd_set_time,
    cmd_add_window,
    cmd_disable,
    cmd_enable,
    cmd_remove_window,
    cmd_postpone,
    cmd_cancel,
    cmd_complete,
)


def _sync_routine_truth_if_writer(func: Callable[..., int], args: argparse.Namespace) -> None:
    """时刻表写命令成功后同步 .ics；失败不回滚时刻表，下一次写命令自愈。

    ``cancel`` / ``complete`` 同时挂窗口级与事件级：带 ``--uid`` / ``--alias`` 走
    事件级，信封已由 ``event_cmd`` 自己同步，这里不再按窗口投影重建影子账本。
    """
    if func not in _ROUTINE_TRUTH_WRITERS:
        return
    if func in (cmd_cancel, cmd_complete) and (getattr(args, "uid", None) or getattr(args, "alias", None)):
        return
    try:
        with profile.phase(profile.PHASE_INDEX):
            ics_sync.sync_routine_windows_to_ics(WORKSPACE)
    except (ics.IcsError, ics.IcsConflict, Conflict, OSError) as e:
        print(f"routine: .ics 同步失败（{type(e).__name__}: {e}），下次写命令自愈", file=sys.stderr)


def _add_force_handedit_flag(parser: argparse.ArgumentParser) -> None:
    """给写时刻表的子命令挂上 --force-handedit（#384）。"""
    parser.add_argument(
        "--force-handedit",
        dest="force_handedit",
        action="store_true",
        help="确认以手改后的 rules/routines.json 为新基线（先重新盖章），本次写入才放行",
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="rtc", description="Rules_Todo_Cron 确定性核心")
    p.add_argument("--workspace", default=None)
    p.add_argument(
        "--timing",
        action="store_true",
        help="向 stderr 输出分阶段耗时（等同环境变量 RTC_PROFILE=1；默认关闭）",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("plan", help="生成今天账本；默认顺手预排明天")
    sp.add_argument("--now")
    sp.add_argument("--force", action="store_true")
    sp.add_argument(
        "--reset-ringing",
        action="store_true",
        help="配合 --force：把正在响的窗口重置成新计划（会重新计数，慎用）",
    )
    sp.add_argument("--for-date", help="只预排指定日期（只能是明天）")
    sp.set_defaults(func=cmd_plan)

    sd = sub.add_parser(
        "due",
        description="判定本次 tick 该不该响。注意：不带 --dry-run 时会真实写入账本"
        "（alarms.json / history.db / 审计 jsonl / 心跳 / 简报块）；"
        "要验证判定结果请加 --dry-run，它只在临时副本上推演、不落盘。",
    )
    sd.add_argument(
        "--now",
        help="覆盖当前时刻（ISO 8601）；传入后本命令仍会真实写账本，验证请用 --dry-run",
    )
    sd.add_argument(
        "--dry-run",
        action="store_true",
        help="只预演本次 tick 判定，不写账本 / 历史 / 审计 / 心跳（验证用）",
    )
    sd.add_argument(
        "--bootstrap",
        action="store_true",
        help="宿主重启后显式触发一次停摆恢复核对（agent 唤醒入口；账本滞后才判停摆）",
    )
    sd.set_defaults(func=cmd_due)

    ssim = sub.add_parser("simulate", help="预演某一天会响几次（只读，不改任何文件）")
    ssim.add_argument("--date", help="YYYY-MM-DD（默认明天）")
    ssim.add_argument("--json", action="store_true")
    ssim.add_argument("--now")
    ssim.set_defaults(func=cmd_simulate)

    spa = sub.add_parser("pause", help="临时全静音（不改时刻表）")
    spa.add_argument("--days", type=int, help="停几天")
    spa.add_argument("--until", help="停到哪天（YYYY-MM-DD，不含当天）")
    spa.add_argument("--reason", help="为什么停（可写「出差」这种词）")
    spa.add_argument("--now")
    spa.set_defaults(func=cmd_pause)

    srs = sub.add_parser("resume", help="结束暂停，窗口立刻回来")
    srs.add_argument("--now")
    srs.set_defaults(func=cmd_resume)

    stt = sub.add_parser("touch-tasks", help="给任务导出视图 state/export/tasks.md 留底稿（内容没变就不写）")
    stt.set_defaults(func=archive.cmd_touch_tasks)

    stp = sub.add_parser(
        "tasks-prep", help="（兼容入口）每日固定模板落成当天实例；委托到 rtc_tasks 的 DB 路径"
    )
    stp.add_argument("--date", help="生成哪一天 YYYY-MM-DD（默认按运行时区取今天）")
    stp.add_argument("--days", type=int, default=1, help="从当天起预生成未来 N 天（默认 1；2 = 含明天）")
    stp.add_argument("--dry-run", action="store_true", help="只打印将插入的行，不落盘")
    stp.set_defaults(func=tasks.run_prep)

    tasks.register(sub)

    sdl = sub.add_parser("delivery", help="查投递回执：某天到底发出去没有")
    sdl.add_argument("--date", help="YYYY-MM-DD（默认工作区时区的今天）")
    sdl.add_argument("--json", action="store_true")
    sdl.set_defaults(func=cmd_delivery)

    sdr = sub.add_parser("delivery-record", help="宿主投完一条后写一行回执（给包装脚本用）")
    sdr.add_argument("--window", help="窗口 id（不知写 -）")
    sdr.add_argument("--target", required=True, help="投到哪个渠道 / 设备")
    sdr.add_argument("--result", required=True, help="ok / fail")
    sdr.add_argument("--error", help="失败原因，一行话")
    sdr.add_argument("--at", help="投递时刻 ISO（默认现在；没带偏移时按工作区时区解释）")
    sdr.set_defaults(func=cmd_delivery_record)

    slog = sub.add_parser("logs", help="日志流校验（只读）")
    slog.add_argument(
        "--stream",
        choices=[
            logcontract.COMPONENT_AUDIT,
            logcontract.COMPONENT_TIME_READ,
            logcontract.COMPONENT_DELIVERY,
        ],
        help="只校验指定流（默认三条全校验）",
    )
    slog_sub = slog.add_subparsers(dest="logs_cmd")
    pverify = slog_sub.add_parser("verify", help="校验只追加日志流结构")
    pverify.add_argument(
        "--stream",
        choices=[
            logcontract.COMPONENT_AUDIT,
            logcontract.COMPONENT_TIME_READ,
            logcontract.COMPONENT_DELIVERY,
        ],
        help="只校验指定流（默认三条全校验）",
    )
    pverify.set_defaults(func=cmd_logs_verify)

    sa = sub.add_parser("ack")
    sa.add_argument("--window")
    sa.add_argument(
        "--text",
        help="用户原话；含「推迟半小时」等改期短语时自动识别为同日 snooze（显式 --snooze 优先）",
    )
    sa.add_argument("--now")
    sa.add_argument("--date", help="只结束 YYYY-MM-DD 这一天的窗口（外部回调必填）")
    sa.add_argument("--source", choices=["external"], help="来源；外部平台适配器用 external")
    sa.add_argument("--event-id", dest="event_id", help="幂等键；同一事件重复回调只写一次")
    sa.add_argument(
        "--snooze",
        type=int,
        help="只把今天这一次的窗口后移 N 分钟；确认与推迟在同一次调用完成，不改动时刻表",
    )
    sa.set_defaults(func=cmd_ack)

    schk = sub.add_parser("check")
    schk.add_argument("--window", required=True, help="窗口 id")
    schk.add_argument("--item", required=True, help="清单项：序号或名称")
    schk.add_argument("--undo", action="store_true", help="取消勾选")
    schk.add_argument("--now")
    schk.set_defaults(func=cmd_check)

    spo = sub.add_parser("postpone")
    spo.add_argument("--window", required=True, help="窗口 id")
    spo.add_argument("--to", help="目标日期 YYYY-MM-DD（默认明天）")
    spo.add_argument("--days", type=int, help="往后推几天（默认 1）")
    spo.add_argument("--deadline", action="store_true", help="移动截止日而不是生效日")
    spo.add_argument("--now")
    spo.set_defaults(func=cmd_postpone)
    _add_force_handedit_flag(spo)

    scan = sub.add_parser("cancel")
    scan.add_argument("--window", help="窗口 id（窗口级取消，旧行为不变）")
    scan.add_argument("--uid", help="L2 事件 uid（事件级取消）")
    scan.add_argument("--alias", help="L2 事件旧 id / 别名")
    scan.add_argument("--date", help="取消未来某天的那次（YYYY-MM-DD）")
    scan.add_argument(
        "--undo",
        action="store_true",
        help="撤销今天的取消：事件级配合 --uid/--alias，窗口级按审计痕迹恢复",
    )
    scan.add_argument("--now")
    scan.set_defaults(func=cmd_cancel)
    _add_force_handedit_flag(scan)

    scom = sub.add_parser("complete")
    scom.add_argument("--window", help="窗口 id（窗口级完成，旧行为不变）")
    scom.add_argument("--uid", help="L2 事件 uid（事件级标完成）")
    scom.add_argument("--alias", help="L2 事件旧 id / 别名")
    scom.add_argument("--text", help="完成时的备注")
    scom.add_argument("--now")
    scom.set_defaults(func=cmd_complete)
    _add_force_handedit_flag(scom)

    sce = sub.add_parser("create", help="L2 新建事件（结构化参数或 --when 中文短语）")
    sce.add_argument("--title", required=True, help="事件标题")
    sce.add_argument("--when", help="中文时间短语（确定性解析，零模型）；与 --start/--end/--rrule 互斥")
    sce.add_argument("--start", help="开始时刻 ISO 8601（带偏移）；结构化路径必填")
    sce.add_argument("--end", help="结束时刻 ISO 8601（带偏移）；结构化路径必填")
    sce.add_argument("--rrule", help="RFC 5545 RRULE 字符串；省略 = 一次性事件")
    sce.add_argument("--owner", help="self（默认）或 other:<name>")
    sce.add_argument("--deadline", help="DDL 截止日 YYYY-MM-DD")
    sce.add_argument("--pre-remind", dest="pre_remind", type=int, help="提前 N 分钟提醒（≥1）")
    sce.add_argument(
        "--ddl-ladder",
        dest="ddl_ladder",
        type=int,
        action="append",
        help="截止阶梯预警提前量（分钟，≥0），可重复",
    )
    sce.add_argument("--snooze", type=int, help="默认 snooze 时长（分钟，≥1）")
    sce.add_argument("--uid", help="显式指定稳定 uid（幂等重放用）；缺省自动生成")
    sce.add_argument("--now")
    sce.set_defaults(func=event_cmd.cmd_event_create)

    sed = sub.add_parser("edit", help="L2 按 uid/旧 id 局部更新事件")
    sed.add_argument("--uid", help="事件 uid")
    sed.add_argument("--alias", help="旧 id / 别名")
    sed.add_argument("--title", help="新标题")
    sed.add_argument("--start", help="新开始时刻 ISO 8601（带偏移）")
    sed.add_argument("--end", help="新结束时刻 ISO 8601（带偏移）")
    sed.add_argument("--rrule", help="新 RRULE 字符串；空串 = 改为一次性")
    sed.add_argument("--owner", help="self 或 other:<name>")
    sed.add_argument("--deadline", help="新截止日 YYYY-MM-DD；空串 = 清除")
    sed.add_argument("--pre-remind", dest="pre_remind", type=int, help="提前 N 分钟提醒（≥1）")
    sed.add_argument(
        "--ddl-ladder",
        dest="ddl_ladder",
        type=int,
        action="append",
        help="替换截止阶梯预警提前量（分钟，≥0），可重复",
    )
    sed.add_argument("--snooze", type=int, help="默认 snooze 时长（分钟，≥1）")
    sed.add_argument("--now")
    sed.set_defaults(func=event_cmd.cmd_event_edit)

    sdis = sub.add_parser("disable")
    sdis.add_argument("--window", required=True, help="窗口 id")
    sdis.add_argument("--now")
    sdis.set_defaults(func=cmd_disable)
    _add_force_handedit_flag(sdis)

    sen = sub.add_parser("enable")
    sen.add_argument("--window", required=True, help="窗口 id")
    sen.add_argument("--now")
    sen.set_defaults(func=cmd_enable)
    _add_force_handedit_flag(sen)

    srm = sub.add_parser("remove-window", help="彻底删除窗口定义；今日未响过的账本条目一并移除")
    srm.add_argument("--window", required=True, help="窗口 id")
    srm.add_argument("--now")
    srm.set_defaults(func=cmd_remove_window)
    _add_force_handedit_flag(srm)

    sst = sub.add_parser("set-time")
    sst.add_argument("--window", required=True, help="窗口 id")
    sst.add_argument("--start", required=True, help="新起始时刻 HH:MM")
    sst.add_argument("--end", help="新结束时刻 HH:MM（省略=保持不变）")
    sst.set_defaults(func=cmd_set_time)
    _add_force_handedit_flag(sst)

    saw = sub.add_parser("add-window", help="新增或更新周期窗口（不再手改 routines.json）")
    saw.add_argument("--id", required=True, help="窗口 id")
    saw.add_argument("--label", help="窗口文案")
    saw.add_argument("--start", help="起始时刻 HH:MM")
    saw.add_argument("--end", help="结束时刻 HH:MM")
    saw.add_argument("--interval", type=int, help="间隔分钟")
    saw.add_argument(
        "--repeat",
        type=int,
        help="组提醒：显式响铃次数 N（配 --interval M）；时刻表只存这一个窗口，ack 一次整组停",
    )
    saw.add_argument(
        "--expect-fires",
        dest="expect_fires",
        type=int,
        help="显式覆盖响铃次数（需与窗口算术一致）",
    )
    saw.add_argument("--ack", action="append", help="确认词，可重复")
    saw.add_argument(
        "--ack-policy",
        dest="ack_policy",
        choices=list(ACK_POLICIES),
        help=(
            "确认策略：required（默认，过期未确认记 missed）/ none（送达即完成）"
            " / optional（可未确认，零触发记 skipped）"
        ),
    )
    saw.add_argument(
        "--checklist",
        action="append",
        help="清单项，可重复；写入 window.checklist（不再手改 routines.json）",
    )
    checklist_mode = saw.add_mutually_exclusive_group()
    checklist_mode.add_argument(
        "--checklist-repeat",
        dest="checklist_repeat",
        action="store_true",
        help="清单按 start/end/interval 重复响，直到勾完（默认：一天只响一次）",
    )
    checklist_mode.add_argument(
        "--checklist-once",
        dest="checklist_once",
        action="store_true",
        help="把已有清单窗口改回一天只响一次",
    )
    saw.add_argument("--valid-from", dest="valid_from", help="生效日期 YYYY-MM-DD")
    saw.add_argument("--valid-until", dest="valid_until", help="失效日期 YYYY-MM-DD")
    saw.add_argument(
        "--date-types",
        dest="date_types",
        help="只在这些日期类型生效：workday,weekend,holiday（逗号分隔；空串=清除限制）",
    )
    saw.add_argument(
        "--by-month-day",
        "--byMonthDay",
        dest="by_month_day",
        action="append",
        metavar="N",
        help="每月固定日 1–31（可重复或逗号分隔，如 1 或 1,15）；与 --oneoff/--date 互斥",
    )
    saw.add_argument(
        "--oneoff",
        action="store_true",
        help="一次性窗口：当天只响一次（expectFires 固定 1）",
    )
    saw.add_argument(
        "--date",
        help="只在这一天生效 YYYY-MM-DD（必须配 --oneoff，等价 validFrom=validUntil）",
    )
    saw.add_argument(
        "--format",
        choices=["follow", "summary", "report", "report-fallback", "none"],
        help="窗口类型；none = CLI 清除哨兵，删除已有 format 键、不写入 routines.json（不在 schema 枚举中）",
    )
    saw.add_argument("--update", action="store_true", help="更新已有窗口（字段级合并）")
    saw.add_argument("--dry-run", action="store_true", help="只打印将要写入的窗口，不落盘")
    saw.set_defaults(func=cmd_add_window)
    _add_force_handedit_flag(saw)

    ssch = sub.add_parser("schedule")
    ssch.add_argument("date", nargs="?", help="YYYY-MM-DD")
    ssch.add_argument("--month", help="YYYY-MM")
    ssch.add_argument("--json", action="store_true")
    ssch.add_argument("--json-only", action="store_true", help=argparse.SUPPRESS)
    ssch.add_argument(
        "--q", dest="query", metavar="关键词", help="按关键词子串过滤（窗口 id / label / 正文，大小写不敏感）"
    )
    ssch.add_argument("--kind", help="按窗口类型过滤：fixed / oneoff / appointment")
    ssch.set_defaults(func=brief.cmd_schedule)

    shis = sub.add_parser("history")
    shis.add_argument("date", nargs="?", help="YYYY-MM-DD")
    shis.add_argument("--month", help="YYYY-MM")
    shis.add_argument("--range", help="<起>..<止>，两端都是 YYYY-MM-DD")
    shis.add_argument("--json", action="store_true")
    shis.add_argument(
        "--q", dest="query", metavar="关键词", help="按关键词子串过滤（窗口 id / label / 正文，大小写不敏感）"
    )
    shis.add_argument("--kind", help="按窗口类型过滤：fixed / oneoff / appointment")
    shis.set_defaults(func=brief.cmd_history)

    sev = sub.add_parser("events", help="看某个窗口的状态迁移轨迹（history.db 的 events 表）")
    sev.add_argument("window", nargs="?", help="窗口 ID；不写则看全部")
    sev.add_argument("--since", help="起始时间（ISO）")
    sev.add_argument("--until", help="结束时间（ISO）")
    sev.add_argument("--json", action="store_true")
    sev.set_defaults(func=brief.cmd_events)

    sst = sub.add_parser("stats", help="按窗口 / 日期 / 月份聚合执行结果")
    sst.add_argument("--group-by", choices=["window", "date", "month"], default="window")
    sst.add_argument("--missed-only", action="store_true")
    sst.add_argument("--json", action="store_true")
    sst.add_argument(
        "--q", dest="query", metavar="关键词", help="按关键词子串过滤（窗口 id / label / 正文，大小写不敏感）"
    )
    sst.add_argument("--kind", help="按窗口类型过滤：fixed / oneoff / appointment")
    sst.set_defaults(func=brief.cmd_stats)

    ss = sub.add_parser("status")
    ssm = ss.add_mutually_exclusive_group()
    ssm.add_argument("--json", action="store_true")
    ssm.add_argument(
        "--context",
        action="store_true",
        help="只打印每轮注入模型上下文的权威时间块（issue #143：禁止从历史推断时间）",
    )
    ss.add_argument("--now", help="按指定时刻作答（测试与回溯用；缺省取本机时钟）")
    ss.set_defaults(func=brief.cmd_status)

    schk = sub.add_parser("checkup", help="只读一屏全检查（时间源 / 今日窗口 / 漏响 / 回执 / 备份 / 数据库）")
    schk.add_argument("--now", help="按指定时刻检查（只读，测试用）")
    schk.add_argument("--json", action="store_true")
    schk.set_defaults(func=brief.cmd_checkup)

    sno = sub.add_parser("now", help="现在几点 / 今天几号 / 什么时区（回答「今天」只能信这里）")
    sno.add_argument("--now", help="覆盖当前时刻（ISO 8601，测试用）")
    sno.add_argument("--json", action="store_true")
    sno.add_argument(
        "--caller",
        choices=sorted(timeread.CALLERS),
        default=timeread.CALLER_ADHOC,
        help="触发场景：早报 / 跟进 / 晚报 / 临时会话，写进时基审计日志",
    )
    sno.set_defaults(func=brief.cmd_now)

    strd = sub.add_parser(
        "time-read",
        help="登记一条非 rtc_now 时间事实（含 context_inferred 违规），写入时基审计日志",
    )
    strd.add_argument(
        "--source",
        choices=sorted(timeread.SOURCES),
        required=True,
        help="system_date / context_inferred（rtc_now 由 now 命令自动留痕）",
    )
    strd.add_argument("--value", required=True, help="本次判断依据的时间值（ISO 8601）")
    strd.add_argument(
        "--caller",
        choices=sorted(timeread.CALLERS),
        default=timeread.CALLER_ADHOC,
        help="触发场景：早报 / 跟进 / 晚报 / 临时会话",
    )
    strd.add_argument("--stale-ms", type=int, help="与权威时刻的偏差（毫秒；context_inferred 必须非零）")
    strd.add_argument(
        "--self-check",
        action="store_true",
        help="按权威 now 自动计算偏差，替代 --stale-ms",
    )
    strd.add_argument("--now", help="覆盖权威时刻（ISO 8601，测试 / 回溯用）")
    strd.set_defaults(func=timeread.cmd_time_read)

    sck = sub.add_parser("clock", help="外部 NTP 时钟状态：来源 / 偏移 / 批次健康统计")
    sck.add_argument("--json", action="store_true")
    sck.add_argument(
        "--refresh",
        action="store_true",
        help="批次轮询刷新时钟缓存（默认只读缓存 / 按需校对）",
    )
    sck.add_argument(
        "--all",
        action="store_true",
        help="全量探测全部时钟源（纯诊断，慢）",
    )
    sck.set_defaults(func=rtc_clock.cmd_clock)

    sl = sub.add_parser("list", help="L2 行程本查询：事件 + 旧窗口（只读）")
    sl.add_argument("--date", help="YYYY-MM-DD，查这一天")
    sl.add_argument("--year", help="YYYY，查这一年 1/1–12/31")
    sl.add_argument("--from", dest="from_date", help="区间起点 YYYY-MM-DD（配 --to）")
    sl.add_argument("--to", dest="to_date", help="区间终点 YYYY-MM-DD（配 --from）")
    sl.add_argument("--q", help="关键词：标题/标识/owner/别名，大小写不敏感子串")
    sl.add_argument("--kind", help="once / recurring")
    sl.add_argument("--owner", help="self / other:<name>")
    sl.add_argument("--json", action="store_true")
    sl.set_defaults(func=query.cmd_list)

    ssh = sub.add_parser("show", help="按 uid 或旧 id 看单条事件全字段")
    ssh.add_argument("target", help="事件 uid，或影子账本别名表里的旧 id")
    ssh.add_argument("--json", action="store_true")
    ssh.set_defaults(func=query.cmd_show)

    sexp = sub.add_parser("export", help="导出 RFC 5545 .ics（复用 P2 rtc_ics 序列化层）")
    sexp.add_argument(
        "--ics",
        nargs="?",
        const=None,
        default=None,
        metavar="目录或文件",
        help="输出目录或 .ics 文件路径；不填写走 stdout",
    )
    sexp.set_defaults(func=query.cmd_export)

    srb = sub.add_parser(
        "rebuild-ics",
        help="从影子账本幂等重建 calendar/<YYYY>.ics（对账漂移 / 陈旧年份文件收口）",
    )
    srb.set_defaults(func=cmd_rebuild_ics)

    sb = sub.add_parser("brief")
    sb.add_argument("--now")
    sb.add_argument("--sync", action="store_true", help="同时刷新 AGENTS.md 的行程区块")
    sb.set_defaults(func=brief.cmd_brief)

    sm = sub.add_parser("metrics")
    sm.add_argument("action", choices=["sync", "report", "schedule"])
    sm.add_argument("--days", type=int, default=30)
    sm.add_argument("--date", help="YYYY-MM-DD（用于 metrics schedule）")
    sm.set_defaults(func=metrics.cmd_metrics)

    sb = sub.add_parser("backup", help="把档案压成 zip 写到其他本地盘（每日 plan 会自动跑一次）")
    sb.add_argument("--to", action="append", help="目标目录，可重复；不写则自动挑非源盘")
    sb.add_argument("--keep", type=int, default=0, help="每个盘保留几份（默认取配置，14）")
    sb.set_defaults(func=archive.cmd_backup)

    sg = sub.add_parser("gitarchive", help="把档案按天提交进私人 git 仓库并推送（GitHub/Gitee/自建都行）")
    sg.add_argument("--dir", help="本地镜像仓库目录，默认 ~/RTC-archive")
    sg.add_argument("--remote", help="远端地址：https / ssh / 本地裸库路径都可以")
    sg.set_defaults(func=archive.cmd_gitarchive)

    # 远端私有仓库同步（GitHub / GitLab / HuggingFace）；判定时序一行不动。
    sr = sub.add_parser("remote-sync", help="把档案同步到 GitHub/GitLab/HuggingFace 私有仓库")
    sr.add_argument("--dry-run", action="store_true", help="只看会推什么，绝不 commit / push")
    sr.add_argument("--provider", choices=sorted(remote_sync.PROVIDERS), help="只同步某一家")
    sr.add_argument("--status", action="store_true", help="看上次同步结果（state/.remote-sync-last.json）")
    sr.set_defaults(func=remote_sync.cmd_remote_sync)

    # 允许 --timing 出现在子命令之后（rtc.py create --timing）；顶层 --timing 同样有效。
    # 用独立 dest + default=None，避免子命令缺省值覆盖顶层开关。
    for parser in sub.choices.values():
        parser.add_argument(
            "--timing",
            dest="timing_cmd",
            action="store_true",
            default=None,
            help="向 stderr 输出分阶段耗时（等同 RTC_PROFILE=1）",
        )

    args = p.parse_args(argv)
    prev_test_now: datetime | None = None
    froze_test_now = False
    try:
        if args.workspace:
            set_workspace(Path(args.workspace))
        else:
            # 时钟的缓存/健康文件必须跟着 core 的工作区走，不能落在进程 cwd。
            set_workspace(WORKSPACE)
        if getattr(args, "now", None) is not None:
            parse_iso(args.now, UTC)  # Validate syntax before early returns or file writes.
            if not _now_allowed(args):
                print(FAKE_TIME_DENIED_MSG, file=sys.stderr)
                return 3
            prev_test_now = rtc_clock._TEST_NOW
            rtc_clock.set_test_now(args.now, force=True)
            froze_test_now = True
        with profile.timing_context(emit=profile.enabled(args)):
            try:
                rc = cast(int, args.func(args))
                if rc == 0 and not getattr(args, "dry_run", False):
                    _sync_routine_truth_if_writer(args.func, args)
                return rc
            finally:
                # --now 只作用于本次进程内调用；进程内连续跑多个命令/测试时不能污染后续调用。
                if froze_test_now:
                    prev_iso = prev_test_now.isoformat() if prev_test_now is not None else None
                    rtc_clock.set_test_now(prev_iso, force=True)
    except Validation as e:
        print(f"校验失败：{e}", file=sys.stderr)
        return 3
    except Conflict as e:
        print(f"状态冲突：{e}", file=sys.stderr)
        return 2
    except rtc_clock.ClockUnavailable:
        print("拒绝使用本机时间：外部 NTP 不可用", file=sys.stderr)
        return 3
