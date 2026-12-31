# DECISIONS

追加式决策日志。**只增不改**：某条被推翻时，新增一条说明「推翻哪条、为什么」，旧条保留。

字段：编号 · 日期 · 决策 · 背景 · 被采纳方案 · 被否决的替代方案与理由 · 影响范围 · 复审条件。

---

## D-001 根目录实行白名单

- **日期**：2026-11-16
- **决策**：根目录只允许五份文档、包管理与锁文件、构建与静态检查配置、版本与忽略规则、协作平台目录、许可证与变更记录。其余文件一律移入子目录。
- **背景**：根目录原有 `ARCHITECTURE.md`、`ATTRIBUTION.md`、`AUDIT-2026-11-09-RESPONSE.md`、`CONTRIBUTING.md` 与一次性补丁脚本，任何工具默认查找的路径上堆着五份「不知道还准不准」的文件。
- **被采纳**：移入 `docs/`（审计记录进 `docs/audit/`），一次性脚本进 `tools/one-off/`，全仓引用改为相对路径。
- **被否决**：① 保留在根目录、只在 README 里标注「已过期」——读者仍会先看到它；② 直接删除旧审计记录——历史应由 Git 与 `docs/audit/` 承担，删除会让处置结论无从追溯。
- **影响**：所有文档内引用路径；`scripts/check-root-whitelist.ps1` 从此有明确比对基准。
- **复审条件**：新增根目录文件时必须重跑白名单检查；若某类配置工具只认根目录路径，需先提案再放行。

## D-002 静态检查与类型检查选 ruff + mypy

- **日期**：2026-11-16
- **决策**：Python 侧统一用 `ruff`（Lint + 格式）与 `mypy`（类型），测试沿用 `unittest` + `coverage.py`。
- **背景**：仓库此前没有任何静态检查，缺陷只能靠 149 条行为测试（2026-11-16 快照，`3357457` 树上实测）与人工 review；`code/rtc.py` 已 2721 行，类型漂移无从拦截。
- **被采纳**：`ruff format` + `ruff check`（规则集 `E,F,W,I,B,UP,SIM`）+ `mypy`（在 `pyproject.toml` 配置）。两者都在 `scripts/verify.ps1` 与 CI 中执行。
- **被否决**：① 引入 `black` + `isort` + `flake8` 三件套——三套配置、三套规则，冲突时会被互相豁免；② 迁移到 `pytest`——149 条用例（同上快照）全为 `unittest` 风格，迁移属机械性大改，与本轮「先建门禁」目标无关，单独提案再做。
- **影响**：`pyproject.toml`、CI、`scripts/verify.ps1`；代码需一次性格式化（独立提交）。
- **复审条件**：ruff 规则集若与既有约定冲突，新增豁免必须写明理由与到期时间。

## D-003 类型检查先覆盖「可判定」范围，逐步收紧

- **日期**：2026-11-16
- **决策**：`mypy` 先以 `check_untyped_defs`、`ignore_missing_imports` 的基线跑通零错误，再按 `TASKS.md` 的条目逐步收紧到 `--strict`。
- **背景**：首轮实测 35 个类型错误集中在「`load_state()` 可能返回 `None`」这类真实缺陷上；一次性全量 strict 会把行为改动与类型改动混在一个提交里。
- **被采纳**：先修真实缺陷（`None` 收窄、缺注解、`except` 变量逃逸），配置随代码一起收紧；`TASKS.md` 登记剩余收紧项与机器判据。
- **被否决**：① 直接 `# type: ignore` 全量压平——等于关掉通道；② 只对新增代码做检查、存量不查——存量正是缺陷密度最高的地方。
- **后续（2026-11-21）**：8 批全部收完，`strict = true` 已提到 `[tool.mypy]` 顶层，不再有 per-module overrides；新增模块自动落在 strict 之下。
- **影响**：`pyproject.toml` 的 `[tool.mypy]`；`code/*.py` 的注解与收窄。
- **复审条件**：每完成一批注解，阈值上调一次；上调必须在 `DECISIONS.md` 留痕。

## D-004 自动化入口统一 pwsh，禁止 cmd / bat

- **日期**：2026-11-16
- **决策**：所有脚本入口、Git hooks、CI 步骤、文档命令片段使用 PowerShell 7.4+（`pwsh`）；仓库内不出现 `.cmd` / `.bat`，不出现 `cmd /c`、`powershell.exe`。
- **背景**：宿主是 Windows，项目历史上出现过手工 `.bat` 包装；两套解析器会让同一命令在本地、hooks、CI 里语义不同（转义、退出码、变量展开）。
- **被采纳**：`scripts/*.ps1` 为业务逻辑唯一载体；`.husky` 钩子只做 `exec pwsh -NoLogo -NoProfile -File ...` 转发，行尾 LF。
- **被否决**：① 保留 `.bat` 包装层「兼容旧环境」——包装器不是兼容层，是绕过校验的通道；② CI 用 `shell: powershell`（5.1）——与本地 7.4 语义不同，等于双基线。
- **影响**：`scripts/`、`.github/workflows/`、文档命令块。
- **复审条件**：若某工具只发 `.bat` 启动器，登记为已知豁免并写明影响范围。

## D-005 覆盖率阈值取实测基线，且必须逐季上调

- **日期**：2026-11-16
- **决策**：`coverage.py` 阈值从当前实测值起步（见 `TASKS.md` T-004），每季度上调一次直到语句 80% / 分支 70%。
- **背景**：一步到位设 80% 会让 `verify` 长期为红，进而诱导「跳过测试」；而完全不设阈值，覆盖率只降不升。
- **被采纳**：阈值写进 `pyproject.toml`，由 `verify.ps1` 与 CI 共同执行；上调动作单独 `chore(test):` 提交。
- **被否决**：① 只报告不设阈值——报告没人读；② 先设 80% 再补测试——会把「补测试」与「修功能」混在一批提交里。
- **影响**：`pyproject.toml`、CI。
- **复审条件**：季度清理节点复核，未上调即视为流程违规。

## D-006 `install.py` 留在根目录（白名单唯一技术性豁免）

- **日期**：2026-11-16
- **决策**：安装器 `install.py` 保持在仓库根目录，并列入 `scripts/check-root-whitelist.ps1` 的白名单。
- **背景**：安装器是外部用户对本产品唯一的入口动作（`python install.py --workspace ...`），文档、`README.md` 首屏、宿主部署说明都按这个相对路径书写；移入 `tools/` 会让所有既有指引失效，且用户照抄旧命令会得到 `No such file`。
- **被采纳**：根目录保留，白名单显式登记，并在 `AGENTS.md` 的入口表里写明它是安装入口而非普通脚本。
- **被否决**：① 移入 `tools/install.py` 并改全部文档——对外部用户是破坏性变更，与本轮「只做工程门禁」的范围不符；② 不登记、靠人工记住——白名单一旦靠记忆就等于没有白名单。
- **影响**：`scripts/check-root-whitelist.ps1` 的 `allowedFiles`；`README.md`、`platform/hermes.md` 的安装命令保持原样。
- **复审条件**：若将来提供打包发行（`pipx` / 单文件二进制），此豁免随之撤销。

## D-007 Git 钩子只做转发，规则唯一载体是 `verify.ps1`

- **日期**：2026-11-16
- **决策**：`.husky/pre-commit`、`.husky/commit-msg` 是 LF 行尾的 `sh` 薄壳，只 `exec pwsh -NoProfile -File scripts/hooks/*.ps1`；`pre-commit.ps1` 只调 `scripts/verify.ps1 -Fast`，`commit-msg.ps1` 只校验标题格式。规则本体不复制进钩子。
- **背景**：钩子里写判断逻辑，会与 CI、`verify.ps1` 形成多个规则载体；三处一旦不一致，以哪一处为准就没人说得清，且本地能过、CI 照红。
- **被采纳**：钩子薄壳 + `scripts/install-hooks.ps1` 设置 `core.hooksPath`，并检查钩子文件不含 CR。
- **被否决**：① 用 `pre-commit` 框架管理——为两个钩子引入一个 Python 依赖与额外配置层，收益不抵成本；② 不做钩子，只靠 CI——违规要等到推送后才发现，反馈太晚。
- **影响**：`.husky/`、`scripts/hooks/`、`scripts/install-hooks.ps1`。
- **复审条件**：钩子若需新增检查，只允许改 `verify.ps1` 或新增 `scripts/check-*.ps1`，钩子本身保持薄壳。

## D-008 核心按职责拆分，`rtc.py` 保留为单命名空间薄壳

- **日期**：2026-11-16
- **决策**：`code/rtc.py` 拆成 `rtc_core` / `rtc_archive` / `rtc_metrics` / `rtc_brief` 四个平铺模块（不建包目录），`rtc.py` 只剩入口薄壳：被 import 时用 `sys.modules` 别名指向 `rtc_core`，直接执行时调 `rtc_core.main()`。
- **背景**：拆分前 2788 行、8 个互不相干的领域挤在一个文件，`rtc.py` 已是多次 PR 的唯一冲突热点。但测试与调用方依赖「`import rtc` 是唯一命名空间」：`rtc_due.py` 调 `rtc.main()`，测试替换 `rtc.atomic_write` / `rtc.file_digest` 并直接读写 `rtc.STATE` / `rtc.ROUTINE`。若普通 `from rtc_core import *`，替换落在另一个模块对象上，`atomic_write` 内部的 `file_digest` 仍是原函数，回滚竞态等 4 条用例会假绿。
- **被采纳**：模块间用 `import rtc_archive as archive` + `archive.xxx()` 的属性查找（调用时解析，替换立即生效）；`rtc.py` 别名回 `rtc_core` 保住单一命名空间。
- **被否决**：① `code/rtc/` 包结构（`__init__.py`）——脚本被拷到宿主目录平铺执行，加包会让 `python rtc.py` 失效；② 改测试或改调用方去适配新命名空间——本轮要求「149 条测试一条不改」（同上快照）。
- **影响**：`code/` 五个文件、`install.py` 的拷贝清单（少拷一个模块，宿主的 `import rtc_core` 直接崩）、`code/README.md` 的文件表。
- **复审条件**：`rtc_core.py` 仍是最大文件（当前 5104 行；决策当时约 1800 行）；若继续增长，按命令组再拆，但必须保持「一次一个 commit、拆前拆后输出逐字节一致」。

