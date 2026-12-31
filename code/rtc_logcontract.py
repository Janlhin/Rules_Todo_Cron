"""统一只追加日志契约（issue #203）。

三条只追加流共用同一封信封（envelope）：

| 流 | 文件 | 组件名 |
|---|---|---|
| 审计流 | ``state/audit.jsonl`` | ``audit`` |
| 时基回读流 | ``state/time-read.jsonl`` | ``time-read`` |
| 投递回执流 | ``state/delivery.log`` | ``delivery`` |

信封字段（v1）与 OpenTelemetry 日志数据模型同构，但**不引入** OTel SDK 或任何
第三方依赖：

- ``schemaVersion``：契约版本，新写入一律 ``1``；
- ``id``：本流内稳定记录身份，供重复 id / 顺序校验；
- ``timestamp``：RFC 3339 偏移 + RFC 9557 IANA 时区注解（``2026-12-21T08:00:00+08:00[Asia/Shanghai]``）；
  单向渲染复用 ``rtc_jscalendar.format_rfc9557``；读取端按 RFC 3339 兼容解析；
- ``severityText`` / ``severityNumber``：OTel 标准严重级别映射（1–24）；
- ``body``：人读事件名 / 摘要；
- ``component``：来源组件（上表三选一）；
- ``attributes``：流内域字段（旧顶层字段的映射落点，见 ``docs/logging-contract.md``）。

向后兼容：既有追加行**不重写、不删除**；读取端容忍旧格式、坏行、半行，不崩。
结构校验入口见 :func:`verify_stream` 与 ``rtc.py logs verify``。
"""

from __future__ import annotations

import gzip
import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import rtc_jscalendar as jsc

SCHEMA_VERSION = 1

COMPONENT_AUDIT = "audit"
COMPONENT_TIME_READ = "time-read"
COMPONENT_DELIVERY = "delivery"
COMPONENTS = frozenset({COMPONENT_AUDIT, COMPONENT_TIME_READ, COMPONENT_DELIVERY})

# OTel SeverityText → SeverityNumber（标准映射，1–24；本契约只用到其中四档）。
SEVERITY_NUMBERS: dict[str, int] = {
    "TRACE": 1,
    "DEBUG": 5,
    "INFO": 9,
    "WARN": 13,
    "ERROR": 17,
    "FATAL": 21,
}

# 域字段按流归到 attributes；旧顶层键名与之一一对应（读取端双向投影）。
_STREAM_DOMAIN_KEYS: dict[str, tuple[str, ...]] = {
    COMPONENT_AUDIT: ("action", "target", "actor", "source", "old", "new", "reason"),
    COMPONENT_TIME_READ: ("source", "value", "stale_ms", "caller"),
    COMPONENT_DELIVERY: ("window", "target", "result", "error"),
}

_REQUIRED_ENVELOPE_KEYS = (
    "schemaVersion",
    "id",
    "timestamp",
    "severityText",
    "severityNumber",
    "body",
    "component",
    "attributes",
)

# RFC 3339 偏移（Z 或 ±HH:MM）+ 可选 RFC 9557 [IANA] 注解。
_TIMESTAMP_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?)(Z|[+-]\d{2}:\d{2})"
    r"(?:\[[^\[\]/\s]+(?:/[^\[\]\s]+)?\])?$"
)
_ANNOTATION_RE = re.compile(r"\[[^\]]+\]$")


