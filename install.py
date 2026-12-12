#!/usr/bin/env python3
"""Rules_Todo_Cron 安装接地器（install grounding）。

把 Rules_Todo_Cron 接到一个 Harness（如 Nous Hermes Agent）上，让模型从安装起就拿到
"真实路径 + 命令接口"，而不是去猜该改哪个文件、或手改 JSON。

用户视角只有一条命令：装完之后，两分钟内会在他的渠道里收到一条测试提醒。

职责（按 run() 里的五个步骤）：
  1. 把 code/rtc.py 与三个入口脚本拷进 Harness 的 scripts 目录（覆盖，幂等）；
  2. 把仓库里所有技能的 {{...}} 占位符填死，写进 Harness 的 skills 目录；
  3. 搭工作区骨架：routines.json / AGENTS.md / tasks.md / errors.md
     —— **已存在的文件一律不覆盖**（除非 --force），因为那是用户的真实数据；
  4. （可选 --with-host）把工作区登记成本宿主的一个项目，避免会话在别处找文件；
  5. （可选 --smoke）注入一条两分钟后的一次性提醒，轮询确认它真的触发了。

用法：
  python install.py --workspace C:/path/to/rtc-workspace [--smoke] [--with-host]
                   [--harness-scripts-dir DIR] [--harness-skills-dir DIR]
                   [--code-src DIR] [--tz-offset "+08:00"]
                   [--dry-run] [--force] [--setup-cron] [--no-ics] [--no-git]
                   [--with-evening-report] [--with-followup]

说明：
  - 本脚本只用标准库，跨平台。
  - 默认就开三层：本地多盘 zip 冷备（默认每 7 天）、本地 Git 主账本（有第二块盘时）、
    calendar/*.ics；首次 plan/due 时自动写 history.db / metrics.db。没有异地 Git 远端时
    只本地提交，不会假装推送；要异地备份再往 rules/backup.json 的 git.remotes 里加地址。
  - --no-ics / --no-git 可显式关掉对应默认层。
  - --dry-run 只打印将要做什么，不写任何文件。
  - 装完写 <workspace>/state/installed.json（version / tzdata / installedAt / harness），
    回滚时按它比对到当时的版本，不靠记忆；重复安装幂等覆盖，写失败只告警不挡安装。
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
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from importlib import metadata
from pathlib import Path
from typing import Any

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


def substitute_skill(template: str, code_dir: Path, workspace: Path) -> str:
    """替换路径占位符，产出「可直接照着跑」的现场文本（不留混斜线）。"""
    values = _placeholders_for(code_dir, workspace)
    # 先替「占位符 + 斜杠」，再替裸占位符——否则 `{{X}}/sub` 会变成 `dir/sub`
    for key, val in values.items():
        template = template.replace(key + "/", val.rstrip("/") + os.sep)
    for key, val in values.items():
        template = template.replace(key, val)
    return _normalize_separators(template, list(values.values()))


def remaining_placeholders(text: str) -> list[str]:
    """还剩哪些 ``{{XXX}}``。

    路径类占位符已由本脚本填死；剩下的都是 `docs/contributing.md` 里「由部署 / 用户
    决定」的填充项（时区、作息时刻、项目名……），安装器不猜，只提示。
    """
    return sorted(set(re.findall(r"\{\{[A-Z][A-Z0-9_]*\}\}", text)))


def install_skills(
    repo: Path, skills_dir: Path, scripts_dir: Path, workspace: Path, dry_run: bool, category: str = "rtc"
) -> list[str]:
    """把仓库里**所有**带 SKILL.md 的技能接地后写进 Harness。

    只装 alarm-clock 是不够的：daily-routine / daily-task-prep / daily-task-manager /
    deletion-gate 同样引用真实路径，漏装等于让模型手上只有一份能用的说明书。

    目录形状必须是 ``<skills>/<category>/<skill>/SKILL.md``：Hermes 按**父目录**识别
    技能归属（现有技能全都长成 ``productivity/pdf/SKILL.md``）。以前平铺写
    ``<skills>/<skill>/SKILL.md``，文件都在，宿主却看不见——这就是 D-01。
    """
    installed = []
    for tpl in sorted((repo / "skills").glob("*/SKILL.md")):
        name = tpl.parent.name
        text = substitute_skill(tpl.read_text(encoding="utf-8"), scripts_dir, workspace)
        leftovers = remaining_placeholders(text)
        dst = (skills_dir / category / name / "SKILL.md") if category else (skills_dir / name / "SKILL.md")
        if dry_run:
            print(f"[install] 将写入技能 {dst}")
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(text, encoding="utf-8")
            print(f"[install] 已写入技能 {category + '/' if category else ''}{name}")
        if leftovers:
            shown = "、".join(leftovers[:3])
            more = f" 等 {len(leftovers)} 处" if len(leftovers) > 3 else ""
            print(f"[install] 提示：{name} 有需按你作息填的占位符：{shown}{more}（装完再改，不影响提醒本身）")
        installed.append(name)
    return installed


def default_routine() -> dict[str, Any]:
    """开箱默认时刻表。**不是空白模板**——装完就能响，用户第一分钟能看到效果。"""
    return copy.deepcopy(DEFAULT_ROUTINE)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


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


def write_install_manifest(workspace: Path, manifest: dict[str, Any], dry_run: bool) -> Path | None:
    """写 ``<workspace>/state/installed.json``：重复安装幂等覆盖，写失败不挡安装。"""
    path = workspace / INSTALL_MANIFEST_REL
    body = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    if dry_run:
        print(f"[install] 将写入安装留痕 {path}：{json.dumps(manifest, ensure_ascii=False)}")
        return None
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


def ensure_backup_defaults(workspace: Path, dry_run: bool, no_git: bool = False) -> list[str]:
    """给已存在的 backup.json 补默认层，不覆盖用户已经写过的值。

    老安装器生成的配置没有 `git` 段；重装时如果只「跳过已存在」，Git 层永远
    不会自动打开。这里只补缺失键，用户写过的 targets / remotes / keep 一律不动
    （缺 `keep` 时补 14；已写成 30 的是用户值，要改只能 `--force` 重写配置）。
    """
    path = workspace / "rules" / "backup.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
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
) -> dict[str, str]:
    """搭工作区骨架。已存在的**用户文件**一律不覆盖（除非 force）。

    返回 {相对路径: "created" | "skipped" | "planned" | "overwritten"}，供打印与测试。

    为什么不能覆盖：`routines.json` / `tasks.md` / `AGENTS.md` 里是用户自己的
    作息与承诺，重装一次把它们清空，等于把用户的日程丢了——比装不上更糟。
    """
    files = {
        "rules/routines.json": json.dumps(default_routine(), ensure_ascii=False, indent=2) + "\n",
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

    result = {}
    for rel, text in files.items():
        dest = workspace / rel
        if dest.exists() and not force:
            result[rel] = "skipped"
            continue
        if dry_run:
            result[rel] = "planned"
            continue
        existed = dest.exists()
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
            "自检会绿，但明天不会自动排；先把日常窗口补回 rules/routines.md"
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
    repo = Path(__file__).resolve().parent
    code_src = Path(args.code_src) if args.code_src else (repo / "code")
    scripts_dir = Path(args.harness_scripts_dir) if args.harness_scripts_dir else default_scripts_dir()
    skills_dir = Path(args.harness_skills_dir) if args.harness_skills_dir else default_skills_dir()
    workspace = Path(args.workspace)
    dry_run = bool(getattr(args, "dry_run", False))
    force = bool(getattr(args, "force", False))
    no_ics = bool(getattr(args, "no_ics", False))
    no_git = bool(getattr(args, "no_git", False))

    # --tz-offset 会拼进 shell 命令；只接受 +HH:MM / -HH:MM，避免命令注入。
    tz_match = re.fullmatch(r"([+-])(\d{2}):(\d{2})", str(args.tz_offset))
    if tz_match:
        tz_hour, tz_minute = int(tz_match.group(2)), int(tz_match.group(3))
    else:
        tz_hour = tz_minute = -1
    if not tz_match or tz_hour > 14 or tz_minute > 59 or (tz_hour == 14 and tz_minute):
        print(
            f"[install] --tz-offset 应为 +HH:MM 或 -HH:MM（最大 ±14:00），收到 {args.tz_offset!r}",
            file=sys.stderr,
        )
        return 3

    print(f"[install] repo          = {repo}")
    print(f"[install] code_src       = {code_src}")
    print(f"[install] scripts_dir    = {scripts_dir}")
    print(f"[install] skills_dir     = {skills_dir}")
    print(f"[install] workspace      = {workspace}")

    if dry_run:
        print("[install] --dry-run：以下动作不会真正写入")

    # 1/5 脚本
    print("\n[install] 1/5 安装入口脚本")
    if not dry_run:
        scripts_dir.mkdir(parents=True, exist_ok=True)
    # 拷贝清单按 code/ 实际 *py 枚举，不再手写：模块会新增，手写清单必然漏
    # （`rtc_ics.py` 就这么漏过一次——装完宿主的 `ics` 命令直接没有）。`metrics.mjs`
    # 是可选旁路统计，不是 .py 但同样必须拷，否则技能里的 node 调用摸空。
    to_copy = sorted(p.name for p in code_src.glob("*.py")) + ["metrics.mjs"]
    for fname in to_copy:
        src = code_src / fname
        if not src.is_file():
            print(f"[install] 跳过（源码缺失）：{src}", file=sys.stderr)
            continue
        dst = scripts_dir / fname
        if dry_run:
            print(f"[install] 将拷贝 {src} -> {dst}")
        else:
            shutil.copyfile(src, dst)
            print(f"[install] 已拷贝 {fname}")

    # 2/5 技能
    print("\n[install] 2/5 接地技能")
    tpl_root = repo / "skills"
    if tpl_root.is_dir():
        names = install_skills(
            repo, skills_dir, scripts_dir, workspace, dry_run, str(getattr(args, "skills_category", "rtc"))
        )
        print(f"[install] 技能共 {len(names)} 个：{'、'.join(names)}")
    else:
        print(f"[install] 找不到技能模板目录：{tpl_root}", file=sys.stderr)

    # 3/5 工作区骨架
    print("\n[install] 3/5 搭工作区骨架")
    scaffold = scaffold_workspace(repo, scripts_dir, workspace, dry_run, force, no_git)
    for rel in ("rules/routines.json", "rules/backup.json", "AGENTS.md", "tasks.md", "errors.md"):
        state = scaffold.get(rel, "?")
        label = {
            "created": "已生成",
            "skipped": "已存在，跳过（不动你的数据）",
            "planned": "将生成",
            "overwritten": "已覆盖（--force）",
        }.get(state, state)
        print(f"[install] {rel}: {label}")

    layers_added = ensure_backup_defaults(workspace, dry_run, no_git)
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
                "明天不会自动排，先按 rules/routines.md 补回日常窗口",
                file=sys.stderr,
            )

    # 安装留痕：回滚按 state/installed.json 比对，不靠记忆
    write_install_manifest(workspace, install_manifest(scripts_dir, repo), dry_run)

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
        f"--catch-up on --timezone {args.tz_offset}"
    )
    cmd_due = (
        f'hermes cron create "*/5 * * * *" --name rtc-due --no-agent '
        f"--script rtc_due.py --deliver <target> --failure-deliver <target> "
        f"--catch-up off --timezone {args.tz_offset}"
    )
    cmd_report = (
        f'hermes cron create "0 9 * * *" --name rtc-report '
        f"--script rtc_report.py --skill alarm-clock "
        f"--deliver <target> --failure-deliver <target> "
        f"--catch-up off --timezone {args.tz_offset}"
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
    ap.add_argument("--tz-offset", default=DEFAULT_OFFSET, help="工作区时区偏移，默认 +08:00")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不写文件")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的工作区文件（会丢用户数据，慎用）")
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
        "--with-evening-report",
        action="store_true",
        help="额外打印 21:00 晚报 job 模板（默认关闭，只打印不建 cron）",
    )
    ap.add_argument(
        "--with-followup",
        action="store_true",
        help="额外打印周五 17:00 跟进催办 job 模板（默认关闭，只打印不建 cron）",
    )
    return run(ap.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
