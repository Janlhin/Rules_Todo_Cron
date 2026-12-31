# routines.example.md — 时刻表模板

> **全系统唯一的「何时响」真相源。** 机器可读版本见 `contract/routine.schema.json` 与 `contract/examples/routines.example.json`。
> 所有 `{{...}}` 都要换成你自己的值。本文件不出现任何路径或平台命令。

时区：`timezone` 填 IANA 名 `{{TIMEZONE}}`（如 `Asia/Shanghai`、`America/New_York`，跟随夏令时）；
`tzOffset`（`{{TZ_OFFSET}}`）是旧格式固定偏移，仅作缺 `timezone` 时的兼容回退，不跟随夏令时。详见 `docs/timezone.md`。所有时间按本地时间理解。

顶层建议加一个 `"id"`（`^[a-z0-9-]+$`，例如 `"id": "main"`）：执行历史按它归档，
以后换文件、改文件名都不影响历史对齐；省略时按 `default` 处理。

---

## 一、日期类型

| 类型 | 判定 |
|---|---|
| `workday` | 周一到周五，且不在节假日覆盖表里 |
| `weekend` | 周六、周日，且不在覆盖表里 |
| `holiday` | 出现在下面的覆盖表里的日期 |

优先级：覆盖表 > 星期几。**覆盖表手工维护，不联网抓取**——网络失败会造成静默漏响。

```
YYYY-MM-DD holiday   说明
```

---

## 二、闹钟窗口

| id | 名称 | 窗口 | 间隔 | 次数 | ack 关键词 |
|---|---|---|---|---|---|
| `{{WINDOW_A_ID}}` | 起床 | `{{WAKE_TIME}}` – `{{WAKE_END}}` | 5 分钟 | 6 | {{ACK_HINTS_A}} |
| `meds-am` | 例行事项 A | `{{MORNING_TIME}}` – `{{MORNING_END}}` | 5 分钟 | 6 | 好了 / 办了 |
| `meds-noon` | 例行事项 B | `{{NOON_TIME}}` – `{{NOON_END}}` | 5 分钟 | 6 | 好了 / 办了 |
| `meds-pm` | 例行事项 C | `{{EVENING_TIME}}` – `{{EVENING_END}}` | 5 分钟 | 6 | 好了 / 办了 |

规则：

- 窗口是闭区间，末次也算
- 到 `end` 仍未确认 → 判 `missed`，不补响、不顺延
- 第二次及以后的响铃开头标「第 N 次」
- **确认（`ack`）是一个状态字段，不是「删掉剩余几条任务」**

开关：`weekendAlarms: true` / `holidayAlarms: true`（false = 该日期类型不响闹钟）。

这两个开关**已被 `rtc.py` 消费**：置为 `false` 的日期类型是**合法空日**——静默、不报配置错误，但照常落盘 state 与心跳。

---

## 三、例行播报

cron 只能给一套触发表达式，**日期类型差异由技能按「星期 × 小时」门控**。

| 时点 | 工作日 | 周末 / 节假日 |
|---|---|---|
| `{{REPORT_HOUR}}` | 汇报 | 静默 |
| `{{FOLLOW_HOURS}}` | 跟进 | 静默 |
| `{{WEEKEND_REPORT_HOUR}}` | 跟进 | **汇报** |
| `{{WEEKEND_FOLLOW_HOUR}}` | 跟进 | 跟进 |
| `{{SUMMARY_HOUR}}` | 总结（今天 + 明日预告） | 总结 |

数据源口径：汇报 = 今天 + 昨天；跟进 = 今天；总结 = 今天 + 明日预告。

周末专项挂在周末汇报末尾各一句，不单独发消息：周六 `{{SATURDAY_CHORE}}`，周日 `{{SUNDAY_CHORE}}`。

---

## 四、一天里的相位

约束的是**主动发起**的消息；用户问话时不受限制。

| 相位 | 时段 | 能否主动发消息 |
|---|---|---|
| 活跃 | `{{ACTIVE_START}}` – `{{ACTIVE_END}}` | 可以 |
| 收尾 | `{{SUMMARY_HOUR}}` – `{{ACTIVE_END}}` | 只有总结可以 |
| 安静 | `{{ACTIVE_END}}` – `{{ACTIVE_START}}` | 不许（P0 例外） |

判定方式：**看当前时间**，不用记状态，因为表是固定的。

