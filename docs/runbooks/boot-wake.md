# 重启唤醒钩子（issue #104）

## 背景

#103 落地了确定性停摆恢复：`due --bootstrap` 识别停摆、归档错过的窗口、补建当天计划。
但重启后到下一个 5 分钟 tick、到 09:00 早报之间，没有任何东西以 agent 模式拉起模型——
需要用户先开口。本文件讲这一段接线。

## 链路顺序

开机/登录钩子固定两步，顺序不许调换：

1. `python <scripts>/rtc.py --workspace <ws> due --bootstrap` —— 确定性修账本，no-agent，不调模型；
2. `python <scripts>/rtc_wake.py --workspace <ws>` —— 出恢复素材，stdout 注入模型 prompt；宿主再以 agent 模式拉起模型。

健康运行（心跳新鲜、账本当天）wake 输出为空，宿主按「空输出即静默」处理，不叫醒模型。

## 生成物怎么来

`install.py --boot-hook`（默认关，不改既有安装行为）在 `<workspace>/hooks/` 生成：

| 文件 | 内容 |
|---|---|
| `rtc-boot-wake.ps1` | Windows 启动脚本：先 bootstrap 后 wake |
| `rtc-boot-wake.schtasks.txt` | 可照抄的 `schtasks /Create ... /SC ONLOGON` 命令文本 |
| `rtc-boot-wake.service` | Linux systemd oneshot unit 文本（未在 CI 实机注册） |

模板在 `platform/boot-wake.*.tmpl`；仓库模板里只有 `{{CODE_DIR}}` / `{{WORKSPACE_DIR}}`
占位符，安装时填死，生成物里不留本机路径。

## wake 素材口径

`rtc_wake.py` 只读、不调模型、不发消息，素材三段：

- **errors.md 待复盘条目**：带时间戳的故障记录（仓库内尚无「已处理」标记，闭环由宿主模型复盘后走既有命令）；
- **账本对账**：今天积压的 missed 窗口、时刻表有但账本缺失的窗口；
- **未完成主动汇报**：任务库 `state/tasks.db` 的 Today 段未完成项、当天汇报文件是否已写。

幂等：同一停摆只出一次素材。身份 = 停摆前最后一次 `attemptAt`（沿用 #103 口径），
记在 `state/.wake-material.json`；重复执行、重复重启都不重复喂。

## 零系统设置唤醒：扩展现有 rtc-due（不装 #159 / 不改系统设置）

宿主当前**不安装**本文上面那种开机/登录钩子（#159 已取消）：不注册 `schtasks`、
不加启动项/注册表、不新增常驻进程或 Hermes cron、不改用户其他应用配置。唤醒
完全搭在已有的每 5 分钟 `rtc-due`（Hermes cron `no_agent` 任务，运行
`code/rtc_wake.py`，原 rtc_due.py 的 due 入口已并入）上：

1. `rtc_wake.py`（due 入口）在调用 `rtc.py due` 前后只读统计 `history.db` 的 `recovery` 事件数；
2. 只有本次 due **新产生** `recovery` 事件（真正停摆恢复 tick）才进 `rtc_due_wake.maybe_wake()`；
3. 先拿 `state/.due-wake.lock`（持久 sidecar + 操作系统字节锁，不按 mtime 判陈旧、不删除锁文件；其他进程持锁时记 `skipped_locked` 跳过本次唤醒，进程退出由内核释放锁），再隐藏执行只读 `rtc_wake.py`；
   素材为空（健康工作区 / 同一停摆已处理 / 时钟故障）立刻退出，**绝不启模型**；
4. 素材非空才用 Hermes 自带非交互入口：
   `hermes chat --query-file <temp-file> --oneshot -Q --source tool --in <ws> --max-turns 8 --run-budget 115`
   作为子进程运行（Windows `CREATE_NO_WINDOW`，POSIX `start_new_session`；stdin 关闭、
   stdout 捕获、stderr 丢弃、总超时 120s，`rtc_wake.py` 超时 45s）；prompt 只写临时
   query 文件、调用后 `finally` 删除，不进 argv、不进日志；
5. 模型成功回复截断至 4000 字后追加到 due stdout 一起投递；失败/超时/找不到
   Hermes 一律 fail-open：due 原有 stdout 与退出码不变。

### 费用护栏（必须同时成立）

- **健康 tick 0 次模型调用**：只有新 `recovery` 事件才会进 `maybe_wake`；健康工作区
  （心跳新鲜、账本当天）连续 tick 不产生 recovery 事件，连 `rtc_wake.py` 都不跑。
- **同一停摆身份只调用 1 次模型**：身份沿用 `.wake-material.json` 的 identity
  （停摆前最后一次 `attemptAt`）；`state/wake-calls.jsonl` 里已有该 identity 的
  `model_call`（无论成功或失败）即跳过，删 marker 也不会重试。
- **只有新停摆才允许再次调用**：`rtc_wake` 的 bootstrap 接力只认最近 1 小时内的
  `recovery` 事件，旧事件不得在删 marker 后重喂模型。
- **调用前先跑廉价本地 `rtc_wake.py`**：空输出绝不启模型；时钟故障待处理时直接门禁跳过。
- **单日硬上限 + 失败不重试风暴**：默认每天最多 3 次 `model_call`（环境变量
  `RTC_WAKE_DAILY_CAP` 可调，0 = 完全关闭唤醒）；失败也记一条 `model_call`，同一
  identity 不再重试。
