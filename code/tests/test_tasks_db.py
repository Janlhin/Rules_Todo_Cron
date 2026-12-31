#!/usr/bin/env python3
"""任务清单 DB 真相回归：schema / 迁移对齐 / 命令面 / 幂等 / 审计 / 导出视图 / 注入摘要。

运行：
    python -m unittest discover -s code/tests -v
    python code/tests/test_tasks_db.py
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_tasks  # noqa: E402

# 受控锚点：日期相关用例全部按这个固定时刻分组，不读本机时钟 / 时区，避免跨日时间炸弹。
NOW = "2026-11-17T12:00:00+08:00"

RTC = REPO / "code" / "rtc.py"
ENV = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")

# 宿主既有 14 行：3 条 done + 1 条遗留 open + 10 条每日固定 open。
_HOST_DONE = [
    ("td-20261205-broadband", "取消宽带套餐或转移套餐", "2026-12-05", ""),
    ("td-20261205-edit-resume", "改简历", "2026-12-05", ""),
    ("td-20261205-phone-billing", "取消电话卡扣费业务", "2026-12-05", ""),
]
_HOST_LEGACY = ("td-20261207-1300-hyf", "与 hyf 交谈（13:00–14:00）", "2026-12-07", "13:00", "14:00", "")
_HOST_DAILY = [
    ("td-daily-adkm-test", "ADKM 实测与更新", "vibe coding"),
    ("td-daily-cs2", "CS2", "游戏技术精进"),
    ("td-daily-diet", "执行长期饮食计划", "生活"),
    ("td-daily-habit", "执行生活习惯改造计划", "生活"),
    ("td-daily-hsr", "崩铁", "游戏技术精进"),
    ("td-daily-job-hunt", "找工作", "生活"),
    ("td-daily-rtc-test", "RTC 实测与更新", "vibe coding"),
    ("td-daily-single-player", "单机游戏", "游戏技术精进"),
    ("td-daily-skills-tidy", "skills 整理", "vibe coding"),
    ("td-daily-zzz", "绝区零", "游戏技术精进"),
]

_HOST_MD = """# tasks

> 本文件由 `rtc tasks export` 从 `state/tasks.db` 生成；手工修改不会回写。
> 打勾请用 `rtc tasks done <id>`（会写库并进审计），不要直接改这里。

## Today（2026-12-18）

- [ ] td-20261217-bpt 处理 Blueprint 全部问题（32 open issue）
- [ ] td-20261217-gta6-prologue 看 GTA 6 序章剧情回顾
- [ ] td-20261218-gacha-export 导出抽卡记录
- [ ] td-20261217-sas 处理 Specs_And_Skills 全部问题（15 open issue）

## 遗留（早于今天，未完成）

- [ ] td-20261207-1300-hyf 与 hyf 交谈（13:00–14:00）（原定 12-07）

## 待安排（有日期）

（无）

## 待安排（没日期）

（无）

## 每日固定

（模板：`td-daily-slug` 跨日稳定，`tasks-prep` 每天生成当天实例）

- [ ] td-daily-adkm-test ADKM 实测与更新
- [ ] td-daily-cs2 CS2
- [ ] td-daily-diet 执行长期饮食计划
- [ ] td-daily-habit 执行生活习惯改造计划
- [ ] td-daily-hsr 崩铁
- [ ] td-daily-job-hunt 找工作
- [ ] td-daily-rtc-test RTC 实测与更新
- [ ] td-daily-single-player 单机游戏
- [ ] td-daily-skills-tidy skills 整理
- [ ] td-daily-zzz 绝区零
"""


class TasksCase(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-tasks-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def cli(self, *args: str) -> tuple[int, str, str]:
        cmd = [sys.executable, str(RTC), "--workspace", str(self.ws)] + list(args)
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=ENV)
        return p.returncode, p.stdout, p.stderr

    # 导出视图（#384）：只读缓存 state/export/tasks.md，不在工作区根。
    def export_md(self) -> Path:
        return self.ws / "state" / "export" / "tasks.md"

    def read_export(self) -> str:
        return self.export_md().read_text(encoding="utf-8")

    def write_export(self, text: str) -> None:
        """直接改写导出视图（模拟外部手改 / 坏文件）：先去掉只读位，非 root 环境才写得进去。"""
        md = self.export_md()
        md.parent.mkdir(parents=True, exist_ok=True)
        if md.exists():
            os.chmod(md, 0o644)
        md.write_text(text, encoding="utf-8")

    def remove_export(self) -> None:
        md = self.export_md()
        if md.exists():
            os.chmod(md, 0o644)
            md.unlink()

    def db(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.ws / "state" / "tasks.db")
        con.row_factory = sqlite3.Row
        return con

    def rows(self) -> list[dict]:
        if not (self.ws / "state" / "tasks.db").exists():
            return []
        con = self.db()
        try:
            return [dict(r) for r in con.execute("SELECT * FROM tasks ORDER BY id")]
        except sqlite3.Error:
            return []
        finally:
            con.close()

    def seed_host_db(self) -> None:
        """直接按宿主既有 14 行落库（3 done + 1 legacy + 10 daily）。"""
        con = self.db()
        con.execute(
            """CREATE TABLE IF NOT EXISTS tasks (
                 id TEXT PRIMARY KEY, title TEXT NOT NULL, due_date TEXT,
                 start_time TEXT, end_time TEXT, category TEXT NOT NULL DEFAULT '',
                 status TEXT NOT NULL CHECK (status IN ('open', 'done', 'skipped')),
                 done_ts TEXT, source TEXT NOT NULL DEFAULT 'tasks.md',
                 created_ts TEXT NOT NULL, updated_ts TEXT NOT NULL)"""
        )
        con.execute("CREATE INDEX IF NOT EXISTS idx_tasks_due ON tasks(due_date, status)")
        stamp = "2026-12-11T20:14:19+08:00"
        for tid, title, due, _cat in _HOST_DONE:
            con.execute(
                """INSERT INTO tasks (id,title,due_date,start_time,end_time,category,status,
                     done_ts,source,created_ts,updated_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (tid, title, due, None, None, "", "done", stamp, "tasks.md", stamp, stamp),
            )
        leg = _HOST_LEGACY
        con.execute(
            """INSERT INTO tasks (id,title,due_date,start_time,end_time,category,status,
                 done_ts,source,created_ts,updated_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (leg[0], leg[1], leg[2], leg[3], leg[4], leg[5], "open", None, "tasks.md", stamp, stamp),
        )
        for tid, title, cat in _HOST_DAILY:
            con.execute(
                """INSERT INTO tasks (id,title,due_date,start_time,end_time,category,status,
                     done_ts,source,created_ts,updated_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (tid, title, None, None, None, cat, "open", None, "tasks.md", stamp, stamp),
            )
        con.commit()
        con.close()

    def write_host_md(self) -> None:
        (self.ws / "tasks.md").write_text(_HOST_MD, encoding="utf-8")


class TestSchema(TasksCase):
    def test_fresh_db_matches_host_columns_and_index(self):
        rc, _, err = self.cli("tasks", "add", "--title", "示例任务", "--due", "2026-12-21")
        self.assertEqual(rc, 0, err)
        con = self.db()
        try:
            cols = {r[1]: r[2] for r in con.execute("PRAGMA table_info(tasks)")}
            self.assertEqual(
                set(cols),
                {
                    "id",
                    "title",
                    "due_date",
                    "start_time",
                    "end_time",
                    "category",
                    "status",
                    "done_ts",
                    "source",
                    "created_ts",
                    "updated_ts",
                },
            )
            indexes = [r[1] for r in con.execute("PRAGMA index_list(tasks)")]
            self.assertIn("idx_tasks_due", indexes)
            # 状态约束沿用宿主 CHECK。
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute(
                    "INSERT INTO tasks (id,title,status,source,created_ts,updated_ts) VALUES (?,?,?,?,?,?)",
                    ("td-bad", "坏状态", "nope", "x", "t", "t"),
                )
        finally:
            con.close()


class TestMigrationAlignment(TasksCase):
    def test_migrate_imports_missing_keeps_existing_no_duplicate(self):
        self.seed_host_db()
        self.write_host_md()
        rc, out, err = self.cli("tasks", "migrate")
        self.assertEqual(rc, 0, err)

        rows = self.rows()
        self.assertEqual(len(rows), 18, [r["id"] for r in rows])
        done = {r["id"]: r for r in rows if r["status"] == "done"}
        self.assertEqual(set(done), {x[0] for x in _HOST_DONE}, "3 条 done 必须保留")
        for tid, title, due, _ in _HOST_DONE:
            self.assertEqual(done[tid]["title"], title)
            self.assertEqual(done[tid]["due_date"], due)
        for tid in (
            "td-20261217-bpt",
            "td-20261217-gta6-prologue",
            "td-20261218-gacha-export",
            "td-20261217-sas",
        ):
            self.assertIn(tid, {r["id"] for r in rows}, "缺失的 Today 必须导入")
        daily = [r for r in rows if r["id"].startswith("td-daily-")]
        self.assertEqual(len(daily), 10)

        # 再跑一次幂等：不重复插入、不丢行。
        rc, _, err = self.cli("tasks", "migrate")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.rows()), 18)

    def test_migrate_dry_run_writes_nothing(self):
        self.write_host_md()
        rc, out, err = self.cli("tasks", "migrate", "--dry-run")
        self.assertEqual(rc, 0, err)
        self.assertIn("dry-run", out)
        self.assertFalse((self.ws / "state" / "tasks.db").exists(), "dry-run 不得建库")

    def test_migrate_missing_md_is_noop(self):
        rc, _, err = self.cli("tasks", "migrate")
        self.assertEqual(rc, 0, err)
        self.assertFalse((self.ws / "state" / "tasks.db").exists())

    def test_migrate_garbage_lines_ignored(self):
        (self.ws / "tasks.md").write_text(
            "# tasks\n\n## Today\n\n- [ ] 没有 id 的行\n- [x] td-20261220-ok 已完成项\n\n乱码行\n",
            encoding="utf-8",
        )
        rc, _, err = self.cli("tasks", "migrate")
        self.assertEqual(rc, 0, err)
        rows = self.rows()
        self.assertEqual([r["id"] for r in rows], ["td-20261220-ok"])
        self.assertEqual(rows[0]["status"], "done")


