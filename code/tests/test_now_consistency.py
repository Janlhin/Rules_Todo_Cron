#!/usr/bin/env python3
"""issue #178：`rtc now` 与 `status --context` 必须共用单一取时核。

四种故障（作息缺失 / 作息损坏 / 账本缺失 / 账本损坏）下，两个入口拿到的
时刻、时区标注与降级告警必须逐字一致；合法 --now 不变，非法 --now 都退 3。

运行：
    python code/tests/test_now_consistency.py
"""

from __future__ import annotations

import inspect
import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_brief as brief  # noqa: E402
from test_rtc import ENV, RtcCase, base_routine, db_ledger_file  # noqa: E402

RTC = REPO / "code" / "rtc.py"
INSTANT = "2026-12-05T09:00:00+08:00"


class NowConsistencyCase(RtcCase):
    """两入口一致性：取时核相同，展示层各自排版。"""

    def _cli(self, *args: str, now: str | None = None):
        cmd = [sys.executable, str(RTC), "--workspace", str(self.ws), *args]
        if now is not None:
            cmd += ["--now", now]
        import subprocess

        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=ENV)
        return p.returncode, p.stdout, p.stderr

    def _compare_entries(self) -> None:
        rc_now, out_now, err_now = self._cli("now", "--json", now=INSTANT)
        self.assertEqual(rc_now, 0, err_now)
        data = json.loads(out_now)

        rc_ctx, out_ctx, err_ctx = self._cli("status", "--context", now=INSTANT)
        self.assertEqual(rc_ctx, 0, err_ctx)
        head = out_ctx.splitlines()[0]

        self.assertIn(data["now"], head, "两入口的时刻必须逐字一致")
        badge = data["timezone"]["badge"]
        self.assertIn(badge, head, "两入口的时区标注必须逐字一致")
        for warning in data["warnings"]:
            self.assertIn(warning, out_ctx, f"降级告警没进注入块：{warning}")

    def test_missing_routine_consistent(self):
        (self.ws / "rules" / "routines.json").unlink(missing_ok=True)
        self._compare_entries()

    def test_corrupt_routine_consistent(self):
        (self.ws / "rules" / "routines.json").write_text("{ broken", encoding="utf-8")
        self._compare_entries()

    def test_fallback_warning_does_not_claim_zone_unaffected(self):
        """P1: a New York routine that cannot be read is answered in the default zone, and the
        warning must say so instead of claiming the time and zone are unaffected."""
        routine = base_routine(timezone="America/New_York")
        self.write_routine(routine)
        (self.ws / "rules" / "routines.json").write_text("{ broken", encoding="utf-8")
        # Naive --now takes the zone the core resolved; an aware one would keep its own offset.
        rc, out, err = self._cli("now", "--json", now="2026-12-08T11:30:00")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["timezone"]["utcOffset"], "+08:00", "fallback answers in the default zone")
        (warning,) = data["warnings"]
        self.assertIn("Asia/Shanghai", warning)
        self.assertNotIn("不受影响", warning, "the zone did change, so it must not be called unaffected")
        self.assertIn("如果作息设置了其他时区，此处的日期和时间可能与之不同", warning)

    def test_missing_ledger_consistent(self):
        self.write_routine(base_routine())
        self._compare_entries()

    def test_corrupt_ledger_consistent(self):
        self.write_routine(base_routine())
        db_ledger_file(self.ws).write_text("{ broken", encoding="utf-8")
        self._compare_entries()

    def test_legal_path_consistency(self):
        self.write_routine(base_routine())
        self._cli("plan", now="2026-12-05T06:00:00+08:00")
        self._compare_entries()

    def test_invalid_now_rejected_by_both(self):
        self.write_routine(base_routine())
        for args in (("now", "--json"), ("status", "--context")):
            rc, out, err = self._cli(*args, now="not-a-time")
            self.assertEqual(rc, 3, f"{args} 非法 --now 应退 3：{err}")
            self.assertEqual(out, "", f"{args} 校验失败时不该输出时间")
            self.assertTrue(err.strip())

    def test_now_context_has_own_clock_or_offset(self):
        source = inspect.getsource(brief.now_context)
        self.assertNotIn("datetime.now(", source, "now_context 不许自己取时钟")
        self.assertNotIn("DEFAULT_OFFSET", source, "now_context 不许自己兜偏移")


if __name__ == "__main__":
    unittest.main(verbosity=2)
