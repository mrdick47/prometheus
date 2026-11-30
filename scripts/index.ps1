# Prometheus indexer entry point (Windows). Finds the drive root from its own path.
# Usage: .\scripts\index.ps1 build|update|rebuild|verify|status|remove|query|pause|resume|cancel|jobs <source|all> [options]
$ErrorActionPreference = 'Stop'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = Split-Path -Parent $ScriptDir
. (Join-Path $ScriptDir 'lib\drive-tools.ps1')
# the drive's apps\python first (torch seed); venv-index / PATH only with a warning
try { $Py = Get-PrometheusPython $Root } catch { Write-Error "index: $_"; exit 2 }
$env:PYTHONPATH = if ($env:PYTHONPATH) { "$ScriptDir;$env:PYTHONPATH" } else { $ScriptDir }
& $Py -m prometheus_index @args
exit $LASTEXITCODE
