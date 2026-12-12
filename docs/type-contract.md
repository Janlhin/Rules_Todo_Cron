# 类型契约：JSON Schema 与 TypeScript（#197）

本仓库采用 **schema-first**：`contract/*.schema.json` 是唯一运行时契约；`types/*.ts` 只是从它生成的编译期类型镜像。

## 生成与检查

```bash
python scripts/generate_types.py          # 生成 types/jscalendar.ts
python scripts/generate_types.py --check  # 校验生成物是否漂移（CI 门禁）
```

生成物必须入库。CI 重新生成后逐字节比对，不一致即红；手改 `types/jscalendar.ts` 不算修复，改 schema 后重新生成才算。

## 边界

| 层 | 职责 | 工具 |
|---|---|---|
| 形状与硬约束 | 运行时唯一权威 | JSON Schema Draft 2020-12 |
| 编译期类型 | 只镜像 schema，不做校验 | `types/jscalendar.ts` |
| TS 运行时校验 | 软件版 D-Base 定案后接 | Ajv（读同一份 schema） |
| Python 宿主校验 | 保持零运行时依赖 | `code/rtc_jscalendar.py` 薄层 + `jsonschema` 测试 |

`allOf` / `not` 这类运行时约束**不进入** TypeScript 类型：例如「UTC 写法不许挂非 UTC 时区」由校验器拦，TS 只看 `timeZone?: string`。`x-rtc:` 扩展在类型里表现为 `[key: string]: unknown`；命名细则由 Python 校验器兜底。

## 变更规则

- 改字段 → 先改 schema，再跑生成器，最后提交更新后的 `.ts`。
- 新增 schema 文件 → 在 `scripts/generate_types.py` 登记输入输出，并补漂移测试。
- 不允许从 TS interface 反向生成 schema：那会让 Python 宿主失去唯一契约。
