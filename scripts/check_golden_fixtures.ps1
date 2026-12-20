#requires -Version 7.4
<#
.SYNOPSIS
    M1-1 (#220) 黄金样本门禁：逐条跑 contract/golden/fixtures.jsonl，对参考 Python 核逐字节比对。
.NOTES
    任一用例不一致即非零退出；tzdb 版本不一致只作为建议项单独报告，不算样本失败。
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

$root = Split-Path -Parent $PSScriptRoot
$env:PYTHONPATH = Join-Path $root 'code'
python -m unittest discover -s (Join-Path $root 'code/tests') -p 'test_golden_fixtures.py' -v
exit $LASTEXITCODE
