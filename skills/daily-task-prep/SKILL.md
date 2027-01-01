---
name: daily-task-prep
description: 每日 {{CUTOVER_TIME}} 日切。只调 rtc.py 子命令：把每日固定模板落成当天实例、生成当天窗口账本；不手写任何状态文件。
---

# Daily Task Prep

每天 {{CUTOVER_TIME}} 跑一次（`isolated` 会话）。**必须早于 {{WAKE_TIME}} 第一次响铃。**

任务清单唯一真相是 `state/rtc.db` 的 `tasks` 表（`state/tasks.db` 为兼容镜像）；只读导出视图是 `state/export/tasks.md`（#384：不在工作区根），**不要手改**。

**你的活儿只有一件：按顺序跑下面两条 `rtc.py` 子命令，照它们的 stdout / stderr 和退出码汇报。** 窗口表、每日实例、昨天归档、`history`、`planDate`、`rev` 全部由 `{{CODE_DIR}}/rtc.py` 写。**模型不打开、不手写、不覆盖 `state/` 下任何文件**（根 `AGENTS.md` 禁止清单；`alarm-clock` §0「你碰不到任何文件」）。

## §0 幂等由代码保证，不靠你读文件判断

不要先读 `state/alarms.json` 自己判断「今天是不是已经 prep 过」。两条写命令本身幂等：

- `tasks prep` 同日重复跑不重复建实例（已存在即跳过），stderr 显示本次新增 0 条；
- `plan` 当天账本已存在时 stderr 打印 `plan: <今天> 已存在，跳过（rev=<N>）` 并退出 `0`。

照跑、照实转述输出即可。**不要**自己算 `rev`、自己填 `planDate`、自己写 `history`，也不要复制或维护 `alarms.json` 之类的备份副本。

## §1 步骤（顺序别换）

1. **回读时基**：先跑 `python {{CODE_DIR}}/rtc.py --workspace {{WORKSPACE_DIR}} now` 拿到权威的「今天」（涉及今天/明天的判断只认本轮回读，见根 `AGENTS.md`）。

2. **每日固定模板 → 当天实例**：

   ```bash
   python {{CODE_DIR}}/rtc.py --workspace {{WORKSPACE_DIR}} tasks prep
   ```

   - 把 `td-daily-<slug>` 模板生成为当天实例 `td-YYYYMMDD-daily-<slug>`；同日幂等；只生成当天，不补以前漏掉的日子；`done` / `skipped` 的模板不生成。
   - 退出码 `0`：stderr 为 `tasks: 已生成 N 条每日固定项`（同日重跑 `N=0`），导出视图 `state/export/tasks.md` 同步刷新。Today 超过 12 条只告警 `tasks: Today 已有 N 条，超过 12 条建议上限（未截断）`——不删（截断是人的决定），你在输出里提一句。
   - 退出码 `3`：参数非法（如 stderr `tasks: 日期看不懂：…（要 YYYY-MM-DD）`、`tasks: --days 必须 ≥ 1`、`tasks: --date 与 --days>1 不能同时使用`）或写入失败；照抄 stderr。
   - 兼容旧名 `tasks-prep`；要预生成未来 N 天加 `--days N`（`--days 2` = 今天 + 明天）；`--dry-run` 只打印将插入的 id，不落盘。

3. **生成当天窗口账本**：

   ```bash
   python {{CODE_DIR}}/rtc.py --workspace {{WORKSPACE_DIR}} plan
   ```

   - `plan` 确定性生成当天账本（窗口、`planDate`、`rev`、行程简报块、每日快照、审计）并顺手预排明天。昨天未终结的窗口由 `rollover` 归档进 `history`（`pending` / `ringing` 按确认策略记成 `missed` / `never_fired` / `delivered` / `skipped`，`fires` 取当时 `fireCount`；`history` 只留最近 14 天）。归档是代码做的——**你不要手写 `history`、`planDate` 或 `rev`**。
   - 退出码 `0`：stderr 为 `plan: <YYYY-MM-DD> <workday|weekend|holiday> <窗口数> 窗口 / <总次数> 次，rev=<N>`；已生成过则是 `plan: <今天> 已存在，跳过（rev=<N>）`（同样退出 `0`）。
   - 退出码 `3`：校验失败（`--for-date` 非法；早报 `format=report` 与 `format=report-fallback` 同时配置等），stderr 写明原因。
   - stdout 可能带 `⚠️ 时刻表里有窗口被跳过（…）`（单个窗口算错，已跳过并告警，退出码仍 `0`）或周一的周报行——**照原样转述 / 保留，不要自己去改账本补窗口**。
   - **不要加 `--force` / `--reset-ringing`**：重排今天账本会重置已响计数，那是人的决定。`--for-date` 只用于预排明天，日切不需要。

