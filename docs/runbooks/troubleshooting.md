# 排查（troubleshooting）

先记住一条顺序：**状态 → 触发 → 投递**。

"我什么都没收到"这句话里藏着三种完全不同的故障，从第 3 步开始查，会浪费一晚上。
下面四类失败，每类给一条命令，照顺序做完基本能定位到底坏在哪一层。

文中的 `<CODE_DIR>` 是 `rtc.py` 所在目录（Hermes 默认 `~/.hermes/scripts`，
Windows 是 `%LOCALAPPDATA%\hermes\scripts`）；`<WORKSPACE_DIR>` 是你的工作区
（默认 `~/.hermes` 之外的独立目录，例如 `C:\Users\<你>\RTC`）。

---

## 0. 先看全貌（30 秒）

```bash
python <CODE_DIR>/rtc.py --workspace <WORKSPACE_DIR> brief
```

这一页会告诉你：现在在响什么、接下来还有几点、今天已过了什么。

- 有内容、时刻也对 → 状态层是好的，问题在第 2 或第 3 层
- 一片空白 / 报错 → 直接跳到第 3 类（状态坏了）

---

## 1. 没触发：到点了，但什么都不响，也没有报错

**一条命令：**

```bash
hermes cron list
```

**看什么：**

| 现象 | 含义 | 修法 |
|---|---|---|
| 只有 `rtc-plan`，没有 `rtc-due` | 每 5 分钟那半条根本没建 | 重跑 `install.py --setup-cron`，或手动 `hermes cron create "*/5 * * * *" --name rtc-due ...` |
| 有两条，但 `Next run` 是几小时前 | 网关没在跑，cron 不会自己走 | `hermes gateway status`，不跑就 `hermes gateway restart` |
| `Last run` 显示 `ran, but ... catch-up` | 补跑发生在窗口之外，等于没响 | 正常，等下个窗口即可 |

`Last run` 是判断"触发层活不活"的唯一权威，别用"我觉得它应该响"代替。

### 1.1 表里只剩一次性提醒（今天能响、明天不响）

**一条命令：**

```bash
python rtc.py --workspace <ws> status
```

看到 `⚠ 时刻表里没有日常窗口（一次性 N 条）`，或者 `status --json` 里 `timetable.recurring` 是 0，
就说明时刻表被清成了只剩 `once-*`：今天那一条照响，明天 `rtc-plan` 排不出日常工作窗口。

| 现象 | 含义 | 修法 |
|---|---|---|
| `plan` 的 stderr 有"时刻表里只有一次性提醒" | 同上，只是从计划侧报出来 | 按 `rules/routines.json` 把日常窗口补回去，再 `plan --force` |
| `install.py --smoke` 直接判失败并提示"没有日常窗口" | 自检拒绝给假绿灯 | 先补表，再重跑 `--smoke` |

**注意**：这三个入口都只是"报警"，不会替你补表——时刻表是你的作息，脚本不猜。

### 1.2 周一早报没来，或者数字看不懂

周报**不是单独的定时任务**，它挂在你本来就有的 `rtc-plan` 上（每天 06:00 那次）。
所以第一条永远是先确认 `rtc-plan` 今天跑过没有。

| 现象 | 含义 | 修法 |
|---|---|---|
| 周一没有 `📊 上周（…）` | 那天 `rtc-plan` 没跑，或这一周已经发过 | 看宿主里的 `rtc-plan` 上次运行时间；`state/.weekly-last.json` 里的 `week` 就是"已发过的那一周" |
| 周二到周日都没有 | 正常 | 设计如此：只在周一输出，其他日子一个字都不打 |
| 「上周记录太少（N 个窗口）」 | 上周 `metrics.db` 里少于 3 条记录，算百分比会误导 | 不用管；跑满一周自然就有 |
| 数字和记忆不符 | 周报只读 `metrics.db`，它由每天 `plan` 同步 | 核对 `state/metrics.db` 的 `daily` 表；别手改库，改坏了删掉让 `plan` 重建 |

**口径**：`提醒 N 次` 数的是"该提醒你几件事"（一个窗口一天算一次），不是每个窗口里 5 分钟一响的重复次数。

---

## 2. 触发了但没投递：日志说跑了，手机没收到

**一条命令：**

```bash
hermes cron runs <rtc-due 的任务 id> --limit 5
```

**看什么：**

- `ok` + 你确实没收到 → 看渠道那边，见下
- `ran, but the result was not delivered (… iLink sendmessage session not ready: ret=-2 …, prepare failed)` → **微信侧会话过期**。RTC 没错，是适配器没拿到可用的会话。

