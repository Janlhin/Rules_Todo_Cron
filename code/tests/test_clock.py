#!/usr/bin/env python3
"""rtc_clock 离线测试：本地 UDP 假 NTP + monkeypatch DoH/解析，禁止真连公网。

运行：
    python -m unittest discover -s code/tests -p test_clock.py -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))

import rtc_clock as rtc  # noqa: E402

NTP_EPOCH_OFFSET = 2208988800
REFID_LOOPBACK = b"\x7f\x7f\x01\x01"
REGIONS = ["mainland", "hongkong", "taiwan", "macau", "europe", "americas", "asia-oceania"]


def _ntp_bytes(unix: float) -> bytes:
    sec = int(unix + NTP_EPOCH_OFFSET)
    frac = int((unix + NTP_EPOCH_OFFSET - sec) * 2**32)
    return struct.pack("!II", sec, frac)


def _make_reply(
    req: bytes,
    *,
    stratum: int = 2,
    refid: bytes = b"\x00" * 4,
    li: int = 0,
    mode: int = 4,
    echo: bool = True,
    offset: float = 0.0,
    transmit_zero: bool = False,
) -> bytes:
    """按请求构造一条 SNTP 响应；各拒绝场景通过参数切换。"""
    originate = req[40:48]
    now = time.time() + offset
    pkt = bytearray(48)
    pkt[0] = (li << 6) | (4 << 3) | mode
    pkt[1] = stratum
    pkt[12:16] = refid
    pkt[24:32] = originate if echo else b"\x00" * 8
    pkt[32:40] = _ntp_bytes(now)
    pkt[40:48] = b"\x00" * 8 if transmit_zero else _ntp_bytes(now)
    return bytes(pkt)


class FakeNtp:
    """绑定 127.0.0.1 临时端口的假 NTP 守护线程。"""

    def __init__(self, profile: object) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.profile = profile
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.sock.settimeout(0.2)
                data, addr = self.sock.recvfrom(65535)
            except (TimeoutError, OSError):
                continue
            reply = self.profile(data)  # type: ignore[misc]
            if reply is not None:
                self.sock.sendto(reply, addr)

    def close(self) -> None:
        self._stop.set()
        self.sock.close()
        self.thread.join(timeout=1)


def _synth(
    host: str,
    region: str,
    ip: str,
    *,
    offset: float = 0.0,
    rtt: float = 0.01,
    source_addr: str | None = None,
) -> dict[str, object]:
    return {
        "host": host,
        "region": region,
        "ip": ip,
        "bound": source_addr is not None,
        "sourceAddr": source_addr,
        "stratum": 2,
        "refid": "00000000",
        "offset": offset,
        "rtt": rtt,
        "corrected": time.time(),
        "t3Monotonic": time.monotonic(),
    }


class ClockCase(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-clock-"))
        (self.ws / "state").mkdir()
        (self.ws / "rules").mkdir()
        rtc.set_workspace(self.ws)
        self.servers: list[FakeNtp] = []
        self._saved = {
            "sources": rtc._SOURCES,
            "limits": dict(rtc._LIMITS),
            "resolve": rtc.resolve_ips,
            "dest": rtc._dest,
            "mono": rtc._mono,
            "wall": rtc._wall,
            "pick": rtc._pick_source_ip,
            "query": rtc._query_source,
        }
        rtc._CACHE = None
        rtc._LAST_ROUTE = None
        rtc._TEST_NOW = None
        rtc._PORT_MAP.clear()

    def tearDown(self) -> None:
        for server in self.servers:
            server.close()
        rtc._SOURCES = self._saved["sources"]
        rtc._LIMITS = self._saved["limits"]
        rtc.resolve_ips = self._saved["resolve"]
        rtc._dest = self._saved["dest"]
        rtc._mono = self._saved["mono"]
        rtc._wall = self._saved["wall"]
        rtc._pick_source_ip = self._saved["pick"]
        rtc._query_source = self._saved["query"]
        rtc._PORT_MAP.clear()
        shutil.rmtree(self.ws, ignore_errors=True)

    def wire_fake_servers(self, specs: list[tuple[str, str, dict[str, object]]]) -> None:
        """起本地假 NTP；解析返回占位公网 IP，实际套接字仍走 127.0.0.1 端口映射。"""
        rtc._SOURCES = []
        ip_by_host: dict[str, str] = {}
        for idx, (host, region, kw) in enumerate(specs):
            server = FakeNtp(lambda req, kw=kw: _make_reply(req, **kw))  # type: ignore[misc]
            self.servers.append(server)
            rtc._PORT_MAP[host] = server.port
            ip_by_host[host] = f"203.0.113.{idx + 1}"
            rtc._SOURCES.append({"host": host, "region": region})
        rtc.resolve_ips = lambda host: [ip_by_host[host]]
        rtc._dest = lambda host, ip: ("127.0.0.1", rtc._PORT_MAP[host])

    def install_synth_query(self, samples: dict[str, dict[str, object]]) -> list[str]:
        """用合成样本替换单源查询，记录被探过的 host 顺序。"""
        rtc._SOURCES = [{"host": host, "region": str(sample["region"])} for host, sample in samples.items()]
        called: list[str] = []

        def fake_query(source: dict[str, object]) -> dict[str, object] | None:
            host = str(source["host"])
            called.append(host)
            return samples.get(host)

        rtc._query_source = fake_query  # type: ignore[assignment]
        return called

    def make_synth_pool(
        self,
        n: int,
        *,
        good: bool = True,
        source_addr: str | None = None,
    ) -> dict[str, dict[str, object]]:
        samples: dict[str, dict[str, object]] = {}
        for i in range(n):
            host = f"ntp{i}.example"
            region = REGIONS[i % len(REGIONS)]
            offset = 0.0 if good else 5.0
            samples[host] = _synth(host, region, f"203.0.113.{i + 1}", offset=offset, source_addr=source_addr)
        return samples


class TestArbitration(ClockCase):
    def test_successful_sync_reports_quorum_regions_and_ip(self) -> None:
        samples = self.make_synth_pool(4)
        self.install_synth_query(samples)
        result = rtc.sync()
        self.assertEqual(result["source"], "ntp")
        self.assertGreaterEqual(result["quorum"], 3)
        self.assertGreaterEqual(len(result["regions"]), 3)
        self.assertTrue(result["sourceIp"])
        self.assertIsInstance(result["offset"], float)

    def test_samples_have_finite_offset_and_nonnegative_rtt(self) -> None:
        samples = self.make_synth_pool(4)
        self.install_synth_query(samples)
        result = rtc.sync()
        self.assertTrue(result["samples"])
        for sample in result["samples"]:
            self.assertGreaterEqual(sample["rtt"], 0.0)
            self.assertIsInstance(sample["offset"], float)

    def test_outlier_sample_is_dropped(self) -> None:
        samples = self.make_synth_pool(3)
        samples["x.ntp"] = _synth("x.ntp", "americas", "203.0.113.99", offset=5.0)
        self.install_synth_query(samples)
        result = rtc.sync()
        adopted_hosts = [sample["host"] for sample in result["samples"]]
        self.assertNotIn("x.ntp", adopted_hosts)
        self.assertLess(abs(result["offset"]), 1.0)

    def test_quorum_met_uses_adopted_samples_not_raw(self) -> None:
        """P2：3 个原始样本里 1 个离群，剔除后只剩 2 个，不能提前停。"""
        samples = self.make_synth_pool(2)
        samples["bad.ntp"] = _synth("bad.ntp", "europe", "203.0.113.99", offset=5.0)
        raw = list(samples.values())
        self.assertFalse(rtc._quorum_met(raw))  # type: ignore[arg-type]
        self.assertGreaterEqual(len({str(s["ip"]) for s in raw}), 3)

    def test_quorum_insufficient_fails_closed(self) -> None:
        samples = self.make_synth_pool(2)
        self.install_synth_query(samples)
        with self.assertRaises(rtc.ClockUnavailable):
            rtc.sync()
        self.assertFalse((self.ws / "state" / "ntp-cache.json").exists())

    def test_region_insufficient_fails_closed(self) -> None:
        samples = {f"h{i}": _synth(f"h{i}", "mainland", f"203.0.113.{i + 1}") for i in range(3)}
        self.install_synth_query(samples)
        with self.assertRaises(rtc.ClockUnavailable):
            rtc.sync()

    def test_same_ip_does_not_inflate_quorum(self) -> None:
        samples = {
            "a.ntp": _synth("a.ntp", "mainland", "203.0.113.7"),
            "b.ntp": _synth("b.ntp", "hongkong", "203.0.113.7"),
            "c.ntp": _synth("c.ntp", "taiwan", "203.0.113.8"),
        }
        self.install_synth_query(samples)
        with self.assertRaises(rtc.ClockUnavailable):
            rtc.sync()

    def test_one_region_down_still_reaches_quorum(self) -> None:
        samples = self.make_synth_pool(6)
        # 前两个 mainland 源全部失败（无样本），其余区域凑齐 quorum。
        samples.pop("ntp0.example")
        samples.pop("ntp1.example")
        self.install_synth_query(samples)
        result = rtc.sync()
        self.assertGreaterEqual(result["quorum"], 3)
        self.assertGreaterEqual(len(result["regions"]), 3)


class TestAnchorAlignment(ClockCase):
    """#371：anchorUtc 与 anchorMonotonic 必须严格对应同一瞬时。"""

    def test_arbitration_delay_does_not_lag_utcnow(self) -> None:
        """人为拉长仲裁耗时 3s 后，utcnow() 仍须接近真实时间。"""
        real_now = time.time()
        virtual: list[float] = [100.0]
        rtc._mono = lambda: virtual[0]
        rtc._wall = lambda: real_now + (virtual[0] - 100.0)

        samples = self.make_synth_pool(4)
        for sample in samples.values():
            sample["corrected"] = real_now
            sample["t3Monotonic"] = 100.0
        self.install_synth_query(samples)

        original = rtc._arbitrate
        calls = [0]

        def delayed_arbitrate(items: list[dict[str, object]]) -> dict[str, object]:
            calls[0] += 1
            if calls[0] == 1:
                virtual[0] += 3.0  # 慢探测/仲裁阶段耗时 3s
            return original(items)  # type: ignore[arg-type]

        rtc._arbitrate = delayed_arbitrate  # type: ignore[assignment]
        rtc.sync()

        cache = rtc._read_cache()
        assert cache is not None
        self.assertAlmostEqual(float(cache["anchorMonotonic"]), 103.0, places=6)
        self.assertAlmostEqual(
            datetime.fromisoformat(str(cache["anchorUtc"])).timestamp(), real_now + 3.0, delta=0.05
        )
        virtual[0] += 0.5
        self.assertAlmostEqual(rtc.utcnow().timestamp(), real_now + 3.5, delta=0.05)

    def test_staggered_samples_projected_to_common_instant(self) -> None:
        """不同 t3 时刻的样本先按单调时钟外推，再取中位，避免慢样本拉低锚点。"""
        ref_mono = 200.0
        real_now = time.time()
        rtc._mono = lambda: ref_mono
        rtc._wall = lambda: real_now
        samples = {}
        for i, t3 in enumerate((190.0, 195.0, 199.0)):
            host = f"ntp{i}.example"
            samples[host] = _synth(host, REGIONS[i], f"203.0.113.{i + 1}")
            samples[host]["corrected"] = real_now + (t3 - 195.0)
            samples[host]["t3Monotonic"] = t3
        self.install_synth_query(samples)
        result = rtc._arbitrate(list(samples.values()))  # type: ignore[arg-type]
        self.assertAlmostEqual(float(result["anchorMonotonic"]), ref_mono, places=6)
        self.assertAlmostEqual(float(result["corrected"]), real_now + 5.0, delta=0.05)
        self.assertAlmostEqual(
            datetime.fromisoformat(str(result["anchorUtc"])).timestamp(), real_now + 5.0, delta=0.05
        )

    def test_exchange_records_t3_monotonic(self) -> None:
        self.wire_fake_servers([("a.ntp", "mainland", {})])
        before = time.monotonic()
        sample = rtc._exchange("a.ntp", "mainland", "127.0.0.1", None)
        after = time.monotonic()
        self.assertIn("t3Monotonic", sample)
        self.assertGreaterEqual(float(sample["t3Monotonic"]), before)
        self.assertLessEqual(float(sample["t3Monotonic"]), after)


