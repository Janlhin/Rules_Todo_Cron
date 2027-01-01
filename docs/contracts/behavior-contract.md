# 业务契约：plan → due → ack → rollover

> 数据契约管**形态**（`contract/*.schema.json`，见 [contract/README.md](../../contract/README.md)）；
> 本文管**行为**。两者不共用一把尺子，也不建两套门禁：行为测试与契约测试都跑在
> `scripts/verify.ps1` 的同一条链上。

**一句话**：本仓库不靠“文档写得对”来保证行为，而靠**每条行为在测试里有一条断言**。

## 1. 真实链路

```
plan（宿主 cron 每天一次）     从 rules/routines.json 确定性生成今天窗口
  ↓
due（宿主 cron 每 5 分钟）     到点投递：stdout = 正文；空 = 静默
  ↓
ack / check / cancel / …       用户交互：只改状态，stdout 永远为空
  ↓
rollover（次日 plan 时）       跨日：昨天终态归档进 history.db，今天重建
```

**没有**任务创建 API、任务数据库、进程内 Scheduler、失败重试队列、Agent 调用。
`--no-agent` 是设计决定：提醒到点由代码直接产出文案，不经过模型。

## 2. 状态转换表

窗口状态（`alarm-state.schema.json` 的 `state` 枚举）：

| 状态 | 含义 | 终态 |
|---|---|---|
| `pending` | 已生成，还没到点 | 否 |
| `ringing` | 正在响（`fireCount` 递增） | 否 |
| `delivered` | 一次性/复盘已送达，不等确认 | 是 |
| `acked` | 用户确认（或清单全部勾完） | 是 |
| `missed` | 到点没投递成功（`missedReason` 说明原因） | 是 |
| `never_fired` | 整窗零触发（一次都没响过），只告知不要求补确认 | 是 |
| `skipped` | 生成时已过期 / 暂停日 / 显式跳过 | 是 |
| `cancelled` | 用户取消 | 是 |

允许的转换（`→` 之外的组合一律视为 bug）：

| 起点 | 允许到 | 触发者 |
|---|---|---|
| `pending` | `ringing` / `skipped` / `missed` / `cancelled` | `due` / `plan` / `cancel` |
| `ringing` | `ringing`（下一 tick）/ `acked` / `delivered` / `missed` / `cancelled` | `due` / `ack` / `cancel` |
| `acked` / `delivered` / `missed` / `skipped` | `pending`（**仅** `check --undo` 撤销打勾，清单未勾完） | `check` |
| `cancelled` | 取消前状态（**仅**当天 `cancel --undo` 按痕迹回退，见 §5e） | `cancel --undo` |

三条不许发生的转换：

1. 终态 → `ringing`（除 `check --undo` / `cancel --undo` 两条受控回退）
2. `acked` → 任何「重新响」
3. 同一 `(window_id, 日期)` 同时存在两个状态

### 2.1 `missed` 的边界：只收口当日这一次，不掐断后续链（issue #129）

`missed` / `window_expired` 是**当日该次 occurrence 的终态**，不是整条提醒链或整个安排的终态。
「用户多次没回话」只会在账本里留下多条按日归档的 `missed` 记录，不会让后续日子静默消失。

- **判定范围**：`due` 只在窗口 `end` 已过且仍 `pending` / `ringing` 时标 `missed`
  （`code/rtc_core.py` 的过期分支，`missedReason=window_expired`）。到达 `expectFires`
  上限后的静默同样只发生在当天这个窗口内——剩余 tick 不外发、不改账本，等窗口 `end`
  过了再按上述规则标 `missed`。两者都不写 `rules/routines.json`，也不删除后续 occurrence。
- **后续 occurrence**：跨日第一轮 `plan`（或 `due` 激活 D+1 预排）按时刻表 / 事件 RRULE
  **重建新窗口**，`state=pending`、`fireCount=0`、`missedReason=None`。
  `carry_forward` / `_carry_windows_from_previous` 只把清单勾选与 `seq` 带到新一天，
  **不继承 `missed` 状态**。所以连续 N 天不回话，第 N+1 天照常生成并响。
- **用户回话怎么接回**：
  - 当天回话：`ack`（可省略 `--window`，自动挑在响 / 刚过期窗口，含 `missed` 同日宽限）
    把这次 `missed` 收口为 `acked`；想挪到晚一点用 `ack --snooze N`，只挪今天这一次。
  - 清单未勾完：`check --undo` 是终态回 `pending` 的唯一受控例外（见上表）。
  - 跨日回话：昨天已归档的 `missed` 不再 ack（退出 `4`）；直接确认当天新生成的在响窗口
    即可，不需要重建整个安排。
- **向用户解释**：到上限静默 =「今天这条不再重复响」，不是「以后都不响」；过期未确认 =
  「这次错过了」。标准说法：「这次错过了，明天的提醒照常。」不要说「系统坏了 /
  已取消 / 已停用」，也不要因此停掉 `rtc-due`（停了才是真的全不响）。
- **可审计**：每次 `due` 标 `missed` 都落一条 `action=due-missed` 到 `state/audit.jsonl`
  （带窗口前后快照与时间戳），次日 `plan` 落 `action=plan`；日切 `rollover` 把当天的
  `missed` / `host_outage` 连同原因归档进 `history` 与快照 `results`。按日回放可核对
  「哪天错过、哪天照常响」。

### 2.2 一次性窗口的最小宽度与结束点宽限（issue #173）

`due` 每个 tick 只在 `now` 那一刻判定一次，tick 的启动时刻不受窗口控制（常见是
`11:35:00.5` 这类整分之后半秒）。窄于一个 tick 的一次性窗口因此可能整条落在两个
tick 之间，`now <= end` 精确比较**必然**失败，窗口永不投递并以 `missed` /
`fireCount=0` 收场。支持口径如下（两处都有测试钉住）：

- **最小宽度 = 一个 tick（5 分钟）**：`rtc_once.py` 的 `--window-min` 默认 5，
  显式小于 5 **拒绝**（退出 `2`，提示可执行的原话），上限仍是 30。规律是
  「窗口必须至少跨过一个 tick」——4 分钟窗口在 tick 抖动下没有命中机会。
- **结束点宽限 = 90 秒，只对 `oneOff` 生效**：命中判定与「过期转 missed」都用
  `effective_end = end + 90s`（`code/rtc_core.py` 的 `one_off_effective_end`）。
  `plan` / `build_windows` 的过期判定用同一份口径，否则到点后半秒生成的计划会先把
  窗口标成 `skipped / late_plan`，后面再宽限也没有窗口可响。
- **宽限不是追补**：90 秒 < 一个 tick。上一个 tick 之后整整 5 分钟的 tick
  （如 `11:40:00.5`）仍判 `missed`，任意陈旧的一次性提醒不会被补响。
- **其他窗口逐字不变**：周期窗口 / 倒计时窗口的 `start`、`end` 判定与宽限无关，
  只在 `[start, end]` 内命中。
- **已知限制：23:5x 起点被钳到 23:59**。`rtc_once.py` 保留 `min(start + 宽度, 23:59)`
  的既有钳制（窗口不跨午夜），所以 `23:56` + 5 分钟落地只有 3 分钟宽、不足一个 tick：
  日内最后一个 tick（`23:59:00.5`）靠 90 秒宽限仍能命中，跨午夜的 tick（次日 `00:00`）
  **不补响**。深夜提醒要么接受「当天最后一跳」语义，要么把时刻挪到次日 `00:00` 之后。

### 2.3 手改 `rules/routines.json` 的写入闸门（issue #384）

- 印章 `state/routine-seal.json` 的摘要与当前文件对不上 = 文件被 RTC 之外的东西改过。
- 此时所有会写时刻表的命令（`set-time` / `add-window`（非 `--dry-run`）/ `postpone` / `cancel`（含 `--undo`）/ `complete` / `disable` / `enable` / `remove-window`）与 `rtc_once.py` 一律退出 `3`，stderr 提示 `--force-handedit`；拒绝发生在任何副作用（意图登记 / 账本 / 审计）之前。事件级 `--uid` / `--alias` 路径不写时刻表，不受此闸门约束。
- 带 `--force-handedit`：先把当前文件重新盖章（手改内容被显式采纳为新基线），再执行本次写入。
- 时刻表文件缺失（印章还在）单独按「找不到时刻表」处理：写命令同样退出 `3`，提示先恢复（如 `state/backups/routines.program-last.json`），不报成外部手改；即便带 `--force-handedit` 也不放行、不盖空印章。
- `plan` 不做写入闸门：照常出计划并告警；但手改未确认或时刻表缺失时跳过过期一次性提醒清理，不写回、不盖章。
- `add-window --dry-run` 照旧只读放行（不写盘）。

## 3. 输出与退出码契约

| 命令 | stdout | 退出码 | 诊断 |
|---|---|---|---|
| `plan` | 空 | 0（含冲突）/ 3（配置非法） | stderr 一行 |
| `due` | 正文或空（**写冲突时为空**，唯一例外见 §5b 恢复归档已落盘的提示） | 0 / 3 | stderr |
| `ack` | 空 | 0 / 2（重试耗尽）/ 3（外部回调参数不全、`--snooze` 非正整数或跨夜）/ 4（找不到窗口或日期不符） | stderr |
| `check` / `cancel` / `postpone` / `complete` / `disable` / `enable` / `remove-window` | 空 | 0 / 2 / 3 / 4 | stderr |
| `history` / `events` / `stats` / `status` / `checkup` | 正文 | 0 / 4 | stderr |

**冲突诊断口径**：`plan` / `due` / `ack` 发生写冲突时不写额外的冲突状态文件，只向 stderr 输出一行诊断；`plan` / `due` 保持空 stdout 与退出 0（见 §4），`ack` 重试耗尽时退出 2。

**stdout 就是投递通道。** 非空 = 用户会收到一条消息；空 = 静默。所以：
交互命令的 stdout 必须为空，冲突时 `due` 的 stdout 也必须为空；唯一例外：停摆恢复归档已成功落盘时，其提示在后续 fire 写冲突时仍投递（§5b），因为它陈述的是已落盘事实、不是未写成的提醒正文。

- **同刻多条**：`due` 在一个 tick 内收集所有命中的窗口，一次提交（`rev` 只 +1），
  多条文案用空行分隔一起输出；单条命中的输出与旧版逐字节一致。某条窗口已达
  `expectFires` 上限只跳过它自己，不能挡住同一 tick 后面的窗口。

**退出码 2 不等于“这次失败要通知用户”**：宿主 `--failure-deliver` 会把非零退出变
成一条失败通知。正常竞态不是失败，因此 `due` / `plan` 冲突**退出 0**；
只有 `ack` 在 3 次重读都写不进去时才退出 2。

### 3.1 时区口径（#91）

- 时刻表时区以 `timezone`（IANA 名）为准；缺省回退旧格式 `tzOffset` 固定偏移，再缺省回退 `+08:00`。回退链与 Windows 缺 tzdata 的限制见 `docs/timezone.md`。
- 运行时只用标准库 `zoneinfo`；`tzdata` 只在 dev/test 与 CI 测试层，不进运行时依赖。
- `.ics` 导出必须带时区：UTC 瞬时用 `Z` 后缀，本地事件用 `TZID` + `VTIMEZONE`，**不允许浮动时间**。
- `schedule --json` 仍是纯 JSON 到 stdout；退出码语义（0 / 3 / 4 等）不变。

### 3.2 查询筛选（FR-2.3）

