# Shared by torch.ps1 and lib/prometheus.ps1 (dot-sourced): stop a process and everything it started.
# Keep this file ASCII-only (Windows PowerShell 5.1 reads BOM-less files as ANSI).
#
# Stop-Process ends one process only and orphans its children (a chain's python, the tesseract.exe
# workers), and once the parent is gone taskkill /T can no longer find them, so the tree is killed
# FIRST, while the parent is still alive. taskkill writes to stderr when the process is already gone
# or access is denied; under $ErrorActionPreference = 'Stop' Windows PowerShell 5.1 turns that into a
# terminating error, hence the try/catch. Off Windows (tests) there is no taskkill: Stop-Process only.
function Test-WindowsHost { return (($PSVersionTable.PSVersion.Major -lt 6) -or $IsWindows) }

function Stop-ProcessTree([int]$ProcId, [switch]$Force) {
    $win = Test-WindowsHost
    if ($win) {
        try { & taskkill.exe /PID $ProcId /T /F 2>&1 | Out-Null } catch { }
    }
    Stop-Process -Id $ProcId -Force:($Force -or $win) -ErrorAction SilentlyContinue
}



# Stale-PID check: a pidfile may name a reused PID. Before taskkill /T /F or Stop-Process,
# confirm the process name (or image) matches what we expect; otherwise leave it alone.
# RAG is tighter than a process-name match: any python/py is not enough (see Test-RagPid).

function Get-PidProcessNames([int]$ProcId) {
    $p = Get-Process -Id $ProcId -ErrorAction SilentlyContinue
    if (-not $p) { return @() }
    $names = @($p.ProcessName)
    try {
        $path = $p.MainModule.FileName
        if ($path) {
            $names += [IO.Path]::GetFileName($path)
            $names += [IO.Path]::GetFileNameWithoutExtension($path)
        }
    } catch { }
    return @($names | Where-Object { $_ })
}

function Get-ExpectedImages([string]$Name) {
    switch -Regex ($Name) {
        '^(kiwix-serve|kiwix)$' { return @('kiwix-serve') }
        '^(RAG|rag)$' { return @('python', 'python3', 'py') }
        'llamafile' { return @('llamafile') }
        default { return @($Name) }
    }
}

function Test-PidImage([int]$ProcId, [string[]]$Expected) {
    $got = @(Get-PidProcessNames $ProcId | ForEach-Object { $_.ToLowerInvariant() })
    if (-not $got) { return $false }
    foreach ($e in @($Expected)) {
        if (-not $e) { continue }
        $stem = [IO.Path]::GetFileNameWithoutExtension($e).ToLowerInvariant()
        $leaf = [IO.Path]::GetFileName($e).ToLowerInvariant()
        if ($got -contains $stem -or $got -contains $leaf) { return $true }
        if ($stem -eq 'llamafile') {
            foreach ($g in $got) { if ($g -like '*llamafile*') { return $true } }
        }
    }
    return $false
}

function Get-PidCommandInfo([int]$ProcId) {
    # Path and CommandLine of a process. PS 5.1: Get-CimInstance Win32_Process, then
    # Get-WmiObject, then Get-Process MainModule/Path. $null if neither can be read.
    $path = $null
    $cmd = $null
    try {
        $c = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$ProcId" -ErrorAction Stop
        if ($c) { $path = $c.ExecutablePath; $cmd = $c.CommandLine }
    } catch {
        try {
            $c = Get-WmiObject -Class Win32_Process -Filter "ProcessId=$ProcId" -ErrorAction Stop
            if ($c) { $path = $c.ExecutablePath; $cmd = $c.CommandLine }
        } catch { }
    }
    if (-not $path) {
        try {
            $p = Get-Process -Id $ProcId -ErrorAction Stop
            try { $path = $p.MainModule.FileName } catch { }
            if (-not $path) { try { $path = $p.Path } catch { } }
        } catch { }
    }
    # Non-Windows (and a last resort on Windows): /proc/<pid>/cmdline and exe.
    if ((-not $path -or -not $cmd) -and (Test-Path -LiteralPath '/proc')) {
        $procDir = Join-Path '/proc' ([string]$ProcId)
        if (Test-Path -LiteralPath $procDir) {
            if (-not $cmd) {
                try {
                    $bytes = [IO.File]::ReadAllBytes((Join-Path $procDir 'cmdline'))
                    $cmd = ([Text.Encoding]::UTF8.GetString($bytes) -replace [char]0, ' ')
                } catch { }
            }
            if (-not $path) {
                try { $path = (Get-Item -LiteralPath (Join-Path $procDir 'exe') -ErrorAction Stop).Target } catch { }
            }
        }
    }
    if (-not $path -and -not $cmd) { return $null }
    return @{ Path = $path; CommandLine = $cmd }
}

function Get-NormalizedPath([string]$P) {
    if (-not $P) { return '' }
    return (($P -replace '\\', '/').Trim().TrimEnd('/').ToLowerInvariant())
}

function Test-IsDrivePython([string]$Path, [string]$Root) {
    if (-not $Path -or -not $Root) { return $false }
    $got = Get-NormalizedPath $Path
    foreach ($leaf in @('apps/python/python.exe', 'apps/python/python')) {
        $want = Get-NormalizedPath (Join-Path $Root $leaf)
        if ($got -and $want -and ($got -eq $want)) { return $true }
    }
    return $false
}

function Test-RagPid([int]$ProcId, [string]$Root) {
    # Accept only the drive's apps\python\python.exe, or a command line that contains
    # prometheus_index.rag. If neither the path nor the command line can be read, skip
    # (do not kill): a reused PID owned by some other python must not be taken down.
    $info = Get-PidCommandInfo $ProcId
    if (-not $info) { return $false }
    $path = [string]$info.Path
    $cmd = [string]$info.CommandLine
    if (-not $path -and -not $cmd) { return $false }
    if ($cmd -and ($cmd -match 'prometheus_index\.rag')) { return $true }
    if (Test-IsDrivePython $path $Root) { return $true }
    return $false
}

function Confirm-PidImage {
    param([int]$ProcId, [string]$Name, [string[]]$Image, [string]$Root)
    if ($Name -match '^(RAG|rag)$') {
        if (Test-RagPid -ProcId $ProcId -Root $Root) { return $true }
        $p = Get-Process -Id $ProcId -ErrorAction SilentlyContinue
        if (-not $p) { return $false }
        $info = Get-PidCommandInfo $ProcId
        if (-not $info -or (-not $info.Path -and -not $info.CommandLine)) {
            Write-Warning ("stale PID {0}: cannot read image path or command line; not killing it" -f $ProcId)
        } else {
            Write-Warning ("stale PID {0} is not the drive python or prometheus_index.rag; not killing it (the PID was reused)" -f $ProcId)
        }
        return $false
    }
    $want = if ($Image -and $Image.Count) { @($Image) } else { Get-ExpectedImages $Name }
    if (Test-PidImage -ProcId $ProcId -Expected $want) { return $true }
    $p = Get-Process -Id $ProcId -ErrorAction SilentlyContinue
    if (-not $p) { return $false }
    $got = $p.ProcessName
    Write-Warning ("stale PID {0} is {1}, not {2}; not killing it (the PID was reused)" -f $ProcId, $got, ($want -join '/'))
    return $false
}
