"""写命令分阶段耗时观测（issue #448）。

默认关闭；仅 ``RTC_PROFILE=1`` 或 ``--timing`` 时把分阶段耗时打到 stderr。
``rtc_core.main`` 为每条命令持有一次 :class:`WriteTiming` 上下文：审计记录按需
附带 ``elapsed_ms``（可选字段，允许空缺），不引入常驻后台监控或指标上报，
也不改变 stdout 与退出码契约。
"""

from __future__ import annotations

import contextlib
import os
import sys
import time
from collections.abc import Iterator
from contextvars import ContextVar
from typing import Any

# 输出顺序固定，与验收口径的四段一一对应；未在阶段标记内的耗时归到「转换」。
PHASE_LOAD = "账本加载"
PHASE_TRANSFORM = "转换"
PHASE_CAS = "CAS 写"
PHASE_INDEX = "索引重建"
PHASE_ORDER = (PHASE_LOAD, PHASE_TRANSFORM, PHASE_CAS, PHASE_INDEX)


class WriteTiming:
    """一次命令执行的阶段计时（单调时钟，阶段互斥累加）。"""

    def __init__(self) -> None:
        self._started = time.monotonic()
        self._tick = self._started
        self._stack: list[str] = []
        self._totals: dict[str, float] = {name: 0.0 for name in PHASE_ORDER}

    def _flush(self) -> None:
        now = time.monotonic()
        delta = (now - self._tick) * 1000
        owner = self._stack[-1] if self._stack else PHASE_TRANSFORM
        self._totals[owner] = self._totals.get(owner, 0.0) + delta
        self._tick = now

    def elapsed_ms(self) -> int:
        """整条命令耗时（毫秒）；口径同 ``rtc_due_wake.py`` 的 elapsed_ms。"""
        return int((time.monotonic() - self._started) * 1000)

    @contextlib.contextmanager
    def phase(self, name: str) -> Iterator[None]:
        self._flush()
        self._stack.append(name)
        try:
            yield
        finally:
            self._flush()
            self._stack.pop()

    def phases(self) -> list[tuple[str, float]]:
        return [(name, self._totals.get(name, 0.0)) for name in PHASE_ORDER]

    def emit(self) -> None:
        for name, ms in self.phases():
            print(f"[timing] {name}: {ms:.1f} ms", file=sys.stderr)
        print(f"[timing] 总计: {self.elapsed_ms()} ms", file=sys.stderr)


_CURRENT: ContextVar[WriteTiming | None] = ContextVar("rtc_write_timing", default=None)


def current_timing() -> WriteTiming | None:
    """当前命令的计时器；命令层之外返回 None。"""
    return _CURRENT.get()


def enabled(args: Any = None) -> bool:
    """是否输出 stderr 分阶段耗时：环境变量 RTC_PROFILE=1 或 --timing。"""
    if os.environ.get("RTC_PROFILE") == "1":
        return True
    return bool(getattr(args, "timing", False) or getattr(args, "timing_cmd", False))


@contextlib.contextmanager
def timing_context(*, emit: bool) -> Iterator[WriteTiming | None]:
    timing = WriteTiming()
    token = _CURRENT.set(timing)
    try:
        yield timing
    finally:
        _CURRENT.reset(token)
        if emit:
            timing.emit()


@contextlib.contextmanager
def phase(name: str) -> Iterator[None]:
    """标记一个阶段；无计时上下文时是零开销直通。"""
    timing = _CURRENT.get()
    if timing is None:
        yield
        return
    with timing.phase(name):
        yield
