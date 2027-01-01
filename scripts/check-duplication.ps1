#requires -Version 7.4
<#
.SYNOPSIS
    重复代码门禁：pylint duplicate-code 报告的重复行占比必须 < 3%。
.PARAMETER Python
    用来跑 pylint 的解释器；默认 PATH 上的 python。
.NOTES
    扫描范围与 vulture / mypy 一致：生产代码 code/*.py、install.py 与 scripts/*.py，
    排除 code/tests（测试夹具的样板重复不是生产代码重复）。
    最小相似行数保持 pylint 默认 4，不放宽；阈值 3% 由本脚本统一判，不用 fail-under 凑数。
#>
param(
    [string]$Python = 'python'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

$root = Split-Path -Parent $PSScriptRoot
$maxPercent = 3.0

Push-Location $root
try {
    # --fail-under=0：先让 pylint 无条件产出报告，阈值由本脚本判；
    # 否则 R0801 命中会让 pylint 自带评分先变红，看不到实际重复率。
    $output = & $Python -m pylint `
        --disable=all --enable=duplicate-code --reports=y --persistent=n --fail-under=0 `
        --ignore-paths='^code/tests/' code install.py scripts 2>&1
    $pylintExit = $LASTEXITCODE
    # 0 = 无重复块；8 = R0801（refactor 位，重复块命中）。其余为执行/解析错误。
    if ($pylintExit -ne 0 -and $pylintExit -ne 8) {
        [Console]::Error.WriteLine("pylint 执行失败（exit $pylintExit）：")
        $output | ForEach-Object { [Console]::Error.WriteLine("$_") }
        exit 1
    }

    $text = $output -join "`n"
    $pctMatch = [regex]::Match($text, 'percent duplicated lines\s*\|\s*(\d+(?:\.\d+)?)')
    if (-not $pctMatch.Success) {
        [Console]::Error.WriteLine('pylint 报告里没有 percent duplicated lines，无法判定重复率。')
        exit 1
    }
    $pct = [double]$pctMatch.Groups[1].Value
    $dupMatch = [regex]::Match($text, 'nb duplicated lines\s*\|\s*(\d+)')
    $dupLines = if ($dupMatch.Success) { $dupMatch.Groups[1].Value } else { '?' }

    Write-Host ("  重复率 {0:N3}%（阈值 < {1}%，重复行 {2}）" -f $pct, $maxPercent, $dupLines)
    if ($pct -ge $maxPercent) {
        [Console]::Error.WriteLine('重复率未低于 3%：抽出公共逻辑，不要降阈值或放宽最小相似行数。')
        exit 1
    }

    exit 0
}
finally {
    Pop-Location
}
