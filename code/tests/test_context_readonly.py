from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from test_rtc import RtcCase, base_routine, rtc


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


class TestContextNoWrites(RtcCase):
    def test_corrupt_routine_with_backup_stays_unchanged(self):
        self.write_routine(base_routine())
        rtc.set_workspace(self.ws)
        rtc.seal_routine()
        path = self.ws / "rules/routines.json"
        path.write_bytes(b"{broken")
        before = {str(p.relative_to(self.ws)): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()}
        rc, out, err = self.cli("status", "--context", now="2026-12-05T09:00:00+08:00")
        self.assertEqual(rc, 0, err)
        self.assertIn("2026-12-05T09:00:00+08:00", out)
        self.assertIn("[RTC 告警]", out)
        after = {str(p.relative_to(self.ws)): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_readonly_commands_leave_state_bytes_unchanged(self):
        """#372 集成回归：只读命令前后 state 目录逐字节一致（含时钟台账）。

        构造两条会写盘的触发源：
        1. 过期 ntp-cache.json → 取时触发 sync() → 写 state/ntp-health.json；
        2. 损坏 routines.json + 已盖章备份 → load_routine() 默认自愈覆盖配置。
        """
        self.write_routine(base_routine())
        rtc.set_workspace(self.ws)
        rtc.seal_routine()
        rc, _, err = self.cli("plan", now="2026-12-05T06:00:00+08:00")
        self.assertEqual(rc, 0, err)

        # 收紧 NTP 探测预算，保证离线用例既触发 sync() 又不卡网络。
        (self.ws / "rules" / "ntp.json").write_text(
            json.dumps(
                {
                    "limits": {
                        "totalBudgetSec": 0.02,
                        "perSourceTimeoutSec": 0.02,
                        "perSourceBudgetSec": 0.02,
                        "perSourceRetries": 0,
                        "probeBatchSize": 1,
                        "maxBatches": 1,
                    }
                }
            ),
            encoding="utf-8",
        )
        now_utc = datetime.now(UTC)
        expired = (now_utc - timedelta(minutes=10)).isoformat()
        cache = {
            "anchorUtc": expired,
            "anchorMonotonic": time.monotonic() - 600,
            "bootTime": (now_utc - timedelta(minutes=10)).timestamp(),
            "offset": 0.012,
            "sourceIp": "203.0.113.10",
            "serverIp": "203.0.113.11",
            "syncedAt": expired,
            "regions": ["mainland"],
            "quorum": 3,
            "samples": [],
        }
        state_dir = self.ws / "state"
        (state_dir / "ntp-cache.json").write_text(json.dumps(cache), encoding="utf-8")
        # 删掉健康台账：若只读路径仍开着时钟落盘，sync() 会重新建出该文件。
        (state_dir / "ntp-health.json").unlink(missing_ok=True)
        (self.ws / "rules" / "routines.json").write_bytes(b"{broken")
        before = _snapshot(state_dir)

        cmds: list[tuple[str, ...]] = [
            ("status",),
            ("status", "--json"),
            ("status", "--context"),
            ("brief",),
            ("checkup",),
            ("checkup", "--json"),
            ("schedule", "2026-12-05"),
            ("schedule", "--month", "2026-12"),
            ("history", "2026-12-05"),
            ("events",),
            ("stats",),
            ("now", "--json"),
        ]
        for cmd in cmds:
            rc, _, err = self.cli(*cmd)
            self.assertIn(rc, (0, 3, 4), f"{' '.join(cmd)} 失败：{err}")
            after = _snapshot(state_dir)
            # now 按 issue #208 设计会追加一条时基留痕（time-read.jsonl + 锁 + 统一库 rtc.db）；
            # 其余 state 文件（含 ntp-cache.json / ntp-health.json）一律不得变动。
            allowed = {"time-read.jsonl", "time-read.jsonl.lock", "rtc.db"} if cmd[0] == "now" else set()
            changed = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
            self.assertTrue(changed <= allowed, f"{' '.join(cmd)} 改写了 state：{sorted(changed)}")
            before = after


class TestReadonlyHitsDiskCache(RtcCase):
    """#459：写命令同步落盘的缓存，只读命令 TTL 内直接命中（clock.cache=true）且不改 state。"""

    def setUp(self):
        super().setUp()
        self.write_routine(base_routine())
        now_utc = datetime.now(UTC)
        cache = {
            "anchorUtc": now_utc.isoformat(),
            "anchorMonotonic": time.monotonic(),
            "bootTime": now_utc.timestamp(),
            "offset": 0.012,
            "sourceIp": "203.0.113.10",
            "serverIp": "203.0.113.11",
            "syncedAt": now_utc.isoformat(),
            "regions": ["mainland", "hongkong", "europe"],
            "quorum": 3,
            "samples": [],
        }
        (self.ws / "state" / "ntp-cache.json").write_text(json.dumps(cache), encoding="utf-8")
        # status --json 无账本时只走文本分支；先用伪造时刻排一份计划当只读前置状态。
        rc, _, err = self.cli("plan", now="2026-12-05T06:00:00+08:00")
        self.assertEqual(rc, 0, err)

    def test_now_and_status_read_disk_cache_and_leave_state_untouched(self):
        before = _snapshot(self.ws / "state")
        rc, out, err = self.cli("now", "--json")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        clock = data["clock"]
        self.assertEqual(clock["source"], "cache")
        self.assertIs(clock["cache"], True)
        self.assertIs(clock["calibrated"], True)
        self.assertFalse(any("未校准" in w for w in data["warnings"]))
        # now 按 #208 只追加时基留痕；时钟台账（ntp-cache.json / ntp-health.json）不得变动。
        after = _snapshot(self.ws / "state")
        allowed = {"time-read.jsonl", "time-read.jsonl.lock", "rtc.db"}
        changed = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
        self.assertTrue(changed <= allowed, f"now 改写了不该改的文件：{sorted(changed - allowed)}")

        rc, out, err = self.cli("status", "--json")
        self.assertEqual(rc, 0, err)
        clock = json.loads(out)["clock"]
        self.assertEqual(clock["source"], "cache")
        self.assertIs(clock["cache"], True)
        self.assertEqual(_snapshot(self.ws / "state"), after, "status --json 改写了 state")

        rc, out, err = self.cli("checkup", "--json")
        self.assertEqual(rc, 0, err)
        clock = json.loads(out)["time"]["clock"]
        self.assertEqual(clock["source"], "cache")
        self.assertIs(clock["cache"], True)
        self.assertEqual(_snapshot(self.ws / "state"), after, "checkup 改写了 state")

        rc, out, err = self.cli("status", "--context")
        self.assertEqual(rc, 0, err)
        self.assertIn("时钟 cache", out)
        self.assertNotIn("未校准", out)
        self.assertEqual(_snapshot(self.ws / "state"), after, "status --context 改写了 state")
