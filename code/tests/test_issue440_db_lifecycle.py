#!/usr/bin/env python3
"""issue #440 回归：写连接异常路径必须关闭句柄，建表脚本只在首次/版本不匹配时执行。

运行：
    python -m unittest discover -s code/tests -p "test_issue440_db_lifecycle.py" -v
"""

from __future__ import annotations

import gc
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
import weakref
from pathlib import Path
from typing import Any
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_db as state_db  # noqa: E402


class _ConnectionTracker:
    """用 sqlite3.Connection 子类统计连接、close 与建表语句，并检查弱引用回收。"""

    def __init__(self) -> None:
        self.created: list[sqlite3.Connection] = []
        self.weak_refs: list[weakref.ReferenceType[sqlite3.Connection]] = []
        self.closed: list[int] = []
        self.schema_runs = 0
        self.fail_pragma: str | None = None
        self.fail_ddl: BaseException | None = None

    def connection_factory(self) -> type[sqlite3.Connection]:
        tracker = self

        class TrackedConnection(sqlite3.Connection):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                tracker.created.append(self)
                tracker.weak_refs.append(weakref.ref(self))

            def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
                if tracker.fail_pragma is not None and sql == tracker.fail_pragma:
                    raise sqlite3.OperationalError("injected PRAGMA failure")
                if sql == state_db._SCHEMA_STATEMENTS[0]:
                    tracker.schema_runs += 1
                if (
                    sql.startswith("CREATE TABLE") or sql.startswith("CREATE INDEX")
                ) and tracker.fail_ddl is not None:
                    raise tracker.fail_ddl
                return super().execute(sql, *args, **kwargs)

            def close(self) -> None:
                tracker.closed.append(id(self))
                super().close()

        return TrackedConnection

    def patch(self) -> Any:
        """把 rtc_db 看到的 sqlite3.connect 换成注入 factory 的包装。"""
        real_connect = sqlite3.connect

        def tracked_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            kwargs.setdefault("factory", self.connection_factory())
            return real_connect(*args, **kwargs)

        return mock.patch.object(state_db.sqlite3, "connect", side_effect=tracked_connect)

    def assert_all_closed_and_freed(self, test: unittest.TestCase) -> None:
        ids = [id(con) for con in self.created]
        test.assertEqual(self.closed, ids)
        refs = list(self.weak_refs)
        self.created.clear()
        self.weak_refs.clear()
        gc.collect()
        test.assertTrue(all(ref() is None for ref in refs), "存在未释放的 SQLite 连接句柄")


class DbWriteLifecycleCase(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-440-db-"))
        (self.ws / "state").mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_pragma_failure_closes_handle(self) -> None:
        tracker = _ConnectionTracker()
        tracker.fail_pragma = "PRAGMA foreign_keys=ON"
        with tracker.patch(), self.assertRaises(sqlite3.OperationalError):
            state_db.connect(self.ws, write=True)
        self.assertEqual(len(tracker.created), 1)
        tracker.assert_all_closed_and_freed(self)

    def test_ddl_failure_closes_handle(self) -> None:
        tracker = _ConnectionTracker()
        tracker.fail_ddl = sqlite3.OperationalError("database or disk is full")
        with tracker.patch(), self.assertRaises(sqlite3.OperationalError):
            state_db.connect(self.ws, write=True)
        self.assertEqual(len(tracker.created), 1)
        tracker.assert_all_closed_and_freed(self)

    def test_repeated_failures_do_not_leak_handles(self) -> None:
        tracker = _ConnectionTracker()
        tracker.fail_ddl = sqlite3.OperationalError("injected DDL failure")
        with tracker.patch():
            for _ in range(20):
                with self.assertRaises(sqlite3.OperationalError):
                    state_db.connect(self.ws, write=True)
        self.assertEqual(len(tracker.created), 20)
        tracker.assert_all_closed_and_freed(self)

    def test_ensure_schema_failure_closes_handle(self) -> None:
        tracker = _ConnectionTracker()
        with (
            tracker.patch(),
            mock.patch.object(
                state_db, "ensure_schema", side_effect=sqlite3.DatabaseError("malformed database")
            ),
            self.assertRaises(sqlite3.DatabaseError),
        ):
            state_db.connect(self.ws, write=True)
        self.assertEqual(len(tracker.created), 1)
        tracker.assert_all_closed_and_freed(self)

    def test_baseexception_from_ddl_still_closes_handle(self) -> None:
        tracker = _ConnectionTracker()
        tracker.fail_ddl = KeyboardInterrupt()
        with tracker.patch(), self.assertRaises(KeyboardInterrupt):
            state_db.connect(self.ws, write=True)
        self.assertEqual(len(tracker.created), 1)
        tracker.assert_all_closed_and_freed(self)

    def test_ensure_schema_runs_once_for_fresh_and_existing_db(self) -> None:
        tracker = _ConnectionTracker()
        with tracker.patch():
            first = state_db.connect(self.ws, write=True)
            assert first is not None
            first.close()
            second = state_db.connect(self.ws, write=True)
            assert second is not None
            self.assertEqual(state_db._get_meta(second, "schema_version"), str(state_db.SCHEMA_VERSION))
            second.close()
        self.assertEqual(tracker.schema_runs, 1)

    def test_legacy_db_without_schema_version_is_upgraded(self) -> None:
        tracker = _ConnectionTracker()
        with tracker.patch():
            con = state_db.connect(self.ws, write=True)
            assert con is not None
            con.execute("INSERT INTO meta(key, value) VALUES('initialized','1')")
            con.execute("INSERT INTO events(uid, raw_json) VALUES('u1','{}')")
            con.execute("DELETE FROM meta WHERE key='schema_version'")
            con.close()
            upgraded = state_db.connect(self.ws, write=True)
            assert upgraded is not None
            self.assertEqual(state_db._get_meta(upgraded, "schema_version"), str(state_db.SCHEMA_VERSION))
            self.assertTrue(state_db._is_initialized(upgraded))
            self.assertIsNotNone(upgraded.execute("SELECT 1 FROM events WHERE uid='u1'").fetchone())
            prepared = state_db.prepare_write(self.ws)
            try:
                self.assertEqual(prepared.execute("SELECT count(*) FROM events").fetchone()[0], 1)
            finally:
                prepared.close()
            upgraded.close()
        # 首次建库 1 次 + 旧库补版本 1 次；后续写连接 0 次。
        self.assertEqual(tracker.schema_runs, 2)

    def test_schema_version_mismatch_runs_schema(self) -> None:
        tracker = _ConnectionTracker()
        with tracker.patch():
            con = state_db.connect(self.ws, write=True)
            assert con is not None
            state_db._set_meta(con, "schema_version", "0")
            con.close()
            again = state_db.connect(self.ws, write=True)
            assert again is not None
            self.assertEqual(state_db._get_meta(again, "schema_version"), str(state_db.SCHEMA_VERSION))
            again.close()
        self.assertEqual(tracker.schema_runs, 2)

    def test_concurrent_write_connections_initialize_safely(self) -> None:
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                con = state_db.connect(self.ws, write=True)
                assert con is not None
                try:
                    row = con.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'"
                    ).fetchone()
                    self.assertIsNotNone(row)
                finally:
                    con.close()
            except BaseException as exc:  # pragma: no cover - 并发失败时报告
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(errors, [])
        con = state_db.connect(self.ws, write=True)
        assert con is not None
        try:
            self.assertEqual(state_db._get_meta(con, "schema_version"), str(state_db.SCHEMA_VERSION))
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
