# Prometheus front door (BAC-259): one command for indexes, clones, chains, OCR, the Kiwix
# web server and the local AI. Run from the drive it should act on, e.g. J:\scripts\torch.ps1.
#
#   .\scripts\torch.ps1 help
#
# If script execution is blocked:
#   powershell -ExecutionPolicy Bypass -File J:\scripts\torch.ps1 status
$ErrorActionPreference = 'Stop'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = Split-Path -Parent $ScriptDir
if ($Root.Length -gt 40 -and (($PSVersionTable.PSVersion.Major -lt 6) -or $IsWindows)) {
    # Windows stops at 260 characters per path (apps\python\Lib\site-packages\... is deep)
    Write-Warning "the drive folder $Root is $($Root.Length) characters long; paths past 260 fail on Windows. Run Prometheus from the drive root itself (e.g. J:\), not a deep folder."
}
$IndexPs1 = Join-Path $ScriptDir 'index.ps1'
. (Join-Path $ScriptDir 'lib\drive-tools.ps1')
. (Join-Path $ScriptDir 'lib\kiwix-firewall.ps1')
. (Join-Path $ScriptDir 'lib\process-tree.ps1')

function Show-Help {
@"
Prometheus - usage: torch.ps1 <verb> [arguments]          (drive root: $Root)

Indexes (same arguments as scripts\index.ps1; long jobs run at BelowNormal by default)
  status | jobs                                what is built, stale, running
  build | update | rebuild <source...|all>     e.g. torch.ps1 update armypubs_en_all
  verify <source...|all> [--deep] [--drive I:\]
  pause | resume | cancel <source...|all>      control a running build/update/clone/ocr
  query "<text>" [-k 5]                        search the indexes from the console
  ocr --plan | ocr <source...|all>             OCR scanned PDFs (needs Tesseract, docs\INDEX.md)

Copy to another drive
  clone -To I:\ [-Yes] [-NoVerify] [-NoTools] [source...]
                    plan, confirm, clone, deep-verify the target, then carry + seed the drive tools

AI model files (pinned in scripts\models.manifest: Qwen3.5 GGUFs + llamafile runtime, hash-checked)
  models fetch [-Tier low|mid|high|all] [-Drive I:\]   download the missing files (online), then verify
  models verify [-Drive I:\]                    Get-FileHash every pinned model file that is present

Drive tools (Python, Tesseract, kiwix-tools, 7-Zip: pinned, hash-checked, from <drive>\apps)
  seed [-Drive I:\]                            install them offline from apps\_offline
  tools status [-Drive I:\] [-Verify]          installed vs pinned; -Verify re-hashes the files
  tools fetch [tool...]                        download the pinned artifacts into apps\_offline
  tools update --check | --plan                newer upstream versions | what an update would do
  tools update [tool...] [-Yes]                plan, y/N, stage, verify, swap (keeps <tool>.prev)
  tools rollback <tool>                        back to <tool>.prev
  tools carry -To I:\                          copy apps\_offline to another drive (then: seed -Drive I:\)
  tools compare-venv                           run\venv-index package versions vs the pinned wheels

Long unattended runs (detached, BelowNormal, status.json + chain.log + STOP file)
  chain start [options]     e.g. chain start -Update a,b -CloneTo I:\ -ExpectCopy a,b
  chain status [-Dir <chain dir>]
  chain stop   [-Dir <chain dir>]               stop before the next step (STOP file)
  chain help                                   all chain options

Kiwix web server (browse and full-text search the ZIMs in a web browser)
  kiwix start [-Drive J:\] [-Port 8080] [-Lan]  -Lan: all IPv4 interfaces (firewall rule needed)
  kiwix stop  [-Drive J:\]
  kiwix status [-Drive J:\]
  kiwix firewall add|remove|status             the one LAN rule: inbound TCP 8080, Private
                                               profile, LocalSubnet only (add/remove: elevated)

Local AI (library chat page + RAG JSON API on 127.0.0.1:8082; optional llamafile LLM on 8081)
  ai start [-Drive I:\] [-Tier auto|low|mid|high]  -Tier also starts a llamafile model (auto = highest tier that fits)
  ai stop | ai status | ai serve               serve = run the RAG server in this window (debug)
  ai query "<text>" [-K 5] [-Source a,b]       uses the running server, else searches directly
"@
}

