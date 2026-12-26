"""中国法定节假日内置表（含调休补班），确定性、不联网。

数据来源：中国政府网《国务院办公厅关于 2026 年部分节假日安排的通知》
（国办发明电〔2025〕7 号，2025-11-04 发布）：
https://www.gov.cn/zhengce/zhengceku/202511/content_7047091.htm

使用口径：
- 用户 ``dateTypes.holidayOverrides`` 优先级最高（可覆盖内置表）；
- 可用 ``dateTypes.chinaHolidays=false`` 关闭内置表（非中国地区用户）；
- 只内置已发布年份；没有数据的年份自动退回「周几 → workday/weekend」判定。
"""

from __future__ import annotations

from datetime import date

# 官方通知里的放假区间（闭区间）+ 调休上班日。为了查询简单，逐日展开。
_CHINA_2026_HOLIDAY_RANGES: tuple[tuple[str, str, str], ...] = (
    ("2026-01-01", "2026-01-03", "元旦"),
    ("2026-02-15", "2026-02-23", "春节"),
    ("2026-04-04", "2026-04-06", "清明节"),
    ("2026-05-01", "2026-05-05", "劳动节"),
    ("2026-06-19", "2026-06-21", "端午节"),
    ("2026-09-25", "2026-09-27", "中秋节"),
    ("2026-10-01", "2026-10-07", "国庆节"),
)
_CHINA_2026_MAKEUP_WORKDAYS: tuple[tuple[str, str], ...] = (
    ("2026-01-04", "元旦调休上班"),
    ("2026-02-14", "春节调休上班"),
    ("2026-02-28", "春节调休上班"),
    ("2026-05-09", "劳动节调休上班"),
    ("2026-09-20", "国庆节调休上班"),
    ("2026-10-10", "国庆节调休上班"),
)


def _expand(
    ranges: tuple[tuple[str, str, str], ...],
    makeups: tuple[tuple[str, str], ...],
) -> dict[str, tuple[str, str]]:
    table: dict[str, tuple[str, str]] = {}
    for start_s, end_s, note in ranges:
        start, end = date.fromisoformat(start_s), date.fromisoformat(end_s)
        cur = start
        while cur <= end:
            table[cur.isoformat()] = ("holiday", note)
            cur = date.fromordinal(cur.toordinal() + 1)
    for day_s, note in makeups:
        table[day_s] = ("workday", note)
    return table


BUILTIN_CHINA_HOLIDAYS: dict[int, dict[str, tuple[str, str]]] = {
    2026: _expand(_CHINA_2026_HOLIDAY_RANGES, _CHINA_2026_MAKEUP_WORKDAYS),
}


def china_override(d: date) -> tuple[str, str] | None:
    """返回当天内置覆盖 ``(type, note)``；该年无内置数据返回 ``None``。"""
    year = BUILTIN_CHINA_HOLIDAYS.get(d.year)
    if not year:
        return None
    return year.get(d.isoformat())
