# 时间模型：JSCalendar 对象 / RFC 9557 字符串 / ICS 出口（#182 P1）

本文件是 issue #182 的**规范先行**部分：先定规矩，代码再跟上。落地载体是本分支的
`code/rtc_jscalendar.py` 与 `contract/jscalendar.schema.json`（P2 读写层）。

一句话：**对象是唯一真相源，字符串是对象的渲染，ICS 是对象的出口。** 三者只能单向流动。事件模型的唯一真相是 `state/rtc.db` 的 `events` / `event_aliases` 表里的这些 JSCalendar 对象（D-030，见 [state-rtc-db.md](state-rtc-db.md)）；`.ics` 仅导出出口（见 [ics-contract.md](ics-contract.md)）。

## 1. 三层分工

| 层 | 载体 | 形态 | 职责 | 禁止 |
|---|---|---|---|---|
| 数据模型（账本 / API / IPC） | JSCalendar（RFC 8984） | `start` + `timeZone` 两字段分离 | 存身份与时区，跨时区换算不漂瞬时 | 存偏移当身份；存 RFC 9557 字符串 |
| 字符串（日志 / CLI / 报错） | RFC 9557 | `2026-12-07T20:19:00+08:00[Asia/Shanghai]` | 给人看、给别的工具看，能一眼看出偏移与区名 | 反向解析回对象 |
| 交换（手机 / Google / Outlook） | ICS（RFC 5545） | `DTSTART;TZID=...` + `VTIMEZONE` | 与第三方日历互通 | 作为内部真相源 |

判定口诀：**能被反向解析的字符串就是第二份真相。** 谁能从字符串读回对象，谁就能改写对象。

## 2. 对象层：Event 子集

`contract/jscalendar.schema.json` 只收录本轮需要的 RFC 8984 属性，其余按标准原样保留。

| 属性 | 必填 | 形态 | 说明 |
|---|---|---|---|
| `@type` | 是 | 常量 `"Event"` | 分派用（RFC 8984 §4.1） |
| `uid` | 是 | 非空字符串 | 稳定身份：改期、取消、状态迁移都不换 |
| `start` | 是 | LocalDateTime `YYYY-MM-DDTHH:MM:SS[.f]` 或 UTCDateTime `...Z` | **只存本地时间或 UTC 时间**；不带偏移、不带 `[...]` |
| `timeZone` | 本地时间必填 | IANA 名 | UTC 形式可省；写了只能是 `Etc/UTC` / `UTC` / `Etc/GMT` / `GMT` |
| `duration` | 否 | ISO 8601 时长 | 默认 `PT0S`；等于默认值不写回 |
| `title` / `description` | 否 | 非空字符串 / 字符串 | 展示用 |
| `status` | 否 | `confirmed` / `cancelled` / `tentative` | 与 ICS `STATUS` 的映射属 P3 |
| `privacy` | 否 | `public` / `private` / `secret` | 展示与共享边界 |
| `created` / `updated` | 否 | UTCDateTime（`Z` 结尾） | 修订留痕 |
| `recurrenceRules` | 否 | 规则数组（`frequency` 必填） | **只存规则，不存展开后的实例** |
| `x-rtc:*` | 否 | 任意 JSON | 私有语义扩展（见 §5） |

`duration` 是**名义时长**：`end - start` 按同一时区的墙钟差折算，DST 日不会因跨切换而多出/少掉一小时。
跨时区行程按目的地时区排，一个事件只挂一个时区——「显示时区 = 事件时区」，不在同一事件里混排两个时区。

## 3. 单向生成规则

```
JSCalendar 对象 ──format_rfc9557()──▶ RFC 9557 字符串 ──▶ 日志 / CLI / 报错 / 第三方
        │
        └──(P3)──▶ ICS（DTSTART;TZID= + VTIMEZONE）──▶ 手机 / Google / Outlook
```

- 箭头**只有向右**。`rtc_jscalendar` 不导出任何 `parse_*` / `from_rfc9557` 函数，测试用
  `hasattr` 钉住「没有反向入口」，防止后来者顺手补一个。
- 谁需要时间，就取对象；拿不到对象就只能拿字符串**用于展示**，不得解析回时间参与判定。
- 同一对象两次渲染必须逐字符相同；渲染不读本地时钟、不读宿主时区、不做隐式换算。

生成规则（确定性，逐字符可复现）：

