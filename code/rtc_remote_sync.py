"""远端私有仓库同步：GitHub / GitLab / HuggingFace。

在本地 zip 备份与 ``rtc_archive.git_archive`` 之外，再把档案推进三家**私有**仓库。
纪律：

* 凭证只从环境变量读，绝不写进 ``rules/backup.json``，也不写进任何状态文件；
  配置里若出现 ``token`` 字段会被忽略并告警（值不回显）。
* 额外 host / 自定义 token_env 只能由可信环境变量 ``RTC_REMOTE_ALLOWED_HOSTS`` /
  ``RTC_REMOTE_TOKEN_ENV`` 授权；``rules/backup.json`` 内的自授权字段一律告警并忽略。
* 只用标准库 + git CLI（复用 ``rtc_archive._git``），不引第三方依赖。
* 每个远端一套独立镜像目录、独立 commit、独立记账；一家失败不影响别家，
  也不会让本地 zip 备份失败。
* 成功静默、失败说话；``--dry-run`` 不碰 git、不写状态文件、绝不 push。

与 ``rtc_core`` / ``rtc_archive`` 均为模块级互相 import，但只在**调用时**取属性，
沿袭项目既有的循环导入写法（见 rtc_archive.py 顶部）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import rtc_archive as archive
import rtc_clock
import rtc_core as core

BACKUP_CFG = "rules/backup.json"
STATE_FILE = "state/.remote-sync-last.json"
DEFAULT_BRANCH = "main"
DEFAULT_PATH = "archive"
DEFAULT_MIRROR_NAME = "state/remote-mirror"

# 每家的默认 host / token 环境变量名 / HTTPS 用户名。
# 用户名是各家约定的「token 占位账号」：GitHub 用 x-access-token，
# GitLab 项目/OAuth token 用 oauth2，HuggingFace 用 user。
PROVIDERS: dict[str, dict[str, str]] = {
    "github": {"host": "github.com", "env": "GITHUB_TOKEN", "user": "x-access-token"},
    "gitlab": {"host": "gitlab.com", "env": "GITLAB_TOKEN", "user": "oauth2"},
    "huggingface": {"host": "huggingface.co", "env": "HF_TOKEN", "user": "user"},
}

_ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# 合法 host：主机名（可带端口），不含 scheme / userinfo / 路径 / 空白。
_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::\d{1,5})?$")
# 各平台/云服务的保留凭据变量名：跨 provider 一律不得作为自定义 token_env 外发。
_FORBIDDEN_ENV_RE = re.compile(
    r"^(?:GITHUB_TOKEN|GITLAB_TOKEN|HF_TOKEN|GITHUB_|GITLAB_|HF_|"
    r"AWS_|AZURE_|GCP_|GOOGLE_|OPENAI_|ANTHROPIC_|SSH_|PRIVATE_|SECRET|PASSWORD|"
    r"CREDENTIAL|DATABASE_|DB_|MYSQL_|POSTGRES_)",
    re.IGNORECASE,
)
# 可信策略来源：只有宿主环境变量能扩展 host / token_env 白名单；backup.json 永不可自授权。
_TRUSTED_HOST_ENV = "RTC_REMOTE_ALLOWED_HOSTS"
_TRUSTED_TOKEN_ENV = "RTC_REMOTE_TOKEN_ENV"
_UNTRUSTED_ITEM_HOST_KEYS = ("selfHosted", "self_hosted", "allowedHosts", "allowed_hosts")
_UNTRUSTED_TOP_HOST_KEYS = ("selfHostedHosts", "self_hosted_hosts")
_TRUE = {"true", "1", "yes", "on"}


# ---------------------------------------------------------------- 小工具


def _git(args: list[str], cwd: Path, timeout: int = 120) -> tuple[int, str]:
    """复用现有 git 壳（可在测试里 patch 这一层，不真连网络）。"""
    return archive._git(args, cwd, timeout)


def redact(text: str, secrets: list[str]) -> str:
    """把 token 原文与 URL 编码形式都换成 ***。

    只约束本模块输出与状态文件；继承的 credential helper / git tracing 等
    外部机制不在本函数的覆盖范围内。
    """
    out = str(text or "")
    for secret in secrets:
        s = str(secret or "").strip()
        if not s:
            continue
        for form in (s, quote(s, safe="")):
            if form:
                out = out.replace(form, "***")
    return out


_USERINFO_RE = re.compile(r"((?:https?|ssh|git)://)[^/@\s]*@", re.IGNORECASE)
_QUERY_SECRET_RE = re.compile(r"([?&](?:token|access_token|private_token|password)=)[^&#\s]*", re.IGNORECASE)


def _safe_repo_label(repo: str) -> str:
    """配置里误写进 URL 的 user:pass@ / 查询凭据不得在日志 / 目录名 / 状态文件里回显。"""
    text = str(repo or "")
    text = _USERINFO_RE.sub(r"\1***@", text)
    return _QUERY_SECRET_RE.sub(r"\1***", text)


def _as_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in _TRUE


def _safe_subpath(raw: Any, default: str = DEFAULT_PATH) -> tuple[str, bool]:
    """仓库内子目录：挡掉 ``..``、绝对路径与盘符，避免写出镜像目录。

    返回 (归一化后的路径, 是否因不安全而回落)。没填用默认值，不算「不安全」。
    """
    s = str(raw or "").strip().replace("\\", "/")
    if not s:
        return default, False
    if s.startswith("/") or ":" in s or ".." in s.split("/"):
        return default, True
    return "/".join(p for p in s.split("/") if p and p != ".") or default, False


def _repo_parts(repo: str, provider: str) -> tuple[str, str]:
    """把 owner/name、完整 https URL、scp 式 git@host:path 归一化成 (host, path)。"""
    default_host = PROVIDERS[provider]["host"]
    raw = str(repo or "").strip()
    if "://" in raw:
        u = urlparse(raw)
        host = u.hostname or default_host
        if u.port:
            host = f"{host}:{u.port}"
        path = u.path
    elif raw.startswith("git@") and ":" in raw:
        host, path = raw[4:].split(":", 1)
    else:
        host, path = default_host, raw
    path = str(path or "").strip().strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return (host or default_host), path


def _trusted_allowed_hosts(provider: str) -> tuple[set[str], bool]:
    """返回 (允许 host 集合, RTC_REMOTE_ALLOWED_HOSTS 是否含非法项)。

    唯一可信的额外 host 来源是宿主环境变量 ``RTC_REMOTE_ALLOWED_HOSTS``（逗号分隔，
    逐项按 ``_HOST_RE`` 校验）；非法项直接忽略且绝不回显其值。
    """
    allowed = {PROVIDERS[provider]["host"].lower()}
    invalid = False
    for raw in os.environ.get(_TRUSTED_HOST_ENV, "").split(","):
        host = raw.strip().lower()
        if not host:
            continue
        if _HOST_RE.fullmatch(host):
            allowed.add(host)
        else:
            invalid = True
    return allowed, invalid


def _accepted_hosts(item: dict[str, Any], data: dict[str, Any], provider: str) -> set[str]:
    """允许推送的 host 集合：默认仅各家官方 host + 可信环境变量授权的自建 host。

    ``item`` / ``data`` 仅保留签名兼容，**绝不作为授权依据**：
    ``rules/backup.json`` 与攻击者可编辑的文件同信任级，里面的 ``selfHosted`` /
    ``allowedHosts`` / ``allowed_hosts`` / ``selfHostedHosts`` /
    ``self_hosted_hosts`` 一律告警并忽略（fail-closed）。
    """
    return _trusted_allowed_hosts(provider)[0]


def _approved_token_envs() -> set[str]:
    """可信环境变量 ``RTC_REMOTE_TOKEN_ENV`` 显式批准的环境变量名集合。"""
    raw = os.environ.get(_TRUSTED_TOKEN_ENV, "")
    return {name.strip() for name in raw.split(",") if _ENV_RE.fullmatch(name.strip())}


def _untrusted_host_keys(item: dict[str, Any], data: dict[str, Any]) -> tuple[bool, bool]:
    """检测配置文件里是否出现不可信的自授权字段，返回 (item 命中, 顶层命中)。"""
    in_item = any(k in item for k in _UNTRUSTED_ITEM_HOST_KEYS)
    in_top = isinstance(data, dict) and any(k in data for k in _UNTRUSTED_TOP_HOST_KEYS)
    return in_item, in_top


def _checked_repo_parts(cfg: dict[str, Any], *, enforce_allowlist: bool) -> tuple[str, str]:
    """归一化 repo 并校验 host；不匹配允许范围时拒绝构造推送 URL。"""
    host, path = _repo_parts(cfg["repo"], cfg["provider"])
    if not _HOST_RE.fullmatch(host) or not path:
        raise ValueError("repo host 或仓库路径非法")
    if enforce_allowlist:
        # 白名单只从可信来源取（默认 host + RTC_REMOTE_ALLOWED_HOSTS）；
        # cfg["allowed_hosts"] 只能收窄、绝不能放宽。
        allowed = _trusted_allowed_hosts(cfg["provider"])[0]
        cfg_allowed = cfg.get("allowed_hosts")
        if cfg_allowed is not None:
            allowed &= {str(h).lower() for h in cfg_allowed}
        if host.lower() not in allowed:
            raise ValueError(f"repo host 与允许范围不符，仅允许 {', '.join(sorted(allowed))}")
    return host, path


def push_url(cfg: dict[str, Any], token: str) -> str:
    """一次性 HTTPS 推送 URL：本模块不显式配置 remote，推完即弃。

    「不显式配置」不等于「绝不落盘」：继承的 git credential helper、
    ``GIT_TRACE*`` / ``GIT_TRACE_CURL`` 等机制仍可能记录 URL，token 也会作为
    子进程参数短暂可见。隔离策略见 docs/remote-sync.md。
    """
    spec = PROVIDERS[cfg["provider"]]
    env_name = str(cfg.get("token_env") or spec["env"]).strip()
    if env_name != spec["env"] and (not _ENV_RE.fullmatch(env_name) or _FORBIDDEN_ENV_RE.match(env_name)):
        raise ValueError("token_env 不在允许范围")
    host, path = _checked_repo_parts(cfg, enforce_allowlist=True)
    user = quote(spec["user"], safe="")
    return f"https://{user}:{quote(token, safe='')}@{host}/{path}.git"


def display_url(cfg: dict[str, Any]) -> str:
    """给人看的 URL：凭证位置永远是 ***。"""
    spec = PROVIDERS[cfg["provider"]]
    host, path = _checked_repo_parts(cfg, enforce_allowlist=True)
    return f"https://{spec['user']}:***@{host}/{path}.git"


# ---------------------------------------------------------------- 配置


def mirror_root() -> Path:
    """镜像根目录：默认放工作区 state 下，可由顶层 remote_mirror_root 覆盖。"""
    cfg = core.WORKSPACE / BACKUP_CFG
    raw = ""
    if cfg.exists():
        try:
            data = core.load_json(cfg)
            if isinstance(data, dict):
                raw = str(data.get("remote_mirror_root") or "")
        except (core.Validation, ValueError, TypeError, OSError):
            pass
    root = Path(raw.strip()).expanduser() if raw.strip() else core.WORKSPACE / DEFAULT_MIRROR_NAME
    return root


def remote_configs() -> tuple[list[dict[str, Any]], list[str]]:
    """读 ``remotes`` 段并归一化。返回 (配置列表, 告警行)。

    告警只说「忽略了什么」，绝不回显配置里的值（尤其是误写的 token）。
    """
    cfg = core.WORKSPACE / BACKUP_CFG
    if not cfg.exists():
        return [], []
    try:
        data = core.load_json(cfg)
    except (core.Validation, ValueError, TypeError, OSError):
        return [], []
    raw = (data or {}).get("remotes") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return [], []

    out: list[dict[str, Any]] = []
    warnings: list[str] = []
    if _trusted_allowed_hosts(next(iter(PROVIDERS)))[1]:
        warnings.append(f"{_TRUSTED_HOST_ENV} 含非法 host，已忽略该项（值不回显）")
    _, top_untrusted = _untrusted_host_keys({}, data)
    if top_untrusted:
        warnings.append(
            f"顶层 selfHostedHosts/self_hosted_hosts 配置不可信，已忽略；"
            f"自建 host 只能由 {_TRUSTED_HOST_ENV} 授权"
        )
    approved_envs = _approved_token_envs()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            warnings.append(f"远端 #{i + 1} 不是对象，已忽略")
            continue
        provider = str(item.get("provider") or "").strip().lower()
        repo = str(item.get("repo") or "").strip()
        if provider not in PROVIDERS or not repo:
            warnings.append(f"远端 #{i + 1} 的 provider 或 repo 无效，已忽略")
            continue
        if "token" in item:
            warnings.append(f"远端 #{i + 1} 配置里写了 token 字段，已忽略：凭证只能放环境变量")
        item_untrusted, _ = _untrusted_host_keys(item, data)
        if item_untrusted:
            warnings.append(
                f"远端 #{i + 1} 的 selfHosted/allowedHosts 等配置不可信，已忽略；"
                f"自建 host 只能由 {_TRUSTED_HOST_ENV} 授权"
            )

        allowed_hosts = _accepted_hosts(item, data, provider)
        host, _ = _repo_parts(repo, provider)
        if not _HOST_RE.fullmatch(host) or host.lower() not in allowed_hosts:
            warnings.append(
                f"远端 #{i + 1} 的 repo host 不在允许范围，已忽略"
                f"（自建 host 需由可信环境变量 {_TRUSTED_HOST_ENV} 授权）"
            )
            continue

        default_env = PROVIDERS[provider]["env"]
        env_name = str(item.get("token_env") or default_env).strip()
        if env_name != default_env and (
            not _ENV_RE.fullmatch(env_name)
            or _FORBIDDEN_ENV_RE.match(env_name)
            or env_name not in approved_envs
        ):
            warnings.append(
                f"远端 #{i + 1} 的 token_env 不在允许范围，改用 {default_env}"
                f"（自定义 env 需由 {_TRUSTED_TOKEN_ENV} 显式批准）"
            )
            env_name = default_env

        branch = str(item.get("branch") or DEFAULT_BRANCH).strip() or DEFAULT_BRANCH
        path, unsafe_path = _safe_subpath(item.get("path"))
        if unsafe_path:
            warnings.append(f"远端 #{i + 1} 的 path 不安全，已回落到 {DEFAULT_PATH}")

        out.append(
            {
                "key": f"{provider}:{_safe_repo_label(repo)}",
                "provider": provider,
                "repo": repo,
                "branch": branch,
                "path": path,
                "enabled": _as_bool(item.get("enabled"), True),
                "token_env": env_name,
                "allowed_hosts": sorted(allowed_hosts),
            }
        )
    return out, warnings


def has_remotes() -> bool:
    """daily_backup 用：有没有启用的远端，决定要不要跑这一层。"""
    configs, _ = remote_configs()
    return any(c["enabled"] for c in configs)


# ---------------------------------------------------------------- 状态文件（原子写）


def load_state() -> dict[str, Any]:
    path = core.WORKSPACE / STATE_FILE
    if not path.exists():
        return {}
    try:
        data = core.load_json(path)
        return data if isinstance(data, dict) else {}
    except (core.Validation, ValueError, TypeError, OSError):
        return {}  # 坏状态不该阻断同步


def write_state(state: dict[str, Any]) -> None:
    """tempfile + os.replace：写一半断电也不会留下半份 JSON。"""
    path = core.WORKSPACE / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".remote-sync-last.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


# ---------------------------------------------------------------- 同步主流程


def _mirror_dir(cfg: dict[str, Any], root: Path) -> Path:
    """每个远端一套镜像：短名只用脱敏后的 repo 标签，摘要基于 sha256(repo)。

    绝不能把原始 ``cfg["repo"]`` 拼进目录名：URL userinfo / 查询串里的 token 会
    因此明文落盘并被 ``--dry-run`` 打印。
    """
    label = _safe_repo_label(cfg["repo"])
    digest = hashlib.sha256(str(cfg["repo"]).encode("utf-8")).hexdigest()[:12]
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", label).strip("_") or "repo"
    return root / f"{cfg['provider']}-{safe[:40]}-{digest}"


def _last_ok_sha(cfg: dict[str, Any]) -> str | None:
    """上次成功推送的 sha（本地记账）。

    镜像刻意不配置 remote，没法用 ``@{u}`` 判断已推送位置；用这份本地记录
    区分「工作区干净且已推送」与「工作区干净但上次 push 失败留下未发送 commit」。
    """
    for rec in load_state().get("results") or []:
        if isinstance(rec, dict) and rec.get("key") == cfg["key"] and rec.get("last_ok_sha"):
            return str(rec["last_ok_sha"])
    return None


def _sync_one(
    cfg: dict[str, Any], root: Path, members: list[tuple[Path, str]], day: str, now: datetime
) -> tuple[dict[str, Any], str | None]:
    """同步一个远端。返回 (结果记录, 要给 stderr 的一行或 None)。不抛异常。"""
    secrets: list[str] = []
    result: dict[str, Any] = {
        "key": cfg["key"],
        "provider": cfg["provider"],
        "repo": _safe_repo_label(cfg["repo"]),
        "branch": cfg["branch"],
        "path": cfg["path"],
        "status": "failed",
        "at": now.isoformat(timespec="seconds"),
        "sha": None,
        "error": None,
    }

    def fail(msg: str, status: str = "failed") -> tuple[dict[str, Any], str | None]:
        text = redact(msg, secrets)
        result["status"] = status
        result["error"] = text
        return result, f"{cfg['provider']} {_safe_repo_label(cfg['repo'])}: {text}"

    try:
        _checked_repo_parts(cfg, enforce_allowlist=True)
    except ValueError as e:
        return fail(str(e))

    token = os.environ.get(cfg["token_env"], "").strip()
    if not token:
        return fail(f"环境变量 {cfg['token_env']} 未设置或为空，已跳过", "skipped")
    secrets.append(token)

    try:
        mirror = _mirror_dir(cfg, root)
        mirror.mkdir(parents=True, exist_ok=True)
        if not (mirror / ".git").exists():
            rc, out = _git(["init"], mirror)
            if rc != 0:
                return fail(f"git init 失败：{out}")
            _git(["branch", "-M", cfg["branch"]], mirror)

        day_dir = mirror / cfg["path"] / day
        for src, rel in members:
            dst = day_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)

        rc, out = _git(["add", "-A"], mirror)
        if rc != 0:
            return fail(f"git add 失败：{out}")
        rc, out = _git(["status", "--porcelain"], mirror)
        if rc != 0:
            return fail(f"git status 失败：{out}")

        if out.strip():
            # 工作区脏：有新内容，先落一个本地 commit。
            rc, out = _git(["commit", "-m", f"remote sync {day}"], mirror)
            if rc != 0:
                return fail(f"git commit 失败：{out}")
            rc2, sha = _git(["rev-parse", "HEAD"], mirror)
            if rc2 != 0 or not sha.strip():
                return fail(f"git rev-parse 失败：{sha or out}")
            result["sha"] = sha.strip()
        else:
            # 工作区干净不代表已推送：上次 push 失败会留下未发送的 commit。
            # 与本地记账的成功 sha 比对；不一致就独立重试 push，不重复 commit。
            rc2, sha = _git(["rev-parse", "HEAD"], mirror)
            if rc2 != 0 or not sha.strip():
                result.update(status="skipped", sha=None)
                return result, None
            result["sha"] = sha.strip()
            if sha.strip() == _last_ok_sha(cfg):
                result.update(status="skipped")
                return result, None  # 内容没变且已推送：不 commit、不 push，也不吵

        # 一次性 URL：不显式 git remote add；不承诺 token 不会被继承的
        # credential helper / git tracing 等机制留存（见 docs/remote-sync.md）。
        rc, out = _git(["push", push_url(cfg, token), f"HEAD:refs/heads/{cfg['branch']}"], mirror)
        if rc != 0:
            return fail(f"推送失败：{out}")
        result["status"] = "ok"
        return result, None
    except Exception as e:  # 单家异常不能拖垮别家，也不能让本地备份失败
        return fail(f"同步异常 {type(e).__name__}: {e}")


def sync_all(now: datetime | None = None, provider: str | None = None) -> list[str]:
    """同步所有启用的远端。返回要报给 stderr / daily_backup 的错误行（已脱敏）。"""
    now = now or rtc_clock.now().astimezone()
    configs, warnings = remote_configs()
    lines = [f"远端配置：{w}" for w in warnings]
    targets = [c for c in configs if c["enabled"]]
    if provider:
        targets = [c for c in targets if c["provider"] == provider]
    if not targets:
        return lines

    if _git(["--version"], core.WORKSPACE)[0] != 0:
        lines.extend(f"{c['provider']} {_safe_repo_label(c['repo'])}: git 不可用，先装 git" for c in targets)
        return lines

    with archive.archive_members() as members:
        if not members:
            lines.extend(
                f"{c['provider']} {_safe_repo_label(c['repo'])}: 工作区没有可归档的档案，已跳过"
                for c in targets
            )
            return lines

        root = mirror_root()
        previous = {r.get("key"): r for r in (load_state().get("results") or []) if isinstance(r, dict)}
        results: dict[str, dict[str, Any]] = {}
        for cfg in configs:
            old = previous.get(cfg["key"], {})
            if not cfg["enabled"] or (provider and cfg["provider"] != provider):
                rec = dict(old)
                rec.update(
                    key=cfg["key"],
                    provider=cfg["provider"],
                    repo=_safe_repo_label(cfg["repo"]),
                    branch=cfg["branch"],
                    path=cfg["path"],
                    status="disabled" if not cfg["enabled"] else rec.get("status", "skipped"),
                )
                results[cfg["key"]] = rec
                continue
            rec, line = _sync_one(cfg, root, members, now.date().isoformat(), now)
            if line:
                lines.append(line)
            # 最后一次成功的时间与 sha 跨次保留：今天失败不等于昨天的副本不存在。
            if rec["status"] == "ok":
                rec["last_ok_at"] = now.isoformat(timespec="seconds")
                rec["last_ok_sha"] = rec["sha"]
            else:
                rec["last_ok_at"] = old.get("last_ok_at")
                rec["last_ok_sha"] = old.get("last_ok_sha")
            results[cfg["key"]] = rec

    state = {"at": now.isoformat(timespec="seconds"), "results": [results[k] for k in sorted(results)]}
    try:
        write_state(state)
    except OSError as e:
        lines.append(f"状态文件写不进去（{STATE_FILE}）：{e}")
    return lines


def dry_run_plan(provider: str | None = None) -> list[str]:
    """只看会推什么：读配置 + 列文件 + 显示脱敏 URL，绝不调 git / 写状态。"""
    configs, warnings = remote_configs()
    targets = [c for c in configs if c["enabled"]]
    if provider:
        targets = [c for c in targets if c["provider"] == provider]
    lines = [f"remote-sync: [dry-run] 远端配置告警：{w}" for w in warnings]
    if not targets:
        lines.append("remote-sync: [dry-run] 没有启用的远端（检查 rules/backup.json 的 remotes 段）")
        return lines
    members_count = 0
    with archive.archive_members() as members:
        members_count = len(members)
    day = rtc_clock.now().astimezone().date().isoformat()
    for cfg in targets:
        mirror = _mirror_dir(cfg, mirror_root())
        present = "已设置" if os.environ.get(cfg["token_env"], "").strip() else "未设置"
        lines.append(
            f"remote-sync: [dry-run] {cfg['provider']} {_safe_repo_label(cfg['repo'])} → {display_url(cfg)} "
            f"(branch={cfg['branch']}, path={cfg['path']}, token_env={cfg['token_env']}={present})"
        )
        lines.append(
            f"remote-sync: [dry-run]   镜像 {_safe_repo_label(str(mirror / cfg['path'] / day))}，"
            f"归档 {members_count} 个文件"
        )
    lines.append("remote-sync: [dry-run] 不会 commit / push，也不会写状态文件")
    return lines


def format_status() -> list[str]:
    """``--status``：读上次结果，人话一行一个远端。"""
    state = load_state()
    if not state:
        return ["remote-sync: 还没有同步记录（跑一次 `rtc remote-sync`，或等 plan 自动跑）"]
    lines = [f"remote-sync: 上次运行 {state.get('at', '?')}"]
    for rec in state.get("results") or []:
        if not isinstance(rec, dict):
            continue
        tail = f"  sha={rec.get('sha') or '—'}" if rec.get("sha") else ""
        ok = rec.get("last_ok_at")
        if ok:
            tail += f"  最近成功 {ok} {rec.get('last_ok_sha') or ''}"
        if rec.get("error"):
            tail += f"  错误：{rec['error']}"
        lines.append(
            f"remote-sync: {rec.get('provider', '?')} {_safe_repo_label(str(rec.get('repo') or '?'))}"
            f"  {rec.get('status', '?')}{tail}"
        )
    return lines


# ---------------------------------------------------------------- CLI


def cmd_remote_sync(args: argparse.Namespace) -> int:
    if args.status:
        for line in format_status():
            print(line)
        return 0
    if args.dry_run:
        for line in dry_run_plan(args.provider):
            print(line)
        return 0

    errors = sync_all(provider=args.provider)
    for line in errors:
        print(f"remote-sync: {line}", file=sys.stderr)
    if errors:
        return 3
    print("remote-sync: 同步完成（详情见 state/.remote-sync-last.json）")
    return 0
