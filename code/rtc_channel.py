#!/usr/bin/env python3
"""rtc_channel.py — 可插拔渠道 adapter 抽象（设计层，不接真实服务）。

这一层只回答一个问题：**以后要接任何渠道，怎样不用改核心判定链路**。

设计边界（务必先看）：
  - 本模块**不发起任何网络请求**，不读凭证、不猜投递目标。
  - 钉钉 / 飞书 / QQ 是**占位 adapter**：只定义接口与配置项，调用一律报「未接入」。
    真接之前需要用户定三件事：渠道优先级、凭证、投递目标（见 docs/channel-adapter.md）。
  - 微信 iLink 是现有通道的**薄骨架**：投递仍沿用「stdout → 宿主」契约，这里不重发。
  - `dry-run` 是本地验收入口：把要投的正文**写进本地文件**，绝不外发。
  - 不改 `rtc_core.py` 的判定逻辑，不增 `rtc.py` 子命令；本模块可独立 import。

配置读 `<workspace>/rules/channels.json`（不存在则用内置默认）：
    {
      "channels": {
        "dry-run":     {"enabled": true,  "target": ""},
        "weixin-ilink": {"enabled": true,  "target": ""},
        "dingtalk":    {"enabled": false, "target": "{{DINGTALK_TARGET}}"},
        "feishu":      {"enabled": false, "target": "{{FEISHU_CHAT_ID}}"},
        "qq":          {"enabled": false, "target": "{{QQ_OPEN_ID}}"}
      }
    }
凭证永远不写进仓库；配置里只放占位符，由部署环境注入。
"""

from __future__ import annotations

import json
import sys
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TextIO, runtime_checkable

import rtc_clock
import rtc_logcontract as logcontract

# ---------------------------------------------------------------- 默认配置


DEFAULT_CONFIG: dict[str, Any] = {
    "channels": {
        "dry-run": {"enabled": True, "target": ""},
        "weixin-ilink": {"enabled": True, "target": ""},
        "dingtalk": {"enabled": False, "target": ""},
        "feishu": {"enabled": False, "target": ""},
        "qq": {"enabled": False, "target": ""},
    }
}

# 未接入的统一口径：缺凭证、缺用户决策，二者缺一不可。
_NOT_CONNECTED = "未接入：需用户提供凭证并确认渠道优先级与投递目标（设计层不代用户决策）"

# enabled 的显式白名单（大小写不敏感，解析前 strip）。
# 不在白名单里的值一律 fail-closed，绝不用 bool(value) 把 "false" 之类非空字符串判成真。
_TRUE_STRINGS = frozenset({"true", "1", "yes"})
_FALSE_STRINGS = frozenset({"false", "0", "no"})


class NotConnectedError(RuntimeError):
    """渠道未接入：占位 adapter 的 send/receive 一律抛这个，绝不静默成功。"""


