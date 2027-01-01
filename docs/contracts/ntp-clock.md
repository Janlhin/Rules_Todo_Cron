# 外部 NTP 时钟（唯一时间源）

`code/rtc_clock.py` 是 RTC 里唯一可信的时间来源：「现在几点」只由外部 NTP 仲裁结果
加上单调时钟推进得来。本机墙钟不可信，任何时候拿不到可信时间就**失败关闭**，
绝不回退读系统墙钟兜底。

## 1. 为什么不信本机墙钟

实测环境（Clash TUN 常开）下，本机时间链路有两个不可信点：

- **本地 w32time 会被 TUN 劫持成伪源**：对外部 NTP 的请求可能落到本机伪时钟上，
  返回 `stratum=15`、`refid=127.127.1.1`（报文十六进制 `7f7f0101`）的假响应。
- **本地墙钟可能与真实时间差出秒级**：墙钟既可能被伪源带偏，也可能被用户手动改过，
  不能拿它当「现在」的真相。

所以时钟模块不回答「本机以为现在几点」，而是：向一批外部 NTP 取样本 → 仲裁出
统一偏移 → 记下锚点；之后用单调时钟（`time.monotonic`）在锚点上推进。单调时钟
不走墙钟，不会被用户改表或伪源带偏。

## 2. 源清单（以 `rules/ntp.json` 为准）

池子里共 80 个外部源，按 region 分组；域名每次解析现查 IP，**配置里不写死 IP**。

| region | 数量 | 代表域名 |
|---|---:|---|
| mainland | 17 | `ntp.aliyun.com`、`ntp.tencent.com`、`ntp.bupt.edu.cn`、`ntp.sjtu.edu.cn`、`cn.pool.ntp.org` |
| hongkong | 7 | `hk.pool.ntp.org`、`stdtime.gov.hk`、`time.hko.hk` |
| taiwan | 7 | `tw.pool.ntp.org`、`time.stdtime.gov.tw`、`ntp.ntu.edu.tw` |
| macau | 1 | `time.smg.gov.mo` |
| europe | 27 | `uk/de/fr/nl/ch/se/no/fi/es/it.pool.ntp.org`、`ptbtime1/2/3.ptb.de`、`time.cloudflare.com`、`time.google.com`、`ntp.ubuntu.com` |
| americas | 16 | `0–3.us.pool.ntp.org`、`ca/mx/br/ar/cl.pool.ntp.org`、`time.nist.gov`、`time.apple.com` |
| asia-oceania | 5 | `au/nz/sg/jp/kr.pool.ntp.org` |

实测失败的域名（清华、pku、ustc、浙大、南大、hust、xjtu、`hko.gov.hk`、
`clock.stdtime`、`tick.stdtime`、nctu、ncku、`ntp.smg.gov.mo`、`mo.pool`、
`pl.pool`、`us.pool`、`time.facebook`）**不入池**。

## 3. 域名解析与地址过滤

解析顺序：

1. **DoH 优先**：先 `https://dns.alidns.com/resolve?name=<host>&type=A`，
   失败再 `https://dns.google/resolve?name=<host>&type=A`。
2. DoH 全失败才退回系统 DNS（`getaddrinfo`）。

拿到的 IP 一律再过一遍滤除规则，命中就跳过该地址：

- `198.18.0.0/15`（Clash TUN fake-ip 段，如 `198.18.8.15`）
- `127.0.0.0/8` 回环、`169.254.0.0/16` 链路本地、组播、未指定地址
- 私有段 `10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`

每个域名最多试 3 个可用 IP；同域多个 IP 里个别超时是正常的（例如 `time.apple.com`
有的 IP 不通、同域另两个正常），换下一个即可。

## 4. 绑定物理源地址（Clash TUN 实测口径）

### 为什么要绑源地址

TUN fake-ip 环境下，走默认路由发出的 UDP 123 包，多数源会返回本地伪源
（`stratum=15` / `refid=7f7f0101`）。**先把 socket 绑到本机物理私网地址**再发包，
才能拿到真实的 `stratum 1–4` 响应。

每个源同时尝试两种模式：

1. **绑定物理源地址**：`auto` 枚举本机 IPv4，优先私网地址（10 / 172.16 / 192.168）；
   也可以在 `rules/ntp.json` 的 `sourceAddress` 里指定具体 IP。
