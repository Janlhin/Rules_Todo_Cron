#!/usr/bin/env python3
"""Rules_Todo_Cron 安装接地器（install grounding）。

把 Rules_Todo_Cron 接到一个 Harness（如 Nous Hermes Agent）上，让模型从安装起就拿到
"真实路径 + 命令接口"，而不是去猜该改哪个文件、或手改 JSON。

用户视角只有一条命令：装完之后，两分钟内会在他的渠道里收到一条测试提醒。

职责（按 run() 里的五个步骤）：
  1. 把主入口与三个入口脚本拷进 Harness 的 scripts 目录（存在且不同则跳过，--force 才覆盖并留 .bak）；
  2. 把仓库里所有技能的 {{...}} 占位符填死，写进 Harness 的 skills 目录（同样受 --force 保护）；
  3. 搭工作区骨架：routines.json / AGENTS.md / tasks.md / errors.md
     —— **已存在的文件一律不覆盖**（除非 --force），因为那是用户的真实数据；
  4. （可选 --with-host）把工作区登记成本宿主的一个项目，避免会话在别处找文件；
  5. （可选 --smoke）注入一条两分钟后的一次性提醒，轮询确认它真的触发了。

用法：
  python install.py --workspace C:/path/to/rtc-workspace [--smoke] [--smoke-wait SEC] [--with-host]
                   [--harness-scripts-dir DIR] [--harness-skills-dir DIR] [--skills-category NAME]
                   [--code-src DIR] [--timezone Asia/Shanghai | --tz-offset "+08:00"]
                   [--yes] [--dry-run] [--force] [--setup-cron] [--no-ics] [--no-git]
                   [--with-evening-report] [--with-followup] [--boot-hook]

说明：
  - 本脚本只用标准库，跨平台。
  - 默认就开三层：本地多盘 zip 冷备（默认每 7 天）、本地 Git 主账本（有第二块盘时）、
    calendar/*.ics；首次 plan/due 时自动写 history.db / metrics.db。没有异地 Git 远端时
    只本地提交，不会假装推送；要异地备份再往 rules/backup.json 的 git.remotes 里加地址。
  - --no-ics / --no-git 可显式关掉对应默认层。
  - --dry-run 只打印将要做什么，不写任何文件。
  - 装完写 <workspace>/state/installed.json（version / tzdata / installedAt / harness），
    回滚时按它比对到当时的版本，不靠记忆；重复安装幂等覆盖，写失败只告警不挡安装；
    安装中途异常时按本次落盘清单回滚，覆盖前的 .bak 保留在同目录。
  - 时区：不给 --timezone 时先探测本机（TZ 环境变量 → /etc/localtime → /etc/timezone
    → Windows 注册表），在真人终端里打印探测值并请用户确认一次，回车即采用；
    --yes（别名 --non-interactive）直接采用探测值、绝不提问，供 CI / 宿主调用。
    探测不到 IANA 名时不静默套 +08:00：显式提示并给出默认建议。落盘前校验
    ZoneInfo 可加载；缺 tzdata 一律拒绝继续（`pip install tzdata` 后重跑）。
  - --setup-cron 会尝试调用 "hermes cron create"；需要网关在跑且已配对渠道，
    默认不执行（只打印命令供手动运行）。它只执行基础三条，可选汇报 job 永远只打印。
  - --with-evening-report / --with-followup 只让本脚本额外打印可选汇报 job 的
    模板命令，默认关闭、不擅自建 cron；早晚回执 / 兜底各一套，判定链路始终零模型。
  - --smoke 需要宿主的定时器在跑（Hermes 即网关 + 两条 cron）。超时不等于装坏，
    只是"提醒响了没"这件事无法在本次安装里被证实。
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import getpass
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from importlib import metadata
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TZ = "Asia/Shanghai"
DEFAULT_OFFSET = "+08:00"
SMOKE_LABEL = "【安装自检】链路测试"
SMOKE_LEAD_MIN = 2  # 自检提醒定在「现在 + 2 分钟」
SMOKE_WINDOW_MIN = 5  # 窗口宽 5 分钟（= 一个 tick，rtc_once 的最小宽度）：必然覆盖到一个 5 分钟刻度
SMOKE_DEFAULT_WAIT = 330

# 安装留痕：装完写了什么版本、有没有 IANA 时区库、什么时候装的、装在哪个宿主。
# 回滚时按这份文件比对，不靠记忆（issue #183 ⑥）。
INSTALL_MANIFEST_REL = "state/installed.json"
BACKUP_KEEP_DEFAULT = 14  # 每个备份盘留最近 14 份（约半月冷备）

# 宿主 cron / 桌面应用拉起的进程 PATH 常常比用户 shell 干净，git 按这些绝对路径兜底。
_GIT_FALLBACKS = (
    r"C:\Program Files\Git\cmd\git.exe",
    r"C:\Program Files (x86)\Git\cmd\git.exe",
    r"C:\Program Files\Git\bin\git.exe",
    "/usr/bin/git",
    "/usr/local/bin/git",
    "/opt/homebrew/bin/git",
)

DEFAULT_ROUTINE = {
    "version": 1,
    "timezone": DEFAULT_TZ,
    "tzOffset": DEFAULT_OFFSET,
    "timezoneSource": "default",
    "dateTypes": {
        "workday": [1, 2, 3, 4, 5],
        "weekend": [0, 6],
        "holidayOverrides": [{"date": "2030-01-01", "type": "holiday", "note": "示例：新年"}],
    },
    "alarmWindows": [
        {
            "id": "wake",
            "label": "起床",
            "start": "08:10",
            "end": "08:40",
            "intervalMin": 5,
            "expectFires": 7,
            "ackHints": ["起了", "好了"],
        },
        {
            "id": "meds-am",
            "label": "早间事项",
            "start": "09:00",
            "end": "09:25",
            "intervalMin": 5,
            "expectFires": 6,
            "ackHints": ["好了", "办了"],
        },
        {
            "id": "meds-noon",
            "label": "午间事项",
            "start": "12:00",
            "end": "12:25",
            "intervalMin": 5,
            "expectFires": 6,
            "ackHints": ["好了", "办了"],
        },
        {
            "id": "meds-pm",
            "label": "晚间事项",
            "start": "19:00",
            "end": "19:25",
            "intervalMin": 5,
            "expectFires": 6,
            "ackHints": ["好了", "办了"],
        },
    ],
    "rollcalls": [
        {
            "hour": 9,
            "minute": 0,
            "kindByDateType": {"workday": "report", "weekend": "none", "holiday": "none"},
        },
        {
            "hour": 20,
            "minute": 0,
            "kindByDateType": {"workday": "summary", "weekend": "summary", "holiday": "summary"},
        },
    ],
    "phases": [
        {"name": "active", "start": "08:00", "end": "23:00", "proactiveAllowed": True},
        {"name": "quiet", "start": "23:00", "end": "08:00", "proactiveAllowed": False, "exception": "仅 P0"},
    ],
    "weeklyChores": [
        {"dayOfWeek": 6, "label": "周六家务", "attachToRollcallHour": 14},
        {"dayOfWeek": 0, "label": "周日家务", "attachToRollcallHour": 14},
    ],
}

ERRORS_HEADER = """# errors.md — 出过什么错

只追加，不改旧行。每条形如：

