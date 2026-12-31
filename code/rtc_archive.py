"""多盘本地备份与 git 主账本。

Git：把当前档案同步到仓库根目录，每天 commit 只记录真实变化，推送到私有远端。
zip：默认每 7 天打一份完整冷备，防止 Git 仓库本身坏掉；手动 backup 随时可打。
被 core 的 plan / main 调用。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Iterator
from datetime import date, datetime
from functools import partial
from pathlib import Path
from typing import Any

import rtc_clock
import rtc_core as core

# ---------------------------------------------------------------- 多盘本地备份
# 每日快照是永久档案，但只存在一块盘上——那块盘坏了，一年后什么都查不到。
# 这里每天把它们压成一个 zip 写到另外的本地盘（不写源盘，同盘不算备份），
# 按天数滚动删除；成功时完全静默，失败才说话。

BACKUP_CFG = "rules/backup.json"

# git.remotes 允许完整 URL；推送失败的报错里不能把 user:token@host 原样带回 stderr。
# 用户名可为空（`https://:<TOKEN>@host`），大小写不敏感；query 里的令牌参数也要抹掉。
_URL_SECRET_RE = re.compile(r"(https?://)([^/@\s:]*):([^/@\s]+)@", re.IGNORECASE)
_QUERY_SECRET_RE = re.compile(r"(?i)([?&](?:access_token|private_token|token|password)=)[^&\s\"'<>]+")


def _redact_remote(text: str) -> str:
    """抹掉 URL 内嵌的用户名密码/令牌与 query 令牌，避免 stderr/投递渠道泄露。"""
    out = _URL_SECRET_RE.sub(r"\1\2:***@", str(text or ""))
    return _QUERY_SECRET_RE.sub(r"\1***", out)


BACKUP_MARK = "state/.backup-last.json"

BACKUP_GLOB = "RTC-*.zip"
BACKUP_PREFIX = "RTC"

BACKUP_KEEP = 14

# zip 现在只是冷备：Git 每天记变更，zip 默认每 7 天打一份完整的“傻瓜恢复包”。
# 0 表示不在每日 plan 里自动打 zip，只保留手动 `backup`。
BACKUP_ZIP_EVERY_DAYS = 7

# Git 主账本在仓库根目录维护这些路径；`archive/日期/` 是旧版历史，不再新增，
# 也不在这里的清理范围内，避免切换布局时把旧快照删掉。
GIT_MANAGED_FILES = ("AGENTS.md", "tasks.md")
GIT_MANAGED_ROOTS = ("rules", "state", "calendar")

BACKUP_FILES = (
    "rules/routines.json",
    "rules/backup.json",
    "state/alarms.json",
    "state/routine-seal.json",
    "state/metrics.sql",
    "state/metrics.db",
    "state/audit.jsonl",
    # 审计轮转分片同样是不可替代的历史：按 glob 收进 zip / Git / 远端同步（#367）。
    "state/archive/audit-*.jsonl.gz",
    "state/time-read.jsonl",
    "state/delivery.log",
    "state/events.json",
    "state/jscalendar.json",
    "AGENTS.md",
    "tasks.md",
)

# history.db / tasks.db 跑在 WAL 模式，不能直接 `zip.write(主文件)`：已提交但还没
# checkpoint 的事务留在 `*-wal` 里，只收主文件会悄悄丢掉最近一段。rtc.db 用
# DELETE journal，同样走 SQLite backup API 做一致性快照，见 `_snapshot_sqlite()`。
SQLITE_ARCHIVE = ("state/history.db", "state/tasks.db", "state/rtc.db")
# 唯一真相禁止静默退化为裸文件复制（#368）；派生库降级时要留告警。
UNIQUE_SQLITE_REL = "state/rtc.db"

# state/backups 只认程序自己写的三类；模型/人随手 cp 的 routines.<时间>.json 不进归档
BACKUP_ROUTINE_PATTERNS = (
    "routines.program-last.json",
    "routines.handedit-*.json",
    "routines.corrupt-*.json",
)
# tasks.md 的底稿：同样只认程序写的（tasks.<时间戳>.md）
TASKS_BACKUP_PATTERN = "tasks.*.md"


def backup_config() -> tuple[list[Path], int]:
    """只认 rules/backup.json —— 不自己扫盘。


    自动扫盘会在别人的机器上悄悄往不认识的盘写文件；测试也会因此污染真实磁盘。
    目标盘由安装器（install.py）一次性写好，用户随时可改。
    """
    cfg = core.WORKSPACE / BACKUP_CFG
    targets: list[Path] = []
    keep = BACKUP_KEEP
    if cfg.exists():
        try:
            data = core.load_json(cfg)
            if isinstance(data, dict):
                raw = data.get("targets") or []
                if isinstance(raw, list):
                    targets = [Path(str(t)) for t in raw if str(t).strip()]
                # 可选异地层：cloud / nas 是单个路径（本地挂载点），填了才加。
                # 不绑定厂商——云盘/NAS 在你机器上就是个目录，主流程一视同仁。
                for layer in ("cloud", "nas"):
                    val = data.get(layer)
                    if isinstance(val, str) and val.strip():
                        p = Path(val.strip())
                        if p not in targets:
                            targets.append(p)
                if isinstance(data.get("keep"), int) and data["keep"] > 0:
                    keep = int(data["keep"])
        except (core.Validation, ValueError, TypeError, OSError):
            pass
    return targets, keep


def zip_every_days() -> int:
    """zip 冷备间隔天数；默认 7 天，0 表示只允许手动 backup。"""
    cfg = core.WORKSPACE / BACKUP_CFG
    if cfg.exists():
        try:
            data = core.load_json(cfg)
            if isinstance(data, dict):
                raw = data.get("zipEveryDays")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                    return raw
        except (core.Validation, ValueError, TypeError, OSError):
            pass
    return BACKUP_ZIP_EVERY_DAYS


def zip_prefix() -> str:
    """zip 文件名前缀；默认 ``RTC``，可用 ``zipPrefix`` 改成仓库名。

    前缀只影响本地冷备的显示名，不影响归档内容。挡掉路径分隔符和 Windows
    文件名非法字符，避免配置写错时把文件写到别的目录，或生成打不开的名字。
    """
    cfg = core.WORKSPACE / BACKUP_CFG
    if cfg.exists():
        try:
            data = core.load_json(cfg)
            if isinstance(data, dict):
                raw = data.get("zipPrefix")
                if isinstance(raw, str):
                    prefix = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", raw.strip()).strip(" .")
                    if prefix:
                        return prefix
        except (core.Validation, ValueError, TypeError, OSError):
            pass
    return BACKUP_PREFIX


def _zip_globs(prefix: str | None = None) -> list[str]:
    """当前前缀的 glob；顺带认识旧版 ``RTC-`` 文件，升级后旧包还能滚动清理。"""
    current = prefix or zip_prefix()
    globs = [f"{current}-*.zip"]
    if current != BACKUP_PREFIX:
        globs.append(BACKUP_GLOB)
    return globs


def _zip_day(path: Path, prefix: str | None = None) -> date | None:
    """从 ``<前缀>-YYYYMMDD.zip`` 解析日期；旧版 ``RTC-`` 也认。"""
    prefixes = list(dict.fromkeys([prefix or zip_prefix(), BACKUP_PREFIX]))
    for p in prefixes:
        head = p + "-"
        if not path.stem.startswith(head):
            continue
        raw = path.stem[len(head) :]
        if len(raw) != 8 or not raw.isdigit():
            return None
        try:
            return date(int(raw[:4]), int(raw[4:6]), int(raw[6:]))
        except ValueError:
            return None
    return None


def zip_due(targets: list[Path], today: date, every_days: int) -> bool:
    """今天要不要打 zip。

    多盘必须同步：只要有一盘缺今天的包，就补一次；全都已有今天包才跳过。
    都没有今天的包时，看最近一份有多老，到了间隔才打。
    """
    if not targets or every_days <= 0:
        return False
    stamp = today.strftime("%Y%m%d")
    prefix = zip_prefix()
    today_exists = [
        (target / f"{prefix}-{stamp}.zip").exists() or (target / f"{BACKUP_PREFIX}-{stamp}.zip").exists()
        for target in targets
    ]
    if any(today_exists):
        return not all(today_exists)
    latest: date | None = None
    for target in targets:
        try:
            for pattern in _zip_globs(prefix):
                for path in target.glob(pattern):
                    day = _zip_day(path, prefix)
                    if day is not None and (latest is None or day > latest):
                        latest = day
        except OSError:
            continue
    if latest is None:
        return True
    return (today - latest).days >= every_days


def snapshot_tasks(keep: int | None = None) -> Path | None:
    """给任务导出视图留一份底稿；内容没变就什么都不做。

    导出视图在只读缓存 `state/export/tasks.md`（#384；任务真相仍在库）；这里留的底稿
    只是冷备一份导出件，视图本身只读、由 `rtc tasks export` 重写。
    """
    src = core.WORKSPACE / "state" / "export" / "tasks.md"
    if not src.is_file():
        return None
    content = src.read_bytes()
    backups = core.WORKSPACE / "state" / "backups"
    existing = sorted(backups.glob("tasks.*.md"))
    if existing and existing[-1].read_bytes() == content:
        return None
    backups.mkdir(parents=True, exist_ok=True)
    stamp = rtc_clock.utcnow().astimezone().strftime("%Y%m%d-%H%M%S")
    path = backups / f"tasks.{stamp}.md"
    n = 2
    while path.exists():  # 同一秒里改两次：加序号，别覆盖上一份
        path = backups / f"tasks.{stamp}-{n}.md"
        n += 1
    path.write_bytes(content)
    if keep is None:
        _, keep = backup_config()
    for old in sorted(backups.glob("tasks.*.md"))[:-keep] if keep > 0 else []:
        with contextlib.suppress(OSError):
            old.unlink()
    prune_state_backups(keep=keep)
    return path


def prune_state_backups(*, keep: int | None = None) -> list[Path]:
    """按保留份数清理 state/backups 的 handedit/corrupt 底稿（#255）；tasks 底稿由 snapshot_tasks 管。"""
    if keep is None:
        _, keep = backup_config()
    if keep <= 0:
        return []
    backups = core.WORKSPACE / "state" / "backups"
    if not backups.is_dir():
        return []
    removed: list[Path] = []
    for pattern in ("routines.handedit-*.json", "routines.corrupt-*.json"):
        files = sorted(backups.glob(pattern), key=lambda p: p.name)
        for old in files[:-keep]:
            with contextlib.suppress(OSError):
                old.unlink()
                removed.append(old)
    return removed


