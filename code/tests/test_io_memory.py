#!/usr/bin/env python3
"""issue #438：流式摘要、镜像写字节级等价与有界内存峰值回归。

运行：python -m unittest code.tests.test_io_memory -v
更完整的 1 MiB / 8 MiB 镜像 tracemalloc 基准：python tools/bench_io_memory.py
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import tracemalloc
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
sys.path.insert(0, str(REPO / "code" / "tests"))

import rtc_core as core  # noqa: E402
import rtc_db as db  # noqa: E402
import rtc_ics_sync as sync  # noqa: E402
import rtc_migrate as jsc_migrate  # noqa: E402
from test_ics_write_path import _WorkspaceCase  # noqa: E402


def _peak_kib(fn) -> float:
    tracemalloc.start()
    try:
        fn()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak / 1024


class TestStreamingDigest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="rtc-438-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_digest_matches_sha256_bytes(self) -> None:
        for name, content in (
            ("empty", b""),
            ("ascii", b"hello"),
            ("unicode", "中文摘要".encode()),
        ):
            with self.subTest(name=name):
                p = self.tmp / f"{name}.bin"
                p.write_bytes(content)
                self.assertEqual(core.file_digest(p), hashlib.sha256(content).hexdigest())
        self.assertIsNone(core.file_digest(self.tmp / "missing.bin"))

    def test_digest_peak_does_not_grow_with_file_size(self) -> None:
        peaks = []
        for mib in (1, 8):
            p = self.tmp / f"blob-{mib}.bin"
            p.write_bytes(b"a" * (mib * 1024 * 1024))
            peaks.append(_peak_kib(lambda p=p: core.file_digest(p)))
        self.assertLess(max(peaks), 512, f"摘要峰值应与文件大小无关，实测 {peaks}")
        self.assertLess(abs(peaks[0] - peaks[1]), 64, f"1/8 MiB 峰值应相近，实测 {peaks}")


class TestMirrorWrite(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="rtc-438-mirror-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_write_jsc_store_is_byte_identical_and_bounded(self) -> None:
        envelope = {
            "version": 1,
            "generatedAt": "2026-12-01T00:00:00+00:00",
            "events": [
                {
                    "uid": f"bench-{i}@rtc-kit",
                    "start": "2026-12-01T09:00:00+08:00",
                    "description": "x" * 1024,
                }
                for i in range(1024)
            ],
            "aliases": {},
        }
        expected = (json.dumps(envelope, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        ws = self.tmp / "ws"
        db.write_jsc_store(ws, envelope)  # 预热建库，排除 DDL 开销
        peak = _peak_kib(lambda: db.write_jsc_store(ws, envelope))
        self.assertEqual((ws / db.JSC_REL).read_bytes(), expected)
        self.assertLess(peak, 512, f"镜像写不应驻留完整 str + bytes，实测 {peak:.1f} KiB")


class TestRoutineSyncSingleDigest(_WorkspaceCase):
    def test_sync_routine_to_jsc_hashes_once(self) -> None:
        self.write_routine()
        jsc_migrate.jsc_apply_migration(self.ws)
        real_digest = core.file_digest
        calls = {"n": 0}

        def counting_digest(path: Path) -> str | None:
            calls["n"] += 1
            return real_digest(path)

        with mock.patch.object(core, "file_digest", side_effect=counting_digest):
            sync.sync_routine_windows_to_ics(self.ws, as_of=date(2026, 12, 1))
        self.assertEqual(calls["n"], 1, "同一临界区内对同一文件只计算一次摘要")