## D-009 覆盖率阈值由「逐季上调」改为「直接落在目标值」

- **日期**：2026-11-20
- **决策**：语句阈值从 77% 提到 80%，并新增分支 70% 的独立判定（`scripts/check-coverage.ps1`），两者都由 `verify.ps1` 执行。D-005 的「逐季上调」提前结束。
- **背景**：2026-11-20 实测语句 82%、分支 76%，已越过 80/70。继续停在 77% 等于给回归留了 5 个百分点（约 170 行）的余量——阈值低于实测值越多，越拦不住「慢慢变松」。
- **被采纳**：语句阈值仍只写在 `pyproject.toml` 的 `fail_under`；分支阈值 coverage.py 没有配置项，写进 `scripts/check-coverage.ps1` 并读同一份实测数据判定。两条路径都拦：`coverage report` 与阈值脚本各判一次。
- **被否决**：① 一次跳到 90%——当前局部空洞（`rtc_plan.py` 0%、`rtc_once.py` 62%）会立刻变红，只能靠堆无断言用例刷分，正是「自证式测试」；② 只保留总阈值——总数会把局部空洞盖住，所以另开 T-003 按模块追；③ 装 `pytest-cov` 统一管阈值——为一条配置引入第二套测试入口，与「入口唯一」冲突。
- **影响**：`pyproject.toml`、`scripts/check-coverage.ps1`、`scripts/verify.ps1`、`README.md` 已知限制、`TASKS.md` T-002 / T-003。
- **复审条件**：局部空洞补齐后，按季度再上调（语句 85%、分支 80%）。

## D-010 死代码门禁用 vulture，置信度取 60，测试目录不进扫描

- **日期**：2026-11-20
- **决策**：`vulture`（PyPI，MIT）作为死代码通道，命令固定为 `--min-confidence 60 --ignore-names row_factory --exclude code/tests`，接入 `verify` 静态段与 CI。
- **背景**：仓库里曾有三个「看起来像配置、实际没人引用」的符号（`rrule_from_window`、`SCHEMA_VERSION`、`WINDOW_COLUMNS`），它们不会被 ruff 或 mypy 拦下——未被引用不等于写错。先按 `--min-confidence 80` 试跑，结果对「从未被调用的函数」根本不报（函数默认 60%），门禁形同虚设；降到 60 才抓到真货，代价是三类误报。
- **被采纳**：60% + 两类豁免——`row_factory`（SQLite 按属性名动态取用，静态工具看不见）与 `code/tests`（测试基类靠继承使用，且测试本身就是入口，扫它只会制造噪音）。豁免写在命令行里、跟着 `verify` 走，不另建白名单文件。
- **被否决**：① `--min-confidence 80`——首轮实测对真死函数零命中，等于没装；② 建 `vulture_whitelist.py`——多一个要维护的文件，且豁免项只有两条，命令行够用；③ 用 `pylint` 的未使用检查替代——为一条通道引入整套 pylint 与其配置，与「入口唯一」冲突。
- **影响**：`pyproject.toml`（开发依赖）、`MANIFEST.md`（来源与许可）、`scripts/verify.ps1`、`.github/workflows/tests.yml`、`AGENTS.md`、`TASKS.md` T-005。
- **复审条件**：豁免名单超过 3 条时，改为独立白名单文件；`vulture` 若出现回归版本，按依赖升级流程处理。
- 2026-12-31 注：`scripts/verify.ps1` 的豁免名单扩到 7 个（追加 `protocol_version,log_message,do_GET,do_POST`）——后四者是缝 B 适配层 `code/rtc_http.py` 标准库 `http.server.BaseHTTPRequestHandler` 的协议常量与处理器方法名，由 stdlib 按固定命名动态派发，静态工具看不见引用，与 `row_factory` 同理豁免；豁免命令仍唯一入口（`AGENTS.md` 强制入口已同步）。

## D-011 根目录登记 CHANGELOG.md 与 SECURITY.md

- **日期**：2026-11-26
- **决策**：根目录白名单新增 `CHANGELOG.md`（变更记录）与 `SECURITY.md`（安全政策）；贡献指南仍留在 `docs/contributing.md`，不回根目录（沿用 D-001）。
- **背景**：治理骨架需要变更记录与私密报告入口；GitHub 对根级 `SECURITY.md` 有标准发现路径。两者都属根目录常设文档，不是临时补丁。
- **被采纳**：两个文件进根目录，并同步 `scripts/check-root-whitelist.ps1` 的 `allowedFiles`。
- **被否决**：① 把安全政策也挪进 `docs/`——`docs/incident-reporting.md` 只覆盖故障上报流程，不等于漏洞私密报告政策，且根级发现路径缺失；② 为两份文档新建子目录——单文件文档进子目录增加跳转成本。
- **影响**：`CHANGELOG.md`、`SECURITY.md`、`scripts/check-root-whitelist.ps1`、`.github/dependabot.yml`、`.github/pull_request_template.md`、`docs/README.md`。
- **复审条件**：无；随下次根目录布局评审一并复核。

## D-012 时间模型改存 IANA 时区名，旧固定偏移保留兼容回退（#91）

- **日期**：2026-11-27
- **决策**：时刻表时区以 `timezone`（IANA 名，标准库 `zoneinfo`）为准；`tzOffset`（`+HH:MM` 固定偏移）降级为缺 `timezone` 时的兼容回退。`.ics` 事件必须带时区（UTC 用 `Z`，本地用 `TZID` + `VTIMEZONE`），禁止浮动时间。
- **背景**：旧实现全程按 `tzOffset` 固定偏移解析，不跟随夏令时；跨时区行程无法按目的地时区排。issue #91 要求时间模型存 IANA 名，同时存量固定偏移配置不能报错。
- **被采纳**：① `resolve_tz` 回退链 = IANA 名 → `tzOffset` 固定偏移 → 默认 `+08:00`；② 缺 tzdata / 时区名非法时回退固定偏移，并往 `NOTICES` 留一条提示，不静默吞掉；③ `tzdata` 只进 dev/test 依赖与 CI 测试层，运行时零第三方依赖；④ `.ics` 无可用 IANA 时区时换算成 UTC 瞬时用 `Z` 输出，保证非浮动。
- **被否决**：① 运行时引入第三方时区库（如 `backports.zoneinfo` 或 `pendulum`）——违反「tick 路径零第三方依赖」；② 直接删掉 `tzOffset`——存量配置会集体报错，违背兼容要求；③ 把所有内部瞬时都锁成 UTC 存储——周期窗口要保留本地墙钟，锁瞬时会让夏令时下的本地时刻漂移。
- **影响**：`code/rtc_core.py`、`code/rtc_brief.py`、`code/rtc_ics.py`、`contract/routine.schema.json`、`contract/README.md`、`rules/routines.example.md`、`docs/timezone.md`、`docs/behavior-contract.md`、`pyproject.toml`、`.github/workflows/tests.yml`、测试 `code/tests/test_timezone.py` 与 `test_ics.py`。
- **复审条件**：若后续要做国家→时区映射、歧义/不存在本地时间消歧、单事件多时区，单独立项；本轮边界见 `docs/timezone.md` §6。

## D-013 Event 模型迁移：布尔拼装改为 uid / rrule / owner / deadline / status 五维模型

- **日期**：2026-11-28
- **决策**：把「窗口/规则」从现有布尔拼装演进为一等公民 Event，固定五个维度——`uid`（稳定身份）、`rrule`（重复规则）、`owner`（归属主体）、`deadline`（截止）、`status`（生命周期状态）。本 ADR 只定目标模型、映射关系与迁移分期；不落地存储迁移，不改写入真相源，不动既有命令面。
- **背景**：
  - 现状（读 `contract/routine.schema.json`、`contract/alarm-state.schema.json`、`code/rtc_core.py`）：一条提醒由一组布尔位与范围字段拼出来——`oneOff`（是否一次性）、`expectFires`（当天响几次）、`validFrom`/`validUntil`（生效闭区间）、`disabled`/`canceled`（停用/取消粘性位）、`dueDate`（倒计时截止）、`skipDates`（单日跳过）、`dateTypes` 加顶层 `weekendAlarms`/`holidayAlarms`（工作日/周末/节假日过滤）；运行账本再叠一层 `state` 枚举与 `type`（`fixed`/`oneoff`/`appointment`）。身份靠 `id`（模板 slug）、`ocid`（实例身份）、`seq`（版本号）近似承担。
  - 为什么扩展不动，举三个真实需求：
    1. **周年型周期**：「每年 11 月 5 日交房租」。现有模型没有 `FREQ=YEARLY` 的位置，只能靠一次性窗口逐年重建，或把周期窗口按日/周硬拼；跨年代后无法从一条规则推出未来实例。
    2. **工作日 / 节假日组合**：现有 `dateTypes` 只能选星期类，节假日靠 `holidayOverrides` 手工表加两个顶层布尔；再加「隔周周三」「每月最后一个工作日」这类 `INTERVAL`/`BYSETPOS` 组合，现有字段没有地方放，只能继续加布尔位。
    3. **多地点时区**：一份时刻表一个时区（边界见 `docs/timezone.md` §6）；跨时区行程（出差到目的地开会）需要事件级带目的地时区，现在时区挂在 routine 顶层，单事件无法覆盖。
  - 需求口径：需求表 §5 明确排除 `oneOff:true + expectFires:1 + validFrom=validUntil` 的布尔拼装，要求 Event 为一等公民；本 ADR 与该口径对齐。
