#!/usr/bin/env python3
"""rtc_clock.py — 外部 NTP 唯一时间源：可信时钟核心。

设计口径（一句话）：本机墙钟不可信，「现在几点」只能由外部 NTP 仲裁结果
加上单调时钟推进得来；任何时候拿不到可信时间就失败关闭，绝不回退读系统墙钟。

公开接口（冻结，接线方按这个签名调用，名字与语义不能改）：

- ``ClockUnavailable``：拿不到可信时间时抛出的异常。
- ``set_workspace(path)``：缓存跟着工作区走，落在 ``<workspace>/state/ntp-cache.json``。
- ``set_persist_cache(enabled)``：只读命令（如 ``report``）关掉落盘，仅禁写缓存 / 健康台账，已有缓存仍可读。
- ``now(tz)`` / ``utcnow()`` / ``timestamp()``：可信时间读数。
- ``sync(force=...)``：强制或按需对齐，返回本轮状态字典。
- ``state_info()``：给 status / now 展示用的精简状态。
- ``cmd_clock(args)``：供 rtc_core 的 ``clock`` 子命令调用，负责全部打印与退出码。
- ``set_test_now(iso)``：测试专用冻结锚点，仅在 ``RTC_TEST=1`` 下生效。

批次轮询与健康退避：

- 每轮默认只探一批（``probeBatchSize``），拿到 quorum 就停；``--all`` 才全量探。
- 健康文件 ``state/ntp-health.json`` 记每个域名的最近探测 / 成功 / 失败次数 /
  退避截止时间；失败按阶梯退避，成功立刻清零，永远自动回来，不永久拉黑。
- 同一真实 IP 的多个域名只算一个 quorum 样本，但每个域名各自记健康。

只依赖标准库：socket / struct / urllib / json / time / statistics /
ipaddress / concurrent.futures / random / argparse / pathlib / datetime。
"""

from __future__ import annotations

import argparse
import contextlib
import ipaddress
import json
import math
import os
import random
import socket
import statistics
import struct
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeoutError
from copy import deepcopy
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------- 常量与默认配置

NTP_PORT = 123
NTP_EPOCH_OFFSET = 2208988800  # 1900-01-01 → 1970-01-01 的秒数
PACKET_LEN = 48
REFID_LOOPBACK = b"\x7f\x7f\x01\x01"  # 127.127.1.1：本地伪源标识

# 198.18.0.0/15 是 Clash TUN fake-ip 段；连同 loopback / link-local / 私有地址一并过滤。
_FAKE_IP_NETS = [
    ipaddress.ip_network("198.18.0.0/15"),
]
_PRIVATE_NETS = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
]

# 配置文件缺失时的兜底清单；真实清单以 rules/ntp.json 为准。
DEFAULT_SOURCES: list[dict[str, str]] = [
    {"host": "ntp.aliyun.com", "region": "mainland"},
    {"host": "ntp.tencent.com", "region": "mainland"},
    {"host": "hk.pool.ntp.org", "region": "hongkong"},
    {"host": "de.pool.ntp.org", "region": "europe"},
    {"host": "us.pool.ntp.org", "region": "americas"},
    {"host": "time.apple.com", "region": "americas"},
]

LIMIT_DEFAULTS: dict[str, Any] = {
    "cacheTtlSec": 60,  # 缓存新鲜期：期内不打网络
    "maxStaleSec": 300,  # NTP 暂时失败时，旧锚点最多再撑这么久
    "maxSpreadSec": 1.0,  # 样本 offset 偏离中位数超过这个值即判离群
    "minQuorum": 3,  # 至少采纳这么多不同真实 IP
    "minRegions": 3,  # 至少覆盖这么多不同 region
    "perSourceTimeoutSec": 2.0,  # 单条 UDP 请求超时
    "perSourceRetries": 2,  # 单源额外重试次数（共 3 次尝试）
    "perSourceBudgetSec": 4.0,  # 单源总预算
    "totalBudgetSec": 8.0,  # 全部批次并发总预算
    "allProbeBudgetSec": 60.0,  # clock --all 全量探测总预算（诊断用，允许多打一会儿）
    "maxIpsPerHost": 3,  # 每个域名最多试几个 IP
    "restartDriftSec": 60.0,  # monotonic 与墙钟推进差超过这个值视为重启
    "probeBatchSize": 16,  # 每轮默认探一批的源数
    "maxBatches": 3,  # 一轮最多打几批（48 个），拿到 quorum 即停
}

# 失败退避阶梯：failCount 1→30s … 6→960s，7+ 封顶 3600s。
_BACKOFF_LADDER: dict[int, float] = {
    1: 30.0,
    2: 60.0,
    3: 120.0,
    4: 240.0,
    5: 480.0,
    6: 960.0,
}
_BACKOFF_CAP_SEC = 3600.0

_DOH_ENDPOINTS = (
    "https://dns.alidns.com/resolve?name={host}&type=A",
    "https://dns.google/resolve?name={host}&type=A",
)


class ClockUnavailable(RuntimeError):
    """拿不到可信时间：NTP 仲裁失败，且缓存不在可用窗口内。"""


class _BadReply(Exception):
    """内部信号：响应报文不满足 SNTP 校验，丢弃该样本。"""


__all__ = [
    "ClockUnavailable",
    "set_workspace",
    "set_persist_cache",
    "now",
    "utcnow",
    "local_now",
    "now_read",
    "timestamp",
    "sync",
    "state_info",
    "cmd_clock",
    "set_test_now",
]