def render_timestamp(moment: datetime) -> str:
    """把带时区的时刻单向渲染成 RFC 3339/9557 字符串。

    优先复用 ``rtc_jscalendar.format_rfc9557`` 的单向渲染（含 DST 空档 / 重复段
    显式拒绝）；拿不到 IANA 时区名（固定偏移时区）时退化为 RFC 3339 偏移形式，
    读取端照常解析。传入朴素时刻直接报错，不静默补本地时区。
    """
    if moment.tzinfo is None:
        raise ValueError("日志时间戳必须带时区偏移（RFC 3339/9557），不接受朴素时刻")
    zone_name = getattr(moment.tzinfo, "key", None)
    wall = moment.replace(tzinfo=None)
    if zone_name:
        event: dict[str, Any] = {
            "@type": "Event",
            "uid": "log-contract",
            "start": wall.isoformat(),
            "timeZone": zone_name,
        }
        return jsc.format_rfc9557(event)
    offset = moment.utcoffset()
    if offset is not None and offset.total_seconds() == 0:
        event = {"@type": "Event", "uid": "log-contract", "start": f"{wall.isoformat()}Z", "timeZone": "UTC"}
        return jsc.format_rfc9557(event)
    # 固定偏移（旧 tzOffset 回退链）：无 IANA 注解，保留偏移。
    return moment.isoformat()


def parse_timestamp(text: Any) -> datetime:
    """解析 RFC 3339/9557 时间戳：剥掉尾部 ``[IANA]`` 注解后交标准库解析。"""
    if not isinstance(text, str):
        raise ValueError("时间戳必须是字符串")
    base = _ANNOTATION_RE.sub("", text)
    return datetime.fromisoformat(base)


def is_valid_timestamp(text: Any) -> bool:
    """时间戳形状合法且可解析：带偏移、可选 9557 注解。"""
    if not isinstance(text, str) or not _TIMESTAMP_RE.match(text):
        return False
    try:
        parse_timestamp(text)
    except ValueError:
        return False
    return True


def _severity_for(component: str, attributes: Mapping[str, Any]) -> str:
    """按流与域字段定默认严重级别；调用方可在 build_record 显式覆盖。"""
    if component == COMPONENT_TIME_READ:
        return "WARN" if attributes.get("source") == "context_inferred" else "INFO"
    if component == COMPONENT_DELIVERY:
        return "ERROR" if attributes.get("result") != "ok" else "INFO"
    return "INFO"


def build_record(
    *,
    component: str,
    body: str,
    attributes: Mapping[str, Any],
    at: datetime,
    severity_text: str | None = None,
) -> dict[str, Any]:
    """组装一条 v1 信封记录（不落盘；写入路径负责原子追加）。"""
    if component not in COMPONENTS:
        raise ValueError(f"未知日志组件 {component!r}（可选：{'/'.join(sorted(COMPONENTS))}）")
    severity = severity_text or _severity_for(component, attributes)
    if severity not in SEVERITY_NUMBERS:
        raise ValueError(f"未知严重级别 {severity!r}")
    stamp = render_timestamp(at)
    record_id = f"{_short_id(at)}-{uuid.uuid4().hex[:8]}"
    return {
        "schemaVersion": SCHEMA_VERSION,
        "id": record_id,
        "timestamp": stamp,
        "severityText": severity,
        "severityNumber": SEVERITY_NUMBERS[severity],
        "body": body,
        "component": component,
        "attributes": dict(attributes),
    }


def _short_id(moment: datetime) -> str:
    return moment.strftime("%Y%m%dT%H%M%S")


def project_legacy(component: str, attributes: Mapping[str, Any]) -> dict[str, Any]:
    """把 attributes 里的域字段投影回旧顶层键，供既有读取路径直接取用。"""
    projection: dict[str, Any] = {}
    for key in _STREAM_DOMAIN_KEYS[component]:
        if key in attributes:
            projection[key] = attributes[key]
    return projection


def _detect_component(raw: Mapping[str, Any]) -> str:
    """按旧形状的域字段猜归属流；猜不出归 audit（最宽口径，校验器再细判）。"""
    keys = set(raw)
    if {"source", "value", "stale_ms", "caller"} <= keys:
        return COMPONENT_TIME_READ
    if {"window", "target", "result", "error"} <= keys:
        return COMPONENT_DELIVERY
    return COMPONENT_AUDIT