def cleanup_stale_temps(max_age_hours: float = 24.0) -> list[Path]:
    """清理工作区里超过 24 小时的 *.tmp 残留（#255）；只碰普通文件，不动 .git。"""
    ws = core.WORKSPACE
    cutoff = time.time() - max_age_hours * 3600
    removed: list[Path] = []
    dirs = [ws, ws / "state", ws / "state" / "schedule", ws / "rules", ws / "calendar"]
    for base in dirs:
        if not base.is_dir():
            continue
        try:
            entries = list(base.iterdir())
        except OSError:
            continue
        for p in entries:
            if not p.name.endswith(".tmp") or not p.is_file():
                continue
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
                    removed.append(p)
            except OSError:
                continue
    return removed


def cmd_touch_tasks(args: argparse.Namespace) -> int:
    path = snapshot_tasks()
    if path is None:
        print("tasks: 没有导出视图 state/export/tasks.md，或内容和上一份底稿一样——不留新底稿")
        return 0
    print(f"tasks: 已留底稿 state/backups/{path.name}")
    return 0


# archive_members() 临界区内的派生库降级告警；调用方在 with 块内用 snapshot_warnings() 读取。
_SNAPSHOT_WARNINGS: list[str] = []


def snapshot_warnings() -> list[str]:
    """最近一次 archive_members() 中派生库快照降级等告警。"""
    return list(_SNAPSHOT_WARNINGS)


