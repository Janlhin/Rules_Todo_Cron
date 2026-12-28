#!/usr/bin/env python3
"""RTC 十年模拟人生 — 十年级确定性模拟驱动（在副本上跑，不碰真实工作区）。

用法:
    python rtc10y.py --world baseline --profile baseline --seed 20261221
    python rtc10y.py --world ny --profile dst_ny --seed 7 --start 2026-12-22 --end 2036-12-21

做法:
  - 把 --src-ws（必填，一份已安装的 RTC 工作区）整份复制到 <out>/ws，所有写操作只落在副本。
  - 进程内直接调本地 rtc_core 的 main 链路（缓存 argparse，避免每次 6ms 重建开销），
    用 RTC_TEST=1 + --now / rtc_clock.set_test_now 冻结时钟。
  - 每天按真实宿主链路：00:00:05 plan；00:00:10 tasks prep；due 在「状态可能变化的时刻」
    （每个窗口的每次预计开火时刻 + 过期时刻）以及每小时整点各跑一次（保持心跳 < 60 分钟，
    与每 5 分钟 cron 状态机等价）；用户随机 ack / 完成任务 / 改时刻表 / 建事件。
  - 备份配置沙箱化：backup.json 只指向 --backup-root 下本世界的子目录，不写真实备份目录、不推远端。
  - 逐日写 metrics.jsonl；异常写 anomalies.jsonl；每天检查退出码与告警；跑完写 summary.json。
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import os
import random
import shutil
import sqlite3
import sys
import time
import traceback
import uuid
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

os.environ["RTC_TEST"] = "1"
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

def _nth_sunday(year: int, month: int, n: int) -> date:
    """某月第 n 个周日（美国 DST 规则用）。"""
    d = date(year, month, 1)
    offset = (6 - d.weekday()) % 7  # 6 = Sunday
    return d + timedelta(days=offset + (n - 1) * 7)


def _parse_minutes(raw: object) -> int | None:
    """解析「30m」「2h」这类提前量字符串，返回分钟数。"""
    import re as _re

    m = _re.fullmatch(r"(\d+)([mh])", str(raw or "").strip())
    if not m:
        return None
    n = int(m.group(1))
    return n * 60 if m.group(2) == "h" else n


HERE = Path(__file__).resolve().parent
DEFAULT_CODE = HERE.parents[1] / "code"
DEFAULT_OUT = HERE / "worlds"
DEFAULT_BACKUP_ROOT = HERE / "backups"

# 每日固定模板（从工作区 tasks.db 读；读不到时退回这份通用合成模板）
FALLBACK_TEMPLATES = [
    "meds", "walk", "stretch", "journal", "review",
    "plan", "water", "study", "sleep", "reflect",
]
DAILY_DONE_P = {
    "meds": 0.55, "walk": 0.45, "stretch": 0.40, "journal": 0.35, "review": 0.50,
    "plan": 0.60, "water": 0.65, "study": 0.42, "sleep": 0.38, "reflect": 0.30,
}
ONE_OFF_LABELS = [
    "交水费", "预约体检", "寄快递", "给家里打电话", "检查车险", "还信用卡",
    "整理照片备份", "续签居住证", "取快递", "提交报销单", "换滤芯", "查电费",
]


class World:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.name = args.world
        self.profile = args.profile
        self.seed = args.seed
        self.rng = random.Random(args.seed)
        self.start = date.fromisoformat(args.start)
        self.end = date.fromisoformat(args.end)
        self.out = (args.out / self.name).resolve()
        self.ws = self.out / "ws"
        self.code_dir = Path(args.code).resolve()
        self.src_ws = Path(args.src_ws).resolve()
        self.backup_dir = Path(args.backup_root).resolve() / self.name
        self.tz_name = "America/New_York" if self.profile == "dst_ny" else "Asia/Shanghai"
        self.tz = ZoneInfo(self.tz_name)
        self.stats: dict[str, dict] = {}
        self.anomalies: list[dict] = []
        self.metrics_fp = None
        self.anom_fp = None
        self.pending_acks: list[tuple[float, dict]] = []
        self.acked_pending: dict[str, float] = {}
        self.templates = list(FALLBACK_TEMPLATES)
        self.extra_templates: list[str] = []
        self.outage_days: set[str] = set()
        self.paused_days: set[str] = set()
        self.oneoff_plan: dict[str, dict] = {}
        self.events_created: dict[str, str] = {}
        self.sim_t0 = time.perf_counter()
        self.day_count = 0
        self.keep_fsync = bool(getattr(args, "keep_fsync", False))
        # ---- 续跑 / 提速（阶段二） ----
        self.resume = bool(getattr(args, "resume", False))
        self.fast_metrics = not bool(getattr(args, "no_fast_metrics", False))
        self.cur_day: date | None = None
        self.msync_memo_path = self.out / "metrics_sync_memo.json"
        self.msync_memo: dict = {"files": {}}
        self.msync_fast_ms = 0.0
        self.msync_full_ms = 0.0
        self._force_full_msync = False
        self._accel_done = False
        self.resume_info: dict = {}
        self.prev_stats: dict = {}

    # ------------------------------------------------------------------ 基础
    def iso(self, ts: float) -> str:
        return datetime.fromtimestamp(ts, self.tz).isoformat()

    def local_ts(self, d: date, hh: int, mm: int = 0, ss: int = 0) -> float:
        return datetime.combine(d, dtime(hh, mm, ss), tzinfo=self.tz).timestamp()

    def new_uid(self) -> str:
        """RTC 合同要求 uid 形如 <uuid4>@rtc-kit；用 seed 决定，保证可复现。"""
        return f"{uuid.UUID(int=self.rng.getrandbits(128), version=4)}@rtc-kit"

    def load_json(self, rel: str):
        return json.loads((self.ws / rel).read_text(encoding="utf-8"))

    def anom(self, kind: str, msg: str, **ctx) -> None:
        rec = {"t": datetime.now().isoformat(timespec="seconds"), "kind": kind, "msg": msg[:800], **ctx}
        self.anomalies.append(rec)
        if self.anom_fp:
            self.anom_fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self.anom_fp.flush()

    def _setup_accel(self) -> None:
        """导入引擎、打加速补丁、初始化分发器与 metrics 旁路（setup / attach 共用）。"""
        if self._accel_done:
            return
        sys.path.insert(0, str(self.code_dir))
        global core, rtc_clock
        import rtc_core as core  # noqa: PLC0415
        import rtc_clock as rtc_clock  # noqa: PLC0415
        if not self.keep_fsync:
            # 模拟提速：关掉 fsync（落盘仍真实发生，只是不等刷盘）；可用 --keep-fsync 打开
            os.fsync = lambda fd: None  # type: ignore[assignment]
            _orig_connect = sqlite3.connect

            def _fast_connect(*a, **k):  # type: ignore[no-untyped-def]
                con = _orig_connect(*a, **k)
                try:
                    con.execute("PRAGMA synchronous=OFF")
                except Exception:  # noqa: BLE001
                    pass
                return con

            sqlite3.connect = _fast_connect  # type: ignore[assignment]
        self.core = core
        self.rtc_clock = rtc_clock
        self._init_dispatcher()
        self._install_metrics_bypass()
        self._accel_done = True

    def setup(self) -> None:
        if self.out.exists():
            shutil.rmtree(self.out)
        self.out.mkdir(parents=True)
        shutil.copytree(self.src_ws, self.ws)
        if self.backup_dir.exists():
            shutil.rmtree(self.backup_dir)
        self.backup_dir.mkdir(parents=True)
        # 沙箱化备份：只指向本世界专属目录，不写真实盘、不推 git/远端
        (self.ws / "rules" / "backup.json").write_text(
            json.dumps(
                {"targets": [str(self.backup_dir)], "keep": 12, "zipEveryDays": 30, "zipPrefix": "RTC"},
                ensure_ascii=False, indent=2,
            ),
            encoding="utf-8",
        )
        self._setup_accel()
        self.metrics_fp = (self.out / "metrics.jsonl").open("a", encoding="utf-8")
        self.anom_fp = (self.out / "anomalies.jsonl").open("a", encoding="utf-8")
        self._setup_workspace()
        self._read_templates()

    # ------------------------------------------------------------------ 增量 metrics_sync 旁路
    def _install_metrics_bypass(self) -> None:
        """把 rtc_metrics.metrics_sync 换成「只重扫变了的快照文件」的增量等价版，
        metrics_dump 改成每周一次。两者只影响耗时，不改工作区数据（结果与全量版一致）。"""
        metrics = self.core.metrics
        self._orig_metrics_sync = metrics.metrics_sync
        self._orig_metrics_dump = metrics.metrics_dump
        world = self

        def fast_sync(state):  # type: ignore[no-untyped-def]
            t0 = time.perf_counter()
            if world.fast_metrics:
                n = world._fast_metrics_sync(state)
            else:
                n = world._orig_metrics_sync(state)
            world.msync_fast_ms = (time.perf_counter() - t0) * 1000.0
            if world.fast_metrics:
                try:
                    world.msync_memo_path.write_text(
                        json.dumps(world.msync_memo, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                except OSError:
                    pass
            return n

        def fast_dump():  # type: ignore[no-untyped-def]
            # 原版每天把整库导成 metrics.sql（纯文本旁路）：模拟里每周一导一次
            if world.cur_day is not None and world.cur_day.weekday() != 0:
                return None
            return world._orig_metrics_dump()

        metrics.metrics_sync = fast_sync
        metrics.metrics_dump = fast_dump

    def _fast_metrics_sync(self, state: dict) -> int:
        """与 rtc_metrics.metrics_sync 同语义、同落库结果：
        - daily 表：照原样 upsert 当天 state["windows"] 与 state["history"]（量小）；
        - schedule 表：按快照文件的 (mtime_ns, size) 记忆，只重扫新文件或被改过的文件
          （次日 plan 会把前一天结果回填进旧快照，mtime 会变 → 自动重扫）。
        原版每天全量重扫所有快照 → O(天数²)；这里每天只扫 1 个新文件。
        """
        core = self.core
        if self._force_full_msync:
            self._force_full_msync = False
            t0 = time.perf_counter()
            n = self._orig_metrics_sync(state)
            self.msync_full_ms = (time.perf_counter() - t0) * 1000.0
            self.msync_memo = {"files": {}}  # 全量扫过了；次日增量重建记忆
            return n
        con = sqlite3.connect(core.DB)
        try:
            core.metrics._metrics_tables(con)
            for w in state["windows"]:
                con.execute(
                    """INSERT INTO daily (date, window, label, expect, fired, acked_at, missed)
                       VALUES (?,?,?,?,?,?,?)
                       ON CONFLICT(date, window) DO UPDATE SET
                         label=excluded.label, expect=excluded.expect, fired=excluded.fired,
                         acked_at=excluded.acked_at, missed=excluded.missed""",
                    (state["planDate"], w["id"], w["label"], w["expectFires"], w["fireCount"],
                     w.get("ackedAt"), w.get("missedReason")),
                )
            for h in state.get("history", []):
                con.execute(
                    """INSERT INTO daily (date, window, label, expect, fired, acked_at, missed)
                       VALUES (?,?,?,?,?,?,?)
                       ON CONFLICT(date, window) DO UPDATE SET
                         label=excluded.label, expect=excluded.expect,
                         fired=excluded.fired, acked_at=excluded.acked_at, missed=excluded.missed""",
                    (h["date"], h["id"], h.get("label") or h["id"], int(h.get("expect", 0)),
                     h.get("fires", 0), h.get("ackedAt"), h.get("missedReason")),
                )
            files = self.msync_memo.setdefault("files", {})
            snap_count = 0
            if core.SCHEDULE_DIR.exists():
                # 用 os.scandir：Windows 上目录项自带 size/mtime，避免对 1000+ 个文件逐个 stat 走路径解析
                with os.scandir(core.SCHEDULE_DIR) as it:
                    entries = sorted((e for e in it if e.name.endswith(".json")), key=lambda e: e.name)
                for e in entries:
                    f = Path(e.path)
                    try:
                        stt = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    sig = (stt.st_mtime_ns, stt.st_size)
                    old = files.get(f.name)
                    if old and old[0] == sig[0] and old[1] == sig[1]:
                        snap_count += int(old[2])
                        continue
                    try:
                        s = json.loads(f.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    cnt = 0
                    for w in s.get("windows", []):
                        con.execute(
                            """INSERT INTO schedule (date, window, label, start, end, expect,
                                                    one_off, valid_from, valid_until)
                               VALUES (?,?,?,?,?,?,?,?,?)
                               ON CONFLICT(date, window) DO UPDATE SET
                                 label=excluded.label, start=excluded.start, end=excluded.end,
                                 expect=excluded.expect, one_off=excluded.one_off,
                                 valid_from=excluded.valid_from, valid_until=excluded.valid_until""",
                            (s.get("date"), w["id"], w.get("label"), w.get("start"), w.get("end"),
                             int(w.get("expectFires", 0)), 1 if w.get("oneOff") else 0,
                             w.get("validFrom"), w.get("validUntil")),
                        )
                        cnt += 1
                    planned = {w["id"] for w in s.get("windows", [])}
                    for wid, r in (s.get("results") or {}).items():
                        if wid in planned:
                            continue
                        con.execute(
                            """INSERT INTO schedule (date, window, label, start, end, expect,
                                                    one_off, valid_from, valid_until)
                               VALUES (?,?,?,?,?,?,?,?,?)
                               ON CONFLICT(date, window) DO UPDATE SET
                                 label=excluded.label, start=NULL, end=NULL""",
                            (s.get("date"), wid, r.get("label") or wid, None, None,
                             int(r.get("expect") or 0), 0, None, None),
                        )
                        cnt += 1
                    files[f.name] = [sig[0], sig[1], cnt]
                    snap_count += cnt
            con.commit()
            return snap_count
        finally:
            con.close()

    def attach(self) -> None:
        """断点续跑：不删目录，接上中断时留下的 ws / backup 目录。"""
        if not self.ws.is_dir():
            raise SystemExit(f"resume: 找不到工作区 {self.ws}")
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self._setup_accel()
        self.metrics_fp = (self.out / "metrics.jsonl").open("a", encoding="utf-8")
        self.anom_fp = (self.out / "anomalies.jsonl").open("a", encoding="utf-8")
        ap = self.out / "anomalies.jsonl"
        if ap.exists():
            for line in ap.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    try:
                        self.anomalies.append(json.loads(line))
                    except ValueError:
                        pass
        sp = self.out / "stats.json"
        if sp.exists():
            try:
                self.prev_stats = json.loads(sp.read_text(encoding="utf-8"))
            except ValueError:
                self.prev_stats = {}
        if self.msync_memo_path.exists():
            try:
                memo = json.loads(self.msync_memo_path.read_text(encoding="utf-8"))
                if isinstance(memo, dict) and isinstance(memo.get("files"), dict):
                    self.msync_memo = memo
            except ValueError:
                pass
        self._read_templates()
        try:
            con = sqlite3.connect(f"{(self.ws / 'state' / 'tasks.db').as_posix()}?mode=ro", uri=True)
            ids = [r[0] for r in con.execute(
                "SELECT id FROM tasks WHERE id LIKE 'td-daily-reading-%' AND status='open'").fetchall()]
            con.close()
            for i in sorted(set(ids)):
                slug = i.removeprefix("td-daily-")
                if slug not in self.templates and slug not in self.extra_templates:
                    self.extra_templates.append(slug)
        except Exception:  # noqa: BLE001
            pass

    def _last_complete_day(self) -> date | None:
        mp = self.out / "metrics.jsonl"
        if not mp.exists():
            return None
        last: date | None = None
        for line in mp.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                dd = date.fromisoformat(str(rec.get("date")))
            except (ValueError, TypeError):
                continue
            if last is None or dd > last:
                last = dd
        return last

    def _init_dispatcher(self) -> None:
        import argparse as _ap

        core = self.core
        box: dict = {}
        orig = _ap.ArgumentParser.parse_args

        def spy(self_p, args=None, namespace=None):  # type: ignore[no-untyped-def]
            if getattr(self_p, "prog", "") == "rtc":
                box["root"] = self_p
            return orig(self_p, args, namespace)

        _ap.ArgumentParser.parse_args = spy
        os.environ["RTC_TEST"] = "1"
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                core.main(["--workspace", str(self.ws), "now", "--json", "--now", "2026-12-21T00:00:00+08:00"])
        finally:
            _ap.ArgumentParser.parse_args = orig
        self.root_parser = box["root"]

    def call(self, argv: list[str], now_ts: float, category: str | None = None) -> tuple[int | str, str, str, float]:
        """在进程内执行一条 rtc 命令（等价于 main()，但复用已解析的 argparse）。"""
        core, rtc_clock = self.core, self.rtc_clock
        now_iso = self.iso(now_ts)
        rtc_clock.set_test_now(now_iso, force=True)
        out, err = io.StringIO(), io.StringIO()
        t0 = time.perf_counter()
        rc: int | str = 0
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                args = self.root_parser.parse_args(["--workspace", str(self.ws), *argv])
                if getattr(args, "workspace", None):
                    core.set_workspace(Path(args.workspace))
                if getattr(args, "now", None) is not None:
                    rtc_clock.set_test_now(args.now, force=True)
                rc = args.func(args)
                if rc == 0 and not getattr(args, "dry_run", False):
                    core._sync_routine_truth_if_writer(args.func, args)
        except SystemExit as e:  # argparse 错误等
            rc = getattr(e, "code", 1) if e.code is not None else 1
        except Exception as e:  # noqa: BLE001
            rc = "EXC"
            tb = traceback.format_exc().splitlines()[-1]
            err.write(f"\n[EXC] {type(e).__name__}: {e} | {tb}\n")
        ms = (time.perf_counter() - t0) * 1000.0
        cat = category or (argv[0] if argv else "?")
        st = self.stats.setdefault(cat, {"n": 0, "ms": 0.0, "max_ms": 0.0, "bad": 0, "rc": {}})
        st["n"] += 1
        st["ms"] += ms
        st["max_ms"] = max(st["max_ms"], ms)
        key = str(rc)
        st["rc"][key] = st["rc"].get(key, 0) + 1
        if rc not in (0,):
            st["bad"] += 1
        return rc, out.getvalue(), err.getvalue(), ms

    def cmd(self, argv: list[str], now_ts: float, category: str | None = None, *, expect: tuple = (0,),
            allow_rc: tuple = ()) -> tuple[int | str, str, str, float]:
        rc, out, err, ms = self.call(argv, now_ts, category)
        if rc not in expect and rc not in allow_rc:
            self.anom("rc", f"{' '.join(argv[:6])} rc={rc}", at=self.iso(now_ts),
                      err=err.strip()[-400:], out=out.strip()[-200:], category=category or argv[0])
        if "Traceback" in err or "[EXC]" in err:
            self.anom("traceback", f"{' '.join(argv[:6])} traceback", at=self.iso(now_ts), err=err.strip()[-500:])
        return rc, out, err, ms

    # ------------------------------------------------------------------ 预置
    def _seal_routine(self, now_ts: float) -> None:
        import hashlib

        rfile = self.ws / "rules" / "routines.json"
        digest = hashlib.sha256(rfile.read_bytes()).hexdigest()
        data = json.loads(rfile.read_text(encoding="utf-8"))
        payload = {"digest": digest, "windows": len(data.get("alarmWindows") or []),
                   "at": datetime.fromtimestamp(now_ts, self.tz).isoformat(timespec="seconds")}
        (self.ws / "state" / "routine-seal.json").write_text(json.dumps(payload, ensure_ascii=False) + "\n",
                                                             encoding="utf-8")
        shutil.copyfile(rfile, self.ws / "state" / "backups" / "routines.program-last.json")

    def _normalize_jsc_unknown(self) -> int:
        """真实工作区 jscalendar.json 里 x-rtc:unknown 是 []，与 event.schema.json 冲突
        （要求 object|null），导致 create/edit 整包校验失败。先按原样尝试记录异常，再在
        副本里把它归一成 null 以便后续事件模拟能进行。返回修复条数。"""
        p = self.ws / "state" / "jscalendar.json"
        if not p.exists():
            return 0
        data = json.loads(p.read_text(encoding="utf-8"))
        fixed = 0
        for ev in data.get("events") or []:
            if ev.get("x-rtc:unknown") == []:
                ev["x-rtc:unknown"] = None
                fixed += 1
        if fixed:
            p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return fixed

    def _setup_workspace(self) -> None:
        t0 = self.local_ts(self.start, 0, 0) - 3600  # 起始日前一小时
        # 0) tasks.md 与 tasks.db 的历史漂移：先 dry-run 再 migrate（副本里）
        rc, out, err, _ = self.cmd(["tasks", "migrate", "--dry-run"], t0, "setup")
        self.setup_log = {"tasks_migrate_dry": err.strip()[-300:]}
        rc, out, err, _ = self.cmd(["tasks", "migrate"], t0, "setup")
        self.setup_log["tasks_migrate"] = err.strip()[-300:]
        # 1) 事件校验缺陷探测：在临时探针副本上试一次 create，记录现象（不动本世界）
        probe_ws = self.out / "_probe_ws"
        if probe_ws.exists():
            shutil.rmtree(probe_ws)
        shutil.copytree(self.ws, probe_ws)
        real_ws, self.ws = self.ws, probe_ws
        try:
            probe_argv = ["create", "--title", "预检探针", "--start", "2026-12-31T10:00:00+08:00",
                          "--end", "2026-12-31T10:30:00+08:00", "--now", self.iso(t0)]
            rc, out, err, _ = self.call(probe_argv, t0, "event-probe")
        finally:
            self.ws = real_ws
        shutil.rmtree(probe_ws, ignore_errors=True)
        self.setup_log["event_create_probe"] = {"rc": rc, "err": err.strip()[-300:]}
        if rc not in (0,):
            self.anom("defect", "rtc create 在真实工作区副本上校验失败（x-rtc:unknown=[] 与 schema 冲突）",
                      err=err.strip()[-300:], probe="rc=" + str(rc))
        self.fixed_unknown = self._normalize_jsc_unknown()
        self.setup_log["jsc_unknown_fixed"] = self.fixed_unknown

        if self.profile == "dst_ny":
            # 改时区（副本），再重新盖章（模拟「程序写出的」时刻表）
            rfile = self.ws / "rules" / "routines.json"
            r = json.loads(rfile.read_text(encoding="utf-8"))
            r["timezone"] = "America/New_York"
            r["tzOffset"] = "-05:00"
            rfile.write_text(json.dumps(r, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            self._seal_routine(t0)
            extra = [
                (["add-window", "--id", "monthly-nsc", "--label", "月度例会", "--start", "10:00",
                  "--end", "10:10", "--interval", "5", "--by-month-day", "1", "--ack", "知道了"], t0 + 3),
                (["add-window", "--id", "late-window", "--label", "夜间收尾", "--start", "23:50",
                  "--end", "23:54", "--interval", "5", "--oneoff", "--date", "2026-12-31"], t0 + 4),
            ]
            # 每年 DST 切换日各排两条一次性窗口（只在切换当天存在，不拖慢平日）
            for yr in range(2027, self.end.year + 1):
                gap = _nth_sunday(yr, 3, 2)   # 春季前跳：02:30 不存在
                dup = _nth_sunday(yr, 11, 1)  # 秋季回拨：01:30 出现两次
                extra.append((["add-window", "--id", f"dst-gap-{yr}", "--label", "DST 空档窗口",
                               "--start", "02:30", "--end", "02:40", "--interval", "5", "--oneoff",
                               "--date", gap.isoformat(), "--ack", "知道了"], t0))
                extra.append((["add-window", "--id", f"dst-dup-{yr}", "--label", "DST 回拨窗口",
                               "--start", "01:30", "--end", "01:40", "--interval", "5", "--oneoff",
                               "--date", dup.isoformat(), "--ack", "知道了"], t0))
            for argv, ts in extra:
                self.cmd(argv, ts, "setup")
            self._cleanup_stale_shadows(t0 + 5)

        if self.profile == "chaos":
            # 清单窗口 + 一个带有效期的临时窗口
            self.cmd(["add-window", "--id", "packing", "--label", "出门清单", "--start", "07:10",
                      "--end", "07:20", "--interval", "5", "--checklist", "钥匙", "--checklist", "钱包",
                      "--checklist", "手机", "--ack", "带齐了"], t0 + 1, "setup")
            self.cmd(["add-window", "--id", "exam-prep", "--label", "备考", "--start", "19:30",
                      "--end", "19:40", "--interval", "5", "--ack", "知道了",
                      "--valid-from", "2027-01-05", "--valid-until", "2027-02-05"], t0 + 2, "setup")

        if self.profile == "tasks_events":
            # 多两条每日模板
            self.cmd(["tasks", "add", "--id", "td-daily-reading", "--title", "阅读 20 分钟",
                      "--daily", "--category", "学习"], t0 + 1, "setup")

        # 2) 事件创建类 profile：预置常驻 L2 事件
        self._setup_events(t0)

    def _cleanup_stale_shadows(self, now_ts: float) -> None:
        """切时区后，jscalendar 里由旧 routine 投影出来的「影子事件」起点还是旧时区的
        绝对时刻，_drop_duplicate_event_windows 按「同一绝对时刻」去重会全部漏掉，
        导致每个窗口每天双响（起床/早报/... 各多一条）。这里先统计并报告，再像用户
        发现后那样用 cancel --uid 清掉这些影子事件，让十年模拟继续跑。"""
        j = self.load_json("state/jscalendar.json")
        routine = self.load_json("rules/routines.json")
        win_ids = {str(w.get("id")) for w in routine.get("alarmWindows") or []}
        stale = []
        for ev in j.get("events") or []:
            src = (ev.get("x-rtc:source") or {}).get("routineId") or (ev.get("source") or {}).get("routineId") or ""
            if not src:
                continue
            aliases = ev.get("x-rtc:aliases") or ev.get("aliases") or []
            if aliases and str(aliases[0]) in win_ids:
                stale.append({"uid": ev.get("uid"), "title": ev.get("title"), "src": src,
                              "rrule": ev.get("x-rtc:rrule"), "start": ev.get("start")})
        if not stale:
            return
        self.anom("defect",
                  f"切时区后留下 {len(stale)} 条旧 routine 影子事件，去重按同一绝对时刻比较导致失败，会与新窗口每天双响；已按用户清理流程 cancel",
                  stale=stale[:8])
        for it in stale:
            self.cmd(["cancel", "--uid", str(it["uid"])], now_ts, "setup", expect=(0,), allow_rc=(3, 4))

    def _setup_events(self, t0: float) -> None:
        if self.profile not in ("dst_ny", "tasks_events"):
            return
        tz = self.tz
        def off(d: date, hh: int, mm: int = 0) -> str:
            return datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz).isoformat()
        specs = []
        if self.profile == "dst_ny":
            uids = {k: self.new_uid() for k in ("monthly", "weekly", "leap", "dstappt")}
            specs = [
                (["create", "--uid", uids["monthly"], "--title", "月度复盘会",
                  "--start", off(date(2026, 12, 1), 9), "--end", off(date(2026, 12, 1), 10),
                  "--rrule", "FREQ=MONTHLY;BYMONTHDAY=1", "--pre-remind", "15"], t0 + 10),
                (["create", "--uid", uids["weekly"], "--title", "周会同步",
                  "--start", off(date(2026, 12, 21), 18), "--end", off(date(2026, 12, 21), 19),
                  "--rrule", "FREQ=WEEKLY;BYDAY=MO"], t0 + 11),
                (["create", "--uid", uids["leap"], "--title", "闰日纪念",
                  "--start", off(date(2028, 2, 29), 11), "--end", off(date(2028, 2, 29), 12),
                  "--rrule", "FREQ=YEARLY"], t0 + 12),
                (["create", "--uid", uids["dstappt"], "--title", "DST 切换当天凌晨预约",
                  "--start", "2027-03-14T02:30:00-05:00", "--end", "2027-03-14T03:00:00-05:00"], t0 + 13),
            ]
        else:
            uids = {k: self.new_uid() for k in ("monthly", "weekly", "birthday")}
            specs = [
                (["create", "--uid", uids["monthly"], "--title", "月度复盘",
                  "--start", off(date(2026, 12, 1), 10), "--end", off(date(2026, 12, 1), 11),
                  "--rrule", "FREQ=MONTHLY;BYMONTHDAY=1"], t0 + 10),
                (["create", "--uid", uids["weekly"], "--title", "周五周结",
                  "--start", off(date(2026, 12, 18), 17), "--end", off(date(2026, 12, 18), 18),
                  "--rrule", "FREQ=WEEKLY;BYDAY=FR"], t0 + 11),
                (["create", "--uid", uids["birthday"], "--title", "家人生日",
                  "--start", off(date(2027, 5, 20), 9), "--end", off(date(2027, 5, 20), 9, 30),
                  "--rrule", "FREQ=YEARLY"], t0 + 12),
            ]
        for argv, ts in specs:
            rc, out, err, _ = self.call(argv, ts, "setup")
            uid = argv[argv.index("--uid") + 1]
            title = argv[argv.index("--title") + 1]
            if rc == 0:
                self.events_created[uid] = title
            else:
                self.anom("event-create", f"预置事件创建失败 {title}", rc=str(rc), err=err.strip()[-300:])

    def _read_templates(self) -> None:
        db = self.ws / "state" / "tasks.db"
        slugs = []
        try:
            con = sqlite3.connect(f"{db.as_posix()}?mode=ro", uri=True)
            rows = con.execute("SELECT id FROM tasks WHERE id LIKE 'td-daily-%' AND status='open'").fetchall()
            con.close()
            slugs = sorted({r[0].removeprefix("td-daily-") for r in rows})
        except Exception:  # noqa: BLE001
            pass
        if slugs:
            self.templates = slugs

    # ------------------------------------------------------------------ 日循环
    def read_state(self) -> dict:
        try:
            return self.load_json("state/alarms.json")
        except Exception:  # noqa: BLE001
            return {}

    def _compute_ticks(self, day: date) -> tuple[dict[int, set[str]], list[int]]:
        """返回 (tick_reasons, heartbeat_ts)。

        tick_reasons: 需要真正跑 due 的时刻 → 关联窗口 id 集合。窗口一旦进入终态，
        它剩余的 tick 会跳过（due 在那种时刻是空操作，仅刷新心跳）。
        heartbeat_ts: 空闲时段的轻量心跳（等价于真实 5 分钟 cron 中不改变状态的 tick）。
        """
        state = self.read_state()
        start_ts = self.local_ts(day, 0, 0, 0)
        end_ts = datetime.combine(day + timedelta(days=1), dtime(0, 0), tzinfo=self.tz).timestamp()
        reasons: dict[int, set[str]] = {}

        def add(ts: float, wid: str) -> None:
            ts_i = int(ts)
            if start_ts <= ts_i < end_ts:
                reasons.setdefault(ts_i, set()).add(wid)

        add(start_ts + 125, "")  # 00:02:05 计划后第一次判定（自检/零触发告知）
        for w in state.get("windows") or []:
            if w.get("state") not in ("pending", "ringing"):
                continue
            wid = str(w.get("id") or "")
            try:
                st_dt = datetime.fromisoformat(w["start"])
                en_dt = datetime.fromisoformat(w["end"])
                st = st_dt.timestamp()
                en = en_dt.timestamp()
                interval = int(w.get("intervalMin") or 5)
                expect = int(w.get("expectFires") or 1)
                one_off = bool(w.get("oneOff"))
            except Exception:  # noqa: BLE001
                continue
            for k in range(min(expect, 400)):
                t = st + k * interval * 60
                if t > en + (90 if one_off else 0):
                    break
                add(t + 5, wid)
            eff_end = en + (90 if one_off else 0)
            expiry = (math.floor(eff_end) // 300 + 1) * 300 + 5
            add(expiry, wid)
            # 提前提醒 / 截止阶梯（L2 事件窗口）
            pre = w.get("preRemind")
            if pre:
                m = _parse_minutes(pre)
                if m:
                    add(st - m * 60 + 5, wid)
            due = w.get("dueDate")
            ladder = w.get("ddlLadder") or []
            if due and ladder:
                try:
                    dline = datetime.combine(date.fromisoformat(str(due)), st_dt.timetz()).timestamp()
                    for lab in ladder:
                        m = _parse_minutes(lab)
                        if m:
                            add(dline - m * 60 + 5, wid)
                except Exception:  # noqa: BLE001
                    pass
        # 轻量心跳：每 30 分钟一次，保持 lastOkAt 间隔 < 60 分钟阈值
        hbs: list[int] = []
        t = start_ts + 60
        while t < end_ts - 5:
            hbs.append(int(t))
            t += 1800
        return reasons, hbs

    def _ack_prob(self, w: dict) -> float:
        pid = str(w.get("id") or "")
        if self.profile == "baseline":
            table = {"wakeup": 0.90, "morning-report": 0.86, "follow": 0.82, "evening-report": 0.84, "close": 0.80}
            return table.get(pid, 0.75)
        if self.profile == "dst_ny":
            return 0.85
        if self.profile == "tasks_events":
            return 0.88
        if self.profile == "chaos":
            table = {"wakeup": 0.72, "morning-report": 0.70, "follow": 0.65, "evening-report": 0.68, "close": 0.65}
            return table.get(pid, 0.6)
        return 0.8

    def _schedule_acks(self, tick_ts: float, state: dict) -> None:
        tick_iso = self.iso(tick_ts)
        for w in state.get("windows") or []:
            if w.get("state") != "ringing":
                continue
            if w.get("lastFiredAt") != tick_iso:
                continue
            wid0 = str(w.get("id") or "")
            if self.acked_pending.get(wid0, 0) > tick_ts:
                continue  # 已经排过一条对这个窗口的确认，别重复排
            # 清单窗口：先勾一项再决定要不要确认
            if self.profile == "chaos" and w.get("id") == "packing" and w.get("checklist"):
                self.pending_acks.append((tick_ts + 20, {"kind": "check", "window": w["id"], "item": "钥匙"}))
            if self.rng.random() > self._ack_prob(w):
                continue  # 没人理，等过期
            delay = self.rng.choice([30, 45, 60, 75, 90, 120, 150, 180, 210, 240])
            end_ts = datetime.fromisoformat(w["end"]).timestamp()
            expiry = (math.floor(end_ts) // 300 + 1) * 300
            if tick_ts + delay >= expiry - 5:
                delay = max(15, int(min(delay, max(20, expiry - tick_ts - 25))))
            payload = {"kind": "ack", "window": w["id"], "hint": w.get("ackHint") or "知道了"}
            if self.profile == "chaos" and w.get("id") == "wakeup" and self.rng.random() < 0.06:
                payload["snooze"] = 10
            self.acked_pending[str(w.get("id") or "")] = tick_ts + delay
            self.pending_acks.append((tick_ts + delay, payload))

    def _do_ack(self, ts: float, payload: dict) -> None:
        self.acked_pending.pop(str(payload.get("window") or ""), None)
        argv = ["ack", "--window", payload["window"], "--text", payload.get("hint") or "知道了", "--now", self.iso(ts)]
        if payload.get("snooze"):
            argv += ["--snooze", str(payload["snooze"])]
        # 用户可能已经错过该窗口（过期后被 ack 属于正常 4/确认失败），记录但不常记异常
        self.cmd(argv, ts, "ack", expect=(0,), allow_rc=(3, 4, 2))

    # ---------- 各 profile 的「人生事件」调度 ----------
    def _daily_task_done_actions(self, day: date) -> list[tuple[float, str, dict]]:
        acts: list[tuple[float, str, dict]] = []
        compact = day.strftime("%Y%m%d")
        for slug in list(self.templates) + list(self.extra_templates):
            p = DAILY_DONE_P.get(slug, 0.45)
            if self.profile == "tasks_events":
                p = min(0.9, p + 0.18)
            if self.rng.random() < p:
                hh = self.rng.randint(8, 23)
                mm = self.rng.randint(0, 59)
                actions_ts = self.local_ts(day, hh, mm, self.rng.randint(0, 59))
                acts.append((actions_ts, "tasks_done", {"id": f"td-{compact}-daily-{slug}"}))
        cap = {"baseline": 3, "dst_ny": 2, "tasks_events": 4, "chaos": 2}.get(self.profile, 3)
        if len(acts) > cap:
            self.rng.shuffle(acts)
            acts = acts[:cap]
        return acts

    def _scheduled_life(self, day: date) -> list[tuple[float, str, dict]]:
        """周期性/随机生活事件：一次性提醒、改表、建事件、待办增删、查询等。"""
        acts: list[tuple[float, str, dict]] = []
        rng = self.rng
        prof = self.profile
        is_ny = prof == "dst_ny"

        # 每月 1 号 00:30：安排一条本月的一次性提醒（用 add-window --oneoff --date）
        if day.day == 1 and prof in ("baseline", "dst_ny", "chaos"):
            target = day + timedelta(days=rng.randint(2, 22))
            label = rng.choice(ONE_OFF_LABELS)
            ts = self.local_ts(day, 0, 30, 0)
            if target <= self.end:
                acts.append((ts, "oneoff_add", {"date": target.isoformat(), "label": label}))

        if prof == "baseline":
            # 每周日 21:00 加一条周任务，周内完成
            if day.weekday() == 0 and rng.random() < 0.8:
                acts.append((self.local_ts(day, 21, 0, 0), "task_add", {
                    "title": rng.choice(["整理本周笔记", "复盘周计划", "备份照片", "清一次临时目录"]),
                    "due": (day + timedelta(days=3)).isoformat()}))
            # 每年 7/1 与 1/1 调一次起床窗口
            if (day.month, day.day) == (7, 1):
                acts.append((self.local_ts(day, 0, 20, 0), "set_time", {"window": "wakeup", "start": "08:45", "end": "09:05"}))
            if (day.month, day.day) == (1, 1):
                acts.append((self.local_ts(day, 0, 20, 0), "set_time", {"window": "wakeup", "start": "08:30", "end": "08:50"}))

        if is_ny:
            # 每年 12 月 1 日排一条跨年夜 23:50 的一次性提醒
            if (day.month, day.day) == (12, 1):
                acts.append((self.local_ts(day, 0, 25, 0), "oneoff_add",
                             {"date": f"{day.year}-12-31", "label": "跨年倒计时", "hhmm": ("23:50", "23:54")}))
            # 每季度把起床窗口微调一次（冬令/夏令）
            if (day.month, day.day) == (3, 1):
                acts.append((self.local_ts(day, 0, 21, 0), "set_time", {"window": "wakeup", "start": "07:30", "end": "07:50"}))
            if (day.month, day.day) == (11, 1):
                acts.append((self.local_ts(day, 0, 21, 0), "set_time", {"window": "wakeup", "start": "08:30", "end": "08:50"}))

        if prof == "tasks_events":
            # 每周一加 1~2 条待办，周五前完成
            if day.weekday() == 0 and rng.random() < 0.9:
                for i in range(rng.randint(1, 2)):
                    acts.append((self.local_ts(day, rng.randint(8, 10), rng.randint(0, 59)), "task_add", {
                        "title": rng.choice(["写周报", "修 RTC 文档", "整理下载目录", "还图书馆的书", "跑一次体检", "核对账单", "清理收件箱", "更新简历"]),
                        "due": (day + timedelta(days=rng.randint(0, 5))).isoformat()}))
            # 每周五 17:00 后把本周新任务里一半标 done（无法预知 id，用 carry 占位：在下一次 task_add 后登记）
            # 每月 15 号新建一个带截止+阶梯的 L2 事件
            if day.day == 15:
                m = day.month + 1
                y = day.year + (1 if m > 12 else 0)
                m = (m - 1) % 12 + 1
                st_day = date(y, m, 20)
                acts.append((self.local_ts(day, 9, 30, 0), "event_create_adhoc", {
                    "uid": self.new_uid(), "title": rng.choice(["交年度材料", "体检预约", "旅行计划", "项目复盘"]),
                    "date": st_day.isoformat(), "deadline": (st_day + timedelta(days=5)).isoformat()}))
            # 每年 1 月 2 日加一条新的每日模板
            if (day.month, day.day) == (1, 2):
                acts.append((self.local_ts(day, 9, 0, 0), "task_add_daily", {"slug": f"reading-{day.year}"}))

        if prof == "chaos":
            # 每年 3/7/11 月择日设一段 2~9 天的停摆由主循环处理（这里只安排暂停/改表）
            if (day.month, day.day) in ((2, 10), (8, 10)):
                acts.append((self.local_ts(day, 0, 40, 0), "pause", {"days": 7, "reason": "年假"}))
            if (day.month, day.day) == (5, 1):
                acts.append((self.local_ts(day, 0, 45, 0), "add_window_temp", {"id": f"temp-{day.year}", "label": "夏季节电打卡"}))
            if (day.month, day.day) == (9, 1):
                acts.append((self.local_ts(day, 0, 46, 0), "disable", {"window": "follow"}))
            if (day.month, day.day) == (10, 15):
                acts.append((self.local_ts(day, 0, 46, 0), "enable", {"window": "follow"}))
            if day.day == 20 and rng.random() < 0.5:
                acts.append((self.local_ts(day, 12, 0, 0), "postpone", {"window": "evening-report"}))
            if day.day == 10 and rng.random() < 0.4:
                acts.append((self.local_ts(day, 8, 31, 0), "cancel", {"window": "wakeup"}))

        return acts

    def _run_life_action(self, ts: float, kind: str, p: dict) -> None:
        tz_iso = self.iso(ts)
        if kind == "oneoff_add":
            hhmm = p.get("hhmm") or ("10:00", "10:04")
            wid = f"once-{hhmm[0].replace(':', '')}-{p['date'].replace('-', '')}"
            self.cmd(["add-window", "--id", wid, "--label", p["label"], "--start", hhmm[0], "--end", hhmm[1],
                      "--interval", "5", "--oneoff", "--date", p["date"], "--ack", "知道了"], ts, "add-window",
                     expect=(0,), allow_rc=(4,))
        elif kind == "set_time":
            self.cmd(["set-time", "--window", p["window"], "--start", p["start"], "--end", p["end"]], ts, "set-time",
                     expect=(0,))
        elif kind == "tasks_done":
            self.cmd(["tasks", "done", p["id"]], ts, "tasks", expect=(0,), allow_rc=(4,))
        elif kind == "task_add":
            self.cmd(["tasks", "add", "--title", p["title"], "--due", p["due"]], ts, "tasks", expect=(0,))
        elif kind == "task_add_daily":
            slug = p["slug"]
            if slug not in self.extra_templates:
                self.extra_templates.append(slug)
            self.cmd(["tasks", "add", "--id", f"td-daily-{slug}", "--title", f"每日阅读 {slug}", "--daily",
                      "--category", "学习"], ts, "tasks", expect=(0,), allow_rc=(4,))
        elif kind == "event_create_adhoc":
            p = dict(p)
            p.setdefault("uid", self.new_uid())
            off = datetime.fromisoformat(p["date"] + "T10:00:00").replace(tzinfo=self.tz)
            end = off + timedelta(minutes=30)
            self.cmd(["create", "--uid", p["uid"], "--title", p["title"], "--start", off.isoformat(),
                      "--end", end.isoformat(), "--deadline", p["deadline"], "--pre-remind", "30",
                      "--ddl-ladder", "60", "--ddl-ladder", "10"], ts, "event", expect=(0,))
        elif kind == "pause":
            self.cmd(["pause", "--days", str(p["days"]), "--reason", p["reason"]], ts, "pause", expect=(0,))
            for i in range(1, int(p["days"]) + 1):
                self.paused_days.add((date.fromisoformat(tz_iso[:10]) + timedelta(days=i)).isoformat())
        elif kind == "add_window_temp":
            self.cmd(["add-window", "--id", p["id"], "--label", p["label"], "--start", "21:35", "--end", "21:40",
                      "--interval", "5", "--ack", "知道了", "--valid-from", f"{date.fromisoformat(tz_iso[:10]).isoformat()}",
                      "--valid-until", (date.fromisoformat(tz_iso[:10]) + timedelta(days=45)).isoformat()],
                     ts, "add-window", expect=(0,), allow_rc=(4,))
        elif kind == "disable":
            self.cmd(["disable", "--window", p["window"]], ts, "disable", expect=(0,))
        elif kind == "enable":
            self.cmd(["enable", "--window", p["window"]], ts, "enable", expect=(0,))
        elif kind == "postpone":
            self.cmd(["postpone", "--window", p["window"], "--days", "1"], ts, "postpone", expect=(0,), allow_rc=(3, 4))
        elif kind == "cancel":
            self.cmd(["cancel", "--window", p["window"]], ts, "cancel", expect=(0,), allow_rc=(3, 4))
        elif kind == "check":
            self.cmd(["check", "--window", p["window"], "--item", p["item"]], ts, "check", expect=(0,), allow_rc=(3, 4))
        else:
            self.anom("life", f"unknown life action {kind}")

    def _maybe_outage(self, day: date) -> bool:
        """chaos：每年 3/7/11 月挑一天开始一段 2~9 天停摆。返回今天是否在停摆中。"""
        if self.profile != "chaos":
            return False
        ds = day.isoformat()
        if ds in self.outage_days:
            return True
        if day.day == 1 and day.month in (4, 7, 12):
            span = self.rng.randint(2, 9)
            for i in range(span):
                self.outage_days.add((day + timedelta(days=i)).isoformat())
            return True
        return False

    # ---------- 单日 ----------
    def run_day(self, day: date) -> dict:
        d_iso = day.isoformat()
        self.cur_day = day
        self.msync_fast_ms = 0.0
        self.msync_full_ms = 0.0
        # 每 180 天让 metrics_sync 走一次「原版全量」——既是校验，也留下真实的 O(N) 代价实测点
        if self.fast_metrics and (day - self.start).days % 180 == 0:
            self._force_full_msync = True
        day_start = self.local_ts(day, 0, 0, 0)
        day_end = datetime.combine(day + timedelta(days=1), dtime(0, 0), tzinfo=self.tz).timestamp()
        m = {"date": d_iso, "dow": day.weekday(), "outage": False, "paused": False,
             "ticks": 0, "deliveries": 0, "alerts": 0, "acks": 0, "plan_ms": 0.0, "day_ms": 0.0}
        t0 = time.perf_counter()

        # 1) 停摆日：什么都不跑（宿主关机）
        if self._maybe_outage(day):
            m["outage"] = True
            m["day_ms"] = round((time.perf_counter() - t0) * 1000, 1)
            return m

        resume_from_outage = day.weekday() >= 0 and (day - timedelta(days=1)).isoformat() in self.outage_days

        # 2) 日切前的生活事件（00:30 之后的事在 tick 之间处理）
        life = self._scheduled_life(day)
        events: list[tuple[float, int, str, dict]] = [(ts, 1, k, p) for ts, k, p in life]
        for ts, k, p in self._daily_task_done_actions(day):
            events.append((ts, 0, k, p))

        # 3) 恢复日：宿主开机第一拍直接 due（触发停摆恢复）
        if resume_from_outage:
            ts = day_start + 5
            rc, out, err, ms = self.cmd(["due", "--now", self.iso(ts)], ts, "due", expect=(0,), allow_rc=(3,))
            m["ticks"] += 1
            self._scan_output(out, err, rc, ts, m)
            events = [(t, pr, k, p) for (t, pr, k, p) in events if t > ts + 1]
            events.append((day_start + 30, 2, "plan_resume", {}))
        # 4) 00:00:05 plan
        if not resume_from_outage:
            ts = day_start + 5
            rc, out, err, ms = self.cmd(["plan", "--now", self.iso(ts)], ts, "plan")
            m["plan_ms"] = round(ms, 1)
            m["msync_ms"] = round(self.msync_fast_ms, 1)
            if self.msync_full_ms > 0:
                m["msync_full_ms"] = round(self.msync_full_ms, 1)
                m["plan_full_equiv_ms"] = round(ms + max(0.0, self.msync_full_ms - self.msync_fast_ms), 1)
            self._scan_output(out, err, rc, ts, m)
        else:
            # 恢复日 due 已经自动补建了今天计划；这里不再重复 plan
            m["plan_ms"] = 0.0

        # 5) 00:00:10 tasks prep
        ts = day_start + 10
        rc, out, err, ms = self.cmd(["tasks", "prep", "--date", d_iso], ts, "tasks")
        m["prep"] = 1

        # 6) 收集当天的 due tick 时刻与轻量心跳时刻
        tick_reasons, hb_times = self._compute_ticks(day)
        ticks = sorted(t for t in tick_reasons if t >= day_start + 60)
        pending = list(events)
        for hb in hb_times:
            if hb >= day_start + 60:
                pending.append((float(hb), 1, "heartbeat", {}))
        pending.sort(key=lambda x: x[0])

        # 7) 时间序列执行
        while pending or ticks:
            next_tick = ticks[0] if ticks else float("inf")
            pending.sort(key=lambda x: x[0])
            next_ev = pending[0][0] if pending else float("inf")
            if next_tick <= next_ev:
                ts = ticks.pop(0)
                reasons = tick_reasons[ts]
                if reasons and all(reasons):
                    # 只有终态窗口才关联的 tick → 跳过（due 此时是空操作）
                    st = self.read_state()
                    live = {w.get("id") for w in st.get("windows") or []
                            if w.get("state") in ("pending", "ringing")}
                    if not (reasons & live):
                        continue
                rc, out, err, ms = self.cmd(["due", "--now", self.iso(ts)], ts, "due", expect=(0,), allow_rc=(3,))
                m["ticks"] += 1
                self._scan_output(out, err, rc, ts, m)
                if rc == 0 and out.strip():
                    # 宿主投递回执
                    self.call(["delivery-record", "--window", "-", "--target", "sim-chat", "--result", "ok",
                               "--at", self.iso(ts)], ts, "delivery-record")
                    self._schedule_acks(ts, self.read_state())
                    m["deliveries"] += 1
                # 把新排的 ack 并入 pending
                while self.pending_acks:
                    ats, payload = self.pending_acks.pop(0)
                    if ats < day_end:
                        pending.append((ats, 0, payload["kind"], payload))
            else:
                ts, _pr, kind, payload = pending.pop(0)
                if kind == "heartbeat":
                    # 等价于空闲 5 分钟 tick 的唯一副作用：刷新心跳（attemptAt/lastOkAt）
                    self.core.touch_heartbeat(datetime.fromtimestamp(ts, self.tz), ok=True)
                    m["hb"] = int(m.get("hb") or 0) + 1
                elif kind == "ack":
                    self._do_ack(ts, payload)
                    m["acks"] += 1
                elif kind == "check":
                    self._run_life_action(ts, "check", payload)
                elif kind == "plan_resume":
                    # 恢复日补跑一次 plan 核对（幂等，应显示已存在）
                    rc, out, err, ms = self.cmd(["plan", "--now", self.iso(ts)], ts, "plan")
                    m["plan_ms"] = round(ms, 1)
                else:
                    self._run_life_action(ts, kind, payload)

        # 8) 月末/年度只读查询
        self._periodic_queries(day, m)

        m["day_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        self._snapshot_sizes(day, m)
        return m

    def _scan_output(self, out: str, err: str, rc, ts: float, m: dict) -> None:
        if not out.strip():
            return
        for line in out.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith("⚠️") or s.startswith("⚠"):
                m["alerts"] += 1
                self.anom("alert", s[:300], at=self.iso(ts))
            elif s.startswith("plan:") or s.startswith("ack:") or s.startswith("due:") or s.startswith("tasks:") \
                    or s.startswith("backup:") or s.startswith("brief:") or s.startswith("history:"):
                continue
            # 其余视为投递文案（提醒 / 摘要 / 恢复提示）
            if "RTC 刚恢复" in s or "提醒" in s or "——" in s or "回复「" in s or "⏰" in s:
                pass

    def _periodic_queries(self, day: date, m: dict) -> None:
        ts = self.local_ts(day, 23, 50, 0)
        prof = self.profile
        # 每月 28 号做一组只读查询
        if day.day == 28 and prof in ("baseline", "dst_ny", "tasks_events", "chaos"):
            yday = (day - timedelta(days=1)).isoformat()
            self.cmd(["status", "--json", "--now", self.iso(ts)], ts, "query-status", expect=(0,))
            self.cmd(["history", yday, "--json"], ts, "query-history", expect=(0,))
            self.cmd(["schedule", yday], ts, "query-schedule", expect=(0,))
            self.cmd(["list", "--date", day.isoformat()], ts, "query-list", expect=(0,))
            self.cmd(["simulate", "--date", (day + timedelta(days=1)).isoformat(), "--now", self.iso(ts)], ts,
                     "query-simulate", expect=(0,))
            self.cmd(["brief", "--now", self.iso(ts)], ts, "query-brief", expect=(0,), allow_rc=(0, 3))
        if prof == "tasks_events" and day.day == 28:
            self.cmd(["tasks", "list", "--json"], ts, "query-tasks", expect=(0,))
            if day.month in (3, 6, 9, 12):
                ics_dir = self.out / "ics-exports" / f"{day.year}-{day.month:02d}"
                self.cmd(["export", "--ics", str(ics_dir)], ts, "query-export", expect=(0,))
        # 每年 12 月 30 日做年度对账查询
        if (day.month, day.day) == (12, 30):
            self.cmd(["stats", "--group-by", "month", "--json"], ts, "query-stats", expect=(0,))
            self.cmd(["history", "--range", f"{day.year}-01-01..{day.isoformat()}", "--json"], ts, "query-history-year",
                     expect=(0,))
            self.cmd(["tasks", "list", "--json"], ts, "query-tasks", expect=(0,))
            if prof in ("baseline", "tasks_events"):
                self.cmd(["export", "--ics", str(self.out / "ics-exports" / str(day.year))], ts, "query-export",
                         expect=(0,))

    def _snapshot_sizes(self, day: date, m: dict) -> None:
        ws = self.ws
        def fsize(rel: str) -> int:
            p = ws / rel
            try:
                return p.stat().st_size if p.is_file() else 0
            except OSError:
                return 0
        m["audit_bytes"] = fsize("state/audit.jsonl")
        m["alarms_bytes"] = fsize("state/alarms.json")
        m["history_bytes"] = fsize("state/history.db")
        m["tasks_bytes"] = fsize("state/tasks.db")
        m["jsc_bytes"] = fsize("state/jscalendar.json")
        m["agents_bytes"] = fsize("AGENTS.md")
        m["tasks_md_bytes"] = fsize("tasks.md")
        sched = ws / "state" / "schedule"
        try:
            if sched.is_dir():
                nf = 0
                nb = 0
                with os.scandir(sched) as it:
                    for e in it:
                        if e.name.endswith(".json"):
                            try:
                                nb += e.stat(follow_symlinks=False).st_size
                                nf += 1
                            except OSError:
                                pass
                m["sched_files"] = nf
                m["sched_bytes"] = nb
        except OSError:
            pass
        try:
            bk = list(self.backup_dir.glob("*.zip"))
            m["backup_files"] = len(bk)
            m["backup_bytes"] = sum(f.stat().st_size for f in bk)
        except OSError:
            pass
        # 每周统计一次库行数与事件数
        if day.weekday() == 0 or day == self.start:
            try:
                con = sqlite3.connect(str(ws / "state" / "tasks.db"))
                rows = con.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status").fetchall()
                con.close()
                m["tasks_rows"] = {r[0]: r[1] for r in rows}
            except Exception as e:  # noqa: BLE001
                self.anom("sqlite", f"tasks.db 读取失败: {e}")
            try:
                con = sqlite3.connect(str(ws / "state" / "history.db"))
                tabs = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                m["history_rows"] = {t: con.execute(f"SELECT COUNT(*) FROM [{t}]").fetchone()[0] for t in tabs}
                con.close()
            except Exception as e:  # noqa: BLE001
                self.anom("sqlite", f"history.db 读取失败: {e}")
            try:
                j = self.load_json("state/jscalendar.json")
                m["js_events"] = len(j.get("events") or [])
            except Exception:  # noqa: BLE001
                pass
            try:
                r = self.load_json("rules/routines.json")
                m["routine_windows"] = len(r.get("alarmWindows") or [])
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ 主流程
    def _yearly_from_metrics(self) -> dict:
        yearly: dict[str, dict] = {}
        mp = self.out / "metrics.jsonl"
        if not mp.exists():
            return yearly
        for line in mp.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            ds = str(rec.get("date") or "")
            if len(ds) < 4:
                continue
            y = yearly.setdefault(ds[:4], {"days": 0, "ticks": 0, "deliveries": 0, "alerts": 0, "acks": 0,
                                           "day_ms": 0.0, "plan_ms": 0.0, "msync_full_ms": 0.0,
                                           "outage_days": 0, "error_days": 0, "msync_full_points": 0})
            y["days"] += 1
            for k in ("ticks", "deliveries", "alerts", "acks"):
                y[k] += int(rec.get(k) or 0)
            for k in ("day_ms", "plan_ms", "msync_full_ms"):
                y[k] += float(rec.get(k) or 0)
            if rec.get("outage"):
                y["outage_days"] += 1
            if rec.get("error"):
                y["error_days"] += 1
            if rec.get("msync_full_ms"):
                y["msync_full_points"] += 1
        return yearly

    def _merged_stats(self) -> dict:
        merged = json.loads(json.dumps(self.prev_stats)) if self.prev_stats else {}
        for k, v in self.stats.items():
            t = merged.setdefault(k, {"n": 0, "ms": 0.0, "max_ms": 0.0, "bad": 0, "rc": {}})
            t["n"] += v["n"]
            t["ms"] += v["ms"]
            t["max_ms"] = max(t["max_ms"], v["max_ms"])
            t["bad"] += v["bad"]
            for rk, rv in v["rc"].items():
                t["rc"][rk] = t["rc"].get(rk, 0) + rv
        return merged

    def _save_stats(self) -> None:
        try:
            (self.out / "stats.json").write_text(json.dumps(self._merged_stats(), ensure_ascii=False),
                                                  encoding="utf-8")
        except OSError:
            pass

    def run(self) -> None:
        total_days = (self.end - self.start).days + 1
        if self.resume:
            self.attach()
            last = self._last_complete_day()
            if last is None:
                raise SystemExit("resume: metrics.jsonl 里找不到已完成的日期")
            d = last + timedelta(days=1)
            self.resume_info = {"resumed": True, "last_complete_day": last.isoformat(),
                                "interrupted_day": (last + timedelta(days=1)).isoformat(),
                                "note": "中断日（interrupted_day）按断电处理：当天未完成的窗口在次日 rollover 里结账；"
                                        "其逐日指标行缺失。续跑使用增量 metrics_sync 旁路（见 summary.fast_metrics）。"}
            with (self.out / "run.log").open("a", encoding="utf-8") as fp:
                fp.write(f"resume at {datetime.now().isoformat(timespec='seconds')} last_complete={last.isoformat()} "
                         f"next={d.isoformat()} fast_metrics={self.fast_metrics}\n")
        else:
            self.setup()
            (self.out / "run.log").write_text(
                f"world={self.name} profile={self.profile} seed={self.seed} "
                f"start={self.start} end={self.end} tz={self.tz_name}\n", encoding="utf-8"
            )
            d = self.start
        if self.args.max_days > 0:
            end = min(self.end, d + timedelta(days=self.args.max_days - 1))
        else:
            end = self.end
        self.day_count = 0
        yearly: dict[str, dict] = {}
        while d <= end:
            try:
                m = self.run_day(d)
            except Exception as e:  # noqa: BLE001
                self.anom("fatal-day", f"{d} 模拟异常: {type(e).__name__}: {e}",
                          tb=traceback.format_exc()[-800:])
                m = {"date": d.isoformat(), "error": str(e)}
            self.metrics_fp.write(json.dumps(m, ensure_ascii=False) + "\n")
            self.metrics_fp.flush()
            y = yearly.setdefault(str(d.year), {"days": 0, "ticks": 0, "deliveries": 0, "alerts": 0,
                                                "acks": 0, "day_ms": 0.0, "outage_days": 0})
            y["days"] += 1
            for k in ("ticks", "deliveries", "alerts", "acks"):
                y[k] += int(m.get(k) or 0)
            y["day_ms"] += float(m.get("day_ms") or 0)
            if m.get("outage"):
                y["outage_days"] += 1
            self.day_count += 1
            if self.day_count % 60 == 0 or d == end:
                with (self.out / "progress.log").open("a", encoding="utf-8") as fp:
                    fp.write(f"{d.isoformat()} days={self.day_count}/{total_days} "
                             f"elapsed={time.perf_counter() - self.sim_t0:.0f}s "
                             f"audit_MB={m.get('audit_bytes', 0) / 1e6:.1f}\n")
            if self.day_count % 30 == 0:
                self._save_stats()
            d += timedelta(days=1)
        self._save_stats()
        self.verify_and_summarize(self._yearly_from_metrics(), total_days)

    # ------------------------------------------------------------------ 收尾
    def verify_and_summarize(self, yearly: dict, total_days: int) -> None:
        end = self.end
        ts = self.local_ts(end, 23, 58, 0)
        checks = []

        def check(name: str, argv: list[str], expect=(0,), timeout_note: str = "") -> None:
            rc, out, err, ms = self.call(argv, ts, "verify-" + name)
            checks.append({"name": name, "argv": argv[:8], "rc": rc, "ms": round(ms, 1),
                           "out_head": out.strip()[:400], "err_tail": err.strip()[-300:]})
            if rc not in expect:
                self.anom("verify", f"收尾检查失败 {name}: rc={rc}", err=err.strip()[-300:])

        check("history_range_all", ["history", "--range", f"{self.start.isoformat()}..{end.isoformat()}", "--json"])
        check("history_month_last", ["history", "--month", f"{end.year}-{end.month:02d}", "--json"])
        check("stats_month", ["stats", "--group-by", "month", "--json"])
        check("stats_window", ["stats", "--group-by", "window", "--json"])
        check("schedule_last", ["schedule", end.isoformat(), "--json"])
        check("list_last", ["list", "--date", end.isoformat()])
        check("simulate_next", ["simulate", "--date", (end + timedelta(days=1)).isoformat(), "--now", self.iso(ts)])
        check("status_json", ["status", "--json", "--now", self.iso(ts)])
        check("now_json", ["now", "--json", "--now", self.iso(ts)])
        check("brief", ["brief", "--now", self.iso(ts)], expect=(0, 3))
        check("tasks_list", ["tasks", "list", "--json"])
        check("tasks_export", ["tasks", "export"])
        check("export_ics", ["export", "--ics", str(self.out / "ics-exports" / "final")])
        if self.profile == "dst_ny":
            for d in ("2027-03-14", "2027-11-07", "2028-02-29", "2032-02-29", "2036-02-29", "2027-01-01"):
                check("list_" + d, ["list", "--date", d])
                check("sim_" + d, ["simulate", "--date", d, "--now", self.iso(ts)])
        else:
            for d in ("2028-02-29", "2032-02-29", "2036-02-29"):
                check("sim_" + d, ["simulate", "--date", d, "--now", self.iso(ts)])

        # 数据量清单
        inv = {}
        ws = self.ws
        for p in sorted(ws.rglob("*")):
            if p.is_file():
                rel = p.relative_to(ws).as_posix()
                top = rel.split("/")[0]
                inv.setdefault(rel, p.stat().st_size)
        dir_stats = {}
        for rel, size in inv.items():
            parts = rel.split("/")
            if parts[0] == "state" and len(parts) >= 2 and parts[1] == "schedule":
                key = "state/schedule"
            elif parts[0] == "state" and len(parts) >= 2 and parts[1] in ("backups", "legacy", "migrate-backup"):
                key = f"state/{parts[1]}"
            elif len(parts) == 1:
                key = "(root)"
            elif len(parts) >= 2:
                key = "/".join(parts[:2]) if parts[0] == "state" else parts[0]
            else:
                key = rel
            st = dir_stats.setdefault(key, {"files": 0, "bytes": 0})
            st["files"] += 1
            st["bytes"] += size
        top_files = sorted(inv.items(), key=lambda kv: -kv[1])[:15]

        sqlite_stats = {}
        for name in ("history.db", "tasks.db", "metrics.db"):
            p = ws / "state" / name
            if not p.exists():
                continue
            try:
                con = sqlite3.connect(str(p))
                ic = con.execute("PRAGMA integrity_check").fetchone()[0]
                tabs = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                rows = {}
                for t in tabs:
                    try:
                        rows[t] = con.execute(f"SELECT COUNT(*) FROM [{t}]").fetchone()[0]
                    except Exception:  # noqa: BLE001
                        pass
                sqlite_stats[name] = {"bytes": p.stat().st_size, "integrity": ic, "rows": rows}
                con.close()
            except Exception as e:  # noqa: BLE001
                sqlite_stats[name] = {"error": str(e)}

        summary = {
            "world": self.name, "profile": self.profile, "seed": self.seed,
            "start": self.start.isoformat(), "end": self.end.isoformat(), "days": total_days,
            "tz": self.tz_name, "elapsed_s": round(time.perf_counter() - self.sim_t0, 1),
            "resume": self.resume_info,
            "fast_metrics": self.fast_metrics,
            "fast_metrics_note": ("阶段二续跑：rtc_metrics.metrics_sync 换成按快照文件 (mtime,size) 记忆的增量等价版；"
                                  "metrics_dump 由每天改为每周一；其余引擎行为未改。"
                                  "每 180 天强制走一次原版全量 metrics_sync 并记入 metrics.jsonl 的 msync_full_ms / plan_full_equiv_ms。"),
            "setup": getattr(self, "setup_log", {}),
            "templates": self.templates, "extra_templates": self.extra_templates,
            "stats": self._merged_stats(), "yearly": yearly,
            "anomaly_count": len(self.anomalies),
            "anomalies_by_kind": self._count_by(self.anomalies, "kind"),
            "anomalies_sample": self.anomalies[:40] + (self.anomalies[-40:] if len(self.anomalies) > 40 else []),
            "dir_stats": dir_stats, "top_files": top_files,
            "sqlite": sqlite_stats, "checks": checks,
            "backup_dir": {"path": str(self.backup_dir), "bytes": sum(f.stat().st_size for f in self.backup_dir.glob('*') if f.is_file()),
                           "files": len(list(self.backup_dir.glob('*')))},
        }
        (self.out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        # 人读小报
        lines = [
            f"# {self.name}（{self.profile}）十年模拟结果",
            f"- 区间：{self.start} → {self.end}（{total_days} 天），时区 {self.tz_name}，耗时 {summary['elapsed_s']}s",
            f"- 异常条数：{len(self.anomalies)}（{summary['anomalies_by_kind']}）",
            f"- 目录体积：{json.dumps(dir_stats, ensure_ascii=False)}",
            f"- 最大文件：{top_files[:8]}",
            f"- SQLite：{json.dumps({k: {'bytes': v.get('bytes'), 'integrity': v.get('integrity'), 'rows': v.get('rows')} for k, v in sqlite_stats.items()}, ensure_ascii=False)}",
        ]
        (self.out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.metrics_fp.close()
        if self.anom_fp:
            self.anom_fp.close()

    @staticmethod
    def _count_by(items: list[dict], key: str) -> dict:
        out: dict = {}
        for it in items:
            k = str(it.get(key))
            out[k] = out.get(k, 0) + 1
        return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--world", required=True)
    ap.add_argument("--profile", choices=["baseline", "dst_ny", "tasks_events", "chaos"], required=True)
    ap.add_argument("--seed", type=int, default=20261221)
    ap.add_argument("--start", default="2026-12-22")
    ap.add_argument("--end", default="2036-12-21")
    ap.add_argument("--max-days", type=int, default=0, help=">0 时只跑 N 天（冒烟用）")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--code", type=Path, default=DEFAULT_CODE)
    ap.add_argument("--src-ws", type=Path, required=True,
                    help="已安装的 RTC 工作区路径（只读复制到副本，所有写操作只在副本）")
    ap.add_argument("--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT)
    ap.add_argument("--keep-fsync", action="store_true", help="保留 os.fsync（更真实但慢）")
    ap.add_argument("--resume", action="store_true",
                    help="断点续跑：不删目录，接着 metrics.jsonl 最后一个完整日的次日继续（中断日按断电处理）")
    ap.add_argument("--no-fast-metrics", action="store_true",
                    help="不做 metrics_sync 增量旁路（原始 O(N²) 全量重扫，极慢，仅用于对照）")
    args = ap.parse_args()
    if args.max_days > 0 and not args.resume:
        s = date.fromisoformat(args.start)
        args.end = (s + timedelta(days=args.max_days - 1)).isoformat()
    w = World(args)
    w.run()
    print(f"[{w.name}] done in {time.perf_counter() - w.sim_t0:.1f}s -> {w.out / 'summary.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())