function Get-Opt([string[]]$A, [string]$Name, $Default = $null) {
    for ($i = 0; $i -lt $A.Count; $i++) {
        if ($A[$i] -ieq $Name -and $i + 1 -lt $A.Count) { return $A[$i + 1] }
    }
    return $Default
}
function Test-Flag([string[]]$A, [string]$Name) { return [bool]($A | Where-Object { $_ -ieq $Name }) }
function Get-Rest([string[]]$A, [string[]]$WithValue, [string[]]$Flags) {
    # positional arguments: everything that is not one of our options (or its value)
    $out = @()
    for ($i = 0; $i -lt $A.Count; $i++) {
        if ($WithValue -contains $A[$i].ToLower()) { $i++; continue }
        if ($Flags -contains $A[$i].ToLower()) { continue }
        $out += $A[$i]
    }
    return ,$out
}
function Get-Py { return (Get-PrometheusPython $Root) }   # lib\drive-tools.ps1: drive first, loud fallbacks
function Invoke-Index([string[]]$A) {
    $saved = $env:PYTHONPATH          # index.ps1 prepends scripts\ each call; do not let it pile up
    try { & $IndexPs1 @A | Out-Host; $rc = $LASTEXITCODE } finally { $env:PYTHONPATH = $saved }
    return $rc
}
function Get-DriveRoot([string]$D) {
    if (-not $D) { return $Root }
    if ($D -match '^[A-Za-z]:?$') { $D = $D.Substring(0, 1) + ':\' }
    if (-not (Test-Path -LiteralPath $D)) { throw "drive not found: $D" }
    return (Resolve-Path -LiteralPath $D).Path
}
function Read-Conf([string]$DriveRoot) {
    $c = @{ KIWIX_PORT = '8080'; LLAMAFILE_PORT = '8081'; RAG_PORT = '8082' }
    foreach ($f in @((Join-Path $Root 'config\prometheus.conf'), (Join-Path $DriveRoot 'config\prometheus.conf'))) {
        if (Test-Path -LiteralPath $f) {
            foreach ($line in Get-Content -LiteralPath $f) {
                $t = $line.Trim()
                if ($t -eq '' -or $t.StartsWith('#') -or $t.IndexOf('=') -lt 1) { continue }
                $k = $t.Substring(0, $t.IndexOf('=')).Trim(); $v = $t.Substring($t.IndexOf('=') + 1).Trim()
                if ($v -ne '') { $c[$k] = $v }
            }
        }
    }
    foreach ($k in @($c.Keys)) {   # environment wins, as in scripts\lib\prometheus.ps1
        $e = [Environment]::GetEnvironmentVariable($k)
        if ($e) { $c[$k] = $e }
    }
    return $c
}
function Test-Http([string]$Url, [int]$TimeoutSec = 3) {
    try {
        $r = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec $TimeoutSec
        return ($r.StatusCode -ge 200 -and $r.StatusCode -lt 400)
    } catch { return $false }
}
function Get-PidFromFile([string]$File) {
    if (-not (Test-Path -LiteralPath $File)) { return $null }
    $raw = (Get-Content -LiteralPath $File -Raw).Trim()
    if (-not $raw) { return $null }
    $p = Get-Process -Id ([int]$raw) -ErrorAction SilentlyContinue
    if ($p) { return [int]$raw }
    return $null
}
function Stop-FromPidFile([string]$Name, [string]$File, [string[]]$Image = @()) {
    $procId = Get-PidFromFile $File
    if (-not $procId) {
        if (Test-Path -LiteralPath $File) { Remove-Item -LiteralPath $File -Force }
        Write-Host "${Name}: not running"
        return
    }
    if (-not (Confirm-PidImage -ProcId $procId -Name $Name -Image $Image -Root $Root)) {
        if (Test-Path -LiteralPath $File) { Remove-Item -LiteralPath $File -Force }
        if (Get-Process -Id $procId -ErrorAction SilentlyContinue) {
            Write-Host "${Name}: stale PID $procId is not ${Name}; PID file removed, process left alone"
        } else {
            Write-Host "${Name}: not running"
        }
        return
    }
    Stop-ProcessTree $procId          # the whole tree first (children die with a live parent), then the PID
    for ($i = 0; $i -lt 25 -and (Get-Process -Id $procId -ErrorAction SilentlyContinue); $i++) { Start-Sleep -Milliseconds 200 }
    if (Get-Process -Id $procId -ErrorAction SilentlyContinue) { Stop-ProcessTree $procId -Force }
    Remove-Item -LiteralPath $File -Force -ErrorAction SilentlyContinue
    Write-Host "${Name}: stopped (PID $procId)"
}

function Format-Arg([string]$S) {
    # Start-Process joins -ArgumentList with spaces and does not quote, so wrap a value in
    # quotes only when it contains whitespace (and is not quoted already); never double-quote.
    if ($S -match '\s' -and -not ($S.StartsWith('"') -and $S.EndsWith('"'))) { return '"' + $S + '"' }
    return $S
}
function ConvertTo-WinArg([string]$S) {
    # one argument on a Windows command line (MSVCRT rules), for the cmd.exe line below: quoted
    # only when it has whitespace or a cmd metacharacter; trailing backslashes inside the quotes
    # are doubled so "C:\some dir\" does not swallow its closing quote. I:\ stays unquoted.
    if ($S -eq '') { return '""' }
    if ($S -notmatch '[\s&|<>^()]') { return $S }
    return '"' + ($S -replace '(\\+)$', '$1$1') + '"'
}
function Get-DetachedCmdLine([string]$File, [string[]]$ArgList, [string]$LogBase, [hashtable]$EnvVars) {
    # cmd.exe /d /s /c "set "K=V" && "<exe>" <args> > "<log>.log" 2> "<log>.log.err" < NUL"
    $parts = @()
    if ($EnvVars) { foreach ($k in ($EnvVars.Keys | Sort-Object)) { $parts += ('set "{0}={1}" &&' -f $k, $EnvVars[$k]) } }
    $parts += '"' + $File + '"'
    $parts += @($ArgList | ForEach-Object { ConvertTo-WinArg $_ })
    if ($LogBase) { $parts += ('> "{0}.log" 2> "{0}.log.err"' -f $LogBase) }
    $parts += '< NUL'
    return 'cmd.exe /d /s /c "' + ($parts -join ' ') + '"'
}
function Start-DetachedWin32([string]$File, [string[]]$ArgList, [string]$LogBase, [string]$WorkDir, [hashtable]$EnvVars) {
    # Win32_Process.Create, as `torch chain start` does: the WMI service creates the process, so it
    # inherits none of our handles and `torch kiwix start | more` or a captured run returns at once
    # (Start-Process passed our stdout pipe on to the server and the caller waited until it exited).
    # cmd.exe does the log redirection; PriorityClass 16384 = BelowNormal, which the server inherits;
    # ShowWindow 0 = hidden. The new process gets the user's saved environment, not this session's,
    # so whatever it needs from here comes in $EnvVars.
    $cmd = Get-DetachedCmdLine $File $ArgList $LogBase $EnvVars
    $si = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ PriorityClass = [uint32]16384; ShowWindow = [uint16]0 }
    $a = @{ CommandLine = $cmd; ProcessStartupInformation = $si }
    if ($WorkDir) { $a.CurrentDirectory = $WorkDir }
    $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments $a
    if ($r.ReturnValue -ne 0) { throw "Win32_Process.Create returned $($r.ReturnValue) for: $cmd" }
    # the server is cmd.exe's child: track its PID, so stop/status act on the server itself
    $leaf = [IO.Path]::GetFileName($File)
    for ($i = 0; $i -lt 50; $i++) {
        $kids = @(Get-CimInstance -ClassName Win32_Process -Filter "ParentProcessId=$($r.ProcessId)" |
            Where-Object { $_.Name -ine 'conhost.exe' })
        $hit = @($kids | Where-Object { $_.Name -ieq $leaf }) + $kids | Select-Object -First 1
        if ($hit) { return [int]$hit.ProcessId }
        if (-not (Get-Process -Id $r.ProcessId -ErrorAction SilentlyContinue)) { break }
        Start-Sleep -Milliseconds 100
    }
    Write-Warning "could not find the process cmd.exe (PID $($r.ProcessId)) started; it may have exited (see $LogBase.log.err)"
    return [int]$r.ProcessId
}
function Get-ChildEnv([hashtable]$Conf, [hashtable]$Set) {
    # what a detached server needs from this session: PROMETHEUS_* and prometheus.conf keys set here
    # (environment wins over the conf file, as everywhere else), plus $Set. A value with a quote or
    # % cannot go through the cmd.exe line safely and is left out with a warning.
    $e = @{}
    foreach ($k in [Environment]::GetEnvironmentVariables().Keys) {
        if ($k -like 'PROMETHEUS_*' -or ($Conf -and $Conf.ContainsKey($k))) { $e[$k] = [Environment]::GetEnvironmentVariable($k) }
    }
    if ($Set) { foreach ($k in $Set.Keys) { $e[$k] = $Set[$k] } }
    foreach ($k in @($e.Keys)) {
        if ($e[$k] -match '["%]') { Write-Warning "not passing $k to the detached process (its value has a quote or %)"; $e.Remove($k) }
    }
    return $e
}
function Start-Detached([string]$File, [string[]]$ArgList, [string]$LogBase, [string]$WorkDir = $null, [hashtable]$EnvVars = @{}) {
    # start a server in the background at BelowNormal with stdout/stderr in <LogBase>.log/.log.err;
    # returns the server's PID right away
    if ($PSVersionTable.PSVersion.Major -lt 6 -or $IsWindows) { return Start-DetachedWin32 $File $ArgList $LogBase $WorkDir $EnvVars }
    # pwsh on Linux/macOS (and the test suite): Start-Process with both streams redirected to files
    # leaves the child no pipe of ours; it inherits this environment, so apply $EnvVars around the call
    $saved = @{}
    foreach ($k in $EnvVars.Keys) { $saved[$k] = [Environment]::GetEnvironmentVariable($k); [Environment]::SetEnvironmentVariable($k, $EnvVars[$k]) }
    try {
        $sp = @{ FilePath = $File; ArgumentList = @($ArgList | ForEach-Object { Format-Arg $_ }); PassThru = $true }
        if ($LogBase) { $sp.RedirectStandardOutput = "$LogBase.log"; $sp.RedirectStandardError = "$LogBase.log.err" }
        if ($WorkDir) { $sp.WorkingDirectory = $WorkDir }
        $p = Start-Process @sp
    } finally {
        foreach ($k in $saved.Keys) { [Environment]::SetEnvironmentVariable($k, $saved[$k]) }
    }
    try { $p.PriorityClass = 'BelowNormal' } catch { }
    return [int]$p.Id
}