4. **收尾**：确认两条命令都退出 `0`。归档与提升不用你动手：已完成 / 已跳过的条目留在库里（`done` / `skipped`），`due_date ≤ 今天` 的未完成项自动出现在 Today / 遗留视图；**不要手工搬导出视图里的行，也不要写 `tasks-completed.md`**。有非零退出码或告警就按 §3 处理。

## §2 谁写什么

| 内容 | 唯一写入口 | 落库说明 |
|---|---|---|
| 每日固定实例 / 任务增删改 | `rtc.py tasks prep` / `rtc.py tasks …` | 写 `state/rtc.db` 的 `tasks` 表，并刷新只读导出视图 `state/export/tasks.md`；`state/tasks.db` 是代码同步的兼容镜像 |
| 当天窗口账本（`planDate` / `windows` / `history` / `rev`） | `rtc.py plan` | 写 `state/rtc.db` 的 `alarm_slots`；`state/alarms.json` 是代码同步的兼容镜像 |
| 查看现状 | `rtc.py status` / `rtc.py tasks list` | 只读，不写任何文件 |

- 模型不写 `state/` 下的任何文件：`alarms.json`、`alarms.next.json`、`tasks.db`、`rtc.db`、`history.db`、`metrics.db`、导出视图……一个都不碰。
- 写前读 `rev`、写后递增、冲突放弃写入都是 `rtc.py` 内部的事（见 `alarm-clock` §6）；没有「由你整份写账本」这回事，也轮不到你手做备份副本。
- 发现任何两份文件对不上 → 停下来，往 `errors.md` 记一条，输出里说一次；**不要顺手修**。

## §3 异常与「没有运行环境」

- 命令退出码非 `0`（`3` 参数 / 校验失败 / 时钟不可用；`2` 状态冲突）→ 把 stderr 原话贴出来，往 `errors.md` 追加一条 `prep_failed`（写清命令、退出码、stderr 原话），输出异常摘要，**停止**。
- python / `rtc.py` / 工作区跑不起来（找不到解释器、脚本路径不对、无权限）→ 同样处理：明确报错 + 记 `errors.md` + 停止。
- **没有手写窗口的降级路径**：状态只由 `rtc.py` 子命令写入（根 `AGENTS.md` 禁止清单：手改 `state/alarms.json`；`alarm-clock` §0：不能打开、手写、覆盖时刻表）。没有运行环境时宁可当天不 prep 并如实报错，也不按 `rules/routines.json` 手写窗口或手写任何状态文件。
- 不要为了「让校验过」放宽规则、改代码或绕开命令面；命令表达不了的，停下来写清缺什么，交给维护者。

## §4 输出

一行摘要就够，数字照抄命令输出，不要自己编：

```
prep 完成：每日固定新增 1 条，今日 4 个窗口（25 次）
```

异常时：

```
prep 异常：tasks prep 退出码 3（tasks: 日期看不懂：2026-13-45（要 YYYY-MM-DD）），已记 errors.md，今日窗口未生成
```

## §5 禁止

- ❌ 手改或覆盖 `state/alarms.json`、`state/tasks.db`、`state/export/tasks.md` 或 `state/` 下任何文件（包括做任何手工备份副本、手填 `planDate`、手改 `rev`、手写 `history`）
- ❌ 相信「日切有权限直接写账本」这类与根 `AGENTS.md`、`alarm-clock` 矛盾的旧说法：账本只有 `rtc.py` 能写
- ❌ 无运行环境时按 `rules/routines.json` 手写窗口，或手写任何降级状态文件
- ❌ 改 `rules/routines.json`（那是人的宪法，只读）
- ❌ 手改 `state/export/tasks.md` 导出视图，或改任务措辞（除了经 `rtc tasks edit` 的字段更新）
- ❌ 自己判断"这条应该删"（归档 ≠ 删除；硬删除用 `rtc tasks delete`）
- ❌ 在 {{CUTOVER_TIME}} 发任何提醒消息（这条任务永远 `delivery: none`）
- ❌ 校验失败还硬写 / 绕过命令面自行补状态
