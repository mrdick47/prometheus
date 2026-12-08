# Prometheus chain runner (BAC-259): build/rebuild/update/OCR -> meta check -> deep verify ->
# clone plan gate -> clone -> deep verify of the target. Generalised from the 2026-11-29
# rebuild-clone run-chain.ps1. Normally started detached at BelowNormal by
#   torch.ps1 chain start <options>
# which creates the chain directory (run\chains\<name>-<time>) and passes -Dir.
# Each index step is its own `index` process at --priority low, so torch.ps1 pause|resume|cancel all
# work as usual. A STOP file in the chain directory stops the chain before its next step.
param(
    [string]$Dir,
    [string[]]$Build = @(),
    [string[]]$Rebuild = @(),
    [string[]]$Update = @(),
    [string[]]$Ocr = @(),
    [switch]$NoDefer,
    [string]$CloneTo,
    [string[]]$ExpectCopy = @(),
    [string[]]$AllowErrors = @(),
    [int]$HeadroomGB = 25,
    [switch]$AllowZimCopy,
    [switch]$NoVerify,
    [switch]$AllowSelfRetrievalMiss,
    [int]$StartAt = 1,
    [switch]$SelfTest,
    [switch]$SeedTarget,
    [string]$Name = 'chain',
    [switch]$Help
)
if ($Help -or -not $Dir) {
@"
torch.ps1 chain start [options]      (runs this script detached at BelowNormal)

  -Build a,b        build these sources (step 1)
  -Rebuild a,b      rebuild from scratch (step 2)
  -Update a,b       update (step 3)              'all' works for any of these
  -Ocr a,b          OCR pass for scanned PDFs (step 4)
  -NoDefer          include defer_ocr sources (index.conf; Survivor Library) in steps 1-4:
                    passes --no-defer to build, rebuild, update and ocr. Without it the chain
                    refuses to start when one of those steps names a deferred source.
                    Phase 2: -Build ...,survivorlibrary.com_en_all -Ocr survivorlibrary.com_en_all -NoDefer
  -AllowErrors src=N,src2=M
                    accept exactly N extraction errors for src in the meta check (step 5);
                    any other source with errors>0 stops the chain
  -NoVerify         skip the deep verify of the touched sources on this drive (step 6)
  -CloneTo I:\      then plan (step 7), clone (step 8) and deep-verify the target (step 9)
  -ExpectCopy a,b   the plan may copy/replace ONLY these (default: the touched sources;
                    '*' = whatever the clone preset selects); anything else stops the chain
  -HeadroomGB 25    planned bytes must fit in target free space minus this
  -AllowZimCopy     let the plan copy ZIM files (default: stop if it would)
  -AllowSelfRetrievalMiss
                    accept a verify whose only problem is a self-retrieval sample miss
  -StartAt N        resume at step N (earlier steps are skipped; the plan gate always runs
                    before a clone)
  -SeedTarget       after a clone that verifies (step 9): copy the pinned drive tools
                    (apps\_offline) to the target and install them there (step 10, torch seed)
  -SelfTest         read-only dry run: jobs check, meta check, plan gate; no writes
  -Name nightly     chain directory name prefix

  Files in the chain directory: status.json (state, step, exit codes), chain.log (all output),
  STOP (create it - or run torch.ps1 chain stop - to stop before the next step).
  Exit: 0 finished (see status.json state), 1 stopped by a gate/failure/STOP, 2 refused to start.
"@
    if ($Help) { exit 0 } else { exit 2 }
}

$ErrorActionPreference = 'Continue'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = Split-Path -Parent $ScriptDir
$Log = Join-Path $Dir 'chain.log'
$Status = Join-Path $Dir 'status.json'
. (Join-Path $ScriptDir 'lib\drive-tools.ps1')
$Py = Get-PrometheusPython $Root     # apps\python first; venv-index / PATH only with a warning
$env:PYTHONPATH = $ScriptDir
Set-Location $ScriptDir

function L($x) { return ,@($x | ForEach-Object { "$_" -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ }) }
$Build = L $Build; $Rebuild = L $Rebuild; $Update = L $Update; $Ocr = L $Ocr; $ExpectCopy = L $ExpectCopy
$Allowed = @{}
foreach ($a in (L $AllowErrors)) {
    if ($a -notmatch '^(.+)=(\d+)$') { Write-Host "bad -AllowErrors item '$a' (want source=N)"; exit 2 }
    $Allowed[$Matches[1]] = [int]$Matches[2]
}
$Touched = @($Build + $Rebuild + $Update + $Ocr | Select-Object -Unique)

