# code — 确定性脚本

这一层只放**不依赖模型**的代码。`rtc.py` 是入口，实现按职责分成多个模块 + 一个 Node 旁路（下表只列主链路，**非穷举**；完整清单以 `code/` 目录下实际文件为准）。

> 状态口径：下列 L2 模块（events / ics / calindex / migrate / event_cmd / query / occurrence / rrule / nlu 周期分支）属 #116 旧 `.ics` 设计层，已随 #117–#124 落 main。#182 已改方向：JSCalendar（RFC 8984）对象为模型真相，ICS（RFC 5545）仅作导出/交换出口；#182 P3（JSCalendar↔ICS 转换，#229）与 P4（账本全量替换，#230）已合入并接线，`rtc_jscalendar*.py` 已进入读写 / 迁移 / 导出链路（#325 两处缺陷由 PR #326 / #327 跟踪，未合并）。

| 文件 | 角色 | 依赖 |
|---|---|---|
| `rtc.py` | 兼容入口（薄壳）：`python rtc.py …` 与 `import rtc` 都照旧 | Python 3.11+，仅标准库 |
| `rtc_core.py` | 契约校验、锁与原子写、`plan` / `due` / `ack` / 改期类命令、CLI 与 `main()` | 仅标准库 |
| `rtc_archive.py` | 每日多盘 zip 备份、按天 git 归档 | 仅标准库 |
| `rtc_metrics.py` | 指标账本：建表 / 同步 / 导出 / report | 仅标准库 |
| `rtc_history.py` | 执行历史的唯一真相源：`state/history.db` 四表（windows / daily / checklist / events）、同步、事件、回填 | 仅标准库 |
| `rtc_events.py` | L2 事件模型：旧窗口投影成一等公民 Event、双向别名表（影子账本；#116 旧 `.ics` 设计层，迁移后读写委派 JSCalendar 账本） | 仅标准库 |
| `rtc_ics.py` | RFC 5545 iCalendar：旧当天状态只读导出；P2 双向层——`calendar/<YYYY>.ics` 序列化/解析、一年一文件、跨年交叉段；`load_all_events_with_snapshot` / `write_events(expected_snapshot=...)` 提供整年覆盖写的 CAS 保护（#125） | 仅标准库 |
| `rtc_calindex.py` | L2 事件 SQL 只读索引：`state/calendar-index.db`，`rebuild` 从全部 `.ics` 重建，与直扫逐条对账 | 仅标准库 |
| `rtc_migrate.py` | 离线迁移工具：旧窗口 → 事件影子账本；`--to-ics` 迁到旧层 `.ics` + 索引，并从 `.ics` 重建影子视图（dry-run/备份/幂等/rollback）。属 #116 旧设计层；#182 P4 事件定义迁移另走 `rtc_jscalendar_migrate.py` | 仅标准库 |
| `rtc_recovery.py` | 停摆恢复：陈旧心跳 + 账本滞后双证据识别、停摆期间错过的窗口归档、恢复提示文本 | 仅标准库 |
| `rtc_wake.py` | 重启唤醒素材生成器（issue #104）：errors.md 待复盘 + 账本对账 + 未完成汇报，只读不调模型；同一停摆幂等一次 | 仅标准库 |
| `rtc_event_cmd.py` | L2 P5 事件级 CRUD：`create` / `edit` / `complete` / `cancel`（含当天 `--undo`）+ owner / deadline / reminderPolicy；`create --when` 接 NLU 短语（惰性 import `rtc_nlu`）；事件写命令层，不进 tick 热路径 | 仅标准库 |
| `rtc_query.py` | L2 P6 只读查询：事件 + 旧窗口合并视图，日期/年份/区间与关键词/类型/归属筛选；`recurring` 交 `rtc_rrule` 按区间展开 occurrence 实例（带 `ocid`），`show` 按事件定义返回，`export --ics` 走 P2 序列化层；不写状态、不进 tick 热路径 | 仅标准库 |
| `rtc_brief.py` | 行程简报（写回 `AGENTS.md`）与 `schedule` / `history` / `events` / `stats` / `status` 的展示 | 仅标准库 |
| `rtc_rrule.py` | RFC 5545 RRULE 解析与 occurrence 展开引擎（纯确定性，不读写账本） | 仅标准库 |
| `rtc_occurrence.py` | 事件账本 recurring 事件的当天实例化适配层：展开 occurrence、去重 `(uid, start)`，喂给既有 plan/due/ack 机器 | 仅标准库 |
| `metrics.mjs` | 统计旁路（旧版，保留兼容） | Node，需要 `node:sqlite` |

