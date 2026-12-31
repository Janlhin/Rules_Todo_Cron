# RTC 引擎流程与复杂度风险

本文是 `docs/architecture.md` 的流程视图，不是新的契约。分层职责以 `architecture.md` 为准，状态转换、输出与退出码以 `behavior-contract.md` 为准。

一句话：**RTC 不是“模型每隔几分钟想一次”，而是宿主 cron 定时叫确定性代码；模型只在用户开口时做翻译、调命令、把结果说成人话。**

---

## 1. 分层全景

```mermaid
flowchart TB
  U["用户"]

  subgraph HOST["① 宿主层（Hermes）"]
    CP["cron: rtc-plan<br/>每天 06:00"]
    CD["cron: rtc-due<br/>每 5 分钟"]
    CR["可选 cron: rtc-report<br/>09:00 模型早报"]
    DL["投递渠道<br/>stdout 非空才发送"]
  end

  subgraph MODEL["② 表达层（模型 + 技能）"]
    SK["alarm-clock / daily-task-manager"]
    CMD["调用 rtc.py / rtc_once.py"]
  end

  subgraph ENGINE["③ 判断层（确定性代码）"]
    CORE["rtc_core.py<br/>状态机 / 判定 / 写入"]
    PLAN["rtc_plan.py"]
    DUE["rtc_due.py"]
    ONCE["rtc_once.py"]
    BRIEF["rtc_brief.py"]
    HIST["rtc_history / metrics / audit"]
    CAL["rtc_ics / event_cmd / occurrence"]
    ARCH["rtc_archive / remote_sync"]
    REC["rtc_recovery<br/>心跳 / 自检"]
  end

  subgraph DATA["④ 内容层（文件与库）"]
    R["rules/routines.json"]
    A["state/alarms.json"]
    N["state/alarms.next.json"]
    S["state/schedule/*.json"]
    H["state/history.db"]
    M["state/metrics.db"]
    AU["state/audit.jsonl"]
    IC["calendar/*.ics"]
    BK["Git 主账本 + 周度 zip"]
  end

  U -->|"自然语言"| SK
  SK --> CMD
  CMD -->|"退出码 + stdout/stderr"| CORE

  CP --> PLAN --> CORE
  CD --> DUE --> CORE
  CR -->|"写报告 / 回执"| CORE

  CORE --> R
  CORE --> A
  CORE --> N
  CORE --> S
  CORE --> H
  CORE --> M
  CORE --> AU
  CORE --> IC
  CORE --> BRIEF -->|"RTC:BRIEF 区块"| AG["AGENTS.md"]
  AG --> SK
  CORE --> ARCH --> BK
  CORE --> REC

  A -->|"读当天账本"| DUE
  DUE -->|"命中：打印文案"| DL --> U
  DUE -->|"未命中：空 stdout"| DL
```

依赖方向大体是单向的：模型只经过命令行进入判断层，cron 只经过薄封装进入判断层，判断层再读写内容层。真正的共享热点只有一个：`state/alarms.json`。

---

## 2. 一天的主循环

```mermaid
flowchart LR
  A["人改时刻表<br/>set-time / add-window"] --> B["06:00 plan<br/>生成当天窗口"]
  B --> C["state/alarms.json<br/>当天账本"]
  B --> D["state/schedule/日期.json<br/>永久快照"]
  B --> E["history.db / metrics.db<br/>brief / backup"]
  B --> N["state/alarms.next.json<br/>预排明天"]

  C --> F["每 5 分钟 due<br/>纯代码判定"]
  F -->|"命中窗口"| G["stdout 文案<br/>宿主投递"]
  G --> H["用户收到"]
  H -->|"起了 / 推迟 / 勾清单"| I["模型 ack / snooze / check"]
  I --> C

  F -->|"未命中"| J["空 stdout = 静默"]
  F -->|"到点未确认 / 超过次数"| K["missed"]
  K --> L["日切 rollover<br/>写入 history，生成新一天"]
  C --> L
  N -->|"跨日激活"| C
```

按时间顺序：

1. **06:00 `plan`**：读 `rules/routines.json` 与 `calendar/*.ics`，生成当天窗口，写 `state/alarms.json`、每日快照、`history.db`、`metrics.db`，刷新 `AGENTS.md` 的 `RTC:BRIEF`，跑备份，预排明天 `state/alarms.next.json`。
2. **跨日第一轮 `due`**：今天的账本还没激活时，先尝试激活昨晚预排的 `alarms.next.json`；没有预排就现场调用一次 `plan`。
3. **每 5 分钟 `due`**：读账本，记心跳，判断到点窗口；命中就改状态并打印文案，未命中就空输出。
4. **宿主投递**：`stdout` 是唯一要发出去的正文，空 `stdout` 表示静默，所有诊断只走 `stderr`。
5. **用户回复“起了 / 好了 / 推迟半小时”**：模型调用 `ack`、`ack --snooze` 或 `check`，代码写状态、审计与历史。
6. **日切**：昨天的窗口进入历史，今天重新生成，快照与 `history.db` 永久保留。

