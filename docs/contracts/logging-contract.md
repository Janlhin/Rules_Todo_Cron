# 只追加日志契约（`audit.jsonl` / `time-read.jsonl` / `delivery.log`）

> 机器可读形状见 [contract/log.schema.json](../../contract/log.schema.json)；本文是同一份契约的
> 人类可读渲染。改一处必须改另一处，两者由 `code/tests/test_log_contract.py` 钉住。

## 1. 覆盖的三条流

| 组件名 | 文件 | 用途 | 写入路径 |
|---|---|---|---|
| `audit` | `state/audit.jsonl` | 事件溯源审计流：谁在哪个子命令把哪个目标从旧值改成新值 | `rtc_audit.record` |
| `time-read` | `state/time-read.jsonl` | 时基回读留痕：本轮判断依据的时刻、来源、偏差、触发者（#208） | `rtc_timeread.record` |
| `delivery` | `state/delivery.log` | 投递回执：宿主投完一条后补一行结果 | `rtc_core.record_delivery` |

三条流都是**只追加流水账**，不是账本本体。运行状态真相统一收在 `state/rtc.db`（口径见
`docs/state-rtc-db.md`）；「何时响」的配置真相是 `rules/routines.json`。日志流用于事后追溯、按时点回放与对账。

## 2. 物理口径（三条流一致）

- **JSON Lines**：一行一个 JSON 对象；UTF-8、**无 BOM**；不写 pretty JSON、不写多行对象。
- **只追加**：模块只暴露追加与读取，没有重写 / 删除 / 截断接口；既有行落盘后字节不变。
- **原子单行**：持 sidecar 互斥锁后，单次 `O_APPEND` 写完整行 + 换行 + `fsync`；
  多进程并发不允许半截行或撕裂缝。
- **失败不阻断**：写日志失败只打 stderr 一行，绝不冒泡成 Traceback、不影响主操作——
  日志不参与判定。delivery 写失败由网关逐路隔离（`rtc_gateway` 逐路 try/except），
  不中断后续渠道。