**微信这一类的固定解法：** 用你自己的微信**主动给机器人发一句话**（随便一个字），
这会刷新 `context-tokens.json` 的会话，出站就恢复。发完再等一个 5 分钟刻度。

**为什么是这个原因：** iLink 的出站会话靠"用户先说过话"维持，纯机器人单向推送会过期。
这是渠道特性，不是提醒系统的缺陷——但产品必须把它变成 install 的一步自检，
而不是让用户自己去猜。

需要看原始证据时：

```bash
# Windows：把它换成你的日志路径
grep "delivered to" %LOCALAPPDATA%\hermes\logs\agent.log
```

### 2.1 第二渠道：失败也要有人知道

`--deliver` 只保证「宿主拿到了一段文本」，不保证「你收到了」。给两条任务都配上
`--failure-deliver`（指向邮件 / 短信 / 另一台设备），失败时才能从另一个渠道看到：

```bash
hermes cron create "0 6 * * *" --name rtc-plan --no-agent --script rtc_plan.py \
  --deliver <主渠道> --failure-deliver <第二渠道> --catch-up on --timezone +08:00
```

**为什么必须配**：投递发生在脚本退出之后，脚本无法知道结果；主渠道静默失败时，
没有第二渠道就等于「任务 completed，用户什么都没收到」。

### 2.2 投递回执：昨天那一条到底发出去没有

> 四态（`sent` / `delivered` / `undelivered` / `acked`）与不可推导关系以 [notify-gateway.md](../contracts/notify-gateway.md) §1 为单一权威定义；本节只讲投递回执的操作。

主渠道投完一条，让宿主（或包装脚本）补一行回执，之后就有账可查：

```bash
python code/rtc.py --workspace <工作区> delivery-record --window brief-morning --target weixin --result ok
python code/rtc.py --workspace <工作区> delivery-record --window brief-follow --target weixin --result fail --error "iLink session not ready ret=-2"
python code/rtc.py --workspace <工作区> delivery --date 2026-11-17
python code/rtc.py --workspace <工作区> status
```

```
2026-11-17  投递 2 条：成功 1 · 失败 1
  15:00  brief-follow → weixin  iLink session not ready ret=-2
```

回执是 `state/delivery.log`，一行一条 JSON；v1 信封记录域字段在 `attributes`（旧顶层键 `at` / `window` / `target` / `result` / `error` 为读取投影），统一信封与校验口径见 `docs/logging-contract.md`。
没写回执时 `status` 不显示这一行，`delivery` 会直接说「还没有投递回执」——**不会假装成功**。

**宿主接不了回执怎么办**：那就必须配 `--failure-deliver`（见 2.1），
并定期看一次 `hermes cron runs <rtc-due 的 id>`，别只看「任务 completed」。


出现 `delivered to weixin:... via live adapter` 就是真送出去了。

---

## 3. 状态坏了：所有命令都报错，或行为诡异

**一条命令：**

```bash
python <CODE_DIR>/rtc.py --workspace <WORKSPACE_DIR> status --json
```

**看退出码：**

| 退出码 | 含义 | 下一步 |
|---|---|---|
| `0` | 正常 | 不是这一类问题 |
| `3` | 某个文件坏了（会点名文件与行号） | 按报错里的路径去看那个文件 |
| `2` | 并发写冲突（`rev` 对不上） | 停手，别手改；等下一次 `plan` 覆盖 |
| `4` | 没有这个窗口 | 命令写错了，或那天确实没这个窗口 |

**`3` 的两条铁律：**

1. **原文不会被覆盖。** 坏文件留在原地供你看，修复靠你改它，不要删了重建。
2. **不要手改 `state/alarms.json`。** 它有 `rev` 校验，手改会让下一次写入判成冲突。

常见触发：`routines.json` 被写成 `[]`（JSON 合法但形状不对）、
用了中文引号、`dateTypes` 里放了不存在的日期类型。这三种都会被点名到行。

---

## 4. 模型乱答：问它"我今天要干嘛"，它说"你没配置"

这是**四类里最误导人的一类**——系统其实好好的，只是模型看错了文件。

**一条命令：**

```bash
hermes project list
```

**判断：**

| 现象 | 含义 | 修法 |
|---|---|---|
| `No projects yet` | 会话没有工作区，模型只能在宿主默认目录里翻，翻到 `routines.example.md` 这类模板，于是告诉你"未配置" | `hermes project create rtc "<WORKSPACE_DIR>" --use`，然后 `hermes gateway restart` |
| 有项目但 `primary` 不是你的工作区 | 绑错地方了 | `hermes project set-primary <项目> "<WORKSPACE_DIR>"` |
| 项目对、仍答错 | 模型没读 `AGENTS.md` 的行程区块 | 见下一节 |

