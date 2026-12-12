#!/usr/bin/env python3
"""#197：TypeScript 类型必须从 JSON Schema 生成，且不得漂移。

运行：
    python code/tests/test_schema_types.py
"""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import generate_types as gt  # noqa: E402


class SchemaTypeCase(unittest.TestCase):
    def test_generated_file_matches_schema(self):
        schema = gt.json.loads(gt.SCHEMA.read_text(encoding="utf-8"))
        expected = gt.render(schema)
        actual = gt.OUT.read_text(encoding="utf-8")
        self.assertEqual(actual, expected, "types/jscalendar.ts 与 schema 漂移，请重新生成")

    def test_types_mirror_schema_constraints(self):
        text = gt.OUT.read_text(encoding="utf-8")
        self.assertIn('"@type": "Event";', text)
        self.assertIn("uid: string;", text)
        self.assertIn("start: LocalOrUtc;", text)
        self.assertIn('status?: "confirmed" | "cancelled" | "tentative";', text)
        self.assertIn("recurrenceRules?: RecurrenceRule[];", text)
        self.assertIn("[key: string]: unknown;", text)
        self.assertNotIn("@type?:", text, "必填字段不得生成成可选")

    def test_check_mode_detects_drift(self):
        original = gt.OUT
        with tempfile.TemporaryDirectory(prefix="rtc-types-") as tmp:
            gt.OUT = Path(tmp) / "jscalendar.ts"
            gt.OUT.write_text("export type Broken = string;\n", encoding="utf-8")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = self._check()
            self.assertEqual(rc, 1)
            self.assertIn("漂移", buf.getvalue())
        gt.OUT = original

    @staticmethod
    def _check() -> int:
        argv = sys.argv
        try:
            sys.argv = ["generate_types.py", "--check"]
            return gt.main()
        finally:
            sys.argv = argv


if __name__ == "__main__":
    unittest.main(verbosity=2)