class TestCommandSurface(TasksCase):
    def test_add_list_show_export_done_undo_edit_delete(self):
        rc, _, err = self.cli(
            "tasks", "add", "--title", "交周报", "--due", "2026-12-21", "--category", "vibe coding"
        )
        self.assertEqual(rc, 0, err)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        tid = rows[0]["id"]

        rc, out, _ = self.cli("tasks", "list")
        self.assertIn("交周报", out)
        rc, out, _ = self.cli("tasks", "show", tid)
        self.assertIn("交周报", out)

        rc, _, err = self.cli("tasks", "done", tid)
        self.assertEqual(rc, 0, err)
        row = next(r for r in self.rows() if r["id"] == tid)
        self.assertEqual(row["status"], "done")
        self.assertTrue(row["done_ts"])

        rc, _, err = self.cli("tasks", "undo", tid)
        self.assertEqual(rc, 0, err)
        row = next(r for r in self.rows() if r["id"] == tid)
        self.assertEqual(row["status"], "open")
        self.assertIsNone(row["done_ts"])

        rc, _, err = self.cli(
            "tasks",
            "edit",
            tid,
            "--title",
            "交终版周报",
            "--due",
            "2026-12-22",
            "--start",
            "10:00",
            "--end",
            "10:30",
            "--category",
            "生活",
        )
        self.assertEqual(rc, 0, err)
        row = next(r for r in self.rows() if r["id"] == tid)
        self.assertEqual(row["title"], "交终版周报")
        self.assertEqual(row["due_date"], "2026-12-22")
        self.assertEqual(row["start_time"], "10:00")
        self.assertEqual(row["end_time"], "10:30")
        self.assertEqual(row["category"], "生活")

        rc, _, err = self.cli("tasks", "export")
        self.assertEqual(rc, 0, err)
        self.assertIn("交终版周报", self.read_export())

        rc, _, err = self.cli("tasks", "delete", tid)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.rows(), [])

    def test_not_found_exits_4(self):
        rc, _, err = self.cli("tasks", "done", "td-nope")
        self.assertEqual(rc, 4)
        rc, _, _ = self.cli("tasks", "undo", "td-nope")
        self.assertEqual(rc, 4)
        rc, _, _ = self.cli("tasks", "edit", "td-nope", "--title", "x")
        self.assertEqual(rc, 4)
        rc, _, _ = self.cli("tasks", "delete", "td-nope")
        self.assertEqual(rc, 4)

    def test_validation_exits_3_without_traceback(self):
        rc, out, err = self.cli("tasks", "add", "--title", "   ")
        self.assertEqual(rc, 3, out + err)
        self.assertNotIn("Traceback", out + err)
        rc, out, err = self.cli("tasks", "add", "--title", "坏日期", "--due", "2026-13-45")
        self.assertEqual(rc, 3, out + err)
        self.assertIn("日期看不懂", err)
        rc, out, err = self.cli("tasks", "add", "--title", "坏时刻", "--start", "25:99")
        self.assertEqual(rc, 3, out + err)
        self.assertEqual(self.rows(), [], "校验失败不得留半行")

    def test_edit_unchanged_is_noop(self):
        self.cli("tasks", "add", "--title", "不变", "--due", "2026-12-21")
        tid = self.rows()[0]["id"]
        rc, out, err = self.cli("tasks", "edit", tid, "--title", "不变")
        self.assertEqual(rc, 0, err)
        self.assertIn("无变化", out + err)


class TestIdempotency(TasksCase):
    def test_add_same_id_twice_no_duplicate(self):
        self.cli("tasks", "add", "--id", "td-20261221-again", "--title", "第一次")
        self.cli("tasks", "add", "--id", "td-20261221-again", "--title", "第二次")
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "第一次", "重复 add 不得覆盖既有行")

    def test_done_twice_keeps_first_done_ts(self):
        self.cli("tasks", "add", "--id", "td-20261221-d", "--title", "做完")
        self.cli("tasks", "done", "td-20261221-d")
        first = next(r for r in self.rows() if r["id"] == "td-20261221-d")["done_ts"]
        self.cli("tasks", "done", "td-20261221-d")
        second = next(r for r in self.rows() if r["id"] == "td-20261221-d")["done_ts"]
        self.assertEqual(first, second)

    def test_undo_twice_is_idempotent(self):
        self.cli("tasks", "add", "--id", "td-20261221-u", "--title", "撤销")
        self.cli("tasks", "undo", "td-20261221-u")
        rc, _, err = self.cli("tasks", "undo", "td-20261221-u")
        self.assertEqual(rc, 0, err)
        row = next(r for r in self.rows() if r["id"] == "td-20261221-u")
        self.assertEqual(row["status"], "open")
        self.assertIsNone(row["done_ts"])