**为什么模板会骗人：** 仓库里 `rules/routines.example.md` 是**说明书**（约 18.9 KiB，
带各种提醒类型的写法），不是运行配置。真配置只有一份：`rules/routines.json`。
模型读到前者会非常自信地宣布"你什么都没配"——这句话本身没有任何依据。

**硬化办法（安装器已做，手工部署时要补）：**

1. 把 `routines.example.md` 从宿主目录里挪走，别让它躺在模型够得着的地方；
2. 让工作区有 `AGENTS.md`，里面有一块会自动刷新的行程摘要（`brief` 写的）；
3. 项目绑定 + 重启网关，会话 cwd 才会落在真实数据旁边。

---

## 5. 别按页脚提示停掉 rtc-due

每一条提醒末尾宿主都会自动加一段英文页脚：

```
To stop or manage this job, send me a new message (e.g. "stop reminder rtc-due").
```

**照它做会把这个系统关掉。** `rtc-due` 是每 5 分钟检查一次的那半条——它停了，
所有提醒一起不响；`rtc-plan` 停了，第二天干脆没有时刻表。

- 想说「这条我看到了」→ 回「知道了 / 好了」，走 `ack`，只停今天这一次；
- 想说「以后都别提醒我」→ 用 `disable --window <id>`，只停这一类；
- 真想整个卸载 → 走 `install.py` 的反向步骤，别一条条停 cron。

页脚是宿主的行为，RTC 改不了它；能做的只是在这里写清楚，并把这条写进技能禁令。

---

## 附：一张对照表

| 你看到的 | 真正坏的层 | 先跑这条 |
|---|---|---|
| 到点没动静，日志也没有 | 触发（cron / 网关） | `hermes cron list` |
| 日志说跑了，手机没收到 | 投递（渠道会话） | `hermes cron runs <id> --limit 5` |
| 命令报错 / 状态诡异 | 状态（文件 / rev） | `rtc.py status --json` |
| 问行程它说"没配置" | 模型（找错文件） | `hermes project list` |

装完想一次性验证四层都通，跑：

```bash
python install.py --workspace "<WORKSPACE_DIR>" --smoke
```

它会在两分钟后给你一条测试提醒；收不到就按上面四步走。

---

## 6. 时刻表被"改过"或"写坏了"

两种症状，同一层原因：**有东西绕过了 `rtc.py` 直接写 `rules/routines.json`**。
实机上这就是模型干的——它不去跑命令，而是照着技能里的 JSON 模板直接改文件。
现在技能里已经没有模板了，你还可以再加一道锁（见本节末）。

### 6.1 文件被改过（内容还在，但窗口数不对）

`plan` 会当场告诉你：

```
⚠️ routines.json 被 RTC 之外的东西改过（上次程序写出 4 个窗口，现在是 1 个）；
原件已备份到 state/backups/routines.handedit-20261116-155512.json。
```

- 想知道现在到底有几个窗口：`rtc.py status`
- 想回到程序上一份：`state/backups/routines.program-last.json`
- 动手改之前先看清备份，别二次覆盖
- 手改未确认时，写时刻表的命令（`set-time` / `add-window` / `postpone` / `cancel` / `complete` / `disable` / `enable` / `remove-window`）与 `rtc_once.py` 会退出 `3` 并提示 `--force-handedit`：确认以手改内容为准就加上它（先重新盖章、把手改采纳为新基线再写）；否则先恢复上一份底稿。
- 只读预览不进闸门：`add-window --dry-run` 只打印将要插入的窗口、不落盘，手改未确认时照样能用来预览；不带 `--dry-run` 的 `add-window` 才会被闸门拦下。

### 6.2 文件被写坏（0 字节 / 缺字段 / 不是 JSON）

`plan` 和 `due` 都会失败，**但程序会自己恢复**：

```
⚠️ routines.json 被写坏了，已从程序底稿自动恢复（6 个窗口），提醒继续正常；
坏件留在 state/backups/routines.corrupt-20261116-155801.json。
```

恢复不了（连底稿都没了）才是真故障，那时会出退出码 3 和一句诊断。

### 6.3 从根上堵：把写文件的工具关掉

模型手改文件靠的是宿主的文件工具。某平台可以单独关掉这一组：

```bash
hermes tools disable --platform weixin file
hermes tools list        # 确认 file 不在启用列表里
hermes gateway restart   # 配置生效
```

