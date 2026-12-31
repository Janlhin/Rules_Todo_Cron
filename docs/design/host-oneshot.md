# 方案 E：一次性提醒登记时创建宿主原生 one-shot 任务（#296 / #297）

用户裁决：一次性提醒「一定要准点」，同时保持「不改主 `*/5` cron、不常驻进程」。
方案 E 在既有 `rtc_once.py` 登记成功后，额外向宿主申请一条**一次性、燃完自灭**的
定点任务，准点触发脚本；主 `rtc-due`（`*/5 * * * *`）一字不改，继续做兜底。

## 触发链

```
rtc_once.py HH:MM "文案" --date YYYY-MM-DD
  ├─ 1. 写 routines.json 的 oneOff 窗口（宽 5 分钟 + 90 秒结束宽限）
  ├─ 2. rtc.py plan --force（失败回滚配置）
  ├─ 3. 审计 + 运行时字段合并（不影响主链路）
  └─ 4. 显式开关打开时 → rtc_oneshot_host.schedule(...)
          ├─ 只读 `hermes cron list` 查同名 job（幂等）
          └─ `hermes cron create "<date>T<HH:MM>:00" --name "rtc-once-<wid>"
                 --no-agent --script rtc_wake.py --deliver <deliver>
                 --catch-up off --timezone <IANA>`
```

宿主 one-shot 按绝对 ISO 时刻执行，默认 `repeat=once`、执行完自动标记完成并自灭；
Hermes 源码口径为「Never early; one-shots and manual runs are exact」，不受 jitter 影响。
脚本仍是 `rtc_wake.py`（due 入口，原 rtc_due.py 已并入）、`--no-agent`、不调模型：stdout 非空才投递，空则静默。

## 开关与配置

默认**关闭**，未配置宿主的场景与原有行为逐字一致。满足任一条件即启用：

- 环境变量 `RTC_ONESHOT=1`；
- `<workspace>/rules/host.json` 中 `oneshot.enabled: true`。

`host.json` 可选字段（均在 `oneshot` 下；仓库内不写死个人路径、账号、真实作息、凭据）：

| 字段 | 默认 | 说明 |
|---|---|---|
| `cli` | `hermes` | 宿主机命令行名或绝对路径 |
| `deliver` | `weixin` | 投递目标，与主 `rtc-due` 任务一致 |
| `script` | `rtc_wake.py` | 触发脚本名 |

时区只取 `routines.json` 的 IANA `timezone`（如 `Asia/Shanghai`）。若时刻表只有固定偏移
`tzOffset` 而无 IANA 名，则跳过 one-shot 并在 stderr 说明原因——不伪造时区。

创建前还要求目标时刻严格晚于权威时间 `rtc_clock.now(tz)`；已过期不创建。
创建前用只读 `hermes cron list` 检查是否已有 `rtc-once-<wid>`，已有则复用，不重复登记。
全程不修改任何既有 cron job（包括主 `rtc-due` 的 `*/5 * * * *`）。

## 降级与文案口径

`rtc_oneshot_host` 是宿主无关薄边界，所有宿主失败（CLI 不存在、超时、非零退出、
`cron list` 失败、时钟不可用）一律 fail-open：仅向 stderr 输出一行
「精确触发未登记，仍由 rtc-due 的 5 分钟 tick 兜底（原因）」，`rtc_once.py` 退出码仍为 `0`，
**绝不回滚已写入的 routines.json**。

成功输出（已创建或宿主已有同名 job）：

> 已安排宿主在 HH:MM 精确触发一次，主 rtc-due 每 5 分钟兜底。

未启用 / 降级 / 过期 / 无 IANA 时区：

> 窗口 HH:MM–HH:MM，最迟约 HH:MM 前发出（rtc-due 每 5 分钟一次）。

「最迟约」按窗口结束点 + 90 秒宽限向上取整到分钟给出，是预期而非硬承诺。

## 与 20:45 主 tick 的幂等关系

准点 one-shot 与主 `rtc-due` 的 5 分钟 tick 可能前后脚撞在同一窗口上
（例如 20:41 的 one-shot 与 20:45 的主 tick）。重复投递由既有账本机制挡住：

- `rtc.py due` 每轮以 `expected_rev` / `expected_digest` CAS 写 `state/alarms.json`；
- 写冲突冒泡为 `_DueConflict`，按既有「already_handled」口径收口，第二次不会重复响；
- `fireCount` 与 `state=delivered` 保证 oneOff 送达即完成。

因此 one-shot 是「提前量」而非第二条提醒通道，不引入双响。

## 与 #183 ②「不新增 Hermes cron」的关系

#183 ② 的约束是**不常驻、不新增周期性 Hermes cron job**。方案 E 的临时 one-shot
是明确例外：由用户一次性提醒登记按需创建、非永久周期、燃完自动完成/自灭，且默认关闭、
需显式开关。主 `*/5` cron、既有 `rtc-plan` / `rtc-plan-nightly` 与系统启动项均不动，
不引入常驻进程。

## 验证与遗留

- 隔离测试：`code/tests/test_oneshot_host.py` 用临时目录 fake CLI 与隔离 `HERMES_HOME`
  覆盖成功参数逐项断言、重复登记幂等、过期不创建、CLI 缺失 / 非零退出 / 超时降级、
  无 IANA 时区降级、默认关闭零调用；`test_once_entry.py` 全绿。
- 隔离实机 PoC（临时 `HERMES_HOME` / `RTC_WORKSPACE`，`deliver=local`，未碰真实宿主）：
  目标 `2026-12-29T20:07:00+08:00` 的 one-shot 由 `hermes cron tick` 于
  `20:07:02.29+08:00` 拉起 `rtc_wake.py`（due 入口），`20:07:03.99` 完成；`jobs.json` 中该 job
  变为 `[completed]`、`Repeat 1/1`、`Next run: None`（燃完自灭）；工作区窗口
  `fireCount=1` / `state=delivered`。为避免触达真实微信，PoC 用 `deliver=local`，
  故真实微信投递未在该隔离 PoC 中验证。
- `brief` / `schedule` 的「下一档」暂未加「最早可投递时刻」后缀（需联动宿主开关与 tick 相位，
  改动面超出本方案主链路），留作后续遗留项。