class TestDoneTime(TasksCase):
    NOW_AFTERNOON = "2026-12-21T15:00:00+08:00"

    def _done_row(self, tid: str) -> dict:
        return next(r for r in self.rows() if r["id"] == tid)

    def test_done_defaults_to_past_scheduled_start(self):
        self.cli(
            "tasks",
            "add",
            "--id",
            "td-20261221-meet",
            "--title",
            "开会",
            "--due",
            "2026-12-21",
            "--start",
            "13:00",
            "--end",
            "14:00",
        )
        rc, _, err = self.cli("tasks", "done", "td-20261221-meet", "--now", "2026-12-21T15:30:00+08:00")
        self.assertEqual(rc, 0, err)
        row = self._done_row("td-20261221-meet")
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["done_ts"], "2026-12-21T13:00:00+08:00")
        self.assertEqual(row["updated_ts"], "2026-12-21T15:30:00+08:00")

    def test_done_uses_end_time_when_start_missing(self):
        self.cli(
            "tasks",
            "add",
            "--id",
            "td-20261221-deadline",
            "--title",
            "交材料",
            "--due",
            "2026-12-21",
            "--end",
            "14:00",
        )
        rc, _, err = self.cli("tasks", "done", "td-20261221-deadline", "--now", "2026-12-21T15:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self._done_row("td-20261221-deadline")["done_ts"], "2026-12-21T14:00:00+08:00")

    def test_done_falls_back_to_now_when_schedule_is_future_or_absent(self):
        self.cli(
            "tasks",
            "add",
            "--id",
            "td-20261221-later",
            "--title",
            "下午的事",
            "--due",
            "2026-12-21",
            "--start",
            "16:00",
        )
        self.cli(
            "tasks",
            "add",
            "--id",
            "td-20261221-untimed",
            "--title",
            "没时刻",
            "--due",
            "2026-12-21",
        )
        for tid in ("td-20261221-later", "td-20261221-untimed"):
            rc, _, err = self.cli("tasks", "done", tid, "--now", self.NOW_AFTERNOON)
            self.assertEqual(rc, 0, err)
            self.assertEqual(self._done_row(tid)["done_ts"], self.NOW_AFTERNOON)

    def test_done_at_accepts_hhmm_full_datetime_and_iso_offset(self):
        self.cli(
            "tasks",
            "add",
            "--id",
            "td-20261221-hhmm",
            "--title",
            "补时间",
            "--due",
            "2026-12-21",
            "--start",
            "13:00",
        )
        self.cli(
            "tasks",
            "add",
            "--id",
            "td-20261221-full",
            "--title",
            "补日期时间",
            "--due",
            "2026-12-21",
            "--start",
            "13:00",
        )
        self.cli(
            "tasks",
            "add",
            "--id",
            "td-20261221-offset",
            "--title",
            "带偏移",
            "--due",
            "2026-12-21",
            "--start",
            "13:00",
        )
        cases = [
            ("td-20261221-hhmm", "14:20", "2026-12-21T14:20:00+08:00"),
            ("td-20261221-full", "2026-12-20 16:05", "2026-12-20T16:05:00+08:00"),
            ("td-20261221-offset", "2026-12-20T16:05:30+00:00", "2026-12-21T00:05:30+08:00"),
        ]
        for tid, at, expected in cases:
            rc, _, err = self.cli("tasks", "done", tid, "--at", at, "--now", self.NOW_AFTERNOON)
            self.assertEqual(rc, 0, err)
            self.assertEqual(self._done_row(tid)["done_ts"], expected)

    def test_done_at_rejects_future_and_invalid_without_writing(self):
        self.cli("tasks", "add", "--id", "td-20261221-bad", "--title", "拒绝")
        for at in ("23:59", "25:99", "not-a-time"):
            rc, out, err = self.cli(
                "tasks", "done", "td-20261221-bad", "--at", at, "--now", self.NOW_AFTERNOON
            )
            self.assertEqual(rc, 3, out + err)
            self.assertNotIn("Traceback", out + err)
        row = self._done_row("td-20261221-bad")
        self.assertEqual(row["status"], "open")
        self.assertIsNone(row["done_ts"])

    def test_done_at_amends_done_task_while_plain_done_stays_idempotent(self):
        self.cli("tasks", "add", "--id", "td-20261221-amend", "--title", "更正")
        rc, _, err = self.cli("tasks", "done", "td-20261221-amend", "--now", self.NOW_AFTERNOON)
        self.assertEqual(rc, 0, err)
        rc, _, err = self.cli("tasks", "done", "td-20261221-amend", "--now", "2026-12-21T16:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self._done_row("td-20261221-amend")["done_ts"], self.NOW_AFTERNOON)

        rc, _, err = self.cli(
            "tasks", "done", "td-20261221-amend", "--at", "14:35", "--now", "2026-12-21T16:10:00+08:00"
        )
        self.assertEqual(rc, 0, err)
        row = self._done_row("td-20261221-amend")
        self.assertEqual(row["done_ts"], "2026-12-21T14:35:00+08:00")
        self.assertEqual(row["updated_ts"], "2026-12-21T16:10:00+08:00")

        rc, _, err = self.cli(
            "tasks", "done", "td-20261221-amend", "--at", "14:35", "--now", "2026-12-21T17:00:00+08:00"
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("已是完成态", err)
        row = self._done_row("td-20261221-amend")
        self.assertEqual(row["updated_ts"], "2026-12-21T16:10:00+08:00")

        events = [
            json.loads(x)
            for x in (self.ws / "state" / "audit.jsonl").read_text(encoding="utf-8").splitlines()
            if x.strip()
        ]
        done_events = [e for e in events if e["action"] == "tasks-done"]
        self.assertGreaterEqual(len(done_events), 2)
        self.assertEqual(done_events[-1]["new"]["done_ts_source"], "explicit")

    def test_edit_status_done_uses_same_default(self):
        self.cli(
            "tasks",
            "add",
            "--id",
            "td-20261221-edit",
            "--title",
            "编辑完成",
            "--due",
            "2026-12-21",
            "--start",
            "13:00",
        )
        rc, _, err = self.cli(
            "tasks", "edit", "td-20261221-edit", "--status", "done", "--now", self.NOW_AFTERNOON
        )
        self.assertEqual(rc, 0, err)
        row = self._done_row("td-20261221-edit")
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["done_ts"], "2026-12-21T13:00:00+08:00")


class TestAudit(TasksCase):
    def _audit(self) -> list[dict]:
        p = self.ws / "state" / "audit.jsonl"
        if not p.exists():
            return []
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]

    def test_writes_audit_records_with_source_tasks(self):
        self.cli("tasks", "add", "--id", "td-20261221-a", "--title", "审计")
        self.cli("tasks", "done", "td-20261221-a")
        self.cli("tasks", "undo", "td-20261221-a")
        events = self._audit()
        actions = [e["action"] for e in events]
        self.assertIn("tasks-add", actions)
        self.assertIn("tasks-done", actions)
        self.assertIn("tasks-undo", actions)
        for e in events:
            self.assertEqual(e["source"], "tasks")
            self.assertTrue(e["ts"])


class TestWorkspaceTaskDate(TasksCase):
    """同一瞬时在两个工作区跨年，宿主无论在哪个时区都能检出日期漂移。"""

    def check_day(self, zone, local_now):
        routine = {
            "version": 1,
            "alarmWindows": [],
            "dateTypes": {"workday": [1, 2, 3, 4, 5], "weekend": [0, 6], "holidayOverrides": []},
            **zone,
        }
        (self.ws / "rules" / "routines.json").write_text(json.dumps(routine), encoding="utf-8")
        instant = "2026-12-31T15:30:00Z"
        day = local_now[:10]
        compact = day.replace("-", "")
        for args in (
            ("add", "--title", "backlog"),
            ("add", "--title", "check", "--daily"),
            ("prep",),
        ):
            rc, _, err = self.cli("tasks", *args, "--now", instant)
            self.assertEqual(rc, 0, err)

        rows = {r["id"]: r["due_date"] for r in self.rows()}
        self.assertIn(f"td-{compact}-backlog", rows)
        self.assertIsNone(rows[f"td-{compact}-backlog"])
        self.assertEqual(rows[f"td-{compact}-daily-check"], day)
        self.assertIn(f"## Today（{day}）", self.read_export())
        rc, out, err = self.cli("status", "--context", "--now", local_now)
        self.assertEqual(rc, 0, err)
        self.assertIn("今天 1 条", out)

    def test_iana_zone(self):
        self.check_day({"timezone": "Asia/Tokyo"}, "2027-01-01T00:30:00+09:00")

    def test_legacy_fixed_offset(self):
        self.check_day({"tzOffset": "-05:00"}, "2026-12-31T10:30:00-05:00")


class TestExportView(TasksCase):
    def test_sections_render_and_done_skipped_omitted(self):
        # 日期全部按受控锚点 NOW 推导，不读本机时钟 / 时区。
        today = date(2026, 11, 17)
        legacy = (today - timedelta(days=14)).isoformat()
        future = (today + timedelta(days=4)).isoformat()
        self.cli(
            "tasks",
            "add",
            "--id",
            "td-today",
            "--title",
            "今天要动",
            "--due",
            today.isoformat(),
            "--now",
            NOW,
        )
        self.cli("tasks", "add", "--id", "td-legacy", "--title", "遗留一条", "--due", legacy, "--now", NOW)
        self.cli("tasks", "add", "--id", "td-future", "--title", "未来安排", "--due", future, "--now", NOW)
        self.cli("tasks", "add", "--id", "td-backlog", "--title", "没日期", "--now", NOW)
        self.cli("tasks", "add", "--id", "td-daily-demo", "--title", "每日示范", "--daily", "--now", NOW)
        self.cli("tasks", "done", "td-today", "--now", NOW)

        md = self.read_export()
        self.assertIn(f"## Today（{today.isoformat()}）", md)
        self.assertIn("## 遗留（早于今天，未完成）", md)
        self.assertIn("## 待安排（有日期）", md)
        self.assertIn("## 待安排（没日期）", md)
        self.assertIn("## 每日固定", md)
        self.assertIn("td-legacy", md)
        self.assertIn("td-future", md)
        self.assertIn("td-backlog", md)
        self.assertIn("td-daily-demo", md)
        self.assertNotIn("td-today", md, "done 项不进导出视图")

    def test_hand_edited_md_is_not_read_back(self):
        # 库为先：手工在 md 里塞一条库里没有的任务，migrate 之后不会回写库。
        self.seed_host_db()
        (self.ws / "tasks.md").write_text(
            "## Today\n\n- [ ] td-20261219-handedit 手改混进来的\n", encoding="utf-8"
        )
        rc, _, err = self.cli("tasks", "migrate")
        self.assertEqual(rc, 0, err)
        ids = {r["id"] for r in self.rows()}
        self.assertIn("td-20261219-handedit", ids, "迁移会把 md 缺失项导入")
        # 导出视图以库为准：再导出不会保留 md 里的手工措辞以外的副本。
        self.cli("tasks", "export")
        self.assertEqual(len([r for r in self.rows() if r["id"] == "td-20261219-handedit"]), 1)

    def test_done_removes_line_incrementally_and_marks_empty_section(self):
        self.cli(
            "tasks", "add", "--id", "td-today", "--title", "唯一今天", "--due", "2026-11-17", "--now", NOW
        )
        md_before = self.read_export()
        self.assertIn("td-today", md_before)
        rc, _, err = self.cli("tasks", "done", "td-today", "--now", NOW)
        self.assertEqual(rc, 0, err)
        md = self.read_export()
        self.assertNotIn("td-today", md)
        today_section = md.split("## Today（2026-11-17）")[1].split("## 遗留")[0]
        self.assertIn("（无）", today_section)

    def test_done_falls_back_when_tasks_md_missing(self):
        self.cli("tasks", "add", "--id", "td-today", "--title", "今天", "--due", "2026-11-17", "--now", NOW)
        self.remove_export()
        rc, _, err = self.cli("tasks", "done", "td-today", "--now", NOW)
        self.assertEqual(rc, 0, err)
        md = self.read_export()
        self.assertNotIn("td-today", md)
        self.assertIn("## Today（2026-11-17）", md)

    def test_done_falls_back_when_task_line_has_no_preceding_heading(self):
        self.cli("tasks", "add", "--id", "td-today", "--title", "今天", "--due", "2026-11-17", "--now", NOW)
        self.write_export(
            "# tasks\n"
            "\n"
            "- [ ] td-orphan 标题前的游离任务行\n"
            "\n"
            "## Today（2026-11-17）\n"
            "\n"
            "- [ ] td-today 今天\n",
        )
        rc, _, err = self.cli("tasks", "done", "td-today", "--now", NOW)
        self.assertEqual(rc, 0, err)
        md = self.read_export()
        self.assertIn("## Today（2026-11-17）", md)
        self.assertNotIn("td-today", md)
        self.assertIn("（无）", md.split("## Today（2026-11-17）")[1])

    def test_export_view_writers_are_serialized_and_use_distinct_temp_files(self):
        import contextlib
        import threading
        from concurrent.futures import ThreadPoolExecutor

        import rtc_clock
        import rtc_core as core
        import rtc_tasks as tasks

        self.cli("tasks", "add", "--id", "td-a", "--title", "A", "--due", "2026-11-17", "--now", NOW)
        self.cli("tasks", "add", "--id", "td-b", "--title", "B", "--due", "2026-11-17", "--now", NOW)
        md = self.export_md()

        orig_ws = core.WORKSPACE
        orig_now = rtc_clock._TEST_NOW
        orig_lock = core._exclusive_file_lock
        orig_replace = tasks.os.replace
        gate = threading.Event()
        locked = threading.Event()
        holding = threading.Event()
        inner_done = threading.Event()
        claim = threading.Lock()
        tmp_names: list[str] = []

        def record_replace(src, dst):
            tmp_names.append(Path(src).name)
            return orig_replace(src, dst)

        @contextlib.contextmanager
        def gated_lock(path):
            with claim:
                first = not locked.is_set()
                if first:
                    locked.set()
            with orig_lock(path):
                if first:
                    holding.set()
                    gate.wait(timeout=5)
                yield

        core.set_workspace(self.ws)
        rtc_clock.set_test_now(NOW, force=True)
        self.assertEqual(tasks.set_done("td-a"), "done")
        core._exclusive_file_lock = gated_lock
        tasks.os.replace = record_replace

        def inner():
            tasks.export_markdown()
            inner_done.set()

        expected = ""
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                outer = pool.submit(tasks._remove_export_line, "td-a")
                self.assertTrue(holding.wait(timeout=5))
                pool.submit(inner)
                self.assertFalse(inner_done.wait(timeout=0.05), "全量导出必须等增量写释放锁")
                gate.set()
                self.assertTrue(outer.result(timeout=5))
                self.assertTrue(inner_done.wait(timeout=5))
            expected = tasks.render_markdown()
        finally:
            gate.set()
            tasks.os.replace = orig_replace
            core._exclusive_file_lock = orig_lock
            rtc_clock._TEST_NOW = orig_now
            core.set_workspace(orig_ws)

        self.assertEqual(len(tmp_names), 2)
        self.assertEqual(len(set(tmp_names)), 2, "两次写不能共用临时文件名")
        self.assertTrue(all(name != "tasks.md.tmp" for name in tmp_names))
        self.assertEqual(list(md.parent.glob("*.tmp")), [])
        self.assertEqual(md.read_text(encoding="utf-8"), expected)


class TestReadonlyExportCache(TasksCase):
    """#384 第 5 条：导出视图挪到只读缓存 state/export/tasks.md，工作区根不再有 tasks.md。"""

    def test_export_goes_to_readonly_cache_not_workspace_root(self):
        rc, _, err = self.cli(
            "tasks", "add", "--id", "td-a", "--title", "写周报", "--due", "2026-11-17", "--now", NOW
        )
        self.assertEqual(rc, 0, err)
        md = self.export_md()
        self.assertTrue(md.is_file(), "导出视图必须落在 state/export/tasks.md")
        self.assertFalse((self.ws / "tasks.md").exists(), "工作区根不得再生成可手写的 tasks.md")
        self.assertIn("写周报", md.read_text(encoding="utf-8"))
        self.assertEqual(md.stat().st_mode & stat.S_IWRITE, 0, "导出视图必须置为只读")

    def test_reexport_overwrites_readonly_view_and_keeps_it_readonly(self):
        self.cli("tasks", "add", "--id", "td-a", "--title", "A", "--due", "2026-11-17", "--now", NOW)
        self.cli("tasks", "add", "--id", "td-b", "--title", "B", "--due", "2026-11-17", "--now", NOW)
        md = self.export_md()
        text = md.read_text(encoding="utf-8")
        self.assertIn("td-a", text)
        self.assertIn("td-b", text)
        self.assertEqual(md.stat().st_mode & stat.S_IWRITE, 0, "覆盖重写后仍要保持只读")
        # done 走增量导出（读旧视图再写回），只读文件上也要能正常工作。
        rc, _, err = self.cli("tasks", "done", "td-a", "--now", NOW)
        self.assertEqual(rc, 0, err)
        text = md.read_text(encoding="utf-8")
        self.assertNotIn("td-a", text)
        self.assertEqual(md.stat().st_mode & stat.S_IWRITE, 0)

    def test_legacy_root_md_warns_on_export_and_migrate_archives_it(self):
        legacy = self.ws / "tasks.md"
        legacy.write_text("## Today\n\n- [ ] td-20261117-legacy 旧清单里的一条\n", encoding="utf-8")
        rc, _, err = self.cli("tasks", "add", "--id", "td-new", "--title", "新任务", "--now", NOW)
        self.assertEqual(rc, 0, err)
        self.assertIn("旧的 tasks.md", err, "旧工作区根还有 tasks.md 时导出要提示去处")
        self.assertTrue(legacy.is_file(), "导出本身不擅自搬动旧文件")
        rc, _, err = self.cli("tasks", "migrate")
        self.assertEqual(rc, 0, err)
        self.assertIn("state/legacy/tasks.md", err)
        self.assertIn("td-20261117-legacy", {r["id"] for r in self.rows()})
        self.assertFalse(legacy.exists(), "迁移后工作区根不再留 tasks.md")
        archived = self.ws / "state" / "legacy" / "tasks.md"
        self.assertIn("td-20261117-legacy", archived.read_text(encoding="utf-8"))
        # 再跑 migrate 幂等：旧文件已归档，不重复导入、不报错。
        rc, _, err = self.cli("tasks", "migrate")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len([r for r in self.rows() if r["id"] == "td-20261117-legacy"]), 1)