`history` / `schedule` / `stats` 新增两个可选参数，只做只读过滤，不改既有参数语义与退出码：

- `--q <关键词>`：窗口 id / label / 事件正文的大小写不敏感子串匹配；中文按原字符匹配、不分词。
- `--kind <类型>`：按窗口类型精确过滤，取值集合与 `contract/alarm-state.schema.json` 的 `window.type` enum 一致：`fixed` / `oneoff` / `appointment`；`cancelled` 是覆盖在类型之上的粘性状态，不是类型。
- 两参数同时给为 AND。过滤后空结果退出 `0`（空数组 / 空表），不当错误；非法 `--kind` 退出 `4`，stderr 给出可选类型清单。
- 不带任何过滤参数时，文本与 `--json` 输出与改前逐字节一致；带过滤时 `--json` 顶层键与条目形状不变，只是条目变少。
### 3.3 L2 事件台账存储口径（P2 / D-020）

> 状态说明：本节描述 #116 旧 `.ics` 设计层（已随 #117–#124 落 main）。#182 口径：JSCalendar（RFC 8984）对象为模型真相，ICS（RFC 5545）仅作导出/交换出口。P3（PR #229）的 JSCalendar↔ICS 转换、P4（本 PR）的账本替换已落地：迁移后事件定义真相为 `state/jscalendar.json`，旧 `events.json` / `.ics` 归档 `state/legacy/` 且运行时不再读、不再双写。下列 `.ics` 真相表述属旧层历史契约，保留作迁移对照；执行态账本 `alarms.json` 不在事件定义迁移范围。

- **源真相**：`calendar/<YYYY>.ics`（RFC 5545，UTF-8 无 BOM、CRLF、75 octet 折行）。按事件 `DTSTART` 年份归文件；跨年事件在结束年份文件留一段 `X-RTC-CROSS-YEAR` 交叉引用，合并查询按 `UID` 去重，主记录取开始年份那份。
- **只读索引**：`state/calendar-index.db` 是派生缓存，不是真相；删除整个库后 `rebuild` 可从全部 `.ics` 零成本重建。索引查询与直扫 `.ics` 逐条对账，字段不一致即以 `.ics` 为准。
- **冲突口径**：索引与 `.ics` 不一致时**以 `.ics` 为准**；陈旧记录只剔除并往 stderr 留一行可读告警，索引不反向改写 `.ics`，读取路径不做静默重建。
- **影子派生视图**：`state/events.json` 是面向旧读路径（P3 occurrence 适配器）的派生影子副本，不是真相。`--to-ics --apply` 在写完 `.ics`、重建索引后，**从 `.ics` 逐条重建这份影子视图**，保证适配器读到的核心判定字段与真相一致，不读到迁移前的陈旧快照。影子视图只背 §5c 契约字段；`.ics` 专有扩展（`summary` / `categories` / `tzid` / `unknown` / `crossYear` / `rev` / `dtstamp`）留在真相层，不进派生视图。重建幂等；迁移前已有的影子账本随备份留存，回滚时按 manifest 恢复或删除。
- **迁移**：`rtc_migrate.py --to-ics` 默认 dry-run；`--apply` 真跑前自动备份（`.ics` 目录、索引、影子账本 + 旧文件快照与哈希 manifest）；写完 `.ics`、重建索引后接着从 `.ics` 重建影子派生视图；重跑幂等（旧 id 命中别名保留原 `UID`，不重生；影子视图事件集合与核心字段不漂移）；`--rollback <备份目录>` 按 manifest 恢复，影子产物一并还原或删除。旧 `routines.json` / `alarms.json` 全程只读，迁移后留在原地，不删不改。
- **本批边界**：P2 只落地 `.ics` 真相层、索引重建与迁移工具；不改 `plan` / `due` / `ack` 的判定，不做 RRULE 实例展开（P3）、不接 NLU（P4）、不开放 CRUD 命令面（P5）、不做查询筛选与导出命令（P6）。

### 3.3.1 写路径双写与导出对账（#160）

- **双写**：`create` / `edit` / `complete` / `cancel`（含 `--undo`）与窗口级 `set-time` / `add-window --update` / `disable` / `enable` / `postpone` / `cancel` / `complete` 成功落账后，立即把当前视图合并进 `calendar/<YYYY>.ics`（`code/rtc_ics_sync.py`），沿用原 `UID` / 别名，不重生、不换 `UID`。序列化仍走 `rtc_ics.write_events`：临时文件 + `os.replace` + 快照 CAS；失败不留半截 `.ics`。同步失败不回滚已落账的影子账本 / 时刻表，下一次写命令重读后自愈。
- **标题与摘要**：`SUMMARY` 取值顺序 `title` → `summary` → `UID`，不再把 UUID 写进标题。12-05 之前的影子账本不存标题，标题只存在于 `.ics` 的 `SUMMARY`：`rebuild-ics` 会把 `SUMMARY` 回填进影子 `title`（已有标题一律不动），对账时空影子标题视为 legacy、不算漂移。
- **时刻与时区写出**：能加载 IANA 时区时写 `DTSTART;TZID=<IANA>` / `DTEND;TZID=<IANA>`；加载不了（如 Windows 缺 `tzdata`）按该事件固定偏移换算成**正确的 UTC `Z`**。**不允许把墙钟直接当 `Z` 写出去**——那是导入手机日历整体偏 8 小时的根因。
- **周期事件的日程定义**：`kind=recurring` 的 VEVENT 只表达定义，不写当日 `STATUS` / `X-RTC-STATUS`；一次性事件的 `done` / `cancelled` 仍写 `CONFIRMED` / `CANCELLED`（`done` 不写 `COMPLETED`，见 #169）。当日执行状态留在 `alarms.json` / `history`，不污染日程定义。
- **条数对账与重建**：`list` / `export` 共用一条读路径（`calendar/*.ics` 在就直扫，否则回退影子账本）。`export` 先对账 `uid` 集合、起止瞬时、标题、`kind`、别名；漂移时退出码 `3` + stderr 逐条列出缺失 / 陈旧条目，**不静默少导**。`rebuild-ics` 从影子整份幂等重建，清掉没有事件的陈旧年份文件，连跑两次产物字节一致。重建源（JSCalendar 账本 / 影子账本）为空而 `calendar/*.ics` 或 `state/events.json` 仍有数据时（#442），`rebuild-ics` 拒绝重建：退出码 `3` + stderr 说明原因，`calendar/*.ics` 与 `state/events.json` 字节不变（不静默清空旧日历）；陈旧年份清理在一次都没写出年份文件时同样不删任何文件。
- **索引一致性**：上述三条写路径后都重建 `state/calendar-index.db`；删掉索引（含 WAL / SHM）后重建，与直扫 `calendar/*.ics` 逐条一致。跨年事件在结束年份文件保留 `X-RTC-CROSS-YEAR` 交叉段，合并查询按 `UID` 去重。

### 3.4 `due --dry-run`：只读预演（#170）

- `due --dry-run` 把工作区复制到临时影子目录后跑**同一套判定**（开火 / 过期 / `missed` / `covered_by_receipt` / 推迟），真实 `alarms.json`、`history.db`、`audit.jsonl`、心跳与简报块**一字节不写**；stdout 以 `[dry-run]` 前缀说明「本来会开火 / 本来会记为 missed / 本来会收口」。
- 影子副本不搬判定不读的大块数据：`archive/`（旧版按日期归档的完整快照）、`.git/`、`__pycache__/`、`*.pyc`；`state/backups/` 只保留 `routines.program-last.json`——时刻表被写坏时 `_restore_from_last_backup` 要读它自愈，属判定输入。影子内 `rules/backup.json` 覆写为 `{}`，不沿用外部备份路径或远端。
- 不带 `--dry-run` 的 `due --now` 仍是可写路径：`rtc_wake.py`（due 入口，原 rtc_due.py）从 `RTC_NOW` 注入 `--now`，cron 生产走同一条，**不能改成「有 `--now` 就只读」**。`due --help` 与 `skills/alarm-clock/SKILL.md` 必须警告「会真实写入账本，验证请用 `--dry-run`」。

### 3.5 `status --context`：每轮注入状态块（#94）

- 输出是宿主每轮插到历史之后、最后一条 user 之前的权威块；与 `--json` 互斥不变。首行永远是 `[RTC 时间]`（时刻 / 星期 / planDate / planKind / 时区 / 时钟）；无 `RTC_NOW` 时末行为 `[RTC 规则]`，有 `RTC_NOW` 时追加一行 `[RTC 告警]` 在最后（顺序见 §5b 口径）。
- 块内依次给出：今日概况（窗口数 / 响铃次数 / 确认 / 漏 / 待响 / 正在响 / 已送达）、已过未确认窗口（label + 时刻 + 响次，最多列 3 条，其余「等 N 条」）、下一档待响窗口（时刻 + label + 还有多久；没有则说明今天没有更晚安排）、最近投递回执（`delivery.log` 最新有效行：时间 / 窗口 / 渠道 / result / error 摘要；坏行跳过；无回执明确写「无回执」；旧回执标注可能过期，不得当成今天投递成功）、恢复状态（正常 / 检测到停摆待 bootstrap（账本停在 X）/ 最近已恢复（时间）；同日健康心跳不误报）。
- 权威口径：块内明确「本块为实时权威，与历史对话或长期记忆冲突时以本块为准」；涉及 RTC/提醒/日程/今天安排必须以本轮注入块或本轮现跑 `brief/status/history/delivery` 为准，禁止凭对话历史或长期记忆回答；RTC 易变状态不得写入长期记忆，旧记忆失效。原有「禁止从对话历史、日志、归档推断日期或时刻」语义保留。
- 只读 + fail-open：`status --context` 本身绝不写任何文件（账本 / 心跳 / history.db / delivery.log 全为只读，history.db 以 immutable 只读连接打开）；账本缺失 / 损坏 / 作息损坏时仍输出时间与告警，不抛栈、退出码 0。

## 4. 冲突策略（乐观锁）

写入前读 `rev`，写入时比对，不符即放弃：

| 命令 | 冲突行为 | 为什么 |
|---|---|---|
| `plan` | 不重试，退出 0，stderr 一行 | 冲突说明别人刚写过，下一次 cron 会重跑 |
| `due` | 不重试，**空 stdout**，退出 0（恢复归档已落盘的提示除外，见 §5b） | 跳过一 tick 最坏是晚 5 分钟，`fireCount ≥ expectFires` 保证不会无限重复 |
| `ack` | 有界重读重试，最多 3 次（10–50 ms 退避） | 用户不会再说一遍，丢了就是真丢 |

`ack` 重试的三条硬要求：

1. 每次重读 state 后按**同一个 window id** 重选窗口，不能匹配到别的窗口也算成功
2. **幂等守卫**：重试时目标窗口已是 `acked` → 视为成功，不重复 bump `rev`，不产生第二条 history
3. 3 次耗尽 → 退出 2，stderr 给尝试次数与最后的 `rev`

> `alarm-state.schema.json` 里 `rev` 的描述与本节是同一份契约的两处渲染，改一处必须改另一处。

### 4.1 外部回调 ack（#70）

平台适配器收到「对方回了」时，用带日期与幂等键的方式结束当天窗口：

```bash
python rtc.py --workspace <dir> ack \
  --window <id> --date YYYY-MM-DD \
  --source external --event-id <事件id> --text "<可选>"
```