def normalize(raw: Any, component: str | None = None) -> dict[str, Any] | None:
    """把一行原始 JSON 规整成 canonical 视图；坏行 / 非对象返回 ``None``。

    v1 行：信封原样保留，域字段同时投影到旧顶层键。
    旧格式行：补出信封字段（``schemaVersion=1`` 仅表示读取视角的归一化结果，
    磁盘上的旧行字节不变），旧顶层键原样保留。
    """
    if not isinstance(raw, dict):
        return None
    if raw.get("schemaVersion") == SCHEMA_VERSION:
        record = dict(raw)
        attrs = record.get("attributes")
        if not isinstance(attrs, dict):
            attrs = {}
            record["attributes"] = attrs
        comp = record.get("component")
        if comp not in COMPONENTS:
            comp = component or _detect_component(raw)
            record["component"] = comp
        record.update(project_legacy(comp, attrs))
        if comp == COMPONENT_AUDIT:
            record["action"] = record["body"]
        _attach_timestamp_alias(comp, record)
        return record

    comp = component or _detect_component(raw)
    attributes = {k: raw.get(k) for k in _STREAM_DOMAIN_KEYS[comp] if k in raw}
    legacy_ts = raw.get("ts") if comp == COMPONENT_AUDIT else raw.get("at")
    body = (
        str(raw.get("action"))
        if comp == COMPONENT_AUDIT
        else (str(raw.get("result")) if comp == COMPONENT_DELIVERY else "time-read")
    )
    severity = _severity_for(comp, attributes)
    legacy_record: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "id": raw.get("id") or f"legacy-{uuid.uuid4().hex[:12]}",
        "timestamp": legacy_ts,
        "severityText": severity,
        "severityNumber": SEVERITY_NUMBERS[severity],
        "body": body,
        "component": comp,
        "attributes": attributes,
    }
    # 旧顶层键原样保留，既有读取路径（ts / at / action / result …）不受影响。
    for key, value in raw.items():
        if key not in legacy_record:
            legacy_record[key] = value
    legacy_record.update(project_legacy(comp, attributes))
    _attach_timestamp_alias(comp, legacy_record)
    return legacy_record


def split_lines(text: str) -> list[str]:
    """把 JSONL 文本切成行：只认 ``\\n`` 分行，并去掉行尾 ``\\r``。

    不能用 ``str.splitlines()``——它会把 JSON 字符串里合法的 U+2028 / U+2029 /
    U+0085 也当换行，一条记录被切成两段：读取端 ``json.loads`` 失败后静默丢行，
    ``verify_stream`` 还会报出两条虚假半行（issue #381）。
    """
    if not isinstance(text, str):
        raise TypeError(f"split_lines 需要 str，收到 {type(text).__name__}")
    return [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]


def _attach_timestamp_alias(component: str, record: dict[str, Any]) -> None:
    """旧时间键别名：audit 用 ``ts``，time-read / delivery 用 ``at``。"""
    alias = "ts" if component == COMPONENT_AUDIT else "at"
    record.setdefault(alias, record.get("timestamp"))


@dataclass
class Defect:
    """一条校验缺陷：行号 + 稳定错误码 + 人话说明。"""

    lineno: int
    code: str
    message: str


@dataclass
class VerifyReport:
    """一条流的校验结果：记录数 / 旧格式行数 / 缺陷清单。"""

    stream: str
    path: Path
    exists: bool = True
    records: int = 0
    legacy: int = 0
    defects: list[Defect] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.defects


