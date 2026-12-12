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
- **未完成主动汇报**：tasks.md 的 Today 段未完成项、当天汇报文件是否已写。

幂等：同一停摆只出一次素材。身份 = 停摆前最后一次 `attemptAt`（沿用 #103 口径），
记在 `state/.wake-material.json`；重复执行、重复重启都不重复喂。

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

## 测试与留痕

回归用例：`code/tests/test_boot_wake.py`。沙箱可验证替代口径：临时目录跑安装器生成钩子
→ 断言生成物顺序与占位符替换 → subprocess 真跑生成脚本，记录退出码与输出；
健康工作区不触发唤醒，同一停摆第二次静默。
