# Shared helpers for Prometheus start/stop scripts (Windows PowerShell).
# Dot-sourced by the .ps1 launchers; not meant to be executed directly.

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot 'process-tree.ps1')   # Stop-ProcessTree (shared with torch.ps1)
# host.conf helpers at the library's top level, so they live in the scope of the script that
# dot-sources this library. Dot-sourced inside Initialize-Prometheus they were gone once that
# function returned ("Test-PrometheusAiPermitted is not recognized" in start-ai.ps1).
. (Join-Path $PSScriptRoot 'hostconf.ps1')

function Get-PrometheusRoot {
    if ($env:PROMETHEUS_ROOT) {
        return (Resolve-Path -LiteralPath $env:PROMETHEUS_ROOT).Path
    }
    $libDir = Split-Path -Parent $PSCommandPath
    $scriptsDir = Split-Path -Parent $libDir
    return (Split-Path -Parent $scriptsDir)
}

function Write-PrometheusLog {
    param(
        [Parameter(Mandatory = $true)][string]$Level,
        [Parameter(Mandatory = $true)][string]$Message
    )
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    $line = "[$ts] [$Level] $Message"
    Write-Host $line
    # Safe under StrictMode when no log file is set yet (e.g. while reporting a missing
    # config): the line still goes to the console.
    $logFileVar = Get-Variable -Name PROMETHEUS_LOG_FILE -Scope Script -ErrorAction SilentlyContinue
    if ($logFileVar -and $logFileVar.Value) {
        $dir = Split-Path -Parent $script:PROMETHEUS_LOG_FILE
        if (-not (Test-Path -LiteralPath $dir)) {
            New-Item -ItemType Directory -Path $dir -Force | Out-Null
        }
        Add-Content -LiteralPath $script:PROMETHEUS_LOG_FILE -Value $line
    }
}

function Exit-PrometheusError {
    param([string]$Message)
    Write-PrometheusLog -Level ERROR -Message $Message
    exit 1
}

# Richard, 2026-12-08: "If there are ever any missing files, they should be generated new."
# Config files the launchers and tools read, with the repo default kept in scripts\defaults\
# (scripts\ is deployed, config\ is not). A missing file is created from its default and logged;
# an existing file is never overwritten.
$script:PROMETHEUS_CONFIG_FILES = @("prometheus.conf", "clone.conf", "host.conf", "index.conf", "sources.conf")

# Lines logged before the log file is set (Initialize-PrometheusRuntime); flushed after it.
$script:PROMETHEUS_PENDING_LOG = @()

function Restore-PrometheusMissingConfigs {
    $defaults = Join-Path (Split-Path -Parent $PSScriptRoot) "defaults"
    $configDir = Join-Path $script:PROMETHEUS_ROOT "config"
    $script:PROMETHEUS_PENDING_LOG = @()
    foreach ($name in $script:PROMETHEUS_CONFIG_FILES) {
        $target = Join-Path $configDir $name
        if (Test-Path -LiteralPath $target) { continue }
        $source = Join-Path $defaults $name
        if (-not (Test-Path -LiteralPath $source)) {
            $script:PROMETHEUS_PENDING_LOG += @{ Level = "WARN"; Message = "config\$name is missing and there is no default in $defaults" }
            continue
        }
        if (-not (Test-Path -LiteralPath $configDir)) {
            New-Item -ItemType Directory -Path $configDir -Force | Out-Null
        }
        # Copy to a temp name with a unique suffix, then move it into place. [IO.File]::Move
        # without overwrite fails when the target exists (on Windows also on exFAT), so a
        # file that appears meanwhile is kept. A failure here never stops Initialize.
        $tmp = "$target.new-$([guid]::NewGuid().ToString('N'))"
        try {
            Copy-Item -LiteralPath $source -Destination $tmp -ErrorAction Stop
            [System.IO.File]::Move($tmp, $target)
            $script:PROMETHEUS_PENDING_LOG += @{ Level = "INFO"; Message = "config\$name was missing: created it from the repo default (scripts\defaults\$name)" }
        }
        catch {
            if (Test-Path -LiteralPath $target) {
                $script:PROMETHEUS_PENDING_LOG += @{ Level = "INFO"; Message = "config\$name appeared meanwhile: kept the existing file" }
            }
            else {
                $script:PROMETHEUS_PENDING_LOG += @{ Level = "WARN"; Message = "config\$name is missing and could not be created: $($_.Exception.Message)" }
            }
        }
        finally {
            Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
        }
    }
}

function Write-PrometheusPendingLog {
    foreach ($m in @($script:PROMETHEUS_PENDING_LOG)) {
        Write-PrometheusLog -Level $m.Level -Message $m.Message
    }
    $script:PROMETHEUS_PENDING_LOG = @()
}

function Read-PrometheusConfig {
    $conf = Join-Path $script:PROMETHEUS_ROOT "config\prometheus.conf"
    if (-not (Test-Path -LiteralPath $conf)) {
        Exit-PrometheusError "config not found: $conf"
    }
    Get-Content -LiteralPath $conf | ForEach-Object {
        $line = $_.Trim()
        if ($line -eq "" -or $line.StartsWith("#")) { return }
        $eq = $line.IndexOf("=")
        if ($eq -lt 1) { return }
        $key = $line.Substring(0, $eq).Trim()
        $value = $line.Substring($eq + 1)
        if (-not $key) { return }
        $existing = [Environment]::GetEnvironmentVariable($key)
        if ($null -ne $existing -and $existing -ne "") {
            Set-Variable -Name $key -Value $existing -Scope Script
        }
        else {
            Set-Variable -Name $key -Value $value -Scope Script
        }
    }
}

