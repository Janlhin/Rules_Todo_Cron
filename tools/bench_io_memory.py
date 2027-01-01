#!/usr/bin/env python3
"""issue #438 内存峰值基准：1 MiB / 8 MiB 镜像下的 file_digest 与读写峰值。

用法：python tools/bench_io_memory.py
输出 tracemalloc 峰值（KiB），与镜像大小对照，用于验证「峰值不随文件大小线性增长」
（至少对摘要与镜像序列化成立；对象树本身仍随账本条目增长，详见交付说明）。
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import tracemalloc
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "code"))

import rtc_core as core  # noqa: E402
import rtc_db as db  # noqa: E402

TARGETS = (1 * 1024 * 1024, 8 * 1024 * 1024)
DIGEST_TARGETS = (1 * 1024 * 1024, 8 * 1024 * 1024)


def _envelope_of_size(target_bytes: int) -> dict[str, Any]:
    """构造序列化后约 target_bytes 的合法 JSCalendar 信封，避免把构造成本计入峰值。"""
    chunk = "x" * 1024
    events = [
        {
            "uid": f"bench-{i}@rtc-kit",
            "title": "bench",
            "start": "2026-12-01T09:00:00+08:00",
            "description": chunk,
        }
        for i in range(max(1, target_bytes // 1024))
    ]
    return {"version": 1, "generatedAt": "2026-12-01T00:00:00+00:00", "events": events, "aliases": {}}


def _peak_kib(fn: Any) -> float:
    tracemalloc.start()
    try:
        fn()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak / 1024


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="rtc-bench-438-"))
    try:
        header = "目标         实际字节     file_digest   _read_json_file   write_jsc_store"
        print(header)
        for target in TARGETS:
            ws = tmp / f"ws-{target}"
            envelope = _envelope_of_size(target)
            payload = json.dumps(envelope, ensure_ascii=False, indent=2) + "\n"
            mirror = ws / db.JSC_REL
            mirror.parent.mkdir(parents=True, exist_ok=True)
            mirror.write_bytes(payload.encode("utf-8"))
            # 预热：建库与迁移开销不计入单次写峰值
            db.write_jsc_store(ws, envelope)
            size = mirror.stat().st_size
            digest_peak = _peak_kib(lambda mirror=mirror: core.file_digest(mirror))
            read_peak = _peak_kib(lambda mirror=mirror: db._read_json_file(mirror))

            def write_once(ws=ws, envelope=envelope) -> None:
                db.write_jsc_store(ws, envelope)

            write_peak = _peak_kib(write_once)
            print(
                f"{target // (1024 * 1024)} MiB{'':<6} {size:>12} "
                f"{digest_peak:>11.1f} KiB {read_peak:>15.1f} KiB {write_peak:>15.1f} KiB"
            )
        for target in DIGEST_TARGETS:
            blob = tmp / f"blob-{target}.bin"
            blob.write_bytes(b"a" * target)
            peak = _peak_kib(lambda blob=blob: core.file_digest(blob))
            print(f"file_digest({target // (1024 * 1024)} MiB 纯字节块): {peak:.1f} KiB")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