没做完的事留到第二天汇报里说，不要在深夜补发。

---

## 五、日切生成规则

1. 判今天的日期类型 → 决定窗口集与播报集
2. 生成窗口，`start` / `end` 补齐年月日与时区偏移（IANA 时区按当时偏移，旧固定偏移用 `{{TZ_OFFSET}}`）
3. `expectFires` = 窗口分钟数 ÷ 间隔 + 1
4. `planDate` = 今天，`rev` + 1
5. 昨天遗留的 `pending` / `ringing` 判 `missed`，压一行进 `history`（保留 14 天）
6. 校验窗口数与 `expectFires` 合计，不符就别写，记一条错误

**幂等**：`planDate` 已是今天且由日切生成过，直接跳过。

---

## 六、有效期与一次性提醒

窗口可以带有效期，也可以是一次性的。

| 字段 | 含义 |
|---|---|
| `validFrom` | 该窗口从哪一天开始生效（含）。省略 = 无限期 |
| `validUntil` | 该窗口到哪一天失效（含）。省略 = 无限期 |
| `oneOff` | `true` = 一次性提醒：只响一次，送达即完成（`state: delivered`），不需要确认 |

### 带截止日的周期任务（版本限时）

```
{
  "id": "season-event",
  "label": "版本限时任务",
  "start": "10:00", "end": "10:25", "intervalMin": 5, "expectFires": 6,
  "validFrom": "2026-11-10", "validUntil": "2026-12-31"
}
```

有效期内每天照常响；超出 `validUntil` 就不再生成窗口。

### 一次性提醒（只响一次）

```
{
  "id": "trip-shenzhen",
  "label": "深圳行程",
  "start": "09:00", "end": "09:15", "intervalMin": 5, "expectFires": 1,
  "ackHints": ["好了"],
  "oneOff": true,
  "validFrom": "2026-09-30", "validUntil": "2026-09-30"
}
```

- `oneOff: true` 时 `expectFires` 必须是 `1`（契约强制）
- `validFrom` 与 `validUntil` 同日 = 只在这一天出现
- 响过一次后状态是 `delivered`，不再等确认；第二天该窗口不再生成
- **没确认也一样不重生**：一次性只活在指定那一天。当天没看到 = 错过了，不会第二天补响（补响等于「幽灵提醒」，见审计 #5）
- 过期的那一条会在下次 `plan` 时从 `rules/routines.json` 里清掉，但 `state/history.db` 里留着记录——`history --range A..B` 照样查得到它那天响过没有

**`end` 决定容错有多宽**，按提醒的性质选：

| 提醒性质 | 写法 | 错过 `start` 后 |
|---|---|---|
| 精确时刻（会议、航班） | `end` = `start` + 15 分钟 | 15 分钟内还能收到，之后静默跳过 |
| 当天提醒（旅游、生日、还款） | `end` = 当天 `23:45` | **当天任何时候开机都能收到** |

一次性提醒只响一次，错过了没有第二次——所以凡是「那天做就行」的事，都把 `end` 拉到当天末尾。

### 倒计时提醒（带截止日的事）

窗口加 `dueDate` 就是倒计时：**文案自动带剩余天数，每天提醒一次，直到截止日当天。**

```
{
  "id": "zzz",
  "label": "限时活动",
  "start": "20:00", "end": "20:15", "intervalMin": 5, "expectFires": 1,
  "ackHints": ["好了"],
  "dueDate": "2026-05-10",
  "validFrom": "2026-05-08"
}
```

文案（**天数由代码算，不由模型判断**）：

| 距离截止 | 文案 |
|---|---|
| 2 天以上 | `限时活动 —— 20:00（距截止还有 2 天）` |
| 1 天 | `限时活动 —— 20:00（明天截止）` |
| 当天 | `限时活动 —— 20:00（最后一天！）` |
| 截止日次日 | `限时活动（复盘） —— 20:00（复盘：昨天已结束）（已过期 1 天）` |

倒计时的完整生命周期：

```
validFrom ──→ 截止日前一天      每天一次，剩 N 天
dueDate   ──→ 截止日当天        每天一次，「最后一天」
dueDate+1 ──→ 复盘日            只响一次，标签带「（复盘）」，响完永停
dueDate+2 ──→ 之后            永不生成（不是「还没到」，是已经结束）
```

规则：