- **日志只记元数据**：`state/wake-calls.jsonl` 记录 `at/event/result/rc/elapsed_ms/identity/
  timeout_sec/reason` 等，不写 prompt、素材正文、模型回复或原始异常文本。
- **不重叠**：`.due-wake.lock` 防止与下一 tick 或重复入口重叠；`finally` 释放，异常不残留。

已核实 Hermes v1.0.8 真机 CLI 接受上述 `chat --query-file ... --oneshot -Q --source tool
--in ... --max-turns 1 --run-budget 45` 参数组合，隐藏子进程实测 rc=0、19.71s、stdout=OK
（stderr 仅 session_id）。测试模式下若未显式设置 `RTC_WAKE_HERMES_BIN`，`_hermes_prefix()`
返回空，防止单测误调真实模型。安装器按 `code/*.py` 自动拷贝脚本，新模块
`rtc_due_wake.py` 无需手写清单；同步宿主脚本目录后，下一个既有 `rtc-due` tick 即生效，
无需新建或修改任何 Hermes 任务。

## 时钟不可用 ≠ 宿主停摆

- `due` 因 `rtc_clock.ClockUnavailable` 退 3 时，在 `state/clock-failures.json` 递增
  `count` 并记 `failures[].lastHeartbeatAttemptAt/lastHeartbeatOkAt`，**不写任何墙钟时间戳**，
  不碰 `alarms.json` / 心跳 / 审计；
- 下一个成功取时的 tick 读取待处理证据：照常补建当天计划，但 `detect_outage(clock_fault=True)`
  返回 false，**不输出「刚恢复」、不记 recovery 事件、不触发 `rtc_wake` / 模型唤醒**；
  判定走完后清 `pending`，用已校准的可信 `now` 写 `resolvedAt` 保留证据；
- `rtc_wake` / `rtc_due_wake` 也各自检查该待处理标记；真实宿主证据与回归见
  `docs/ntp-clock.md` 与 `code/tests/test_clock_fault_recovery.py`。

### NTP 瞬时不可用静默（不改 `failure_deliver`）

真实宿主 `hermes cron jobs.json` 里 `rtc-due` 的 `deliver` 与 `failure_deliver` 都是
`weixin`：直接让 `rtc.py due` 退 3，Hermes 会把失败通知推到微信（2026-12-20 20:10:45
真实事故即如此）。因此静默处理放在 RTC 自己的 `rtc_wake.py`（due 入口）里，而不是改 Hermes
任务设置：

- `rtc_wake.py`（due 入口）捕获 `rtc.main(argv)` 的 stdout/stderr；仅在 `rc == 3` 且 stderr 含精确
  短语 `拒绝使用本机时间：外部 NTP 不可用` 时，**返回 0、不输出 stdout**（Hermes 记
  silent/ok，不触发 `failure_deliver`），把原 stderr 与一行本地诊断写回 stderr；
  `rtc_core` 已先落 `state/clock-failures.json` 证据（若缺失则兜底补记），不改账本/心跳，
  也不清除 `pending`——下一个成功 tick 仍按「时钟故障不算停摆」补建计划、不报「刚恢复」、
  不唤醒模型。
- 其他真实脚本错误（账本损坏、配置校验失败、非零异常等）保持原退出码与 stderr/stdout，
  继续触发 Hermes 失败通知；不把整个 `failure_deliver` 改成 `local`/关掉，避免连带
  静默真正的故障。除 `rtc-due` 外其他 cron 任务一律不动。

## 宿主侧仍需做什么（仓库内不验证）

- 真正拉起一次模型会话，把 wake 素材喂进去；本仓只暴露入口素材。
- 在宿主执行记录里留一条 agent 执行（#94 口径的 `executions.db`）；RTC 侧不产生、
  也无法在沙箱内验证这条记录。
- 投递渠道、模型凭据配置不在本仓。
- 模型读完素材后的成文与回执，走既有 `delivery-record` 链路。

## 未覆盖边界

- Linux systemd unit 只生成文本，CI 没有 systemd 环境实机注册。
- `errors.md` 尚无已处理/已闭环标记（#68 故障闭环未落地）；素材把全部历史条目列为待复盘。
- 停摆判定、暂停期与禁用日口径完全沿用 #103 的 `rtc_recovery.py`，本层不另造规则。
- 钩子只在登录/开机触发一次；重复唤醒节流由宿主触发器与本层幂等标记共同保证。
- 零系统设置路径不支持“模型在宿主重启瞬间立即开工”，要等下一个既有 5 分钟 tick；
  这是为了不注册登录任务/常驻进程而接受的延迟。

## 测试与留痕

- 重启唤醒钩子：`code/tests/test_boot_wake.py`（沙箱替代口径：临时目录跑安装器生成钩子
  → 断言生成物顺序与占位符替换 → subprocess 真跑生成脚本；健康工作区不触发，同一停摆第二次静默）。
- 零系统设置唤醒 + 费用护栏：`code/tests/test_due_wake.py`（fake Hermes 记录调用次数/argv/
  query 文件内容，覆盖健康多次 tick 0 调用、同一停摆/重复入口仅 1 次、只有新停摆可再次、
  空素材不启模型、失败不重试、单日硬上限、锁、日志不泄露 prompt/回复、隐藏子进程参数）。
- 时钟故障不误报：`code/tests/test_clock_fault_recovery.py`（复现 2026-12-19 00:00→00:05
  NTP exit 3 + 跨日旧 planDate，以及 2026-12-20 20:10:45 真实宿主失败通知文本）。