为什么 `rtc.py` 只有几十行：`import rtc` 拿到的是 `rtc_core` 这个模块对象（`sys.modules` 别名），所以 `rtc_due.py` / `rtc_plan.py` 调 `rtc.main()`、以及测试里替换 `rtc.atomic_write` 这类动作全部照旧有效。**不要**把它改回 `from rtc_core import *`——那样会变成两个命名空间，替换失效。

### .ics 整年覆盖写的 CAS（#125）

`write_events` 按年份整文件覆盖，所以「读全部事件 → 改 → 写回」的调用方可能与另一个写入者互相丢事件。需要这种保护的调用方用 `load_all_events_with_snapshot(ws)` 一次拿到事件与同刻摘要，再 `write_events(ws, events, expected_snapshot=snapshot)`；摘要不符时抛 `IcsConflict` 且不写任何文件，调用方必须重读重试。不传 `expected_snapshot` 时保持旧语义（整年覆盖），现有 CLI 与测试不受影响。

## rtc.py

主链路的确定性实现。把「读状态 → 判断 → 写回」从模型手里拿走，宿主只负责按时调用、把 stdout 投递出去。

```
python rtc.py --workspace <dir> plan     # 生成/补建当天窗口（只增不改；顺手预排明天）
python rtc.py --workspace <dir> plan --for-date 2026-12-16  # 只预排明天（D+1）的账本
python rtc.py --workspace <dir> due      # 该响就打印文案，不该响就什么都不打印
python rtc.py --workspace <dir> due --bootstrap  # 宿主重启后显式跑一次停摆恢复核对
python rtc.py --workspace <dir> ack      # 写入确认
python rtc.py --workspace <dir> status   # 人读 / --json 机器读
python rtc.py --workspace <dir> metrics  # sync / report / schedule
python rtc.py --workspace <dir> check --window <ID> --item <名称或序号>   # 清单打勾
python rtc.py --workspace <dir> tasks-prep [--date YYYY-MM-DD]  # 每日固定模板 → 当天 Today 实例
python rtc.py --workspace <dir> schedule 2026-12-15      # 查那天的详细日程（含执行结果）
python rtc.py --workspace <dir> schedule --month 2026-12 # 那个月的概览
python rtc.py --workspace <dir> history  2026-12-15      # 查那天的执行结果
python rtc.py --workspace <dir> history  --month 2026-12 # 那个月的结果汇总
python rtc.py --workspace <dir> list --date 2026-12-15   # 那天的事件 + 旧窗口（只读合并视图）
python rtc.py --workspace <dir> list --year 2026 --q 报告 --kind once --owner self
python rtc.py --workspace <dir> show <uid 或旧 id>       # 单事件全字段（含别名/提醒策略/DDL/状态）
python rtc.py --workspace <dir> export --ics <目录或文件> # RFC 5545 .ics 导出（复用 P2 rtc_ics；不给路径走 stdout）
python rtc.py --workspace <dir> postpone travel --to 2026-12-16  # 把提醒挪到别的日子
python rtc.py --workspace <dir> cancel   travel                # 取消一个安排
python rtc.py --workspace <dir> complete travel --text "打完了"  # 完成 + 停用
python rtc.py --workspace <dir> disable  tea                   # 永不提醒
python rtc.py --workspace <dir> enable   tea                   # 又想起来了
python rtc.py create --title 看牙 --start 2026-12-01T15:00:00+08:00 --end 2026-12-01T15:30:00+08:00
python rtc.py create --title 健身 --when "每周三晚上八点"
python rtc.py edit --uid <uid> --title 洗牙
python rtc.py complete --uid <uid>
python rtc.py cancel --uid <uid>
python rtc.py cancel --uid <uid> --undo
```