# ---------------------------------------------------------------- 工作区与配置

# 未显式设定工作区前，只读不写：缓存与健康文件绝不落在进程 cwd。
# （踩过：安装器在 import 期就调了 now()，结果把 state/ 写进了仓库根目录。）
_ENV_WORKSPACE = os.environ.get("RTC_WORKSPACE")
_WORKSPACE: Path | None = Path(_ENV_WORKSPACE) if _ENV_WORKSPACE else None
_SOURCES: list[dict[str, Any]] = []
_LIMITS: dict[str, Any] = dict(LIMIT_DEFAULTS)
_SOURCE_ADDRESS: str = "auto"
_CACHE: dict[str, Any] | None = None
_HEALTH: dict[str, Any] | None = None
_PERSIST: bool = True
_LAST_ROUTE: str | None = None
_TEST_NOW: datetime | None = None
# 测试口子：按 host 覆盖目标端口；留空走标准 123。
_PORT_MAP: dict[str, int] = {}


def _dest(host: str, ip: str) -> tuple[str, int]:
    return ip, _PORT_MAP.get(host, NTP_PORT)


def set_workspace(path: Path) -> None:
    """切换工作区：缓存、健康文件与配置都跟着走。"""
    global _WORKSPACE, _CACHE, _HEALTH
    _WORKSPACE = path
    _CACHE = None
    _HEALTH = None
    _load_config()


def set_persist_cache(enabled: bool) -> None:
    """开关时钟台账是否落盘。

    只读命令（``report`` 等）调 ``set_persist_cache(False)``：本轮拿到的锚点
    与健康计数只留在进程内存，绝不写 ``state/ntp-cache.json`` / ``ntp-health.json``。
    开关只管写盘：盘上已有的缓存 / 健康台账仍然可读（#459，TTL 内只读路径零网络）。
    关掉时顺手清空内存缓存，避免上一个工作区的锚点被带到下一个落点。
    """
    global _PERSIST, _CACHE, _HEALTH
    _PERSIST = bool(enabled)
    if not _PERSIST:
        _CACHE = None
        _HEALTH = None


def _ws() -> Path:
    """当前工作区；未设定时只用 cwd 当只读落点，不写盘。"""
    return _WORKSPACE if _WORKSPACE is not None else Path.cwd()


def _persist_enabled() -> bool:
    """是否允许写缓存/健康文件：显式设过工作区、且调用方没关掉落盘。

    只约束**写**；盘上已有缓存 / 健康台账的读取只看是否设过工作区（见 ``_read_cache``）。
    """
    return _WORKSPACE is not None and _PERSIST


def _cache_path() -> Path:
    return _ws() / "state" / "ntp-cache.json"


def _health_path() -> Path:
    return _ws() / "state" / "ntp-health.json"


def _config_path() -> Path:
    local = _ws() / "rules" / "ntp.json"
    if local.exists():
        return local
    packaged = Path(__file__).resolve().parent.parent / "rules" / "ntp.json"
    return packaged if packaged.exists() else local


def _coerce_limit(key: str, value: Any) -> Any | None:
    """校验 rules/ntp.json 里的 limits 值；类型或范围不对返回 None，保留默认。"""
    int_min = {
        "minQuorum": 1,
        "minRegions": 1,
        "perSourceRetries": 0,
        "probeBatchSize": 1,
        "maxBatches": 1,
        "maxIpsPerHost": 1,
    }
    float_min = {
        "cacheTtlSec": 0.0,
        "maxStaleSec": 0.0,
        "maxSpreadSec": 0.0,
        "perSourceTimeoutSec": 0.01,
        "perSourceBudgetSec": 0.01,
        "totalBudgetSec": 0.01,
        "allProbeBudgetSec": 1.0,
        "restartDriftSec": 0.01,
    }
    if key in int_min:
        if isinstance(value, int) and not isinstance(value, bool) and value >= int_min[key]:
            return value
        return None
    if key in float_min:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            number = float(value)
            if math.isfinite(number) and number >= float_min[key]:
                return number
        return None
    return None


