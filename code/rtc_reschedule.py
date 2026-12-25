#!/usr/bin/env python3
"""rtc_reschedule.py — 引用回复改期的确定性解析（前端翻译层）。

用户回提醒消息说「推迟半小时」「延后 30 分钟」「改到明天3点」时，本模块
用**封闭词表**识别改期意图，把时间部分交给 ``rtc_nlu`` 做 L0/L1 确定性
解析，再转成 ``ack --snooze N`` 已经支持的自日分钟数。

纪律：
  - 零模型、零第三方依赖；不读系统时间，``now`` 由调用方以 tz-aware
    datetime 注入（与 ``rtc_nlu`` 同口径）。
  - 不接 LLM：意图识别与时间解析全是确定性代码（审查大名单 §4 禁令）。
  - 只认封闭词表里的改期动词；没识别出来返回 ``intent=False``，调用方按
    普通 ack 处理，绝不误改期。
  - 识别到意图但跨日 / 无法解析 / 不是往后推 → ``intent=True`` 且
    ``minutes=None`` + 明确原因，由调用方非零退出码拒绝，不静默吞掉。
  - 与 ``rtc_once`` / ``rtc_event_cmd`` 同属前端翻译层；tick 判定链路不得
    依赖它（依赖纪律由 test_nlu 的静态 AST 白名单覆盖）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, tzinfo

import rtc_nlu

# ---------------------------------------------------------------------------
# 封闭词表
# ---------------------------------------------------------------------------

# 改期动词：长词在前，避免「晚点」抢先吃掉「晚一点」。
_RESCHEDULE_VERBS: tuple[str, ...] = (
    "晚一会儿",
    "晚一会",
    "晚一点",
    "晚一些",
    "晚点",
    "再过",
    "推迟",
    "延后",
    "延迟",
    "顺延",
    "改到",
    "改期",
    "挪到",
    "延到",
    "推到",
)

# 句首礼貌词（可缺省）；句尾语气词、时间部分前的连接词都不承载语义。
_POLITE_PREFIXES: tuple[str, ...] = ("能不能", "可不可以", "可以", "可否", "麻烦", "帮我", "帮忙", "请", "能")
_LEAD_CONNECTORS = "到至为成了在"
_TRAIL_PARTICLES = "吧啊呢嘛哈呀噢哦呗啦吗么"
_PUNCT_RE = re.compile(r"[。.！!？?；;，,、~～]")
# Check numeric separators before punctuation removal can join their digits.
# An HH:MM clock is a complete time token, so punctuation after it is a clause
# boundary (e.g.「改到9:30，5分钟后」), not a decimal separator.
_CLOCK_RE = re.compile(r"\d{1,2}\s*[:：]\s*\d{2}")
_DECIMAL_RE = re.compile(rf"\d(?:\s*(?:{_PUNCT_RE.pattern}|．))+\s*\d|(?<!\d)[.．]\s*\d")

_INTENT_RE = re.compile(
    r"^(?:(?:" + "|".join(re.escape(word) for word in _POLITE_PREFIXES) + r"))?"
    r"(?P<verb>" + "|".join(re.escape(word) for word in _RESCHEDULE_VERBS) + r")"
)

_FULLWIDTH_DIGITS = {chr(0xFF10 + i): str(i) for i in range(10)}


def _normalize(text: str) -> str:
    """全角数字转半角、去空白与标点；时间数字本身仍交给 ``rtc_nlu`` 归一化。"""
    text = "".join(_FULLWIDTH_DIGITS.get(ch, ch) for ch in text)
    text = _PUNCT_RE.sub("", text)
    return re.sub(r"\s+", "", text)


@dataclass(frozen=True)
class RescheduleParse:
    """解析结果。

    ``intent``：是否识别出改期意图；``False`` 时调用方按普通 ack 处理。
    ``minutes``：识别到意图且可同日执行时的推迟分钟数；否则为 ``None``。
    ``reason``：识别到意图但无法执行时给用户看的明确原因。
    """

    intent: bool
    minutes: int | None = None
    reason: str = ""


def parse_reply(text: str | None, now: datetime, tz: tzinfo) -> RescheduleParse:
    """从用户回复里确定性解析改期短语，产出 ``--snooze`` 可直接消费的分钟数。

    参数：
        text: 用户原话（ack 的 ``--text``）。空串 / ``None`` 视为无改期意图。
        now: 当前时刻，必须 tz-aware；模块内部不读系统时间。
        tz: 目标时区，传给 ``rtc_nlu.parse_phrase``。

    返回：见 :class:`RescheduleParse`。所有 ``rtc_nlu`` 异常都在这里收成
    ``intent=True, minutes=None`` + 原因，调用方只需看 ``minutes`` 是否为空。
    """
    if not text:
        return RescheduleParse(intent=False)

    normalized = _normalize(text)
    m = _INTENT_RE.match(normalized)
    if not m:
        return RescheduleParse(intent=False)

    if _DECIMAL_RE.search(_CLOCK_RE.sub(" ", text)):
        return RescheduleParse(
            intent=True,
            reason="现有契约不支持小数或分隔的数字；请使用整数分钟或「半小时」",
        )

    tail = normalized[m.end() :].lstrip(_LEAD_CONNECTORS).rstrip(_TRAIL_PARTICLES)
    if not tail:
        return RescheduleParse(
            intent=True,
            reason="没听出要推迟多久；说清「推迟 30 分钟」再试，或直接回「知道了」确认本次",
        )

    local_now = now.astimezone(tz)
    try:
        parsed = rtc_nlu.parse_phrase(tail, now, tz)
    except rtc_nlu.UnsupportedExpression as exc:
        return RescheduleParse(intent=True, reason=exc.reason)
    except rtc_nlu.NluError as exc:
        return RescheduleParse(
            intent=True,
            reason=f"现有契约不支持：没听懂「{tail}」里的改期时间（{exc}）",
        )

    # 跨日按 ``ack --snooze`` 的既有口径拒绝：只挪今天这一次，不跨夜。
    if parsed.crosses_midnight or parsed.date != local_now.date():
        return RescheduleParse(
            intent=True,
            reason=f"改期目标 {parsed.date_iso} 跨出今天，当天内不允许跨夜改期；跨日请走 postpone",
        )

    delta = int((parsed.moment - local_now).total_seconds() // 60)
    if delta <= 0:
        return RescheduleParse(intent=True, reason="只支持往后推迟，不支持提前或原地不动")
    return RescheduleParse(intent=True, minutes=delta)