```
YYYY-MM-DD HH:MM  场景 → 后果 → 下次怎么做
```
"""


# ---------------------------------------------------------------- 时区探测与确认
#
# 时区是初始化的一次性事实：装的时候就问清楚、写死 IANA 名，之后每条记录
# 都按它算。判定原则是「探测是建议，确认是权力」——探测结果只作默认值，
# 用户的选择永远优先；探测不出来时也绝不静默套用 +08:00。


# Windows 时区名 → IANA 名。只是启发式映射（注册表里读不到 IANA 名），
# 所以它永远只是「建议默认」，落盘前还要过 ZoneInfo 校验、并由用户确认。
WINDOWS_ZONE_TO_IANA = {
    "China Standard Time": "Asia/Shanghai",
    "Taipei Standard Time": "Asia/Taipei",
    "Tokyo Standard Time": "Asia/Tokyo",
    "Korea Standard Time": "Asia/Seoul",
    "Singapore Standard Time": "Asia/Singapore",
    "India Standard Time": "Asia/Kolkata",
    "W. Europe Standard Time": "Europe/Berlin",
    "GMT Standard Time": "Europe/London",
    "Eastern Standard Time": "America/New_York",
    "Central Standard Time": "America/Chicago",
    "Pacific Standard Time": "America/Los_Angeles",
    "AUS Eastern Standard Time": "Australia/Sydney",
}


# Windows 的 time.tzname 在中文系统上是「中国标准时间」这类本地化名字；
# 注册表读不到时再拿它兜一层。映射不全也无所谓——探测只是建议，用户确认才算数。
TZNAME_TO_IANA = {
    "China Standard Time": "Asia/Shanghai",
    "中国标准时间": "Asia/Shanghai",
    "Taipei Standard Time": "Asia/Taipei",
    "台北標準時間": "Asia/Taipei",
    "Tokyo Standard Time": "Asia/Tokyo",
    "日本標準時": "Asia/Tokyo",
    "Korea Standard Time": "Asia/Seoul",
    "대한민국 표준시": "Asia/Seoul",
    "Singapore Standard Time": "Asia/Singapore",
    "新加坡标准时间": "Asia/Singapore",
    "India Standard Time": "Asia/Kolkata",
    "印度标准时间": "Asia/Kolkata",
    "GMT Standard Time": "Europe/London",
    "Greenwich Mean Time": "Europe/London",
    "W. Europe Standard Time": "Europe/Berlin",
    "中欧标准时间": "Europe/Berlin",
    "Eastern Standard Time": "America/New_York",
    "美国东部标准时间": "America/New_York",
    "Pacific Standard Time": "America/Los_Angeles",
    "美国太平洋标准时间": "America/Los_Angeles",
}


def load_zone(name: str) -> ZoneInfo | None:
    """能不能在这台机器上加载这个 IANA 名（缺 tzdata / 名字非法都返回 None）。"""
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, KeyError, ValueError, OSError):
        return None


def format_offset(at: datetime) -> str:
    """``+0800`` → ``+08:00``：给人读、也给旧 ``tzOffset`` 兼容格式用。"""
    raw = at.strftime("%z")
    return f"{raw[:3]}:{raw[3:]}" if len(raw) == 5 else DEFAULT_OFFSET


def local_offset() -> str:
    """本机当前固定偏移（探测不到 IANA 名时的最后依据）。"""
    return format_offset(datetime.now().astimezone())


def offset_for(name: str) -> str:
    """按 IANA 名算出此刻的偏移；名字不可加载时回退到本机偏移。"""
    zone = load_zone(name)
    return format_offset(datetime.now(zone)) if zone is not None else local_offset()


def _windows_zone_key() -> str | None:
    try:
        winreg = cast(Any, importlib.import_module("winreg"))
    except ImportError:  # 非 Windows（或裁剪过的解释器）
        return None
    try:
        path = r"SYSTEM\CurrentControlSet\TimeZoneInformation"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            value, _ = winreg.QueryValueEx(key, "TimeZoneKeyName")
    except OSError:
        return None
    return str(value) if value else None


def _iana_from_system() -> tuple[str | None, str]:
    """从系统里读 IANA 名。返回 (名字, 来源说明)；读不到返回 (None, "")。"""
    # POSIX 主流发行版：/etc/localtime 是指向 .../zoneinfo/<IANA 名> 的链接
    target = os.path.realpath("/etc/localtime")
    idx = target.find("zoneinfo")
    if idx >= 0:
        cand = target[idx + len("zoneinfo") :].lstrip("/\\").replace("\\", "/")
        if load_zone(cand) is not None:
            return cand, "/etc/localtime"
    # Debian / Alpine 一类：/etc/timezone 里直接写着名字
    try:
        text = Path("/etc/timezone").read_text(encoding="utf-8").strip().splitlines()
    except (OSError, UnicodeDecodeError):
        text = []
    if text and load_zone(text[0]) is not None:
        return text[0], "/etc/timezone"
    # Windows：注册表只有微软自己的时区名，靠静态映射表翻成 IANA
    if os.name == "nt":
        key = _windows_zone_key()
        iana = WINDOWS_ZONE_TO_IANA.get(key or "")
        if iana and load_zone(iana) is not None:
            return iana, f"Windows 时区 {key}"
        tzname = time.tzname[0] if time.tzname else ""
        iana = TZNAME_TO_IANA.get(tzname)
        if iana and load_zone(iana) is not None:
            return iana, f"Windows 本地时区名 {tzname}"
    return None, ""


def detect_timezone() -> tuple[str | None, str]:
    """探测本机时区，返回 (IANA 名或 None, 人读说明)。

    顺序即优先级：``TZ`` 环境变量（CI / 容器里的显式意图）→ 系统时区源
    （``/etc/localtime``、``/etc/timezone``、Windows 注册表）。都没有时
    **不猜 IANA 名**，只把本机固定偏移作为建议写进说明，交给用户确认。
    """
    env = os.environ.get("TZ", "").strip()
    if env and load_zone(env) is not None:
        return env, "TZ 环境变量"
    name, source = _iana_from_system()
    if name:
        return name, source
    return None, f"本机读不到 IANA 名（当前固定偏移 {local_offset()}）"


def ensure_tzdata() -> str | None:
    """落盘前先证明这台机器真能算时区；不能就拒绝继续。

    以前这里只记一条 NOTICE：装完一切「正常」，实际全程退成固定偏移，
    夏令时 / 跨时区 / 历史回溯全失效，而用户看不到任何报错。宁可装不上。
    """
    try:
        ZoneInfo("Asia/Shanghai")
    except (ZoneInfoNotFoundError, KeyError, ValueError, OSError):
        return (
            "本机没有可用的 IANA 时区库（ZoneInfo('Asia/Shanghai') 加载失败）。"
            "安装器拒绝继续：否则所有时间会静默退成固定偏移。"
            "先执行 `pip install tzdata` 再重跑。"
        )
    return None


def _normalized_offset(offset: str | None) -> str | None:
    """校验旧格式偏移；非法返回 None（由调用方决定回退）。"""
    if not offset:
        return None
    match = re.fullmatch(r"([+-])(\d{2}):(\d{2})", str(offset))
    if not match:
        return None
    hour, minute = int(match.group(2)), int(match.group(3))
    if hour > 14 or minute > 59 or (hour == 14 and minute):
        return None
    return str(offset)


def choose_timezone(
    *,
    explicit: str | None = None,
    tz_offset: str | None = None,
    allow_prompt: bool = False,
    prompt: Callable[[str], str] | None = None,
    detected: tuple[str | None, str] | None = None,
    attempts: int = 3,
) -> tuple[dict[str, Any] | None, str | None]:
    """定下这次安装的时区。返回 (结果, 错误说明)。

    结果里的 ``source`` 决定用户看到什么：``detected``（采用探测值）、
    ``manual``（用户选的、且与探测不同）、``default``（探测失败，用了默认建议）。
    只有 ``manual`` 会写进 ``timezoneSource``，让 ``status`` 标「手动设定」。
    """
    det_name, det_note = detected if detected is not None else detect_timezone()
    fixed = _normalized_offset(tz_offset)

    if explicit:
        name = explicit.strip()
        if load_zone(name) is None:
            return None, (
                f"--timezone 不是可加载的 IANA 名：{explicit!r}。"
                f"例：Asia/Shanghai；若本机缺 tzdata 先 `pip install tzdata`"
            )
        source = "detected" if det_name == name else "manual"
        return {
            "timezone": name,
            "tzOffset": fixed or offset_for(name),
            "source": source,
            "note": det_note if det_name else "本机探测不到 IANA 名",
            "detected": det_name,
        }, None

    if not allow_prompt:
        if det_name:
            return {
                "timezone": det_name,
                "tzOffset": fixed or offset_for(det_name),
                "source": "detected",
                "note": det_note,
                "detected": det_name,
            }, None
        return {
            "timezone": DEFAULT_TZ,
            "tzOffset": fixed or local_offset(),
            "source": "default",
            "note": det_note,
            "detected": None,
        }, None

    ask = prompt or input
    default_name = det_name or DEFAULT_TZ
    default_off = offset_for(default_name)
    if det_name:
        print(f"[install] 探测到的时区：{default_name}（UTC{default_off}），来源 {det_note}")
    else:
        print(f"[install] ⚠ 无法确定时区：{det_note}；建议默认 {default_name}（UTC{default_off}）")
    print(f"[install] 确认一下：回车采用 {default_name}，或直接输入 IANA 名（如 America/New_York）")
    name = ""
    source = "default"
    for _ in range(attempts):
        try:
            answer = ask(f"[install] 时区 [{default_name}]：").strip()
        except EOFError:
            answer = ""
        if not answer:
            name = default_name
            source = "detected" if det_name else "default"
            break
        if load_zone(answer) is not None:
            name = answer
            source = "detected" if det_name == answer else "manual"
            break
        print(
            f"[install] {answer!r} 不是可加载的 IANA 名，再给一次机会（回车用 {default_name}）",
            file=sys.stderr,
        )
    else:
        return None, f"时区输入多次无效：请用 --timezone 指定 IANA 名（本机可加载的默认 {DEFAULT_TZ}）"
    note = f"探测值 {det_name or '无'}；你选了 {name}" if source == "manual" else det_note
    return {
        "timezone": name,
        "tzOffset": fixed or offset_for(name),
        "source": source,
        "note": note,
        "detected": det_name,
    }, None


def default_scripts_dir() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return base / "hermes" / "scripts"
    return Path.home() / ".hermes" / "scripts"


def default_skills_dir() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return base / "hermes" / "skills"
    return Path.home() / ".hermes" / "skills"


def _ensure_utf8_stdio() -> None:
    """控制台编码兜底。

    GitHub Actions 的 Windows runner 控制台是 cp1252，打印中文会直接抛
    UnicodeEncodeError——CI 第一次跑就死在一行 `print("[install] --dry-run：…")`。
    只在当前编码表示不了中文时才切 UTF-8；中文 Windows 的 cp936 控制台保持原样，
    免得把它本来正常的显示改成乱码。
    """
    for stream in (sys.stdout, sys.stderr):
        enc = getattr(stream, "encoding", None)
        if not enc:
            continue
        try:
            "安装".encode(enc)
            continue
        except (UnicodeEncodeError, LookupError):
            pass
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        with contextlib.suppress(ValueError, OSError):
            reconfigure(encoding="utf-8", errors="replace")


def _placeholders_for(code_dir: Path, workspace: Path) -> dict[str, str]:
    """路径类占位符 → 真实绝对路径。都是「由部署决定」的值，安装时确定性填死。"""
    return {
        "{{CODE_DIR}}": str(code_dir),
        "{{WORKSPACE_DIR}}": str(workspace),
        "{{STATE_DIR}}": str(workspace / "state"),
        "{{RULES_DIR}}": str(workspace / "rules"),
    }


def _normalize_separators(text: str, roots: list[str]) -> str:
    """把 Windows 绝对路径里残留的正斜杠统一成 ``os.sep``。

    模板写作 ``{{CODE_DIR}}/rtc.py``，只做字符串替换会拼出
    ``C:\\Users\\...\\scripts/rtc.py`` 这种混斜线路径。多数情况下还能跑，
    但在 cmd、某些工具和日志里会断，也会让人误以为路径拼错了。
    """
    if os.sep == "/":
        return text
    for root in roots:
        text = re.sub(
            re.escape(str(root)) + r"[^ \t\n`\"'）|，。；]*",
            lambda m: m.group(0).replace("/", os.sep),
            text,
        )
    return text


def substitute_skill(
    template: str,
    code_dir: Path,
    workspace: Path,
    *,
    escape: Callable[[str], str] | None = None,
    normalize: bool = True,
) -> str:
    """替换路径占位符，产出「可直接照着跑」的现场文本（不留混斜线）。

    ``escape`` 按目标语言对路径字面量转义（PowerShell 单引号、schtasks 双引号、
    systemd 单元值），避免路径含引号/特殊字符时生成非法脚本或注入（#354 / #19）。
    """
    values = _placeholders_for(code_dir, workspace)
    if escape is not None:
        values = {key: escape(val) for key, val in values.items()}
    # 先替「占位符 + 斜杠」，再替裸占位符——否则 `{{X}}/sub` 会变成 `dir/sub`
    for key, val in values.items():
        template = template.replace(key + "/", val.rstrip("/") + os.sep)
    for key, val in values.items():
        template = template.replace(key, val)
    if not normalize:
        return template
    return _normalize_separators(template, list(values.values()))


# 开机钩子模板里的路径占位符：区分 PowerShell 单引号、schtasks 的 \" 内层引号、
# systemd 双引号，以及占位符后接的 /subpath（M9）。单遍扫描，绝不重扫已插入的值。
_BOOT_PLACEHOLDER_RE = re.compile(
    r'(?P<quote>\\?["\'])?(\{\{(?P<key>CODE_DIR|WORKSPACE_DIR|STATE_DIR|RULES_DIR)\}\})'
    r'(?P<tail>/[^"\'\r\n \t]*)?'
)


def _escape_quoted_path(value: str, quote: str) -> str:
    """按目标语言的引号规则转义路径，防止闭合引号注入命令（M9）。"""
    if any(ch in value for ch in ("\r", "\n", "\0")):
        raise ValueError("路径含控制字符，无法安全嵌入开机钩子模板")
    if quote == "'":
        # PowerShell 单引号字符串：'' 表示一个字面单引号
        return value.replace("'", "''")
    if quote == '\\"':
        # schtasks /TR 的 \"...\"：在创建任务时会被还原为字面引号，
        # 因此路径中的 " 与 cmd 环境变量展开符 % 只能拒绝，不能靠转义兜住。
        if '"' in value or "%" in value:
            raise ValueError("schtasks 路径不能含双引号或 %（Windows 路径本身也不允许双引号）")
        return value
    # systemd unit 双引号字符串：% 是 specifier 展开，无法转义只能拒绝；
    # $ 按 systemd 规则写成 $$ 表示字面 dollar；POSIX 路径中的反斜杠与双引号也需转义。
    if "%" in value:
        raise ValueError("systemd 路径不能含 %（systemd specifier 展开）")
    if os.sep == "/":
        value = value.replace("\\", "\\\\")
    return value.replace('"', '\\"').replace("$", "$$")


def _valid_systemd_user(value: str) -> bool:
    """systemd User= 只接受合法用户名或非零 UID，且绝不允许 root（H4）。"""
    if value in ("root", "0", ""):
        return False
    return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*\$?|[1-9][0-9]*", value))


def _default_run_user(scripts_dir: Path, workspace: Path) -> str | None:
    """systemd 运行用户：默认当前非 root 用户；root 安装时回退到工作区属主。"""
    try:
        name = getpass.getuser()
    except (KeyError, OSError):
        name = ""
    if os.name == "posix":
        try:
            pwd = importlib.import_module("pwd")
            getuid = getattr(os, "getuid", None)
            if getuid is not None and getuid() == 0:
                target = workspace if workspace.exists() else scripts_dir
                if target.exists():
                    name = pwd.getpwuid(target.stat().st_uid).pw_name
            elif name:
                try:
                    if pwd.getpwnam(name).pw_uid == 0:
                        name = ""
                except KeyError:
                    name = ""
        except (ImportError, OSError, KeyError):
            name = ""
    return name if _valid_systemd_user(name) else None


def substitute_boot_hook(
    template: str,
    code_dir: Path,
    workspace: Path,
    run_user: str | None = None,
    *,
    escape: Callable[[str], str] | None = None,
) -> str:
    """渲染开机钩子模板：路径按上下文单遍转义、注入非 root 运行用户（H4 + M9 / #354）。

    引号上下文用更严格的 ``_escape_quoted_path``（拒绝 schtasks/systemd 的 %、转义 $）；
    ``escape`` 供无引号占位符沿用目标语言转义器（#354 / #19）。
    """
    values = _placeholders_for(code_dir, workspace)
    # 运行用户由调用方（install_boot_hook）解析并校验，此处绝不静默回退到 root
    text = template.replace("{{RTC_RUN_USER}}", run_user) if run_user else template
    if "{{RTC_RUN_USER}}" in text:
        raise ValueError("无法确定 systemd 运行用户，请用 --boot-hook-user 指定非 root 用户")

    def _sub(match: re.Match[str]) -> str:
        quote = match.group("quote") or ""
        val = values["{{" + match.group("key") + "}}"]
        tail = match.group("tail") or ""
        if os.sep != "/":
            tail = tail.replace("/", os.sep)
        if quote:
            return quote + _escape_quoted_path(val + tail, quote)
        return escape(val + tail) if escape is not None else val + tail

    # 单遍替换：已插入的路径值绝不再扫描展开，避免值里字面含 {{...}} 时二次代入（M9）。
    text = _BOOT_PLACEHOLDER_RE.sub(_sub, text)
    inserted_values = " ".join(values.values())
    leaked = set(remaining_placeholders(text)) - set(remaining_placeholders(inserted_values))
    if leaked & set(values):
        raise ValueError(f"开机钩子存在未替换的二次占位符：{sorted(leaked & set(values))}")
    return _normalize_separators(text, list(values.values()))


def remaining_placeholders(text: str) -> list[str]:
    """还剩哪些 ``{{XXX}}``。

    路径类占位符已由本脚本填死；剩下的都是 `docs/contributing.md` 里「由部署 / 用户
    决定」的填充项（时区、作息时刻、项目名……），安装器不猜，只提示。
    """
    return sorted(set(re.findall(r"\{\{[A-Z][A-Z0-9_]*\}\}", text)))


class InstallPathError(ValueError):
    """安装落点越出允许目录、命中符号链接或根目录不合法等安全拒绝（#378）。"""


