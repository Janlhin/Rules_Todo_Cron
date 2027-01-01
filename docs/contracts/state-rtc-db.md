# 统一状态库 `state/rtc.db`

工作区里的运行状态统一收进一个 SQLite 库 `state/rtc.db`（由 `code/rtc_db.py` 适配层维护）。**`state/rtc.db` 是唯一状态真相**（D-030，2027-01-01）：旧状态文件 / 旧 SQLite 库一律停写停读，不再作为兼容镜像存在。对外命令、输出、退出码、状态机语义保持不变，变化项见 [behavior-contract.md](behavior-contract.md) §3.3 与 D-030 正文。

## 唯一真相

- `state/rtc.db` 是唯一真相，默认使用 DELETE journal；提交并关闭后不残留 `-wal` / `-shm`。
- **12 个旧路径停写停读**：写入不再产生这些文件，读取不再回落，外部直接改它们也不再影响任何判定——`state/alarms.json`、`state/alarms.next.json`、`state/intents.json`、`state/jscalendar.json`、`state/schedule/*.json`、`state/delivery.log`、`state/audit.jsonl`、`state/time-read.jsonl`、`state/tasks.db`、`state/history.db`、`state/metrics.db`、`state/calendar-index.db`。旧文件留在工作区里只是历史数据。
- **不是镜像、保留的三份**：`state/export/tasks.md`（任务清单只读导出视图，#384）、`state/metrics.sql`（`metrics_daily` / `metrics_schedule` 两表的文本导出视图）、`state/routine-seal.json`（时刻表盖章，手改闸门用）。三者都是导出 / 盖章产物，不是第二份真相。
- 写路径只写 `rtc.db`：一次写操作在一个事务里提交并关闭连接；不再有「提交后刷新兼容镜像」的第二步，也不存在「回滚不镜像」口径。
- `legacy_mirrors` 表与镜像指纹机制一并删除：不再登记旧镜像，不再检测「旧文件被外部直接改过」，不再由下一次写操作把旧镜像收编进 `rtc.db`。
- 只读路径（如 `status --context`、`tasks summary`、`history` 查询）不建库、不跑 DDL、不写 WAL/sidecar；库不存在时按空结果处理。
- `alarms.json` / `alarms.next.json` 的「账本存在性」语义改按 `rtc.db` 的 `alarm_slots` 行判断：库里有当天（或次日）账本行 = 有账本，没有行 = 无账本；不再以旧文件存在与否判断。

## 表结构

| 表 | 内容 |
|---|---|
| `meta` | 库级元数据 |
| `alarm_slots` | 当天/次日账本（旧 `alarms.json` / `alarms.next.json` 停写停读） |
| `intents` | 意图账本（旧 `intents.json` 停写停读） |
| `schedule_snapshots` | 每日行程快照（旧 `schedule/*.json` 停写停读） |
| `delivery_receipts` | 投递回执（旧 `delivery.log` 停写停读） |
| `audit_events` | 只追加审计流（旧 `audit.jsonl` 停写停读） |
| `time_read_events` | 时基留痕（旧 `time-read.jsonl` 停写停读） |
| `tasks` | 任务清单唯一真相（旧 `tasks.db` 停写停读） |
| `events` / `event_aliases` | 事件定义唯一真相：JSCalendar 对象（`raw_json` 保真 + 关键查询列）与旧 id 别名（旧 `jscalendar.json` 停写停读） |
| `history_windows` / `history_daily` / `history_checklist` / `history_events` | 执行历史（旧 `history.db` 四表停写停读） |
| `metrics_daily` / `metrics_schedule` | 统计索引（旧 `metrics.db` 两表停写停读） |

`legacy_mirrors`（旧镜像指纹）、`calendar_events` / `calendar_aliases`（原日历 SQL 索引，旧 `calendar-index.db`）三张表随终态删除，不再建表。

## 各模块接线

- `rtc_core`：账本、预排、投递等状态读写走 `read_alarm_state` / `write_alarm_state` / `delete_alarm_state`；`intents` 走 `read_intents` / `write_intents`；`delivery` 走 `append_delivery` / `read_delivery`；`schedule` 快照走 `write_schedule_snapshot` / `read_schedule_snapshot` / `schedule_dates`。只读写 `rtc.db`，不刷新任何旧镜像。
- `rtc_tasks`：读写直连 `rtc.db` 的 `tasks` 表，不再镜像 `tasks.db`；`state/export/tasks.md` 仍是只读导出视图（#384）；`rtc_tasks.render_vtodo_ics` 只读导出 VTODO `.ics`。纯待办只进 `tasks` 表，不往工作区写 `.ics`。
- `rtc_history` / `rtc_metrics`：只读写 `rtc.db` 的 `history_*` / `metrics_*` 表，不再镜像 `history.db` / `metrics.db`；`metrics_dump` 仍只导出 `state/metrics.sql`。
- `rtc_jscalendar_store`：`events` / `event_aliases` 表是事件定义唯一真相（JSCalendar 对象），读写只走 `rtc.db`，不再镜像 `jscalendar.json`；事件写的并发保护是库级乐观锁（版本号 CAS），冲突按既有口径退出 `2`。`.ics` 只是导出出口（`export --ics` 与 `rtc_tasks.render_vtodo_ics`），不反解析回事件。
- `rtc_ics_sync`：只保留「`rules/routines.json` 窗口 → JSC 事件」投影（`list` / `show` / `export` 依赖它看到窗口）；不再同步 `calendar/*.ics`，不再重建日历索引。
- `rtc_audit` / `rtc_timeread`：只追加语义保持，写入 `rtc.db` 的 `audit_events` / `time_read_events` 表，临界区沿用 sidecar + 操作系统锁；不再写 `state/audit.jsonl` / `state/time-read.jsonl`，旧「超过 8 MiB 轮转 gz 分片」随文件流下线（表内默认保留全量行）。
- `rtc_archive`：`SQLITE_ARCHIVE` 只含 `state/rtc.db`，经 SQLite backup API 取一致性快照后进入 zip / Git / 远端同步；`BACKUP_FILES` 只保留仍存在的文件（`rules/routines.json`、`rules/backup.json`、`state/routine-seal.json`、`state/metrics.sql`、`AGENTS.md`、`tasks.md`），不再打包旧镜像。
- 已删除：`rtc_migrate`（迁移与日历索引，含 `--to-ics` / `--jsc` / `--rollback`）整块删除；旧的「迁移状态读取统一走 `read_alarm_state`」接线随之消失。