关掉之后它只剩命令可用——要么跑 `rtc.py` / `rtc_once.py`（对），
要么说"做不到"（也是对的）；两种情况都比"说已创建、其实没写"强。

> 什么时候不该关：你需要它在对话里替你改任务库（`state/tasks.db`）、读 `AGENTS.md` 做摘要时。
> 那时保留 `file`，靠 6.1 / 6.2 的印章和自愈兜底。

## 7. 档案只有一份：Git 主账本 + 周度 zip 冷备

`state/schedule/<日期>.json` 是永久档案，但默认只存在**一块盘**上。那块盘坏了、系统重装了，
一年后想查"那天几点出门"就什么都查不到。所以每天 `rtc-plan` 会顺手把当前档案同步进
本地 Git 仓库；完整 zip 默认只每 7 天打一份，防止 Git 仓库本身坏掉。

**存哪儿**：安装器会把除源盘以外的固定盘写成 `rules/backup.json` 的 `targets`（例如
`<BACKUP_DRIVE>:\<BACKUP_DIR>`、`<BACKUP_DRIVE>:\<BACKUP_DIR>`），并在第一个目标盘里建本地 Git 仓库
`<GIT_REPO>/`。没有 `rules/backup.json` 时程序**不会自己扫盘**，也不会备份——`status`
会显示「尚未备份」，手动 `backup` 会提示先用 `--to` 指定目录。

```
<BACKUP_DRIVE>:\<BACKUP_DIR>\RTC-20261116.zip       # 周度冷备（默认 7 天一份）
<BACKUP_DRIVE>:\<BACKUP_DIR>\RTC-20261116.zip
<BACKUP_DRIVE>:\<BACKUP_DIR>\<GIT_REPO>\     # Git 主账本（根目录每天 commit）
  rules/routines.json
  state/alarms.json
  calendar/2026.ics
  archive/2026-11-16/                # 旧版日期快照，保留不删
```

冷备文件名默认是 `RTC-YYYYMMDD.zip`；如果想让本地包跟仓库同名，可在
`rules/backup.json` 写 `"zipPrefix": "Hermes_RTC_Backup"`，生成
`Hermes_RTC_Backup-YYYYMMDD.zip`。旧 `RTC-` 包仍能被识别和滚动清理，不会因为改名丢历史。

**里面装了什么**：`rules/routines.json`、`state/alarms.json`、`state/routine-seal.json`、
全部 `state/schedule/*.json`、`state/backups/` 下程序自己写的三类 routines 底稿与
`tasks.*.md` 底稿、**`state/metrics.db` 与它的文本导出 `state/metrics.sql`**、`state/tasks.db`（任务清单一致性快照）、
`AGENTS.md`、旧工作区根的 `tasks.md`（若还在），以及 L2 的事件与追溯数据：

- `calendar/<YYYY>.ics`：事件台账的 ICS 导出（旧层；#182 下 ICS 仅作出口，不是内部真相，有 `.ics` 才收）。
- `state/history.db`：执行历史的 SQLite **一致性快照**；WAL 里已提交但还没 checkpoint 的
  事务也会被收进去，恢复时不需要再带 `-wal` / `-shm`。
- `state/audit.jsonl`：只追加的审计流。
- `state/time-read.jsonl`：时基回读留痕流。
- `state/delivery.log`：投递回执流。
- `state/events.json`：P1/P2 事件影子账本（存在才收）。

> **默认开三层**：安装器默认写入本地多盘 `targets`、本地 Git 主账本
> `<GIT_REPO>/`（根目录每日 commit）、`zipEveryDays=7` 的冷备间隔，并执行一次
> `calendar/*.ics` 迁移；`history.db` / `metrics.db` 在首次 `plan` / `due` 时自动生成。
> 没有第二块盘时本地 zip 与 Git 会跳过；Git 的**异地远端**仍要自己往 `git.remotes`
> 里加地址，默认只做本地提交，不冒充异地备份。

> metrics 以前要手动跑 `rtc.py metrics sync`，现在 `plan` 每天顺手同步一次，
> 所以「这周漏了几次」这类统计从第一天起就有数据。`.db` 是射频库，`.sql` 是它的文本版
> ——git 里看 `.sql` 才知道今天多了哪几行。

**哪些东西不会进备份**（`BACKUP_FILES` 是显式白名单，不是「打包整个目录」）：