_VALID_CATEGORY_RE = re.compile(r"[A-Za-z0-9_-]+")


def validate_skills_category(category: str) -> str:
    """``--skills-category`` 只允许 ``[A-Za-z0-9_-]+`` 或空串（空串=平铺）。"""
    if not isinstance(category, str) or (category and _VALID_CATEGORY_RE.fullmatch(category) is None):
        raise InstallPathError(f"--skills-category 非法：{category!r}；只允许 [A-Za-z0-9_-]+ 或空串")
    return category


def _assert_within(path: Path, base: Path) -> Path:
    """落点解析后必须严格位于 base 内，且自身不是符号链接（#378）。"""
    root = base.resolve()
    resolved = path.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise InstallPathError(f"落点越出允许目录：{path}（允许根目录：{root}）")
    if path.is_symlink():
        raise InstallPathError(f"拒绝写入符号链接目标：{path}")
    return resolved


def _system_roots() -> list[Path]:
    """不接受作为安装目标的常见系统目录。"""
    candidates = [
        "/etc",
        "/usr",
        "/bin",
        "/sbin",
        "/lib",
        "/lib64",
        "/boot",
        "/dev",
        "/proc",
        "/sys",
        "/System",
        "/Library",
        "/Applications",
    ]
    if os.name == "nt":
        for key in ("SystemRoot", "WINDIR"):
            val = os.environ.get(key)
            if val:
                candidates.append(val)
        candidates.extend([r"C:\Program Files", r"C:\Program Files (x86)", r"C:\ProgramData"])
    return [Path(c).resolve() for c in candidates]


def _validate_install_base(path: Path, label: str, *, reject_repo: bool = False) -> Path:
    """拒绝盘根、系统目录、源码仓库根作为落点根目录（#378）。"""
    resolved = path.resolve()
    if resolved == Path(resolved.anchor):
        raise InstallPathError(f"拒绝把盘根/文件系统根当作 {label}：{path}")
    for root in _system_roots():
        if resolved == root or root in resolved.parents:
            raise InstallPathError(f"拒绝把系统目录当作 {label}：{path}")
    if reject_repo and resolved == Path(__file__).resolve().parent:
        raise InstallPathError(f"拒绝把源码仓库根当作 {label}：{path}")
    return resolved