2. **默认路由**：不 bind，走系统默认出口。

绑定失败（地址不在本机等）会**自动退回默认路由**，不丢掉这个源。
`sourceAddress` 取值：`auto`（默认）/ 指定 IP / `""`（只用默认路由）。

### 为什么不用 `IP_UNICAST_IF`

Windows 上 `IP_UNICAST_IF` 套接字选项直接报 `WinError 10014`（参数错误），
实测不可用。绑定出口网卡只能走「`bind` 源 IP」这一条路，模块没有使用
`IP_UNICAST_IF`。

## 5. SNTP 报文校验

- UDP 123，版本 4，客户端 mode 3；请求的 transmit 填随机 64 位，只用于回显校验。
- 响应必须满足，否则整条样本丢弃：
  - mode = 4（server）
  - LI ≠ 3（未同步）
  - stratum 在 1..14
  - refid ≠ `127.127.1.1`
  - transmit 时间戳非零
  - originate 回显了请求里的同一随机值
  - RTT 在 `[0, 2.0]` 秒以内；负 RTT 或超过 `perSourceTimeoutSec=2.0` 的样本丢弃
- 时间口径：`t0` 本地发送、`t3` 本地接收；`t1` 服务器 receive、`t2` 服务器 transmit。

  ```
  offset = ((t1 - t0) + (t2 - t3)) / 2
  rtt    = (t3 - t0) - (t2 - t1)
  ```

  请求里那个随机 transmit **不参与** offset 计算，只做回显匹配。

## 6. 仲裁与失败关闭

- 每个源只保留 RTT 最小的一条有效样本。
- **同真实 IP 去重**：多个域名解析到同一个 IP（例如阿里 `ntp2–7` 都是
  `203.107.6.88`，多个 pool 指向 Cloudflare `162.159.200.x`），只算一个 quorum
  样本；但每个域名各自记健康状态。
- 按 offset 取中位数，剔除偏离中位数超过 `maxSpreadSec`（默认 1.0s）的离群样本。
- 达成条件：**≥3 个不同真实 IP** 且 **≥3 个不同 region**。凑不齐就失败关闭。
- 某一个 region 全挂不影响别区凑 quorum；全部批次都凑不齐才判不可用。

### 读降级 / 写硬失败（12-07 裁决）

两条独立轴线，不混用：

- **写命令硬失败**：`plan`、非 dry-run 的 `due`、`ack`、`postpone`、`set-time`、`backup`、`gitarchive` 以及迁移 apply 等写路径拿不到可信外部时间时退出 `3`，stderr 说明「拒绝使用本机时间」，账本 / 历史 / 备份零字节写入。
- **只读命令降级**：`now`、`status`、`status --context`、`due --dry-run`、`export` 在外部 NTP 不可用时允许退回本机墙钟，但必须字段化标注「未校准」：
  - `now --json` / `status --json` 的 `clock` 块为 `{"source": "local-clock", "calibrated": false}`，文本输出带 `⚠ 未校准：外部 NTP 不可用，已降级使用本机时钟`；
  - `due --dry-run` 在 stdout 打印 `[dry-run] ⚠ 未校准：...`；
  - `export` 在 stderr 警告并在 `.ics` 写 `X-RTC-CLOCK-CALIBRATED:FALSE`。
- **`--now` 门禁（D2 口径）**：只读查询与 dry-run 允许 `--now`；写命令仅在隔离测试环境 `RTC_TEST=1` 放行；不提供 `--allow-fake-time` 用户逃生门。放行后命令顶层与嵌套审计/历史时间戳统一使用冻结时钟，不混用真实 NTP 时间。

### `clock` 块契约字段（`now --json` / `status --json` / `checkup --json` 同一口径）

缝 B（`rtc_http.py`）把 `--json` 命令的读数统一包在 `params.data`，消费方（OpenPrism#266
`/api/tzinfo`）按 `params.data.clock` 读取：