契约：**stdout 为空即静默**；诊断信息全部走 stderr；退出码 `0` 正常 / `2` 状态冲突 / `3` 校验失败或部分应用 / `4` 无匹配窗口。
写入是「临时文件 + 原子改名」，并在写入前比对 `rev`，不一致就放弃而不是覆盖。

> 退出码 `3` 有两种**不同**语义，靠 stderr 文案区分，不要当成同一种失败：
> - **校验失败（拒绝执行）**：参数/配置不合法（如 `postpone` 目标日期不晚于今天、与 `dateTypes` 冲突）。**什么都没改**，纠正后重试即可。
> - **部分应用（已做一半）**：仅 `postpone` 命中——时刻表已成功推迟，但今日状态因并发编辑回滚失败、未更新，今日可能再响一次。**恢复**：重跑同一条 `postpone`（时刻表已到目标日、幂等），或对今日该窗口 `ack`/`cancel` 收口。诊断已在 stderr 点名冲突。
>
> 另：`due` 遇到写入冲突按契约（issue #4 §11）**保持静默**——空 stdout、退出 `0`，诊断走 stderr，下一 tick 重试；绝不重复投递文案。

适配示例见 `platform/hermes.md`。

## 预排次日（issue #75）

如果每天只在 06:00 跑一次 `plan`，当天 00:30–00:35 的窗口在生成时早就过期了，
会被判成 `skipped / late_plan`，永远不会响。现在的做法是：

- 06:00 的 `plan` 生成**今天**账本后，顺手把**明天**的账本写到
  `state/alarms.next.json`；明天 00:xx 的窗口在预排时还是 `pending`。
- 跨日后的第一轮 `due` 发现 `alarms.next.json` 的 `planDate` 是今天，
  就直接把它激活成 `state/alarms.json`，不再现场重算（`generatedBy` 记为
  `rtc-plan:prebuilt`）。
- `plan --for-date <YYYY-MM-DD>` 可以单独预排，但只允许 **D+1**；更远的日期
  会退 `3`，避免一个预排槽位被占住。
- 预排失败或某天的配置坏了，只影响 `alarms.next.json`，不影响今天的账本；
  过期预排会在下一次 `due` 时丢掉。正常 `plan` 仍然只增不改今天已存在的账本。



`state/alarms.json` 只保存**当天**的计划加最近 14 天的执行摘要。想查一年前某天的日程安排，
靠的是另一份东西：**每日快照**。

```
state/schedule/2026-12-15.json
```

`plan` 成功后写一份，写一次留永久，不清理。每份约 0.5–2 KB，一年不到 1 MB。

一份快照里有两层：

| 字段 | 内容 |
|---|---|
| `date` / `planKind` / `timezone` | 那天是哪天、什么日期类型 |
| `windows[]` | **计划**：全部窗口：label、起止时刻、间隔、期望次数、是否一次性、有效期、确认词 |
| `rollcalls[]` | 那天的播报时点与类型（report / follow / summary） |
| `weeklyChores[]` | 那天的周专项（如周六的洗衣服） |
| `results{}` | **结果**：窗口 id → 实际状态、响了几次、确认没有、为什么没成 |

`results` 是后补的：`plan` 写下计划，次日归档时把结果**回填**进去。
补跑 `plan` 也会回填——机器关机跨过日切、次日才开机时，靠这条保证前一天的快照最终也带上结果。

查法：

```bash
python rtc.py schedule 2026-12-15        # 详细日程
python rtc.py schedule --month 2026-12   # 整月概览，每天一行
python rtc.py schedule 2026-12-15 --json # 机器可读
```

