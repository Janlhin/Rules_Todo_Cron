#!/usr/bin/env python3
"""统一只追加日志契约的回归测试（issue #203）。

覆盖：新 v1 记录过 schema；schema ↔ 代码 ↔ 文档一致；旧格式兼容读取；坏行 / 半行
容错；只追加；verify 缺陷检测；时间戳形状与往返；UTF-8 无 BOM；`logs verify` CLI。

运行：
    python -m unittest discover -s code/tests -v
    python code/tests/test_log_contract.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_audit as audit  # noqa: E402
import rtc_core as core  # noqa: E402
import rtc_logcontract as contract  # noqa: E402
import rtc_timeread as timeread  # noqa: E402

RTC = REPO / "code" / "rtc.py"
SCHEMA_PATH = REPO / "contract" / "log.schema.json"
DOC_PATH = REPO / "docs" / "contracts" / "logging-contract.md"
ENV = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")

try:
    import jsonschema  # noqa: F401

    HAVE_JSONSCHEMA = True
except ImportError:
    HAVE_JSONSCHEMA = False

TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 21, 8, 0, 0, tzinfo=TZ)


def _load_schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


@unittest.skipUnless(HAVE_JSONSCHEMA, "本解释器没有 jsonschema")
def _validate(record: dict) -> None:
    validator = jsonschema.Draft202012Validator(
        _load_schema(), format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
    )
    validator.validate(record)


class TestEnvelopeShape(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        core.set_workspace(Path(self.tmp))

    def test_audit_record_validates_against_schema(self):
        audit.record(
            "ack",
            "wake",
            actor=audit.ACTOR_USER,
            source="ack",
            old={"state": "ringing"},
            new={"state": "acked"},
            reason="用户确认",
            ts=NOW,
        )
        raw = audit.audit_path().read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(raw), 1)
        record = json.loads(raw[0])
        _validate(record)
        self.assertEqual(record["component"], "audit")
        self.assertEqual(record["body"], "ack")
        self.assertEqual(record["attributes"]["target"], "wake")
        self.assertEqual(record["schemaVersion"], 1)

    def test_time_read_record_validates_against_schema(self):
        record = timeread.record(
            at=NOW,
            source="context_inferred",
            value=datetime(2026, 12, 7, 7, 35, tzinfo=TZ),
            stale_ms=45_180_000,
            caller="evening-report",
        )
        _validate(record)
        self.assertEqual(record["severityText"], "WARN")
        self.assertEqual(record["severityNumber"], 13)
        self.assertEqual(record["attributes"]["source"], "context_inferred")

    def test_delivery_record_validates_against_schema(self):
        core.record_delivery("brief-follow", "weixin", "fail", "iLink not ready", NOW)
        raw = core.delivery_log().read_text(encoding="utf-8").splitlines()
        record = json.loads(raw[0])
        _validate(record)
        self.assertEqual(record["severityText"], "ERROR")
        self.assertEqual(record["severityNumber"], 17)
        self.assertEqual(record["body"], "delivery.fail")

    def test_example_instances_validate(self):
        for example in sorted((REPO / "contract" / "examples").glob("log.*.example.json")):
            with self.subTest(example=example.name):
                _validate(json.loads(example.read_text(encoding="utf-8")))

    def test_schema_code_doc_field_consistency(self):
        schema = _load_schema()
        record = contract.build_record(
            component=contract.COMPONENT_AUDIT,
            body="ack",
            attributes={"target": "wake"},
            at=NOW,
        )
        required = set(schema["required"])
        self.assertTrue(required.issubset(record.keys()))
        self.assertTrue(set(record.keys()).issubset(schema["properties"].keys()))
        self.assertEqual(
            required,
            {
                "schemaVersion",
                "id",
                "timestamp",
                "severityText",
                "severityNumber",
                "body",
                "component",
                "attributes",
            },
        )
        doc = DOC_PATH.read_text(encoding="utf-8")
        for field in schema["required"]:
            self.assertIn(field, doc, f"契约文档缺信封字段 {field}")


class TestTimestamp(unittest.TestCase):
    def test_rendered_timestamp_has_offset_and_annotation(self):
        stamp = contract.render_timestamp(NOW)
        pattern = (
            r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(Z|[+-]\d{2}:\d{2})"
            r"\[[^\[\]/\s]+(?:/[^\[\]\s]+)?\]$"
        )
        self.assertRegex(stamp, pattern)
        parsed = contract.parse_timestamp(stamp)
        self.assertEqual(parsed.astimezone(TZ), NOW.astimezone(TZ))

    def test_offset_only_timestamp_still_parses(self):
        fixed = datetime(2026, 12, 21, 8, 0, 0, tzinfo=UTC)
        stamp = contract.render_timestamp(fixed)
        self.assertTrue(contract.is_valid_timestamp(stamp))
        self.assertEqual(contract.parse_timestamp(stamp).utcoffset().total_seconds(), 0)

    def test_invalid_timestamp_rejected(self):
        bad_values = (
            None,
            "",
            "2026-13-99T99:99:99",
            "2026-12-21 08:00:00",
            "2026-12-21T08:00:00+08:00[Not/A Zone]",
        )
        for bad in bad_values:
            with self.subTest(bad=bad):
                self.assertFalse(contract.is_valid_timestamp(bad))

    def test_naive_timestamp_raises(self):
        with self.assertRaises(ValueError):
            contract.render_timestamp(datetime(2026, 12, 21, 8, 0, 0))


class TestLegacyCompat(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        core.set_workspace(Path(self.tmp))

    def test_legacy_audit_rows_read_back_with_legacy_keys(self):
        legacy = {
            "ts": NOW.isoformat(),
            "action": "ack",
            "target": "wake",
            "actor": "user",
            "source": "ack",
            "old": {"state": "ringing"},
            "new": {"state": "acked"},
            "reason": None,
        }
        audit.audit_path().parent.mkdir(parents=True, exist_ok=True)
        audit.audit_path().write_text(json.dumps(legacy) + "\n", encoding="utf-8")
        rows = audit.read_events()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["action"], "ack")
        self.assertEqual(row["target"], "wake")
        self.assertEqual(row["actor"], "user")
        self.assertEqual(row["old"], {"state": "ringing"})
        self.assertEqual(row["new"], {"state": "acked"})
        self.assertEqual(row["reason"], None)
        self.assertEqual(row["timestamp"], NOW.isoformat())
        self.assertEqual(row["component"], "audit")

    def test_legacy_time_read_rows_read_back(self):
        legacy = {
            "at": NOW.isoformat(),
            "source": "rtc_now",
            "value": NOW.isoformat(),
            "stale_ms": 0,
            "caller": "evening-report",
        }
        timeread.log_path().parent.mkdir(parents=True, exist_ok=True)
        timeread.log_path().write_text(json.dumps(legacy) + "\n", encoding="utf-8")
        rows = timeread._read_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "rtc_now")
        self.assertEqual(rows[0]["stale_ms"], 0)
        self.assertEqual(rows[0]["caller"], "evening-report")

    def test_legacy_delivery_rows_read_back(self):
        legacy = {
            "at": NOW.isoformat(),
            "window": "brief-follow",
            "target": "weixin",
            "result": "fail",
            "error": "x",
        }
        core.delivery_log().parent.mkdir(parents=True, exist_ok=True)
        core.delivery_log().write_text(json.dumps(legacy) + "\n", encoding="utf-8")
        rows = core.read_delivery()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["window"], "brief-follow")
        self.assertEqual(rows[0]["result"], "fail")
        self.assertEqual(rows[0]["error"], "x")


class TestAppendOnlyAndFaultTolerance(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        core.set_workspace(Path(self.tmp))

    def test_old_bytes_kept_after_new_record(self):
        audit.audit_path().parent.mkdir(parents=True, exist_ok=True)
        legacy_line = json.dumps(
            {"ts": NOW.isoformat(), "action": "cancel", "target": "old", "actor": "program", "source": "plan"}
        )
        audit.audit_path().write_text(legacy_line + "\n", encoding="utf-8")
        before = audit.audit_path().read_bytes()
        audit.record("ack", "wake", actor="user", source="ack", ts=NOW)
        after = audit.audit_path().read_bytes()
        self.assertTrue(after.startswith(before), "旧行字节被改写")

    def test_bad_and_half_lines_skipped_without_crash(self):
        audit.audit_path().parent.mkdir(parents=True, exist_ok=True)
        audit.audit_path().write_text(
            '\n{"ts": "2026-12-21T08:00:00+08:00", "action": "ack", '
            '"target": "wake", "actor": "user", "source": "ack"}\n'
            '{"ts": "2026-12-21T08:00:00+08:00", "action": "ack", "target": "wake",\n'
            "not json at all\n",
            encoding="utf-8",
        )
        rows = audit.read_events()
        self.assertEqual(len(rows), 1, "坏行 / 半行必须被跳过")
        report = contract.verify_stream(audit.audit_path(), contract.COMPONENT_AUDIT)
        codes = {d.code for d in report.defects}
        self.assertIn("half-line", codes)
        self.assertEqual(report.legacy, 1)

    def test_written_bytes_are_utf8_no_bom(self):
        audit.record("ack", "wake", actor="user", source="ack", ts=NOW)
        raw = audit.audit_path().read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "不得带 UTF-8 BOM")
        raw.decode("utf-8")


class TestVerifyDefects(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def _write(self, name, lines: list[str]) -> Path:
        path = self.tmp / name
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def _v1(self, *, ts: str, record_id: str, component: str) -> dict:
        return {
            "schemaVersion": 1,
            "id": record_id,
            "timestamp": ts,
            "severityText": "INFO",
            "severityNumber": 9,
            "body": "test",
            "component": component,
            "attributes": {},
        }

    def test_clean_stream_ok(self):
        path = self._write(
            "audit.jsonl", [json.dumps(self._v1(ts=NOW.isoformat(), record_id="a", component="audit"))]
        )
        report = contract.verify_stream(path, contract.COMPONENT_AUDIT)
        self.assertTrue(report.ok)
        self.assertEqual(report.records, 1)

    def test_duplicate_id_detected(self):
        first = self._v1(ts=NOW.isoformat(), record_id="dup", component="audit")
        second = self._v1(ts=NOW.isoformat(), record_id="dup", component="audit")
        path = self._write("audit.jsonl", [json.dumps(first), json.dumps(second)])
        report = contract.verify_stream(path, contract.COMPONENT_AUDIT)
        self.assertIn("duplicate-id", {d.code for d in report.defects})

    def test_out_of_order_detected(self):
        earlier = self._v1(ts="2026-12-21T07:00:00+08:00", record_id="b", component="audit")
        later = self._v1(ts="2026-12-21T08:00:00+08:00", record_id="a", component="audit")
        path = self._write("audit.jsonl", [json.dumps(later), json.dumps(earlier)])
        report = contract.verify_stream(path, contract.COMPONENT_AUDIT)
        self.assertIn("out-of-order", {d.code for d in report.defects})

    def test_bad_timestamp_detected(self):
        row = self._v1(ts="not-a-time", record_id="c", component="audit")
        path = self._write("audit.jsonl", [json.dumps(row)])
        report = contract.verify_stream(path, contract.COMPONENT_AUDIT)
        self.assertIn("timestamp", {d.code for d in report.defects})

    def test_missing_envelope_field_detected(self):
        row = self._v1(ts=NOW.isoformat(), record_id="d", component="audit")
        del row["body"]
        path = self._write("audit.jsonl", [json.dumps(row)])
        report = contract.verify_stream(path, contract.COMPONENT_AUDIT)
        self.assertIn("envelope", {d.code for d in report.defects})

    def test_bom_detected(self):
        path = self.tmp / "audit.jsonl"
        record = json.dumps(self._v1(ts=NOW.isoformat(), record_id="e", component="audit"))
        path.write_bytes(b"\xef\xbb\xbf" + record.encode("utf-8") + b"\n")
        report = contract.verify_stream(path, contract.COMPONENT_AUDIT)
        self.assertIn("bom", {d.code for d in report.defects})


class TestCliVerify(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_empty_streams_exit_zero(self):
        result = subprocess.run(
            [sys.executable, str(RTC), "--workspace", self.tmp, "logs", "verify"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=ENV,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("audit", result.stdout)

    def test_defective_stream_exit_one(self):
        audit_path = Path(self.tmp) / "state" / "audit.jsonl"
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        audit_path.write_text('{"ts": "bad", "action": "ack", "target": "wake"}\n', encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(RTC), "--workspace", self.tmp, "logs", "verify", "--stream", "audit"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=ENV,
        )
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("timestamp", result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