| 字段 | 类型 | 语义 | 缺省行为 |
|---|---|---|---|
| `source` | string | 时间来源：`ntp` / `cache`（外部校准链路）或 `local-clock`（降级本机墙钟） | 时钟层整体不可用时命令自拼 `{"source": "local-clock", "calibrated": false}`，字段不缺省 |
| `calibrated` | bool | `true` = 外部 NTP 校准正常；`false` = 外部 NTP 不可用，已降级本机墙钟（只读降级口径见上） | **强制字段，必含不缺省**：旧状态文件缺该键由 `_clock_info` `setdefault("calibrated", True)` 兜底；消费方对缺失按 `null` 容错（OpenPrism#266 预留），缺字段不视为契约破坏 |
| `cache` | bool | `true` = 本次读数来自缓存锚点推进（TTL 内，含只读命令命中磁盘缓存）；`false` = 非缓存（本轮外部 NTP / 无缓存 / 未取到时钟）。与 `clock` 子命令 `--json` 的 `cache` 同义，且恒有 `cache == (source == "cache")` | 可选字段（#459）；降级块 `{"source": "local-clock", "calibrated": false}` 不带该键，旧消费方忽略 |

新增字段属向后兼容变更，不动缝 B `contractVersion` 主版本；条目变更须同步
`code/rtc_http.py` 契约注释与 `code/tests/test_rtc_http.py`（`NowContractTest`）。

## 7. 批次轮询与健康退避

### 批次轮询（不要每轮把 80 个全打一遍）

- 默认每批 `probeBatchSize=16`，最多 3 批（48 个），总预算 8s；**拿到 quorum 就停**，
  不继续打后面的批。
- 选批顺序：先选到期该重试的源（`nextRetryAt <= now`）→ 再按 `lastProbeAt`
  最久未探排序 → 保证每个有可用源的 region 至少进 1 个 → 其余按 cursor 轮询补满。
- `clock --all` 才全量探 80 个，纯诊断用；全量批次用独立的
  `allProbeBudgetSec=60`（默认），不再套 8 秒常规总预算，避免大批源被硬截断。
  超时只取消没跑完的探测，不把未完成的源记成失败、推进退避。

### 健康台账 `state/ntp-health.json`

结构：`{cursor, servers: {host: {lastProbeAt, lastOkAt, failCount, nextRetryAt,
lastOffset, lastRtt, lastStratum, lastIp}}}`。

退避阶梯（按失败次数 `failCount`）：

| failCount | 退避时长 |
|---:|---:|
| 1 | 30s |
| 2 | 60s |
| 3 | 120s |
| 4 | 240s |
| 5 | 480s |
| 6 | 960s |
| 7 及以上 | 3600s 封顶 |

成功一次就 `failCount=0`、`nextRetryAt=0`。**永远自动回来，不永久拉黑**：退避到点
后下一轮批次优先把它捞起来重试。

## 8. 缓存语义

缓存文件 `state/ntp-cache.json` 字段：`anchorUtc`、`anchorMonotonic`、`bootTime`、
`offset`、`samples`、`sourceIp`、`serverIp`、`syncedAt`。

- `sourceIp`：**本次采用样本的本地绑定源地址**（本机出口网卡 IP）；若该样本走默认路由、
  没有绑定物理地址，记为 `"default"`，不会留空字符串。
- `serverIp`：被采用样本的对端 NTP 服务器 IP。老缓存没有 `serverIp` 字段时按缺失容错读取。

- `cacheTtlSec=60`：新鲜期内读数不打网络，直接用锚点 + monotonic 推进。
- `maxStaleSec=300`：NTP 暂时失败时，上次成功的外部锚点最多再撑 300s；
  超过这个窗口还没对齐，失败关闭。
- **TTL 与 maxStale 之间**：缓存超过 `cacheTtlSec` 但仍在 `maxStaleSec` 内时，
  `now()` 会先尝试一轮 `sync(force=False)`；对齐成功就用新锚点，网络失败才继续
  用旧锚点推进。不会在 60~300s 区间里一直拿旧锚点装新鲜。
- **重启识别**：monotonic 回退，或 monotonic 推进与墙钟推进差超过 60s，视为重启，
  旧缓存作废并重查。
- `now()` 不会每调一次就探网；新鲜期内直接读缓存，过期才对齐一轮。
- **只读命令不落盘**：`now` / `status` / `status --context` / `checkup` / `report` 这类只读命令
  通过 `set_persist_cache(False)` 关掉时钟台账**写盘**：本轮新拿到的锚点缓存与健康计数只留进程
  内存，不写 `state/ntp-cache.json` / `state/ntp-health.json`，命令结束即清空，保证只读前后
  工作区字节不变（#372）。这个开关只禁止写：盘上已有的缓存与健康台账仍然可读（#459），
  所以写命令（如 `plan`）同步落盘后，`cacheTtlSec` 内只读命令直接命中磁盘缓存、不产生网络
  探测，输出 `clock.source="cache"` / `clock.cache=true`；离线且缓存超出 `maxStaleSec` 时
  仍按 §6 只读降级口径返回 `calibrated=false`（降级块 `{"source": "local-clock", "calibrated": false}`），
  不抛异常、不写盘。只读路径即使探测过一轮，更新后的健康计数也只进内存、不回写磁盘。

