#!/usr/bin/env python3
"""L2 P2：日历索引回归——可删可重建，查询结果与直扫 .ics 逐条一致。

零外部依赖，临时工作区。运行：
    python -m unittest code.tests.test_calindex -v
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
import rtc_db as state_db  # noqa: E402
import rtc_ics as ics  # noqa: E402
import rtc_migrate as calindex  # noqa: E402


def _ev(uid: str, start: str, end: str, **over: object) -> dict:
    ev: dict = {
        "uid": uid,
        "kind": "once",
        "start": start,
        "end": end,
        "rrule": None,
        "owner": "self",
        "deadline": None,
        "status": "scheduled",
        "reminderPolicy": {"preRemind": None, "ddlLadder": None, "snooze": None},
        "aliases": [uid.split("@")[0]],
        "summary": uid.split("@")[0],
        "categories": [],
        "tzid": None,
        "dtstamp": "20261118T000000Z",
    }
    ev.update(over)
    return ev


class CalindexCase(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-calindex-"))
        self.events = [
            _ev(
                "aaaaaaaa-1111-4aaa-8aaa-000000000001@rtc-kit",
                "2026-11-18T07:00:00+08:00",
                "2026-11-18T07:25:00+08:00",
            ),
            _ev(
                "aaaaaaaa-1111-4aaa-8aaa-000000000002@rtc-kit",
                "2027-03-01T09:00:00+08:00",
                "2027-03-01T09:30:00+08:00",
                kind="recurring",
                rrule="FREQ=WEEKLY;BYDAY=MO",
            ),
            _ev(
                "aaaaaaaa-1111-4aaa-8aaa-000000000003@rtc-kit",
                "2026-12-31T23:00:00+08:00",
                "2027-01-01T00:30:00+08:00",
            ),
        ]
        ics.write_events(self.ws, self.events)

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_rebuild_from_scratch_matches_source(self):
        # 索引文件不存在 → rebuild 从零扫描 .ics 灌入。
        self.assertFalse(calindex.index_path(self.ws).exists())
        count = calindex.rebuild(self.ws)
        self.assertEqual(count, len(self.events))

        source = {e["uid"]: e for e in ics.load_all_events(self.ws)}
        indexed = {e["uid"]: e for e in calindex.all_events(self.ws)}
        self.assertEqual(set(indexed), set(source))
        self.assertEqual(calindex.diff_with_source(self.ws), [])

    def test_delete_index_then_rebuild_reproduces_query(self):
        calindex.rebuild(self.ws)
        # 删掉整个索引库（含 WAL/SHM），模拟缓存丢失。
        for side in calindex.index_path(self.ws).parent.glob("calendar-index.db*"):
            side.unlink()
        self.assertFalse(calindex.index_path(self.ws).exists())

        calindex.rebuild(self.ws)
        source = ics.load_all_events(self.ws)
        indexed = calindex.all_events(self.ws)
        self.assertEqual(len(indexed), len(source))
        for s in source:
            i = calindex.get_event(self.ws, s["uid"])
            self.assertIsNotNone(i)
            for key in ("start", "end", "rrule", "owner", "status", "summary", "aliases"):
                self.assertEqual(i[key], s[key], s["uid"])

    def test_events_for_year_and_alias_lookup(self):
        calindex.rebuild(self.ws)
        y2026 = {e["uid"] for e in calindex.events_for_year(self.ws, 2026)}
        self.assertEqual(len(y2026), 2)
        alias = self.events[0]["aliases"][0]
        self.assertEqual(calindex.find_uid(self.ws, alias), self.events[0]["uid"])

    def test_stale_indexed_record_reported_with_source_wins(self):
        calindex.rebuild(self.ws)
        # 手改 .ics：删掉第一条事件（直接重写 2026 文件，只留第三条跨年事件）。
        ics.write_events(self.ws, [self.events[2]])
        # 不 rebuild → 索引陈旧：索引多出的两条被点名，以 .ics 为准。
        problems = calindex.diff_with_source(self.ws)
        stale = [p for p in problems if "陈旧记录" in p]
        self.assertEqual({p.split("：")[-1] for p in stale}, {self.events[0]["uid"], self.events[1]["uid"]})
        self.assertFalse(any("需 rebuild" in p for p in problems), problems)

    def test_missing_index_reads_empty(self):
        self.assertEqual(calindex.all_events(self.ws), [])
        self.assertIsNone(calindex.get_event(self.ws, "nope@rtc-kit"))

    def test_malformed_external_ics_raises_controlled_ics_error(self):
        """#375：坏日期不得抛裸 ValueError，且重建失败必须保留旧索引。"""
        calindex.rebuild(self.ws)
        before = calindex.all_events(self.ws)
        path = ics.ics_path(self.ws, 2026)
        body = path.read_text(encoding="utf-8")
        self.assertIn("DTSTART:20261117T230000Z", body)
        bad_body = body.replace("DTSTART:20261117T230000Z", "DTSTART:20261340T230000Z")
        path.write_text(bad_body, encoding="utf-8")
        with self.assertRaisesRegex(ics.IcsError, "2026.ics"):
            calindex.rebuild(self.ws)
        self.assertEqual(calindex.all_events(self.ws), before)

    def _assert_mirror_matches_unified(self):
        """兼容镜像与统一库逐表一致、且签名有效。"""
        mirror = self.ws / state_db.CALINDEX_REL
        con = state_db.connect(self.ws)
        assert con is not None
        try:
            self.assertFalse(state_db._mirror_changed(con, state_db.CALINDEX_REL, mirror))
            unified_events = [dict(r) for r in con.execute("SELECT * FROM calendar_events ORDER BY uid")]
            unified_aliases = [
                dict(r) for r in con.execute("SELECT * FROM calendar_aliases ORDER BY alias, uid")
            ]
        finally:
            con.close()
        mcon = sqlite3.connect(mirror)
        mcon.row_factory = sqlite3.Row
        try:
            self.assertEqual(
                [dict(r) for r in mcon.execute("SELECT * FROM events ORDER BY uid")],
                unified_events,
            )
            self.assertEqual(
                [dict(r) for r in mcon.execute("SELECT * FROM aliases ORDER BY alias, uid")],
                unified_aliases,
            )
        finally:
            mcon.close()

    def test_refresh_incremental_only_touches_changed_uid(self):
        """#430：按变更集刷新只改目标 uid，不整表 DELETE/INSERT，也不全量重建镜像。"""
        calindex.rebuild(self.ws)
        self._assert_mirror_matches_unified()
        changed = {**self.events[0], "summary": "改名", "aliases": ["新别名"]}
        updated = [changed, *self.events[1:]]
        seen_sql: list[str] = []
        real_prepare_write = state_db.prepare_write

        class TrackingConnection:
            def __init__(self, inner: sqlite3.Connection):
                self._inner = inner

            def execute(self, sql: str, *args: object, **kwargs: object):
                seen_sql.append(sql.strip())
                return self._inner.execute(sql, *args, **kwargs)

            def executemany(self, sql: str, *args: object, **kwargs: object):
                seen_sql.append(sql.strip())
                return self._inner.executemany(sql, *args, **kwargs)

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

        with (
            mock.patch.object(
                state_db, "prepare_write", side_effect=lambda ws: TrackingConnection(real_prepare_write(ws))
            ),
            mock.patch.object(
                state_db, "mirror_calendar_index", side_effect=AssertionError("不应全量重建镜像")
            ),
        ):
            self.assertEqual(
                calindex.refresh(self.ws, updated, changed_uids={str(changed["uid"])}),
                len(updated),
            )
        self.assertEqual(calindex.get_event(self.ws, changed["uid"])["summary"], "改名")
        self.assertEqual(calindex.find_uid(self.ws, "新别名"), changed["uid"])
        self.assertIsNone(calindex.find_uid(self.ws, self.events[0]["aliases"][0]))
        self.assertFalse(any("DELETE FROM calendar_events" in s and "WHERE" not in s for s in seen_sql))
        self.assertFalse(any("DELETE FROM calendar_aliases" in s and "WHERE" not in s for s in seen_sql))
        self._assert_mirror_matches_unified()

    def test_refresh_without_changed_uids_detects_updates_and_deletes(self):
        """未传变更集时按 raw_json 比对，同样只落真实差异。"""
        calindex.rebuild(self.ws)
        remaining = [{**self.events[2], "summary": "跨年改名"}]
        ics.write_events(self.ws, remaining)
        source = ics.load_all_events(self.ws)
        self.assertEqual(calindex.refresh(self.ws, source), 1)
        self.assertEqual(calindex.diff_with_source(self.ws), [])
        self.assertEqual([e["uid"] for e in calindex.all_events(self.ws)], [source[0]["uid"]])
        self._assert_mirror_matches_unified()

    def test_refresh_rebuilds_missing_mirror(self):
        """镜像被删或外部改动时退回全量同步镜像，签名与内容仍一致。"""
        calindex.rebuild(self.ws)
        for side in calindex.index_path(self.ws).parent.glob("calendar-index.db*"):
            side.unlink()
        changed = {**self.events[0], "summary": "改名"}
        updated = [changed, *self.events[1:]]
        self.assertEqual(calindex.refresh(self.ws, updated, changed_uids={str(changed["uid"])}), len(updated))
        self.assertEqual(calindex.diff_with_source(self.ws), [])
        self._assert_mirror_matches_unified()


