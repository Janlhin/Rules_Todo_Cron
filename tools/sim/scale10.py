#!/usr/bin/env python3
"""第 10 年规模压测：把第 5 年末的工作区副本「合成扩容」到第 10 年体量，再用真实引擎实测。

做两件事：
  1) 扩容（只动 scale10 副本，不碰 worlds/ 与真实工作区）：
     - state/schedule/*.json：用 2030-12-22..2031-12-21 这 365 个真实快照按「同星期几」模板克隆，
       日期改写为 2031-12-22..2036-12-21（共 3653 天快照）；
     - history.db：把 2026-12-22..2031-02 的 daily/events/checklist 行日期 +5 年克隆进未来；
     - tasks.db：把 id/due_date/时间戳里的日期 +5 年克隆成新行（行数≈第 10 年预期）；
     - audit.jsonl：追加一份自身副本（体积≈10 年线性外推）。
  2) 实测：真实 metrics_sync（PR #258 起引擎原生按快照指纹增量同步）、跑 7 个模拟日
     （metrics_dump 每周节流）、十年期查询与收尾校验，结果写 scale10/<world>/scale10.json。

用法:
  python scale10.py --world base-life --profile baseline --src-ws <5年级 ws 路径>
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import rtc10y as R  # noqa: E402

START = date(2026, 12, 22)
END = date(2036, 12, 21)
MID5 = date(2031, 12, 21)      # 前 5 年数据 → +5 年克隆落点从 2031-12-22 开始
TEMPLATE_LO = date(2030, 12, 22)
TEMPLATE_HI = date(2031, 12, 21)
DAYS7 = [date(2036, 12, 15) + timedelta(days=i) for i in range(7)]  # 最后 7 天：2036-12-15..2036-12-21


def shift_date(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:
        return d.replace(year=d.year + years, day=28)


def shift_iso(s, years: int):
    if isinstance(s, str) and len(s) >= 10 and s[4] == "-" and s[7] == "-":
        try:
            d = date.fromisoformat(s[:10])
            return shift_date(d, years).isoformat() + s[10:]
        except ValueError:
            return s
    return s


def shift_id(s: str, years: int) -> str:
    m = re.search(r"(20\d{2})(\d{2})(\d{2})", s)
    if not m:
        return s
    try:
        d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return s
    nd = shift_date(d, years)
    return s[:m.start()] + nd.strftime("%Y%m%d") + s[m.end():]


def scale_snapshots(ws: Path) -> dict:
    from concurrent.futures import ThreadPoolExecutor

    sched = ws / "state" / "schedule"
    have = {p.stem for p in sched.glob("*.json")}
    dated: list[tuple[date, Path]] = []
    for p in sched.glob("*.json"):
        try:
            dated.append((date.fromisoformat(p.stem), p))
        except ValueError:
            pass
    dated.sort()
    # 模板 = 该世界最后 365 个真实快照（不同世界中止日期不同，不能写死日期区间）
    tmpl_pairs = dated[-365:]
    tmpl_files = [p for _, p in tmpl_pairs]
    tmpl_dates = [d for d, _ in tmpl_pairs]
    tmpl_text: dict[int, str] = {}
    by_wd: dict[int, list[int]] = {}
    for i, td in enumerate(tmpl_dates):
        by_wd.setdefault(td.weekday(), []).append(i)
    jobs: list[tuple[Path, str]] = []
    d = (tmpl_dates[-1] + timedelta(days=1)) if tmpl_dates else (TEMPLATE_HI + timedelta(days=1))
    while d <= END:
        d_iso = d.isoformat()
        if d_iso not in have:
            # 选模板：同星期几且年内位置最接近；纯文本替换日期（快照是缩进 JSON）
            pool = by_wd.get(d.weekday()) or list(range(len(tmpl_dates)))
            ti = min(pool, key=lambda i: abs((tmpl_dates[i] - d).days))
            if ti not in tmpl_text:
                tmpl_text[ti] = tmpl_files[ti].read_text(encoding="utf-8")
            t_iso = tmpl_dates[ti].isoformat()
            jobs.append((sched / f"{d_iso}.json", tmpl_text[ti].replace(t_iso, d_iso)))
        d += timedelta(days=1)

    def _w(job: tuple[Path, str]) -> None:
        job[0].write_text(job[1], encoding="utf-8")

    with ThreadPoolExecutor(max_workers=16) as ex:
        list(ex.map(_w, jobs))
    files = list(sched.glob("*.json"))
    return {"added": len(jobs), "files": len(files), "bytes": sum(p.stat().st_size for p in files)}


def scale_history(ws: Path) -> dict:
    db = ws / "state" / "history.db"
    con = sqlite3.connect(str(db))
    con.execute("PRAGMA synchronous=OFF")
    out = {}
    rows = con.execute("SELECT date, window_id, label, type, expect, fired, acked_at, missed, state FROM daily "
                       "WHERE date BETWEEN ? AND ?", (START.isoformat(), MID5.isoformat())).fetchall()
    for r in rows:
        con.execute("INSERT OR IGNORE INTO daily VALUES (?,?,?,?,?,?,?,?,?)",
                    (shift_iso(r[0], 5), r[1], r[2], r[3], r[4], r[5], shift_iso(r[6], 5), r[7], r[8]))
    out["daily_cloned"] = len(rows)
    rows = con.execute("SELECT ts, date, window_id, item_id, kind, from_date, to_date, note, actor, source FROM events "
                       "WHERE date BETWEEN ? AND ?", (START.isoformat(), MID5.isoformat())).fetchall()
    for r in rows:
        con.execute("INSERT INTO events (ts, date, window_id, item_id, kind, from_date, to_date, note, actor, source) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (shift_iso(r[0], 5), shift_iso(r[1], 5), r[2], r[3], r[4], shift_iso(r[5], 5),
                     shift_iso(r[6], 5), r[7], r[8], r[9]))
    out["events_cloned"] = len(rows)
    rows = con.execute("SELECT date, window_id, item_id, item_label, ordinal, checked_at FROM checklist "
                       "WHERE date BETWEEN ? AND ?", (START.isoformat(), MID5.isoformat())).fetchall()
    for r in rows:
        con.execute("INSERT OR IGNORE INTO checklist VALUES (?,?,?,?,?,?)",
                    (shift_iso(r[0], 5), r[1], r[2], r[3], r[4], shift_iso(r[5], 5)))
    out["checklist_cloned"] = len(rows)
    con.commit()
    for t in ("windows", "daily", "events", "checklist"):
        out[t + "_rows"] = con.execute(f"SELECT COUNT(*) FROM [{t}]").fetchone()[0]
    con.close()
    return out


def scale_tasks(ws: Path, target_rows: int) -> dict:
    db = ws / "state" / "tasks.db"
    con = sqlite3.connect(str(db))
    con.execute("PRAGMA synchronous=OFF")
    out = {}
    cols = "id, title, due_date, start_time, end_time, category, status, done_ts, source, created_ts, updated_ts"
    rows = con.execute(f"SELECT {cols} FROM tasks").fetchall()
    n0 = len(rows)
    for i, r in enumerate(rows):
        nid = shift_id(r[0], 5)
        if nid == r[0]:
            nid = f"{r[0]}-y10"
        con.execute(f"INSERT OR IGNORE INTO tasks ({cols}) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (nid, r[1], shift_iso(r[2], 5), r[3], r[4], r[5], r[6], shift_iso(r[7], 5), r[8],
                     shift_iso(r[9], 5), shift_iso(r[10], 5)))
    cur = con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    out["cloned_actual"] = cur - n0
    # 任务更密的世界（tasks-events）：再补一批「+9 年」克隆行凑够目标行数
    extra = 0
    if target_rows > cur:
        daily_rows = con.execute("SELECT * FROM tasks WHERE id LIKE 'td-%-daily-%' ORDER BY id LIMIT 4000").fetchall()
        k = 0
        while cur < target_rows and daily_rows:
            r = daily_rows[k % len(daily_rows)]
            k += 1
            nid = f"{shift_id(r[0], 9)}-x{k}"
            try:
                con.execute(f"INSERT OR IGNORE INTO tasks ({cols}) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (nid, r[1], shift_iso(r[2], 9), r[3], r[4], r[5], r[6], shift_iso(r[7], 9), r[8],
                             shift_iso(r[9], 9), shift_iso(r[10], 9)))
                cur = con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
                extra += 1
            except sqlite3.IntegrityError:
                pass
            if k > 20000:
                break
    out["extra"] = extra
    con.commit()
    out["rows_total"] = con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    out["by_status"] = dict(con.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status").fetchall())
    con.close()
    return out


def pad_audit(ws: Path) -> dict:
    p = ws / "state" / "audit.jsonl"
    size0 = p.stat().st_size
    target = int(size0 * 1.98)  # 5 年 → 10 年，约 ×2
    with p.open("r+b") as fp:
        pos = 0
        fp.seek(0, os.SEEK_END)
        while fp.tell() < target:
            fp.seek(pos)
            chunk = fp.read(min(4 << 20, size0 - pos))
            if not chunk:
                pos = 0
                continue
            fp.seek(0, os.SEEK_END)
            fp.write(chunk)
            pos += len(chunk)
            if pos >= size0:
                pos = 0
    return {"before": size0, "after": p.stat().st_size}


_seen_cache: dict = {}


def seen_safe(con):  # noqa: ANN001
    key = id(con)
    if key not in _seen_cache:
        _seen_cache[key] = {r[0] for r in con.execute("SELECT id FROM tasks")}
    return _seen_cache[key]


def build_scale_ws(src_ws: Path, dst: Path, backup_dir: Path, target_rows: int) -> dict:
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True)
    ws = dst / "ws"
    shutil.copytree(src_ws, ws)
    if backup_dir.exists():
        shutil.rmtree(backup_dir)
    backup_dir.mkdir(parents=True)
    (ws / "rules" / "backup.json").write_text(
        json.dumps({"targets": [str(backup_dir)], "keep": 12, "zipEveryDays": 30, "zipPrefix": "RTC"},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    _seen_cache.clear()
    info = {"src_ws": str(src_ws)}
    t0 = time.perf_counter()
    info["snapshots"] = scale_snapshots(ws)
    info["history"] = scale_history(ws)
    info["tasks"] = scale_tasks(ws, target_rows)
    info["audit"] = pad_audit(ws)
    info["build_s"] = round(time.perf_counter() - t0, 1)
    return info


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--world", required=True)
    ap.add_argument("--profile", required=True)
    ap.add_argument("--src-ws", type=Path, required=True)
    ap.add_argument("--seed", type=int, default=20261221)
    ap.add_argument("--target-task-rows", type=int, default=31000)
    ap.add_argument("--out", type=Path, default=HERE / "scale10")
    ap.add_argument("--code", type=Path, default=R.DEFAULT_CODE)
    ap.add_argument("--backup-root", type=Path, default=HERE / "scale10_backups")
    args = ap.parse_args()

    dst = (args.out / args.world).resolve()
    backup_dir = args.backup_root.resolve() / args.world
    info = build_scale_ws(args.src_ws, dst, backup_dir, args.target_task_rows)
    print(json.dumps({"built": info}, ensure_ascii=False), flush=True)

    ns = argparse.Namespace(world=args.world, profile=args.profile, seed=args.seed,
                            start=START.isoformat(), end=END.isoformat(), max_days=0, out=args.out,
                            code=args.code, src_ws=args.src_ws, backup_root=args.backup_root,
                            keep_fsync=False, resume=False, no_fast_metrics=False)
    w = R.World(ns)
    w.out = dst
    w.ws = dst / "ws"
    w.backup_dir = backup_dir
    w.attach()  # 导入引擎并打补丁；不删目录

    result: dict = {"world": args.world, "profile": args.profile, "build": info}

    # 1) 原版全量 metrics_sync（第 10 年规模下的 O(N) 代价；也就是原版 plan 每天要付的钱）
    st = w.core.load_state()
    t0 = time.perf_counter()
    try:
        nrows = w._orig_metrics_sync(st)
        ok = True
    except Exception as e:  # noqa: BLE001
        nrows, ok = 0, False
        result["full_metrics_sync_error"] = f"{type(e).__name__}: {e}"
    result["full_metrics_sync"] = {"ms": round((time.perf_counter() - t0) * 1000, 1), "rows": nrows, "ok": ok}
    print("full metrics_sync:", result["full_metrics_sync"], flush=True)

    # 2) 用引擎原生增量 metrics_sync（PR #258 起按快照指纹；harness 仅计时并每周节流 metrics_dump）跑 2036-12-15..2036-12-21 共 7 天
    days_out = []
    for d in DAYS7:
        w.cur_day = d
        try:
            m = w.run_day(d)
        except Exception as e:  # noqa: BLE001
            m = {"date": d.isoformat(), "error": f"{type(e).__name__}: {e}"}
        days_out.append(m)
        w.metrics_fp.write(json.dumps(m, ensure_ascii=False) + "\n")
        w.metrics_fp.flush()
        print("day:", json.dumps({k: m.get(k) for k in ("date", "day_ms", "plan_ms", "msync_ms", "ticks", "acks", "alerts", "error")}, ensure_ascii=False), flush=True)
    result["days"] = days_out
    tail = [m for m in days_out if not m.get("error")]
    if len(tail) > 2:
        warm = tail[1:]
        result["day_warm_avg_ms"] = round(sum(float(x.get("day_ms") or 0) for x in warm) / len(warm), 1)
        result["plan_warm_avg_ms"] = round(sum(float(x.get("plan_ms") or 0) for x in warm) / len(warm), 1)
        result["msync_warm_avg_ms"] = round(sum(float(x.get("msync_ms") or 0) for x in warm) / len(warm), 1)

    # 3) 十年期查询与收尾校验（只计时，不深究业务输出）
    ts = w.local_ts(END, 23, 58, 0)
    checks = []

    def chk(name: str, argv: list[str], expect=(0,)) -> None:
        rc, out, err, ms = w.call(argv, ts, "verify-" + name)
        checks.append({"name": name, "argv": argv[:8], "rc": rc, "ms": round(ms, 1),
                       "out_head": out.strip()[:200], "err_tail": err.strip()[-200:]})

    chk("history_range_10y", ["history", "--range", f"{START.isoformat()}..{END.isoformat()}", "--json"])
    chk("history_month_last", ["history", "--month", f"{END.year}-{END.month:02d}", "--json"])
    chk("stats_month", ["stats", "--group-by", "month", "--json"])
    chk("stats_window", ["stats", "--group-by", "window", "--json"])
    chk("schedule_last", ["schedule", END.isoformat(), "--json"])
    chk("list_last", ["list", "--date", END.isoformat()])
    chk("simulate_next", ["simulate", "--date", (END + timedelta(days=1)).isoformat(), "--now", w.iso(ts)])
    chk("status_json", ["status", "--json", "--now", w.iso(ts)])
    chk("brief", ["brief", "--now", w.iso(ts)])
    chk("tasks_list", ["tasks", "list", "--json"])
    chk("tasks_export", ["tasks", "export"])
    chk("export_ics", ["export", "--ics", str(dst / "ics-exports" / "year10")])
    result["checks"] = checks

    # 4) 第 10 年体量清单
    sqlite_stats = {}
    for name in ("history.db", "tasks.db", "metrics.db"):
        p = w.ws / "state" / name
        if not p.exists():
            continue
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
    sched = w.ws / "state" / "schedule"
    sfiles = list(sched.glob("*.json"))
    bk = list(backup_dir.glob("*.zip"))
    jsc = json.loads((w.ws / "state" / "jscalendar.json").read_text(encoding="utf-8"))
    sizes = {
        "audit_bytes": (w.ws / "state" / "audit.jsonl").stat().st_size,
        "history_bytes": (w.ws / "state" / "history.db").stat().st_size,
        "tasks_bytes": (w.ws / "state" / "tasks.db").stat().st_size,
        "metrics_bytes": (w.ws / "state" / "metrics.db").stat().st_size,
        "tasks_md_bytes": (w.ws / "tasks.md").stat().st_size if (w.ws / "tasks.md").exists() else 0,
        "sched_files": len(sfiles), "sched_bytes": sum(p.stat().st_size for p in sfiles),
        "js_events": len(jsc.get("events") or []),
        "backup_files": len(bk), "backup_bytes": sum(p.stat().st_size for p in bk),
        "ws_total_bytes": sum(p.stat().st_size for p in w.ws.rglob("*") if p.is_file()),
    }
    result["sizes"] = sizes
    result["sqlite"] = sqlite_stats
    result["anomalies"] = w.anomalies[-60:]
    result["elapsed_s"] = round(time.perf_counter() - w.sim_t0, 1)
    (dst / "scale10.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    w.metrics_fp.close()
    if w.anom_fp:
        w.anom_fp.close()
    print(f"[{args.world}] scale10 done -> {dst / 'scale10.json'}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())