- **读取容错**：缺文件、坏行、半行、非对象一律跳过，读取侧不崩；严格结构判定走
  [`logs verify`](#5-校验入口)。

## 3. v1 统一信封

新写入一律 `schemaVersion=1`。信封字段与 OpenTelemetry 日志数据模型同构，但**不引入**
OTel SDK 或任何第三方依赖：

| 信封字段 | 类型 | OTel 对应 | 含义 |
|---|---|---|---|
| `schemaVersion` | integer 常量 `1` | — | 契约版本 |
| `id` | string 非空 | — | 本流内稳定记录身份，供重复 id / 顺序校验 |
| `timestamp` | string | `Timestamp` | RFC 3339 偏移 + 可选 RFC 9557 IANA 时区注解 |
| `severityText` | enum | `SeverityText` | `TRACE` / `DEBUG` / `INFO` / `WARN` / `ERROR` / `FATAL` |
| `severityNumber` | integer 1–24 | `SeverityNumber` | 与 `severityText` 一一对应 |
| `body` | string | `Body` | 人读事件名 / 摘要 |
| `component` | enum | `Resource` / `Scope` | 来源组件（上表三选一） |
| `attributes` | object | `Attributes` | 流内域字段，见 §4 映射 |

### 3.1 时间戳

- 形状：`2026-12-21T08:00:00+08:00[Asia/Shanghai]`——墙钟 + UTC 偏移 + `[IANA 名]`
  注解；UTC 可用 `Z` 形式。
- **单向渲染**复用 `rtc_jscalendar.format_rfc9557`（含 DST 空档 / 重复段显式拒绝）；
  拿不到 IANA 时区名（旧 `tzOffset` 固定偏移回退链）时退化为 RFC 3339 偏移形式，
  读取端照常解析。
- **读取兼容**：解析时先剥掉尾部 `[IANA]` 注解，再交标准库 `datetime.fromisoformat`；
  旧格式的裸 ISO 时间戳同样可解析。
- 写入侧不接受朴素时刻（无偏移）；不静默补本机时区。

### 3.2 严重级别映射

| 级别 | severityText | severityNumber | 适用 |
|---|---|---|---|
| INFO | `INFO` | 9 | 审计记录；`rtc_now` / `system_date` 时基记录；`result=ok` 回执 |
| WARN | `WARN` | 13 | `context_inferred` 违规时基记录 |
| ERROR | `ERROR` | 17 | `result=fail` 回执 |

## 4. 域字段映射（旧顶层键 ↔ `attributes`）

域字段权威落点在 `attributes`。为兼容既有读取路径，v1 行同时把域字段投影到旧顶层键；
schema 只约束信封，旧顶层投影键不属于契约形状。

### 4.1 `audit`

| `attributes` 键 | 旧顶层键 | 含义 |
|---|---|---|
| `target` | `target` | 逻辑作用对象（窗口 id；账本级事件用 `"-"`），不记绝对路径 |
| `actor` | `actor` | `program` / `user` / `model` |
| `source` | `source` | 哪个子命令（可带子路径） |
| `old` | `old` | 变更前关键值（快照 / 窗口定义） |
| `new` | `new` | 变更后关键值 |
| `reason` | `reason` | 可空备注；不写投递正文与个人信息 |

`body` = 旧 `action`；`timestamp` 别名旧 `ts`。

### 4.2 `time-read`

| `attributes` 键 | 旧顶层键 | 含义 |
|---|---|---|
| `source` | `source` | `rtc_now` / `system_date` / `context_inferred` |
| `value` | `value` | 本次判断依据的时刻（ISO 8601） |
| `stale_ms` | `stale_ms` | 与权威时刻偏差毫秒数；`context_inferred` 必须非零 |
| `caller` | `caller` | `early-report` / `follow-up` / `evening-report` / `ad-hoc` |

`timestamp` 别名旧 `at`。

### 4.3 `delivery`

| `attributes` 键 | 旧顶层键 | 含义 |
|---|---|---|
| `window` | `window` | 窗口 id（未知写 `-`） |
| `target` | `target` | 渠道 / 设备 |
| `result` | `result` | `ok` / `fail` |
| `error` | `error` | 失败原因（可空） |

`body` = `delivery.<result>`；`timestamp` 别名旧 `at`。

## 5. 校验入口

```bash
# 三条流全校验（只读）
python code/rtc.py --workspace <工作区> logs verify

# 只校验一条流
python code/rtc.py --workspace <工作区> logs verify --stream audit
```

校验项：

- **BOM / 编码**：UTF-8 无 BOM、可解码；
- **半行 / 坏行**：非法 JSON、非对象逐行报告；
- **信封**：v1 行必填字段齐全；`severityNumber` 与 `severityText` 匹配；`component` 合法；
- **时间戳**：形状合法且可解析；
- **重复 id**：同一流内 `id` 不得重复；
- **顺序**：`timestamp` 不得早于上一条（倒挂报告）。

退出码：无缺陷 `0`；有缺陷 `1`，缺陷逐条打到 stderr。旧格式行只计数、不判缺陷；
其时间戳若形状非法仍会报告。

## 6. 向后兼容口径

- **旧行不重写、不删除**：历史 `state/audit.jsonl` / `time-read.jsonl` / `delivery.log`
  里的旧格式行原样保留；迁移不做批量回填。
- **读取归一化**：读取端把旧行补出信封视角（`schemaVersion` 仅表示归一化结果，磁盘字节不变），
  既有代码按旧顶层键取值的路径不受影响。
- **坏行容忍**：读取侧跳过坏行 / 半行，不把整份日志判坏；需要严格判定时用 `logs verify`。
- **新写入一律 v1**：三条写入路径产出的都是统一信封记录。

## 7. 轮转 / 保留策略（暂未实现）

本批**不做**日志轮转、压缩与保留期管理：不按天 / 大小切分，不建可回放索引，不自动归档。
三条流随 `history.db` / 快照一起进本地 Git 镜像与周度 zip 冷备（见 `docs/troubleshooting.md`）。
后续若实现轮转，必须保留追加语义与可回放索引，并在本文档补口径。

## 8. 边界与非目标

- 不引入 OpenTelemetry SDK 或任何第三方依赖；只借用其字段命名与级别语义。
- 不用 JSONL 替代 `history.db` 的查询 / 事务 / 唯一约束；不把 JSONL 当配置格式。
- `state/wake-calls.jsonl`（#94 唤醒元数据）是另一条旁路流，不在本契约覆盖范围。
- 日志不含个人信息、绝对路径、token；`target` / `window` 只用逻辑 id。
