#!/usr/bin/env python3
"""Hermes pre_llm_call hook template: inject the authoritative RTC status block.

Copy this file to a host path (for example ``%LOCALAPPDATA%\\hermes\\hooks\\rtc_pre_llm_call.py``)
and replace the two placeholders below, or set them at run time via
``RTC_HOOK_WORKSPACE`` / ``RTC_HOOK_SCRIPTS_DIR``.

The injected context comes from ``rtc.py status --context``: authoritative time,
today's reminder profile, outstanding windows, the next scheduled window, latest
delivery receipt, outage/recovery state, and the authority statement. This hook
only forwards that output; it does not judge RTC state itself.

Wire contract (docs/host-hermes-hooks.md, #183):
- Success: print exactly one JSON object ``{"context": "<rtc status --context>"}``.
- Failure or empty output: print NOTHING and exit 0 (fail open, never block).
- Never emit ``{"action": "block", ...}``.

Hermes-only delivery sidecar (fail open, read-only): the RTC ``delivery.log`` can
sit on an old receipt if the host never writes ``delivery-record``; that old
``ok`` must not be read as today's delivery success. This hook additionally reads
``$HERMES_HOME/cron/jobs.json`` (default ``%LOCALAPPDATA%/hermes``, overridden by
``HERMES_HOME``), looks up the ``name=rtc-due`` job, and appends one compact line
for its latest non-suppressed run in ``cron/executions.db`` (success/failure +
started_at) plus any non-empty ``last_delivery_error`` / ``last_error``. Missing
file, bad JSON/SQLite, or absent job are silently ignored: never block, never
change the wire shape.

Windows note: Hermes runs hooks with the triggering process cwd, which is not
the RTC workspace. Pass the workspace explicitly to rtc.py and set cwd there.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path

SCRIPTS_DIR = Path(os.environ.get("RTC_HOOK_SCRIPTS_DIR") or r"{{CODE_DIR}}")
RTC_WORKSPACE = Path(os.environ.get("RTC_HOOK_WORKSPACE") or r"{{WORKSPACE_DIR}}")
RTC_SCRIPT = SCRIPTS_DIR / "rtc.py"
TIMEOUT_SEC = 25


def _hermes_home() -> Path:
    raw = os.environ.get("HERMES_HOME")
    if raw:
        return Path(raw)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "hermes"
    return Path.home() / ".hermes"


def _clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def _latest_execution_outcome(home: Path, job_id: str) -> tuple[str, str] | None:
    """Return (started_at, delivery_outcome) for the latest non-suppressed run.

    Opens ``cron/executions.db`` with ``mode=ro&immutable=1`` so inspection never
    writes SQLite sidecars. Missing DB / missing table / any error yields None.
    """
    if not job_id:
        return None
    path = home / "cron" / "executions.db"
    if not path.exists():
        return None
    try:
        import sqlite3

        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro&immutable=1", uri=True)
        try:
            row = con.execute(
                "SELECT started_at, delivery_outcome FROM executions "
                "WHERE job_id = ? AND delivery_outcome IS NOT NULL "
                "AND delivery_outcome != 'suppressed' ORDER BY rowid DESC LIMIT 1",
                (job_id,),
            ).fetchone()
            if row and row[0] and row[1]:
                return str(row[0]), str(row[1])
        finally:
            con.close()
    except Exception:
        return None
    return None


def hermes_delivery_notes(home: Path) -> list[str]:
    """Return compact delivery/recent-failure lines for the rtc-due Hermes job.

    Reads ``cron/jobs.json`` and the read-only ``cron/executions.db`` under
    ``home``; any missing/invalid state yields no extra line. Never raises,
    never blocks the turn.
    """
    notes: list[str] = []
    try:
        path = home / "cron" / "jobs.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        jobs = data.get("jobs") if isinstance(data, dict) else None
        if not isinstance(jobs, list):
            return notes
        job = next(
            (j for j in jobs if isinstance(j, dict) and str(j.get("name") or "") == "rtc-due"),
            None,
        )
        if job is None:
            return notes
        job_id = str(job.get("id") or "").strip()
        latest = _latest_execution_outcome(home, job_id)
        if latest is not None:
            started_at, outcome = latest
            if outcome == "delivered":
                notes.append(f"[RTC 投递] Hermes rtc-due 最近投递：成功（{started_at}）")
            else:
                notes.append(f"[RTC 投递] Hermes rtc-due 最近投递：失败（{started_at}，outcome={outcome}）")
        last_run = str(job.get("last_run_at") or "").strip()
        run_tag = f"（last_run_at={last_run}）" if last_run else ""
        delivery_err = str(job.get("last_delivery_error") or "").strip()
        if delivery_err:
            notes.append(f"[RTC 投递] Hermes rtc-due 最近投递失败：{_clip(delivery_err, 60)}{run_tag}")
        last_error = str(job.get("last_error") or "").strip()
        if last_error:
            notes.append(f"[RTC 投递] Hermes rtc-due 最近运行错误：{_clip(last_error, 60)}{run_tag}")
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return notes


def main() -> int:
    # Consume the hook payload so Hermes never sees a broken stdin pipe.
    with contextlib.suppress(Exception):
        sys.stdin.buffer.read()

    try:
        if not RTC_SCRIPT.is_file():
            return 0
        env = os.environ.copy()
        env["RTC_WORKSPACE"] = str(RTC_WORKSPACE)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONPATH"] = str(SCRIPTS_DIR)
        proc = subprocess.run(
            [sys.executable, str(RTC_SCRIPT), "--workspace", str(RTC_WORKSPACE), "status", "--context"],
            cwd=str(RTC_WORKSPACE) if RTC_WORKSPACE.is_dir() else str(SCRIPTS_DIR),
            env=env,
            capture_output=True,
            timeout=TIMEOUT_SEC,
        )
        out = proc.stdout.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0 or not out:
            return 0
        notes = hermes_delivery_notes(_hermes_home())
        if notes:
            out = f"{out}\n" + "\n".join(notes)
        payload = json.dumps({"context": out}, ensure_ascii=False)
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.write(payload)
        sys.stdout.flush()
    except Exception:
        # Fail open: an unavailable clock must never block a conversation turn.
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
