# 治理与工具链决策

仓库治理规则与工程工具链（根目录白名单、静态检查、覆盖率、死代码与重复代码门禁、锁协议、生成类型镜像豁免）的决策条目：D-001 ~ D-011、D-026、D-027、D-029、D-030。完整决策索引见根目录 [DECISIONS.md](../../DECISIONS.md)。条目追加式、只增不改。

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

## D-011 根目录登记 CHANGELOG.md 与 SECURITY.md

- **日期**：2026-11-26
- **决策**：根目录白名单新增 `CHANGELOG.md`（变更记录）与 `SECURITY.md`（安全政策）；贡献指南仍留在 `docs/contributing.md`，不回根目录（沿用 D-001）。
- **背景**：治理骨架需要变更记录与私密报告入口；GitHub 对根级 `SECURITY.md` 有标准发现路径。两者都属根目录常设文档，不是临时补丁。
- **被采纳**：两个文件进根目录，并同步 `scripts/check-root-whitelist.ps1` 的 `allowedFiles`。
- **被否决**：① 把安全政策也挪进 `docs/`——`docs/incident-reporting.md` 只覆盖故障上报流程，不等于漏洞私密报告政策，且根级发现路径缺失；② 为两份文档新建子目录——单文件文档进子目录增加跳转成本。
- **影响**：`CHANGELOG.md`、`SECURITY.md`、`scripts/check-root-whitelist.ps1`、`.github/dependabot.yml`、`.github/pull_request_template.md`、`docs/README.md`。
- **复审条件**：无；随下次根目录布局评审一并复核。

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

## D-029 code/ 受限模块归并（修订 D-008）

- **背景**：D-008 要求核心按职责拆分、`rtc.py` 保留单命名空间薄壳。实际运行一个月后发现三组同域小模块过碎：`rtc_due.py`（91 行薄壳）与 `rtc_wake.py` 同属「due tick 判定 + 停摆唤醒」域；`rtc_calindex.py` 与 `rtc_jscalendar_migrate.py` 与 `rtc_migrate.py` 同属离线迁移/派生索引域，均不在 plan/due 热路径。
- **被采纳**：① `rtc_due.py` 并入 `rtc_wake.py`，入口以「无参或 `--due` = due tick、`--workspace` = 只读唤醒素材」消歧，部署面（`install.py`、`platform/jobs.example.json`、`platform/hermes.md`、`rtc_oneshot_host.py` 默认 script）同步改指 `rtc_wake.py`；② `rtc_calindex.py`、`rtc_jscalendar_migrate.py` 并入 `rtc_migrate.py`，公开 JSC 入口冠以 `jsc_` 前缀、新增 `--jsc` CLI；③ 保留 `rtc_plan.py` 薄壳（并入 `rtc.py` 违反薄壳原则，并入 `rtc_core.py` 属热路径禁区）。
- **被否决**：① 归并 `rtc_core.py` 等热路径大模块——开放 PR 正在改、且拆分本身仍是正确边界；② 为归并引入兼容 shim 再导出——vulture 死代码门禁会命中，直接更新 importer 更干净。
- **影响**：`code/` 模块数 39 → 36；`code/README.md` 模块表、相关测试导入与 `docs/runbooks/RESTORE.md` 命令同步；Hermes `rtc-due` / one-shot script 重装后生效。
- **复审条件**：热路径禁区模块的开放 PR 全部合入后，若 `rtc_core.py` 仍持续膨胀，再评估按域二次拆分。

## D-030 `types/jscalendar.ts` 登记为生成镜像，豁免 tsc 编译期校验（#453）

- **日期**：2027-01-02
- **决策**：仓库唯一的 `.ts` 文件 `types/jscalendar.ts` 明确登记为 JSON Schema 的**生成镜像**，不做 TypeScript 编译期校验：不新增 `tsconfig.json`，不在 `scripts/verify.ps1` 与 CI 接入 `tsc --noEmit`。其正确性由「schema 唯一真相源 + 确定性生成器 + 生成漂移门禁」保证，并在 `AGENTS.md`「未启用的通道」表中留痕。
- **背景**：issue #453 指出 `git ls-files` 全仓仅 `types/jscalendar.ts` 一个 `.ts` 文件，根与各目录无 `tsconfig.json`，`scripts/verify.ps1:66-68` 的「TypeScript 类型生成漂移」只跑 `scripts/generate_types.py --check`；`types/jscalendar.ts` 若出现语法/类型错误，漂移检查不感知，缺陷会直接交给下游使用者。该文件由 `scripts/generate_types.py` 从 `contract/jscalendar.schema.json`（Draft 2020-12 子集 `$defs` / `$ref` / `const` / `enum` / `type` / `properties` / `required` / `items` / `patternProperties` / `additionalProperties`）机械渲染，文件首行即 `// GENERATED FILE — do not edit.`；仓库无手写 TS 源码、无 TS 消费者、无 `package.json` 或 Node/TS 编译器依赖。
- **被采纳**：① 豁免编译期校验，但**保留并加严生成侧门禁**：`scripts/verify.ps1` 静态段的 `generate_types.py --check` 与 `code/tests/test_schema_types.py` 的 `test_generated_file_matches_schema` / `test_types_mirror_schema_constraints` / `test_check_mode_detects_drift` 共同断言「生成物 = 生成器(schema)」且关键形状（`uid: string`、`status` 联合类型、必填/可选、索引签名）正确；任何语法或类型写法缺陷都应修 `scripts/generate_types.py` 的渲染逻辑并重生成，禁止手改生成物。② 在 `AGENTS.md`「未启用的通道」表登记本豁免，指向 D-030，不做沉默略过。
- **被否决**：① 新增 `tsconfig.json`（`strict` + `noUncheckedIndexedAccess`）并在 `verify` 与 CI 接入 `tsc --noEmit`——为单个生成产物引入 Node/npm/TypeScript 第二套工具链与配置面，与 D-026「不引入 npm、CI 单一 Python 环境」的方向冲突；生成器输出本身是固定模板的合法 TS 子集，`tsc` 只能复核渲染结果，拦不住 schema 语义错误，且对零手写源码的镜像收益有限。② 只改 `types/jscalendar.ts` 补局部类型瑕疵而不登记决策——生成物下一次重跑即被覆盖，且豁免不落文档等于没有治理口径。
- **影响**：`AGENTS.md`「未启用的通道」表、`DECISIONS.md` 索引、`docs/decisions/governance.md` D-030；`scripts/verify.ps1`、`.github/workflows/`、`pyproject.toml`、`scripts/generate_types.py` 与 `types/jscalendar.ts` 均不改动。
- **复审条件**（命中任一条即重新评估并启用 `tsc --noEmit`，届时须同步登记推翻本条的新决策）：① 仓库出现手写 `.ts` / `.tsx` 源码或本地 TS 消费者；② `scripts/generate_types.py` 扩展了 Draft 2020-12 子集（如 `allOf` / `not` / 复杂 `$ref` / 联合类型嵌套），使渲染结果不再能被现有生成测试与漂移门禁充分覆盖；③ 生成漂移门禁（`generate_types.py --check` 或 `code/tests/test_schema_types.py`）被移除或放宽；④ 下游反馈生成类型出现实际编译错误。
