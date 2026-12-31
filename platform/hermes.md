# hermes.md — 以 Hermes Agent 为例

> 适配示例，不是安装说明。字段名与命令随版本变化，以你所装版本的 `hermes <cmd> --help` 为准。
> 本文所有值都是占位符或通用描述。

## 为什么 Hermes 比「command payload + 静默哨兵」更省事

`hermes cron create --no-agent --script x.py` 是原生能力：

| 需要的能力 | OpenClaw 的做法 | Hermes 的做法 |
|---|---|---|
| 定时执行但**不调模型** | `command` / `--command-argv` payload | `--no-agent` |
| 静默（不投递） | 输出 `NO_REPLY` 哨兵，靠平台吞掉 | **空 stdout 即静默**，无需哨兵 |
| 投递 | 平台侧配置 | `--deliver <target>` |
| 脚本位置 | 任意 | 必须在 `~/.hermes/scripts/` 下 |
| 停机补跑 | 依赖平台语义 | `--catch-up on/off` 显式声明 |

「空输出即静默」这一条消掉了整个 `NO_REPLY` 风险面：不存在「哨兵写进了该响的分支、任务照跑但用户什么都没收到」这种失败。

## 宿主落地清单（issue #183，2026-12-07 决定）

七项已定，逐条写明「仓库里是什么样」与「宿主侧还要做什么」：

| # | 决定 | 落地形态 |
|---|---|---|
| ① | 每轮注入 RTC 实时状态 | `pre_llm_call` 钩子 → 包装脚本跑 `rtc.py status --context`，stdout 必须是 `{"context": "..."}`；块内含时间、今日概况、欠账、下一档、最近投递、恢复状态与权威口径；内容落在**本轮 user 消息末尾**，每轮一次 |
| ② | 不新增 cron | 保持 `rtc-plan` / `rtc-due` / `rtc-report` 三条；晚报（#137）与催办模板暂不启用（先解 #180 文案冲突） |
| ③ | 不装开机唤醒 | #159 的 boot hook 代码保留但**不启用**；宿主已随登录自启，#104 不按完成关闭 |
| ④ | `RTC_NOW` 生产清空 | 宿主侧 cron 环境与启动脚本各清一处；`rtc.py status` 检测到它就多打一行「调试开关，生产不得开启」（不改判定、不改退出码，本地回放照旧可用） |
| ⑤ | 备份保留 14 份 | 安装器默认写 `"keep": 14`；已有用户配置不覆盖（除非 `--force`）；prune 按文件名里的日期排序，当日与最近一份不会误删 |
| ⑥ | 安装留痕 | 装完写 `<工作区>/state/installed.json`（`version` / `tzdata` / `installedAt` / `harness`），回滚按它比对，不靠记忆 |
| ⑦ | 钩子授权前提 | 必须 `hooks_auto_accept: true` 或写 `shell-hooks-allowlist.json`，否则钩子被**静默跳过**——看起来配好了、实际一次都没注入 |

两条必须写清的边界：

- **落点是 user 消息末尾，不是 system 消息**。`AGENTS.md` 的契约写的是「system 消息插在历史之后、
  最后一条 user 之前」；shell hook 做不到。真要插成 system 消息，得用宿主插件的
  `select_context()`（`agent/context_engine.py`），属宿主插件开发，**超出 #183 范围**。
- **钩子输出必须是 JSON**：`rtc.py status --context` 的多行纯文本会被静默丢弃。包装脚本要
  `json.dumps({"context": out}, ensure_ascii=False)`；失败或空输出就什么都不打印。
  绝不用 `action: block` 或非零退出码当报警——那会把整轮对话毙掉。

**时基留痕（issue #208）**：模型每轮判断时间前先跑 `rtc.py now`（播报场景带 `--caller early-report / follow-up / evening-report / ad-hoc`），每次回读往 `state/time-read.jsonl` 追加一条；没回读而沿用上下文时间记 `source=context_inferred` 违规，用 `rtc.py time-read --source context_inferred --value <ISO 时间> --self-check` 登记。`rtc.py status` 输出当日违规次数；只有晚报播报末尾出时基自检行，早报与跟进只写日志不出行。

