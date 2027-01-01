#!/usr/bin/env python3
"""缝 B：RTC 核的薄 HTTP/JSON 适配层（仅 Python 3.11+ 标准库）。

  python rtc_http.py                      # 监听 RTC_HTTP_HOST / RTC_HTTP_PORT，默认 127.0.0.1:8788

安全启用（生产/多用户部署必须配置）：
  RTC_HTTP_ROOT  允许 workspace 所在的根目录（绝对路径；多个用 os.pathsep 分隔）。
                 未配置时 fail-closed：/rpc 拒绝所有 workspace 请求（E_BAD_WORKSPACE），
                 防止任意本机进程通过指定绝对路径读写他人数据。
  RTC_HTTP_TOKEN 共享密钥；配置后 /rpc 必须带 Authorization: Bearer <token>
                 或 X-RTC-Token: <token>，否则 401 E_UNAUTHORIZED。
                 未配置时仅允许环回地址监听（127.0.0.1 / ::1 / localhost）；
                 如需监听非环回地址，必须先配置 RTC_HTTP_TOKEN。
  RTC_HTTP_HOST / RTC_HTTP_PORT 监听地址与端口（默认 127.0.0.1:8788）。

接口（与语言无关，网关只依赖此契约，不 import RTC 任何 Python 模块）：

  GET  /health                            -> 存活与版本
  POST /rpc                               -> 唯一命令入口

请求：
  {"contractVersion":"1.0","workspace":"<绝对路径>","command":"plan|due|ack|...",
   "params":{...},"idempotencyKey":"..."}

成功响应：
  {"contractVersion":"1.0","tzdbVersion":"...","code":"OK|CREATED|WINDOW_ADDED|...",
   "params":{...},"rev":<int>,"seq":<int>}

失败响应：
  {"contractVersion":"1.0","isError":true,"code":"E_...","message":"..."}

--json 命令的 params 形状：
  `now` / `checkup` / `status --json` 等 json=True 命令统一把核的 JSON 读数
  包在 params.data（{"events":[...], "data":<该命令 --json 权威读数>}），
  消费方不得在 params 顶层直取业务字段。
  其中 `now` 的 data.clock.calibrated 是强制字段（bool，必含，不缺省）：
    true  = 外部 NTP 校准正常；
    false = 外部 NTP 不可用，已降级本机墙钟（只读降级口径见 docs/ntp-clock.md §6）。
  同块可选字段 data.clock.cache（bool，#459）：true = 本次读数来自缓存锚点推进
  （含只读命令 TTL 内命中磁盘缓存），false = 非缓存；旧消费方可忽略。
  消费方（OpenPrism#266 /api/tzinfo）对缺失按 null 容错，缺字段不视为契约破坏；
  新增字段属向后兼容变更，不动 contractVersion 主版本。

硬约束：
  - 绝不返回成品用户句子：core 的 stdout 是投递正文，这里只丢弃/捕获，
    响应只由结构化审计事件（code + params）与 --json 结构化查询构成；
  - 与原生 rtc.py CLI 共用同一套 rtc_core 核函数，不改任何判定逻辑，
    保持「stdout 空即静默 / stderr 诊断 / 退出码 0·2·3·4」契约；
  - 每次请求用 core.set_workspace() 绑定请求里的 workspace，不依赖进程级
    WORKSPACE；进程内串行化核调用以避免全局状态串味，跨进程仍复用现有
    rev CAS、msvcrt/fcntl 锁与原子写。
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import hmac
import io
import ipaddress
import json
import os
import re
import sqlite3
import sys
import threading
import time
import traceback
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field
from email.message import Message
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import rtc_audit
import rtc_core as core
import rtc_db

CONTRACT_VERSION = "1.0"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8788
MAX_BODY_BYTES = 1024 * 1024
# 超限拒收时最多愿意从 socket 排空丢弃的请求体字节数；超过则直接 Connection: close。
_DRAIN_LIMIT_BYTES = 2 * 1024 * 1024
MAX_IDEMPOTENCY_CACHE = 1024
# 写命令幂等响应的跨进程持久化库（位于各 workspace 的 state/ 下，不触碰核的 rtc.db）。
IDEMPOTENCY_DB_NAME = "http-idempotency.db"
# 与网关 workspace_for_uid 一致：一用户一 workspace，目录名即 uid。
UID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

# 退出码 3 同时承载「校验失败」与「部分应用」两种语义；用 core 在 stderr 上
# 明确打印的标记区分，映射为两个稳定错误码，不靠猜测。
_PARTIAL_APPLY_RE = re.compile(r"partially applied|部分应用", re.IGNORECASE)


class RpcError(Exception):
    """带稳定错误码与 HTTP 状态的缝 B 请求错误。"""

    def __init__(self, code: str, message: str, status: int = HTTPStatus.BAD_REQUEST):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass(frozen=True)
class ParamSpec:
    flag: str  # "--title" 或 ""（位置参数）
    kind: str = "value"  # value | bool | repeat | positional
    default: Any = None


@dataclass(frozen=True)
class CommandSpec:
    cli: str
    params: Mapping[str, ParamSpec] = field(default_factory=dict)
    json: bool = False
    write: bool = False
    default_json: bool = True


def _p(flag: str, kind: str = "value") -> ParamSpec:
    return ParamSpec(flag=flag, kind=kind)


COMMANDS: dict[str, CommandSpec] = {
    "plan": CommandSpec(
        "plan",
        {
            "force": _p("--force", "bool"),
            "reset_ringing": _p("--reset-ringing", "bool"),
            "for_date": _p("--for-date"),
            "dry_run": _p("", "bool"),
            "preview": _p("", "bool"),
            "now": _p("--now"),
        },
        write=True,
    ),
    "due": CommandSpec(
        "due",
        {
            "now": _p("--now"),
            "dry_run": _p("--dry-run", "bool"),
            "bootstrap": _p("--bootstrap", "bool"),
        },
        write=True,
    ),
    "ack": CommandSpec(
        "ack",
        {
            "window": _p("--window"),
            "text": _p("--text"),
            "date": _p("--date"),
            "source": _p("--source"),
            "event_id": _p("--event-id"),
            "snooze": _p("--snooze"),
        },
        write=True,
    ),
    "status": CommandSpec("status", {"context": _p("--context", "bool"), "now": _p("--now")}, json=True),
    "create": CommandSpec(
        "create",
        {
            "title": _p("--title"),
            "when": _p("--when"),
            "start": _p("--start"),
            "end": _p("--end"),
            "rrule": _p("--rrule"),
            "owner": _p("--owner"),
            "deadline": _p("--deadline"),
            "pre_remind": _p("--pre-remind"),
            "ddl_ladder": _p("--ddl-ladder", "repeat"),
            "snooze": _p("--snooze"),
            "uid": _p("--uid"),
        },
        write=True,
    ),
    "edit": CommandSpec(
        "edit",
        {
            "uid": _p("--uid"),
            "alias": _p("--alias"),
            "title": _p("--title"),
            "start": _p("--start"),
            "end": _p("--end"),
            "rrule": _p("--rrule"),
            "owner": _p("--owner"),
            "deadline": _p("--deadline"),
            "pre_remind": _p("--pre-remind"),
            "ddl_ladder": _p("--ddl-ladder", "repeat"),
            "snooze": _p("--snooze"),
        },
        write=True,
    ),
    "postpone": CommandSpec(
        "postpone",
        {
            "window": _p("--window"),
            "to": _p("--to"),
            "days": _p("--days"),
            "deadline": _p("--deadline", "bool"),
        },
        write=True,
    ),
    "cancel": CommandSpec(
        "cancel",
        {
            "window": _p("--window"),
            "uid": _p("--uid"),
            "alias": _p("--alias"),
            "date": _p("--date"),
            "undo": _p("--undo", "bool"),
        },
        write=True,
    ),
    "history": CommandSpec(
        "history",
        {
            "date": _p("", "positional"),
            "month": _p("--month"),
            "range": _p("--range"),
            "query": _p("--q"),
            "kind": _p("--kind"),
            "json": _p("--json", "bool"),
        },
        json=True,
    ),
    "schedule": CommandSpec(
        "schedule",
        {
            "date": _p("", "positional"),
            "month": _p("--month"),
            "query": _p("--q"),
            "kind": _p("--kind"),
            "json": _p("--json", "bool"),
        },
        json=True,
    ),
    "add-window": CommandSpec(
        "add-window",
        {
            "id": _p("--id"),
            "label": _p("--label"),
            "start": _p("--start"),
            "end": _p("--end"),
            "interval": _p("--interval"),
            "repeat": _p("--repeat"),
            "expect_fires": _p("--expect-fires"),
            "ack": _p("--ack", "repeat"),
            "ack_policy": _p("--ack-policy"),
            "checklist": _p("--checklist", "repeat"),
            "checklist_repeat": _p("--checklist-repeat", "bool"),
            "checklist_once": _p("--checklist-once", "bool"),
            "valid_from": _p("--valid-from"),
            "valid_until": _p("--valid-until"),
            "date_types": _p("--date-types"),
            "by_month_day": _p("--by-month-day", "repeat"),
            "oneoff": _p("--oneoff", "bool"),
            "date": _p("--date"),
            "format": _p("--format"),
            "update": _p("--update", "bool"),
            "dry_run": _p("--dry-run", "bool"),
        },
        write=True,
    ),
    "checkup": CommandSpec("checkup", {"now": _p("--now"), "json": _p("--json", "bool")}, json=True),
    "now": CommandSpec(
        "now", {"now": _p("--now"), "caller": _p("--caller"), "json": _p("--json", "bool")}, json=True
    ),
    "events": CommandSpec(
        "events",
        {
            "window": _p("", "positional"),
            "since": _p("--since"),
            "until": _p("--until"),
            "json": _p("--json", "bool"),
        },
        json=True,
    ),
    "stats": CommandSpec(
        "stats",
        {
            "group_by": _p("--group-by"),
            "missed_only": _p("--missed-only", "bool"),
            "json": _p("--json", "bool"),
        },
        json=True,
    ),
    "list": CommandSpec(
        "list",
        {
            "date": _p("--date"),
            "year": _p("--year"),
            "from_date": _p("--from"),
            "to_date": _p("--to"),
            "q": _p("--q"),
            "kind": _p("--kind"),
            "owner": _p("--owner"),
            "json": _p("--json", "bool"),
        },
        json=True,
    ),
    "show": CommandSpec("show", {"target": _p("", "positional"), "json": _p("--json", "bool")}, json=True),
    "simulate": CommandSpec("simulate", {"date": _p("--date"), "now": _p("--now")}, json=True),
    "complete": CommandSpec(
        "complete",
        {"window": _p("--window"), "uid": _p("--uid"), "alias": _p("--alias"), "text": _p("--text")},
        write=True,
    ),
    "check": CommandSpec(
        "check",
        {"window": _p("--window"), "item": _p("--item"), "undo": _p("--undo", "bool")},
        write=True,
    ),
    "disable": CommandSpec("disable", {"window": _p("--window")}, write=True),
    "enable": CommandSpec("enable", {"window": _p("--window")}, write=True),
    "remove-window": CommandSpec("remove-window", {"window": _p("--window")}, write=True),
    "pause": CommandSpec(
        "pause",
        {"days": _p("--days"), "until": _p("--until"), "reason": _p("--reason")},
        write=True,
    ),
    "resume": CommandSpec("resume", {}, write=True),
}

# 有明确语义的结构化事件码；网关据此渲染 i18n，绝不从 stdout 文案解析。
# 网关受控工具面常用的 12 个命令对齐 gateway/i18n.py 的目录键，其余保持中性码。
COMMAND_CODES: dict[str, str] = {
    "plan": "PLAN_OK",
    "due": "DUE",
    "ack": "ACKED",
    "status": "STATUS",
    "schedule": "SCHEDULE_OK",
    "history": "HISTORY_OK",
    "create": "CREATED",
    "edit": "EDIT_OK",
    "postpone": "POSTPONED",
    "cancel": "CANCELLED",
    "add-window": "WINDOW_ADDED",
    "complete": "COMPLETE_OK",
    "check": "CHECK_OK",
    "checkup": "CHECKUP_OK",
    "now": "NOW_OK",
    "events": "EVENTS_OK",
    "stats": "STATS_OK",
    "list": "LIST_OK",
    "show": "SHOW_OK",
    "simulate": "SIMULATE_OK",
    "pause": "PAUSE_OK",
    "resume": "RESUME_OK",
    "disable": "DISABLE_OK",
    "enable": "ENABLE_OK",
    "remove-window": "REMOVE_WINDOW_OK",
}

AUDIT_ACTION_CODES: dict[str, str] = {
    "due-fire": "DUE",
    "due-pre-remind": "DUE",
    "due-ladder": "DUE",
    "due-missed": "MISSED",
    "due-policy-close": "DUE_POLICY_CLOSE",
    "due-receipt-close": "DUE_RECEIPT_CLOSE",
    "ack": "ACKED",
    "snooze": "POSTPONED",
    "postpone": "POSTPONED",
    "cancel": "CANCELLED",
    "cancel-undo": "CANCEL_UNDO_OK",
    "create": "CREATED",
    "edit": "EDIT_OK",
    "complete": "COMPLETE_OK",
    "add": "WINDOW_ADDED",
    "plan": "PLAN_OK",
}

# 网关受控工具面字段名 -> 核 CLI 参数名的兼容别名；只在核确实支持目标参数时生效，
# 显式传入的规范参数优先。别名不触碰核的任何判定逻辑。
_GLOBAL_PARAM_ALIASES: dict[str, str] = {
    "window_id": "window",
    "task_id": "uid",
    "note": "text",
}
_COMMAND_PARAM_ALIASES: dict[str, dict[str, str]] = {
    "add-window": {"title": "label", "window_id": "id"},
}
# 网关自身的 planId 不是核的 --uid（核要求 UUIDv4@rtc-kit）；这类网关侧
# 元数据不转发给核，也不参与判定。
_GATEWAY_METADATA_KEYS = frozenset({"plan_id", "idempotency_key", "contract_version", "workspace", "command"})

# 审计事件里不回传的字段：reason 可能是用户标题/窗口名或自然语言说明，
# 缝 B 只回传结构化事件字段，避免任何成品句子漏过缝。
_AUDIT_DROP_KEYS = frozenset({"reason", "message", "body", "stdout", "component", "level"})

# core 的全局 WORKSPACE / STATE / rtc_clock 状态是进程级的；进程内串行调用，
# 跨进程并发仍由 core 自己的文件锁与 rev CAS 保证。
_CORE_LOCK = threading.RLock()
# 缓存值同时保存规范化请求指纹，命中时不一致按冲突处理，绝不静默返回别的请求结果。
_IDEMPOTENCY_CACHE: OrderedDict[tuple[str, str, str], dict[str, Any]] = OrderedDict()


def _camel_to_snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower().replace("-", "_")


def _tzdb_version() -> str:
    return core.tzdata_version() or "system"


def _allowed_roots() -> list[Path]:
    """读取 RTC_HTTP_ROOT（支持 os.pathsep 分隔多个根目录）；未配置时返回空列表（fail-closed）。"""
    raw = os.environ.get("RTC_HTTP_ROOT") or ""
    roots: list[Path] = []
    for part in raw.split(os.pathsep):
        part = part.strip()
        if part:
            roots.append(Path(os.path.realpath(part)))
    return roots


def _is_within(path: Path, root: Path) -> bool:
    """兼容旧 Python 的包含关系判定（不依赖 3.9+ 的 Path.is_relative_to）。"""
    try:
        return os.path.normcase(os.path.commonpath([str(root), str(path)])) == os.path.normcase(str(root))
    except ValueError:  # Windows 不同盘符
        return False


def _configured_token() -> str | None:
    return os.environ.get("RTC_HTTP_TOKEN") or None


def _check_auth(headers: Message) -> None:
    """配置 RTC_HTTP_TOKEN 后强制校验 /rpc 共享密钥；未配置时仅保留环回监听约束。"""
    token = _configured_token()
    if not token:
        return
    supplied = headers.get("Authorization") or headers.get("X-RTC-Token") or ""
    if supplied.startswith("Bearer "):
        supplied = supplied[len("Bearer ") :]
    if not supplied or not hmac.compare_digest(supplied, token):
        raise RpcError("E_UNAUTHORIZED", "缺少或错误的鉴权凭据", HTTPStatus.UNAUTHORIZED)


def _is_loopback_host(host: str) -> bool:
    if host.lower() in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_workspace(value: Any) -> Path:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise RpcError("E_BAD_WORKSPACE", "workspace 必须是非空绝对路径字符串")
    if not os.path.isabs(value) or ".." in Path(value).parts:
        raise RpcError("E_BAD_WORKSPACE", "workspace 必须是绝对路径且不得包含 .. 越界段")
    ws = Path(os.path.normpath(value))
    if ws.parent == ws or not UID_RE.match(ws.name):
        raise RpcError("E_BAD_WORKSPACE", "workspace 末级目录名必须是合法 uid")
    roots = _allowed_roots()
    if not roots:
        raise RpcError("E_BAD_WORKSPACE", "未配置 RTC_HTTP_ROOT，拒绝处理 workspace")
    # 真实路径解析：拦截符号链接（含中间目录）把写入导向允许根之外的越界。
    resolved = Path(os.path.realpath(ws))
    if ws.is_symlink() or not UID_RE.match(resolved.name):
        raise RpcError("E_BAD_WORKSPACE", "workspace 不得是符号链接或解析到非常规 uid 目录")
    if not any(_is_within(resolved, root) and resolved != root for root in roots):
        raise RpcError("E_BAD_WORKSPACE", "workspace 解析后超出 RTC_HTTP_ROOT 允许范围")
    if ws.exists() and not ws.is_dir():
        raise RpcError("E_BAD_WORKSPACE", "workspace 必须是目录")
    ws.mkdir(parents=True, exist_ok=True)
    # 创建后再核一次真实路径，避免竞态下经新建符号链接越界。
    if not any(_is_within(Path(os.path.realpath(ws)), root) for root in roots):
        raise RpcError("E_BAD_WORKSPACE", "workspace 解析后超出 RTC_HTTP_ROOT 允许范围")
    return ws


def _normalize_params(command: str, params: Mapping[str, Any]) -> dict[str, Any]:
    """把网关侧的别名参数规整为核 CLI 参数名；不识别的参数原样留给 _build_argv 拒绝。"""
    spec = COMMANDS[command]
    aliases = {**_GLOBAL_PARAM_ALIASES, **_COMMAND_PARAM_ALIASES.get(command, {})}
    source: dict[str, Any] = {}
    if command == "add-window" and "window" in params and not isinstance(params["window"], dict):
        raise RpcError("E_INVALID_PARAMS", "参数 window 必须是 JSON 对象")
    if command == "add-window" and isinstance(params.get("window"), dict):
        # 网关 rtc_create 的 window 对象：摊平其中与 add-window 参数同名的键。
        for k, v in params["window"].items():
            source[_camel_to_snake(str(k))] = v
        for k, v in params.items():
            if k != "window":
                source[_camel_to_snake(str(k))] = v
    else:
        for k, v in params.items():
            source[_camel_to_snake(str(k))] = v

    canonical = {k for k in source if k in spec.params}
    out: dict[str, Any] = {}
    for key, value in source.items():
        if key in _GATEWAY_METADATA_KEYS:
            continue
        if key in spec.params:
            out.setdefault(key, value)
            continue
        target = aliases.get(key)
        if target is not None and target in spec.params:
            if target not in canonical:
                out.setdefault(target, value)
            continue
        out.setdefault(key, value)
    return out


def _build_argv(spec: CommandSpec, params: Mapping[str, Any]) -> list[str]:
    argv: list[str] = []
    positionals: list[str] = []
    explicit_json: bool | None = None
    for raw_key, value in params.items():
        key = _camel_to_snake(raw_key)
        if key == "json":
            if not isinstance(value, bool):
                raise RpcError("E_INVALID_PARAMS", "参数 json 必须是布尔值")
            explicit_json = value
            continue
        pspec = spec.params.get(key)
        if pspec is None:
            raise RpcError("E_INVALID_PARAMS", f"命令 {spec.cli} 不支持参数 {raw_key!r}")
        if pspec.kind == "bool":
            if not isinstance(value, bool):
                raise RpcError("E_INVALID_PARAMS", f"参数 {raw_key} 必须是布尔值")
            if not pspec.flag:
                # 适配层自身开关（plan 的 dry_run/preview）由 preview 分支处理，
                # 绝不向核 CLI 拼出空 argv 元素。
                continue
            if value:
                argv.append(pspec.flag)
        elif pspec.kind == "positional":
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (str, int)):
                raise RpcError("E_INVALID_PARAMS", f"参数 {raw_key} 必须是字符串")
            positionals.append(str(value))
        elif pspec.kind == "repeat":
            items = value if isinstance(value, list) else [value]
            for item in items:
                if item is None or isinstance(item, bool) or not isinstance(item, (str, int)):
                    raise RpcError("E_INVALID_PARAMS", f"参数 {raw_key} 必须是字符串或字符串数组")
                argv.extend([pspec.flag, str(item)])
        else:
            if value is None or isinstance(value, bool) or not isinstance(value, (str, int)):
                raise RpcError("E_INVALID_PARAMS", f"参数 {raw_key} 必须是标量字符串或数字")
            argv.extend([pspec.flag, str(value)])
    if spec.json:
        want_json = explicit_json if explicit_json is not None else spec.default_json
        if want_json and "--json" not in argv:
            argv.append("--json")
    return [*argv, *positionals]


def _core_call(ws: Path, argv: list[str]) -> tuple[int, str, str]:
    """在锁内绑定 workspace、捕获 stdout/stderr 并调用 core.main。"""
    with _CORE_LOCK:
        previous = core.WORKSPACE
        out, err = io.StringIO(), io.StringIO()
        try:
            core.set_workspace(ws)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    rc = core.main(["--workspace", str(ws), *argv])
                except SystemExit as exc:  # argparse 参数错误，不是 core 的 rev 冲突（退出 2）
                    detail = err.getvalue().strip() or f"RTC 核参数错误（exit={exc.code}）"
                    raise RpcError("E_INVALID_PARAMS", detail) from None
        finally:
            core.set_workspace(previous)
        return int(rc), out.getvalue(), err.getvalue()


def _error_status(rc: int, stderr: str) -> tuple[str, int, str]:
    message = stderr.strip() or f"RTC 核退出码 {rc}"
    if rc == 2:
        return "E_CONFLICT", HTTPStatus.CONFLICT, message
    if rc == 3:
        if _PARTIAL_APPLY_RE.search(stderr):
            return "E_PARTIAL_APPLY", HTTPStatus.CONFLICT, message
        return "E_VALIDATION", HTTPStatus.UNPROCESSABLE_ENTITY, message
    if rc == 4:
        return "E_NO_MATCH", HTTPStatus.NOT_FOUND, message
    return "E_INTERNAL", HTTPStatus.INTERNAL_SERVER_ERROR, message


def _audit_snapshot(ws: Path) -> list[dict[str, Any]]:
    # 显式传路径，避免依赖 core.WORKSPACE 这个进程级全局。
    try:
        return rtc_audit.read_events(path=ws / "state" / "audit.jsonl")
    except (OSError, ValueError, TypeError):
        return []


def _structured_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        clean = {k: v for k, v in ev.items() if k not in _AUDIT_DROP_KEYS}
        attrs = clean.get("attributes")
        if isinstance(attrs, dict):
            clean["attributes"] = {k: v for k, v in attrs.items() if k not in _AUDIT_DROP_KEYS}
        out.append(clean)
    return out


def _rev_seq(ws: Path) -> tuple[int, int]:
    """从请求自己的 workspace 读 rev（账本 CAS 版本）与 seq（ICS SEQUENCE）。"""
    rev = 0
    seq = 0
    try:
        state = rtc_db.read_alarm_state(ws, "current")
        if isinstance(state, dict):
            rev = int(state.get("rev") or 0)
    except (OSError, ValueError, TypeError, core.Validation):
        pass
    try:
        routine_path = ws / "rules" / "routines.json"
        if routine_path.is_file():
            routine = json.loads(routine_path.read_text(encoding="utf-8"))
            if isinstance(routine, dict):
                seq = max((int(w.get("seq") or 0) for w in routine.get("alarmWindows", [])), default=0)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass
    return rev, seq


def _parse_json_stdout(stdout: str) -> Any:
    text = stdout.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _response(
    ws: Path,
    code: str,
    params: dict[str, Any],
    rev: int | None = None,
    seq: int | None = None,
) -> dict[str, Any]:
    if rev is None or seq is None:
        r, s = _rev_seq(ws)
        rev = r if rev is None else rev
        seq = s if seq is None else seq
    return {
        "contractVersion": CONTRACT_VERSION,
        "tzdbVersion": _tzdb_version(),
        "code": code,
        "params": params,
        "rev": rev,
        "seq": seq,
    }


def _ensure_workspace(ws: Path) -> None:
    """新工作区首次经缝 B 访问时建最小合法骨架，不覆盖用户已有文件。

    RTC 核的 status/plan 等命令要求 rules/routines.json 存在；网关不应了解
    RTC 内部文件布局，因此由缝 B 适配层负责初始化空时刻表（无告警窗口）。
    """
    routine = ws / "rules" / "routines.json"
    if routine.exists():
        return
    routine.parent.mkdir(parents=True, exist_ok=True)
    skeleton = {
        "version": 1,
        "timezone": "Asia/Shanghai",
        "tzOffset": "+08:00",
        "timezoneSource": "default",
        "dateTypes": {"workday": [1, 2, 3, 4, 5], "weekend": [0, 6], "holidayOverrides": []},
        "alarmWindows": [],
        "rollcalls": [],
        "phases": [
            {"name": "active", "start": "08:00", "end": "23:00", "proactiveAllowed": True},
            {"name": "quiet", "start": "23:00", "end": "08:00", "proactiveAllowed": False},
        ],
    }
    payload = (json.dumps(skeleton, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    core.atomic_write_bytes(routine, payload)


def _exec_one(
    ws: Path, command: str, params: Mapping[str, Any], idempotency_key: str | None
) -> dict[str, Any]:
    """执行单个核心命令并返回结构化响应。"""
    _ensure_workspace(ws)
    params = _normalize_params(command, params)
    # 只有截止日（YYYY-MM-DD）而无具体时刻时，由 RTC 侧按当天 09:00–09:04
    # 本地时刻补全结构化区间；网关不自行算时间，时间语义仍归核。
    if (
        command == "create"
        and "deadline" in params
        and not any(k in params for k in ("when", "start", "end"))
    ):
        deadline = str(params["deadline"])
        offset = getattr(core, "DEFAULT_OFFSET", "+08:00")
        params["start"] = f"{deadline}T09:00:00{offset}"
        params["end"] = f"{deadline}T09:04:00{offset}"
    # plan 的预览模式走只读 simulate，避免为了「预览」去写账本。
    preview = command == "plan" and (params.get("dry_run") is True or params.get("preview") is True)
    if preview:
        sim_params: dict[str, Any] = {k: params[k] for k in ("for_date", "now") if k in params}
        if "for_date" in sim_params:
            sim_params["date"] = sim_params.pop("for_date")
        rc, stdout, stderr = _core_call(ws, ["simulate", *_build_argv(COMMANDS["simulate"], sim_params)])
        if rc != 0:
            err_code, status, message = _error_status(rc, stderr)
            raise RpcError(err_code, message, status)
        rev, seq = _rev_seq(ws)
        return _response(
            ws,
            "PLAN_PREVIEW",
            {"preview": True, "data": _parse_json_stdout(stdout)},
            rev,
            seq,
        )

    # 写路径禁止伪造时刻（--now）；只有只读 / dry-run 预演允许。
    has_now = "now" in {_camel_to_snake(k) for k in params}
    if has_now and ((command == "due" and not params.get("dry_run")) or (command == "plan" and not preview)):
        raise RpcError("E_INVALID_PARAMS", "写命令禁止 now 参数")

    spec = COMMANDS[command]
    argv = [spec.cli, *_build_argv(spec, params)]
    # ack 的幂等键在核的「外部回调」形态（--window + --date）下透传给
    # --event-id，获得跨进程/重启的持久化去重；核要求 --event-id 必须配
    # --source external，其余形态只走进程内幂等缓存，不伪造日期/来源。
    if command == "ack" and idempotency_key and "event_id" not in params:
        is_external = params.get("source") == "external" or {"window", "date"} <= set(params)
        if is_external:
            if "source" not in params:
                argv.extend(["--source", "external"])
            argv.extend(["--event-id", idempotency_key])

    before = _audit_snapshot(ws)
    rc, stdout, stderr = _core_call(ws, argv)
    if rc != 0:
        err_code, status, message = _error_status(rc, stderr)
        raise RpcError(err_code, message, status)

    events = _structured_events(_audit_snapshot(ws)[len(before) :])
    rev, seq = _rev_seq(ws)
    out_params: dict[str, Any] = {"events": events}
    for ev in events:
        new = ev.get("new")
        if isinstance(new, dict):
            event_raw = new.get("event")
            event = event_raw if isinstance(event_raw, dict) else new
            title = event.get("title") or event.get("label")
            if isinstance(title, str) and title:
                out_params["title"] = title
                break

    if spec.json:
        data = _parse_json_stdout(stdout)
        if data is not None:
            out_params["data"] = data

    code = COMMAND_CODES.get(command, "OK")
    if command == "ack":
        codes = [AUDIT_ACTION_CODES.get(str(ev.get("action")), "") for ev in events]
        if "POSTPONED" in codes:
            code = "POSTPONED"
    elif command == "due":
        # stdout 是投递正文（可能非空），绝不回传；只报结构化事件与静默状态。
        actions = [str(ev.get("action")) for ev in events]
        out_params["dryRun"] = bool(params.get("dry_run"))
        out_params["silent"] = not stdout.strip()
        if params.get("dry_run"):
            banner_lines = [ln for ln in stdout.splitlines() if not ln.startswith("[dry-run]")]
            out_params["hasFire"] = bool(banner_lines)
            code = "PREVIEW"
        elif "due-fire" in actions or "due-pre-remind" in actions or "due-ladder" in actions:
            fire_actions = ("due-fire", "due-pre-remind", "due-ladder")
            first_fire = next((a for a in actions if a in fire_actions), "due-fire")
            code = AUDIT_ACTION_CODES.get(first_fire, "DUE")
            out_params["fired"] = [ev.get("target") for ev in events if ev.get("action") in fire_actions]
        elif "due-missed" in actions:
            code = "MISSED"
        else:
            code = "DUE_SILENT"

    if events:
        out_params.setdefault("targets", [ev.get("target") for ev in events if ev.get("target") is not None])

    return _response(ws, code, out_params, rev, seq)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def _request_fingerprint(ws: Path, command: str, params: Mapping[str, Any]) -> str:
    """规范化请求指纹：command + 解析后的 workspace + 规范化参数（含别名摊平）的哈希。"""
    canonical = {
        "contractVersion": CONTRACT_VERSION,
        "command": command,
        "workspace": os.path.realpath(str(ws)),
        "params": params,
    }
    return hashlib.sha256(_canonical_json(canonical).encode("utf-8")).hexdigest()


def _check_idempotency_fingerprint(expected: str, actual: str) -> None:
    if not hmac.compare_digest(expected, actual):
        raise RpcError("E_IDEMPOTENCY_CONFLICT", "幂等键已用于不同的请求参数", HTTPStatus.CONFLICT)


def _cache_put(cache_key: tuple[str, str, str], fingerprint: str, body: dict[str, Any]) -> None:
    _IDEMPOTENCY_CACHE[cache_key] = {"fingerprint": fingerprint, "body": copy.deepcopy(body)}
    _IDEMPOTENCY_CACHE.move_to_end(cache_key)
    while len(_IDEMPOTENCY_CACHE) > MAX_IDEMPOTENCY_CACHE:
        _IDEMPOTENCY_CACHE.popitem(last=False)


def _idem_connect(ws: Path) -> sqlite3.Connection | None:
    """打开 workspace 私有的幂等持久化库；失败时降级为进程内缓存。"""
    try:
        (ws / "state").mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(ws / "state" / IDEMPOTENCY_DB_NAME), timeout=15.0, isolation_level=None)
        con.execute("PRAGMA busy_timeout=15000")
        con.execute(
            "CREATE TABLE IF NOT EXISTS http_idempotency ("
            "key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, body TEXT NOT NULL, created_at REAL NOT NULL)"
        )
        return con
    except (OSError, sqlite3.Error) as exc:
        sys.stderr.write(f"rtc-http: 幂等持久化不可用，降级为进程内缓存：{exc}\n")
        return None


def _exec_with_idempotency(
    ws: Path,
    command: str,
    params: Mapping[str, Any],
    key: str | None,
    cache_key: tuple[str, str, str],
    fingerprint: str,
) -> dict[str, Any]:
    """写命令幂等执行：进程内缓存 + 跨进程 SQLite 持久化，均校验请求指纹。"""
    cached = _IDEMPOTENCY_CACHE.get(cache_key)
    if cached is not None:
        _check_idempotency_fingerprint(str(cached["fingerprint"]), fingerprint)
        return copy.deepcopy(cached["body"])

    con = _idem_connect(ws)
    try:
        if con is not None:
            try:
                # BEGIN IMMEDIATE 把「查缓存 + 执行核命令 + 落响应」串成跨进程原子段，
                # 避免两个进程用同一幂等键并发重复执行写命令。
                con.execute("BEGIN IMMEDIATE")
                row = con.execute(
                    "SELECT fingerprint, body FROM http_idempotency WHERE key=?", (key,)
                ).fetchone()
                if row is not None:
                    _check_idempotency_fingerprint(str(row[0]), fingerprint)
                    stored = json.loads(str(row[1]))
                    if isinstance(stored, dict):
                        _cache_put(cache_key, fingerprint, stored)
                        return stored
                    raise ValueError("幂等持久化响应格式非法")
            except (sqlite3.Error, json.JSONDecodeError, TypeError, ValueError) as exc:
                sys.stderr.write(f"rtc-http: 幂等持久化读取失败，降级为进程内缓存：{exc}\n")
                con.close()
                con = None
        if con is None:
            body = _exec_one(ws, command, params, key)
            _cache_put(cache_key, fingerprint, body)
            return body
        body = _exec_one(ws, command, params, key)
        try:
            con.execute(
                "INSERT INTO http_idempotency(key, fingerprint, body, created_at) VALUES(?,?,?,?)",
                (key, fingerprint, json.dumps(body, ensure_ascii=False, default=str), time.time()),
            )
            con.execute(
                "DELETE FROM http_idempotency WHERE rowid NOT IN "
                "(SELECT rowid FROM http_idempotency ORDER BY created_at DESC, rowid DESC LIMIT ?)",
                (MAX_IDEMPOTENCY_CACHE,),
            )
            con.execute("COMMIT")
        except sqlite3.Error as exc:
            with contextlib.suppress(sqlite3.Error):
                con.execute("ROLLBACK")
            sys.stderr.write(f"rtc-http: 幂等持久化写入失败，仅保留进程内缓存：{exc}\n")
    finally:
        if con is not None:
            con.close()
    _cache_put(cache_key, fingerprint, body)
    return body


def handle_rpc(payload: Any) -> tuple[int, dict[str, Any]]:
    """处理已解析的 /rpc JSON 请求，返回 (HTTP 状态, 响应体)。"""
    try:
        if not isinstance(payload, dict):
            raise RpcError("E_BAD_REQUEST", "请求体必须是 JSON 对象")
        version = payload.get("contractVersion")
        if version != CONTRACT_VERSION:
            raise RpcError("E_CONTRACT_VERSION", f"不支持的 contractVersion：{version!r}")
        command = payload.get("command")
        if not isinstance(command, str) or command not in COMMANDS:
            raise RpcError("E_UNKNOWN_COMMAND", f"不支持的 command：{command!r}")
        ws = _validate_workspace(payload.get("workspace"))
        params = payload.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise RpcError("E_BAD_REQUEST", "params 必须是 JSON 对象")
        key = payload.get("idempotencyKey")
        if key is not None and not isinstance(key, str):
            raise RpcError("E_BAD_REQUEST", "idempotencyKey 必须是字符串或 null")

        normalized = _normalize_params(command, params)
        cache_key = (str(ws), command, key) if key else None
        fingerprint = _request_fingerprint(ws, command, normalized) if cache_key is not None else ""
        with _CORE_LOCK:
            previous = core.WORKSPACE
            try:
                core.set_workspace(ws)
                if cache_key is not None and COMMANDS[command].write:
                    # 写命令按 (workspace, command, idempotencyKey) 缓存响应，并校验规范化
                    # 请求指纹；同键不同参数返回 409 E_IDEMPOTENCY_CONFLICT，绝不静默错返。
                    # 响应同时持久化到 workspace 私有 SQLite 库，跨进程/重启仍可去重；
                    # ack 另把幂等键透传到核内 --event-id。
                    return HTTPStatus.OK, _exec_with_idempotency(
                        ws, command, normalized, key, cache_key, fingerprint
                    )
                return HTTPStatus.OK, _exec_one(ws, command, normalized, key)
            finally:
                core.set_workspace(previous)
    except RpcError as exc:
        return exc.status, {
            "contractVersion": CONTRACT_VERSION,
            "isError": True,
            "code": exc.code,
            "message": exc.message,
        }
    except Exception:  # noqa: BLE001 - HTTP 边界必须把异常翻译成契约错误体
        # 详细异常只留服务端 stderr，响应不回传异常类型或本机路径。
        traceback.print_exc(file=sys.stderr)
        return HTTPStatus.INTERNAL_SERVER_ERROR, {
            "contractVersion": CONTRACT_VERSION,
            "isError": True,
            "code": "E_INTERNAL",
            "message": "内部错误（详情见服务端 stderr）",
        }


class RpcHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # 只留方法/路径/状态，不记录请求正文，避免日志里出现用户文案。
        sys.stderr.write("rtc-http: " + (format % args) + "\n")

    def _send_json(self, status: int, body: Mapping[str, Any], *, close: bool = False) -> None:
        raw = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if close:
            # 拒绝请求时不再复用连接：避免残留请求体污染下一个请求。
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _error(self, status: int, code: str, message: str, *, close: bool = False) -> None:
        self._send_json(
            status,
            {"contractVersion": CONTRACT_VERSION, "isError": True, "code": code, "message": message},
            close=close,
        )

    def _drain_request_body(self, declared_length: int) -> bool:
        """按 Content-Length 丢弃剩余请求体，返回是否完整排空。

        超限拒收路径必须先排空 socket 再回错误响应：否则服务端提前关闭连接，
        客户端仍在写请求体会遇到 BrokenPipeError（HTTP/1.1 keep-alive 下尤甚）。
        为防恶意超大声明，排空量封顶 _DRAIN_LIMIT_BYTES，超过则交由
        ``Connection: close`` 直接断开。
        """
        remaining = min(declared_length, _DRAIN_LIMIT_BYTES)
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                break
            remaining -= len(chunk)
        return remaining == 0

    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0] != "/health":
            self._error(HTTPStatus.NOT_FOUND, "E_NOT_FOUND", f"未知路径：{self.path}")
            return
        self._send_json(
            HTTPStatus.OK,
            {
                "contractVersion": CONTRACT_VERSION,
                "tzdbVersion": _tzdb_version(),
                "code": "OK",
                "params": {"status": "ok"},
                "rev": 0,
                "seq": 0,
            },
        )

    def do_POST(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0] != "/rpc":
            self._error(HTTPStatus.NOT_FOUND, "E_NOT_FOUND", f"未知路径：{self.path}")
            return
        try:
            _check_auth(self.headers)
        except RpcError as exc:
            self._error(exc.status, exc.code, exc.message)
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "E_BAD_REQUEST", "非法 Content-Length")
            return
        if length <= 0 or length > MAX_BODY_BYTES:
            if length > 0:
                # 先排空（丢弃）剩余请求体，让客户端把 body 写完后再收到 400，
                # 否则未读即关连接会让客户端写入途中抛 BrokenPipeError。
                self._drain_request_body(length)
            self._error(HTTPStatus.BAD_REQUEST, "E_BAD_REQUEST", "请求体为空或超过大小限制", close=True)
            return
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._error(HTTPStatus.BAD_REQUEST, "E_BAD_REQUEST", f"非法 JSON 请求体：{exc}")
            return
        status, body = handle_rpc(payload)
        self._send_json(status, body)


def create_server(host: str | None = None, port: int | None = None) -> ThreadingHTTPServer:
    host = host if host is not None else os.environ.get("RTC_HTTP_HOST") or DEFAULT_HOST
    if not _is_loopback_host(host) and not _configured_token():
        raise ValueError("非环回地址监听必须配置 RTC_HTTP_TOKEN 共享密钥")
    raw_port = os.environ.get("RTC_HTTP_PORT") if port is None else None
    if raw_port is not None:
        port = int(raw_port)
    port = port if port is not None else DEFAULT_PORT
    return ThreadingHTTPServer((host, port), RpcHandler)


def main() -> int:
    with create_server() as server:
        raw_host, port = server.server_address[:2]
        host = raw_host.decode("utf-8") if isinstance(raw_host, bytes) else str(raw_host)
        print(f"rtc-http listening on http://{host}:{port} (contract {CONTRACT_VERSION})", file=sys.stderr)
        with contextlib.suppress(KeyboardInterrupt):
            server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
