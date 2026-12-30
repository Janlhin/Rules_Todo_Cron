#!/usr/bin/env python3
"""audit.jsonl 写入层回归测试：字段、不可变、并发追加、失败不阻断。

回放重建用例见本文件后半段（replay 相关）。

运行：
    python code/tests/test_audit_jsonl.py
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
import rtc_audit as audit  # noqa: E402
import rtc_core as core  # noqa: E402
import rtc_logcontract as lc  # noqa: E402

CONCURRENCY_PROCS = 4
CONCURRENCY_PER_PROC = 25


class AuditWriterCase(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-audit-ws-"))
        (self.ws / "state").mkdir()
        self.old_ws = core.WORKSPACE
        core.WORKSPACE = self.ws
        audit.core.WORKSPACE = self.ws

    def tearDown(self):
        core.WORKSPACE = self.old_ws
        audit.core.WORKSPACE = self.old_ws
        shutil.rmtree(self.ws, ignore_errors=True)

    def read_lines(self) -> list[str]:
        p = audit.audit_path()
        if not p.exists():
            return []
        return p.read_text(encoding="utf-8").splitlines()

    def test_record_writes_one_line_with_required_fields(self):
        audit.record(
            "ack",
            "wake",
            actor=audit.ACTOR_USER,
            source="ack",
            old={"state": "ringing", "fireCount": 2},
            new={"state": "acked", "ackedAt": "2026-11-28T08:11:00+08:00"},
            reason="用户确认",
        )
        events = audit.read_events()
        self.assertEqual(len(events), 1)
        e = events[0]
        self.assertEqual(e["action"], "ack")
        self.assertEqual(e["target"], "wake")
        self.assertEqual(e["actor"], "user")
        self.assertEqual(e["source"], "ack")
        self.assertEqual(e["old"]["fireCount"], 2)
        self.assertEqual(e["new"]["state"], "acked")
        self.assertEqual(e["reason"], "用户确认")
        # timestamp 必须带时区偏移，可被契约解析器解析回 datetime
        ts = lc.parse_timestamp(e["timestamp"])
        self.assertIsNotNone(ts.tzinfo)
        self.assertEqual(e["ts"], e["timestamp"])

    def test_old_lines_are_byte_immutable(self):
        audit.record("add", "wake", actor=audit.ACTOR_USER, source="add-window", new={"id": "wake"})
        audit.record(
            "set-time",
            "wake",
            actor=audit.ACTOR_USER,
            source="set-time",
            old={"start": "07:00"},
            new={"start": "07:10"},
        )
        before = self.read_lines()
        prefix_hash = hashlib.sha256("\n".join(before).encode("utf-8")).hexdigest()

        audit.record("ack", "wake", actor=audit.ACTOR_USER, source="ack", new={"state": "acked"})
        after = self.read_lines()
        self.assertEqual(len(after), 3)
        # 前两行逐字节不变：追加只动文件尾部，不重写既有行。
        self.assertEqual(after[:2], before)
        self.assertEqual(hashlib.sha256("\n".join(after[:2]).encode("utf-8")).hexdigest(), prefix_hash)

    def test_rotation_compresses_and_read_events_spans_archives(self):
        old = os.environ.get("RTC_AUDIT_MAX_BYTES")
        os.environ["RTC_AUDIT_MAX_BYTES"] = "1"
        try:
            stamps = [
                datetime.fromisoformat("2026-12-01T10:00:00+08:00"),
                datetime.fromisoformat("2026-12-01T10:01:00+08:00"),
                datetime.fromisoformat("2026-12-01T10:02:00+08:00"),
            ]
            for i, tag in enumerate(("first", "second", "third")):
                audit.record(
                    "plan",
                    "-",
                    actor=audit.ACTOR_PROGRAM,
                    source="plan",
                    new={"tag": tag},
                    ts=stamps[i],
                )
            archives = audit.archive_paths()
            self.assertEqual(len(archives), 2, "前两条应各触发一次压缩轮转")
            self.assertTrue(all(p.suffix == ".gz" for p in archives))
            self.assertEqual(len(self.read_lines()), 1, "当前文件只留最后一条")
            events = audit.read_events()
            self.assertEqual([e["new"]["tag"] for e in events], ["first", "second", "third"])
            with open(archives[0], "rb") as fh:
                self.assertEqual(fh.read(2), b"\x1f\x8b", "必须是 gzip 压缩分片")
        finally:
            if old is None:
                os.environ.pop("RTC_AUDIT_MAX_BYTES", None)
            else:
                os.environ["RTC_AUDIT_MAX_BYTES"] = old

    def test_rotation_failure_keeps_writing_current_file(self):
        old = os.environ.get("RTC_AUDIT_MAX_BYTES")
        os.environ["RTC_AUDIT_MAX_BYTES"] = "1"
        real_rotate = audit._rotate_locked

        def broken(_p, _stamp):
            raise OSError("disk full")

        audit._rotate_locked = broken
        try:
            audit.record("plan", "-", actor=audit.ACTOR_PROGRAM, source="plan", new={"n": 1})
            audit.record("plan", "-", actor=audit.ACTOR_PROGRAM, source="plan", new={"n": 2})
            self.assertEqual(len(self.read_lines()), 2, "轮转失败不能丢当前文件的行")
            self.assertEqual(audit.archive_paths(), [])
        finally:
            audit._rotate_locked = real_rotate
            if old is None:
                os.environ.pop("RTC_AUDIT_MAX_BYTES", None)
            else:
                os.environ["RTC_AUDIT_MAX_BYTES"] = old

    def test_unknown_actor_normalized_not_raised(self):
        audit.record("plan", "-", actor="external", source="plan", new={"rev": 1})
        e = audit.read_events()[0]
        self.assertEqual(e["actor"], "program")

    def test_write_failure_does_not_block_main_operation(self):
        # 把 state 路径压成一个普通文件：parent.mkdir 会失败，追加抛 OSError。
        blocker = self.ws / "state"
        shutil.rmtree(blocker)
        blocker.write_text("not-a-directory", encoding="utf-8")
        # record 必须自己接住异常，不向上抛。
        audit.record("plan", "-", actor=audit.ACTOR_PROGRAM, source="plan", new={"rev": 1})
        self.assertFalse(audit.audit_path().exists())

    def test_lock_conflict_does_not_block_main_operation(self):
        """审计锁冲突也必须止步于审计边界，不能把主操作带崩。"""
        real_lock = core._exclusive_file_lock

        def conflicting_lock(_path):
            raise core.Conflict("审计锁被并发占用")

        core._exclusive_file_lock = conflicting_lock
        try:
            audit.record("due", "wake", actor=audit.ACTOR_PROGRAM, source="due", new={"rev": 1})
        finally:
            core._exclusive_file_lock = real_lock
        self.assertEqual(self.read_lines(), [])

    def test_concurrent_multiprocess_append_no_torn_lines(self):
        env = dict(os.environ, RTC_WORKSPACE=str(self.ws), PYTHONIOENCODING="utf-8", RTC_TEST="1")
        procs = []
        code_dir = str(REPO / "code")
        for proc_idx in range(CONCURRENCY_PROCS):
            code = (
                f"import sys; sys.path.insert(0, r'{code_dir}');"
                "import rtc_audit as a;"
                f"[a.record('probe', 'win-{proc_idx}', actor='program', source='concurrency',"
                f" new={{'proc': {proc_idx}, 'i': i}}) for i in range({CONCURRENCY_PER_PROC})]"
            )
            procs.append(
                subprocess.Popen(
                    [sys.executable, "-c", code],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
            )
        for p in procs:
            p.wait()
            self.assertEqual(p.returncode, 0, p.stderr or p.stdout)
            p.stdout.close()
            p.stderr.close()

        events = audit.read_events()
        self.assertEqual(len(events), CONCURRENCY_PROCS * CONCURRENCY_PER_PROC)
        # 100% 可解析：read_events 已逐行 json.loads；再断言每条关键字段齐全。
        seen: set[tuple[int, int]] = set()
        for e in events:
            self.assertIn(e["action"], {"probe"})
            self.assertIsInstance(e["new"]["proc"], int)
            self.assertIsInstance(e["new"]["i"], int)
            seen.add((e["new"]["proc"], e["new"]["i"]))
        self.assertEqual(len(seen), CONCURRENCY_PROCS * CONCURRENCY_PER_PROC)

    def test_no_absolute_path_or_token_in_record(self):
        audit.record("add", "wake", actor=audit.ACTOR_USER, source="add-window", new={"id": "wake"})
        raw = audit.audit_path().read_text(encoding="utf-8")
        self.assertNotIn("C:\\", raw)
        self.assertNotIn("/home/", raw)
        self.assertNotIn("token", raw.lower())


RTC = REPO / "code" / "rtc.py"
FIXED_DATE = "2026-12-01"  # 周二：避开周末过滤，也避开周一的周报日


def _base_routine() -> dict:
    return {
        "version": 1,
        "timezone": "Asia/Shanghai",
        "tzOffset": "+08:00",
        "dateTypes": {"workday": [1, 2, 3, 4, 5], "weekend": [0, 6], "holidayOverrides": []},
        "alarmWindows": [
            {
                "id": "wake",
                "label": "起床",
                "start": "07:00",
                "end": "07:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["起了"],
            }
        ],
        "rollcalls": [],
        "phases": [],
    }


class AuditReplayCase(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-audit-replay-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()
        self.old_ws = core.WORKSPACE
        core.WORKSPACE = self.ws
        audit.core.WORKSPACE = self.ws
        self.routine = _base_routine()
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(self.routine, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def tearDown(self):
        core.WORKSPACE = self.old_ws
        audit.core.WORKSPACE = self.old_ws
        shutil.rmtree(self.ws, ignore_errors=True)

    def cli(self, *args: str, now: str | None = None) -> tuple[int, str, str]:
        env = dict(os.environ, RTC_WORKSPACE=str(self.ws), PYTHONIOENCODING="utf-8", RTC_TEST="1")
        cmd = [sys.executable, str(RTC), "--workspace", str(self.ws), *args]
        if now is not None:
            cmd += ["--now", now]
        p = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return p.returncode, p.stdout, p.stderr

    def read_state(self) -> dict:
        p = self.ws / "state" / "alarms.json"
        return json.loads(p.read_text(encoding="utf-8"))

    def read_routine(self) -> dict:
        p = self.ws / "rules" / "routines.json"
        return json.loads(p.read_text(encoding="utf-8"))

    def test_replay_state_matches_real_snapshot_field_by_field(self):
        # checkpoint 1：plan 生成账本
        rc, out, err = self.cli("plan", now=f"{FIXED_DATE}T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "")
        snap_plan = self.read_state()
        events = audit.read_events()
        rebuilt = audit.replay_state(events, at=f"{FIXED_DATE}T06:00:00+08:00")
        self.assertEqual(rebuilt, snap_plan, "plan 后回放必须与真实账本逐字段相等（含 rev）")

        # checkpoint 2：due 命中开火
        rc, out, err = self.cli("due", now=f"{FIXED_DATE}T07:00:00+08:00")
        self.assertEqual(rc, 0, err)
        snap_fire = self.read_state()
        events = audit.read_events()
        rebuilt = audit.replay_state(events, at=f"{FIXED_DATE}T07:00:00+08:00")
        self.assertEqual(rebuilt, snap_fire, "due-fire 后回放必须与真实账本逐字段相等（含 rev）")
        self.assertEqual(rebuilt["rev"], snap_fire["rev"])

        # checkpoint 3：ack 收口
        rc, out, err = self.cli(
            "ack", "--window", "wake", "--text", "起了", now=f"{FIXED_DATE}T07:05:00+08:00"
        )
        self.assertEqual(rc, 0, err)
        snap_ack = self.read_state()
        events = audit.read_events()
        rebuilt = audit.replay_state(events, at=f"{FIXED_DATE}T07:05:00+08:00")
        self.assertEqual(rebuilt, snap_ack, "ack 后回放必须与真实账本逐字段相等（含 rev）")
        self.assertEqual(rebuilt["rev"], snap_ack["rev"])

    def test_replay_cutoff_excludes_later_events(self):
        self.cli("plan", now=f"{FIXED_DATE}T06:00:00+08:00")
        self.cli("due", now=f"{FIXED_DATE}T07:00:00+08:00")
        self.cli("ack", "--window", "wake", "--text", "起了", now=f"{FIXED_DATE}T07:05:00+08:00")
        events = audit.read_events()
        # 只回放 plan 时点：窗口应还是 pending，fireCount 未消耗。
        rebuilt = audit.replay_state(events, at=f"{FIXED_DATE}T06:00:00+08:00")
        win = next(w for w in rebuilt["windows"] if w["id"] == "wake")
        self.assertEqual(win["state"], "pending")
        self.assertEqual(win["fireCount"], 0)

    def test_due_expiry_writes_audit_record(self):
        short = _base_routine()
        short["alarmWindows"][0]["end"] = "07:05"
        short["alarmWindows"][0]["expectFires"] = 2
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(short, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.cli("plan", now=f"{FIXED_DATE}T06:00:00+08:00")
        # 窗口 07:00–07:05，07:10 才跑 due → 整窗零触发，应标 never_fired 并留痕。
        rc, out, err = self.cli("due", now=f"{FIXED_DATE}T07:10:00+08:00")
        self.assertEqual(rc, 0, err)
        events = audit.read_events()
        missed = [e for e in events if e["action"] == "due-missed"]
        self.assertEqual(len(missed), 1)
        self.assertEqual(missed[0]["target"], "wake")
        self.assertEqual(missed[0]["actor"], "program")
        self.assertEqual(missed[0]["old"]["window"]["state"], "pending")
        self.assertEqual(missed[0]["new"]["window"]["state"], "never_fired")
        self.assertEqual(missed[0]["new"]["window"]["missedReason"], "window_expired")

    def test_mixed_expire_and_fire_records_both_and_replays(self):
        """同一 tick 里一个窗口过期、另一个开火：两条留痕都要有，回放要逐字段一致。"""
        mixed = _base_routine()
        mixed["alarmWindows"].insert(
            0,
            {
                "id": "early",
                "label": "早窗",
                "start": "06:00",
                "end": "06:10",
                "intervalMin": 10,
                "expectFires": 2,
                "ackHints": ["早"],
            },
        )
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(mixed, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.cli("plan", now=f"{FIXED_DATE}T06:00:00+08:00")
        rc, _, err = self.cli("due", now=f"{FIXED_DATE}T07:00:00+08:00")
        self.assertEqual(rc, 0, err)

        events = audit.read_events()
        actions = [e["action"] for e in events]
        self.assertIn("due-missed", actions, "过期窗口的已提交变更必须留痕")
        self.assertIn("due-fire", actions, "命中窗口的投递必须留痕")
        missed = [e for e in events if e["action"] == "due-missed"]
        self.assertEqual(len(missed), 1)
        self.assertEqual(missed[0]["target"], "early")

        actual = self.read_state()
        rebuilt = audit.replay_state(events, at=f"{FIXED_DATE}T07:00:00+08:00")
        self.assertEqual(rebuilt, actual, "混合 tick 后回放必须与真实账本逐字段相等（含 rev）")

    def test_replay_routine_rebuilds_window_definition(self):
        rc, out, err = self.cli(
            "add-window",
            "--id",
            "milk",
            "--label",
            "牛奶",
            "--start",
            "08:00",
            "--end",
            "08:10",
            "--interval",
            "5",
            "--ack",
            "好",
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "")
        routine = self.read_routine()
        events = audit.read_events()
        rebuilt = audit.replay_routine(events, base=self.routine)
        by_id = {w["id"]: w for w in rebuilt["alarmWindows"]}
        self.assertIn("milk", by_id)
        real = next(w for w in routine["alarmWindows"] if w["id"] == "milk")
        self.assertEqual(by_id["milk"], real)


def _expiry_with_pre_remind_routine() -> dict:
    """early 06:00–06:10 会过期；late 07:30 起、提前 30 分钟提醒 → 07:00 同一 tick 两件事。"""
    r = _base_routine()
    r["alarmWindows"] = [
        {
            "id": "early",
            "label": "早窗",
            "start": "06:00",
            "end": "06:10",
            "intervalMin": 10,
            "expectFires": 2,
            "ackHints": ["早"],
        },
        {
            "id": "late",
            "label": "晚窗",
            "start": "07:30",
            "end": "07:40",
            "intervalMin": 5,
            "expectFires": 3,
            "ackHints": ["晚"],
            "preRemind": "30m",
        },
    ]
    return r


# 回放的已知限制（不在本修复范围内修）：replay_state 用窗口快照 dict.update 合并，
# 表达不了「删键」。账本在 none/optional 过期、兜底窗口 delivered 等路径上删掉
# missedReason / missedAt，回放里这两个键会留作 null。所以回放与账本**不是**逐字节相等；
# 比对时只对账本顶层 windows 里这两个字段把「缺键」与「null」视为同一值，其余字段、
# 取值、嵌套与列表顺序原样比对。
_REPLAY_DELETION_FIELDS = ("missedReason", "missedAt")


def _replay_comparable(state: dict) -> dict:
    out = dict(state)
    windows = state.get("windows")
    if isinstance(windows, list):
        out["windows"] = [
            {k: v for k, v in w.items() if not (k in _REPLAY_DELETION_FIELDS and v is None)}
            if isinstance(w, dict)
            else w
            for w in windows
        ]
    return out


class ReplayComparableHelperCase(unittest.TestCase):
    """比对口径本身的单测：只放宽两个文档化字段的「缺键 ≡ null」。"""

    def pair(self, actual_win: dict, replay_win: dict) -> tuple[dict, dict]:
        base = {"rev": 3, "planDate": FIXED_DATE, "windows": []}
        a = dict(base, windows=[{"id": "w", "state": "delivered", **actual_win}])
        r = dict(base, windows=[{"id": "w", "state": "delivered", **replay_win}])
        return _replay_comparable(a), _replay_comparable(r)

    def test_documented_fields_absent_equals_null(self):
        a, r = self.pair({}, {"missedReason": None, "missedAt": None})
        self.assertEqual(a, r)

    def test_unrelated_null_vs_missing_still_mismatches(self):
        a, r = self.pair({}, {"lastFiredAt": None})
        self.assertNotEqual(a, r)
        a, r = self.pair({"ackText": None}, {})
        self.assertNotEqual(a, r)

    def test_non_null_documented_values_preserved_and_compared(self):
        a, r = self.pair({"missedReason": "window_expired"}, {"missedReason": "window_expired"})
        self.assertEqual(a["windows"][0]["missedReason"], "window_expired")
        self.assertEqual(a, r)
        a, r = self.pair({"missedReason": "window_expired"}, {"missedReason": "late_plan"})
        self.assertNotEqual(a, r)
        a, r = self.pair({"missedAt": "2026-12-01T07:00:00+08:00"}, {"missedAt": None})
        self.assertNotEqual(a, r)

    def test_scope_is_window_snapshots_only_and_order_kept(self):
        a = _replay_comparable({"missedReason": None, "windows": [{"id": "b"}, {"id": "a"}]})
        self.assertIn("missedReason", a, "顶层同名键不归一")
        self.assertEqual([w["id"] for w in a["windows"]], ["b", "a"])
        nested = {"windows": [{"id": "w", "checklist": [{"missedAt": None}]}]}
        self.assertEqual(_replay_comparable(nested), nested, "嵌套里的同名键不归一")
        self.assertNotEqual(
            _replay_comparable({"windows": [{"id": "a"}, {"id": "b"}]}),
            _replay_comparable({"windows": [{"id": "b"}, {"id": "a"}]}),
        )


class AuditExpiryOnPreRemindTickCase(unittest.TestCase):
    """提前提醒 tick 上同时发生的过期也必须留痕：回放的窗口状态要对得上账本。"""

    setUp_base = AuditReplayCase.setUp
    tearDown = AuditReplayCase.tearDown
    cli = AuditReplayCase.cli
    read_state = AuditReplayCase.read_state

    def setUp(self):
        self.setUp_base()
        self.write_routine(_expiry_with_pre_remind_routine())

    def write_routine(self, routine: dict) -> None:
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(routine, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def window(self, state: dict, wid: str) -> dict:
        return next(w for w in state["windows"] if w["id"] == wid)

    def events_at(self, ts: str) -> list[tuple[str, str]]:
        return [(e["action"], e["target"]) for e in audit.read_events() if e["ts"] == ts]

    def assert_replay_matches(self, at: str) -> dict:
        actual = self.read_state()
        rebuilt = audit.replay_state(audit.read_events(), at=at)
        for w in actual["windows"]:
            got = self.window(rebuilt, w["id"])
            self.assertEqual(got["state"], w["state"], f"{w['id']} 回放状态与账本不一致")
        # 见 _REPLAY_DELETION_FIELDS：只放宽 missedReason / missedAt 的「缺键 ≡ null」。
        self.assertEqual(
            _replay_comparable(rebuilt), _replay_comparable(actual), "回放必须与真实账本逐字段相等"
        )
        self.assertEqual(rebuilt["rev"], actual["rev"])
        return actual

    def test_expiry_and_pre_remind_in_one_tick_are_both_audited(self):
        self.cli("plan", now=f"{FIXED_DATE}T06:00:00+08:00")
        rc, out, err = self.cli("due", now=f"{FIXED_DATE}T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window(self.read_state(), "early")["state"], "ringing")

        tick = f"{FIXED_DATE}T07:00:00+08:00"
        rc, out, err = self.cli("due", now=tick)
        self.assertEqual(rc, 0, err)
        # 投递正文不变：只有 late 的提前提醒，过期的 early 不出声。
        self.assertEqual(out.strip().splitlines(), ["晚窗 —— 07:00（提前提醒：距开始还有 30 分钟）"])
        actual = self.assert_replay_matches(tick)
        self.assertEqual(self.window(actual, "early")["state"], "missed")
        self.assertEqual(self.window(actual, "early")["missedReason"], "window_expired")
        self.assertTrue(self.window(actual, "late")["preRemindFiredAt"])
        self.assertEqual(sorted(self.events_at(tick)), [("due-missed", "early"), ("due-pre-remind", "late")])
        missed = next(e for e in audit.read_events() if e["action"] == "due-missed")
        self.assertEqual(missed["old"]["window"]["state"], "ringing")
        self.assertEqual(missed["new"]["window"]["state"], "missed")
        self.assertEqual(missed["new"]["rev"], actual["rev"])

        # 下一 tick：early 已是终态，不得再记一条 due-missed。
        nxt = f"{FIXED_DATE}T07:05:00+08:00"
        rc, out, err = self.cli("due", now=nxt)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.events_at(nxt), [])
        self.assertEqual([e["action"] for e in audit.read_events()].count("due-missed"), 1)
        self.assert_replay_matches(nxt)

    def test_several_expiries_on_pre_remind_tick_each_audited(self):
        r = _expiry_with_pre_remind_routine()
        r["alarmWindows"].insert(
            1,
            {
                "id": "mid",
                "label": "中窗",
                "start": "06:20",
                "end": "06:30",
                "intervalMin": 10,
                "expectFires": 2,
                "ackHints": ["中"],
            },
        )
        self.write_routine(r)
        self.cli("plan", now=f"{FIXED_DATE}T06:00:00+08:00")
        self.cli("due", now=f"{FIXED_DATE}T06:00:00+08:00")  # early 响过；mid 一次都没响

        tick = f"{FIXED_DATE}T07:00:00+08:00"
        rc, out, err = self.cli("due", now=tick)
        self.assertEqual(rc, 0, err)
        self.assertIn("提前提醒", out)
        actual = self.assert_replay_matches(tick)
        self.assertEqual(self.window(actual, "early")["state"], "missed")
        self.assertEqual(self.window(actual, "mid")["state"], "never_fired")
        self.assertEqual(
            sorted(self.events_at(tick)),
            [("due-missed", "early"), ("due-missed", "mid"), ("due-pre-remind", "late")],
        )

    def test_conflict_on_pre_remind_tick_audits_nothing_then_retry_audits_once(self):
        self.cli("plan", now=f"{FIXED_DATE}T06:00:00+08:00")
        self.cli("due", now=f"{FIXED_DATE}T06:00:00+08:00")
        before = self.read_state()
        n_events = len(audit.read_events())

        tick = f"{FIXED_DATE}T07:00:00+08:00"
        old_ws = core.WORKSPACE
        core.set_workspace(self.ws)
        self.addCleanup(core.set_workspace, old_ws)
        orig = core.atomic_write

        def conflicting(path, data, expected_rev=None, expected_digest=None):
            if path == core.STATE:
                raise core.Conflict("injected: pre-remind tick conflict")
            return orig(path, data, expected_rev, expected_digest)

        core.atomic_write = conflicting
        try:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = core.cmd_due(argparse.Namespace(now=tick))
        finally:
            core.atomic_write = orig
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), "", "冲突 tick 不得投递")
        self.assertIn("写入冲突", err.getvalue())
        self.assertEqual(self.read_state(), before, "冲突那次账本不得变化")
        self.assertEqual(len(audit.read_events()), n_events, "没提交成功的变更不得留痕")

        # 重试成功：过期与提前提醒各记一次，回放与账本一致。
        rc, out, err = self.cli("due", now=tick)
        self.assertEqual(rc, 0, err)
        self.assertIn("提前提醒", out)
        self.assertEqual(sorted(self.events_at(tick)), [("due-missed", "early"), ("due-pre-remind", "late")])
        actual = self.assert_replay_matches(tick)
        self.assertEqual(self.window(actual, "early")["state"], "missed")

    def test_control_expiry_without_pre_remind_is_audited(self):
        r = _expiry_with_pre_remind_routine()
        del r["alarmWindows"][1]["preRemind"]
        self.write_routine(r)
        self.cli("plan", now=f"{FIXED_DATE}T06:00:00+08:00")
        self.cli("due", now=f"{FIXED_DATE}T06:00:00+08:00")
        tick = f"{FIXED_DATE}T07:00:00+08:00"
        rc, out, err = self.cli("due", now=tick)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "")
        self.assertEqual(self.events_at(tick), [("due-missed", "early")])
        actual = self.assert_replay_matches(tick)
        self.assertEqual(self.window(actual, "early")["state"], "missed")


def _expiry_with_ladder_routine(ladder: bool = True) -> dict:
    """early 07:00–07:10 会过期；draft 截止 12-02 20:00，36h 阶梯点 = 12-01 08:00 → 同一 tick。"""
    r = _base_routine()
    draft = {
        "id": "draft",
        "label": "写报告",
        "start": "20:00",
        "end": "20:15",
        "intervalMin": 5,
        "expectFires": 1,
        "ackHints": ["好了"],
        "dueDate": "2026-12-02",
        "validFrom": "2026-11-30",
        "validUntil": "2026-12-02",
    }
    if ladder:
        draft["ddlLadder"] = ["36h"]
    r["alarmWindows"] = [
        {
            "id": "early",
            "label": "早窗",
            "start": "07:00",
            "end": "07:10",
            "intervalMin": 10,
            "expectFires": 2,
            "ackHints": ["早"],
        },
        draft,
    ]
    return r


class AuditExpiryOnLadderTickCase(unittest.TestCase):
    """截止阶梯 tick 上同时提交的过期也必须留痕（与提前提醒共用同一段留痕循环）。"""

    setUp_base = AuditReplayCase.setUp
    tearDown = AuditReplayCase.tearDown
    cli = AuditReplayCase.cli
    read_state = AuditReplayCase.read_state
    write_routine = AuditExpiryOnPreRemindTickCase.write_routine
    window = AuditExpiryOnPreRemindTickCase.window
    events_at = AuditExpiryOnPreRemindTickCase.events_at
    assert_replay_matches = AuditExpiryOnPreRemindTickCase.assert_replay_matches

    TICK = f"{FIXED_DATE}T08:00:00+08:00"
    LADDER_LINE = "写报告 —— 08:00（截止前 36h 提醒）"

    def setUp(self):
        self.setUp_base()

    def prepare(self, ladder: bool = True) -> None:
        self.write_routine(_expiry_with_ladder_routine(ladder))
        rc, _, err = self.cli("plan", now=f"{FIXED_DATE}T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        rc, out, err = self.cli("due", now=f"{FIXED_DATE}T07:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("早窗", out)
        self.assertEqual(self.window(self.read_state(), "early")["state"], "ringing")

    def assert_tick_committed_once(self) -> dict:
        actual = self.assert_replay_matches(self.TICK)
        early, draft = self.window(actual, "early"), self.window(actual, "draft")
        self.assertEqual(early["state"], "missed")
        self.assertEqual(early["missedReason"], "window_expired")
        self.assertIn("36h", draft["ladderFired"])
        self.assertEqual(draft["fireCount"], 0, "非重叠阶梯不占常规槽")
        self.assertEqual(
            sorted(self.events_at(self.TICK)), [("due-ladder", "draft"), ("due-missed", "early")]
        )
        ladder = [e for e in audit.read_events() if e["action"] == "due-ladder"]
        self.assertEqual([e["reason"] for e in ladder], ["36h"])
        missed = [e for e in audit.read_events() if e["action"] == "due-missed"]
        self.assertEqual(len(missed), 1)
        self.assertEqual(missed[0]["old"]["window"]["state"], "ringing")
        self.assertEqual(missed[0]["new"]["window"]["state"], "missed")
        self.assertEqual(missed[0]["new"]["rev"], actual["rev"])
        return actual

    def test_expiry_and_ladder_in_one_tick_are_both_audited(self):
        self.prepare()
        rc, out, err = self.cli("due", now=self.TICK)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip().splitlines(), [self.LADDER_LINE], "只投阶梯提醒，过期不出声")
        self.assert_tick_committed_once()

        nxt = f"{FIXED_DATE}T08:05:00+08:00"
        rc, out, err = self.cli("due", now=nxt)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "", "阶梯点只响一次")
        self.assertEqual(self.events_at(nxt), [], "下一 tick 不得重复记过期或阶梯")
        self.assertEqual([e["action"] for e in audit.read_events()].count("due-missed"), 1)
        self.assert_replay_matches(nxt)

    def test_conflict_on_ladder_tick_audits_nothing_then_retry_audits_once(self):
        self.prepare()
        before = self.read_state()
        n_events = len(audit.read_events())
        old_ws = core.WORKSPACE
        core.set_workspace(self.ws)
        self.addCleanup(core.set_workspace, old_ws)
        orig = core.atomic_write

        def conflicting(path, data, expected_rev=None, expected_digest=None):
            if path == core.STATE:
                raise core.Conflict("injected: ladder tick conflict")
            return orig(path, data, expected_rev, expected_digest)

        core.atomic_write = conflicting
        try:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = core.cmd_due(argparse.Namespace(now=self.TICK))
        finally:
            core.atomic_write = orig
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), "", "冲突 tick 不得投递阶梯提醒")
        self.assertIn("写入冲突", err.getvalue())
        self.assertEqual(self.read_state(), before, "冲突那次账本不得变化")
        self.assertEqual(len(audit.read_events()), n_events, "没提交成功的变更不得留痕")

        rc, out, err = self.cli("due", now=self.TICK)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip().splitlines(), [self.LADDER_LINE])
        self.assert_tick_committed_once()

    def test_control_expiry_without_ladder_is_audited(self):
        self.prepare(ladder=False)
        rc, out, err = self.cli("due", now=self.TICK)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "")
        self.assertEqual(self.events_at(self.TICK), [("due-missed", "early")])
        actual = self.assert_replay_matches(self.TICK)
        self.assertEqual(self.window(actual, "early")["state"], "missed")
        self.assertNotIn("ladderFired", self.window(actual, "draft"))


class TestArchiveAndTimestampRegression(unittest.TestCase):
    """#367 轮转分片接线 / 备份 / 校验，#370 RFC 9557 时间戳回放。"""

    def setUp(self):
        import rtc_core as core

        self.ws = Path(tempfile.mkdtemp(prefix="rtc-audit-arc-"))
        (self.ws / "state").mkdir()
        self.old_ws = core.WORKSPACE
        core.WORKSPACE = self.ws
        self.core = core

    def tearDown(self):
        self.core.WORKSPACE = self.old_ws
        shutil.rmtree(self.ws, ignore_errors=True)

    def read_lines(self) -> list[str]:
        p = audit.audit_path()
        return p.read_text(encoding="utf-8").splitlines() if p.exists() else []

    def test_rotation_syncs_to_rtc_db_backup_and_verify(self):
        import rtc_archive as archive
        import rtc_db as state_db

        old = os.environ.get("RTC_AUDIT_MAX_BYTES")
        os.environ["RTC_AUDIT_MAX_BYTES"] = "1"
        try:
            stamps = [datetime.fromisoformat(f"2026-12-01T10:0{i}:00+08:00") for i in (0, 1, 2)]
            for i, tag in enumerate(("first", "second", "third")):
                audit.record(
                    "plan", "-", actor=audit.ACTOR_PROGRAM, source="plan", new={"tag": tag}, ts=stamps[i]
                )
            shards = audit.archive_paths()
            self.assertEqual(len(shards), 2)
            self.assertNotEqual(shards[0].name, shards[1].name, "同秒多次轮转也不能撞名")
            self.assertRegex(shards[0].name, r"audit-\d{8}T\d{6}-\d{6}-[0-9a-f]{8}\.jsonl\.gz")
            self.assertEqual(
                [r["new"]["tag"] for r in state_db.read_audit(self.ws)], ["first", "second", "third"]
            )
            self.assertEqual(
                [e["new"]["tag"] for e in audit.read_events()], ["first", "second", "third"]
            )
            member_rels = {rel for _, rel in archive._regular_members()}
            for shard in shards:
                self.assertIn(f"state/archive/{shard.name}", member_rels)
            report = lc.verify_stream(audit.audit_path(), lc.COMPONENT_AUDIT)
            self.assertTrue(report.ok, [d.message for d in report.defects])
            self.assertEqual(report.records, 3)
        finally:
            if old is None:
                os.environ.pop("RTC_AUDIT_MAX_BYTES", None)
            else:
                os.environ["RTC_AUDIT_MAX_BYTES"] = old

    def test_bad_gzip_shard_tolerated_by_read_events_and_verify(self):
        audit.record("plan", "-", actor=audit.ACTOR_PROGRAM, source="plan", new={"tag": "alive"})
        archive_dir = self.ws / "state" / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / "audit-20261201T100000-000009-deadbeef.jsonl.gz").write_bytes(b"not gzip")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            events = audit.read_events()
            report = lc.verify_stream(audit.audit_path(), lc.COMPONENT_AUDIT)
        self.assertEqual([e["new"]["tag"] for e in events], ["alive"])
        self.assertIn("archive-gzip", {d.code for d in report.defects})
        self.assertIn("分片", err.getvalue())

    def test_real_record_rfc9557_replay_and_diagnostic(self):
        from zoneinfo import ZoneInfo

        at = datetime(2026, 12, 21, 8, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        audit.record(
            "plan",
            "-",
            actor=audit.ACTOR_PROGRAM,
            source="plan",
            new={"version": 1, "rev": 3, "windows": [{"id": "wake", "state": "pending"}]},
            ts=at,
        )
        self.assertIn("[Asia/Shanghai]", self.read_lines()[0])
        events = audit.read_events()
        self.assertEqual(len(events), 1)
        # 用真实 record() 写出的 [IANA] 信封按时点回放，不得丢事件。
        rebuilt = audit.replay_state(events, at=at.isoformat())
        self.assertEqual(rebuilt["rev"], 3)
        self.assertEqual(rebuilt["windows"][0]["id"], "wake")
        bad = [dict(events[0], ts="not-a-timestamp")]
        with contextlib.redirect_stderr(io.StringIO()) as err:
            rebuilt_bad = audit.replay_state(bad, at=at.isoformat())
        self.assertEqual(rebuilt_bad["windows"], [])
        self.assertIn("无法解析", err.getvalue())


if __name__ == "__main__":
    unittest.main()