- 给了 `dueDate` 的窗口，**每天只提醒一次**（`expectFires` 固定为 1）
- 从 `validFrom` 起每天提醒，**昨天确认过不代表事情做完了**，次日仍提醒
- **不给 `validUntil` 就按上面的生命周期走**：最多活到 `dueDate+1`，不会无限期每天响
- 显式给 `validUntil` 就按有效期算；`validUntil` 早于 `dueDate+1` 的老配置保持旧行为——收盘于 `validUntil`，没有复盘日
- 取消（`cancel`）= 整段停，含复盘日：代码会给窗口打 `canceled`，次日不再复盘
- 三种类型的身份写在状态的 `type` 字段里：`fixed`（周期重复，可带 `dueDate` 变倒计时）、`oneoff`（只活在指定日期）、`appointment`（一次性 + 倒计时显示，只响一次）；`cancelled` 不是类型，是覆盖在任意类型上的状态

### 提前提醒与截止阶梯（可选）

两个可选策略字段，**省略时行为与旧版完全一致**。时长只接受 `Nm`（分钟）/ `Nh`（小时），不接受天。

```
{
  "id": "wake",
  "label": "起床",
  "start": "07:00", "end": "07:25", "intervalMin": 5, "expectFires": 6,
  "ackHints": ["起了"],
  "preRemind": "30m"
}
```

- `preRemind`：在当天 `start` 之前多久先响一次（如 `"30m"`、`"1h"`）。响完不占当天普通到点次数，到点照常响。
- `ddlLadder`：截止阶梯，只对带 `dueDate` 的倒计时窗口生效，如 `["24h", "12h"]`。锚点是截止日当天窗口 `start`；每个阶梯点各响一次，阶梯不含到点本身，截止日晚的普通到点照常。
- 同一窗口同一天，每个提前点 / 阶梯标签只响一次；跨日不补响。已确认（`ack`）的窗口当天不再补提前类提醒。
- 输出后缀与审计 / history 类型都能区分提前提醒、阶梯提醒与普通到点；完整口径见 `docs/behavior-contract.md` §5f。

### 摘要窗口（跟进 / 总结）

窗口加 `format` 就是摘要窗口：**到点那一刻由代码用本地数据现算文案**，不用模型在线，
也不是静态 `label`。

```
{
  "id": "evening",
  "label": "助理总结",
  "start": "19:00", "end": "19:04", "intervalMin": 5, "expectFires": 1,
  "ackHints": ["知道了"],
  "format": "summary"
}
```

- `follow` → 按 `rules/formats.md` 的「跟进」版式：今日待办 / 进展 / 需要做什么
- `summary` → 按「总结」版式：已完成 / 未完成 / 备注 / 明日预告，外加自检行
  （`⏰ 今日闹钟：N 个窗口，响 M 次，确认 A / 漏 B / 未到 C`）
- `report` → 按「汇报」版式：读 `state/reports/<日期>.md`（模型写的）；读不到就用静态汇报兜底
- `report-fallback` → **只做兜底**：当天有汇报的**投递回执**（`result=ok`）才静默（记 `skipped`，原因 `covered_by_receipt`）；没有回执就有文件补发文件正文、没文件发静态汇报
- `--format none` 是 CLI 清除哨兵（配 `add-window --update` 使用）：只删除窗口已有的 `format` 键，不会把 `none` 写进 `rules/routines.json`；因此 `contract/routine.schema.json` 的窗口 `format` 枚举只列 `follow / summary / report / report-fallback`，与落盘数据一致
- 数据全在本地：`state/alarms.json` 里响了几次、哪条确认哪条漏；`state/export/tasks.md` 的 Today 段
- 同一份数据算出同一段文字；数据读不出来 → 自动退回普通提醒文案，**照常响**
- `follow` / `summary` 不新增 cron，仍由 `rtc-due` 命中；不带 `format` 的窗口行为完全不变
- `report` / `report-fallback` 配合一条 09:00 的 agent cron 使用（见 `platform/hermes.md`），
  这是唯一突破「cron 恒定两条」的配置，需要显式批准

**早报两种模式二选一**（`plan` 会拒绝同时启用，否则同一份汇报会发两遍）：

模式 A：不跑 agent cron，`due` 自己出稿：

```
{ "id": "brief-morning", "label": "☀️早报", "start": "09:00", "end": "09:04",
  "intervalMin": 5, "expectFires": 1, "ackHints": ["知道了"], "format": "report" }
```

