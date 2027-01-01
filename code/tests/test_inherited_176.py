"""#176 继承的到期审计与预演隔离回归；仅合成工作区。"""

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_audit as audit  # noqa: E402
import rtc_core as core  # noqa: E402
from test_rtc import RtcCase, base_routine  # noqa: E402


class PreviewCleanupCase(RtcCase):
    def test_replan_does_not_change_external_backup(self):
        from test_due_dry_run import _snapshot

        self.write_routine(base_routine())

        root = tempfile.mkdtemp(prefix="rtc-external-backup-")
        self.addCleanup(shutil.rmtree, root)
        outside = Path(root)
        (outside / "zip").mkdir()
        (self.ws / "rules" / "backup.json").write_text(
            json.dumps({"targets": [str(outside / "zip")], "zipEveryDays": 1}),
            encoding="utf-8",
        )
        self.assertEqual(self.cli("plan", now="2026-12-07T06:00:00+08:00")[0], 0)
        before, before_ws = _snapshot(outside), _snapshot(self.ws)
        self.assertTrue(list((outside / "zip").glob("*.zip")))
        rc, out, err = self.cli("due", "--dry-run", now="2026-12-09T07:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("[dry-run]", out)
        self.assertEqual(_snapshot(outside), before)
        self.assertEqual(_snapshot(self.ws), before_ws)
        # 非预演对照：同一路径确实会更新外部备份，不能是配置根本没生效。
        self.assertEqual(self.cli("due", now="2026-12-09T07:00:00+08:00")[0], 0)
        self.assertNotEqual(_snapshot(outside), before)

    def test_preview_clears_external_backup_routes(self):
        self.write_routine(base_routine())
        cfg = self.ws / "rules" / "backup.json"
        cfg.write_text(
            json.dumps(
                dict(
                    targets=["synthetic-target"],
                    cloud="synthetic-cloud",
                    nas="synthetic-nas",
                    git=dict(dir="synthetic-git"),
                    remotes=[dict(enabled=True)],
                )
            )
        )
        previous = core.WORKSPACE
        try:
            core.set_workspace(self.ws)
            shadow = core._dry_run_shadow()
            try:
                self.assertEqual(json.loads((shadow / "rules" / "backup.json").read_text()), {})
                self.assertIn("synthetic-target", cfg.read_text())
            finally:
                shutil.rmtree(shadow)
        finally:
            core.set_workspace(previous)

    def test_shadow_removed_and_workspace_restored_on_all_exits(self):
        self.write_routine(base_routine())
        previous = core.WORKSPACE
        observed = []

        def fail(args):
            observed.append(core.WORKSPACE)
            raise core.Validation("synthetic failure")

        try:
            core.set_workspace(self.ws)
            with patch.object(core, "_cmd_due", side_effect=fail), self.assertRaises(core.Validation):
                core.cmd_due(argparse.Namespace(dry_run=True))
            self.assertEqual(core.WORKSPACE, self.ws)
            self.assertEqual(len(observed), 1)
            self.assertFalse(observed[0].exists())
        finally:
            core.set_workspace(previous)


class EarlyReminderExpiryCase(RtcCase):
    def check_path(self, ladder, conflict):
        import contextlib
        import io
        import os

        early = dict(
            id="early",
            label="早窗",
            start="07:00",
            end="07:05",
            intervalMin=5,
            expectFires=2,
            ackHints=["好"],
        )
        later = dict(
            id="later",
            label="后窗",
            start="08:10",
            end="08:15",
            intervalMin=5,
            expectFires=2,
            ackHints=["好"],
        )
        if ladder:
            later.update(start="20:00", end="20:05", dueDate="2026-12-08", ddlLadder=["36h"])
        else:
            later["preRemind"] = "10m"
        self.write_routine(base_routine(alarmWindows=[early, later]))
        self.assertEqual(self.cli("plan", now="2026-12-07T06:00:00+08:00")[0], 0)
        for hhmm in ["07:00", "07:05"]:
            self.assertEqual(self.cli("due", now=f"2026-12-07T{hhmm}:00+08:00")[0], 0)
        tick = "2026-12-07T08:00:00+08:00"
        previous = core.WORKSPACE
        try:
            core.set_workspace(self.ws)
            if conflict:
                before, events_before = self.state(), audit.read_events()
                original = core.write_alarm_slot

                def fail(slot, data, *args, **kwargs):
                    if slot == "current":
                        raise core.Conflict("synthetic expiry conflict")
                    return original(slot, data, *args, **kwargs)

                out, err = io.StringIO(), io.StringIO()
                with (
                    patch.object(core, "write_alarm_slot", side_effect=fail),
                    # core.main 会冻结时钟；测试结束后必须恢复原值，不能污染后续用例。
                    patch.object(core.rtc_clock, "_TEST_NOW", core.rtc_clock._TEST_NOW),
                    patch.dict(os.environ, RTC_TEST="1"),
                    contextlib.redirect_stdout(out),
                    contextlib.redirect_stderr(err),
                ):
                    rc = core.main(["--workspace", str(self.ws), "due", "--now", tick])
                self.assertEqual(rc, 0, err.getvalue())
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(self.state(), before)
                self.assertEqual(audit.read_events(), events_before)
            rc, out, err = self.cli("due", now=tick)
            self.assertEqual(rc, 0, err)
            self.assertIn("截止前 36h" if ladder else "提前提醒", out)
            events = audit.read_events()
            at = [e for e in events if e["ts"] == tick]
            self.assertEqual(
                sorted((e["action"], e["target"]) for e in at),
                sorted([("due-ladder" if ladder else "due-pre-remind", "later"), ("due-missed", "early")]),
            )
            expiry = next(e for e in at if e["target"] == "early")
            self.assertEqual(expiry["old"]["window"]["state"], "ringing")
            self.assertEqual(expiry["new"]["window"]["state"], "missed")
            actual, rebuilt = self.state(), audit.replay_state(events)
            self.assertEqual(rebuilt["rev"], actual["rev"])
            self.assertEqual(
                {w["id"]: (w["state"], w["fireCount"]) for w in actual["windows"]},
                {w["id"]: (w["state"], w["fireCount"]) for w in rebuilt["windows"]},
            )
            self.assertEqual(self.cli("due", now="2026-12-07T08:05:00+08:00")[0], 0)
            self.assertEqual(audit.read_events(), events)
        finally:
            core.set_workspace(previous)

    def test_pre_reminder_expiry(self):
        self.check_path(False, False)

    def test_ladder_expiry(self):
        self.check_path(True, False)

    def test_pre_reminder_conflict_retry(self):
        self.check_path(False, True)

    def test_ladder_conflict_retry(self):
        self.check_path(True, True)
