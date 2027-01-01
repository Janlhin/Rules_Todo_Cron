# DECISIONS

追加式决策日志：某条被推翻时，新增一条说明「推翻哪条、为什么」，旧条保留；编号 D-xxx 保持不变。完整决策内容按主题拆分在 `docs/decisions/` 三个文件中（条目正文一字不改），本文件只保留快速索引。

字段约定照旧：编号 · 日期 · 决策 · 背景 · 被采纳方案 · 被否决的替代方案与理由 · 影响范围 · 复审条件。

| 决策号 | 标题 | 所在文件 |
|---|---|---|
| D-001 | 根目录实行白名单 | [docs/decisions/governance.md](docs/decisions/governance.md) |
| D-002 | 静态检查与类型检查选 ruff + mypy | [docs/decisions/governance.md](docs/decisions/governance.md) |
| D-003 | 类型检查先覆盖「可判定」范围，逐步收紧 | [docs/decisions/governance.md](docs/decisions/governance.md) |
| D-004 | 自动化入口统一 pwsh，禁止 cmd / bat | [docs/decisions/governance.md](docs/decisions/governance.md) |
| D-005 | 覆盖率阈值取实测基线，且必须逐季上调 | [docs/decisions/governance.md](docs/decisions/governance.md) |
| D-006 | `install.py` 留在根目录（白名单唯一技术性豁免） | [docs/decisions/governance.md](docs/decisions/governance.md) |
| D-007 | Git 钩子只做转发，规则唯一载体是 `verify.ps1` | [docs/decisions/governance.md](docs/decisions/governance.md) |
| D-008 | 核心按职责拆分，`rtc.py` 保留为单命名空间薄壳 | [docs/decisions/governance.md](docs/decisions/governance.md) |
| D-009 | 覆盖率阈值由「逐季上调」改为「直接落在目标值」 | [docs/decisions/governance.md](docs/decisions/governance.md) |
| D-010 | 死代码门禁用 vulture，置信度取 60，测试目录不进扫描 | [docs/decisions/governance.md](docs/decisions/governance.md) |
| D-011 | 根目录登记 CHANGELOG.md 与 SECURITY.md | [docs/decisions/governance.md](docs/decisions/governance.md) |
| D-012 | 时间模型改存 IANA 时区名，旧固定偏移保留兼容回退（#91） | [docs/decisions/time-and-events.md](docs/decisions/time-and-events.md) |
| D-013 | Event 模型迁移：布尔拼装改为 uid / rrule / owner / deadline / status 五维模型 | [docs/decisions/interaction-and-host.md](docs/decisions/interaction-and-host.md) |
| D-014 | 取消意图落独立旁路文件，当天 TTL，告警复用 #78 节流 | [docs/decisions/interaction-and-host.md](docs/decisions/interaction-and-host.md) |
| D-015 | L0/L1 中文时间解析用标准库自研，不引第三方 NLU 库 | [docs/decisions/interaction-and-host.md](docs/decisions/interaction-and-host.md) |
| D-016 | 取消撤销的痕迹复用审计流，只恢复当天账本实例（FR-3.4） | [docs/decisions/interaction-and-host.md](docs/decisions/interaction-and-host.md) |
| D-017 | L2 P1 事件模型先落派生影子账本，旧 JSON 真相源不动 | [docs/decisions/time-and-events.md](docs/decisions/time-and-events.md) |
| D-018 | 周期规则存 RFC 5545 RRULE 字符串，解析/展开引擎自研，不造 DSL、不引 dateutil | [docs/decisions/time-and-events.md](docs/decisions/time-and-events.md) |
| D-019 | 周期中文表达产出 RFC 5545 RRULE，解析层开关门控写路径 | [docs/decisions/time-and-events.md](docs/decisions/time-and-events.md) |
| D-020 | L2 事件台账以 `.ics` 为源真相，SQLite 仅作可重建只读索引（P2） | [docs/decisions/time-and-events.md](docs/decisions/time-and-events.md) |
| D-021 | L2 P5 事件级 CRUD 命令落影子账本，提醒策略先存形状、档位计算留 P3 | [docs/decisions/time-and-events.md](docs/decisions/time-and-events.md) |
| D-022 | L2 P6 查询：事件 + 旧窗口只读合并视图，周期事件按 occurrence 实例展开 | [docs/decisions/time-and-events.md](docs/decisions/time-and-events.md) |
| D-023 | 宿主落地口径：每轮注入落在 user 消息末尾、RTC_NOW 只告警、备份留 14 份、安装留痕 | [docs/decisions/interaction-and-host.md](docs/decisions/interaction-and-host.md) |
| D-024 | 一次性窗口最小 5 分钟（= 一个 tick），结束点加 90 秒宽限且只对 `oneOff` 生效 | [docs/decisions/interaction-and-host.md](docs/decisions/interaction-and-host.md) |
| D-025 | `--now` 只用于只读与预演，写命令默认拒绝 | [docs/decisions/interaction-and-host.md](docs/decisions/interaction-and-host.md) |
| D-026 | 重复代码度量选 pylint duplicate-code，阈值 < 3%，只扫生产代码 | [docs/decisions/governance.md](docs/decisions/governance.md) |
| D-027 | 锁协议已收敛为持久 sidecar + 操作系统持锁，T-012 以双进程实机验收收口 | [docs/decisions/governance.md](docs/decisions/governance.md) |
| D-028 | 一次性提醒登记时创建宿主原生 one-shot 任务，实现准点投递（方案 E） | [docs/decisions/interaction-and-host.md](docs/decisions/interaction-and-host.md) |
| D-029 | code/ 受限模块归并（修订 D-008）：rtc_due→rtc_wake、calindex/jsc 迁移→rtc_migrate，模块数 39→36 | [docs/decisions/governance.md](docs/decisions/governance.md) |
| D-030 | L0 契约改口：`rtc.db` 唯一状态真相 / JSCalendar 唯一事件模型 / `.ics` 仅导出（收口 D-017、D-020、D-021，#413） | [docs/decisions/time-and-events.md](docs/decisions/time-and-events.md) |
