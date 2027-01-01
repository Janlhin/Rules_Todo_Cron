# TASKS

任务队列。字段：编号 · 状态 · 问题 · 方法 · 完成判据（命令 + 期望退出码）· 创建时间 · 完成时间。

状态取值：`todo` / `doing` / `done` / `blocked`。**已决条目保留，不删除。**

---

## 门禁与质量

| 编号 | 状态 | 问题 | 方法 | 完成判据 | 创建 | 完成 |
|---|---|---|---|---|---|---|
| T-001 | done | 仓库没有 Lint / 类型 / 覆盖率门禁，缺陷只能靠人工 review | 接入 `ruff`（Lint + 格式）与 `mypy`，`verify.ps1` 聚合，CI 执行 | `pwsh -File scripts/verify.ps1` → 0 | 2026-11-16 | 2026-11-16 |
| T-002 | done | 覆盖率无阈值，测试只增不减的假设没有任何机器判据 | 用 `coverage.py` 测基线并接入 `verify`；2026-11-20 实测 82% / 分支 76% 后上调到目标值 | `pwsh -File scripts/check-coverage.ps1 -Python <venv>` → 0（语句 80 / 分支 70 双判定） | 2026-11-16 | 2026-11-20 |
| T-003 | done | 总覆盖率已达标，但局部有空洞（`rtc_plan.py` 0%、`rtc_once.py` 62%），总数字把它们盖住了 | 按模块逐个补边界用例，先补 `rtc_once` 的 plan/due 互斥路径，再给 `rtc_plan` 补入口用例 | `python -m coverage report --include="code/rtc_plan.py" --fail-under=70` → 0（实测 100%）；`python -m coverage report --include="code/rtc_once.py" --fail-under=70` → 0（实测 93%） | 2026-11-16 | 2026-11-27 |
| T-004 | done | `mypy` 尚未收紧到 `--strict` | 分批补注解、消 `Any`，每批一个独立提交（共 8 批：`rtc_ics` / `rtc_report` / `rtc_archive` / `rtc_history` / `rtc_metrics` / `install.py` / `rtc_brief` / `rtc_core`）；收完后把 `strict = true` 从 overrides 提到 `[tool.mypy]` 顶层 | `python -m mypy --strict code install.py` → 0 | 2026-11-16 | 2026-11-21 |
| T-005 | done | 仓库内没有死代码检查，删了函数没人发现还有调用方 | 接入 `vulture`，置信度取 60（80 会放过真正的死函数），测试目录排除、`row_factory` 这类动态属性忽略；接入 `verify` 静态段与 CI | `python -m vulture code install.py --min-confidence 60 --ignore-names row_factory --exclude code/tests` → 0 | 2026-11-16 | 2026-11-20 |
| T-009 | done | 重复代码没有度量（目标 < 3%），同类逻辑散在多个模块里只能靠人眼发现 | 评估 `jscpd`（Node）与 `pylint` 重复块报告两条路，选定 `pylint duplicate-code`（同 pip 生态，不引入 Node），接入 `verify` 静态段与 CI（见 D-026） | 仓库唯一验收入口 → 0（实测 0.547% < 3%，最小相似行数 4） | 2026-11-20 | 2026-12-29 |
| T-006 | done | 文档里的命令片段没有被实际执行过，写错了没人发现 | 人工抽取 30 份 Markdown 的 79 条命令，在隔离工作区逐条实跑并记录退出码（实测留痕 `docs/verification-2026-11-16.md` 已于 docs 重组移出工作树，git 历史可取回） | 每条命令退出码符合预期，0 条失败 | 2026-11-16 | 2026-11-16 |
| T-006b | done | 上面是人工一次性验证，没有机器判据——下次文档改错不会有人跑 | 写 `scripts/verify-docs.ps1`：抽代码块里的 `rtc.py` 命令比对真实子命令/参数，再在临时工作区跑一条链路；已接入 `verify.ps1` | `pwsh -File scripts/verify-docs.ps1` → 0（故意写错子命令/参数 → 1） | 2026-11-16 | 2026-11-16 |
| T-007 | done | 文档断链无门禁 | 接入 `scripts/check-doc-links.ps1`，覆盖全部 `.md` 的相对链接与标题锚点（页内 `#锚点` 与 `文件.md#锚点`，GitHub slug 规则） | `pwsh -File scripts/check-doc-links.ps1` → 0 | 2026-11-16 | 2026-11-16 |
| T-008 | done | README 里残留了合并冲突标记，所有门禁都没拦住 | 新增 `scripts/check-conflict-markers.ps1`（`git grep` 三个形态），接入 `verify.ps1` 静态段 | `pwsh -File scripts/check-conflict-markers.ps1` → 0；故意写入 `>>>>>>> origin/main` → 1 | 2026-11-20 | 2026-11-20 |