模式 B：09:00 模型写 + 投递并留回执，09:10 兜底只在没有回执时接管：

```
{ "id": "brief-morning-fallback", "label": "早报兜底", "start": "09:10", "end": "09:14",
  "intervalMin": 5, "expectFires": 1, "ackHints": ["知道了"], "format": "report-fallback" }
```

兜底窗口不计入「今日闹钟 N 个窗口」的统计。

### 带清单的提醒（逐项打勾）

窗口加 `checklist` 就是一份要逐项打勾的单子。到点提醒会把整张单子发给你，并标出还剩几项。

**默认仍是一天只响一次**（旧配置升级后不会被改成一天响十几次）。只有显式加
`"checklistRepeat": true`，才会按 `start` / `end` / `intervalMin` 的节奏重复问，
直到清单全部勾完；此时 `expectFires` 必须等于算术次数（CLI 的
`--checklist-repeat` 会自动算，`--checklist-once` 是默认值）。

```
{
  "id": "pack",
  "label": "清点并带走",
  "start": "20:00", "end": "20:15", "intervalMin": 5, "expectFires": 1,
  "ackHints": ["好了"],
  "checklist": ["电饭煲", "电脑", "被子枕头", "牙膏"]
}
```

清单项也可以写成 `{ "id": "...", "label": "..." }`：

```json
"checklist": [
  { "id": "rice-cooker", "label": "电饭煲" },
  { "id": "laptop", "label": "电脑" }
]
```

`id` 是这一项的**稳定身份**，跨日、跨次都在用：改了文案、调了顺序，已经打过的勾还是它。
省略 `id` 时按标签内容算一个哈希（`i` + 10 位），对「文案不改」的清单同样稳定。
**序号只是显示用的**：`--item 2` 能勾到第二项，但存下来的是它的 id，不是 `"2"`。

如果哪天把某一项从清单里删掉，昨天的勾选不会静默消失——会在 `history.db` 的
`events` 里记一条 `orphaned`，可以用 `events <窗口>` 查。

到点提醒长这样：

```
清点并带走 —— 20:00（还剩 4 项）
☐ 电饭煲 ☐ 电脑 ☐ 被子枕头 ☐ 牙膏
逐项打勾说「电饭煲拿到了」；全部拿到说「好了」
```

逐项打勾：

```bash
python rtc.py --workspace <dir> check --window pack --item "电饭煲"   # 按名称
python rtc.py --workspace <dir> check --window pack --item 2          # 按序号
python rtc.py --workspace <dir> check --window pack --item "电饭煲" --undo
```

规则：

- 清单窗口**每天只提醒一次**（`expectFires` 固定为 1）
- **勾选状态跨天延续**——昨天打了 3 项，今天还剩 15 项，清单不因日切重置
- 全部打完 → 窗口自动置为 `acked`，之后不再提醒
- **撤销打勾会把窗口一起退回未完成**：打完 4 项又撤销 1 项，窗口回到 `pending`，
  下一次到点会重新提醒（否则会留下「窗口已确认、清单没勾完」的矛盾，审计 #8）
- **清单和闹钟是两条轴**：窗口响不响不影响清单内容，清单勾了几项也不改写窗口的
  响铃次数；只有「全部勾完」这一个动作会让窗口停下来
- `check` 的 **stdout 保持为空**：它由用户交互触发，不是定时任务，不该被投递出去；
  结果看退出码（0 成功），细节在 stderr

### 推迟（改到别的日子）

推迟不是「改时间」，是**改日期**：时间不变，整件事挪到另一天。

```bash
python rtc.py postpone --window travel --to 2026-05-11   # 挪到指定日期
python rtc.py postpone --window travel --days 3             # 往后推 3 天
python rtc.py postpone --window travel --deadline --to 2026-06-01  # 移动截止日
```

三种窗口的推迟语义各不相同：

| 窗口类型 | 推迟做了什么 |
|---|---|
| 一次性（`oneOff`） | `validFrom` / `validUntil` 一起挪到目标日；今天那次标 `skipped` |
| 有效期区间 | 整个区间平移，时长不变（`--deadline` 则移动截止日） |
| 倒计时（`dueDate`） | 截止日挪到目标日，剩余天数由代码重算 |
| 周期（无日期字段） | 目标日之前的日期写进 `skipDates`，**跳过这几天**，之后照常 |