---

## 3. 模型介入流程

```mermaid
sequenceDiagram
  autonumber
  participant U as 用户
  participant M as 模型 + 技能
  participant C as RTC 命令
  participant F as 文件 / 数据库
  participant H as 宿主 cron / 投递

  U->>M: “明天 9 点提醒我寄东西”
  M->>C: status --context / now
  C-->>M: 唯一当前时间 + 今日上下文

  M->>M: 判断有没有周期词？
  alt 没有周期词：一次性
    M->>C: rtc_once.py 09:00 “寄东西” --date 明天
  else 有周期词：每天 / 每周
    M->>C: add-window --id ... --start 09:00 ...
  end

  C->>F: 写 routines / alarms / audit
  C-->>M: 退出码 0 或非 0 + stderr
  M-->>U: “加好了，明天 9 点提醒你”

  Note over H: 06:00 plan；每 5 分钟 due<br/>这两条 cron 不调用模型
  H->>C: due
  C-->>H: 命中则 stdout 文案；否则空
  H-->>U: 投递提醒

  U->>M: “起了”
  M->>C: ack --text “起了”
  C->>F: 写 alarms / audit / history
  C-->>M: 退出码 0 / 2 / 4
  M-->>U: “好，记上了。”
```

模型真正会介入的场景只有五类：

| 场景 | 模型做什么 | 代码做什么 |
|---|---|---|
| 新增提醒 | 把“明天 9 点”翻译成 `rtc_once.py` 或 `add-window` | 校验、写时刻表、盖章 |
| 改期 / 取消 / 停用 | 调 `set-time`、`postpone`、`cancel`、`disable`、`enable` | 写配置、写审计 |
| 用户确认 | 调 `ack`、`ack --snooze`、`check` | 改当天账本状态 |
| 查询行程 | 跑 `now`、`status`、`brief`、`schedule`、`history`、`stats` | 返回确定答案 |
| 09:00 早报 | 模型写 `state/reports/<日期>.md`，投递后记回执 | 兜底窗口只认 `delivery-record` |

模型不介入：不判断“现在该不该响”，不写 `state/alarms.json`，不手改 `rules/routines.json`，不创建/删除/暂停 cron，不把“发出去了”说成“已送达”。

---

## 4. 模块职责

| 模块组 | 代表文件 | 干什么 | 谁调用 |
|---|---|---|---|
| 命令入口 | `rtc.py`、`rtc_core.py` | 解析子命令、状态机、`plan` / `due` / `ack` / 改期 | 模型、cron |
| 定时包装 | `rtc_plan.py`、`rtc_due.py` | 宿主 cron 的薄入口 | 宿主 cron |
| 一次性提醒 | `rtc_once.py` | 只响一次、送达即完成 | 模型 |
| 行程简报 | `rtc_brief.py` | 刷新 `AGENTS.md` 的 `RTC:BRIEF` 区块 | `plan` / `due` / `ack` |
| 历史与统计 | `rtc_history.py`、`rtc_metrics.py`、`rtc_audit.py` | `history.db`、`metrics.db`、只追加审计流 | 代码 |
| L2 日历 | `rtc_jscalendar_store.py`、`rtc_jscalendar_migrate.py`、`rtc_ics.py`、`rtc_event_cmd.py`、`rtc_calindex.py`、`rtc_occurrence.py`、`rtc_rrule.py` | 事件 CRUD、重复规则、事件窗口；JSCalendar 对象是事件定义真相，ICS 仅导出出口（#182 P3/P4 已落地） | 模型命令 / `plan` |
| 备份 | `rtc_archive.py`、`rtc_remote_sync.py` | Git 主账本、周度 zip、远端同步 | 代码 |
| 健康检查 | `rtc_recovery.py` | 心跳、自检、异常告警 | `due` |
| 自然语言前端 | `rtc_nlu.py` | 解析“明天下午三点”这类短语 | `rtc_once` / 事件写命令 |
| 任务清单 | `rtc_tasks.py` + `daily-task-manager` 技能 | `state/rtc.db` 的 `tasks` 表为唯一真相，`state/export/tasks.md` 为只读导出缓存，不建 cron | 模型命令 |

数据层要记住四条：

- `rules/routines.json`：人写的时刻表，模型只能通过命令改。
- `state/alarms.json`：当天账本，只有代码能写。
- `calendar/*.ics`：ICS 导出/交换格式，不是内部真相（#182：`state/jscalendar.json` 的 JSCalendar 对象为事件定义真相，ICS 仅出口；P3 转换、P4 账本替换已落地）；`state/calendar-index.db` 只是可重建索引。
- `state/history.db`：历史唯一真相；`metrics.db` 是可删可重建的统计旁路，`audit.jsonl` 是只追加审计流。