def _parse_enabled(value: Any, *, channel: str = "") -> bool:
    """严格解析 enabled：真 bool 或显式白名单字符串才认，其余一律 False（fail-closed）。

    只认 True/False 与 ``true/false/1/0/yes/no``（大小写不敏感、去首尾空白）。
    数字（含 1/0）、None、list、dict 以及其他字符串都不是合法启用值：一律不启用，
    并在 stderr 留一行类型诊断（沿用项目「失败说话、不阻断」口径）——
    不回显原始值，避免把配置里的敏感内容打进日志；绝不抛异常打断配置读取。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TRUE_STRINGS:
            return True
        if normalized in _FALSE_STRINGS:
            return False
    prefix = f"channel[{channel}]" if channel else "channel"
    print(
        f"{prefix}: enabled 值无法识别（类型 {type(value).__name__}），按未启用处理",
        file=sys.stderr,
    )
    return False


# ---------------------------------------------------------------- 数据结构


@dataclass(frozen=True)
class ChannelInfo:
    """渠道自述：注册表 describe_all 用它回答「有哪些渠道、什么状态」。"""

    name: str
    status: str  # ready / dry-run / not-connected
    note: str
    config_keys: tuple[str, ...] = ()
    # 渠道优先级由用户定（FR-4.3：中文渠道优先但不是必要条件）；设计层一律 undecided。
    priority: str = "undecided"


@dataclass(frozen=True)
class DeliveryResult:
    """一次 send 的结果。skipped=True 表示渠道禁用，adapter 根本没被调用。"""

    ok: bool
    channel: str
    target: str
    detail: str = ""
    skipped: bool = False


@runtime_checkable
class ChannelAdapter(Protocol):
    """渠道协议。新渠道只要实现这三个方法就能进注册表，核心不感知具体渠道。"""

    def send(self, message: str, target: str, *, window: str = "") -> DeliveryResult:
        """投递一条正文；target 为空时由注册表补配置里的默认目标。"""

    def receive(self, *, since: str = "") -> list[dict[str, Any]]:
        """取入站消息（如对方的「收到」回执）；设计层默认空列表。"""

    def describe(self) -> ChannelInfo:
        """自述身份、状态与所需配置项，供配置界面与验收使用。"""


@dataclass(frozen=True)
class ChannelConfig:
    """单个渠道的启用状态与默认投递目标（来自配置，不含凭证）。"""

    enabled: bool = False
    target: str = ""

    @classmethod
    def from_raw(cls, raw: Any, *, channel: str = "") -> ChannelConfig:
        """配置边界解析：只认 dict；enabled 严格解析，异常形状一律禁用，不放行渠道。"""
        if isinstance(raw, dict):
            return cls(
                enabled=_parse_enabled(raw.get("enabled", False), channel=channel),
                target=str(raw.get("target") or ""),
            )
        return cls()


# ---------------------------------------------------------------- 内置 adapter


class DryRunAdapter:
    """本地 dry-run：把正文追加进 outbox.jsonl，零网络、零外部副作用。"""

    def __init__(self, workspace: Path) -> None:
        self.workspace = Path(workspace)

    def outbox(self) -> Path:
        return self.workspace / "state" / "dry-run" / "outbox.jsonl"

    def _append(self, row: dict[str, Any]) -> None:
        path = self.outbox()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def send(self, message: str, target: str, *, window: str = "") -> DeliveryResult:
        self._append(
            {
                "at": rtc_clock.now().astimezone().isoformat(),
                "kind": "outbound",
                "channel": "dry-run",
                "target": target,
                "window": window,
                "message": message,
            }
        )
        return DeliveryResult(
            ok=True,
            channel="dry-run",
            target=target,
            detail=f"已写入本地 {self.outbox()}，未外发",
        )

    def record_inbound(self, message: str, *, sender: str = "") -> dict[str, Any]:
        """本地模拟一条入站消息，用来在 dry-run 下验证 receive 链路。"""
        row = {
            "at": rtc_clock.now().astimezone().isoformat(),
            "kind": "inbound",
            "channel": "dry-run",
            "sender": sender,
            "message": message,
        }
        self._append(row)
        return row

    def receive(self, *, since: str = "") -> list[dict[str, Any]]:
        path = self.outbox()
        if not path.exists():
            return []
        rows: list[dict[str, Any]] = []
        for line in logcontract.split_lines(path.read_text(encoding="utf-8")):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("kind") != "inbound":
                continue
            if since and str(row.get("at", "")) < since:
                continue
            rows.append(row)
        return rows

    def describe(self) -> ChannelInfo:
        return ChannelInfo(
            name="dry-run",
            status="dry-run",
            note="本地文件验收入口：正文落 state/dry-run/outbox.jsonl，绝不外发",
            config_keys=("enabled",),
        )


class WeixinILinkAdapter:
    """微信 iLink 薄骨架：现有通道已通，投递仍交给宿主 stdout（不在此发网络请求）。

    接收侧维持现状：对方的回执由 `rtc.py ack --source external` 写入，
    这里的 receive 只返回空列表，表示「本适配器不引入新的接收链路」。
    """

    def __init__(self, sink: TextIO | None = None) -> None:
        self._sink = sink

    def send(self, message: str, target: str, *, window: str = "") -> DeliveryResult:
        sink: TextIO = self._sink if self._sink is not None else sys.stdout
        print(message, file=sink)
        return DeliveryResult(
            ok=True,
            channel="weixin-ilink",
            target=target,
            detail="已交宿主 stdout（现有投递契约），本层不发起网络请求",
        )

    def receive(self, *, since: str = "") -> list[dict[str, Any]]:
        return []

    def describe(self) -> ChannelInfo:
        return ChannelInfo(
            name="weixin-ilink",
            status="ready",
            note="现有通道已通：stdout → 宿主投递；入站回执仍走 ack --source external",
            config_keys=("enabled", "target"),
        )


class _PlaceholderAdapter:
    """占位基类：只定义接口与配置项；未接入前 send/receive 一律拒绝，绝不静默成功。"""

    name: str = ""
    config_keys: tuple[str, ...] = ()
    note: str = _NOT_CONNECTED

    def __init__(self, *, reason: str = "") -> None:
        self._reason = reason or self.note

    def send(self, message: str, target: str, *, window: str = "") -> DeliveryResult:
        raise NotConnectedError(f"{self.name}: {self._reason}")

    def receive(self, *, since: str = "") -> list[dict[str, Any]]:
        raise NotConnectedError(f"{self.name}: {self._reason}")

    def describe(self) -> ChannelInfo:
        return ChannelInfo(
            name=self.name,
            status="not-connected",
            note=self._reason,
            config_keys=self.config_keys,
        )


class DingTalkAdapter(_PlaceholderAdapter):
    """钉钉占位：建议群机器人 webhook；需用户定优先级、凭证与目标群。"""

    name = "dingtalk"
    config_keys = ("enabled", "target", "webhook", "secret")
    note = "钉钉未接入：需用户提供 webhook/secret、确认投递目标群与渠道优先级"


class FeishuAdapter(_PlaceholderAdapter):
    """飞书占位：建议自建应用；需用户定优先级、app 凭证与目标 chat_id。"""

    name = "feishu"
    config_keys = ("enabled", "target", "appId", "appSecret", "chatId")
    note = "飞书未接入：需用户提供 appId/appSecret/chatId、确认渠道优先级"


class QQAdapter(_PlaceholderAdapter):
    """QQ 占位：建议官方机器人；需用户定优先级、app 凭证与目标 openId。"""

    name = "qq"
    config_keys = ("enabled", "target", "appId", "appSecret", "openId")
    note = "QQ 未接入：需用户提供 appId/appSecret/openId、确认渠道优先级"


# ---------------------------------------------------------------- 注册表


class ChannelRegistry:
    """渠道注册表：配置决定启用与否；禁用的渠道在 dispatch 时根本不调用 adapter。"""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self._adapters: dict[str, ChannelAdapter] = {}
        self._config: dict[str, ChannelConfig] = {
            str(name): ChannelConfig.from_raw(raw, channel=str(name)) for name, raw in (config or {}).items()
        }

    def register(self, adapter: ChannelAdapter, *, enabled: bool | None = None) -> None:
        name = adapter.describe().name
        self._adapters[name] = adapter
        if enabled is not None:
            old = self._config.get(name, ChannelConfig())
            self._config[name] = ChannelConfig(enabled=enabled, target=old.target)

    def get(self, name: str) -> ChannelAdapter:
        if name not in self._adapters:
            known = ", ".join(sorted(self._adapters)) or "（空）"
            raise KeyError(f"未注册的渠道：{name}（已注册：{known}）")
        return self._adapters[name]

    def is_enabled(self, name: str) -> bool:
        return self._config.get(name, ChannelConfig()).enabled

    def target_for(self, name: str) -> str:
        return self._config.get(name, ChannelConfig()).target

    def dispatch(self, name: str, message: str, *, target: str = "", window: str = "") -> DeliveryResult:
        """投递入口：先查启用状态，禁用直接 skipped，不触碰 adapter。"""
        if not self.is_enabled(name):
            return DeliveryResult(
                ok=False,
                channel=name,
                target=target,
                detail="渠道未启用（或尚未接入），跳过调用",
                skipped=True,
            )
        return self.get(name).send(message, target or self.target_for(name), window=window)

    def describe_all(self) -> list[ChannelInfo]:
        """按名字排序自述，便于配置界面与文档稳定输出。"""
        return [self._adapters[name].describe() for name in sorted(self._adapters)]


# ---------------------------------------------------------------- 配置装配


def config_path(workspace: Path) -> Path:
    return Path(workspace) / "rules" / "channels.json"


def load_config(workspace: Path) -> dict[str, Any]:
    """读渠道配置；文件不存在用内置默认，坏文件明确报错，不静默放行任何渠道。"""
    path = config_path(workspace)
    if not path.exists():
        return deepcopy(DEFAULT_CONFIG)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"渠道配置读不动：{path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("channels"), dict):
        raise ValueError(f"渠道配置格式不对（要 {{'channels': {{...}}}}）：{path}")
    return data


def build_registry(workspace: Path, config: dict[str, Any] | None = None) -> ChannelRegistry:
    """装配内置渠道：配置显式传入时优先，否则从 workspace 读。"""
    ws = Path(workspace)
    cfg = config if config is not None else load_config(ws)
    registry = ChannelRegistry(cfg.get("channels") or {})
    registry.register(DryRunAdapter(ws))
    registry.register(WeixinILinkAdapter())
    registry.register(DingTalkAdapter())
    registry.register(FeishuAdapter())
    registry.register(QQAdapter())
    return registry


# ---------------------------------------------------------------- gateway 注入桥接


@dataclass(frozen=True)
class GatewayOutcome:
    """鸭子类型对齐 rtc_gateway.AdapterOutcome：只提供对方读取的 accepted / detail。

    不 import rtc_gateway——两个模块可能在不同分支上演进，按属性名对齐即可。
    """

    accepted: bool
    detail: str = ""


class GatewayAdapterBridge:
    """把本层渠道包装成 rtc_gateway 可注入的 Adapter。

    rtc_gateway 的调用约定：send(message, channel, config, at) -> AdapterOutcome。
    本桥接只做签名与结果形态转换：不接真实服务、不写回执、不碰 rtc_core 判定链路。
    """

    def __init__(self, registry: ChannelRegistry, name: str) -> None:
        self._registry = registry
        self._name = name

    def send(self, message: str, channel: str, config: Any, at: Any) -> GatewayOutcome:
        # 桥接按注册名绑定渠道，渠道配置在 rules/channels.json，不共用 GatewayConfig；
        # channel / config / at 只为对齐网关签名而保留，本层不消费。
        try:
            result = self._registry.dispatch(self._name, message)
        except NotConnectedError as exc:
            return GatewayOutcome(accepted=False, detail=str(exc))
        return GatewayOutcome(accepted=result.ok, detail=result.detail)


def gateway_adapters(registry: ChannelRegistry) -> dict[str, GatewayAdapterBridge]:
    """生成可直接传给 rtc_gateway.dispatch(adapters=...) 的按名映射。"""
    return {info.name: GatewayAdapterBridge(registry, info.name) for info in registry.describe_all()}


def self_check(workspace: Path | None = None) -> int:
    """模块自检：打印渠道清单、dry-run 投递结果与入站回环；不触网，也不改 rtc.py 命令面。"""
    ws = Path(workspace) if workspace is not None else Path.cwd()
    registry = build_registry(ws)
    for info in registry.describe_all():
        print(f"{info.name}\t{info.status}\t{info.priority}\t{info.note}")
    result = registry.dispatch("dry-run", "channel self-check", window="self-check")
    print(f"{result.channel}\t{result.ok}\t{result.skipped}\t{result.detail}")
    adapter = registry.get("dry-run")
    if isinstance(adapter, DryRunAdapter):
        adapter.record_inbound("self-check inbound", sender="self-check")
    print(adapter.receive())
    bridge_outcome = gateway_adapters(registry)["dry-run"].send("self-check", "dry-run", None, None)
    print(bridge_outcome.accepted, bridge_outcome.detail)
    return 0


if __name__ == "__main__":
    raise SystemExit(self_check())