function Get-DeferList {
    # defer_ocr from config\index.conf (the indexer's default when the key is absent)
    $f = Join-Path $Root 'config\index.conf'
    $v = 'survivorlibrary.com_en_all'
    if (Test-Path -LiteralPath $f) {
        foreach ($line in Get-Content -LiteralPath $f) {
            if ($line -match '^\s*defer_ocr\s*[=:]\s*(.*)$') { $v = $Matches[1] }
        }
    }
    return ,@($v -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
}
$DeferArgs = @(); if ($NoDefer) { $DeferArgs = @('--no-defer') }
if (-not $NoDefer -and -not $SelfTest) {
    $defer = Get-DeferList
    $hit = @(@($Build + $Rebuild + $Update + $Ocr) | Where-Object { $s = $_; $s -ne 'all' -and @($defer | Where-Object { $s -eq $_ -or $s.StartsWith($_) }).Count } | Select-Object -Unique)
    if ($hit.Count) {
        New-Item -ItemType Directory -Force $Dir | Out-Null
        Add-Content -Path $Log -Value "[$((Get-Date).ToString('s'))] refused: $($hit -join ', ') is in defer_ocr (config\index.conf); add -NoDefer to build/OCR it on purpose"
        Write-Host "refused: $($hit -join ', ') is in defer_ocr (config\index.conf); add -NoDefer to build/OCR it on purpose"
        exit 2
    }
}

$st = [ordered]@{ chain = (Split-Path -Leaf $Dir); launcher_pid = $PID; started = (Get-Date).ToString('s');
    state = 'running'; step = ''; source = ''; step_started = ''; exit_codes = [ordered]@{}; message = '';
    start_at = $StartAt; selftest = [bool]$SelfTest; no_defer = [bool]$NoDefer; touched = $Touched; clone_to = $CloneTo;
    expect_copy = $ExpectCopy; allowed_errors = $Allowed; self_retrieval_only = @() }
function Save-Status { $tmp = "$Status.tmp"; ($st | ConvertTo-Json -Depth 6) | Set-Content -Path $tmp -Encoding UTF8; Move-Item -Force $tmp $Status }
function W($m) { $l = "[$((Get-Date).ToString('yyyy-MM-dd HH:mm:ss'))] $m"; Add-Content -Path $Log -Value $l }
function Stop-Chain($why) { W "CHAIN STOPPED: $why"; $st.state = 'stopped'; $st.message = $why; Save-Status; exit 1 }
function Step($n, $name, $src) {
    $st.step = "$n-$name"; $st.source = $src   # on STOP, status.json names the step that did not start
    if (Test-Path (Join-Path $Dir 'STOP')) { Stop-Chain 'STOP file present' }
    $st.step_started = (Get-Date).ToString('s'); Save-Status
    W "=== STEP $n-$name :: $src"
}
function Idx([string[]]$IdxArgs) {
    # one `index` command; output teed to chain.log; returns the lines; sets $script:rc
    W ("RUN index " + ($IdxArgs -join ' '))
    $lines = New-Object System.Collections.Generic.List[string]
    & $Py -m prometheus_index @IdxArgs 2>&1 | ForEach-Object { $s = "$_"; Add-Content -Path $Log -Value "    $s"; $lines.Add($s) }
    $script:rc = $LASTEXITCODE
    W "EXIT $script:rc"
    return ,$lines
}
function Tools([string[]]$TArgs) {
    W ("RUN tools " + ($TArgs -join ' '))
    & $Py -m prometheus_index.tools @TArgs 2>&1 | ForEach-Object { Add-Content -Path $Log -Value "    $_" }
    $script:rc = $LASTEXITCODE
    W "EXIT $script:rc"
}
function Json-Tail($lines) {
    # the JSON document printed after the log lines (json.dumps(indent=1) starts with a lone [ or {)
    $i = -1
    for ($k = $lines.Count - 1; $k -ge 0; $k--) {
        if ($lines[$k] -eq '[]') { return @() }
        if ($lines[$k] -eq '[' -or $lines[$k] -eq '{') { $i = $k; break }
    }
    if ($i -lt 0) { return $null }
    return (($lines[$i..($lines.Count - 1)]) -join "`n" | ConvertFrom-Json)
}
function Expand-All([string[]]$srcs) {
    if ($srcs -notcontains 'all') { return ,$srcs }
    $r = Idx @('status', '--json')
    # 'all' = every source that has an index on this drive (unbuilt and orphaned ones are skipped)
    return ,@((Json-Tail $r) | Where-Object { $_.size -gt 0 -and $_.state -ne 'orphaned' -and $_.drive -eq $Root } | ForEach-Object { $_.source } | Select-Object -Unique)
}
function Check-Meta($drive, [string[]]$srcs) {
    $m = (& $Py -m prometheus_index.metacheck $drive @srcs) | ConvertFrom-Json
    $bad = @()
    foreach ($s in $srcs) {
        $x = $m.$s
        W "META $s@$drive : present=$($x.present) errors=$($x.errors) needs_ocr=$($x.needs_ocr) ocr_pending=$($x.ocr_pending) articles=$($x.articles) chunks=$($x.chunks) bytes=$($x.bytes) run_state=$($x.run_state) recap_state=$($x.recap_state)"
        $n = [int]("0" + $x.errors)
        $okErr = ($n -eq 0) -or ($Allowed.ContainsKey($s) -and $n -eq $Allowed[$s])
        if ($n -gt 0 -and $okErr) { W "META $s@$drive : errors=$n is on the allow-list - accepted" }
        if (-not $x.present -or -not $okErr -or $x.run_state -ne 'idle' -or $x.recap_state) { $bad += $s }
    }
    return ,$bad
}
function Verify([string[]]$IdxArgs, [string]$tag) {
    $out = Idx (@('verify') + $IdxArgs + @('--deep', '--json'))
    $st.exit_codes[$tag] = $script:rc; Save-Status
    $res = Json-Tail $out
    if ($null -eq $res) { W "VERIFY $tag : no JSON result"; return $false }
    $ok = $true
    foreach ($r in @($res)) {
        $label = "$($r.source)@$($r.drive)"; $probs = @($r.problems)
        if ($probs.Count -eq 0 -and $r.state -eq 'up to date') { W "VERIFY $label : OK"; continue }
        if ($probs.Count -eq 0) { W "VERIFY $label : state '$($r.state)'"; $ok = $false; continue }
        $other = @($probs | Where-Object { $_ -notmatch '^self-retrieval failed for \d+/\d+ sampled chunks$' })
        if ($other.Count -eq 0 -and $AllowSelfRetrievalMiss) { W "VERIFY $label : self-retrieval sample miss only - accepted"; $st.self_retrieval_only += $label; continue }
        W "VERIFY $label : FAIL $($probs -join '; ')"; $ok = $false
    }
    return $ok
}
function Run-Index($n, $name, $cmd, [string[]]$srcs, [string[]]$extra = @()) {
    if (-not $srcs.Count -or $StartAt -gt $n) { return }
    Step $n $name ($srcs -join ',')
    $null = Idx (@($cmd) + $srcs + $extra + @('--priority', 'low'))
    $st.exit_codes["$n-$name"] = $script:rc; Save-Status
    if ($script:rc -ne 0) { Stop-Chain "$cmd exit $script:rc" }
}

New-Item -ItemType Directory -Force $Dir | Out-Null
if (Test-Path $Status) {
    if ($StartAt -le 1 -and -not $SelfTest) { Add-Content -Path $Log -Value "[$((Get-Date).ToString('s'))] status.json exists; use -StartAt N to resume or a new chain directory"; exit 2 }
    Move-Item -Force $Status (Join-Path $Dir ("status-{0}.json" -f (Get-Date -Format 'yyyyMMdd-HHmmss')))
}
W "chain start: launcher PID $PID, root $Root, StartAt $StartAt, SelfTest $([bool]$SelfTest)"
W "touched: $($Touched -join ',')  no-defer: $([bool]$NoDefer)  clone-to: $CloneTo  expect-copy: $($ExpectCopy -join ',')  allow-errors: $(($Allowed.Keys | ForEach-Object { "$_=$($Allowed[$_])" }) -join ',')"
Save-Status

# 0. nothing else may be running
Step 0 'jobs' '-'
$j = Idx @('jobs')
$running = @($j | Where-Object { $_ -match '@' -and $_ -notmatch '\s(done|cancelled|interrupted)\s' })
if ($running.Count) { Stop-Chain "index jobs shows running jobs: $($running -join ' | ')" }
if ($SeedTarget -and $CloneTo -and -not $SelfTest -and $StartAt -le 10) {
    # preflight for step 10: a missing tools store stops the chain now, not after a long clone
    $null = Tools @('carry', '--to', $CloneTo, '--check')
    $st.exit_codes['0-tools-check'] = $script:rc; Save-Status
    if ($script:rc -ne 0) { Stop-Chain "-SeedTarget: no complete drive-tools store to carry to $CloneTo (torch tools fetch first, or drop -SeedTarget)" }
}

if (-not $SelfTest) {
    Run-Index 1 'build' 'build' $Build $DeferArgs
    Run-Index 2 'rebuild' 'rebuild' $Rebuild $DeferArgs
    Run-Index 3 'update' 'update' $Update $DeferArgs
    Run-Index 4 'ocr' 'ocr' $Ocr $DeferArgs
}

$TouchedIds = Expand-All $Touched
if ($TouchedIds.Count -and $StartAt -le 5) {
    Step 5 'meta' ($TouchedIds -join ',')
    $bad = Check-Meta $Root $TouchedIds
    if ($bad.Count) { Stop-Chain "meta not clean (errors/run_state/recap) for: $($bad -join ', ')" }
}
if ($TouchedIds.Count -and $StartAt -le 6 -and -not $NoVerify -and -not $SelfTest) {
    Step 6 'verify' ($TouchedIds -join ',')
    if (-not (Verify $TouchedIds '6-verify')) { Stop-Chain 'verify failed (see chain.log)' }
}

if ($CloneTo) {
    # 7. plan gate: always runs before a clone, even with -StartAt 8
    Step 7 'plan' $CloneTo
    $p = Idx @('clone', '--to', $CloneTo, '--plan', '--json')
    $st.exit_codes['7-plan'] = $script:rc; Save-Status
    if ($script:rc -ne 0) { Stop-Chain "plan exit $script:rc" }
    $plan = Json-Tail $p
    if ($null -eq $plan) { Stop-Chain 'plan produced no JSON' }
    $copy = @($plan.items | Where-Object { $_.action -eq 'copy' })
    $planned = ($copy | Measure-Object -Property cost -Sum).Sum; if (-not $planned) { $planned = 0 }
    foreach ($it in $plan.items) { W ("PLAN {0,-38} {1,-10} cost={2} zim={3} {4}" -f $it.source, $it.action, $it.cost, $it.copy_zim, $it.reason) }
    W ("PLAN budget={0} free={1} planned={2} copies={3}" -f $plan.budget, $plan.free, $planned, $copy.Count)
    $expect = if ($ExpectCopy.Count) { $ExpectCopy } else { $TouchedIds }
    if ($expect -notcontains '*') {
        $unexpected = @($copy | Where-Object { $expect -notcontains $_.source } | ForEach-Object { $_.source })
        if ($unexpected.Count) { Stop-Chain "plan would copy/replace sources outside the expected set: $($unexpected -join ', ')" }
        $missing = @($plan.items | Where-Object { $expect -contains $_.source -and $_.action -notin @('copy', 'up-to-date') } | ForEach-Object { "$($_.source)=$($_.action)" })
        $notInPlan = @($expect | Where-Object { $plan.items.source -notcontains $_ })
        if ($missing.Count -or $notInPlan.Count) { Stop-Chain "expected sources not copyable: $(($missing + $notInPlan) -join ', ') (not in clone.conf, skipped or excluded?)" }
    }
    $zim = @($copy | Where-Object { $_.copy_zim } | ForEach-Object { $_.source })
    if ($zim.Count -and -not $AllowZimCopy) { Stop-Chain "plan would copy ZIM content (use -AllowZimCopy): $($zim -join ', ')" }
    if ($planned -gt ([double]$plan.free - [double]$HeadroomGB * 1GB)) { Stop-Chain "planned $planned B does not fit: free $($plan.free) B minus $HeadroomGB GiB headroom" }
    W "PLAN OK: $($copy.Count) copies, $planned B"
    if (-not $SelfTest) {
        Step 8 'clone' (($copy | ForEach-Object { $_.source }) -join ',')
        # always run the clone: even with no indexes to copy it carries the drive-root
        # launchers, README.txt, scripts\ and the portable tools to the target (own step)
        if (-not $copy.Count) { W 'nothing to copy (the clone still carries the drive files)' }
        $null = Idx @('clone', '--to', $CloneTo, '--priority', 'low')
        $st.exit_codes['8-clone'] = $script:rc; Save-Status
        if ($script:rc -ne 0) { Stop-Chain "clone exit $script:rc" }
        Step 9 'verify-target' $CloneTo
        if (-not (Verify @('all', '--drive', $CloneTo) '9-verify-target')) {
            $st.state = 'finished-with-failures'; $st.message = "target verify failures on $CloneTo (see chain.log)"
            W "CHAIN FINISHED WITH FAILURES: $($st.message)"; $st.step = 'done'; Save-Status; exit 0
        }
        if ($SeedTarget -and -not $SelfTest) {
            # 10. the same pinned tools on the target: copy apps\_offline (hash-checked), seed offline
            Step 10 'seed-target' $CloneTo
            $null = Tools @('carry', '--to', $CloneTo)
            if ($script:rc -eq 0) { $null = Tools @('seed', '--drive', $CloneTo) }
            $st.exit_codes['10-seed-target'] = $script:rc; Save-Status
            if ($script:rc -ne 0) { Stop-Chain "seeding the tools on $CloneTo failed (exit $script:rc)" }
        }
    }
}
$st.state = if ($SelfTest) { 'selftest-done' } else { 'finished-ok' }
$st.message = 'all steps ok'; $st.step = 'done'; $st.source = ''; Save-Status
W "CHAIN FINISHED: $($st.state)"
exit 0