def _snapshot_sqlite(src: Path, dst: Path) -> None:
    """用 SQLite backup API 做一致性快照。

    `history.db` 是 WAL 模式：直接复制主文件会漏掉还在 `-wal` 里的已提交事务。
    `backup()` 在读事务里把「主库 + 当前 WAL 视图」写进新库，恢复时不需要
    再带着 `-wal` / `-shm` 两个尾巴。

    唯一真相 ``state/rtc.db`` 失败直接抛 ``sqlite3.Error``（禁止裸复制降级，#368）；
    仅派生库失败时退化为原样复制并在 ``_SNAPSHOT_WARNINGS`` 留告警。
    """
    is_unique = (core.WORKSPACE / UNIQUE_SQLITE_REL).resolve() == src.resolve()
    try:
        source = sqlite3.connect(f"{src.resolve().as_uri()}?mode=ro", uri=True, timeout=10.0)
        try:
            target = sqlite3.connect(dst)
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()
    except sqlite3.Error as e:
        if is_unique:
            raise sqlite3.Error(
                f"{UNIQUE_SQLITE_REL} SQLite 一致性快照失败（{type(e).__name__}: {e}）"
            ) from e
        shutil.copyfile(src, dst)
        _SNAPSHOT_WARNINGS.append(
            f"{src.name} SQLite 快照失败（{type(e).__name__}: {e}），已退化为裸文件复制，"
            "可能缺少 -wal 中尚未 checkpoint 的事务（该库为派生索引，可重建）"
        )


