#!/usr/bin/env python3
"""issue #381 回归：JSONL 读取只按 ``\\n`` 分行，不把 JSON 字符串里的 U+2028/U+2029/U+0085 当换行。

``str.splitlines()`` 会在这些字符上切行：一条合法记录被拆成两段，
读取端 ``json.loads`` 失败后静默丢行，``logs verify`` 还会报出两条虚假半行。

只跑本文件：python -m unittest discover -s code/tests -p "test_issue381_jsonl_split.py" -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
os.environ.setdefault("RTC_TEST", "1")

import rtc_audit as audit  # noqa: E402
import rtc_channel as channel  # noqa: E402
import rtc_core as core  # noqa: E402
import rtc_db as state_db  # noqa: E402
import rtc_due_wake as due_wake  # noqa: E402
import rtc_logcontract as contract  # noqa: E402

RTC = REPO / "code" / "rtc.py"
ENV = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")

# JSON 字符串里合法、但 str.splitlines() 会误当换行的三个字符。
SEPS_TEXT = "前\u2028中\u2029后\u0085尾"


class SplitLinesCase(unittest.TestCase):
    def test_split_lines_only_breaks_on_newline(self):
        line = json.dumps({"reason": SEPS_TEXT}, ensure_ascii=False)
        lines = contract.split_lines(line + "\n" + '{"b": 2}' + "\n")
        self.assertEqual(lines, [line, '{"b": 2}', ""])
        self.assertEqual(json.loads(lines[0])["reason"], SEPS_TEXT)

    def test_split_lines_strips_crlf(self):
        self.assertEqual(contract.split_lines('{"a": 1}\r\n'), ['{"a": 1}', ""])

    def test_split_lines_keeps_vertical_tab_and_form_feed_inline(self):
        # \x0b（VT）与 \x0c（FF）也是 str.splitlines() 的分行点，
        # split_lines 只认 \n：含这两个字符的记录必须保持一整行。
        line = '{"a": "前\x0b中\x0c后"}'
        self.assertEqual(contract.split_lines(line + "\n"), [line, ""])

    def test_split_lines_rejects_non_string_input(self):
        for bad in (b'{"a": 1}\n', 123, None):
            with self.assertRaises(TypeError):
                contract.split_lines(bad)


class AuditJsonlCase(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-381-"))
        (self.ws / "state").mkdir(parents=True)
        self.old_ws = core.WORKSPACE
        core.WORKSPACE = self.ws

    def tearDown(self):
        core.WORKSPACE = self.old_ws
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_record_round_trip_keeps_line_separators_in_strings(self):
        audit.record("ack", "wake", actor="user", source="ack", reason=SEPS_TEXT, strict=True)
        events = audit.read_events()
        self.assertEqual(len(events), 1, "含 U+2028/U+2029/U+0085 的记录不能被拆丢")
        self.assertEqual(events[0]["action"], "ack")
        self.assertEqual(events[0]["reason"], SEPS_TEXT)

    def test_verify_stream_does_not_report_false_half_line(self):
        audit.record("ack", "wake", actor="user", source="ack", reason=SEPS_TEXT, strict=True)
        report = contract.verify_stream(audit.audit_path(), contract.COMPONENT_AUDIT)
        self.assertTrue(report.ok, [d.message for d in report.defects])
        self.assertEqual(report.records, 1)

    def test_verify_stream_blank_lines_do_not_produce_entries(self):
        audit.record("ack", "wake", actor="user", source="ack", reason="ok", strict=True)
        path = audit.audit_path()
        with path.open("a", encoding="utf-8") as fh:
            fh.write("\n\n\n")
        report = contract.verify_stream(path, contract.COMPONENT_AUDIT)
        self.assertTrue(report.ok, [d.message for d in report.defects])
        self.assertEqual(report.records, 1, "连续空行不能算成空记录")

    def test_cli_logs_verify_accepts_record_with_line_separators(self):
        audit.record("ack", "wake", actor="user", source="ack", reason=SEPS_TEXT, strict=True)
        result = subprocess.run(
            [sys.executable, str(RTC), "--workspace", str(self.ws), "logs", "verify", "--stream", "audit"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=ENV,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class ChannelCase(unittest.TestCase):
    def test_receive_keeps_inbound_with_line_separators(self):
        with tempfile.TemporaryDirectory(prefix="rtc-381-ch-") as tmp:
            adapter = channel.DryRunAdapter(Path(tmp))
            adapter.record_inbound(SEPS_TEXT, sender="alice")
            rows = adapter.receive()
            self.assertEqual(len(rows), 1, "inbound 行不能被 splitlines() 切成两截丢掉")
            self.assertEqual(rows[0]["message"], SEPS_TEXT)


class DueWakeLogCase(unittest.TestCase):
    def test_read_logs_keeps_record_with_line_separators(self):
        with tempfile.TemporaryDirectory(prefix="rtc-381-wake-") as tmp:
            ws = Path(tmp)
            state = ws / "state"
            state.mkdir(parents=True)
            rec = {"event": "wake", "result": "ok", "note": SEPS_TEXT}
            (state / due_wake.LOG_NAME).write_text(
                json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            logs = due_wake._read_logs(ws)
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0]["note"], SEPS_TEXT)


class DbLegacyParserCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rtc-381-db-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parse_delivery_legacy(self):
        path = self.tmp / "delivery.log"
        path.write_text(
            json.dumps({"result": "ok", "detail": SEPS_TEXT}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        rows = state_db._parse_delivery_legacy(path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["detail"], SEPS_TEXT)

    def test_parse_audit_legacy(self):
        path = self.tmp / "audit.jsonl"
        path.write_text(
            json.dumps({"action": "ack", "target": "wake", "reason": SEPS_TEXT}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        rows = state_db._parse_audit_legacy(path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], SEPS_TEXT)

    def test_parse_timeread_legacy(self):
        path = self.tmp / "time-read.jsonl"
        path.write_text(
            json.dumps({"source": "ntp", "note": SEPS_TEXT}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        rows = state_db._parse_timeread_legacy(path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["note"], SEPS_TEXT)


if __name__ == "__main__":
    unittest.main(verbosity=2)