def _load_config() -> None:
    """读 rules/ntp.json；文件缺失或损坏时退回内置默认，不抛栈。"""
    global _SOURCES, _LIMITS, _SOURCE_ADDRESS
    _SOURCES = [dict(s) for s in DEFAULT_SOURCES]
    _LIMITS = dict(LIMIT_DEFAULTS)
    _SOURCE_ADDRESS = "auto"
    try:
        raw = json.loads(_config_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return
    if not isinstance(raw, dict):
        return
    limits = raw.get("limits")
    if isinstance(limits, dict):
        for key, value in limits.items():
            if key in _LIMITS:
                coerced = _coerce_limit(str(key), value)
                if coerced is not None:
                    _LIMITS[key] = coerced
    batch = raw.get("probeBatchSize")
    if isinstance(batch, int) and not isinstance(batch, bool) and batch >= 1:
        _LIMITS["probeBatchSize"] = batch
    batches = raw.get("maxBatches")
    if isinstance(batches, int) and not isinstance(batches, bool) and batches >= 1:
        _LIMITS["maxBatches"] = batches
    sources = raw.get("sources")
    if isinstance(sources, list) and sources:
        _SOURCES = [dict(s) for s in sources if isinstance(s, dict)]
    addr = raw.get("sourceAddress")
    if isinstance(addr, str):
        _SOURCE_ADDRESS = addr


def _ensure_config() -> None:
    if not _SOURCES:
        _load_config()


# ---------------------------------------------------------------- 时钟底座


def _mono() -> float:
    """单调时钟读数（测试可 monkeypatch 这一个口子推进/回退）。"""
    return time.monotonic()


def _wall() -> float:
    """本地墙钟 Unix 秒。只用于协议本地时间戳与重启检测，绝不作为时间兜底。"""
    return time.time()


def _finite_nonneg(value: Any) -> float | None:
    """仅接受有限、非负的 int/float（排除 bool / NaN / inf）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and number >= 0.0 else None


def _valid_cache(raw: Any) -> bool:
    """校验缓存锚点字段：坏字段视作无缓存，绝不把裸 ValueError 冒泡出时钟层。"""
    if not isinstance(raw, dict):
        return False
    try:
        anchor = datetime.fromisoformat(str(raw["anchorUtc"]))
    except (KeyError, TypeError, ValueError):
        return False
    if anchor.tzinfo is None or anchor.utcoffset() is None:
        return False
    if _finite_nonneg(raw.get("anchorMonotonic")) is None:
        return False
    return _finite_nonneg(raw.get("bootTime")) is not None


def _anchor_time(cache: dict[str, Any], elapsed: float) -> datetime:
    try:
        anchor = datetime.fromisoformat(str(cache["anchorUtc"]))
        if anchor.tzinfo is None or anchor.utcoffset() is None or not math.isfinite(elapsed):
            raise ValueError("锚点非 aware 或推进量非有限值")
        return anchor.astimezone(UTC) + timedelta(seconds=elapsed)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ClockUnavailable(f"缓存锚点损坏：{exc}") from exc


def _now_utc() -> datetime:
    if _TEST_NOW is not None:
        return _TEST_NOW.astimezone(UTC)
    cache = _read_cache()
    if cache is not None and not _restarted(cache):
        window = _cache_window(cache)
        if window["state"] == "fresh":
            return _anchor_time(cache, window["elapsed"])
        if window["state"] == "stale":
            # TTL 已过但还在 maxStale 内：先尝试对齐一轮；网络失败才继续用旧锚点。
            with contextlib.suppress(ClockUnavailable):
                sync(force=False)
            refreshed = _read_cache()
            if refreshed is not None and not _restarted(refreshed):
                refreshed_window = _cache_window(refreshed)
                if refreshed_window["state"] in ("fresh", "stale"):
                    return _anchor_time(refreshed, refreshed_window["elapsed"])
            raise ClockUnavailable("NTP 对齐失败，缓存也已超出 maxStaleSec")
    # 测试环境：从没对齐过（无缓存）时不许打网络，用系统时间兜底，保证用例离线；
    # 已有缓存但过期仍然失败关闭，语义不变。生产路径没有 RTC_TEST，不受影响。
    if cache is None and os.environ.get("RTC_TEST") == "1":
        return datetime.now(UTC)
    # 缓存缺失 / 已过期：尝试一轮网络对齐；失败由 sync 抛 ClockUnavailable。
    sync(force=False)
    cache = _read_cache()
    if cache is not None and not _restarted(cache):
        window = _cache_window(cache)
        if window["state"] in ("fresh", "stale"):
            return _anchor_time(cache, window["elapsed"])
    raise ClockUnavailable("没有可用的外部 NTP 锚点，缓存也不在有效期内")


# ---------------------------------------------------------------- 地址过滤与解析


def _is_usable_remote(ip: str) -> bool:
    """远端 IP 过滤：丢掉 loopback / link-local / multicast / 未指定 / fake-ip / 私有段。"""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if not isinstance(addr, ipaddress.IPv4Address):
        return False
    if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified:
        return False
    for net in _FAKE_IP_NETS:
        if addr in net:
            return False
    return all(addr not in net for net in _PRIVATE_NETS)


def _doh_query(endpoint: str, host: str) -> list[str]:
    url = endpoint.format(host=host)
    req = urllib.request.Request(url, headers={"Accept": "application/dns-json"})
    with urllib.request.urlopen(req, timeout=3.0) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    answer = payload.get("Answer") if isinstance(payload, dict) else None
    if not isinstance(answer, list):
        return []
    ips: list[str] = []
    for entry in answer:
        if not isinstance(entry, dict):
            continue
        try:
            record_type = int(entry.get("type", 0))
        except (TypeError, ValueError):
            continue
        if record_type != 1:
            continue
        data = entry.get("data")
        if isinstance(data, str) and _is_usable_remote(data):
            ips.append(data)
    return ips


def _system_resolve(host: str) -> list[str]:
    """DoH 全失败后的兜底：系统 DNS；拿到的 fake-ip 照样过滤。"""
    try:
        infos = socket.getaddrinfo(host, NTP_PORT, family=socket.AF_INET, type=socket.SOCK_DGRAM)
    except OSError:
        return []
    return [str(info[4][0]) for info in infos if _is_usable_remote(str(info[4][0]))]


def resolve_ips(host: str) -> list[str]:
    """先 DoH（alidns → google），全失败再退系统 DNS；每域名最多 3 个可用 IP。"""
    ips: list[str] = []
    for endpoint in _DOH_ENDPOINTS:
        try:
            ips = _doh_query(endpoint, host)
        except (urllib.error.URLError, TimeoutError, ValueError, TypeError, OSError):
            ips = []
        if ips:
            break
    if not ips:
        ips = _system_resolve(host)
    seen: set[str] = set()
    ordered: list[str] = []
    for ip in ips:
        if ip not in seen:
            seen.add(ip)
            ordered.append(ip)
    return ordered[: int(_LIMITS["maxIpsPerHost"])]


def _local_ipv4s() -> list[str]:
    """枚举本机 IPv4；过滤 loopback / link-local / fake-ip / 未指定。"""
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, family=socket.AF_INET)
    except OSError:
        return []
    out: list[str] = []
    for info in infos:
        ip = str(info[4][0])
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified:
            continue
        if any(addr in net for net in _FAKE_IP_NETS):
            continue
        out.append(ip)
    return out


def _pick_source_ip() -> str | None:
    """auto：优先私网物理地址（10/172.16/192.168），其余可用地址次之。"""
    addrs = _local_ipv4s()
    private = [ip for ip in addrs if any(ipaddress.ip_address(ip) in net for net in _PRIVATE_NETS)]
    if private:
        return private[0]
    if addrs:
        return addrs[0]
    return None


# ---------------------------------------------------------------- SNTP 报文


def _build_request(originate: bytes) -> bytes:
    packet = bytearray(PACKET_LEN)
    packet[0] = (0 << 6) | (4 << 3) | 3  # LI=0, VN=4, Mode=3 (client)
    packet[1] = 0  # stratum
    packet[2] = 6  # poll
    packet[3] = 0xEC  # precision
    packet[40:48] = originate
    return bytes(packet)


def _ntp_unix(raw: bytes) -> float:
    sec, frac = struct.unpack("!II", raw)
    return float(sec - NTP_EPOCH_OFFSET + frac / (2**32))


def _parse_reply(data: bytes, originate: bytes) -> dict[str, Any]:
    if len(data) < PACKET_LEN:
        raise _BadReply(f"报文过短：{len(data)} 字节")
    li = data[0] >> 6
    mode = data[0] & 0x07
    stratum = data[1]
    refid = data[12:16]
    originate_echo = data[24:32]
    receive_raw = data[32:40]
    transmit_raw = data[40:48]

    if mode != 4:
        raise _BadReply(f"mode={mode} 不是 server(4)")
    if li == 3:
        raise _BadReply("LI=3（未同步）")
    if not (1 <= stratum <= 14):
        raise _BadReply(f"stratum={stratum} 不在 1..14")
    if refid == REFID_LOOPBACK:
        raise _BadReply("refid=127.127.1.1（本地伪源）")
    if transmit_raw == b"\x00" * 8:
        raise _BadReply("transmit 时间戳为零")
    if originate_echo != originate:
        raise _BadReply("originate 未回显同一请求")

    t1 = _ntp_unix(receive_raw)
    t2 = _ntp_unix(transmit_raw)
    return {"stratum": stratum, "refid": refid.hex(), "t1": t1, "t2": t2}


def _exchange(
    host: str,
    region: str,
    ip: str,
    source_ip: str | None,
) -> dict[str, Any]:
    """对单个 IP 跑一轮 SNTP；source_ip 为 None 时走默认路由。"""
    originate = struct.pack("!Q", random.getrandbits(64))
    request = _build_request(originate)
    timeout = float(_LIMITS["perSourceTimeoutSec"])
    deadline = _mono() + float(_LIMITS["perSourceBudgetSec"])

    last_error: Exception | None = None
    attempt = 0
    max_attempts = 1 + int(_LIMITS["perSourceRetries"])
    while attempt < max_attempts and _mono() < deadline:
        attempt += 1
        sock: socket.socket | None = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(min(timeout, max(0.05, deadline - _mono())))
            bound = False
            if source_ip:
                try:
                    sock.bind((source_ip, 0))
                    bound = True
                except OSError:
                    # 绑定物理源地址失败：退回默认路由，不放弃该源。
                    bound = False
            t0 = _wall()
            sock.sendto(request, _dest(host, ip))
            data, _ = sock.recvfrom(PACKET_LEN)
            t3 = _wall()
            m3 = _mono()  # 与 t3 同一瞬时的单调读数：corrected 是该时刻的真值估计
            parsed = _parse_reply(data, originate)
            t1, t2 = parsed["t1"], parsed["t2"]
            offset = ((t1 - t0) + (t2 - t3)) / 2.0
            rtt = (t3 - t0) - (t2 - t1)
            if rtt < 0 or rtt > 2.0:
                raise _BadReply(f"rtt={rtt:.3f}s 超出 [0, 2.0] 允许范围")
            corrected = t2 + rtt / 2.0
            return {
                "host": host,
                "region": region,
                "ip": ip,
                "bound": bound,
                "sourceAddr": source_ip if bound else None,
                "stratum": parsed["stratum"],
                "refid": parsed["refid"],
                "offset": offset,
                "rtt": rtt,
                "corrected": corrected,
                "t3Monotonic": m3,
            }
        except (OSError, _BadReply, struct.error) as exc:
            last_error = exc
        finally:
            if sock is not None:
                sock.close()
    raise _BadReply(f"{host}({ip}) 全部尝试失败：{last_error}")


def _query_source(source: dict[str, Any]) -> dict[str, Any] | None:
    host = str(source["host"])
    region = str(source["region"])
    preferred = source.get("preferredIp")
    ips = resolve_ips(host)
    if isinstance(preferred, str) and preferred and _is_usable_remote(preferred):
        ips = [preferred] + [ip for ip in ips if ip != preferred]

    if _SOURCE_ADDRESS == "":
        source_ip: str | None = None
    elif _SOURCE_ADDRESS == "auto":
        source_ip = _pick_source_ip()
    else:
        source_ip = _SOURCE_ADDRESS or None

    samples: list[dict[str, Any]] = []
    for ip in ips:
        for mode_ip, bound in ((source_ip, True), (None, False)):
            try:
                sample = _exchange(host, region, ip, mode_ip)
                sample["bound"] = bound and sample["bound"]
                samples.append(sample)
                break  # 该 IP 已拿到有效样本，不再换模式
            except _BadReply:
                continue
    if not samples:
        return None
    # 每源只留 RTT 最小的一条。
    return min(samples, key=lambda s: s["rtt"])


# ---------------------------------------------------------------- 健康文件与退避


def _health_entry() -> dict[str, Any]:
    return {
        "lastProbeAt": None,
        "lastOkAt": None,
        "failCount": 0,
        "nextRetryAt": 0.0,
        "lastOffset": None,
        "lastRtt": None,
        "lastStratum": None,
        "lastIp": None,
    }


def _health_from_disk() -> dict[str, Any]:
    """读磁盘健康台账；缺失 / 损坏 / 结构不对都退回空台账，不抛栈。"""
    try:
        raw = json.loads(_health_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return {"cursor": 0, "servers": {}}
    if not isinstance(raw, dict):
        return {"cursor": 0, "servers": {}}
    servers = raw.get("servers")
    if not isinstance(servers, dict):
        servers = {}
    cursor = raw.get("cursor")
    return {"cursor": int(cursor) if isinstance(cursor, int) else 0, "servers": servers}


def _read_health() -> dict[str, Any]:
    """读健康台账；缺失 / 损坏 / 结构不对都退回空台账，不抛栈。

    落盘模式以磁盘为准（损坏文件照样容忍）；只读命令关掉落盘后，内存计数优先，
    没有内存值时仍读盘上已有台账（只读不写回，退避阶梯跨进程照样生效，#459）。
    """
    global _HEALTH
    if _persist_enabled():
        health = _health_from_disk()
        _HEALTH = deepcopy(health)
        return health
    if _HEALTH is not None:
        return deepcopy(_HEALTH)
    if _WORKSPACE is None:
        return {"cursor": 0, "servers": {}}
    return _health_from_disk()


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    """原子写字节：随机 O_EXCL 临时名 + os.replace，不跟随预置 .tmp 符号链接/硬链接（F-008）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.stem}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _write_health(health: dict[str, Any]) -> None:
    """把本轮健康计数留痕；落盘关掉时只进内存（#226 F2）。"""
    global _HEALTH
    _HEALTH = deepcopy(health)
    if not _persist_enabled():
        return
    try:
        path = _health_path()
        _atomic_write_bytes(path, json.dumps(health, ensure_ascii=False, indent=2).encode("utf-8"))
    except OSError:
        # 健康台账写不进去不能反过来让时钟不可用；下一轮还有机会重写。
        return