- `--source external` 必须同时给 `--date` 与 `--event-id`，否则退出 `3`
- `--date` 必须等于当前 `state.planDate`，否则退出 `4`，不写任何东西
- 同一 `--event-id` 重复回调：退出 `0`，不 bump `rev`，不写第二条 history
- 同一 `--event-id` 指向另一个窗口：退出 `4`（不允许改绑）
- 幂等键记在窗口的 `ackEventId` 上，和 `ackedAt` / `ackText` 同一次 `atomic_write` 落盘
- 鉴权在适配器侧完成；RTC 只接收已经验过签的内部调用，不对外暴露无鉴权入口

### 4.2 同日 snooze：`ack --snooze N`（FR-1.6）

引用回复「推迟半小时」走已有 `ack` 子命令的可选参数 `--snooze <分钟>`，**不新增子命令**：

```bash
python rtc.py --workspace <dir> ack --window <id> --snooze 30 [--text "<原话>"]
```

- **只挪今天这一次**：账本里当天那次窗口的 `start` / `end` 整体后移 N 分钟，窗口内残余提醒点随窗口一起平移；`rules/routines.json` 时刻表不动，其他日子的 occurrence 由下次 `plan` 从时刻表原样重建。
- **一次调用同时收口**：`--snooze` 与确认在同一次调用完成，不再要求先 `ack` 再 snooze；`ackedAt` 按 ack 既有口径写入，`lastFiredAt` / `fireCount` 不回退。
- **幂等键**：窗口 id + 当天 `planDate` + 最近一次 `snoozeStep`（请求分钟数）。同一窗口、同一天、同一 `--snooze` 值重复调用 → 退出 `0`，stderr 一行「已生效，未重复平移」，不二次平移、不二次投递、不新增 history / 审计记录；账本累计值（`snoozeCount` / `snoozeMinutes` / `snoozeStep` / `snoozedAt`）不变，`rev` 不涨。
- **不重复投递**：平移后旧时间点不再命中窗口；已投递过的这一次不会被当成新的一次再响，`fireCount` 不重复增加。
- **至少再响一次（#174）**：snooze 成功即承诺新槽至少再响一次。`fireCount` 保留不清零；若这次平移前它已用尽原 `expectFires`，则把 `expectFires` 抬到 `fireCount + 1`（只对本次被接受的 snooze 生效，同一 `--snooze` 值的幂等回调不再抬）。次数用尽时不允许假成功、也不允许静默到 `missed`。
- **跨日保护**：平移后的 `start` / `end` 必须仍落在当天 `planDate` 内；任一端跨过 24:00 即拒绝，退出 `3`，账本一字未改。`--snooze` 必须是正整数分钟；`0` / 负数同样退出 `3`（提前到更早时刻本批不支持）。
- **留痕**：账本窗口记 `snoozeCount`（次数）/ `snoozeMinutes`（累计分钟）/ `snoozeStep`（最近一次请求分钟）/ `snoozedAt`（最近一次时刻）；`history.db` 记一条 `kind=snooze` 事件；审计流记一条 `action=snooze`，`old` / `new` 带平移前后的窗口起始时间。
- **不带 `--snooze`**：`ack` 行为与改造前逐字节一致，不写任何 snooze 痕迹字段。

## 5. 空日契约

空日（当天本来就没有该响的东西）**不是错误**，但必须留下痕迹：

- 显式禁用（`weekendAlarms: false` + 周末 / `holidayAlarms: false` + 节假日）→ 合法空日
- 合法空日仍要落盘 state（`windows: []`、`planDate`、`planKind`、`rev+1`），
  否则 `due` 每次醒来都重跑 `plan`
- 合法空日**不得跳过成功判定心跳**：`due` 的判定主体无论是否命中窗口都正常收尾，
  由外层包装统一写 `lastOkAt`（含静默），否则次日 `self_check` 会误报“调度器停过”。
  `attemptAt` 在进入 `due` 时即写；失败路径（非 0 退出 / 冒泡异常）不推进 `lastOkAt`
- 其它原因造成的空窗口 → 配置错误，退出 3（`Validation`）

## 5b. 停摆恢复契约（issue #94）

- 判定要两条证据凑齐：`attemptAt` 陈旧超过两个 tick（10 分钟）**且**账本滞后于今天（旧 `planDate` 还没补建），才进入恢复路径。心跳陈旧但账本是今天的（同日稀疏 tick、有意静默）不算停摆；心跳新鲜的连续调度一次都不进入。
- 恢复归档是确定性账本修复，不依赖模型在线：旧 `planDate` 与今天之间错过的窗口记 `missed` / `host_outage`，暂停期与显式禁用日不算漏响。
- 同一停摆以停摆前最后一次 `attemptAt` 为身份，`events` 记一条 `kind=recovery`；重复核对不二次归档、不重复投递。
- 恢复提示只有一条，走 `due` stdout；归档写入冲突时不投递、下一 tick 重试（冲突时账本尚未推进，沿用 due 静默口径）；归档已写成后提示即时投递，后续 fire 写入冲突不吞掉这条已落盘的提示。
- `due --bootstrap` 是宿主重启钩子的显式核对入口，不新增子命令；心跳新鲜或账本是今天时不伪造停摆。
- **时钟不可用不算宿主停摆**：`due` 因 `rtc_clock.ClockUnavailable` 退出 3 的 tick 必须在 `state/clock-failures.json` 留证据（`pending=true`、`count`、`failures[].lastHeartbeatAttemptAt/lastHeartbeatOkAt`）；**不得使用本机墙钟时间戳**，也不得改动账本/心跳/审计。下一个成功取时的 tick 带 `clock_fault=True` 进入恢复判定：照常补建当天计划，但 `detect_outage` 返回 false，不归档 `host_outage`、不输出「刚恢复」、不记 `recovery` 事件、不触发 `rtc_wake` / 模型唤醒；判定走完后清 `pending`，用可信 `now` 写 `resolvedAt` 保留证据。`rtc_wake` / `rtc_due_wake` 也必须在时钟故障待处理时跳过；bootstrap 接力只认最近 1 小时内的 `recovery` 事件，旧事件不得再次唤醒。`rtc_wake.py`（due 入口）对「`rc==3` 且 stderr 精确含 `拒绝使用本机时间：外部 NTP 不可用`」改判为静默成功退出 0（stdout 空、本地 stderr 留诊断、保留 `clock-failures.json` 证据与 `pending`），避免 `failure_deliver=weixin` 把瞬时 NTP 故障推到微信；其他真实脚本错误仍保持非 0 与失败通知，不改任何 Hermes job 的 `failure_deliver`。
- **零系统设置唤醒**：扩展现有 `rtc-due`（不装登录任务、不加 cron/常驻进程、不改系统设置）；只有本次 due 新产生 `recovery` 事件才走 `rtc_wake.py` → Hermes 非交互入口。费用护栏：健康 tick 0 次模型调用；同一停摆 identity 只调用 1 次（成功或失败都记 `model_call`，不重试）；新停摆才允许再次调用；空素材绝不启模型；默认单日上限 3 次（`RTC_WAKE_DAILY_CAP`，0 关闭）；`state/wake-calls.jsonl` 只记元数据不记 prompt/素材/回复；子进程隐藏（Windows `CREATE_NO_WINDOW`）、带超时、fail-open 不影响 due stdout/退出码；锁防重叠。

## 5c. 审计日志契约（`state/audit.jsonl`）

- **定位**：JSON Lines、一行一条、**只追加**的事件溯源流，用于事后追溯与按时点回放重建。它与 `state/history.db` 分工不同：history.db 是可删可重建的派生执行索引（参与统计聚合）；audit.jsonl 落盘后既有行**永不重写、永不删除、永不原地修改**。v1 统一信封（`schemaVersion` / `id` / `timestamp` / `severityText` / `severityNumber` / `body` / `component` / `attributes`）见 [logging-contract.md](logging-contract.md)；本节字段表为旧顶层键口径，读取侧在信封与旧键之间双向投影。
- **谁写**：任何一次让 `rules/routines.json` 或 `state/alarms.json` 内容发生变化的成功写操作，都必须落一条记录。覆盖：`add` / `edit` / `set-time` / `postpone` / `cancel` / `complete` / `disable` / `enable` / `remove-window`（时刻表侧），`plan` 账本生成、`due-fire` / `due-missed`、`ack` / `snooze` / `check` / `cancel` / `cancel-undo` / `complete` / `disable`（账本侧），以及预排激活、恢复归档、自愈恢复底稿、过期一次性清理。纯文件搬运不记：备份、剪枝归档、快照导出、投递回执、指标库。
- **字段**：

  | 字段 | 含义 |
  |---|---|
  | `ts` | ISO8601 带时区偏移的时间戳（沿用工作区 IANA 时区） |
  | `action` | 动作名：`plan` / `due-fire` / `due-pre-remind` / `due-ladder` / `due-missed` / `ack` / `snooze` / `check` / `cancel` / `cancel-undo` / `complete` / `disable` / `enable` / `remove-window` / `postpone` / `set-time` / `add` / `edit` / `prune-expired` / `recovery` / `restore-backup` |
  | `target` | 逻辑作用对象：窗口 id；账本级事件用 `"-"`。**不记本机绝对路径** |
  | `actor` | `program`（cron / 程序自动写）/ `user`（交互命令直接调用）/ `model`（模型或外部适配器代操作，如 `ack --source external`） |
  | `source` | 哪个子命令（可带子路径，如 `postpone:state`、`due:promote`） |
  | `old` / `new` | 变更前后关键值：窗口定义或窗口运行时快照；账本侧事件包 `{rev, window}`；账本级事件带顶层字段与窗口列表 |
  | `reason` | 可空备注（撤销打勾、冲突回滚等），不写投递正文与个人信息 |

- **原子与并发**：临界区内单次 `O_APPEND` 写完整行 + 换行 + `fsync`；多进程并发追加走与时刻表/账本同一套 sidecar 互斥锁，不允许半截行或撕裂缝。
- **失败不阻断**：审计写失败只打 stderr 一行，绝不冒泡成 Traceback、不影响主操作——审计不参与判定（与心跳、history.db 同一口径）。
- **回放边界**：`replay_state` / `replay_routine` 是纯函数，按 `ts <= 截止时点` 折叠事件流重建当时账本/时刻表。审计流不是真相源；回放只用于核对与追溯（撰写时点以 `alarms.json` / `routines.json` 为账本，2026-12-21 并库后运行账本统一收 `state/rtc.db`，见 `docs/state-rtc-db.md`）。命令行暴露方式本批未加（仅库函数），后续若开放只允许给已有命令加参数，不新增子命令。
- **隐私**：记录不含个人信息、绝对路径、token；`target` 只用逻辑 id。
- **轮转与压缩**：当前 `audit.jsonl` 达到 8 MiB（可用环境变量 `RTC_AUDIT_MAX_BYTES` 覆盖，0 = 禁用）后，在下一次追加前持同一把写锁压缩归档到 `state/archive/audit-<UTC时间戳>-<内容哈希8位>.jsonl.gz`，再用空文件原子替换当前文件。归档分片按文件名升序排列；`read_events()` 与回放会自动串上旧分片，不因轮转断档。压缩/归档失败时保留当前文件继续写，不丢审计行。轮转不删除历史分片，不改变既有行内容。

## 5c.1 时基回读审计（`state/time-read.jsonl`，issue #208）

