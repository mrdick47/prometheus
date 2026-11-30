# Drive-first tool resolution, dot-sourced by torch.ps1, index.ps1 and torch-chain.ps1.
# Every program Prometheus runs comes from the drive (apps\..., installed by `torch seed` from
# apps\_offline); anything else is a fallback that is said out loud, never silent.

function Get-PrometheusPython([string]$Root) {
    # $PROMETHEUS_PYTHON (on purpose) -> <drive>\apps\python (seeded, self-contained) ->
    # run\venv-index (needs the system Python it was made from) -> python on PATH. Last two warn.
    if ($env:PROMETHEUS_PYTHON) { return $env:PROMETHEUS_PYTHON }
    $drivePy = Join-Path $Root 'apps\python\python.exe'
    if (Test-Path -LiteralPath $drivePy) { return $drivePy }
    $venv = Join-Path $Root 'run\venv-index\Scripts\python.exe'
    if (Test-Path -LiteralPath $venv) {
        Write-Warning "Python: using run\venv-index, which depends on the system Python it was created from (not on the drive). Run 'torch seed' to install the drive's own Python (apps\python)."
        return $venv
    }
    foreach ($n in 'python', 'python3', 'py') {
        $cmd = Get-Command $n -ErrorAction SilentlyContinue
        if ($cmd) {
            Write-Warning "Python: using $($cmd.Source) from PATH (not on the drive). Run 'torch seed' to install the drive's own Python (apps\python)."
            return $cmd.Source
        }
    }
    throw "Python not found: expected $drivePy (run 'torch seed'; see README 'Setup / seeding a drive')"
}

function Read-ToolsManifest([string]$ScriptDir) {
    $m = Join-Path $ScriptDir 'prometheus_index\tools-manifest.json'
    if ($env:PROMETHEUS_TOOLS_MANIFEST) { $m = $env:PROMETHEUS_TOOLS_MANIFEST }
    return (Get-Content -LiteralPath $m -Raw | ConvertFrom-Json)
}

function Get-ToolsRunner([string]$Root, [string]$ScriptDir, [string[]]$Drives) {
    # Python that runs `torch seed` / `torch tools`: a bare copy of the pinned embeddable Python
    # in <Root>\apps\_runner (standard library + this drive's scripts), unpacked from apps\_offline
    # after a sha256 check. It is never apps\python, so an update can swap apps\python. Off Windows
    # (tests) and when no pinned zip is on any drive: the normal Python, with a warning.
    $isWin = ($PSVersionTable.PSVersion.Major -lt 6) -or $IsWindows
    if (-not $isWin) { return (Get-PrometheusPython $Root) }
    $py = (Read-ToolsManifest $ScriptDir).tools.python
    $zip = $null
    $art = $py.artifacts | Where-Object { $_.file -eq $py.install.from } | Select-Object -First 1
    foreach ($d in @($Root) + @($Drives)) {
        if (-not $d) { continue }
        $c = Join-Path $d "apps\_offline\python\$($art.file)"
        if (Test-Path -LiteralPath $c) { $zip = $c; break }
    }
    $runner = Join-Path $Root 'apps\_runner'
    $exe = Join-Path $runner 'python.exe'
    $stamp = Join-Path $runner '.runner-sha256'
    if ((Test-Path -LiteralPath $exe) -and (Test-Path -LiteralPath $stamp) -and
        ((Get-Content -LiteralPath $stamp -Raw).Trim() -eq $art.sha256)) { return $exe }
    if (-not $zip) {
        Write-Warning "no pinned $($art.file) in apps\_offline: running the tools with the normal Python instead of a separate runner (updating apps\python itself then needs the runner: torch tools fetch python first)"
        return (Get-PrometheusPython $Root)
    }
    Install-ToolsRunner $zip $art.sha256 $runner
    return $exe
}

function Install-ToolsRunner([string]$Zip, [string]$Sha256, [string]$Runner) {
    # unpack the pinned embeddable Python (sha256-checked) into $Runner with a ._pth of: its
    # stdlib zip, itself, and the drive's scripts folder (apps\_runner -> ..\..\scripts)
    $got = (Get-FileHash -Algorithm SHA256 -LiteralPath $Zip).Hash.ToLower()
    if ($got -ne $Sha256) { throw "$Zip sha256 $got is not the pinned $Sha256; not used" }
    if (Test-Path -LiteralPath $Runner) { Remove-Item -LiteralPath $Runner -Recurse -Force }
    Expand-Archive -LiteralPath $Zip -DestinationPath $Runner -Force
    $pth = Get-ChildItem -LiteralPath $Runner -Filter 'python3*._pth' | Select-Object -First 1
    if (-not $pth) { throw "$Zip has no python3*._pth (not an embeddable Python)" }
    [IO.File]::WriteAllText($pth.FullName, ($pth.Name -replace '\._pth$', '.zip') + "`r`n.`r`n..\..\scripts`r`n")
    Set-Content -LiteralPath (Join-Path $Runner '.runner-sha256') -Value $Sha256 -NoNewline
}