def _regular_members() -> list[tuple[Path, str]]:
    """白名单里能直接复制的文件 + 目录型档案。"""
    members: list[tuple[Path, str]] = []
    for rel in BACKUP_FILES:
        if "*" in rel:
            for p in sorted(core.WORKSPACE.glob(rel)):
                if p.is_file() and not p.is_symlink():
                    members.append((p, p.relative_to(core.WORKSPACE).as_posix()))
            continue
        p = core.WORKSPACE / rel
        if p.is_file():
            members.append((p, rel))
    schedule = core.WORKSPACE / "state" / "schedule"
    if schedule.is_dir():
        for f in sorted(schedule.glob("*.json")):
            members.append((f, f"state/schedule/{f.name}"))
    # L2 事件台账：calendar/<YYYY>.ics 是真相，不能只备份派生索引。
    calendar = core.WORKSPACE / "calendar"
    if calendar.is_dir():
        for f in sorted(calendar.rglob("*.ics")):
            members.append((f, f.relative_to(core.WORKSPACE).as_posix()))
    backups = core.WORKSPACE / "state" / "backups"
    if backups.is_dir():
        seen: set[Path] = set()
        for pat in BACKUP_ROUTINE_PATTERNS + (TASKS_BACKUP_PATTERN,):
            for f in sorted(backups.glob(pat)):
                if f in seen:
                    continue
                seen.add(f)
                members.append((f, f"state/backups/{f.name}"))
    return members


@contextlib.contextmanager
def archive_members() -> Iterator[list[tuple[Path, str]]]:
    """归档要带哪些文件；`with` 块结束前，SQLite 快照一直有效。

    `state/backups` 只认程序自己写的那三类（底稿 / 手改证据 / 坏件），
    模型或人随手 `cp` 出来的 `routines.<时间>.json` 不进归档——否则翻历史时
    会看到两份 routines，一份 10 个窗口一份 7 个，没人分得清哪份是真的。
    """
    _SNAPSHOT_WARNINGS.clear()
    members = _regular_members()
    with tempfile.TemporaryDirectory(prefix="rtc-archive-") as tmp:
        for rel in SQLITE_ARCHIVE:
            src = core.WORKSPACE / rel
            if not src.is_file():
                continue
            snap = Path(tmp) / Path(rel).name
            try:
                _snapshot_sqlite(src, snap)
            except sqlite3.Error as e:
                raise sqlite3.Error(f"{rel} 一致性快照失败：{e}") from e
            members.append((snap, rel))
        yield members


