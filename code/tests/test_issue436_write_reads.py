#!/usr/bin/env python3
"""#436 P2 回归：事件写路径不再为取长度重复全量加载账本。

计数断言针对：``read_jsc_store`` / ``load_catalog`` / ``jsc_store_exists``，
并验证单次 ``create`` 的全量加载次数与历史事件数 N 无关。
零外部依赖，临时工作区。运行：

    python -m unittest code.tests.test_issue436_write_reads -v
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_core as core  # noqa: E402
import rtc_db as state_db  # noqa: E402
import rtc_events as events  # noqa: E402
import rtc_ics_sync as sync  # noqa: E402
import rtc_jscalendar_store as store  # noqa: E402
import rtc_migrate as calindex  # noqa: E402

NOW = "2026-11-30T06:00:00+08:00"
START = "2026-12-01T15:00:00+08:00"
END = "2026-12-01T15:30:00+08:00"


def _make_migrated_workspace(n: int) -> Path:
    """造一个已迁移工作区，账本里有 n 条历史事件。"""
    ws = Path(tempfile.mkdtemp(prefix="rtc-issue436-"))
    (ws / "rules").mkdir()
    (ws / "state").mkdir()
    routine = {
        "version": 1,
        "timezone": "Asia/Shanghai",
        "tzOffset": "+08:00",
        "dateTypes": {"workday": [1, 2, 3, 4, 5], "weekend": [0, 6], "holidayOverrides": []},
        "alarmWindows": [],
        "rollcalls": [],
        "phases": [],
    }
    (ws / "rules" / "routines.json").write_text(json.dumps(routine, ensure_ascii=False), encoding="utf-8")
    envelope = events.empty_envelope()
    base = datetime.fromisoformat("2026-01-01T09:00:00+08:00")
    for i in range(n):
        start = base + timedelta(hours=i % 24, days=i // 24)
        events.upsert_event(
            envelope,
            {
                "uid": f"{i:08x}-1111-4aaa-8aaa-{i:012x}@rtc-kit",
                "title": f"历史事件 {i:05d}",
                "summary": f"历史事件 {i:05d}",
                "kind": "once",
                "start": start.isoformat(),
                "end": (start + timedelta(minutes=30)).isoformat(),
                "rrule": None,
                "owner": "self",
                "deadline": None,
                "status": "scheduled",
                "reminderPolicy": {"preRemind": None, "ddlLadder": None, "snooze": None},
                "aliases": [f"bench-alias-{i:05d}"],
                "categories": [],
                "tzid": "Asia/Shanghai",
                "dtstamp": "20261130T060000Z",
            },
        )
    events.save_events(ws, envelope)
    report = calindex.jsc_apply_migration(ws, dry_run=False)
    assert report["jscEvents"] == n
    assert store.is_migrated(ws)
    return ws


class EventWriteReadCountCase(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = _make_migrated_workspace(12)
        self.old_ws = core.WORKSPACE

    def tearDown(self) -> None:
        core.WORKSPACE = self.old_ws
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_sync_envelope_to_ics_does_not_load_catalog_for_length(self) -> None:
        envelope = events.load_events(self.ws)
        with (
            mock.patch.object(store, "load_catalog", wraps=store.load_catalog) as catalog,
            mock.patch.object(state_db, "read_jsc_store", wraps=state_db.read_jsc_store) as read,
        ):
            count = sync.sync_envelope_to_ics(self.ws, envelope)
        self.assertEqual(count, 12)
        self.assertEqual(catalog.call_count, 0, "sync_envelope_to_ics 不应为取长度加载目录")
        self.assertEqual(read.call_count, 1, "仅 rebuild 的 _source_events 读一次账本")
        self.assertEqual(len(calindex.all_events(self.ws)), 12)

    def test_rebuild_source_events_does_not_repeat_is_migrated(self) -> None:
        with (
            mock.patch.object(state_db, "jsc_store_exists", wraps=state_db.jsc_store_exists) as exists,
            mock.patch.object(store, "load_catalog", wraps=store.load_catalog) as catalog,
            mock.patch.object(state_db, "read_jsc_store", wraps=state_db.read_jsc_store) as read,
        ):
            count = calindex.rebuild(self.ws)
        self.assertEqual(count, 12)
        self.assertEqual(exists.call_count, 1)
        self.assertEqual(catalog.call_count, 0)
        self.assertEqual(read.call_count, 1)

    def test_event_create_full_load_count_constant_in_n(self) -> None:
        counts: dict[int, tuple[int, int]] = {}
        for n in (10, 120):
            ws = _make_migrated_workspace(n)
            try:
                with (
                    mock.patch.dict(os.environ, {"RTC_TEST": "1"}),
                    mock.patch.object(state_db, "read_jsc_store", wraps=state_db.read_jsc_store) as read,
                    mock.patch.object(store, "load_catalog", wraps=store.load_catalog) as catalog,
                ):
                    rc = core.main(
                        [
                            "--workspace",
                            str(ws),
                            "create",
                            "--title",
                            "新增事件",
                            "--start",
                            START,
                            "--end",
                            END,
                            "--now",
                            NOW,
                        ]
                    )
                self.assertEqual(rc, 0)
                self.assertLessEqual(read.call_count, 3, f"N={n} read_jsc_store 超限")
                self.assertLessEqual(catalog.call_count, 1, f"N={n} load_catalog 超限")
                counts[n] = (read.call_count, catalog.call_count)
                self.assertEqual(len(events.all_events(events.load_events(ws))), n + 1)
                self.assertEqual(len(calindex.all_events(ws)), n + 1)
            finally:
                core.WORKSPACE = self.old_ws
                shutil.rmtree(ws, ignore_errors=True)
        self.assertEqual(counts[10], counts[120], "全量加载次数不得随 N 增长")


if __name__ == "__main__":
    unittest.main()