def _read_text_exact(path: Path) -> str:
    """按原样读 UTF-8 文本，不做换行符转换（保证逐字节比较与复制）。"""
    return path.read_bytes().decode("utf-8")


def install_skills(
    repo: Path,
    skills_dir: Path,
    scripts_dir: Path,
    workspace: Path,
    dry_run: bool,
    category: str = "rtc",
    *,
    force: bool = False,
    journal: _InstallJournal | None = None,
) -> list[str]:
    """把仓库里**所有**带 SKILL.md 的技能接地后写进 Harness。

    只装 alarm-clock 是不够的：daily-routine / daily-task-prep / daily-task-manager /
    deletion-gate 同样引用真实路径，漏装等于让模型手上只有一份能用的说明书。

    目录形状必须是 ``<skills>/<category>/<skill>/SKILL.md``：Hermes 按**父目录**识别
    技能归属（现有技能全都长成 ``productivity/pdf/SKILL.md``）。以前平铺写
    ``<skills>/<skill>/SKILL.md``，文件都在，宿主却看不见——这就是 D-01。

    #379：已存在且内容不同的技能默认跳过并告警，只有 ``--force`` 才覆盖（留 .bak）。
    """
    validate_skills_category(category)
    j = journal if journal is not None else _InstallJournal()
    installed: list[str] = []
    for tpl in sorted((repo / "skills").glob("*/SKILL.md")):
        name = tpl.parent.name
        text = substitute_skill(tpl.read_text(encoding="utf-8"), scripts_dir, workspace)
        leftovers = remaining_placeholders(text)
        dst = (skills_dir / category / name / "SKILL.md") if category else (skills_dir / name / "SKILL.md")
        _assert_within(dst, skills_dir)
        label = f"技能 {category + '/' if category else ''}{name}"
        if dry_run:
            print(f"[install] 将写入{label} {dst}")
        else:
            state = _write_managed(dst, text, j, force=force, label=label)
            if state == "created":
                print(f"[install] 已写入{label}")
            elif state == "overwritten":
                print(f"[install] 已覆盖{label}（原内容已备份 .bak）")
            else:
                print(f"[install] {label}已存在，跳过")
        if leftovers:
            shown = "、".join(leftovers[:3])
            more = f" 等 {len(leftovers)} 处" if len(leftovers) > 3 else ""
            print(f"[install] 提示：{name} 有需按你作息填的占位符：{shown}{more}（装完再改，不影响提醒本身）")
        installed.append(name)
    return installed


def default_routine(
    timezone: str = DEFAULT_TZ,
    tz_offset: str = DEFAULT_OFFSET,
    timezone_source: str = "default",
) -> dict[str, Any]:
    """开箱默认时刻表。**不是空白模板**——装完就能响，用户第一分钟能看到效果。

    时区三项由安装器定下：``timezone`` 写 IANA 名（#91 起数据模型只认它），
    ``tzOffset`` 保留给旧读路径兼容，``timezoneSource`` 记录它是探测来的、
    用户手选的、还是探测失败后的默认建议——用户手选的要能一眼看出来。
    """
    routine = copy.deepcopy(DEFAULT_ROUTINE)
    routine["timezone"] = timezone
    routine["tzOffset"] = tz_offset
    routine["timezoneSource"] = timezone_source
    return routine


def _write_text(path: Path, text: str) -> None:
    """原子写文本：拒绝符号链接目标 + 唯一随机临时名与 O_EXCL（M8 / #353 / #378）。

    mkstemp 用 O_CREAT|O_EXCL 创建临时文件，绝不跟随预置的 .tmp 符号链接；
    `os.replace` 只替换目录项本身，写前后均复核目标是否是符号链接。
    """
    if path.is_symlink():
        raise InstallPathError(f"拒绝写入符号链接目标：{path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        # mkstemp 在 POSIX 下固定 0600；按当前 umask 放开，避免 root/不同用户
        # 安装时生成的 hooks/skills 对 systemd 的非 root 运行用户不可读（H4）。
        if os.name == "posix":
            try:
                umask = os.umask(0)
            finally:
                os.umask(umask)
            os.chmod(tmp_name, 0o666 & ~umask)
        if path.is_symlink():
            raise InstallPathError(f"拒绝写入符号链接目标：{path}")
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


class _InstallJournal:
    """记录本次运行实际落盘的文件，异常时逆序回滚（#379）。"""

    def __init__(self) -> None:
        self._entries: list[tuple[Path, str | None]] = []
        self._seen: set[Path] = set()

    def record(self, path: Path, previous: str | None) -> None:
        """只记第一次落盘前的原内容；``previous=None`` 表示原本不存在。"""
        if path not in self._seen:
            self._seen.add(path)
            self._entries.append((path, previous))

    def rollback(self) -> list[str]:
        """逆序还原；返回无法自动还原的条目说明。"""
        failures: list[str] = []
        for path, previous in reversed(self._entries):
            try:
                if previous is None:
                    if path.is_symlink() or path.exists():
                        path.unlink()
                else:
                    _write_text(path, previous)
            except Exception as e:  # noqa: BLE001 - 回滚要尽最大努力并如实报告失败
                failures.append(f"{path}：{e}")
        return failures


def _write_managed(
    path: Path,
    text: str,
    journal: _InstallJournal,
    *,
    force: bool = False,
    label: str = "文件",
) -> str:
    """默认「存在且内容不同则跳过并告警」，``--force`` 才覆盖（#379）。

    覆盖前在同目录留 ``<name>.bak``，并把原内容记入 journal 供异常回滚。
    返回 ``"created" | "skipped" | "overwritten"``。
    """
    if path.is_symlink():
        raise InstallPathError(f"拒绝写入符号链接目标：{path}")
    if path.exists():
        try:
            old = _read_text_exact(path)
        except (OSError, UnicodeDecodeError) as e:
            raise InstallPathError(f"无法读取已存在的{label}：{path}（{e}）") from e
        if old == text:
            journal.record(path, old)
            return "skipped"
        if not force:
            print(
                f"[install] ⚠ {label}已存在且内容不同，跳过（不覆盖你的修改）：{path}；确需覆盖请加 --force",
                file=sys.stderr,
            )
            journal.record(path, old)
            return "skipped"
        bak = path.with_name(path.name + ".bak")
        if bak.exists():
            if not bak.is_symlink():
                with contextlib.suppress(OSError, UnicodeDecodeError):
                    journal.record(bak, _read_text_exact(bak))  # 无法读取的旧备份不纳入回滚
        else:
            journal.record(bak, None)
        _write_text(bak, old)
        journal.record(path, old)
        _write_text(path, text)
        return "overwritten"
    journal.record(path, None)
    _write_text(path, text)
    return "created"


# ---------------------------------------------------------------- 安装留痕


def _git_exe() -> str:
    found = shutil.which("git")
    if found:
        return found
    for cand in _GIT_FALLBACKS:
        if Path(cand).is_file():
            return cand
    return "git"


def repo_version(repo: Path) -> str | None:
    """安装版本：优先 git commit sha，其次已安装包版本，都没有就 null（不猜）。

    只取可复现来源——回滚时要能拿这个值精确 checkout 回安装当时的状态。
    """
    git = _git_exe()
    try:
        proc = _run_quiet([git, "-C", str(repo), "rev-parse", "HEAD"])
    except OSError:
        proc = None
    sha = ((proc.stdout if proc else "") or "").strip()
    if proc is not None and proc.returncode == 0 and len(sha) == 40:
        return sha
    try:
        return metadata.version("rtc-kit")
    except metadata.PackageNotFoundError:
        return None


def tzdata_version() -> str | None:
    """IANA 时区库版本；Windows 上没装 tzdata 时为 null（走系统库，属正常）。"""
    try:
        return metadata.version("tzdata")
    except metadata.PackageNotFoundError:
        return None


def detect_harness(scripts_dir: Path | None) -> str:
    """从脚本落点认宿主：hermes / workbuddy / generic。"""
    text = str(scripts_dir or "").lower()
    if "hermes" in text:
        return "hermes"
    if "workbuddy" in text:
        return "workbuddy"
    return "generic"


def install_manifest(scripts_dir: Path, repo: Path, harness: str | None = None) -> dict[str, Any]:
    """本次安装的留痕内容（纯函数，便于测试）。"""
    return {
        "version": repo_version(repo),
        "tzdata": tzdata_version(),
        "installedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "harness": harness or detect_harness(scripts_dir),
    }


def write_install_manifest(
    workspace: Path, manifest: dict[str, Any], dry_run: bool, journal: _InstallJournal | None = None
) -> Path | None:
    """写 ``<workspace>/state/installed.json``：重复安装幂等覆盖，写失败不挡安装。"""
    path = workspace / INSTALL_MANIFEST_REL
    _assert_within(path, workspace)
    body = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    if dry_run:
        print(f"[install] 将写入安装留痕 {path}：{json.dumps(manifest, ensure_ascii=False)}")
        return None
    j = journal if journal is not None else _InstallJournal()
    try:
        previous: str | None = _read_text_exact(path) if path.is_file() and not path.is_symlink() else None
    except (OSError, UnicodeDecodeError):
        previous = None
    j.record(path, previous)
    try:
        _write_text(path, body)
    except OSError as e:
        print(f"[install] 安装留痕写入失败（不影响安装本身）：{e}", file=sys.stderr)
        return None
    print(
        f"[install] 安装留痕：{path}（version={manifest.get('version') or '未知'}，"
        f"tzdata={manifest.get('tzdata') or '系统库'}）"
    )
    return path


def backup_targets_for(workspace: Path) -> list[str]:
    """除源盘以外的固定盘，各给一个备份目录。POSIX 上没有这个概念，返回空。"""
    src = workspace.drive.upper() if workspace.drive else ""
    out = []
    for letter in "DEFGHIJKLMNOPQRSTUVWXYZ":
        root = Path(f"{letter}:\\")
        try:
            if root.exists() and root.drive.upper() != src:
                out.append(str(root / "RTC-Backup"))
        except OSError:
            continue
    return out


def default_git_config(targets: list[str]) -> dict[str, Any] | None:
    """默认 Git 层：在第一个备份盘里建一个本地 Git 主账本。

    这里只做本地仓库，不假装有异地远端：`remotes` 为空，`git_archive` 会
    每天在根目录提交但不 push。要异地，用户再往 `remotes` 里加 GitHub/Gitee/自建地址；
    没有第二块盘时不启用，避免把「同盘目录」说成备份。
    """
    if not targets:
        return None
    return {
        "dir": str(Path(targets[0]) / "Hermes_RTC_Backup"),
        "branch": "main",
        "remotes": [],
    }


def backup_config_for(workspace: Path, no_git: bool = False) -> dict[str, Any]:
    """安装器默认写的备份配置。默认把本地多盘和本地 Git 主账本都打开。"""
    targets = backup_targets_for(workspace)
    cfg: dict[str, Any] = {
        "targets": targets,
        "cloud": None,  # 可选异地层：云盘挂载目录，填了才启用
        "nas": None,  # 可选异地层：NAS 挂载目录，填了才启用
        "keep": BACKUP_KEEP_DEFAULT,
        "zipEveryDays": 7,  # Git 每天记变更；完整 zip 默认每周一份冷备
    }
    git = None if no_git else default_git_config(targets)
    if git:
        cfg["git"] = git
    return cfg


def ensure_backup_defaults(
    workspace: Path,
    dry_run: bool,
    no_git: bool = False,
    *,
    journal: _InstallJournal | None = None,
) -> list[str]:
    """给已存在的 backup.json 补默认层，不覆盖用户已经写过的值。

    老安装器生成的配置没有 `git` 段；重装时如果只「跳过已存在」，Git 层永远
    不会自动打开。这里只补缺失键，用户写过的 targets / remotes / keep 一律不动
    （缺 `keep` 时补 14；已写成 30 的是用户值，要改只能 `--force` 重写配置）。
    """
    path = workspace / "rules" / "backup.json"
    if not path.is_file():
        return []
    _assert_within(path, workspace)
    try:
        raw = _read_text_exact(path)
        data = json.loads(raw)
    except (OSError, ValueError, UnicodeDecodeError):
        return []
    if not isinstance(data, dict):
        return []

    added: list[str] = []
    if "targets" not in data:
        data["targets"] = backup_targets_for(workspace)
        added.append("targets")
    if "keep" not in data:
        data["keep"] = BACKUP_KEEP_DEFAULT
        added.append("keep")
    if "zipEveryDays" not in data:
        data["zipEveryDays"] = 7
        added.append("zipEveryDays")
    if not no_git and "git" not in data:
        git = default_git_config(data.get("targets") or [])
        if git:
            data["git"] = git
            added.append("git")
    if added and not dry_run:
        j = journal if journal is not None else _InstallJournal()
        j.record(path, raw)
        _write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return added


def enable_ics_default(workspace: Path, scripts_dir: Path, dry_run: bool, no_ics: bool = False) -> bool:
    """默认把日历真相层迁到 `calendar/*.ics`；失败只告警，不挡安装。"""
    if no_ics:
        print("[install] 默认数据层：ICS 已按要求关闭（--no-ics）")
        return False
    calendar = workspace / "calendar"
    if calendar.is_dir() and any(calendar.glob("*.ics")):
        print("[install] 默认数据层：calendar/*.ics 已存在，跳过迁移")
        return True
    migrate = scripts_dir / "rtc_migrate.py"
    cmd = [sys.executable or "python", str(migrate), "--workspace", str(workspace), "--to-ics", "--apply"]
    if dry_run:
        print("[install] 默认数据层：将执行 " + " ".join(cmd))
        return True
    if not migrate.is_file():
        print(f"[install] 默认数据层：找不到 {migrate.name}，ICS 迁移跳过", file=sys.stderr)
        return False
    proc = _run_quiet(cmd)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-300:]
        print(f"[install] 默认数据层：ICS 迁移失败（旧账本仍可用）：{tail}", file=sys.stderr)
        return False
    print("[install] 默认数据层：已启用 calendar/*.ics（旧账本保留，可回滚）")
    return True