class TestEventWriteIncrementalMirrors(unittest.TestCase):
    """#430：事件写命令只增量更新 JSC / 历史 / 日历镜像，不整表重写。"""

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-evwrite430-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state" / "legacy").mkdir(parents=True)
        (self.ws / "state" / "legacy" / "MANIFEST.json").write_text("{}", encoding="utf-8")
        (self.ws / "rules" / "routines.json").write_text(
            '{"version":1,"timezone":"Asia/Shanghai","tzOffset":"+08:00","alarmWindows":[]}',
            encoding="utf-8",
        )
        import rtc_core as core
        import rtc_event_cmd as event_cmd
        import rtc_events as events
        import rtc_jscalendar_store as store

        self.core = core
        self.event_cmd = event_cmd
        self.events = events
        self.store = store
        self.old_ws = core.WORKSPACE
        core.WORKSPACE = self.ws
        env = store.empty_envelope()
        for i in range(6):
            legacy = _ev(
                f"aaaaaaaa-1111-4aaa-8aaa-{i:012d}@rtc-kit",
                "2027-06-01T09:00:00+08:00",
                "2027-06-01T09:30:00+08:00",
            )
            store.upsert_event(env, store.legacy_to_jsc(legacy, time_zone="Asia/Shanghai"))
        store.save_store(self.ws, env)
        calindex.rebuild(self.ws)
        state_db.mirror_history(self.ws)

    def tearDown(self):
        self.core.WORKSPACE = self.old_ws
        shutil.rmtree(self.ws, ignore_errors=True)

    def _create(self) -> str:
        import argparse

        args = argparse.Namespace(
            title="新增",
            start="2027-06-02T10:00:00+08:00",
            end="2027-06-02T10:30:00+08:00",
            rrule=None,
            when=None,
            owner=None,
            deadline=None,
            now="2026-11-28T10:00:00+08:00",
            uid=None,
            pre_remind=None,
            ddl_ladder=None,
            snooze=None,
        )
        self.assertEqual(self.event_cmd.cmd_event_create(args), 0)
        return self.events.all_events(self.events.load_events(self.ws, strict=True))[-1]["uid"]

    def _assert_mirrors_sync(self) -> None:
        con = state_db.connect(self.ws)
        assert con is not None
        try:
            for rel, mirror in (
                (self.store.JSC_REL, self.store.store_path(self.ws)),
                (state_db.HISTORY_REL, self.ws / state_db.HISTORY_REL),
                (state_db.CALINDEX_REL, self.ws / state_db.CALINDEX_REL),
            ):
                self.assertFalse(state_db._mirror_changed(con, rel, mirror), rel.as_posix())
            raw = {
                r["uid"]: json.loads(r["raw_json"]) for r in con.execute("SELECT uid, raw_json FROM events")
            }
            self.assertEqual(len(raw), 7)
            mirror_raw = {
                str(ev["uid"]): ev
                for ev in json.loads(self.store.store_path(self.ws).read_text(encoding="utf-8"))["events"]
            }
            self.assertEqual(raw, mirror_raw)
            hist_unified = con.execute("SELECT * FROM history_events ORDER BY id").fetchall()
            mcon = sqlite3.connect(self.ws / state_db.HISTORY_REL)
            try:
                hist_mirror = mcon.execute("SELECT * FROM events ORDER BY id").fetchall()
            finally:
                mcon.close()
            self.assertEqual([tuple(r) for r in hist_unified], hist_mirror)
        finally:
            con.close()

    def test_create_updates_mirrors_incrementally(self):
        """单条 create 不触发 JSC / 历史 / 日历整表重写，镜像与统一库逐条一致。"""
        seen: list[str] = []
        real = state_db.prepare_write

        class Tracking:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, *a, **kw):
                seen.append(sql.strip())
                return self._inner.execute(sql, *a, **kw)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        with mock.patch.object(state_db, "prepare_write", side_effect=lambda ws: Tracking(real(ws))):
            uid = self._create()
        self.assertFalse(
            any(
                s in {"DELETE FROM events", "DELETE FROM history_events", "DELETE FROM calendar_events"}
                for s in seen
            )
        )
        self.assertEqual(
            self.event_cmd._validate_envelope(self.events.load_events(self.ws, strict=True)), None
        )
        self._assert_mirrors_sync()
        self.assertIsNotNone(self.store.get_event(self.store.load_store(self.ws, strict=True), uid))

    def test_create_rebuilds_mirror_when_missing(self):
        """兼容镜像被删后写命令退回全量同步，签名与内容恢复一致。"""
        for rel in (self.store.JSC_REL, state_db.HISTORY_REL, state_db.CALINDEX_REL):
            (self.ws / rel).unlink()
        self._create()
        self._assert_mirrors_sync()


if __name__ == "__main__":
    unittest.main()
