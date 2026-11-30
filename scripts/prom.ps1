# Prometheus front door (BAC-259): one command for indexes, clones, chains, OCR, the Kiwix
# web server and the local AI. Run from the drive it should act on, e.g. J:\scripts\prom.ps1.
#
#   .\scripts\prom.ps1 help
#
# If script execution is blocked:
#   powershell -ExecutionPolicy Bypass -File J:\scripts\prom.ps1 status
$ErrorActionPreference = 'Stop'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = Split-Path -Parent $ScriptDir
$IndexPs1 = Join-Path $ScriptDir 'index.ps1'

function Show-Help {
@"
Prometheus - usage: prom.ps1 <verb> [arguments]          (drive root: $Root)

Indexes (same arguments as scripts\index.ps1; long jobs run at BelowNormal by default)
  status | jobs                                what is built, stale, running
  build | update | rebuild <source...|all>     e.g. prom.ps1 update armypubs_en_all
  verify <source...|all> [--deep] [--drive I:\]
  pause | resume | cancel <source...|all>      control a running build/update/clone/ocr
  query "<text>" [-k 5]                        search the indexes from the console
  ocr --plan | ocr <source...|all>             OCR scanned PDFs (needs Tesseract, docs\INDEX.md)

Copy to another drive
  clone -To I:\ [-Yes] [-NoVerify] [source...] plan, confirm, clone, then deep-verify the target

Long unattended runs (detached, BelowNormal, status.json + chain.log + STOP file)
  chain start [options]     e.g. chain start -Update a,b -CloneTo I:\ -ExpectCopy a,b
  chain status [-Dir <chain dir>]
  chain stop   [-Dir <chain dir>]               stop before the next step (STOP file)
  chain help                                   all chain options

Kiwix web server (browse and full-text search the ZIMs in a web browser)
  kiwix start [-Drive J:\] [-Port 8080] [-Lan]  -Lan: all IPv4 interfaces (firewall rule needed)
  kiwix stop  [-Drive J:\]
  kiwix status [-Drive J:\]

Local AI (RAG search API on 127.0.0.1:8082; optional llamafile LLM on 8081)
  ai start [-Drive I:\] [-Tier low|mid|high]   -Tier also starts a llamafile model if present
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
function Get-Py {
    if ($env:PROMETHEUS_PYTHON) { return $env:PROMETHEUS_PYTHON }
    $venv = Join-Path $Root 'run\venv-index\Scripts\python.exe'
    if (Test-Path $venv) { return $venv }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    throw 'Python not found (expected run\venv-index; see docs\INDEX.md "Install")'
}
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
function Stop-FromPidFile([string]$Name, [string]$File) {
    $procId = Get-PidFromFile $File
    if (-not $procId) {
        if (Test-Path -LiteralPath $File) { Remove-Item -LiteralPath $File -Force }
        Write-Host "${Name}: not running"
        return
    }
    Stop-Process -Id $procId -ErrorAction SilentlyContinue
    for ($i = 0; $i -lt 25 -and (Get-Process -Id $procId -ErrorAction SilentlyContinue); $i++) { Start-Sleep -Milliseconds 200 }
    if (Get-Process -Id $procId -ErrorAction SilentlyContinue) { Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue }
    Remove-Item -LiteralPath $File -Force -ErrorAction SilentlyContinue
    Write-Host "${Name}: stopped (PID $procId)"
}

function Format-Arg([string]$S) {
    # Start-Process joins -ArgumentList with spaces and does not quote, so wrap a value in
    # quotes only when it contains whitespace (and is not quoted already); never double-quote.
    if ($S -match '\s' -and -not ($S.StartsWith('"') -and $S.EndsWith('"'))) { return '"' + $S + '"' }
    return $S
}
function Start-Hidden([string]$File, [string[]]$ArgList, [string]$LogBase, [string]$WorkDir = $null) {
    $sp = @{ FilePath = $File; ArgumentList = $ArgList; PassThru = $true }
    if ($LogBase) { $sp.RedirectStandardOutput = "$LogBase.log"; $sp.RedirectStandardError = "$LogBase.log.err" }
    if ($WorkDir) { $sp.WorkingDirectory = $WorkDir }
    if ($PSVersionTable.PSVersion.Major -lt 6 -or $IsWindows) { $sp.WindowStyle = 'Hidden' }
    return (Start-Process @sp)
}

# ---- kiwix ------------------------------------------------------------------------------
function Get-KiwixTools([string]$DriveRoot) {
    # kiwix-serve.exe / kiwix-manage.exe under <drive>\apps\windows-x86_64, unpacked on first use
    # from <drive>\apps\kiwix-tools_win-x86_64-*.zip (the drive ships the zip, not the exe).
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
    foreach ($z in $zims) {
        & $Tools.Manage $tmp add $z.FullName | Out-Null
        if ($LASTEXITCODE -ne 0) { Write-Warning "kiwix-manage could not add $($z.Name) (exit $LASTEXITCODE); skipped" }
    }
    Move-Item -LiteralPath $tmp -Destination $xml -Force
    Set-Content -LiteralPath $stamp -Value $want -NoNewline
    return $xml
}
function Invoke-Kiwix([string[]]$A) {
    $sub = if ($A.Count) { $A[0].ToLower() } else { 'status' }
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
            $p = Start-Hidden $tools.Serve @('--library', (Format-Arg $xml), '--port', $port, '--address', $bind, '--monitorLibrary') (Join-Path $logDir 'kiwix-serve')
            Set-Content -LiteralPath $pidFile -Value $p.Id
            for ($i = 0; $i -lt 90 -and -not (Test-Http $url); $i++) { Start-Sleep -Milliseconds 500 }
            if (-not (Test-Http $url)) { Write-Host "kiwix-serve did not answer at $url; see $logDir\kiwix-serve.log.err"; return 1 }
            Write-Host "kiwix-serve PID $($p.Id) serving $drive\library at $url (bound to $bind)"
            if ($bind -eq 'ipv4') { Write-Host "LAN: http://<this-PC-IP>:$port/ works only with an inbound firewall rule for TCP $port (see README)" }
            return 0
        }
        'stop' { Stop-FromPidFile 'kiwix-serve' $pidFile; return 0 }
        'status' {
            $procId = Get-PidFromFile $pidFile
            $ok = Test-Http $url
            Write-Host ("kiwix-serve for {0}: {1}; {2} {3}" -f $drive, $(if ($procId) { "PID $procId" } else { 'no PID' }), $url, $(if ($ok) { 'answers' } else { 'does not answer' }))
            return $(if ($ok) { 0 } else { 1 })
        }
        default { Write-Host 'usage: prom.ps1 kiwix start|stop|status [-Drive J:\] [-Port 8080] [-Lan]'; return 2 }
    }
}

