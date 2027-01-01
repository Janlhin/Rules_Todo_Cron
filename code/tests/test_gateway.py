#!/usr/bin/env python3
"""通知送达网关的聚焦测试：三态、多渠道汇总、逐路落账、无回执不冒充送达。

运行：
    python -m unittest code.tests.test_gateway -v
    python code/tests/test_gateway.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "code"))
import rtc_core  # noqa: E402
import rtc_gateway as gw  # noqa: E402

AT = datetime(2026, 11, 17, 7, 0, tzinfo=timezone(timedelta(hours=8)))


class FailingAdapter:
    def send(self, message: str, channel: str, config: gw.GatewayConfig, at: datetime) -> gw.AdapterOutcome:
        return gw.AdapterOutcome(accepted=False, detail="boom: channel down")


class FlakyAdapter:
    """前 fail_times 次拒绝，之后接受。"""

    def __init__(self, fail_times: int) -> None:
        self.fail_times = fail_times
        self.calls = 0

    def send(self, message: str, channel: str, config: gw.GatewayConfig, at: datetime) -> gw.AdapterOutcome:
        self.calls += 1
        if self.calls <= self.fail_times:
            return gw.AdapterOutcome(accepted=False, detail="temporary failure")
        return gw.AdapterOutcome(accepted=True, detail="ok now")


class GatewayCase(unittest.TestCase):
    def setUp(self) -> None:
        self.original = rtc_core.WORKSPACE
        self.ws = Path(tempfile.mkdtemp(prefix="rtc-gateway-test-"))
        rtc_core.set_workspace(self.ws)

    def tearDown(self) -> None:
        rtc_core.set_workspace(self.original)

    def ledger(self) -> list[dict]:
        import rtc_db as state_db

        return state_db.read_delivery(self.ws)


class TestGatewayDispatch(GatewayCase):
    def test_dry_run_multi_channel_summary(self):
        """dry-run 多渠道：每路都汇总、每路都落账，但没有一路算送达。"""
        cfg = gw.GatewayConfig(channels=["weixin", "dingtalk", "feishu"])
        summary = gw.dispatch("早报", "brief-morning", config=cfg, at=AT)

        self.assertEqual(summary.delivered, ())
        self.assertEqual(summary.undelivered, ())
        self.assertEqual(summary.sent, ("weixin", "dingtalk", "feishu"))
        self.assertEqual(len(summary.results), 3)
        rows = self.ledger()
        self.assertEqual([r["target"] for r in rows], ["weixin", "dingtalk", "feishu"])
        self.assertTrue(all(r["result"] == "fail" for r in rows))
        self.assertTrue(all(r["window"] == "brief-morning" for r in rows))
        self.assertTrue(all(r["at"] == AT.isoformat() for r in rows))

    def test_one_channel_failure_does_not_stop_others(self):
        """一路 adapter 失败，其余渠道照发照记。"""
        cfg = gw.GatewayConfig(
            channels=["weixin", "dingtalk", "feishu"],
            adapter_for={"dingtalk": "broken"},
        )
        summary = gw.dispatch(
            "早报",
            "brief-morning",
            config=cfg,
            adapters={"broken": FailingAdapter()},
            at=AT,
        )

        self.assertEqual(summary.delivered, ())
        self.assertEqual(summary.sent, ("weixin", "feishu"))
        self.assertEqual(summary.undelivered, ("dingtalk",))
        rows = self.ledger()
        self.assertEqual(len(rows), 3, "失败那路也要落账，不能漏")
        broken = next(r for r in rows if r["target"] == "dingtalk")
        self.assertEqual(broken["result"], "fail")
        self.assertIn("boom", broken["error"])
        self.assertTrue(all(r["result"] == "fail" for r in rows))  # 无回执同样不算送达

    def test_receipt_ok_is_the_only_delivered_evidence(self):
        """只有回执 ok 才是已送达，落账 result=ok、error=None。"""
        cfg = gw.GatewayConfig(channels=["weixin", "dingtalk"])
        summary = gw.dispatch(
            "早报",
            "brief-morning",
            config=cfg,
            receipts={("brief-morning", "weixin"): "ok"},
            at=AT,
        )

        self.assertEqual(summary.delivered, ("weixin",))
        self.assertEqual(summary.sent, ("dingtalk",))
        rows = {r["target"]: r for r in self.ledger()}
        self.assertEqual(rows["weixin"]["result"], "ok")
        self.assertIsNone(rows["weixin"]["error"])
        self.assertEqual(rows["dingtalk"]["result"], "fail")
        data = rtc_core.delivery_summary("2026-11-17")
        self.assertEqual(data["ok"], 1)
        self.assertEqual(data["failed"], 1)

    def test_no_receipt_never_claims_delivered(self):
        """宿主接受但无回执：状态是 sent，账上未送达，不冒充。"""
        cfg = gw.GatewayConfig(channels=["weixin"])
        summary = gw.dispatch("早报", "brief-morning", config=cfg, at=AT)

        result = summary.results[0]
        self.assertEqual(result.status, gw.SENT)
        self.assertNotEqual(result.status, gw.DELIVERED)
        self.assertTrue(result.accepted, "宿主确实收下了")
        self.assertEqual(result.ledger_result, "fail")
        self.assertIn("no receipt", result.ledger_error)
        self.assertEqual(rtc_core.delivery_summary("2026-11-17")["ok"], 0)

    def test_receipt_fail_marks_undelivered(self):
        """回执 fail：不管 adapter 有没有接受，都是未送达。"""
        cfg = gw.GatewayConfig(channels=["weixin"])
        summary = gw.dispatch(
            "早报",
            "brief-morning",
            config=cfg,
            receipts={("brief-morning", "weixin"): "fail"},
            at=AT,
        )
        self.assertEqual(summary.undelivered, ("weixin",))
        self.assertEqual(self.ledger()[0]["result"], "fail")

    def test_file_adapter_writes_local_outbox(self):
        """本地文件 adapter 把消息落到工作区，不碰外部服务。"""
        cfg = gw.GatewayConfig(channels=["weixin"], adapter_for={"weixin": "file"})
        summary = gw.dispatch("早报", "brief-morning", config=cfg, at=AT)

        out = self.ws / "state" / "gateway-outbox" / "weixin" / "2026-11-17.jsonl"
        self.assertTrue(out.exists())
        row = json.loads(out.read_text(encoding="utf-8").strip())
        self.assertEqual(row["message"], "早报")
        self.assertEqual(row["channel"], "weixin")
        self.assertEqual(summary.sent, ("weixin",))
        self.assertEqual(len(self.ledger()), 1)

    def test_retry_only_on_failure(self):
        """失败重试可配置；关闭时只试一次，开启时最多 max_retries+1 次。"""
        cfg = gw.GatewayConfig(channels=["weixin"], retry_on_failure=True, max_retries=2)
        flaky = FlakyAdapter(fail_times=2)
        summary = gw.dispatch("早报", "brief-morning", config=cfg, adapters={"dry-run": flaky}, at=AT)
        self.assertEqual(summary.results[0].status, gw.SENT)
        self.assertEqual(summary.results[0].attempts, 3)
        self.assertEqual(flaky.calls, 3)

        cfg_off = gw.GatewayConfig(channels=["weixin"])
        flaky_off = FlakyAdapter(fail_times=2)
        summary_off = gw.dispatch(
            "早报", "brief-morning", config=cfg_off, adapters={"dry-run": flaky_off}, at=AT
        )
        self.assertEqual(summary_off.results[0].status, gw.UNDELIVERED)
        self.assertEqual(summary_off.results[0].attempts, 1)


class TestGatewayReceiptWriteIsolation(GatewayCase):
    def test_receipt_write_failure_does_not_stop_other_channels(self):
        """回执写盘抛 OSError：后续通道照发、结果显式标记未记账、不抛异常、不冒充送达。"""
        attempted: list[str] = []

        class RecordingAdapter:
            def send(self, message, channel, config, at):
                attempted.append(channel)
                return gw.AdapterOutcome(accepted=True, detail="host accepted")

        real_record = rtc_core.record_delivery

        def record_raise_on_a(window, target, result, error, at):
            if target == "a":
                raise OSError("disk full")
            return real_record(window, target, result, error, at)

        cfg = gw.GatewayConfig(channels=["a", "b"], adapter_for={"a": "rec", "b": "rec"})
        with patch.object(rtc_core, "record_delivery", side_effect=record_raise_on_a):
            # (c) dispatch 正常返回，没有把 OSError 抛给调用方
            summary = gw.dispatch(
                "早报", "brief-morning", config=cfg, adapters={"rec": RecordingAdapter()}, at=AT
            )

        # (a) 两个通道都被尝试：写盘失败没有挡住 b
        self.assertEqual(attempted, ["a", "b"])
        self.assertEqual(len(summary.results), 2)

        first = summary.results[0]
        # (b) 第一路：宿主接受但无回执 → sent；回执没写成，显式标记
        self.assertEqual(first.channel, "a")
        self.assertEqual(first.status, gw.SENT)
        self.assertTrue(first.accepted)
        self.assertFalse(first.ledger_written)
        self.assertIsNotNone(first.ledger_write_error)
        self.assertIn("OSError", first.ledger_write_error)
        self.assertIn("disk full", first.ledger_write_error)
        # (d) 不谎称已送达：sent 不是 delivered，汇总里也没有 delivered
        self.assertEqual(summary.delivered, ())
        self.assertNotIn("a", summary.delivered)
        self.assertNotEqual(first.ledger_result, "ok")
        # 显式标记要能随序列化交给调用方，不能被吞掉
        data = summary.to_dict()
        self.assertFalse(data["results"][0]["ledger_written"])
        self.assertIn("OSError", data["results"][0]["ledger_write_error"])

        second = summary.results[1]
        self.assertEqual(second.channel, "b")
        self.assertTrue(second.ledger_written)
        self.assertIsNone(second.ledger_write_error)

        # a 没写成账，b 写成了；账里只有 b，且没有任何一条声称送达的 ok
        rows = self.ledger()
        self.assertEqual([r["target"] for r in rows], ["b"])
        self.assertTrue(all(r["result"] == "fail" for r in rows))


class TestGatewayConfig(GatewayCase):
    def test_default_is_all_off(self):
        """默认全关：没有渠道就不发、不落账。"""
        cfg = gw.GatewayConfig()
        summary = gw.dispatch("早报", "brief-morning", config=cfg, at=AT)
        self.assertEqual(summary.results, ())
        self.assertEqual(self.ledger(), [])
        self.assertFalse((self.ws / "state" / "gateway.json").exists())

    def test_load_missing_config_is_all_off(self):
        cfg = gw.load_config()
        self.assertEqual(cfg.channels, [])
        self.assertIsNone(cfg.failure_channel)
        self.assertFalse(cfg.retry_on_failure)

    def test_from_dict_validates(self):
        cfg = gw.GatewayConfig.from_dict(
            {
                "channels": ["weixin"],
                "adapter_for": {"weixin": "file"},
                "retry_on_failure": True,
                "max_retries": 2,
                "failure_channel": "backup",
            }
        )
        self.assertEqual(cfg.adapter_name("weixin"), "file")
        self.assertEqual(cfg.adapter_name("dingtalk"), "dry-run")
        self.assertEqual(cfg.failure_channel, "backup")
        with self.assertRaises(ValueError):
            gw.GatewayConfig.from_dict({"channelz": ["weixin"]})
        with self.assertRaises(ValueError):
            gw.GatewayConfig.from_dict({"max_retries": -1})

    def test_failure_channel_only_on_hard_failure(self):
        """第二渠道：主渠道硬失败才补通知；仅无回执不触发。"""
        cfg = gw.GatewayConfig(
            channels=["weixin"],
            adapter_for={"weixin": "broken"},
            failure_channel="backup",
        )
        summary = gw.dispatch(
            "早报", "brief-morning", config=cfg, adapters={"broken": FailingAdapter()}, at=AT
        )
        self.assertEqual([r.channel for r in summary.results], ["weixin", "backup"])
        self.assertEqual(summary.results[1].role, gw.ROLE_FAILURE)
        self.assertIn("[投递失败]", summary.results[1].message)
        self.assertEqual(len(self.ledger()), 2)

        # 只有无回执时不触发第二渠道（dry-run 默认不会刷 backup）
        cfg_ok = gw.GatewayConfig(channels=["weixin"], failure_channel="backup")
        summary_ok = gw.dispatch("早报", "brief-morning", config=cfg_ok, at=AT)
        self.assertEqual([r.channel for r in summary_ok.results], ["weixin"])


if __name__ == "__main__":
    unittest.main()