- **定位**：JSON Lines、一行一条、**只追加**的时基留痕流，回答「这一轮判断时间依据的是哪个时刻、从哪来、偏差多少、谁触发的」。与 `audit.jsonl` 同源：append-only、原子单行、失败不阻断、读取容错（缺文件 / 坏行跳过，统计与播报不许崩）。
- **谁写**：`rtc.py now` 每调用一次自动追加一条 `source=rtc_now`；非 rtc_now 的时间事实（含违规）只能走 `rtc.py time-read` 登记，**不允许模型直接写日志文件**。
- **字段**：

  | 字段 | 含义 |
  |---|---|
  | `at` | 记录写入时刻，ISO8601 带偏移 |
  | `source` | `rtc_now`（回读权威时间）/ `system_date`（宿主系统日期）/ `context_inferred`（沿用上下文历史时间，记一条即违规） |
  | `value` | 本次判断依据的时间值，ISO8601 |
  | `stale_ms` | 与权威时刻的偏差毫秒数；`context_inferred` **必须非零**，为 0 直接拒绝 |
  | `caller` | `early-report` / `follow-up` / `evening-report` / `ad-hoc` |

- **统计**：`rtc.py status` 按工作区时区统计当日 `context_inferred` 条数（人读一行 + `--json` 字段 `time_read_violations_today`）。
- **晚报时基行**：20:00 总结正文之后、自检行之前出一行；回读权威时间用正常行，未回读沿用上下文时间用违规行（偏差超 5 分钟才亮 ⚠️ 并写偏差量）。早报与跟进不出该行，但同样必须先 `rtc.py now` 留痕。

### 5c.2 统一信封与结构校验（#203）

三条只追加流（`audit` / `time-read` / `delivery`）共用 v1 信封，字段语义对齐 OpenTelemetry 日志模型但不引入 OTel SDK 或第三方依赖：

- **信封**：`schemaVersion` / `id` / `timestamp`（RFC 3339 偏移 + RFC 9557 IANA 注解）/ `severityText` / `severityNumber` / `body` / `component` / `attributes`；域字段落 `attributes`，旧顶层键为读取投影。
- **时间戳**：单向渲染复用 `rtc_jscalendar.format_rfc9557`；读取端剥掉 `[IANA]` 注解后按 RFC 3339 解析，旧裸 ISO 时间戳兼容。
- **兼容读取**：旧格式行不重写、不删除；读取侧容错坏行 / 半行 / 非对象，不崩；新写入一律 v1。
- **校验入口**：`rtc.py logs verify [--stream audit|time-read|delivery]`（只读）；校验 BOM / 编码、半行、信封字段、时间戳、重复 id、顺序倒挂；无缺陷退出 0，有缺陷退出 1。
- **轮转 / 保留**：本批暂未实现，口径见 [logging-contract.md](logging-contract.md) §7。

## 5d. 意图 vs 账本核对（issue #83）

#78 补的是「账本 vs 计划」对账；本节补另一半：**用户已经说要取消 / 确认，但账本没落地**。旁路文件 `state/intents.json` 的结构、幂等键、TTL 语义与人工确认路径见 [intent-ledger.md](intent-ledger.md)。

- **意图先行**：`cancel --window X` 在改动账本 / 时刻表**之前**先落一条 `cancel` 意图；`ack` 命中候选窗口、所有校验通过后、写盘前先落一条 `ack` 意图；后续写入成败都不抹掉这条记录。
- **幂等**：幂等键 = `(window_id, 日期, kind)`；同一天重复同一种请求只记一条，跨日同窗口可另记一条。
- **TTL 当天有效**：意图带 `requestedAt`，只在登记当天生效；次日自动失效，**不许永久压制**窗口——用户改主意后窗口要能重新正常响。
- **成功即清**：账本被真正落到终态（cancel 置 `cancelled`；ack 置 `acked`，或 snooze 成功平移）后，删掉对应意图。
- **due 核对**：某窗口存在未落地意图（意图在、账本仍 `pending` / `ringing`）→ 这次 `due` **不响**（rc=0、零响应正文），攒一条告警（cancel 为「取消没生效，需人工确认」，ack 为「确认没生效，需人工确认」）；告警复用 #78 的 `guard.json` 节流，同一窗口同一种意图同一天只投一次。
- **告警升级链（issue #250 / #384）**：异常持续 30 分钟未处理时，`status`（含 `--context` 注入块）与 `checkup` 输出 `🔔 告警升级：…` 持续提醒——今日已响未确认（`missed`）超过 30 分钟、今日整窗漏响（`never_fired`，旧账本 `missed` 且 `fireCount == 0` 兼容）超过 30 分钟、今日投递失败超过 30 分钟、或心跳停摆超过 `HEARTBEAT_STALE_MIN`（为避免既有 `status --json` 快照被心跳时间漂移破坏，心跳停摆只在 `status --context`、`checkup` 与早报注入块提示，普通 `status` 只报前几类）；两类提醒分开计数、分开成句，措辞分别为「已响未确认」与「漏响（未响过）」。`status --json` 仅在存在升级时附带 `escalation` 数组。异常确认/消失后自动恢复静默，不改既有 `due` 的静默与告警节流口径。
- **status**：列出未落地意图（「未落地的意图：N」并点名 window id）；`--json` 字段 `pending_intent_ids`（window id 列表；种类区分走文本行，不新增 JSON 字段以保持 status 输出逐字节兼容）。
- **RTC_NOW 告警（issue #183 ④）**：环境变量 `RTC_NOW` 存在时，`status` 文本多一行 `  ⚠ …调试开关，生产不得开启…`，`--json` 多一个 `rtc_now_warning` 字段（**仅此时出现**，不存在则输出与以前逐字节一致）；`--context` 在权威时间块与 `[RTC 规则]` 之后追加一行 `[RTC 告警]`。判定行为与退出码一律不变——本地回放仍要用它。
- **边界**：本旁路只做系统侧兜底；不涉及 #17 的模型侧整改，也不读 #25 的心跳字段。

### 5e. 取消撤销契约（FR-3.4，`cancel --undo`）

- **定位**：误取消当天可恢复。`cancel --undo` 不新增子命令，是既有 `cancel` 的受控回退；只恢复**今天账本里的这一次实例**，不是把安排永久复活。
- **痕迹来源**：复用审计流里账本侧 `action=cancel`（`source="cancel"`）事件的 `old.window` 取消前快照，不另造撤销底稿。快照 = 窗口运行时全量字段（`state` / `fireCount` / `lastFiredAt` / `ackedAt` / `ackText` / `missedAt` / `missedReason` / `cancelledAt` / `start` / `end` / `checklist` / `checked` 等）；身份字段 `id` / `ocid` / `seq` 是 plan 分配的，撤销时保持现状不回写。
- **有效期**：只认运行时区下**今天**的取消痕迹；昨天及更早的痕迹拒绝撤销（退出 `4`，一行说明）。账本 `planDate` 不是今天同样拒绝。
- **恢复口径**：按快照逐字段还原当前账本实例。当前不是 `cancelled`、账本里已无该实例、找不到痕迹，都明确失败（退出 `4`），不许把任意窗口复活成 `pending`。
- **不碰的东西**：不回滚 `cancel` 对时刻表的截断（一次性 `disabled` / 倒计时 `canceled`+`dueDate` / `validUntil` 截断）；不动同一事件的其它日期；不动 `disable` 设下的永久停用状态——永久停用没有 cancel 痕迹，undo 无法复活。需要连未来日期一起恢复的，走 `enable` / `add-window`。
- **并发**：撤销写入走既有 `rev` 乐观锁与 sidecar 写锁；冲突按既有口径退出 `2`，不覆盖别人的写入，也不写撤销审计。
- **留痕**：成功撤销写一条 `action=cancel-undo`（`old` = 取消态窗口快照，`new` = 恢复后窗口快照）+ history 事件 `kind=cancel-undo`。
- **与 `disable` 的区别**：`cancel` 取消的是某次安排（当天误操作可撤销）；`disable` 关掉一类提醒（永久停用，只能 `enable` 恢复）。两者痕迹互不通用。

## 5f. 提前提醒与截止阶梯（FR-4.2 / FR-1.5）

两个**可选**窗口策略字段；省略时账本形状、判定与输出与旧版逐字节一致（硬指标）。

**字段**

- `preRemind`：时长字符串 `Nm` / `Nh`（如 `"30m"`、`"1h"`）。锚点 = 窗口当天 `start`，提前量 = 该时长；触发区间 `[start - dur, start)`，到点响一次。
- `ddlLadder`：时长字符串数组（如 `["24h", "12h"]`），只对带 `dueDate` 的倒计时窗口生效。锚点 = 截止日当天窗口 `start`（dueDate 本身无钟点，复用现有到点时刻，不另设日终截止）；每个阶梯点 = deadline − 阶梯时长，落在该点当天响一次。

**去重（幂等，NFR-1.5）**

- 去重键：提前提醒 `(window_id, planDate)`；阶梯 `(window_id, planDate, 阶梯标签)`。
- 标记落在当天账本窗口：`preRemindFiredAt` / `ladderFired`；同日 `plan --force` 重建会把标记带过去，不重响。
- 跨日不补响：阶梯点归属它自己那天的实例；次日新账本不会替昨天的点补投。
- 阶梯不含到点本身：截止日当天的普通到点仍由现有链路投递。

**与其它状态 / 命令的关系**

- 候选状态只取 `pending` / `ringing`；`acked` / `delivered` / `missed` / `skipped` / `cancelled` 不复活。同日 ack 之后不再补提前类提醒。
- 提前类投递**不占 `fireCount`**，也不改窗口终态：响完仍是 `pending`，等到点再走普通链路。
- 截止日之前的阶梯点若落在当天普通到点槽位上（如 24h 前 = 前一天同一时刻），该次阶梯投递顶替当天普通到点（`fireCount` 顶到 `expectFires`），避免同晚重复响；截止日当天的阶梯不压晚上的到点。
- 摘要 / 早报 / 复盘日实例不参与提前类判定。

**投递类型必须可区分**

- 输出：提前提醒挂「（提前提醒：距开始还有 N 分钟/小时）」；阶梯挂「（截止前 24h 提醒）」；普通到点不带后缀。
- 审计 `action`：`due-pre-remind`（`reason` = 提前量原值）、`due-ladder`（`reason` = 阶梯标签）；普通到点仍是 `due-fire`。
- history events `kind`：`pre-remind` / `ladder`。

**待裁决口径（本批先按下列默认实现，拍板后再改）**

1. 阶梯锚点：当前锚定「截止日窗口 `start`」；若产品要以「截止日 23:59 日终」为锚，需要改锚点并配合过期扫描，另开 lane。
2. 阶梯列表不含到点本身；是否要把「到点」作为最后一个显式阶梯点，待裁决。
3. 同一窗口同时配 `preRemind` 与 `ddlLadder`、同一 tick 命中多个候选时，优先级：阶梯 > 提前提醒 > 普通到点；同类取离现在最近的点。

## 5g. L2 事件模型契约（P1 影子账本）

> 状态：P1 离线投影已落地。本节旧口径「P2 起 `.ics` 为源真相」已被 #182 取代——模型真相是 JSCalendar 对象，ICS 只是出口。#182 P3（#229）、P4（本 PR）落地后：迁移工作区事件定义真相为 `state/jscalendar.json`，旧 `events.json` 影子视图归档 `state/legacy/`；执行态真相仍是旧 `routines.json` / `alarms.json`。字段口径在 #182 后续分期不轻易推翻。