def _backoff_delay(fail_count: int) -> float:
    if fail_count <= 0:
        return 0.0
    if fail_count >= 7:
        return _BACKOFF_CAP_SEC
    return _BACKOFF_LADDER.get(fail_count, _BACKOFF_CAP_SEC)


def _record_result(health: dict[str, Any], source: dict[str, Any], sample: dict[str, Any] | None) -> None:
    now = _wall()
    host = str(source["host"])
    servers = health.setdefault("servers", {})
    entry = servers.get(host)
    if not isinstance(entry, dict):
        entry = _health_entry()
        servers[host] = entry
    entry["lastProbeAt"] = now
    if sample is not None:
        entry["failCount"] = 0
        entry["nextRetryAt"] = 0.0
        entry["lastOkAt"] = now
        entry["lastOffset"] = sample["offset"]
        entry["lastRtt"] = sample["rtt"]
        entry["lastStratum"] = sample["stratum"]
        entry["lastIp"] = sample["ip"]
    else:
        entry["failCount"] = int(entry.get("failCount") or 0) + 1
        entry["nextRetryAt"] = now + _backoff_delay(int(entry["failCount"]))


def _health_stats(health: dict[str, Any]) -> dict[str, int]:
    now = _wall()
    ok = fail = backoff = 0
    for entry in (health.get("servers") or {}).values():
        if not isinstance(entry, dict):
            continue
        count = int(entry.get("failCount") or 0)
        if count == 0:
            ok += 1
        elif float(entry.get("nextRetryAt") or 0.0) > now:
            backoff += 1
        else:
            fail += 1
    return {"ok": ok, "fail": fail, "backoff": backoff, "total": ok + fail + backoff}