function Set-PrometheusDefaults {
    if (-not (Get-Variable -Name PROMETHEUS_BIND -Scope Script -ErrorAction SilentlyContinue)) { $script:PROMETHEUS_BIND = "0.0.0.0" }
    if (-not (Get-Variable -Name KIWIX_PORT -Scope Script -ErrorAction SilentlyContinue)) { $script:KIWIX_PORT = "8080" }
    if (-not (Get-Variable -Name KIWIX_HEALTH_PATH -Scope Script -ErrorAction SilentlyContinue)) { $script:KIWIX_HEALTH_PATH = "/" }
    if (-not (Get-Variable -Name LLAMAFILE_PORT -Scope Script -ErrorAction SilentlyContinue)) { $script:LLAMAFILE_PORT = "8081" }
    if (-not (Get-Variable -Name LLAMAFILE_HEALTH_PATH -Scope Script -ErrorAction SilentlyContinue)) { $script:LLAMAFILE_HEALTH_PATH = "/v1/models" }
    if (-not (Get-Variable -Name LLAMAFILE_ARGS -Scope Script -ErrorAction SilentlyContinue)) { $script:LLAMAFILE_ARGS = "--server" }
    if (-not (Get-Variable -Name RAG_PORT -Scope Script -ErrorAction SilentlyContinue) -or -not $script:RAG_PORT) { $script:RAG_PORT = "8082" }
    if (-not (Get-Variable -Name RAG_HEALTH_PATH -Scope Script -ErrorAction SilentlyContinue) -or -not $script:RAG_HEALTH_PATH) { $script:RAG_HEALTH_PATH = "/" }
    if (-not (Get-Variable -Name RAG_SERVER -Scope Script -ErrorAction SilentlyContinue)) { $script:RAG_SERVER = "" }
    if (-not (Get-Variable -Name HEALTH_TIMEOUT_SEC -Scope Script -ErrorAction SilentlyContinue)) { $script:HEALTH_TIMEOUT_SEC = "45" }
    if (-not (Get-Variable -Name HEALTH_POLL_SEC -Scope Script -ErrorAction SilentlyContinue)) { $script:HEALTH_POLL_SEC = "0.5" }
    if (-not (Get-Variable -Name LIBRARY_DIR -Scope Script -ErrorAction SilentlyContinue)) { $script:LIBRARY_DIR = "library" }
    if (-not (Get-Variable -Name APPS_DIR -Scope Script -ErrorAction SilentlyContinue)) { $script:APPS_DIR = "apps" }
    if (-not (Get-Variable -Name MODELS_DIR -Scope Script -ErrorAction SilentlyContinue)) { $script:MODELS_DIR = "models" }
    if (-not (Get-Variable -Name INDEX_DIR -Scope Script -ErrorAction SilentlyContinue)) { $script:INDEX_DIR = "index" }
    if (-not (Get-Variable -Name RUN_DIR -Scope Script -ErrorAction SilentlyContinue)) { $script:RUN_DIR = "run" }
    if (-not (Get-Variable -Name LOG_DIR -Scope Script -ErrorAction SilentlyContinue)) { $script:LOG_DIR = "run\logs" }
    if (-not (Get-Variable -Name KIWIX_SERVE -Scope Script -ErrorAction SilentlyContinue)) { $script:KIWIX_SERVE = "" }
    if (-not (Get-Variable -Name LLAMAFILE -Scope Script -ErrorAction SilentlyContinue)) { $script:LLAMAFILE = "" }
    if (-not (Get-Variable -Name HIGH_MIN_RAM_GB -Scope Script -ErrorAction SilentlyContinue)) { $script:HIGH_MIN_RAM_GB = "32" }
    if (-not (Get-Variable -Name HIGH_REQUIRES_DISCRETE_GPU -Scope Script -ErrorAction SilentlyContinue)) { $script:HIGH_REQUIRES_DISCRETE_GPU = "1" }
    if (-not (Get-Variable -Name MID_MIN_RAM_GB -Scope Script -ErrorAction SilentlyContinue)) { $script:MID_MIN_RAM_GB = "16" }
    if (-not (Get-Variable -Name MID_GPU_MIN_RAM_GB -Scope Script -ErrorAction SilentlyContinue)) { $script:MID_GPU_MIN_RAM_GB = "8" }
    if (-not (Get-Variable -Name LOW_MIN_RAM_GB -Scope Script -ErrorAction SilentlyContinue)) { $script:LOW_MIN_RAM_GB = "8" }
    # Three chat tiers (low, mid, high), Rick 2026-12-07:
    #   high = NVIDIA GPU with >= HIGH_MIN_VRAM_GB VRAM (POSEIDON: 16 GiB)
    #   mid  = NVIDIA GPU with >= MID_MIN_VRAM_GB VRAM (6-8 GiB GPUs), or a strong CPU
    #          (>= MID_CPU_MIN_THREADS logical processors) with >= MID_CPU_MIN_RAM_GB RAM
    #   low  = everything else (CPU-only laptops, ~16 GiB or 8 GiB RAM)
    if (-not (Get-Variable -Name HIGH_MIN_VRAM_GB -Scope Script -ErrorAction SilentlyContinue)) { $script:HIGH_MIN_VRAM_GB = "12" }
    if (-not (Get-Variable -Name MID_MIN_VRAM_GB -Scope Script -ErrorAction SilentlyContinue)) { $script:MID_MIN_VRAM_GB = "6" }
    if (-not (Get-Variable -Name MID_CPU_MIN_RAM_GB -Scope Script -ErrorAction SilentlyContinue)) { $script:MID_CPU_MIN_RAM_GB = "32" }
    if (-not (Get-Variable -Name MID_CPU_MIN_THREADS -Scope Script -ErrorAction SilentlyContinue)) { $script:MID_CPU_MIN_THREADS = "12" }
}

function Get-PrometheusAbs {
    param([string]$PathValue)
    if ([string]::IsNullOrEmpty($PathValue)) { return "" }
    if ([System.IO.Path]::IsPathRooted($PathValue)) { return $PathValue }
    return (Join-Path $script:PROMETHEUS_ROOT $PathValue)
}

function Initialize-PrometheusRuntime {
    $script:LIBRARY_DIR = Get-PrometheusAbs $script:LIBRARY_DIR
    $script:APPS_DIR = Get-PrometheusAbs $script:APPS_DIR
    $script:MODELS_DIR = Get-PrometheusAbs $script:MODELS_DIR
    $script:INDEX_DIR = Get-PrometheusAbs $script:INDEX_DIR
    $script:RUN_DIR = Get-PrometheusAbs $script:RUN_DIR
    $script:LOG_DIR = Get-PrometheusAbs $script:LOG_DIR
    foreach ($d in @($script:RUN_DIR, $script:LOG_DIR)) {
        if (-not (Test-Path -LiteralPath $d)) {
            New-Item -ItemType Directory -Path $d -Force | Out-Null
        }
    }
    $script:KIWIX_PID_FILE = Join-Path $script:RUN_DIR "kiwix-serve.pid"
    $script:LLAMAFILE_PID_FILE = Join-Path $script:RUN_DIR "llamafile.pid"
    $script:RAG_PID_FILE = Join-Path $script:RUN_DIR "rag.pid"
    $script:PROMETHEUS_LOG_FILE = Join-Path $script:LOG_DIR "prometheus.log"
}