# ---- kiwix ------------------------------------------------------------------------------
function Get-KiwixTools([string]$DriveRoot) {
    # kiwix-serve.exe / kiwix-manage.exe from <drive>\apps\kiwix-tools (torch seed: pinned and
    # hash-checked, with its VC++ runtime next to it). Older drives: apps\windows-x86_64, unpacked
    # on first use from apps\kiwix-tools_win-x86_64-*.zip - said out loud.
    $seeded = Join-Path $DriveRoot 'apps\kiwix-tools'
    if (Test-Path -LiteralPath (Join-Path $seeded 'kiwix-serve.exe')) {
        return @{ Serve = (Join-Path $seeded 'kiwix-serve.exe'); Manage = (Join-Path $seeded 'kiwix-manage.exe') }
    }
    Write-Warning "kiwix-tools: $seeded is not installed; using the legacy apps\windows-x86_64 copy (run 'torch seed')"
    $bin = Join-Path $DriveRoot 'apps\windows-x86_64'
    $serve = Join-Path $bin 'kiwix-serve.exe'
    if (-not (Test-Path -LiteralPath $serve)) {
        $zip = Get-ChildItem -LiteralPath (Join-Path $DriveRoot 'apps') -Filter 'kiwix-tools_win-x86_64-*.zip' -ErrorAction SilentlyContinue |
            Sort-Object Name | Select-Object -Last 1
        if (-not $zip) { throw "kiwix-serve.exe not found in $bin and no kiwix-tools_win-x86_64-*.zip in $DriveRoot\apps" }
        Write-Host "unpacking $($zip.Name) -> $bin"
        New-Item -ItemType Directory -Force $bin | Out-Null
        Expand-Archive -LiteralPath $zip.FullName -DestinationPath $bin -Force
        # some releases nest the files one folder down
        $nested = Get-ChildItem -LiteralPath $bin -Recurse -Filter 'kiwix-serve.exe' | Select-Object -First 1
        if ($nested -and $nested.DirectoryName -ne $bin) { Get-ChildItem -LiteralPath $nested.DirectoryName | Move-Item -Destination $bin -Force }
    }
    return @{ Serve = $serve; Manage = (Join-Path $bin 'kiwix-manage.exe') }
}
function Update-KiwixLibrary([string]$DriveRoot, $Tools) {
    # run\kiwix\library.xml lists every ZIM in <drive>\library; rebuilt only when the set changes
    $dir = Join-Path $DriveRoot 'run\kiwix'
    New-Item -ItemType Directory -Force $dir | Out-Null
    $xml = Join-Path $dir 'library.xml'
    $stamp = Join-Path $dir 'library.stamp'
    $zims = @(Get-ChildItem -LiteralPath (Join-Path $DriveRoot 'library') -Filter '*.zim' -File | Sort-Object Name)
    if ($zims.Count -eq 0) { throw "no .zim files in $DriveRoot\library" }
    $want = ($zims | ForEach-Object { "$($_.Name)|$($_.Length)" }) -join "`n"
    if ((Test-Path -LiteralPath $xml) -and (Test-Path -LiteralPath $stamp) -and ((Get-Content -LiteralPath $stamp -Raw) -eq $want)) {
        Write-Host "library.xml is current ($($zims.Count) ZIMs)"
        return $xml
    }
    $tmp = "$xml.tmp"
    if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force }
    Write-Host "building library.xml from $($zims.Count) ZIMs ..."
    # NTFS/exFAT ignore case: two names that differ only by case cannot both be on the drive
    $dups = @($zims | Group-Object { $_.Name.ToLowerInvariant() } | Where-Object { $_.Count -gt 1 })
    foreach ($g in $dups) { Write-Warning "library has names that differ only by case ($(($g.Group | ForEach-Object Name) -join ', ')); rename one" }
    $failed = 0
    foreach ($z in $zims) {
        if ($z.Name -match '[^\x00-\x7F]') {
            # kiwix-manage reads its arguments in the ANSI code page: a non-ASCII name can arrive mangled
            Write-Warning "$($z.Name) has non-ASCII characters in its name; kiwix-manage may not open it (rename it to plain ASCII)"
        }
        & $Tools.Manage $tmp add $z.FullName | Out-Null
        if ($LASTEXITCODE -ne 0) { Write-Warning "kiwix-manage could not add $($z.Name) (exit $LASTEXITCODE); skipped"; $failed++ }
    }
    Move-Item -LiteralPath $tmp -Destination $xml -Force
    if ($failed -eq 0) {
        Set-Content -LiteralPath $stamp -Value $want -NoNewline      # "current" only when every ZIM made it in
    } else {
        Remove-Item -LiteralPath $stamp -Force -ErrorAction SilentlyContinue
        Write-Warning "library.xml is missing $failed ZIM(s); it is rebuilt on the next start until they can be added"
    }
    return $xml
}
function Invoke-Kiwix([string[]]$A) {
    $sub = if ($A.Count) { $A[0].ToLower() } else { 'status' }
    if ($sub -eq 'firewall') { return (Invoke-KiwixFirewall @($A | Select-Object -Skip 1) (Join-Path $ScriptDir 'torch.ps1')) }
    $drive = Get-DriveRoot (Get-Opt $A '-Drive')
    $conf = Read-Conf $drive
    $port = Get-Opt $A '-Port' $conf['KIWIX_PORT']
    $pidFile = Join-Path $drive 'run\kiwix-serve.pid'
    $url = "http://127.0.0.1:$port/"
    switch ($sub) {
        'start' {
            if (Get-PidFromFile $pidFile) { Write-Host "kiwix-serve already running for $drive (PID $(Get-PidFromFile $pidFile)) at $url"; return 0 }
            if (Test-Http $url) { Write-Host "port $port is already serving something else; use -Port 8083 (8081/8082 are the AI)"; return 1 }
            $tools = Get-KiwixTools $drive
            $xml = Update-KiwixLibrary $drive $tools
            $bind = if (Test-Flag $A '-Lan') { 'ipv4' } else { '127.0.0.1' }   # ipv4 = every IPv4 interface (kiwix-serve 3.8)
            $logDir = Join-Path $drive 'run\logs'
            New-Item -ItemType Directory -Force $logDir | Out-Null
            $kpid = Start-Detached $tools.Serve @('--library', $xml, '--port', $port, '--address', $bind, '--monitorLibrary') (Join-Path $logDir 'kiwix-serve')
            Set-Content -LiteralPath $pidFile -Value $kpid
            for ($i = 0; $i -lt 90 -and -not (Test-Http $url); $i++) { Start-Sleep -Milliseconds 500 }
            if (-not (Test-Http $url)) { Write-Host "kiwix-serve did not answer at $url; see $logDir\kiwix-serve.log.err"; return 1 }
            Write-Host "kiwix-serve PID $kpid serving $(Join-Path $drive 'library') at $url (bound to $bind)"
            if ($bind -eq 'ipv4') {
                Write-Host "LAN: http://<this-PC-IP>:$port/ works only with an inbound firewall rule for TCP $port (torch kiwix firewall status|add)"
                if ("$port" -ne '8080') { Write-Host "note: torch kiwix firewall manages TCP 8080 only; other PCs cannot reach port $port" }
            }
            return 0
        }
        'stop' { Stop-FromPidFile 'kiwix-serve' $pidFile; return 0 }
        'status' {
            $procId = Get-PidFromFile $pidFile
            $ok = Test-Http $url
            Write-Host ("kiwix-serve for {0}: {1}; {2} {3}" -f $drive, $(if ($procId) { "PID $procId" } else { 'no PID' }), $url, $(if ($ok) { 'answers' } else { 'does not answer' }))
            return $(if ($ok) { 0 } else { 1 })
        }
        default { Write-Host 'usage: torch.ps1 kiwix start|stop|status [-Drive J:\] [-Port 8080] [-Lan] | kiwix firewall add|remove|status'; return 2 }
    }
}