def verify_stream(path: Path, stream: str) -> VerifyReport:
    """校验一条流的磁盘内容：BOM、UTF-8、半行、信封、时间戳、重复 id、顺序。

    审计流额外串读 ``state/archive/audit-*.jsonl.gz`` 轮转分片（#367 / 05-notify 🟡9），
    坏 gzip 记为 ``archive-gzip`` 缺陷而不抛栈；缺失文件视为空流（``exists=False``）。
    旧格式行只计数、不判缺陷；其时间戳若带了非法形状会记 ``timestamp`` 缺陷。
    """
    report = VerifyReport(stream=stream, path=path, exists=path.exists())
    if not path.exists():
        return report

    raw_bytes = path.read_bytes()
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        report.defects.append(Defect(1, "bom", "日志文件带 UTF-8 BOM（契约要求无 BOM）"))
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        report.defects.append(Defect(1, "decode", f"不是合法 UTF-8：{exc}"))
        return report

    seen_ids: set[str] = set()
    previous: datetime | None = None

    def check_text(content: str, label: str) -> None:
        nonlocal previous
        prefix = f"[{label}] " if label else ""
        if content.startswith("\ufeff"):
            report.defects.append(Defect(1, "bom", f"{prefix}日志文件带 UTF-8 BOM（契约要求无 BOM）"))
        for lineno, raw in enumerate(split_lines(content), start=1):
            if not raw.strip():
                continue
            try:
                row: Any = json.loads(raw)
            except json.JSONDecodeError as exc:
                report.defects.append(Defect(lineno, "half-line", f"{prefix}半行/非法 JSON：{exc.msg}"))
                continue
            if not isinstance(row, dict):
                report.defects.append(Defect(lineno, "not-object", f"{prefix}不是 JSON 对象"))
                continue

            if row.get("schemaVersion") == SCHEMA_VERSION:
                report.records += 1
                missing = [key for key in _REQUIRED_ENVELOPE_KEYS if key not in row]
                if missing:
                    report.defects.append(
                        Defect(lineno, "envelope", f"{prefix}缺信封字段：{', '.join(missing)}")
                    )
                ts = row.get("timestamp")
                if not is_valid_timestamp(ts):
                    report.defects.append(Defect(lineno, "timestamp", f"{prefix}时间戳非法：{ts!r}"))
                else:
                    parsed = parse_timestamp(ts)
                    if previous is not None and parsed < previous:
                        report.defects.append(
                            Defect(lineno, "out-of-order", f"{prefix}时间戳早于上一条（倒挂）")
                        )
                    previous = parsed
                record_id = row.get("id")
                if isinstance(record_id, str) and record_id:
                    if record_id in seen_ids:
                        report.defects.append(
                            Defect(lineno, "duplicate-id", f"{prefix}记录 id 重复：{record_id}")
                        )
                    seen_ids.add(record_id)
                severity = row.get("severityText")
                if severity not in SEVERITY_NUMBERS:
                    report.defects.append(
                        Defect(lineno, "severity", f"{prefix}severityText 非法：{severity!r}")
                    )
                elif row.get("severityNumber") != SEVERITY_NUMBERS[severity]:
                    report.defects.append(
                        Defect(lineno, "severity", f"{prefix}severityNumber 与 severityText 不匹配")
                    )
                if row.get("component") not in COMPONENTS:
                    report.defects.append(
                        Defect(lineno, "component", f"{prefix}component 非法：{row.get('component')!r}")
                    )
            else:
                report.legacy += 1
                legacy_ts = row.get("ts") if stream == COMPONENT_AUDIT else row.get("at")
                if legacy_ts is not None and not is_valid_timestamp(legacy_ts):
                    report.defects.append(
                        Defect(lineno, "timestamp", f"{prefix}旧格式时间戳非法：{legacy_ts!r}")
                    )

    shards: list[Path] = []
    if stream == COMPONENT_AUDIT and path.name == "audit.jsonl":
        archive_dir = path.parent / "archive"
        if archive_dir.is_dir():
            shards = sorted(p for p in archive_dir.glob("audit-*.jsonl.gz") if p.is_file())
    for shard in shards:
        try:
            with gzip.open(shard, "rt", encoding="utf-8") as fh:
                shard_text = fh.read()
        except (OSError, EOFError, UnicodeDecodeError) as exc:
            report.defects.append(
                Defect(1, "archive-gzip", f"[{shard.name}] 归档分片损坏：{type(exc).__name__}: {exc}")
            )
            continue
        check_text(shard_text, shard.name)
    check_text(text, "")
    return report
