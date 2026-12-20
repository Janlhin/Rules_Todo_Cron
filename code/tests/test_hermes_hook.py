#!/usr/bin/env python3
"""issue #94：Hermes pre-LLM-call 钩子的投递失败旁路回归。

`hermes_delivery_notes` 读 `$HERMES_HOME/cron/jobs.json` 里 `name=rtc-due` 任务的
`last_delivery_error` / `last_error`；有摘要就追加一行紧凑失败提示。文件缺失、
坏 JSON、任务缺失都静默返回空列表——fail-open，不阻塞会话，不改变 wire shape。

运行：
    python -m unittest discover -s code/tests -p "test_hermes_hook.py" -v
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

_HOOK_PATH = REPO / "platform" / "hermes-pre-llm-call.py"
_spec = importlib.util.spec_from_file_location("hermes_pre_llm_call", _HOOK_PATH)
assert _spec is not None and _spec.loader is not None
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)


def _write_jobs(home: Path, payload: object) -> None:
    cron = home / "cron"
    cron.mkdir(parents=True, exist_ok=True)
    (cron / "jobs.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


class TestHermesDeliveryNotes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rtc-hermes-")
        self.home = Path(self.tmp)

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_delivery_failure_and_last_error_both_summarized(self):
        _write_jobs(
            self.home,
            {
                "jobs": [
                    {
                        "name": "rtc-due",
                        "last_run_at": "2026-12-19T21:05:00+08:00",
                        "last_run_silent": True,
                        "last_delivery_error": "iLink ret=-2 session not ready",
                        "last_error": "cron job timed out",
                    }
                ]
            },
        )
        notes = hook.hermes_delivery_notes(self.home)
        self.assertEqual(len(notes), 2)
        self.assertIn("最近投递失败", notes[0])
        self.assertIn("iLink ret=-2 session not ready", notes[0])
        self.assertIn("last_run_at=2026-12-19T21:05:00+08:00", notes[0])
        self.assertIn("最近运行错误", notes[1])
        self.assertIn("cron job timed out", notes[1])

    def test_no_rtc_due_job_returns_empty(self):
        _write_jobs(self.home, {"jobs": [{"name": "rtc-plan", "last_error": "x"}]})
        self.assertEqual(hook.hermes_delivery_notes(self.home), [])

    def test_bad_json_returns_empty(self):
        cron = self.home / "cron"
        cron.mkdir(parents=True, exist_ok=True)
        (cron / "jobs.json").write_text("{ not json", encoding="utf-8")
        self.assertEqual(hook.hermes_delivery_notes(self.home), [])

    def test_missing_file_returns_empty(self):
        self.assertEqual(hook.hermes_delivery_notes(self.home), [])

    def test_non_object_payload_returns_empty(self):
        _write_jobs(self.home, ["rtc-due"])
        self.assertEqual(hook.hermes_delivery_notes(self.home), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