共同点：**时刻（`start` / `end`）一律不变**，所以是「明天同一时间」。

推迟后今天那次不会再响（状态记为 `skipped` + 原因 `postponed`），
明天由 `plan` 从时刻表重新生成——**不需要重建任何定时任务**。

会拒绝的情况（退出码 `3`）：目标日期不晚于今天、目标日与该窗口的 `dateTypes` 冲突、
目标日是显式禁用的日期类型。宁可当场报错，也不要「推迟成功但明天不响」。

### 取消 / 完成 / 永不提醒

> 这三种操作都会**留档**：次日起，永久快照 `state/schedule/<日期>.json` 的 `results` 层
> 会记下每个窗口的实际状态与原因（推迟 / 取消 / 漏响）。
> 一年后用 `rtc.py history <日期>` 查得到。

三个不同的意图，三条命令。**别混用**：

| 用户说 | 命令 | 效果 |
|---|---|---|
| 「那个会不去了」 | `cancel` | 取消**一个安排** |
| 「这件事做完了」 | `complete` | 记录完成 + 以后不再提醒 |
| 「以后都别提醒我了」 | `disable` | 永久停用**一类提醒**（可用 `enable` 撤销） |

```bash
python rtc.py cancel   --window travel              # 取消今天这个安排
python rtc.py cancel   --window travel --date 2027-03-01   # 取消未来某天那次
python rtc.py cancel   --window travel --undo       # 反悔：撤销今天那次取消（当天有效）
python rtc.py complete --window pack --text "打完了"  # 完成 + 停用
python rtc.py disable  --window tea                  # 永不提醒
python rtc.py enable   --window tea                  # 又想起来了
```

`cancel` 对不同窗口的含义不同：

| 窗口类型 | cancel 的效果 |
|---|---|
| 一次性（`oneOff`） | 这件事不做了 → 彻底不生成 |
| 倒计时（`dueDate`） | 截止日截断到今天 → 以后不再生成 |
| 有效期区间 | 有效期截断到今天 → 以后不再生成 |
| 周期（无限期） | **只取消今天这一次**，明天照常 |

最后一行是重点：周期窗口没有「这件事」可以取消——它每天都在。
要永久停用请用 `disable`。

当天误取消可用 `cancel --undo` 按审计痕迹把今天这次恢复到取消前状态；痕迹只在
当天有效，跨日不可撤销，也不会把 `disable` 永久停用的窗口复活。

`complete` 与 `ack` 的区别：

- `ack` = 「这次我知道了，别再响了」→ 只停今天，明天照常
- `complete` = 「这件事做完了，以后也不用提醒」→ 记录完成 + 永久停用

`disabled: true` 是配置里的永久开关。全部窗口都被停用时，那一天是**合法空日**（静默），不是配置错误。

> ⚠️ 别在窗口里自造 `status`、`done`、`acked` 这类字段。契约
> （`contract/routine.schema.json`）不允许未定义字段，`plan` / `due` 会直接报错点名它们——
> 这些字段不会被排程读取，写了等于没写；而用户看到「已标记完成」会以为关掉了，实际还在响。
> 配置里只有 `disabled`、`canceled`、`skipDates` 三种停止语义；
> 「我回了」「做完了」「以后别提醒」分别对应 `ack` / `complete` / `disable`。

### 空日的两种含义

| 情况 | 行为 |
|---|---|
| 有效期内没有窗口（还没开始 / 已结束） | **合法空日**：静默，照常落盘 state |
| `weekendAlarms` / `holidayAlarms` 为 `false` | **合法空日**：静默 |
| 有窗口在有效期内，却被 `dateTypes` 全部排除 | **配置错误**：退出码 `3`，提示检查 `dateTypes` |

### 单个窗口写错：跳过它，别拖垮整天

`plan` 生成账本前逐个窗口核算（`start` / `end` / `intervalMin` 与 `expectFires`）。
某个窗口算不出来时**只跳过这一个**，在可投递输出里点名它的 `id` 和原因，
其余窗口照常进账本——一条写错的提醒不该让一整天的提醒全部消失。

修好后跑 `plan --force` 补进今天的账本（`planDate` 已是今天时 `plan` 默认幂等跳过、不会重算）。

`simulate` / `expected_today_ids` 这类只读预演**保持严格**（退出码 `3`）：
预演的意义就是「先在这里看清问题」，静默跳过等于把问题藏起来。
