"""torch kiwix firewall add|remove|status: one fixed inbound rule (TCP 8080, Private, LocalSubnet),
idempotent, elevation-aware. The NetSecurity cmdlets are replaced by functions (pwsh on Linux has
none), so these tests check the logic and the exact commands, never a real firewall."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PWSH = shutil.which("pwsh")
REPO = Path(__file__).resolve().parents[2]
LIB = REPO / "scripts" / "lib" / "kiwix-firewall.ps1"
NAME = "Prometheus Kiwix 8080"

MOCKS = r"""
$ErrorActionPreference = 'Stop'
. '__LIB__'
$global:rules = @(); $global:calls = @(); $global:elevated = $false; $global:supported = $true
function Test-KfwSupported { $global:supported }
function Test-KfwElevated { $global:elevated }
function Get-NetFirewallRule([string]$DisplayName, $ErrorAction) { @($global:rules | Where-Object { $_.DisplayName -eq $DisplayName }) }
function Get-NetFirewallPortFilter($AssociatedNetFirewallRule) { [pscustomobject]@{ Protocol = $AssociatedNetFirewallRule.Protocol; LocalPort = $AssociatedNetFirewallRule.LocalPort } }
function Get-NetFirewallAddressFilter($AssociatedNetFirewallRule) { [pscustomobject]@{ RemoteAddress = $AssociatedNetFirewallRule.RemoteAddress } }
function Get-NetConnectionProfile($ErrorAction) { [pscustomobject]@{ Name = 'BaconNet'; InterfaceAlias = 'Ethernet'; NetworkCategory = 'Private' } }
function New-NetFirewallRule {
    param($DisplayName, $Direction, $Action, $Protocol, $LocalPort, $Profile, $RemoteAddress, $Group, $Description, $ErrorAction)
    $global:calls += "new:$DisplayName|$Direction|$Action|$Protocol|$LocalPort|$Profile|$RemoteAddress|$Group"
    $global:rules += [pscustomobject]@{ DisplayName = $DisplayName; Enabled = 'True'; Direction = $Direction; Action = $Action;
                                        Protocol = $Protocol; LocalPort = $LocalPort; Profile = $Profile; RemoteAddress = $RemoteAddress }
}
function Remove-NetFirewallRule([string]$DisplayName, $ErrorAction) {
    $global:calls += "remove:$DisplayName"
    $global:rules = @($global:rules | Where-Object { $_.DisplayName -ne $DisplayName })
}
function Rule($over) {
    $r = [ordered]@{ DisplayName = '__NAME__'; Enabled = 'True'; Direction = 'Inbound'; Action = 'Allow'; Protocol = 'TCP';
                     LocalPort = '8080'; Profile = 'Private'; RemoteAddress = 'LocalSubnet' }
    foreach ($k in $over.Keys) { $r[$k] = $over[$k] }
    [pscustomobject]$r
}
$global:steps = @()
function Run([string]$label, [string[]]$a) {
    $out = (Invoke-KiwixFirewall $a 'J:\scripts\torch.ps1' 6>&1 | ForEach-Object { "$_" })
    $rc = $out[-1]; $text = ($out | Select-Object -SkipLast 1) -join "`n"
    $global:steps += [ordered]@{ label = $label; rc = [int]$rc; out = $text; calls = @($global:calls); n = @($global:rules).Count }
    $global:calls = @()
}
"""

SCENARIO = r"""
Run 'status-absent' @('status')
Run 'add-not-elevated' @('add')
$global:elevated = $true
Run 'add' @('add')
Run 'add-again' @('add')
Run 'status-ok' @('status')
$global:rules = @(Rule @{ Profile = 'Any'; RemoteAddress = 'Any'; LocalPort = '8080,8081' })
Run 'status-differs' @('status')
$global:elevated = $false
Run 'add-differs-not-elevated' @('add')
$global:elevated = $true
Run 'add-repairs' @('add')
$global:rules = @((Rule @{}), (Rule @{ Enabled = 'False' }))
Run 'status-duplicate' @('status')
Run 'add-dedups' @('add')
$global:elevated = $false
Run 'remove-not-elevated' @('remove')
$global:elevated = $true
Run 'remove' @('remove')
Run 'remove-again' @('remove')
Run 'bad-verb' @('open')
$global:supported = $false
Run 'unsupported' @('add')
$global:steps | ConvertTo-Json -Depth 5
"""

SPEC_CALL = f"new:{NAME}|Inbound|Allow|TCP|8080|Private|LocalSubnet|Prometheus"


@pytest.fixture(scope="module")
def steps(tmp_path_factory):
    if not PWSH:
        pytest.skip("PowerShell (pwsh) not installed")
    ps1 = tmp_path_factory.mktemp("fw") / "scenario.ps1"
    ps1.write_text(MOCKS.replace("__LIB__", str(LIB)).replace("__NAME__", NAME) + SCENARIO)
    r = subprocess.run([PWSH, "-NoProfile", "-File", str(ps1)], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    return {s["label"]: s for s in json.loads(r.stdout)}


def test_status_reports_absent_ok_differs_duplicate(steps):
    assert steps["status-absent"]["rc"] == 1 and "absent" in steps["status-absent"]["out"]
    assert steps["status-ok"]["rc"] == 0 and "present and correct" in steps["status-ok"]["out"]
    assert "network 'BaconNet' (Ethernet): Private" in steps["status-ok"]["out"]
    d = steps["status-differs"]
    assert d["rc"] == 3 and "Profile is 'Any', want 'Private'" in d["out"]
    assert "RemoteAddress is 'Any', want 'LocalSubnet'" in d["out"] and "LocalPort is '8080,8081', want '8080'" in d["out"]
    dup = steps["status-duplicate"]
    assert dup["rc"] == 3 and "duplicate" in dup["out"] and "rule is disabled" in dup["out"]
    for k in ("status-absent", "status-ok", "status-differs", "status-duplicate"):
        assert steps[k]["calls"] == []                       # status never changes anything


def test_add_is_idempotent_and_creates_exactly_the_fixed_rule(steps):
    assert steps["add"]["rc"] == 0 and steps["add"]["calls"] == [SPEC_CALL] and steps["add"]["n"] == 1
    again = steps["add-again"]
    assert again["rc"] == 0 and again["calls"] == [] and "already present" in again["out"] and again["n"] == 1
    fix = steps["add-repairs"]
    assert fix["rc"] == 0 and fix["calls"] == [f"remove:{NAME}", SPEC_CALL] and fix["n"] == 1
    dd = steps["add-dedups"]
    assert dd["rc"] == 0 and dd["calls"] == [f"remove:{NAME}", SPEC_CALL] and dd["n"] == 1


def test_not_elevated_changes_nothing_and_prints_the_exact_elevated_command(steps):
    for k, verb in (("add-not-elevated", "add"), ("add-differs-not-elevated", "add"), ("remove-not-elevated", "remove")):
        s = steps[k]
        assert s["rc"] == 1 and s["calls"] == [], k
        assert "needs an elevated PowerShell" in s["out"] and "nothing was changed" in s["out"]
        assert ("Start-Process powershell.exe -Verb RunAs -ArgumentList '-NoProfile -ExecutionPolicy Bypass "
                f"-NoExit -File \"J:\\scripts\\torch.ps1\" kiwix firewall {verb}'") in s["out"], s["out"]
    assert ('New-NetFirewallRule -DisplayName "Prometheus Kiwix 8080" -Direction Inbound -Action Allow -Protocol TCP '
            '-LocalPort 8080 -Profile Private -RemoteAddress LocalSubnet -Group "Prometheus"') in steps["add-not-elevated"]["out"]
    assert 'Remove-NetFirewallRule -DisplayName "Prometheus Kiwix 8080"' in steps["remove-not-elevated"]["out"]


def test_remove_is_idempotent(steps):
    assert steps["remove"]["rc"] == 0 and steps["remove"]["calls"] == [f"remove:{NAME}"] and steps["remove"]["n"] == 0
    again = steps["remove-again"]
    assert again["rc"] == 0 and again["calls"] == [] and "not present" in again["out"]


def test_bad_verb_and_non_windows(steps):
    assert steps["bad-verb"]["rc"] == 2 and "usage" in steps["bad-verb"]["out"]
    assert steps["unsupported"]["rc"] == 2 and "Windows only" in steps["unsupported"]["out"]
    assert steps["unsupported"]["calls"] == []


@pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
def test_torch_dispatches_kiwix_firewall(tmp_path):
    # the real front door on Linux: Windows-only refusal, no drive needed
    r = subprocess.run([PWSH, "-NoProfile", "-File", str(REPO / "scripts" / "torch.ps1"), "kiwix", "firewall", "status"],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 2 and "Windows only" in r.stdout, r.stdout + r.stderr
    h = subprocess.run([PWSH, "-NoProfile", "-File", str(REPO / "scripts" / "torch.ps1"), "help"],
                       capture_output=True, text=True, timeout=120)
    assert "kiwix firewall add|remove|status" in h.stdout


def test_the_rule_is_fixed_to_8080_private_localsubnet():
    src = LIB.read_text()
    spec = src[src.index("$script:KfwSpec"):src.index("}", src.index("$script:KfwSpec"))]
    for k, v in (("DisplayName", NAME), ("Direction", "Inbound"), ("Action", "Allow"), ("Protocol", "TCP"),
                 ("LocalPort", "8080"), ("Profile", "Private"), ("RemoteAddress", "LocalSubnet")):
        assert f"{k} = '{v}'" in " ".join(spec.split()), k
    # nothing from the command line reaches the rule: no -Port/-Profile options are read
    assert "Get-Opt" not in src and "8081" not in src.split("$script:KfwSpec")[1]
    assert src.count("New-NetFirewallRule -DisplayName $p.DisplayName") == 1