- 事件一等公民字段：`uid`（RFC 5545 §3.8.4.7 风格，UUIDv4 + `@rtc-kit` 后缀；改期、取消、状态迁移都不换）、`kind`（`once` / `recurring`）、`start` / `end`（带偏移 ISO 8601）、`rrule`（RFC 5545 标准字符串，一次性为 `null`，不另造自研 DSL）、`owner`（默认 `self`；替别人记 `other:<name>`，事件级字段）、`deadline`（可空日期）、`status`（`scheduled` / `ringing` / `done` / `cancelled` / `missed`）、`reminderPolicy`（`preRemind` / `ddlLadder` / `snooze` 预留为 `null`，P5 接入）、`aliases`（旧 id / ocid 列表）。`.ics` 往返字段：`summary`（标题）、`categories`（分类）、`tzid`（事件级 IANA 时区名）、`dtstamp`（修订时间戳）、`unknown`（不认识属性的开放兜底对象）、`rev`（修订号）、`crossYear`（跨年标记）；P1 投影除 `summary` / `dtstamp` / `rev=0` 外均为 `null`，形状以 `contract/event.schema.json` 为准。
- 投影口径：旧 `oneOff` → `once`；周期窗口 → `recurring`，RRULE 由 `dateTypes` 生成（workday → `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR`，weekend → `SA,SU`，两者皆无 → `FREQ=DAILY`，`validUntil` → `UNTIL`）；`dueDate` → `deadline`。`UNTIL` 按事件时区产出 **date-time**（当日 `23:59:59` + 偏移），不用 date-only——否则展开器兜成当天 `00:00:00`，截止日当天晚间实例会被误判过期。旧账本 state 映射：`pending→scheduled`、`ringing→ringing`、`acked/delivered→done`、`cancelled→cancelled`、`missed→missed`、`skipped→scheduled`。
- `rev` 口径：事件每次写操作 +1，新建/投影为 0；序列化进 `.ics` 的 `X-RTC-REV` 并在索引层同步；不从旧账本 `seq` 继承（兼容读取由 `aliases` 承担）。
- `end` 缺省时长（A5）：`end` 缺省默认与 `start` 同刻（零时长事件），不在适配器里藏默认分钟数；旧窗口 `end` 缺省同样回退 `start`。
- `.ics` 往返边界（A6）：`createdAt` / `updatedAt` / `source` 是本地投影留痕，**不随 `.ics` 走**；交换格式只带 RFC `DTSTAMP`（修订时间戳）与 `X-RTC-REV`；`source`（`routineId` / `ledgerDate`）属内部溯源，不进 `.ics` 属性。
- UID 算法取舍（A7）：P1 不收敛新旧两套算法。新层 `uid` 是 UUIDv4 + `@rtc-kit` 的稳定身份；旧 `ocid` / `id` 进 `aliases` 兼容读取；旧导出的 `id-<开始时间>@rtc-kit` 回退算法只作兼容读取，P2 `.ics` 改读新模型后统一使用新 `uid`。
- 真相边界：撰写时点 P1 以旧 `rules/routines.json` + `state/alarms.json` 为唯一真相，`events.json` 是派生影子副本，**派生永不反写真相**（沿用 §五 规则 1）；此后经 #182 P4（JSCalendar 对象）与 2026-12-21 并库（`state/rtc.db`），事件定义与运行账本真相见 `docs/state-rtc-db.md`，派生不反写真相的规则不变。迁移只读旧文件，不回写；影子视图由 `.ics` 重建，同样不反向回写 `.ics` 或旧文件。
- 迁移四条性质（#182 P4，`rtc_migrate.py --jsc`，原 rtc_jscalendar_migrate.py 已并入）：默认 dry-run；真跑落 JSC 账本并非破坏归档 `state/legacy/`（manifest 留源文件哈希）；幂等（重跑不重复归档、产物稳定）；回滚是归档的逆操作（按 manifest 把旧副本复制回原位，删 JSC 账本与归档清单）。旧 `rtc_migrate.py --to-ics` 仅作用于未迁移工作区的历史迁移脚本。
- 热路径边界：`rtc_events` / `rtc_migrate` **不得**被 `plan` / `due` / `ack` tick 路径 import；有静态断言测试守住。
- 旧命令面零改动：`status` / `history` / `schedule` / `due` / `rtc_report.py`（早报素材脚本，不是 `rtc.py` 子命令） 的 stdout + stderr + 退出码，迁移前后逐字节一致（golden 用例按 SHA256 比对）。P2 另补空工作区（无 `events.json` / 无 `calendar/`）五条命令与 `origin/main` 基线的 SHA256 golden 对照；CI 浅克隆拿不到 main ref 时退化为当前 code 两遍自比。

## 5d. L2 事件 CRUD 与提醒策略契约（P5）

> 状态：P5 落地事件级写命令；occurrence 粒度完成 / 平移留 P3；事件定义真相为 JSC 对象（#182 P4），`.ics` 只是按需再生成的导出出口；自然语言短语解析经 P4 `create --when` 接入。本章节命令面在后续 phase 只增不改旧语义。

### 5d.1 命令面（事件级，结构化参数）

- `create`：新建一条事件。两条参数路径二选一：① 结构化参数 `--start` / `--end`（带偏移 ISO 8601）、`--rrule`（RFC 5545 字符串，省略 = 一次性）；② `--when "<中文短语>"`（交 `rtc_nlu` 确定性解析，零模型）。两条路径同时给退出 `3`，不静默取其一。其余参数：`--title`（必填）、`--owner`（默认 `self`，替别人记 `other:<name>`）、`--deadline`（`YYYY-MM-DD`，可空）、`--pre-remind N`、`--ddl-ladder N`（可重复）、`--snooze N`、`--uid`（幂等重放用，缺省自动生成）、`--now`。校验不通过退出 `3`；同 uid 已存在则幂等返回 `0`，不产生第二条、不涨审计 / history。
- 解析器映射口径（P4 接 create）：解析器输出 `dtstart`（tz-aware datetime），落账为 `event.start = parsed.dtstart.isoformat()`；`end` 按默认窗口宽度（4 分钟）派生，结构化路径仍以入参为准。`dtstart` 与契约字段 `start` 是命名差异、不是语义冲突；契约不迁就解析器改名，解析器也不反改影子账本字段。不支持 / 词表外短语沿用解析器既有出口，退出 `2`，不接 LLM、不偷偷降级。
- `edit`：按 `--uid` 或 `--alias`（旧 id / 别名）局部更新；只改给了的参数，未给的字段保持原样。改完整包过事件契约；找不到事件退出 `4`。
- `complete`：`--uid` / `--alias` 把事件标 `done`；已是 `done` 时幂等返回 `0`，不重复留痕。occurrence 粒度的「只完成这一次」留 P3 接线。
- `cancel`：窗口级取消行为一字不变；`--uid` / `--alias` 取消事件，`done` / `missed` 终态不可再取消（退出 `4`）。`--undo` 撤销当天的事件取消（见 5d.3）。
- 旧子命令与退出码语义不变：窗口级 `cancel --window` / `complete --window` 走原路径；窗口级撤销（#113）与窗口级 snooze（#114）未在本 lane 接线。

### 5d.2 写操作留痕与并发

- 每个写命令成功后落一条审计（`action` + `target` + `old` / `new` + `actor` + `source`），并写一条 history 事件；审计 / history 失败不阻断主流程，只在 stderr 打一行（沿用 #110 口径）。
- 并发守卫：读账本时记内容摘要，写盘前在排他锁内复核摘要；被别人改过就抛 `Conflict`（退出 `2`），磁盘内容不被静默覆盖。`events.json` 写临时文件后原子替换，半写 / 坏写可由加载层兜底识别。
- 审计动作名：`create` / `edit` / `complete` / `cancel` / `cancel-undo`；`source` 前缀 `event:`。

### 5d.3 撤销（undo）口径

- `cancel --uid <uid> --undo` 按当天审计快照逐字段还原取消前状态；`uid` / `aliases` / `createdAt` 保持不变。
- 只当天有效：痕迹时间戳换算到运行时区日历日，跨日拒绝（退出 `4`）；跨日恢复走后续 `enable` 口径，本版本不提供。
- 无痕迹 / 事件当前不是 `cancelled`：无痕迹失败，退出 `4`，账本与审计不新增条目。

### 5d.4 提醒策略（`reminderPolicy`）

- `preRemind`：`{ "minutesBefore": N }`，锚点为事件 `start`；到点单独一档，不与到点提醒合并。
- `ddlLadder`：截止阶梯提前量分钟数数组（`≥0`，去重升序）；以 `deadline` 为锚点。
- `snooze`：`{ "minutes": N }` 默认 snooze 时长（`≥1`）。
- 同 tick 档位优先级：阶梯预警 > 提前提醒 > 到点提醒；同一时刻重合只取最早一条。实际档位计算与 occurrence 平移由 P3 / due lane 落地；本版本只把策略形状落进事件记录。
- 事件级 occurrence snooze 的幂等键 =（事件 uid，日期，目标时刻）；只往后推、同一天，occurrence 粒度实现留 P3，届时与窗口级 #114 收敛去重。

### 5d.5 边界与缺口

- `create` / `edit` / `complete` / `cancel` 落事件账本：已迁移工作区真相是 `state/jscalendar.json`（JSCalendar 对象，#182 P4），写后刷新派生日历索引；`calendar/*.ics` 只是按需再生成的导出出口，运行时不再双写。
- `once` 与 `recurring` 事件均由 occurrence 适配层投影进当天 plan；`complete` / `cancel` 仍是事件级状态，后续 occurrence 分粒度待接线。
- NLU 短语经 `create --when` 接入（P4）；事件命令层不做 occurrence 展开，`recurring` 事件的 plan/due 联动由 P3 适配层负责。

### 5d.6 时间入口守卫：`--when` 首选（#263）

- **入口优先级**：用户给的是自然语言时间（「今天 17:50」「明天下午三点」）时，`create` 一律走 `--when "<中文短语>"`，由 `rtc_nlu` 用注入的权威 `now` + 工作区 IANA 时区确定性解析；模型**不得**自行把「今天 17:50」换算成 ISO 8601 / epoch 再传 `--start` / `--end`。结构化 `--start` / `--end` 只给已验证或机器生成的精确时刻。
- **结构化格式**：`--start` / `--end` 必须是带偏移的 ISO 8601；无偏移（naive）直接退出 `3` 拒绝，不静默套工作区时区。
- **回显**：`create` / `edit` 成功后 stdout 立即回显 `uid` 与起止时刻，格式为 RFC 9557 `<本地时间><偏移>[<IANA 时区>]`（例：`2026-12-21T17:50:00+08:00[Asia/Shanghai]`；工作区只有固定偏移、无 IANA 名时只带偏移）；模型与用户按回显当场核对。
- **防呆警告**（结构化路径，stderr 醒目提示，不阻断、退出码仍为 `0`）：`--start` 早于当前时刻（已过去，不会响）；`--start` / `--end` 的偏移与工作区时区在该时刻的偏移不一致（疑似把 UTC / 别的时区当本地时间）；`--start` 距当前超过 10 年（疑似年份写错）。`--when` 路径由 `rtc_nlu` 确定性解析，不触发这些警告。

## 5d. L2 P6 查询契约（`list` / `show` / `export`）

> 只读视图：不写任何状态文件，不接 plan/due/ack 判定。事件来源是事件账本（已迁移工作区为 JSC 对象 `state/jscalendar.json`，未迁移回退 `state/events.json` 影子视图），旧窗口来源沿用 `history.db` 既有读路径。