## 功能与修复

| 编号 | 状态 | 问题 | 方法 | 完成判据 | 创建 | 完成 |
|---|---|---|---|---|---|---|
| T-010 | done | `rtc.py` 2788 行、8 个领域挤在一个文件，改一处容易误伤另一处 | 拆成 `rtc_core` / `rtc_archive` / `rtc_metrics` / `rtc_brief`，`rtc.py` 退成单命名空间薄壳（见 D-008），命令面零变化 | 149 条测试一条不改全绿；拆前/拆后 6 条命令输出逐字节一致；`rtc.py` 44 行 | 2026-11-16 | 2026-11-16 |
| T-011 | done | 备份方案只差恢复文档：没有 `docs/RESTORE.md`，也没真删过 `alarms.json` 演练 | 写恢复文档并做一次删除恢复演练 | 隔离临时工作区实跑：`plan --now <ISO>` → 0、`backup --to <dir>` → 0；真删 `state/alarms.json` 后按 `docs/RESTORE.md` 第 1–5 步盖回；`status` / `status --json` / `history --month <当月>` / `schedule --month <当月>` 均 → 0，`planDate` / `rev` / 窗口列表（id、label、state、fireCount、expectFires）/ 文件指纹与备份时刻一致（实跑记录见 `docs/RESTORE.md` 6.1） | 2026-11-16 | 2026-11-27 |
| T-012 | done | 外部审计提出的锁实现（持久 sidecar + 操作系统持锁）尚未合并与实机验证 | 先停旧写手，再按两套锁协议不可重叠的前提合并并实测 | 两个进程并发写同一 `alarms.json`，一成一败且无静默丢写 → 0（2026-12-29 实测：25e507b / 631f2dc 已在 main，旧 mtime 接管入口 `_LOCK_STALE_S` / `_try_acquire_lock` 在 `rtc_core` 内零命中（`rtc_due_wake.py` 另有同名 `_try_acquire_lock`，是复用核心层 sidecar 锁的唤醒互斥，非旧接管协议）；隔离临时工作区双进程同基线并发写，A 退出 0、B 退出 2 `CONFLICT: rev 已变：期望 1，实际 2`，终态 `rev=2` 为 A 完整写入，无静默丢写，sidecar 常驻；回归用例 `code/tests/test_rtc.py` `TestLockOwnership.test_dual_process_concurrent_write_same_alarms_json`） | 2026-11-16 | 2026-12-29 |
| T-013 | done | `status` 不显示备份状态，备份失败只有当天一行 stdout | 增加「上次成功 / 目标盘 / 错误」字段 | `python code/rtc.py --workspace <ws> status --json` 含 `backup` 字段，子键 `at`（上次成功时间）/ `written`（目标盘数）/ `git`（推送状态）/ `errors`（最近错误）→ 0；JSON 子键断言见 `code/tests/test_rtc.py` `TestBrief` | 2026-11-16 | 2026-11-27 |
| T-014 | done | NLU 仍不支持的周期形状：每月最后一个工作日、每年第 N 周的周几、工作日 / 节假日、隔周 / 每两周（需工作日历或 BYSETPOS 定位） | `rtc_rrule` 扩展 `BYSETPOS` 与 `X-RTC-CALENDAR=CN-WORKDAY`（沿用 `rtc_holidays`），`rtc_nlu` 收进隔周 / 每两周、每个工作日、每月最后一个工作日、每年第 N 周的周几；裸「工作日」/「节假日」保留不支持；见 `docs/nlu-l0-l1.md` §3.4/§4 | 上述形状可经入口登记并正确重复响铃；不支持清单见 `docs/nlu-l0-l1.md` §4 | 2026-11-28 | 2026-12-29 |
| T-015 | done | 裸周几 / 月锚点缺时刻时解析器固定默认 09:00，可能不符用户预期 | `ParsedTime.used_default_clock` 只读标记 + `rtc_once.py` / `create --when` stdout 显式提示「未指定时刻，已按默认 09:00」及改写路径；用例覆盖确认 / 改时刻两条路径（见 `docs/nlu-l0-l1.md` §3.3） | 缺时刻短语不再静默套默认值；用例覆盖确认 / 改时刻两条路径 | 2026-11-28 | 2026-12-29 |
| T-016 | done | L2 P1：事件一等公民模型、影子账本、旧窗口投影与迁移骨架（合入 #117） | 契约 `event.schema.json` + `rtc_events.py` + `rtc_migrate.py` + golden 比对；默认口径见 D-017 | 迁移前后五条命令（`status --json` / `history <date>` / `schedule <date>` / `due --now` / `report`）stdout+stderr+退出码 SHA256 逐字节 diff=0；现有测试一条不改全绿；`pwsh -File scripts/verify.ps1` → 0 | 2026-11-28 | 2026-11-29 |
| T-017 | done | P2：`.ics` 导出层 + SQLite 索引可删可重建 + 旧数据迁移可回滚（合入 #121）。注意：本条是 #116 旧 `.ics` 设计层；#182 已把 ICS 降为导出格式，JSCalendar 对象为模型真相，P3（#229）/P4（本 PR）已落地，旧 `.ics` 真相口径以 #182 后续分期为准 | `rtc_ics` 双向 RFC 5545 序列化/解析（一年一文件、折行转义、未知属性保留）；`rtc_calindex` rebuild 从零重建并与直扫逐条对账；`rtc_migrate --to-ics` dry-run/备份/幂等/rollback，迁移后从 `.ics` 重建 `events.json` 影子视图，旧文件不删（见 D-020） | `pwsh -File scripts/verify.ps1` → 0；索引与直扫 `.ics` 逐条一致；迁移后影子视图与 `.ics` 核心字段逐条一致、重跑不漂移；迁移跑两次产物不变；rollback 恢复备份态；空工作区五条命令与 `origin/main` 基线 SHA256 diff=0 | 2026-11-28 | 2026-11-29 |
| T-018 | done | L2 P3：周期事件需要 RRULE 解析与 occurrence 展开，旧 `oneOff+expectFires+validFrom` 拼装表达不了跨月/跨年重复（合入 #118/#120） | 引擎：自研 `code/rtc_rrule.py`（`parse_rrule` + `expand_occurrences`，时区感知、COUNT/UNTIL 全局预算、条数与扫描年数双硬上限）；接线：`code/rtc_occurrence.py` 把 `kind=recurring` 事件按当天窗口实例化进账本，去重键 `(uid, occurrence start)`，due/ack 只作用当前 occurrence | 引擎：`test_rrule.py` 九类边界全绿；接线：`test_occurrence.py` 覆盖跨天各响一次、重复 tick 不重响、ack 只确认当次、COUNT 用尽、UNTIL 边界、跨年、DST 秋切、无 events 时 golden 逐字节一致 | 2026-11-28 | 2026-11-29 |
| T-019 | done | P4 NLU 周期接线：把天 / 周 / 月 / 年与每 N 周期表达解析为 RFC 5545 RRULE + DTSTART（合入 #119/#124） | `rtc_nlu` 增加 recurring 分支，`recurring` 开关门控；入口写路径与 occurrence 展开待 P3 / P5 | 五类必测 + 三类每 N + 三类拒绝 + 跨年 + 一次性回归全绿；`pwsh -File scripts/verify.ps1` → 0 | 2026-11-28 | 2026-11-29 |
| T-020 | done | L2 P5：事件级 CRUD（create/edit/complete/cancel/undo）+ owner/deadline/reminderPolicy（合入 #123） | `rtc_event_cmd.py` 事件写命令层；摘要守卫 + 排他锁；审计 + history 留痕；默认口径见 D-021 | create→edit→complete→cancel→undo 全链路用例；同 uid 幂等；跨日 undo 拒绝；无痕迹 undo 失败；并发 Conflict 不覆盖；旧五条命令逐字节 diff=0；`pwsh -File scripts/verify.ps1` → 0 | 2026-11-28 | 2026-11-29 |
| T-022 | done | 周期事件 occurrence 展开：当前 `create --when` 只落账 `rrule` + 首个 `start`，`plan` / `due` 尚不展开后续 occurrence（合入 #120） | P3 展开引擎接线：按 RRULE 生成命中槽位，接 plan/due/ack 幂等键；本 lane 不展开、不写 `.ics` | 一条 `FREQ=WEEKLY;BYDAY=WE` 事件在一周内 plan 出对应槽位并可重复响铃；旧五条命令逐字节 diff=0 | 2026-11-28 | 2026-11-29 |
| T-023 | done | L2 P6：事件 / 旧窗口只读查询（日 / 年 / 区间 / 跨年 / 筛选）与 `.ics` 导出（合入 #122） | `rtc_query.py` + `list` / `show` / `export` 接线 + 筛选 / occurrence 实例展开 / 条数预算；导出复用 P2 `rtc_ics.py`；口径见 D-022 | 按日 / 年 / 区间与跨年两侧用例通过；空结果 rc=0、`--json` 纯 JSON；非法参数 rc=4、stdout 空；导出事件/周期/跨年/特殊字符读回一致；五条旧命令对当前 main 基线 SHA256 diff=0；`pwsh -File scripts/verify.ps1` → 0 | 2026-11-28 | 2026-11-29 |
| T-024 | done | L2 P7：迁移 / 恢复 / 文档 / 全链路集成验收（#116 末段） | #125 rebase 到 main `438f7c5`（#182 P3/P4 后），按 JSC 真相模型重跑迁移 / 恢复 / 导出 / 审计全链路；旧 `.ics` 仅出口 | 5/5 CI 绿（run 50564067489），1306 tests OK（skipped 差异为 Windows-only 钩子用例）；迁移 dry-run / apply / 幂等 / 非破坏归档、JSC 账本往返、导出 VTIMEZONE/TZID/RRULE 实测通过；验收记录见 git 历史 `docs/l2-acceptance.md`（已移出工作树） | 2026-12-20 | 2026-12-20 |
| T-027 | done | 全仓时间源是 `datetime.now()`：本机比真实时间慢约 11.8s 无人知晓，且 Clash TUN 的 fake-ip 让直连 NTP 全部超时 | 新增 `code/rtc_clock.py`：DoH 拿真 IP + 绑定物理源地址，80 源分区池批次轮询（16/批 × 3 批、8s 预算）、跨区 quorum 按去重真实 IP、60s/300s 缓存、健康退避 30→3600s；36 处 `datetime.now()` 全切 `rtc_clock`，新增 `clock` 子命令与 `--now` 门禁（只读/dry-run 或 `RTC_TEST=1`，无 `--allow-fake-time`），不可用时 exit 3 零写入 | `test_clock.py` + `test_clock_wiring.py` 全绿；`pwsh -File scripts/verify.ps1` → 0 | 2026-12-19 | 2026-12-19 |