# ---- ai (RAG + optional llamafile) -------------------------------------------------------
function Test-PortOpen([int]$Port) {
    # TCP connect only (no HTTP): a llamafile that is still loading its model already listens
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $task = $client.ConnectAsync('127.0.0.1', $Port)
        return ($task.Wait(1000) -and $client.Connected)
    } catch {
        return $false
    } finally {
        $client.Dispose()
    }
}
$script:AiTierRc = 0   # 2 when start-ai refused its arguments or environment (bad -Tier, PROMETHEUS_VRAM_GB)
function Start-AiTierModel([string]$Tier) {
    # with -Tier auto|low|mid|high, start llamafile; auto picks the highest tier that fits (GPU VRAM, RAM, CPU)
    if (-not $Tier) { return }
    $conf = Read-Conf $Root
    if (Test-Http "http://127.0.0.1:$($conf['LLAMAFILE_PORT'])/v1/models") { Write-Host "llamafile already running on port $($conf['LLAMAFILE_PORT'])"; return }
    # llamafile on localhost too (prometheus.conf's PROMETHEUS_BIND=0.0.0.0 is for the
    # older launchers; the environment wins over the file)
    $savedBind = $env:PROMETHEUS_BIND; $env:PROMETHEUS_BIND = '127.0.0.1'
    try { & (Join-Path $ScriptDir 'start-ai.ps1') -Tier $Tier | Out-Host; $lrc = $LASTEXITCODE }
    finally { $env:PROMETHEUS_BIND = $savedBind }
    if ($lrc -eq 2) {
        $script:AiTierRc = 2
        Write-Host 'the AI model was not started (see the message above); the library and /query still work'
    } elseif ($lrc -ne 0) {
        if (Test-PortOpen ([int]$conf['LLAMAFILE_PORT'])) {
            Write-Host 'llamafile is still loading its model; the chat page says so until it is ready'
        } else {
            Write-Host 'llamafile did not start (no model?); the chat page and /query work without it'
        }
    }
}
function Invoke-Ai([string[]]$A) {
    $sub = if ($A.Count) { $A[0].ToLower() } else { 'status' }
    $conf = Read-Conf $Root
    $port = $conf['RAG_PORT']
    $pidFile = Join-Path $Root 'run\rag.pid'      # same file scripts\stop.ps1 uses
    $url = "http://127.0.0.1:$port"
    switch ($sub) {
        'start' {
            $tierArg = Get-Opt $A '-Tier'
            if ($tierArg -and $tierArg -notin 'auto', 'low', 'mid', 'high') {
                Write-Host "invalid -Tier '$tierArg': use auto, low, mid or high"
                return 2
            }
            if (Get-PidFromFile $pidFile) {
                Write-Host "RAG already running (PID $(Get-PidFromFile $pidFile)) at $url/"
                Start-AiTierModel $tierArg
                return $script:AiTierRc
            }
            $py = Get-Py
            $logDir = Join-Path $Root 'run\logs'
            # loopback only: rag.py refuses any other --host, and nothing here reads PROMETHEUS_BIND
            $args2 = @('-m', 'prometheus_index.rag', '--host', '127.0.0.1', '--port', $port, '--log', (Join-Path $logDir 'rag.log'),
                       '--kiwix-url', "http://127.0.0.1:$($conf['KIWIX_PORT'])", '--llm-url', "http://127.0.0.1:$($conf['LLAMAFILE_PORT'])")
            $d = Get-Opt $A '-Drive'
            if ($d) { $args2 += @('--drive', (Get-DriveRoot $d)) }
            New-Item -ItemType Directory -Force $logDir | Out-Null
            $renv = Get-ChildEnv $conf @{ PYTHONPATH = $ScriptDir }
            $rpid = Start-Detached $py $args2 (Join-Path $logDir 'rag-console') $ScriptDir $renv   # start-up errors land here
            Set-Content -LiteralPath $pidFile -Value $rpid
            for ($i = 0; $i -lt 240 -and -not (Test-Http "$url/health"); $i++) { Start-Sleep -Milliseconds 500 }
            if (-not (Test-Http "$url/health")) { Write-Host "RAG did not start; see $logDir\rag.log and rag-console.log.err, or run it in the foreground: torch.ps1 ai serve"; return 1 }
            Write-Host "RAG PID $rpid at $url/  (try: $url/query?q=water+purification)"
            Start-AiTierModel $tierArg
            return $script:AiTierRc
        }
        'serve' {
            # foreground, for debugging: Ctrl+C stops it
            $saved = $env:PYTHONPATH; $env:PYTHONPATH = $ScriptDir
            try { & (Get-Py) -m prometheus_index.rag --host 127.0.0.1 --port $port --kiwix-url "http://127.0.0.1:$($conf['KIWIX_PORT'])" @(Get-Rest ($A | Select-Object -Skip 1) @() @()) | Out-Host; $rc = $LASTEXITCODE }
            finally { $env:PYTHONPATH = $saved }
            return $rc
        }
        'stop' {
            Stop-FromPidFile 'RAG' $pidFile
            Stop-FromPidFile 'llamafile' (Join-Path $Root 'run\llamafile.pid')
            Remove-Item -LiteralPath (Join-Path $Root 'run\ai-tier.json') -Force -ErrorAction SilentlyContinue
            return 0
        }
        'status' {
            $rag = Test-Http "$url/health"
            $llm = Test-Http "http://127.0.0.1:$($conf['LLAMAFILE_PORT'])/v1/models"
            Write-Host ("RAG {0}/: {1}; llamafile :{2}: {3}" -f $url, $(if ($rag) { 'up' } else { 'down' }), $conf['LLAMAFILE_PORT'], $(if ($llm) { 'up' } else { 'down (optional)' }))
            return $(if ($rag) { 0 } else { 1 })
        }
        'query' {
            $k = Get-Opt $A '-K' '5'
            $only = Get-Opt $A '-Source'
            $text = (Get-Rest ($A | Select-Object -Skip 1) @('-k', '-source') @()) -join ' '
            if (-not $text) { Write-Host 'usage: torch.ps1 ai query "<text>" [-K 5] [-Source a,b]'; return 2 }
            if (Test-Http "$url/health") {
                $u = "$url/query?k=$k&q=" + [uri]::EscapeDataString($text)
                if ($only) { $u += "&source=$only" }
                $r = Invoke-RestMethod -Uri $u -TimeoutSec 600
                $n = 1
                foreach ($h in $r.results) {
                    Write-Host ("[{0}] {1:N3}  {2}  {3}" -f $n, $h.score, $h.source, $(if ($h.title) { $h.title } else { $h.path }))
                    if ($h.kiwix_url) { Write-Host "     $($h.kiwix_url)" }
                    $snip = ($h.snippet -replace '\s+', ' ')
                    Write-Host ("     " + $snip.Substring(0, [Math]::Min(240, $snip.Length)))
                    $n++
                }
                Write-Host "($($r.seconds)s)"
                return 0
            }
            Write-Host '(RAG server not running; searching directly)'
            return (Invoke-Index @('query', $text, '-k', $k))
        }
        default { Write-Host 'usage: torch.ps1 ai start|stop|status|query|serve'; return 2 }
    }
}