- **目标模型（五维）**：

  取值与映射总表。「替代哪个旧位」一栏指明收敛关系；未列入的旧字段（`intervalMin`/`ackHints`/`checklist` 等）不在本模型范围，迁移期保持原样。

  | 维度 | 语义 | 取值（目标态） | 与现有字段的映射 |
  |---|---|---|---|
  | `uid` | 事件稳定身份：改期、取消、状态迁移都不换；周期事件与一次性事件都有 | RFC 5545 §3.8.4.7 UID 形态的文本标识，后缀沿用现有 `@rtc-kit` 域名串（见 `code/rtc_ics.py` 的 `uid_for`） | 收敛现有 `id`（模板 slug）与 `ocid`（实例身份）；老账本无 `ocid` 时的 `id-<开始时间>` 回退算法只作兼容读取，不进新模型 |
  | `rrule` | 重复规则；省略/空 = 一次性事件 | RFC 5545 §3.8.5.3 RRULE 标准字符串（`FREQ`/`INTERVAL`/`BYDAY`/`BYMONTH`/`BYMONTHDAY`/`COUNT`/`UNTIL`）；单日例外走 EXDATE（§3.8.5.1） | 替代 `oneOff`（有 `rrule` = 周期，无 = 一次性）；`validFrom`/`validUntil` → `DTSTART` + `UNTIL`；星期部分 → `BYDAY`；`skipDates` → EXDATE；工作日/节假日外挂语义不进 RRULE，仍由日期类型表承担 |
  | `owner` | 归属主体（双主体：自己 / 替别人） | 取值口径**待裁决**（见文末 O-01），候选为 `principal \| assistant`（对齐 `contract/task.schema.json` 现有枚举）或 `self \| <人名>`（对齐需求表 §5） | 现有 routine / alarm-state 无 `owner` 字段；最接近的既有口径是 `task.schema.json` 的 `owner`。审计表 `events.actor`（谁改的）/ `source`（从哪来）不等同归属主体，不并入本字段 |
  | `deadline` | DDL 型事件的截止日/时刻；到点前可完成，过期转终态；省略 = 非 DDL 型 | 可选日期（或日期时间），时区口径沿用 D-012 | 替代现有 `dueDate`；倒计时复盘日实例（现有 `review` 位）由 `deadline` 次日派生，不单独建模。预提醒 / 阶梯预警属提醒策略线（需求表 `reminderPolicy`），与 `deadline` 分离，本 ADR 不定其字段 |
  | `status` | 事件生命周期状态 | 目标枚举 `scheduled \| ringing \| done \| cancelled \| missed`（需求表 §5）；与现有账本枚举的映射见下 | 映射：`scheduled` ↔ `pending`；`ringing` ↔ `ringing`；`done` ↔ `acked`（已确认）/ `delivered`（一次性已送达）；`cancelled` ↔ `cancelled`；`missed` ↔ `missed`；`skipped` 是生成期派生状态（过期/暂停日/显式跳过），不进目标事件枚举，留在账本层 |

  补充边界：`uid` 是事件级身份；周期事件的单次实例仍需实例标识（RFC 5545 §3.8.4.4 RECURRENCE-ID 思路），本期不展开；事件级时区、提醒策略、投递渠道沿用既有各自字段，不在五维内重复建模。
- **迁移分期**：四期，每期分开写进入条件、机器判据（可跑出 0/1）、回滚动作、影响面。任一期不满足退出判据，不进入下一期。

  **P0 只读映射 / 影子投影（不改写真相源）**
  - 进入条件：本 ADR 合入；契约与写入路径零改动；现有 `routines.json` + `alarms.json` 仍是唯一真相。
  - 内容：在只读层（查询、`brief`、`.ics` 导出视图）加 Event 投影，从现有布尔字段推导五维；影子模型只算不写；附投影回旧字段的一致性自检。
  - 机器判据：新增测试对现有 fixtures 投影五维——`uid` 非空且同一事件改期前后 `uid` 不变；`rrule` 为空与 `oneOff=true` 一一对应；`deadline` 等于 `dueDate`；`status` 映射落在允许集合内；投影与旧字段推导不一致的样例数 = 0。判据命令：`python -m unittest discover -s code/tests -p "test_events_p1.py"` 退出 0（投影用例在 `TestWindowProjection`：覆盖 `rrule` 空与 `oneOff` 对应、`deadline` 等于 `dueDate`、`status` 落在允许集合、`uid` 改期前后稳定；独立的投影一致性套件从未落地，故「投影与旧字段推导不一致的样例数 = 0」一项当前没有机器判据）。
  - 回滚：删除投影模块与对应测试；旧链路无任何改动，无数据需要回退。
  - 影响面：`.ics` 导出只读消费投影；**事件级 UID 由稳定事件身份生成，不能沿用 `ocid`**（`ocid` 是 occurrence 实例身份，二者必须在投影里分开；实例级导出另走 RECURRENCE-ID 思路，本期不展开）；审计 / history 不写新表，`history.db` 不改 schema。

  **P1 双写：新模型与旧字段并行，旧真相源为准**
  - 进入条件：P0 判据全绿；影子投影在观察期内无不一致记录。
  - 内容：写入路径（改期 / 取消 / 完成 / 停用等）在写旧字段的同时，派生一份新模型影子副本（独立影子存储，不进 `routines.json` 主文件）；读路径仍读旧字段；每次写入留双写一致性记录。
  - **双写防漂移（本期最大风险）**：双写期间旧 JSON 是唯一真相，新模型是派生副本；每次写后做五维逐项 diff，不一致计数 > 0 即告警并以旧值覆盖影子副本；禁止影子副本反写旧字段（沿用 `docs/architecture.md` §5 规则 1「派生永不反向写入真相」）；对账结果落审计，不参与判定。
  - 机器判据：同一操作后影子模型五维与旧字段推导值逐项相等，不一致断言 = 0；对账脚本退出 0（不一致条数 0）；连续多次 `plan`/`due` 周期无漂移记录。判据纳入 `scripts/verify.ps1` 既有测试链，退出 0。
  - 回滚：关闭双写配置位，停止写影子副本；旧链路从未读过影子，回滚无语义残留；影子文件归档不删。
  - 影响面：`.ics` 仍由旧字段导出；审计以现有 `events` 表追加双写事件（`actor`/`source` 口径不变）；`history.db` 只追加事件行，不改既有列；历史不可变记录不动。

  **P2 读切换：新模型成为读取真相，旧字段派生兼容**
  - 进入条件：P1 双写一致性连续达标；读切换方案经评审。
  - 内容：读路径（查询 / `brief` / `.ics` / 状态展示）改读新模型；旧字段由新模型派生回填，供尚未迁移的命令面兼容；契约 schema 以向后兼容方式新增五维字段。
  - 机器判据：读新模型得到的窗口与状态，在 fixtures 上与旧链路逐字段一致；命令面退出码与 stdout 契约不变（口径见 `docs/behavior-contract.md` §3）；全量回归 `python -m unittest discover -s code/tests -p "test_*.py"` 退出 0；快照对比测试通过。
  - 回滚：读开关切回旧字段；双写仍在期间旧字段未丢失；若新模型已独立写入，回滚需按影子副本对账重放。
  - 影响面：`.ics` 改由新模型渲染（UID / RRULE / STATUS 映射到 RFC 5545 属性）；审计记录新模型读取事件；`history.db` 既有数据保留，新行带 `uid`。

  **P3 写切换 + 旧布尔位退役（后续独立提案）**
  - 进入条件：P2 稳定运行；旧字段消费方清零。
  - 内容：写入路径只写新模型；旧布尔位标记 deprecated，下个 schema 版本移除；存量数据走幂等迁移代码（不手改状态文件，口径见 `docs/architecture.md` §7）。
  - 机器判据：新写入样例中旧布尔位出现次数 = 0；迁移后全量对账不一致 = 0；测试全绿。
  - 回滚：**不能只 revert 代码**——旧布尔位已被移除时，代码回滚无法重建被删字段；必须同时提供反向数据迁移（新模型 → 旧布尔位），或在新模型写入前保留旧表示直到迁移窗口结束。回滚前用迁移前后对账证明旧字段可逐项重建；旧 schema 版本保留一个版本周期。
  - 影响面：`.ics` / 审计 / history 全部走新模型；旧 history 不可变记录原样保留。
