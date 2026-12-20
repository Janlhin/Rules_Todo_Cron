#!/usr/bin/env python3
"""Hermes pre_llm_call hook template: inject the authoritative RTC time block.

Copy this file to a host path (for example ``%LOCALAPPDATA%\\hermes\\hooks\\rtc_pre_llm_call.py``)
and replace the two placeholders below, or set them at run time via
``RTC_HOOK_WORKSPACE`` / ``RTC_HOOK_SCRIPTS_DIR``.

Wire contract (docs/host-hermes-hooks.md, #183):
- Success: print exactly one JSON object ``{"context": "<rtc status --context>"}``.
- Failure or empty output: print NOTHING and exit 0 (fail open, never block).
- Never emit ``{"action": "block", ...}``.

Windows note: Hermes runs hooks with the triggering process cwd, which is not
the RTC workspace. Pass the workspace explicitly to rtc.py and set cwd there.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

SCRIPTS_DIR = Path(os.environ.get("RTC_HOOK_SCRIPTS_DIR") or r"{{CODE_DIR}}")
RTC_WORKSPACE = Path(os.environ.get("RTC_HOOK_WORKSPACE") or r"{{WORKSPACE_DIR}}")
RTC_SCRIPT = SCRIPTS_DIR / "rtc.py"
TIMEOUT_SEC = 25


def main() -> int:
    try:
        # Consume the hook payload so Hermes never sees a broken stdin pipe.
        sys.stdin.buffer.read()
    except Exception:
        pass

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