## 9. 诊断用法

命令面挂在 `rtc.py clock` 子命令下（`refresh` / `all` / `json` 三个开关）。
下面代码块里省略了 `rtc.py` 前缀：

```
clock
clock --refresh
clock --refresh --json
clock --all
```

- 文本模式：逐源一行 `region / ip / stratum / refid / offset / rtt / 是否采用`，
  末尾汇总 `sourceIp`（本地绑定源地址）、`serverIp`（对端地址）、`quorum`、`regions`、
  `offset`、`cache` 状态与 `health`（ok / fail / backoff 计数）。
- `--json`：本批逐源样本 + 健康统计 + quorum + offset + `sourceIp` / `serverIp` + cache 状态。
- 退出码：`0` 成功；`3` NTP 不可用（仲裁失败且缓存不在可用窗口）。

## 10. 排障

| 现象 | 排查方向 |
|---|---|
| 全部请求超时 | DoH 是否被拦 / 代理不通；源地址绑定是否生效；TUN 是否把域名解析成 fake-ip |
| 样本全是 `stratum=15` / `refid=7f7f0101` | 命中本机伪源：检查物理源地址绑定是否成功，退回默认路由的源换一批试 |
| `quorum 不足` | 看 `health` 里 `backoff` / `fail` 计数；单区全挂属正常，别区凑齐即可；退避到点会自动重试 |
| 缓存一直 stale | 查是否被误判重启（monotonic / bootTime 跳变）；可删除 `state/ntp-cache.json` 强制重查 |
| 某域名时通时不通 | 同域多 IP 个别超时属正常，模块会换 IP；连续失败才进退避 |
| `rtc.py due` exit 3：外部 NTP 不可用 | 看 `state/clock-failures.json` 的 `pending/count/failures` 与 `state/ntp-health.json`；这是时钟故障，不是宿主停摆，下一成功 tick 只补计划、不报「刚恢复」、不唤醒模型。真实例：2026-12-20 20:10:45 失败，20:05/20:15 正常；2026-12-19 00:00:33 失败后 00:05:34 曾被旧逻辑误判停摆。经 `rtc_wake.py`（due 入口，原 rtc_due.py）cron 入口时该错误会静默退出 0（stdout 空，不投微信），仅本地 stderr 留诊断；其他错误仍非 0 |

## 11. 残余风险：UDP SNTP 没有 NTS

当前实现是标准 UDP SNTP（端口 123），**没有 NTS（Network Time Security）**。
它能靠多源、跨 region、中位数剔除离群来抵抗普通投毒 / 单源跑偏，但抗不了
有能力的路径攻击者（能持续拦截并伪造足够多路径的响应）。这次代码修复不改
协议栈；需要抗路径攻击时，应另开专项评估 NTS 或上游可信时间源，不要误以为
现有 quorum 能提供密码学保证。

## 12. 代码与文件边界

| 文件 | 职责 |
|---|---|
| `code/rtc_clock.py` | 时钟核心：解析过滤、SNTP 收发校验、仲裁、批次轮询、健康退避、缓存 |
| `rules/ntp.json` | 80 源清单、批次与超时 / 退避参数、源地址策略 |
| `state/ntp-cache.json` | 运行时锚点缓存（工作区内生成，不入库） |
| `state/ntp-health.json` | 运行时健康台账（工作区内生成，不入库） |
| `state/clock-failures.json` | due 因 `ClockUnavailable` 退 3 的时钟故障证据（无墙钟时间戳；下一成功 tick 清 `pending` 并写可信 `resolvedAt`） |

模块只依赖 Python 标准库，不引入第三方 NTP 客户端。

## 13. 瞬时失败治理与低成本配置评估（策略未改，待确认）

### 现场证据

- 当前 `rtc.py clock --refresh --json` 正常：`ok=true`、`quorum=13`、覆盖 7 个 region
  （本次展示样本列出 6 个 region）、`offset≈0.525s`、`sourceIp=192.168.124.2`、
  `rtt 0.05–0.22s`。
