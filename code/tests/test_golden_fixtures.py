#!/usr/bin/env python3
"""#220 (M1-1) 黄金样本一致性：单一共享 fixture 源 → 参考 Python 核逐字节比对。

契约（见 ``contract/golden/fixtures.jsonl`` 头部元数据）：

- ``render`` 用例：期望 canonical JSCalendar 对象 + 精确 RFC 9557 字符串，
  比对不做容忍、不做归一化；同一对象两次渲染必须逐字符相同。
- ``reject`` 用例：必须抛出带稳定拒绝码（``E_GAP`` / ``E_OVERLAP`` /
  ``E_OFFSET_ZONE_MISMATCH`` / ``E_OFFSET_SECONDS`` / ``E_UNKNOWN_ZONE``）的错误。
- tzdb 版本与记录头不一致时，**单独作为建议项报告**，不算样本失败。
- 全仓只允许这一份 fixture；任何第二份副本都会让单测失败。

运行：

    python code/tests/test_golden_fixtures.py
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_core  # noqa: E402
import rtc_jscalendar as jsc  # noqa: E402

FIXTURES = REPO / "contract" / "golden" / "fixtures.jsonl"

#: #220 要求覆盖的类别；每个类别至少命中一条样本。
REQUIRED_CATEGORIES = frozenset(
    {
        "spring-gap",
        "fall-overlap",
        "offset-zone-mismatch",
        "offset-seconds",
        "unknown-zone",
        "utc-form",
        "cross-year",
        "leap-day",
        "duration-p1d",
        "duration-pt24h",
        "render-stable",
    }
)


def _load_fixtures() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    meta: dict[str, Any] = {}
    cases: list[dict[str, Any]] = []
    for raw in FIXTURES.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        record = json.loads(raw)
        if record.get("_meta"):
            meta = record
        else:
            cases.append(record)
    return meta, cases


META, CASES = _load_fixtures()


class GoldenFixturesSourceTest(unittest.TestCase):
    """fixture 源自身的约束：单一份、元数据齐全、类别覆盖完整。"""

    def test_single_fixture_source(self) -> None:
        copies = [path for path in REPO.rglob("fixtures.jsonl") if path != FIXTURES]
        self.assertEqual(copies, [], f"存在第二份 fixture 副本：{copies}")

    def test_metadata_record_present(self) -> None:
        self.assertTrue(META, "缺少头部 JSON 元数据记录")
        self.assertIn("schemaVersion", META)
        self.assertIn("tzdb", META)
        self.assertIn("version", META["tzdb"])

    def test_required_categories_covered(self) -> None:
        covered = {case["category"] for case in CASES}
        missing = REQUIRED_CATEGORIES - covered
        self.assertFalse(missing, f"缺少 #220 要求的类别：{sorted(missing)}")

    def test_tzdb_version_reported_separately(self) -> None:
        # 建议项：版本不一致只打印出来，不作为样本失败（见 #220 评审评论）。
        recorded = META.get("tzdb", {}).get("version")
        runtime = rtc_core.tzdata_version()
        match = recorded == runtime
        print(
            f"[meta] fixture tzdb={recorded!r} runtime tzdb={runtime!r} "
            f"{'match' if match else 'ADVISORY MISMATCH'}"
        )
        self.assertIsNotNone(recorded, "元数据未记录 tzdb 版本")


class GoldenFixturesConformanceTest(unittest.TestCase):
    """逐条样本跑参考核：render 逐字节相等，reject 稳定拒绝码一致。"""

    def test_all_cases(self) -> None:
        failures: list[str] = []
        for case in CASES:
            with self.subTest(case=case["id"], category=case["category"]):
                try:
                    self._run_case(case)
                except AssertionError as exc:
                    failures.append(f"{case['id']}: {exc}")
        self.assertEqual(failures, [], "黄金样本未通过：\n" + "\n".join(failures))

    def _run_case(self, case: dict[str, Any]) -> None:
        expected = case["expected"]
        outcome = expected["outcome"]
        if outcome == "render":
            self._check_render(case, expected)
        elif outcome == "reject":
            self._check_reject(case, expected)
        else:
            self.fail(f"未知 outcome：{outcome!r}（case {case['id']}）")

    def _check_render(self, case: dict[str, Any], expected: dict[str, Any]) -> None:
        obj = case["input"]
        canonical = jsc.load_event(jsc.serialize_event(obj))
        self.assertEqual(canonical, expected["jscalendar"], f"{case['id']}: JSCalendar 对象不一致")
        rendered = jsc.format_rfc9557(canonical)
        self.assertEqual(rendered, expected["rfc9557"], f"{case['id']}: RFC 9557 字符串不一致")
        # 同一对象第二次渲染必须逐字符相同（不读时钟、不做隐式换算）。
        self.assertEqual(jsc.format_rfc9557(canonical), rendered, f"{case['id']}: 两次渲染不一致")

    def _check_reject(self, case: dict[str, Any], expected: dict[str, Any]) -> None:
        obj = case["input"]
        with self.assertRaises(jsc.JSCalendarError) as ctx:
            jsc.to_jscalendar(uid=obj["uid"], start=obj["start"], time_zone=obj["timeZone"])
        self.assertEqual(
            ctx.exception.code,
            expected["code"],
            f"{case['id']}: 拒绝码不一致（期望 {expected['code']}）",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
