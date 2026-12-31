# Hermes 宿主 shell hooks 能否把 `rtc status --context` 注入每一轮上下文（#183）

- 状态：探测报告（只读实测，未改宿主配置、未改 `install.py`、未改 `code/`）
- 实测日期：2026-12-08
- 探测器：worktree `RTC-wt/i183p`，分支 `docs/issue-183-host-probe`，基线 `2b4b6e8`
- 一句话结论：**能每轮注入，但注入点是「本轮 user 消息末尾」，不是 system 消息**；`on_session_prompt` 完全不可用（观察者钩子）。

## 1. 实测环境

| 项 | 实测值 | 来源 |
|---|---|---|
| 版本 | `Hermes Agent v0.23.5 · stable` | `hermes --version` |
| 命令 | `%LOCALAPPDATA%\Microsoft\WindowsApps\hermes.exe`（桌面应用托管安装，`Install method: unknown`） | `which hermes` |
| 运行时 | Python 3.14.9 / OpenAI SDK 2.54.0 | `hermes --version` |
| 配置目录 | `%LOCALAPPDATA%\hermes`（win32 默认 home）；`~/.hermes` **不存在** | `hermes_constants._platform_default_hermes_home` |
| 现有钩子 | 无。`%LOCALAPPDATA%\hermes\hooks` 为空目录，`config.yaml` 无 `hooks:`、无 `hooks_auto_accept`，也没有 `shell-hooks-allowlist.json` | `hermes hooks list` / `hermes hooks doctor` |
| 网关启动参数 | `main.py gateway run --quiet`，`hermes_home=%LOCALAPPDATA%\hermes`，**没有** `--safe-mode` / `--ignore-user-config` / `--accept-hooks` | `%LOCALAPPDATA%\hermes\gateway_state.json` |

只读性自检：探测前后宿主 `config.yaml` 的 mtime 均为 `2026-12-03 09:13:00`，未被改写。实测钩子一律跑在临时 `HERMES_HOME`（`%TEMP%\hermes-hook-probe\home`）里，不碰宿主。

## 2. 事件清单与 CLI 能力

`hermes hooks test <未知事件>` 会直接打印全部有效事件（47 个）。与"注入时间"相关的：

| 事件 | 时机 | 返回值是否会进入上下文 |
|---|---|---|
| `pre_llm_call` | **每一轮**，推理请求之前（`build_turn_context`） | 会：`{"context": "..."}` 拼到本轮 user 消息末尾 |
| `on_session_prompt` | 网关里"为会话查看者打开一个需人回答的提示"时一次 | **不会**（观察者，返回值丢弃） |
| `on_session_prompt_settled` | 该提示关闭时一次 | 不会 |
| `on_session_open` / `on_session_start` | 会话打开/开始 | 观察者语义（源码未见注入通道） |
| `pre_api_request` / `post_llm_call` / `transform_llm_output` | 请求/响应层 | 非上下文注入通道 |

CLI 子命令：`list(ls)` / `test` / `doctor` / `revoke(remove,rm)`；**没有** `add`、`enable`、`disable`——钩子只能写 `config.yaml` 声明（本次任务禁止写，故未做）。

`hermes hooks test <event>` 的输出形态（实测）：

```
Firing 1 hook(s) for event 'pre_llm_call':
  → <command>
      exit=0  elapsed=0.51s
      stdout: {...}
      parsed (Hermes wire shape): {"context": "..."}
```

`parsed: <none — hook contributed nothing to the dispatcher>` 表示钩子对分发器毫无贡献。

## 3. 实测结果 A：`on_session_prompt` 不可用（结论：否决）

**观察**：`hermes hooks test on_session_prompt` 对着打印 `{"context": ...}` 的脚本，确实得到 `parsed (Hermes wire shape): {"context": "..."}`——因为 stdout 解析的兜底解析器就是 `_parse_context`。

**但这条链在生产路径上被丢弃**：

- `gateway/session_prompt_hooks.py:3-13`：`on_session_prompt` 的语义是"会话主人为他人打开 `approval.request` / `clarify.request` / sudo / secret / vault 之类**需人回答的提示**时触发一次"，并明确写着 `Observers only: return values are ignored and a failing plugin never affects the prompt.`
- 它根本不是"每次用户发言"，而是人机审批提示的生命周期事件。

**结论**：`on_session_prompt` 既不是每轮事件，也不接受注入，**不能用于 RTC 时间注入**；仅能用来做副作用（日志、告警）。

## 4. 实测结果 B：`pre_llm_call` 可用，每轮一次（结论：采用）

### 4.1 触发频率

