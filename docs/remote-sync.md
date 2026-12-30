# 远端私有仓库同步（GitHub / GitLab / HuggingFace）

把档案再推一份到三家托管平台的**私有仓库**。它是在本地周度 zip 冷备、Git 主账本
`gitarchive` 之后新增的第三层；只加一层，不替换前两层。

## 与另外两层怎么分工

| 层 | 防什么 | 落在哪 | 凭证 |
|---|---|---|---|
| `backup` | 一块盘坏掉 / Git 仓库本身坏掉 | 其他本地盘的 `RTC-*.zip`（默认每 7 天） | 无 |
| `gitarchive` | 机器没了 / 换电脑 | 任意 git 远端（URL 原样交给 git），仓库根目录每天 commit | 系统 git 凭据 / SSH key |
| `remote-sync`（本文） | 同上，但要三家托管统一记账 | GitHub / GitLab / HuggingFace 私有库 | 环境变量里的 token；本模块不写入配置/状态文件（不等于系统层面绝不留存） |

三件事互不干扰：本地 zip 写失败不会挡住远端同步，某一家远端推失败也不会让 Git 主账本
或 `gitarchive` 失败。每天 `rtc-plan` 跑一次：Git 提交 → zip 到期才打 → 远端同步；成功静默，
失败合并成备份那一行提示。

`remote-sync` 自己的归档内容与 zip 完全一样（`archive_members()`：白名单 `BACKUP_FILES`
+ `state/schedule/*.json` + `calendar/**/*.ics` + `state/history.db` 的 SQLite 一致性快照
+ 程序自己写的三类 `state/backups/*`），推到仓库的 `<path>/<日期>/` 下，例如
`archive/2026-12-03/rules/routines.json`。注意：这是 `remote-sync` 的历史快照布局；
`gitarchive` 已改成根目录 live tree，两者不要混用。天数目录保证幂等——内容没变且没有
未推送 commit 时不 commit、不 push；若上一次 push 失败，即使内容没变也会重试那笔未发送的
commit。

## 配置

在 `rules/backup.json` 里加 `remotes` 段（和 `targets` / `git` 并存，互不干扰）：

```json
{
  "targets": ["<BACKUP_DRIVE>:\\<BACKUP_DIR>"],
  "keep": 14,
  "git": {
    "dir": "<BACKUP_DRIVE>:\\<BACKUP_DIR>\\<GIT_REPO>",
    "remotes": ["origin", "huggingface"],
    "branch": "main"
  },
  "remotes": [
    {
      "provider": "github",
      "repo": "<你>/rtc-private",
      "branch": "main",
      "path": "archive",
      "enabled": true
    },
    {
      "provider": "gitlab",
      "repo": "https://gitlab.com/<你>/rtc-private.git",
      "enabled": true,
      "token_env": "GITLAB_TOKEN"
    },
    {
      "provider": "huggingface",
      "repo": "<你>/rtc-private-hf",
      "enabled": false
    }
  ]
}
```

字段：

| 字段 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `provider` | 是 | — | `github` / `gitlab` / `huggingface`（小写） |
| `repo` | 是 | — | `owner/name`，或完整 HTTPS URL、`git@host:owner/name.git`；GitLab 群组可写 `group/sub/repo` |
| `branch` | 否 | `main` | 推到 `refs/heads/<branch>` |
| `path` | 否 | `archive` | 仓库内子目录；`..`、绝对路径、盘符会被拒绝并回落到 `archive` |
| `enabled` | 否 | `true` | `false` 时只记账不推送 |
| `token_env` | 否 | 见下表 | **环境变量名**，不是 token 本身；自定义值须经可信环境变量批准（见下） |

顶层可选 `remote_mirror_root`：本地镜像仓库根目录，默认 `<工作区>/state/remote-mirror`。
镜像只是暂存，删掉不影响档案，下次同步会重建。

## 凭证与 host：只信环境变量

| provider | 默认环境变量 | 固定 HTTPS 用户名 | 默认允许 host |
|---|---|---|---|
| `github` | `GITHUB_TOKEN` | `x-access-token` | `github.com` |
| `gitlab` | `GITLAB_TOKEN` | `oauth2` | `gitlab.com` |
| `huggingface` | `HF_TOKEN` | `user` | `huggingface.co` |

**host 白名单（fail-closed）**：默认只放行上表三家官方 host。自建 GitLab 等自托管
场景**不能**靠 `rules/backup.json` 里写 `selfHosted` / `allowedHosts` / `allowed_hosts`
或顶层 `selfHostedHosts` / `self_hosted_hosts` 授权——这些字段与攻击者可编辑的文件
同信任级，出现时一律告警并忽略（告警不回显配置值），repo host 不在允许范围就整条跳过。
自托管 host 必须由宿主可信环境变量 `RTC_REMOTE_ALLOWED_HOSTS` 显式授权：