class TestReplyValidation(ClockCase):
    def _parse(self, **kw: object) -> dict[str, object]:
        originate = struct.pack("!Q", 42)
        req = rtc._build_request(originate)
        reply = _make_reply(req, **kw)  # type: ignore[arg-type]
        return rtc._parse_reply(reply, originate)

    def test_valid_reply_parses(self) -> None:
        sample = self._parse()
        self.assertEqual(sample["stratum"], 2)

    def test_reject_stratum_15(self) -> None:
        with self.assertRaises(rtc._BadReply):
            self._parse(stratum=15)

    def test_reject_refid_loopback(self) -> None:
        with self.assertRaises(rtc._BadReply):
            self._parse(refid=REFID_LOOPBACK)

    def test_reject_leap_unsynchronized(self) -> None:
        with self.assertRaises(rtc._BadReply):
            self._parse(li=3)

    def test_reject_mode_not_server(self) -> None:
        with self.assertRaises(rtc._BadReply):
            self._parse(mode=2)

    def test_reject_originate_mismatch(self) -> None:
        with self.assertRaises(rtc._BadReply):
            self._parse(echo=False)

    def test_reject_zero_transmit(self) -> None:
        with self.assertRaises(rtc._BadReply):
            self._parse(transmit_zero=True)

    def test_reject_stratum_zero(self) -> None:
        with self.assertRaises(rtc._BadReply):
            self._parse(stratum=0)


