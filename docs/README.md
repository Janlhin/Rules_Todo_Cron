# 文档索引

本目录存放架构、契约、协作、故障处置与审计记录；面向使用者的说明见根目录 [README.md](../README.md)。

## 架构与契约

| 文档 | 用途 | 路径 |
|---|---|---|
| 架构说明 | 分层架构、职责边界与可移植性 | [architecture.md](architecture.md) |
| 架构流程与复杂度风险 | 引擎主流程、模型介入边界、共享写热点与故障注入清单 | [architecture-flow.md](architecture-flow.md) |
| 业务契约 | plan → due → ack → rollover 的状态转换、输出与退出码 | [behavior-contract.md](behavior-contract.md) |
| 只追加日志契约 | audit / time-read / delivery 三流统一信封、时间戳、兼容读取与 `logs verify` 校验 | [logging-contract.md](logging-contract.md) |
| 意图旁路账本 | intents.json 结构、幂等键、TTL、告警节流与人工确认路径 | [intent-ledger.md](intent-ledger.md) |
| 时区模型 | IANA 时区、旧固定偏移回退、DST 与双时区换算口径 | [timezone.md](timezone.md) |
| 时间模型（JSCalendar） | JSCalendar 对象 / RFC 9557 字符串 / ICS 出口三层分工、单向生成、冲突与 DST 策略、默认值不写回 | [time-model.md](time-model.md) |
| 外部 NTP 时钟（唯一时间源） | `rtc_clock` 的 DoH + 源地址绑定采样、quorum 口径、健康退避与失败关闭；本机墙钟不可信 | [ntp-clock.md](ntp-clock.md) |
| 统一状态库 `state/rtc.db` | 唯一真相与兼容镜像的分工、镜像收编与只读路径口径、只追加流 | [state-rtc-db.md](state-rtc-db.md) |
| 类型契约 | JSON Schema 是唯一契约，TypeScript 类型由 schema 生成、只做编译期镜像 | [type-contract.md](type-contract.md) |
| ICS 交换契约 | RFC 5546 安全子集：PUBLISH / UID / DTSTAMP / SEQUENCE，不做 iTIP 调度 | [ics-contract.md](ics-contract.md) |
| NLU L0/L1 | 确定性中文时间解析：支持范围、不支持清单、歧义口径与依赖纪律 | [nlu-l0-l1.md](nlu-l0-l1.md) |
| 渠道 adapter 抽象 | 可插拔渠道设计层、配置与 dry-run 验收、用户待定事项 | [channel-adapter.md](channel-adapter.md) |
| 通知送达网关 | 渠道聚合层：一条消息多路投递、逐路留账与失败不静默 | [notify-gateway.md](notify-gateway.md) |
| 早晚报主动写作（方案调研） | 素材来源、兜底窗口与单一输出所有者：让模型按时点成文而不是被临时问 | [proactive-report-design.md](proactive-report-design.md) |
| 组提醒与 ack 挑选 | 联播窗口 `--repeat/--interval` 用法、停止口径与自动挑选优先级 | [repeat-windows.md](repeat-windows.md) |
| 来源与许可边界 | 与上游项目的关系、许可结论 | [attribution.md](attribution.md) |

## 协作与故障处置

| 文档 | 用途 | 路径 |
|---|---|---|
| 贡献指南 | 怎么改、占位符怎么填、什么不能提交 | [contributing.md](contributing.md) |
| 故障记录与上报（英文） | 本地错误到经批准提交 issue 的流程 | [incident-reporting.md](incident-reporting.md) |
| 故障记录与上报（简体中文） | 同上，中文版 | [incident-reporting.zh-CN.md](incident-reporting.zh-CN.md) |
| 排查指南 | 故障排查、备份与恢复 | [troubleshooting.md](troubleshooting.md) |
| 恢复流程 | 备份与还原步骤 | [RESTORE.md](RESTORE.md) |
| 远端私有仓库同步 | GitHub / GitLab / HuggingFace 私有库的第三层备份：配置、token、dry-run、恢复 | [remote-sync.md](remote-sync.md) |
| 重启唤醒 | 开机/登录钩子生成、wake 素材口径、零系统设置 rtc-due 唤醒 + 费用护栏、NTP 故障不误报/静默（issue #94/#104） | [boot-wake.md](boot-wake.md) |
| Hermes 宿主 shell hooks 注入探测 | `pre_llm_call` / `on_session_prompt` 实测结论、注入时机与只读探针环境（issue #183） | [host-hermes-hooks.md](host-hermes-hooks.md) |
| 一次性提醒宿主 one-shot（方案 E） | `rtc_once.py` 登记后按显式开关创建宿主原生定点任务、配置项与宿主失败口径（#296 / #297） | [host-oneshot.md](host-oneshot.md) |

## 记录与实测

| 文档 | 用途 | 路径 |
|---|---|---|
| 文档命令实测记录（2026-11-16） | 文档中命令面的实测留痕 | [verification-2026-11-16.md](verification-2026-11-16.md) |
| L2 集成验收记录（P7） | 七段 PR 叠栈验收矩阵、审计项定性与编号对照 | [l2-acceptance.md](l2-acceptance.md) |
| 审计回应 · 2026-11-09 | 外部审计包的逐条处置记录 | [audit/2026-11-09-response.md](audit/2026-11-09-response.md) |
