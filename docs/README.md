# 文档索引（目录地图）

本目录按「契约 → 设计 → 运维 → 流程 → 归档」分层；面向使用者的说明见根目录 [README.md](../README.md)，仓库结构说明见 [AGENTS.md](../AGENTS.md)。

## 目录定位

| 目录 | 定位 |
|---|---|
| `contracts/` | 契约与数据模型：各子系统对外承诺的稳定口径，是跨模块改动的唯一权威 |
| `runbooks/` | 运维手册：备份、恢复、排查、故障上报等「出事时照着做」的操作步骤 |
| `design/` | 设计文档：架构决策、方案调研与宿主集成探测的过程记录 |
| `meta/` | 流程与验收：怎么改这个仓库、来源许可边界、集成验收记录 |
| `archive/` | 一次性记录：历史验证留痕与已归档的证据存档，只读不更新 |

## contracts/（契约与数据模型）

| 文档 | 用途 |
|---|---|
| [behavior-contract.md](contracts/behavior-contract.md) | 业务契约：plan → due → ack → rollover 的状态转换、输出与退出码 |
| [logging-contract.md](contracts/logging-contract.md) | 只追加日志契约：audit / time-read / delivery 三流统一信封、时间戳、兼容读取与 `logs verify` 校验 |
| [ics-contract.md](contracts/ics-contract.md) | ICS 交换契约：RFC 5546 安全子集（PUBLISH / UID / DTSTAMP / SEQUENCE），不做 iTIP 调度 |
| [type-contract.md](contracts/type-contract.md) | 类型契约：JSON Schema 是唯一契约，TypeScript 类型由 schema 生成、只做编译期镜像 |
| [time-model.md](contracts/time-model.md) | 时间模型（JSCalendar）：对象 / RFC 9557 字符串 / ICS 出口三层分工、单向生成、冲突与 DST 策略、默认值不写回 |
| [timezone.md](contracts/timezone.md) | 时区模型：IANA 时区、旧固定偏移回退、DST 与双时区换算口径 |
| [repeat-windows.md](contracts/repeat-windows.md) | 组提醒与 ack 挑选：联播窗口 `--repeat/--interval` 用法、停止口径与自动挑选优先级 |
| [channel-adapter.md](contracts/channel-adapter.md) | 渠道 adapter 抽象：可插拔渠道设计层、配置与 dry-run 验收、用户待定事项 |
| [notify-gateway.md](contracts/notify-gateway.md) | 通知送达网关：渠道聚合层，一条消息多路投递、逐路留账与失败不静默 |
| [intent-ledger.md](contracts/intent-ledger.md) | 意图旁路账本：intents.json 结构、幂等键、TTL、告警节流与人工确认路径 |
| [state-rtc-db.md](contracts/state-rtc-db.md) | 统一状态库 `state/rtc.db`：唯一真相与兼容镜像的分工、镜像收编与只读路径口径、只追加流 |
| [ntp-clock.md](contracts/ntp-clock.md) | 外部 NTP 时钟（唯一时间源）：`rtc_clock` 的 DoH + 源地址绑定采样、quorum 口径、健康退避与失败关闭；本机墙钟不可信 |

## runbooks/（运维手册）

| 文档 | 用途 |
|---|---|
| [RESTORE.md](runbooks/RESTORE.md) | 恢复流程：备份与还原步骤 |
| [boot-wake.md](runbooks/boot-wake.md) | 重启唤醒：开机/登录钩子生成、wake 素材口径、零系统设置 rtc-due 唤醒 + 费用护栏、NTP 故障不误报/静默（issue #94/#104） |
| [troubleshooting.md](runbooks/troubleshooting.md) | 排查指南：故障排查、备份与恢复 |
| [incident-reporting.md](runbooks/incident-reporting.md) | 故障记录与上报（英文）：本地错误到经批准提交 issue 的流程 |
| [incident-reporting.zh-CN.md](runbooks/incident-reporting.zh-CN.md) | 故障记录与上报（简体中文）：同上，中文版 |
| [remote-sync.md](runbooks/remote-sync.md) | 远端私有仓库同步：GitHub / GitLab / HuggingFace 私有库的第三层备份：配置、token、dry-run、恢复 |

## design/（设计文档）

| 文档 | 用途 |
|---|---|
| [architecture.md](design/architecture.md) | 架构说明：分层架构、职责边界与可移植性 |
| [architecture-flow.md](design/architecture-flow.md) | 架构流程与复杂度风险：引擎主流程、模型介入边界、共享写热点与故障注入清单 |
| [proactive-report-design.md](design/proactive-report-design.md) | 早晚报主动写作（方案调研）：素材来源、兜底窗口与单一输出所有者，让模型按时点成文而不是被临时问 |
| [nlu-l0-l1.md](design/nlu-l0-l1.md) | NLU L0/L1：确定性中文时间解析的支持范围、不支持清单、歧义口径与依赖纪律 |
| [host-hermes-hooks.md](design/host-hermes-hooks.md) | Hermes 宿主 shell hooks 注入探测：`pre_llm_call` / `on_session_prompt` 实测结论、注入时机与只读探针环境（issue #183） |
| [host-oneshot.md](design/host-oneshot.md) | 一次性提醒宿主 one-shot（方案 E）：`rtc_once.py` 登记后按显式开关创建宿主原生定点任务、配置项与宿主失败口径（#296 / #297） |
| [audit-response-2026-11-09.md](design/audit-response-2026-11-09.md) | 审计回应 · 2026-11-09：外部审计包的逐条处置记录 |

## meta/（流程与验收）

| 文档 | 用途 |
|---|---|
| [contributing.md](meta/contributing.md) | 贡献指南：怎么改、占位符怎么填、什么不能提交 |
| [attribution.md](meta/attribution.md) | 来源与许可边界：与上游项目的关系、许可结论 |
| [l2-acceptance.md](meta/l2-acceptance.md) | L2 集成验收记录（P7）：七段 PR 叠栈验收矩阵、审计项定性与编号对照 |

## archive/（一次性记录）

| 文档 | 用途 |
|---|---|
| [verification-2026-11-16.md](archive/verification-2026-11-16.md) | 文档命令实测记录（2026-11-16）：文档中命令面的实测留痕 |
| [restore-evidence-2026-11-27/](archive/restore-evidence-2026-11-27/README.md) | 2026-11-27 恢复演练证据存档：原始命令输出已从工作树移除（见该目录 README 的取回方式），保留 MANIFEST.txt（完整清单与结论）与可复现脚本 drill-driver.ps1、probe_zip.py |