- 宿主 `rules/ntp.json` 与仓库一致：80 个源、7 个 region；`probeBatchSize=16`、
  `maxBatches=3`、`perSourceTimeoutSec=2.0`、`perSourceRetries=2`、
  `perSourceBudgetSec=4.0`、`totalBudgetSec=8.0`、`cacheTtlSec=60`、`maxStaleSec=300`、
  `minQuorum=3`、`minRegions=3`。
- 宿主 `state/ntp-health.json` 检查时 79 个服务器 `failCount=0`，`state/ntp-cache.json`
  `syncedAt=2026-12-20T15:56:33Z`（本地 23:56:33）、`offset≈0.5247s`、`quorum=13`。
- 真实瞬时失败证据：`rtc-due` 2026-12-20 20:05:36 成功（缓存锚点刷新），20:10:45
  退出 3「拒绝使用本机时间：外部 NTP 不可用」，20:15:47 恢复 completed/silent；
  20:10:45 的 cron incident 已 resolved。20:05:36 → 20:10:45 间隔 **309 秒**，刚好
  超过 `maxStaleSec=300s`：上一轮缓存还在 5 分钟边缘，下一 tick 探测失败就无缓存可退。
- 2026-12-19 00:00:33 同类 exit 3 后，00:05:34 因跨日旧 `planDate` + 旧心跳被旧逻辑
  误判为 `host_outage`（已由本次 `clock-failures.json` 治理修复）。

### 低成本选项（建议排序，均未改 `rules/ntp.json`）

1. **`maxStaleSec` 300 → 360–420s（最直接、成本最低，建议 360s 起步）**：cron 周期是
   300s，而 `maxStaleSec` 也是 300s，等于不给任何 tick 抖动留余量（本次 309s 即失守）。
   放宽到 360s 可容忍 1 个失败 tick（下一次 300s 后恢复），可信时间最多多用约 60s 的
   旧锚点，远小于当前 0.525s 校准误差量级；仍坚持失败关闭，不碰本机墙钟。是否放宽
   属于策略变更，**先汇报等用户同意**，本 PR 不改默认配置。
2. **源清单保持 80 个不动**：7 region / 80 域名、健康台账 79/79 fail=0，现场 quorum=13
   已远超 `minQuorum=3,minRegions=3`；瞬时失败更像单轮探测/网络抖动，继续堆源收益低。
3. **健康台账保持现有退避阶梯**：30s → 60s → … → 3600s 且成功即清零，现有现场几乎全
   健康；在没拿到 20:10 失败那轮具体失败源之前，不建议改退避或永久拉黑。
4. **不建议先调超时/重试**：实测 RTT 0.05–0.22s，`perSourceTimeoutSec=2.0` 已很宽松；
   冷探测本来就要 9–16s（受总预算影响），继续加时/加批只会拉长 tick，可能靠近下一
   tick，且不解决缓存边界问题。
5. **不建议放宽可信时钟**：不引入本机墙钟兜底、不跳过 quorum/region 门禁；时钟故障只
   留证据并按「非停摆」处理，不用不可信时间改账本。

### 失败不推微信（入口静默，不改 Hermes job）

- 现场 `hermes cron jobs.json`：`rtc-due` 的 `deliver=weixin`、`failure_deliver=weixin`；
  所以直接退 3 会在 20:10:45 把真实失败文案推到微信。
- 处理放在 `rtc_wake.py`（due 入口，原 rtc_due.py）：捕获 `rtc.main(argv)` 输出，仅当 `rc==3` 且 stderr 精确含
  `拒绝使用本机时间：外部 NTP 不可用` 时，本地 stderr 写诊断并以 **0 退出**、stdout
  保持空——Hermes 把该 tick 记成 silent/ok，不触发 `failure_deliver`；`clock-failures.json`
  证据仍保留（`pending=true`、`count` 递增），下一成功 tick 仍走「时钟故障不算停摆」，
  不会被静默绕过。其他 rc!=0（如账本损坏的校验失败）原样返回失败。
- 取舍说明：若把 `rtc-due` 的 `failure_deliver` 改为 `local` 或关闭，会连带静默
  账本损坏、配置错误等真实故障；因此不改该 job 配置，也不动其他 cron。
