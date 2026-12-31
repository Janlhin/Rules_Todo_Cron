# 渠道 adapter：可插拔投递抽象（设计层）

> 本页描述的是**设计层**，不是真实渠道接入。代码在 `code/rtc_channel.py`，零第三方依赖。
> 钉钉 / 飞书 / QQ 目前是**占位 adapter**：只定义接口与配置项，调用一律明确报「未接入」。

## 1. 为什么有这一层

审查大名单把「渠道层：钉钉 / 飞书 / QQ」列为 ⚠️ 项，但渠道优先级**需用户定**，且 FR-4.3
明确「中文渠道优先但不是必要条件」——现在没有凭证、没有用户决策，真去接 API 是猜。

所以这里只做一件事：**把渠道变成可插拔的 adapter**，让以后接任何渠道都不用改核心。
借鉴 QwenPaw（一实例多通道、渠道与核心解耦）与 Heimdallr（国内渠道清单 + 统一 gateway），
但规避重栈：不引入 Docker / K8s / ChromaDB，不把数据放云端，不改判定链路。

## 2. 架构与边界

```
[宿主 / 未来的接入方]
        │  build_registry({{WORKSPACE_DIR}})  →  registry.dispatch(name, text)
        ▼
ChannelRegistry  ←读─  rules/channels.json（只放 enabled / target；凭证永不入库）
        │
        ├─ DryRunAdapter          dry-run          → state/dry-run/outbox.jsonl（本地，零网络）
        ├─ WeixinILinkAdapter     ready            → stdout → 宿主（现有通道，本层不联网）
        └─ DingTalk / Feishu / QQ not-connected    → 抛 NotConnectedError（占位）
```

硬性边界：

- **不 import 核心、不改判定**：`rtc_core.py` 的判定逻辑逐字不动，渠道层是独立模块。
- **不改 CLI 命令面**：不增 `rtc.py` 子命令、不改参数与退出码。
- **不写真实网络请求**：没有任何 HTTP 客户端、没有凭证读取、没有真实投递目标。
- **不冒充投递回执**：dry-run 只写自己的 `outbox.jsonl`；真正的投递回执仍由宿主按现有
  `delivery` 机制写，本层不碰 `delivery.log`。

## 3. 协议三方法

`ChannelAdapter` 是一个 `Protocol`，新渠道实现这三个方法即可进注册表：

| 方法 | 签名 | 语义 |
|---|---|---|
| `send` | `(message, target, *, window="") -> DeliveryResult` | 投递一条正文；`target` 为空时由注册表补配置默认目标 |
| `receive` | `(*, since="") -> list[dict]` | 取入站消息；设计层默认空列表，不引入新接收链路 |
| `describe` | `() -> ChannelInfo` | 自述名称、状态、所需配置项，供配置界面与验收使用 |

`ChannelInfo.status` 三态：`ready`（已通）/ `dry-run`（本地验收）/ `not-connected`（占位未接入）。
`ChannelInfo.priority` 一律 `undecided`——**渠道优先级由用户定，设计层不替用户排**。
`DeliveryResult.skipped=True` 表示渠道被配置禁用，adapter 根本没被调用。

## 4. 内置渠道状态

| 渠道 | 注册名 | 状态 | 说明 |
|---|---|---|---|
| 本地 dry-run | `dry-run` | `dry-run` | 正文落 `state/dry-run/outbox.jsonl`，零网络、零外部副作用 |
| 微信 iLink | `weixin-ilink` | `ready` | 现有通道已通：`stdout → 宿主`；入站回执仍走现有 `ack --source external` |
| 钉钉 | `dingtalk` | `not-connected` | 占位，需 webhook / secret + 目标群 + 优先级 |
| 飞书 | `feishu` | `not-connected` | 占位，需 appId / appSecret / chatId + 优先级 |
| QQ | `qq` | `not-connected` | 占位，需 appId / appSecret / openId + 优先级 |

**启用不等于接入**：即便把占位渠道的 `enabled` 改成 `true`，`dispatch` 仍会抛
`NotConnectedError`。这是刻意设计——防止「配置写好了」被误读成「已经接通了」。

## 5. 配置

配置放在 `{{WORKSPACE_DIR}}/rules/channels.json`，文件不存在时用内置默认（dry-run 与
微信 iLink 启用，三个中文渠道禁用）：

```json
{
  "channels": {
    "dry-run":      {"enabled": true,  "target": ""},
    "weixin-ilink": {"enabled": true,  "target": ""},
    "dingtalk":     {"enabled": false, "target": "{{DINGTALK_TARGET}}"},
    "feishu":       {"enabled": false, "target": "{{FEISHU_CHAT_ID}}"},
    "qq":           {"enabled": false, "target": "{{QQ_OPEN_ID}}"}
  }
}
```

- 配置里**只放占位符**，不写真实 token、密钥、chat_id、群号（见 `docs/contributing.md` 的隐私边界）。
- 坏格式文件明确报错，不会静默放行任何渠道。
- `ChannelConfig.from_raw` 对异常形状按「禁用」处理：配置错误不会打开投递通道。

### `enabled` 的取值与 fail-closed 规则

`enabled` **只接受真布尔**与**显式白名单字符串**（大小写不敏感，解析前去掉首尾空白）：

| 类别 | 接受的值 | 结果 |
|---|---|---|
| 真布尔 | `true` / `false`（JSON 里写 `true` / `false`，不加引号） | 原样 |
| 字符串（白名单） | `"true"` / `"1"` / `"yes"`（及大小写变体、带空白） | 启用 |
| 字符串（白名单） | `"false"` / `"0"` / `"no"`（及大小写变体、带空白） | 禁用 |