**没有快照时按配置推算。** 未来日期本来就没有快照（快照只有那天才生成），
所以查未来时改为读 `rules/routines.json` 推算那天会是什么安排，输出会标明
「按配置推算」。快照回答「那天实际是什么」，推算回答「那天将会是什么」——
两者不混。推算也推不出来时返回退出码 `4`。

**为什么要单独存一份**：删掉「每天重建」是对的，但旧系统那套里真正有价值的一条是
「每天存档 + 随时能翻历史」。`history` 只存计数摘要且 14 天截断，`metrics.db` 存的是
执行结果——**两者都答不出「那天到底是什么安排」**。

快照由主链路（`plan`）写，不是旁路——旁路可能没跑，快照不会缺。写失败不阻断提醒，
但会在 stderr 留一行诊断。

## 推迟（改到别的日子）

推迟 = **改日期，不改时间**。一条命令做完三件事：

```bash
python rtc.py postpone --window travel --to 2026-05-11   # 挪到指定日期
python rtc.py postpone --window travel --days 3             # 往后推 3 天
```

| 步骤 | 做什么 |
|---|---|
| 1 | 时刻表的日期字段平移到目标日（`start` / `end` 一律不动） |
| 2 | 今天已生成的那一次标为 `skipped` + 原因 `postponed` |
| 3 | 明天由 `plan` 从时刻表重新生成——**不需要重建任何定时任务** |

三种窗口的语义：

| 窗口类型 | 推迟做了什么 |
|---|---|
| 一次性（`oneOff`） | `validFrom` / `validUntil` 一起挪；今天那次标 `skipped` |
| 有效期区间 | 整个区间平移，时长不变（`--deadline` 则移动截止日） |
| 倒计时（`dueDate`） | 截止日挪到目标日，剩余天数由代码重算 |
| 周期（无日期字段） | 目标日之前的日期写进 `skipDates`，跳过这几天，之后照常 |

**写入时刻表时用内容摘要做守卫**（`file_digest`）：读完之后若有人手改过
`routines.json`，拒绝写入并退出 `2`。`routines.json` 是人会编辑的文件，
只用 `rev` 挡不住「读—改—写」之间的手改。

**会拒绝的情况**（退出码 `3`），宁可当场报错也不「推迟成功但明天不响」：

- 目标日期不晚于今天
- 目标日的日期类型与该窗口的 `dateTypes` 冲突（例如窗口只在工作日生效，却推到周六）
- 目标日是显式禁用的日期类型（`weekendAlarms` / `holidayAlarms` 为 `false`）

`postpone` 的 **stdout 保持为空**：它由用户交互触发，不是定时任务，不该被投递出去。
结果看退出码，细节在 stderr。

## 取消 / 完成 / 永不提醒

三个不同意图，三条命令：

| 用户说 | 命令 | 效果 |
|---|---|---|
| 「那个不去了」 | `cancel` | 取消**一个安排** |
| 「这件事做完了」 | `complete` | 记录完成 + 永久停用 |
| 「以后都别提醒我了」 | `disable` | 永久停用**一类**提醒（`enable` 可撤销） |

### cancel 对不同窗口的含义不同

| 窗口类型 | cancel 的效果 |
|---|---|
| 一次性（`oneOff`） | 这件事不做了 → 彻底不生成 |
| 倒计时（`dueDate`） | 截止日截断到今天 → 以后不再生成 |
| 有效期区间 | 有效期截断到今天 → 以后不再生成 |
| 周期（无限期） | **只取消今天这一次**，明天照常 |

最后一格是重点：周期窗口没有「这件事」可以取消——它每天都在响。
要永久停用请用 `disable`。

`cancel --date YYYY-MM-DD` 取消未来某天的那次。先检查那天确实有这个窗口，
不存在则退 `4` 并说明——否则「取消」会静默无效。

### complete 与 ack 的区别

- `ack` = 「这次我知道了，别再响了」→ 只停今天，明天照常
- `complete` = 「这件事做完了，以后也不用提醒」→ 记录完成 + 永久停用

### 契约

