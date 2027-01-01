#!/usr/bin/env python3
"""缝 B（rtc_http.py）契约测试：仅标准库 unittest，覆盖 HTTP/JSON 契约与核行为。

运行：
    python -m unittest discover -s code/tests -p 'test_rtc_http*.py' -v
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

CODE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CODE))

import rtc_clock  # noqa: E402
import rtc_http  # noqa: E402

GATEWAY_COMMANDS = (
    "status",
    "schedule",
    "history",
    "due",
    "plan",  # overview 由网关映射到 status
    "create",
    "add-window",
    "edit",
    "ack",
    "postpone",
    "cancel",
)
REQUIRED_SUCCESS_KEYS = ("contractVersion", "tzdbVersion", "code", "params", "rev", "seq")
SHANGHAI = timezone(timedelta(hours=8))


def _routine(alarm_windows: list[dict] | None = None) -> dict:
    return {
        "version": 1,
        "timezone": "Asia/Shanghai",
        "tzOffset": "+08:00",
        "dateTypes": {"workday": [1, 2, 3, 4, 5], "weekend": [0, 6], "holidayOverrides": []},
        "alarmWindows": alarm_windows
        if alarm_windows is not None
        else [
            {
                "id": "wake",
                "label": "起床",
                "start": "07:00",
                "end": "07:25",
                "intervalMin": 5,
                "expectFires": 6,
                "ackHints": ["起了"],
            }
        ],
        "rollcalls": [],
        "phases": [],
    }


class RtcHttpCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._old_rtc_test = os.environ.get("RTC_TEST")
        os.environ["RTC_TEST"] = "1"
        cls.server = rtc_http.create_server(host="127.0.0.1", port=0)
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)
        if cls._old_rtc_test is None:
            os.environ.pop("RTC_TEST", None)
        else:
            os.environ["RTC_TEST"] = cls._old_rtc_test

    def setUp(self) -> None:
        self._old_root = os.environ.get("RTC_HTTP_ROOT")
        self.root = Path(tempfile.mkdtemp(prefix="rtc_http_test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        os.environ["RTC_HTTP_ROOT"] = os.path.realpath(str(self.root / "rtc"))
        if self._old_root is None:
            self.addCleanup(os.environ.pop, "RTC_HTTP_ROOT", None)
        else:
            self.addCleanup(os.environ.__setitem__, "RTC_HTTP_ROOT", self._old_root)
        self.addCleanup(rtc_http._IDEMPOTENCY_CACHE.clear)
        rtc_http._IDEMPOTENCY_CACHE.clear()
        self.ws1 = self._init_workspace("u1")
        self.ws2 = self._init_workspace("u2")

    def _init_workspace(self, uid: str) -> Path:
        ws = self.root / "rtc" / uid
        (ws / "rules").mkdir(parents=True)
        (ws / "rules" / "routines.json").write_text(
            json.dumps(_routine(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return ws

    def _request(
        self, path: str, data: bytes | None = None, *, headers: dict[str, str] | None = None
    ) -> tuple[int, dict]:
        req_headers = {"Content-Type": "application/json"}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            method="POST" if data is not None else "GET",
            headers=req_headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

    def _rpc(
        self,
        command: str,
        params: dict | None = None,
        *,
        key: str | None = None,
        ws: Path | None = None,
    ) -> tuple[int, dict]:
        body = {
            "contractVersion": rtc_http.CONTRACT_VERSION,
            "workspace": str(ws or self.ws1),
            "command": command,
            "params": params or {},
            "idempotencyKey": key,
        }
        return self._request("/rpc", json.dumps(body, ensure_ascii=False).encode("utf-8"))

    def _core_cli(self, ws: Path, *args: str) -> tuple[int, str, str]:
        p = subprocess.run(
            [sys.executable, str(CODE / "rtc.py"), "--workspace", str(ws), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=dict(os.environ, RTC_TEST="1"),
        )
        return p.returncode, p.stdout, p.stderr

    def _audit_events(self, ws: Path) -> list[dict]:
        return rtc_http._audit_snapshot(ws)

    def _assert_success_shape(self, body: dict) -> None:
        self.assertNotIn("isError", body)
        for key in REQUIRED_SUCCESS_KEYS:
            self.assertIn(key, body)
        self.assertEqual(body["contractVersion"], rtc_http.CONTRACT_VERSION)
        self.assertIsInstance(body["tzdbVersion"], str)
        self.assertIsInstance(body["code"], str)
        self.assertIsInstance(body["params"], dict)
        self.assertIsInstance(body["rev"], int)
        self.assertIsInstance(body["seq"], int)

    def _assert_error_shape(self, body: dict, code: str) -> None:
        self.assertTrue(body.get("isError"))
        self.assertEqual(body["contractVersion"], rtc_http.CONTRACT_VERSION)
        self.assertEqual(body["code"], code)
        self.assertIsInstance(body.get("message"), str)

    def _prepare_ringing(self, ws: Path, day: str | None = None) -> None:
        # 默认锚定真实今天（上海时区）：写死日期会在跨日/跨年后与 ack 的真实时钟错位
        # （2026-12-31 锚定在 2027-01-01 起被核以「计划日期与结束窗口不符」拒绝）。
        if day is None:
            day = datetime.now(SHANGHAI).date().isoformat()
        rc, _, err = self._core_cli(ws, "plan", "--now", f"{day}T06:00:00+08:00")
        self.assertEqual(rc, 0, err)
        rc, _, err = self._core_cli(ws, "due", "--now", f"{day}T07:01:00+08:00")
        self.assertEqual(rc, 0, err)


class NowContractTest(RtcHttpCase):
    """缝 B `now` 响应契约：params.data.clock.calibrated 必含（OpenPrism#266 /api/tzinfo 消费）。

    --json 类命令统一把核的 JSON 读数包在 params.data（rtc_http.py 信封）；
    clock.calibrated 是强制字段（bool，不缺省），false = 降级本机墙钟（docs/ntp-clock.md §6）。
    """

    def test_now_params_data_carries_calibrated_flag(self) -> None:
        status, body = self._rpc("now", {})
        self.assertEqual(status, 200)
        self._assert_success_shape(body)
        self.assertEqual(body["code"], "NOW_OK")
        data = body["params"]["data"]
        self.assertIsInstance(data.get("date"), str)
        clock = data["clock"]
        self.assertIsInstance(clock, dict)
        self.assertIsInstance(clock.get("calibrated"), bool)
        # #459：校准态下 clock.cache 为 bool，与 source 同义（cache ⇔ source == "cache"）。
        if clock.get("source") != "local-clock":
            self.assertIsInstance(clock.get("cache"), bool)
            self.assertIs(clock["cache"], clock["source"] == "cache")

    def test_now_degrades_with_calibrated_false_when_clock_unavailable(self) -> None:
        with mock.patch.object(rtc_clock, "now", side_effect=rtc_clock.ClockUnavailable("no source")):
            status, body = self._rpc("now", {})
        self.assertEqual(status, 200)
        self._assert_success_shape(body)
        clock = body["params"]["data"]["clock"]
        self.assertIs(clock["calibrated"], False)
        self.assertEqual(clock["source"], "local-clock")


class ContractTest(RtcHttpCase):
    def test_health_and_unknown_path(self) -> None:
        status, body = self._request("/health")
        self.assertEqual(status, 200)
        self._assert_success_shape(body)
        self.assertEqual(body["code"], "OK")
        self.assertEqual(body["params"]["status"], "ok")

        status, body = self._request("/nope")
        self.assertEqual(status, 404)
        self._assert_error_shape(body, "E_NOT_FOUND")

    def test_rpc_success_and_error_shape(self) -> None:
        status, body = self._rpc("status", {"json": True})
        self.assertEqual(status, 200)
        self._assert_success_shape(body)
        self.assertEqual(body["code"], "STATUS")

        status, body = self._rpc("no-such-command")
        self.assertEqual(status, 400)
        self._assert_error_shape(body, "E_UNKNOWN_COMMAND")

    def test_commands_and_event_codes_alignment(self) -> None:
        for cmd in GATEWAY_COMMANDS:
            self.assertIn(cmd, rtc_http.COMMANDS, f"缺少网关命令 {cmd}")
            self.assertIn(cmd, rtc_http.COMMAND_CODES, f"缺少事件码 {cmd}")
        # 与 gateway/i18n.py 目录键对齐，保证网关能渲染结构化事件而非兜底文案。
        expected = {
            "status": "STATUS",
            "create": "CREATED",
            "add-window": "WINDOW_ADDED",
            "ack": "ACKED",
            "postpone": "POSTPONED",
            "cancel": "CANCELLED",
        }
        for cmd, code in expected.items():
            self.assertEqual(rtc_http.COMMAND_CODES[cmd], code)
        self.assertIn("when", rtc_http.COMMANDS["create"].params)
        for param in (
            "id",
            "label",
            "start",
            "end",
            "interval",
            "repeat",
            "ack",
            "ack_policy",
            "checklist",
            "oneoff",
            "date",
            "update",
            "dry_run",
        ):
            self.assertIn(param, rtc_http.COMMANDS["add-window"].params)
        self.assertTrue(rtc_http.COMMANDS["add-window"].write)

    def test_response_never_returns_finished_user_sentences(self) -> None:
        title = "请于明早九点提交季度总结报告"
        status, body = self._rpc("create", {"title": title, "when": "明天下午三点"})
        self.assertEqual(status, 200)
        self._assert_success_shape(body)
        self.assertEqual(body["code"], "CREATED")
        raw = json.dumps(body, ensure_ascii=False)
        # core 投递正文/诊断句（stderr 里的「create: 已记录…」、stdout 的 uid/时刻行）不回传。
        self.assertNotIn("已记录「", raw)
        self.assertNotIn("create: ", raw)
        for ev in body["params"]["events"]:
            for key in rtc_http._AUDIT_DROP_KEYS:
                self.assertNotIn(key, ev)
            if isinstance(ev.get("attributes"), dict):
                for key in rtc_http._AUDIT_DROP_KEYS:
                    self.assertNotIn(key, ev["attributes"])
        # due 的 stdout 是投递正文，dry-run 也只能回结构化字段。
        status, body = self._rpc("due", {"dry_run": True, "now": "2026-12-31T09:00:00+08:00"})
        self.assertEqual(status, 200)
        self.assertEqual(body["code"], "PREVIEW")
        self.assertNotIn("[dry-run]", json.dumps(body, ensure_ascii=False))

    def test_workspace_isolation_and_uid_path_rejection(self) -> None:
        status, body = self._rpc(
            "add-window",
            {
                "id": "only-u1",
                "label": "仅 u1",
                "start": "09:00",
                "end": "09:30",
                "interval": 10,
            },
            ws=self.ws1,
        )
        self.assertEqual(status, 200, body)
        u1_events = len(self._audit_events(self.ws1))
        u2_events = len(self._audit_events(self.ws2))
        self.assertGreater(u1_events, 0)
        self.assertEqual(u2_events, 0)
        self.assertIn("only-u1", (self.ws1 / "rules" / "routines.json").read_text(encoding="utf-8"))
        self.assertNotIn("only-u1", (self.ws2 / "rules" / "routines.json").read_text(encoding="utf-8"))

        bad_workspaces = [
            "relative/dir",
            str(self.root / "rtc" / ".." / "escape"),
            str(self.root / "rtc" / "bad uid!"),
            str(self.root / "rtc" / "u1" / "sub") + "\0x",
            str(self.root / "rtc" / "u1" / "routines.json"),  # 已存在的文件，末级也非 uid
        ]
        for bad in bad_workspaces:
            with self.subTest(bad=bad):
                code = json.dumps(
                    {
                        "contractVersion": "1.0",
                        "workspace": bad,
                        "command": "status",
                        "params": {},
                    }
                ).encode("utf-8")
                status, body = self._request("/rpc", code)
                self.assertEqual(status, 400)
                self._assert_error_shape(body, "E_BAD_WORKSPACE")

    def test_exit_code_2_3_4_mapping(self) -> None:
        # exit 2 -> E_CONFLICT (409)
        with mock.patch.object(rtc_http, "_core_call", return_value=(2, "", "rev 冲突")):
            status, body = self._rpc("ack", {"window": "wake"})
        self.assertEqual(status, 409)
        self._assert_error_shape(body, "E_CONFLICT")

        # exit 3 两语义：校验失败 vs 部分应用
        for stderr, code, http_status in (
            ("校验失败：参数不合法", "E_VALIDATION", 422),
            ("partially applied: 2 of 3 windows", "E_PARTIAL_APPLY", 409),
            ("部分应用：第 2 条失败", "E_PARTIAL_APPLY", 409),
        ):
            with self.subTest(stderr=stderr):
                with mock.patch.object(rtc_http, "_core_call", return_value=(3, "", stderr)):
                    status, body = self._rpc("ack", {"window": "wake"})
                self.assertEqual(status, http_status)
                self._assert_error_shape(body, code)

        # 真实核产生的 exit 3（校验失败）与 exit 4（无匹配）
        status, body = self._rpc("add-window", {"id": "bad", "label": "坏", "start": "09:00"})
        self.assertEqual(status, 422)
        self._assert_error_shape(body, "E_VALIDATION")
        status, body = self._rpc("cancel", {"uid": "no-such-uid"})
        self.assertEqual(status, 404)
        self._assert_error_shape(body, "E_NO_MATCH")

    def test_idempotency_key_no_double_ledger(self) -> None:
        params = {"id": "idem-win", "label": "幂等窗", "start": "09:00", "end": "09:30", "interval": 10}
        status, first = self._rpc("add-window", params, key="k-add-1")
        self.assertEqual(status, 200, first)
        self.assertEqual(first["code"], "WINDOW_ADDED")
        status, second = self._rpc("add-window", params, key="k-add-1")
        self.assertEqual(status, 200, second)
        self.assertEqual(first, second)
        self.assertEqual(len(self._audit_events(self.ws1)), 1)

        # 同一幂等键换另一个 workspace 不应命中缓存
        status, other = self._rpc("add-window", params, key="k-add-1", ws=self.ws2)
        self.assertEqual(status, 200, other)
        self.assertEqual(len(self._audit_events(self.ws2)), 1)

        create_params = {"title": "交周报", "when": "明天下午三点"}
        status, c1 = self._rpc("create", create_params, key="k-create-1")
        self.assertEqual(status, 200, c1)
        before = len(self._audit_events(self.ws1))
        status, c2 = self._rpc("create", create_params, key="k-create-1")
        self.assertEqual(status, 200, c2)
        self.assertEqual(c1, c2)
        self.assertEqual(len(self._audit_events(self.ws1)), before)

    def test_add_window_command(self) -> None:
        status, body = self._rpc(
            "add-window",
            {
                "id": "w2",
                "label": "午休",
                "start": "12:00",
                "end": "12:30",
                "interval": 15,
                "repeat": 2,
                "ack": ["知道了"],
                "update": False,
            },
        )
        self.assertEqual(status, 200, body)
        self._assert_success_shape(body)
        self.assertEqual(body["code"], "WINDOW_ADDED")
        routine = json.loads((self.ws1 / "rules" / "routines.json").read_text(encoding="utf-8"))
        ids = {w["id"] for w in routine["alarmWindows"]}
        self.assertIn("w2", ids)
        self.assertEqual(body["params"]["events"][0]["action"], "add")

    def test_create_when_and_gateway_aliases(self) -> None:
        status, body = self._rpc(
            "create",
            {
                "title": "交报表",
                "when": "明天下午三点",
                "planId": "plan-fixed-1",
            },
        )
        self.assertEqual(status, 200, body)
        self._assert_success_shape(body)
        self.assertEqual(body["code"], "CREATED")
        ev = body["params"]["events"][0]
        self.assertEqual(ev["action"], "create")
        self.assertNotIn("plan-fixed-1", json.dumps(body, ensure_ascii=False))

    def test_ack_command_with_idempotency_key(self) -> None:
        self._prepare_ringing(self.ws1)
        today = datetime.now(SHANGHAI).date().isoformat()
        params = {"windowId": "wake", "date": today}  # 别名 windowId -> --window
        status, body = self._rpc("ack", params, key="ack-key-1")
        self.assertEqual(status, 200, body)
        self._assert_success_shape(body)
        self.assertEqual(body["code"], "ACKED")
        count = len(self._audit_events(self.ws1))
        status, repeat = self._rpc("ack", params, key="ack-key-1")
        self.assertEqual(status, 200, repeat)
        self.assertEqual(body, repeat)
        self.assertEqual(len(self._audit_events(self.ws1)), count)

    def test_due_dry_run(self) -> None:
        before = len(self._audit_events(self.ws1))
        status, body = self._rpc("due", {"dry_run": True, "now": "2026-12-31T07:01:00+08:00"})
        self.assertEqual(status, 200, body)
        self._assert_success_shape(body)
        self.assertEqual(body["code"], "PREVIEW")
        self.assertTrue(body["params"]["dryRun"])
        self.assertTrue(body["params"]["hasFire"])
        self.assertEqual(len(self._audit_events(self.ws1)), before, "dry-run 不得写审计账本")
        self.assertNotIn("回复「起了」", json.dumps(body, ensure_ascii=False))

    def test_status_json(self) -> None:
        status, body = self._rpc("status", {"json": True})
        self.assertEqual(status, 200, body)
        self._assert_success_shape(body)
        self.assertEqual(body["code"], "STATUS")
        self.assertNotIn("尚无计划", json.dumps(body, ensure_ascii=False))
        # 无快照的历史/排程查询走退出码 4 -> E_NO_MATCH
        status, body = self._rpc("history", {"month": "2026-12", "json": True})
        self.assertEqual(status, 404)
        self._assert_error_shape(body, "E_NO_MATCH")

    def test_body_limit_invalid_json_and_bad_contract(self) -> None:
        status, body = self._request("/rpc", b"x" * (rtc_http.MAX_BODY_BYTES + 1))
        self.assertEqual(status, 400)
        self._assert_error_shape(body, "E_BAD_REQUEST")

        for raw in (b"", b"{not-json", b"[]"):
            with self.subTest(raw=raw[:20]):
                status, body = self._request("/rpc", raw)
                self.assertEqual(status, 400)
                self._assert_error_shape(body, "E_BAD_REQUEST")

        status, body = self._request(
            "/rpc",
            json.dumps(
                {
                    "contractVersion": "9.9",
                    "workspace": str(self.ws1),
                    "command": "status",
                    "params": {},
                }
            ).encode("utf-8"),
        )
        self.assertEqual(status, 400)
        self._assert_error_shape(body, "E_CONTRACT_VERSION")

        status, body = self._rpc("status", {"unsupported": 1})
        self.assertEqual(status, 400)
        self._assert_error_shape(body, "E_INVALID_PARAMS")

    def test_write_now_rejected(self) -> None:
        status, body = self._rpc("due", {"now": "2026-12-31T07:01:00+08:00"})
        self.assertEqual(status, 400)
        self._assert_error_shape(body, "E_INVALID_PARAMS")

    def test_param_aliases_and_build_argv(self) -> None:
        spec = rtc_http.COMMANDS["add-window"]
        argv = rtc_http._build_argv(
            spec,
            rtc_http._normalize_params(
                "add-window",
                {
                    "title": "别名窗",
                    "window": {"id": "win-a", "start": "09:00", "end": "09:30"},
                    "interval": 10,
                    "dryRun": True,
                },
            ),
        )
        self.assertEqual(argv[0], "--id")
        self.assertEqual(argv[1], "win-a")
        self.assertIn("--label", argv)
        self.assertIn("--dry-run", argv)
        self.assertEqual(rtc_http._normalize_params("postpone", {"windowId": "wake"}), {"window": "wake"})
        self.assertEqual(rtc_http._normalize_params("create", {"planId": "p1", "title": "x"}), {"title": "x"})
        self.assertEqual(rtc_http._normalize_params("ack", {"note": "已处理"}), {"text": "已处理"})
        # 规范参数优先于别名
        normalized = rtc_http._normalize_params("ack", {"windowId": "w1", "window": "w2"})
        self.assertEqual(normalized["window"], "w2")

    def test_idempotency_conflict_on_param_mismatch(self) -> None:
        params = {"id": "a", "label": "窗 A", "start": "09:00", "end": "09:30", "interval": 10}
        status, first = self._rpc("add-window", params, key="same")
        self.assertEqual(status, 200, first)
        self.assertEqual(first["code"], "WINDOW_ADDED")
        count = len(self._audit_events(self.ws1))

        status, body = self._rpc("add-window", dict(params, id="b", label="窗 B"), key="same")
        self.assertEqual(status, 409, body)
        self._assert_error_shape(body, "E_IDEMPOTENCY_CONFLICT")
        self.assertEqual(len(self._audit_events(self.ws1)), count)
        self.assertNotIn('"id": "b"', (self.ws1 / "rules" / "routines.json").read_text(encoding="utf-8"))

        # 规范化等价请求（window 对象摊平 + 键序不同）仍应命中同一缓存
        equivalent = {"window": {k: params[k] for k in reversed(list(params))}}
        status, repeat = self._rpc("add-window", equivalent, key="same")
        self.assertEqual(status, 200, repeat)
        self.assertEqual(repeat, first)

        # 同键换命令也算参数冲突
        status, body = self._rpc("create", {"title": "交周报", "when": "明天下午三点"}, key="same")
        self.assertEqual(status, 409, body)
        self._assert_error_shape(body, "E_IDEMPOTENCY_CONFLICT")

    def test_idempotency_persists_across_process_cache_reset(self) -> None:
        params = {"id": "persist-win", "label": "持久化窗", "start": "09:00", "end": "09:30", "interval": 10}
        status, first = self._rpc("add-window", params, key="persist-1")
        self.assertEqual(status, 200, first)
        count = len(self._audit_events(self.ws1))
        rtc_http._IDEMPOTENCY_CACHE.clear()  # 模拟进程重启，进程内缓存清空
        status, second = self._rpc("add-window", params, key="persist-1")
        self.assertEqual(status, 200, second)
        self.assertEqual(second, first)
        self.assertEqual(len(self._audit_events(self.ws1)), count)
        status, conflict = self._rpc("add-window", dict(params, id="other"), key="persist-1")
        self.assertEqual(status, 409, conflict)
        self._assert_error_shape(conflict, "E_IDEMPOTENCY_CONFLICT")

    def test_workspace_root_and_symlink_rejection(self) -> None:
        outside = self.root / "victim-project"  # 合法 uid 名但不在允许根内
        status, body = self._rpc("status", ws=outside)
        self.assertEqual(status, 400, body)
        self._assert_error_shape(body, "E_BAD_WORKSPACE")
        self.assertFalse(outside.exists())

        with mock.patch.dict(os.environ, {"RTC_HTTP_ROOT": ""}):
            status, body = self._rpc("status")
        self.assertEqual(status, 400, body)
        self._assert_error_shape(body, "E_BAD_WORKSPACE")

        target = self.root / "outside-target"
        target.mkdir()
        # 模拟 POSIX 符号链接解析结果：Windows 无符号链接权限时仍覆盖真实路径校验。
        real_realpath = os.path.realpath
        linked_ws = self.root / "rtc" / "u1_escape"
        linked_parent = self.root / "rtc" / "link_dir" / "u9"

        def fake_realpath(path: str | os.PathLike[str], *args: Any, **kwargs: Any) -> str:
            if str(path) == str(linked_ws):
                return str(target)
            if str(path) == str(linked_parent):
                return str(target / "u9")
            return real_realpath(path, *args, **kwargs)

        with mock.patch.object(rtc_http.os.path, "realpath", side_effect=fake_realpath):
            with mock.patch.object(rtc_http.Path, "is_symlink", return_value=True):
                status, body = self._rpc("status", ws=linked_ws)
            self.assertEqual(status, 400, body)
            self._assert_error_shape(body, "E_BAD_WORKSPACE")
            with mock.patch.object(rtc_http.Path, "is_symlink", return_value=False):
                status, body = self._rpc("status", ws=linked_parent)
            self.assertEqual(status, 400, body)
            self._assert_error_shape(body, "E_BAD_WORKSPACE")
        self.assertEqual(list(target.iterdir()), [])

        link = self.root / "rtc" / "u1_link"
        try:
            link.symlink_to(target, target_is_directory=True)
            parent_link = self.root / "rtc" / "link_dir"
            parent_link.symlink_to(target, target_is_directory=True)
        except (OSError, NotImplementedError):
            return  # 平台不支持创建符号链接，上面已用模拟真实路径覆盖
        for bad in (link, parent_link / "u9"):
            with self.subTest(bad=str(bad)):
                status, body = self._rpc("status", ws=bad)
                self.assertEqual(status, 400, body)
                self._assert_error_shape(body, "E_BAD_WORKSPACE")
        self.assertEqual(list(target.iterdir()), [])

    def test_rpc_token_auth(self) -> None:
        token = "test-shared-secret"
        payload = json.dumps(
            {
                "contractVersion": rtc_http.CONTRACT_VERSION,
                "workspace": str(self.ws1),
                "command": "status",
                "params": {},
            }
        ).encode("utf-8")
        with mock.patch.dict(os.environ, {"RTC_HTTP_TOKEN": token}):
            for headers in (None, {"Authorization": "Bearer wrong"}):
                with self.subTest(headers=headers):
                    status, body = self._request("/rpc", payload, headers=headers)
                    self.assertEqual(status, 401, body)
                    self._assert_error_shape(body, "E_UNAUTHORIZED")
            for headers in (
                {"Authorization": f"Bearer {token}"},
                {"X-RTC-Token": token},
            ):
                with self.subTest(headers=headers):
                    status, body = self._request("/rpc", payload, headers=headers)
                    self.assertEqual(status, 200, body)
                    self._assert_success_shape(body)
            status, body = self._request("/health")
            self.assertEqual(status, 200)
            server = rtc_http.create_server(host="127.0.0.1", port=0)
            server.server_close()
            server = rtc_http.create_server(host="0.0.0.0", port=0)
            server.server_close()

        with self.assertRaisesRegex(ValueError, "RTC_HTTP_TOKEN"):
            rtc_http.create_server(host="0.0.0.0", port=0)

    def test_overview_not_registered(self) -> None:
        # overview 不注册为缝 B 命令（网关把 overview 映射到 status）；直接请求
        # 返回 400 E_UNKNOWN_COMMAND，保持 API 面最小。
        self.assertNotIn("overview", rtc_http.COMMANDS)
        self.assertNotIn("overview", rtc_http.COMMAND_CODES)
        status, body = self._rpc("overview", {"date": "2026-12-31"})
        self.assertEqual(status, 400, body)
        self._assert_error_shape(body, "E_UNKNOWN_COMMAND")

    def test_internal_exception_sanitized(self) -> None:
        secret = str(self.root / "private" / "secret-path")
        with (
            mock.patch.object(rtc_http, "_exec_one", side_effect=RuntimeError(f"读取失败：{secret}")),
            mock.patch.object(sys, "stderr", new_callable=io.StringIO) as err,
        ):
            status, body = self._rpc("status")
        self.assertEqual(status, 500)
        self._assert_error_shape(body, "E_INTERNAL")
        self.assertNotIn(secret, json.dumps(body, ensure_ascii=False))
        self.assertNotIn("RuntimeError", body["message"])
        self.assertIn(secret, err.getvalue())

    def test_due_event_code_uses_first_fire_action(self) -> None:
        missed = {"action": "due-missed", "target": "wake"}
        fire = {"action": "due-fire", "target": "w2"}
        with (
            mock.patch.object(rtc_http, "_core_call", return_value=(0, "投递正文", "")),
            mock.patch.object(rtc_http, "_audit_snapshot", side_effect=[[], [missed, fire]]),
        ):
            status, body = self._rpc("due")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["code"], "DUE")
        self.assertEqual(body["params"]["fired"], ["w2"])

    def test_add_window_rejects_non_object_window(self) -> None:
        for bad in ("not-an-object", ["a"], 123, None):
            with self.subTest(bad=bad):
                status, body = self._rpc("add-window", {"id": "w", "window": bad})
                self.assertEqual(status, 400, body)
                self._assert_error_shape(body, "E_INVALID_PARAMS")

    def test_plan_build_argv_omits_adapter_bool_flags(self) -> None:
        argv = rtc_http._build_argv(
            rtc_http.COMMANDS["plan"],
            {"dry_run": True, "preview": True, "for_date": "2026-12-31"},
        )
        self.assertNotIn("", argv)
        self.assertEqual(argv, ["--for-date", "2026-12-31"])

    def test_plan_dry_run_goes_through_preview_branch(self) -> None:
        # plan 的 dry_run/preview 只走 :preview 分支（只读 simulate），不落写路径；
        # 也不写审计账本。写路径上原有的 plan+dry_run→PREVIEW 分支已删除。
        before = len(self._audit_events(self.ws1))
        status, body = self._rpc("plan", {"dry_run": True, "for_date": "2026-12-31"})
        self.assertEqual(status, 200, body)
        self._assert_success_shape(body)
        self.assertEqual(body["code"], "PLAN_PREVIEW")
        self.assertTrue(body["params"]["preview"])
        self.assertEqual(len(self._audit_events(self.ws1)), before, "dry-run 不得写审计账本")


if __name__ == "__main__":
    unittest.main(verbosity=2)
