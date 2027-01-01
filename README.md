# Rules_Todo_Cron（`rtc`）

**适配 agent 宿主的「提醒 + 任务 + 判断」确定性规则包**：`install.py` 负责接地，`code/rtc.py` 承担时间判定与状态读写（41 个顶层子命令，含 `logs verify` 共 42 个命令入口），宿主只负责周期唤醒与消息投递。

> **1.0.0 发布口径**：范围 A —— 以当前 Python 规则包（`rtc.py` 命令面 + JSCalendar 模型）为稳定版，沿用 `Rules_Todo_Cron` / `rtc` 现名发布；改名作为 2.0 破坏性迁移。版本与变更记录见 [`pyproject.toml`](pyproject.toml)（当前为开发版本 `0.1.0`，`1.0.0` 是本口径的发布目标）、[`CHANGELOG.md`](CHANGELOG.md)。GitHub 仓库：[`Janlhin/Rules_Todo_Cron`](https://github.com/Janlhin/Rules_Todo_Cron)。

- **适用**：能执行本地命令、能配置周期调度（无模型参与）、能把 `stdout` 投递给用户的 agent 宿主。参考接入见 [`platform/hermes.md`](platform/hermes.md) 与 [`platform/openclaw.md`](platform/openclaw.md)。
- **不适用**：只能聊天、不能跑本地命令或不能定时唤醒的纯对话窗口；也不能把它当常驻服务或独立 App（仓库不监听端口、不管理账号）。
- **干净模板**：仓库内所有个人信息、真实作息、本机路径与投递目标均为 `{{占位符}}`，不含任何人的实际使用数据。

<table align="center">
  <tr>
    <td align="center">
      <h2 align="center">特别感谢我的朋友 <a href="https://github.com/nqble">@nqble</a></h2>
      <p><strong>布尔判定思路 · 2026-11 外部审计</strong></p>
    </td>
  </tr>
</table>

---

## 它解决什么问题

把「提醒」建模成 N 条一次性定时任务，就要每天重建；重建脚本出错会全线静默，自动修复器补一遍又可能翻倍。RTC 的做法是**一条周期触发器覆盖一类重复提醒**，状态存在数据里而不是任务条数里：

- `rules/routines.json` 决定「何时响」；运行状态统一收在 `state/rtc.db`（兼容镜像随写刷新）
- `ack` 是一个状态字段，不是「删掉剩余 N 条任务」
- 判定链路是纯确定性代码，零模型调用；stdout 为空即静默，诊断走 stderr
- 模型只在用户开口时负责理解自然语言、翻译命令、组织措辞

职责分层与状态机详见 [`docs/design/architecture.md`](docs/design/architecture.md)、[`docs/contracts/behavior-contract.md`](docs/contracts/behavior-contract.md)。

---

## 三分钟上手

### 1. 先冒烟，再落地

```bash
python install.py --workspace {{WORKSPACE_DIR}} --dry-run
python install.py --workspace {{WORKSPACE_DIR}} --yes
```

`install.py` 首次安装探测本机时区并请确认（IANA 名落盘，缺 tzdata 拒绝安装），写出 `rules/routines.json`、部署 `code/` 与 `skills/`，并按需配置本地备份。全部参数见 `python install.py --help`。

### 2. 最小工作区

```text
{{WORKSPACE_DIR}}/
  rules/routines.json     时刻表（唯一「何时响」真相源，安装器生成；rules/routines.example.md 是填写说明）
  state/rtc.db            运行唯一真相（账本 / 任务 / 事件 / 历史 / 审计 / 回执，详见 docs/contracts/state-rtc-db.md）
  state/export/tasks.md   任务导出视图（只读缓存，首次 rtc tasks export 后生成；真相在 state/rtc.db 的 tasks 表，增删走 rtc tasks）
  calendar/<YYYY>.ics     RFC 5545 导出出口（不是内部真相）
```

先只开一个提醒窗口、一个投递渠道、一个任务清单，确认至少一次真响后再扩展。

### 3. 预演与日常链路

```bash
python code/rtc.py --workspace {{WORKSPACE_DIR}} simulate
python code/rtc.py --workspace {{WORKSPACE_DIR}} simulate --date 2026-11-17
python code/rtc.py --workspace {{WORKSPACE_DIR}} plan
python code/rtc.py --workspace {{WORKSPACE_DIR}} due
python code/rtc.py --workspace {{WORKSPACE_DIR}} status --context
```

`simulate` 只读，不写账本、不写印章文件，判定复用 `plan` 那套算术（有效期 / `skipDates` / `disabled` / 日期类型 / `expectFires`），结果与真跑一致。`plan` 每天重建当天窗口并顺手预排次日，`due` 每 5 分钟判断命中并打印待投递正文；`status --context` 是每轮注入宿主上下文的权威时间块（只读、fail-open），回答「今天 / 现在 / 今天安排」一律以本轮注入或现跑命令为准。

自然语言时间走 `create --when "<中文短语>"`，由 `rtc_nlu` 基于注入的权威 now 与 IANA 时区确定性解析；结构化 `--start` / `--end` 只给已验证或机器生成的精确值：

```bash
python code/rtc.py --workspace {{WORKSPACE_DIR}} create --title "看牙" --when "明天下午三点"
```

---

## 命令面分组总览

`python code/rtc.py --help` 列出全部 41 个顶层子命令；`logs verify` 是日志校验子入口，合计 42 个命令入口。子命令名、参数与退出码属于对外契约，完整参数以各子命令 `--help` 为准（[`code/README.md`](code/README.md)）。

| 分组 | 子命令 | 作用 |
|---|---|---|
| 时间判定 | `now` `clock` `time-read` `simulate` `plan` `due` `pause` `resume` `checkup` | 权威时间与外部 NTP 状态、时基回读留痕、只读预演、当日排程与命中判定、临时静音、一屏全检查 |
| 提醒与事件 | `ack` `check` `postpone` `cancel` `complete` `create` `edit` `disable` `enable` `remove-window` `set-time` `add-window` `delivery` `delivery-record` `status` `brief` `touch-tasks` | 确认 / 清单打勾 / 改期 / 取消 / 完成 / 事件 CRUD / 窗口定义 / 投递回执 / 状态与简报注入 |
| 任务 | `tasks` `tasks-prep` | `state/rtc.db` 的 `tasks` 表增删改查与只读缓存 `state/export/tasks.md` 导出；每日模板落成当天实例 |
| 查询与导出 | `schedule` `history` `events` `stats` `list` `show` `export` `rebuild-ics` `logs` | 日 / 月 / 区间行程与执行结果、状态迁移、统计、事件合并视图、`.ics` 导出与重建、只追加日志流校验 |
| 运维与备份 | `backup` `gitarchive` `remote-sync` `metrics` | 本地多盘 zip 冷备、本地 Git 账本、私有远端同步、指标同步与报表 |

`stdout` 为空即静默，诊断走 `stderr`；退出码 `0` 正常 / `2` 状态冲突 / `3` 校验失败或部分应用 / `4` 无匹配窗口。退出码 `3` 的两种语义（拒绝执行 vs `postpone` 部分应用）见 [`docs/contracts/behavior-contract.md`](docs/contracts/behavior-contract.md)。

---

## 契约与数据真相

`contract/` 共 **6 个 JSON Schema**（Draft 2020-12，开启 `format` 断言；唯一权威校验口径见 [`contract/README.md`](contract/README.md)）：

| Schema | 描述 |
|---|---|
| `routine.schema.json` | 时刻表：日期类型、窗口、间隔、期望次数、例行播报与相位 |
| `alarm-state.schema.json` | 运行账本：窗口状态机、ack、missed、跨日归档 |
| `task.schema.json` | 任务：ID、状态、截止日、分区 |
| `event.schema.json` | L2 事件一等公民：稳定 `uid`、`kind`、起止、RRULE、owner、deadline、提醒策略与旧 id 别名 |
| `jscalendar.schema.json` | JSCalendar（RFC 8984）Event 子集：`start` 与 `timeZone` 分离，`x-rtc:*` 扩展 |
| `log.schema.json` | 只追加日志信封 v1：`audit` / `time-read` / `delivery` 三流共用，OTel 风格字段 |

**时间模型单向流动**（[`docs/contracts/time-model.md`](docs/contracts/time-model.md)）：JSCalendar 对象是账本与 API 的唯一真相；RFC 9557 字符串只由对象生成、用于日志/CLI/报错，**不反向解析回对象**；ICS（RFC 5545）是面向手机与第三方日历的导出/交换出口，不是内部真相。`export --ics` 与 `rebuild-ics` 维护 `calendar/<YYYY>.ics`（[`docs/contracts/ics-contract.md`](docs/contracts/ics-contract.md)）。

**状态真相**（[`docs/contracts/state-rtc-db.md`](docs/contracts/state-rtc-db.md)）：运行统一收在 `state/rtc.db`（SQLite，DELETE journal），先写库、提交后再刷新兼容镜像。`state/alarms.json`、`state/alarms.next.json`、`state/intents.json`、`state/jscalendar.json`、`state/schedule/*.json`、`state/tasks.db`、`state/history.db`、`state/metrics.db`、`state/calendar-index.db` 与 `state/audit.jsonl` / `state/time-read.jsonl` / `state/delivery.log` 保留为兼容镜像；外部直改镜像时本次按镜像读取且不回写，下次写操作再收编。三条只追加流共用 v1 信封，`logs verify` 校验结构（[`docs/contracts/logging-contract.md`](docs/contracts/logging-contract.md)）。每日档案永久保留，备份以本地 Git 主账本 + 周度 zip 冷备为主（[`docs/runbooks/troubleshooting.md`](docs/runbooks/troubleshooting.md) §7/§8、[`docs/runbooks/RESTORE.md`](docs/runbooks/RESTORE.md)）。

---

## 宿主接入与文档地图

- **规则唯一载体**：[`AGENTS.md`](AGENTS.md) —— 强制入口、禁止清单与协作约定只在此处维护，本文件不复制；改仓库先从它进入。
- **文档索引**：[`docs/README.md`](docs/README.md)（架构、时间模型、NLU、日志、故障处置等；一次性记录不保留工作树副本，git 历史即存档）。
- **运行时适配**：[`platform/README.md`](platform/README.md) 给出接入新宿主的七个问题与影子模式验收顺序；已有 [`platform/hermes.md`](platform/hermes.md)、[`platform/openclaw.md`](platform/openclaw.md) 与 [`platform/jobs.example.json`](platform/jobs.example.json)。
- **技能与代码**：`skills/` 下 5 份 `SKILL.md`（`alarm-clock` / `daily-routine` / `daily-task-manager` / `daily-task-prep` / `deletion-gate`）；`code/` 下 36 个 Python 模块，入口与职责见 [`code/README.md`](code/README.md)。
- **治理与追溯**：[`DECISIONS.md`](DECISIONS.md)（决策日志）、[`TASKS.md`](TASKS.md)（任务队列与待裁决台账）、[`MANIFEST.md`](MANIFEST.md)（第三方登记）、[`CHANGELOG.md`](CHANGELOG.md)（变更与发布记录）。

## 包路径 → 运行时工作区路径

包是**源码**，运行时工作区是**部署产物**。技能里写的都是后者：

| 包内 | 装到工作区后 | 说明 |
|---|---|---|
| —（由 `install.py` 生成） | `rules/routines.json` | 安装器用 `DEFAULT_ROUTINE` 写出的时刻表，唯一「何时响」真相源；`rules/routines.example.md` 是填写说明书 |
| `rules/priority-map.md` | `rules/priority-map.md` | 直接复制 |
| `rules/auto-resolver.md` | `rules/auto-resolver.md` | 直接复制 |
| `rules/formats.md` | `rules/formats.md` | 直接复制 |
| `templates/AGENTS.example.md` | `AGENTS.md` | 追加或替换入口文件 |
| `templates/USER.example.md` | `USER.md` | 填自己的信息 |
| `templates/TOOLS.example.md` | `TOOLS.md` | 填本机事实 |
| `templates/SOUL.example.md` | `SOUL.md` | 管家的定位与说话方式（宿主支持人格文件时放置） |
| `templates/HEARTBEAT.example.md` | `HEARTBEAT.md` | 心跳通道的说明位，正文故意留空 |
| `templates/tasks.example.md` | 不部署（参考模板） | 导出视图不再放工作区根（#384）；由 `rtc tasks export` 生成到只读缓存 `state/export/tasks.md`，任务真相在 `state/rtc.db` 的 `tasks` 表（`state/tasks.db` 为兼容镜像），增删走 `rtc tasks` 命令 |
| `contract/examples/alarms.example.json` | `{{STATE_DIR}}/alarms.json` | 运行时状态，不入库 |
| — | `{{STATE_DIR}}/audit.jsonl` | 只追加审计流（事件溯源），运行时生成，不入库；追溯/回放用，不是真相源 |
| — | `{{STATE_DIR}}/time-read.jsonl` | 时基回读留痕流，运行时生成，不入库 |
| — | `{{STATE_DIR}}/delivery.log` | 投递回执流，运行时生成，不入库 |
| `contract/examples/tasks.example.json` | 可选 | 逻辑结构的机器可读示例 |
| `contract/examples/routines.example.json` | 可选 | 时刻表结构的机器可读示例，与契约 schema 对齐；部署读的是 `rules/routines.json` |
| `code/rtc.py` | `{{CODE_DIR}}/rtc.py` | 提醒主链路：plan / due / ack / status / metrics / backup |
| `skills/*/SKILL.md` | `skills/<name>/SKILL.md` | 由运行时加载 |
| `platform/jobs.example.json` | 不部署 | 只作参数参考，按平台文档建任务 |

---

## 目录结构

顶层目录与根目录文件以 [`scripts/check-root-whitelist.ps1`](scripts/check-root-whitelist.ps1) 的白名单为唯一基准（`allowedDirs` 12 个目录、`allowedFiles` 14 个文件）；根目录新增条目必须先提案、再改白名单（[`docs/decisions/governance.md`](docs/decisions/governance.md) D-001）。

| 目录 | 职责 |
|---|---|
| `code/` | 确定性脚本（只放不依赖模型的代码）：`rtc.py` 入口薄壳与按职责拆分的模块、`tests/` 进程级回归套件、开发依赖锁 [`requirements-dev.lock`](code/requirements-dev.lock)；模块职责表见 [`code/README.md`](code/README.md) |
| `contract/` | 机器可读契约：6 个 JSON Schema（Draft 2020-12）、`examples/` 可校验示例、`golden/` 黄金样本；校验口径见 [`contract/README.md`](contract/README.md) |
| `docs/` | 分层文档：`contracts/`（契约与数据模型）、`design/`（架构与方案记录）、`runbooks/`（运维手册）、`meta/`（流程与许可边界）、`decisions/`（决策正文），索引见 [`docs/README.md`](docs/README.md) |
| `platform/` | 运行时适配层，唯一允许出现平台命令、路径、字段名的地方：宿主接入说明、`jobs.example.json` 与 `boot-wake.*.tmpl` 模板，见 [`platform/README.md`](platform/README.md) |
| `rules/` | 给人 / 给模型读的规则：`priority-map.md`、`auto-resolver.md`、`formats.md`、时刻表填写说明 `routines.example.md`、外部 NTP 源配置 `ntp.json` |
| `scripts/` | 门禁与自动化脚本（PowerShell 7.4+）：唯一验收入口 `verify.ps1`、文档命令门禁 `verify-docs.ps1`、各单项 `check-*.ps1`、类型生成 `generate_types.py`、Git 钩子转发脚本 `hooks/` 与启用脚本 `install-hooks.ps1`、覆盖率子进程采集 `sitecustomize.py` / `coverage.rc` |
| `skills/` | 5 份宿主技能说明（各一份 `SKILL.md`）：`alarm-clock` / `daily-routine` / `daily-task-manager` / `daily-task-prep` / `deletion-gate` |
| `templates/` | 部署到工作区入口文件的示例模板：`AGENTS.example.md`、`USER.example.md`、`TOOLS.example.md`、`SOUL.example.md`、`HEARTBEAT.example.md`、`tasks.example.md`（映射关系见上节） |
| `tools/` | 辅助与自检工具（不进主链路）：实机自检 `rtc-labtest.py`、只读心跳看门狗 `check-heartbeat.ps1`、多年仿真 `sim/`（见 [`tools/sim/README.md`](tools/sim/README.md)）；一次性脚本按 [`AGENTS.md`](AGENTS.md) 约定放 `tools/one-off/` |
| `types/` | [`jscalendar.ts`](types/jscalendar.ts)：由 `contract/jscalendar.schema.json` 经 `scripts/generate_types.py` 生成的 TypeScript 类型镜像，勿手改（验收入口有生成漂移检查） |
| `.github/` | 协作平台配置：CI 工作流 [`workflows/tests.yml`](.github/workflows/tests.yml)（`static` 跑 `verify.ps1 -Fast`，`test` 矩阵跑 `-SkipStatic`）、`dependabot.yml`、PR 模板 |
| `.husky/` | Git 钩子薄壳（LF 行尾）：`pre-commit` / `commit-msg` 只转发到 `scripts/hooks/*.ps1`，规则本体不复制进钩子（D-007）；用 `scripts/install-hooks.ps1` 启用 |

根目录文件（`allowedFiles` 白名单，14 项）：

| 文件 | 职责 |
|---|---|
| [`README.md`](README.md) | 本文：是什么、怎么跑、验收标准、已知限制 |
| [`AGENTS.md`](AGENTS.md) | 规则唯一载体：强制入口、禁止清单与协作约定 |
| [`DECISIONS.md`](DECISIONS.md) | 决策索引，正文按主题拆在 `docs/decisions/` |
| [`TASKS.md`](TASKS.md) | 任务队列与待裁决台账 |
| [`MANIFEST.md`](MANIFEST.md) | 第三方来源与许可登记（名称 / 来源 / 版本 / SHA256 / 用途 / 许可） |
| [`CHANGELOG.md`](CHANGELOG.md) | 变更与发布记录（Keep a Changelog / SemVer） |
| [`SECURITY.md`](SECURITY.md) | 安全政策与私密漏洞报告渠道（D-011） |
| [`LICENSE`](LICENSE) | AGPL-3.0 许可证全文 |
| [`install.py`](install.py) | 安装接地器：把包部署到运行时工作区；白名单内唯一技术性豁免（D-006） |
| [`pyproject.toml`](pyproject.toml) | 包元数据与版本号、开发依赖精确版本，以及 ruff / mypy / coverage 配置 |
| [`.python-version`](.python-version) | 运行时 Python 版本声明（下一节） |
| [`.gitignore`](.gitignore) | 忽略规则：本机状态、填好的个人配置、备份与锁 sidecar |
| [`.gitattributes`](.gitattributes) | 行尾规则：文本 LF，`*.ps1` 用 CRLF |
| `.editorconfig` | 白名单登记的编辑器格式配置位；当前工作树未包含该文件 |

---

## 技术栈与版本

**运行时**：Python `>=3.11`（[`pyproject.toml`](pyproject.toml) `requires-python`），`code/` 与 `install.py` 只用标准库、零第三方运行时依赖；`jsonschema` / `tzdata` 仅进测试层。**自动化入口**：PowerShell 7.4+（`pwsh`），仓库内不出现 `.cmd` / `.bat`（D-004）。**包管理**：只用 `pip`，不引入第二套包管理器（无 `package.json` / npm）。

| 项 | 值 | 单一来源 |
|---|---|---|
| Python 版本（本机声明） | `3.11` | [`.python-version`](.python-version) |
| Python 版本（受支持范围 / CI） | `>=3.11`；CI 矩阵 Python `3.11` 与 `3.13` × `ubuntu-latest` / `windows-latest` | [`pyproject.toml`](pyproject.toml)、[`.github/workflows/tests.yml`](.github/workflows/tests.yml)、[`MANIFEST.md`](MANIFEST.md) |
| 包管理器与依赖声明 | `pip`；开发依赖在 `pyproject.toml` `[project.optional-dependencies].dev` 用 `==` 精确固定 | [`pyproject.toml`](pyproject.toml) |
| 锁文件 | [`code/requirements-dev.lock`](code/requirements-dev.lock)：直接与传递依赖全部固定版本并记录各分发包 SHA256；安装命令 `python -m pip install --require-hashes -r code/requirements-dev.lock`（CI 与门禁按它安装） | [`code/requirements-dev.lock`](code/requirements-dev.lock)（H5） |
| 当前版本 | 开发版本 `0.1.0`（SemVer，由 `check-semver.ps1` 校验；`1.0.0` 是发布目标，见文首口径） | [`pyproject.toml`](pyproject.toml) `version`、[`CHANGELOG.md`](CHANGELOG.md) |
| 脚本运行时 | `pwsh` 7.4+（脚本首行 `#requires -Version 7.4`） | `scripts/*.ps1`、D-004 |
| TypeScript 类型镜像 | `types/jscalendar.ts`，由 `scripts/generate_types.py` 从 schema 生成 | [`scripts/verify.ps1`](scripts/verify.ps1) 的「TypeScript 类型生成漂移」步骤 |

**关键门禁工具、版本与版本来源**（直接依赖的精确版本只在 `pyproject.toml` 维护，传递依赖与哈希只在锁文件；[`MANIFEST.md`](MANIFEST.md) 登记来源与许可并保持版本列一致）：

| 工具 | 版本 | 通道与配置 | 版本来源 |
|---|---|---|---|
| `ruff` | `0.17.5` | 格式与 Lint：规则集 `E,F,W,I,B,UP,SIM`，行长 110，目标 `py311` | [`pyproject.toml`](pyproject.toml) → [`code/requirements-dev.lock`](code/requirements-dev.lock) |
| `mypy` | `2.4.1` | 类型检查：`strict = true`，范围 `code` + `install.py`，排除 `code/tests` | 同上 |
| `coverage` | `7.17.3` | 覆盖率：语句 ≥ 80%（`fail_under`）、分支 ≥ 70%（`scripts/check-coverage.ps1`） | 同上 |
| `vulture` | `2.16` | 死代码：`--min-confidence 60`，排除 `code/tests` | 同上 |
| `pylint` | `4.2.1` | 重复代码：`duplicate-code` 占比 < 3%，仅扫生产代码 | 同上 |
| `jsonschema` | `4.26.0` | 契约校验（测试层）：Draft 2020-12 并开启 `format` 断言 | 同上 |
| `tzdata` | `2026.6` | 仅测试层在 Windows 补 IANA 时区库，运行时不依赖 | 同上 |

版本变更流程：改 `pyproject.toml` 精确版本 → 同步重生成 `code/requirements-dev.lock` 与 `MANIFEST.md` → 作为独立 `chore(deps):` 提交（H5）。各门禁命令与期望退出码见 [`AGENTS.md`](AGENTS.md)「强制入口」表，统一由 [`scripts/verify.ps1`](scripts/verify.ps1) 调度。

---

## 验收与已知限制

**验收入口**：以 [`AGENTS.md`](AGENTS.md) 的「强制入口」表为准，`scripts/verify.ps1` 是唯一全量验收入口（覆盖脚本基线、根目录白名单、冲突标记、文档链接、SemVer、文档命令门禁、格式、Lint、类型、死代码、测试与覆盖率、安装器冒烟），CI 分 `static` 与 `test` 两层。质量基线：语句 ≥ 80% / 分支 ≥ 70% 双判定（T-003 已关闭：`rtc_plan.py` 100%、`rtc_once.py` 93%）、`mypy --strict`、`vulture --min-confidence 60`、重复代码率 < 3% 门禁（T-009）、操作系统级持锁与 `rev` 乐观锁防并发丢写（T-012）。

**已知限制**：

- **提醒投递粒度是 5 分钟**：主链路 `rtc-due` 每 5 分钟一跳（`*/5 * * * *`），提醒在命中的下一跳投递，所以**一次性提醒的准点误差上限约 5 分钟**（实际落点取决于登记时刻与 5 分钟相位的对齐）。`rtc_once.py` 的输出会写明窗口与「最迟约 HH:MM 前发出」；要整分准点须在宿主开启方案 E 的宿主原生 one-shot（默认关闭，[`docs/host-oneshot.md`](docs/design/host-oneshot.md)），纯软件准点不在本版（#184）。#296 / #297 已按方案 E + H 口径处理。
- **投递依赖宿主**：本仓库只保证命令判定与 `stdout` 正文；不同宿主的 payload 类型、渠道与失败语义不同，须按 [`platform/README.md`](platform/README.md) 做影子模式验收，并人为确认至少一次真响。
- **外部 NTP 是唯一时间源**：本机墙钟不可信，拿不到可信外部时间即退出 `3` 且零写入、不回退墙钟；`--now` 仅只读查询 / dry-run 或 `RTC_TEST=1` 放行（[`docs/contracts/ntp-clock.md`](docs/contracts/ntp-clock.md)）。
- **并发锁的边界**：持锁与 `rev` 校验保护本地盘上的同一工作区，不保证跨机或网络共享盘上的多写者；写坏配置/账本时退 `3` 并点名文件，绝不覆盖原文。
- **自然语言入口是封闭词表**：确定性 L0/L1 解析覆盖日锚点、时刻、相对时长与基础/每 N 周期，并扩展隔周、每月最后一个工作日、每年第 N 周周几等形状；缺时刻时显式标注默认 09:00 而非静默套用（[`docs/design/nlu-l0-l1.md`](docs/design/nlu-l0-l1.md)）。词表外表达由宿主模型二次解析，结果必须回到确定性入口过契约校验；故障上报只保留本地脱敏草稿，经人工批准后才提交 issue，**不自动上报**（[`docs/runbooks/incident-reporting.zh-CN.md`](docs/runbooks/incident-reporting.zh-CN.md)）。
- **时间模型约束**：RFC 9557 字符串不反向解析；DST 空档与重复墙钟显式拒绝；ICS 仅为导出出口，不参与判定。
- **来源与许可**：上游 `snarktank/clawchief` 未附许可证，本仓库不分发其任何原文（[`docs/meta/attribution.md`](docs/meta/attribution.md)）。

---

## 许可

本仓库原创内容采用 **AGPL-3.0**，见 [`LICENSE`](LICENSE)。若修改后以网络服务形式提供，AGPL 第 13 条要求向使用者提供对应源码；AGPL 只覆盖本仓库原创部分，不覆盖第三方材料。
