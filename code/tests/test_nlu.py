#!/usr/bin/env python3
"""NLU L0/L1 确定性中文时间解析回归测试。

覆盖：五句必测短语、同族表达、周锚点歧义、月末 / 跨年、DST 边界、不支持表达、
确定性（同输入同 now 两次解析一致），以及 tick 路径零依赖的静态 + 运行时双重断言。

零外部依赖（tzdata 仅测试层补 Windows 时区库）。运行：
    python -m unittest code.tests.test_nlu -v
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_nlu  # noqa: E402

SH = ZoneInfo("Asia/Shanghai")
NY = ZoneInfo("America/New_York")

# 固定「现在」：2026-11-28 周六 10:15（+08:00）。测试不许读系统时间。
NOW = datetime(2026, 11, 28, 10, 15, tzinfo=SH)


def _parse(phrase: str, now: datetime = NOW, tz: tzinfo | None = SH) -> rtc_nlu.ParsedTime:
    return rtc_nlu.parse_phrase(phrase, now, tz)


class RequiredPhrasesCase(unittest.TestCase):
    """需求表点名的五句必测短语，结果钉死。"""

    def test_tomorrow_afternoon_three(self):
        r = _parse("明天下午三点")
        self.assertEqual(r.date_iso, "2026-11-29")
        self.assertEqual(r.hhmm, "15:00")
        self.assertTrue(r.crosses_midnight)

    def test_next_wednesday(self):
        # 2026-11-28 周六；下一个自然周的周三 = 2026-12-02。
        r = _parse("下周三")
        self.assertEqual(r.date_iso, "2026-12-02")
        self.assertEqual(r.hhmm, "09:00")
        self.assertTrue(r.crosses_midnight)

    def test_three_days_later(self):
        r = _parse("3天后")
        self.assertEqual(r.date_iso, "2026-12-01")
        self.assertEqual(r.hhmm, "10:15")
        self.assertTrue(r.crosses_midnight)

    def test_half_hour_later(self):
        r = _parse("半小时后")
        self.assertEqual(r.date_iso, "2026-11-28")
        self.assertEqual(r.hhmm, "10:45")
        self.assertFalse(r.crosses_midnight)

    def test_first_of_next_month(self):
        r = _parse("下个月1号")
        self.assertEqual(r.date_iso, "2026-12-01")
        self.assertEqual(r.hhmm, "09:00")
        self.assertTrue(r.crosses_midnight)


class FamilyExpressionsCase(unittest.TestCase):
    """同族表达：日锚点 / 时段 / 时刻 / 周锚点 / 相对时长 / 月锚点。"""

    def test_day_offset_words(self):
        cases = {
            "今天": "2026-11-28",
            "明天": "2026-11-29",
            "后天": "2026-11-30",
            "大后天": "2026-12-01",
            "昨天": "2026-11-27",
        }
        for phrase, expected in cases.items():
            with self.subTest(phrase=phrase):
                self.assertEqual(_parse(phrase).date_iso, expected)

    def test_day_duration_forms(self):
        self.assertEqual(_parse("3天后").date_iso, "2026-12-01")
        self.assertEqual(_parse("5天以后").date_iso, "2026-12-03")

    def test_period_shifts(self):
        self.assertEqual(_parse("凌晨1点").hhmm, "01:00")
        self.assertEqual(_parse("早上7点").hhmm, "07:00")
        self.assertEqual(_parse("上午11点").hhmm, "11:00")
        self.assertEqual(_parse("中午12点").hhmm, "12:00")
        self.assertEqual(_parse("下午3点").hhmm, "15:00")
        self.assertEqual(_parse("晚上8点半").hhmm, "20:30")

    def test_clock_minute_forms(self):
        self.assertEqual(_parse("下午三点半").hhmm, "15:30")
        self.assertEqual(_parse("下午两点十分").hhmm, "14:10")
        self.assertEqual(_parse("7:05").hhmm, "07:05")

    def test_weekday_forms(self):
        # 裸周 X：本周内未到取本周，已过顺到下周；今天正好是该周几就取今天。
        self.assertEqual(_parse("周一").date_iso, "2026-11-30")
        self.assertEqual(_parse("本周六").date_iso, "2026-11-28")
        self.assertEqual(_parse("下周一").date_iso, "2026-11-30")

    def test_relative_durations(self):
        self.assertEqual(_parse("2小时后").hhmm, "12:15")
        self.assertEqual(_parse("20分钟后").hhmm, "10:35")
        self.assertEqual(_parse("一个半小时后").hhmm, "11:45")
        self.assertEqual(_parse("半小时以后").hhmm, "10:45")

    def test_this_month_day(self):
        self.assertEqual(_parse("这个月20号").date_iso, "2026-11-20")
        # 「本」前缀同样在词表内，不能只吃掉「月5号」而把「本」留在外面。
        self.assertEqual(_parse("本月5号").date_iso, "2026-11-05")
        self.assertEqual(_parse("本月5号").hhmm, "09:00")

    def test_chinese_tens_and_am_noon(self):
        # 中文「十」字拆分（十点半 / 十一点）与上午 12 点归 0 点两条分支。
        self.assertEqual(_parse("晚上十点半").hhmm, "22:30")
        self.assertEqual(_parse("晚上十一点").hhmm, "23:00")
        self.assertEqual(_parse("上午12点").hhmm, "00:00")


class DefaultClockExplicitCase(unittest.TestCase):
    """T-015：默认 09:00 打只读标记，入口可显式提示用户确认 / 改时刻。"""

    def test_weekday_and_monthday_without_clock_are_marked(self):
        for phrase in ("下周三", "周三", "下个月1号", "本月5号"):
            with self.subTest(phrase=phrase):
                r = _parse(phrase)
                self.assertEqual(r.hhmm, "09:00")
                self.assertTrue(r.used_default_clock)

    def test_explicit_clock_and_inherited_now_not_marked(self):
        for phrase in ("下周三下午3点", "明天下午三点", "明天", "3天后", "半小时后"):
            with self.subTest(phrase=phrase):
                self.assertFalse(_parse(phrase).used_default_clock)

    def test_recurring_default_clock_marked_and_explicit_not(self):
        self.assertTrue(rtc_nlu.parse_phrase("每周一三五", NOW, SH, recurring=True).used_default_clock)
        self.assertFalse(rtc_nlu.parse_phrase("每周三晚上八点", NOW, SH, recurring=True).used_default_clock)

    def test_flag_is_read_only(self):
        r = _parse("下周三")
        with self.assertRaises(FrozenInstanceError):
            r.used_default_clock = False  # type: ignore[misc]


class WeekdayAmbiguityCase(unittest.TestCase):
    """今天就是周三时，「下周三」与「周三」的口径必须钉死。"""

    def setUp(self):
        # 2026-11-25 周三 10:00 +08:00。
        self.wed = datetime(2026, 11, 25, 10, 0, tzinfo=SH)

    def test_next_week_wednesday_is_next_natural_week(self):
        # 「下周三」= 下一个自然周的周三，不是「7 天后碰到的周三」，更不是今天。
        r = rtc_nlu.parse_phrase("下周三", self.wed, SH)
        self.assertEqual(r.date_iso, "2026-12-02")

    def test_bare_wednesday_is_today(self):
        r = rtc_nlu.parse_phrase("周三", self.wed, SH)
        self.assertEqual(r.date_iso, "2026-11-25")

    def test_this_week_wednesday_is_today(self):
        r = rtc_nlu.parse_phrase("本周三", self.wed, SH)
        self.assertEqual(r.date_iso, "2026-11-25")


class MonthEdgeCase(unittest.TestCase):
    """月末 / 跨年：「下个月1号」不能被月末天数夹住。"""

    def test_month_end_january_to_february_first(self):
        jan31 = datetime(2026, 1, 31, 9, 0, tzinfo=SH)
        r = rtc_nlu.parse_phrase("下个月1号", jan31, SH)
        self.assertEqual(r.date_iso, "2026-02-01")

    def test_december_rolls_into_next_year(self):
        dec31 = datetime(2026, 12, 31, 9, 0, tzinfo=SH)
        r = rtc_nlu.parse_phrase("下个月1号", dec31, SH)
        self.assertEqual(r.date_iso, "2027-01-01")


class DstBoundaryCase(unittest.TestCase):
    """DST 边界：相对时长走瞬时运算，日锚点按本地墙钟，全程 IANA 时区。"""

    def test_spring_forward_half_hour(self):
        # 2026-03-08 01:30 EST（-05:00）+ 30 分钟 = 07:00Z（03:00 EDT）。
        spr = datetime(2026, 3, 8, 1, 30, tzinfo=NY)
        r = rtc_nlu.parse_phrase("半小时后", spr, NY)
        self.assertEqual(r.moment.astimezone(UTC).isoformat(), "2026-03-08T07:00:00+00:00")

    def test_fall_back_half_hour(self):
        # 2026-11-01 01:30 EDT（-04:00，05:30Z）+ 30 分钟 = 06:00Z（01:00 EST）。
        # 时长走 UTC 往返相加，不在 DST 边界上按墙钟重算偏移。
        fall = datetime(2026, 11, 1, 1, 30, tzinfo=NY)
        r = rtc_nlu.parse_phrase("半小时后", fall, NY)
        self.assertEqual(r.moment.astimezone(UTC).isoformat(), "2026-11-01T06:00:00+00:00")

    def test_date_anchor_across_spring_forward(self):
        # 2026-03-07 纽约；「明天上午9点」= 2026-03-08 09:00 EDT = 13:00Z。
        before = datetime(2026, 3, 7, 20, 0, tzinfo=NY)
        r = rtc_nlu.parse_phrase("明天上午9点", before, NY)
        self.assertEqual(r.date_iso, "2026-03-08")
        self.assertEqual(r.moment.astimezone(UTC).isoformat(), "2026-03-08T13:00:00+00:00")


class PartialExpressionCase(unittest.TestCase):
    """整句必须被词表完整消费：部分匹配 / 二选一 / 复合时长一律拒绝。"""

    def _assert_unsupported(self, phrase: str) -> None:
        with self.assertRaises(rtc_nlu.UnsupportedExpression) as ctx:
            _parse(phrase)
        self.assertTrue(ctx.exception.reason.startswith("现有契约不支持："))

    def test_past_direction_rejected(self):
        # 「前」不在词表内：不能把 半小时前 当成 半小时后。
        self._assert_unsupported("半小时前")

    def test_compound_duration_rejected(self):
        # 复合时长不能只取第一段（1小时30分钟 不能变成 1小时）。
        self._assert_unsupported("1小时30分钟后")

    def test_alternative_days_rejected(self):
        # 二选一不能静默选第一个。
        self._assert_unsupported("明天或后天下午三点")

    def test_multiple_anchors_rejected(self):
        self._assert_unsupported("明天后天")

    def test_multiple_clocks_rejected(self):
        self._assert_unsupported("明天下午三点下午四点")

    def test_duration_with_anchor_rejected(self):
        self._assert_unsupported("明天1小时后")


class UnsupportedExpressionCase(unittest.TestCase):
    """契约表达不了的周期 / 集合表达：明确拒绝，不偷偷降级。"""

    def _assert_unsupported(self, phrase: str) -> None:
        with self.assertRaises(rtc_nlu.UnsupportedExpression) as ctx:
            _parse(phrase)
        self.assertTrue(ctx.exception.reason.startswith("现有契约不支持："))

    def test_yearly(self):
        self._assert_unsupported("每年11月5日交房租")

    def test_weekly_set(self):
        self._assert_unsupported("每周一三五锻炼")

    def test_monthly_last_workday(self):
        self._assert_unsupported("每月最后一个工作日复盘")

    def test_daily(self):
        self._assert_unsupported("每天早上8点吃药")


class RecurringExpressionCase(unittest.TestCase):
    """周期表达（recurring=True）：产出 RFC 5545 RRULE + 首个 occurrence 的 DTSTART。"""

    def _parse(self, phrase: str, now: datetime = NOW) -> rtc_nlu.ParsedTime:
        return rtc_nlu.parse_phrase(phrase, now, SH, recurring=True)

    def test_weekly_wednesday_eight_pm(self):
        # 2026-11-28 周六；下一个周三 = 2026-12-02，晚上八点 = 20:00。
        r = self._parse("每周三晚上八点")
        self.assertEqual(r.kind, "recurring")
        self.assertEqual(r.rrule, "FREQ=WEEKLY;BYDAY=WE")
        self.assertEqual(r.date_iso, "2026-12-02")
        self.assertEqual(r.hhmm, "20:00")
        self.assertEqual(r.dtstart, r.moment)
        self.assertEqual(r.dtstart.isoformat(), "2026-12-02T20:00:00+08:00")

    def test_weekly_monday_wednesday_friday(self):
        r = self._parse("每周一三五")
        self.assertEqual(r.kind, "recurring")
        self.assertEqual(r.rrule, "FREQ=WEEKLY;BYDAY=MO,WE,FR")
        # 三个命中日里最近的是周一 2026-11-30；缺时刻默认 09:00。
        self.assertEqual(r.date_iso, "2026-11-30")
        self.assertEqual(r.hhmm, "09:00")

    def test_daily_eight_am(self):
        # 今天 08:00 已过（now 10:15），首个 occurrence 顺到明天 08:00。
        r = self._parse("每天早上八点")
        self.assertEqual(r.kind, "recurring")
        self.assertEqual(r.rrule, "FREQ=DAILY")
        self.assertEqual(r.date_iso, "2026-11-29")
        self.assertEqual(r.hhmm, "08:00")

    def test_yearly_november_fifth(self):
        # 今年 11 月 5 日已过，周年纪念顺到明年。
        r = self._parse("每年11月5日")
        self.assertEqual(r.kind, "recurring")
        self.assertEqual(r.rrule, "FREQ=YEARLY;BYMONTH=11;BYMONTHDAY=5")
        self.assertEqual(r.date_iso, "2027-11-05")
        self.assertEqual(r.hhmm, "09:00")

    def test_monthly_first_day(self):
        r = self._parse("每月1号")
        self.assertEqual(r.kind, "recurring")
        self.assertEqual(r.rrule, "FREQ=MONTHLY;BYMONTHDAY=1")
        self.assertEqual(r.date_iso, "2026-12-01")
        self.assertEqual(r.hhmm, "09:00")

    def test_every_n_days(self):
        r = self._parse("每3天")
        self.assertEqual(r.rrule, "FREQ=DAILY;INTERVAL=3")
        self.assertEqual(r.date_iso, "2026-11-29")

    def test_every_n_weeks(self):
        r = self._parse("每2周")
        self.assertEqual(r.rrule, "FREQ=WEEKLY;INTERVAL=2")
        self.assertEqual(r.date_iso, "2026-12-05")

    def test_every_n_months(self):
        r = self._parse("每4个月")
        self.assertEqual(r.rrule, "FREQ=MONTHLY;INTERVAL=4")
        self.assertEqual(r.date_iso, "2026-12-28")

    def test_interval_one_omitted(self):
        # N=1 时不写 INTERVAL。
        r = self._parse("每1天")
        self.assertEqual(r.rrule, "FREQ=DAILY")

    def test_daily_alias_every_day(self):
        r = self._parse("每日")
        self.assertEqual(r.rrule, "FREQ=DAILY")

    def test_monthly_31_skips_short_months(self):
        # 11 月没有 31 号，顺到 12 月 31 日。
        r = self._parse("每月31号")
        self.assertEqual(r.rrule, "FREQ=MONTHLY;BYMONTHDAY=31")
        self.assertEqual(r.date_iso, "2026-12-31")

    def test_recurring_crosses_year_monthly(self):
        # 12 月 31 日说「每月 1 号」：下一次是次年 1 月 1 日。
        dec31 = datetime(2026, 12, 31, 9, 0, tzinfo=SH)
        r = rtc_nlu.parse_phrase("每月1号", dec31, SH, recurring=True)
        self.assertEqual(r.rrule, "FREQ=MONTHLY;BYMONTHDAY=1")
        self.assertEqual(r.date_iso, "2027-01-01")
        self.assertEqual(r.hhmm, "09:00")

    def test_recurring_crosses_year_yearly(self):
        dec31 = datetime(2026, 12, 31, 9, 0, tzinfo=SH)
        r = rtc_nlu.parse_phrase("每年11月5日", dec31, SH, recurring=True)
        self.assertEqual(r.date_iso, "2027-11-05")

    def test_recurring_repeat_parse_identical(self):
        first = self._parse("每周三晚上八点")
        second = self._parse("每周三晚上八点")
        self.assertEqual(first, second)
        self.assertEqual(first.dtstart, second.dtstart)

    def test_daily_future_slot_stays_today(self):
        early = datetime(2026, 11, 28, 7, 0, tzinfo=SH)
        r = rtc_nlu.parse_phrase("每天早上八点", early, SH, recurring=True)
        self.assertEqual(r.date_iso, "2026-11-28")
        self.assertEqual(r.hhmm, "08:00")

    def test_weekly_dedupes_repeated_day(self):
        r = self._parse("每周一一")
        self.assertEqual(r.rrule, "FREQ=WEEKLY;BYDAY=MO")

    def test_oneoff_still_parsed_with_recurring_flag(self):
        r = self._parse("明天下午三点")
        self.assertEqual(r.kind, "once")
        self.assertIsNone(r.rrule)
        self.assertEqual(r.date_iso, "2026-11-29")

    def test_invalid_yearly_date(self):
        with self.assertRaises(rtc_nlu.NluError):
            self._parse("每年2月30日")

    def test_monthday_out_of_range(self):
        with self.assertRaises(rtc_nlu.NluError):
            self._parse("每月32号")

    def test_year_month_out_of_range(self):
        with self.assertRaises(rtc_nlu.NluError):
            self._parse("每年13月5日")

    def test_interval_zero_rejected(self):
        with self.assertRaises(rtc_nlu.NluError):
            self._parse("每0天")

    def test_recurring_every_workday(self):
        r = self._parse("每个工作日早上八点")
        self.assertEqual(r.kind, "recurring")
        self.assertIn("FREQ=WEEKLY", r.rrule)
        weekday_part = r.rrule.split("BYDAY=")[1]
        self.assertEqual(weekday_part, "MO,TU,WE,TH,FR")
        self.assertEqual(r.hhmm, "08:00")


class RecurringExtendedShapeCase(unittest.TestCase):
    """T-014：隔周 / 每两周、每月最后一个工作日、每年第 N 周的周几与工作日形态。"""

    def _parse(self, phrase: str, now: datetime = NOW) -> rtc_nlu.ParsedTime:
        return rtc_nlu.parse_phrase(phrase, now, SH, recurring=True)

    def _assert_expands(self, parsed: rtc_nlu.ParsedTime, *, days: int = 400) -> list[datetime]:
        import rtc_rrule as rrule

        assert parsed.rrule is not None and parsed.dtstart is not None
        rule = rrule.parse_rrule(parsed.rrule)
        hits = rrule.expand_occurrences(
            parsed.dtstart, rule, parsed.dtstart, parsed.dtstart + timedelta(days=days)
        )
        self.assertEqual(hits[0], parsed.dtstart, "DTSTART 必须是 RRULE 展开的首个 occurrence")
        self.assertGreaterEqual(len(hits), 2, "周期规则必须能重复响铃")
        return hits

    def test_biweekly_chinese_forms(self):
        plain = self._parse("隔周锻炼")
        self.assertEqual(plain.rrule, "FREQ=WEEKLY;INTERVAL=2")
        self.assertEqual(plain.date_iso, "2026-12-05")
        self.assertEqual(plain.hhmm, "09:00")
        for alias in ("每两周", "每2周"):
            with self.subTest(alias=alias):
                other = self._parse(alias)
                self.assertEqual(
                    (other.rrule, other.date_iso, other.hhmm), (plain.rrule, plain.date_iso, plain.hhmm)
                )
        self.assertEqual(
            [h.date().isoformat() for h in self._assert_expands(plain)[:3]],
            ["2026-12-05", "2026-12-19", "2027-01-02"],
        )

        with_wd = self._parse("隔周周三下午三点")
        self.assertEqual(with_wd.rrule, "FREQ=WEEKLY;INTERVAL=2;BYDAY=WE")
        self.assertEqual(with_wd.date_iso, "2026-12-02")
        self.assertEqual(with_wd.hhmm, "15:00")
        self.assertEqual(
            [h.date().isoformat() for h in self._assert_expands(with_wd)[:3]],
            ["2026-12-02", "2026-12-16", "2026-12-30"],
        )
        fri = self._parse("每两周周五")
        self.assertEqual(fri.rrule, "FREQ=WEEKLY;INTERVAL=2;BYDAY=FR")
        self.assertEqual(fri.date_iso, "2026-12-04")

    def test_workday_aliases_unchanged_rule(self):
        for phrase in ("每个工作日", "每工作日"):
            with self.subTest(phrase=phrase):
                r = self._parse(phrase)
                self.assertEqual(r.rrule, "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR")
                self.assertEqual(r.date_iso, "2026-11-30")
                self.assertEqual(r.hhmm, "09:00")
                self.assertEqual(
                    [h.date().isoformat() for h in self._assert_expands(r)[:3]],
                    ["2026-11-30", "2026-12-01", "2026-12-02"],
                )
        self.assertEqual(self._parse("每个工作日早上八点").hhmm, "08:00")

    def test_monthly_last_workday_and_china_calendar(self):
        r = self._parse("每月最后一个工作日")
        self.assertEqual(
            r.rrule, "FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR,SA,SU;BYSETPOS=-1;X-RTC-CALENDAR=CN-WORKDAY"
        )
        self.assertEqual(r.date_iso, "2026-11-30")
        self.assertEqual(r.hhmm, "09:00")
        self.assertEqual(self._parse("每月最后一个工作日复盘").rrule, r.rrule)
        self.assertEqual(self._parse("每月最后一个工作日早上九点半").hhmm, "09:30")
        self.assertEqual(
            [h.date().isoformat() for h in self._assert_expands(r)[:3]],
            ["2026-11-30", "2026-12-31", "2027-01-29"],
        )
        # 2026-02-28 是春节调休补班（周六），按 rtc_holidays 口径即 2 月最后一个工作日。
        jan = datetime(2026, 1, 15, 10, 0, tzinfo=SH)
        rJan = self._parse("每月最后一个工作日", jan)
        self.assertEqual(rJan.date_iso, "2026-01-30")
        self.assertEqual(
            [h.date().isoformat() for h in self._assert_expands(rJan)[:2]],
            ["2026-01-30", "2026-02-28"],
        )

    def test_yearly_nth_week_weekday(self):
        r = self._parse("每年第3周的周三")
        self.assertEqual(r.rrule, "FREQ=YEARLY;BYDAY=WE;BYSETPOS=3")
        self.assertEqual(r.date_iso, "2027-01-20")
        self.assertEqual(r.hhmm, "09:00")
        self.assertEqual(self._parse("每年第三周周三").rrule, r.rrule)
        self.assertEqual(
            [h.date().isoformat() for h in self._assert_expands(r, days=366 * 3)[:3]],
            ["2027-01-20", "2028-01-19", "2029-01-17"],
        )
        with self.assertRaises(rtc_nlu.NluError):
            self._parse("每年第54周的周三")

    def test_extended_shapes_deterministic(self):
        for phrase in ("隔周周三", "每月最后一个工作日", "每年第3周的周三"):
            with self.subTest(phrase=phrase):
                self.assertEqual(self._parse(phrase), self._parse(phrase))


class RecurringRejectedShapeCase(unittest.TestCase):
    """即使打开周期开关，无确定口径或词表外形状依旧明确拒绝。"""

    def _assert_unsupported(self, phrase: str) -> None:
        with self.assertRaises(rtc_nlu.UnsupportedExpression) as ctx:
            rtc_nlu.parse_phrase(phrase, NOW, SH, recurring=True)
        self.assertTrue(ctx.exception.reason.startswith("现有契约不支持："))

    def test_monthly_last_named_weekday(self):
        self._assert_unsupported("每月最后一个周五")

    def test_workday_and_holiday(self):
        self._assert_unsupported("工作日提醒")
        self._assert_unsupported("节假日")

    def test_alternatives_and_end_conditions_rejected(self):
        # 前半段能匹配也不能只生成“每周三”再丢掉后半句。
        self._assert_unsupported("每周三或者周五下午三点")
        self._assert_unsupported("每周三下午三点直到年底")

    def test_single_character_conjunctions_and_second_clock_rejected(self):
        # #374：周期分支必须全句消费，不得静默截断「或 / 和 / 及 / 与」或第二个时刻。
        for phrase in (
            "每周一或周三",
            "每天下午三点或五点",
            "每周三下午三点或周五",
            "每周一和周三",
            "每天下午三点及五点",
            "每周一与周三",
            "每天下午三点五点",
        ):
            with self.subTest(phrase=phrase):
                self._assert_unsupported(phrase)


class RecurringNeverDowngradedCase(unittest.TestCase):
    """词表外的周期短语必须整句拒绝，不能丢掉「每…」按一次性登记。"""

    def test_unknown_recurring_phrase_is_refused(self):
        for phrase in (
            "每三天早上8点",
            "每两个月5号8点",
            "每三周周一早上8点",
            "每月月末晚上8点",
            "明天下午3点开会",
            "12月31日 9点",  # 此前丢掉日期，登记成今天 9 点
            "2099-06-06 09:00",
        ):
            with self.subTest(phrase), self.assertRaises(rtc_nlu.NluError):
                rtc_nlu.parse_phrase(phrase, NOW, SH, recurring=True)


class RecurringDisabledByDefaultCase(unittest.TestCase):
    """入口一次性契约：不开 recurring 开关时，周期短语仍按既有契约拒绝（行为不变）。"""

    def test_recurring_rejected_without_flag(self):
        for phrase in ["每周三晚上八点", "每天早上八点", "每月1号", "每年11月5日", "每3天"]:
            with self.subTest(phrase=phrase):
                with self.assertRaises(rtc_nlu.UnsupportedExpression) as ctx:
                    rtc_nlu.parse_phrase(phrase, NOW, SH)
                self.assertTrue(ctx.exception.reason.startswith("现有契约不支持："))


class OnceRegressionCase(unittest.TestCase):
    """一次性短语逐字段回归：既有字段含义不变，新增 kind/rrule/dtstart 对齐 moment。"""

    def test_required_phrases_once_shape(self):
        cases = {
            "明天下午三点": ("2026-11-29", "15:00"),
            "3天后": ("2026-12-01", "10:15"),
            "半小时后": ("2026-11-28", "10:45"),
            "下个月1号": ("2026-12-01", "09:00"),
        }
        for phrase, (date_iso, hhmm) in cases.items():
            with self.subTest(phrase=phrase):
                r = _parse(phrase)
                self.assertEqual(r.kind, "once")
                self.assertIsNone(r.rrule)
                self.assertEqual(r.dtstart, r.moment)
                self.assertEqual(r.date_iso, date_iso)
                self.assertEqual(r.hhmm, hhmm)


class RejectedPhraseCase(unittest.TestCase):
    """落在封闭词表之外、或日期 / 时刻越界：抛 NluError，不许静默兜底。"""

    def test_garbage(self):
        with self.assertRaises(rtc_nlu.NluError):
            _parse("嘀嘀嗒嗒")

    def test_invalid_month_day(self):
        # 11 月没有 31 号。
        with self.assertRaises(rtc_nlu.NluError):
            _parse("这个月31号")

    def test_filler_only_rejected(self):
        # 只有语法填充词、没有时间 token：仍按无法识别拒绝。
        with self.assertRaises(rtc_nlu.NluError):
            _parse("的")

    def test_naive_now_rejected(self):
        with self.assertRaises(rtc_nlu.NluError):
            rtc_nlu.parse_phrase("明天下午三点", datetime(2026, 11, 28, 10, 15))

    def test_out_of_range_clock(self):
        with self.assertRaises(rtc_nlu.NluError):
            _parse("下午25点")


class DeterminismCase(unittest.TestCase):
    """确定性证据：同输入 + 同 now 两次解析逐字段一致；模块源码无系统时间兜底。"""

    def test_repeat_parse_identical(self):
        first = _parse("下周三下午3点")
        second = _parse("下周三下午3点")
        self.assertEqual(first, second)
        self.assertEqual(first.moment, second.moment)

    def test_module_source_has_no_system_time_fallback(self):
        # AST 层扫描：解析器代码里不许出现 now() / today() / utcnow() 这类系统时间调用
        # （docstring 里提到词表不算）。
        tree = ast.parse((REPO / "code" / "rtc_nlu.py").read_text(encoding="utf-8"))
        forbidden = {"now", "today", "utcnow"}
        calls = [
            node.func.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        ]
        for attr in calls:
            self.assertNotIn(attr, forbidden, f"解析器不得读系统时间：{attr}()")


# ----------------------------------------------------------------------------
# tick 路径零依赖：静态扫描 + 运行时 sys.modules 双重断言
# ----------------------------------------------------------------------------

CODE_DIR = REPO / "code"
# 允许 import rtc_nlu 的交互入口 / 事件写命令层 / 引用回复改期翻译层；
# 判定链路模块一律不准碰它。rtc_core 只在 cmd_ack（用户交互）里惰性 import
# rtc_reschedule，模块加载时不会带上 NLU，运行时隔离断言依旧成立。
ALLOWED_IMPORTERS = {"rtc_once.py", "rtc_event_cmd.py", "rtc_reschedule.py"}
# rtc_plan / rtc_wake（due 入口）是模块级即跑 main 的 cron 薄壳，运行时探针不加载它们；
# 其依赖纪律由上方静态 AST 扫描覆盖。
CORE_MODULES = ["rtc_core", "rtc_archive", "rtc_brief", "rtc_history", "rtc_metrics", "rtc_recovery"]


def _imported_modules(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


class TickPathIsolationStaticCase(unittest.TestCase):
    """静态 AST：除交互入口外，任何 code 模块都不许 import rtc_nlu。"""

    def test_no_tick_module_imports_nlu(self):
        offenders: list[str] = []
        for path in sorted(CODE_DIR.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            imported = _imported_modules(tree)
            references_nlu = any(name == "rtc_nlu" or name.endswith(".rtc_nlu") for name in imported)
            if references_nlu and path.name not in ALLOWED_IMPORTERS:
                offenders.append(path.name)
        self.assertEqual(offenders, [], "tick / 判定链路不得依赖 rtc_nlu")

    def test_nlu_module_imports_no_core(self):
        # 反向也成立：解析器不许反向依赖核心模块，保持前端翻译层可独立测试。
        tree = ast.parse((CODE_DIR / "rtc_nlu.py").read_text(encoding="utf-8"))
        imported = _imported_modules(tree)
        self.assertFalse(any("rtc_core" in name or "rtc_once" in name for name in imported))


class TickPathIsolationRuntimeCase(unittest.TestCase):
    """运行时：全新子进程加载判定链路，sys.modules 里不得出现 rtc_nlu。"""

    def test_tick_modules_do_not_load_nlu(self):
        imports = ", ".join(CORE_MODULES)
        probe = (
            f"import sys;sys.path.insert(0, r'{CODE_DIR}');import {imports};print('rtc_nlu' in sys.modules);"
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertEqual(proc.stdout.strip(), "False", "tick 路径运行时不得加载 rtc_nlu")


class OnceScriptNluCase(unittest.TestCase):
    """rtc_once.py 自然语言入口端到端：临时工作条子进程实跑。

    入口层的「现在」由脚本自身注入；这里只钉结构与退出码，解析确定性由
    ``DeterminismCase`` 用注入 now 的单测保证。
    """

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-once-nlu-"))
        (self.ws / "rules").mkdir(parents=True)
        (self.ws / "state").mkdir(parents=True)
        routine = {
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
        (self.ws / "rules" / "routines.json").write_text(
            json.dumps(routine, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.once = CODE_DIR / "rtc_once.py"

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(self.once), *args, "--workspace", str(self.ws)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def _windows(self) -> list[dict[str, object]]:
        data = json.loads((self.ws / "rules" / "routines.json").read_text(encoding="utf-8"))
        return list(data["alarmWindows"])

    def _registered_once_windows(self, proc: subprocess.CompletedProcess[str]) -> list[dict[str, object]]:
        """断言入口成功落盘，并返回 once 窗口；失败时带子进程全部输出与落盘原文。"""
        raw = (self.ws / "rules" / "routines.json").read_text(encoding="utf-8")
        diag = f"rc={proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}\nroutines.json={raw}"
        self.assertEqual(proc.returncode, 0, diag)
        return [w for w in self._windows() if str(w.get("id", "")).startswith("once-")]

    def test_chinese_phrase_registers_oneoff(self):
        proc = self._run("明天下午三点", "看牙")
        wins = self._registered_once_windows(proc)
        self.assertEqual(len(wins), 1)
        win = wins[0]
        self.assertEqual(win["start"], "15:00")
        self.assertTrue(win["oneOff"])
        self.assertEqual(win["intervalMin"], 5)
        self.assertEqual(win["expectFires"], 1)
        self.assertEqual(win["validFrom"], win["validUntil"])
        # 日期格式合法即可；具体日历日由注入 now 的单测钉死，避免运行机时区干扰。
        self.assertRegex(str(win["validFrom"]), r"^\d{4}-\d{2}-\d{2}$")

    def test_recurring_expression_rejected_existing_exit_code(self):
        proc = self._run("每周一三五锻炼", "健身")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("现有契约不支持", proc.stderr)
        self.assertEqual([w for w in self._windows() if str(w.get("id", "")).startswith("once-")], [])

    def test_partial_expression_rejected_without_routine_mutation(self):
        # 部分匹配必须在落盘前拒绝：时刻表字节不变、没有新增一次性窗口。
        before = (self.ws / "rules" / "routines.json").read_bytes()
        proc = self._run("1小时30分钟后", "测试")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("现有契约不支持", proc.stderr)
        self.assertEqual((self.ws / "rules" / "routines.json").read_bytes(), before)
        self.assertEqual([w for w in self._windows() if str(w.get("id", "")).startswith("once-")], [])

    def test_unparseable_phrase_rejected(self):
        proc = self._run("嘀嘀嗒嗒", "测试")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("无法识别", proc.stderr)

    def test_phrase_and_date_flag_conflict(self):
        proc = self._run("明天下午三点", "看牙", "--date", "2026-11-15")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("不能同时指定", proc.stderr)

    def test_default_clock_notice_and_confirm_path(self):
        # 路径一：用户看到显式提示后确认默认 09:00，登记成功且 stdout 说明如何改写。
        proc = self._run("下周三", "周会")
        wins = self._registered_once_windows(proc)
        self.assertEqual(len(wins), 1)
        self.assertEqual(wins[0]["start"], "09:00")
        self.assertIn("未指定时刻，已按默认 09:00", proc.stdout)
        self.assertIn("改时刻", proc.stdout)

    def test_default_clock_override_path(self):
        # 路径二：用户按提示改写时刻，短语写明时刻后不再出现默认提示。
        proc = self._run("下周三下午3点", "周会")
        wins = self._registered_once_windows(proc)
        self.assertEqual(len(wins), 1)
        self.assertEqual(wins[0]["start"], "15:00")
        self.assertNotIn("未指定时刻，已按默认 09:00", proc.stdout)
        # HH:MM + --date 的结构化改写路径同样不提示。
        proc2 = self._run("16:30", "周会", "--date", "2027-01-06")
        wins2 = self._registered_once_windows(proc2)
        self.assertEqual(wins2[-1]["start"], "16:30")
        self.assertNotIn("未指定时刻，已按默认 09:00", proc2.stdout)

    def test_legacy_hhmm_path_unchanged(self):
        proc = self._run("15:00", "一次性-测试")
        wins = self._registered_once_windows(proc)
        self.assertEqual(len(wins), 1)
        self.assertEqual(wins[0]["start"], "15:00")
        # 缺省日期必须按时刻表时区取当天，与 plan 的清理基准一致；
        # 不能用进程本地日期（UTC 运行机跨午夜会被误判过期清掉）。
        expected_today = datetime.now(SH).date().isoformat()
        self.assertEqual(wins[0]["validFrom"], expected_today)


class RecurringEntryRegressionCase(unittest.TestCase):
    """入口级回归：新形状经 ``create --when`` 登记后，``plan`` / ``due`` 可重复响铃。"""

    ENV = dict(os.environ, PYTHONIOENCODING="utf-8", RTC_TEST="1")
    RTC = CODE_DIR / "rtc.py"

    def _fresh_ws(self) -> Path:
        ws = Path(tempfile.mkdtemp(prefix="rtc-nlu-entry-"))
        (ws / "rules").mkdir(parents=True)
        (ws / "state").mkdir(parents=True)
        routine = {
            "version": 1,
            "timezone": "Asia/Shanghai",
            "tzOffset": "+08:00",
            "dateTypes": {"workday": [1, 2, 3, 4, 5], "weekend": [0, 6], "holidayOverrides": []},
            "alarmWindows": [],
            "rollcalls": [],
            "phases": [],
        }
        (ws / "rules" / "routines.json").write_text(
            json.dumps(routine, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.addCleanup(shutil.rmtree, ws, ignore_errors=True)
        return ws

    def _cli(self, ws: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(self.RTC), "--workspace", str(ws), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.ENV,
        )

    def _check_occurrence(self, ws: Path, title: str, day: str, clock: str, *, should_fire: bool) -> None:
        plan = self._cli(ws, "plan", "--now", f"{day}T06:00:00+08:00")
        self.assertEqual(plan.returncode, 0, plan.stderr)
        state = json.loads((ws / "state" / "alarms.json").read_text(encoding="utf-8"))
        wins = [w for w in state.get("windows", []) if w.get("label") == title]
        due = self._cli(ws, "due", "--now", f"{day}T{clock}:00+08:00")
        self.assertEqual(due.returncode, 0, due.stderr)
        if not should_fire:
            self.assertEqual(wins, [], f"{day} 不应生成 {title} 的 occurrence")
            self.assertNotIn(title, due.stdout)
            return
        self.assertEqual([w["start"] for w in wins], [f"{day}T{clock}:00+08:00"])
        self.assertIn(title, due.stdout, f"{day} {clock} 应正确响铃")

    def test_extended_shapes_fire_repeatedly_through_entry(self):
        cases = [
            ("隔周周三下午三点", "隔周健身", "2026-12-02", "15:00", "2026-12-16", "15:00", "2026-12-09"),
            ("每月最后一个工作日", "月末复盘", "2026-11-30", "09:00", "2026-12-31", "09:00", "2026-12-30"),
            ("每年第3周的周三", "年度规划", "2027-01-20", "09:00", "2028-01-19", "09:00", "2027-01-27"),
            ("每个工作日早上八点", "工作日站会", "2026-11-30", "08:00", "2026-12-01", "08:00", "2026-12-05"),
        ]
        for phrase, title, d1, t1, d2, t2, skip in cases:
            with self.subTest(phrase=phrase):
                ws = self._fresh_ws()
                created = self._cli(
                    ws,
                    "create",
                    "--title",
                    title,
                    "--when",
                    phrase,
                    "--now",
                    "2026-11-28T10:15:00+08:00",
                )
                self.assertEqual(created.returncode, 0, created.stderr)
                self._check_occurrence(ws, title, d1, t1, should_fire=True)
                self._check_occurrence(ws, title, skip, t1, should_fire=False)
                self._check_occurrence(ws, title, d2, t2, should_fire=True)


if __name__ == "__main__":
    unittest.main()