- `agent/conversation_loop.py:1672` 每轮调用 `build_turn_context`（CLI/TUI/桌面同一条循环）。
- `gateway/run_turn.py:2084` 网关每轮同样调用 `_run_agent_build_turn_context`。
- 因此 `pre_llm_call` = **每轮一次**，不是会话首条。

### 4.2 stdout 语义：必须是 JSON，纯文本等于没有

实测三组对照（同一事件、同一隔离 home）：

| hook 输出 | `parsed` | 是否进入上下文 |
|---|---|---|
| `{"context": "[PROBE-CTX] ..."}` | `{"context": "..."}` | 是 |
| 纯文本 `PLAIN TEXT CONTEXT ...`（多行自然语言） | `<none>` | **否**（静默丢弃，只记一条 warning） |
| 空输出 | `<none>` | 否 |

即：`rtc status --context` 的 3 行中文**不能直接当钩子 stdout**，必须由一个包装脚本把它 `json.dumps({"context": <stdout>})`。实测包装脚本（`python` 调 `rtc.py status --context` 再打 JSON）跑通：

- 钩子耗时 **0.51s**（其中 `rtc.py status --context` 单独 0.26s）。
- 中文、反斜杠路径、换行都被正确转义，`parsed` 里 `context` 完整保留 3 行（含 `[RTC 告警]` 行）。
- JSON 里若不带 `context` 字段或值不是非空字符串 → 解析出 `None`，等于没注入。

### 4.3 进入上下文的具体位置

- `agent/turn_context.py:912` `_collect_pre_llm_call_context`：docstring 明确 "their context is injected into **the user message** (never the system prompt)"。
- `agent/turn_context.py:1488-1505`：只在"本轮 user 消息"上注入，且是**请求期临时拼装**（`api_content` 侧车），持久化历史不变。
- `agent/turn_context.py:126` `compose_user_api_content`：`content + "\n\n" + injection` —— **追加在用户这句话后面**。

> ⚠ 与仓库既有契约的偏差：`AGENTS.md`「时间只以注入为准」写的是"宿主每轮把 `rtc status --context` 的 stdout 作为 **system 消息** 插在历史之后、最后一条 user 之前"。实测 shell hook 做不到 system 角色——只能追加在本轮 user 消息尾部。要真正插 system 消息，需要 `agent/context_engine.py:137` 的 `select_context()`（可整体替换请求消息列表）这类 Python 侧钩子，属于宿主插件开发，不在本次范围。

### 4.4 返回值 / exit code 语义（`agent/shell_hooks.py`）

| 项 | 语义 |
|---|---|
| 退出码 0 | 正常，解析 stdout |
| 退出码 2 | **只对 `pre_tool_call` 有 block 语义**（`_BLOCKING_EVENTS` 只含 `pre_tool_call`）；`pre_llm_call` 下等价普通非零 |
| 其它非零 | 记 warning，**仍然解析 stdout**（fail open） |
| `fail_closed: true` | 只对 `pre_tool_call` 生效，其它事件被忽略并 warn |
| 超时 | 默认 60s，上限 300s；超时 → 该轮贡献 `None`（fail open） |
| 输出过大 | 默认 >10000 字符 spill 到磁盘，上下文只留 head/tail 各 500 字符预览（`tools/hook_output_spill.py:24-27`） |
| `{"action": "block", "message": ...}` | `pre_llm_call` 支持**否决整轮**（turn 直接结束，模型不被调用）——这是唯一写错就会"闭嘴"的地方 |

### 4.5 Windows 相关（实测）

- 裸脚本路径 `.../x.sh` / `.../x.py` 会被自动前置 `bash` / `python`（`agent/shell_hooks.py:464`）——Windows 无 shebang，避免 WinError 193。
- 显式写 `bash <path>` 同样可用（本次实测即此形态）。
- 钩子 stdin 载荷实测（`pre_llm_call`）：

```json
{"hook_event_name":"pre_llm_call","tool_name":null,"tool_input":null,
 "session_id":"...","cwd":"<触发时工作目录>","profile":"default",
 "extra":{"user_message":"...","conversation_history":[],"is_first_turn":true,
          "model":"...","platform":"cli","kanban_task_id":""}}
```

- `cwd` 是触发进程的工作目录，**不是仓库根**：包装脚本必须自己 `chdir` 或设 `RTC_WORKSPACE`（`code/rtc_core.py:54` 认这个环境变量），否则 `rules/routines.json` 找不到、输出里会多一条 `[RTC 告警]`（本次隔离 home 实测即出现该告警）。

## 5. 结论与推荐

**结论：能每轮注入（内容落在本轮 user 消息，不是 system 消息）。**

推荐方案（唯一）：

