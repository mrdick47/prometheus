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
