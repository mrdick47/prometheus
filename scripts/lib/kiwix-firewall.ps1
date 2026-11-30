# torch.ps1 kiwix firewall add|remove|status: the one inbound rule `kiwix start -Lan` needs.
#
# The rule is fixed: display name "Prometheus Kiwix 8080", inbound, allow, TCP 8080 only,
# Private profile only, remote addresses LocalSubnet only. Nothing else is ever added,
# changed or removed (8081 llamafile and 8082 RAG never get a rule; they stay on localhost).
# add and remove are idempotent. Both need an elevated PowerShell; without one they change
# nothing and print the exact command to run elevated. status never needs elevation.
# Dot-sourced by torch.ps1. The NetSecurity cmdlets and the elevation/OS checks are looked up by
# name at call time, so tests can replace them with functions (pwsh on Linux has none).

$script:KfwSpec = [ordered]@{
    DisplayName   = 'Prometheus Kiwix 8080'
    Direction     = 'Inbound'
    Action        = 'Allow'
    Protocol      = 'TCP'
    LocalPort     = '8080'
    Profile       = 'Private'
    RemoteAddress = 'LocalSubnet'
}

function Test-KfwSupported {
    if ($PSVersionTable.PSEdition -eq 'Desktop') { return $true }   # Windows PowerShell 5.1
    return [bool]$IsWindows
}

