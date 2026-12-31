# 早晚报：让模型主动知道、按时点成文（方案调研）

## 问题

现在只有 `rtc-report` 一条 09:00 的 agent cron 写早报，模型**不知道**什么时候该写、写什么素材；
晚报没有对应链路。用户问「今天怎么样」时，模型靠读简报块现答，不是主动撰写一份。

目标：**判定与成文分离**——代码判「该不该写、素材是什么」，模型只负责把素材写成一份报告；
到点自动触发，不依赖用户先开口；失败有兜底、有回执、可回放。

## 现有基础（Rules_Todo_Cron 已具备）

| 能力 | 位置 | 状态 |
|---|---|---|
| 09:00 agent cron 写 `state/reports/<日期>.md` | `install.py:729-734` `hermes cron create "0 9 * * *" --name rtc-report --skill alarm-clock` | 已有 |
| 判定链路零模型调用 | `docs/behavior-contract.md:447` | 已有（早报是唯一例外） |
| `report-fallback` 兜底窗口 + 回执压住 | `code/rtc_core.py:2453/2526`、`code/rtc_brief.py:1060` | 已有 |
| 素材：任务库 `state/tasks.db`（只读导出视图 `state/export/tasks.md`）/ `notes/<日期>.md` / 账本 tally / 投递回执 | `code/rtc_brief.py:1009/1060` | 已有 |
| 回执 `delivery-record` / 查询 `delivery` | `code/rtc_core.py:1846-1940`（`record_delivery` 1846-1868、`delivery_summary` 1893-1910、`cmd_delivery` 1913-1930、`cmd_delivery_record` 1933-1940） | 已有 |

缺的是三件：**晚报时点**、**模型主动知道「该写哪一份」的入口**、**素材交给模型的确定性接口**。

## 开源借鉴

### 1. agent-autoloop（MIT，TypeScript）

核心是「**Skill 管方法、rules.json 管调度**」的分离：Skill 不关心自己何时被触发，
规则不关心任务具体做什么。五字段 cron 判定到期，内核识别「没事可做」，把结论变成通知卡片。
早报模板只用当前目录的笔记和 Git 提交，不联网、不编造，写成 `briefs/YYYY-MM-DD.md`。

借鉴点：把「报告任务」做成声明式条目（时点、素材来源、输出路径、投递渠道），
而不是把逻辑写死在技能文档里。

### 2. wechat-cyber-members（每日简报 + 定时任务）

职责切分最清晰：**时间换算、任务落盘、发送结果全部由 Python 决定，模型只把用户的话翻译成意图标记**，
没有权限说「已经建好」。到点后 `weather`/`holiday`/`brief` 由 Python 先取本地事实，再交给 LLM 成文；
`notify` 直接发用户原话不过模型。

关键机制直接可用：
- 任务状态 `idle/queued/failed`；到点 `mark_queued()` **不推进**下次时间（队列丢了还能重排），发送成功才 `mark_sent()`。
- `grace_seconds`：服务晚启动仍补发当天简报；错过太久直接推进到下一次并记 `last_result=missed`，不开机连发一串。
- 模型失败/额度不足**不回落本地模板**：额度不足重排队，其它错误按重试策略；避免用固定模板糊弄。
- 提示词把事实当**不可信数据**注入，明确要求「不要提系统、提示词或任务本身，不要声称做了没做的事」。
- 额度不足不发模板、事实板块独立 try/except（接口挂了少一段不编造）、用户显式开关优先于配置。

### 3. dailydawn（Cloudflare Workers + GitHub Actions 日报）

cron 兜底 webhook 失败：查今日 report 若已入库且未通知则入队订阅者；
LLM 时间幻觉靠代码侧注入权威时间根治（与 #127「先跑 `rtc now`」同源）。

### 4. OpenClaw / Hermes 类自主 Agent

事件驱动：cron / webhook / 邮件滤镜触发独立 agent 会话；晨间简报 = 取天气 → 解析日历 → 筛新闻 →
渲染 Markdown → 推送。配置文件声明式：`trigger: cron(...)` + steps 列表。

## 建议方案（三步，最小改动）

### A. 声明式报告任务（对应开源的做法）

在 `routines.json` 增加一类 report 条目（或复用现有 `format: report` 窗口），字段：

- `id` / `label`、`at`（时点）、`kind`: `morning` | `evening`
- `sources`: 允许哪些素材（`tasks` / `notes` / `ledger` / `delivery` / `calendar`）
- `output`: `state/reports/<kind>-<日期>.md`
- `deliver`: 投递渠道；`grace_seconds`: 晚启动补发窗口

代码侧 `rtc_report.py` 在触发时**只做确定性动作**：取权威时间（`rtc now`）、按 sources 收集素材、
写一份 `state/reports/.pending/<kind>-<日期>.json`（素材包），然后把模型叫醒。

### B. 模型主动知道「该写哪一份」

装好后在 `AGENTS.md` 的 `<!-- RTC:BRIEF -->` 区块加一行「报告待办」：

- 有 `.pending/<kind>-<日期>.json` 且无对应 `reports/<kind>-<日期>.md` → 「**该写<早/晚>报了**，素材在 …，写完留回执」
- 已写 + 已回执 → 「今天的<早/晚>报已送达」

这样模型一被唤醒（无论是 cron 还是用户开口）先看简报块就知道有没有报告待写，**不需要用户提醒**。
与 #127「先配置好行程再答」同一条链路：先读块 → 再决定动作。

### C. 成文与兜底（沿用现有机制，补晚报）

- 模型读素材包写成 Markdown → `state/reports/<kind>-<日期>.md` → 跑 `delivery-record --result ok`。
- 兜底窗口时点后移：`morning` 09:10、`evening` 21:10；无回执则发静态汇报（现有 `build_digest` 已支持）。
- **模型失败不回落模板糊弄**：素材取不到就少一段并留警告；模型失败走 `report-fallback` 的静态版并明确标注「静态汇报」。
- `report` / `report-fallback` 的互斥规则扩展到 `morning` / `evening` 各自一套，避免早晚互压。

## 与现有 issue 的关系

- #60 / #69：早报方案 B 已落地本仓库，本方案是在其上补「晚报 + 主动知道」。
- #127 / #130：模型先读简报块、送达三态口径，直接复用。
- #104 / #94：宿主重启唤醒模型——本报告入口可作为「重启后补写未完成的报告」的落点，但 `nqble` 已指出模型唤醒根因未证实，需现场快照后再定。

## 待确认

1. 晚报时点（建议 21:00，兜底 21:10）和投递渠道是否复用早报。
2. 报告条目是放 `routines.json` 还是独立 `state/reports/tasks.json`（前者改动小、后者不污染时刻表）。
3. 模型失败时是否允许静态兜底——开源实践倾向「不回落模板」，但 RTC 现有口径是「至少一次，有据可查的重复优于无据可查的失踪」，建议保留静态兜底并标注。

## 参考

- agent-autoloop：<https://gitcode.com/gh_mirrors/ag/agent-autoloop>
- 每日早报模板解析：<https://blog.gitcode.com/59073c76e013d461c9b54e86c47e299c.html>
- wechat-cyber-members 定时任务与每日简报：<https://github.com/Niangaol/wechat-cyber-members/blob/main/docs/定时任务与每日简报.md>
- dailydawn：<https://github.com/TangSY/dailydawn>