实测报告见 PR #192（分支 `docs/issue-183-host-probe` 的 `docs/host-hermes-hooks.md`）：
`on_session_prompt` 是观察者钩子（返回值丢弃），不可用于注入；`pre_llm_call` 每轮一次、0.5s 量级，可用。

### 宿主钩子配置（2026-12-20 已落地）

包装脚本模板见本目录 `hermes-pre-llm-call.py`：把 `{{CODE_DIR}}`（`scripts/`）与 `{{WORKSPACE_DIR}}`
替换成宿主绝对路径后放到宿主可读位置（例如 `%LOCALAPPDATA%\hermes\hooks\rtc_pre_llm_call.py`），
也可用 `RTC_HOOK_SCRIPTS_DIR` / `RTC_HOOK_WORKSPACE` 覆盖。脚本在 Windows 上显式传
`--workspace` 并设置子进程 cwd，避免「cwd 不是工作区」陷阱；成功输出
`{"context": "..."}`，失败或空输出静默退出 0，绝不输出 `action: block`。

`status --context` 本身只读、fail-open：账本 / 作息损坏或缺失时仍输出时间与告警，不写任何文件。
脚本另做一条 Hermes 专属投递旁路（fail-open 只读）：读 `$HERMES_HOME/cron/jobs.json`（默认
`%LOCALAPPDATA%/hermes`，`HERMES_HOME` 可覆盖）里 `name=rtc-due` 任务的 `last_delivery_error` /
`last_error`，非空就在 context 末尾追加紧凑失败摘要；并用只读 `immutable` 连接查
`$HERMES_HOME/cron/executions.db` 里该任务最近一条非 `suppressed` 执行，追加最近投递成功/失败与时刻。
读不到、坏 JSON/SQLite、任务缺失一律静默忽略，不改变 wire shape。`delivery.log` 可能停在旧回执，不能把旧 `ok` 当成今天投递成功。

`%LOCALAPPDATA%\hermes\config.yaml`（或 `$HERMES_HOME/config.yaml`）示例：

```yaml
hooks:
  pre_llm_call:
    - command: "<python> <absolute path to rtc_pre_llm_call.py>"
      timeout: 30
hooks_auto_accept: true
```

- 先在隔离 `HERMES_HOME` 下跑 `hermes hooks test pre_llm_call`，再配置真实宿主。
- 真实宿主若 `hermes hooks doctor` 仍报 `not allowlisted`：doctor 只检查
  `shell-hooks-allowlist.json`；网关运行时按源码读取 `hooks_auto_accept: true` 放行。
  未做真实网关会话端到端验证前，保留该观察项，不绕过桌面应用重建产物。
- 钩子与 cron 的增删仍应显式执行并记录；本文件只提供仓库侧模板与配置口径。

## 三条触发器

前两条是**确定性链路**（`--no-agent`，不调模型）；第三条是**早报的模型生成**。

```
hermes cron create "0 6 * * *"  --name rtc-plan --no-agent --script rtc_plan.py \
      --deliver <target> --failure-deliver <target> --catch-up on  --timezone <TZ>

hermes cron create "*/5 * * * *" --name rtc-due  --no-agent --script rtc_wake.py \
      --deliver <target> --failure-deliver <target> --catch-up off --timezone <TZ>

hermes cron create "0 9 * * *"  --name rtc-report --script rtc_report.py \
      --skill alarm-clock --deliver <target> --failure-deliver <target> \
      --catch-up off --timezone <TZ>
```

- `rtc-plan` 正常时**不输出**，所以接真实渠道也不会每天响一次；只有自检发现异常才推一条（见下节）
- `rtc-due` 的 `--catch-up off` 是刻意的：机器关机数小时后开机，不需要补一串过期提醒
- `rtc-report` **不带 `--no-agent`**：脚本 stdout 注入模型 prompt，模型据此写「汇报」并直接投递。这是 issue #60 的方案 B，**突破了「任务条数恒定两条」的旧约束**（用户已批准）

### 早报为什么是三条而不是两条

「9:00 现场叫模型」和「模型失败也不能不响」这两个要求互相冲突——模型不在线时，`rtc-report` 会失败，什么都不会发。解法是把兜底放在**已经存在的 due 机制**里，而不是再加第四条 cron：