- 区间三选一（互斥）：`--date YYYY-MM-DD` / `--year YYYY` / `--from A --to B`；缺区间、给两种区间、日期非法或 `--from` 晚于 `--to` → 退出 `4`，stdout 为空，诊断走 stderr。
- 筛选（多条件 AND）：`--q <关键词>` 大小写不敏感子串匹配——事件检索 uid / owner / 别名 / 来源 routineId / 前向兼容标题字段，旧窗口检索 window_id / label / missed；中文按原字符、不分词。`--kind once|recurring` 精确匹配；`--owner self|other:<name>` 精确匹配。非法取值 → 退出 `4`。
- 实例展开规则：`once` 按 `start` 日期落区间，出一条实例；`recurring` 交 P3 `rtc_rrule.expand_occurrences` 按区间半开窗口逐条展开，每条实例带 occurrence 起点、终点与 `ocid`（`<uid>@<YYYY-MM-DD>`）；跨年周期事件在两个年份的查询里各自出现对应实例，不漏不重。`COUNT` / `UNTIL` 沿用引擎全局预算；单条事件解析 / 展开失败只跳过它自己并往 stderr 记一条诊断。
- 来源列：`source=event`（账本事件）/ `source=window`（旧窗口执行行）；同一底层窗口两条来源并列展示、互不覆盖，不做去重。
- 空结果退出 `0`（空数组），不当错误；`--json` 纯 JSON 到 stdout，诊断只走 stderr。
- `show <uid|旧id>`：先按 uid 命中，未中再查别名表；按**事件定义**返回，不展开 occurrence；找不到退出 `4`、stdout 为空。
- 性能：筛选在事件定义层做，命中后再展开实例；单次查询实例条数预算 `2000`，超限退出 `4` 并提示收窄范围，不卡死、不静默截断；引擎侧另有 `MAX_OCCURRENCES` / `MAX_SCAN_YEARS` 双硬上限兜底死循环。
- `export --ics`：序列化 / 折行 / 转义 / 跨年分组全部复用 P2 `rtc_ics.py`，命令层只做路径路由；不给路径整份日历走 stdout，`.ics` 结尾写单文件，其余按目录落 `<YYYY>.ics`；无可导出事件退出 `4`。`.ics` 是按需再生成的导出出口，真相在事件账本；旧 `.ics` 合并 / 对账口径随迁移收口（`rebuild-ics` 收口）。
- 旧命令面零改动：`status` / `history` / `schedule` / `due` / `rtc_report.py` 在无 `events.json` 的工作区上与 P1 基线逐字节一致（SHA256 diff=0）。

### 5d.1 与 #112 的筛选语义对齐

`list` 的筛选语义与 #112（`history` / `schedule` / `stats` 的 `--q` / `--kind`）对齐：关键词大小写不敏感子串、多条件 AND；两边实现待 #112 收敛后合并到同一匹配函数。P6 事件侧 `--kind` 取值为事件枚举 `once` / `recurring`；旧窗口行由 `type` 映射（`oneoff` / `appointment` → `once`，其余 → `recurring`）。

## 5h. 任务清单：`state/rtc.db` 的 `tasks` 表为唯一真相（`state/tasks.db` 为兼容镜像），`state/export/tasks.md` 为只读导出视图（#146 / #384）

- **真相在库**：任务身份、标题、日期、时刻、分类、状态、完成时间全部落在 SQLite 表 `tasks`（沿用宿主既有字段与约束）；
- **只读导出缓存（#384）**：导出视图由代码每次写库后从库重新生成到 `state/export/tasks.md`（**不再放工作区根**），写完置只读（下次覆盖前临时去只读位、写完恢复）；安装器不再在工作区根生成 `tasks.md`。人可读、**不要手改**——手改不回写库，下次导出即被覆盖。
- **状态枚举**：`open` / `done` / `skipped`。`done` 写 `done_ts`；`undo` 恢复 `open` 并清 `done_ts`。`done` / `skipped` 保留在库，不进导出视图。
- **完成时间（#294）**：定时定点待办（`due_date` + 约定时刻，`start_time` 优先、缺省取 `end_time`）调 `done` 且不传 `--at` 时，若约定时刻已到，`done_ts` 记该约定时刻（工作区时区）；约定时刻未到或没有约定时刻则记当前时刻。`done --at <时间>` 接受 `HH:MM`（补当天）、`YYYY-MM-DD HH:MM` 与 ISO 8601，不能晚于当前时刻；已 `done` 任务带 `--at` 可更正 `done_ts`，不带 `--at` 重复 `done` 保持幂等。`edit --status done` 首次转完成沿用同一默认口径；`updated_ts` 始终记实际修改时刻。
- **放置（B 方案）**：模板只写在每日固定区；日切由 `rtc tasks prep`（兼容旧名 `tasks-prep`）生成为当天实例，**计入 Today 的 12 条建议上限**，超了只告警不截断。
- **身份**：模板 `td-daily-<slug>` 跨日稳定；当天实例 `td-YYYYMMDD-daily-<slug>`。模板不带日期、不直接执行；`contract/task.schema.json` 的任务 ID 正则同时接受两种形态。
- **ID 规范（#256）**：`td-` 开头，只允许小写字母、数字和单个连字符，slug ≤30、禁中文；`tasks add --id` 不合规退出 `3`，自动生成也按同一规则（超长截断、中文标题回退 `task-<hex>`），旧库迁移不做校验。
- **同日重试幂等**：`prep` 在库里查实例 ID；已存在（含当天已勾完归档）就不再生成。`done` / `skipped` 的模板视为对模板本身的处置，不生成当天实例。
- **漏日**：只生成“当天”实例，不补昨天或更早；`prep --date` 只用于显式补当天/测试，不批量回填。
- **预生成未来（#254）**：`rtc tasks prep --days N`（默认 1；`tasks-prep --days N` 兼容入口同）从当天起连续生成未来 N 天的每日固定实例（`N=2` 即今天 + 明天），每天幂等；与 `--date` 互斥（`--date` 只接受 `--days 1`）。
- **写入原子与审计**：一次写操作一个 `BEGIN IMMEDIATE` 事务，失败整体回滚；审计走 `state/audit.jsonl` 只追加流（按既有契约审计失败只打 stderr，不阻断主操作）。原子边界是 DB 事务提交：先提交库，再补审计。
- **迁移导入**：`rtc tasks migrate [--dry-run]` 把旧工作区根 `tasks.md` 里缺失的条目幂等导入 DB；同 id 保留 DB 行（尤其已完成项不被覆盖），重复执行不重复插入，不删除任何既有宿主数据；非 dry-run 导入成功后把旧工作区根 `tasks.md` 归档到 `state/legacy/tasks.md`（重名加时间戳），工作区根不再留可手写的清单。旧文件仍在时每次导出在 stderr 提示去处（导出本身不擅自搬动旧文件）。
- **删除**：`delete` 硬删除（不保留墓碑）；想留痕就用 `skipped`，别抹掉已有的进展记录。
- **不是提醒**：每日固定项只进任务清单，不建 `routines.json` 窗口；需要固定时刻响铃的，仍走 `add-window`。
- **done 增量导出（#246）**：`tasks done` 优先在现有导出视图 `state/export/tasks.md` 上移除该任务行（分区空了补「（无）」），不重读全表；文件缺失或 Today 标题过期时回退全量 `export_markdown()`；已是完成态不再重写视图。
- **定期清理（#249）**：`rtc tasks prune --older-than N [--dry-run]` 删除 N 天前完成/跳过的任务（按 `done_ts` / `updated_ts` 日期），**open 一律不动**；`--dry-run` 只列 id 不删；删除行摘要记入审计 `tasks-prune`；`list --status open` / `--json` 用于只看未完成。
- **VTODO 导出（#275）**：`rtc tasks export --ics [路径]` 只读导出全 `VTODO` 的 `.ics`（带路径写文件，省略路径写 stdout；不带 `--ics` 的 `export` 仍生成只读缓存 `state/export/tasks.md`）。映射：`open→NEEDS-ACTION`、`done→COMPLETED`（带 `COMPLETED` 时间）、`skipped→CANCELLED`；`UID:<id>@rtc-kit`、`DUE;VALUE=DATE`、`CATEGORIES`、`DTSTAMP`；`td-daily-*` 模板输出 `RRULE:FREQ=DAILY`，已有模板的 `td-YYYYMMDD-daily-*` 实例不重复导出。只读派生出口：不写库、不回导、不碰 `calendar/*.ics`。

## 6. 三条硬规矩（跨类型）

| 代号 | 规矩 | 落地方式 |
|---|---|---|
| **I1** 不复活 | 取消了就不再提醒 | 取消写 `(window_id, 日期)` 粘性状态 + 窗口参数截断（一次性 → `disabled`；倒计时 → `dueDate` 截到今天 + `canceled`） |
| **I2** 不误时 | 推迟后原时刻不再响 | 推迟 = 把火点移到新槽，原日期进 `skipDates`；不是“复制一份” |
| **I3** 不误消 | 取消只针对精确实例 | 取消按 `(window_id, 日期)` 锁定；`cancel --date` 只动那天，20 号那次取消不影响 15 号 |

日程类型（`fixed` / `oneoff` / `appointment`，`cancelled` 是状态覆盖）与倒计时
生命周期（`dueDate+1` 复盘一次后永停）见 `rules/routines.example.md` 与 issue #9 §10。

## 7. 契约 → 测试对照（每一条都能指到断言）