# ---------------------------------------------------------------- 批次选择


def _select_batch(
    health: dict[str, Any],
    batch_size: int,
    *,
    all_probe: bool,
    selected: set[str],
) -> list[dict[str, Any]]:
    """挑下一批：到期退避重试优先，其次最久未探；保证每个 region 至少 1 个。"""
    servers = health.get("servers") or {}
    now = _wall()
    ranked: list[tuple[int, float, int, dict[str, Any]]] = []
    total = len(_SOURCES) or 1
    for idx, source in enumerate(_SOURCES):
        host = str(source["host"])
        if host in selected:
            continue
        entry = servers.get(host)
        if not isinstance(entry, dict):
            entry = _health_entry()
        count = int(entry.get("failCount") or 0)
        due = count > 0 and float(entry.get("nextRetryAt") or 0.0) <= now
        rank = 0 if due else (2 if count > 0 else 1)
        last = entry.get("lastProbeAt")
        last_probe = float(last) if isinstance(last, (int, float)) else float("-inf")
        ranked.append((rank, last_probe, idx, source))

    if all_probe:
        return [item[3] for item in ranked]

    cursor = int(health.get("cursor") or 0)
    ranked.sort(key=lambda item: (item[0], item[1], (item[2] - cursor) % total))

    chosen: list[dict[str, Any]] = []
    chosen_hosts: set[str] = set()
    by_region: dict[str, list[tuple[int, float, int, dict[str, Any]]]] = {}
    for item in ranked:
        by_region.setdefault(str(item[3]["region"]), []).append(item)
    for region_items in by_region.values():
        if len(chosen) >= batch_size:
            break
        host = str(region_items[0][3]["host"])
        chosen.append(region_items[0][3])
        chosen_hosts.add(host)
    for item in ranked:
        if len(chosen) >= batch_size:
            break
        host = str(item[3]["host"])
        if host not in chosen_hosts:
            chosen.append(item[3])
            chosen_hosts.add(host)
    return chosen