class TestReadonlyExportCacheBoundaries(TasksCase):
    """PR #388 未覆盖的只读缓存边界：dry-run / 归档冲突 / 幂等 / 外部解锁 / 写失败回滚。"""

    def test_migrate_zero_candidates_keeps_legacy_unless_confirmed(self):
        legacy = self.ws / "tasks.md"
        hand_written = "# 我的手写清单\n\n1. 买菜\n2. 交电费\n"
        legacy.write_text(hand_written, encoding="utf-8")
        rc, out, err = self.cli("tasks", "migrate")
        self.assertEqual(rc, 0, err)
        self.assertIn("未解析出可导入的任务", err)
        self.assertIn("已保留原文件", err)
        self.assertEqual(legacy.read_text(encoding="utf-8"), hand_written, "0 候选时不得搬走旧根文件")
        self.assertFalse((self.ws / "state" / "legacy").exists())
        self.assertEqual(self.rows(), [])
        self.assertTrue(self.export_md().is_file())

        # 显式确认后才归档，且不写入新任务。
        rc, _, err = self.cli("tasks", "migrate", "--archive-legacy")
        self.assertEqual(rc, 0, err)
        self.assertFalse(legacy.exists())
        self.assertEqual(
            (self.ws / "state" / "legacy" / "tasks.md").read_text(encoding="utf-8"), hand_written
        )
        self.assertEqual(self.rows(), [])

    def test_migrate_with_candidates_imports_and_archives_normally(self):
        legacy = self.ws / "tasks.md"
        content = "## Today\n\n- [ ] td-20261117-new 旧清单新增\n"
        legacy.write_text(content, encoding="utf-8")
        rc, _, err = self.cli("tasks", "migrate")
        self.assertEqual(rc, 0, err)
        self.assertIn("已归档到", err)
        self.assertFalse(legacy.exists())
        self.assertEqual((self.ws / "state" / "legacy" / "tasks.md").read_text(encoding="utf-8"), content)
        self.assertEqual([r["id"] for r in self.rows()], ["td-20261117-new"])

    def test_migrate_dry_run_never_archives_or_writes(self):
        legacy = self.ws / "tasks.md"
        hand_edit = "# 用户手改的旧清单\n\n- [ ] td-20261117-dry 只在预演里出现\n"
        legacy.write_text(hand_edit, encoding="utf-8")
        rc, out, err = self.cli("tasks", "migrate", "--dry-run")
        self.assertEqual(rc, 0, err)
        self.assertIn("td-20261117-dry", out + err)
        self.assertNotIn("已归档", out + err)
        self.assertEqual(legacy.read_text(encoding="utf-8"), hand_edit, "dry-run 不得搬动或改写旧文件")
        self.assertFalse((self.ws / "state" / "legacy").exists())
        self.assertFalse(self.export_md().exists())
        self.assertEqual(self.rows(), [])

    def test_migrate_archive_collision_keeps_previous_archive(self):
        legacy_dir = self.ws / "state" / "legacy"
        legacy_dir.mkdir(parents=True)
        previous = legacy_dir / "tasks.md"
        previous.write_text("历史归档，不可覆盖\n", encoding="utf-8")
        legacy = self.ws / "tasks.md"
        legacy.write_text("## Today\n\n- [ ] td-20261117-collision 冲突归档\n", encoding="utf-8")
        rc, _, err = self.cli("tasks", "migrate")
        self.assertEqual(rc, 0, err)
        self.assertFalse(legacy.exists())
        self.assertEqual(previous.read_text(encoding="utf-8"), "历史归档，不可覆盖\n")
        archived = [p for p in legacy_dir.glob("tasks*.md") if p != previous]
        self.assertEqual(len(archived), 1, "冲突时应另存带时间戳的档案，不覆盖既有档案")
        self.assertIn("td-20261117-collision", archived[0].read_text(encoding="utf-8"))
        self.assertIn("td-20261117-collision", {r["id"] for r in self.rows()})

    def test_export_is_idempotent_and_never_overwrites_legacy_root_file(self):
        legacy = self.ws / "tasks.md"
        hand_edit = "# 用户手写的旧清单\n\n- [ ] td-20261117-hand 手改内容\n"
        legacy.write_text(hand_edit, encoding="utf-8")
        rc, _, err = self.cli("tasks", "add", "--id", "td-a", "--title", "新任务", "--now", NOW)
        self.assertEqual(rc, 0, err)
        self.assertIn("旧的 tasks.md", err)
        rc, _, err = self.cli("tasks", "export")
        self.assertEqual(rc, 0, err)
        first = self.read_export()
        self.assertEqual(self.export_md().stat().st_mode & stat.S_IWRITE, 0)
        for _ in range(2):
            rc, _, err = self.cli("tasks", "export")
            self.assertEqual(rc, 0, err)
            self.assertIn("旧的 tasks.md", err, "旧根文件未迁移前每次导出都要提示，且不擅自搬动")
            self.assertEqual(self.read_export(), first, "重复导出内容必须幂等")
            self.assertEqual(self.export_md().stat().st_mode & stat.S_IWRITE, 0)
            self.assertEqual(list(self.export_md().parent.glob("*.tmp")), [])
        self.assertEqual(legacy.read_text(encoding="utf-8"), hand_edit)

    def test_export_restores_readonly_when_cache_was_externally_unlocked(self):
        rc, _, err = self.cli("tasks", "add", "--id", "td-a", "--title", "A", "--now", NOW)
        self.assertEqual(rc, 0, err)
        md = self.export_md()
        os.chmod(md, 0o644)
        self.assertNotEqual(md.stat().st_mode & stat.S_IWRITE, 0)
        rc, _, err = self.cli("tasks", "export")
        self.assertEqual(rc, 0, err)
        self.assertEqual(md.stat().st_mode & stat.S_IWRITE, 0)

    def test_write_export_view_failure_keeps_readonly_and_cleans_tmp(self):
        rc, _, err = self.cli("tasks", "add", "--id", "td-a", "--title", "A", "--now", NOW)
        self.assertEqual(rc, 0, err)
        md = self.export_md()
        before = md.read_text(encoding="utf-8")
        with (
            patch("rtc_tasks.os.replace", side_effect=OSError("simulated replace failure")),
            self.assertRaises(OSError),
        ):
            rtc_tasks._write_export_view(md, "# 不应落盘\n")
        self.assertEqual(md.read_text(encoding="utf-8"), before, "替换失败不得破坏旧视图")
        self.assertEqual(md.stat().st_mode & stat.S_IWRITE, 0, "替换失败后旧视图仍需保持只读")
        self.assertEqual(list(md.parent.glob("*.tmp")), [], "替换失败必须清理临时文件")

    def test_migrate_keeps_existing_done_row_and_preserves_hand_edited_legacy(self):
        stamp = "2026-11-17T00:00:00+08:00"
        self.seed_host_db()
        con = self.db()
        con.execute(
            """INSERT INTO tasks (id, title, due_date, start_time, end_time, category, status,
                                  done_ts, source, created_ts, updated_ts)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "td-20261117-done",
                "旧库已完成",
                "2026-11-17",
                None,
                None,
                "",
                "done",
                stamp,
                "tasks.md",
                stamp,
                stamp,
            ),
        )
        con.commit()
        con.close()
        legacy = self.ws / "tasks.md"
        hand_edit = (
            "## Today\n\n- [x] td-20261117-done 旧库已完成（手改标题）\n- [ ] td-20261117-new 旧清单新增\n"
        )
        legacy.write_text(hand_edit, encoding="utf-8")
        rc, _, err = self.cli("tasks", "migrate")
        self.assertEqual(rc, 0, err)
        rows = {r["id"]: r for r in self.rows()}
        self.assertEqual(rows["td-20261117-done"]["status"], "done")
        self.assertEqual(rows["td-20261117-done"]["done_ts"], stamp, "不得覆盖既有完成记录")
        self.assertEqual(rows["td-20261117-done"]["title"], "旧库已完成")
        self.assertIn("td-20261117-new", rows)
        archived = self.ws / "state" / "legacy" / "tasks.md"
        self.assertEqual(archived.read_text(encoding="utf-8"), hand_edit, "手改旧清单应原样归档")


class TestPrep(TasksCase):
    def test_prep_idempotent_same_day_new_instance_next_day(self):
        self.cli("tasks", "add", "--id", "td-daily-meds", "--title", "吃药", "--daily")
        self.cli("tasks-prep", "--date", "2026-12-05")
        self.cli("tasks-prep", "--date", "2026-12-05")
        ids = [r["id"] for r in self.rows()]
        self.assertEqual(ids.count("td-20261205-daily-meds"), 1)
        self.cli("tasks-prep", "--date", "2026-12-06")
        ids = {r["id"] for r in self.rows()}
        self.assertIn("td-20261205-daily-meds", ids)
        self.assertIn("td-20261206-daily-meds", ids)

    def test_prep_skipped_template_not_materialized(self):
        self.cli("tasks", "add", "--id", "td-daily-meds", "--title", "吃药", "--daily")
        self.cli("tasks", "edit", "td-daily-meds", "--status", "skipped")
        rc, _, err = self.cli("tasks-prep", "--date", "2026-12-05")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("td-20261205-daily-meds", {r["id"] for r in self.rows()})

    def test_prep_days_pre_generates_today_and_tomorrow(self):
        self.cli("tasks", "add", "--id", "td-daily-meds", "--title", "吃药", "--daily")
        rc, _, err = self.cli("tasks", "prep", "--days", "2", "--now", NOW)
        self.assertEqual(rc, 0, err)
        ids = {r["id"] for r in self.rows()}
        self.assertIn("td-20261117-daily-meds", ids)
        self.assertIn("td-20261118-daily-meds", ids)
        # 幂等：重复 prep --days 2 不产生重复实例
        rc, _, err = self.cli("tasks", "prep", "--days", "2", "--now", NOW)
        self.assertEqual(rc, 0, err)
        daily_ids = [
            r["id"] for r in self.rows() if r["id"].startswith("td-2026") and "daily-meds" in r["id"]
        ]
        self.assertEqual(len(daily_ids), 2)
        # 兼容旧入口 tasks-prep 也支持 --days
        rc, _, err = self.cli("tasks-prep", "--days", "2")
        self.assertEqual(rc, 0, err)

    def test_prep_days_validation(self):
        rc, _, err = self.cli("tasks", "prep", "--days", "0", "--now", NOW)
        self.assertEqual(rc, 3, err)
        self.assertIn("--days", err)
        rc, _, err = self.cli("tasks", "prep", "--date", "2026-12-05", "--days", "2")
        self.assertEqual(rc, 3, err)
        self.assertIn("--date 与 --days", err)


class TestContextSummary(TasksCase):
    def test_status_context_reports_todo_counts(self):
        today = date(2026, 11, 17)
        legacy = (today - timedelta(days=14)).isoformat()
        self.cli(
            "tasks",
            "add",
            "--id",
            "td-today-c1",
            "--title",
            "待办一",
            "--due",
            today.isoformat(),
            "--now",
            NOW,
        )
        self.cli("tasks", "add", "--id", "td-legacy-c2", "--title", "遗留二", "--due", legacy, "--now", NOW)
        self.cli("tasks", "add", "--id", "td-daily-c3", "--title", "每日三", "--daily", "--now", NOW)
        rc, out, err = self.cli("status", "--context", "--now", NOW)
        self.assertEqual(rc, 0, err)
        self.assertIn("[RTC 待办]", out)
        self.assertIn("今天 1 条", out)
        self.assertIn("遗留 1 条", out)
        self.assertIn("每日固定 1 条", out)

    def test_context_missing_db_says_uninitialized(self):
        rc, out, err = self.cli("status", "--context")
        self.assertEqual(rc, 0, err)
        self.assertIn("任务库未初始化", out)


class TestTaskIdValidation(TasksCase):
    def test_bad_explicit_ids_rejected_exit_3(self):
        bad_ids = [
            "TD-20261221-upper",
            "td-20261221-中文",
            "td-20261221-under_score",
            "td-20261221-double--hyphen",
            "td-20261221-" + "a" * 31,
            "other-20261221-x",
        ]
        for tid in bad_ids:
            with self.subTest(task_id=tid):
                rc, _, err = self.cli("tasks", "add", "--id", tid, "--title", "坏 id")
                self.assertEqual(rc, 3, err)
                self.assertIn("任务 id", err)
                self.assertEqual(self.rows(), [], "校验失败不得留半行")

    def test_valid_ids_accepted(self):
        good_ids = ["td-20261221-ok", "td-20261221-1300-meet", "td-daily-meds", "td-legacy"]
        for tid in good_ids:
            with self.subTest(task_id=tid):
                rc, _, err = self.cli("tasks", "add", "--id", tid, "--title", "合规", "--now", NOW)
                self.assertEqual(rc, 0, err)

    def test_generated_id_from_slug_is_within_limit_and_fallback_valid(self):
        rc, _, err = self.cli("tasks", "add", "--title", "A" * 80, "--now", NOW)
        self.assertEqual(rc, 0, err)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertRegex(rows[0]["id"], r"^td-\d{8}-a{30}$")
        rc, _, err = self.cli("tasks", "add", "--title", "中文标题", "--now", NOW)
        self.assertEqual(rc, 0, err)
        ids = [r["id"] for r in self.rows()]
        self.assertTrue(any(re.fullmatch(r"td-\d{8}-task-[0-9a-f]{6}", tid) for tid in ids), ids)


class TestPrune(TasksCase):
    def test_prune_removes_old_done_and_skipped_keeps_recent_and_open(self):
        old = "2026-01-01T10:00:00+08:00"
        recent = "2026-11-10T10:00:00+08:00"
        self.cli("tasks", "add", "--id", "td-old-done", "--title", "旧完成", "--now", old)
        self.cli("tasks", "done", "td-old-done", "--now", old)
        self.cli("tasks", "add", "--id", "td-recent-done", "--title", "新完成", "--now", recent)
        self.cli("tasks", "done", "td-recent-done", "--now", recent)
        self.cli("tasks", "add", "--id", "td-old-open", "--title", "旧未完成", "--now", old)
        self.cli("tasks", "add", "--id", "td-old-skip", "--title", "旧跳过", "--now", old)
        self.cli("tasks", "edit", "td-old-skip", "--status", "skipped", "--now", old)

        rc, out, err = self.cli("tasks", "prune", "--older-than", "30", "--dry-run", "--now", NOW)
        self.assertEqual(rc, 0, err)
        self.assertIn("td-old-done", out)
        self.assertIn("td-old-skip", out)
        self.assertNotIn("td-recent-done", out)
        self.assertEqual(len(self.rows()), 4, "dry-run 不得删行")

        rc, _, err = self.cli("tasks", "prune", "--older-than", "30", "--now", NOW)
        self.assertEqual(rc, 0, err)
        ids = {r["id"] for r in self.rows()}
        self.assertNotIn("td-old-done", ids)
        self.assertNotIn("td-old-skip", ids)
        self.assertIn("td-recent-done", ids)
        self.assertIn("td-old-open", ids, "open 任务再旧也不能被 prune 删")
        actions = [
            json.loads(x)["action"]
            for x in (self.ws / "state" / "audit.jsonl").read_text(encoding="utf-8").splitlines()
            if x.strip()
        ]
        self.assertIn("tasks-prune", actions)

    def test_prune_requires_positive_older_than(self):
        rc, _, err = self.cli("tasks", "prune")
        self.assertEqual(rc, 3, err)
        rc, _, err = self.cli("tasks", "prune", "--older-than", "0")
        self.assertEqual(rc, 3, err)

    def test_prune_audit_lines_bounded_for_many_victims(self):
        stamp = "2026-01-01T10:00:00+08:00"
        expected = {f"td-old-{i:04d}" for i in range(1500)}
        con = self.db()
        con.execute(
            """CREATE TABLE IF NOT EXISTS tasks (
                 id TEXT PRIMARY KEY, title TEXT NOT NULL, due_date TEXT,
                 start_time TEXT, end_time TEXT, category TEXT NOT NULL DEFAULT '',
                 status TEXT NOT NULL CHECK (status IN ('open', 'done', 'skipped')),
                 done_ts TEXT, source TEXT NOT NULL DEFAULT 'tasks.md',
                 created_ts TEXT NOT NULL, updated_ts TEXT NOT NULL)"""
        )
        con.executemany(
            """INSERT INTO tasks (id,title,due_date,start_time,end_time,category,status,
                 done_ts,source,created_ts,updated_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (tid, "旧完成", "2026-01-01", None, None, "", "done", stamp, "tasks.md", stamp, stamp)
                for tid in sorted(expected)
            ],
        )
        con.commit()
        con.close()

        rc, _, err = self.cli("tasks", "prune", "--older-than", "30", "--now", NOW)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.rows(), [])

        raw_lines = (self.ws / "state" / "audit.jsonl").read_bytes().splitlines()
        self.assertTrue(raw_lines)
        self.assertLessEqual(max(len(line) for line in raw_lines), 16384, "单条审计行必须有大小上界")
        events = [json.loads(line) for line in raw_lines if line.strip()]
        prune_events = [e for e in events if e["action"] == "tasks-prune"]
        self.assertTrue(prune_events)
        recorded = {task["id"] for e in prune_events for task in (e.get("old") or {}).get("tasks") or []}
        self.assertEqual(recorded, expected, "清理的每条任务都必须留下可追溯记录")
        self.assertEqual(sum(e["old"]["count"] for e in prune_events), len(expected))

    def test_prune_rechecks_status_after_write_lock(self):
        from unittest import mock  # noqa: PLC0415

        import rtc_clock  # noqa: PLC0415
        import rtc_core  # noqa: PLC0415
        import rtc_db  # noqa: PLC0415
        import rtc_tasks  # noqa: PLC0415

        old = "2026-01-01T10:00:00+08:00"
        self.cli("tasks", "add", "--id", "td-old-done", "--title", "旧完成", "--now", old)
        self.cli("tasks", "done", "td-old-done", "--now", old)
        self.cli("tasks", "add", "--id", "td-old-skip", "--title", "旧跳过", "--now", old)
        self.cli("tasks", "edit", "td-old-skip", "--status", "skipped", "--now", old)

        prev_workspace = rtc_core.WORKSPACE
        rtc_core.set_workspace(self.ws)
        rtc_clock.set_test_now(NOW, force=True)
        try:
            orig_connect = rtc_tasks._connect_write

            def racing_connect():
                # 模拟并发 tasks undo 先拿到写锁，把旧 done 恢复成 open。
                other = rtc_db.tasks_write_connection(rtc_core.WORKSPACE)
                try:
                    other.execute("BEGIN IMMEDIATE")
                    other.execute(
                        "UPDATE tasks SET status = 'open', done_ts = NULL WHERE id = ?",
                        ("td-old-done",),
                    )
                    other.commit()
                finally:
                    other.close()
                return orig_connect()

            with mock.patch.object(rtc_tasks, "_connect_write", side_effect=racing_connect):
                victims = rtc_tasks.prune_tasks(30)
            self.assertEqual([v["id"] for v in victims], ["td-old-skip"])
            ids = {r["id"] for r in self.rows()}
            self.assertIn("td-old-done", ids, "写锁前恢复 open 的任务不得被删除")
            self.assertNotIn("td-old-skip", ids)
        finally:
            rtc_clock.set_test_now(None, force=True)
            rtc_core.set_workspace(prev_workspace)

    def test_prune_audit_failure_is_visible(self):
        from unittest import mock  # noqa: PLC0415

        import rtc_audit  # noqa: PLC0415
        import rtc_clock  # noqa: PLC0415
        import rtc_core  # noqa: PLC0415
        import rtc_tasks  # noqa: PLC0415

        old = "2026-01-01T10:00:00+08:00"
        self.cli("tasks", "add", "--id", "td-old-done", "--title", "旧完成", "--now", old)
        self.cli("tasks", "done", "td-old-done", "--now", old)

        prev_workspace = rtc_core.WORKSPACE
        rtc_core.set_workspace(self.ws)
        rtc_clock.set_test_now(NOW, force=True)
        try:
            with (
                mock.patch.object(rtc_audit, "_append_line", side_effect=OSError("audit down")),
                self.assertRaises(rtc_core.Validation),
            ):
                rtc_tasks.prune_tasks(30)
        finally:
            rtc_clock.set_test_now(None, force=True)
            rtc_core.set_workspace(prev_workspace)