def backup_now(targets: list[Path], keep: int, day: str) -> tuple[list[Path], list[Path], list[str]]:
    """把工作区档案压成一份 zip 写到每个目标盘。

    返回（本次新写的, 今天已经在那儿、沿用的, 错误列表）。
    两类分开报：沿用的那一份可能是别人写进来的，说成"刚写好"就是在骗用户。
    唯一真相 rtc.db 的 SQLite 快照失败时直接放弃本轮 zip 并清理半成品（#368）。
    """
    written: list[Path] = []
    existing: list[Path] = []
    errors: list[str] = []
    prefix = zip_prefix()
    try:
        with archive_members() as members:
            errors.extend(snapshot_warnings())
            if not members:
                return [], [], [*errors, "工作区里没有可备份的档案（还没生成过数据？）"]

            for t in targets:
                dst = t / f"{prefix}-{day.replace('-', '')}.zip"
                if dst.exists():
                    existing.append(dst)
                    continue
                tmp = ""
                try:
                    t.mkdir(parents=True, exist_ok=True)
                    fd, tmp = tempfile.mkstemp(dir=str(t), prefix=f".{dst.name}.", suffix=".tmp")
                    os.close(fd)
                    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
                        for src, arc in members:
                            z.write(src, arc)
                    with zipfile.ZipFile(tmp) as z:  # 回读，让 zip 自己验 CRC
                        if z.testzip() is not None:
                            raise OSError(f"回读校验失败：{dst}")
                        if len(z.namelist()) != len(members):
                            raise OSError(f"条目数不符：{len(z.namelist())}/{len(members)}")
                    core._wait_out_sharing(partial(os.replace, tmp, dst))
                    written.append(dst)
                except (OSError, ValueError) as e:
                    errors.append(f"{t} 写入失败：{e}")
                    try:
                        if tmp and os.path.exists(tmp):
                            os.unlink(tmp)
                    except OSError:
                        pass
                    continue
    except (OSError, ValueError, sqlite3.Error) as e:
        # 快照阶段失败：不产生任何 zip，清掉可能残留的半成品 tmp（含 mkstemp 随机名）。
        errors.append(f"SQLite 一致性快照失败（放弃本次冷备）：{e}")
        for t in targets:
            try:
                for pattern in (
                    f".{prefix}-{day.replace('-', '')}.zip.*.tmp",
                    f"{prefix}-{day.replace('-', '')}.zip.tmp",
                ):
                    for stale in t.glob(pattern):
                        with contextlib.suppress(OSError):
                            stale.unlink()
            except OSError:
                pass
        return [], [], errors

    # 每个目标盘只留最近 keep 份（新旧前缀合并计数）。
    # 排序按文件名里的日期、**不按字符串**：改过 zipPrefix 之后盘里会同时有
    # `RTC-*` 与 `<新前缀>-*`，字符串序会把整组前缀排到前面，prune 就可能删掉
    # 比它新的包。当天的包一律不删——那是今天唯一的冷备。
    today_day = _zip_day(Path(f"{prefix}-{day.replace('-', '')}.zip"), prefix) or date.min
    for t in targets:
        if keep <= 0:
            continue
        try:
            globbed = {path for pattern in _zip_globs(prefix) for path in t.glob(pattern)}
            ordered = sorted(globbed, key=lambda p: (_zip_day(p, prefix) or date.min, p.name))
            for old in ordered[:-keep]:
                if (_zip_day(old, prefix) or date.min) >= today_day:
                    continue
                old.unlink()
        except OSError:
            pass
    return written, existing, errors


