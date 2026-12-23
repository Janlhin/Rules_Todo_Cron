# Ten-year RTC simulation harness

Reusable long-horizon regression harness for `Rules_Todo_Cron`, extracted from the
10-year simulation tracked by #269 and the `ny-dst` recurrence observations in #248.

The harness copies an installed RTC workspace into an isolated simulation world and
drives the real deterministic engine (`code/rtc_core.py`) day by day with a frozen
clock. It never writes to the source workspace, never pushes to Git/remotes, and
keeps backup targets inside the requested output/backup directories.

## Files

- `rtc10y.py` — deterministic multi-year driver: profiles, daily `plan` / `tasks prep` /
  `due` / user actions, resume support, per-day metrics, anomalies and summaries.
- `scale10.py` — synthetic year-10 scale benchmark built from a year-5 workspace copy
  (volume, latency and SQLite integrity measurements only; it does not prove behavior
  for years 6–10).
- `_agg.py` — aggregates each world's `metrics.jsonl` into yearly summaries.
- `README.md` — this file.

## Requirements

- Python 3.11+ with the repository dependencies (see `pyproject.toml`).
- An installed RTC workspace passed via `--src-ws`. The harness copies it before
  running; the original directory is read-only to the harness. Use a disposable test
  workspace when trying the harness for the first time.
- `--code` defaults to `<repo>/code`; override it to pin another checkout/commit.

## Run a world

```powershell
python tools/sim/rtc10y.py `
  --world ny-dst --profile dst_ny --seed 7 `
  --start 2026-12-22 --end 2036-12-21 `
  --src-ws <installed-rtc-workspace> `
  --out <output-dir>
```

Profiles:

| Profile | Scenario |
|---|---|
| `baseline` | Regular weekday routine in `Asia/Shanghai` |
| `dst_ny` | `America/New_York`, monthly/weekly leap-day events, DST gap and fall-back windows (see #248) |
| `tasks_events` | Heavier task and L2 event workload |
| `chaos` | Random outage days, pause/disable/cancel/postpone drift |

Useful options:

- `--max-days N` — short smoke run (e.g. `--max-days 2`).
- `--resume` — continue from the day after the last complete `metrics.jsonl` entry.
- `--keep-fsync` — keep real `fsync`/SQLite synchronous behavior (slower, closer to disk latency).
- `--no-fast-metrics` — disable the incremental `metrics_sync` bypass to measure the original O(N²) path.
- `--backup-root DIR` — sandbox root for per-world backup zips; default `<tools/sim>/backups`.
  Each world writes to `<backup-root>/<world>/`.

Outputs under `<output-dir>/<world>/`: `ws/` (final copied workspace), `metrics.jsonl`,
`anomalies.jsonl`, `progress.log`, `summary.json`, `summary.md`, and `ics-exports/`.

## Reproduce #248 (`ny-dst`)

```powershell
python tools/sim/rtc10y.py `
  --world ny-dst --profile dst_ny --seed 7 `
  --src-ws <installed-rtc-workspace> --out <output-dir> --max-days 2
```

The `dst_ny` profile switches the copy to `America/New_York`, creates monthly, weekly,
leap-day (`2028-02-29`) and DST-transition appointments, and schedules one-off windows
around nonexistent/duplicated local times. Run the full range or `--resume` to inspect
recurrence behavior in years 2–10. See #248 and PR #302 for the observed baseline
issues and fixes.

## Year-10 scale benchmark

After `rtc10y.py` has produced a year-5 world (e.g. `worlds/base-life/ws`):

```powershell
python tools/sim/scale10.py `
  --world base-life --profile baseline `
  --src-ws <output-dir>/worlds/base-life/ws `
  --out <scale-output-dir>
```

`scale10.py` clones snapshots/history/tasks/audit into a synthetic year-10 copy, runs
the real engine for latency checks and writes `scale10/<world>/scale10.json`.

## Scope and caveats

- This is a deterministic simulation, not a real host/cron integration test:
  `RTC_TEST=1` and `--now` freeze clock; `fsync` is skipped by default unless
  `--keep-fsync` is passed.
- The historical run in #269 was split: years 1–5 were real engine day-by-day runs
  (5,901 person-days across four worlds, stopped early); year 10 was a synthetic
  volume/latency expansion. Do not use the synthetic benchmark to claim year 6–10
  behavioral results.
- Fallback daily-template names are synthetic (`meds`, `walk`, ...); when the source
  workspace has `state/tasks.db`, the template list is read from the copy.
- The harness does not fix engine defects; the baseline run surfaced #241–#249.