class TestBatchSelection(ClockCase):
    def _sources(self, n: int) -> None:
        rtc._SOURCES = [{"host": f"h{i}", "region": REGIONS[i % len(REGIONS)]} for i in range(n)]

    def test_batch_does_not_exceed_probe_size(self) -> None:
        self._sources(40)
        health = rtc._read_health()
        batch = rtc._select_batch(health, int(rtc._LIMITS["probeBatchSize"]), all_probe=False, selected=set())
        self.assertLessEqual(len(batch), int(rtc._LIMITS["probeBatchSize"]))

    def test_due_retry_is_picked_first(self) -> None:
        self._sources(10)
        health = rtc._read_health()
        past = rtc._wall() - 10.0
        health["servers"]["h3"] = {
            "lastProbeAt": past,
            "lastOkAt": None,
            "failCount": 2,
            "nextRetryAt": past,
            "lastOffset": None,
            "lastRtt": None,
            "lastStratum": None,
            "lastIp": None,
        }
        batch = rtc._select_batch(health, 5, all_probe=False, selected=set())
        self.assertEqual(batch[0]["host"], "h3")

    def test_batch_covers_each_region(self) -> None:
        self._sources(20)
        health = rtc._read_health()
        batch = rtc._select_batch(health, 16, all_probe=False, selected=set())
        covered = {str(s["region"]) for s in batch}
        self.assertGreaterEqual(len(covered), 3)

    def test_cursor_rotates_across_batches(self) -> None:
        self._sources(20)
        health = rtc._read_health()
        first = rtc._select_batch(health, 8, all_probe=False, selected=set())
        selected = {str(s["host"]) for s in first}
        health["cursor"] = len(selected)
        second = rtc._select_batch(health, 8, all_probe=False, selected=selected)
        self.assertTrue(second)
        self.assertFalse({str(s["host"]) for s in second} & selected)