**其他任何值一律视为「未启用」（fail-closed）**：白名单外的字符串（如 `"maybe"`）、
数字（`1` / `0` 等）、`null` / `None`、数组 `[]`、对象 `{}` 都不会启用渠道。解析不会抛
异常打断配置读取；遇到无法识别的值时只在 stderr 留一行**类型诊断**（如
`channel[dingtalk]: enabled 值无法识别（类型 str），按未启用处理`），**不回显原始值**，
避免把配置里的敏感内容打进日志。缺 `enabled` 字段等价于 `false`，不告警。

> 之所以不用 `bool(value)`：非空字符串（包括 `"false"`）在 Python 里为真，会把禁用配置
> 误判成启用。显式白名单 + fail-closed 才符合「配置错误不会打开投递通道」的口径。

## 6. dry-run 怎么验

在临时工作区跑下面这段，确认渠道清单与落盘内容（不触网、不改核心）：

```python
from pathlib import Path
import sys

sys.path.insert(0, "code")
import rtc_channel as channel

ws = Path("{{WORKSPACE_DIR}}")
registry = channel.build_registry(ws)
print([(info.name, info.status) for info in registry.describe_all()])

result = registry.dispatch("dry-run", "这是一条测试提醒", window="smoke")
print(result)
print((ws / "state" / "dry-run" / "outbox.jsonl").read_text(encoding="utf-8"))
```

预期：清单含 5 个渠道；`result.ok is True` 且 detail 写明「未外发」；outbox 里多一行
`kind=outbound` 的 JSON 记录。入站链路用 `DryRunAdapter.record_inbound()` 模拟后 `receive()` 读回。

聚焦测试（只跑渠道层，不跑全量）：

```bash
python -m unittest discover -s code/tests -p "test_channel.py" -v
```

覆盖：注册表注册/查询/描述、dry-run 发送落盘、禁用渠道不调用 adapter、占位 adapter 明确报
未接入、配置加载与「启用不等于接入」、`enabled` 严格解析与 fail-closed（含 nqble 合成用例
`{"enabled": "false"}` 不得启用）。

## 7. 如何新增渠道

1. 在 `code/rtc_channel.py` 新增 adapter 类，实现 `send` / `receive` / `describe` 三方法。
2. 若需凭证，只在 `describe().config_keys` 声明键名；值由部署环境注入，**不进仓库**。
3. 在 `build_registry` 里注册；默认 `enabled=False`，等用户定了优先级 / 凭证 / 目标再打开。
4. 未拿到上述决策前，沿用 `_PlaceholderAdapter`：调用即抛 `NotConnectedError`，不静默成功。
5. 更新本页第 4 节状态表，并在 `code/tests/test_channel.py` 补对应用例。

## 8. 用户还需决定什么

| 决策项 | 为什么要用户定 | 设计层现状 |
|---|---|---|
| 渠道优先级 | FR-4.3「中文渠道优先但不是必要条件」；没有既有决策可继承 | `priority = "undecided"`，不替用户排序 |
| 凭证 | webhook / secret / appId / appSecret 等由用户在渠道侧生成 | 只声明 `config_keys`，不读取、不存储 |
| 投递目标 | 群 / chat_id / openId / iLink 会话由用户指定 | 配置只放占位符，默认目标为空 |
| 启用范围 | 哪些渠道真正启用是用户选择 | 默认只开 dry-run 与微信 iLink，中文渠道关闭 |

## 9. 风险与已知限制

- 渠道优先级未定：所有渠道 `priority = undecided`，不存在「默认按中文渠道优先」的行为。
- 真实凭证与网络代码未实现：三个中文渠道一旦 `dispatch` 即报未接入，不会出现「看似发出去了」。
- `receive` 在微信 iLink 与占位渠道不引入新链路：iLink 返回空列表，占位抛未接入；现有回执
  仍走 `ack --source external`。
- 本层是独立设计模块，尚未被任何运行时入口调用；接入真实渠道时需另行提案，并同步补凭证
  管理与投递回执的端到端验证。

## 10. 与通知网关（rtc_gateway）的对接

渠道层与 `rtc_gateway` 是两层，互不 import、不改判定链路：网关负责多渠道路由、重试、三态
（`sent` / `delivered` / `undelivered`）与 `delivery.log` 回执落账；渠道层负责 adapter 协议
与渠道骨架。两者签名不同——本层 `send(message, target, *, window="")`，网关
`send(message, channel, config, at)`——不能直接注入，需经薄桥接：

```python
import rtc_channel as channel
import rtc_gateway as gateway

registry = channel.build_registry(workspace)
summary = gateway.dispatch(
    message,
    window,
    adapters=channel.gateway_adapters(registry),
)
```

`gateway_adapters(registry)` 返回按渠道名索引的桥接映射，桥接返回鸭子类型
`GatewayOutcome(accepted, detail)`（对齐网关读取的两个属性，不跨分支 import）。
禁用渠道与占位未接入渠道一律 `accepted=False`，由网关统一写 fail 账，**不伪造回执**；
网关的 `config` / `at` 参数本层不消费。注意网关 `adapter_for` 缺省 `dry-run`，需在配置里
显式映射渠道 → adapter 名（`weixin-ilink` / `dingtalk` / `feishu` / `qq` / `dry-run`）才会
走到本层——这属于用户待定事项，设计层不替用户决定。
