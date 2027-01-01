#!/usr/bin/env python3
"""issue #185：月级重复（`byMonthDay` = 每月固定日）。

覆盖四层：

- 契约：`contract/routine.schema.json` 的 1–31 / 唯一性 / 1..31 范围；
- CLI：`--by-month-day`（含 `--byMonthDay` 别名、逗号、排序去重、非法值、与
  `--oneoff`/`--date` 互斥）；
- 排程：哪些日期生成、与 validFrom/validUntil/dateTypes 叠加、不匹配是**合法空日**；
- 回归：不带 byMonthDay 的旧配置，账本逐字节不变。

运行：
    python -m unittest discover -s code/tests -p "test_month_rule.py" -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
import rtc  # noqa: E402  (单元级断言直接用 rtc_core 的函数)
from test_rtc import db_ledger_file  # noqa: E402

RTC = REPO / "code" / "rtc.py"
SCHEMA = REPO / "contract" / "routine.schema.json"
ENV = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")

try:
    import jsonschema

    HAVE_JSONSCHEMA = True
except ImportError:
    HAVE_JSONSCHEMA = False


def base_routine(**over) -> dict:
    r = {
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
    r.update(over)
    return r


def month_window(days: list[int], **over) -> dict:
    w = {
        "id": "bili-bcoin",
        "label": "领B币",
        "start": "10:00",
        "end": "10:10",
        "intervalMin": 5,
        "expectFires": 3,
        "ackHints": ["知道了"],
        "byMonthDay": days,
    }
    w.update(over)
    return w


class MonthRuleCase(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-month-"))
        (self.ws / "rules").mkdir()
        (self.ws / "state").mkdir()

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def write_routine(self, routine: dict):
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(routine, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def routine(self) -> dict:
        return json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))

    def window_def(self, wid: str) -> dict:
        for w in self.routine()["alarmWindows"]:
            if w.get("id") == wid:
                return w
        return {}

    def reset_state(self):
        """让每次 plan 都是「当天第一次」：避免命中「已存在，跳过」的短路。"""
        (self.ws / "state" / "rtc.db").unlink(missing_ok=True)
        (self.ws / "state" / "heartbeat.json").unlink(missing_ok=True)
        shutil.rmtree(self.ws / "state" / "schedule", ignore_errors=True)

    def cli(self, *args: str, now: str | None = None):
        cmd = [sys.executable, str(RTC), "--workspace", str(self.ws)] + list(args)
        if now:
            cmd += ["--now", now]
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", env=ENV)
        return p.returncode, p.stdout, p.stderr

    def plan(self, when: str):
        self.reset_state()
        return self.cli("plan", now=when)

    def state(self) -> dict:
        import rtc_db as state_db

        return state_db.read_alarm_state(self.ws, "current") or {}

    def plan_ids(self, when: str) -> list[str]:
        rc, out, err = self.plan(when)
        self.assertEqual(rc, 0, f"plan {when} 不该失败：{err}{out}")
        return [w["id"] for w in self.state().get("windows", [])]


class TestMonthRuleSchedule(MonthRuleCase):
    """每月固定日决定「哪一天生成」，而不是「那天响几次」。"""

    def setUp(self):
        super().setUp()
        self.write_routine(base_routine(alarmWindows=[month_window([1])]))

    def test_fires_on_every_first_day(self):
        self.assertEqual(self.plan_ids("2027-01-01T06:00:00+08:00"), ["bili-bcoin"])
        self.assertEqual(self.state()["windows"][0]["expectFires"], 3, "月规则不改变 expectFires 的算法")
        self.assertEqual(self.plan_ids("2027-02-01T06:00:00+08:00"), ["bili-bcoin"])
        self.assertEqual(self.plan_ids("2027-03-01T06:00:00+08:00"), ["bili-bcoin"])

    def test_non_matching_day_is_a_legal_empty_day(self):
        rc, out, err = self.plan("2027-01-02T06:00:00+08:00")
        self.assertEqual(rc, 0, "只有月规则窗口且今天不匹配，plan 不能报错")
        self.assertEqual(self.state()["windows"], [], "账本为空")
        self.assertNotIn("没有任何窗口", err + out, "合法空日不能报成配置错误")
        self.assertNotIn("配置", err, "不该出现配置告警")

    def test_simulate_names_not_in_month_rule(self):
        rc, out, err = self.cli("simulate", "--date", "2027-01-02")
        self.assertEqual(rc, 0, err)
        self.assertIn("not_in_month_rule", out, "跳过原因必须能看出是月规则，而不是配置错误")
        self.assertIn("bili-bcoin", out, "被跳过的窗口要能认出来是哪一条")
        rc2, out2, _ = self.cli("simulate", "--date", "2027-01-01")
        self.assertEqual(rc2, 0)
        self.assertNotIn("not_in_month_rule", out2, "匹配日不该出现跳过原因")
        self.assertIn("领B币", out2)

    def test_schedule_explains_why_there_is_no_window(self):
        rc, out, err = self.cli("schedule", "2027-01-02")
        self.assertEqual(rc, 0, err)
        self.assertIn("窗口：（无）", out)
        self.assertIn("not_in_month_rule", out, "查询视图要说清楚「今天不该响」，别让人以为提醒丢了")
        self.assertIn("bili-bcoin", out)
        self.assertNotIn("配置有错", out + err)

    def test_due_stays_silent_on_non_matching_day(self):
        self.plan("2027-01-02T06:00:00+08:00")
        rc, out, err = self.cli("due", now="2027-01-02T10:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "", "不是匹配日就不该有任何投递")

    def test_31st_is_skipped_in_short_month(self):
        self.write_routine(base_routine(alarmWindows=[month_window([31])]))
        self.assertEqual(self.plan_ids("2027-04-30T06:00:00+08:00"), [], "4 月没有 31 号，不补到月末")
        self.assertEqual(self.plan_ids("2027-05-31T06:00:00+08:00"), ["bili-bcoin"])

    def test_multiple_days_both_fire(self):
        self.write_routine(base_routine(alarmWindows=[month_window([1, 15])]))
        self.assertEqual(self.plan_ids("2027-01-01T06:00:00+08:00"), ["bili-bcoin"])
        self.assertEqual(self.plan_ids("2027-01-15T06:00:00+08:00"), ["bili-bcoin"])
        self.assertEqual(self.plan_ids("2027-01-16T06:00:00+08:00"), [])

    def test_other_windows_unaffected(self):
        self.write_routine(base_routine(alarmWindows=[base_routine()["alarmWindows"][0], month_window([1])]))
        self.assertEqual(self.plan_ids("2027-01-02T06:00:00+08:00"), ["wake"], "月规则只挡它自己那条窗口")

    def test_month_filter_does_not_mask_date_type_error(self):
        """月规则挡掉 A 时，不能把 B 的 dateTypes 写错也当成「合法空日」盖掉。"""
        wake = dict(base_routine()["alarmWindows"][0], dateTypes=["workday"])
        self.write_routine(base_routine(alarmWindows=[month_window([1]), wake]))
        rc, out, err = self.plan("2027-01-02T06:00:00+08:00")  # 周六：A 被月规则挡，B 被 dateTypes 挡
        self.assertEqual(rc, 3, "B 的 dateTypes 错误不能被 A 的月规则静默掩盖")
        self.assertIn("没有任何窗口", err + out)


class TestMonthRuleWithOtherFilters(MonthRuleCase):
    """byMonthDay 与有效期 / 日期类型是「与」的关系，三者都满足才生成。"""

    def test_valid_range_intersection(self):
        self.write_routine(
            base_routine(
                alarmWindows=[
                    month_window([1], validFrom="2027-02-01", validUntil="2027-03-31"),
                ]
            )
        )
        self.assertEqual(self.plan_ids("2027-01-01T06:00:00+08:00"), [], "validFrom 之前不生效")
        self.assertEqual(self.plan_ids("2027-02-01T06:00:00+08:00"), ["bili-bcoin"])
        self.assertEqual(self.plan_ids("2027-03-01T06:00:00+08:00"), ["bili-bcoin"])
        self.assertEqual(self.plan_ids("2027-04-01T06:00:00+08:00"), [], "validUntil 之后不生效")

    def test_date_types_intersection(self):
        # 留一条每天响的窗口，把「dateTypes 排除」的既有告警路径排除在本次断言之外
        self.write_routine(
            base_routine(
                alarmWindows=[base_routine()["alarmWindows"][0], month_window([1], dateTypes=["workday"])]
            )
        )
        # 2027-05-01 是周六、2027-11-01 是周一：月规则满足而日期类型不满足时不生成
        self.assertEqual(self.plan_ids("2027-05-01T06:00:00+08:00"), ["wake"])
        self.assertEqual(
            self.plan_ids("2027-11-01T06:00:00+08:00"), ["wake", "bili-bcoin"], "两者都满足才生成"
        )

    def test_coexists_with_repeat_group(self):
        self.write_routine(
            base_routine(alarmWindows=[month_window([1], repeatGroup=True, expectFires=5, end="10:30")])
        )
        self.assertEqual(self.plan_ids("2027-01-01T06:00:00+08:00"), ["bili-bcoin"])
        self.assertEqual(self.state()["windows"][0]["expectFires"], 5, "--repeat 的次数口径不变")
        self.assertEqual(self.plan_ids("2027-01-02T06:00:00+08:00"), [])

    def test_expected_today_ids_skips_month_rule(self):
        routine = base_routine(alarmWindows=[month_window([1])])
        tz = rtc.resolve_tz(routine)
        hit = rtc.expected_today_ids(routine, datetime(2027, 1, 1, 6, 0, tzinfo=tz))
        miss = rtc.expected_today_ids(routine, datetime(2027, 1, 2, 6, 0, tzinfo=tz))
        self.assertEqual(hit, {"bili-bcoin"})
        self.assertEqual(miss, set(), "不匹配日对账时应当没有该窗口，且不是 None（不是配置错误）")


class TestMonthRuleCli(MonthRuleCase):
    """`add-window --by-month-day` 的写入形状与拒绝路径。"""

    def add_window(self, *extra: str):
        return self.cli(
            "add-window",
            "--id",
            "bili-bcoin",
            "--label",
            "领B币",
            "--start",
            "10:00",
            "--end",
            "10:10",
            "--interval",
            "5",
            *extra,
        )

    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())

    def test_kebab_flag_appends_and_normalizes(self):
        rc, _, err = self.add_window("--by-month-day", "15", "--by-month-day", "1,1")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window_def("bili-bcoin")["byMonthDay"], [1, 15], "排序去重")
        self.assertIn("每月", err, "写入回执要说清楚什么时候生效")

    def test_camel_case_alias(self):
        rc, _, err = self.add_window("--byMonthDay", "9")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window_def("bili-bcoin")["byMonthDay"], [9])

    def test_fullwidth_comma(self):
        rc, _, err = self.add_window("--by-month-day", "1，15")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.window_def("bili-bcoin")["byMonthDay"], [1, 15])

    def test_out_of_range_values_are_rejected(self):
        for bad in ("0", "32", "-1", "abc"):
            with self.subTest(bad=bad):
                rc, _, err = self.add_window("--by-month-day", bad)
                self.assertEqual(rc, 3, f"{bad} 应被拒绝：{err}")
                self.assertIn("by-month-day", err)
                self.assertEqual(self.window_def("bili-bcoin"), {}, "被拒绝的窗口不能落盘")

    def test_oneoff_combination_is_rejected(self):
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "meds",
            "--label",
            "吃药",
            "--start",
            "10:00",
            "--end",
            "10:10",
            "--oneoff",
            "--by-month-day",
            "1",
        )
        self.assertEqual(rc, 3)
        self.assertIn("--oneoff", err)
        self.assertEqual(self.window_def("meds"), {})

    def test_date_combination_is_rejected(self):
        rc, _, err = self.cli(
            "add-window",
            "--id",
            "meds",
            "--label",
            "吃药",
            "--start",
            "10:00",
            "--end",
            "10:10",
            "--date",
            "2027-01-01",
            "--by-month-day",
            "1",
        )
        self.assertEqual(rc, 3)
        self.assertIn("--date", err)
        self.assertEqual(self.window_def("meds"), {})

    def test_update_with_empty_value_clears_the_rule(self):
        self.assertEqual(self.add_window("--by-month-day", "1")[0], 0)
        rc, _, err = self.add_window("--by-month-day", "", "--update")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("byMonthDay", self.window_def("bili-bcoin"), "空值 = 不限制，字段应被清掉")

    def test_dry_run_does_not_write(self):
        before = (self.ws / "rules" / "routines.json").read_text(encoding="utf-8")
        rc, out, err = self.add_window("--by-month-day", "1", "--dry-run")
        self.assertEqual(rc, 0, err)
        self.assertIn("byMonthDay", out)
        self.assertEqual((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"), before)


class TestMonthRuleContract(MonthRuleCase):
    """契约与运行期形状校验：写错了要拒绝，而不是当空气。"""

    @unittest.skipUnless(HAVE_JSONSCHEMA, "需要 jsonschema（dev 依赖）")
    def test_schema_accepts_and_rejects(self):
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(schema)

        def check(days):
            return validator.is_valid(base_routine(alarmWindows=[month_window(days)]))

        self.assertTrue(check([1]))
        self.assertTrue(check([1, 15, 31]))
        self.assertFalse(check([0]), "0 越界")
        self.assertFalse(check([32]), "32 越界")
        self.assertFalse(check([1, 1]), "uniqueItems")
        self.assertFalse(check([]), "minItems 1：CLI 不会写空数组")

    def test_hand_written_out_of_range_is_refused(self):
        self.write_routine(base_routine(alarmWindows=[month_window([32])]))
        rc, _, err = self.plan("2027-01-01T06:00:00+08:00")
        self.assertEqual(rc, 3, "越界的 byMonthDay 是契约违规，不能静默当空气")
        self.assertIn("byMonthDay", err)
        self.assertEqual(
            self.routine()["alarmWindows"][0]["byMonthDay"],
            [32],
            "契约违规不是文件损坏：不能拿底稿把用户刚写的内容覆盖掉",
        )

    def test_hand_written_oneoff_combination_is_refused(self):
        self.write_routine(
            base_routine(
                alarmWindows=[
                    month_window(
                        [1],
                        oneOff=True,
                        expectFires=1,
                        validFrom="2027-01-01",
                        validUntil="2027-01-01",
                    )
                ]
            )
        )
        rc, _, err = self.plan("2027-01-01T06:00:00+08:00")
        self.assertEqual(rc, 3)
        self.assertIn("oneOff", err)


class TestLegacyWindowUnchanged(MonthRuleCase):
    """没有 byMonthDay 的旧配置：账本形状与引入该字段前逐字节一致。"""

    def test_ledger_entry_is_byte_identical(self):
        routine = base_routine()
        tz = rtc.resolve_tz(routine)
        windows = rtc.build_windows(
            routine, date(2026, 12, 8), "workday", datetime(2026, 12, 8, 6, 0, tzinfo=tz)
        )
        self.assertEqual(
            windows,
            [
                {
                    "id": "wake",
                    "ocid": "wake@2026-12-08",
                    "seq": 0,
                    "label": "起床",
                    "type": "fixed",
                    "review": False,
                    "start": "2026-12-08T07:00:00+08:00",
                    "end": "2026-12-08T07:25:00+08:00",
                    "intervalMin": 5,
                    "expectFires": 6,
                    "fireCount": 0,
                    "state": "pending",
                    "lastFiredAt": None,
                    "ackedAt": None,
                    "ackText": None,
                    "missedAt": None,
                    "missedReason": None,
                    "ackHint": "起了",
                    "format": None,
                    "oneOff": False,
                    "dueDate": None,
                    "disabled": False,
                    "cancelledAt": None,
                    "checklist": [],
                    "checked": [],
                }
            ],
        )

    def test_no_new_field_leaks_into_ledger(self):
        self.write_routine(base_routine())
        self.assertEqual(self.plan_ids("2026-12-08T06:00:00+08:00"), ["wake"])
        raw = db_ledger_file(self.ws).read_text(encoding="utf-8")
        self.assertNotIn("byMonthDay", raw, "旧配置的账本里不该出现新字段")

    def test_empty_list_means_unrestricted(self):
        # CLI 不会写空数组（schema minItems 1），但手写/迁移历史里出现了也不该改变行为
        self.assertTrue(rtc.month_rule_allows({"id": "x", "byMonthDay": []}, date(2027, 1, 2)))
        self.assertTrue(rtc.month_rule_allows({"id": "x"}, date(2027, 1, 2)))
        self.assertTrue(rtc.month_rule_allows({"id": "x", "byMonthDay": [2]}, date(2027, 1, 2)))
        self.assertFalse(rtc.month_rule_allows({"id": "x", "byMonthDay": [1]}, date(2027, 1, 2)))


if __name__ == "__main__":
    unittest.main()
