#!/usr/bin/env python3
"""#182 验收项 3：``due --dry-run`` 零残留 + 状态转换审计契约（含 optional-expiry）。

覆盖两条独立断言链：

1. 影子预演：``rtc-dryrun-*`` / ``rtc-preview-*`` 不残留在工作区、进程临时目录
   或系统临时目录；真实 ``alarms.json`` / ``history.db`` / ``audit.jsonl`` /
   ``heartbeat.json`` 逐字节不变；外部备份目录、Git 仓库与 commit 不被触碰
   （含判定中途抛异常的出口）。
2. 审计留痕：delivered / skipped / missed / never_fired（含 ``ackPolicy``
   ``optional`` / ``none`` 过期收口、``due-receipt-close``）每次终态转换都落一条
   ``audit.jsonl`` 记录，``old`` / ``new`` / ``actor`` / ``source`` / ``ts``
   与最终账本经 ``audit.replay_state`` 回放一致。

全部使用固定 ``--now``，只在 tempfile.mkdtemp 临时目录里落盘，不触网。

运行：
    python code/tests/test_dryrun_audit_contract.py
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_audit as audit  # noqa: E402
import rtc_core as core  # noqa: E402

RTC = REPO / "code" / "rtc.py"
BASE_ENV = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")
DAY = "2026-11-10"
OFFSET = "+08:00"


def _at(hhmm: str) -> str:
    return f"{DAY}T{hhmm}:00{OFFSET}"


def _routine(windows: list[dict]) -> dict:
    return {
        "version": 1,
        "timezone": "Asia/Shanghai",
        "tzOffset": OFFSET,
        "dateTypes": {"workday": [1, 2, 3, 4, 5], "weekend": [0, 6], "holidayOverrides": []},
        "alarmWindows": windows,
        "rollcalls": [],
        "phases": [],
    }


def _window(wid: str, start: str, end: str, **extra: object) -> dict:
    sh, sm = (int(x) for x in start.split(":"))
    eh, em = (int(x) for x in end.split(":"))
    interval = int(extra.get("intervalMin", 5))
    expect = (eh * 60 + em - sh * 60 - sm) // interval + 1
    return {
        "id": wid,
        "label": wid,
        "start": start,
        "end": end,
        "intervalMin": 5,
        "expectFires": expect,
        "ackHints": ["好"],
        **extra,
    }


def _snapshot(root: Path) -> dict[str, str]:
    """目录下每个文件的相对路径 → SHA256。"""
    snap: dict[str, str] = {}
    if not root.exists():
        return snap
    for p in sorted(root.rglob("*")):
        if p.is_file():
            snap[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return snap


def _changed(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return sorted(n for n in set(before) | set(after) if before.get(n) != after.get(n))


def _preview_leftovers(root: Path) -> list[str]:
    return sorted(p.name for p in root.glob("*") if p.name.startswith(("rtc-dryrun-", "rtc-preview-")))


class SandboxCase(unittest.TestCase):
    """独立临时工作区 + 独立进程 TEMP，所有子进程走 CLI，互不污染。"""

    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-dryrun-audit-ws-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()
        self.tmp = Path(tempfile.mkdtemp(prefix="rtc-dryrun-audit-tmp-"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = dict(
            BASE_ENV,
            TEMP=str(self.tmp),
            TMP=str(self.tmp),
            TMPDIR=str(self.tmp),
        )

    def write_routine(self, windows: list[dict]) -> None:
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(_routine(windows), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def cli(self, *args: str, now: str | None = None, env: dict[str, str] | None = None):
        cmd = [sys.executable, str(RTC), "--workspace", str(self.ws), *args]
        if now:
            cmd += ["--now", now]
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env or self.env,
            check=False,
        )

    def state(self) -> dict:
        p = self.ws / "state" / "alarms.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

    def window(self, wid: str) -> dict:
        return next((w for w in self.state().get("windows", []) if w.get("id") == wid), {})

    def audit_events(self) -> list[dict]:
        p = self.ws / "state" / "audit.jsonl"
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

    def replay_window(self, wid: str) -> dict:
        rebuilt = audit.replay_state(self.audit_events(), base=self.state())
        return next((w for w in rebuilt.get("windows", []) if w.get("id") == wid), {})


class DryRunResidueCase(SandboxCase):
    """预演结束后的零残留与byte-for-byte不变。"""

    def setUp(self) -> None:
        super().setUp()
        self.backup = Path(tempfile.mkdtemp(prefix="rtc-dryrun-audit-bk-"))
        self.backup_before: dict[str, str] = {}
        self.addCleanup(shutil.rmtree, self.backup, ignore_errors=True)
        self.write_routine(
            [
                _window("req", "07:00", "07:25"),
                _window("opt", "08:00", "08:20", ackPolicy="optional"),
                _window("none", "09:00", "09:20", ackPolicy="none"),
            ]
        )
        (self.ws / "state" / "heartbeat.json").write_text(
            json.dumps(
                {
                    "attemptAt": _at("06:00"),
                    "lastOkAt": _at("06:00"),
                    "at": _at("06:00"),
                }
            ),
            encoding="utf-8",
        )
        p = self.cli("plan", now=_at("06:00"))
        self.assertEqual(p.returncode, 0, p.stderr)
        # 基线 plan 之后再写外部备份配置：这样 backup 目录与 Git 仓库由 dry-run
        # 首次触发才算失败，不把基线 plan 的副作用混进来。
        (self.ws / "rules" / "backup.json").write_text(
            json.dumps(
                {
                    "targets": [str(self.backup / "zip")],
                    "git": {"dir": str(self.backup / "repo"), "branch": "main"},
                }
            ),
            encoding="utf-8",
        )
        self.backup_before = _snapshot(self.backup)

    def _assert_clean(self, before_ws: dict[str, str], before_tmp: dict[str, str]) -> None:
        self.assertEqual(_changed(before_ws, _snapshot(self.ws)), [], "真实工作区被 dry-run 改动")
        self.assertEqual(_changed(before_tmp, _snapshot(self.tmp)), [], "进程临时目录有残留")
        self.assertEqual(
            set(_preview_leftovers(Path(tempfile.gettempdir()))) - self._sys_before,
            set(),
            "系统临时目录有 rtc-dryrun / rtc-preview 残留",
        )
        self.assertEqual(
            _changed(self.backup_before, _snapshot(self.backup)),
            [],
            "外部备份目录 / Git 仓库被 dry-run 触碰",
        )
        self.assertEqual(list(self.ws.rglob(".git")), [], "工作区意外出现 .git")
        self.assertEqual(list(self.ws.rglob("*.tmp")), [], "工作区出现 .tmp 残留")

    def _run_preview(
        self, hhmm: str
    ) -> tuple[dict[str, str], dict[str, str], subprocess.CompletedProcess[str]]:
        self._sys_before = set(_preview_leftovers(Path(tempfile.gettempdir())))
        before_ws = _snapshot(self.ws)
        before_tmp = _snapshot(self.tmp)
        proc = self.cli("due", "--dry-run", now=_at(hhmm))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[dry-run]", proc.stdout)
        return before_ws, before_tmp, proc

    def test_fire_preview_no_residue_and_core_files_byte_identical(self) -> None:
        before_ws, before_tmp, proc = self._run_preview("07:05")
        self.assertIn("本来会开火", proc.stdout)
        self._assert_clean(before_ws, before_tmp)
        for rel in (
            "state/alarms.json",
            "state/history.db",
            "state/audit.jsonl",
            "state/heartbeat.json",
        ):
            path = self.ws / rel
            if path.exists():
                self.assertEqual(
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                    before_ws[rel],
                    f"{rel} 被 dry-run 改写",
                )
        w = self.window("req")
        self.assertEqual(w["state"], "pending")
        self.assertEqual(w["fireCount"], 0)

    def test_expiry_and_optional_policy_preview_no_residue_or_audit_write(self) -> None:
        before_ws, before_tmp, proc = self._run_preview("08:30")
        self.assertIn("本来会收口：req pending → never_fired", proc.stdout)
        self._assert_clean(before_ws, before_tmp)
        actions = [e.get("action") for e in self.audit_events()]
        self.assertNotIn("due-missed", actions)
        self.assertNotIn("due-policy-close", actions)
        self.assertEqual(self.window("req")["state"], "pending")
        self.assertEqual(self.window("opt")["state"], "pending")

    def test_existing_backup_git_repo_head_and_tree_unchanged(self) -> None:
        if shutil.which("git") is None:
            self.skipTest("git 不可用")
        repo = self.backup / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        (repo / "marker.txt").write_text("baseline\n", encoding="utf-8")

        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["git", *args],
                cwd=str(repo),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )

        self.assertEqual(git("init", "-q").returncode, 0)
        self.assertEqual(git("add", "marker.txt").returncode, 0)
        self.assertEqual(
            git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base").returncode, 0
        )
        head = git("rev-parse", "HEAD").stdout.strip()
        self.backup_before = _snapshot(self.backup)

        before_ws, before_tmp, _ = self._run_preview("07:05")
        self._assert_clean(before_ws, before_tmp)
        self.assertEqual(git("rev-parse", "HEAD").stdout.strip(), head, "dry-run 产生了备份 commit")

    def test_exception_exit_still_removes_shadow_and_restores_workspace(self) -> None:
        self._sys_before = set(_preview_leftovers(Path(tempfile.gettempdir())))
        before_ws = _snapshot(self.ws)
        before_tmp = _snapshot(self.tmp)
        previous = core.WORKSPACE
        core.set_workspace(self.ws)
        try:
            with (
                patch.object(core, "_cmd_due", side_effect=core.Validation("synthetic")),
                self.assertRaises(core.Validation),
            ):
                core.cmd_due(Namespace(dry_run=True))
            self.assertEqual(core.WORKSPACE, self.ws)
        finally:
            core.set_workspace(previous)
        self._assert_clean(before_ws, before_tmp)


class StateTransitionAuditCase(SandboxCase):
    """delivered / skipped / missed / never_fired 与 optional-expiry 的逐条审计留痕。"""

    def setUp(self) -> None:
        super().setUp()
        self.write_routine(
            [
                _window("req", "07:00", "07:25"),
                _window("opt", "08:00", "08:20", ackPolicy="optional"),
                _window("none", "09:00", "09:20", ackPolicy="none"),
            ]
        )
        p = self.cli("plan", now=_at("06:00"))
        self.assertEqual(p.returncode, 0, p.stderr)

    def _events_for(self, wid: str) -> list[dict]:
        return [e for e in self.audit_events() if e.get("target") == wid]

    def _assert_transition(
        self, event: dict, *, action: str, old_state: str, new_state: str, ts: str
    ) -> None:
        self.assertEqual(event["action"], action)
        self.assertEqual(event["actor"], audit.ACTOR_PROGRAM)
        self.assertEqual(event["source"], "due")
        self.assertEqual(event["old"]["window"]["state"], old_state)
        self.assertEqual(event["new"]["window"]["state"], new_state)
        self.assertIn("rev", event["new"])
        self.assertEqual(event["ts"], ts)
        self.assertIsNotNone(datetime.fromisoformat(event["ts"]).tzinfo)

    def test_full_policy_chain_audits_delivered_and_missed(self) -> None:
        for hhmm in ("07:00", "08:00", "09:00"):
            p = self.cli("due", now=_at(hhmm))
            self.assertEqual(p.returncode, 0, p.stderr)

        req = self._events_for("req")
        self.assertEqual([e["action"] for e in req], ["due-fire", "due-missed"])
        self._assert_transition(
            req[0], action="due-fire", old_state="pending", new_state="ringing", ts=_at("07:00")
        )
        self._assert_transition(
            req[1], action="due-missed", old_state="ringing", new_state="missed", ts=_at("08:00")
        )
        self.assertEqual(req[1]["new"]["window"]["missedReason"], "window_expired")
        self.assertEqual(self.window("req")["state"], "missed")
        self.assertEqual(self.replay_window("req")["state"], "missed")

        opt = self._events_for("opt")
        self.assertEqual([e["action"] for e in opt], ["due-fire", "due-policy-close"])
        self._assert_transition(
            opt[0], action="due-fire", old_state="pending", new_state="ringing", ts=_at("08:00")
        )
        self._assert_transition(
            opt[1], action="due-policy-close", old_state="ringing", new_state="delivered", ts=_at("09:00")
        )
        self.assertIsNone(opt[1]["new"]["window"].get("missedReason"))
        self.assertEqual(self.window("opt")["state"], "delivered")
        self.assertEqual(self.replay_window("opt")["state"], "delivered")

        none = self._events_for("none")
        self.assertEqual([e["action"] for e in none], ["due-fire"])
        self._assert_transition(
            none[0], action="due-fire", old_state="pending", new_state="delivered", ts=_at("09:00")
        )
        self.assertEqual(self.replay_window("none")["state"], "delivered")

    def test_zero_fire_optional_and_none_skipped_are_audited(self) -> None:
        p = self.cli("due", now=_at("09:30"))
        self.assertEqual(p.returncode, 0, p.stderr)

        for wid, action, final_state in (
            ("req", "due-missed", "never_fired"),
            ("opt", "due-policy-close", "skipped"),
            ("none", "due-policy-close", "skipped"),
        ):
            self.assertEqual(self.window(wid)["state"], final_state)
            events = self._events_for(wid)
            self.assertEqual(len(events), 1, f"{wid} 缺少零触发收口审计")
            self._assert_transition(
                events[0], action=action, old_state="pending", new_state=final_state, ts=_at("09:30")
            )
            self.assertEqual(self.replay_window(wid)["state"], final_state, f"{wid} 回放停在旧状态")

    def test_expiry_and_hit_in_same_tick_both_audited(self) -> None:
        # 同一 tick：early 过期转 never_fired，同时 opt 开火 —— 命中分支必须补记 missed_changes。
        p = self.cli("due", now=_at("08:00"))
        self.assertEqual(p.returncode, 0, p.stderr)
        early = self._events_for("req")
        self.assertEqual([e["action"] for e in early], ["due-missed"])
        self._assert_transition(
            early[0], action="due-missed", old_state="pending", new_state="never_fired", ts=_at("08:00")
        )
        opt = self._events_for("opt")
        self.assertEqual([e["action"] for e in opt], ["due-fire"])
        self._assert_transition(
            opt[0], action="due-fire", old_state="pending", new_state="ringing", ts=_at("08:00")
        )
        self.assertEqual(self.replay_window("req")["state"], "never_fired")
        self.assertEqual(self.replay_window("opt")["state"], "ringing")

    def test_optional_expiry_with_concurrent_pre_remind_audited(self) -> None:
        # 1b 提前提醒分支与同 tick 的 optional 过期收口都必须落审计。
        self.write_routine(
            [
                _window("opt", "07:00", "07:20", ackPolicy="optional"),
                _window("pre", "09:00", "09:20", preRemind="30m"),
            ]
        )
        self.assertEqual(self.cli("plan", "--force", now=_at("06:00")).returncode, 0)
        p = self.cli("due", now=_at("08:30"))
        self.assertEqual(p.returncode, 0, p.stderr)

        opt = self._events_for("opt")
        self.assertEqual([e["action"] for e in opt], ["due-policy-close"])
        self._assert_transition(
            opt[0], action="due-policy-close", old_state="pending", new_state="skipped", ts=_at("08:30")
        )
        pre = self._events_for("pre")
        self.assertEqual([e["action"] for e in pre], ["due-pre-remind"])
        self.assertEqual(pre[0]["reason"], "30m")
        self.assertEqual(self.replay_window("opt")["state"], "skipped")

    def test_receipt_close_skipped_and_delivered_are_audited(self) -> None:
        # 回执压住的 report-fallback：零触发 → skipped（命中前分支），响过 → delivered（过期分支）。
        self.write_routine(
            [
                _window("fb-done", "07:00", "07:20", format="report-fallback", ackPolicy="optional"),
                _window("fb-skip", "08:00", "08:20", format="report-fallback", ackPolicy="optional"),
            ]
        )
        self.assertEqual(self.cli("plan", "--force", now=_at("06:00")).returncode, 0)
        self.assertEqual(self.cli("due", now=_at("07:05")).returncode, 0)
        rec = self.cli(
            "delivery-record",
            "--window",
            "brief-morning",
            "--target",
            "stdout",
            "--result",
            "ok",
            "--at",
            _at("07:55"),
        )
        self.assertEqual(rec.returncode, 0, rec.stderr)
        p = self.cli("due", now=_at("08:00"))
        self.assertEqual(p.returncode, 0, p.stderr)

        self.assertEqual(self.window("fb-done")["state"], "delivered")
        done_events = self._events_for("fb-done")
        self.assertEqual([e["action"] for e in done_events], ["due-fire", "due-receipt-close"])
        self._assert_transition(
            done_events[1],
            action="due-receipt-close",
            old_state="ringing",
            new_state="delivered",
            ts=_at("08:00"),
        )
        self.assertEqual(self.replay_window("fb-done")["state"], "delivered")

        self.assertEqual(self.window("fb-skip")["state"], "skipped")
        skip_events = self._events_for("fb-skip")
        self.assertEqual([e["action"] for e in skip_events], ["due-receipt-close"])
        self._assert_transition(
            skip_events[0],
            action="due-receipt-close",
            old_state="pending",
            new_state="skipped",
            ts=_at("08:00"),
        )
        self.assertEqual(skip_events[0]["new"]["window"]["missedReason"], "covered_by_receipt")
        self.assertEqual(self.replay_window("fb-skip")["state"], "skipped")


if __name__ == "__main__":
    unittest.main()
