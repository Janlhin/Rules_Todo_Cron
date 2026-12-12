#!/usr/bin/env python3
"""从 JSON Schema 生成 TypeScript 类型（schema-first，#197）。

只覆盖仓库 `contract/*.schema.json` 实际使用的 Draft 2020-12 子集：
$defs / $ref / const / enum / type / properties / required / items /
patternProperties / additionalProperties。`allOf` 与 `not` 是运行时约束，
不进入类型层；它们的语义由 Python 校验器和 Ajv 负责。

用法：
    python scripts/generate_types.py
    python scripts/generate_types.py --check
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "contract" / "jscalendar.schema.json"
OUT = ROOT / "types" / "jscalendar.ts"


def pascal(name: str) -> str:
    parts = re.split(r"[^A-Za-z0-9]+", name)
    return "".join(part[:1].upper() + part[1:] for part in parts if part)


def literal(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def ts_type(schema: dict[str, Any], defs: dict[str, Any], fallback: str = "unknown") -> str:
    """把一个 schema 片段渲染成 TS 类型；未知形态退到 unknown，不猜。"""
    if "$ref" in schema:
        ref = str(schema["$ref"])
        if ref.startswith("#/$defs/"):
            return pascal(ref.rsplit("/", 1)[-1])
        return fallback
    if "const" in schema:
        return literal(schema["const"])
    if "enum" in schema:
        values = schema["enum"]
        if isinstance(values, list) and values:
            return " | ".join(literal(v) for v in values)
        return fallback

    kind = schema.get("type")
    if isinstance(kind, list):
        members = [ts_type({**schema, "type": k}, defs, fallback) for k in kind]
        return " | ".join(dict.fromkeys(members))
    if kind == "array":
        items = schema.get("items")
        if isinstance(items, dict):
            return f"{ts_type(items, defs, fallback)}[]"
        return "unknown[]"
    if kind == "string":
        return "string"
    if kind in ("integer", "number"):
        return "number"
    if kind == "boolean":
        return "boolean"
    if kind == "null":
        return "null"
    if kind == "object":
        return "Record<string, unknown>"
    return fallback


def render(schema: dict[str, Any]) -> str:
    defs = schema.get("$defs")
    if not isinstance(defs, dict):
        raise ValueError("schema 缺 $defs，无法生成类型")

    lines = [
        "// GENERATED FILE — do not edit.",
        f"// source: {SCHEMA.relative_to(ROOT).as_posix()}",
        "// JSON Schema 是运行时契约；本文件只提供编译期类型镜像。",
        "",
    ]
    for name, body in defs.items():
        if not isinstance(body, dict):
            continue
        type_name = pascal(name)
        if body.get("type") == "object" and isinstance(body.get("properties"), dict):
            required = body.get("required") or []
            lines.append(f"export interface {type_name} {{")
            for prop, spec in body["properties"].items():
                if not isinstance(spec, dict):
                    continue
                key = prop if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", prop) else literal(prop)
                optional = "" if prop in required else "?"
                lines.append(f"  {key}{optional}: {ts_type(spec, defs)};")
            patterns = body.get("patternProperties")
            if isinstance(patterns, dict) and patterns:
                lines.append("  // x-rtc: 命名细则由 code/rtc_jscalendar.py 在运行时校验。")
            if body.get("additionalProperties") is True or patterns:
                lines.append("  [key: string]: unknown;")
            lines.append("}")
        else:
            lines.append(f"export type {type_name} = {ts_type(body, defs, type_name)};")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="只检查生成物是否与 schema 同步")
    args = ap.parse_args()

    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    generated = render(schema)
    if args.check:
        if not OUT.is_file():
            print(f"[types] 缺生成物：{OUT}")
            return 1
        if OUT.read_text(encoding="utf-8") != generated:
            print(f"[types] 生成物已漂移，请运行 python scripts/generate_types.py：{OUT}")
            return 1
        print("[types] 生成物与 schema 一致")
        return 0

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(generated, encoding="utf-8", newline="\n")
    print(f"[types] 已生成 {OUT.relative_to(ROOT).as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
