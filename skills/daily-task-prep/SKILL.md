---
name: daily-task-prep
description: 每日 {{CUTOVER_TIME}} 日切。归档昨天完成项、把到期任务提升到今天、按时刻表重生成当天的窗口表。
---

# Daily Task Prep

每天 {{CUTOVER_TIME}} 跑一次（`isolated` 会话）。**必须早于 {{WAKE_TIME}} 第一次响铃。**

任务清单以 `state/rtc.db` 的 `tasks` 表为唯一真相（`state/tasks.db` 为兼容镜像）；只读导出视图是 `state/export/tasks.md`（#384：不在工作区根），**不要手改**。

## §0 幂等

先读 `state/alarms.json`。如果 `planDate` 已经是今天，且 `generatedBy` 是 `daily-task-prep`：

**直接输出 `已 prep 过，跳过`，什么都不改。** 跑两次不能生成两套窗口。

## §1 步骤（顺序别换）

1. 判今天日期类型（`rules/routines.json` 的 `dateTypes`）
2. **归档**：已完成 / 已跳过的条目保留在库里（状态 `done` / `skipped`），本来就不进 Today 视图；**不要再手工搬导出视图里的行、也不再写 `tasks-completed.md`**。
3. **提升到期**：库里 `due_date ≤ 今天` 的未完成项会自动出现在 Today / 遗留视图，无需手工移动；同一天重复跑幂等。
3.5 **每日固定**：跑 `python {{CODE_DIR}}/rtc.py --workspace {{WORKSPACE_DIR}} tasks prep`（兼容旧名 `tasks-prep`）。它把 `td-daily-slug` 模板生成为今天实例 `td-YYYYMMDD-daily-slug`；同一天重复跑幂等，已有实例不重复建。只生成当天，不补以前漏掉的日子。
4. **清理 Today**：`Today` 超过 12 条就保持原样不删（截断是人的决定，不是你的），但在输出里提一句
5. **生成窗口**：优先调用 `code/rtc.py plan`（确定性、幂等）；没有运行环境时才按 `rules/routines.json` 的窗口配置手写 {{WINDOW_COUNT}} 个窗口，`planDate` = 今天，`rev + 1`
6. **校验**：窗口数 = {{WINDOW_COUNT}}、`expectFires` 合计 = {{EXPECTED_FIRES}}、每个 `start/end` 都带 `{{TZ_OFFSET}}`
7. 校验不过 → **不写 alarms.json**，往 `errors.md` 记一条 `prep_validation_failed`，输出告警

## §2 写回

| 文件 | 写什么 |
|---|---|
| `state/tasks.db` | 任务库兼容镜像（唯一真相在 `state/rtc.db` 的 `tasks` 表）；增删改、完成/撤销、每日实例化都走 `rtc tasks` 命令 |
| `state/export/tasks.md` | 只读导出视图（缓存），由命令每次写库后重新生成并置只读；**不要手改**，手改不会回写库；工作区根不再放 `tasks.md` |
| `state/alarms.json` | 整份重写（你是唯一有这个权限的角色） |

写 `{{STATE_DIR}}/alarms.json` 前把旧文件复制成 `alarms.json.bak`（覆盖式，只留一份）。写坏了还能回退。

## §3 昨天的窗口怎么办

昨天遗留的 `pending` / `ringing`：

- 压进 `history`，`state: "missed"`，`fires` = 当时的 `fireCount`
- `history` 只留最近 14 天，更早的丢掉

`history` 是你唯一的趋势数据来源，别写成空数组。

## §4 输出

一行摘要就够，不要写小作文：

```
prep 完成：归档 3 条，提升 1 条，今日 {{WINDOW_COUNT}} 个窗口（{{EXPECTED_FIRES}} 次）
```

异常时：

```
prep 异常：窗口数 3（期望 4），未写入 alarms.json，已记 errors
```

## §5 禁止

- ❌ 改 `rules/routines.json`（那是人的宪法，只读）
- ❌ 手改 `state/export/tasks.md` 导出视图，或改任务措辞（除了经 `rtc tasks edit` 的字段更新）
- ❌ 自己判断"这条应该删"（归档 ≠ 删除；硬删除用 `rtc tasks delete`）
- ❌ 在 {{CUTOVER_TIME}} 发任何提醒消息（这条任务永远 `delivery: none`）
- ❌ 校验失败还硬写