| 时间 | 谁 | 做什么 |
|---|---|---|
| 09:00 | `rtc-report`（agent 模式） | 读 `rtc_report.py` 吐的素材，写 `state/reports/<日期>.md` 并投递；投完后调 `delivery-record --window report --result ok` 留回执 |
| 09:10 | `brief-morning-fallback` 窗口（`format: report-fallback`） | 当天有 **`result=ok` 的投递回执** → 没响过记 `skipped`（原因 `covered_by_receipt`）；已经响过则记 `delivered`（迟到回执只能止损，不能抹掉已发文本）；静默。**没有回执** → 有文件补发文件内容，没文件发静态汇报 |

时刻表里**只配一个**兜底窗口：

> 截止点以**第一次实际兜底判定**为准：09:10 是窗口起点，不是墙钟硬截止。09:10:30 写好的汇报会被 09:11 的第一次 tick 使用；之后再写的，当天不再采用。

```jsonc
{ "id": "brief-morning-fallback", "format": "report-fallback", "start": "09:10", "end": "09:14", ... }
```

**不要**同时再配一个 `format: report` 的 9:00 窗口——`plan` 会直接拒绝，因为两个窗口各发一次会让同一份汇报出现两遍（外部审计 2026-11 实测到过）。两种模式二选一：

| 模式 | 时刻表窗口 | 谁出稿 |
|---|---|---|
| 单窗口（不跑 agent cron） | `format: report` | `due` 直接读文件或拼静态版，一次搞定 |
| 双窗口（跑 `rtc-report`） | `format: report-fallback` | 09:00 模型写 + 投递、09:10 只在没回执时补一枪 |

**压住兜底的唯一证据是投递回执，不是文件存在。** 文件只能证明模型写完了，不能证明用户收到了；写完了但发送失败时若静默，用户会整天没有汇报。

兜底窗口是技术性守卫，**不计入**「今日闹钟 N 个窗口」的统计（`_window_tally` 会跳过它）。
- 任务条数**装完就固定**（默认两条；启用早报模型生成后三条），任何流程只 `edit`，不重新 `create`

## 入口脚本

`--script` 只接受 `~/.hermes/scripts/` 下的相对文件名，且**不传参数**，cwd 也在那里。所以用一个三行的包装器，把工作区写死在脚本里：

```python
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import rtc
raise SystemExit(rtc.main(["--workspace", r"C:\path\to\workspace", "due"]))
```

工作区不要靠 cwd 推断——Hermes 从 `scripts/` 目录执行，靠 cwd 会找不到 `rules/routines.json`，表现为任务 `failed` 而输出是一行错误路径。

## 自检与心跳

`rtc.py due` 每次进入都会写 `state/heartbeat.json`，但**两个字段的时机不同**：

| 字段 | 何时写 | 含义 |
|---|---|---|
| `attemptAt` | 一进入 `due` 就写 | 进程被调用过（失败也留痕） |
| `lastOkAt` | 判定完整走完才写（含正确判为静默、写入冲突静默） | 最近一次成功判定 |
| `at` | 与 `lastOkAt` 同步 | 旧字段，兼容旧版 `rtc.py` 和外部脚本 |

这样区分了「调过但没判完」与「判完了」。状态文件损坏时 `due` 一进入就写 `attemptAt`、随后失败退出，`lastOkAt` **不会**被推进——心跳不再假装新鲜。旧格式（只有 `at`）会被当作一次成功判定读取，向前兼容。

外部看门狗（与 RTC 不同宿主、不同调度器、不同投递渠道的每日检查）应读 `lastOkAt`：超过 24 小时即告警。只核对 `attemptAt` 或 `at` 会把「反复被调用却一直失败」误判为健康。

`rtc.py due` 每次判定后读心跳，只在发现异常时向 **stdout** 输出：

| 信号 | 含义 |
|---|---|
| `lastOkAt` 超过 60 分钟，且 `attemptAt` 也已陈旧 | 调度器很久没被调过，最近一次成功判定太久之前，这段时间的窗口可能没响 |
| `lastOkAt` 陈旧但 `attemptAt` 新鲜 | 反复被调用却一直没跑完判定：每次可能都在读状态阶段失败退出，查 `state/` 损坏与错误日志 |
| 昨天某窗口 `missed` 且 `fires == 0` | 该窗口整段没有一次触发，调度器当时不在 |
| 没有成功判定心跳（非首次运行，且 `attemptAt` 也已陈旧） | `rtc-due` 可能因状态损坏反复失败，从未完整跑完一次判定 |

