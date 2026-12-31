#!/usr/bin/env python3
"""#182 P4：旧目录真相 → JSCalendar 对象账本 一次性迁移。

迁移口径（``docs/time-model.md``）：

- **对象是唯一真相**：把旧影子账本 ``state/events.json`` 与旧导出层 ``calendar/*.ics``
  里的事件定义投影成 JSCalendar Event 对象，落进 JSCalendar 对象账本（迁移时点为
  ``state/jscalendar.json``；2026-12-21 并库后统一收 ``state/rtc.db``，
  ``state/jscalendar.json`` 为兼容镜像，见 ``docs/state-rtc-db.md``）；
- **旧文件归档不删**：归档到 ``state/legacy/``，保留相对目录布局，manifest 留哈希；
  迁移后运行时不再读、不再双写这些旧真相文件；
- **执行态不进对象**：``state/alarms.json`` 当天窗口与 ack/missed 属运行账本 / 审计，
  不在本次迁移范围（time-model §9）；``rules/routines.json`` 仍是时刻表运行真相，原样保留。

四条硬性质（沿用既有迁移工具口径）：

- **默认 dry-run**：不带 ``--apply`` 只报告将迁移 / 归档什么，一字节不写；
- **幂等可重跑**：已归档的来源不重复拷贝，JSC 账本重跑产物稳定；
- **归档非破坏**：只复制不删除，旧文件原样留在原位供回滚核对；
- **失败留痕**：manifest 记录每条来源的哈希与归档位置，便于对账 / 回滚。

用法：

    python rtc_jscalendar_migrate.py --workspace <dir>            # dry-run
    python rtc_jscalendar_migrate.py --workspace <dir> --apply
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rtc_clock  # noqa: E402
import rtc_events as events  # noqa: E402
import rtc_ics as ics  # noqa: E402
import rtc_jscalendar_store as store  # noqa: E402

EVENTS_REL = Path("state") / "events.json"
CAL_DIR_REL = Path("calendar")

__all__ = ["plan_migration", "apply_migration", "main"]


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _sha256(path: Path) -> str | None:
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _legacy_sources(workspace: Path) -> list[Path]:
    """需要归档的旧真相文件：影子账本 + 整年 .ics 导出层。"""
    sources: list[Path] = []
    events_path = workspace / EVENTS_REL
    if events_path.exists():
        sources.append(events_path)
    cal_dir = workspace / CAL_DIR_REL
    if cal_dir.exists():
        sources.extend(sorted(p for p in cal_dir.glob("*.ics") if p.is_file()))
    return sources


def _catalog_legacy(workspace: Path) -> list[dict[str, Any]]:
    """读待迁移事件：已迁移工作区读当前 JSCalendar 账本，不回头读归档旧层。

    未迁移时沿用旧口径：优先 .ics 真相层，缺省回退影子账本。
    """
    if store.is_migrated(workspace):
        return store.load_catalog(workspace)
    if ics.calendar_dir(workspace).exists():
        return ics.load_all_events(workspace)
    return events.all_events(events.load_events(workspace))


def _routine_timezone(workspace: Path) -> str:
    routine = _read_json(workspace / Path("rules") / "routines.json") or {}
    tz = str(routine.get("timezone") or "").strip()
    return tz or "Asia/Shanghai"


def _rel_posix(path: Path, workspace: Path) -> str:
    """workspace 内相对路径，统一用 POSIX 斜杠（跨平台一致）。"""
    return path.relative_to(workspace).as_posix()


def plan_migration(workspace: Path) -> dict[str, Any]:
    """只读计划：算出将迁移的事件与将归档的旧文件，不写盘。"""
    legacy = _catalog_legacy(workspace)
    sources = _legacy_sources(workspace)
    archived = [
        {"source": _rel_posix(p, workspace), "sha256": _sha256(p), "exists": p.exists()} for p in sources
    ]
    return {
        "dryRun": True,
        "legacyEvents": len(legacy),
        "jscEvents": len(legacy),
        "archived": archived,
        "migrated": store.is_migrated(workspace),
    }


def _load_manifest(workspace: Path) -> dict[str, Any]:
    path = store.manifest_path(workspace)
    data = _read_json(path)
    return data if isinstance(data, dict) else {"entries": []}


def _save_manifest(workspace: Path, manifest: dict[str, Any]) -> None:
    path = store.manifest_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    path.write_text(payload, encoding="utf-8", newline="\n")


def apply_migration(workspace: Path, *, dry_run: bool = False) -> dict[str, Any]:
    """投影旧目录事件到 JSC 账本，并归档旧真相文件。

    ``dry_run=True`` 只返回计划，不写任何文件。已迁移工作区重跑不改写账本，
    仅补拷缺失的归档来源并刷新归档清单，保留迁移后的编辑与新增事件。
    """
    plan = plan_migration(workspace)
    if dry_run:
        return plan

    already_migrated = store.is_migrated(workspace)
    legacy = _catalog_legacy(workspace)
    time_zone = _routine_timezone(workspace)

    if already_migrated:
        # 已迁移：当前 JSCalendar 账本才是真相，重跑只补归档，绝不拿旧 .ics / 旧影子
        # 重建覆盖迁移后的编辑。
        converted = len(legacy)
    else:
        envelope = store.empty_envelope()
        converted = 0
        for old in legacy:
            try:
                jsc_event = store.legacy_to_jsc(old, time_zone=time_zone)
            except Exception:
                # 单条投影失败不阻断整批；坏对象不进真相层，留痕到审计由调用方补。
                continue
            store.upsert_event(envelope, jsc_event)
            converted += 1
        store.save_store(workspace, envelope)

    # 归档：复制不删除；已在 manifest 里的来源跳过，保证幂等。
    manifest = _load_manifest(workspace)
    entries: list[dict[str, Any]] = list(manifest.get("entries") or [])
    seen = {e["source"] for e in entries}
    legacy_root = store.legacy_dir(workspace)

    for source in _legacy_sources(workspace):
        rel = _rel_posix(source, workspace)
        if rel in seen:
            continue
        target = legacy_root / source.relative_to(workspace)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        entries.append(
            {
                "source": rel,
                "sha256": _sha256(source),
                "archived": target.relative_to(workspace).as_posix(),
                "archivedAt": rtc_clock.now().astimezone().isoformat(),
            }
        )
        seen.add(rel)

    manifest["entries"] = entries
    manifest["migratedAt"] = rtc_clock.now().astimezone().isoformat()
    manifest["version"] = 1
    _save_manifest(workspace, manifest)

    return {
        "dryRun": False,
        "legacyEvents": len(legacy),
        "jscEvents": converted,
        "archived": [
            {"source": e["source"], "archived": e["archived"], "sha256": e["sha256"]} for e in entries
        ],
        "migrated": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Migrate legacy catalog to JSCalendar ledger (#182 P4)")
    parser.add_argument("--workspace", required=True, help="工作区目录")
    parser.add_argument("--apply", action="store_true", help="真跑；缺省为 dry-run")
    args = parser.parse_args(argv)

    workspace = Path(args.workspace).resolve()
    report = apply_migration(workspace, dry_run=not args.apply)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