function Test-KfwElevated {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    return ([Security.Principal.WindowsPrincipal]$id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-KfwNewRuleCommand {
    $s = $script:KfwSpec
    return ('New-NetFirewallRule -DisplayName "{0}" -Direction {1} -Action {2} -Protocol {3} -LocalPort {4} -Profile {5} -RemoteAddress {6} -Group "Prometheus"' -f
        $s.DisplayName, $s.Direction, $s.Action, $s.Protocol, $s.LocalPort, $s.Profile, $s.RemoteAddress)
}

function Get-KfwElevatedCommand([string]$TorchPs1, [string]$Verb) {
    # one line to paste into any PowerShell: opens a UAC prompt and runs the same verb elevated
    $p = $TorchPs1 -replace "'", "''"
    return "Start-Process powershell.exe -Verb RunAs -ArgumentList '-NoProfile -ExecutionPolicy Bypass -NoExit -File `"$p`" kiwix firewall $Verb'"
}

function Get-KfwState {
    # returns @{ State = absent|ok|differs|duplicate; Rules = @(descriptions); Problems = @() }
    $name = $script:KfwSpec.DisplayName
    $rules = @(Get-NetFirewallRule -DisplayName $name -ErrorAction SilentlyContinue)
    if ($rules.Count -eq 0) { return @{ State = 'absent'; Rules = @(); Problems = @() } }
    $descs = @(); $problems = @()
    foreach ($r in $rules) {
        $pf = Get-NetFirewallPortFilter -AssociatedNetFirewallRule $r
        $af = Get-NetFirewallAddressFilter -AssociatedNetFirewallRule $r
        $have = [ordered]@{
            Enabled       = "$($r.Enabled)"
            Direction     = "$($r.Direction)"
            Action        = "$($r.Action)"
            Protocol      = "$($pf.Protocol)"
            LocalPort     = (@($pf.LocalPort) | ForEach-Object { "$_" }) -join ','
            Profile       = "$($r.Profile)"
            RemoteAddress = (@($af.RemoteAddress) | ForEach-Object { "$_" }) -join ','
        }
        $descs += (($have.Keys | ForEach-Object { "$_=$($have[$_])" }) -join ' ')
        if ($have.Enabled -ne 'True') { $problems += 'rule is disabled' }
        foreach ($k in 'Direction', 'Action', 'Protocol', 'LocalPort', 'Profile', 'RemoteAddress') {
            if ($have[$k] -ne $script:KfwSpec[$k]) { $problems += "$k is '$($have[$k])', want '$($script:KfwSpec[$k])'" }
        }
    }
    $state = if ($rules.Count -gt 1) { 'duplicate' } elseif ($problems.Count) { 'differs' } else { 'ok' }
    if ($rules.Count -gt 1) { $problems += "$($rules.Count) rules share the name '$name'" }
    return @{ State = $state; Rules = $descs; Problems = $problems }
}

function Write-KfwNeedsElevation([string]$TorchPs1, [string]$Verb) {
    Write-Host "kiwix firewall ${Verb}: needs an elevated PowerShell (Run as administrator); nothing was changed."
    Write-Host "Run this (it asks for UAC consent, then runs the same command elevated):"
    Write-Host "  $(Get-KfwElevatedCommand $TorchPs1 $Verb)"
    if ($Verb -eq 'add') {
        Write-Host "or, in a PowerShell that is already elevated:"
        Write-Host "  $(Get-KfwNewRuleCommand)"
    } else {
        Write-Host "or, in a PowerShell that is already elevated:"
        Write-Host "  Remove-NetFirewallRule -DisplayName `"$($script:KfwSpec.DisplayName)`""
    }
}

function Invoke-KiwixFirewall([string[]]$A, [string]$TorchPs1) {
    $verb = if ($A.Count) { "$($A[0])".ToLower() } else { 'status' }
    if ($verb -notin 'add', 'remove', 'status') {
        Write-Host 'usage: torch.ps1 kiwix firewall add|remove|status'
        return 2
    }
    if (-not (Test-KfwSupported)) {
        Write-Host 'kiwix firewall: Windows only (Windows Defender Firewall); nothing to do on this OS.'
        return 2
    }
    $name = $script:KfwSpec.DisplayName
    $want = "inbound allow TCP $($script:KfwSpec.LocalPort), profile $($script:KfwSpec.Profile), remote $($script:KfwSpec.RemoteAddress)"
    $s = Get-KfwState
    switch ($verb) {
        'status' {
            switch ($s.State) {
                'absent' { Write-Host "firewall rule '$name': absent (other PCs cannot reach kiwix-serve on 8080; add it with: torch kiwix firewall add)" }
                'ok' { Write-Host "firewall rule '$name': present and correct ($want)" }
                default { Write-Host "firewall rule '$name': $($s.State) - $($s.Problems -join '; ') (fix: torch kiwix firewall add)" }
            }
            foreach ($d in $s.Rules) { Write-Host "  $d" }
            $prof = @(Get-NetConnectionProfile -ErrorAction SilentlyContinue)
            foreach ($p in $prof) {
                $note = if ("$($p.NetworkCategory)" -ne 'Private') { '  <- the rule applies to Private networks only' } else { '' }
                Write-Host "  network '$($p.Name)' ($($p.InterfaceAlias)): $($p.NetworkCategory)$note"
            }
            return $(if ($s.State -eq 'ok') { 0 } elseif ($s.State -eq 'absent') { 1 } else { 3 })
        }
        'add' {
            if ($s.State -eq 'ok') { Write-Host "firewall rule '$name' is already present and correct; nothing changed."; return 0 }
            if (-not (Test-KfwElevated)) { Write-KfwNeedsElevation $TorchPs1 'add'; return 1 }
            if ($s.State -ne 'absent') {
                Write-Host "replacing '$name' ($($s.State): $($s.Problems -join '; '))"
                Remove-NetFirewallRule -DisplayName $name -ErrorAction Stop
            }
            $p = $script:KfwSpec
            New-NetFirewallRule -DisplayName $p.DisplayName -Direction $p.Direction -Action $p.Action -Protocol $p.Protocol `
                -LocalPort $p.LocalPort -Profile $p.Profile -RemoteAddress $p.RemoteAddress -Group 'Prometheus' `
                -Description 'kiwix-serve library for this LAN (torch kiwix start -Lan). Managed by torch kiwix firewall.' -ErrorAction Stop | Out-Null
            $after = Get-KfwState
            if ($after.State -ne 'ok') { Write-Host "rule added but it does not check out: $($after.Problems -join '; ')"; return 1 }
            Write-Host "firewall rule '$name' added ($want)."
            return 0
        }
        'remove' {
            if ($s.State -eq 'absent') { Write-Host "firewall rule '$name' is not present; nothing changed."; return 0 }
            if (-not (Test-KfwElevated)) { Write-KfwNeedsElevation $TorchPs1 'remove'; return 1 }
            Remove-NetFirewallRule -DisplayName $name -ErrorAction Stop
            Write-Host "firewall rule '$name' removed."
            return 0
        }
    }
}