class TestVtodoExport(TasksCase):
    def _seed(self):
        self.cli(
            "tasks",
            "add",
            "--id",
            "td-meet",
            "--title",
            "交周报",
            "--due",
            "2026-12-21",
            "--category",
            "工作",
            "--now",
            NOW,
        )
        self.cli("tasks", "add", "--id", "td-done-task", "--title", "已完成", "--now", NOW)
        self.cli("tasks", "done", "td-done-task", "--now", NOW)
        self.cli("tasks", "add", "--id", "td-skip-task", "--title", "跳过项", "--now", NOW)
        self.cli("tasks", "edit", "td-skip-task", "--status", "skipped", "--now", NOW)
        self.cli("tasks", "add", "--id", "td-daily-meds", "--title", "吃药", "--daily", "--now", NOW)
        self.cli("tasks", "prep", "--date", "2026-12-21", "--now", NOW)

    def test_export_ics_writes_vtodo_file(self):
        self._seed()
        out_path = self.ws / "out-tasks.ics"
        rc, _, err = self.cli("tasks", "export", "--ics", str(out_path))
        self.assertEqual(rc, 0, err)
        raw = out_path.read_bytes()
        self.assertTrue(raw.endswith(b"\r\n"))
        text = raw.decode("utf-8")
        self.assertIn("BEGIN:VCALENDAR\r\n", text)
        self.assertIn("BEGIN:VTODO\r\n", text)
        self.assertIn("UID:td-meet@rtc-kit\r\n", text)
        self.assertIn("SUMMARY:交周报\r\n", text)
        self.assertIn("STATUS:NEEDS-ACTION\r\n", text)
        self.assertIn("DUE;VALUE=DATE:20261221\r\n", text)
        self.assertIn("CATEGORIES:工作\r\n", text)
        self.assertIn("UID:td-done-task@rtc-kit\r\n", text)
        self.assertIn("STATUS:COMPLETED\r\n", text)
        self.assertIn("COMPLETED:20261117T040000Z\r\n", text)
        self.assertIn("UID:td-skip-task@rtc-kit\r\n", text)
        self.assertIn("STATUS:CANCELLED\r\n", text)
        self.assertIn("UID:td-daily-meds@rtc-kit\r\n", text)
        self.assertIn("RRULE:FREQ=DAILY\r\n", text)
        self.assertNotIn("td-20261221-daily-meds", text, "已有模板的当天实例不重复导出")
        for line in text.split("\r\n"):
            self.assertLessEqual(len(line.encode("utf-8")), 75, "RFC 5545 75 octet 折行")

    def test_export_ics_stdout_when_no_path(self):
        self._seed()
        cmd = [sys.executable, str(RTC), "--workspace", str(self.ws), "tasks", "export", "--ics"]
        p = subprocess.run(cmd, capture_output=True, env=ENV)
        self.assertEqual(p.returncode, 0, p.stderr.decode("utf-8", "replace"))
        self.assertNotIn(b"\r\r\n", p.stdout, "Windows 文本层不得把 CRLF 再翻译成 \\r\\r\\n")
        self.assertTrue(p.stdout.endswith(b"\r\n"))
        text = p.stdout.decode("utf-8")
        self.assertIn("BEGIN:VCALENDAR\r\n", text)
        self.assertIn("BEGIN:VTODO\r\n", text)
        self.assertIn("SUMMARY:交周报\r\n", text)

    def test_export_ics_escapes_control_chars_in_title(self):
        self.cli("tasks", "add", "--id", "td-cr", "--title", "第一行\r第二行", "--now", NOW)
        out_path = self.ws / "cr.ics"
        rc, _, err = self.cli("tasks", "export", "--ics", str(out_path))
        self.assertEqual(rc, 0, err)
        raw = out_path.read_bytes()
        self.assertIn(
            b"SUMMARY:\xe7\xac\xac\xe4\xb8\x80\xe8\xa1\x8c\\n\xe7\xac\xac\xe4\xba\x8c\xe8\xa1\x8c\r\n", raw
        )
        self.assertNotIn(b"\r\r\n", raw)

    def test_export_without_ics_still_writes_tasks_md(self):
        self._seed()
        out_path = self.ws / "out-tasks.ics"
        rc, _, err = self.cli("tasks", "export")
        self.assertEqual(rc, 0, err)
        self.assertFalse(out_path.exists())
        self.assertIn("交周报", self.read_export())