| 不进备份 | 为什么 |
|---|---|
| `state/gateway.heartbeat`、`gateway.lifecycle.json`、`gateway.start-attestation.json`、`dashboard_clients.heartbeat` | 这些是**宿主网关写的**，只是目录共享才落在 `state/`。RTC 自己的心跳是 `state/heartbeat.json` |
| `state/calendar-index.db` | 派生只读索引，能从 `.ics` 全量重建；收它只会把缓存当真相 |
| `state/.backup-last.json`、`state/.remote-sync-last.json` | 只是「这次跑没跑过」的记账，不是档案；恢复后显示「尚未备份」是正常的 |
| `state/backups/routines.<时间>.json` 这类手抄副本 | 只收程序自己写的三类：`routines.program-last.json`、`routines.handedit-*`、`routines.corrupt-*`。否则归档里会出现两份 routines，没人分得清哪份是真的 |
| `state/backups/_model-made/` | 模型或人手动 `cp` 的东西统一隔离在这，永不归档 |
| `state/archive/` | 一次性归档（如模型写的 issues 快照、轮转压缩后的 `audit-*.jsonl.gz`），不进每日备份 |

**多久一次、留几份**：Git 每天提交一次（同一天重复跑只补真实变化）；完整 zip 默认每
7 天一份，每个盘留最近 14 份（issue #183 ⑤）。单份大小随 `history.db` / `audit.jsonl` 增长，不再是固定几十 KB。

**想改目标盘、保留天数或 zip 间隔**，写一份 `rules/backup.json`：

```json
{"targets": ["<BACKUP_DRIVE>:\\<BACKUP_DIR>", "<BACKUP_DRIVE>:\\<BACKUP_DIR>"], "keep": 14, "zipEveryDays": 7}
```

`zipEveryDays` 设成 `0` 表示不要自动 zip，只保留手动 `backup`；设成 `1` 就退回每天一份。
Git 每天的 commit 不受这个值影响。

### 7.1 手动跑一次 / 看看到底备了没

```bash
python code/rtc.py --workspace <工作区> backup
python code/rtc.py --workspace <工作区> backup --to <BACKUP_DRIVE>:\<BACKUP_DIR> --keep 60
```

最后跑过哪天、写到哪、有没有失败，都在 `state/.backup-last.json` 里。

不用去翻文件，`status` 最后一行就是这件事的答案：

```bash
python code/rtc.py --workspace <工作区> status
```

```
  备份  11-17 00:00  本地 2 处 · git 已推送 · 最近无错误
```

没备份过显示「尚未备份」，部分失败会写「错误 1：E: 盘不可写」。
备份状态不影响 `status` 的退出码——提醒是主链路，备份是附属品。

### 7.2 丢了盘怎么恢复

平时优先从 Git 仓库恢复（见 §8.4）：根目录就是最新快照，`git log` 还能回到过去。
只有 Git 仓库本身也坏了，才翻 zip 冷备。解开后把里面的目录按原样盖回工作区即可：

```powershell
Expand-Archive -LiteralPath "<BACKUP_DRIVE>:\<BACKUP_DIR>\RTC-20261116.zip" -DestinationPath "C:\Temp\rtc-restore"
Copy-Item -Recurse -Force "C:\Temp\rtc-restore\state" "C:\Users\<你>\RTC\"
Copy-Item -Force "C:\Temp\rtc-restore\rules\routines.json" "C:\Users\<你>\RTC\rules\"
```

恢复完跑一次 `rtc.py --workspace <工作区> status` 和 `history --month <当月>`，确认窗口和
历史都对得上。

完整的恢复流程（含「这份备份是不是我的」验证、只读试跑、对账、演练记录）见
[RESTORE.md](RESTORE.md)。

> 备份是**整份快照**，不是增量。恢复时先解开看一眼 `state/schedule/` 里有哪些日期，
> 再决定整体盖回还是只挑需要的日子复制过去。

## 8. 第二种备份：把档案提交进私人 git 仓库

zip 只防「盘坏」，不防「机器没了 / 换电脑」。Git 主账本把当前档案放在仓库**根目录**，
每天 commit 只记录真实变化；远端随便写——GitHub、Gitee、GitLab、自建 Gitea、局域网裸库、
甚至 U 盘上的 `git init --bare`，用的都是同一条命令。

### 8.1 配一次

在 `rules/backup.json` 里加一段 `git`（和 `targets` 并存，两个都会跑）：

```json
{
  "targets": ["<BACKUP_DRIVE>:\\<BACKUP_DIR>", "<BACKUP_DRIVE>:\\<BACKUP_DIR>"],
  "keep": 14,
  "zipEveryDays": 7,
  "git": {
    "dir": "<BACKUP_DRIVE>:\\<BACKUP_DIR>\\<GIT_REPO>",
    "remotes": ["origin", "huggingface"],
    "branch": "main"
  }
}
```