| 字段 | 位置 | 含义 |
|---|---|---|
| `disabled` | `routine.alarmWindows[]` | `true` = 永久停用，任何日期都不生成 |
| `disabled` | `alarm-state.windows[]` | 状态快照里的记录 |
| `cancelled` | `alarm-state` 的 `state` 枚举 | 新终态：被用户取消 |
| `cancelledAt` | `alarm-state.windows[]` | 被取消的时刻 |

全部窗口都被停用时，那一天是**合法空日**（静默），不是配置错误。

`cancelled` 与 `missed` 的区别很重要：被取消不是漏响，所以
`self_check` 不会把它报成「整段没响」（归档里保留 `missedReason: cancelled`）。

### stdout 约定

`cancel` / `complete` / `disable` / `enable` / `check` 的 **stdout 保持为空**：
它们由用户交互触发，不是定时任务，不该被投递出去。结果看退出码，细节在 stderr。

## 查执行结果：推迟 / 取消 / 未完成留不留档

**都留档，而且是永久的。**

```bash
python rtc.py history 2026-11-13            # 那天的执行结果
python rtc.py history  --month 2026-11      # 那个月的汇总
python rtc.py history  2026-11-13 --json    # 机器可读
```

### 按条件筛选（FR-2.3）

`history` / `schedule` / `stats` 都支持两个可选过滤参数；不带时输出与原先逐字节一致：

- `--q <关键词>`：在窗口 id、label 与事件正文里做大小写不敏感的子串匹配；中文按原字符匹配、不分词。
- `--kind <类型>`：按窗口类型精确过滤，取值 `fixed`（周期）/ `oneoff`（一次性）/ `appointment`（预约倒计时），与契约里的类型枚举一致，不新造类型名。
- 两个参数同时给时是 **AND**：必须同时命中才保留。过滤后没有命中属于正常结果，退出码仍是 `0`，输出空数组 / 空表，不算错误。

```bash
python rtc.py history 2026-11-17 --q 起床
python rtc.py history 2026-11-17 --kind fixed
python rtc.py schedule 2026-11-17 --q 起床 --kind fixed
python rtc.py stats --q 起床 --kind oneoff
```

`--json` 的顶层键与条目形状不变，只是命中的条目变少；非法 `--kind` 给出清晰提示并退出 `4`，不会崩溃。

输出：

```
2026-11-13 的执行结果（4 项）：
    取件             已跳过（推迟到别处）
    临时会议           已取消（被取消）
    没做完的事          漏响（窗口过期）
    正常响的           已送达（一次性，无需确认），响 1 次
```

`schedule` 也会在窗口行后面直接带出结果，两个命令互补：

| 命令 | 回答什么 |
|---|---|
| `schedule <date>` | 那天**计划**了什么（现在会顺带显示结果） |
| `history <date>` | 那天**实际**怎么了 |

### 三层存储的分工

```
state/alarms.json      当天状态 + 14 天执行摘要   ← 主链路当前状态
state/alarms.next.json 次日预排账本（跨日 due 激活）← 临时槽位
state/schedule/*.json  每日完整快照（计划 + 结果）  ← 永久历史存档
metrics.db             统计索引，可缺失            ← 旁路
```

**一年后回来查得到**，靠的是 `state/schedule/`——它不受 14 天截断影响。

`metrics.db` 的 `daily` 表也记这些，但它是旁路（要有人跑 `sync`），
`schedule` 表是快照的 SQL 索引。快照才是权威存档。

### 归档会记哪些状态

| 状态 | 含义 | `missedReason` |
|---|---|---|
| `delivered` | 一次性提醒已送达 | — |
| `acked` | 已确认 | — |
| `skipped` | 被跳过 | `postponed` / `late_plan` |
| `cancelled` | 被用户取消 | `cancelled` |
| `missed` | 没响成 | `window_expired` / `day_rollover` / `host_outage` |

`skipped` / `cancelled` / `missed` 三者都保留原因——**推迟、取消、漏响是三种不同的事**，
查账时要能分开看。