| 契约 | 测试 |
|---|---|
| 一次性只活自己的日期，跨天不重生 | `TestOneOffNoRegen`、`TestPruneExpiredOneOff` |
| 倒计时最后一天 → 次日复盘 → 永停 | `TestScheduleTypes`、`TestCountdown` |
| 取消 → 整段停（含复盘日） | `TestScheduleTypes.test_cancelled_countdown_has_no_review` |
| 推迟不误时（原槽静默） | `TestPostpone`、`TestPostponePeriodic`、`TestPostponeCountdown` |
| 取消不误消（只动指定日） | `TestCancelCompleteDisable.test_cancel_future_date` |
| `due` 冲突静默 + 退出 0 | `TestDueConflictSilent` |
| 状态文件始终符合契约 | `TestSevenOpsSameDay.test_seven_ops_keep_state_contract_valid`、`TestSchema` |
| 合法空日落盘、不误报 | `TestEmptyDaySemantics` |
| 清单撤销回退（不留“已确认未勾完”） | `TestChecklist.test_undo_after_all_checked_restores_reminder` |
| 清单勾选跨天延续 | `TestChecklist.test_checked_survives_next_day` |
| 取消 → 撤销逐字段回到取消前状态 | `TestCancelUndo.test_undo_restores_window_field_by_field` |
| 撤销后到点再次正常响 | `TestCancelUndo.test_undo_then_due_fires_again` |
| 跨日 / 陈旧账本拒绝撤销 | `TestCancelUndo.test_undo_rejects_yesterday_trace`、`TestCancelUndo.test_undo_rejects_stale_ledger` |
| 撤销冲突走既有 rev 语义、不丢写 | `TestCancelUndo.test_undo_conflict_keeps_concurrent_write` |
| 无痕迹 / 永久停用不可凭空复活 | `TestCancelUndo.test_undo_without_trace_fails_cleanly`、`TestCancelUndo.test_undo_cannot_resurrect_disabled` |
| cancel 与 cancel-undo 审计 old/new 可对照 | `TestCancelUndo.test_cancel_and_undo_audit_events_comparable` |
| 稳定 ID / orphaned 事件 | `TestStableIds` |
| 历史可查（删快照也能查） | `TestHistoryDB`、`TestOneOffNoRegen.test_history_keeps_the_record` |
| 审计只追加、并发无撕裂、失败不阻断 | `test_audit_jsonl.py` `AuditWriterCase` |
| 审计流回放与真实账本逐字段相等（含 rev） | `test_audit_jsonl.py` `AuditReplayCase` |
| 提前提醒到点响一次、不占普通到点次数、同日 ack 后不补 | `TestPreRemind` |
| 阶梯 24h/12h 各响一次、重复 due 不重复、跨日不补响、计数断言 | `TestDdlLadder` |
| 旧配置账本形状与输出零变化 | `TestOldConfigUnchanged` |
| 同日 snooze 只挪今天这一次、幂等不二次平移、旧槽不重响、跨夜拒绝、无参 ack 零痕迹 | `TestAckSnooze` |
| snooze 必带出至少一次后续响铃（次数耗尽时抬预算、未耗尽不动、幂等不重复抬） | `test_snooze_budget.py` `TestSnoozeFireBudget` |
| 并发写不覆盖 | `TestPostponeRollbackPreservesConcurrentEdit`、`TestLockOwnership` |
| 重启后按 `planDate` 补建 | `TestMainlineRegression` |
| L2 P1 事件投影 / 别名 / 迁移四条性质 | `test_events_p1.py` 的 `TestWindowProjection`、`TestMigrationSkeleton` |
| `UNTIL` 为 date-time，截止日当天晚间实例仍在窗口内 | `TestWindowProjection.test_until_is_date_time_and_keeps_last_day_evening` |
| 往返七字段过契约；`rev` 重入 +1、JSON 往返守恒、负 `rev` 被拒 | `TestEventSchema.test_roundtrip_fields_validate`、`TestWindowProjection.test_rev_increments_on_reupsert_and_survives_round_trip`、`TestEventSchema.test_rejects_negative_rev` |
| 迁移前后五条旧命令逐字节一致 | `TestGoldenRegression.test_five_commands_byte_identical_after_migration` |
| tick 热路径不 import 事件栈 | `TestHotPathImportGuard` |
| 未落地 cancel / ack 意图 → due 不响 + 节流告警 + status 点名 | `TestIntentGuard` |
| L2 P6 区间（日 / 年 / 区间）与跨年两侧归属 | `test_query_p6.py` 的 `TestListScopes` |
| L2 P6 周期事件按 occurrence 实例展开、`ocid` 与跨年实例；条数预算超限退出 4 | `TestOccurrenceExpansion` |
| L2 P6 筛选 `--q` / `--kind` / `--owner` 与 AND 组合 | `TestListFilters` |
| L2 P6 `show` 按 uid / 旧别名解析、未命中退出 4 | `TestShow` |
| L2 P6 非法参数退出 4、stdout 为空；空结果退出 0、纯 JSON | `TestInvalidArgs`、`TestListScopes.test_empty_result_is_rc0_and_pure_json` |
| L2 P6 五条旧命令对 P1 基线逐字节一致 | `TestOldCommandsByteIdentical` |
| L2 P6 `.ics` 导出：按年分组 / 单文件 / stdout / 空结果 rc=4 | `TestExport.test_export_dir_year_files_roundtrip`、`test_export_single_file_holds_all_events`、`test_export_stdout_pure_calendar`、`test_export_empty_workspace_rc4` |
| L2 P6 导出 CRLF、75 octet 折行与转义读回一致 | `TestExport.test_ics_uses_crlf_and_folds_long_lines` |
| `.ics` 双写 / SUMMARY 取 title / TZID / 周期语义 / 对账 / rebuild-ics / 索引一致 | `test_ics_write_path.py` `TestEventDoubleWrite`、`TestSummaryOrder`、`TestTimezoneWrite`、`TestRecurringSemantics`、`TestReconcileAndRebuild`、`TestCalindexConsistency` |
| 窗口级 `complete` 落账后 `.ics` 同步（一次性窗口投影为 cancelled，UID 不变） | `test_ics_write_path.py` `TestWindowDoubleWrite.test_complete_oneoff_window_reflects_cancelled_and_keeps_uid` |
| legacy 影子无 title：export 不误报漂移、rebuild-ics 回填标题 | `TestLegacyShadowTitles` |
| 重建源为空而旧文件仍在：rebuild-ics 拒绝（非 0 + stderr），`calendar/*.ics` 与 `state/events.json` 字节不变（#442） | `test_ics_write_path.py` `TestEmptyLedgerGuard` |
| 任务库 DB 真相：schema / 迁移 18 行对齐 / 命令面 / 幂等 / 审计 / 导出视图 / 容错 / prep 幂等 / 注入摘要 | `test_tasks_db.py` 各用例 |

## 7.1 RRULE 周期规则语义（`code/rtc_rrule.py`）

纯解析 / 展开引擎：输入 RRULE 字符串与 DTSTART，输出 occurrence 列表。引擎本身不读写账本；接入 plan / due / ack 的口径见 §7.2。

### 支持的键

| 键 | 取值 | 语义 |
|---|---|---|
| `FREQ` | `DAILY` / `WEEKLY` / `MONTHLY` / `YEARLY` | 必填，重复粒度 |
| `INTERVAL` | 正整数 | 间隔，默认 `1` |
| `COUNT` | 正整数 | 全局 occurrence 预算；与 `UNTIL` 互斥 |
| `UNTIL` | `YYYYMMDDTHHMMSSZ`（UTC）或 `YYYYMMDDTHHMMSS`（本地浮动） | 截止边界，**含边界**；与 `COUNT` 互斥 |
| `BYDAY` | `MO/TU/WE/TH/FR/SA/SU`，可带序号 `1MO` / `-1FR` | 序号前缀仅 `MONTHLY` / `YEARLY` 有效 |
| `BYMONTHDAY` | `1..31` 或负数（`-1` = 当月最后一天） | 月内日号过滤 |
| `BYMONTH` | `1..12` | 月份过滤 |
| `WKST` | `MO..SU` | 周起点，默认 `MO`；影响 `WEEKLY` + `INTERVAL>1` 的跳周锚点 |

### 展开规则

- 窗口为半开区间 `[window_from, window_to)`；返回列表按时间升序，每个 occurrence 沿用 `dtstart` 的 `tzinfo` 与时刻。
- `COUNT` / `UNTIL` 是**全局预算**：从 `dtstart` 起数满 `COUNT` 条或越过 `UNTIL` 即停，不会因为查询窗口只截一段就重新计数。
- `UNTIL` 的闭边界与查询窗口的半开上界相互独立：省略 `window_to` 时，恰好落在 `UNTIL` 的那一条仍然包含。
- `WEEKLY` 每个周期内的候选按相对 `WKST` 的先后排序；`WKST=SU` 时，同周的周日排在周一之前。
- 时区感知：`dtstart` 带时区时，每个 occurrence 保留同一 `tzinfo`；跨 DST 春切 / 秋切不漂移、不重复、不跳过。
- 闰年 `2/29`：平年直接跳过，**不挪到 3/1**；`BYMONTHDAY=-1` 取当月最后一天；无效日（`2/30`、`4/31` 等）跳过该次。
- 序号 `BYDAY`：`MONTHLY` / `YEARLY` 下按「当月第 n 个周几」解释，负号从尾数；裸周几在 `DAILY` / `WEEKLY` 下做星期过滤。

### 错误与防御

- 非法字符串、未知键、重复键、数值越界、`COUNT` 与 `UNTIL` 同给、时区口径不一致 → 抛 `RruleError`，消息可读；**不静默返回空列表**。
- 双硬上限：条数 `MAX_OCCURRENCES`、扫描年数 `MAX_SCAN_YEARS`；超限抛 `ExpansionLimit`，防止规则写错导致死循环。

### 明确不支持（本阶段）

`BYHOUR` / `BYMINUTE` / `BYSECOND`、`BYWEEKNO`、`BYYEARDAY`、`RDATE` / `EXRULE`。`BYSETPOS`（-366..366，非零）与 RFC 5545 X- 扩展 `X-RTC-CALENDAR=CN-WORKDAY`（在 `BYSETPOS` 前按 `rtc_holidays` 中国法定节假日 / 调休过滤候选日）已由 T-014 支持，按完整 FREQ 周期定位后再滤掉 `DTSTART` 之前的日期。引擎零第三方依赖，只用标准库 `datetime` / `zoneinfo` / `calendar`，不引入 dateutil。

## 7.2 occurrence 实例化与去重（`code/rtc_occurrence.py`）

P3 下半段把影子事件账本里 `kind=recurring` 的事件实例化进当天账本，供既有 plan / due / ack 机器判定；`once` 事件仍走旧 `routines.json` 链路，本模块不投影。

### 接入口径

- 适配层唯一入口 `occurrence_windows(workspace, tz, day, now, errors=...)`；`rtc_core` 只调本模块，不直接 import `rtc_events` / `rtc_rrule`（热路径守卫口径见 P1 测试 `TestHotPathImportGuard`）。
- 只展开当天半开区间 `[00:00, 24:00)` 内的 occurrence，不无限展开；`COUNT` / `UNTIL` 沿用引擎全局预算，不从当天重新计数。
- 事件账本内部去重键 = `(uid, occurrence start)`；同一事件同一天多条实例按起点区分。
- 跨源去重（迁移期旧 `routines.json` 窗口与投影事件并存）：在 `rtc_core` 装配层按 `(旧 id / 别名, 日期, 起点时刻)` 比对；事件窗口 `label`（= 事件 `aliases[0]`）命中旧窗口 `id` / `label` 且当天起点时刻相同，认定是同一事项——保留旧窗口、丢弃该事件 occurrence。身份对不上的两条窗口即使同时刻也不去重。
- 账本窗口身份：`id` = uid 去掉 `@rtc-kit` 后缀的 slug；`ocid` = `<slug>@YYYY-MM-DD`；确认 / 归档走既有 ocid 机器。
- 状态过滤：仅 `scheduled` / `ringing` 实例化；`done` / `cancelled` / `missed` 跳过。
- 时区：事件 `start` 自带偏移则沿用；朴素时刻挂工作区时区。产出 `start` / `end` 一律带偏移，不写裸 naive。
- 单条事件解析 / 展开失败只跳过它自己并记一条诊断，不拖垮整天计划；账本缺失 / 损坏 / 空信封 → 返回 `[]`。

### 语义

- due 命中按 occurrence 起点所在窗口判定；`expectFires=1`，重复 tick 达上限后静默，不重复响。
- ack 只确认当前这一条 occurrence；次日重新生成的新 occurrence 是 `pending`，昨天的确认不带过去。
- 跨年照常出现，跨年查询不重复不丢。

### 兼容红线

工作区没有 `events.json`（或空信封）时，`plan / due / ack / status / history / schedule / rtc_report.py` 输出与基线逐字节一致；既有测试一条不改全绿。

### 已知缺口

- occurrence 级取消 / 改期（单条 occurrence 推迟、取消）未接；旧 routine 与事件账本的别名映射全量对齐、以及读切换阶段的跨源合并，留待后续阶段；当前跨源去重只认 `aliases[0]` ↔ 旧窗口 `id` / `label` 这一条链。
- 带固定偏移的事件时刻不跟随工作区 ZoneInfo 的 DST 切换；朴素时刻挂 ZoneInfo 的路径才跟随秋切 / 春切。

## 8. 明确不做