---

## 5. 复杂度风险

复杂本身不是问题；风险在于**同一份账本有多个写入口，以及“记账”和“投递”不是同一个原子动作**。

| 隐患 | 会怎么绊脚 | 现有护栏 | 判断 |
|---|---|---|---|
| 一次性提醒可能静默丢失 | `due` 先把状态写成 `delivered`，再打印文案；进程在写盘后、打印前挂掉，或宿主发送失败，账本说“已送达”，用户却没收到 | 原子写、`rev` 锁 | 最该补 |
| `rtc_once` 每次加提醒都全量重排 | 加一条一次性提醒会跑 `plan --force` 重建当天账本，再合并旧状态；并发 `ack` 时合并冲突只打印警告，命令仍返回 0 | 回滚 `routines.json`、`rev` 锁 | 高风险写路径 |
| 06:00 `plan` 撞上 `ack` / `due` | `plan` 冲突不重试，直接退出 0；`due` 可以兜底再调 `plan`，但首条提醒可能晚 | 乐观锁、carry-forward、`due` 兜底 | 中风险 |
| 当天事件不自动进账本 | `event create` 只写 `state/events.json` 影子账本，不会自动重排当天 `alarms.json`；06:00 后新增“今天 15:00 的事件”，当天可能不响 | 次日 `plan` 会带上；可手动 `plan --force` | 产品口径要明确 |
| 简报和索引是缓存 | `AGENTS.md` 的 `RTC:BRIEF`、`metrics.db`、`calendar-index.db` 都是派生视图；刷新失败只写 `stderr`，模型可能照着旧简报说话 | 可重建、`status` 可兜底 | 低到中 |
| 备份不是全局事务 | zip 和 Git 可能截在不同 `rev`；恢复时可能把不同时刻的文件拼在一起。`history.db` 有 SQLite 一致性快照，但整个工作区不是 | 原子写、快照、CRC | 低到中 |

### 哪些复杂是必要的

- `plan` 和 `due` 分开：为了不让模型参与“该不该响”的判断，必须保留。
- `alarms.json`、`history.db`、`audit.jsonl`、`metrics.db` 分开：一个是真相，一个是历史，一个是审计，一个是可重建索引；合并会失去可恢复性。
- `rev` 乐观锁和原子写：多入口写同一账本的前提，不能省。
- 多盘备份 + Git 三端：这是冗余，不是冲突。
- `.ics` 真相 + 索引：索引可重建，方向是对的。

所以不建议推倒重来，而是给最热的写路径加护栏。

---

## 6. 最小加固顺序

1. **给所有用户可见的提醒加投递回执**：`delivered` 不要在实际投递前写；没有回执就保持 `ringing`，下一 tick 重试。接受“偶尔重复”，换“不会静默丢失”。
2. **把一次性提醒改成轻量追加**：不要每次 `rtc_once` 都 `plan --force` 全量重建；直接在 `rev` 锁下追加当天账本，同时更新 `routines.json`，明天再由正常 `plan` 接管。
3. **给 `plan` 加心跳和 06:10 兜底**：记录 `lastPlanOkAt`；06:10 还没有今天的计划，就让 `due` 强制补跑并告警，避免“06:00 冲突一次，首条提醒晚很久”。
4. **当天事件创建后触发一次同日重排**，或明确约定“事件只从次日 `plan` 生效”。
5. **给简报带上 `planDate` / `rev` / `generatedAt`**：模型发现过期就拒绝照读，改用 `status`。

如果只做一件：先做第 1 条。如果只做两件：再加第 2 条。

---

## 7. 故障注入验收清单

复杂度是不是护栏，不看代码量，看这些缝有没有测试：

- 在 `due` 写盘后、打印前杀掉进程：一次性提醒会不会静默丢失？
- 在宿主发送成功后、写回执前杀掉进程：下一 tick 会不会重复投递？
- `ack` 与 `plan --force` 同时发生：最终账本是否保留 `acked`，而不是被重建回 `pending`？
- 06:00 `plan` 写入冲突：今天的计划最晚什么时候出现？首条提醒会不会晚？
- 10:00 创建“今天 15:00”的事件：当天会不会响？如果不响，技能是否明确告诉用户？
- `AGENTS.md` 刷新失败后，模型被问“今天还剩什么”：它会读旧简报，还是回退到 `status`？
- 从不同 `rev` 的 zip / Git 备份恢复：`alarms.json`、`history.db`、`AGENTS.md` 是否互相一致？

---

## 8. 结论

RTC 现在不是“复杂到不能用”，而是“复杂到必须守住两条铁律”：

- **每个事实只有一个写入口。**
- **每次用户可见的投递都有回执。**

守住这两条，复杂度是护城河；守不住，复杂度就会开始互相绊脚。
