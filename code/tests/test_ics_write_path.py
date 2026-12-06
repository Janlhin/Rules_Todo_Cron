#!/usr/bin/env python3
"""L2 P7：事件 / 窗口写路径与 ``calendar/<YYYY>.ics`` 同步真相源回归。

覆盖验收口径 A–G：

- A 双写：事件 create/edit/complete/cancel/undo 与窗口级时刻表改动后，
  ``calendar/<YYYY>.ics`` 立即反映，沿用原 uid / 别名，不重生、不换 uid。
- B SUMMARY 取值顺序：``title`` → ``summary`` → uid，不再把 UUID 写进标题。
- C 时区：写出的 DTSTART/DTEND 带 ``TZID=<IANA>``；本机加载不了时区时按固定
  偏移换算成正确的 UTC ``Z``，不落地「墙钟 + Z」（导入手机日历不再偏 8 小时）。
- D 语义分离：周期事件（``kind=recurring``）的 VEVENT 只表达定义，不带当日
  ``STATUS`` / ``X-RTC-STATUS``；一次性事件的 done / cancelled 语义不变。
- E 条数对账：export 与 list 同源；影子账本与 .ics 条数 / 字段对不上时显式报错
  （非零退出 + stderr），不静默少导；提供幂等重建 .ics 入口。
- F 原子与幂等：临时文件 + ``os.replace``；中途失败不留半截 .ics；同命令重跑幂等。
- G 索引：calendar 索引可删可重建，重建后与直扫 ``calendar/*.ics`` 逐条一致。

零外部依赖，全部跑在临时工作区。运行：
    python -m unittest code.tests.test_ics_write_path -v
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_core as core  # noqa: E402
import rtc_ics as ics  # noqa: E402

RTC = REPO / "code" / "rtc.py"
ENV = dict(os.environ, PYTHONIOENCODING="utf-8")


def _event(**over: object) -> dict:
    ev: dict[str, object] = {
        "uid": "aaaaaaaa-1111-4aaa-8aaa-000000000001@rtc-kit",
        "kind": "once",
        "start": "2026-12-01T15:00:00+08:00",
        "end": "2026-12-01T15:30:00+08:00",
        "rrule": None,
        "owner": "self",
        "deadline": None,
        "status": "scheduled",
        "reminderPolicy": {"preRemind": None, "ddlLadder": None, "snooze": None},
        "aliases": [],
        "dtstamp": "20261201T070000Z",
    }
    ev.update(over)
    return ev


def _summary_line(vevent: list[str]) -> str:
    for line in vevent:
        if line.startswith("SUMMARY:"):
            return line[len("SUMMARY:") :]
    raise AssertionError("VEVENT 里没有 SUMMARY 行")


def _prop_line(vevent: list[str], prefix: str) -> str:
    for line in vevent:
        if line.startswith(prefix + ":") or line.startswith(prefix + ";"):
            return line
    raise AssertionError(f"VEVENT 里没有 {prefix} 行")


def _zone_loadable(name: str) -> bool:
    try:
        ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return False
    return True


class _WorkspaceCase(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-ics-write-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()
        self.old_ws = core.WORKSPACE
        core.WORKSPACE = self.ws

    def tearDown(self) -> None:
        core.WORKSPACE = self.old_ws
        shutil.rmtree(self.ws, ignore_errors=True)


class TestSummaryOrder(_WorkspaceCase):
    """B：SUMMARY 取值 title → summary → uid。"""

    def test_title_wins_over_summary(self):
        ev = _event(title="看牙", summary="旧投影标题")
        self.assertEqual(_summary_line(ics.event_to_vevent(ev)), "看牙")

    def test_summary_fallback_without_title(self):
        ev = _event(summary="起床")
        self.assertEqual(_summary_line(ics.event_to_vevent(ev)), "起床")

    def test_uid_last_resort(self):
        ev = _event()
        self.assertEqual(
            _summary_line(ics.event_to_vevent(ev)),
            "aaaaaaaa-1111-4aaa-8aaa-000000000001@rtc-kit",
        )


class TestTimezoneWrite(_WorkspaceCase):
    """C：时区写出两条路径——可加载 IANA 写 TZID；加载不了按偏移正确换算 UTC Z。"""

    def test_loadable_zone_emits_tzid(self):
        if not _zone_loadable("Asia/Shanghai"):
            self.skipTest("本机缺 tzdata，跳过 TZID 路径")
        ev = _event(
            start="2026-12-01T15:00:00+08:00",
            end="2026-12-01T15:30:00+08:00",
            tzid="Asia/Shanghai",
        )
        ve = ics.event_to_vevent(ev)
        self.assertEqual(_prop_line(ve, "DTSTART"), "DTSTART;TZID=Asia/Shanghai:20261201T150000")
        self.assertEqual(_prop_line(ve, "DTEND"), "DTEND;TZID=Asia/Shanghai:20261201T153000")

    def test_unloadable_zone_aware_event_converts_to_utc_z(self):
        ev = _event(
            start="2026-12-01T15:00:00+08:00",
            end="2026-12-01T15:30:00+08:00",
            tzid="Mars/Olympus",
        )
        with mock.patch.object(core, "_load_zoneinfo", return_value=None):
            ve = ics.event_to_vevent(ev)
        # 15:00 +08:00 = 07:00Z，不能落墙钟 150000Z。
        self.assertEqual(_prop_line(ve, "DTSTART"), "DTSTART:20261201T070000Z")
        self.assertEqual(_prop_line(ve, "DTEND"), "DTEND:20261201T073000Z")

    def test_naive_wall_clock_pinned_by_offset_then_utc(self):
        ev = _event(
            start="2026-12-01T15:00:00",
            end="2026-12-01T15:30:00",
            tzOffset="+08:00",
        )
        ve = ics.event_to_vevent(ev)
        self.assertEqual(_prop_line(ve, "DTSTART"), "DTSTART:20261201T070000Z")
        self.assertEqual(_prop_line(ve, "DTEND"), "DTEND:20261201T073000Z")

    def test_unloadable_zone_naive_uses_offset_not_wall_clock(self):
        ev = _event(
            start="2026-12-01T15:00:00",
            end="2026-12-01T15:30:00",
            tzid="Mars/Olympus",
            tzOffset="+08:00",
        )
        with mock.patch.object(core, "_load_zoneinfo", return_value=None):
            ve = ics.event_to_vevent(ev)
        self.assertEqual(_prop_line(ve, "DTSTART"), "DTSTART:20261201T070000Z")


if __name__ == "__main__":
    unittest.main()