- Rules Engine 框架、进程内 Scheduler、宿主侧故障注入、BDD 运行框架
- 断网 / 网关崩溃 / Agent 超时类测试：宿主侧，脚本观测不到，写进来就是永远红的测试
- 自建重试队列：`due` 的下一个 tick 就是重试；真正的失败（投递层）由 `delivery` 记录，不静默重发
- 意图旁路（`state/intents.json`）只做系统侧兜底登记与核对；#17 的模型侧整改、#25 的心跳字段都不在本节范围

### 早报的模型调用是唯一的例外（issue #60 方案 B）

§1 说「没有 Agent 调用」，指的是**判定链路**：`plan` / `due` 永远是纯代码。早报是另一件事——
它要说「昨天做成了什么、没做成什么」，这些信息账本里没有，只有人或模型知道。所以：

- **允许**一条 09:00 的 agent 模式 cron（`rtc-report`）调模型写汇报
- 该 cron **不参与任何判定**：不算火点、不改 `alarms.json`、不碰 `routines.json`，只写 `state/reports/<日期>.md`
- **模型不在线不能导致不响**：09:10 的 `report-fallback` 窗口用同一批账本数据发静态汇报
- **兜底只被投递回执压住，不被文件存在压住**：09:00 的 cron 投完要记一条 `--window report --result ok`；没有回执时，兜底窗口必须再发一次（有文件发文件正文，没文件发静态版）。文件存在只说明模型写了，不说明用户收到了
- **被回执压住的兜底分两种账**：没响过（`fireCount=0`）记 `skipped`（原因 `covered_by_receipt`），它从未投递，只是无需再响；已经响过（`fireCount>0`）的迟到回执只能止损，记 `delivered`，不能把已经发出去的文本抹成 `skipped`
- **兜底截止点以第一次实际兜底判定为准**：09:10 是窗口起点，不是墙钟硬截止；09:10:30 写好的汇报会被 09:11 的第一次兜底 tick 使用。第一次兜底判定之后才写好的内容，当天不再采用
- **明确选「至少一次」，不选「至多一次」**：回执晚到（渠道已送达但回执在 09:10 之后才落盘）会多出一条汇报；反向选择则是无证据就静默，用户可能整天收不到。有据可查的重复优于无据可查的失踪
- **单一输出所有者**：`format: report`（due 直接出稿）与 `format: report-fallback`（模型先写 + 回执兜底）只能二选一，`plan` 同时看到两者直接拒绝——否则同一份汇报会在 09:00 与 09:10 各发一遍
- 因此「cron 恒定两条」的旧约束在此处放宽为三条，且仅此一处

## 8a. 多 job 主动汇报口径（早 / 晚 / 周 / 跟进）

§8 的「唯一例外」扩展为四个汇报出口，但**判定链路仍然零模型**：`plan` / `due`
永远是纯代码（火点、状态、投递都不经过模型）；模型只在 agent cron 叫醒它时
「判该写哪份 + 取素材 + 成文 + 留回执」，不碰账本、不改时刻表、不决定是否响。

| 汇报 | 触发点 | 模型产物 | 素材来源 | 回执窗口 | 兜底窗口 |
|---|---|---|---|---|---|
| 早报 | 09:00 agent cron `rtc-report` | `state/reports/<今天>.md`（昨日汇报） | `rtc_report.py` 注入的昨日 history + 今日待办 + `state/notes/<昨天>.md` | `report` | 09:10 `brief-morning-fallback`（`format: report-fallback`） |
| 晚报 | 21:00 agent cron `rtc-report-evening`（**可选**，默认不开） | `state/reports/<今天>-evening.md`（今日小结） | 同一批账本 + `state/notes/<今天>.md` + 简报块「今天已过」 | `report-evening` | 21:10 `brief-evening-fallback`（`format: report-fallback`） |
| 周报 | 周一 06:00 `rtc-plan`（已有，**非**模型任务） | 无文件，`plan` stdout 直接出 `📊 上周（…）` | `state/metrics.db` 的 `daily` 表 | 无（纯代码，退出即投递） | 无（`plan` 没跑就没有，靠 §5b 停摆恢复诊断） |
| 跟进催办 | 周五 17:00 agent cron `rtc-followup`（**可选**，也可复用周报不加 cron） | `state/reports/<今天>-followup.md`（未完成项催办） | 任务清单的 Today 未完成（只读导出视图 `state/export/tasks.md`）+ 账本 `missed` / 未确认 | `followup` | 周五窗口兜底；复用周报时按周报口径（无回执 / 兜底） |

口径要点：

- **代码取素材，模型只成文。** 素材包由代码确定性产出（早报见 `rtc_report.py`）；
  素材为空或读不到时模型**什么都别写**，让对应兜底窗口发静态版，不许编内容凑数。
- **回执与兜底按份各一套。** `--window report` / `report-evening` / `followup` 各自
  只压住自己那份的兜底窗口；早报回执不得压住晚报兜底，反之亦然。判定口径沿用 §8：
  回执 `result=ok` 是「用户真的收到」的唯一证据，文件存在不算；「至少一次」优于
  「至多一次」，迟到回执宁可多投一条。
- **模型不在线不能导致不响。** 每份模型汇报都配自己的兜底窗口，用同一批账本数据
  发静态汇报（有文件发文件正文，没文件发静态版）。周报不走模型，天然无此问题。
- **互斥规则早晚各自一套。** 每份汇报只能在 `format: report`（`due` 直接出稿）与
  `format: report-fallback`（模型写 + 回执兜底）里二选一；同一份同时配两者 `plan`
  直接拒绝。当前代码（`rtc_core.cmd_plan`）把这条校验做在**全局**窗口集合上，
  因此早晚若都启用必须统一选同一种模式（推荐都用 `report-fallback`），否则 `plan`
  会拒绝当天全部窗口——这是要拆成「按汇报各自一套」时的代码改造点，本批只落口径与模板。
- **安装器只打印、不擅自建 cron。** `install.py --with-evening-report` /
  `--with-followup` 把两条可选模板打出来供用户手动执行，默认关闭；`--setup-cron`
  只执行基础三条，不碰可选 job。现有三条 cron 一字未动。

> 已知缺口：`rtc_brief.report_delivered(day)` 目前只认早报的回执窗口
> （`report` / `rtc-report` / `brief-morning`）且按天全局判断；晚报 / 跟进的
> `report-evening` / `followup` 回执是本文约定的**合同口径**，代码侧的按份兜底抑制
> 尚未接线（需改判定链路，超出本批边界）。因此启用晚报时，早报回执仍可能把
> 晚报兜底一起压住——这是已知风险，不是已实现能力。

## 8b. NLU 前端解析（L0/L1，`rtc_nlu`）

- 中文时间短语解析是**交互前端翻译层**：挂在 `rtc_once.py` 入口与事件写命令层
  `rtc_event_cmd.py`（`create --when`，函数内惰性 import）；`plan` / `due` /
  tick 判定链路与 `rtc_core` 不得 import 它（静态 AST + 运行时 `sys.modules` 双重断言）。
- 解析确定性由注入的 `now`（tz-aware datetime）保证；模块内部不读系统时间兜底，
  同输入同 `now` 结果一致。时区走 IANA `tzinfo`，不写死固定偏移。
- 周期表达分两层：基础天 / 周 / 月 / 年与每 N 周期可在 `recurring=True` 下解析为
  RFC 5545 `rrule` + 首个 occurrence 的 `dtstart`；「每个工作日 / 每工作日」解析为
  `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR`；「隔周 / 每两周」解析为
  `FREQ=WEEKLY;INTERVAL=2[;BYDAY=...]`；「每月最后一个工作日」解析为
  `FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR,SA,SU;BYSETPOS=-1;X-RTC-CALENDAR=CN-WORKDAY`；
  「每年第 N 周的周几」解析为 `FREQ=YEARLY;BYDAY=<WEEKDAY>;BYSETPOS=<N>`（第 1 周 = 1 月 1 日所在周）。
  裸「工作日」/「节假日」与「每月最后一个周几」等无确定口径或词表外形状明确报错
  「现有契约不支持：<原因>」，不硬塞、不偷偷降级。
- 落库接线：事件命令层以 `recurring=True` 解析并落账 `start` / `end` / `rrule`；
  `rtc_once.py` 一次性入口仍保持开关默认关闭。occurrence 展开联动由 P3 接线。
- 拒绝出口复用既有失败路径，退出码 **2**；不新增退出码值。
- 支持 / 不支持清单与歧义口径见 [nlu-l0-l1.md](../design/nlu-l0-l1.md)。

## 9. 这份文档怎么维护

**行为变了，先改这里，再改测试，最后改代码。**
只改代码不改这里，等于把契约藏回 `if` 分支里——那正是 #4 要结束的状态。

### Postpone storage failures

`postpone` checks the existing ledger's JSON, revision, windows list and window id/state fields before changing the routine. A missing ledger or empty `{}` retains the existing no-plan semantics. Invalid required fields in a nonempty ledger reject the operation before the schedule write. This is scoped validation for postpone, not exhaustive schema validation. After the schedule commits, the ledger is read and checked again so a concurrent plan is not missed.

### Postpone ledger day match

`postpone` mutates only the ledger that belongs to today (calendar date compared in the routine timezone). A missing ledger or empty `{}` keeps the existing schedule-only semantics: the routine moves, and no ledger, snapshot or occurrence history is fabricated; the command returns `0` with empty stdout and an explicit stderr note stating that no same-day occurrence was updated ("未更新任何当日 occurrence"), without implicitly running `plan` or fabricating history. A nonempty ledger whose `planDate` is an earlier date is left byte-identical: neither its occurrence nor that day's snapshot is rewritten. The routine still moves; the command returns `0` with empty stdout and an explicit stderr note, and the normal `plan` generates today's ledger. A nonempty ledger with a missing, malformed or future `planDate` is rejected before any routine write (exit `3`). After the routine commits the ledger is reloaded and the date rechecked: a plan that appeared meanwhile is updated under the existing conflict protection, and a different day's ledger is never mutated on retry.

### Postpone snapshot exclusion

When postpone rebuilds today's snapshot, its `windows` list is the remaining schedule: every ledger occurrence that is `skipped` with `missedReason: postponed` is excluded, across successive postponements — not only the window just postponed. Other skipped reasons (disabled, date-type filtered, expired, cancelled, acked) stay visible with their reason. Existing snapshot `results` are preserved on rebuild; postponed outcomes remain recorded in `results` / history with their original day identity and reason.

If the routine commits but the subsequent state write raises an I/O or validation error, the command returns `3`, keeps stdout empty, and reports partial application on stderr. Today's existing occurrence may still fire. Inspect and repair the storage/state problem first, then retry using the same explicit `--window`, `--to` date and `--deadline` mode (when used) printed in the diagnostic. Do not blindly retry a relative date after the day has changed.

This error path does not roll back over another writer's routine edits. The existing `Conflict` path retains its digest-guarded rollback. These are two separate file writes, not a crash-atomic transaction; a process interruption between them still requires recovery. No live notification-delivery guarantee is implied.

If the ledger write returns successfully but the subsequent history call raises an error, the command still attempts snapshot synchronization. It returns `3` with empty stdout and reports that the occurrence is already skipped, whether snapshot synchronization succeeded, and that history needs inspection. It does not claim the occurrence may still fire or advise retrying postpone to repair missing history. The history helper normally catches its documented storage failures and emits its own warning; that existing best-effort policy is unchanged.
