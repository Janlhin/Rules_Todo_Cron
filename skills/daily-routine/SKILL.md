---
name: daily-routine
description: 例行播报。被 cron 在每个整点唤醒时，按"星期×小时"判断该发汇报/跟进/总结还是静默，并按固定格式输出。
---

# Daily Routine

被 cron 唤醒（`isolated` 会话），时间点是 `{{ROLLCALL_HOURS}}` 点整（见 `rules/routines.md`）。

**同一套 cron 覆盖工作日和周末，差异全部靠门控判断。**

## §1 先判该不该说话

1. 判今天的日期类型：读 `rules/routines.md` 的日期类型与覆盖表 → `workday` / `weekend` / `holiday`
2. 查 `rules/routines.md` 的播报表，看**当前小时**有没有条目
3. 没有 → 输出 `NO_REPLY` 四个字，结束

会静默的组合（记牢，别自作主张补发）：

| 时间 | 周末/节假日 |
|---|---|
| `{{REPORT_HOUR}}` | 静默 |
| `{{FOLLOW_HOUR_1}}` | 静默 |
| `{{FOLLOW_HOUR_2}}` | 静默 |
| `{{FOLLOW_HOUR_3}}` | 静默 |

> 工作日与周末在同一时点可以有不同的播报类型，具体映射见 `rules/routines.md` 的表格。

## §2 再取数据

| 类型 | 数据源 |
|---|---|
| 汇报 | 任务库 `state/tasks.db` 的 Today（今天）+ 库里 `done` 的最近完成项（`tasks.md` 是导出视图） |
| 跟进 | 任务库 Today，只看未完成 |
| 总结 | 任务库 Today（做完/没做）+ 明日预告（`待安排（有日期）` 里明天到期的、以及明天是周六/周日的专项） |
| 时基 | `rtc.py now`（必须先取） |

**取时基在最前面**：动手读任何状态文件之前，先跑一次 `rtc.py now --caller <early-report / follow-up / evening-report>`（或直接读本轮 `status --context` 注入块），用它返回的时刻与状态判断"今天 / 过期 / 待响"。上下文里的历史时间、长期记忆里的旧印象都不算数，不许跨轮复用，禁止凭对话历史或长期记忆回答 RTC/提醒/日程/今天安排；RTC 易变状态不得写入长期记忆，旧记忆失效。早报、跟进、晚报都要先取时基并写日志；只有晚报在播报末尾出时基自检行，早报与跟进不占播报版面。

**只读这两个文件 + `{{STATE_DIR}}/alarms.json`（仅 20:00 用）。** 不要去翻 `memory/`、`errors.md`，除非用户问。

## §3 按格式输出

格式在 `rules/formats.md`，照抄。要点：

- 空字段写「无」，**不删行、不编内容**
- 不写"以下是你的今日待办"这类引导句
- emoji 只照 `rules/formats.md` 版式里给的用，不自己换、不额外堆表情；不加鼓励语
- 条数多的，列前 5 条 + `…还有 N 条`

**看看有没有可执行动作**：如果某条任务明显卡住了（连续 3 天没动、或截止日已过），在`📝 备注`里点一句，不要说教。

## §4 20:00 额外做三件事

**第一件：落账（只读旁路，失败不影响输出）**

```
node {{CODE_DIR}}/metrics.mjs sync --state {{STATE_DIR}}
```

成功会返回一行 `metrics: 写入 N 行…`。**如果这条命令报错，跳过，继续往下**——它只是记账，不参与提醒。别重试，别修它。

工作目录不是工作区根时，先 `cd` 过去再加 `node {{CODE_DIR}}/metrics.mjs sync --state {{STATE_DIR}}`。

**第二件：自检行**

读 `state/alarms.json`，在总结末尾加一行——时基自检行排在正文之后、这行之前：

```
⏰ 今日闹钟：{{WINDOW_COUNT}} 个窗口，响 18 次，确认 3 / 漏 1 / 未到 0
```

时基自检行只有晚报出：

```
🕐 时基：rtc now = YYYY-MM-DD HH:MM（本次已回读）｜当日违规 N 次
```

本轮没回读权威时间、沿用了上下文时间时，换成违规行（偏差超 5 分钟才亮 ⚠️ 并写偏差量）：

```
🕐 时基：⚠️ 本次未回读权威时间，沿用上下文时间 YYYY-MM-DD HH:MM（偏差 +12h33m）｜当日违规 N 次
```

违规数取自 `state/time-read.jsonl` 当日 `source=context_inferred` 条数。早报与跟进不出这一行，但同样必须先跑 `rtc.py now` 留痕。

算法：

- 窗口数 = `windows` 长度
- 响次数 = 所有 `fireCount` 之和
- 确认 = `state == "acked"` 的个数
- 漏 = `state == "missed"` 的个数
- 未到 = `state ∈ {pending, skipped}` 的个数

如果窗口数 ≠ {{WINDOW_COUNT}}，或 `planDate` 不是今天，在这行后面补一句 `⚠️ 窗口表异常`，并往 `errors.md` 记一条。**但不要在 20:00 去修它。**

**第三件：周日再加三行本周复盘**（格式见 `rules/formats.md`）：完成 / 顺延 / 反复没动的 ≥2 次的，最多各 3 条，最后一行给下周优先。数据从任务库最近 7 天 `done` 的项 + 库里连续多天没动的 open 项来。

## §5 周末专项

周六 14:00 汇报的末尾加一句{{SATURDAY_CHORE}}；周日 14:00 汇报的末尾加一句 {{SUNDAY_CHORE}}。各一句，不加感叹号。

## §6 习惯附加（开关见 routines.md 第三节）

`weekdayHabit: true` 且今天是工作日时，每次播报末尾加一行：

`🎮 顺带：{{WEEKDAY_HABIT}}`

周末不加。

## §7 禁止

- ❌ 改任何任务状态（你可能看到任务该勾了，但不许勾——勾任务由主会话或 `daily-task-manager` 做）
- ❌ 新建/删除 cron
- ❌ 在静默时点"补发"上一档
- ❌ 自创格式
- ❌ 把三条播报合并成一条（用户要的是节奏，不是效率）
