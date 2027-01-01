#!/usr/bin/env python3
"""install.py 的接地契约。

装出来的技能文本必须是「可直接照着跑」的：

- 路径类占位符（`{{CODE_DIR}}` / `{{WORKSPACE_DIR}}` / `{{STATE_DIR}}` / `{{RULES_DIR}}`）全部填死；
- Windows 上不留混斜线路径（`C:\\x\\scripts/rtc.py` 这类）；
- 仓库里的技能**全部**装上（只装一个等于让模型手上只有一份能用的说明书）；
- 用户填的占位符（`{{DATE_COMPACT}}` 之类）安装器不猜，只提示。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from datetime import datetime
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
import install  # noqa: E402


class TestSubstituteSkill(unittest.TestCase):
    def setUp(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-ins-"))
        self.code = base / "scripts"
        self.ws = base / "ws"

    def test_path_placeholders_all_filled(self):
        for key in ("{{CODE_DIR}}", "{{WORKSPACE_DIR}}", "{{STATE_DIR}}", "{{RULES_DIR}}"):
            out = install.substitute_skill(key, self.code, self.ws)
            self.assertEqual(install.remaining_placeholders(out), [], f"{key} 未被填死")

    def test_no_mixed_separators(self):
        out = install.substitute_skill(
            "python {{CODE_DIR}}/rtc.py --workspace {{WORKSPACE_DIR}} ack", self.code, self.ws
        )
        # 「混斜线」= 出现了非本平台分隔符；POSIX 上 / 本来就是对的，不能反过来断言
        wrong = "/" if os.sep == "\\" else "\\"
        self.assertNotIn(str(self.code) + wrong, out, "拼出了混斜线路径")
        self.assertNotIn(str(self.ws) + wrong, out)
        self.assertIn(str(self.code) + os.sep + "rtc.py", out)

    def test_user_fill_placeholders_are_only_reported(self):
        out = install.substitute_skill("td-{{DATE_COMPACT}}-a", self.code, self.ws)
        self.assertEqual(
            install.remaining_placeholders(out), ["{{DATE_COMPACT}}"], "安装器不该替用户猜日期这类值"
        )


class TestInstallRun(unittest.TestCase):
    def setUp(self):
        # 安装器默认会挑 D:/E: 当备份盘；单测里必须隔离，不能往真实盘写。
        self._drive_patch = mock.patch.object(install, "backup_targets_for", return_value=[])
        self._drive_patch.start()
        self.addCleanup(self._drive_patch.stop)

    def test_rejects_bad_tz_offset(self):
        """--tz-offset 必须形如 ±HH:MM 且在 ±14:00 内，坏值在写任何文件前拒绝。"""
        base = Path(tempfile.mkdtemp(prefix="rtc-badtz-"))
        for bad in ("8:00", "+8:00", "+15:00", "+14:30", "+08:60", "0800"):
            with self.subTest(bad=bad):
                args = Namespace(
                    workspace=str(base / "ws"),
                    harness_scripts_dir=str(base / "scripts"),
                    harness_skills_dir=str(base / "skills"),
                    code_src=None,
                    tz_offset=bad,
                    dry_run=False,
                    setup_cron=False,
                )
                err = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    rc = install.run(args)
                self.assertEqual(rc, 3, bad)
                self.assertIn("tz-offset", err.getvalue())
        self.assertFalse((base / "ws").exists(), "坏参数不该留下半装的工作区")

    def test_installs_every_skill(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-run-"))
        args = Namespace(
            workspace=str(base / "ws"),
            harness_scripts_dir=str(base / "scripts"),
            harness_skills_dir=str(base / "skills"),
            code_src=None,
            tz_offset="+08:00",
            dry_run=False,
            setup_cron=False,
            no_ics=False,
            no_git=False,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            rc = install.run(args)
        self.assertEqual(rc, 0)

        expected = sorted(p.parent.name for p in (REPO / "skills").glob("*/SKILL.md"))
        written = sorted(p.parent.name for p in (base / "skills" / "rtc").glob("*/SKILL.md"))
        self.assertEqual(written, expected, "仓库里的技能应当全部装上")

        alarm = (base / "skills" / "rtc" / "alarm-clock" / "SKILL.md").read_text(encoding="utf-8")
        self.assertEqual(install.remaining_placeholders(alarm), [], "alarm-clock 不该留任何占位符")
        wrong = "/" if os.sep == "\\" else "\\"
        self.assertNotIn(str(base / "scripts") + wrong, alarm, "装出来的技能里不该有混斜线路径")

        routine = base / "ws" / "rules" / "routines.json"
        self.assertTrue(routine.is_file(), "工作区应当有可运行的初始 routines.json")

    def test_copies_every_code_module(self):
        """拷贝清单不能手写：新增模块必须自动跟上。

        `rtc_ics.py` 就漏过一次——仓库里有、测试里过、装到宿主却没有，
        宿主的 `ics` 命令直接不存在。清单改成按 `code/*.py` 枚举之后，
        这个断言就是那次的回归测试。
        """
        base = Path(tempfile.mkdtemp(prefix="rtc-mod-"))
        args = Namespace(
            workspace=str(base / "ws"),
            harness_scripts_dir=str(base / "scripts"),
            harness_skills_dir=str(base / "skills"),
            code_src=None,
            tz_offset="+08:00",
            dry_run=False,
            setup_cron=False,
            no_ics=False,
            no_git=False,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            rc = install.run(args)
        self.assertEqual(rc, 0)

        expected = sorted(p.name for p in (REPO / "code").glob("*.py"))
        landed = sorted(p.name for p in (base / "scripts").glob("*") if p.is_file())
        self.assertEqual(landed, expected, "code/ 下的每个模块都该进宿主的 scripts 目录")

    def test_skills_are_nested_under_category(self):
        """D-01：宿主按父目录识别技能；平铺写等于装上了却看不见。"""
        base = Path(tempfile.mkdtemp(prefix="rtc-cat-"))
        args = Namespace(
            workspace=str(base / "ws"),
            harness_scripts_dir=str(base / "scripts"),
            harness_skills_dir=str(base / "skills"),
            code_src=None,
            tz_offset="+08:00",
            dry_run=False,
            setup_cron=False,
            no_ics=False,
            no_git=False,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            install.run(args)
        self.assertTrue(
            (base / "skills" / "rtc" / "alarm-clock" / "SKILL.md").is_file(),
            "技能必须落在 skills/<类别>/<技能>/ 下",
        )
        self.assertFalse((base / "skills" / "alarm-clock").exists(), "不该再平铺一份到 skills/<技能>/")

    def test_guard_covers_timetable_not_just_ledger(self):
        """#81：守则只封 alarms.json，等于门卫只拦后门、前门大敞。

        事故形态：模型看到「禁止手改 alarms.json」，反推出 routines.json 可以手改，
        于是把日期拼进 `--start`，三条提醒静默失效。部署版文本必须两扇门都封。
        """
        base = Path(tempfile.mkdtemp(prefix="rtc-guard-"))
        args = Namespace(
            workspace=str(base / "ws"),
            harness_scripts_dir=str(base / "scripts"),
            harness_skills_dir=str(base / "skills"),
            code_src=None,
            tz_offset="+08:00",
            dry_run=False,
            setup_cron=False,
            no_ics=False,
            no_git=False,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            rc = install.run(args)
        self.assertEqual(rc, 0)

        alarm = (base / "skills" / "rtc" / "alarm-clock" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("rules/routines.json", alarm, "部署版技能必须封住时刻表")
        self.assertIn("不要自己拼 JSON", alarm, "命令表达不了时要停下来问，不是自己补文件")

        agents = (base / "ws" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("rules/routines.json", agents, "AGENTS.md 红线也要封时刻表")
        self.assertIn("命令覆盖不到", agents, "缺参数的正向规则要装到工作区里")

    def test_flat_layout_is_opt_in(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-flat-"))
        args = Namespace(
            workspace=str(base / "ws"),
            harness_scripts_dir=str(base / "scripts"),
            harness_skills_dir=str(base / "skills"),
            code_src=None,
            tz_offset="+08:00",
            dry_run=False,
            setup_cron=False,
            skills_category="",
        )
        with contextlib.redirect_stdout(io.StringIO()):
            install.run(args)
        self.assertTrue(
            (base / "skills" / "alarm-clock" / "SKILL.md").is_file(),
            "skills_category 为空时应当平铺（给非 Hermes 宿主留的路）",
        )


class TestTimezoneInit(unittest.TestCase):
    """#177：初始化时探测本机时区、请用户确认、校验 tzdata。

    口径：探测是建议、确认是权力；探测失败不静默套 +08:00；非交互安装不能挂住
    CI / 宿主；落盘只写 IANA 名（`tzOffset` 只作旧格式兼容）。
    """

    def setUp(self):
        # 安装器默认会挑 D:/E: 当备份盘；单测里必须隔离，不能往真实盘写。
        self._drive_patch = mock.patch.object(install, "backup_targets_for", return_value=[])
        self._drive_patch.start()
        self.addCleanup(self._drive_patch.stop)

    def _choose(self, **kw):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result, error = install.choose_timezone(**kw)
        return result, error, out.getvalue() + err.getvalue()

    def test_detect_prefers_tz_env(self):
        with mock.patch.dict(os.environ, {"TZ": "America/New_York"}):
            name, source = install.detect_timezone()
        self.assertEqual(name, "America/New_York")
        self.assertIn("TZ", source)

    def test_detect_failure_returns_no_name_and_says_so(self):
        """容器 / 读不到系统时区时：不猜 IANA 名，说明里带当前偏移供人判断。"""
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TZ", None)
            with mock.patch.object(install, "_iana_from_system", return_value=(None, "")):
                name, note = install.detect_timezone()
        self.assertIsNone(name, "探测不到时不能假装知道 IANA 名")
        self.assertIn("偏移", note)

    def test_enter_accepts_detected_value(self):
        result, error, out = self._choose(
            detected=("Asia/Tokyo", "测试来源"), allow_prompt=True, prompt=lambda _: ""
        )
        self.assertIsNone(error, error)
        assert result is not None
        self.assertEqual(result["timezone"], "Asia/Tokyo")
        self.assertEqual(result["source"], "detected")
        self.assertIn("Asia/Tokyo", out, "确认提示里必须打印探测值")

    def test_user_choice_overrides_detection_and_is_marked_manual(self):
        result, error, _ = self._choose(
            detected=("Asia/Tokyo", "测试来源"), allow_prompt=True, prompt=lambda _: "America/New_York"
        )
        self.assertIsNone(error, error)
        assert result is not None
        self.assertEqual(result["timezone"], "America/New_York")
        self.assertEqual(result["source"], "manual", "用户选择与探测不同的必须标手动设定")
        self.assertEqual(result["tzOffset"], "-05:00", "tzOffset 要按所选时区算，供旧格式回退")

    def test_non_interactive_uses_detected_without_asking(self):
        def boom(_prompt: str) -> str:
            raise AssertionError("非交互安装不许提问——会把 CI / 宿主挂住")

        result, error, _ = self._choose(detected=("Asia/Tokyo", "测试来源"), allow_prompt=False, prompt=boom)
        self.assertIsNone(error, error)
        assert result is not None
        self.assertEqual(result["timezone"], "Asia/Tokyo")
        self.assertEqual(result["source"], "detected")

    def test_non_interactive_without_detection_uses_default_but_flags_it(self):
        result, error, _ = self._choose(detected=(None, "读不到"), allow_prompt=False)
        self.assertIsNone(error, error)
        assert result is not None
        self.assertEqual(result["timezone"], install.DEFAULT_TZ)
        self.assertEqual(result["source"], "default")
        self.assertEqual(result["note"], "读不到")

    def test_explicit_timezone_wins(self):
        result, error, _ = self._choose(
            explicit="America/New_York", detected=("Asia/Shanghai", "测试来源"), allow_prompt=True
        )
        self.assertIsNone(error, error)
        assert result is not None
        self.assertEqual(result["timezone"], "America/New_York")
        self.assertEqual(result["source"], "manual")

    def _run(self, base: Path, **over):
        fields = {
            "workspace": str(base / "ws"),
            "harness_scripts_dir": str(base / "scripts"),
            "harness_skills_dir": str(base / "skills"),
            "code_src": None,
            "tz_offset": None,
            "dry_run": False,
            "setup_cron": False,
            "no_ics": True,
            "no_git": True,
        }
        fields.update(over)
        args = Namespace(**fields)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = install.run(args)
        return rc, out.getvalue() + err.getvalue()

    def test_run_writes_iana_name_and_source(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-tzinit-"))
        rc, out = self._run(base, timezone="America/New_York", yes=True)
        self.assertEqual(rc, 0, out)
        data = json.loads((base / "ws" / "rules" / "routines.json").read_text(encoding="utf-8"))
        self.assertEqual(data["timezone"], "America/New_York")
        self.assertEqual(data["timezoneSource"], "manual")
        self.assertRegex(data["tzOffset"], r"^[+-]\d{2}:\d{2}$", "旧格式字段要继续写，便于回退")

    def test_run_rejects_unknown_iana_before_writing(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-tzbad-"))
        rc, out = self._run(base, timezone="Mars/Olympus", yes=True)
        self.assertEqual(rc, 4, out)
        self.assertIn("Mars/Olympus", out)
        self.assertFalse((base / "ws").exists(), "非法时区不该留下半装的工作区")

    def test_missing_tzdata_refuses_to_install(self):
        """缺 tzdata 时宁可装不上：带病安装等于全程静默走固定偏移（#177 核心）。"""
        base = Path(tempfile.mkdtemp(prefix="rtc-notz-"))

        def no_zone(_name: str) -> object:
            raise install.ZoneInfoNotFoundError("no tzdata")

        with mock.patch.object(install, "ZoneInfo", side_effect=no_zone):
            rc, out = self._run(base, yes=True)
        self.assertNotEqual(rc, 0, "缺 tzdata 必须拒绝继续")
        self.assertIn("pip install tzdata", out)
        self.assertFalse((base / "ws").exists(), "拒绝继续时不该写工作区")

    def test_dry_run_does_not_write(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-tzdry-"))
        rc, out = self._run(base, dry_run=True)
        self.assertEqual(rc, 0, out)
        self.assertFalse((base / "ws").exists(), "--dry-run 不该写任何文件")
        self.assertIn("时区", out, "--dry-run 也要把选定/探测到的时区打出来")


class TestScaffoldWorkspace(unittest.TestCase):
    """装完就得是一个「能跑」的工作区，而不是让用户面对空白模板。"""

    def setUp(self):
        # 单测跑在开发者真实机器上：绝不因为「默认备份」往 D:/E: 写测试文件。
        # 需要第二块盘的用例自己再 patch 一个假目标。
        self._drive_patch = mock.patch.object(install, "backup_targets_for", return_value=[])
        self._drive_patch.start()
        self.addCleanup(self._drive_patch.stop)

    def _base(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-scaf-"))
        self.base = base
        return Namespace(
            workspace=str(base / "ws"),
            harness_scripts_dir=str(base / "scripts"),
            harness_skills_dir=str(base / "skills"),
            code_src=None,
            tz_offset="+08:00",
            dry_run=False,
            setup_cron=False,
            no_ics=False,
            no_git=False,
        )

    def _run(self, args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = install.run(args)
        self.assertEqual(rc, 0)
        return out.getvalue()

    def test_creates_a_runnable_workspace(self):
        args = self._base()
        self._run(args)
        ws = Path(args.workspace)

        routine = ws / "rules" / "routines.json"
        data = json.loads(routine.read_text(encoding="utf-8"))
        self.assertEqual(len(data["alarmWindows"]), 4, "开箱默认时刻表要有内容，不是空白示例")

        backup = ws / "rules" / "backup.json"
        self.assertTrue(backup.is_file(), "备份配置要装好，否则每日备份永远不跑")
        cfg = json.loads(backup.read_text(encoding="utf-8"))
        self.assertEqual(cfg["keep"], 14, "默认每盘留最近 14 份冷备（约半月）")
        self.assertEqual(cfg["zipEveryDays"], 7, "默认应每周打一份完整 zip 冷备")
        self.assertIsInstance(cfg["targets"], list)
        # 目标里不能出现源盘自己的盘符（同盘不算备份）
        src = ws.drive.upper()
        for t in cfg["targets"]:
            self.assertNotEqual(Path(t).drive.upper(), src, f"{t} 落在源盘上，不算多盘备份")

        for rel in ("AGENTS.md", "errors.md"):
            path = ws / rel
            self.assertTrue(path.is_file(), f"工作区缺 {rel}")
            self.assertTrue(path.read_text(encoding="utf-8").strip(), f"{rel} 是空的")
        self.assertFalse(
            (ws / "tasks.md").exists(),
            "安装器不得在工作区根生成 tasks.md（#384：导出视图在只读缓存 state/export/tasks.md）",
        )
        agents = (ws / "AGENTS.md").read_text(encoding="utf-8")
        self.assertEqual(install.remaining_placeholders(agents), [], "AGENTS.md 里的路径占位符应当被填死")

        # 默认数据层：ICS 必须在安装时就迁好，不是等用户再记一条命令。
        ics_files = list((ws / "calendar").glob("*.ics"))
        self.assertTrue(ics_files, "默认安装没有生成 calendar/*.ics")
        # L1 #414：安装迁移把窗口投影落进 state/rtc.db 的 events 表，不再落旧影子 events.json。
        self.assertFalse((ws / "state" / "events.json").exists(), "全新安装不该再落旧影子账本")
        con = sqlite3.connect(ws / "state" / "rtc.db")
        try:
            rows = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        finally:
            con.close()
        self.assertGreater(rows, 0, "安装迁移后 rtc.db 的 events 表应有窗口投影事件")

    def test_default_git_mirror_is_configured(self):
        """有第二块盘时，默认就写本地 Git 镜像；没有远端也不该假装 push。"""
        args = self._base()
        fake_target = str(Path(args.workspace).parent / "D-drive" / "RTC-Backup")
        with mock.patch.object(install, "backup_targets_for", return_value=[fake_target]):
            self._run(args)
        cfg = json.loads((Path(args.workspace) / "rules" / "backup.json").read_text(encoding="utf-8"))
        git = cfg["git"]
        self.assertTrue(git["dir"].endswith("Hermes_RTC_Backup"), git)
        self.assertEqual(git["remotes"], [], "默认只做本地镜像，不能假装有异地远端")

    def test_no_ics_and_no_git_are_opt_out(self):
        args = self._base()
        args.no_ics = True
        args.no_git = True
        self._run(args)
        ws = Path(args.workspace)
        self.assertFalse((ws / "calendar").exists(), "--no-ics 仍生成了 calendar/")
        cfg = json.loads((ws / "rules" / "backup.json").read_text(encoding="utf-8"))
        self.assertNotIn("git", cfg, "--no-git 仍写了 git 段")

    def test_old_backup_config_gets_git_backfilled(self):
        """老安装器的 backup.json 没有 git 段，重装时要补上，但不能动用户已有值。"""
        base = Path(self._base().workspace).parent
        ws = base / "ws"
        (ws / "rules").mkdir(parents=True)
        old = {"targets": [str(base / "E-drive" / "RTC-Backup")], "keep": 7, "cloud": None}
        (ws / "rules" / "backup.json").write_text(json.dumps(old), encoding="utf-8")
        with mock.patch.object(install, "backup_targets_for", return_value=old["targets"]):
            added = install.ensure_backup_defaults(ws, dry_run=False, no_git=False)
        cfg = json.loads((ws / "rules" / "backup.json").read_text(encoding="utf-8"))
        self.assertIn("git", added)
        self.assertEqual(cfg["keep"], 7, "补默认层不能改用户已有的 keep")
        self.assertEqual(cfg["targets"], old["targets"], "补默认层不能改用户已有的 targets")
        self.assertEqual(cfg["zipEveryDays"], 7, "老配置要补上 zip 冷备间隔")
        self.assertTrue(cfg["git"]["dir"].endswith("Hermes_RTC_Backup"), cfg)

    def test_default_routine_actually_plans(self):
        args = self._base()
        self._run(args)
        ws = Path(args.workspace)
        proc = subprocess.run(
            [sys.executable, str(self.base / "scripts" / "rtc.py"), "--workspace", str(ws), "plan"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(proc.returncode, 0, f"plan 失败：{proc.stderr[-400:]}")
        alarms = json.loads((ws / "state" / "alarms.json").read_text(encoding="utf-8"))
        self.assertEqual(len(alarms["windows"]), 4, "默认时刻表应能生成 4 个今天的窗口")

    def test_rerun_keeps_user_data(self):
        args = self._base()
        self._run(args)
        ws = Path(args.workspace)
        routine = ws / "rules" / "routines.json"
        mine = json.loads(routine.read_text(encoding="utf-8"))
        mine["alarmWindows"][0]["start"] = "07:30"
        routine.write_text(json.dumps(mine, ensure_ascii=False), encoding="utf-8")
        errors = ws / "errors.md"
        errors.write_text(errors.read_text(encoding="utf-8") + "\n我的错误记录\n", encoding="utf-8")

        out = self._run(Namespace(**vars(args)))
        self.assertIn("已存在，跳过", out)
        self.assertEqual(
            json.loads(routine.read_text(encoding="utf-8"))["alarmWindows"][0]["start"],
            "07:30",
            "重装把用户改过的时刻表覆盖了",
        )
        self.assertIn("我的错误记录", errors.read_text(encoding="utf-8"), "重装把用户的文件清掉了")

    def test_force_overwrites_on_purpose(self):
        args = self._base()
        self._run(args)
        routine = Path(args.workspace) / "rules" / "routines.json"
        mine = json.loads(routine.read_text(encoding="utf-8"))
        mine["alarmWindows"][0]["start"] = "07:30"
        routine.write_text(json.dumps(mine, ensure_ascii=False), encoding="utf-8")

        args.force = True
        self._run(args)
        self.assertEqual(
            json.loads(routine.read_text(encoding="utf-8"))["alarmWindows"][0]["start"],
            install.default_routine()["alarmWindows"][0]["start"],
            "--force 应当明确地重建默认时刻表",
        )

    def test_dry_run_touches_nothing(self):
        args = self._base()
        args.dry_run = True
        self._run(args)
        self.assertFalse(
            (Path(args.workspace) / "rules" / "routines.json").exists(), "--dry-run 不该写任何文件"
        )

    def test_old_backup_config_without_keep_gets_14(self):
        """老配置缺 keep 时补 14；写死 30 的是用户值，补默认层不许改它。"""
        base = Path(tempfile.mkdtemp(prefix="rtc-keep-"))
        ws = base / "ws"
        (ws / "rules").mkdir(parents=True)
        (ws / "rules" / "backup.json").write_text(
            json.dumps({"targets": [], "cloud": None}), encoding="utf-8"
        )
        added = install.ensure_backup_defaults(ws, dry_run=False, no_git=True)
        cfg = json.loads((ws / "rules" / "backup.json").read_text(encoding="utf-8"))
        self.assertIn("keep", added)
        self.assertEqual(cfg["keep"], 14, "缺 keep 时应补新的默认 14")


class TestInstallManifest(unittest.TestCase):
    """安装留痕（issue #183 ⑥）：state/installed.json 要能回答「装的是哪个版本」。"""

    def setUp(self):
        self._drive_patch = mock.patch.object(install, "backup_targets_for", return_value=[])
        self._drive_patch.start()
        self.addCleanup(self._drive_patch.stop)

    def _args(self, base: Path, dry_run: bool = False) -> Namespace:
        return Namespace(
            workspace=str(base / "ws"),
            harness_scripts_dir=str(base / "hermes" / "scripts"),
            harness_skills_dir=str(base / "hermes" / "skills"),
            code_src=None,
            tz_offset="+08:00",
            dry_run=dry_run,
            setup_cron=False,
            no_ics=True,
            no_git=True,
        )

    def _run(self, args: Namespace) -> int:
        with contextlib.redirect_stdout(io.StringIO()):
            return install.run(args)

    def test_manifest_has_the_four_fields(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-manifest-"))
        self.assertEqual(self._run(self._args(base)), 0)
        path = base / "ws" / "state" / "installed.json"
        self.assertTrue(path.is_file(), "装完必须留 state/installed.json")
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(sorted(data), ["harness", "installedAt", "tzdata", "version"])
        self.assertEqual(data["harness"], "hermes", "脚本落在 hermes/scripts 时应认成 hermes")
        self.assertRegex(
            data["installedAt"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}$", data["installedAt"]
        )
        if data["version"] is not None:
            self.assertRegex(data["version"], r"^([0-9a-f]{40}|\d+\.\d+\.\d+)", "版本要取可复现来源")

    def test_dry_run_does_not_write_manifest(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-manifest-dry-"))
        self.assertEqual(self._run(self._args(base, dry_run=True)), 0)
        self.assertFalse((base / "ws" / "state" / "installed.json").exists(), "--dry-run 不该写任何文件")

    def test_missing_tzdata_writes_null(self):
        """Windows 上没装 tzdata 时走系统库，这一项写 null 而不是编个版本号。"""
        base = Path(tempfile.mkdtemp(prefix="rtc-manifest-tz-"))
        with mock.patch.object(install, "tzdata_version", return_value=None):
            self.assertEqual(self._run(self._args(base)), 0)
        data = json.loads((base / "ws" / "state" / "installed.json").read_text(encoding="utf-8"))
        self.assertIsNone(data["tzdata"])
        self.assertEqual(data["harness"], "hermes")

    def test_rerun_is_idempotent(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-manifest-again-"))
        args = self._args(base)
        self.assertEqual(self._run(args), 0)
        first = json.loads((base / "ws" / "state" / "installed.json").read_text(encoding="utf-8"))
        self.assertEqual(self._run(Namespace(**vars(args))), 0)
        second = json.loads((base / "ws" / "state" / "installed.json").read_text(encoding="utf-8"))
        self.assertEqual(
            sorted(p.name for p in (base / "ws" / "state").glob("installed*")), ["installed.json"]
        )
        self.assertEqual(second["version"], first["version"], "重复安装不该换版本")
        self.assertEqual(second["tzdata"], first["tzdata"])
        self.assertEqual(second["harness"], first["harness"])
        self.assertGreaterEqual(second["installedAt"], first["installedAt"])

    def test_write_failure_warns_but_does_not_block(self):
        """留痕写失败只告警：磁盘满不该让「装好了」变成「装坏了」。"""
        base = Path(tempfile.mkdtemp(prefix="rtc-manifest-fail-"))
        real = install._write_text

        def boom(path: Path, text: str) -> None:
            if path.name.endswith("installed.json"):
                raise OSError("磁盘已满")
            real(path, text)

        err = io.StringIO()
        with (
            mock.patch.object(install, "_write_text", boom),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(err),
        ):
            rc = install.run(self._args(base))
        self.assertEqual(rc, 0, "留痕写失败不能把安装判成失败")
        self.assertIn("安装留痕写入失败", err.getvalue())
        self.assertTrue((base / "ws" / "rules" / "routines.json").is_file(), "其余交付物照常落地")

    def test_harness_detection(self):
        self.assertEqual(install.detect_harness(Path("C:/x/hermes/scripts")), "hermes")
        self.assertEqual(install.detect_harness(Path("C:/x/workbuddy/scripts")), "workbuddy")
        self.assertEqual(install.detect_harness(Path("C:/x/custom")), "generic")
        self.assertEqual(install.detect_harness(None), "generic")


class TestSmoke(unittest.TestCase):
    def test_target_is_two_minutes_later(self):
        now = datetime(2026, 11, 16, 23, 58)
        self.assertEqual(install.smoke_target(now), "00:00", "跨零点也要算对")
        self.assertEqual(install.smoke_target(datetime(2026, 11, 16, 9, 3)), "09:05")

    def test_window_is_wide_enough_for_a_tick(self):
        # 每 5 分钟一跳：窗口必须至少跨过一个 tick（rtc_once 的 --window-min 下限，issue #173）
        self.assertGreaterEqual(install.SMOKE_WINDOW_MIN, 5)

    def test_smoke_without_scripts_fails_loudly(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-smoke-"))
        rc = install.run_smoke(base / "nope", base / "ws", wait_sec=1)
        self.assertEqual(rc, 2, "脚本缺失时应当明确失败，而不是假装通过")


class TestConsoleEncoding(unittest.TestCase):
    """CI 的 Windows runner 控制台是 cp1252：打印中文不能把安装器打死。"""

    def test_dry_run_survives_non_utf8_console(self):
        env = dict(os.environ, PYTHONIOENCODING="cp1252")
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO / "install.py"),
                "--workspace",
                str(Path(tempfile.mkdtemp(prefix="rtc-enc-"))) + os.sep + "ws",
                "--dry-run",
            ],
            env=env,
            capture_output=True,
            text=True,
            errors="replace",
        )
        self.assertEqual(proc.returncode, 0, f"cp1252 控制台下安装器崩了：{(proc.stderr or '')[-400:]}")


class TestSmokeTimetableGate(unittest.TestCase):
    """表里没有日常窗口时，install --smoke 必须判失败，而不是给一个绿灯。

    实机上出现过：时刻表被清成只剩一次性提醒，用户装完跑自检，一条提醒
    顺利到手，于是以为「好了」——第二天什么都没响。
    """

    def _ws(self, windows):
        base = Path(tempfile.mkdtemp(prefix="rtc-gate-"))
        ws = base / "ws"
        (ws / "rules").mkdir(parents=True)
        (ws / "rules" / "routines.json").write_text(
            json.dumps({"alarmWindows": windows}, ensure_ascii=False), encoding="utf-8"
        )
        return ws

    def test_summary_counts(self):
        routine = {
            "alarmWindows": [
                {"id": "wake", "label": "起床", "start": "07:00", "end": "07:24"},
                {"id": "once-1300", "label": "出门", "start": "13:00", "end": "13:04", "oneOff": True},
            ]
        }
        self.assertEqual(install.timetable_summary(routine), {"total": 2, "recurring": 1, "oneOff": 1})

    def test_blocks_when_only_one_off(self):
        ws = self._ws(
            [{"id": "once-1300", "label": "出门", "start": "13:00", "end": "13:04", "oneOff": True}]
        )
        self.assertIn("没有日常窗口", install.smoke_blocked_reason(ws) or "")

    def test_passes_when_recurring_present(self):
        ws = self._ws([{"id": "wake", "label": "起床", "start": "07:00", "end": "07:04"}])
        self.assertIsNone(install.smoke_blocked_reason(ws))

    def test_blocks_when_routine_missing(self):
        ws = Path(tempfile.mkdtemp(prefix="rtc-gate2-"))
        self.assertIn("找不到", install.smoke_blocked_reason(ws) or "")


class TestOptionalReportCron(unittest.TestCase):
    """可选汇报 job：默认关闭、只打印不执行、早晚回执 / 兜底各一套。"""

    def _args(self, **overrides):
        base = Path(tempfile.mkdtemp(prefix="rtc-opt-"))
        args = Namespace(
            workspace=str(base / "ws"),
            harness_scripts_dir=str(base / "scripts"),
            harness_skills_dir=str(base / "skills"),
            code_src=None,
            tz_offset="+08:00",
            dry_run=False,
            setup_cron=False,
        )
        for k, v in overrides.items():
            setattr(args, k, v)
        return args

    def _run(self, args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = install.run(args)
        self.assertEqual(rc, 0)
        return out.getvalue()

    def test_optional_jobs_off_by_default(self):
        out = self._run(self._args())
        self.assertIn("默认两条都关闭", out)
        for marker in (
            "rtc-report-evening",
            "rtc-followup",
            "0 21 * * *",
            "0 17 * * 5",
            "report-evening",
            "brief-evening-fallback",
        ):
            self.assertNotIn(marker, out, f"默认不该出现 {marker}")

    def test_evening_report_template_when_enabled(self):
        out = self._run(self._args(with_evening_report=True))
        self.assertIn('"0 21 * * *"', out)
        self.assertIn("rtc-report-evening", out)
        self.assertIn("report-evening", out)
        self.assertIn("brief-evening-fallback", out)
        self.assertIn("21:10", out)
        self.assertIn("互斥（早晚各自一套）", out)
        self.assertNotIn("rtc-followup", out, "只开晚报开关时不该打印跟进模板")

    def test_followup_template_when_enabled(self):
        out = self._run(self._args(with_followup=True))
        self.assertIn('"0 17 * * 5"', out)
        self.assertIn("rtc-followup", out)
        self.assertIn("--window followup", out)
        self.assertIn("复用方案", out)
        self.assertNotIn("rtc-report-evening", out)

    def test_both_templates_share_no_receipt_window(self):
        out = self._run(self._args(with_evening_report=True, with_followup=True))
        self.assertIn("--window report-evening", out)
        self.assertIn("--window followup", out)
        self.assertIn("互不覆盖", out)

    def test_setup_cron_never_executes_optional_jobs(self):
        """可选 job 只打印：即使 --setup-cron + 两个开关，也不会执行可选那两条。

        main 自 9200867 起「跳过含 `<target>` 占位的命令」，所以基础三条是否真的执行
        取决于占位符；本用例只断言**可选 job 绝不进入执行清单**，与占位行为解耦。
        """
        args = self._args(setup_cron=True, with_evening_report=True, with_followup=True)
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return mock.Mock(returncode=0, stdout="")

        with mock.patch.object(install.subprocess, "run", side_effect=fake_run):
            out = self._run(args)
        joined = " ".join(str(c) for c in calls)
        self.assertNotIn("rtc-report-evening", joined, "晚报 job 必须只打印、不执行")
        self.assertNotIn("rtc-followup", joined, "跟进 job 必须只打印、不执行")
        # 模板仍然打印出来了，供用户手动执行
        self.assertIn("rtc-report-evening", out)
        self.assertIn("rtc-followup", out)


class TestReportJobDocs(unittest.TestCase):
    """契约与技能的口径必须落到文本里，否则模型醒来无从判断该写哪份。"""

    def test_behavior_contract_covers_multi_job(self):
        text = (REPO / "docs" / "contracts" / "behavior-contract.md").read_text(encoding="utf-8")
        self.assertIn("多 job 主动汇报口径", text)
        self.assertIn("判定链路仍然零模型", text)
        for marker in (
            "rtc-report-evening",
            "rtc-followup",
            "report-evening",
            "brief-evening-fallback",
            "各一套",
            "周报",
        ):
            self.assertIn(marker, text, f"契约缺少 {marker}")

    def test_skill_teaches_which_report_to_write(self):
        text = (REPO / "skills" / "alarm-clock" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("先判该写哪一份", text)
        self.assertIn("rtc-report-evening", text)
        self.assertIn("report-evening", text)
        self.assertIn("留回执", text)
        self.assertIn("--window followup", text)
        self.assertIn("不覆盖别的", text)


class TestInstallSafetyAndOverwrite(unittest.TestCase):
    """#378 / #379 / #353：落点边界、符号链接、重装不覆盖与异常回滚。"""

    def setUp(self):
        self._drive_patch = mock.patch.object(install, "backup_targets_for", return_value=[])
        self._drive_patch.start()
        self.addCleanup(self._drive_patch.stop)

    def _args(self, base: Path, **over) -> Namespace:
        fields = {
            "workspace": str(base / "ws"),
            "harness_scripts_dir": str(base / "scripts"),
            "harness_skills_dir": str(base / "skills"),
            "code_src": None,
            "tz_offset": "+08:00",
            "dry_run": False,
            "setup_cron": False,
            "no_ics": True,
            "no_git": True,
            "force": False,
            "skills_category": "rtc",
        }
        fields.update(over)
        return Namespace(**fields)

    def _run(self, args: Namespace) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = install.run(args)
        return rc, out.getvalue(), err.getvalue()

    def test_rejects_path_traversal_category(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-trav-"))
        for bad in ("../escaped", "a/b", "a.b", "C:/abs", "/etc", "rtc;rm", "中文"):
            with self.subTest(bad=bad):
                rc, _, err = self._run(self._args(base, skills_category=bad))
                self.assertEqual(rc, 3, bad)
                self.assertIn("skills-category", err)
        self.assertFalse((base / "escaped").exists(), "不得写到 skills_dir 之外")
        self.assertFalse((base / "ws").exists(), "非法类别应在写任何文件前拒绝")

    def test_valid_category_and_flat_layout(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-catok-"))
        rc, _, err = self._run(self._args(base, skills_category="my_cat-1"))
        self.assertEqual(rc, 0, err)
        self.assertTrue((base / "skills" / "my_cat-1" / "alarm-clock" / "SKILL.md").is_file())
        rc, _, err = self._run(self._args(base, skills_category=""))
        self.assertEqual(rc, 0, err)
        self.assertTrue((base / "skills" / "alarm-clock" / "SKILL.md").is_file())

    def test_rejects_root_system_and_repo_as_workspace(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-root-"))
        system = Path(os.environ.get("SYSTEMROOT") or "/etc") / "rtc-test-ws"
        for bad in (Path(Path.cwd().anchor), system, REPO):
            with self.subTest(bad=bad):
                args = self._args(base, workspace=str(bad), force=True)
                rc, _, err = self._run(args)
                self.assertEqual(rc, 3, str(bad))
                self.assertIn("拒绝", err)
        self.assertFalse((base / "scripts").exists(), "非法 workspace 应在写任何文件前拒绝")

    def test_rejects_symlink_targets(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-sym-"))
        outside = base / "outside.txt"
        outside.write_text("DO NOT TOUCH", encoding="utf-8")
        skill = base / "skills" / "rtc" / "alarm-clock" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        try:
            skill.symlink_to(outside)
        except OSError as e:
            self.skipTest(f"当前环境不允许创建符号链接：{e}")
        rc, _, err = self._run(self._args(base))
        self.assertEqual(rc, 3, err)
        self.assertEqual(outside.read_text(encoding="utf-8"), "DO NOT TOUCH", "不得跟随符号链接写目标")
        self.assertTrue(skill.is_symlink(), "符号链接本身也不应被替换")

    def test_write_text_rejects_symlink_even_without_os_privilege(self):
        target = Path(tempfile.mkdtemp(prefix="rtc-symchk-")) / "SKILL.md"
        with (
            mock.patch.object(Path, "is_symlink", return_value=True),
            self.assertRaises(install.InstallPathError),
        ):
            install._write_text(target, "覆盖")
        self.assertFalse(target.exists(), "符号链接目标一律拒绝写入")

    def test_rerun_keeps_modified_host_scripts_and_skills_unless_force(self):
        base = Path(tempfile.mkdtemp(prefix="rtc-keephost-"))
        args = self._args(base)
        rc, _, err = self._run(args)
        self.assertEqual(rc, 0, err)

        script = base / "scripts" / "rtc.py"
        skill = base / "skills" / "rtc" / "alarm-clock" / "SKILL.md"
        script.write_text("# 用户改过的入口脚本\n", encoding="utf-8")
        skill.write_text("# 用户改过的技能\n", encoding="utf-8")

        rc, _, err = self._run(Namespace(**vars(args)))
        self.assertEqual(rc, 0, err)
        self.assertEqual(script.read_text(encoding="utf-8"), "# 用户改过的入口脚本\n", "重装覆盖了宿主脚本")
        self.assertEqual(skill.read_text(encoding="utf-8"), "# 用户改过的技能\n", "重装覆盖了技能")
        self.assertIn("内容不同，跳过", err, "跳过时应告警")
        self.assertFalse(script.with_name("rtc.py.bak").exists(), "跳过不该写 .bak")

        force_args = Namespace(**vars(args))
        force_args.force = True
        rc, _, err = self._run(force_args)
        self.assertEqual(rc, 0, err)
        self.assertIn("rtc.py", script.read_text(encoding="utf-8"), "--force 应覆盖宿主脚本")
        self.assertEqual(script.with_name("rtc.py.bak").read_text(encoding="utf-8"), "# 用户改过的入口脚本\n")
        self.assertEqual(skill.with_name("SKILL.md.bak").read_text(encoding="utf-8"), "# 用户改过的技能\n")

    def test_rollback_on_mid_install_failure(self):
        """安装中途抛异常时按落盘清单回滚，不留半装文件（#379）。"""
        base = Path(tempfile.mkdtemp(prefix="rtc-rollback-"))
        with mock.patch.object(install, "write_install_manifest", side_effect=RuntimeError("模拟中断")):
            rc, _, err = self._run(self._args(base))
        self.assertEqual(rc, 1, err)
        self.assertIn("已按本次落盘清单回滚", err)
        for d in ("scripts", "skills", "ws"):
            left = [p for p in (base / d).rglob("*") if p.is_file() or p.is_symlink()]
            self.assertEqual(left, [], f"新装的 {d} 文件应回滚")

        # 已有安装 + --force 覆盖后中断：应还原到覆盖前的用户内容
        rc, _, err = self._run(self._args(base))
        self.assertEqual(rc, 0, err)
        script = base / "scripts" / "rtc.py"
        script.write_text("# 用户改过的入口脚本\n", encoding="utf-8")
        with mock.patch.object(install, "write_install_manifest", side_effect=RuntimeError("模拟中断")):
            rc, _, err = self._run(self._args(base, force=True))
        self.assertEqual(rc, 1, err)
        self.assertEqual(script.read_text(encoding="utf-8"), "# 用户改过的入口脚本\n", "覆盖后异常须还原原文")
        self.assertFalse(script.with_name("rtc.py.bak").exists(), "回滚应删掉本次新建的 .bak")


if __name__ == "__main__":
    unittest.main()