`dir` 是本地仓库（根目录放 `rules/`、`state/`、`calendar/`、`AGENTS.md`（旧工作区根的 `tasks.md` 若还在也一并管），
每天 commit；`archive/<日期>/` 只保留旧版历史，不再新增）。
`remotes` 可以写多个，一次推多处；写远端名字（如 `origin`）就用仓库里已配好的 URL，
也可以直接写 URL。

里面除了 `rules/`、`state/schedule/`，还包括 `state/metrics.db` 和它的文本导出
`state/metrics.sql`——**你要的「SQL 与 DB 日志」就在这两份里**：`.db` 可以直接
`sqlite3` 打开，`.sql` 在 git 里能看出每天多了哪几行。

### 8.2 各种仓库怎么写地址

| 仓库 | remotes 里写什么 | 认证 |
|---|---|---|
| GitHub 私有库 | `https://github.com/<你>/rtc-archive.git` | Fine-grained token，或 SSH |
| Gitee | `https://gitee.com/<你>/rtc-archive.git` | 私人令牌，或 SSH |
| GitLab | `https://gitlab.com/<你>/rtc-archive.git` | Project access token，或 SSH |
| 自建 Gitea | `https://你的域名/<你>/rtc-archive.git` | 同上 |
| SSH（任意平台） | `git@github.com:<你>/rtc-archive.git` | 已配好的 ssh key |
| 局域网/本机裸库 | `D:\\RTC-archive.git` 或 `\\\\nas\\rtc\\archive.git` | 无 |

> https 走的是系统 git 的凭据：先把 token 存进 Git Credential Manager，或在 URL 里带
> `https://<user>:<token>@host/...`（后者会留在配置文件里，别提交到任何仓库）。

### 8.3 跑一次 / 看结果

```bash
python code/rtc.py --workspace <工作区> gitarchive
python code/rtc.py --workspace <工作区> gitarchive --remote "git@gitee.com:<你>/rtc-archive.git"
```

成功会说「已提交并推送」；内容没变化会说「内容没变化，跳过」；推不上去会返回**退出码 3**
并说明原因——**不会假装成功**。

每天 `rtc-plan` 会自己跑一次 Git 提交（和 zip 挂在同一处）；zip 只在 `zipEveryDays`
到期时打，平时完全静默。同一天重复跑只补真实变化，不会重复 commit。

### 8.4 从仓库里恢复

```bash
git clone <仓库地址> C:\Temp\rtc-restore
cd C:\Temp\rtc-restore
git log --oneline
```

根目录的 `rules/`、`state/`、`calendar/` 就是当前完整快照；要回到某一天，就
`git checkout <commit>`，再把这几项盖回工作区。旧仓库里的 `archive/2026-11-16/`
仍可当历史快照使用，但新提交不再写这种日期目录。

> 隐私提醒：这个仓库里会有你的作息、提醒文案、确认原文（`alarms.json` 的 `ackText`）。
> **务必用私有库**；公开库等于把这些发到互联网上。

### 8.5 远端同步排错（GitHub / GitLab / HuggingFace）

这是 gitarchive 之外的第三层（详见 [remote-sync.md](remote-sync.md)）。配置和排错都跟它不同：
gitarchive 把 URL 原样交给 git、走系统凭据；远端同步只认 `remotes` 段 + 环境变量 token。

| 症状 | 原因 | 怎么办 |
|---|---|---|
| `remote-sync: 远端配置告警：远端 #1 配置里写了 token 字段，已忽略` | 把明文 token 写进了 `backup.json` | 删掉那个字段，改设环境变量（`GITHUB_TOKEN` / `GITLAB_TOKEN` / `HF_TOKEN`）；值不会回显，但请立即撤销这枚已泄露的 token |
| `环境变量 GITHUB_TOKEN 未设置或为空，已跳过` | shell 里没注入 token | 按 [remote-sync.md](remote-sync.md) 的表设好变量，重跑；`--dry-run` 会显示「token_env=…=未设置」 |
| `remote: denied` / `403` | token 权限不够或选错仓库 | GitHub 要 `Contents: Read and write`；GitLab 要 `write_repository`；HF 要 `write`。确认只授权了那个私有库 |
| `认证失败` 但 token 明明对了 | 用户名不对或自建 host 解析错 | 三家默认用户名分别是 `x-access-token` / `oauth2` / `user`；自建 GitLab 把 `repo` 写成完整 `https://域名/group/repo.git` |
| 提示 `non-fast-forward` / `rejected` | 远端被别的机器推过，和本地镜像分叉 | 代码**不强推**。到镜像目录手动 `git pull --rebase` 后再跑一次；或确认远端内容无误后只保留一份 |
| 某家失败，别家却成功了 | 设计如此：每家独立记账，互不阻断 | `state/.remote-sync-last.json` 里失败那家是 `failed`，别家是 `ok`；修好那家单独 `--provider` 重跑 |
| 日志里看到 `***` | 脱敏生效，这是正常的 | 本模块不会把原始 token 写进状态文件，也不会回显；但无法排除继承的 credential helper / git tracing 等机制留存，token 作为子进程参数短暂可见（隔离策略见 [remote-sync.md](remote-sync.md)） |
| 内容没变却还在 push | 上次 push 失败，本地镜像有未发送的 commit；这是刻意的独立重试，不再被「工作区干净」掩盖 | 让它推完，成功后下次才会 `skipped`；不要为此清空状态文件；若一直失败按上面的 `denied` / `non-fast-forward` 两行排查 |
| 每天自动没跑 | 三家都 `enabled: false`，或 `remotes` 段写错位置 | `--dry-run` 会列出「没有启用的远端」；确认 `remotes` 是数组，与 `targets` / `git` 同级 |