function Get-PrometheusOsArch {
    $arch = $env:PROCESSOR_ARCHITECTURE
    if ($arch -eq "AMD64" -or $arch -eq "X64") { $archName = "x86_64" }
    elseif ($arch -eq "ARM64") { $archName = "arm64" }
    else { $archName = $arch }
    return "windows-$archName"
}

function Find-PrometheusExe {
    param([string[]]$Names)
    $osArch = Get-PrometheusOsArch
    foreach ($name in $Names) {
        foreach ($cand in @(
                (Join-Path (Join-Path $script:APPS_DIR "kiwix-tools") $name),   # torch seed
                (Join-Path $script:APPS_DIR $name),
                (Join-Path (Join-Path $script:APPS_DIR $osArch) $name),
                (Join-Path (Join-Path $script:APPS_DIR "windows") $name),
                (Join-Path (Join-Path $script:APPS_DIR "windows-x86_64") $name)
            )) {
            if (Test-Path -LiteralPath $cand) { return $cand }
        }
    }
    return $null
}

function Resolve-KiwixServe {
    if ($script:KIWIX_SERVE) {
        $script:KIWIX_SERVE = Get-PrometheusAbs $script:KIWIX_SERVE
        if (-not (Test-Path -LiteralPath $script:KIWIX_SERVE)) {
            Exit-PrometheusError "KIWIX_SERVE not found: $($script:KIWIX_SERVE)"
        }
        return
    }
    $found = Find-PrometheusExe -Names @("kiwix-serve.exe", "kiwix-serve")
    if (-not $found) {
        Exit-PrometheusError "kiwix-serve not found under $($script:APPS_DIR) (set KIWIX_SERVE in config or the environment)"
    }
    $script:KIWIX_SERVE = $found
}

function Resolve-LlamafileRuntime {
    if ($script:LLAMAFILE) {
        $script:LLAMAFILE = Get-PrometheusAbs $script:LLAMAFILE
        return (Test-Path -LiteralPath $script:LLAMAFILE)
    }
    $found = Find-PrometheusExe -Names @("llamafile.exe", "llamafile")
    if ($found) {
        $script:LLAMAFILE = $found
        return $true
    }
    return $false
}

function Get-PrometheusZims {
    if (-not (Test-Path -LiteralPath $script:LIBRARY_DIR)) { return @() }
    return @(Get-ChildItem -LiteralPath $script:LIBRARY_DIR -File -Filter *.zim)
}

function Get-PrometheusUrl {
    param([string]$Port, [string]$Path)
    if (-not $Path.StartsWith("/")) { $Path = "/$Path" }
    return "http://127.0.0.1:${Port}${Path}"
}

function Test-PrometheusHttpOk {
    param([string]$Url, [int]$TimeoutSec = 5)
    try {
        $handler = $null
        try {
            $handler = New-Object System.Net.Http.HttpClientHandler
            $client = New-Object System.Net.Http.HttpClient($handler)
            $client.Timeout = [TimeSpan]::FromSeconds($TimeoutSec)
            $response = $client.GetAsync($Url).GetAwaiter().GetResult()
            $code = [int]$response.StatusCode
            $client.Dispose()
            return ($code -ge 200 -and $code -lt 400)
        }
        finally {
            if ($handler) { $handler.Dispose() }
        }
    }
    catch {
        try {
            $req = [System.Net.WebRequest]::Create($Url)
            $req.Timeout = $TimeoutSec * 1000
            $req.Method = "GET"
            $resp = $req.GetResponse()
            $resp.Close()
            return $true
        }
        catch {
            return $false
        }
    }
}

function Wait-PrometheusHealthy {
    # With -PidFile, gives up as soon as that process has exited instead of waiting out the timeout.
    param([string]$Name, [string]$Port, [string]$Path, [int]$TimeoutSec, [string]$PidFile = "")
    $url = Get-PrometheusUrl -Port $Port -Path $Path
    $start = Get-Date
    $poll = [double]$script:HEALTH_POLL_SEC
    if ($poll -le 0) { $poll = 0.5 }
    while ($true) {
        if (Test-PrometheusHttpOk -Url $url -TimeoutSec 3) {
            Write-PrometheusLog -Level INFO -Message "$Name is healthy at $url"
            return $true
        }
        if ($PidFile) {
            $procId = Get-PrometheusPid -File $PidFile
            if ($procId -and -not (Test-PrometheusPidRunning -ProcessId $procId)) {
                Write-PrometheusLog -Level ERROR -Message "$Name (PID $procId) exited before it became healthy at $url"
                return $false
            }
        }
        if (((Get-Date) - $start).TotalSeconds -ge $TimeoutSec) {
            Write-PrometheusLog -Level ERROR -Message "$Name did not become healthy at $url within ${TimeoutSec}s"
            return $false
        }
        Start-Sleep -Milliseconds ([int]($poll * 1000))
    }
}

function Get-PrometheusPid {
    param([string]$File)
    if (-not (Test-Path -LiteralPath $File)) { return $null }
    $raw = (Get-Content -LiteralPath $File -Raw).Trim()
    if (-not $raw) { return $null }
    return [int]$raw
}

function Test-PrometheusPidRunning {
    param([int]$ProcessId)
    try {
        $p = Get-Process -Id $ProcessId -ErrorAction Stop
        return $null -ne $p
    }
    catch {
        return $false
    }
}

function Test-PrometheusAlive {
    param([string]$PidFile, [string]$Port, [string]$Path)
    $procId = Get-PrometheusPid -File $PidFile
    if ($procId -and (Test-PrometheusPidRunning -ProcessId $procId)) {
        return $true
    }
    return (Test-PrometheusHttpOk -Url (Get-PrometheusUrl -Port $Port -Path $Path) -TimeoutSec 2)
}