```powershell
$env:RTC_REMOTE_ALLOWED_HOSTS = "gitlab.internal.example,git.example.com:8443"
```

逗号分隔，逐项按合法主机名（可带端口，不含 scheme / userinfo / 路径 / 空白）校验；
非法项忽略并给出不回显值的告警。`push_url()` / `display_url()` 无条件强制 host 白名单，
配置里的 `allowed_hosts` 只能收窄、不能放宽它。

token 获取（都只给**单个私有仓库**的最小写权限，随时可撤销）：

- **GitHub**：Settings → Developer settings → Personal access tokens → Fine-grained tokens，
  只选目标私有库，勾 `Contents: Read and write`。放进 `GITHUB_TOKEN`。
- **GitLab**：项目 → Settings → Access Tokens，勾 `write_repository`（或 `read_repository`
  + `write_repository`）。放进 `GITLAB_TOKEN`。自建 GitLab 除了把 `repo` 写成完整 URL，
  还必须由 `RTC_REMOTE_ALLOWED_HOSTS` 授权其 host。
- **HuggingFace**：Settings → Access Tokens → New token，勾 `write`，并保证该账号对目标
  私有 repo 有写权限。放进 `HF_TOKEN`。

**`token_env` 白名单**：默认使用对应 provider 的环境变量（`GITHUB_TOKEN` / `GITLAB_TOKEN` /
`HF_TOKEN`）。自定义 env 名必须同时满足：经可信环境变量 `RTC_REMOTE_TOKEN_ENV`（逗号分隔）显式批准、
符合环境变量名格式，且不属于任何 provider 的保留凭据名（`GITHUB_TOKEN` / `GITLAB_TOKEN` /
`HF_TOKEN` 及 `GITHUB_*` / `GITLAB_*` / `HF_*` / `AWS_*` / `AZURE_*` / `GCP_*` 等跨 provider
一律禁止）。不合规时回落该 provider 的默认 env 并告警，绝不会读取保留凭据外发：

```powershell
$env:RTC_REMOTE_TOKEN_ENV = "MY_RTC_GITHUB_PAT"
```

Windows 临时设置（只在当前 shell 生效）：

```powershell
$env:GITHUB_TOKEN = "github_pat_..."
$env:GITLAB_TOKEN = "glpat-..."
$env:HF_TOKEN = "hf_..."
```

要长期生效就写进系统/用户环境变量，或由你的密码管理器在启动 shell 时注入。

**纪律**：

- `rules/backup.json` 只放环境变量名。配置里若误写了 `token` 字段，代码会忽略它并在告警里
  说「已忽略」——**不会回显值**；同步过程也从不回写配置。
- 推送 URL 是 `https://<用户>:<token>@host/owner/name.git`，但只作为 `git push` 的一次性参数，
  **本模块不执行 `git remote add`，不会主动把 token 写进 `.git/config`**。这不等于「绝不落盘」：
  无法排除继承的 git credential helper、`GIT_TRACE*` / `GIT_TRACE_CURL` 等机制记录 URL，
  token 也会作为子进程参数短暂可见。
- 本模块输出与状态文件里的 git 输出、stderr、错误都经过脱敏（原文与 URL 编码形式都替换成
  `***`）；这不覆盖外部进程、系统日志或上述继承机制。
- `repo` 若误把凭据写进 URL（`https://u:TOKEN@host/...`、`https://:TOKEN@host/...`、
  `ssh://`、`git://` 或 `?token=...` / `access_token=` / `private_token=` / `password=`），
  `_mirror_dir()` 只用脱敏后的标签拼目录名（摘要用 `sha256(repo)`），`--dry-run` 的镜像路径
  与 URL 输出同样脱敏，不会把 token 明文落盘或打印。
- token 经命令行参数传给 git，进程列表里可能短暂可见。更严的环境可以不在本层配该 provider，
  改用 `gitarchive` 的 SSH key 路径。

隔离的凭证输入策略（建议，按需要取用）：

- 用**限定到单个私有仓库、最小权限、最短有效期**的 token，同步完成并核对结果后**立即吊销**；
  不要复用长期个人 token。
- 在专用 shell / 专用环境里临时注入（`GITHUB_TOKEN` 等），不要写进 shell 启动文件、
  共享脚本或 CI 的全局可见变量；跑完清空该环境变量。