查看上次结果：

```bash
python code/rtc.py --workspace <工作区> remote-sync --status
```

先看再推（永远不 push）：

```bash
python code/rtc.py --workspace <工作区> remote-sync --dry-run
```

> 本地 zip 或 gitarchive 失败时，远端同步仍会照跑；反过来远端全挂，本地备份也照常完成。
> 备份那一行提示里，`远端:` 开头的就是这一层的错误。

---

## 9. 出差 / 生病 / 开会：整段静音

逐条 `disable` 再逐条 `enable` 是最容易忘的方式。要停一片日子，用 `pause`：

```bash
python code/rtc.py --workspace <工作区> pause --days 3
python code/rtc.py --workspace <工作区> pause --until 2026-11-20 --reason 出差
python code/rtc.py --workspace <工作区> resume
python code/rtc.py --workspace <工作区> status
```

| 行为 | 说明 |
|---|---|
| 停在哪 | `state/paused.json`（**不写 `routines.json`**，所以印章和审计不会把暂停当成手改时刻表） |
| 暂停期间 | 当天窗口直接收掉，`due` 什么都不发；`plan` 每天照跑、照写快照 |
| 到期 | `until` 那天自动恢复，不需要手动 `resume` |
| 恢复时 | 补一句「11-17 ~ 11-19 暂停了 3 天，跳过 7 次提醒」，数字从每日快照里数 |
| 标记坏了 | 当作没暂停，stderr 提示一句，照常响——宁可多响，不因坏文件集体静默 |
| 想先看一眼 | `simulate --date 2026-11-18` 会显示 0 次，并在「跳过」里写「这段时间已暂停」 |

**注意**：`pause` 只影响提醒，不影响任务库 `state/tasks.db` 和档案备份。

---

## 10. 任务清单（state/rtc.db / state/export/tasks.md）出问题了

任务真相在 `state/rtc.db` 的 `tasks` 表（`state/tasks.db` 是兼容镜像）；导出视图在**只读缓存** `state/export/tasks.md`（#384：不再放工作区根），每次写库后由代码重新生成并置只读。

**导出视图看着乱 / 被手改坏**：不用回退 md，直接从库重新导出：

```bash
python code/rtc.py --workspace <工作区> tasks export
```

手工改的 md 不会回写库，下次导出就被覆盖——增删改一律走 `rtc tasks` 命令。

**旧工作区根的 `tasks.md` 怎么办（#384 升级）**：升级后导出视图改在 `state/export/tasks.md`，工作区根的旧 `tasks.md` 已不再使用。跑一次 `rtc tasks migrate` 会把旧文件里库里没有的条目导入库，并把旧文件归档到 `state/legacy/tasks.md`（重名加时间戳）；确认不需要旧内容也可以直接手动删除旧文件。旧文件还在时每次导出会在 stderr 提示去处（导出本身不搬动它）。

**tasks.db 损坏 / 丢了**：库在每日 zip 与 git 归档里以 SQLite WAL 一致性快照收录（不只收主文件）。从最近一份备份恢复 `state/tasks.db` 即可；旧 `tasks.md` 底稿（`state/backups/tasks.*.md`）是切换到 DB 真相前的历史留痕，`touch-tasks` 兼容入口仍可留底稿，但不再是防丢主防线。

底稿份数按 `rules/backup.json` 的 `keep` 滚动（默认 14），最旧的先删；
它们同时进每日 zip 和 git 归档，所以「上周某天」的版本也能找回来。




## 11. 故障记录之后：经人工批准再上报