class TestBackoff(ClockCase):
    def test_backoff_ladder(self) -> None:
        self.assertEqual(rtc._backoff_delay(0), 0.0)
        self.assertEqual(rtc._backoff_delay(1), 30.0)
        self.assertEqual(rtc._backoff_delay(2), 60.0)
        self.assertEqual(rtc._backoff_delay(3), 120.0)
        self.assertEqual(rtc._backoff_delay(4), 240.0)
        self.assertEqual(rtc._backoff_delay(5), 480.0)
        self.assertEqual(rtc._backoff_delay(6), 960.0)
        self.assertEqual(rtc._backoff_delay(7), 3600.0)
        self.assertEqual(rtc._backoff_delay(99), 3600.0)

    def test_failure_increments_and_success_resets(self) -> None:
        health = rtc._read_health()
        source = {"host": "a.ntp", "region": "mainland"}
        rtc._record_result(health, source, None)
        entry = health["servers"]["a.ntp"]
        self.assertEqual(entry["failCount"], 1)
        self.assertGreater(entry["nextRetryAt"], rtc._wall())
        good = _synth("a.ntp", "mainland", "203.0.113.1")
        rtc._record_result(health, source, good)
        self.assertEqual(entry["failCount"], 0)
        self.assertEqual(entry["nextRetryAt"], 0.0)
        self.assertEqual(entry["lastIp"], "203.0.113.1")

    def test_health_file_roundtrip_and_corrupt_tolerance(self) -> None:
        health = rtc._read_health()
        health["servers"]["a.ntp"] = {
            "lastProbeAt": 1.0,
            "lastOkAt": 1.0,
            "failCount": 0,
            "nextRetryAt": 0.0,
            "lastOffset": 0.1,
            "lastRtt": 0.02,
            "lastStratum": 2,
            "lastIp": "203.0.113.1",
        }
        rtc._write_health(health)
        reloaded = rtc._read_health()
        self.assertEqual(reloaded["servers"]["a.ntp"]["lastIp"], "203.0.113.1")

        (self.ws / "state" / "ntp-health.json").write_text("{oops", encoding="utf-8")
        self.assertEqual(rtc._read_health(), {"cursor": 0, "servers": {}})


class TestProbeCounts(ClockCase):
    def test_refresh_stops_after_quorum(self) -> None:
        samples = self.make_synth_pool(12)
        called = self.install_synth_query(samples)
        result = rtc.sync(force=True)
        self.assertGreaterEqual(result["quorum"], 3)
        self.assertLessEqual(len(called), int(rtc._LIMITS["probeBatchSize"]))

    def test_all_probe_touches_every_source(self) -> None:
        samples = self.make_synth_pool(20)
        called = self.install_synth_query(samples)
        rtc.sync(all_probe=True)
        self.assertEqual(len(called), 20)

    def test_batch_timeout_does_not_mark_unfinished_sources_failed(self) -> None:
        """P2：clock --all 超时不能把“没来得及探”的源记成失败。"""
        rtc._SOURCES = [{"host": "h1", "region": "mainland"}, {"host": "h2", "region": "europe"}]
        health = rtc._read_health()

        def slow(_source: dict[str, object]) -> None:
            time.sleep(0.2)
            return None

        rtc._query_source = slow  # type: ignore[assignment]
        rtc._query_batch(
            [{"host": "h1", "region": "mainland"}, {"host": "h2", "region": "europe"}],
            health,
            total_budget=0.01,
        )
        self.assertEqual(health["servers"], {})


class TestCache(ClockCase):
    def test_fresh_cache_does_not_hit_network(self) -> None:
        samples = self.make_synth_pool(4)
        self.install_synth_query(samples)
        rtc.sync()

        def boom(host: str) -> list[str]:
            raise AssertionError("TTL 内不应再走网络解析")

        rtc.resolve_ips = boom
        result = rtc.sync(force=False)
        self.assertEqual(result["source"], "cache")
        self.assertIsNotNone(rtc.utcnow().tzinfo)

    def test_stale_cache_tries_sync_before_serving(self) -> None:
        """P2：超过 cacheTtlSec 但还在 maxStale 内，now() 要先尝试对齐。"""
        samples = self.make_synth_pool(4)
        self.install_synth_query(samples)
        rtc.sync()
        cache = rtc._read_cache()
        assert cache is not None
        rtc._mono = lambda: float(cache["anchorMonotonic"]) + 10
        rtc._LIMITS["cacheTtlSec"] = 0
        rtc._LIMITS["maxStaleSec"] = 300
        called: list[str] = []

        def offline(source: dict[str, object]) -> None:
            called.append(str(source["host"]))
            return None

        rtc._query_source = offline  # type: ignore[assignment]
        self.assertIsNotNone(rtc.utcnow())
        self.assertTrue(called, "缓存 stale 时应先尝试 NTP，而不是直接拿旧锚点")

    def test_stale_cache_served_within_max_stale(self) -> None:
        samples = self.make_synth_pool(4)
        self.install_synth_query(samples)
        rtc.sync()
        rtc._LIMITS["cacheTtlSec"] = -1
        rtc._LIMITS["maxStaleSec"] = 300
        rtc._query_source = lambda source: None  # 网络不可用，只能靠旧锚点推进

        result = rtc.sync(force=False)
        self.assertEqual(result["source"], "cache")
        self.assertTrue(rtc.utcnow() is not None)

    def test_expired_cache_fails_closed(self) -> None:
        samples = self.make_synth_pool(4)
        self.install_synth_query(samples)
        rtc.sync()
        cache = rtc._read_cache()
        assert cache is not None
        # Windows 的 monotonic 分辨率较粗，刚同步完 elapsed 可能正好 0.0，
        # 会让「elapsed <= maxStale」误判成还新鲜；这里把时钟推进 10 秒，确定过期。
        rtc._mono = lambda: float(cache["anchorMonotonic"]) + 10
        rtc._LIMITS["cacheTtlSec"] = -1
        rtc._LIMITS["maxStaleSec"] = 0
        rtc._query_source = lambda source: None  # 网络不可用

        with self.assertRaises(rtc.ClockUnavailable):
            rtc.sync(force=False)

    def test_monotonic_rollback_treated_as_restart(self) -> None:
        samples = self.make_synth_pool(4)
        self.install_synth_query(samples)
        rtc.sync()
        cache = rtc._read_cache()
        assert cache is not None
        rtc._mono = lambda: float(cache["anchorMonotonic"]) - 10
        rtc._query_source = lambda source: None  # 网络不可用

        with self.assertRaises(rtc.ClockUnavailable):
            rtc.sync(force=False)

    def test_cache_file_persists_anchor_fields(self) -> None:
        samples = self.make_synth_pool(4)
        self.install_synth_query(samples)
        rtc.sync()
        payload = json.loads((self.ws / "state" / "ntp-cache.json").read_text(encoding="utf-8"))
        for field in (
            "anchorUtc",
            "anchorMonotonic",
            "bootTime",
            "offset",
            "samples",
            "sourceIp",
            "serverIp",
            "syncedAt",
        ):
            self.assertIn(field, payload)


