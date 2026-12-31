# 变更记录

本项目所有值得记录的变更都在此登记。格式遵循
[Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循
[语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### Added

- 2026-12-31：缝 B 契约补条目 `clock.calibrated`（消费方 OpenPrism#266 `/api/tzinfo` 预留）：`now --json` / `status --json` / `checkup --json` 的 `clock.calibrated` 定为强制字段（bool，必含不缺省；false = 外部 NTP 不可用已降级本机墙钟，见 `docs/ntp-clock.md` §6 新增字段表）；`code/rtc_http.py` 契约注释明确 `--json` 类命令读数统一包在 `params.data`、消费方对缺失按 null 容错、新增字段属向后兼容变更不动 contractVersion 主版本；新增 CLI 级与缝 B 级回归各 1 例（`test_clock_wiring.py` / `test_rtc_http.py` `NowContractTest`）。
- 2026-12-31：只读导出缓存边界回归与长期模拟扩展（#388/#269）：`rtc_tasks.py` `_write_export_view` 失败时恢复 `state/export/tasks.md` 只读位并补 6 例边界回归（`test_tasks_db.py`）；新增 `test_sim_horizon.py`，`tools/sim/rtc10y.py` 长期模拟支持 `--years` 10/30/50/100 年与动态里程碑抽样（`--milestone-limit`，new-year / leap-day / DST gap / DST fall-back），`--no-fast-metrics` help 与 `scale10.py` 注释按 `metrics_sync` 原生增量现状改写（旁路已删，统一走 `metrics_sync` + 每周 dump 节流）。
- 2026-12-31：新增缝 B 版本化 HTTP/JSON 适配层 `code/rtc_http.py`（仅标准库 `http.server`）：`POST /rpc` 命令表覆盖网关受控工具面常用命令（只读 status/schedule/history/due/plan 与写路径 create/add-window/edit/ack/postpone/cancel/complete/check 等），结构化响应（`contractVersion` / `code` / `rev` / `seq` / `params`）、审计账本派生结构化事件、`rev` 乐观锁与幂等键持久化去重、写路径禁伪造时刻、workspace 越界与路径穿越拒绝、异常脱敏；`AGENTS.md` 与 `scripts/verify.ps1` 的 vulture 豁免名单同步扩至 7 个（`D-010` 留演进注）；新增测试 25 例（#387）。
- 2026-12-29：方案 E（#296/#297）一次性提醒准点投递：新增宿主无关薄适配层 `code/rtc_oneshot_host.py`，`rtc_once.py` 登记成功后按显式开关（`RTC_ONESHOT=1` 或 `rules/host.json` 的 `oneshot.enabled: true`，默认关闭）只读查重并创建宿主原生 one-shot 定点任务；主 `*/5` cron 与常驻进程均不变，宿主失败一律 fail-open 并给准确 H 口径文案（见 `docs/host-oneshot.md`）。
- 2026-12-21：三条只追加流（`state/audit.jsonl` / `state/time-read.jsonl` / `state/delivery.log`）统一 v1 信封：`schemaVersion` / `id` / RFC 3339/9557 时间戳 / OTel 风格 `severityText`·`severityNumber` / `body` / `component` / `attributes`；新增 `contract/log.schema.json` 与 `docs/logging-contract.md`；`rtc.py logs verify` 结构校验入口；读取侧兼容旧格式与坏行 / 半行，旧行不重写不删除（#203）。
- 2026-12-21：任务清单切到 `state/tasks.db` 唯一真相（新增 `rtc_tasks.py`）：`rtc tasks` 命令面 `list` / `export` / `show` / `add` / `done` / `undo` / `edit` / `delete` / `prep` / `migrate`，状态 `open` / `done` / `skipped`，写事务原子、重复操作幂等、逐条进审计；`tasks.md` 改为从库导出的视图，手改不回写库；旧 `tasks-prep` 兼容入口委托 DB 路径；备份清单纳入 `tasks.db` 的 SQLite WAL 一致性快照；`status --context` / 简报注入任务摘要（Today / 遗留 / 每日数量 + 前几条）。
- 2026-12-20：#182 P4 L2 事件定义账本切到 JSCalendar 对象真相：新增 `state/jscalendar.json` 账本（`rtc_jscalendar_store.py`，逐条过契约校验）与迁移工具 `rtc_jscalendar_migrate.py`（dry-run、幂等、归档非破坏到 `state/legacy/`、manifest 留哈希）；`rtc_events` / `rtc_ics_sync` 读写路径改走 JSC 账本，迁移后不再双写旧 `events.json` / `.ics` 真相文件；备份清单纳入 `jscalendar.json`。执行态账本 `alarms.json` 仍按运行账本 / 审计保留（time-model §9）。
- 2026-12-20：#182 P3 JSCalendar ↔ ICS 双向转换薄层（`code/rtc_jscalendar_ics.py`）：`to_ics` / `from_ics` 覆盖事件字段、`x-rtc:` 扩展、`TZID`/`VTIMEZONE`/折行/`UID`/`STATUS`，周期规则与标准例外对象往返不丢；复用既有 `rtc_ics` 折行/转义/VTIMEZONE 原语，现有导出契约不动（issue #182 P3）。
- 2026-12-19：`due --dry-run` 只读预演契约补档：在临时影子副本上跑完整判定（开火 / 过期 / missed / 回执豁免 / 推迟），真实 `alarms.json`、`history.db`、`audit.jsonl`、心跳与简报块一字节不写，stdout 用 `[dry-run]` 说明「本来会写什么」；`due --help` 与 alarm-clock 技能文档明确警告不带 `--dry-run` 的 `due --now` 会真实写账本（issue #170）。
- 2026-12-19：时间源收敛为**外部 NTP 唯一可信**：新增 `code/rtc_clock.py`（DoH 现查真实 IP 并绑定物理源地址绕开 Clash TUN fake-ip；80 源、7 分区池，16 源/批最多 3 批，凑够 quorum 即停；同 IP 多域名只算一个样本，需 ≥3 个不同真实 IP 且 ≥3 个 region；60s 缓存 / 300s 兜底；健康文件退避 30→3600s 且永不永久拉黑；启动漂移识别）。全仓 36 处 `datetime.now()` 改用 `rtc_clock`，新增 `clock` 子命令（缺省只读缓存 / `--json` / `--refresh` / `--all`），`now` 与 `status` 展示时钟来源、offset 与健康计数；`--now` 仅只读查询 / dry-run 或 `RTC_TEST=1` 放行（无 `--allow-fake-time`）；拿不到可信外部时间退出 `3` 且零写入（失败关闭）。
- 2026-12-07：新增 `rebuild-ics`：从影子账本幂等重建 `calendar/<YYYY>.ics`，清掉没有事件的陈旧年份文件，连跑两次产物字节一致（issue #160）。
- 2026-12-06：备份改为 **Git 主账本 + 周度 zip 冷备**。`gitarchive` 把 `rules/`、`state/`、`calendar/`、`AGENTS.md`、`tasks.md` 放在仓库根目录，每天 commit 只记录真实变化；旧 `archive/<日期>/` 历史保留但不新增。zip 默认每 7 天一份（`zipEveryDays` 可配，`0` 关闭自动 zip），本地 Git 目录默认 `Hermes_RTC_Backup`。
- 2026-12-05：`status --context` 输出每轮注入模型上下文的权威时间块（now / 星期 / `planDate` / `planKind` / 是否跨日），账本损坏或缺失时仍作答并显式标注计划不可用；此前重启后模型只能从对话历史推断日期，跨日即错一天（issue #143）。
- 2026-11-28：`cancel --undo` 支持撤销当天的误取消：按审计流里的取消前快照逐字段恢复今天账本实例，当天有效；跨日 / 无痕迹 / 永久停用窗口拒绝复活，写入走既有 rev 乐观锁（FR-3.4）。
- 2026-11-26：引入本仓治理骨架（安全政策、变更记录、文档索引、PR 模板与 Dependabot 配置）；既有 `tests` 工作流与校验脚本保持不变。

### Changed

- 2026-12-31：`code/` 受限模块归并（D-029，修订 D-008）：`rtc_due.py` 并入 `rtc_wake.py`（同属 due tick 判定 + 停摆唤醒域；部署面 `install.py` / `platform/jobs.example.json` / `platform/hermes.md` / `rtc_oneshot_host.py` 默认 script 同步改指 `rtc_wake.py`，入口以无参或 `--due`=due tick、`--workspace`=唤醒素材消歧）、`rtc_calindex.py` 与 `rtc_jscalendar_migrate.py` 并入 `rtc_migrate.py`（离线迁移/派生索引同域，公开 JSC 入口冠 `jsc_` 前缀、新增 `--jsc` CLI）；模块数 39→36，保留 `rtc_plan.py` 薄壳；顺手修复 2 个基线即失败的 docs 旧路径测试；全量测试 1712 项 OK（skipped=7）。
- 2026-12-31：`DECISIONS.md`（28 条决策 D-001 ~ D-028）按主题拆分为 `docs/decisions/` 三个文件：`governance.md`（D-001 ~ D-011、D-026、D-027）、`time-and-events.md`（D-012、D-017 ~ D-022）、`interaction-and-host.md`（D-013 ~ D-016、D-023 ~ D-025、D-028），条目正文一字不改、编号不变；根 `DECISIONS.md` 重写为快速索引（决策号 | 标题 | 所在文件）。指向旧 DECISIONS 路径的当前口径引用同步更新：`AGENTS.md` 5 处、根 `README.md` 治理行、`scripts/check-root-whitelist.ps1` 2 处、`scripts/check-script-baseline.ps1` 1 处；`code/*.py` docstring 与 `docs/contracts/behavior-contract.md` 内为裸 `D-xxx` 编号引用（无路径），编号不变故无需改动。
- 2026-12-31：`docs/` 目录重组为按职责分组的子目录：`contracts/`（12 个契约与数据模型：behavior-contract、logging-contract、ics-contract、type-contract、time-model、timezone、repeat-windows、channel-adapter、notify-gateway、intent-ledger、state-rtc-db、ntp-clock）、`runbooks/`（6 个运维手册：RESTORE、boot-wake、troubleshooting、incident-reporting 及其中文版、remote-sync）、`design/`（7 个设计文档：architecture、architecture-flow、proactive-report-design、nlu-l0-l1、host-hermes-hooks、host-oneshot，`docs/audit/2026-11-09-response.md` 并入为 `audit-response-2026-11-09.md`）、`meta/`（contributing、attribution、l2-acceptance）；`docs/README.md` 重写为目录地图。全仓库指向旧 docs 路径的引用同步更新约 120 处：根 `README.md` / `AGENTS.md` / `SECURITY.md`、`DECISIONS.md` 36 处、`TASKS.md` 10 处、`code/*.py` 文档字符串 28 处、测试 5 处。

### Removed

- 2027-01-01：清理两个游离于 CI 之外的一次性脚本：`tools/rtc-labtest.py`（862 行手工实机自检脚本，含 11 处 xfail 与写死的 2026-11-xx 沙箱日期，回归场景已固化进 `code/tests/`）、`scripts/check_golden_fixtures.ps1`（15 行 M1-1 包装脚本，0 个调用者；`test_golden_fixtures.py` 已由 CI 的 unittest discover 直接执行）。`docs/design/architecture.md` 组件表同步删除对应行；两文件均可在 git 历史本次删除提交之前取回。
- 2026-12-31（按仓库所有者「最大化删除、留 git 历史」指令执行）：一次性记录与零引用调研稿整体移出工作树，不保留归档副本——`docs/restore-evidence/2026-11-27/` 全部 45 个文件、`docs/verification-2026-11-16.md`（文档命令实测留痕）、`docs/l2-acceptance.md`（L2 集成验收记录）、`docs/design/audit-response-2026-11-09.md`（外部审计逐条处置，545 行）、`docs/design/architecture-flow.md`（架构流程，与 architecture.md 重叠且零引用）、`docs/design/proactive-report-design.md`（早晚报方案调研，未落地）、`docs/contracts/repeat-windows.md`（组提醒用法，零引用，语义由 behavior-contract 覆盖）、`docs/contracts/type-contract.md`（零引用，类型契约由 `contract/*.schema.json` + `types/jscalendar.ts` + CI 漂移门禁承载）。均可在 git 历史中本次删除提交之前的版本取回（`git log --all --oneline -- <原路径>` + `git show <提交>:<路径>`，原路径下历史不变）；`docs/runbooks/RESTORE.md` §6.1 与验收项引用、`TASKS.md` T-006/T-024、`docs/README.md` 目录地图、根 `README.md`、`AGENTS.md` 删除授权边界与强制入口、`code/tests/test_sec_skills.py` 脱敏清单（改由全 docs/ 递归扫描测试承接）已同步改述。

### Fixed

- 2026-12-31：任务导出视图迁出工作区根，改落在只读缓存 `state/export/tasks.md` 并置只读（#384 第 5 条）：安装器不再在工作区根部署 `tasks.md`；`rtc tasks migrate` 导入旧工作区根 `tasks.md` 后归档到 `state/legacy/`（重名加时间戳），旧文件仍在时导出在 stderr 提示去处；同步文档、技能与测试。
- 2026-12-31：告警升级措辞区分「已响未确认」与「漏响（未响过）」（#384）：`escalation_notices` 把 `missed`（响过但没人确认 → 「已响未确认超过 30 分钟」）与 `never_fired`（整窗一次没响 → 「漏响（未响过）超过 30 分钟」，旧账本 `missed` 且 `fireCount == 0` 同义兼容）分开计数、分开成句，不再把响过的提醒说成「漏响」；`never_fired` 此前不进升级链，现在同样每轮提醒直到处理。
- 2026-12-31：alarm-clock 技能 §1 明确「起了 / 起床了」的判定规则（#384）：正在响（`ringing`）或当天已过期未确认（`missed`）时说 = `ack`；窗口还没到点（`pending`）时说 = `cancel --window <id>`（只取消今天，不是 ack）；拿不准先 `rtc.py status --context`，取消错了当天可 `cancel --undo`。
- 2026-12-31：README「已知限制」写明一次性提醒的投递粒度与准点误差上限约 5 分钟（`rtc-due` 每 5 分钟一跳；`rtc_once.py` 输出会写「最迟约 HH:MM 前发出」；要整分准点须在宿主开启方案 E 的宿主原生 one-shot，纯软件准点不在本版），并在 `docs/behavior-contract.md` 补 §2.3 手改 `routines.json` 的写入闸门口径（#384）。
- 2026-12-31：手改 routines.json 从「只告警」升级为显式闸门（#384）：印章摘要对不上时，`set-time` / `add-window`（非 `--dry-run`）/ `postpone` / `cancel`（含 `--undo`）/ `complete` / `disable` / `enable` / `remove-window` 与 `rtc_once.py` 一律退出 `3` 并提示 `--force-handedit`；显式带上才先重新盖章、把当前手改内容采纳为新基线再写。`plan` 在手改未确认时跳过过期一次性提醒清理，不再顺手盖章未确认的手改内容。
- 2026-12-31：JSONL 读取统一只按 `\n` 分行（`rtc_logcontract.split_lines`），修完 #381 的遗留位置：`verify_stream` 不再把 JSON 字符串里合法的 U+2028/U+2029/U+0085 报成两条半行，`rtc_channel` 入站、`rtc_due_wake` 唤醒日志与 `rtc_db` 三个旧格式解析器不再被 `splitlines()` 拆丢记录（`rtc_audit` 的上批修复抽出共用）。
- 2026-12-31（第二批）：对齐「真相源迁移后的派生表述」与可抄命令：`code/README.md` 主链路 5 条示例命令补 `--window`（原位置参数实跑必败）、`rtc_history` 角色改述为适配层；`AGENTS.md` 真相口径改述为 `state/rtc.db`、verify 步骤枚举补「TS 类型生成漂移」、注入位置改述为「本轮上下文末尾」；`docs/logging-contract.md` / `intent-ledger.md` / `time-model.md` / `l2-acceptance.md` / `architecture.md` / `behavior-contract.md` 的「alarms.json / history.db / jscalendar.json / .ics 唯一真相」表述改为 `state/rtc.db` 唯一真相 + 兼容镜像口径，状态表补 `never_fired`，`cancel --undo` 交叉引用改 §5e；`docs/RESTORE.md` 样例输出里的旧命令 `rtc.py archive backup` 改回 `rtc.py backup`；`docs/contributing.md` 依赖安装改用 `--require-hashes -r code/requirements-dev.lock`（补 vulture / pylint）、测试指引改 discover；`SECURITY.md` 威胁范围如实写明 NTP / DoH 出网校时；`contract/event.schema.json` description 与 `DECISIONS.md` D-017 / D-020 加演进注；`DECISIONS.md` D-027 与 `TASKS.md` T-012 的「`_try_acquire_lock` 全仓零命中」限定为 `rtc_core` 内；`docs/nlu-l0-l1.md` / `rules/routines.example.md` 修正 §5d / §5d.1 引用与「P3 未接线」旧述；`rtc_events.py` / `rtc_event_cmd.py` / `rtc_jscalendar_migrate.py` / `rtc_brief.py` docstring 同步。
- 2026-12-31（第一批）：清理过时文档引用与文档索引：`AGENTS.md` 强制入口的死代码检查命令补上与 `scripts/verify.ps1` 一致的 `--ignore-names row_factory,now_context,ics_escape`（原命令在当前 main 上命中 2 项并退出 3）；`code/README.md` 去掉已删除的 `metrics.mjs`（Node 旁路）说明、`#325` 两处缺陷更正为已由 PR #326 / #327 修复并合入、`jsonschema` 测试模块数改为实际的 6 个；默认 `AGENTS.md` 模板的命令白名单移除 `metrics.mjs`，`docs/attribution.md` 标注该模块已删除；`docs/README.md` 补登 `host-oneshot.md` / `ntp-clock.md` / `state-rtc-db.md` 三个条目；README 的 `code/` 模块数由 38 改为 39。
- 2026-12-07：事件与时刻表的写路径接通 `calendar/<YYYY>.ics`：`create` / `edit` / `complete` / `cancel`（含 undo）与 `set-time` / `add-window --update` / `disable` / `enable` / `postpone` / `cancel` / `complete` 落账后立即双写，沿用原 `UID` / 别名；此前只有迁移与 export 会碰 `.ics`，新建事件导不出（实测 3 条只出 2 条）（issue #160）。
- 2026-12-07：`.ics` 导出三处修正：`SUMMARY` 取 `title` 而不是落成 `UID`；`DTSTART` / `DTEND` 带 `TZID` 或换算正确的 UTC `Z`，不再写「墙钟 + Z」（导入手机日历整体偏 8 小时）；周期事件的 VEVENT 只表达定义，不再把当日 `STATUS` / `X-RTC-STATUS` 写进日程（issue #160）。
- 2026-12-07：`export` 与影子账本逐条对账，漂移时退出 `3` 并逐条列出缺 / 旧条目，不再静默少导；12-05 之前没有 `title` 的 legacy 影子事件由 `rebuild-ics` 从 `.ics` 的 `SUMMARY` 回填，标题为空不再被误判成漂移（issue #160）。
- 2026-12-08：一次性提醒不再因为 tick 晚半秒而整条漏响：`rtc_once.py` 的 `--window-min` 默认值与下限提到 **5 分钟**（= 一个 `due` tick，显式小于 5 拒绝，退出 `2`）；一次性窗口的结束点统一加 **90 秒宽限**（`one_off_effective_end`，命中 / 过期转 `missed` / `plan` 过期判定三处共用），周期与倒计时窗口判定逐字不变（issue #173）。
- 2026-12-05：备份清单补上 L2 真相层与审计流：`calendar/**/*.ics`、`state/history.db`（SQLite 一致性快照，含 WAL 已提交事务）、`state/audit.jsonl`、`state/events.json` 现在都会进本地 zip / gitarchive / remote-sync；此前白名单停在旧账本，备份包缺少这些文件。
- 2026-12-05：安装器默认开启三层：本地多盘 zip、本地 Git 镜像（有第二块盘时，`--no-git` 可关）、`calendar/*.ics` 迁移（`--no-ics` 可关）；老 `backup.json` 重装时自动补 `git` 段但不覆盖用户已有值。Git 无远端时只本地提交，status 显示「git 已提交」。
- 2026-11-29：RRULE 展开修正两处边界：省略 `window_to` 时 `UNTIL` 端点不再被半开查询上界丢掉；`WEEKLY` 候选按相对 `WKST` 的顺序排序，`WKST=SU` 不再出现周日/周一次序颠倒。
- 2026-11-29：NLU 解析器改为整句完整校验：`半小时前`、`1小时30分钟后`、`明天或后天下午三点` 这类部分匹配不再被静默改写成别的时间，统一按「现有契约不支持」拒绝；`本月5号` 的「本」前缀纳入月内日期词表。
- 2026-11-29：`create` 新建事件落事件账本并刷新派生日历索引（#182 P4 后真相为 JSCalendar 对象，`.ics` 仅导出出口）；`once` 事件由 occurrence 适配层投影进当天 plan，修复「落账了但永不调度」。

### Removed

- 2026-12-29：按待裁决 Q-001 / Q-003 删除已完成使命的一次性脚本 `tools/one-off/patch_metrics.py` 与旧 Node 统计旁路 `code/metrics.mjs`，同步清理安装器拷贝清单、安装测试、技能文档与活文档引用；主链路统计统一走 `rtc.py metrics`。历史审计与验证记录按删除授权边界保留。
