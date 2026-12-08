# Start the optional AI after the library is healthy. Never stops kiwix.
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet("low", "mid", "high", "auto")]
    [string]$Tier,
    [switch]$Force,
    [switch]$Help
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

if ($Help) {
    @"
Usage: start-ai.ps1 [-Tier] <low|mid|high|auto>   (default auto: highest tier that fits)

Start llamafile for the chosen tier, and a RAG helper if RAG_SERVER is
set in config/prometheus.conf. The library must already be healthy;
this script will not start or stop kiwix-serve. If the AI fails, the
library is left running.

  -Force   Start even if host.conf says library_only or the CPU is at
           or above the pause temperature
  -Help    Show this help

If script execution is blocked:
  powershell -ExecutionPolicy Bypass -File .\scripts\start-ai.ps1 -Tier mid
"@
    exit 0
}
if (-not $Tier) { $Tier = "auto" }

. (Join-Path $PSScriptRoot "lib\prometheus.ps1")
Initialize-Prometheus
try {
    [void](Get-PrometheusVramOverride)   # a bad PROMETHEUS_VRAM_GB stops here, before anything starts
}
catch {
    Write-Host "start-ai: $($_.Exception.Message)"
    exit 2
}
if (-not $Force) {
    $ai = Test-PrometheusAiPermitted
    if (-not $ai.Ok) {
        Write-PrometheusLog -Level INFO -Message $ai.Reason
        exit 0
    }
}
try {
    $code = Start-PrometheusAi -Tier $Tier
}
catch {
    # a bad override (e.g. PROMETHEUS_VRAM_GB=abc): say so plainly and exit 2 instead of a stack trace
    Write-Host "start-ai: $($_.Exception.Message)"
    exit 2
}
exit $code