function Start-PrometheusProcess {
    param([string]$PidFile, [string]$LogFile, [string]$FilePath, [string[]]$Arguments)
    $dir = Split-Path -Parent $LogFile
    if (-not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
    if (-not (Test-Path -LiteralPath $LogFile)) {
        New-Item -ItemType File -Path $LogFile -Force | Out-Null
    }
    $argString = ($Arguments | ForEach-Object {
            if ($_ -match '\s') { '"{0}"' -f $_ } else { $_ }
        }) -join " "
    $errFile = "$LogFile.err"
    if (-not (Test-Path -LiteralPath $errFile)) {
        New-Item -ItemType File -Path $errFile -Force | Out-Null
    }
    $proc = Start-Process -FilePath $FilePath -ArgumentList $argString -WindowStyle Hidden -PassThru -RedirectStandardOutput $LogFile -RedirectStandardError $errFile
    Set-Content -LiteralPath $PidFile -Value $proc.Id
    return $proc.Id
}

function Start-PrometheusLibrary {
    if (Test-PrometheusAlive -PidFile $script:KIWIX_PID_FILE -Port $script:KIWIX_PORT -Path $script:KIWIX_HEALTH_PATH) {
        Write-PrometheusLog -Level INFO -Message "kiwix-serve is already running"
        return $true
    }
    Resolve-KiwixServe
    $zims = Get-PrometheusZims
    if ($zims.Count -eq 0) {
        Exit-PrometheusError "no .zim files in $($script:LIBRARY_DIR); cannot start the library"
    }
    $log = Join-Path $script:LOG_DIR "kiwix-serve.log"
    Write-PrometheusLog -Level INFO -Message "starting kiwix-serve on port $($script:KIWIX_PORT) with $($zims.Count) ZIM file(s)"
    $args = @("--port", $script:KIWIX_PORT, "--address", $script:PROMETHEUS_BIND) + @($zims.FullName)
    Start-PrometheusProcess -PidFile $script:KIWIX_PID_FILE -LogFile $log -FilePath $script:KIWIX_SERVE -Arguments $args | Out-Null
    if (-not (Wait-PrometheusHealthy -Name "kiwix-serve" -Port $script:KIWIX_PORT -Path $script:KIWIX_HEALTH_PATH -TimeoutSec ([int]$script:HEALTH_TIMEOUT_SEC) -PidFile $script:KIWIX_PID_FILE)) {
        Write-PrometheusLog -Level ERROR -Message "kiwix-serve failed to start; see $log"
        return $false
    }
    return $true
}

function Get-PrometheusRamGb {
    if ($env:PROMETHEUS_RAM_GB) { return [int]$env:PROMETHEUS_RAM_GB }
    $cs = Get-CimInstance -ClassName Win32_ComputerSystem
    return [int][Math]::Floor($cs.TotalPhysicalMemory / 1GB)
}

function Get-PrometheusGpu {
    if ($env:PROMETHEUS_FORCE_GPU -ne $null -and $env:PROMETHEUS_FORCE_GPU -ne "") {
        $script:PROMETHEUS_HAS_DISCRETE_GPU = [int]$env:PROMETHEUS_FORCE_GPU
        $script:PROMETHEUS_GPU_NOTE = "forced ($($env:PROMETHEUS_FORCE_GPU))"
        return
    }
    $script:PROMETHEUS_HAS_DISCRETE_GPU = 0
    $script:PROMETHEUS_GPU_NOTE = "none detected"
    try {
        $cards = @(Get-CimInstance -ClassName Win32_VideoController)
        foreach ($card in $cards) {
            $name = [string]$card.Name
            if ($name -match 'NVIDIA|GeForce|AMD|Radeon|Intel Arc') {
                $script:PROMETHEUS_HAS_DISCRETE_GPU = 1
                $script:PROMETHEUS_GPU_NOTE = $name
                return
            }
            if ($name) { $script:PROMETHEUS_GPU_NOTE = $name }
        }
    }
    catch {
        $script:PROMETHEUS_GPU_NOTE = "detection failed"
    }
}

function ConvertFrom-NvidiaSmiMemory {
    # nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits prints MiB, one GPU per
    # line (e.g. "16376"). Returns the largest GPU in GiB, or 0 when there is no usable line.
    param([string]$Text)
    $best = 0.0
    foreach ($line in (($Text -replace "`r", "") -split "`n")) {
        $t = $line.Trim()
        if ($t -match '^([0-9]+(?:\.[0-9]+)?)\s*(MiB|MB)?$') {
            $gib = [double]$Matches[1] / 1024
            if ($gib -gt $best) { $best = $gib }
        }
    }
    return [Math]::Round($best, 1)
}

function Get-PrometheusProperty {
    # Property value or $null; safe under Set-StrictMode when the property does not exist.
    param($Object, [string]$Name)
    $prop = $Object.PSObject.Properties[$Name]
    if ($prop) { return $prop.Value }
    return $null
}

function Get-PrometheusNvidiaVramGb {
    # Largest NVIDIA GPU memory in GiB (0 = no NVIDIA GPU found). Sources, in order:
    # PROMETHEUS_VRAM_GB (override, tests), nvidia-smi, then on Windows the display-adapter
    # registry value HardwareInformation.qwMemorySize (Win32_VideoController.AdapterRAM is a
    # 32-bit value and caps at 4 GiB, so it is not used).
    $override = Get-PrometheusVramOverride
    if ($null -ne $override) { return $override }
    $smi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
    if ($smi) {
        try {
            $out = & $smi.Source --query-gpu=memory.total --format=csv,noheader,nounits 2>$null
            $gb = ConvertFrom-NvidiaSmiMemory (($out | Out-String))
            if ($gb -gt 0) { return $gb }
        }
        catch {
            Write-PrometheusLog -Level INFO -Message "nvidia-smi failed ($($_.Exception.Message)); trying the registry"
        }
    }
    if ($env:OS -eq "Windows_NT") {
        $best = 0.0
        $class = "HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
        foreach ($key in @(Get-ChildItem -LiteralPath $class -ErrorAction SilentlyContinue)) {
            try {
                $props = Get-ItemProperty -LiteralPath $key.PSPath -ErrorAction Stop
                # a key without the property is normal (StrictMode would throw on $props.Name)
                $desc = [string](Get-PrometheusProperty -Object $props -Name "DriverDesc")
                if ($desc -notmatch 'NVIDIA') { continue }
                $mem = Get-PrometheusProperty -Object $props -Name "HardwareInformation.qwMemorySize"
                if ($mem -is [byte[]] -and $mem.Length -ge 8) { $mem = [BitConverter]::ToInt64($mem, 0) }
                if ($mem) {
                    $gib = [double]$mem / 1GB
                    if ($gib -gt $best) { $best = $gib }
                }
            }
            catch { continue }   # one unreadable adapter key must not hide the others
        }
        return [Math]::Round($best, 1)
    }
    return 0
}

function Get-PrometheusNumberSetting {
    param([string]$Name, [double]$Default)
    if (Get-Variable -Name $Name -Scope Script -ErrorAction SilentlyContinue) {
        $v = Get-Variable -Name $Name -Scope Script -ValueOnly
        if ($v) { return [double]$v }
    }
    return $Default
}

function Get-PrometheusCpuThreads {
    # Logical processors. PROMETHEUS_CPU_THREADS overrides (tests).
    if ($env:PROMETHEUS_CPU_THREADS) { return [int]$env:PROMETHEUS_CPU_THREADS }
    return [int][Environment]::ProcessorCount
}

function Select-PrometheusChatTier {
    # Picks the highest of the three chat tiers (high, mid, low) that fits this computer.
    # Returns @{ Tier = "high"|"mid"|"low"; Reason = "..." }.
    $ramGb = Get-PrometheusRamGb
    $vramGb = Get-PrometheusNvidiaVramGb
    $threads = Get-PrometheusCpuThreads
    $highVram = Get-PrometheusNumberSetting "HIGH_MIN_VRAM_GB" 12
    $midVram = Get-PrometheusNumberSetting "MID_MIN_VRAM_GB" 6
    $midCpuRam = Get-PrometheusNumberSetting "MID_CPU_MIN_RAM_GB" 32
    $midCpuThreads = Get-PrometheusNumberSetting "MID_CPU_MIN_THREADS" 12
    $hw = "NVIDIA VRAM $vramGb GiB, RAM $ramGb GiB, CPU threads $threads"
    if ($vramGb -ge $highVram) {
        return @{ Tier = "high"; Reason = "auto: $hw; VRAM >= $highVram GiB" }
    }
    if ($vramGb -ge $midVram) {
        return @{ Tier = "mid"; Reason = "auto: $hw; VRAM >= $midVram GiB and < $highVram GiB" }
    }
    if ($ramGb -ge $midCpuRam -and $threads -ge $midCpuThreads) {
        return @{ Tier = "mid"; Reason = "auto: $hw; strong CPU with lots of RAM (>= $midCpuThreads threads, >= $midCpuRam GiB RAM)" }
    }
    return @{ Tier = "low"; Reason = "auto: $hw; CPU-only or small GPU, below the mid tier" }
}

function Resolve-PrometheusRequestedTier {
    # -Tier value -> low | mid | high | auto (empty = auto).
    param([string]$Tier)
    switch (($Tier + "").ToLower()) {
        "high" { return "high" }
        "mid" { return "mid" }
        "low" { return "low" }
        "auto" { return "auto" }
        "" { return "auto" }
        default { throw "invalid tier '$Tier': use auto, low, mid or high" }
    }
}

function Get-PrometheusVramOverride {
    # PROMETHEUS_VRAM_GB (GiB, 0 or more) or $null when unset. A bad value is an error, not 0.
    if (-not $env:PROMETHEUS_VRAM_GB) { return $null }
    $v = 0.0
    $style = [Globalization.NumberStyles]::Float
    if (-not [double]::TryParse($env:PROMETHEUS_VRAM_GB, $style, [Globalization.CultureInfo]::InvariantCulture, [ref]$v) -or $v -lt 0) {
        throw "PROMETHEUS_VRAM_GB must be a number of GiB (0 or more), got '$($env:PROMETHEUS_VRAM_GB)'"
    }
    return $v
}

function Write-PrometheusTierState {
    param([string]$Tier, [string]$Reason)
    $file = Join-Path $script:RUN_DIR "ai-tier.json"
    $obj = [ordered]@{ tier = $Tier; tier_reason = $Reason; written = (Get-Date).ToString("s") }
    try {
        $json = $obj | ConvertTo-Json -Compress
        [IO.File]::WriteAllText($file, $json, (New-Object System.Text.UTF8Encoding($false)))
    }
    catch {
        Write-PrometheusLog -Level WARN -Message "could not write ${file}: $($_.Exception.Message)"
    }
}

function Remove-PrometheusTierState {
    # The tier file describes a running model; once the model is stopped it would be stale.
    Remove-Item -LiteralPath (Join-Path $script:RUN_DIR "ai-tier.json") -Force -ErrorAction SilentlyContinue
}

function Select-PrometheusTier {
    $ramGb = Get-PrometheusRamGb
    Get-PrometheusGpu
    Write-PrometheusLog -Level INFO -Message "hardware: RAM=${ramGb} GiB, gpu=$($script:PROMETHEUS_GPU_NOTE)"
    if ($ramGb -ge [int]$script:HIGH_MIN_RAM_GB) {
        if ($script:HIGH_REQUIRES_DISCRETE_GPU -ne "1" -or $script:PROMETHEUS_HAS_DISCRETE_GPU -eq 1) {
            return "high"
        }
    }
    if ($ramGb -ge [int]$script:MID_MIN_RAM_GB) { return "mid" }
    if ($script:PROMETHEUS_HAS_DISCRETE_GPU -eq 1 -and $ramGb -ge [int]$script:MID_GPU_MIN_RAM_GB) { return "mid" }
    if ($ramGb -ge [int]$script:LOW_MIN_RAM_GB) { return "low" }
    return "none"
}

# First model file in models\<tier>, by name: *.llamafile first, then *.gguf.
function Find-PrometheusModel {
    param([string]$Tier)
    $dir = Join-Path $script:MODELS_DIR $Tier
    $script:MODEL_BIN = $null
    $script:MODEL_KIND = $null
    if (-not (Test-Path -LiteralPath $dir)) { return $false }
    # a multimodal projector (*mmproj*, any case) is a companion file, never the model
    $files = @(Get-ChildItem -LiteralPath $dir -File | Where-Object { $_.Name -notmatch 'mmproj' } | Sort-Object Name)
    $llama = @($files | Where-Object { $_.Name -like "*.llamafile" -or $_.Name -like "*.llamafile.exe" })
    if ($llama.Count -gt 0) {
        $script:MODEL_BIN = $llama[0].FullName
        $script:MODEL_KIND = "llamafile"
        return $true
    }
    $gguf = @($files | Where-Object { $_.Name -like "*.gguf" })
    if ($gguf.Count -gt 0) {
        $script:MODEL_BIN = $gguf[0].FullName
        $script:MODEL_KIND = "gguf"
        return $true
    }
    return $false
}

function Test-PrometheusLibraryHealthy {
    return (Test-PrometheusHttpOk -Url (Get-PrometheusUrl -Port $script:KIWIX_PORT -Path $script:KIWIX_HEALTH_PATH) -TimeoutSec 3)
}

# Seconds to wait for llamafile to become healthy, by tier. The high tier (9B) can take well
# over the general HEALTH_TIMEOUT_SEC (45) on a GPU such as an RTX 4070 Ti SUPER, so it gets
# 180 by default. LLAMAFILE_HEALTH_TIMEOUT (config\prometheus.conf) overrides every tier;
# LLAMAFILE_HEALTH_TIMEOUT_HIGH / _MID / _LOW override one tier. A bad value is ignored (WARN).
function Get-PrometheusLlamafileHealthTimeout {
    param([string]$Tier)
    $defaults = @{ high = 180; mid = 45; low = 45 }
    $all = Get-PrometheusConfigSetting "LLAMAFILE_HEALTH_TIMEOUT"
    $perTier = Get-PrometheusConfigSetting "LLAMAFILE_HEALTH_TIMEOUT_$($Tier.ToUpper())"
    foreach ($c in @(@{ Name = "LLAMAFILE_HEALTH_TIMEOUT_$($Tier.ToUpper())"; Value = $perTier },
                     @{ Name = "LLAMAFILE_HEALTH_TIMEOUT"; Value = $all })) {
        $v = $c.Value
        if ([string]::IsNullOrWhiteSpace($v)) { continue }
        $n = 0
        if ([int]::TryParse($v.Trim(), [ref]$n) -and $n -gt 0) { return $n }
        Write-PrometheusLog -Level WARN -Message "$($c.Name)=$v is not a positive number of seconds; ignored"
    }
    if ($defaults.ContainsKey($Tier)) { return $defaults[$Tier] }
    return [int]$script:HEALTH_TIMEOUT_SEC
}

function Get-PrometheusConfigSetting {
    # Script-scope config value (from prometheus.conf or the environment), or "" when unset.
    param([string]$Name)
    $v = Get-Variable -Name $Name -Scope Script -ValueOnly -ErrorAction SilentlyContinue
    if ($null -eq $v) { return "" }
    return [string]$v
}

function Start-PrometheusLlamafileOnce {
    # Start the model in $script:MODEL_BIN (set by Find-PrometheusModel). Returns "up", "loading" (process
    # alive and port open but /v1/models not ready within HEALTH_TIMEOUT_SEC) or "failed".
    $filePath = $script:MODEL_BIN
    $extra = @()
    if ($script:MODEL_KIND -eq "gguf") {
        if (-not (Resolve-LlamafileRuntime)) {
            Write-PrometheusLog -Level ERROR -Message "found $($script:MODEL_BIN) but no llamafile runtime in $($script:APPS_DIR)"
            return "failed"
        }
        $filePath = $script:LLAMAFILE
        $extra = @("-m", $script:MODEL_BIN)
    }
    $argTokens = @()
    if ($script:LLAMAFILE_ARGS) {
        $argTokens = $script:LLAMAFILE_ARGS.Split(" ", [System.StringSplitOptions]::RemoveEmptyEntries)
    }
    $filtered = Select-PrometheusLlamafileArgs -Tokens $argTokens
    foreach ($d in $filtered.Dropped) {
        Write-PrometheusLog -Level WARN -Message "LLAMAFILE_ARGS: dropping $d, which llamafile 0.10.7 rejects (invalid argument)"
    }
    $argTokens = @($filtered.Kept)
    $gpuArgs = @(Get-PrometheusGpuOffloadArgs -ArgTokens $argTokens)
    $launchArgs = $extra + $argTokens + $gpuArgs + @("--host", $script:PROMETHEUS_BIND, "--port", $script:LLAMAFILE_PORT)
    $log = Join-Path $script:LOG_DIR "llamafile.log"
    $gpuNote = if ($gpuArgs.Count -gt 0) { "GPU offload $($gpuArgs -join ' ')" } else { "no -ngl (CPU, or set in LLAMAFILE_ARGS)" }
    Write-PrometheusLog -Level INFO -Message "starting llamafile tier=$($script:SELECTED_TIER) kind=$($script:MODEL_KIND) port=$($script:LLAMAFILE_PORT) model=$($script:MODEL_BIN); $gpuNote"
    Start-PrometheusProcess -PidFile $script:LLAMAFILE_PID_FILE -LogFile $log -FilePath $filePath -Arguments $launchArgs | Out-Null
    $timeout = Get-PrometheusLlamafileHealthTimeout -Tier ([string]$script:SELECTED_TIER)
    if (Wait-PrometheusHealthy -Name "llamafile" -Port $script:LLAMAFILE_PORT -Path $script:LLAMAFILE_HEALTH_PATH -TimeoutSec $timeout -PidFile $script:LLAMAFILE_PID_FILE) {
        return "up"
    }
    $procId = Get-PrometheusPid -File $script:LLAMAFILE_PID_FILE
    if ($procId -and (Test-PrometheusPidRunning -ProcessId $procId)) {
        # alive but not healthy yet: still loading; the chat page shows "AI model is still starting"
        return "loading"
    }
    Write-PrometheusLog -Level ERROR -Message "llamafile failed to start; see $log. The library is unaffected."
    return "failed"
}

# Flags that older llamafile versions accepted and the pinned llamafile 0.10.7 rejects with
# "error: invalid argument: <flag>". Checked against the 0.10.7 source (llamafile/args.cpp):
# --server, --chat and --cli are its mode flags; --nobrowser is not known there or in llama.cpp.
$script:LLAMAFILE_UNSUPPORTED_FLAGS = @("--nobrowser")

function Select-PrometheusLlamafileArgs {
    # Pure: splits LLAMAFILE_ARGS tokens into Kept and Dropped (unsupported flags, also in the
    # --flag=value form). Existing drive configs that still say --nobrowser keep working.
    param([string[]]$Tokens = @())
    $kept = @()
    $dropped = @()
    foreach ($t in $Tokens) {
        $k = ($t -split '=', 2)[0].ToLower()
        if ($script:LLAMAFILE_UNSUPPORTED_FLAGS -contains $k) { $dropped += $t } else { $kept += $t }
    }
    return @{ Kept = $kept; Dropped = $dropped }
}

function Get-PrometheusLlamafileErrorLine {
    # First non-empty line of llamafile's stderr file (<log>.err; Windows Start-Process), else of
    # the log itself (the shell launchers merge stderr into llamafile.log). "" when neither has one.
    param([string]$LogFile)
    foreach ($f in @("$LogFile.err", $LogFile)) {
        if (-not (Test-Path -LiteralPath $f)) { continue }
        try {
            foreach ($line in @(Get-Content -LiteralPath $f -ErrorAction Stop)) {
                if ($line -and $line.Trim()) { return $line.Trim() }
            }
        }
        catch { continue }
    }
    return ""
}

# Full GPU offload for llamafile 0.10.7. Its docs (docs/support.md) say NVIDIA and AMD owners
# need "-ngl 999" to enable maximum offloading (Apple Metal offloads by default), and that
# llamafile silently falls back to the CPU when no GPU backend can be set up.
# LLAMAFILE_GPU_OFFLOAD in config\prometheus.conf: auto (default) | always | never.
$script:LLAMAFILE_GPU_OFFLOAD_ARGS = @("-ngl", "999")

function Test-PrometheusLlamafileArgsSetGpu {
    # Pure: true when one of the tokens already chooses GPU layers or the backend, in any form:
    # "-ngl 0", "-ngl=999", "--gpu-layers=0", "--n-gpu-layers", "--gpu disabled", "--gpu=auto",
    # "--cpu".
    param([string[]]$Tokens)
    foreach ($t in $Tokens) {
        $k = ($t -split '=', 2)[0].ToLower().Replace('_', '-')
        if ($k -in @("-ngl", "--gpu-layers", "--n-gpu-layers", "--gpu", "--cpu")) { return $true }
    }
    return $false
}

function Get-PrometheusGpuOffloadDecision {
    # Pure decision. Mode = LLAMAFILE_GPU_OFFLOAD; GpuTier = $true when the selected tier runs
    # on a GPU (NVIDIA VRAM > 0 or a detected GPU); ArgTokens = the LLAMAFILE_ARGS tokens.
    # Returns @("-ngl", "999") only when Mode is always, or Mode is auto and GpuTier is true;
    # never when the tokens already set a GPU option, and never for Mode never.
    param([string]$Mode, [bool]$GpuTier, [string[]]$ArgTokens = @())
    $m = ($Mode + "").Trim().ToLower()
    if ($m -eq "always") { }
    elseif ($m -eq "auto") { if (-not $GpuTier) { return @() } }
    else { return @() }
    if (Test-PrometheusLlamafileArgsSetGpu -Tokens $ArgTokens) { return @() }
    return $script:LLAMAFILE_GPU_OFFLOAD_ARGS
}

function Test-PrometheusGpuTierDetected {
    # $true when NVIDIA VRAM > 0 or a discrete / Apple GPU is detected.
    if ((Get-PrometheusNvidiaVramGb) -gt 0) { return $true }
    Get-PrometheusGpu
    return ($script:PROMETHEUS_HAS_DISCRETE_GPU -eq 1)
}

function Get-PrometheusGpuOffloadArgs {
    param([string[]]$ArgTokens = @())
    $mode = "auto"
    if (Get-Variable -Name LLAMAFILE_GPU_OFFLOAD -Scope Script -ErrorAction SilentlyContinue) {
        $v = [string](Get-Variable -Name LLAMAFILE_GPU_OFFLOAD -Scope Script -ValueOnly)
        if ($v) { $mode = $v.Trim().ToLower() }
    }
    if ($mode -notin @("auto", "always", "never")) {
        Write-PrometheusLog -Level WARN -Message "LLAMAFILE_GPU_OFFLOAD=$mode is not auto, always or never; using auto"
        $mode = "auto"
    }
    return @(Get-PrometheusGpuOffloadDecision -Mode $mode -GpuTier (Test-PrometheusGpuTierDetected) -ArgTokens $ArgTokens)
}

function Get-PrometheusLlamafileErrorSuffix {
    # " (llamafile: <first stderr line>)" for the tier-fallback messages, or "".
    $line = Get-PrometheusLlamafileErrorLine -LogFile (Join-Path $script:LOG_DIR "llamafile.log")
    if ($line) { return " (llamafile: $line)" }
    return ""
}

function Get-PrometheusNextTier {
    param([string]$Tier)
    switch ($Tier) {
        "high" { return "mid" }
        "mid" { return "low" }
        default { return $null }
    }
}

function Start-PrometheusLlamafile {
    # -Tier low|mid|high|auto. auto picks the highest tier that fits this computer. When the
    # chosen tier has no model, or its model fails to load or become healthy, fall back one tier
    # at a time (high -> mid -> low). A model that is still loading is left alone.
    # Writes run\ai-tier.json (tier, tier_reason) for the chat server's /health.
    param([string]$Tier)
    $requested = Resolve-PrometheusRequestedTier -Tier $Tier
    if ($requested -eq "auto") {
        $pick = Select-PrometheusChatTier
        $tier = $pick.Tier
        $reason = $pick.Reason
    }
    else {
        $tier = $requested
        $reason = "requested -Tier $Tier"
    }
    if (Test-PrometheusAlive -PidFile $script:LLAMAFILE_PID_FILE -Port $script:LLAMAFILE_PORT -Path $script:LLAMAFILE_HEALTH_PATH) {
        Write-PrometheusLog -Level INFO -Message "llamafile is already running"
        return $true
    }
    while ($tier) {
        if (-not (Find-PrometheusModel -Tier $tier)) {
            $next = Get-PrometheusNextTier $tier
            if ($next) {
                $reason = "$reason; no model in models\$tier, trying $next"
                $tier = $next
                continue
            }
            Write-PrometheusLog -Level ERROR -Message "no llamafile or GGUF found in $($script:MODELS_DIR)\low"
            Write-PrometheusTierState -Tier "none" -Reason "$reason; no model in models\low"
            return $false
        }
        $script:SELECTED_TIER = $tier
        $result = Start-PrometheusLlamafileOnce
        if ($result -eq "up") {
            Write-PrometheusTierState -Tier $tier -Reason $reason
            return $true
        }
        if ($result -eq "loading") {
            # still loading: do not kill it and start another model; the chat page shows "starting"
            Write-PrometheusTierState -Tier $tier -Reason "$reason; model still loading"
            return $false
        }
        [void](Stop-PrometheusPid -Name "llamafile" -PidFile $script:LLAMAFILE_PID_FILE)
        $next = Get-PrometheusNextTier $tier
        if ($next) {
            $reason = "$reason; $tier tier failed to load$(Get-PrometheusLlamafileErrorSuffix), fell back to $next"
            $tier = $next
            continue
        }
        Write-PrometheusTierState -Tier "none" -Reason "$reason; low tier failed to load$(Get-PrometheusLlamafileErrorSuffix)"
        return $false
    }
    return $false
}

function Start-PrometheusRag {
    if (-not $script:RAG_SERVER) {
        Write-PrometheusLog -Level INFO -Message "RAG server not configured; skipping (library and llamafile stay up)"
        return $true
    }
    if (Test-PrometheusAlive -PidFile $script:RAG_PID_FILE -Port $script:RAG_PORT -Path $script:RAG_HEALTH_PATH) {
        Write-PrometheusLog -Level INFO -Message "RAG server is already running"
        return $true
    }
    $rag = Get-PrometheusAbs $script:RAG_SERVER
    if (-not (Test-Path -LiteralPath $rag)) {
        Write-PrometheusLog -Level ERROR -Message "RAG_SERVER not found: $rag; leaving library and llamafile up"
        return $false
    }
    $log = Join-Path $script:LOG_DIR "rag.log"
    Write-PrometheusLog -Level INFO -Message "starting RAG server on port $($script:RAG_PORT)"
    $args = @("--port", $script:RAG_PORT, "--host", $script:PROMETHEUS_BIND)
    Start-PrometheusProcess -PidFile $script:RAG_PID_FILE -LogFile $log -FilePath $rag -Arguments $args | Out-Null
    if (-not (Wait-PrometheusHealthy -Name "RAG" -Port $script:RAG_PORT -Path $script:RAG_HEALTH_PATH -TimeoutSec ([int]$script:HEALTH_TIMEOUT_SEC) -PidFile $script:RAG_PID_FILE)) {
        Write-PrometheusLog -Level ERROR -Message "RAG server failed to start; see $log. The library and llamafile are unaffected."
        return $false
    }
    return $true
}

function Start-PrometheusAi {
    param([string]$Tier)
    if (-not (Test-PrometheusLibraryHealthy)) {
        $url = Get-PrometheusUrl -Port $script:KIWIX_PORT -Path $script:KIWIX_HEALTH_PATH
        Write-PrometheusLog -Level ERROR -Message "library is not healthy at $url; start it first with start-library. AI was not started."
        return 2
    }
    if (-not (Start-PrometheusLlamafile -Tier $Tier)) {
        return 1
    }
    [void](Start-PrometheusRag)
    return 0
}

function Stop-PrometheusPid {
    param([string]$Name, [string]$PidFile, [string[]]$Image = @())
    $procId = Get-PrometheusPid -File $PidFile
    if (-not $procId) {
        Write-PrometheusLog -Level INFO -Message "${Name}: no PID file; already stopped"
        if (Test-Path -LiteralPath $PidFile) { Remove-Item -LiteralPath $PidFile -Force }
        return $true
    }
    if (-not (Test-PrometheusPidRunning -ProcessId $procId)) {
        Write-PrometheusLog -Level INFO -Message "${Name}: stale PID $procId; removing"
        Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
        return $true
    }
    $root = $script:PROMETHEUS_ROOT
    if (-not $root) { $root = Get-PrometheusRoot }
    if (-not (Confirm-PidImage -ProcId $procId -Name $Name -Image $Image -Root $root)) {
        Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
        Write-PrometheusLog -Level WARN -Message "${Name}: stale PID $procId is not ${Name}; PID file removed, process left alone"
        return $true
    }
    Write-PrometheusLog -Level INFO -Message "${Name}: stopping PID $procId"
    try { Stop-ProcessTree $procId } catch { }     # the whole tree first, then the PID
    for ($i = 0; $i -lt 10; $i++) {
        if (-not (Test-PrometheusPidRunning -ProcessId $procId)) {
            Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
            Write-PrometheusLog -Level INFO -Message "${Name}: stopped"
            return $true
        }
        Start-Sleep -Milliseconds 200
    }
    Write-PrometheusLog -Level INFO -Message "${Name}: still running, sending KILL"
    try { Stop-ProcessTree $procId -Force } catch { }
    Start-Sleep -Milliseconds 200
    Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
    if (Test-PrometheusPidRunning -ProcessId $procId) {
        Write-PrometheusLog -Level ERROR -Message "${Name}: PID $procId survived KILL"
        return $false
    }
    Write-PrometheusLog -Level INFO -Message "${Name}: stopped"
    return $true
}

function Stop-PrometheusAll {
    $ok = $true
    if (-not (Stop-PrometheusPid -Name "RAG" -PidFile $script:RAG_PID_FILE)) { $ok = $false }
    if (-not (Stop-PrometheusPid -Name "llamafile" -PidFile $script:LLAMAFILE_PID_FILE)) { $ok = $false }
    Remove-PrometheusTierState
    if (-not (Stop-PrometheusPid -Name "kiwix-serve" -PidFile $script:KIWIX_PID_FILE)) { $ok = $false }
    if (Test-PrometheusLibraryHealthy) {
        Write-PrometheusLog -Level ERROR -Message "kiwix-serve still answers HTTP after stop (not started by these scripts, or PID file missing?)"
        $ok = $false
    }
    if ($ok) {
        Write-PrometheusLog -Level INFO -Message "all Prometheus services are stopped"
    }
    return $ok
}

function Initialize-Prometheus {
    $script:PROMETHEUS_ROOT = Get-PrometheusRoot
    Restore-PrometheusMissingConfigs
    if (-not (Test-Path -LiteralPath (Join-Path $script:PROMETHEUS_ROOT "config\prometheus.conf"))) {
        Write-PrometheusPendingLog   # say what was created or skipped before failing
    }
    Read-PrometheusConfig
    Set-PrometheusDefaults
    Initialize-PrometheusRuntime
    Write-PrometheusPendingLog   # config lines from before the log file was set
    Read-PrometheusHostConf
    Write-PrometheusLog -Level INFO -Message "drive root: $($script:PROMETHEUS_ROOT)"
    Write-PrometheusLog -Level INFO -Message "host: $(Get-PrometheusHostname) (host.conf section $($script:HOSTCONF_SECTION))"
}
