# contract — 机器可读的规则契约

这一层是「未来做成软件」的接口。JSON Schema 定义字段与枚举，Markdown 规则是同一份契约的人类可读渲染。

## 文件

| 文件 | 描述 |
|---|---|
| `routine.schema.json` | 时刻表：日期类型、提醒窗口、例行播报时点、相位 |
| `alarm-state.schema.json` | 运行状态账本：窗口状态机、ack、missed、跨日归档 |
| `task.schema.json` | 任务：ID、状态、截止日、分区 |
| `event.schema.json` | L2 事件一等公民：title、稳定 uid、kind、起止、RRULE、owner、deadline、status、reminderPolicy（preRemind / ddlLadder / snooze）、旧 id 别名（影子账本；#116 旧 `.ics` 设计层，#182 P4 后事件定义真相为 `jscalendar.schema.json` 对应账本） |
| `jscalendar.schema.json` | JSCalendar（RFC 8984）Event 子集：`start` 只收本地时间或 UTC 形式、`timeZone` 必填（UTC 可省但要显式）、允许 `x-rtc:*` 与未知属性（#182 模型层，见 `../docs/time-model.md`） |
| `log.schema.json` | 只追加日志信封 v1：audit / time-read / delivery 三流共用，OTel 风格字段命名，域字段落 `attributes`（见 `../docs/logging-contract.md`） |
| `golden/fixtures.jsonl` | M1-1（#220）共享黄金样本：固定输入 → 固定输出，逐字节比对；render 用例钉 canonical 对象 + 精确 RFC 9557 串，reject 用例钉稳定拒绝码；tzdb 版本记在头部 JSON 元数据，检查器单独报告版本偏差 |
| `examples/*.json` | 可直接校验的示例实例 |
| `../types/jscalendar.ts` | 由 `jscalendar.schema.json` 生成的 TypeScript 类型镜像（#197） |

## 怎么用

`examples/` 里的实例含 `{{占位符}}`，**可以直接解析为 JSON，但填好占位符之前不会通过 Schema 校验**（`format: date` / `pattern` 等约束会失败）。这是刻意的：模板不该伪装成有效配置。

```bash
# 1. 复制并填好占位符
cp contract/examples/routines.example.json /tmp/routines.json
# 2. 用任意 JSON Schema 校验器验证，**必须开启 format 断言**
npx ajv-cli validate -s contract/routine.schema.json -d /tmp/routines.json \
    --spec=draft2020 -c ajv-formats
```

`format` 断言必须开。默认关闭时，`date` / `date-time` 字段里的占位符不会被拦下——同一个文件在两个校验器下可能得出相反结论，「通过校验」也就失去了意义。

## 校验口径（唯一权威）

「通过校验」在本仓库只有一个定义，由门禁执行：

| 项 | 取值 |
|---|---|
| 校验器 | Python `jsonschema`（`>=4.23`，与 `pyproject.toml` 的依赖下界一致） |
| 规范版本 | Draft 2020-12（`Draft202012Validator`） |
| `format` 断言 | **开启**（`format_checker=Draft202012Validator.FORMAT_CHECKER`） |
| 执行点 | `code/tests/test_rtc.py` 的 `TestSchema` / `TestContractExamples` / `TestMainlineRegression`，随 `scripts/verify.ps1` 一起跑 |
| 占位符模板 | `examples/*.json` **必须被拒绝**（`TestContractExamples` 钉死） |

`npx ajv-cli ... --spec=draft2020 -c ajv-formats` 是同一把尺子的另一种渲染，供手工排查用。
**两者结论不一致时，以门禁（Python jsonschema + format 断言）为准**——这是 #3 记录的教训：
`ajv-cli` 与 Python 校验器对 `format` 的默认行为不同，曾让一份含占位符的示例“通过校验”。


## 双表示的同步规则

改 `rules/` 里的字段名 → 必须同步改这里的 schema。
改 schema → 必须同步改 `rules/` 的渲染与 `examples/` 的实例。

**不要把业务逻辑写进 schema**：schema 只描述形状与约束，判断逻辑属于 `code/` 或技能。

## 字段命名约定

- 时间：`YYYY-MM-DDTHH:MM:SS{{TZ_OFFSET}}`（带偏移的 ISO 8601）
- 时区：顶层 `timezone` 存 IANA 名（首选）；`tzOffset`（`+HH:MM`）是旧格式固定偏移，仅作兼容回退。口径见 `../docs/timezone.md`
- 日期：`YYYY-MM-DD`
- 全小写 camelCase（`planDate` / `expectFires` / `ackHints`）；状态用枚举字符串，不用布尔
- 可空字段写成 `"type": ["string", "null"]`。**不要用 `nullable`**——那是 OpenAPI 3.0 的关键字，JSON Schema 2020-12 不认识它，写了不报错也不生效
- 小时分钟写成 `^([01][0-9]|2[0-3]):[0-5][0-9]$`，别用 `^[0-9]{2}:[0-9]{2}$`——后者会放过 `99:99`

## 窗口的几种时间，别混淆

`alarmWindows[]` 里同时存在几组时间，各管一件事：

| 字段 | 回答什么 | 例 |
|---|---|---|
| `start` / `end` / `intervalMin` / `expectFires` | 一天之内什么时候响、响几次 | `07:00`–`07:25`，每 5 分钟，6 次 |
| `dateTypes` | 哪种日期类型响（工作日 / 周末 / 节假日） | `["weekday"]` |
| `validFrom` / `validUntil` | 哪一段时间内有效（闭区间） | `2026-11-10` – `2026-12-31` |
| `oneOff` | 只响一次，送达即完成 | `true` |
| `preRemind` | 当天 `start` 之前多久先响一次（可选） | `"30m"` / `"1h"` |
| `ddlLadder` | 截止前的阶梯预警点（可选，仅倒计时窗口） | `["24h", "12h"]` |

`oneOff: true` 时契约强制 `expectFires` 为 `1`；`validFrom` 与 `validUntil` 同日即为「只在那天出现」。
`oneOff` 只对**闹钟窗口**有意义；`rollcalls`（例行播报）与 `weeklyChores`（周专项）由日期类型与星期决定，不看有效期。

## 契约稳定性

`version` 字段用于演进。加字段视为向后兼容；改字段含义或删字段必须升 `version` 并在 `../docs/contributing.md` 里说明迁移方式。