## 测试

仓库的第一个回归测试套件：**进程级 E2E**——每个用例在临时工作区里用真实 CLI 调用 `rtc.py`，断言退出码、stdout（投递内容）与状态文件。

```bash
python code/tests/test_rtc.py                          # 直接跑
python -m unittest discover -s code/tests -v           # 或用 discover
```

零外部依赖，只用标准库。契约相关的用例（按测试模块计 3 个：`test_rtc.py`、`test_events_p1.py`、`test_migrate_ics.py`）需要 `jsonschema`，没装就自动跳过。

改了 `rtc.py` 或契约之后先跑这个；**新增行为必须配一条用例**。

## metrics.mjs

执行情况的统计账本。用运行时的内置 SQLite 模块，**零外部依赖、零构建步骤**（JSDoc + `// @ts-check` 提供类型检查）。

> **运行时下限**：`node:sqlite` 自 Node 22.5 起提供（当时需 `--experimental-sqlite`），22.13 / 23.4 起不再需要该 flag。也就是说，不带 flag 直接跑的最低版本是 **Node 22.13 或 23.4**；Node 20 会直接 `ERR_UNKNOWN_BUILTIN_MODULE`。不想管版本下限就用 `rtc.py metrics`。

**状态目录必须给**：脚本默认只认「自己所在目录」，而实际状态在工作区 `state/` 下。所以每条命令都要带 `--state <工作区>/state`，否则 `sync` 会报 `找不到 <脚本目录>/alarms.json` 并以非零码退出（不会静默生成空账本）。也可以用环境变量 `RTC_STATE` 替代。

```
node metrics.mjs init                 --state <工作区>/state   建表
node metrics.mjs sync                 --state <工作区>/state   今天 + 全部历史（幂等，最安全）
node metrics.mjs sync today           --state <工作区>/state   只落今天的窗口
node metrics.mjs sync past            --state <工作区>/state   只补今天以前（日切用）
node metrics.mjs report [天数]         --state <工作区>/state   确认率、按窗口、最近 7 天
node metrics.mjs today                --state <工作区>/state   只看今天
```

`--state` 可以出现在命令任意位置（脚本先剥掉它再解析子命令）。

表结构：

```sql
daily(date, window, label, expect, fired, acked_at, missed)
PRIMARY KEY (date, window)   -- upsert 幂等，跑几次结果一样

schedule(date, window, label, start, end, expect, one_off, valid_from, valid_until)
PRIMARY KEY (date, window)   -- 每日快照的 SQL 索引
```

`daily` 记**执行结果**（响了几次、有没有确认）；`schedule` 记**那天的安排**。
`sync` 时从快照目录补齐 `schedule`，因此它永远跟着快照走。

```bash
python rtc.py metrics schedule                 # 覆盖了多少天
python rtc.py metrics schedule --date 2026-12-15
```

**定位：只读旁路**

- 输入只读 `state/alarms.json`
- 输出只写自己的 `metrics.db`
- **挂了不影响提醒**。调用方应把它包在「失败即跳过」里，不重试、不修它

两个落账时点：日切后 `sync past`（把已终态的过去存下来）、总结时 `sync`（兜底补齐今天）。这样即使某天总结没跑，只要 14 天内开过一次机，历史也能补上。

## 为什么不用 TypeScript 编译

这份代码 278 行，执行者是 agent 或调度器，只会「照一条命令跑」。多一个构建步骤就多一个会出错的地方。JSDoc + `@ts-check` 已经能拿到类型检查，运行时零构建。

将来如果它长成一个真正的 CLI（多子命令、要发布、要被别人安装），再按标准形态上 TypeScript + `tsc` → `dist/`。

## 尚未提供的部分

**提醒主链路的调度代码刻意不在这里**。理由见 `../docs/architecture.md` 第四节：它属于运行时适配层，不同平台的 payload 种类、会话目标、投递方式都不同。请按 `platform/` 下的示例自行实现，或用运行时的 `command` 类载荷调用你自己的 `due` 脚本。