| 对象 | 字符串 |
|---|---|
| `start="2026-12-07T20:19:00"`、`timeZone="Asia/Shanghai"` | `2026-12-07T20:19:00+08:00[Asia/Shanghai]` |
| `start="2026-12-07T12:00:00Z"`、`timeZone="Etc/UTC"` | `2026-12-07T12:00:00Z[Etc/UTC]` |
| `start="2026-12-07T12:00:00Z"`、无 `timeZone` | `2026-12-07T12:00:00Z[Etc/UTC]`（补显式区名，不留裸 `Z`） |

偏移一律 `±HH:MM`；偏移含秒则报错（RFC 9557 的 `offset` 只到分钟，截断等于篡改）。

## 4. 私有字段：`x-rtc:`

标准里没有对应物的语义，一律走 `x-rtc:` 前缀（RFC 8984 允许未知属性存在，IANA 有扩展注册表）：

```json
{
  "@type": "Event",
  "uid": "wake-20261207",
  "start": "2026-12-07T07:00:00",
  "timeZone": "Asia/Shanghai",
  "duration": "PT25M",
  "title": "起床",
  "recurrenceRules": [{ "frequency": "daily", "count": 30 }],
  "x-rtc:expectFires": 6,
  "x-rtc:repeatGroup": "morning",
  "x-rtc:ackPolicy": "required"
}
```

规则：

- 名字用小写或驼峰均可，但**必须以 `x-rtc:` 开头**、冒号后第一个字符是字母或数字；
- `x-其他前缀:` 一律拒绝（`validate_event` 拦截），避免出现第二套私有命名空间；
- schema 对未知属性放行（标准要求「不认识的属性原样保留」），命名细则由运行期校验兜底——
  这是两条独立拦截路径，不是重复。
- 值必须是可 JSON 序列化的结构；不要塞已经解析好的对象或本机路径。

## 5. 偏移与时区名冲突

**输入带偏移（旧账本口径 `+08:00`）时，偏移必须等于 `timeZone` 在该墙钟上的偏移。**

| 输入 | 结果 |
|---|---|
| `start="2026-12-07T20:19:00+08:00"` + `Asia/Shanghai` | 通过（`+08:00` 是该墙钟的偏移） |
| `start="2026-12-07T20:19:00+08:00"` + `America/New_York` | **报错**：`+08:00` ≠ 该墙钟的 `-05:00` |
| `start="2026-07-01T20:19:00+08:00"` + `America/New_York` | **报错**：`+08:00` ≠ 该墙钟的 `-04:00`（EDT） |

不接受「按偏移落到瞬时、再换算成目标时区墙钟」这种静默换算：那正是把偏移当身份的老毛病
（#160 的裸 `Z`、#181 的硬编码 `+08:00`、#178 的两套取时）。要存瞬时，就把 `timeZone` 写成
该瞬时真实所在的区，让偏移与区名**本来就一致**。

`timeZone` 加载不到（名字拼错 / 缺 tzdata）时报错，不回落固定偏移——回落属于旧账本兼容口径
（`docs/timezone.md`），模型层不继承该兜底。

## 6. DST：空档（gap）与重复（overlap）

| 情形 | 例子（`America/New_York`） | 本层行为 |
|---|---|---|
| 春切空档：墙钟不存在 | `2026-03-08T02:30:00`（02:00 直接跳到 03:00） | **报错**，不向前/向后平移 |
| 秋切重复：同一墙钟出现两次 | `2026-11-01T01:30:00`（01:00 重复一次，EDT 与 EST 各一次） | **报错**，不按 `fold=0` 取第一次 |
| 正常墙钟 | `2026-03-08T09:00:00` → `-04:00` | 通过，偏移 = 该墙钟唯一偏移 |

判定方法（`_resolve_wall`）：把墙钟放进时区，比较 `fold=0` / `fold=1` 两个偏移，并对 `fold=0`
做 UTC 往返。往返后墙钟变了 = 空档；两偏移不同且往返仍等于原墙钟 = 重复。

**与旧账本口径的差异**：`docs/timezone.md` §6 规定旧账本遇空档/重复按 `fold=0` 解析——那是
P4 之前的历史行为，必须保持逐字节兼容，不要在迁移前改动。模型层要求显式消歧：调用方要么给
一个真实存在的墙钟，要么把事件时区换成无跳变的区。两条口径并存到 P4 迁移完成，届时删旧口径。

## 7. 默认值不写回

等于默认值的属性**不进 JSON**。目的是防文件膨胀与「读一次多一批字段」的伪变更。

| 属性 | 默认值 | 写回条件 |
|---|---|---|
| `duration` | `PT0S` | 非零时长才写 |
| `x-rtc:*` | 无默认 | 值非 `None` 才写 |

