# Verify the pinned AI model files under a drive root against scripts\models.manifest
# (size, then SHA-256 with Get-FileHash). A file that is not on the drive is only reported;
# a file whose size or hash differs is a MISMATCH and the exit code is 1. Reads only.
[CmdletBinding()]
param(
    [string]$Root,
    [string]$Manifest,
    [switch]$Help
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

if ($Help) {
    @"
Usage: verify-models.ps1 [-Root <drive root>] [-Manifest <file>]

Check every model file listed in scripts\models.manifest that is present under the drive
root (default: the folder above scripts\) against its pinned size and SHA-256.
Exit 0 when nothing differs (absent files are only listed), 1 on a mismatch, 2 on a bad manifest.

If script execution is blocked:
  powershell -ExecutionPolicy Bypass -File .\scripts\verify-models.ps1
"@
    exit 0
}

if (-not $Root) { $Root = Split-Path -Parent $PSScriptRoot }
if (-not $Manifest) { $Manifest = Join-Path $PSScriptRoot "models.manifest" }

$mismatches = 0
foreach ($line in (Get-Content -LiteralPath $Manifest)) {
    $text = $line.TrimEnd("`r")
    if (-not $text.Trim() -or $text.TrimStart().StartsWith("#")) { continue }
    $cols = $text -split "`t"
    if ($cols.Count -ne 6 -or $cols[3].Length -ne 64) {
        Write-Host "verify-models: bad manifest line: $text"
        exit 2
    }
    $rel = "$($cols[1])/$($cols[2])"
    $path = Join-Path (Join-Path $Root $cols[1]) $cols[2]
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        Write-Host "absent   $rel"
        continue
    }
    $size = (Get-Item -LiteralPath $path).Length
    if ($size -ne [int64]$cols[4]) {
        Write-Host "MISMATCH $rel : size $size, pinned $($cols[4])"
        $mismatches++
        continue
    }
    $got = (Get-FileHash -Algorithm SHA256 -LiteralPath $path).Hash.ToLower()
    if ($got -ne $cols[3].ToLower()) {
        Write-Host "MISMATCH $rel : sha256 $got, pinned $($cols[3])"
        $mismatches++
        continue
    }
    Write-Host "ok       $rel"
}
if ($mismatches -gt 0) { exit 1 }
exit 0