def scaffold_workspace(
    repo: Path,
    code_dir: Path,
    workspace: Path,
    dry_run: bool,
    force: bool = False,
    no_git: bool = False,
    timezone: str = DEFAULT_TZ,
    tz_offset: str = DEFAULT_OFFSET,
    timezone_source: str = "default",
    *,
    journal: _InstallJournal | None = None,
) -> dict[str, str]:
    """搭工作区骨架。已存在的**用户文件**一律不覆盖（除非 force）。

    返回 {相对路径: "created" | "skipped" | "planned" | "overwritten"}，供打印与测试。

    为什么不能覆盖：`routines.json` / `tasks.md` / `AGENTS.md` 里是用户自己的
    作息与承诺，重装一次把它们清空，等于把用户的日程丢了——比装不上更糟。
    """
    files = {
        "rules/routines.json": json.dumps(
            default_routine(timezone, tz_offset, timezone_source), ensure_ascii=False, indent=2
        )
        + "\n",
        "rules/backup.json": json.dumps(backup_config_for(workspace, no_git), ensure_ascii=False, indent=2)
        + "\n",
        "errors.md": ERRORS_HEADER,
        "tasks.md": "# tasks.md — 今天要做什么\n\n## Today\n\n### 我\n\n"
        "## 待安排（有日期）\n\n## 待安排（没日期）\n",
        "AGENTS.md": "",
    }

    agents_tpl = repo / "templates" / "AGENTS.example.md"
    tasks_tpl = repo / "templates" / "tasks.example.md"
    if agents_tpl.is_file():
        files["AGENTS.md"] = substitute_skill(agents_tpl.read_text(encoding="utf-8"), code_dir, workspace)
    if tasks_tpl.is_file():
        files["tasks.md"] = substitute_skill(tasks_tpl.read_text(encoding="utf-8"), code_dir, workspace)

    j = journal if journal is not None else _InstallJournal()
    result = {}
    for rel, text in files.items():
        dest = workspace / rel
        _assert_within(dest, workspace)
        if dest.exists() and not force:
            result[rel] = "skipped"
            continue
        if dry_run:
            result[rel] = "planned"
            continue
        existed = dest.exists()
        previous: str | None = None
        if existed and not dest.is_symlink():
            try:
                previous = _read_text_exact(dest)
            except (OSError, UnicodeDecodeError):
                previous = None
        j.record(dest, previous)
        _write_text(dest, text)
        result[rel] = "overwritten" if existed else "created"
    return result


def smoke_target(now: datetime) -> str:
    """自检提醒的触发时刻 = 现在 + 2 分钟（HH:MM）。纯函数，便于测试。"""
    return (now + timedelta(minutes=SMOKE_LEAD_MIN)).strftime("%H:%M")


def timetable_summary(routine: dict[str, Any]) -> dict[str, Any]:
    """时刻表体检：日常窗口几个、一次性几个。纯函数，便于测试。"""
    total = 0
    one_off = 0
    for w in routine.get("alarmWindows") or []:
        total += 1
        if w.get("oneOff") or str(w.get("id") or "").startswith("once-"):
            one_off += 1
    return {"total": total, "recurring": total - one_off, "oneOff": one_off}