def _query_batch(
    batch: list[dict[str, Any]],
    health: dict[str, Any],
    *,
    total_budget: float | None = None,
) -> list[dict[str, Any]]:
    if not batch:
        return []
    budget = float(_LIMITS["totalBudgetSec"] if total_budget is None else total_budget)
    samples: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=min(10, len(batch))) as pool:
        futures = {pool.submit(_query_source, src): src for src in batch}
        try:
            for future in as_completed(futures, timeout=budget):
                source = futures[future]
                try:
                    sample = future.result()
                except Exception:  # 单源失败不拖垮整批
                    sample = None
                _record_result(health, source, sample)
                if sample is not None:
                    samples.append(sample)
        except FuturesTimeoutError:
            # 超时只取消还没跑完的，不把“没来得及探”误记成失败；否则
            # `clock --all` 一次诊断就会把一批健康源打进退避。
            for future in futures:
                future.cancel()
    return samples


# ---------------------------------------------------------------- 仲裁


def _quorum_met(samples: list[dict[str, Any]]) -> bool:
    """过早停保护：按 ``_arbitrate`` 真正会采纳的样本判断，而不是原始样本。

    原始样本里可能包含被中位数剔除的离群值；只看原始 IP/region 数会在
    “够 3 个但剔完只剩 2 个”时提前 break，最后仲裁仍然失败。
    """
    try:
        result = _arbitrate(samples)
    except ClockUnavailable:
        return False
    return int(result["quorum"]) >= int(_LIMITS["minQuorum"]) and len(result["regions"]) >= int(
        _LIMITS["minRegions"]
    )


def _arbitrate(samples: list[dict[str, Any]]) -> dict[str, Any]:
    if not samples:
        raise ClockUnavailable("没有任何可用 NTP 样本")

    # 统一基准瞬时：anchorUtc 与 anchorMonotonic 必须指向同一时刻。
    ref_mono = _mono()

    # 同一真实 IP 的多个域名只留 RTT 最小的一条，不虚增 quorum。
    by_ip: dict[str, dict[str, Any]] = {}
    for sample in samples:
        current = by_ip.get(str(sample["ip"]))
        if current is None or float(sample["rtt"]) < float(current["rtt"]):
            by_ip[str(sample["ip"])] = sample
    deduped = list(by_ip.values())

    offsets = [float(s["offset"]) for s in deduped]
    median = statistics.median(offsets)
    spread = float(_LIMITS["maxSpreadSec"])
    adopted = [s for s in deduped if abs(float(s["offset"]) - median) <= spread]

    quorum = len(adopted)
    regions = sorted({str(s["region"]) for s in adopted})
    if quorum < int(_LIMITS["minQuorum"]):
        raise ClockUnavailable(f"quorum 不足：{quorum} < {_LIMITS['minQuorum']}")
    if len(regions) < int(_LIMITS["minRegions"]):
        raise ClockUnavailable(f"region 不足：{len(regions)} < {_LIMITS['minRegions']}")

    def _project_to_ref(sample: dict[str, Any]) -> float:
        """把样本在 t3 时刻的真值估计按单调时钟推进外推到 ref_mono。"""
        value = float(sample["corrected"])
        t3_mono = sample.get("t3Monotonic")
        if isinstance(t3_mono, (int, float)) and not isinstance(t3_mono, bool):
            t3 = float(t3_mono)
            if math.isfinite(t3):
                return value + (ref_mono - t3)
        return value

    final_offset = statistics.median(float(s["offset"]) for s in adopted)
    corrected = statistics.median(_project_to_ref(s) for s in adopted)
    best = min(adopted, key=lambda s: float(s["rtt"]))
    local_addr = best.get("sourceAddr")
    anchor = datetime.fromtimestamp(corrected, tz=UTC)
    return {
        "source": "ntp",
        "offset": final_offset,
        "quorum": quorum,
        "regions": regions,
        "sourceIp": local_addr if local_addr else "default",
        "serverIp": best["ip"],
        "samples": adopted,
        "anchorUtc": anchor.isoformat(),
        "anchorMonotonic": ref_mono,
        "bootTime": _wall(),
        "corrected": corrected,
    }


# ---------------------------------------------------------------- 缓存