1. `config.yaml` 写一条钩子：`hooks.pre_llm_call` → 包装脚本（不直接写 `rtc.py`，因为输出必须是 JSON）。
2. 包装脚本：设定 `RTC_WORKSPACE=<工作区>` → 跑 `python code/rtc.py status --context` → 成功且非空时打印 `json.dumps({"context": out}, ensure_ascii=False)`；失败或空输出就**什么都不打印**（避免注入空行或误 block）。
3. **绝不使用** `action: block` / 非 0 退出码当"报警"手段——那会把整轮对话毙掉。
4. 安装器必须同时解决**同意授权**（网关不会交互提问，见 `gateway/run_startup.py:1136-1155`）：
   - 二选一：`hooks_auto_accept: true`；或写 `%LOCALAPPDATA%\hermes\shell-hooks-allowlist.json`（或用 `--accept-hooks` / `HERMES_ACCEPT_HOOKS=1` 启动，`gateway/session_policy.py:813`）。
   - 不做这一步的表现是：**钩子被静默跳过**（只有日志 warning），看起来"配置生效了但没注入"。
5. 生效时机：网关**不必重启**——本地会话每次打开/恢复都会 `refresh_profile_hooks` → `sync_from_config`（`gateway/session_policy.py:824-845`）；源码注释另称运行中约每 30 秒同步一次。

## 6. 降级方案（若安装器不能写 `config.yaml` 或授权走不通）

按"每轮 → 会话首条 → 完全不可用"三级降级：

1. **一级（推荐兜底）**：仍是同一条 `pre_llm_call` 钩子，但只在 `extra.is_first_turn == true` 时输出 context。等于"会话首条注入"。
   - 配合 06:00 的 `rtc plan` 定时任务刷新账本/时间块，让首条注入的内容是当天的。
   - **重启后旧日期风险**：网关重启后会话是"恢复"而非"新建"，`conversation_history` 非空 → `is_first_turn` 为 `false` → **整段会话一次都不注入**。此时模型只能从历史里读到旧时间（历史里每条旧 user 消息都留有当时的 `api_content` 时间块），正是 issue #143 要防的场景。所以这条降级**必须**同时依赖提示词里的「禁止从历史推断日期或时刻」，且**明确接受**"重启当天可能显示昨天日期"的缺陷。
   - 长会话跨零点同理：首条注入的日期会一直用到会话结束。
2. **二级**：改成注入到"每个新会话的第一条"，用 `on_session_open` 之类事件做副作用写文件 + 提示词读取——但该类事件返回值不注入，需模型主动读，不可靠，不推荐。
3. **三级（不可用）**：若连 `hooks_auto_accept` 都无法落地，则钩子永远被跳过，只能退回到 `install.py` 把时间块写进 system prompt 或 skills 文本（属另一 issue）。

## 7. 实测风险：`install out of sync`

- **观察**：**每一条** `hermes ...` 命令（含 `--version`、`hooks list`、`hooks test`、`hooks doctor`）都会先打印
  `⚠ install out of sync (venv: out of sync with uv.lock) — this desktop-app-managed install must rebuild the artifact to fix`
  （`hermes_cli/venv_sync.py:60-70`）。
- **观察**：该警告之下，钩子仍正常执行（0.51s、parsed 正常、退出码 0）。
- **推断**：这是"venv 与 `uv.lock` 漂移"的环境校验提示，不是钩子链路的故障；但它说明**托管安装与锁文件不一致**，一旦宿主重建工件，解释器路径/venv 可能变化，钩子命令里写死的 `python` 会指向另一个解释器。安装器应写好日志与降级：钩子命令只用 `python`（走 PATH）且包装脚本自带 `try/except`，失败时静默不输出。
- **本报告不修复它**：修复方式（重建桌面应用工件）属于改宿主，明确超出本任务。

其它实测/源码风险：

| 风险 | 依据 | 影响 |
|---|---|---|
| 缺授权 → 静默不生效 | `gateway/run_startup.py:1136-1155`、`shell_hooks.py:175-180` | 最难排的故障：无报错，只是没注入 |
| `HERMES_SAFE_MODE=1` / `--ignore-user-config` → 钩子完全不注册 | `agent/shell_hooks.py:275-289`、`gateway/session_policy.py:826-836` | 本机网关实测**未带**这些参数，故当前可用 |
| 后台复盘 fork（`_persist_disabled`）跳过钩子 | `agent/background_review.py:1112` | 复盘轮看不到时间，可接受 |
| 输出必须是 JSON 且带 `context` | 实测 | 直接 `cat` 文本会"看起来配好了但没注入" |
| `action: block` 会否决整轮 | `shell_hooks.py:680-687` | 包装脚本绝不能输出 block |
| 多行输出可能被 spill 成预览 | `hook_output_spill.py:24-27` | 当前 3 行远低于 10000 字符，无影响 |