def smoke_blocked_reason(workspace: Path) -> str | None:
    """表里一个日常窗口都没有时，自检没有意义：一次性能响，明天照样不排。

    自检只证明「这一条能投递到手机」，用户真正怕的是「明天的还响不响」。
    所以日常窗口为 0 时直接判失败，而不是给一个虚假的绿灯。
    """
    routine_path = workspace / "rules" / "routines.json"
    if not routine_path.is_file():
        return "找不到 rules/routines.json，无法判断时刻表"
    try:
        routine = json.loads(routine_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return f"rules/routines.json 读不出来（{e}），无法判断时刻表"
    summary = timetable_summary(routine)
    if summary["recurring"] == 0:
        return (
            f"时刻表里没有日常窗口（一次性 {summary['oneOff']} 条）——"
            "自检会绿，但明天不会自动排；先把日常窗口补回 rules/routines.json"
        )
    return None


def _run_quiet(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")


def run_smoke(scripts_dir: Path, workspace: Path, wait_sec: int = SMOKE_DEFAULT_WAIT) -> int:
    """注入一条一次性提醒并盯到它真的响。

    返回 0 = 已触发；1 = 超时（宿主定时器没跑）；2 = 连注入都失败。
    这一步是「用户第一分钟能否看到效果」的验收，而不是锦上添花。
    """
    once = scripts_dir / "rtc_once.py"
    rtc = scripts_dir / "rtc.py"
    if not once.is_file() or not rtc.is_file():
        print(f"[install] 自检跳过：找不到 {once.name} 或 {rtc.name}", file=sys.stderr)
        return 2
    blocked = smoke_blocked_reason(workspace)
    if blocked:
        print(f"[install] 自检判失败：{blocked}", file=sys.stderr)
        return 1

    now = datetime.now()
    at = smoke_target(now)
    py = sys.executable or "python"
    proc = _run_quiet(
        [
            py,
            str(once),
            at,
            SMOKE_LABEL,
            "--date",
            now.date().isoformat(),
            "--window-min",
            str(SMOKE_WINDOW_MIN),
            "--workspace",
            str(workspace),
        ]
    )
    if proc.returncode != 0:
        print("[install] 自检注入失败：" + (proc.stderr or proc.stdout or "").strip()[-300:], file=sys.stderr)
        return 2

    print(f"[install] 已注入自检提醒：{at}（约 {SMOKE_LEAD_MIN} 分钟后）")
    print(f"[install] 正在等宿主触发，最多 {wait_sec} 秒……")
    deadline = time.monotonic() + wait_sec
    while time.monotonic() < deadline:
        status = _run_quiet([py, str(rtc), "--workspace", str(workspace), "status", "--json"])
        try:
            data = json.loads(status.stdout or "{}")
        except ValueError:
            data = {}
        for w in data.get("windows", []):
            if w.get("label") != SMOKE_LABEL:
                continue
            if w.get("state") == "delivered" or int(w.get("fireCount") or 0) >= 1:
                print(f"[install] 自检通过：{at} 那条提醒已触发（state={w.get('state')}）。")
                print("[install] 如果你在同一条渠道里收到了它，说明投递也通了。")
                print("[install] 这条自检提醒留在时刻表里，明天 plan 会自动清掉。")
                return 0
        time.sleep(10)

    print(f"[install] 自检超时：{wait_sec} 秒内没等到触发。", file=sys.stderr)
    print("[install] 接下来的排查顺序（不是装坏了，多半是宿主没在跑）：", file=sys.stderr)
    print("  1) 宿主网关在跑吗：hermes gateway status", file=sys.stderr)
    print(
        "  2) cron 建了吗：hermes cron list（应有 rtc-plan / rtc-due，启用早报后另有 rtc-report）",
        file=sys.stderr,
    )
    print(
        "  3) 直接手跑一次判断：python " + str(rtc) + " --workspace " + str(workspace) + " due",
        file=sys.stderr,
    )
    return 1


def register_host_project(workspace: Path, dry_run: bool, name: str = "rtc") -> int:
    """把工作区登记成本宿主的一个项目（当前只支持 Hermes）。

    为什么需要：宿主默认按自己的目录找文件，模型会在别处翻到模板，然后告诉用户
    「你没配置」。把工作区登记成项目，会话的 cwd 才会落在真实数据旁边。

    返回 0 = 已就绪/已存在；1 = 跳过（宿主不认识这个概念）。
    """
    exe = shutil.which("hermes")
    if not exe:
        print("[install] 宿主登记跳过：没找到 hermes 命令（非 Hermes 宿主可忽略）")
        return 1
    listed = _run_quiet([exe, "project", "list"])
    if name in (listed.stdout or ""):
        print(f"[install] 宿主项目已存在：{name}（跳过）")
        return 0
    cmd = [exe, "project", "create", name, str(workspace), "--use"]
    if dry_run:
        print("[install] 将执行：" + " ".join(cmd))
        return 0
    proc = _run_quiet(cmd)
    if proc.returncode != 0:
        print("[install] 宿主项目登记失败：" + (proc.stderr or proc.stdout or "").strip()[-300:])
        print("[install] 可手动执行：" + " ".join(cmd))
        return 1
    print(f"[install] 已登记宿主项目 {name} → {workspace}（并设为当前）")
    print("[install] 注意：会话工作目录要重启网关后才生效（hermes gateway restart）")
    return 0


BOOT_HOOK_TEMPLATES = (
    ("rtc-boot-wake.ps1", "platform/boot-wake.ps1.tmpl"),
    ("rtc-boot-wake.schtasks.txt", "platform/boot-wake.schtasks.txt.tmpl"),
    ("rtc-boot-wake.service", "platform/boot-wake.service.tmpl"),
)


def _escape_ps_single_quote(value: str) -> str:
    """PowerShell 单引号字面量：``'`` → ``''``（#354 / #19）。"""
    return value.replace("'", "''")


def _escape_schtasks_arg(value: str) -> str:
    """schtasks /TR 内双引号路径的转义（cmd → schtasks CRT → 任务命令行，#354 / #19）。"""
    # Windows 路径不允许 "，但防御性地按两层 CommandLineToArgvW 规则转义；
    # 紧邻 " 的反斜杠也要成对翻倍，避免吞掉闭合引号。
    return re.sub(r'(\\*)"', lambda m: "\\" * (2 * len(m.group(1)) + 3) + '"', value)


def _escape_systemd_value(value: str) -> str:
    """systemd 单元值中双引号内的转义（#354 / #19 / M9）。

    与 ``substitute_boot_hook`` 的 systemd 引号上下文保持同一规则：$ 写 $$、% 拒绝，
    POSIX 下反斜杠成对翻倍；Windows 上生成的 unit 文本仍按字面路径保留单反斜杠。
    """
    return _escape_quoted_path(value, '"')


BOOT_HOOK_ESCAPES: dict[str, Callable[[str], str]] = {
    "platform/boot-wake.ps1.tmpl": _escape_ps_single_quote,
    "platform/boot-wake.schtasks.txt.tmpl": _escape_schtasks_arg,
    "platform/boot-wake.service.tmpl": _escape_systemd_value,
}


def install_boot_hook(
    repo: Path,
    scripts_dir: Path,
    workspace: Path,
    dry_run: bool,
    run_user: str | None = None,
    *,
    force: bool = False,
    journal: _InstallJournal | None = None,
) -> list[str]:
    """生成开机/登录唤醒钩子生成物（issue #104）。

    模板里只有 ``{{CODE_DIR}}`` / ``{{WORKSPACE_DIR}}`` / ``{{RTC_RUN_USER}}`` 占位符；
    安装时按目标语法单遍转义填死写进 ``<workspace>/hooks/``。systemd 系统级 unit 绝不以
    root 运行用户可写目录中的脚本（H4）；无法确定非 root 用户时跳过 unit 生成。
    脚本顺序固定：先 ``due --bootstrap`` 修账本，再 ``rtc_wake.py`` 出素材。

    #379：已存在且内容不同的钩子文件默认跳过并告警，``--force`` 才覆盖（留 .bak）。
    """
    hooks_dir = workspace / "hooks"
    j = journal if journal is not None else _InstallJournal()
    if run_user is not None:
        if not _valid_systemd_user(run_user):
            print(f"[install] 拒绝非法/root systemd 运行用户 {run_user!r}，跳过 unit 生成", file=sys.stderr)
            user = None
        else:
            user = run_user
    else:
        user = _default_run_user(scripts_dir, workspace)
    generated: list[str] = []
    for dst_name, rel in BOOT_HOOK_TEMPLATES:
        tpl = repo / rel
        if not tpl.is_file():
            print(f"[install] 跳过开机钩子模板缺失：{rel}", file=sys.stderr)
            continue
        dst = hooks_dir / dst_name
        _assert_within(dst, hooks_dir)
        try:
            text = substitute_boot_hook(
                tpl.read_text(encoding="utf-8"),
                scripts_dir,
                workspace,
                user,
                escape=BOOT_HOOK_ESCAPES.get(rel),
            )
        except ValueError as e:
            print(f"[install] 跳过开机钩子 {dst_name}：{e}", file=sys.stderr)
            continue
        if dry_run:
            print(f"[install] 将写入开机钩子 {dst}")
        else:
            state = _write_managed(dst, text, j, force=force, label=f"开机钩子 {dst_name}")
            if state == "created":
                print(f"[install] 已写入开机钩子 {dst_name}")
            elif state == "overwritten":
                print(f"[install] 已覆盖开机钩子 {dst_name}（原内容已备份 .bak）")
            else:
                print(f"[install] 开机钩子 {dst_name}已存在，跳过")
        generated.append(dst_name)
    return generated


def optional_cron_templates(args: argparse.Namespace) -> list[str]:
    """可选汇报 job 的打印模板（只返回文本，永远不执行）。

    默认两条都关闭：不显式加开关就只返回一条提示，不动现有三条 cron。
    早晚各用一套回执 / 兜底窗口，互不覆盖；互斥规则按份各自二选一，但
    `plan` 当前是全局校验，所以早晚必须统一模式（推荐都用 report-fallback）。
    """
    evening = bool(getattr(args, "with_evening_report", False))
    followup = bool(getattr(args, "with_followup", False))
    tz = getattr(args, "tz_offset", DEFAULT_OFFSET)

    if not evening and not followup:
        return ["  默认两条都关闭：加 --with-evening-report / --with-followup 才打印模板。"]

    lines: list[str] = []
    if evening:
        cmd_evening = (
            f'hermes cron create "0 21 * * *" --name rtc-report-evening '
            f"--script rtc_report.py --skill alarm-clock "
            f"--deliver <target> --failure-deliver <target> "
            f"--catch-up off --timezone {tz}"
        )
        lines.extend(
            [
                "  —— 晚报（可选，21:00 agent cron + 21:10 兜底）——",
                f"  {cmd_evening}",
                "  兜底窗口：时刻表配 21:10 的 `brief-evening-fallback`（format: report-fallback）；"
                "与早报 09:10 的 `brief-morning-fallback` 是两套独立窗口 / 回执，互不覆盖。",
                "  晚报投完记 `delivery-record --window report-evening --result ok`；"
                "没回执 21:10 用静态汇报补发。",
                "  互斥（早晚各自一套）：每份汇报只能在 report（due 直接出稿）与 "
                "report-fallback（模型写 + 回执兜底）里二选一；"
                "plan 当前做全局校验，早晚必须统一选同一种（推荐都用 report-fallback），否则拒绝。",
            ]
        )
    if followup:
        cmd_followup = (
            f'hermes cron create "0 17 * * 5" --name rtc-followup '
            f"--script rtc_report.py --skill alarm-clock "
            f"--deliver <target> --failure-deliver <target> "
            f"--catch-up off --timezone {tz}"
        )
        lines.extend(
            [
                "  —— 跟进催办（可选，每周五 17:00；也可复用周一 rtc-plan 的周报，不加 cron）——",
                f"  {cmd_followup}",
                "  素材：tasks.md 的 Today 未完成 + 账本 missed / 未确认；"
                "投完记 `delivery-record --window followup --result ok`。",
                "  复用方案：什么都不加——周一 06:00 的 rtc-plan 已带 📊 上周（…）周报。",
            ]
        )
    lines.append("  这些命令只打印、不执行：和上面三条一样由你手动在网关里跑；判定链路始终零模型。")
    return lines


def run(args: argparse.Namespace) -> int:
    """安装入口：安全拒绝与异常回滚都在这一层兜底（#378 / #379）。"""
    journal = _InstallJournal()
    try:
        return _run_install(args, journal)
    except InstallPathError as e:
        print(f"[install] 拒绝执行：{e}", file=sys.stderr)
        return 3
    except Exception as e:  # noqa: BLE001 - 安装中断必须回滚并给出清晰半装状态
        print(f"[install] 安装中断：{e}", file=sys.stderr)
        failures = journal.rollback()
        if failures:
            print("[install] 自动回滚未完成，请手工恢复以下文件：", file=sys.stderr)
            for item in failures:
                print(f"  - {item}", file=sys.stderr)
        else:
            print("[install] 已按本次落盘清单回滚本次改动（.bak 保留在同目录）。", file=sys.stderr)
        return 1


def _run_install(args: argparse.Namespace, journal: _InstallJournal) -> int:
    repo = Path(__file__).resolve().parent
    code_src = Path(args.code_src) if args.code_src else (repo / "code")
    scripts_dir = Path(args.harness_scripts_dir) if args.harness_scripts_dir else default_scripts_dir()
    skills_dir = Path(args.harness_skills_dir) if args.harness_skills_dir else default_skills_dir()
    workspace = Path(args.workspace)
    dry_run = bool(getattr(args, "dry_run", False))
    force = bool(getattr(args, "force", False))
    no_ics = bool(getattr(args, "no_ics", False))
    no_git = bool(getattr(args, "no_git", False))
    # 落点合法性先于一切写入（#378）：类别、盘根/系统目录/仓库根。
    category = validate_skills_category(getattr(args, "skills_category", "rtc"))
    _validate_install_base(workspace, "--workspace", reject_repo=True)
    _validate_install_base(scripts_dir, "--harness-scripts-dir")
    _validate_install_base(skills_dir, "--harness-skills-dir")

    # --tz-offset 会拼进 shell 命令；只接受 +HH:MM / -HH:MM，避免命令注入。
    tz_offset_arg = getattr(args, "tz_offset", None)
    if tz_offset_arg is not None and _normalized_offset(str(tz_offset_arg)) is None:
        print(
            f"[install] --tz-offset 应为 +HH:MM 或 -HH:MM（最大 ±14:00），收到 {tz_offset_arg!r}",
            file=sys.stderr,
        )
        return 3

    # 时区库不可用就直接拒绝：带病装出来的工作区，时间全是错的且没人知道。
    blocked = ensure_tzdata()
    if blocked:
        print(f"[install] {blocked}", file=sys.stderr)
        return 4

    print(f"[install] repo          = {repo}")
    print(f"[install] code_src       = {code_src}")
    print(f"[install] scripts_dir    = {scripts_dir}")
    print(f"[install] skills_dir     = {skills_dir}")
    print(f"[install] workspace      = {workspace}")

    # 时区：探测给建议，--timezone 显式优先，交互时问一次（--yes 跳过）。
    # --dry-run 从不提问：验收脚本常在真人终端里跑，停下来问时区会把它挂住。
    choice, tz_err = choose_timezone(
        explicit=getattr(args, "timezone", None),
        tz_offset=str(tz_offset_arg) if isinstance(tz_offset_arg, str) else None,
        allow_prompt=bool(getattr(args, "interactive", False))
        and not bool(getattr(args, "yes", False))
        and not dry_run,
    )
    if choice is None:
        print(f"[install] {tz_err}", file=sys.stderr)
        return 4
    tz_name = str(choice["timezone"])
    tz_off = str(choice["tzOffset"])
    tz_source = str(choice["source"])
    source_cn = {"detected": "自动探测", "manual": "手动设定", "default": "默认建议（未能探测）"}
    print(f"[install] 时区          = {tz_name}（UTC{tz_off}，{source_cn.get(tz_source, tz_source)}）")
    if tz_source != "default" and choice.get("note"):
        print(f"[install] 探测来源：{choice['note']}")
    if tz_source == "default":
        print(
            f"[install] ⚠ {choice.get('note') or '无法确定本机时区'}：先按默认建议 {tz_name} 安装；"
            "要别的时区用 --timezone <IANA 名>，改完重跑一次 plan",
            file=sys.stderr,
        )

    if dry_run:
        print("[install] --dry-run：以下动作不会真正写入")

    # 1/5 脚本
    print("\n[install] 1/5 安装入口脚本")
    if not dry_run:
        scripts_dir.mkdir(parents=True, exist_ok=True)
    # 拷贝清单按 code/ 实际 *py 枚举，不再手写：模块会新增，手写清单必然漏
    # （`rtc_ics.py` 就这么漏过一次——装完宿主的 `ics` 命令直接没有）。
    to_copy = sorted(p.name for p in code_src.glob("*.py"))
    for fname in to_copy:
        src = code_src / fname
        if not src.is_file():
            print(f"[install] 跳过（源码缺失）：{src}", file=sys.stderr)
            continue
        dst = scripts_dir / fname
        _assert_within(dst, scripts_dir)
        text = _read_text_exact(src)
        if dry_run:
            print(f"[install] 将拷贝 {src} -> {dst}")
        else:
            state = _write_managed(dst, text, journal, force=force, label=f"宿主脚本 {fname}")
            if state == "created":
                print(f"[install] 已拷贝 {fname}")
            elif state == "overwritten":
                print(f"[install] 已覆盖 {fname}（原内容已备份 .bak）")
            else:
                print(f"[install] 已存在，跳过宿主脚本 {fname}（未覆盖你的修改）")

    # 2/5 技能
    print("\n[install] 2/5 接地技能")
    tpl_root = repo / "skills"
    if tpl_root.is_dir():
        names = install_skills(
            repo, skills_dir, scripts_dir, workspace, dry_run, category, force=force, journal=journal
        )
        print(f"[install] 技能共 {len(names)} 个：{'、'.join(names)}")
    else:
        print(f"[install] 找不到技能模板目录：{tpl_root}", file=sys.stderr)

    # 3/5 工作区骨架
    print("\n[install] 3/5 搭工作区骨架")
    scaffold = scaffold_workspace(
        repo, scripts_dir, workspace, dry_run, force, no_git, tz_name, tz_off, tz_source, journal=journal
    )
    for rel in ("rules/routines.json", "rules/backup.json", "AGENTS.md", "tasks.md", "errors.md"):
        state = scaffold.get(rel, "?")
        label = {
            "created": "已生成",
            "skipped": "已存在，跳过（不动你的数据）",
            "planned": "将生成",
            "overwritten": "已覆盖（--force）",
        }.get(state, state)
        print(f"[install] {rel}: {label}")

    layers_added = ensure_backup_defaults(workspace, dry_run, no_git, journal=journal)
    if layers_added:
        print(f"[install] 已存在的 backup.json 补默认层：{'、'.join(layers_added)}")

    if scaffold.get("rules/backup.json") in ("created", "planned") or layers_added:
        cfg: dict[str, Any] = backup_config_for(workspace, no_git)
        cfg_path = workspace / "rules" / "backup.json"
        if cfg_path.is_file():
            try:
                loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg = loaded
            except (OSError, ValueError):
                pass
        tgts = cfg.get("targets") or []
        every = cfg.get("zipEveryDays", 7)
        keep_n = cfg.get("keep") or BACKUP_KEEP_DEFAULT
        if tgts:
            print(
                f"[install] 本地 zip 冷备目标：{'、'.join(tgts)}"
                f"（每 {every} 天一份，每个盘留最近 {keep_n} 份）"
            )
        else:
            print(
                "[install] 未找到第二块本地盘：本地 zip 暂不启用。"
                "接一块盘后在 rules/backup.json 里的 targets 写上路径即可。"
            )
        git_cfg = cfg.get("git")
        if isinstance(git_cfg, dict) and git_cfg.get("dir"):
            print(f"[install] 默认 Git 主账本：{git_cfg['dir']}（根目录每日提交，未配异地远端）")
        elif no_git:
            print("[install] 默认 Git 主账本：已按要求关闭（--no-git）")
        else:
            print("[install] 默认 Git 主账本：未启用（没有第二块盘或配置为 null）")

    ics_ready = enable_ics_default(workspace, scripts_dir, dry_run, no_ics)
    if ics_ready:
        print("[install] 默认数据层：SQL / history.db 会在首次 plan/due 时自动生成")
    if scaffold.get("rules/routines.json") == "created":
        print(
            "[install] 默认时刻表已就位：起床 08:10、早间 09:00、午间 12:00、晚间 19:00"
            "（用 set-time 改，别手改 JSON）"
        )
    if not dry_run:
        routine_path = workspace / "rules" / "routines.json"
        try:
            summary = timetable_summary(json.loads(routine_path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            summary = None
        if summary and summary["recurring"] == 0:
            print(
                f"[install] ⚠ 时刻表只有一次性提醒（{summary['oneOff']} 条），没有日常窗口："
                "明天不会自动排，先按 rules/routines.json 补回日常窗口",
                file=sys.stderr,
            )

    # 安装留痕：回滚按 state/installed.json 比对，不靠记忆
    write_install_manifest(workspace, install_manifest(scripts_dir, repo), dry_run, journal=journal)

    # 4/5 宿主登记（可选）
    if getattr(args, "with_host", False):
        print("\n[install] 4/5 登记宿主项目")
        register_host_project(workspace, dry_run)
    else:
        print("\n[install] 4/5 宿主项目登记：未要求（加 --with-host 可让验收更顺）")

    # 5/5 自检（可选）
    smoke_rc = None
    if getattr(args, "smoke", False):
        print("\n[install] 5/5 链路自检")
        if dry_run:
            print(f"[install] 将注入 {smoke_target(datetime.now())} 的一次性提醒并等待触发")
        else:
            smoke_rc = run_smoke(scripts_dir, workspace, int(getattr(args, "smoke_wait", SMOKE_DEFAULT_WAIT)))
    else:
        print("\n[install] 5/5 链路自检：未要求（加 --smoke 可当场验证提醒真的会响）")

    # cron 命令
    print(
        "\n[install] 三条 cron（网关运行时执行；或加 --setup-cron 让本脚本执行）：\n"
        "  前两条是确定性链路（不调模型）；第三条是早报的模型生成，"
        "会突破「cron 恒定两条」的既有约束（issue #60 方案 B，需用户批准）。"
    )
    cmd_plan = (
        f'hermes cron create "0 6 * * *" --name rtc-plan --no-agent '
        f"--script rtc_plan.py --deliver <target> --failure-deliver <target> "
        f"--catch-up on --timezone {tz_name}"
    )
    cmd_due = (
        f'hermes cron create "*/5 * * * *" --name rtc-due --no-agent '
        f"--script rtc_due.py --deliver <target> --failure-deliver <target> "
        f"--catch-up off --timezone {tz_name}"
    )
    cmd_report = (
        f'hermes cron create "0 9 * * *" --name rtc-report '
        f"--script rtc_report.py --skill alarm-clock "
        f"--deliver <target> --failure-deliver <target> "
        f"--catch-up off --timezone {tz_name}"
    )
    print(f"  {cmd_plan}")
    print(f"  {cmd_due}")
    print(f"  {cmd_report}")
    print("  说明：<target> 换成你的投递渠道（如微信 iLink bot）；首次部署先 --deliver local 观察两天。")
    print(
        "  早报兜底：时刻表里配 09:10 的 `brief-morning-fallback` 窗口（format: report-fallback），"
        "别再配 09:00 的 format=report 窗口（plan 会拒绝同时启用）。"
        "09:00 模型写完并投递后记一条 `delivery-record --window report --result ok`；"
        "有回执兜底静默，没回执就补发（有文件发文件正文，没文件发静态汇报）。"
    )
    print("\n[install] 可选汇报 job（默认关闭；只打印模板，不擅自建 cron）：")
    for line in optional_cron_templates(args):
        print(line)

    if getattr(args, "setup_cron", False) and not dry_run:
        for cmd in (cmd_plan, cmd_due, cmd_report):
            if "<target>" in cmd:
                print(
                    "[install] 跳过含 <target> 占位的命令：先把投递目标替换成真实渠道，再手动执行",
                    file=sys.stderr,
                )
                continue
            print(f"[install] 执行：{cmd}")
            rc = subprocess.run(cmd, shell=True).returncode
            if rc != 0:
                print(f"[install] 命令返回 {rc}，请检查网关与权限", file=sys.stderr)

    # 6/6 开机唤醒钩子（可选，issue #104）
    if getattr(args, "boot_hook", False):
        print("\n[install] 6/6 生成开机唤醒钩子")
        install_boot_hook(
            repo,
            scripts_dir,
            workspace,
            dry_run,
            getattr(args, "boot_hook_user", None),
            force=force,
            journal=journal,
        )
        print("  顺序：先 due --bootstrap 修账本，再 rtc_wake.py 出恢复素材；")
        print("  真正拉起模型、写宿主执行记录由宿主完成（见 docs/boot-wake.md）。")
    else:
        print("\n[install] 6/6 开机唤醒钩子：未要求（加 --boot-hook 生成）")

    if smoke_rc == 1:
        return 1
    if smoke_rc == 2:
        return 1
    return 0


def main() -> int:
    _ensure_utf8_stdio()
    ap = argparse.ArgumentParser(description="Rules_Todo_Cron 安装接地器")
    ap.add_argument("--workspace", required=True, help="RTC 工作区目录（rules/routines.json 将在此）")
    ap.add_argument(
        "--harness-scripts-dir", default=None, help="Harness 的 scripts 目录（默认 ~/.hermes/scripts）"
    )
    ap.add_argument(
        "--harness-skills-dir", default=None, help="Harness 的 skills 目录（默认 ~/.hermes/skills）"
    )
    ap.add_argument(
        "--skills-category",
        default="rtc",
        help="技能写在 skills/<类别>/<技能>/ 下的类别名；宿主按父目录识别，默认 rtc；传空串则平铺",
    )
    ap.add_argument("--code-src", default=None, help="源码 code/ 目录（默认脚本所在仓库的 code/）")
    ap.add_argument(
        "--timezone",
        default=None,
        help="IANA 时区名（如 Asia/Shanghai）；不给就探测本机时区并请你确认",
    )
    ap.add_argument(
        "--tz-offset",
        default=None,
        help="旧格式固定偏移 +HH:MM（仅作 tzOffset 兼容字段；默认按所选时区算）",
    )
    ap.add_argument(
        "--yes",
        "--non-interactive",
        dest="yes",
        action="store_true",
        help="不问时区：直接采用探测值（探测不到则采用默认建议），CI / 宿主里用",
    )
    ap.add_argument("--dry-run", action="store_true", help="只打印，不写文件")
    ap.add_argument(
        "--force",
        action="store_true",
        help="覆盖已存在的工作区文件、宿主脚本与技能（覆盖前留 .bak，慎用）",
    )
    ap.add_argument("--no-ics", action="store_true", help="不默认迁移 calendar/*.ics（只保留旧账本）")
    ap.add_argument("--no-git", action="store_true", help="不默认配置本地 Git 镜像")
    ap.add_argument("--with-host", action="store_true", help="把工作区登记成宿主项目（当前支持 Hermes）")
    ap.add_argument("--smoke", action="store_true", help="注入一条两分钟后的提醒并确认它真的触发了")
    ap.add_argument(
        "--smoke-wait",
        type=int,
        default=SMOKE_DEFAULT_WAIT,
        help=f"自检最多等多少秒（默认 {SMOKE_DEFAULT_WAIT}）",
    )
    ap.add_argument("--setup-cron", action="store_true", help="尝试执行 hermes cron create（需网关在跑）")
    ap.add_argument(
        "--boot-hook",
        action="store_true",
        help="生成开机/登录唤醒钩子生成物（启动脚本 + 注册命令文本），默认关，不改既有安装行为",
    )
    ap.add_argument(
        "--boot-hook-user",
        default=None,
        help="systemd unit 的 User= 运行用户（默认当前非 root 用户；禁止 root，也兼容 systemctl --user）",
    )
    ap.add_argument(
        "--with-evening-report",
        action="store_true",
        help="额外打印 21:00 晚报 job 模板（默认关闭，只打印不建 cron）",
    )
    ap.add_argument(
        "--with-followup",
        action="store_true",
        help="额外打印周五 17:00 跟进催办 job 模板（默认关闭，只打印不建 cron）",
    )
    args = ap.parse_args()
    # 交互提问只在真人终端里发生：管道 / CI / 宿主调用一律不阻塞。
    args.interactive = sys.stdin.isatty()
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