`title` 没有可裁的默认值：**「不写」= 空**，显式 `""` 属于缺信息，按 schema 拒绝（`minLength: 1`），
不会被悄悄裁成「无标题」。

`@type` 虽是常量默认值，但属必填，永远写。`strip_defaults` 只裁可选属性；`serialize_event`
与 `load_event` 共用同一裁剪函数，故 **读 → 写 → 读** 幂等：`load_event(serialize_event(o))` 与
`o` 相等，再序列化逐字符相同。

## 8. 不预展开长周期

`recurrenceRules` 只存规则（`{ "frequency": "daily", "count": 3650 }` 就是一个对象一行），
**不生成实例数组、不写 `recurrenceOverrides`**。

- 理由：预展开把「一年后还在响」的意图变成「今天就必须算完 3650 条」，写放大且每年要重算；
- 展开只发生在需要判定的那一侧（`plan` 生成当日窗口），且必须可重算、幂等；
- 规则变更只改规则本身，不回溯改已落盘的历史实例——已确认的实例是合法历史（#160 语义）。

## 9. RTC 窗口 → JSCalendar 映射（#199）

标准属性优先，`x-rtc:` 只保留标准无法表达的调度审计字段。

| RTC 窗口字段 | JSCalendar 位置 | 说明 |
|---|---|---|
| `id` / `ocid` | `uid` | 稳定身份；改期、取消都不换 |
| `start` / `end` | `start` + `duration` | 本地墙钟配 `timeZone`，UTC 形式以 `Z` 结尾 |
| `dateTypes` / `validFrom` / `validUntil` | `recurrenceRules`（`byDay` / `until`） | 只写规则，不预展开实例 |
| `intervalMin` + `expectFires` | `recurrenceRules`（`frequency: minutely`, `interval`, `count`） | 同时保留 `x-rtc:expectFires` 供审计核对 |
| `preRemind` / `ddlLadder` | `alerts`（`trigger: -PT…`, `relatedTo: start|end`） | 动作只建模 `display`；投递渠道由宿主层决定 |
| 单条实例改期 / 取消 | `recurrenceOverrides[recurrenceId]` | 只写被改字段；取消写 `status: cancelled` |
| 单条实例改提醒 | `alertOverrides[recurrenceId]` | 覆盖该实例的 `alerts`，不改全局规则 |
| `state` / `ackedAt` / `missedReason` / `fireCount` | `x-rtc:*` | 运行账本与审计，不属于 JSCalendar 事件定义 |

`recurrenceOverrides` / `alertOverrides` 是**例外**，不是预展开结果（§8）；没有例外的长期周期仍然只有一行规则。
RFC 5545 ICS 导出保持同一身份与 `SEQUENCE` 口径（#198），RFC 9557 字符串仍只由对象单向生成（§3）。

## 10. 边界：本阶段不做什么

| 项 | 状态 |
|---|---|
| ICS 导出（JSC 对象 → RFC 5545） | **只出不进（终态）**：导出栈在 `code/rtc_ics.py`（`event_to_vevent` / `render_calendar`），入口只有 `export --ics` 与 `rtc tasks export --ics`；原 `code/rtc_jscalendar_ics.py` 双向桥随 D-030 下线（L2b），`.ics` 不再被解析回对象 |
| L2 事件定义账本 | **终态（D-030）**：唯一真相是 `state/rtc.db` 的 `events` / `event_aliases` 表；`state/events.json` 影子账本、`calendar/*.ics` 真相层、`state/calendar-index.db` 与 `rtc_migrate.py`（含 `state/legacy/` 归档）全部删除，1.0 前不做旧工作区兼容迁移 |
| 运行时接入（读写路径走 JSC 账本） | **终态（D-030）**：`rtc_jscalendar_store` 的 `load_catalog` / `save_store` 只读写 `rtc.db`；写并发走 `rtc.db` 级乐观锁（版本号 CAS，冲突退出 2）；窗口 → JSC 事件投影（`rtc_ics_sync`）保留给 `list` / `show` / `export` |
| 9557 字符串反向解析 | **永不做**（§3） |
| 新旧格式双写 | 不做；只有一份真相（D-030），不双写，也不再有 `state/legacy/` 迁移归档 |

## 11. 验证

```bash
python code/tests/test_jscalendar.py
python -m ruff check code install.py
python -m ruff format --check code install.py
python -m mypy code install.py
```

测试层用 `jsonschema`（dev 依赖）对 `contract/jscalendar.schema.json` 跑契约，与
`validate_event` 的纯标准库判断互为独立拦截路径：schema 管形状，运行期管命名细则与冲突语义。
