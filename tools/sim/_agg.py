"""把 4 个世界的逐日 metrics 聚合为「逐年摘要」，供报告使用。"""
from __future__ import annotations
import json, statistics, sys
from pathlib import Path

SIM = Path(__file__).resolve().parent
WORLDS = {
    "base-life": SIM / "worlds" / "base-life" / "metrics.jsonl",
    "ny-dst": SIM / "worlds" / "ny-dst" / "metrics.jsonl",
    "tasks-events": SIM / "worlds" / "tasks-events" / "metrics.jsonl",
    "chaos-drift": SIM / "worlds" / "chaos-drift" / "metrics.jsonl",
}


def load(p: Path) -> list[dict]:
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def agg(name: str, rows: list[dict]) -> dict:
    years: dict[str, list[dict]] = {}
    for r in rows:
        years.setdefault(str(r["date"])[:4], []).append(r)
    res = {"world": name, "days": len(rows), "first": rows[0]["date"], "last": rows[-1]["date"], "years": {}}
    for y, rs in sorted(years.items()):
        good = [r for r in rs if not r.get("outage") and "error" not in r]
        last = rs[-1]
        def med(k):
            v = [float(r.get(k) or 0) for r in good if r.get(k) is not None]
            return round(statistics.median(v), 1) if v else None
        def p95(k):
            v = sorted(float(r.get(k) or 0) for r in good if r.get(k) is not None)
            return round(v[int(len(v) * 0.95) - 1], 1) if v else None
        def mean(k):
            v = [float(r.get(k) or 0) for r in good if r.get(k) is not None]
            return round(sum(v) / len(v), 1) if v else None
        row = {
            "days": len(rs), "active_days": len(good), "outage_days": sum(1 for r in rs if r.get("outage")),
            "ticks": sum(int(r.get("ticks") or 0) for r in rs),
            "deliveries": sum(int(r.get("deliveries") or 0) for r in rs),
            "acks": sum(int(r.get("acks") or 0) for r in rs),
            "alerts": sum(int(r.get("alerts") or 0) for r in rs),
            "day_ms_med": med("day_ms"), "day_ms_p95": p95("day_ms"), "day_ms_mean": mean("day_ms"),
            "plan_ms_med": med("plan_ms"), "plan_ms_p95": p95("plan_ms"),
            "msync_full_points": [(r["date"], r.get("msync_full_ms"), r.get("plan_full_equiv_ms"))
                                  for r in rs if r.get("msync_full_ms")],
            "end": {k: last.get(k) for k in ("date", "audit_bytes", "history_bytes", "tasks_bytes", "jsc_bytes",
                                             "tasks_md_bytes", "export_tasks_md_bytes",
                                             "sched_files", "sched_bytes", "backup_files",
                                             "backup_bytes", "tasks_rows", "history_rows", "js_events",
                                             "routine_windows", "alarms_bytes")},
        }
        res["years"][y] = row
    # anomalies
    ap = WORLDS[name].parent / "anomalies.jsonl"
    if ap.exists():
        kinds: dict[str, int] = {}
        alerts: dict[str, int] = {}
        for line in ap.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                a = json.loads(line)
            except ValueError:
                continue
            kinds[a.get("kind", "?")] = kinds.get(a.get("kind", "?"), 0) + 1
            if a.get("kind") == "alert":
                msg = str(a.get("msg", ""))
                key = msg[:16]
                alerts[key] = alerts.get(key, 0) + 1
        res["anomalies"] = kinds
        res["alert_kinds"] = alerts
    return res


def main() -> None:
    out = {}
    for name, p in WORLDS.items():
        rows = load(p)
        out[name] = agg(name, rows)
    dest = SIM / "phase1_yearly.json"
    dest.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    for name, d in out.items():
        print(f"== {name}: {d['first']} .. {d['last']} ({d['days']} days), anomalies={d.get('anomalies')}")
        for y, r in d["years"].items():
            e = r["end"]
            print(f"  {y}: days={r['days']:3d} act={r['active_days']:3d} outage={r['outage_days']:2d} "
                  f"ticks={r['ticks']:4d} deliv={r['deliveries']:4d} acks={r['acks']:4d} alerts={r['alerts']:3d} "
                  f"day_ms med={r['day_ms_med']} p95={r['day_ms_p95']} | plan med={r['plan_ms_med']} p95={r['plan_ms_p95']} "
                  f"| audit={e['audit_bytes']/1e6:.1f}MB sched={e['sched_files']}f/{e['sched_bytes']/1e6:.2f}MB "
                  f"hist={e['history_bytes']/1e6:.2f}MB tasks={e['tasks_bytes']/1e6:.2f}MB md={e['tasks_md_bytes']/1e3:.0f}KB "
                  f"bk={e['backup_files']}f/{e['backup_bytes']/1e6:.1f}MB jsc_ev={e.get('js_events')} rw={e.get('routine_windows')}")
            for pt in r["msync_full_points"]:
                print(f"       full msync point: {pt}")
            if e.get("tasks_rows"):
                print(f"       tasks_rows={e['tasks_rows']} history_rows={e.get('history_rows')}")
    print("saved:", dest)


if __name__ == "__main__":
    main()