## 8. 未验证项（明确边界）

1. **未做真实网关会话端到端**：注入"真的到达模型"只验证到**分发器层**（`hooks test` 实证 stdout→`{"context": ...}`）+ **源码链**（`turn_context.py` 拼进 user 消息）。真实会话验证会写真实 workspace/会话库，本任务禁止。
2. 未验证微信渠道轮次是否与 CLI 走同一条注入链（源码上同为 `gateway/run_turn.py:2084`，未实测）。
3. 未验证桌面应用内嵌会话（`tui_gateway/agent_factory.py:667-669` 有 `register_from_config`，但授权路径未测）。
4. 未验证 `hooks_auto_accept: true` 在真实网关的实际效果（需改宿主 config，禁止）。
5. 未验证 `context_engine.select_context()` 能否把时间块插成真正的 **system 消息**（更高保真路径，属宿主插件开发）。
6. 未验证 `hermes hooks doctor` 对"已配置但未授权"钩子的具体告警文本（当前无钩子可测，只得到 `No shell hooks configured — nothing to check.`）。
7. 官方文档 `website/docs/user-guide/features/hooks.md` 未随安装包分发，未能与官方口径逐条对齐。

## 9. 复现命令（全部只读，建议用临时 `HERMES_HOME`）

```bash
hermes --version
hermes hooks --help
hermes hooks list
hermes hooks doctor
hermes hooks test pre_llm_call          # 输出 parsed 行即为分发器判定
hermes hooks test on_session_prompt
hermes hooks test __nope__              # 未知事件会打印 47 个有效事件名
python code/rtc.py status --context     # 3 行，0.26s
# 隔离实测（不改宿主）：
HERMES_HOME="$TEMP/hermes-hook-probe/home" hermes hooks test pre_llm_call
```

## 10. 观察 / 推断分栏

| # | 观察（实测或源码直读） | 推断（未实测，需后续验证） |
|---|---|---|
| 1 | `pre_llm_call` 每轮一次，`{"context": ...}` 拼到本轮 user 消息末尾 | 模型实际会"优先信"user 消息里的时间行，而非 system；语气与位置需在提示词侧加固 |
| 2 | 纯文本 stdout 被丢弃 | 若宿主未来放宽解析，包装脚本的 JSON 契约仍安全 |
| 3 | `on_session_prompt` 返回被丢弃且语义是审批提示 | 用它做"每轮注入"必然失败 |
| 4 | 网关启动无 `--safe-mode` / `--ignore-user-config` | 配置好授权后，钩子在下次会话打开即生效，无需重启 |
| 5 | `install out of sync` 不影响 `hooks test` | 重建工件后 `python` 解析路径可能变，需在安装器里兜底 |
| 6 | `AGENTS.md` 要求注入为 system 消息 | shell hook 达不到；只能降级为 user 消息注入或走 Python 插件 |

## 11. 补充：`status --context` 状态块与投递旁路（#94，2026-12-20）

- 包装脚本转发的不再只是「时间两行」：`rtc.py status --context` 现在输出完整实时状态块——时间、今日概况（响铃/确认/漏/待响/正在响/已送达）、已过未确认窗口、下一档、最近投递回执、恢复状态，以及权威口径（本块为实时权威；RTC/提醒/日程/今天安排以本轮注入或现跑命令为准，禁止凭对话历史或长期记忆回答；RTC 易变状态不得写入长期记忆，旧记忆失效）。块内保留原有「禁止从对话历史、日志、归档推断日期或时刻」语义。
- 只读 + fail-open 不变：`status --context` 本身不写任何文件；账本/作息损坏或缺失时仍输出时间与告警。包装脚本 `platform/hermes-pre-llm-call.py` 只做转发，wire shape 仍是 `{"context": "..."}`，不新增字段、不 `block`。
- Hermes 专属投递旁路（fail-open 只读）：`delivery.log` 可能停在旧回执（宿主没写回 `delivery-record`），不能把旧 `ok` 当成今天投递成功。钩子额外读 `$HERMES_HOME/cron/jobs.json`（默认 `%LOCALAPPDATA%/hermes`，`HERMES_HOME` 可覆盖）里 `name=rtc-due` 任务的 `last_delivery_error` / `last_error`，非空就在 context 末尾追加紧凑失败摘要；并用 `mode=ro&immutable=1` 只读查询 `$HERMES_HOME/cron/executions.db` 里该任务最近一条非 `suppressed` 执行，追加 `最近投递：成功/失败（started_at）`。读不到、坏 JSON/SQLite、任务缺失一律静默忽略，不阻塞会话。