# ---- clone (plan -> confirm -> clone -> verify) -------------------------------------------
function Invoke-Clone([string[]]$A) {
    $to = Get-Opt $A '-To'
    if (-not $to) { Write-Host 'usage: torch.ps1 clone -To I:\ [-Yes] [-NoVerify] [-NoTools] [source...]'; return 2 }
    $to = Get-DriveRoot $to
    $srcs = Get-Rest $A @('-to') @('-yes', '-noverify', '-notools')
    if (-not (Test-Flag $A '-NoTools')) {
        # preflight: the tools store must be complete (and fit) before any plan, copy or verify
        $rc = Invoke-Tools @('carry', '--to', $to, '--check') $to
        if ($rc -ne 0) {
            Write-Host "refused before planning: no complete drive-tools store to carry to $to (exit $rc); nothing copied."
            Write-Host "Fix it with: torch tools fetch   - or clone without the tools: torch clone -To $to -NoTools"
            return $(if ($rc -eq 1) { 1 } else { $rc })
        }
    }
    $rc = Invoke-Index (@('clone') + $srcs + @('--to', $to, '--plan'))
    if ($rc -ne 0) { Write-Host "plan failed (exit $rc); nothing copied"; return $rc }
    if (-not (Test-Flag $A '-Yes')) {
        $ans = Read-Host "Copy the items marked 'copy' above to $to ? [y/N]"
        if ($ans -notmatch '^[yY]') { Write-Host 'cancelled; nothing copied'; return 0 }
    }
    $rc = Invoke-Index (@('clone') + $srcs + @('--to', $to))
    if ($rc -ne 0) { Write-Host "clone exit $rc; resume with the same command (copies are resumable)"; return $rc }
    if (-not (Test-Flag $A '-NoVerify')) {
        Write-Host "deep verify of $to ..."
        $rc = Invoke-Index @('verify', 'all', '--drive', $to, '--deep')
        if ($rc -ne 0) { return $rc }
    }
    if (Test-Flag $A '-NoTools') { return 0 }
    # the same pinned tools on the target: apps\_offline copied (hash-checked), then seeded offline
    Write-Host "drive tools for $to ..."
    $rc = Invoke-Tools @('carry', '--to', $to) $to
    if ($rc -ne 0) { Write-Host "tools carry exit $rc (run: torch tools fetch, then torch tools carry -To $to)"; return $rc }
    return (Invoke-Tools @('seed', '--drive', $to) $to)
}