class TestMirrorAtomicity(TasksCase):
    """#366：镜像重建必须持有 rtc.db 写锁覆盖「读快照 → 建镜像 → 打指纹」。"""

    def setUp(self):
        import rtc_core as core
        import rtc_db as state_db

        super().setUp()
        self.core = core
        self.state_db = state_db
        self.old_ws = getattr(core, "WORKSPACE", None)
        core.WORKSPACE = self.ws

    def tearDown(self):
        self.core.WORKSPACE = self.old_ws
        shutil.rmtree(self.ws, ignore_errors=True)

    def _insert(self, tid: str, title: str) -> None:
        con = self.state_db.tasks_write_connection(self.ws)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "INSERT OR REPLACE INTO tasks(id, title, status, source, created_ts, updated_ts) "
                "VALUES(?,?,?,?,?,?)",
                (tid, title, "open", "tasks.md", NOW, NOW),
            )
            con.execute("COMMIT")
        finally:
            con.close()

    def test_mirror_tasks_holds_write_lock_across_rebuild(self):
        from unittest.mock import patch

        self._insert("td-first", "第一条")
        observed: list[str] = []
        real_write = self.state_db._sqlite_mirror_write

        def probe(path: Path, builder: object) -> None:
            # 临界区内另一连接试图写 rtc.db：若未持锁会立即成功并造成快照交错。
            other = sqlite3.connect(self.state_db.db_path(self.ws), timeout=0.2)
            try:
                other.execute("BEGIN IMMEDIATE")
                observed.append("acquired")
                other.execute("COMMIT")
            except sqlite3.OperationalError:
                observed.append("locked")
            finally:
                other.close()
            real_write(path, builder)

        with patch.object(self.state_db, "_sqlite_mirror_write", probe):
            self.state_db.mirror_tasks(self.ws)
        self.assertEqual(observed, ["locked"], "镜像重建期间必须持有 rtc.db 写锁")

        self._insert("td-second", "第二条")
        self.state_db.mirror_tasks(self.ws)
        titles = {r["title"] for r in self.rows()}
        self.assertEqual(titles, {"第一条", "第二条"})
        con = self.state_db.connect(self.ws)
        try:
            assert con is not None
            self.assertFalse(
                self.state_db._mirror_changed(con, self.state_db.TASKS_REL, self.ws / "state/tasks.db")
            )
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
