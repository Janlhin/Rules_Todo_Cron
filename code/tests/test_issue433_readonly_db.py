#!/usr/bin/env python3
"""#433 回归：只读 SQLite 连接失败不得降级为空账本，写路径不得清空 ``events``。

覆盖：

- ``connect(write=False)`` 区分「库不存在」（返回 ``None``）与 ``sqlite3.Error``
  （抛 ``StateDbUnavailable``）；
- 只读连接失败时 ``read_jsc_store`` 抛明确异常，``load_store(strict=True)`` 拒绝写入；
- ``load_store(strict=True)`` 仅在库与镜像都没有账本数据时才从空信封起步；
- 故障注入：只读连接失败 + 已有 N 条事件 + 镜像缺失时，``event create`` 非 0
  退出，且 ``events`` 表条数与内容不变。

运行：
    set RTC_TEST=1 && python -m unittest code.tests.test_issue433_readonly_db -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_core as core  # noqa: E402
import rtc_db as state_db  # noqa: E402
import rtc_jscalendar_store as store  # noqa: E402
import rtc_migrate as migrate  # noqa: E402

UID_A = "550e8400-e29b-41d4-a716-446655440000@rtc-kit"
UID_B = "550e8400-e29b-41d4-a716-446655440001@rtc-kit"
CREATE_NOW = "2026-12-01T10:00:00+08:00"
START_ISO = "2026-12-05T10:00:00+08:00"
END_ISO = "2026-12-05T10:30:00+08:00"


def _routine() -> dict[str, object]:
    return {
        "version": 1,
        "timezone": "Asia/Shanghai",
        "tzOffset": "+08:00",
        "dateTypes": {"workday": [1, 2, 3, 4, 5], "weekend": [0, 6], "holidayOverrides": []},
        "alarmWindows": [],
        "rollcalls": [],
        "phases": [],
    }


def _legacy_event(uid: str, title: str, day: str) -> dict[str, object]:
    return {
        "uid": uid,
        "kind": "once",
        "start": f"{day}T10:00:00+08:00",
        "end": f"{day}T10:30:00+08:00",
        "rrule": None,
        "owner": "self",
        "deadline": None,
        "status": "scheduled",
        "reminderPolicy": {"preRemind": None, "ddlLadder": None, "snooze": None},
        "aliases": [],
        "summary": title,
        "createdAt": f"{day}T00:00:00+08:00",
        "updatedAt": f"{day}T00:00:00+08:00",
    }


def _event_rows(ws: Path) -> list[tuple[str, str, str | None]]:
    con = sqlite3.connect(ws / "state" / "rtc.db")
    try:
        rows = con.execute("SELECT uid, raw_json, updated_at FROM events ORDER BY uid").fetchall()
    finally:
        con.close()
    return [(str(r[0]), str(r[1]), r[2]) for r in rows]


def _flaky_connect(real_connect):
    """只读连接一律失败，写连接照常放行。"""

    def fake(workspace: Path, *, write: bool = False):
        if not write:
            raise state_db.StateDbUnavailable("只读打开 rtc.db 失败：database is locked")
        return real_connect(workspace=workspace, write=write)

    return fake


class ReadonlyFailureCase(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-433-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.ws, ignore_errors=True)

    def _seed_store(self, count: int = 1) -> None:
        env = store.empty_envelope()
        for i in range(count):
            uid = f"550e8400-e29b-41d4-a716-44665544000{i}@rtc-kit"
            store.upsert_event(
                env,
                store.legacy_to_jsc(
                    _legacy_event(uid, f"seed-{i}", f"2026-12-0{i + 1}"), time_zone="Asia/Shanghai"
                ),
            )
        store.save_store(self.ws, env)

    def test_missing_db_returns_none(self) -> None:
        self.assertIsNone(state_db.connect(self.ws))

    def test_readonly_sqlite_error_raises_instead_of_none(self) -> None:
        con = state_db.connect(self.ws, write=True)
        assert con is not None
        con.close()
        missing_uri = (self.ws / "state" / "missing.db").resolve().as_uri() + "?mode=ro"
        with (
            mock.patch.object(state_db, "_ro_uri", return_value=missing_uri),
            self.assertRaises(state_db.StateDbUnavailable) as ctx,
        ):
            state_db.connect(self.ws)
        self.assertIsInstance(ctx.exception, sqlite3.Error)
        self.assertIn("只读打开", str(ctx.exception))

    def test_read_jsc_store_raises_on_readonly_failure(self) -> None:
        self._seed_store(2)
        missing_uri = (self.ws / "state" / "missing.db").resolve().as_uri() + "?mode=ro"
        with mock.patch.object(state_db, "_ro_uri", return_value=missing_uri):
            with self.assertRaises(state_db.StateDbUnavailable):
                state_db.read_jsc_store(self.ws)
            with self.assertRaises(state_db.StateDbUnavailable):
                state_db.jsc_store_exists(self.ws)
            with self.assertRaises(ValueError):
                store.load_store(self.ws, strict=True)
        with (
            mock.patch.object(state_db, "connect", side_effect=_flaky_connect(state_db.connect)),
            self.assertRaises(ValueError),
        ):
            store.load_store(self.ws, strict=True)

    def test_strict_load_refuses_empty_read_while_ledger_present(self) -> None:
        self._seed_store(1)
        store.store_path(self.ws).unlink()
        with (
            mock.patch.object(state_db, "read_jsc_store", return_value=None),
            self.assertRaises(ValueError),
        ):
            store.load_store(self.ws, strict=True)

    def test_strict_load_refuses_empty_read_while_mirror_present(self) -> None:
        path = store.store_path(self.ws)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"events": []}), encoding="utf-8")
        with (
            mock.patch.object(state_db, "read_jsc_store", return_value=None),
            self.assertRaises(ValueError),
        ):
            store.load_store(self.ws, strict=True)

    def test_strict_load_allows_empty_only_when_db_and_mirror_absent(self) -> None:
        env = store.load_store(self.ws, strict=True)
        self.assertEqual(store.all_events(env), [])
        self.assertFalse(state_db.db_exists(self.ws))
        self.assertFalse(store.store_path(self.ws).exists())

    def test_db_rows_without_manifest_count_as_migrated(self) -> None:
        self._seed_store(1)
        store.store_path(self.ws).unlink()
        self.assertFalse(store.manifest_path(self.ws).exists())
        self.assertTrue(store.is_migrated(self.ws))


class EventCreateFaultCase(unittest.TestCase):
    """故障注入：只读连接失败 + 已有 N 条事件 + 镜像缺失。"""

    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-433-cli-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(_routine(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        legacy_env = {
            "version": 1,
            "generatedAt": "2026-12-01T00:00:00+08:00",
            "events": [
                _legacy_event(UID_A, "seed-A", "2026-12-02"),
                _legacy_event(UID_B, "seed-B", "2026-12-03"),
            ],
            "aliases": {},
        }
        (self.ws / "state" / "events.json").write_text(
            json.dumps(legacy_env, ensure_ascii=False), encoding="utf-8"
        )
        migrate.jsc_apply_migration(self.ws, dry_run=False)
        store.store_path(self.ws).unlink()
        self.assertEqual(
            [row[0] for row in _event_rows(self.ws)],
            [UID_A, UID_B],
            "夹具必须先有两条事件",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.ws, ignore_errors=True)

    def _run_create(self) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, {"RTC_TEST": "1"}),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = core.main(
                [
                    "--workspace",
                    str(self.ws),
                    "create",
                    "--title",
                    "after-ro-failure",
                    "--start",
                    START_ISO,
                    "--end",
                    END_ISO,
                    "--now",
                    CREATE_NOW,
                ]
            )
        return rc, out.getvalue(), err.getvalue()

    def test_readonly_failure_refuses_create_and_leaves_events_untouched(self) -> None:
        before = _event_rows(self.ws)
        legacy_path = self.ws / "state" / "events.json"
        legacy_before = legacy_path.read_bytes()

        with mock.patch.object(state_db, "connect", side_effect=_flaky_connect(state_db.connect)):
            rc, _out, err = self._run_create()

        self.assertNotEqual(rc, 0, f"只读连接失败时 event create 必须非 0：{err}")
        self.assertEqual(rc, 3, err)
        self.assertIn("已拒绝写入", err)
        self.assertEqual(len(before), 2)
        self.assertEqual(_event_rows(self.ws), before, "events 表条数与内容必须逐字节不变")
        self.assertFalse(store.store_path(self.ws).exists(), "失败写入不得生成新镜像")
        self.assertEqual(legacy_path.read_bytes(), legacy_before, "失败写入不得改写旧影子账本")

    def test_create_without_fault_still_works_with_mirror_missing(self) -> None:
        before_uids = {row[0] for row in _event_rows(self.ws)}
        rc, _out, err = self._run_create()
        self.assertEqual(rc, 0, err)
        rows = _event_rows(self.ws)
        self.assertEqual(len(rows), 3)
        self.assertTrue(before_uids.issubset({row[0] for row in rows}))
        self.assertTrue(store.store_path(self.ws).exists())


if __name__ == "__main__":
    unittest.main()
