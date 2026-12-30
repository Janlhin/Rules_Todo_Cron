# MANIFEST

第三方二进制、源码与参考对象的来源登记。**本仓库不分发任何第三方代码或二进制**，下表用于回答「这个东西哪来的、能不能用」。

字段：名称 · 来源 URL · 版本 · SHA256 · 用途 · 许可结论。未入库的条目标注「未入库」，SHA256 写「不适用」——不填假哈希。

| 名称 | 来源 | 版本 | SHA256 | 用途 | 许可结论 |
|---|---|---|---|---|---|
| snarktank/clawchief | https://github.com/snarktank/clawchief | commit `1fcd1b6`（2026-04-09） | 不适用（未入库） | 架构思想参考：优先级与自动决策分文件、单一真相源、单写者 | 仓库无 `LICENSE`，默认保留所有权利。**结论：不引入任何原文，只取不受著作权约束的抽象方法**，详见 `docs/attribution.md` |
| Python | https://www.python.org/ | 3.11 / 3.13（CI 双版本） | 不适用（运行时） | `code/*.py` 与 `install.py` 的运行环境 | PSF License，允许商用与再分发 |
| jsonschema | https://pypi.org/project/jsonschema/ | 4.26.0（测试依赖） | 见 `code/requirements-dev.lock`（SHA256） | 用 `contract/*.schema.json` 校验契约与实例 | MIT |
| ruff | https://pypi.org/project/ruff/ | 0.17.5（开发依赖） | 见 `code/requirements-dev.lock`（SHA256） | Lint 与格式化门禁 | MIT |
| mypy | https://pypi.org/project/mypy/ | 2.4.1（开发依赖） | 见 `code/requirements-dev.lock`（SHA256） | 类型检查门禁 | MIT |
| coverage | https://pypi.org/project/coverage/ | 7.17.3（开发依赖） | 见 `code/requirements-dev.lock`（SHA256） | 覆盖率度量与阈值 | Apache-2.0 |
| vulture | https://pypi.org/project/vulture/ | 2.16（开发依赖） | 见 `code/requirements-dev.lock`（SHA256） | 死代码门禁：未被引用的函数、变量、属性 | MIT |
| pylint | https://pypi.org/project/pylint/ | 4.2.1（开发依赖） | 见 `code/requirements-dev.lock`（SHA256） | 重复代码门禁：`duplicate-code` 重复率 < 3%（仅开发工具，不随包分发） | GPL-2.0-or-later |
| tzdata | https://pypi.org/project/tzdata/ | 2026.6（测试依赖） | 见 `code/requirements-dev.lock`（SHA256） | 仅测试层在 Windows 上补 IANA 时区库；运行时不依赖 | Apache-2.0 |
| actions/checkout | https://github.com/actions/checkout | v7（`3d3c42e5aac5ba805825da76410c181273ba90b1`） | 不适用（未入库；CI 按 40 位 commit SHA 固定） | CI 检出代码 | MIT |
| actions/setup-python | https://github.com/actions/setup-python | v7（`6d4fd22b20465ccc0f7354476588e8df7c9ca0e0`） | 不适用（未入库；CI 按 40 位 commit SHA 固定） | CI 准备 Python 运行环境 | MIT |

## 说明

- 开发依赖版本的单一来源是 `pyproject.toml`（精确 `==`）与 `code/requirements-dev.lock`（含每个分发包的 SHA256，CI 以 `pip install --require-hashes -r code/requirements-dev.lock` 强制校验）；本表版本列与锁文件保持一致，变更依赖须同步更新三者（H5）。
- GitHub Actions 只用 40 位 commit SHA 引用，且 workflow 顶层设 `permissions: contents: read`。
- 新增第三方二进制或源码前，必须先在本表登记并写明许可结论，否则视为未完成引入。