记录错误后，请按[故障记录与上报](incident-reporting.zh-CN.md)区分实测与推断、搜索已有 issue、准备脱敏草稿并取得人工批准。该指南含完整示例和命令；不会自动发布，也不授权自行修复。外部故障发现仍由 #25 跟踪。

---

## 12. 外部看门狗：网关整体停摆时谁发现

前面 1–3 节的自检都跑在同一个网关、同一套 cron 之下：网关整体停摆时，`due` 不跑、`plan` 也不跑，没有任何进程会发现，也不会有消息发出（issue #25）。心跳里 `attemptAt` 只证明「被调过」，`lastOkAt` 才证明「判定完整走完」——外部看门狗只认 `lastOkAt`，不拿「一直在尝试」冒充健康。

仓库提供一个**只读**检查脚本 `tools/check-heartbeat.ps1`，本身不调度、不修复、不写状态：

```powershell
pwsh -NoLogo -NoProfile -File tools/check-heartbeat.ps1 -Workspace {{WORKSPACE_DIR}}
# 自定义过期阈值（默认 24 小时）
pwsh -NoLogo -NoProfile -File tools/check-heartbeat.ps1 -Workspace {{WORKSPACE_DIR}} -MaxAgeHours 12
# 自定义未来时钟容差（默认 15 分钟）
pwsh -NoLogo -NoProfile -File tools/check-heartbeat.ps1 -Workspace {{WORKSPACE_DIR}} -MaxFutureMinutes 5
```

手动核对时也可以直接读心跳文件：

```powershell
Get-Content {{WORKSPACE_DIR}}\state\heartbeat.json -Raw
```

`lastOkAt`（兼容旧字段 `at`）才是判定证据；`attemptAt` 只说明 due 被唤起过，看门狗不拿它当健康证据。

`-MaxAgeHours` 必须是有限非负数；传 `NaN` / `Infinity` / 负数会被直接拒绝并退 1，不会被当成“永远健康”。
`lastOkAt` 比当前时间还未来时，脚本不会把它算成“年龄为负所以健康”：超出来 `-MaxFutureMinutes` 容差就报异常，先核对宿主机时钟。

**退出码**（只有两个，载体按退出码决定是否告警）：

| 退出码 | 含义 |
|---|---|
| `0` | 健康：`lastOkAt` 在阈值之内且不在明显未来，stdout 一行状态与距今时长 |
| `1` | 异常：心跳文件缺失 / 不是合法 JSON / 没有成功记录 / 时间戳不可解析 / 超过阈值 / 未来时间超容差 / 阈值参数非有限；stderr 一行诊断，含最后成功时间、距今多久与建议动作 |

**为什么不在 RTC 内部起 cron**：看门狗必须与被看守对象错开宿主、错开调度器、错开投递渠道（三条至少错开两条），否则网关一停，看门狗跟着一起停，等于没看。脚本只负责给口径，载体由使用者自己部署，可选：

- 另一台电脑 / NAS 上的系统计划任务，定时跑上面的命令，退出码非 0 就发邮件 / 短信；
- 手机系统闹钟或提醒事项，固定时刻人工看一眼脚本输出；
- 邮箱定时规则或定时邮件，到点唤起一次人工核对；
- 第三方 uptime 监控（能读本机文件或调本地命令的方案）。

**落地步骤（照做即可）**：

1. 在与 RTC 不同的设备上建一条定时任务，周期不超过 24 小时（建议每天早晚各一次）；
2. 任务动作就是上面的 `check-heartbeat.ps1` 命令；退出码 `1` 时按载体渠道发一条告警，附上 stderr 诊断；
3. 连续两次检查都正常后，再撤掉人工每日目视；
4. 部署时把 `{{WORKSPACE_DIR}}` 换成真实工作区路径；仓库文档与脚本里一律保留占位符，不写个人目录。

**看门狗自身的故障模式（它挂了谁提醒）**：看门狗也可能挂——计划任务被删、另一台机断电、提醒 App 没开、邮箱规则被停用。RTC 这一侧**看不见**看门狗的死活，也不能让 RTC 反过来盯看门狗（那又回到共用宿主的老问题）。所以：

- 告警渠道要留**第二载体**：第一条载体失效时，第二条还能响；两条载体之间也要尽量错开设备与渠道；
- 定期（如每月）人工抽查一次任务本身是否还在跑。脚本只读不写，挂了不会污染 RTC 的 `state/`；排查时先看载体本身，再看心跳文件。

**边界**：本脚本不覆盖「跑了但投递失败」（见 2.1）；不读 `attemptAt`；不做自动修复，发现异常只报不补。