def record_mark(
    day: str,
    at: datetime,
    written: int,
    git: bool | None,
    errors: list[str],
    *,
    git_remote: bool | None = None,
    zip: str | None = None,
) -> None:
    """把「这次备份到底做了什么」落到 state/.backup-last.json。

    status 那一行读的就是这里，所以**手动 backup 也必须写**——否则用户 15:09 跑完，
    status 还在报凌晨那次，等于告诉他"没跑过"。
    `git` 用 None 表示"这一趟没碰 git"，和"推了但失败"要分开。
    `git_remote` 用 False 表示"只提交到本地镜像，没配远端"；None 兼容老记录。
    `zip` 记录本轮 zip 状态：written / skipped / none / failed；老记录没有这个键。
    """
    mark = core.WORKSPACE / BACKUP_MARK
    payload: dict[str, Any] = {
        "date": day,
        "at": at.isoformat(timespec="seconds"),
        "written": written,
        "git": git,
        "gitRemote": git_remote,
        "errors": errors,
    }
    if zip is not None:
        payload["zip"] = zip
    try:
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text(
            json.dumps(payload, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass


def daily_backup(now: datetime) -> list[str]:
    """每天跑一次（由 plan 调）：Git 主账本每日提交，zip 按间隔做冷备。

    Git 负责“每天改了哪几行”，zip 负责“Git 坏了也能解开恢复”；zip 默认 7 天
    一份，成功静默，失败给一行话。每次进入顺手清过期临时文件与底稿（#255）。
    """
    cleanup_stale_temps()
    prune_state_backups()
    today = now.date().isoformat()
    mark = core.WORKSPACE / BACKUP_MARK
    try:
        if mark.exists():
            previous = core.load_json(mark) or {}
            # 仅在「今天确实成功跑过 Git 且无错误、冷备也没失败」时才提前返回。
            # git=False / None（尝试失败或未碰 git）必须继续尝试当天 zip 冷备（#369）。
            if (
                previous.get("date") == today
                and previous.get("git") is True
                and not previous.get("errors")
                and previous.get("zip") not in ("failed", "none")
            ):
                return []
    except (core.Validation, ValueError, TypeError, OSError):
        pass

    targets, keep = backup_config()
    git_cfg = git_archive_config()
    has_git = bool(git_cfg)
    git_remotes = git_remote_targets(git_cfg) if has_git else []
    # 远端同步是本文件之后新增的一层；本地导入避免与 rtc_core 的循环依赖。
    # 这一层出任何岔子都不能影响 zip / gitarchive，连判定顺序都不动。
    try:
        import rtc_remote_sync as remote_sync

        has_remotes = remote_sync.has_remotes()
    except Exception:
        has_remotes = False
    if not targets and not has_git and not has_remotes:
        return []  # 一样都没配，静默；手动 backup / gitarchive / remote-sync 会明确告诉你

    written: list[Path] = []
    existing: list[Path] = []
    errors: list[str] = []

    # Git 是主账本：先提交它，再决定要不要打冷备 zip。
    did_git = False
    if has_git:
        did_git, git_errors = git_archive(now)
        errors = list(errors) + [f"git: {e}" for e in git_errors]

    zip_state = "none"
    if targets:
        every = zip_every_days()
        if every <= 0:
            zip_state = "none"
        elif zip_due(targets, now.date(), every):
            written, existing, zip_errors = backup_now(targets, keep, today)
            errors = list(errors) + zip_errors
            zip_state = "written" if (written or existing) else "failed"
        else:
            zip_state = "skipped"

    if has_remotes:
        try:
            remote_errors = remote_sync.sync_all(now)
        except Exception as e:  # 远端失败绝不能拖垮本地备份
            remote_errors = [f"同步异常 {type(e).__name__}: {e}"]
        errors = list(errors) + [f"远端: {e}" for e in remote_errors]

    record_mark(
        today,
        now,
        len(written) + len(existing),
        did_git if has_git else None,
        errors,
        git_remote=bool(git_remotes) if has_git else None,
        zip=zip_state,
    )
    if errors:
        return [f"⚠️ 备份部分失败：{'；'.join(errors[:3])}"]
    return []


def cmd_backup(args: argparse.Namespace) -> int:
    try:
        routine = core.load_routine(read_only=True)
        now = core.now_for(routine)
    except (core.Validation, OSError, ValueError, TypeError):
        # 时刻表坏了也要能备份；退回本机时区取日期，至少不阻断冷备。
        now = rtc_clock.now().astimezone()
    today = now.date().isoformat()
    targets, keep = backup_config()
    if args.to:
        targets = [Path(p) for p in args.to]
    if args.keep:
        keep = args.keep
    if not targets:
        print("backup: 没找到可写的第二块盘；用 --to 指定一个目录", file=sys.stderr)
        return 3
    cleanup_stale_temps()
    prune_state_backups(keep=keep)
    written, existing, errors = backup_now(targets, keep, today)
    for w in written:
        size = w.stat().st_size / 1024
        print(f"backup: {w}  {size:.1f} KB")
    for w in existing:
        size = w.stat().st_size / 1024
        print(f"backup: {w}  {size:.1f} KB（今天已存在，未覆盖）")
    for e in errors:
        print(f"backup: {e}", file=sys.stderr)
    # 手动备份同样要记账：status 那一行读的就是这份记录
    zip_state = "written" if (written or existing) else ("failed" if errors else "none")
    record_mark(today, now, len(written) + len(existing), None, errors, zip=zip_state)
    if not written and not existing:
        return 3
    return 0


# ---------------------------------------------------------------- git 存档
# 压缩包只防「盘坏」，不防「机器没了」。这条路把当前档案放在仓库根目录，
# 每天 commit 真实变化并推送到私有远端：GitHub / Gitee / GitLab / 自建 / 本地裸库都行。


def git_archive_config() -> dict[str, Any]:
    """读 rules/backup.json 里的 git 段。没有就返回空 dict（=不启用）。"""
    cfg = core.WORKSPACE / BACKUP_CFG
    if not cfg.exists():
        return {}
    try:
        data = core.load_json(cfg)
    except (core.Validation, ValueError, TypeError, OSError):
        return {}
    g = (data or {}).get("git")
    return g if isinstance(g, dict) else {}


# git 的常见落点：宿主 cron / 桌面应用拉起的进程，PATH 往往比用户 shell 干净，
# 只有 Program Files 这种机器级路径也未必被继承。PATH 找不到时按这些绝对路径兜底，
# 免得「装了 git 却报 git 不可用」。
_GIT_CANDIDATES = (
    r"C:\Program Files\Git\cmd\git.exe",
    r"C:\Program Files (x86)\Git\cmd\git.exe",
    r"C:\Program Files\Git\bin\git.exe",
    "/usr/bin/git",
    "/usr/local/bin/git",
    "/opt/homebrew/bin/git",
)


def git_exe() -> str:
    """定位 git 可执行文件：PATH 优先，再试常见安装路径，最后退回裸名 "git"。"""
    found = shutil.which("git")
    if found:
        return found
    candidates = list(_GIT_CANDIDATES)
    local = Path.home() / "AppData" / "Local" / "Programs" / "Git" / "cmd" / "git.exe"
    candidates.append(str(local))
    for cand in candidates:
        p = Path(cand)
        if p.is_file():
            return str(p)
    return "git"


def _git(args: list[str], cwd: Path, timeout: int = 120) -> tuple[int, str]:
    try:
        p = subprocess.run(
            [
                git_exe(),
                "-c",
                "user.name=RTC",
                "-c",
                "user.email=rtc@localhost",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
    except (OSError, subprocess.SubprocessError) as e:
        return 127, f"git 调用失败：{e}"


def git_remote_targets(g: dict[str, Any]) -> list[str]:
    """从 git 段读出要推的远端；空列表 = 只做本地镜像，不 push。"""
    if isinstance(g.get("remotes"), list):
        return [str(x) for x in g["remotes"] if str(x).strip()]
    if str(g.get("remote") or "").strip():
        return [str(g["remote"]).strip()]
    return []


def _git_managed(rel: str) -> bool:
    """这个路径是否属于 Git 主账本管理的根。"""
    if rel in GIT_MANAGED_FILES:
        return True
    return rel.split("/", 1)[0] in GIT_MANAGED_ROOTS


def _sync_git_tree(repo: Path, members: list[tuple[Path, str]]) -> str | None:
    """把当前档案同步到仓库根目录；返回错误行，成功返回 None。

    只清理由自己管理的路径：`archive/日期/` 是旧版历史，不动用户别的文件。
    """
    desired = {rel for _, rel in members}
    try:
        for src, rel in members:
            dst = repo / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
    except OSError as e:
        return f"复制档案进 git 目录失败：{e}"

    rc, out = _git(["ls-files", "-z"], repo)
    if rc != 0:
        return f"git ls-files 失败：{out}"
    for rel in out.split("\0"):
        if not rel or rel in desired or not _git_managed(rel):
            continue
        path = repo / rel
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError as e:
            return f"清理旧档案 {rel} 失败：{e}"
    return None


def git_archive(now: datetime) -> tuple[bool, list[str]]:
    """把当前档案同步到本地 Git 仓库的根目录；有远端才 push。

    Git 是主账本：路径保持稳定（`rules/routines.json` 等），每天 commit 只记录
    真正变化；旧版 `archive/日期/` 的完整快照保留在历史里，不再新增。
    返回 (Git 是否成功完成, 错误行)：成功为 True，没做事或「尝试了但失败」为 False。
    失败不能记成 git=True，否则 daily_backup 会误判当天已备份而跳过 zip 冷备（#369）。
    """
    g = git_archive_config()
    if not g:
        return False, []

    repo = Path(g.get("dir") or (Path.home() / "Hermes_RTC_Backup"))
    branch = str(g.get("branch") or "main")
    remotes = git_remote_targets(g)

    if _git(["--version"], Path.cwd())[0] != 0:
        return False, ["git 不可用：先装 git 再来（装好后重跑一次即自动补推）"]

    errors: list[str] = []
    try:
        repo.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return False, [f"git 存档目录建不出来（{repo}）：{e}"]

    if not (repo / ".git").exists():
        rc, out = _git(["init"], repo)
        if rc != 0:
            return False, [f"git init 失败：{out}"]
        _git(["branch", "-M", branch], repo)

    today = now.date().isoformat()
    try:
        with archive_members() as members:
            errors.extend(snapshot_warnings())
            if not members:
                return False, list(errors)
            sync_error = _sync_git_tree(repo, members)
            if sync_error:
                return False, [*errors, sync_error]
    except (OSError, ValueError, sqlite3.Error) as e:
        return False, [*errors, f"一致性快照失败（放弃 Git 归档）：{e}"]

    rc, out = _git(["add", "-A"], repo)
    if rc != 0:
        return False, [*errors, f"git add 失败：{out}"]
    rc, out = _git(["status", "--porcelain"], repo)
    if rc != 0:
        return False, [*errors, f"git status 失败：{out}"]
    if not out.strip():
        return False, list(errors)  # 今天已经存过，且内容没变

    rc, out = _git(["commit", "-m", f"state {today}"], repo)
    if rc != 0:
        return False, [*errors, f"git commit 失败：{out}"]

    for remote in remotes:
        target = remote
        if remote not in ("origin",) and (
            "://" in remote
            or remote.startswith("git@")
            or remote.startswith("ssh:")
            or remote.endswith(".git")
        ):
            rc, out = _git(["remote", "add", "origin", remote], repo)
            if rc != 0:  # 已经有 origin 了，改掉
                _git(["remote", "set-url", "origin", remote], repo)
            target = "origin"
        rc, out = _git(["push", target, f"HEAD:{branch}"], repo)
        if rc != 0:
            # 远端被别的机器推过（或 force-push 过）：先 rebase 再试一次
            _git(["pull", "--rebase", target, branch], repo)
            rc2, out2 = _git(["push", target, f"HEAD:{branch}"], repo)
            if rc2 != 0:
                errors.append(
                    f"推送到 {_redact_remote(remote)} 失败：{_redact_remote(out2[-300:] or out[-300:])}"
                )
    return not errors, errors


def cmd_gitarchive(args: argparse.Namespace) -> int:
    g = git_archive_config()
    if args.dir or args.remote:
        g = dict(g)
        if args.dir:
            g["dir"] = args.dir
        if args.remote:
            g["remotes"] = [args.remote]
    if not g:
        print(
            'gitarchive: 还没配置。在 rules/backup.json 里写 "git": '
            '{"dir": "...", "remotes": ["git@github.com:you/rtc-data.git"]}',
            file=sys.stderr,
        )
        return 3
    cfg = core.WORKSPACE / BACKUP_CFG
    data: dict[str, Any] = {}
    if cfg.exists():
        try:
            loaded = core.load_json(cfg)
            data = loaded if isinstance(loaded, dict) else {}
        except (core.Validation, ValueError, TypeError, OSError):
            data = {}
    data["git"] = g
    try:
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError as e:
        print(f"gitarchive: 配置写不进去：{e}", file=sys.stderr)
        return 3

    did, errors = git_archive(rtc_clock.now().astimezone())
    for msg in errors:
        print(f"gitarchive: {msg}", file=sys.stderr)
    if errors:
        return 3
    if not did:
        print("gitarchive: 内容没变化，跳过")
    elif git_remote_targets(g):
        print("gitarchive: 已提交并推送")
    else:
        print("gitarchive: 已提交到本地镜像（未配远端；要异地备份就在 git.remotes 里加地址）")
    return 0