# ---- ai (RAG + optional llamafile) -------------------------------------------------------
function Invoke-Ai([string[]]$A) {
    $sub = if ($A.Count) { $A[0].ToLower() } else { 'status' }
    $conf = Read-Conf $Root
    $port = $conf['RAG_PORT']
    $pidFile = Join-Path $Root 'run\rag.pid'      # same file scripts\stop.ps1 uses
    $url = "http://127.0.0.1:$port"
    switch ($sub) {
        'start' {
            if (Get-PidFromFile $pidFile) { Write-Host "RAG already running (PID $(Get-PidFromFile $pidFile)) at $url/"; return 0 }
            $py = Get-Py
            $logDir = Join-Path $Root 'run\logs'
            $args2 = @('-m', 'prometheus_index.rag', '--port', $port, '--log', (Format-Arg (Join-Path $logDir 'rag.log')),
                       '--kiwix-url', "http://127.0.0.1:$($conf['KIWIX_PORT'])", '--llm-url', "http://127.0.0.1:$($conf['LLAMAFILE_PORT'])")
            $d = Get-Opt $A '-Drive'
            if ($d) { $args2 += @('--drive', (Format-Arg (Get-DriveRoot $d))) }
            New-Item -ItemType Directory -Force $logDir | Out-Null
            $env:PYTHONPATH = $ScriptDir
            $p = Start-Hidden $py $args2 (Join-Path $logDir 'rag-console') $ScriptDir   # start-up errors land here
            Set-Content -LiteralPath (Join-Path $Root 'run\rag.pid') -Value $p.Id
            try { $p.PriorityClass = 'BelowNormal' } catch { }
            for ($i = 0; $i -lt 240 -and -not (Test-Http "$url/health"); $i++) { Start-Sleep -Milliseconds 500 }
            if (-not (Test-Http "$url/health")) { Write-Host "RAG did not start; see $logDir\rag.log and rag-console.log.err, or run it in the foreground: prom.ps1 ai serve"; return 1 }
            Write-Host "RAG PID $($p.Id) at $url/  (try: $url/query?q=water+purification)"
            $tier = Get-Opt $A '-Tier'
            if ($tier) {
                & (Join-Path $ScriptDir 'start-ai.ps1') -Tier $tier | Out-Host
                if ($LASTEXITCODE -ne 0) { Write-Host 'llamafile did not start (no model?); /query works without it' }
            }
            return 0
        }
        'serve' {
            # foreground, for debugging: Ctrl+C stops it
            $saved = $env:PYTHONPATH; $env:PYTHONPATH = $ScriptDir
            try { & (Get-Py) -m prometheus_index.rag --port $port --kiwix-url "http://127.0.0.1:$($conf['KIWIX_PORT'])" @(Get-Rest ($A | Select-Object -Skip 1) @() @()) | Out-Host; $rc = $LASTEXITCODE }
            finally { $env:PYTHONPATH = $saved }
            return $rc
        }
        'stop' {
            Stop-FromPidFile 'RAG' $pidFile
            Stop-FromPidFile 'llamafile' (Join-Path $Root 'run\llamafile.pid')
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
            if (-not $text) { Write-Host 'usage: prom.ps1 ai query "<text>" [-K 5] [-Source a,b]'; return 2 }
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
        default { Write-Host 'usage: prom.ps1 ai start|stop|status|query|serve'; return 2 }
    }
}

# ---- clone (plan -> confirm -> clone -> verify) -------------------------------------------
function Invoke-Clone([string[]]$A) {
    $to = Get-Opt $A '-To'
    if (-not $to) { Write-Host 'usage: prom.ps1 clone -To I:\ [-Yes] [-NoVerify] [source...]'; return 2 }
    $to = Get-DriveRoot $to
    $srcs = Get-Rest $A @('-to') @('-yes', '-noverify')
    $rc = Invoke-Index (@('clone') + $srcs + @('--to', $to, '--plan'))
    if ($rc -ne 0) { Write-Host "plan failed (exit $rc); nothing copied"; return $rc }
    if (-not (Test-Flag $A '-Yes')) {
        $ans = Read-Host "Copy the items marked 'copy' above to $to ? [y/N]"
        if ($ans -notmatch '^[yY]') { Write-Host 'cancelled; nothing copied'; return 0 }
    }
    $rc = Invoke-Index (@('clone') + $srcs + @('--to', $to))
    if ($rc -ne 0) { Write-Host "clone exit $rc; resume with the same command (copies are resumable)"; return $rc }
    if (Test-Flag $A '-NoVerify') { return 0 }
    Write-Host "deep verify of $to ..."
    return (Invoke-Index @('verify', 'all', '--drive', $to, '--deep'))
}

# ---- chain ----------------------------------------------------------------------------
function Invoke-Chain([string[]]$A) {
    $sub = if ($A.Count) { $A[0].ToLower() } else { 'help' }
    $chainPs1 = Join-Path $ScriptDir 'prom-chain.ps1'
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
            Write-Host "  check:  prom.ps1 chain status    stop before next step: prom.ps1 chain stop"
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
                Write-Host "To stop the running step too: prom.ps1 pause all  (or cancel all)"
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
# `prom.ps1 chain start -Update a,b` hands PowerShell an array for a,b: keep it as "a,b"
$rest = @($args | Select-Object -Skip 1 | ForEach-Object { if ($_ -is [array]) { $_ -join ',' } else { "$_" } })
$code = 0
switch ($verb) {
    { $_ -in 'help', '-h', '--help', '/?' } { Show-Help }
    { $_ -in 'build', 'update', 'rebuild', 'verify', 'status', 'jobs', 'pause', 'resume', 'cancel', 'query', 'ocr', 'remove', 'fetch-model' } {
        $code = Invoke-Index (@($verb) + $rest)
    }
    'clone' { $code = Invoke-Clone $rest }
    'chain' { $code = Invoke-Chain $rest }
    'kiwix' { $code = Invoke-Kiwix $rest }
    'ai' { $code = Invoke-Ai $rest }
    default { Write-Host "unknown verb '$verb'"; Show-Help; $code = 2 }
}
exit $code
