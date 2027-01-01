#!/usr/bin/env python3
"""#182 P4 回归：JSCalendar 运行时账本 + 旧目录迁移。

覆盖：账本存取往返、旧字典 ↔ JSC 对象桥接、迁移 dry-run 不写盘、apply 落账本 +
非破坏归档、幂等重跑、迁移后不再读旧真相文件、未知属性保留。

运行：

    python code/tests/test_jscalendar_store.py
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_events as ev  # noqa: E402
import rtc_ics as ics  # noqa: E402
import rtc_jscalendar_store as store  # noqa: E402
import rtc_migrate as migrate  # noqa: E402

UID = "550e8400-e29b-41d4-a716-446655440000@rtc-kit"


def _legacy_event(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "uid": UID,
        "kind": "recurring",
        "start": "2026-11-18T07:00:00+08:00",
        "end": "2026-11-18T07:25:00+08:00",
        "rrule": "FREQ=DAILY;COUNT=30",
        "owner": "self",
        "deadline": "2026-12-01",
        "status": "scheduled",
        "reminderPolicy": {"preRemind": {"minutesBefore": 15}, "ddlLadder": None, "snooze": None},
        "aliases": ["wake"],
        "summary": "起床",
        "categories": ["routine"],
        "tzid": "Asia/Shanghai",
        "createdAt": "2026-11-18T00:00:00+08:00",
        "updatedAt": "2026-11-18T00:00:00+08:00",
    }
    base.update(over)
    return base


class StoreRoundtripCase(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp())

    def test_upsert_load_find(self) -> None:
        env = store.empty_envelope()
        jsc_event = store.legacy_to_jsc(_legacy_event(), time_zone="Asia/Shanghai")
        store.upsert_event(env, jsc_event)
        store.save_store(self.ws, env)

        loaded = store.load_store(self.ws)
        self.assertEqual(len(store.all_events(loaded)), 1)
        self.assertEqual(store.get_event(loaded, UID)["uid"], UID)
        self.assertEqual(store.find_uid(loaded, "wake"), UID)

    def test_corrupt_store_returns_empty_envelope(self) -> None:
        path = store.store_path(self.ws)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        self.assertEqual(store.all_events(store.load_store(self.ws)), [])

    def test_strict_store_load_rejects_corrupt_and_bad_event(self) -> None:
        path = store.store_path(self.ws)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            store.load_store(self.ws, strict=True)

        env = store.empty_envelope()
        env["events"] = [{"uid": UID}]
        path.write_text(json.dumps(env, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(ValueError):
            store.load_store(self.ws, strict=True)

    def test_strict_events_load_rejects_corrupt_legacy_file(self) -> None:
        path = ev.events_path(self.ws)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            ev.load_events(self.ws, strict=True)
        self.assertEqual(ev.all_events(ev.load_events(self.ws)), [])

    def test_empty_unknown_list_is_normalized_to_null(self) -> None:
        # #243：旧 ICS 往返留下的 x-rtc:unknown: [] 违反 event.schema（object|null）。
        env = store.empty_envelope()
        jsc_event = store.legacy_to_jsc(_legacy_event(), time_zone="Asia/Shanghai")
        jsc_event["x-rtc:unknown"] = []
        store.upsert_event(env, jsc_event)
        store.save_store(self.ws, env)
        loaded = store.load_store(self.ws)
        ev = store.get_event(loaded, UID)
        self.assertIsNotNone(ev)
        self.assertIsNone(ev["x-rtc:unknown"])


class BridgeRoundtripCase(unittest.TestCase):
    def test_native_recurrence_preserves_limits_and_cancellation(self) -> None:
        rule = {"frequency": "weekly", "interval": 1, "byDay": ["MO"], "count": 3}
        native = {
            "uid": UID,
            "start": "2028-01-03T09:00:00",
            "timeZone": "Etc/UTC",
            "status": "cancelled",
            "recurrenceRules": [rule],
        }
        back = store.jsc_to_legacy(native)
        self.assertEqual(back["kind"], "recurring")
        self.assertEqual(back["rrule"], "FREQ=WEEKLY;COUNT=3;BYDAY=MO")
        self.assertEqual(back["status"], "cancelled")
        for extra in (
            {"recurrenceRules": [rule, rule]},
            {"recurrenceRules": [dict(rule, bySetPosition=[1])]},
            {"recurrenceRules": [{"frequency": "weekly", "until": "bad"}]},
            {"recurrenceOverrides": {"2028-01-10T09:00:00": {"excluded": True}}},
        ):
            with self.subTest(extra=extra):
                self.assertIsNone(store.jsc_to_legacy({**native, **extra})["rrule"])

    def test_legacy_to_jsc_to_legacy_preserves_fields(self) -> None:
        legacy = _legacy_event()
        jsc_event = store.legacy_to_jsc(legacy, time_zone="Asia/Shanghai")
        back = store.jsc_to_legacy(jsc_event)

        self.assertEqual(back["start"], legacy["start"])
        self.assertEqual(back["end"], legacy["end"])
        self.assertEqual(back["aliases"], ["wake"])
        self.assertEqual(back["status"], "scheduled")
        self.assertEqual(back["kind"], "recurring")
        self.assertEqual(back["owner"], "self")
        self.assertEqual(back["deadline"], "2026-12-01")
        self.assertEqual(back["reminderPolicy"], legacy["reminderPolicy"])
        self.assertEqual(back["summary"], "起床")
        self.assertEqual(jsc_event["recurrenceRules"], [{"frequency": "daily", "count": 30}])

    def test_utc_instant_ics_source_normalizes_to_zone_wall(self) -> None:
        # `.ics` 来源的 start/end 是 UTC 瞬时；桥接须归一到时刻表时区墙钟，
        # 不能让偏移 00:00 与时区名 +08:00 撞偏移（#125 P7 回归）。
        legacy = _legacy_event(
            start="2026-12-02T12:00:00+00:00",
            end="2026-12-02T12:30:00+00:00",
        )
        jsc_event = store.legacy_to_jsc(legacy, time_zone="Asia/Shanghai")
        self.assertEqual(jsc_event["start"], "2026-12-02T20:00:00")
        self.assertEqual(jsc_event["timeZone"], "Asia/Shanghai")
        back = store.jsc_to_legacy(jsc_event)
        self.assertEqual(back["start"], "2026-12-02T20:00:00+08:00")
        self.assertEqual(back["end"], "2026-12-02T20:30:00+08:00")

    def test_unknown_property_preserved(self) -> None:
        legacy = _legacy_event(unknown={"X-OTHER": "42"})
        jsc_event = store.legacy_to_jsc(legacy, time_zone="Asia/Shanghai")
        back = store.jsc_to_legacy(jsc_event)
        self.assertEqual(back["unknown"], {"X-OTHER": "42"})

    def test_byday_ordinal_preserved_and_wkst_rejected(self) -> None:
        rule = store._rrule_string_to_rule("FREQ=MONTHLY;BYDAY=1MO,-1FR")
        assert rule is not None
        self.assertEqual(rule["byDay"], ["1MO", "-1FR"])
        with self.assertRaises(ValueError):
            store._rrule_string_to_rule("FREQ=WEEKLY;BYDAY=MO;WKST=SU")

    def test_duration_to_timedelta_nominal_year_month(self) -> None:
        from datetime import timedelta

        self.assertEqual(store._duration_to_timedelta("P1M"), timedelta(days=30))
        self.assertEqual(store._duration_to_timedelta("P1Y"), timedelta(days=365))
        self.assertEqual(store._duration_to_timedelta("PT1H30M"), timedelta(hours=1, minutes=30))


class MigrationCase(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp())
        (self.ws / "rules").mkdir()
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps({"timezone": "Asia/Shanghai"}), encoding="utf-8"
        )
        envelope = {
            "version": 1,
            "generatedAt": "2026-11-18T00:00:00+08:00",
            "events": [_legacy_event()],
            "aliases": {"wake": UID},
        }
        (self.ws / "state").mkdir()
        (self.ws / "state" / "events.json").write_text(
            json.dumps(envelope, ensure_ascii=False), encoding="utf-8"
        )
        # 旧导出层 .ics 一并归档。
        old_event = {
            "uid": UID,
            "kind": "recurring",
            "start": "2026-11-18T07:00:00+08:00",
            "end": "2026-11-18T07:25:00+08:00",
            "rrule": "FREQ=DAILY;COUNT=30",
            "owner": "self",
            "deadline": "2026-12-01",
            "status": "scheduled",
            "reminderPolicy": {"preRemind": None, "ddlLadder": None, "snooze": None},
            "aliases": ["wake"],
            "summary": "起床",
            "categories": ["routine"],
            "tzid": "Asia/Shanghai",
            "dtstamp": "20261118T000000Z",
            "unknown": None,
        }
        (self.ws / "calendar").mkdir()
        (self.ws / "calendar" / "2026.ics").write_text(
            ics.render_calendar([old_event], year=2026), encoding="utf-8"
        )

    def _legacy_events_path(self) -> Path:
        return self.ws / "state" / "events.json"

    def test_dry_run_writes_nothing(self) -> None:
        report = migrate.jsc_plan_migration(self.ws)
        self.assertTrue(report["dryRun"])
        self.assertEqual(report["legacyEvents"], 1)
        self.assertFalse(store.store_path(self.ws).exists())
        self.assertFalse(store.manifest_path(self.ws).exists())

    def test_apply_writes_ledger_and_archives_non_destructive(self) -> None:
        report = migrate.jsc_apply_migration(self.ws, dry_run=False)
        self.assertFalse(report["dryRun"])
        self.assertEqual(report["jscEvents"], 1)
        self.assertTrue(store.is_migrated(self.ws))

        # JSC 账本落盘且事件可读出。
        catalog = store.load_catalog(self.ws)
        self.assertEqual(len(catalog), 1)
        self.assertEqual(catalog[0]["uid"], UID)

        # 旧文件归档且原件保留（非破坏）。
        archived = {e["source"]: e["archived"] for e in report["archived"]}
        self.assertIn("state/events.json", archived)
        self.assertIn("calendar/2026.ics", archived)
        self.assertTrue(self._legacy_events_path().exists(), "原件不得删除")
        self.assertTrue((self.ws / archived["state/events.json"]).exists())

    def test_idempotent_rerun_no_duplicate_archive(self) -> None:
        first = migrate.jsc_apply_migration(self.ws, dry_run=False)
        first_entries = {(e["source"], e["archived"]) for e in first["archived"]}
        second = migrate.jsc_apply_migration(self.ws, dry_run=False)
        second_entries = {(e["source"], e["archived"]) for e in second["archived"]}
        self.assertEqual(first_entries, second_entries, "归档条目不得重复")

        catalog = store.load_catalog(self.ws)
        self.assertEqual(len(catalog), 1)
        self.assertEqual(catalog[0]["uid"], UID)

    def test_rerun_preserves_post_migration_edits_and_new_events(self) -> None:
        migrate.jsc_apply_migration(self.ws, dry_run=False)

        env = store.load_store(self.ws)
        edited = store.get_event(env, UID)
        assert edited is not None
        edited["title"] = "迁移后新标题"
        new_uid = "550e8400-e29b-41d4-a716-446655440001@rtc-kit"
        store.upsert_event(
            env,
            store.legacy_to_jsc(_legacy_event(uid=new_uid, summary="迁移后新增"), time_zone="Asia/Shanghai"),
        )
        store.save_store(self.ws, env)

        self.assertEqual(migrate.jsc_plan_migration(self.ws)["legacyEvents"], 2)
        migrate.jsc_apply_migration(self.ws, dry_run=False)
        catalog = {e["uid"]: e for e in store.load_catalog(self.ws)}
        self.assertEqual(set(catalog), {UID, new_uid})
        self.assertEqual(catalog[UID]["title"], "迁移后新标题")
        self.assertEqual(catalog[new_uid]["title"], "迁移后新增")

    def test_after_migration_legacy_file_is_not_read(self) -> None:
        migrate.jsc_apply_migration(self.ws, dry_run=False)
        # 旧影子账本被改成另一条事件；迁移后的读取不得再反映它。
        self._legacy_events_path().write_text(
            json.dumps({"version": 1, "events": [_legacy_event(uid="other@rtc-kit")], "aliases": {}}),
            encoding="utf-8",
        )
        catalog = store.load_catalog(self.ws)
        self.assertEqual([e["uid"] for e in catalog], [UID])

    def test_write_path_lands_in_store_legacy_not_rewritten(self) -> None:
        migrate.jsc_apply_migration(self.ws, dry_run=False)
        envelope = ev.load_events(self.ws)
        for event in ev.all_events(envelope):
            event["summary"] = "改后标题"
        ev.save_events(self.ws, envelope)

        catalog = store.load_catalog(self.ws)
        self.assertEqual(catalog[0]["summary"], "改后标题")
        # 旧影子账本不再双写，内容保持迁移前。
        legacy = json.loads(self._legacy_events_path().read_text(encoding="utf-8"))
        self.assertEqual(legacy["events"][0]["summary"], "起床")


class CatalogCacheCase(unittest.TestCase):
    """#431：热路径目录缓存的有界性与失效策略（写路径 / 外部镜像 / 跨进程 DB）。"""

    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-catcache-"))
        (self.ws / "rules").mkdir()
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps({"timezone": "Asia/Shanghai"}), encoding="utf-8"
        )
        (self.ws / "state").mkdir()
        (self.ws / "state" / "events.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "generatedAt": "2026-11-18T00:00:00+08:00",
                    "events": [_legacy_event()],
                    "aliases": {"wake": UID},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        migrate.jsc_apply_migration(self.ws, dry_run=False)
        store.invalidate_catalog_cache(self.ws)

    def tearDown(self) -> None:
        store.invalidate_catalog_cache(self.ws)
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_hot_path_reuses_catalog_without_revalidating(self) -> None:
        import rtc_jscalendar as jsc

        with (
            mock.patch.object(jsc, "validate_event", wraps=jsc.validate_event) as validate,
            mock.patch.object(store, "jsc_to_legacy", wraps=store.jsc_to_legacy) as convert,
        ):
            first = ev.load_events(self.ws)
            first_calls = validate.call_count, convert.call_count
            second = ev.load_events(self.ws)
            self.assertGreater(first_calls[0], 0)
            self.assertGreater(first_calls[1], 0)
            self.assertEqual((validate.call_count, convert.call_count), first_calls)
            self.assertEqual(store.all_events(first), store.all_events(second))
            self.assertEqual(first["aliases"], second["aliases"])

    def test_save_store_invalidates_cache(self) -> None:
        self.assertEqual(ev.load_events(self.ws)["events"][0]["summary"], "起床")
        env = store.load_store(self.ws)
        edited = store.get_event(env, UID)
        assert edited is not None
        edited["title"] = "写路径改后标题"
        store.save_store(self.ws, env)
        self.assertEqual(ev.load_events(self.ws)["events"][0]["title"], "写路径改后标题")

    def test_external_mirror_edit_invalidates_cache(self) -> None:
        self.assertEqual(len(ev.load_events(self.ws)["events"]), 1)
        path = store.store_path(self.ws)
        mirror = json.loads(path.read_text(encoding="utf-8"))
        new_uid = "550e8400-e29b-41d4-a716-446655440099@rtc-kit"
        mirror["events"].append(
            store.legacy_to_jsc(_legacy_event(uid=new_uid, summary="镜像外部新增"), time_zone="Asia/Shanghai")
        )
        mirror["aliases"]["external"] = new_uid
        path.write_text(json.dumps(mirror, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        catalog = {e["uid"] for e in ev.load_events(self.ws)["events"]}
        self.assertEqual(catalog, {UID, new_uid})

    def test_external_process_db_write_invalidates_cache(self) -> None:
        self.assertEqual(len(ev.load_events(self.ws)["events"]), 1)
        code = (
            "import sys; from pathlib import Path; "
            f"sys.path.insert(0, {str(REPO / 'code')!r}); "
            "import rtc_jscalendar_store as store; "
            f"ws = Path({str(self.ws)!r}); "
            "env = store.load_store(ws); "
            "uid = '550e8400-e29b-41d4-a716-446655440098@rtc-kit'; "
            "store.upsert_event(env, store.legacy_to_jsc("
            "{'uid': uid, 'kind': 'once', 'start': '2026-11-19T09:00:00+08:00', "
            "'end': '2026-11-19T09:25:00+08:00', 'status': 'scheduled', "
            "'aliases': ['external-db'], 'summary': '跨进程新增'}, time_zone='Asia/Shanghai')); "
            "store.save_store(ws, env)"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        catalog = {e["uid"] for e in ev.load_events(self.ws)["events"]}
        self.assertEqual(len(catalog), 2)
        self.assertIn("550e8400-e29b-41d4-a716-446655440098@rtc-kit", catalog)

    def test_cache_capacity_is_bounded(self) -> None:
        extra: list[Path] = []
        try:
            for _ in range(store._CATALOG_CACHE_MAX + 3):
                ws = Path(tempfile.mkdtemp(prefix="rtc-catbound-"))
                extra.append(ws)
                (ws / "state" / "legacy").mkdir(parents=True)
                store.manifest_path(ws).write_text("{}", encoding="utf-8")
                store.save_store(ws, store.empty_envelope())
                store.load_catalog(ws)
                self.assertLessEqual(len(store._catalog_cache), store._CATALOG_CACHE_MAX)
            self.assertEqual(len(store._catalog_cache), store._CATALOG_CACHE_MAX)
        finally:
            for ws in extra:
                store.invalidate_catalog_cache(ws)
                shutil.rmtree(ws, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