- **被采纳**：按 P0 → P1 → P2 → P3 渐进迁移；模型语义对齐 RFC 5545 的 UID / RRULE / STATUS 口径，但只取其身份与规则表达，不引入整套日历协议；工作日 / 节假日等本地语义留在外挂日期类型表。
- **被否决**：备选方案检索记录与被否理由（按 AGENTS「先搜寻，后自研」顺序：标准库 → 已有依赖 → 包注册表 → 现成工具 → 自研）。

  | # | 检索对象 | 用了它什么 | 为何不直接依赖 / 被否代价 |
  |---|---|---|---|
  | 1 | RFC 5545 iCalendar（[rfc5545](https://www.rfc-editor.org/rfc/rfc5545)，在线读原文）：§3.8.4.7 UID、§3.8.5.3 RRULE、§3.8.1.11 STATUS、§3.8.5.1 EXDATE | UID 稳定身份语义；RRULE/EXDATE 标准字符串形态；STATUS 状态枚举口径 | RFC 是日历交换协议，含组调度、请求/回复、日历代理等本项目用不到的方法体系；本项目是本地优先提醒/行程本，不做邀请-回复；现有状态机（ringing/acked/missed）比 RFC 的 TENTATIVE/CONFIRMED/CANCELLED 更细，需要映射层而非全量对齐 |
  | 2 | 仓库内既有契约（本地读）：`contract/routine.schema.json`、`contract/alarm-state.schema.json`、`contract/task.schema.json` | `task.owner` 枚举口径；alarm-state 状态机与终态规则；`ocid`/`seq` 稳定身份做法；`dateTypes`/`holidayOverrides` 外挂表 | 既有行为测试钉死了状态转换与幂等语义，迁移必须投影兼容，不能另起一套推翻重来 |
  | 3 | `python-dateutil` 的 `rrule` 模块（[文档](https://dateutil.readthedocs.io/en/stable/rrule.html)，PyPI 包）：RFC 重复规则的解析与实例展开 | RRULE 解析与展开可参考的语义对照 | 运行时引入第三方依赖，违反 D-012 已定的「tick 路径零第三方依赖、tzdata 仅测试层」口径；它不覆盖工作日/节假日外挂表语义；跨代可读要求下我们只存标准 RRULE 字符串，实例展开在代码侧自研一小段 |
  | 4 | `icalendar`（[PyPI](https://pypi.org/project/icalendar/)）与 `recurring-ical-events`（[PyPI](https://pypi.org/project/recurring-ical-events/)）：前者 RFC 5545 解析/生成，后者在其上做实例展开，依赖链含 `python-dateutil` 与时区库 | 完整日历库的能力边界参考 | 同 #3 的依赖链问题；当前 `.ics` 只是只读导出（`code/rtc_ics.py` 自述定位），不需要反向解析外部 `.ics`；引入整套解析器超出本期边界 |
  | 5 | Python 标准库（`datetime` / `zoneinfo` / `calendar`） | 时区与日期计算沿用既有口径（D-012） | 标准库无 RRULE 解析与实例展开器；实例展开需自研，范围限定 `FREQ=DAILY/WEEKLY/MONTHLY/YEARLY` + `BYDAY/BYMONTH/BYMONTHDAY` + `COUNT/UNTIL`，覆盖需求表 FR-1.4 |

  被否的具体方案：
  - ① **保留布尔拼装，继续加布尔位**（如 `yearlyAlarm`、`workdayOnly`）：字段组合爆炸，状态组合无法穷举测试；与需求表 §5 明确排除布尔拼装的口径冲突。
  - ② **直接换成 SQLite 存储模型**：违反 NFR-2.5 跨代可读（私有 schema / 数据库 30 年后不可读）；且本 ADR 边界不含存储迁移。
  - ③ **直接以 `.ics` 为写入真相源、废弃 JSON**：现状 `.ics` 只是只读导出；写入真相源切换是蓝图决策一的独立演进路线，本 ADR 不做（见「风险与明确不做」）。
  - ④ **引入完整日历库做运行时依赖**：代价同 #3/#4，依赖链与零依赖口径不匹配。
- **风险与明确不做**：
  - 风险：双写期间两套表示漂移（P1 已给防漂移规则：旧源为准、派生不反写、逐项 diff 告警）；投影对老账本特例误判；老账本缺 `ocid` 时 uid 回退算法稳定性不足。
  - **本 ADR 不落地存储迁移**：不改 `routines.json` / `alarms.json` / `history.db` 的 schema，不新增持久化表。
  - **不改 `.ics` 为真相源**：`.ics` 仍是只读导出；源真相仍是现有 JSON 账本（现状口径）。
  - 不改对外命令面（子命令 / 参数 / 退出码）；不合并周期事件跨日实例状态；不做节假日联网抓取、国家→时区映射、歧义/不存在本地时间消歧（沿用 `docs/timezone.md` §6 边界）。
  - 本 ADR 不实现 RRULE 展开器，只定模型与分期；提醒策略（预提醒 / 阶梯预警）属另一条线，不在此定稿。
- **待裁决（需用户拍板，未自行定论）**：

  | 编号 | 待裁决口径 | 选项与代价 |
  |---|---|---|
  | O-01 | `owner` 取值词汇表 | ① `principal \| assistant`（对齐现有 `task.schema.json`；代价：表达不了「替某个具体的人」）；② `self \| <人名>` 自由文本（对齐需求表 §5；代价：校验弱、检索易分裂）；③ 枚举主体 + 别名表（代价：多一层映射维护） |
  | O-02 | `uid` 格式与生成规则 | ① `<slug>-<时间戳>@rtc-kit` 本地生成（可读，撞号靠时间戳兜底）；② UUIDv4 + 域名后缀（唯一性强，不可读）；③ 收敛现有 `id@rtc` / `id@YYYY-MM-DD` 双形态为一种（迁移期双形态并存，对账成本高） |
  | O-03 | 双写期间真相源口径 | ① 旧 JSON 为准、新模型纯派生（推荐，最稳；代价：P2 前新模型不能独立决策）；② 双写对等、字段级冲突裁决（代价：冲突规则复杂，漂移面最大）；③ 直接以新模型为准、旧字段兼容回写（代价：等于提前进入写切换，回滚成本高） |
  | O-04 | `rrule` 存储位置 | ① 存进 routine 配置文件（与窗口同处，可读；代价：旧解析器需容错未知字段）；② 影子/投影层生成，不进主配置（主配置干净；代价：每次查询要推导）；③ 未来落 `.ics` 标准字段（跨代可读好；代价：与现状 `.ics` 只读定位冲突） |

- **待裁决回填（2026-12-12，只记录既有结论，不改本决策口径）**：
  - O-01 / O-02 由 D-017 采纳③ 定下：`owner` 默认 `self`、替别人记 `other:<name>`；`uid` = UUIDv4 + `@rtc-kit`，旧 id / ocid 进 `aliases`。
  - O-03 分两段：P1 期间按 D-017 以旧 JSON 为准、新模型纯派生；P2 起按 D-020 以 `calendar/<YYYY>.ics` 为唯一真相、旧 `routines.json` / `alarms.json` 迁移后转只读历史。
  - O-04 由 D-017 采纳③ 与 D-020 采纳⑤ 定下：RRULE 直接存 RFC 5545 标准字符串，随事件记录落 `.ics` 的 `RRULE` 属性；解析与展开引擎见 D-018。
- **影响**：本 PR 仅文档层追加本 ADR；目标态后续会触及 `contract/*.schema.json`、`code/rtc_core.py`、`code/rtc_ics.py` 与对应测试，均在后续分期提案中落地，本 PR 不改代码与契约。
- **复审条件**：进入 P1 前复核投影一致性数据；五维取值口径在 O-01 ~ O-04 裁决后回填本 ADR；任一期判据连续不达标，回退上一期并在本文件新增决策条说明。

## D-014 取消意图落独立旁路文件，当天 TTL，告警复用 #78 节流

- **日期**：2026-11-27
- **决策**：新增运行时旁路 `state/intents.json` 登记未落地的取消意图；幂等键 `(window_id, 日期)`，当天有效（跨日自动失效）；due 核对到未落地意图时不响，告警走既有 `emit_alert_once`（`guard.json` 按天去重）。
- **背景**：issue #83 现场，坏 shim 让 `cancel` 退出码 127、一字未执行，账本全程 `pending`/`missed`，系统对「用户说过要停」没有任何留痕。#78 只做了账本 vs 计划对账，缺意图 vs 账本这一半。
- **被采纳**：① 独立 JSON 旁路，与 `guard.json` / `heartbeat.json` 同类，不进 `contract/` schema、不进仓库树；② TTL 取当天，意图只在登记当天压制对应窗口；③ 告警复用 #78 既有节流机制，不另建第二套去重口径。
- **被否决**：① 把意图字段塞进 `alarms.json`——账本由 plan 生成，cancel 失败时账本不变，意图无处可塞；② 新建一套意图告警节流——`guard.json` 已按天去重，两套口径会出现「一边报过、一边没报」；③ 意图永久有效——用户改主意后窗口会被无限期压制；④ ack 侧同款核对一并做——属 #17 P2，跨范围，单列后续提案。
- **影响**：`code/rtc_core.py`（意图登记 / 清理 / 核对）、`code/rtc_brief.py`（status 展示）、`docs/behavior-contract.md` §5d、`docs/architecture.md`、`code/tests/`。
- **复审条件**：ack 侧核对落地（#17 P2）时，评审本文件是否扩展为通用「用户意图簿」。
- **复审回填（2026-12-12，只记录既有结论）**：ack 侧核对已落地——意图登记按 `kind` 分流，`INTENT_KINDS = ("cancel", "ack")` 且 `register_ack_intent` 在位（`code/rtc_core.py:864`、`:942`）。评审结论：旁路文件仍按天 TTL、仍不进契约 schema，未升级为通用意图簿；本条目「取消意图」的范围不变。

## D-015 L0/L1 中文时间解析用标准库自研，不引第三方 NLU 库

- **日期**：2026-11-28
- **决策**：交互入口的中文时间短语解析（NLU L0 词表 + L1 本地时间计算）落在新模块 `code/rtc_nlu.py`，纯标准库（`re` / `datetime` / `zoneinfo`），不接 LLM、运行时零第三方依赖；判定链路保持不依赖它。
- **背景**：需求表 FR-1.1 / FR-1.2 要求「下周三下午 3 点」「半小时后」「下个月 1 号」这类相对时间可本地录入；NFR-4.2 要求高频动作不走 LLM，NFR-4.3 要求无网可用。既有架构里「把明天八点叫我解析成结构化操作」原本划给模型层，但封闭词表内的一次性时间点可以确定性算出来，不必每次唤醒模型。
- **被采纳**：① 封闭词表 + 正则抽取日锚点 / 时刻 / 相对时长，日期算术走本地墙钟，时长叠加走 UTC 往返；② `now` 由调用方注入，模块内部不读系统时间，保证可回归、可复现；③ 周期 / 集合类表达明确抛 `UnsupportedExpression`，不降级成单次时刻；④ 只被 `rtc_once.py` import，tick 路径隔离有静态 + 运行时双重测试断言。
- **被否决**：① 引入通用自然时间库（dateparser / chrono 系等）——带来运行时第三方依赖，与「tick 零第三方、无网可用」冲突，且库自身的歧义口径不可控；② 直接交给 LLM 解析——违背 NFR-4.2 / 4.3，同一输入不保证同一输出，不可回归；③ 在 `rtc_core` / `rtc_due` 内联解析逻辑——判定链路会染上交互层依赖，破坏单一入口与隔离边界。
- **检索记录**：按「标准库 → 已有依赖 → 注册表」顺序评估；标准库 `re` + `zoneinfo` 已覆盖本轮封闭词表；仓库既有依赖（jsonschema / coverage 等）与时间解析无关；未从注册表安装任何新包。
- **影响**：`code/rtc_nlu.py`、`code/rtc_once.py`、`code/tests/test_nlu.py`、`docs/nlu-l0-l1.md`、`docs/behavior-contract.md`、`docs/README.md`、`TASKS.md` 待补台账。
- **复审条件**：若后续接 RRULE 周期事件、裸周几缺时刻的交互确认、或 L2 模型兜底，单独立项；开放表达不在本模块内消化。
- **现状回填（2026-12-12，只记录既有结论）**：被采纳④「只被 `rtc_once.py` import」已不成立——事件写命令层在 `create --when` 路径惰性 import 本模块（`code/rtc_event_cmd.py:226`），隔离测试的允许清单也已含该文件（`code/tests/test_nlu.py:485`）。判定链路（`plan` / `due` / `ack` 与核心模块）仍不 import，模块级隔离边界不变。

## D-016 取消撤销的痕迹复用审计流，只恢复当天账本实例（FR-3.4）

- **日期**：2026-11-28
- **决策**：`cancel --undo` 的取消前快照直接取审计流里账本侧 `cancel` 事件的 `old.window`，不另建撤销底稿文件；撤销只还原今天账本里的这一次实例，不回滚 `cancel` 对时刻表的截断，也不动 `disable` 永久停用状态。
- **背景**：FR-3.4 要求误取消当天可恢复。审计层（`feat/audit-log`，PR #110）已经在每次账本侧 `cancel` 落了 `old`/`new` 窗口快照；再存一份撤销痕迹会形成两份可能漂移的真相源。
- **被采纳**：① 痕迹 = 审计流中最近一条 `action=cancel` / `source=cancel` 且 `old.window` 齐备的事件，按运行时区日历日判当天有效；② 恢复时逐字段还原快照，身份字段 `id` / `ocid` / `seq` 保持现状；③ 写入走既有 `rev` 乐观锁，冲突退出 2；④ 成功撤销落 `action=cancel-undo` 审计 + `kind=cancel-undo` history 事件。
- **被否决**：① 新建 `state/cancel-traces.json` 专门存撤销底稿——与审计流重复，且多一份需要并发维护与清理的状态文件；② 撤销同时回滚时刻表截断（一次性 `disabled` / 倒计时 `canceled` / `validUntil`）——会把「只恢复今天这次」扩大成「复活整段安排」，与 I1 不复活、I3 不误消的口径冲突；未来日期要恢复走 `enable` / `add-window`；③ 给撤销开独立子命令——违反命令面稳定约定，挂在既有 `cancel --undo` 上。
- **影响**：`code/rtc_core.py`、`code/rtc.py`、`code/rtc_audit.py`、`docs/behavior-contract.md`、测试 `code/tests/test_cancel_undo.py`。
- **复审条件**：若后续要求跨日撤销、或撤销连带恢复未来日期，单独立项重开本决策；当前有效期口径为「当天」。

## D-017 L2 P1 事件模型先落派生影子账本，旧 JSON 真相源不动

- **日期**：2026-11-28
- **决策**：L2 行程本第一段（P1）先建 Event 一等公民契约与离线投影，影子账本 `state/events.json` 由旧 `routines.json` / `alarms.json` 投影生成；旧 schema 与旧命令面原样保留，P2 起 `.ics` 才成为源真相，本 JSON 转只读缓存。（演进注：本条为 P1 时点口径，后续被 #182 P4 与 2026-12-21 并库取代——事件定义真相现为 JSCalendar 对象、统一收 `state/rtc.db`，见 `docs/state-rtc-db.md`。）
- **背景**：L2 要把一次性 / 周期 / 倒计时 / DDL 统一成带稳定 `uid`、`kind`、RRULE、`owner`、`deadline`、`status` 的事件一等公民。但旧 `routine` / `alarm-state` schema 被 373 条回归（2026-11-28 快照，`bfb90d7b` 树上实测；该日合入投影用例后为 410）与旧命令逐字节口径钉死，直接改旧 schema 会把行为改动与模型迁移混在一起。
- **被采纳**：① 新 `contract/event.schema.json` 与旧两份 schema 并存，旧 schema 一字不动；② `rtc_events.py` 纯标准库做影子账本读写、旧窗口 → Event 投影、旧 id ↔ uid 双向别名；`rtc_migrate.py` 是离线迁移骨架，默认 dry-run、写前自动备份、幂等跳过、`--rollback` 可恢复；③ 默认口径：`owner` 默认 `self`、替别人记 `other:<name>`；`uid` = UUIDv4 + `@rtc-kit`，旧 id / ocid 进 `aliases`；`rrule` 直接存 RFC 5545 标准字符串，不造自研 DSL；④ 事件栈不进 `plan` / `due` / `ack` tick 热路径，静态断言测试守住。
- **被否决**：① 直接改旧 `alarm-state` / `routine` schema 承载事件字段——旧命令面与既有测试会被波及，违背「一条不改全绿」；② P1 就写 `.ics` 真相源——日历序列化是 P2 的事，提前做会把两套真相源缝在一起；③ 事件模块被 `due` / `plan` 直接 import——tick 路径变重，违反确定性与零第三方依赖边界。
- **影响**：`contract/event.schema.json`、`code/rtc_events.py`、`code/rtc_migrate.py`、`code/tests/test_events_p1.py`、`docs/architecture.md`、`docs/behavior-contract.md` §5g、`contract/README.md`、`code/README.md`、`TASKS.md` T-016。
- **复审条件**：P2 切 `.ics` 真相源时复核影子缓存的重建与删除路径；P5 接入提醒策略时复核 `reminderPolicy` 形状；`owner` 词汇表收紧或校验规则另提案；`holiday` 类型不进 RRULE，留外挂日期类型表。
- **审计修订（2026-11-28，一致性审计 A2–A7）**：① `UNTIL` 改 date-time（当日 23:59:59 + 偏移），不用 date-only；② 契约补齐 `.ics` 往返七字段 `summary` / `categories` / `tzid` / `dtstamp` / `unknown` / `rev` / `crossYear`，`rev` 每次写操作 +1、落 `X-RTC-REV` 与索引；③ `end` 缺省与 `start` 同刻（零时长）；④ `createdAt` / `updatedAt` / `source` 不随 `.ics` 走；⑤ 新旧两套 UID 算法 P1 不收敛，旧 `id-<开始时间>` 回退算法仅兼容读取，P2 统一新 `uid`。口径明细见 `docs/behavior-contract.md` §5g。
## D-018 周期规则存 RFC 5545 RRULE 字符串，解析/展开引擎自研，不造 DSL、不引 dateutil

- **日期**：2026-11-28
- **决策**：L2 事件的周期规则直接存 RFC 5545 RRULE 字符串；解析与 occurrence 展开在 `code/rtc_rrule.py` 自研，仅用标准库 `datetime` / `zoneinfo` / `calendar`；不另造自研 DSL，不引入 dateutil。
- **背景**：FR-1.4 要求天/周/月/年重复与 RRULE 表达。候选路线有三条：① 存自研 DSL（结构化字段拼中文/私有串）；② 引入 dateutil 做解析展开；③ 存标准 RRULE 字符串 + 自研引擎覆盖所需子集。
- **被采纳**：③。RRULE 是 1998 年开放标准，与 `.ics` 同源同构，跨代可读；本阶段所需子集（`FREQ` 天/周/月/年 + `INTERVAL` / `COUNT` / `UNTIL` / `BYDAY` / `BYMONTHDAY` / `BYMONTH` / `WKST`）自研成本可控，闰年、月末、序号周几、`COUNT` / `UNTIL` 全局预算、跨年、DST 春秋切等边界由成组测试锁定；符合 AGENTS「标准库优先、先搜寻后自研」的约定，tick 路径保持零第三方依赖。
- **被否决**：① 自研 DSL——与 `.ics` 互导要再写一层翻译，两套语义容易漂移，也背离「`.ics` 是源真相」的方向；② dateutil——成熟但带第三方依赖，其 RRULE 实现覆盖大量本阶段不需要的键，且与标准库 `zoneinfo` 的 DST 口径需要再对齐；当前子集自研边界清晰，不值得为它背依赖。
- **影响**：新增 `code/rtc_rrule.py`、`code/tests/test_rrule.py`；`docs/behavior-contract.md` §7.1。occurrence 接入 plan / due / ack 的口径（`code/rtc_occurrence.py` 适配层、去重键、兼容红线）见 §7.2，不再单独立编号决策。
- **复审条件**：若后续需要 `BYSETPOS` / `BYWEEKNO` / `BYYEARDAY` 等未支持键，先评估 dateutil 替换自研引擎的成本与 DST 口径差异，再回本决策修订。
## D-019 周期中文表达产出 RFC 5545 RRULE，解析层开关门控写路径

- **日期**：2026-11-28
- **决策**：NLU 解析器增加周期分支。封闭词表内的天 / 周 / 月 / 年与每 N 周期，产出 RFC 5545 RRULE 字符串 + 首个 occurrence 的 DTSTART；周期解析由 `recurring` 开关门控，默认关闭，入口一次性契约行为不变。
- **背景**：FR-1.4 要求周期事件可录入；#108（D-013）只解析一次性时间点，整类周期表达被拒绝。P4 上半段先把确定性解析做掉，落库与 occurrence 展开归 P3 / P5，本层不接写路径。
- **被采纳**：① RRULE 直接存标准字符串（`FREQ` / `BYDAY` / `BYMONTHDAY` / `BYMONTH` / `INTERVAL`），不自造 DSL；② DTSTART 取注入 now 之后的下一命中槽位，今天槽位已过则顺到下一周期；③ 周期表达缺时刻默认 09:00；④ 工作日历 / BYSETPOS / 相对月末 / 第 N 周定位 / 隔周等形状抛 `UnsupportedExpression`，不猜、不降级；⑤ 开关默认 `False`，`rtc_once.py` 零改动。
- **被否决**：① 入口直接登记周期窗口——写路径与展开引擎未就绪，会把周期事件偷偷降级成单次；② 引入第三方自然时间库——破坏运行时零第三方依赖，且歧义口径不可控；③ 接 LLM 兜底——违背确定性与无网可用，同一输入不保证同一输出。
- **影响**：`code/rtc_nlu.py`、`code/tests/test_nlu.py`、`docs/nlu-l0-l1.md`、`docs/behavior-contract.md`、`TASKS.md`（T-019 新增，T-014 收窄）。
- **复审条件**：P3 展开引擎与 P5 写路径接线后，评估是否默认打开 `recurring`；BYSETPOS / 工作日历 / 节假日支持单独立项。
## D-020 L2 事件台账以 `.ics` 为源真相，SQLite 仅作可重建只读索引（P2）

- **日期**：2026-11-28
- **决策**：L2 行程本的事件台账以 RFC 5545 `calendar/<YYYY>.ics` 为唯一真相；`state/calendar-index.db` 只是可删可重建的只读查询索引；旧 `routines.json` / `alarms.json` 迁移后留在原地作只读历史。（演进注：本条为 P2 时点口径，后被 #182 P4 推翻——ICS 降为导出/交换出口，事件定义真相为 JSCalendar 对象并统一收 `state/rtc.db`。）
- **背景**：NFR-2.5 跨代可读（30–40 年）是决定性约束——30 年后软件可能全死，数据必须仍是开放标准纯文本。SQLite 与私有 JSON 库不可人类直读、会被 schema 演进绑架，不能作真相。P1 的 `state/events.json` 只是过渡期派生影子副本，P2 起 `.ics` 为准。
- **被采纳**：① 一年一个 `.ics`，按 `DTSTART` 年份归文件；跨年事件在相邻年份文件各留一段 `X-RTC-CROSS-YEAR` 交叉引用；② 索引 `rebuild` 从零扫描全部 `.ics` 灌入，查询结果与直扫 `.ics` 逐条对账；③ 冲突以 `.ics` 为准，索引陈旧只告警剔除、不反写真相；④ 迁移默认 dry-run，`--apply` 前自动备份（含 manifest 哈希），重跑幂等（别名命中保留原 UID），`--rollback` 按 manifest 恢复；⑤ RRULE 直接存 RFC 5545 标准字符串；owner / deadline / reminderPolicy / aliases / rev 等 RTC 专有字段走 `X-RTC-*` 扩展，未知属性原样保留带回；⑥ `--to-ics --apply` 写完 `.ics`、重建索引后，从 `.ics` 逐条重建 `state/events.json` 派生影子视图（幂等、只背契约字段、随备份回滚），让过渡期旧读路径（P3 适配器）读到的核心字段与真相一致。
- **被否决**：① SQLite 作事件真相——跨代不可读，NFR-2.5 直接否决；② 单一大 `.ics` 文件——多年后单文件过大、折行与合并冲突难处理，按年份拆分；③ 索引不一致时自动重建并覆盖——历史教训（三套修复器互相重建清空数据，见 `docs/architecture.md` §5 规则 3），读取路径只告警不修复；④ 迁移后不重建影子视图、仅在读路径加「`.ics` 比 `events.json` 新」的告警守卫——双写期适配器仍会读到陈旧数据，告警只暴露问题不消除问题，故否，选上面的方案 ⑥。
- **影响**：`code/rtc_ics.py` 双向序列化/解析层、`code/rtc_calindex.py`、`code/rtc_migrate.py --to-ics`、`docs/architecture.md` §5、`docs/behavior-contract.md` §3.3、测试 `test_ics_p2.py` / `test_calindex.py` / `test_migrate_ics.py`。
- **复审条件**：P3 RRULE 展开、P5 事件写路径接入后，复核迁移期双写口径；若后续做系统日历同步（NFR-3.6），单向导出副本另立决策，不回流改写 `.ics`。
## D-021 L2 P5 事件级 CRUD 命令落影子账本，提醒策略先存形状、档位计算留 P3

- **日期**：2026-11-28
- **决策**：P5 在 P1 影子账本之上落地事件级写命令 `create` / `edit` / `complete` / `cancel`（含当天 `--undo`）与 `owner` / `deadline` / `reminderPolicy` 持久化；写操作复用既有摘要守卫 + 排他锁，审计 + history 逐条留痕；`.ics` 写入、occurrence 展开、NLU 短语、查询导出分别留 P2 / P3 / P4 / P6。
- **背景**：验收要求「能记、能查、能改、能取消、跨年可查」，但 P2 真相源、P3 occurrence 层、P4 解析器都还没接线。先把事件级命令面与存储写通，后续 phase 在同一契约上叠档位计算与真相源切换，避免等所有口径拍板才动工。
- **被采纳**：① 命令实现独立成 `code/rtc_event_cmd.py`，不进 `plan` / `due` / `ack` tick 热路径；core 只做子命令路由，窗口级旧行为一字不变；⓪ 与 P4 解析器的字段映射：解析器输出 `dtstart`（tz-aware datetime），落账 `event.start = parsed.dtstart.isoformat()`，`end` 按窗口宽度 / 入参派生；命名差异不牵动 schema，解析器侧不改名；② 并发守卫沿用既有摘要（digest）+ `_exclusive_file_lock` 口径，冲突抛 `Conflict`（退出 2），不静默覆盖；③ 撤销只当天有效，按审计快照逐字段还原，`uid` / `aliases` / `createdAt` 保持不变，跨日 / 无痕迹 / 非取消态一律退出 4；④ `reminderPolicy` 形状对齐 event schema：`preRemind.minutesBefore` 锚 `start`、`ddlLadder` 锚 `deadline`、`snooze.minutes` 存默认时长；同 tick 优先级 阶梯 > 提前 > 到点，重合取最早；⑤ 事件契约补可选 `title` 字段（RFC 5545 SUMMARY 对应），P1 投影事件不带也仍合法；⑥ 审计动作 `create` / `edit` / `complete` / `cancel` / `cancel-undo`，`source` 前缀 `event:`；审计 / history 失败不阻断主流程。
- **被否决**：① P5 就做 occurrence 粒度的完成 / 平移——展开层是 P3 的事，提前缝会把事件级与实例级状态搅在一起；② 事件命令直接写 `.ics`——真相源切换是 P2 范围，影子账本口径不变；③ 给事件账本另造一套 rev 计数器——摘要守卫与既有配置文件口径一致，rev 字段留待 P2 真相源重构统一；④ 窗口级撤销 / snooze 在本 lane 重写——#113 / #114 各自在窗口层推进，合并后再收敛去重。
- **影响**：`code/rtc_event_cmd.py`、`code/rtc_core.py`（子命令注册与路由）、`contract/event.schema.json`（补可选 `title`）、`code/tests/test_events_p5.py`、`docs/behavior-contract.md` §5d、`code/README.md`、`README.md`、`TASKS.md` T-020。
- **复审条件**：P3 occurrence 接线时复核事件级 `complete` / `cancel` 是否需要拆到实例粒度，以及 occurrence snooze 幂等键（uid，日期，目标时刻）落地；P2 切 `.ics` 时复核事件写命令的落盘路径从影子账本切到日历文件；与 #113（窗口撤销）/ #114（窗口 snooze）/ #115（窗口提醒策略）合并后收敛重复语义；`title` 字段在 P1 投影补齐后再评估是否升为必填。

## D-022 L2 P6 查询：事件 + 旧窗口只读合并视图，周期事件按 occurrence 实例展开

- **日期**：2026-11-28
- **决策**：P6 交付只读查询面 `list` / `show`，事件（P1 影子账本；P2 起 `.ics` 为准）与旧窗口（`history.db`）两条来源并排呈现、用 `source` 列区分；`recurring` 事件交 P3 `rtc_rrule` 引擎按查询区间逐条展开成 occurrence 实例，每条带实例起点与 `ocid`；`show` 仍按事件定义返回；`.ics` 导出复用 P2 的 `rtc_ics.py` 序列化层，不自写第二份。
- **背景**：L2 验收要求任意日期 / 年份 / 跨年可查、关键词与类型 / 归属筛选、`.ics` 导出。occurrence 引擎在 P3、`.ics` 序列化在 P2，两段先后合入 P6 查询层；旧命令输出又被既有回归钉死，查询层不能改写旧窗口读路径。
- **被采纳**：① 新区块独立模块 `rtc_query.py`，纯标准库、不被 tick 热路径 import；② 区间三选一（`--date` / `--year` / `--from`+`--to`），筛选 `--q`（大小写不敏感子串、AND）/ `--kind once|recurring` / `--owner self|other:<name>`，口径与 #112 对齐、待收敛；③ 筛选在事件定义层做，命中后再展开实例；`once` 按 start 落区间，`recurring` 按引擎半开窗口展开，跨年事件两年各自出对应实例；④ 查询实例条数预算 `2000`，超限退出 4 提示收窄范围，不卡死、不静默截断；引擎侧 `MAX_OCCURRENCES` / `MAX_SCAN_YEARS` 双硬上限兜底死循环；⑤ 空结果退出 0，`--json` 纯 JSON 走 stdout，诊断走 stderr；⑥ 旧窗口行 `type` 补进 history 查询 SELECT（展示面不变），映射 once/recurring。
- **被否决**：① P6 自己写一份 RRULE occurrence 展开——引擎归 P3，重复实现会在合流时打架；② P6 自写 `.ics` 序列化——复用 P2 模块，避免两套序列化口径；③ 合并两条来源时按别名去重——影子账本与执行历史是两个视角，并列展示更不容易让用户误以为旧窗口被事件取代；④ 把 `--q` 分词或接 LLM 兜底——L2 保持确定性，不支持的表达明确无命中。
- **影响**：`code/rtc_query.py`、`code/rtc_core.py`（新子命令接线）、`code/rtc_history.py`（SELECT 补 `type`）、`code/tests/test_query_p6.py`、`docs/behavior-contract.md` §5d、`code/README.md`、`TASKS.md` T-023。
- **复审条件**：#112 收敛后合并事件侧与旧命令侧的 `--q` / `--kind` 匹配函数；事件 `title` / 标签字段由 P5 写入侧落地后扩 `--q` 检索池；occurrence 级取消 / 改期（单条实例推迟、取消）留待后续阶段。

## D-023 宿主落地口径：每轮注入落在 user 消息末尾、RTC_NOW 只告警、备份留 14 份、安装留痕

- **日期**：2026-12-07
- **决策**：① 每轮权威时间注入走宿主 `pre_llm_call` 钩子（包装脚本输出 `{"context": ...}`），内容落在**本轮 user 消息末尾**；不承诺 system 消息位置。② `RTC_NOW` 生产环境一律清空，`rtc.py status` 检测到它只多打一行告警（文本行 + 仅在此时出现的 `rtc_now_warning` 字段；`--context` 末尾追加 `[RTC 告警]`），判定与退出码不变。③ 备份冷备默认保留份数 30 → **14**。④ 安装器收尾写 `<工作区>/state/installed.json` 作为版本留痕，回滚按它比对。
- **背景**：#183 实测 Host（Hermes v0.23.5）的 shell hooks：`on_session_prompt` 是观察者钩子（返回值丢弃）、`pre_llm_call` 每轮一次且把 `{"context": ...}` 拼进本轮 user 消息。`AGENTS.md`「时间只以注入为准」写的 system 位置，shell hook 达不到。
- **被采纳**：① 注入点接受 user 消息末尾，system 位置留待宿主插件 `select_context()`（另一 issue），本 issue 不承诺；② 告警**只读不干预**，本地回放继续用 `RTC_NOW`；`status --json` 不无条件新增字段（正常运行时与既有输出逐字节一致）；③ keep 默认 14 = 约半月冷备，安装器只补缺失键，用户已写的值不覆盖（`--force` 除外）；prune 按文件名里的日期排序并对当日包豁免，改过 `zipPrefix` 的盘上不误删；④ manifest 的 `version` 取 git sha（无 git 退到包版本，都没有写 null），`tzdata` 缺失写 null 表示走系统库。
- **否决**：① 直接用 `on_session_prompt` 做每轮注入——返回被丢弃，且语义是审批提示；② 用 `action: block` / 非零退出码当钩子报警——会毙掉整轮对话；③ 把 `RTC_NOW` 从 `plan`/`due` 里删掉——本地回放要用；④ 让 `status --json` 恒定输出 `rtc_now_warning: null`——破坏既有消费者的逐字节兼容；⑤ 保留份数改成 7 或 30 折中——14 份覆盖两周边际（每周一份 zip）又不超过单盘容量预期。
- **影响**：`install.py`、`code/rtc_brief.py`、`code/rtc_archive.py`、`code/rtc_core.py`（`backup --keep` 帮助文案）、`platform/hermes.md`、`docs/RESTORE.md`、`docs/behavior-contract.md` §5d、`docs/troubleshooting.md`、`docs/remote-sync.md`、测试 `test_install.py` / `test_backup_layers.py` / `test_rtc.py`。
- **复审条件**：宿主插件能插 system 消息时改注入点并同步改 `AGENTS.md`；`tzdata` 成为硬依赖时改 manifest 语义；备份容量吃紧或换更大盘时复核 keep 14。

## D-024 一次性窗口最小 5 分钟（= 一个 tick），结束点加 90 秒宽限且只对 `oneOff` 生效

- **日期**：2026-12-08
- **决策**：`rtc_once.py` 的 `--window-min` 默认值与下限都提到 **5 分钟**（显式小于 5 直接拒绝，退出 `2`）；一次性窗口的**结束点**统一加 **90 秒宽限**，命中判定、`due` 的过期转 `missed`、`plan` 的过期判定三处共用 `one_off_effective_end` 一份口径；周期 / 倒计时窗口的判定逐字不变。
- **背景**：issue #173。宿主的 `due` tick 落在整分之后（如 `11:35:00.5`），默认 4 分钟的 `11:31–11:35` 窗口在 `now <= end` 精确比较下必然失败：窗口永不投递，以 `missed` / `fireCount=0` 收场。修复前必须先把「支持的延迟策略 / 一次性最小宽度」定死，否则改一个数字只是换个地方踩同一个坑。
- **被采纳**：① 最小宽度 = 一个 tick，规律抽象成「窗口至少要跨过一个 tick」，不再留「比 tick 窄但仍能命中」的假希望；② 宽限只加在结束点、只给 `oneOff`——起点前不该提前响，周期窗口的 `expectFires` 算术不能被宽限悄悄改掉；③ 90 秒 < 一个 tick，所以 `11:40:00.5` 这类下一 tick 的判定仍是 `missed`，宽限不变成「任意陈旧都补响」；④ 三处判定抽成单一 helper，避免「修了命中、漏了 missed」的半修状态。
- **被否决**：① 把 `due` 改成「窗口 `end` 之后一个 tick 内都算命中」——等于给所有窗口加宽限，周期窗口的响铃次数跟着变，破坏 `expectFires` 契约；② 只在 `rtc_once.py` 里把默认值调成 5、不动 `due`——`11:30–11:35` 这种恰好卡在 tick 上的窗口仍然会漏，只是概率变小；③ 宽限放到 5 分钟（一个 tick）——会把「上一 tick 就该 missed」的窗口追补响一次，用户的「错过了」语义被糊掉；④ 在 `rtc_once.py` 里自建重试队列——违背「不建进程内 Scheduler」的既有决定。
- **影响**：`code/rtc_core.py`（`ONCE_GRACE_SEC` + `one_off_effective_end` + 三处判定）、`code/rtc_once.py`（默认值 / 下限）、`install.py`（自检窗口宽度随下限提到 5）、`skills/alarm-clock/SKILL.md`、`docs/behavior-contract.md` §2.2、`code/tests/test_once_entry.py`。
- **复审条件**：若宿主 tick 周期改成非 5 分钟，最小宽度与宽限要按新周期重算并同步 `ONCE_MIN_WINDOW_MIN`；NLU 事件路径的 `_NLU_WINDOW_MINUTES`（仍在 `rtc_event_cmd.py`，属事件 lane）是否跟随本口径，待事件写路径接线后统一。

## D-025 `--now` 只用于只读与预演，写命令默认拒绝

- **日期**：2026-12-15
- **决策**：`--now` 在只读查询（`now` / `status` / `schedule` / `history` / `stats` / `events` / `list` / `show` / `export` / `delivery` / `simulate` / `brief` 无 `--sync`）与 `due --dry-run` 预演下放行；其余写命令带 `--now` 一律退出 `3`，stderr 说明原因，不改账本 / 备份 / Git。隔离测试环境用 `RTC_TEST=1` 显式放行写路径的确定性测试。不留 `--allow-fake-time` 之类的用户可传口令。
- **背景**：issue #170 的事故——代理用 `--now` 验证提醒，把假时刻写进真实账本，`ack --text` 把测试文本落进 `ackText`，用户当天真实完成时间再也写不回去。owner 2026-12-07 定「`--now` 一律只读」，但 #176 分支实现为「默认拒绝、`RTC_TEST=1` 或 `--allow-fake-time` 放行」，两套口径并存。2026-12-15 owner 裁决：真本子永远锁死，只在隔离测试环境放行。
- **被采纳**：① 只读白名单按命令面判定，新增只读命令需显式加入；② `brief --sync` 会写 `AGENTS.md`，带 `--now` 同样拒绝；③ `due --dry-run` 已在影子副本运行、不写真账本，放行；④ `RTC_TEST=1` 是测试专用环境变量，不是用户口令——正常运行时不会设置。
- **被否决**：① `--allow-fake-time` 显式放行——用户一旦传口令就能把假时刻写真账本，等于没锁；② 让测试改用真实时间或全部改 dry-run——675 处写命令用例依赖注入时刻，重写代价大且丢掉写路径的可复现验证；③ 只改文档不动代码——事故仍可复现。
- **影响**：`code/rtc_core.py`（`_NOW_READ_ONLY_CMDS` + `fake_time_allowed` + `main` 入口门禁）、`code/rtc_wake.py`（独立入口复用 `fake_time_allowed`，写标记前拦截）、`code/rtc.py`（用法头）、`code/tests/` 各文件的测试环境标记 `RTC_TEST=1`（`dict(ENV)` 自动继承；进程内调 `rtc.main` 的两个 postpone 测试类用 `patch.dict`）。
- **复审条件**：新增带 `--now` 的写命令时确认它默认被拒；新增只读命令若需 `--now` 回溯，加入白名单并补用例；宿主若提供隔离沙箱，再评估是否放宽 `RTC_TEST=1` 以外的放行条件。

## D-026 重复代码度量选 pylint duplicate-code，阈值 < 3%，只扫生产代码

- **日期**：2026-12-29
- **决策**：选 `pylint`（PyPI，GPL-2.0-or-later，仅开发依赖、不随包分发）的 `duplicate-code` 作为重复代码通道；命令固定为 `--disable=all --enable=duplicate-code --reports=y --persistent=n --fail-under=0 --ignore-paths='^code/tests/' code install.py`，最小相似行数保持 pylint 默认 4；`scripts/check-duplication.ps1` 解析报告里的 `percent duplicated lines`，≥ 3% 即失败，接入 `verify.ps1` 静态段与 CI `static` job。
- **背景**：T-009 要求评估 `jscpd`（Node）与 `pylint` 两条路并选「不需要第二套包管理器」的那个。仓库工具链是 Python 3.11/3.13 + pip（`ruff` / `mypy` / `coverage` / `vulture`），CI 只有 `setup-python`，没有 `package.json` 或 Node 版本约束。D-010 曾否掉用 pylint 替代 vulture 做未使用检查，但那是另一条通道；本条只启用 `duplicate-code`，不打开 pylint 的其他检查器，不与其「入口唯一」冲突。
- **实测**：2026-12-29 本机 pylint 4.2.1 / Python 3.15.3。① 默认范围（含 `code/tests`）：分析 56177 行，重复 2652 行，**4.744%**，119 条 R0801，退出码 8；重复几乎全部来自测试夹具（`_fixture_routine`、`_run` 等跨测试模块自包含的样板）。② 排除 `code/tests`（与 vulture / mypy / coverage 的扫描范围一致）：分析 26435 行，重复 144 行，**0.547%**，22 条 R0801，退出码 0（配合 `--fail-under=0`）。
- **被采纳**：① 用 pip 生态的 pylint，不引入 npm；② 扫描范围限于生产代码 `code/*.py` 与 `install.py`，排除 `code/tests`——测试夹具刻意保持每个模块自包含，其重复不计入生产代码重复率；③ 最小相似行数维持默认 4，不放宽；④ `--fail-under=0` 只用于让 pylint 无条件产出报告，实际 3% 判据由脚本按报告里的真实重复率执行，不含糊评分；⑤ `pylint>=4.0` 进 `pyproject.toml` dev 依赖并在 `MANIFEST.md` 登记来源与许可。
- **被否决**：① `jscpd`——需要 Node + npm 第二套包管理器，与 `AGENTS.md`「禁止引入第二套包管理器」和 CI 单一 Python 环境冲突；② 把 `code/tests` 计入重复率——4.744% 被夹具样板放大，按它要么给测试引入共享 fixture 抽象（改动面大、降低用例独立性），要么不得不放宽判据，而目标针对的是「同类逻辑散在多个模块」的生产代码；③ 调高 `--min-similarity-lines` 到 5 / 6 / 8 / 10 来压数字（实测 0.312% / 0.239% / 0.076% / 0.042%）——属于放宽检测灵敏度凑数，明确禁止；④ 用 pylint 自带评分或 `--fail-under` 当阈值——评分（9.98/10）不表达「重复行占比 < 3%」，必须读报告数值判定。
- **影响**：`pyproject.toml`、`MANIFEST.md`、`scripts/check-duplication.ps1`、`scripts/verify.ps1`、`.github/workflows/tests.yml`、`AGENTS.md`、`README.md`、`TASKS.md` T-009。
- **复审条件**：生产代码实测重复率逼近 3% 时按 R0801 清单逐块抽公共逻辑；若 pylint 改版调整 `Duplication` 报告表格式，同步更新解析器并保持最小相似行数 4 不变。

## D-027 锁协议已收敛为持久 sidecar + 操作系统持锁，T-012 以双进程实机验收收口

- **日期**：2026-12-29
- **决策**：确认外部审计发现 ① 的锁实现（`25e507b`，随 `631f2dc` 修两平台锁成员取值）已合入 main 并成为唯一写协议；旧「按 mtime 判陈旧、接管锁」的 `_LOCK_STALE_S` / `_try_acquire_lock` 在 `rtc_core` 内零命中（`rtc_due_wake.py:164` 另有同名 `_try_acquire_lock`，是复用核心层 sidecar 锁的唤醒互斥，不属于旧接管协议），两套协议不存在重叠期，无需再停旧写手或改生产代码。T-012 以实机证据 + 回归用例收口为 done。
- **背景**：`docs/attribution.md` 记录迁移前提是「先停掉所有旧写入者，两套锁协议不能同时跑」；T-012 一直挂 todo 等待合并与实机验证。
- **被采纳**：① 维持 `_exclusive_file_lock` 的持久 sidecar + `msvcrt.locking` / `fcntl.flock` 内核持锁，CAS（`expected_rev` / `expected_digest`）作为不遵守协议的写者兜底；② 在隔离临时工作区用真实 `plan` 生成 `state/alarms.json`，再起两个进程持同一 `rev` 基线并发调用 `atomic_write`，实测一成一败（退出 0 / 退出 2 `CONFLICT`）、终态仅一方的完整写入、sidecar 常驻；③ 将该场景固化为 `code/tests/test_rtc.py` 的 `TestLockOwnership.test_dual_process_concurrent_write_same_alarms_json`。
- **被否决**：① 为 T-012 重构生产写协议——现有实现已满足判据，改动只会引入风险；② 让等待方静默重试覆盖——会掩盖并发冲突；③ 合并内核锁与 CAS 两条独立防线——按 AGENTS.md「校验冗余保留」，二者拦截的是不同层级的并发风险。
- **影响**：`TASKS.md` T-012、`DECISIONS.md` D-027、`code/tests/test_rtc.py`（新增 1 条回归用例）。生产代码零改动。
- **复审条件**：引入不遵守本协议的外部写者、或把状态迁到网络文件系统时，重验 `flock` / `msvcrt.locking` 语义与 CAS 兜底。

## D-028 一次性提醒登记时创建宿主原生 one-shot 任务，实现准点投递（方案 E）

- **日期**：2026-12-29
- **决策**：`rtc_once.py` 在 oneOff 窗口写入 / `plan --force` 成功后，按显式开关调用独立宿主适配层 `code/rtc_oneshot_host.py`，只读查重后创建一条宿主原生一次性定点任务（默认 `repeat=once`、执行完自灭、exact 不 jitter），准点跑 `rtc_due.py` 并投递 stdout；主 `rtc-due` 的 `*/5 * * * *` 一字不改，继续做 5 分钟 tick 兜底，不引入常驻进程。
- **背景**：#296 / #297 用户裁决「一定要准点」且「不改主 cron、不常驻」。主 tick 每 5 分钟才跑一次，一次性窗口最迟可能晚约 5 分钟才响；20:45 主 tick 与准点 one-shot 的潜在重复由既有 `fireCount` / `expected_rev` CAS / `_DueConflict` 幂等机制收口。本机 Hermes v1.1.2 只读核实：`cron create` 支持绝对 ISO 一次性时刻，源码明确 "Never early; one-shots and manual runs are exact"，`--no-agent --script rtc_due.py --deliver weixin --catch-up off --timezone Asia/Shanghai` 直接跑脚本不调模型。
- **被采纳**：① 宿主无关边界：Hermes CLI 只出现在 `rtc_oneshot_host` 薄模块中，`rtc_once.py` 不硬编码任何宿主命令；② 默认关闭（`RTC_ONESHOT=1` 或 `rules/host.json` 的 `oneshot.enabled: true` 才启用），未配置宿主的现有测试与行为逐字不变；③ 时区只认 `routines.json` 的 IANA 名，只有固定偏移 `tzOffset` 时明确跳过、不伪造时区；④ 目标时刻须晚于 `rtc_clock.now(tz)`，创建前 `cron list` 只读查同名 job 保证幂等；⑤ 任何宿主失败（CLI 缺失 / 超时 / 非零退出 / list 失败）仅一行降级提示、退出码仍 0、绝不回滚已写入的 `routines.json`；⑥ 成功与降级分别给准确的 H 口径文案（精确触发 + 5 分钟兜底 / 窗口 + 最迟约 N 分钟前发出）。
- **被否决**：① 方案 B（缩短主 cron 周期）——24h 执行开销由 1.03h 增至 5.14h，属「有条件可接受」但显著增加无意义 tick 与负载，且仍不能保证准点；② 方案 C（常驻进程 / 自建 Scheduler）——与「不常驻」及既有「不建进程内 Scheduler」（D-024）冲突；③ 把 Hermes CLI 直接散进 `rtc_once.py` 主链路——破坏宿主无关边界，默认关闭时也无法保证零调用；④ 让 one-shot 失败回滚 `routines.json` 或把退出码改成非 0——已登记提醒必须保住，主 tick 仍能兜底。
- **影响**：`code/rtc_oneshot_host.py`（新增）、`code/rtc_once.py`（开关接线与 H 口径文案）、`code/tests/test_oneshot_host.py`（新增，隔离 fake CLI + `HERMES_HOME`）、`docs/host-oneshot.md`（新增）、`skills/alarm-clock/SKILL.md` §3、`CHANGELOG.md`。
- **复审条件**：宿主若更换 CLI 或调度语义，只改 `rtc_oneshot_host`；`brief` / `schedule` 的「下一档」如需补「最早可投递时刻」另立低成本改动；#183 ② 的例外仅限本方案按需创建的临时 one-shot job，不得扩展为常驻或周期性新增 cron。