# ---- drive tools (seed / tools) ----------------------------------------------------------
function Invoke-Tools([string[]]$A, [string]$OtherDrive = $null) {
    $py = Get-ToolsRunner $Root $ScriptDir @($OtherDrive)
    $saved = $env:PYTHONPATH; $env:PYTHONPATH = $ScriptDir     # the runner ignores it (._pth); others need it
    try { & $py -m prometheus_index.tools @A | Out-Host; $rc = $LASTEXITCODE } finally { $env:PYTHONPATH = $saved }
    return $rc
}
function ConvertTo-ToolsArgs([string[]]$A) {
    # torch-style options -> prometheus_index.tools options
    $map = @{ '-drive' = '--drive'; '-to' = '--to'; '-venv' = '--venv'; '-yes' = '--yes'; '-verify' = '--verify';
              '-check' = '--check'; '-plan' = '--plan'; '-offline' = '--offline' }
    $out = @()
    for ($i = 0; $i -lt $A.Count; $i++) {
        $k = $A[$i].ToLower()
        if ($map.ContainsKey($k)) {
            $out += $map[$k]
            if ($k -in '-drive', '-to', '-venv' -and $i + 1 -lt $A.Count) { $i++; $out += (Get-DriveRoot $A[$i]) }
        } else { $out += $A[$i] }
    }
    return ,$out
}
function Invoke-Models([string[]]$A) {
    # models fetch [-Tier low|mid|high|all] [-Drive X:\] : download the pinned model files that are
    #   missing (online; each hash-checked in Python), then verify them all with Get-FileHash
    # models verify [-Drive X:\] : Get-FileHash every pinned model file that is present
    $sub = if ($A.Count) { $A[0].ToLower() } else { 'verify' }
    if ($sub -notin 'fetch', 'verify') {
        Write-Host 'usage: torch.ps1 models fetch|verify [-Tier low|mid|high|all] [-Drive X:\]'
        return 2
    }
    $drive = Get-Opt $A '-Drive'
    $target = if ($drive) { Get-DriveRoot $drive } else { $Root }
    if ($sub -eq 'fetch') {
        $saved = $env:PYTHONPATH; $env:PYTHONPATH = $ScriptDir
        try { & (Get-Py) -m prometheus_index.models fetch --root $target --tier (Get-Opt $A '-Tier' 'all') | Out-Host; $rc = $LASTEXITCODE }
        finally { $env:PYTHONPATH = $saved }
        if ($rc -ne 0) { return $rc }
    }
    & (Join-Path $ScriptDir 'verify-models.ps1') -Root $target | Out-Host
    return $LASTEXITCODE
}
function Invoke-ToolsVerb([string[]]$A) {
    $sub = if ($A.Count) { $A[0].ToLower() } else { 'status' }
    if ($sub -notin 'status', 'fetch', 'update', 'rollback', 'carry', 'compare-venv') {
        Write-Host 'usage: torch.ps1 tools status|fetch|update|rollback|carry|compare-venv [tool...] [-Drive X:\] (torch.ps1 help)'
        return 2
    }
    $rest = ConvertTo-ToolsArgs @($A | Select-Object -Skip 1)
    $other = Get-Opt $A '-To' (Get-Opt $A '-Drive')
    if ($other) { $other = Get-DriveRoot $other }
    if ($sub -eq 'update' -and -not ($rest | Where-Object { $_ -in '--check', '--plan', '--yes' })) {
        # plan (with the stale-OCR count) -> y/N here -> apply; nothing is changed before the answer
        $rc = Invoke-Tools (@('update', '--plan') + $rest) $other
        if ($rc -ne 0) { return $rc }
        $py = Get-ToolsRunner $Root $ScriptDir @($other)
        $saved = $env:PYTHONPATH; $env:PYTHONPATH = $ScriptDir
        try { $rows = @((& $py -m prometheus_index.tools plan-json @($rest | Where-Object { $_ -ne '--offline' })) -join "`n" | ConvertFrom-Json) }
        finally { $env:PYTHONPATH = $saved }
        if (-not @($rows | Where-Object { $_.state -ne 'ok' }).Count) { return 0 }
        $ans = Read-Host 'Apply this update? [y/N]'
        if ($ans -notmatch '^[yY]') { Write-Host 'cancelled; nothing changed'; return 0 }
        $rest += '--yes'
    }
    return (Invoke-Tools (@($sub) + $rest) $other)
}
function Invoke-Seed([string[]]$A) {
    $d = Get-Opt $A '-Drive'
    $drive = Get-DriveRoot $d
    $extra = Get-Rest $A @('-drive') @()
    return (Invoke-Tools (@('seed', '--drive', $drive) + $extra) $drive)
}