## 待裁决台账

| 编号 | 问题 | 选项 | 不裁决时的默认 |
|---|---|---|---|
| Q-001 | `tools/one-off/patch_metrics.py` 是已完成使命的一次性脚本，留还是删？ | ① 留（已从主链路移出）② 删（历史在 Git） | **已裁决（2026-12-29）：② 删**，历史在 Git |
| Q-002 | 公开仓库是否保留外部审计处置记录（含旧实现细节）？ | ① 保留在 `docs/audit/` ② 只留结论、细节移入私有仓 | **已裁决（2026-12-29）：① 保留在 `docs/audit/`** |
| Q-003 | `code/metrics.mjs` 仍被 README 引用，是否随主链路一起维护？ | ① 保留为可选旁路 ② 标注「仅示例、不再维护」 ③ 删除 | **已裁决（2026-12-29）：③ 删除**，同步清理安装器、测试与活文档引用 |
| Q-004 | 命中不支持的周期 / 集合表达时，入口除报错外是否要回退给 L2 模型层兜底？ | ① 本轮仅报错，留待 T-014 ② 接宿主模型做二次解析 ③ 提示用户改写为一次性时刻 | **已裁决（2026-12-29）：② 接宿主模型做二次解析**（解析结果仍须过确定性校验，不得绕过契约）；不支持表达仅留本地脱敏草稿、人工点头后才提 issue，不自动上报 |