没有异常时一个字符都不打印，因此 `rtc-plan` 可以设成 `--deliver <真实渠道>`：平时静默，出问题才发一条。这正是「空输出即静默」的正确用法——用异常文本当告警，不需要额外的告警通道。

`rtc.py status` 会分别打印「上次成功判定」与「其后是否又调过」两个时间，用于人工排查「调了但没判完」。

## 停摆恢复（issue #94）

宿主长时间不被调用时，`attemptAt` 停止刷新。重启后第一个 `due` 同时看到 `attemptAt` 陈旧超过两个 tick（10 分钟）**且**账本滞后于今天（旧 `planDate` 还没补建），才判定为「刚从停摆恢复」，确定性地做三件事：

1. 把旧 `planDate` 与今天之间错过的窗口归档为 `missed`（原因 `host_outage`），写进 `state/alarms.json` 的 history 与 `state/history.db` 的 `daily` 表；暂停期与显式禁用日不算漏响。
2. 补建当天计划（沿用既有 `plan` 路径）。
3. stdout 输出**一条**恢复提示：停摆时长、上次运行时刻、错过几个窗口。

同一停摆以停摆前最后一次 `attemptAt` 为身份，事件表 `events` 记一条 `kind=recovery`；重复核对不会二次归档、不会重复投递。心跳新鲜，或心跳虽陈旧但账本已是今天（同日稀疏 tick、有意静默），都不会进入这条路径。

宿主重启钩子可以显式触发一次核对（不必等下一个 5 分钟 tick）：

```bash
python rtc.py --workspace <dir> due --bootstrap
```

`--bootstrap` 只是不等下一个 cron tick、现在就跑核对；心跳新鲜，或账本已是今天，都说明宿主一直在跑，不会伪造停摆。

## 零系统设置唤醒（扩展现有 rtc-due，不装 #159）

宿主不注册 `schtasks`、不加启动项/注册表、不新增常驻进程或 Hermes cron、不安装
#159 登录任务；`rtc-due`（job `45b761d48ba6`，`*/5 * * * *`，`no_agent`，脚本
`rtc_wake.py`，原 rtc_due.py 的 due 入口已并入）仍是唯一入口。本次只扩展 RTC 自己的脚本：

- `rtc_wake.py`（due 入口）在 due 前后只读数 `history.db` 的 `recovery` 事件；只有本次**新产生**
  recovery 事件才调用 `rtc_due_wake.maybe_wake()`。健康 tick（心跳新鲜、账本当天）
  不产生 recovery 事件 → 0 次模型调用、连 `rtc_wake.py` 都不跑。
- `maybe_wake()` 先拿 `state/.due-wake.lock`（持久 sidecar + 操作系统字节锁，不按 mtime 判陈旧、不删除锁文件；其他进程持锁时记 `skipped_locked` 跳过本次唤醒，进程退出由内核释放锁），再隐藏执行只读
  `rtc_wake.py`；输出为空立即退出（空素材绝不启模型）。
- 素材非空才调 Hermes 自带非交互入口：
  `hermes chat --query-file <temp> --oneshot -Q --source tool --in <ws> --max-turns 8 --run-budget 115`
  （Windows `CREATE_NO_WINDOW`，POSIX `start_new_session`；超时 120s，stdin 关闭、
  stderr 丢弃）。prompt 只写临时 query 文件，调用后删除，不进 argv、不进日志。
- 回复成功时追加到 due stdout 一起投递；超时/非 0/找不到 Hermes 一律 fail-open：
  due 原有恢复提示与退出码不变。
- 费用护栏：同一身份（`.wake-material.json` identity = 停摆前最后一次 `attemptAt`）
  无论成功失败只记一条 `model_call`，重复 tick/重复登录/删 marker 均跳过；只有新
  停摆才可再次调用；默认每日硬上限 3 次（`RTC_WAKE_DAILY_CAP`，0 关闭）；
  `state/wake-calls.jsonl` 只记元数据（`at/event/result/rc/elapsed_ms/identity/...`），
  不写 prompt/素材/回复/原始异常；`rtc_wake` bootstrap 接力只认最近 1 小时的
  recovery 事件，旧事件不再唤醒。
