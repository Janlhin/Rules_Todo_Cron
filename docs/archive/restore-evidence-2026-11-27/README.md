# 恢复演练原始输出 · 2026-11-27（归档说明）

本目录是 2026-11-27 一次性恢复演练的证据存档。为控制仓库体积，本次文档整改（删除提交之前最后一个提交：`66ec06b`）已把 42 个原始命令输出（`*.stdout.txt`、`*.stderr.txt`、`*.meta.txt`、`*hash*.txt`、`15-tree-ws.txt`、`16-tree-target.txt` 等）从工作树移除。

- **取回方式**：用 `git show 66ec06b:docs/archive/restore-evidence-2026-11-27/<文件名>`（或更早历史中 `docs/restore-evidence/2026-11-27/<文件名>`）逐个取回；整目录可 `git checkout 66ec06b -- docs/archive/restore-evidence-2026-11-27/`。
- **MANIFEST.txt** 保留完整清单与演练结论，是结论的单一权威。
- **drill-driver.ps1 + probe_zip.py** 可完整复现全部被移除的原始输出。
