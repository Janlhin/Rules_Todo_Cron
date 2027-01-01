#!/usr/bin/env python3
"""通知送达网关：一条消息推到多个渠道，逐路汇总、逐路留账。

为什么有这一层
--------------
审查大名单 §2.11.7：通知渠道不该让每个调用方各自实现一遍。统一 gateway
接收「一条消息 + 目标渠道列表」，调用各渠道 adapter，再把每路结果汇总。
借鉴 Heimdallr（国内渠道聚合）与 ntfy（topic 即地址、极简 HTTP 推送），
但**本模块不接任何真实外部服务**：内置 adapter 只有 dry-run 与本地文件，
渠道优先级、ntfy topic / Heimdallr key 等由用户决定后再接。

三态口径（与技能 §6.3 / docs/troubleshooting.md §2.2 一致）
-----------------------------------------------------------
    sent         已发出：渠道 adapter 接受（宿主收下），但**没有回执**
    delivered    已送达：拿到回执且 result=ok —— 「用户真的收到了」的唯一证据
    undelivered  未送达：adapter 失败，或回执 result=fail

关键约束：**gateway 不把「发出去」写成「已送达」**。回执是 `rtc.db` 的
`delivery_receipts` 表里那一行账（`result` 只有 ok / fail），所以落账时只有 `delivered` 写 ok；
`sent`（无回执）与 `undelivered` 都写 fail，并在 error 里说明原因——
无回执绝不冒充送达。三态在 `ChannelResult.status` 里保留，便于调用方区分
「宿主收下了但没确认」和「根本没发出去」。

回执写盘隔离
------------
落账（`record_delivery`）是文件系统 IO，可能抛 `OSError`。它与通道派发互相
独立：写盘失败只影响本路「是否记账」，绝不中断后续通道。此时三态 `status`
仍按投递证据判定（例如宿主接受但无回执仍是 `sent`，不冒充 `delivered`），
另由 `ChannelResult.ledger_written=False` + `ledger_write_error` 显式标记
「已发出但未记账」，调用方不会把没写成的账误当成记账成功。

配置驱动
--------
`GatewayConfig` 默认值全关：`channels=[]`、`failure_channel=None`、
`retry_on_failure=False`。配置可由 `load_config()` 从
`<workspace>/state/gateway.json` 读入。第二渠道对应 `--failure-deliver`：
任一主渠道硬失败（undelivered）时，向 `failure_channel` 补一条失败通知。

边界：不改 rtc_core 的判定逻辑与 CLI 命令面；不接真实服务；不碰其他渠道实现。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

# 公开 API 声明：本模块是注入式抽象层，dispatch / load_config 由上层调用方使用，
# 当前只在测试与文档中直接覆盖。列入 __all__ 明确其公开契约。
__all__ = [
    "SENT",
    "DELIVERED",
    "UNDELIVERED",
    "NO_RECEIPT",
    "GatewayConfig",
    "load_config",
    "AdapterOutcome",
    "Adapter",
    "DryRunAdapter",
    "FileAdapter",
    "ChannelResult",
    "GatewaySummary",
    "dispatch",
]

import rtc_clock
import rtc_core

# 三态；取值稳定，别在文档/测试里写死中文再做比较。
SENT = "sent"
DELIVERED = "delivered"
UNDELIVERED = "undelivered"

# 落账 error 的稳定标记：无回执不是「失败发送」，但同样不能算送达。
NO_RECEIPT = "no receipt (host accepted; delivery unconfirmed)"

ROLE_PRIMARY = "primary"
ROLE_FAILURE = "failure"

CONFIG_FILE = "state/gateway.json"

# 渠道名只允许作为 outbox 下的单层目录名；挡掉路径遍历、绝对路径与隐藏目录。
_CHANNEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _validate_channel(channel: str) -> str:
    if not isinstance(channel, str) or not _CHANNEL_RE.fullmatch(channel) or ".." in channel:
        raise ValueError(f"非法渠道名：{channel!r}")
    return channel


@dataclass
class GatewayConfig:
    """渠道与投递策略。默认全关、全本地 dry-run。"""

    channels: list[str] = field(default_factory=list)
    adapter_for: dict[str, str] = field(default_factory=dict)
    retry_on_failure: bool = False
    max_retries: int = 1
    failure_channel: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GatewayConfig:
        """从配置字典构造；未知字段直接报错，避免拼错键被静默忽略。"""
        known = {
            "channels",
            "adapter_for",
            "retry_on_failure",
            "max_retries",
            "failure_channel",
        }
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"gateway 配置未知字段：{', '.join(sorted(unknown))}")
        channels = data.get("channels", [])
        adapter_for = data.get("adapter_for", {})
        if not isinstance(channels, list) or not all(isinstance(x, str) for x in channels):
            raise ValueError("gateway 配置 channels 必须是字符串数组")
        for channel in channels:
            _validate_channel(channel)
        if not isinstance(adapter_for, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in adapter_for.items()
        ):
            raise ValueError("gateway 配置 adapter_for 必须是「渠道: adapter 名」对象")
        max_retries = data.get("max_retries", 1)
        if not isinstance(max_retries, int) or isinstance(max_retries, bool) or max_retries < 0:
            raise ValueError("gateway 配置 max_retries 必须是非负整数")
        failure_channel = data.get("failure_channel")
        if failure_channel is not None and not isinstance(failure_channel, str):
            raise ValueError("gateway 配置 failure_channel 必须是字符串或 null")
        if failure_channel is not None:
            _validate_channel(failure_channel)
        return cls(
            channels=list(channels),
            adapter_for=dict(adapter_for),
            retry_on_failure=bool(data.get("retry_on_failure", False)),
            max_retries=max_retries,
            failure_channel=failure_channel,
        )

    def adapter_name(self, channel: str) -> str:
        return self.adapter_for.get(channel, "dry-run")


def load_config(path: Path | None = None) -> GatewayConfig:
    """读配置；文件不存在就返回「全关」默认，不猜用户意图。"""
    target = path or (rtc_core.WORKSPACE / CONFIG_FILE)
    if not target.exists():
        return GatewayConfig()
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"gateway 配置必须是 JSON 对象：{target}")
    return GatewayConfig.from_dict(data)


@dataclass(frozen=True)
class AdapterOutcome:
    """adapter 的直接结果：宿主是否收下，以及一句可落账的说明。"""

    accepted: bool
    detail: str = ""


class Adapter(Protocol):
    """渠道适配器：把一条消息交给宿主，不负责回执。"""

    def send(self, message: str, channel: str, config: GatewayConfig, at: datetime) -> AdapterOutcome: ...


class DryRunAdapter:
    """默认 adapter：只宣布「宿主接受」，不连任何外部服务。"""

    def send(self, message: str, channel: str, config: GatewayConfig, at: datetime) -> AdapterOutcome:
        return AdapterOutcome(accepted=True, detail="dry-run: 宿主接受（未接真实服务，无回执）")


class FileAdapter:
    """本地文件 adapter：把消息追加到工作区里的 outbox，方便离线核对。"""

    def send(self, message: str, channel: str, config: GatewayConfig, at: datetime) -> AdapterOutcome:
        _validate_channel(channel)
        base = (rtc_core.WORKSPACE / "state" / "gateway-outbox").resolve()
        out = (base / channel / f"{at.date().isoformat()}.jsonl").resolve()
        if not out.is_relative_to(base):
            raise ValueError("渠道路径越界")
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(
                json.dumps(
                    {"at": at.isoformat(), "channel": channel, "message": message},
                    ensure_ascii=False,
                )
                + "\n"
            )
        return AdapterOutcome(accepted=True, detail=str(out))


DEFAULT_ADAPTERS: dict[str, Adapter] = {
    "dry-run": DryRunAdapter(),
    "file": FileAdapter(),
}


@dataclass(frozen=True)
class ChannelResult:
    """一路的结果：三态 + 是否发出 + 落账口径 + 回执是否真的写成。"""

    channel: str
    role: str
    message: str
    status: str
    accepted: bool
    attempts: int
    detail: str
    ledger_result: str
    ledger_error: str | None
    ledger_written: bool = True
    ledger_write_error: str | None = None


@dataclass(frozen=True)
class GatewaySummary:
    """一次 dispatch 的汇总。"""

    message: str
    window: str
    results: tuple[ChannelResult, ...]

    @property
    def sent(self) -> tuple[str, ...]:
        return tuple(r.channel for r in self.results if r.status == SENT)

    @property
    def delivered(self) -> tuple[str, ...]:
        return tuple(r.channel for r in self.results if r.status == DELIVERED)

    @property
    def undelivered(self) -> tuple[str, ...]:
        return tuple(r.channel for r in self.results if r.status == UNDELIVERED)

    def to_dict(self) -> dict[str, Any]:  # noqa - 公开序列化 API，由调用方使用；vulture 亦按 noqa 忽略，供调用方使用
        return {
            "message": self.message,
            "window": self.window,
            "sent": list(self.sent),
            "delivered": list(self.delivered),
            "undelivered": list(self.undelivered),
            "results": [asdict(r) for r in self.results],
        }


def _send_one(
    message: str,
    window: str,
    channel: str,
    role: str,
    config: GatewayConfig,
    registry: Mapping[str, Adapter],
    receipts: Mapping[tuple[str, str], str],
    at: datetime,
) -> ChannelResult:
    """发一路、判一态、写一行账。单路异常在这里收口，不拖垮其他路。"""
    adapter_name = config.adapter_name(channel)
    max_attempts = 1 + (config.max_retries if config.retry_on_failure else 0)
    accepted = False
    detail = ""
    attempts = 0
    for attempt in range(1, max_attempts + 1):
        attempts = attempt
        try:
            outcome = registry[adapter_name].send(message, channel, config, at)
            accepted, detail = outcome.accepted, outcome.detail
        except Exception as exc:  # noqa: BLE001 - 一路坏不能挡住其他渠道
            accepted, detail = False, f"{type(exc).__name__}: {exc}"
        if accepted:
            break

    receipt = receipts.get((window, channel), "")
    if not accepted:
        status = UNDELIVERED
        ledger_result = "fail"
        ledger_error = detail or "adapter rejected"
    elif receipt == "ok":
        status = DELIVERED
        ledger_result = "ok"
        ledger_error = None
    elif receipt == "fail":
        status = UNDELIVERED
        ledger_result = "fail"
        ledger_error = "receipt fail"
    else:
        # 宿主收下了，但没回执——只算「已发出」，账上必须记未送达。
        status = SENT
        ledger_result = "fail"
        ledger_error = NO_RECEIPT

    # 回执写盘是文件 IO，可能抛 OSError。它必须与通道派发隔离：写失败不能
    # 中断这一路的结果返回，更不能挡住后续 channel。写成与没写成要显式区分，
    # 不能让没落账的结果被当成记账成功。
    ledger_written = True
    ledger_write_error: str | None = None
    try:
        rtc_core.record_delivery(window, channel, ledger_result, ledger_error, at)
    except Exception as exc:  # noqa: BLE001 - 记账失败不能拖垮本路与后续渠道
        ledger_written = False
        ledger_write_error = f"{type(exc).__name__}: {exc}"
    return ChannelResult(
        channel=channel,
        role=role,
        message=message,
        status=status,
        accepted=accepted,
        attempts=attempts,
        detail=detail,
        ledger_result=ledger_result,
        ledger_error=ledger_error,
        ledger_written=ledger_written,
        ledger_write_error=ledger_write_error,
    )


def dispatch(
    message: str,
    window: str = "-",
    *,
    config: GatewayConfig | None = None,
    adapters: Mapping[str, Adapter] | None = None,
    receipts: Mapping[tuple[str, str], str] | None = None,
    at: datetime | None = None,
) -> GatewaySummary:
    """把一条消息推到配置里的所有渠道，逐路汇总、逐路写 delivery-record。

    ``receipts`` 由调用方在拿到宿主回执后提供，键是 ``(window, channel)``，
    值只有 ``ok`` / ``fail``。没有提供就是「无回执」，绝不写成已送达。
    """
    cfg = config or GatewayConfig()
    registry: Mapping[str, Adapter] = {**DEFAULT_ADAPTERS, **(adapters or {})}
    receipt_index: Mapping[tuple[str, str], str] = dict(receipts or {})
    when = at or rtc_clock.now(rtc_core._fixed_offset(rtc_core.DEFAULT_OFFSET))

    results = [
        _send_one(message, window, channel, ROLE_PRIMARY, cfg, registry, receipt_index, when)
        for channel in cfg.channels
    ]

    # 第二渠道（--failure-deliver）：任一主渠道硬失败才补通知；「已发出但无回执」
    # 不算硬失败，避免 dry-run 默认把第二渠道也刷一遍。
    if cfg.failure_channel and any(r.status == UNDELIVERED for r in results):
        results.append(
            _send_one(
                f"[投递失败] {message}",
                f"{window}:failure",
                cfg.failure_channel,
                ROLE_FAILURE,
                cfg,
                registry,
                receipt_index,
                when,
            )
        )

    return GatewaySummary(message=message, window=window, results=tuple(results))