- 宿主入口已实测（Hermes v1.0.8）：隐藏子进程调用 `chat --query-file ... --oneshot -Q
  --source tool --in ... --max-turns 1 --run-budget 45`，rc=0、19.71s、stdout=`OK`；
  单测用 `RTC_WAKE_HERMES_BIN` 指向 fake Hermes，`RTC_TEST=1` 且未显式指定时
  `_hermes_prefix()` 为空，避免误调真实模型。

### 时钟不可用 ≠ 宿主停摆（2026-12-20 20:10:45 真实事故）

真实证据：`rtc-due` 在 2026-12-20 20:10:45 失败，输出
`2026-12-20_20-10-45.md` 内容为 `Script exited with code 3 / stderr: 拒绝使用本机时间：
外部 NTP 不可用`；20:05/20:15 与 23:20–23:55 均 completed/silent；incident last seen
20:10:45 已 resolved。此前 2026-12-19 00:00:33 同类失败后，00:05:34 下一 tick 因旧
heartbeat 超 10 分钟 + 旧 planDate 被误判 `host_outage` 并输出「刚恢复」。

现在：due 因 `ClockUnavailable` 退 3 时在 `state/clock-failures.json` 递增 `count` 并
记旧 `heartbeat.attemptAt`（不写墙钟时间戳、不动账本/心跳）；下一成功 tick 识别为
时钟故障：正常补建当天计划，但不输出「刚恢复」、不记 recovery 事件、不触发
`rtc_wake` / 模型唤醒；`rtc_wake` / `rtc_due_wake` 另有 pending 门禁。证据与策略
配置评估见 `docs/ntp-clock.md` 第 13 节；测试见 `code/tests/test_clock_fault_recovery.py`
与 `code/tests/test_due_wake.py`。

**入口静默（不改 `failure_deliver`）**：真实 `jobs.json` 里 `rtc-due` 的 `deliver`
和 `failure_deliver` 都是 `weixin`，直接退 3 会把「拒绝使用本机时间：外部 NTP 不可用」
当失败通知推到微信。`rtc_wake.py`（due 入口）现在捕获输出，只在 `rc==3` 且 stderr 精确含
`拒绝使用本机时间：外部 NTP 不可用` 时本地写 stderr 并以 **0 退出且 stdout 为空**——
Hermes 按 silent/ok 记录，不触发 `failure_deliver`；`clock-failures.json` 证据保留，
下一成功 tick 仍按时钟故障处理、不误报停摆、不误唤醒。其他真实脚本错误（例如账本
损坏的 `校验失败`）仍非 0 并照常通知。**不把 `failure_deliver` 改成 `local`/关掉**：
那会把所有真实失败一起静默；`rtc-due` 任务配置与其他 cron 均不动。

## 已验证的事实（2026-11，Hermes v0.23.0 / Windows）

- `--no-agent` 任务在没有任何模型凭据的情况下也能跑；stdout 原样成为投递内容，空 stdout 不投递
- `hermes cron run <id>` 可手动触发一次；`hermes cron runs <id>` 有持久记录（`completed` / `failed`）
- 网关未运行时 cron 不会触发；`hermes cron status` 会明确告警「没有 scheduler 服务这个 profile」
- 脚本用随包 Python 执行（3.14），标准库足够，**不需要 Node**
- 包装器里必须 `sys.stdout.reconfigure(encoding="utf-8")`（已在 `rtc.py` 内处理），否则中文在 Windows 控制台编码下可能抛错

## 投递目标的一个坑（微信 / iLink）

若 `--deliver` 指向个人微信（iLink bot），**主动推送要求先有入站会话**。刚配对的 bot 没有 `context_token`，发送会返回：

```
iLink sendmessage session not ready: ret=-2 errmsg=prepare failed
```

表现是「任务 `completed`，但用户什么都没收到」。对策见 `../docs/audit/2026-11-09-response.md` 第 7 条：给主链路加兜底通道，或把投递失败做成可见信号。

## 验收顺序

1. 两条任务都先 `--deliver local`，跑两天，只看文件证据
2. 核对：唤醒次数、实际输出次数、`alarms.json` 的 `fireCount` 三者一致
3. 再切真实渠道，**人为确认至少一条真到达**
4. 最后才打开第二个窗口
