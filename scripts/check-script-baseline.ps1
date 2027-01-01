#requires -Version 7.4
<#
.SYNOPSIS
    脚本基线门禁：仓库内不得出现 .cmd / .bat，也不得用 cmd 专有调用。
.NOTES
    只扫「项目自写的东西」：CI、hooks、脚本、文档、部署模板（platform/ 与 templates/）。
    第三方工具的启动层
    （例如 npm 在 Windows 上经 cmd.exe 起脚本）属于豁免，需在 docs/decisions/ 登记。
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

$root = Split-Path -Parent $PSScriptRoot
Push-Location $root
try {
    $tracked = @(git ls-files)
    if ($LASTEXITCODE -ne 0) {
        # git ls-files：0 = 成功，非 0 = 仓库损坏 / 锁 / 权限问题；不能当成「没有违规」放行
        [Console]::Error.WriteLine("git ls-files 读取失败（exit $LASTEXITCODE）：无法确认脚本基线")
        exit 1
    }
    $bad = @($tracked | Where-Object { $_ -match '\.(cmd|bat)$' })
    if ($bad.Count -gt 0) {
        [Console]::Error.WriteLine('禁止 .cmd / .bat 文件：')
        $bad | ForEach-Object { [Console]::Error.WriteLine("  $_") }
        exit 1
    }

    $pattern = 'cmd(\.exe)?\s*/c|powershell(\.exe)?\s+-|shell:\s*(cmd|powershell)'
    $paths = @('.github', 'scripts', '.husky', 'platform', 'templates')
    $existing = $paths | Where-Object { Test-Path -LiteralPath $_ }
    if ($existing.Count -gt 0) {
        # 保留 stderr 诊断；git grep：1 = 无匹配，≥2 = 读取失败（参照 check-conflict-markers.ps1）
        $hits = @(git grep -n -E -- $pattern -- $existing)
        if ($LASTEXITCODE -gt 1) {
            [Console]::Error.WriteLine("git grep 读取失败（exit $LASTEXITCODE）：无法确认脚本基线")
            exit 1
        }
        if ($hits.Count -gt 0) {
            [Console]::Error.WriteLine('检测到禁止的脚本基线用法：')
            $hits | ForEach-Object { [Console]::Error.WriteLine("  $_") }
            exit 1
        }
    }

    exit 0
}
finally {
    Pop-Location
}