def _read_cache() -> dict[str, Any] | None:
    """读磁盘缓存；落盘开关只管写，只读命令照样读已有缓存（#459）。

    只有从未显式设过工作区时才不碰盘：那时拿 cwd 当落点只读，不认别处遗留的缓存。
    """
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    if _WORKSPACE is None:
        return None
    try:
        raw = json.loads(_cache_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return None
    if not isinstance(raw, dict) or not _valid_cache(raw):
        return None
    cache: dict[str, Any] = raw
    _CACHE = cache
    return cache


def _restarted(cache: dict[str, Any]) -> bool:
    """重启检测：monotonic 回退，或 monotonic 与墙钟推进差超过阈值，缓存作废。"""
    try:
        anchor_mono = float(cache["anchorMonotonic"])
        boot = float(cache["bootTime"])
    except (KeyError, TypeError, ValueError):
        return True
    mono = _mono()
    if mono < anchor_mono - 1e-6:
        return True
    wall_elapsed = _wall() - boot
    mono_elapsed = mono - anchor_mono
    return abs(wall_elapsed - mono_elapsed) > float(_LIMITS["restartDriftSec"])


def _write_cache(result: dict[str, Any]) -> None:
    global _CACHE
    payload = {
        "anchorUtc": result["anchorUtc"],
        "anchorMonotonic": result["anchorMonotonic"],
        "bootTime": result["bootTime"],
        "offset": result["offset"],
        "sourceIp": result["sourceIp"],
        "serverIp": result["serverIp"],
        "syncedAt": result["anchorUtc"],
        "regions": result["regions"],
        "quorum": result["quorum"],
        "samples": [
            {
                "host": s["host"],
                "region": s["region"],
                "ip": s["ip"],
                "stratum": s["stratum"],
                "refid": s["refid"],
                "offset": s["offset"],
                "rtt": s["rtt"],
            }
            for s in result["samples"]
        ],
    }
    _CACHE = payload
    if not _persist_enabled():
        return
    try:
        path = _cache_path()
        _atomic_write_bytes(path, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
    except OSError:
        # 内存里已经有本轮锚点，进程内读数不受影响；磁盘缓存下一轮再写。
        return


def _cache_window(cache: dict[str, Any]) -> dict[str, Any]:
    """返回缓存新鲜度：fresh（TTL 内）/ stale（TTL 外、maxStale 内）/ expired。"""
    try:
        anchor_mono = _finite_nonneg(cache.get("anchorMonotonic"))
        if anchor_mono is None:
            raise ValueError("anchorMonotonic 非有限非负数")
        elapsed = _mono() - anchor_mono
        ttl = float(_LIMITS["cacheTtlSec"])
        stale_max = float(_LIMITS["maxStaleSec"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ClockUnavailable(f"缓存单调锚点损坏：{exc}") from exc
    if elapsed <= ttl:
        state = "fresh"
    elif elapsed <= stale_max:
        state = "stale"
    else:
        state = "expired"
    return {"state": state, "elapsed": elapsed}


# ---------------------------------------------------------------- 对外对齐与读数


def sync(*, force: bool = False, all_probe: bool = False) -> dict[str, Any]:
    """对齐外部 NTP。force=False 且缓存新鲜时不打网络。返回本轮状态字典。"""
    global _LAST_ROUTE
    _ensure_config()
    cache = _read_cache()
    if not force and not all_probe and cache is not None and not _restarted(cache):
        window = _cache_window(cache)
        if window["state"] == "fresh":
            _LAST_ROUTE = "cache"
            return _result_from_cache(cache, route="cache")

    health = _read_health()
    selected: set[str] = set()
    all_samples: list[dict[str, Any]] = []
    deadline = _mono() + float(_LIMITS["totalBudgetSec"])
    max_batches = int(_LIMITS["maxBatches"]) if not all_probe else 1
    batch_size = len(_SOURCES) if all_probe else int(_LIMITS["probeBatchSize"])
    batches = 0
    while batches < max_batches:
        batch = _select_batch(health, batch_size, all_probe=all_probe, selected=selected)
        if not batch:
            break
        selected.update(str(s["host"]) for s in batch)
        batch_budget = float(_LIMITS["allProbeBudgetSec"]) if all_probe else None
        all_samples.extend(_query_batch(batch, health, total_budget=batch_budget))
        batches += 1
        health["cursor"] = len(selected) % max(len(_SOURCES), 1)
        if _quorum_met(all_samples):
            break
        if _mono() >= deadline:
            break
    _write_health(health)

    try:
        result = _arbitrate(all_samples)
    except ClockUnavailable:
        if cache is not None and not _restarted(cache):
            window = _cache_window(cache)
            if window["state"] in ("fresh", "stale"):
                _LAST_ROUTE = "cache"
                return _result_from_cache(cache, route="cache", health=health)
        raise

    _write_cache(result)
    _LAST_ROUTE = "ntp"
    return _result_from_cache(_read_cache(), route="ntp", health=health)


def _result_from_cache(
    cache: dict[str, Any] | None,
    *,
    route: str,
    health: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if cache is None:
        return {
            "source": route,
            "offset": None,
            "quorum": 0,
            "regions": [],
            "sourceIp": None,
            "serverIp": None,
            "cache": True,
            "health": {"ok": 0, "fail": 0, "backoff": 0, "total": 0},
        }
    window = _cache_window(cache)
    samples = cache.get("samples") or []
    stats = _health_stats(health) if health is not None else {"ok": 0, "fail": 0, "backoff": 0, "total": 0}
    return {
        "source": route,
        "offset": cache.get("offset"),
        "quorum": cache.get("quorum", len(samples)),
        "regions": cache.get("regions", []),
        "sourceIp": cache.get("sourceIp"),
        "serverIp": cache.get("serverIp"),
        "cache": route == "cache",
        "syncedAt": cache.get("syncedAt"),
        "staleSec": round(window["elapsed"], 3),
        "samples": samples,
        "health": stats,
    }


def state_info() -> dict[str, Any]:
    """展示：source / cache / offset / sourceIp（本地绑定）/ serverIp（对端）/ syncedAt / staleSec。

    ``cache`` 与 ``sync()`` 返回的 ``cache`` 同义：本轮读数是否来自缓存锚点推进
    （含只读命令在 TTL 内命中磁盘缓存，此时 ``source == "cache"``）。
    """
    cache = _read_cache()
    if cache is None:
        return {
            "source": "none",
            "cache": False,
            "offset": None,
            "sourceIp": None,
            "serverIp": None,
            "syncedAt": None,
            "staleSec": None,
        }
    window = _cache_window(cache)
    source = _LAST_ROUTE or ("cache" if window["state"] == "fresh" else "ntp")
    return {
        "source": source,
        "cache": source == "cache",
        "offset": cache.get("offset"),
        "sourceIp": cache.get("sourceIp"),
        "serverIp": cache.get("serverIp"),
        "syncedAt": cache.get("syncedAt"),
        "staleSec": round(window["elapsed"], 3),
    }


def now(tz: tzinfo | None = None) -> datetime:
    """返回带时区的可信时间；不传 tz 时给 UTC。不可用时抛 ClockUnavailable。"""
    utc = _now_utc()
    return utc.astimezone(tz) if tz is not None else utc


def utcnow() -> datetime:
    """可信时间，UTC aware。"""
    return _now_utc()


def local_now(tz: tzinfo | None = None) -> datetime:
    """本机墙钟（明确未校准）。只允许只读命令降级路径调用，写命令不得使用。"""
    return datetime.now(tz) if tz is not None else datetime.now(UTC)


def now_read(tz: tzinfo | None = None) -> tuple[datetime, bool]:
    """只读路径取时：优先可信 NTP；不可用时降级本机墙钟并返回 False 标注「未校准」。"""
    try:
        return now(tz), True
    except ClockUnavailable:
        return local_now(tz), False


def timestamp() -> float:
    """可信时间对应的 Unix 时间戳（UTC）。"""
    return _now_utc().timestamp()


def set_test_now(iso: str | None, *, force: bool = False) -> None:
    """测试专用冻结锚点。仅在环境变量 RTC_TEST=1 或调用方已过 --now 门禁（force）时生效。"""
    global _TEST_NOW
    if os.environ.get("RTC_TEST") != "1" and not force:
        return
    if iso is None:
        _TEST_NOW = None
        return
    parsed = datetime.fromisoformat(iso)
    _TEST_NOW = parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# ---------------------------------------------------------------- 命令面


def _render_text(result: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    lines.append(f"{'region':<10} {'ip':<16} {'st':<3} {'refid':<10} {'offset':>10} {'rtt':>8}  采用")
    for sample in result.get("samples") or []:
        offset = float(sample.get("offset", 0))
        rtt_ms = float(sample.get("rtt", 0)) * 1000
        lines.append(
            f"{str(sample.get('region')):<10} {str(sample.get('ip')):<16} {str(sample.get('stratum')):<3} "
            f"{str(sample.get('refid')):<10} {offset:>+10.3f} {rtt_ms:>7.1f}ms  ✓"
        )
    lines.append("")
    lines.append(f"sourceIp : {result.get('sourceIp')}  （本地绑定源地址；default 表示走默认路由）")
    lines.append(f"serverIp : {result.get('serverIp')}  （被采用样本的对端 NTP 地址）")
    lines.append(f"quorum   : {result.get('quorum')}")
    lines.append(f"regions  : {', '.join(str(r) for r in (result.get('regions') or []))}")
    summary_offset = result.get("offset")
    lines.append(f"offset   : {'' if summary_offset is None else f'{float(summary_offset):+.3f}s'}")
    lines.append(f"cache    : {'是（缓存锚点推进）' if result.get('cache') else '否（本轮外部 NTP）'}")
    health = result.get("health") or {}
    lines.append(
        f"health   : ok={health.get('ok', 0)} fail={health.get('fail', 0)} backoff={health.get('backoff', 0)}"
    )
    return lines


def cmd_clock(args: argparse.Namespace) -> int:
    """`clock` 子命令入口：负责全部打印与退出码；NTP 失败返回 3。"""
    want_json = bool(getattr(args, "json", False))
    refresh = bool(getattr(args, "refresh", False))
    all_probe = bool(getattr(args, "all", False))
    try:
        result = sync(force=refresh, all_probe=all_probe)
    except ClockUnavailable as exc:
        if want_json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        else:
            print(f"clock: 可信时间不可用（{exc}）", file=sys.stderr)
        return 3
    except OSError as exc:
        if want_json:
            print(json.dumps({"ok": False, "error": f"状态写不进去：{exc}"}, ensure_ascii=False, indent=2))
        else:
            print(f"clock: 状态写不进去（{exc}）", file=sys.stderr)
        return 3

    if want_json:
        print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
        return 0
    for line in _render_text(result):
        print(line)
    return 0


if __name__ == "__main__":
    # 独立调试入口：python code/rtc_clock.py [--refresh] [--all] [--json]
    parser = argparse.ArgumentParser(prog="rtc_clock", description="外部 NTP 可信时钟")
    parser.add_argument("--refresh", action="store_true", help="强制重新对齐")
    parser.add_argument("--all", action="store_true", help="全量探测全部源（纯诊断）")
    parser.add_argument("--json", action="store_true", help="JSON 输出")
    _args = parser.parse_args()
    raise SystemExit(cmd_clock(_args))