# ---- chain ----------------------------------------------------------------------------
function Invoke-Chain([string[]]$A) {
    $sub = if ($A.Count) { $A[0].ToLower() } else { 'help' }
    $chainPs1 = Join-Path $ScriptDir 'torch-chain.ps1'
    $base = Join-Path $Root 'run\chains'
    switch ($sub) {
        'start' {
            $rest = @($A | Select-Object -Skip 1)
            $name = Get-Opt $rest '-Name' 'chain'
            $dir = Join-Path $base ("{0}-{1}" -f $name, (Get-Date -Format 'yyyyMMdd-HHmmss'))
            New-Item -ItemType Directory -Force $dir | Out-Null
            # every argument single-quoted except -Switch names; passed as -EncodedCommand so drive
            # roots like I:\ and comma lists survive the Windows command line untouched
            $quoted = ($rest | ForEach-Object { if ($_ -match '^-[A-Za-z]+$') { $_ } else { "'$($_ -replace "'", "''")'" } }) -join ' '
            $inner = "& '$($chainPs1 -replace "'", "''")' -Dir '$($dir -replace "'", "''")' $quoted; exit `$LASTEXITCODE"
            $enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($inner))
            $cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -EncodedCommand $enc"
            Set-Content -LiteralPath (Join-Path $dir 'command.txt') -Value $inner
            $si = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ PriorityClass = [uint32]16384 }
            $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmd; CurrentDirectory = $ScriptDir; ProcessStartupInformation = $si }
            if ($r.ReturnValue -ne 0) { Write-Host "could not start the chain (Win32_Process.Create $($r.ReturnValue))"; return 1 }
            Set-Content -LiteralPath (Join-Path $dir 'launcher.pid') -Value $r.ProcessId
            Write-Host "chain started detached at BelowNormal: launcher PID $($r.ProcessId)"
            Write-Host "  status: $dir\status.json   log: $dir\chain.log"
            Write-Host "  check:  torch.ps1 chain status    stop before next step: torch.ps1 chain stop"
            return 0
        }
        { $_ -in 'status', 'stop' } {
            $dir = Get-Opt $A '-Dir'
            if (-not $dir) {
                $last = Get-ChildItem -LiteralPath $base -Directory -ErrorAction SilentlyContinue | Sort-Object Name | Select-Object -Last 1
                if (-not $last) { Write-Host "no chains under $base"; return 1 }
                $dir = $last.FullName
            }
            if ($sub -eq 'stop') {
                Set-Content -LiteralPath (Join-Path $dir 'STOP') -Value (Get-Date -Format s)
                Write-Host "STOP file written: the chain stops before its next step ($dir)."
                Write-Host "To stop the running step too: torch.ps1 pause all  (or cancel all)"
                return 0
            }
            $st = Join-Path $dir 'status.json'
            if (Test-Path -LiteralPath $st) {
                $s = Get-Content -LiteralPath $st -Raw | ConvertFrom-Json
                Write-Host ("{0}: state={1} step={2} {3}" -f $dir, $s.state, $s.step, $s.message)
            } else { Write-Host "${dir}: no status.json yet" }
            $lp = Join-Path $dir 'launcher.pid'
            if (Test-Path -LiteralPath $lp) {
                $procId = [int](Get-Content -LiteralPath $lp -Raw).Trim()
                Write-Host ("launcher PID {0}: {1}" -f $procId, $(if (Get-Process -Id $procId -ErrorAction SilentlyContinue) { 'running' } else { 'exited' }))
            }
            $log = Join-Path $dir 'chain.log'
            if (Test-Path -LiteralPath $log) { Get-Content -LiteralPath $log -Tail 15 }
            return 0
        }
        default { & $chainPs1 -Help; return 0 }
    }
}

