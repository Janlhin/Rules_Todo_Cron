# 统一状态库 `state/rtc.db`

从本版本起，工作区里的运行状态统一收进一个 SQLite 库 `state/rtc.db`（由 `code/rtc_db.py` 适配层维护）。对外命令、输出、退出码、状态机语义保持不变；旧文件/旧 SQLite 库继续保留为兼容镜像，供旧脚本和旧测试直接读取。

## 唯一真相与兼容镜像

- `state/rtc.db` 是唯一真相，默认使用 DELETE journal；提交并关闭后不残留 `-wal` / `-shm`。
- 旧路径继续生成并同步，但不是权威来源：`state/alarms.json`、`state/alarms.next.json`、`state/intents.json`、`state/jscalendar.json`、`state/delivery.log`、`state/audit.jsonl`、`state/time-read.jsonl`、`state/schedule/*.json`、`state/tasks.db`、`state/history.db`、`state/metrics.db`、`state/calendar-index.db`。`state/metrics.sql` 仍是从 metrics 两表导出的文本视图。
- 写路径先写 `rtc.db`，事务提交并关闭连接后再刷新兼容镜像；回滚不镜像。
- `meta` + `legacy_mirrors` 记录每个旧镜像的指纹。读路径发现镜像未变时读 `rtc.db`；发现旧文件/旧库被外部直接改过时，本次按旧镜像读且不回写，下一次写操作再把旧镜像收编进 `rtc.db`。
- 只读路径（如 `status --context`、`tasks summary`、`history` 查询）不建库、不跑 DDL、不写 WAL/sidecar；两边库都不存在时按空结果处理。
- 只读打开 / 读取失败必须与「账本不存在」区分：`connect(write=False)` 只在库文件不存在时返回 `None`，其余 `sqlite3.Error` 抛 `StateDbUnavailable`；`read_jsc_store` 同口径抛错，`load_store(strict=True)` 仅在确认库与镜像都没有账本数据时才从空信封起步，`events` 行、`jsc_initialized` 标记或镜像在位时任何读失败一律拒绝写入（非 0 退出），绝不按空基线覆盖 `events` 表（#433）。
- `alarms.json` / `alarms.next.json` 的“存在性”仍以旧镜像文件为准：旧测试通过删除镜像模拟“无账本”，此时读路径按不存在处理。

## 表结构

| 表 | 内容 |
|---|---|
| `meta` | 库级元数据 |
| `legacy_mirrors` | 旧镜像路径与指纹（用于检测外部直改） |
| `alarm_slots` | 当天/次日账本（原 `alarms.json` / `alarms.next.json`） |
| `intents` | 意图账本（原 `intents.json`） |
| `schedule_snapshots` | 每日行程快照（原 `schedule/*.json`） |
| `delivery_receipts` | 投递回执（原 `delivery.log`） |
| `audit_events` | 只追加审计流（原 `audit.jsonl`） |
| `time_read_events` | 时基留痕（原 `time-read.jsonl`） |
| `tasks` | 任务清单（原 `tasks.db`） |
| `events` / `event_aliases` | L2 事件定义，JSCalendar 对象（`raw_json` 保真 + 关键查询列）与旧 id 别名；原 `jscalendar.json` 为镜像 |
| `history_windows` / `history_daily` / `history_checklist` / `history_events` | 执行历史（原 `history.db` 四表） |
| `metrics_daily` / `metrics_schedule` | 统计索引（原 `metrics.db` 两表） |
| `calendar_events` / `calendar_aliases` | 日历 SQL 索引（原 `calendar-index.db`） |

## 各模块接线

- `rtc_core`：账本、预排、投递等状态读写走 `read_alarm_state` / `write_alarm_state` / `delete_alarm_state`；`intents` 走 `read_intents` / `write_intents`；`delivery` 走 `append_delivery` / `read_delivery`；`schedule` 快照走 `write_schedule_snapshot` / `read_schedule_snapshot` / `schedule_dates`。
- `rtc_tasks`：读写分别走 `tasks_read_connection` / `tasks_write_connection`，提交关闭后 `mirror_tasks`；`state/export/tasks.md` 仍是只读导出视图（#384）。纯待办只进 `tasks` 表，不写 ICS。
- `rtc_history` / `rtc_metrics`：按统一表名或旧表名读取，写后镜像回 `history.db` / `metrics.db`；`metrics_dump` 只导出 metrics 两表。
- `rtc_jscalendar_store`：`events` 表是 JSCalendar 对象真相，写后镜像回 `jscalendar.json`；ICS 导出仍由 `export` 按需生成，是出口不是内部真相。
- `rtc_migrate` 的日历索引部分（原 `rtc_calindex`，已并入）：读写走 `calendar_*_connection`，重建后镜像回 `calendar-index.db`；删除索引后可从 JSC 账本重建。
- `rtc_audit` / `rtc_timeread`：保留原有 sidecar + OS 锁与只追加语义，临界区内写入统一库并同步兼容镜像；仅当前工作区的 `state/audit.jsonl` / `state/time-read.jsonl` 路由到统一库，任意临时文件仍直读。
- `rtc_archive`：`SQLITE_ARCHIVE` 纳入 `state/rtc.db`，与旧 SQLite 库一样经 SQLite backup API 取一致性快照后进入 zip / Git / 远端同步；`BACKUP_FILES` 同时保留旧兼容镜像。
- `rtc_migrate`：迁移状态读取统一走 `read_alarm_state`。

## 兼容性约束

- 旧测试断言不变：旧测试会直接连接 `history.db` / `metrics.db` / `tasks.db`、直接读写旧 JSON/JSONL、断言 `calendar-index.db` 的存在与回滚行为，因此旧路径必须继续作为兼容镜像存在。
- 首次写时由 `prepare_write()` 把已有旧账本导入 `rtc.db` 并记录镜像指纹。
- 发现旧镜像损坏时，按原有口径处理（坏 JSON 给出原有诊断/退出码，不覆盖原文）。