class TestReadonlyReadsDiskCache(ClockCase):
    """#459：落盘开关只禁写——只读路径照样读盘上已有缓存，TTL 内零网络，state 不被改动。"""

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(rtc.set_persist_cache, True)

    def _snapshot_state(self) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in sorted((self.ws / "state").iterdir()) if p.is_file()}

    def _write_command_sync(self) -> None:
        """模拟写命令：同步一次并把 ntp-cache.json / ntp-health.json 落盘。"""
        samples = self.make_synth_pool(4)
        self.install_synth_query(samples)
        rtc.set_persist_cache(True)
        result = rtc.sync()
        self.assertEqual(result["source"], "ntp")
        self.assertIs(result["cache"], False)
        self.assertTrue((self.ws / "state" / "ntp-cache.json").is_file())
        self.assertTrue((self.ws / "state" / "ntp-health.json").is_file())

    def test_readonly_hits_disk_cache_written_by_write_command(self) -> None:
        self._write_command_sync()
        before = self._snapshot_state()

        rtc.set_persist_cache(False)
        self.assertFalse(rtc._persist_enabled())
        rtc._LAST_ROUTE = None  # 模拟新起的只读命令进程：本轮还没 sync 过

        def no_network(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("TTL 内只读路径不得再打网络")

        rtc._query_source = no_network  # type: ignore[assignment]
        rtc.resolve_ips = no_network  # type: ignore[assignment]

        info = rtc.state_info()
        self.assertEqual(info["source"], "cache")
        self.assertIs(info["cache"], True)
        self.assertIsNotNone(info["offset"])

        now = rtc.utcnow()
        self.assertIsNotNone(now.tzinfo)
        self.assertLess(abs((datetime.now(UTC) - now).total_seconds()), 5.0)

        result = rtc.sync(force=False)
        self.assertEqual(result["source"], "cache")
        self.assertIs(result["cache"], True)
        self.assertEqual(result["offset"], info["offset"])
        self.assertEqual(self._snapshot_state(), before, "只读路径不得改写 state/ 下任何文件")

    def test_readonly_probe_path_keeps_ledgers_in_memory(self) -> None:
        """缓存 stale 迫使只读 sync 真探一轮（离线全失败）：仍不写盘，按旧锚点推进。"""
        self._write_command_sync()
        before = self._snapshot_state()
        cache = rtc._read_cache()
        assert cache is not None
        rtc._LIMITS["cacheTtlSec"] = 0
        rtc._LIMITS["maxStaleSec"] = 300
        rtc._mono = lambda: float(cache["anchorMonotonic"]) + 10.0
        rtc.set_persist_cache(False)
        rtc._LAST_ROUTE = None  # 模拟新起的只读命令进程
        # 盘上已有健康台账照样可读（退避阶梯跨进程生效），只是不回写。
        self.assertIn("ntp0.example", rtc._read_health()["servers"])
        called: list[str] = []

        def offline(source: dict[str, object]) -> None:
            called.append(str(source["host"]))
            return None

        rtc._query_source = offline  # type: ignore[assignment]
        result = rtc.sync(force=False)
        self.assertTrue(called, "stale 缓存应先尝试一轮探测")
        self.assertEqual(result["source"], "cache")
        self.assertIs(result["cache"], True)
        self.assertEqual(self._snapshot_state(), before, "只读探测不得写缓存 / 健康台账")

    def test_readonly_expired_cache_offline_degrades_uncalibrated(self) -> None:
        """离线 + 缓存过期：按现有降级口径返回 calibrated=false，不抛异常、不写盘。"""
        self._write_command_sync()
        before = self._snapshot_state()
        cache = rtc._read_cache()
        assert cache is not None
        rtc._LIMITS["cacheTtlSec"] = 0
        rtc._LIMITS["maxStaleSec"] = 0
        rtc._mono = lambda: float(cache["anchorMonotonic"]) + 10.0
        rtc._query_source = lambda source: None  # type: ignore[assignment]
        rtc.set_persist_cache(False)
        rtc._LAST_ROUTE = None  # 模拟新起的只读命令进程

        with mock.patch.dict(os.environ):
            os.environ.pop("RTC_TEST", None)
            now, calibrated = rtc.now_read()
            self.assertFalse(calibrated)
            self.assertIsNotNone(now.tzinfo)
            with self.assertRaises(rtc.ClockUnavailable):
                rtc.utcnow()
        self.assertEqual(self._snapshot_state(), before, "离线降级不得写 state（含健康台账）")


class TestSourceAddress(ClockCase):
    def test_bind_failure_falls_back_to_default_route(self) -> None:
        self.wire_fake_servers([("a.ntp", "mainland", {})])
        rtc._pick_source_ip = lambda: "203.0.113.10"
        sample = rtc._exchange("a.ntp", "mainland", "127.0.0.1", "203.0.113.10")
        self.assertFalse(sample["bound"])
        self.assertIsNone(sample["sourceAddr"])
        self.assertEqual(sample["stratum"], 2)

    def test_loopback_bind_succeeds_and_records_local_addr(self) -> None:
        self.wire_fake_servers([("b.ntp", "mainland", {})])
        sample = rtc._exchange("b.ntp", "mainland", "127.0.0.1", "127.0.0.1")
        self.assertTrue(sample["bound"])
        self.assertEqual(sample["sourceAddr"], "127.0.0.1")


class TestSourceIpSemantics(ClockCase):
    def test_bound_sample_reports_local_addr_and_server_ip(self) -> None:
        samples = self.make_synth_pool(4, source_addr="192.168.124.2")
        self.install_synth_query(samples)
        result = rtc.sync()
        self.assertEqual(result["sourceIp"], "192.168.124.2")
        self.assertIsNotNone(result["serverIp"])
        self.assertNotEqual(result["sourceIp"], result["serverIp"])
        self.assertIn(result["serverIp"], [str(s["ip"]) for s in result["samples"]])

    def test_default_route_sample_marks_source_ip_default(self) -> None:
        samples = self.make_synth_pool(4, source_addr=None)
        self.install_synth_query(samples)
        result = rtc.sync()
        self.assertEqual(result["sourceIp"], "default")
        self.assertIsNotNone(result["serverIp"])

    def test_old_cache_without_server_ip_tolerated(self) -> None:
        samples = self.make_synth_pool(4, source_addr="192.168.124.2")
        self.install_synth_query(samples)
        rtc.sync()
        cache_path = self.ws / "state" / "ntp-cache.json"
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        del raw["serverIp"]
        cache_path.write_text(json.dumps(raw), encoding="utf-8")
        rtc._CACHE = None
        result = rtc.sync()  # 新鲜缓存直接返回，不打网
        self.assertIsNone(result["serverIp"])
        self.assertEqual(result["sourceIp"], "192.168.124.2")

    def test_state_info_exposes_both_addresses(self) -> None:
        samples = self.make_synth_pool(4, source_addr="192.168.124.2")
        self.install_synth_query(samples)
        rtc.sync()
        info = rtc.state_info()
        self.assertEqual(info["sourceIp"], "192.168.124.2")
        self.assertIsNotNone(info["serverIp"])


class TestTimezones(ClockCase):
    def test_now_converts_to_shanghai_and_utc(self) -> None:
        samples = self.make_synth_pool(4)
        self.install_synth_query(samples)
        rtc.sync()
        shanghai = rtc.now(ZoneInfo("Asia/Shanghai"))
        self.assertEqual(shanghai.utcoffset(), timedelta(hours=8))
        utc = rtc.now(UTC)
        self.assertEqual(utc.tzinfo, UTC)
        self.assertAlmostEqual(utc.timestamp(), rtc.timestamp(), places=3)


class TestTestAnchor(ClockCase):
    def test_set_test_now_gated_by_env(self) -> None:
        os.environ.pop("RTC_TEST", None)
        rtc.set_test_now("2026-01-01T00:00:00+00:00")
        self.assertIsNone(rtc._TEST_NOW)

        os.environ["RTC_TEST"] = "1"
        rtc.set_test_now("2026-01-01T08:00:00+08:00")
        self.assertEqual(rtc.utcnow().isoformat(), "2026-01-01T00:00:00+00:00")
        rtc.set_test_now(None)
        self.assertIsNone(rtc._TEST_NOW)


class TestResolution(ClockCase):
    def test_doh_filters_fake_ip_and_private(self) -> None:
        class FakeResp:
            def __init__(self, payload: dict[str, object]) -> None:
                self._payload = payload

            def read(self) -> bytes:
                return json.dumps(self._payload).encode("utf-8")

            def __enter__(self) -> FakeResp:
                return self

            def __exit__(self, *args: object) -> None:
                return None

        original = rtc.urllib.request.urlopen
        rtc.urllib.request.urlopen = lambda req, timeout=3.0: FakeResp(  # type: ignore[assignment]
            {
                "Answer": [
                    {"type": 1, "data": "203.0.113.10"},
                    {"type": 1, "data": "198.18.8.15"},
                    {"type": 1, "data": "127.0.0.1"},
                    {"type": 1, "data": "10.0.0.5"},
                ]
            }
        )
        try:
            self.assertEqual(rtc._doh_query("https://dns.example/{host}", "host"), ["203.0.113.10"])
        finally:
            rtc.urllib.request.urlopen = original  # type: ignore[assignment]

    def test_system_dns_fallback_still_filters(self) -> None:
        def fake_getaddrinfo(host: str, port: int, family: int = 0, type: int = 0) -> list[object]:
            return [
                (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("198.18.8.15", 123)),
                (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("203.0.113.9", 123)),
            ]

        original = rtc.socket.getaddrinfo
        rtc.socket.getaddrinfo = fake_getaddrinfo  # type: ignore[assignment]
        try:
            self.assertEqual(rtc._system_resolve("host"), ["203.0.113.9"])
        finally:
            rtc.socket.getaddrinfo = original  # type: ignore[assignment]


class TestCmdClock(ClockCase):
    def test_json_success_returns_zero(self) -> None:
        samples = self.make_synth_pool(4)
        self.install_synth_query(samples)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rtc.cmd_clock(argparse.Namespace(json=True, refresh=False, all=False))
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertIn("health", payload)

    def test_failure_returns_three(self) -> None:
        rtc._CACHE = None
        rtc._query_source = lambda source: None  # type: ignore[assignment]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rtc.cmd_clock(argparse.Namespace(json=True, refresh=True, all=False))
        self.assertEqual(rc, 3)
        payload = json.loads(buf.getvalue())
        self.assertFalse(payload["ok"])


class TestCoverageExtras(ClockCase):
    def test_text_command_renders_rows_and_summary(self) -> None:
        samples = self.make_synth_pool(4)
        self.install_synth_query(samples)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rtc.cmd_clock(argparse.Namespace(json=False, refresh=False, all=False))
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("sourceIp", out)
        self.assertIn("serverIp", out)
        self.assertIn("quorum", out)
        self.assertIn("health", out)
        self.assertIn("mainland", out)

    def test_state_info_reports_fields_and_none_when_empty(self) -> None:
        self.assertEqual(rtc.state_info()["source"], "none")
        samples = self.make_synth_pool(4)
        self.install_synth_query(samples)
        rtc.sync()
        info = rtc.state_info()
        self.assertIn(info["source"], ("ntp", "cache"))
        self.assertIsNotNone(info["offset"])
        self.assertIsNotNone(info["sourceIp"])
        self.assertIsNotNone(info["serverIp"])
        self.assertIsNotNone(info["syncedAt"])
        self.assertIsNotNone(info["staleSec"])

    def test_now_defaults_to_utc(self) -> None:
        samples = self.make_synth_pool(4)
        self.install_synth_query(samples)
        rtc.sync()
        self.assertEqual(rtc.now().tzinfo, UTC)

    def test_workspace_config_overrides_defaults(self) -> None:
        custom = {
            "version": 1,
            "sourceAddress": "",
            "probeBatchSize": 5,
            "maxBatches": 2,
            "limits": {"cacheTtlSec": 12},
            "sources": [{"host": "only.ntp", "region": "mainland"}],
        }
        (self.ws / "rules" / "ntp.json").write_text(json.dumps(custom, ensure_ascii=False), encoding="utf-8")
        rtc.set_workspace(self.ws)
        self.assertEqual(rtc._SOURCE_ADDRESS, "")
        self.assertEqual(rtc._LIMITS["probeBatchSize"], 5)
        self.assertEqual(rtc._LIMITS["maxBatches"], 2)
        self.assertEqual(rtc._LIMITS["cacheTtlSec"], 12)
        self.assertEqual(len(rtc._SOURCES), 1)

    def test_bad_limit_types_fall_back_to_defaults(self) -> None:
        """P2：limits 里写 null / bool / 字符串不能把时钟在 float() 上炸掉。"""
        custom = {
            "version": 1,
            "limits": {
                "cacheTtlSec": None,
                "minQuorum": "three",
                "maxSpreadSec": True,
                "probeBatchSize": -1,
            },
            "sources": [{"host": "only.ntp", "region": "mainland"}],
        }
        (self.ws / "rules" / "ntp.json").write_text(json.dumps(custom, ensure_ascii=False), encoding="utf-8")
        rtc.set_workspace(self.ws)
        self.assertEqual(rtc._LIMITS["cacheTtlSec"], rtc.LIMIT_DEFAULTS["cacheTtlSec"])
        self.assertEqual(rtc._LIMITS["minQuorum"], rtc.LIMIT_DEFAULTS["minQuorum"])
        self.assertEqual(rtc._LIMITS["maxSpreadSec"], rtc.LIMIT_DEFAULTS["maxSpreadSec"])
        self.assertEqual(rtc._LIMITS["probeBatchSize"], rtc.LIMIT_DEFAULTS["probeBatchSize"])

    def test_health_stats_buckets(self) -> None:
        now = rtc._wall()
        health = {
            "cursor": 0,
            "servers": {
                "ok.ntp": {"failCount": 0, "nextRetryAt": 0.0},
                "back.ntp": {"failCount": 3, "nextRetryAt": now + 100.0},
                "due.ntp": {"failCount": 2, "nextRetryAt": now - 10.0},
            },
        }
        stats = rtc._health_stats(health)
        self.assertEqual(stats["ok"], 1)
        self.assertEqual(stats["backoff"], 1)
        self.assertEqual(stats["fail"], 1)
        self.assertEqual(stats["total"], 3)

    def test_corrupt_and_nondict_cache_treated_empty(self) -> None:
        cache_path = self.ws / "state" / "ntp-cache.json"
        cache_path.write_text("{oops", encoding="utf-8")
        rtc._CACHE = None
        self.assertIsNone(rtc._read_cache())
        cache_path.write_text("[1, 2]", encoding="utf-8")
        rtc._CACHE = None
        self.assertIsNone(rtc._read_cache())

    def test_restarted_rejects_malformed_cache(self) -> None:
        self.assertTrue(rtc._restarted({"anchorMonotonic": "not-a-number"}))

    def test_corrupt_cache_fields_fail_closed(self) -> None:
        """🟡5：坏缓存字段不得抛裸 ValueError / KeyError，须视作无缓存并失败关闭。"""
        samples = self.make_synth_pool(4)
        self.install_synth_query(samples)
        rtc.sync()
        path = self.ws / "state" / "ntp-cache.json"
        base = json.loads(path.read_text(encoding="utf-8"))
        cases: list[tuple[str, object]] = [
            ("anchorUtc", "GARBAGE"),
            ("anchorUtc", "2026-01-01T00:00:00"),
            ("anchorMonotonic", "bad"),
            ("anchorMonotonic", float("nan")),
            ("anchorMonotonic", -1.0),
            ("bootTime", "bad"),
            ("bootTime", -1.0),
        ]
        with mock.patch.dict(os.environ):
            os.environ.pop("RTC_TEST", None)
            rtc._query_source = lambda source: None  # 网络不可用，必须走失败关闭
            for field, value in cases:
                with self.subTest(field=field, value=value):
                    bad = dict(base)
                    bad[field] = value
                    path.write_text(json.dumps(bad), encoding="utf-8")
                    rtc._CACHE = None
                    self.assertIsNone(rtc._read_cache())
                    self.assertEqual(rtc.state_info()["source"], "none")
                    with self.assertRaises(rtc.ClockUnavailable):
                        rtc.utcnow()
                    if field == "anchorUtc":
                        with self.assertRaises(rtc.ClockUnavailable):
                            rtc._anchor_time(bad, 0.0)
                    if field == "anchorMonotonic":
                        with self.assertRaises(rtc.ClockUnavailable):
                            rtc._cache_window(bad)

    def test_result_from_empty_cache(self) -> None:
        result = rtc._result_from_cache(None, route="cache")
        self.assertEqual(result["quorum"], 0)
        self.assertEqual(result["regions"], [])
        self.assertEqual(result["health"]["total"], 0)


class TestNoWorkspacePollution(unittest.TestCase):
    """没设工作区时（安装器 import 期就会调 now）绝不能在进程 cwd 里写 state。

    踩过：install.py 的子进程在 main() 设工作区之前就调了 now()，
    结果仓库根目录多出一个 state/，根目录白名单门禁才红。
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cwd = Path(self._tmp.name)
        self._old_cwd = Path.cwd()
        os.chdir(self.cwd)
        self._prev_ws = rtc._WORKSPACE
        self._prev_cache = rtc._CACHE
        rtc._WORKSPACE = None
        rtc._CACHE = None

        def restore() -> None:
            rtc._WORKSPACE = self._prev_ws
            rtc._CACHE = self._prev_cache
            os.chdir(self._old_cwd)

        self.addCleanup(restore)

    def test_unset_workspace_is_read_only(self) -> None:
        self.assertFalse(rtc._persist_enabled())
        self.assertIsNone(rtc._read_cache())
        self.assertEqual(rtc._read_health(), {"cursor": 0, "servers": {}})
        rtc._write_health({"cursor": 0, "servers": {}})
        self.assertFalse((self.cwd / "state").exists())

    def test_set_workspace_turns_persistence_on(self) -> None:
        rtc.set_workspace(self.cwd)
        self.addCleanup(rtc._load_config)
        self.assertTrue(rtc._persist_enabled())
        rtc._write_health({"cursor": 0, "servers": {}})
        self.assertTrue((self.cwd / "state" / "ntp-health.json").is_file())

    def test_unset_workspace_does_not_read_cwd_cache(self) -> None:
        """允许读盘的前提是显式设过工作区：未设时不认 cwd 下可能遗留的缓存。"""
        state = self.cwd / "state"
        state.mkdir()
        now_utc = datetime.now(UTC)
        cache = {
            "anchorUtc": now_utc.isoformat(),
            "anchorMonotonic": time.monotonic(),
            "bootTime": now_utc.timestamp(),
            "offset": 0.0,
            "sourceIp": "default",
            "serverIp": "203.0.113.1",
            "syncedAt": now_utc.isoformat(),
            "regions": ["mainland"],
            "quorum": 3,
            "samples": [],
        }
        (state / "ntp-cache.json").write_text(json.dumps(cache), encoding="utf-8")
        self.assertIsNone(rtc._read_cache())
        self.assertEqual(rtc.state_info()["source"], "none")


if __name__ == "__main__":
    unittest.main(verbosity=2)
