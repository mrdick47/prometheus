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

function Confirm-PidImage {
    param([int]$ProcId, [string]$Name, [string[]]$Image)
    $want = if ($Image -and $Image.Count) { @($Image) } else { Get-ExpectedImages $Name }
    if (Test-PidImage -ProcId $ProcId -Expected $want) { return $true }
    $p = Get-Process -Id $ProcId -ErrorAction SilentlyContinue
    if (-not $p) { return $false }
    $got = $p.ProcessName
    Write-Warning ("stale PID {0} is {1}, not {2}; not killing it (the PID was reused)" -f $ProcId, $got, ($want -join '/'))
    return $false
}
