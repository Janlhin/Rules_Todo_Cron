#!/usr/bin/env python3
"""issue #381 回归：JSONL 只按 ``\\n`` 分行，不把合法字符串里的行分隔符当换行。

``str.splitlines()`` 会把 JSON 字符串里合法的 U+2028 / U+2029 / U+0085 /
``\\x0b`` / ``\\x0c`` 当换行切开：一条记录被腰斩后 ``json.loads`` 失败，
读取端静默丢行，``verify_stream`` 报两条虚假 ``half-line`` 且行号错位。

运行：python -m unittest discover -s code/tests -p "test_logcontract_splitlines.py" -v
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
os.environ.setdefault("RTC_TEST", "1")

import rtc_audit as audit  # noqa: E402
import rtc_channel as channel  # noqa: E402
import rtc_core as core  # noqa: E402
import rtc_due_wake as due_wake  # noqa: E402
import rtc_logcontract as contract  # noqa: E402

RTC = REPO / "code" / "rtc.py"
ENV = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")

# JSON 字符串内合法，但 str.splitlines() 会误判为换行的字符。
SEPS = "前\u2028中\u2029后\u0085尾\x0b侧\x0c端"
AT = datetime(2026, 12, 21, 8, 0, 0, tzinfo=UTC)


def _envelope(body: str, *, at: datetime = AT) -> dict:
    return contract.build_record(
        component=contract.COMPONENT_AUDIT,
        body=body,
        attributes={"reason": SEPS},
        at=at,
    )


class TestSplitLines(unittest.TestCase):
    def test_only_breaks_on_lf(self):
        line = json.dumps({"reason": SEPS}, ensure_ascii=False)
        self.assertEqual(
            contract.split_lines(line + "\n" + '{"b": 2}\n'),
            [line, '{"b": 2}', ""],
        )
        self.assertEqual(json.loads(contract.split_lines(line + "\n")[0])["reason"], SEPS)

    def test_strips_crlf_only(self):
        self.assertEqual(contract.split_lines('{"a": 1}\r\n{"b": 2}\r'), ['{"a": 1}', '{"b": 2}'])

    def test_empty_input_and_blank_lines(self):
        self.assertEqual(contract.split_lines(""), [""])
        self.assertEqual(contract.split_lines("\n\n"), ["", "", ""])


class TestVerifyStreamWithSeparators(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-381-verify-"))
        (self.ws / "state" / "archive").mkdir(parents=True)
        self.old_ws = core.WORKSPACE
        core.set_workspace(self.ws)

    def tearDown(self):
        core.set_workspace(self.old_ws)
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_envelope_line_with_separators_is_not_half_line(self):
        rows = [
            _envelope("ack", at=AT),
            _envelope("ack", at=AT.replace(minute=1)),
        ]
        audit.audit_path().write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
            encoding="utf-8",
        )
        report = contract.verify_stream(audit.audit_path(), contract.COMPONENT_AUDIT)
        self.assertTrue(report.ok, [d.message for d in report.defects])
        self.assertEqual(report.records, 2)
        self.assertEqual(report.legacy, 0)

    def test_bad_line_after_separator_line_reports_correct_lineno(self):
        good = json.dumps(_envelope("ack"), ensure_ascii=False)
        audit.audit_path().write_text(good + "\n{broken\n", encoding="utf-8")
        report = contract.verify_stream(audit.audit_path(), contract.COMPONENT_AUDIT)
        self.assertEqual([d.code for d in report.defects], ["half-line"])
        self.assertEqual(report.defects[0].lineno, 2)

    def test_gzip_shard_with_separators_is_not_half_line(self):
        shard = self.ws / "state" / "archive" / "audit-20261220-000000.jsonl.gz"
        with gzip.open(shard, "wt", encoding="utf-8") as fh:
            fh.write(json.dumps(_envelope("ack", at=AT), ensure_ascii=False) + "\n")
        audit.audit_path().write_text(
            json.dumps(_envelope("ack", at=AT.replace(minute=1)), ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        report = contract.verify_stream(audit.audit_path(), contract.COMPONENT_AUDIT)
        self.assertTrue(report.ok, [d.message for d in report.defects])
        self.assertEqual(report.records, 2)

    def test_cli_logs_verify_accepts_record_with_separators(self):
        audit.record("ack", "wake", actor="user", source="ack", reason=SEPS, strict=True)
        result = subprocess.run(
            [sys.executable, str(RTC), "--workspace", str(self.ws), "logs", "verify", "--stream", "audit"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=ENV,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class TestAuditReadEvents(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-381-audit-"))
        (self.ws / "state" / "archive").mkdir(parents=True)
        self.old_ws = core.WORKSPACE
        core.set_workspace(self.ws)

    def tearDown(self):
        core.set_workspace(self.old_ws)
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_record_round_trip_and_gzip_replay_keep_separators(self):
        audit.record("ack", "wake", actor="user", source="ack", reason=SEPS, strict=True)
        shard = self.ws / "state" / "archive" / "audit-20261220-000000.jsonl.gz"
        with gzip.open(shard, "wt", encoding="utf-8") as fh:
            fh.write(json.dumps(_envelope("plan"), ensure_ascii=False) + "\n")
        events = audit.read_events()
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["body"], "plan")
        self.assertEqual(events[0]["attributes"]["reason"], SEPS)
        self.assertEqual(events[1]["reason"], SEPS)
        self.assertEqual(events[1]["attributes"]["reason"], SEPS)


class TestChannelAndDueWakeReaders(unittest.TestCase):
    def test_channel_receive_keeps_inbound_with_separators(self):
        with tempfile.TemporaryDirectory(prefix="rtc-381-channel-") as tmp:
            adapter = channel.DryRunAdapter(Path(tmp))
            adapter.record_inbound(SEPS, sender="alice")
            rows = adapter.receive()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["message"], SEPS)

    def test_due_wake_read_logs_keeps_record_with_separators(self):
        with tempfile.TemporaryDirectory(prefix="rtc-381-wake-") as tmp:
            ws = Path(tmp)
            (ws / "state").mkdir(parents=True)
            rec = {"event": "wake", "result": "ok", "note": SEPS}
            (ws / "state" / due_wake.LOG_NAME).write_text(
                json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            logs = due_wake._read_logs(ws)
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0]["note"], SEPS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
