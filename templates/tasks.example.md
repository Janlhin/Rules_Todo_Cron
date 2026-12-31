# tasks.example.md — 导出视图参考模板

> 参考模板，**不再部署到工作区根**（#384）：导出视图由 `rtc tasks export` 生成到只读缓存
> `state/export/tasks.md`（写完置只读），不再放工作区根。
> 任务唯一真相在任务库（`state/rtc.db` 的 `tasks` 表 / `state/tasks.db` 兼容镜像），
> 增删改走 `rtc tasks` 命令，手改导出视图不会回写库。机器可读契约见 `contract/task.schema.json`。

---

## Today

### principal

- [ ] td-{{DATE_COMPACT}}-{{TIME_COMPACT}}-example-a 示例任务 A

### assistant

- [ ] td-{{DATE_COMPACT}}-{{TIME_COMPACT}}-example-b 示例任务 B

---

## 每日固定

> 模板区：这里只放「每天都要做」的固定项，不要直接执行。日切会把它们生成到
> Today 的 `### 每日固定` 子区；当天勾掉后，次日重新生成一条干净的 `[ ]`。

- [ ] td-daily-example-daily 示例：每天固定做的一件事

---

## 待安排（有日期）

- [ ] td-{{DATE_COMPACT}}-{{TIME_COMPACT}}-example-c 示例任务 C（截止 {{DATE_DUE}}）

---

## 待安排（没日期）

- [ ] td-{{DATE_COMPACT}}-example-d 示例任务 D（无约定时刻，省略 HHMM）

---

## 规则

**符号只有三种**

| 符号 | 含义 |
|---|---|
| `- [ ]` | 没做 |
| `- [x]` | 做完了，同行末尾补 `✅ HH:MM` |
| `- [~]` | 不做了 / 推迟 / 过期没做，末尾补原因 |

**ID 格式**：`td-YYYYMMDD-HHMM-slug`

- `YYYYMMDD-HHMM` 是这条任务**约定的执行时刻**（本地 24 小时制）
- **没有约定时刻 → 省略 `HHMM`**，写成 `td-YYYYMMDD-slug`；此时日期取创建日
- **每日固定模板 → `td-daily-slug`**，放在 `## 每日固定`；日切生成本日实例
  `td-YYYYMMDD-daily-slug`，不写进模板区
- `slug` 只用小写字母、数字、连字符；空格是 ID 与正文的分隔符
- `0000` 不许用来表示「没时刻」——那是省略 `HHMM` 的变体
- ID 只是稳定引用，**不参与任何运行时逻辑**（不建 cron、不做匹配）

**截止日期**：正文末尾 `（截止 YYYY-MM-DD）`。没有就不写。

**分区怎么用**

- `Today`：今天真的要动的，上限 12 条
- `待安排（有日期）`：到了那天由日切提升进 Today
- `待安排（没日期）`：想做但没排期
- 分区管「什么时候做」，符号管「做没做」—— **不建「已完成」分节**

**谁能改**：主会话、`daily-task-manager`、日切。提醒与播报技能**只读**。

**归档**：完成 / 跳过的条目保留在 `state/tasks.db`（`done` / `skipped`），不进导出视图（`state/export/tasks.md`）；不要手工搬行或另写 `tasks-completed.md`。