# ---- dispatch -------------------------------------------------------------------------
$verb = if ($args.Count) { "$($args[0])".ToLower() } else { 'help' }
# `torch.ps1 chain start -Update a,b` hands PowerShell an array for a,b: keep it as "a,b"
$rest = @($args | Select-Object -Skip 1 | ForEach-Object { if ($_ -is [array]) { $_ -join ',' } else { "$_" } })
$code = 0
switch ($verb) {
    { $_ -in 'help', '-h', '--help', '/?' } { Show-Help }
    { $_ -in 'build', 'update', 'rebuild', 'verify', 'status', 'jobs', 'pause', 'resume', 'cancel', 'query', 'ocr', 'remove', 'fetch-model' } {
        $code = Invoke-Index (@($verb) + $rest)
    }
    'clone' { $code = Invoke-Clone $rest }
    'seed' { $code = Invoke-Seed $rest }
    'tools' { $code = Invoke-ToolsVerb $rest }
    'models' { $code = Invoke-Models $rest }
    'chain' { $code = Invoke-Chain $rest }
    'kiwix' { $code = Invoke-Kiwix $rest }
    'ai' { $code = Invoke-Ai $rest }
    default { Write-Host "unknown verb '$verb'"; Show-Help; $code = 2 }
}
exit $code
