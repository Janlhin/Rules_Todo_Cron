#requires -Version 7.4
<#
.SYNOPSIS
    Markdown 结构门禁：扫描受跟踪的 .md，拦截标题层级跳跃、同级重复标题与未闭合围栏代码块。
.NOTES
    只做轻量结构校验，不渲染 HTML、不校验页内锚点（锚点由 check-doc-links.ps1 负责）；
    只依赖 PowerShell 标准库，不引入第三方包。围栏代码块内的 # 行不算标题。
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

$root = Split-Path -Parent $PSScriptRoot
$fenceRe = [regex]'^ {0,3}(`{3,}|~{3,})(.*)$'
$headingRe = [regex]'^ {0,3}(#{1,6})(?:[ \t]+(.*))?$'

Push-Location $root
try {
    $tracked = @(git ls-files)
    if ($LASTEXITCODE -ne 0) {
        # git ls-files 非 0 = 仓库损坏 / 锁 / 权限问题；不能当成「没有结构错误」放行
        [Console]::Error.WriteLine("git ls-files 读取失败（exit $LASTEXITCODE）：无法确认 Markdown 结构")
        exit 1
    }
    $files = @($tracked | Where-Object { $_ -match '\.md$' })
    $errors = @()

    foreach ($rel in $files) {
        $full = Join-Path $root $rel
        $lines = @(Get-Content -LiteralPath $full -Encoding utf8)
        $fenceChar = ''
        $fenceLen = 0
        $fenceLine = 0
        $prevLevel = 0
        $stack = [System.Collections.Generic.Stack[object]]::new()
        $seen = [System.Collections.Generic.HashSet[string]]::new()

        for ($i = 0; $i -lt $lines.Count; $i++) {
            $line = $lines[$i]
            $lineNo = $i + 1
            $m = $fenceRe.Match($line)
            if ($m.Success) {
                $char = $m.Groups[1].Value[0]
                $len = $m.Groups[1].Value.Length
                $info = $m.Groups[2].Value
                if ($fenceLen -eq 0) {
                    # 反引号围栏的 info string 不得含反引号（CommonMark）
                    if ($char -eq '`' -and $info.Contains('`')) { continue }
                    $fenceChar = $char
                    $fenceLen = $len
                    $fenceLine = $lineNo
                    continue
                }
                if ($char -eq $fenceChar -and $len -ge $fenceLen -and $info.Trim().Length -eq 0) {
                    $fenceChar = ''
                    $fenceLen = 0
                    $fenceLine = 0
                }
                continue
            }
            if ($fenceLen -gt 0) { continue }

            $h = $headingRe.Match($line)
            if (-not $h.Success) { continue }
            $level = $h.Groups[1].Value.Length
            $title = if ($null -ne $h.Groups[2]) { $h.Groups[2].Value } else { '' }
            # 去掉 ATX 标题尾部可选的闭合 # 序列
            $title = ($title -replace '[ \t]+#+[ \t]*$', '').Trim()

            if ($prevLevel -gt 0 -and $level -gt $prevLevel + 1) {
                $errors += "$rel`:$lineNo 标题层级跳跃：h$prevLevel → h$level（$title）"
            }

            while ($stack.Count -gt 0 -and $stack.Peek().Level -ge $level) {
                [void]$stack.Pop()
            }
            $parent = if ($stack.Count -gt 0) { $stack.Peek().Title } else { '' }
            $normalized = $title.ToLowerInvariant() -replace '\s+', ' '
            if ($title.Length -gt 0) {
                $key = "$level|$parent|$normalized"
                if (-not $seen.Add($key)) {
                    $errors += "$rel`:$lineNo 同级重复标题：h$level「$title」（父节：$parent）"
                }
            }
            $stack.Push([pscustomobject]@{ Level = $level; Title = $normalized })
            $prevLevel = $level
        }

        if ($fenceLen -gt 0) {
            $errors += "$rel`:$fenceLine 围栏代码块未闭合（$fenceChar × $fenceLen）"
        }
    }

    if ($errors.Count -gt 0) {
        [Console]::Error.WriteLine('Markdown 结构错误：')
        $errors | ForEach-Object { [Console]::Error.WriteLine("  $_") }
        exit 1
    }

    exit 0
}
finally {
    Pop-Location
}
