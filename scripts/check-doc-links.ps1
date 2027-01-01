#requires -Version 7.4
<#
.SYNOPSIS
    文档链接门禁：仓库内 Markdown 的相对链接必须指向真实文件，锚点片段必须命中目标标题。
.NOTES
    锚点按 GitHub 标题 slug 规则生成：小写、去标点、空格转 `-`、保留中文等 Unicode 字母；
    围栏代码块里的 `#` 不算标题；同一文档内重复标题依次追加 `-1` / `-2`。
    页内锚点（`#...`）对当前文件校验，`文件.md#...` 对目标 Markdown 文件校验。
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

function ConvertTo-GitHubSlug {
    param([string]$Heading)
    $s = $Heading
    # 行内格式剥成纯文本：图片 / 链接保留显示文字，去 HTML 标签与代码反引号
    $s = [regex]::Replace($s, '!\[([^\]]*)\]\([^)]*\)', '$1')
    $s = [regex]::Replace($s, '\[([^\]]*)\]\([^)]*\)', '$1')
    $s = [regex]::Replace($s, '<[^>]+>', '')
    $s = $s.Replace('`', '')
    # 只留 Unicode 字母 / 数字 / 组合符、空白、`-`、`_`，其余标点符号全部去掉
    $s = [regex]::Replace($s, '[^\p{L}\p{N}\p{M}\s_-]', '')
    $s = $s.ToLowerInvariant()
    return [regex]::Replace($s, '\s', '-')
}

function Get-MarkdownAnchors {
    param([string]$Text)
    $anchors = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::Ordinal)
    $fence = $null
    foreach ($line in ($Text -split '\r?\n')) {
        # 围栏代码块：开栅栏记录标记，闭栅栏须同字符且不短于开栅栏
        if ($line -match '^\s{0,3}(`{3,}|~{3,})') {
            $marker = $Matches[1]
            if ($null -eq $fence) {
                $fence = $marker
            }
            elseif ($marker[0] -eq $fence[0] -and $marker.Length -ge $fence.Length) {
                $fence = $null
            }
            continue
        }
        if ($null -ne $fence) { continue }
        # ATX 标题；结尾的闭合 `#` 串须前置空白才剥离（`## C#` 保留 `c#` 语义）
        if ($line -notmatch '^\s{0,3}#{1,6}\s+(.*?)(?:\s+#+)?\s*$') { continue }
        $base = ConvertTo-GitHubSlug -Heading $Matches[1]
        if ([string]::IsNullOrEmpty($base)) { continue }
        $slug = $base
        $n = 0
        while ($anchors.Contains($slug)) {
            $n++
            $slug = "$base-$n"
        }
        [void]$anchors.Add($slug)
    }
    return , $anchors
}

$script:anchorCache = @{}
function Get-CachedAnchors {
    param([string]$Path)
    if (-not $script:anchorCache.ContainsKey($Path)) {
        $text = Get-Content -LiteralPath $Path -Raw -Encoding utf8
        $script:anchorCache[$Path] = Get-MarkdownAnchors -Text $text
    }
    return $script:anchorCache[$Path]
}

$root = Split-Path -Parent $PSScriptRoot
Push-Location $root
try {
    $tracked = @(git ls-files)
    if ($LASTEXITCODE -ne 0) {
        # git ls-files 非 0 = 仓库损坏 / 锁 / 权限问题；不能当成「没有断链」放行
        [Console]::Error.WriteLine("git ls-files 读取失败（exit $LASTEXITCODE）：无法确认文档链接")
        exit 1
    }
    $files = @($tracked | Where-Object { $_ -match '\.md$' })
    $broken = @()
    $linkRe = [regex]'\]\(([^)\s]+)'

    foreach ($rel in $files) {
        $full = Join-Path $root $rel
        $text = Get-Content -LiteralPath $full -Raw -Encoding utf8
        foreach ($m in $linkRe.Matches($text)) {
            $raw = $m.Groups[1].Value
            if ($raw -match '^(http|https|mailto|tel):') { continue }
            $hashAt = $raw.IndexOf('#')
            $target = if ($hashAt -ge 0) { $raw.Substring(0, $hashAt) } else { $raw }
            $fragment = if ($hashAt -ge 0) { $raw.Substring($hashAt + 1) } else { '' }
            $target = [Uri]::UnescapeDataString($target)
            if ([string]::IsNullOrWhiteSpace($target)) {
                # 页内锚点：目标就是当前文件
                $dest = $full
                $destRel = $rel
            }
            else {
                $base = Split-Path -Parent $full
                $dest = Join-Path $base $target
                if (-not (Test-Path -LiteralPath $dest)) {
                    $broken += "$rel → $raw"
                    continue
                }
                $destRel = $target
            }
            if ([string]::IsNullOrEmpty($fragment)) { continue }
            # 锚点片段只对 Markdown 目标有意义（其他文件里的 # 可能是行号等）
            if ($dest -notmatch '\.md$') { continue }
            $anchor = [Uri]::UnescapeDataString($fragment).ToLowerInvariant()
            if (-not (Get-CachedAnchors -Path $dest).Contains($anchor)) {
                $broken += "$rel → $raw（锚点 #$fragment 未命中 $destRel 的标题）"
            }
        }
    }

    if ($broken.Count -gt 0) {
        [Console]::Error.WriteLine('断链：')
        $broken | ForEach-Object { [Console]::Error.WriteLine("  $_") }
        exit 1
    }

    exit 0
}
finally {
    Pop-Location
}