- 同步期间**不要开启** `GIT_TRACE*` / `GIT_TRACE_CURL` 等 tracing，避免 URL 被记进日志。
- 检查并清理镜像目录的 `.git/config`（本模块不写，但继承的 helper 或恢复流程可能写入）；
  恢复用的临时 clone 用完即 `git remote remove origin` 或删除整个目录。

## 跑一次 / 看结果

```bash
# 先看会推什么：不 commit、不 push、不写状态文件，URL 脱敏
python code/rtc.py --workspace <工作区> remote-sync --dry-run

# 只推某一家
python code/rtc.py --workspace <工作区> remote-sync --provider github

# 看上次每家的结果（含最近一次成功时间与 sha）
python code/rtc.py --workspace <工作区> remote-sync --status

# 全推（每天 plan 也会自动跑一次）
python code/rtc.py --workspace <工作区> remote-sync
```

退出码：`0` 全部成功/跳过；`3` 有远端失败（错误行走 stderr，**不会假装成功**）。

状态文件 `state/.remote-sync-last.json` 原子写（临时文件 + `os.replace`），每个远端一条记录：

```json
{
  "at": "2026-12-03T09:00:00+08:00",
  "results": [
    {
      "key": "github:me/rtc-private",
      "provider": "github",
      "repo": "me/rtc-private",
      "branch": "main",
      "path": "archive",
      "status": "ok",
      "at": "2026-12-03T09:00:00+08:00",
      "sha": "cf3437f...",
      "last_ok_at": "2026-12-03T09:00:00+08:00",
      "last_ok_sha": "cf3437f...",
      "error": null
    }
  ]
}
```

`status` 取值：`ok` 成功、`failed` 失败、`skipped` 没变化且无未推送 commit/token 未设置、
`disabled` 配置关掉。
`last_ok_at` / `last_ok_sha` 跨次保留：今天失败不等于昨天那份副本不存在。

## 恢复

1. 克隆或用网页下载私有仓库；`archive/<日期>/` 就是那天的完整快照。
2. 按 [RESTORE.md](RESTORE.md) 的核对流程确认仓库属于你、日期对得上。
3. 把需要的 `rules/routines.json` 与 `state/` 文件盖回工作区，再跑 `status` / `history` 对账。

```bash
git clone https://<你>:<token>@github.com/<你>/rtc-private.git C:\Temp\rtc-restore
```

> 恢复用的 clone 会把带 token 的 URL 留在 `.git/config` 里——恢复完立刻
> `git remote remove origin` 或删掉临时目录。更稳妥的做法是用只读 token 单独 clone。

> 隐私提醒：仓库里有作息、提醒文案、确认原文。**务必用私有库**；公开库等于把这些信息发到公网。

## 未来配置（设计方向，尚未实现）

这一节记录**还没做**的可配置项，先定口径再动代码。原则是：**远端是本地的额外副本，不是替代品**——本地失败不能因为远端成功就被掩盖。

### 开关与目标

- 总开关 + 每家独立开关；默认全关，`--dry-run` 先预览。
- 目标可多选：GitHub / GitLab / HuggingFace 同时配，一家一个仓库、分支、子目录。
- 同步方向：只推（备份）/ 只拉（恢复）/ 双向，**默认只推**。

### 压缩：别做成单一选项

- 明文提交进 git（可 diff、可审计、30 年可读）是默认。
- zip 作为**可选附件**（省空间、CRC 回读校验），不是二选一。
- 关键约束：`.ics` / JSON / Markdown 永远保持明文；压的是快照与底稿，不是源真相。

### 覆盖：最容易埋雷

- 默认「只增不改」——同名文件已存在就跳过，**绝不静默覆盖**。
- 可选「滚动保留 N 份」，但只删程序自己写的旧份，不碰别人的文件。
- 真要覆盖必须显式 `--force`，且落审计。

### 其他待定

- 冲突：远端分叉不强推、不自动合并，交给人处理（现状已如此）。
- 内容范围：全档案 vs 只要关键文件（`routines.json` / `alarms.json` / `.ics`）。
- 触发时机：每日自动 / 手动 / 改配置后立刻验一次。

## 限制

- 不支持 SSH 直连（本层只走 HTTPS + token）；需要 SSH 请用 `gitarchive` 配 SSH 远端。
- 远端已有分叉时 push 会被拒，代码**不会强推**；按报错手动处理后再跑。
- 只推当前 `branch`，不删远端的旧日期目录；清理旧副本由仓库侧自行决定。
- 每家独立镜像目录（`<remote_mirror_root>/<provider>-<脱敏 repo 标签>-<sha256 短摘要>`），
  不碰 `gitarchive` 的 `~/RTC-archive`。
