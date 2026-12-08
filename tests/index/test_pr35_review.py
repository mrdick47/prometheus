"""Tests for the CoS review of PR #35 (2026-12-08): no-overwrite placement of missing configs,
source-first clone seeding, the pure GPU offload decision, the "not saved" badge, and the
hostconf functions in start-auto, start-library and stop."""
import errno
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from prometheus_index import cli, deployguard

REPO = Path(__file__).resolve().parents[2]
PWSH = shutil.which("pwsh") or (str(Path("/workspace/tools/pwsh/pwsh"))
                                if Path("/workspace/tools/pwsh/pwsh").is_file() else None)
needs_pwsh = pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
CONFIGS = deployguard.CONFIG_FILES


def drive(tmp_path: Path, name: str = "drive", with_config: bool = False) -> Path:
    root = tmp_path / name
    shutil.copytree(REPO / "scripts", root / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for d in ("models/low", "library", "run"):
        (root / d).mkdir(parents=True, exist_ok=True)
    if with_config:
        shutil.copytree(REPO / "config", root / "config")
    return root


def leftovers(config_dir: Path) -> list[str]:
    if not config_dir.is_dir():
        return []
    return sorted(p.name for p in config_dir.iterdir() if p.name not in CONFIGS)


def no_hardlinks(monkeypatch, err=errno.EPERM):
    def link(*a, **k):
        raise OSError(err, os.strerror(err))
    monkeypatch.setattr(deployguard.os, "link", link)


# ---- blocker 1: deployguard placement never overwrites -----------------------------------
@pytest.mark.parametrize("err", [errno.EPERM, errno.EINVAL, errno.EXDEV])
def test_no_hardlink_existing_target_is_kept(tmp_path, monkeypatch, err):
    tmp = tmp_path / ".x.new"
    tmp.write_text("default")
    target = tmp_path / "x.conf"
    target.write_text("mine")
    no_hardlinks(monkeypatch, err)
    assert deployguard.place_new_file(tmp, target) == "kept"
    assert target.read_text() == "mine"
    assert not tmp.exists()


def test_no_hardlink_missing_target_is_created_with_renameat2(tmp_path, monkeypatch):
    tmp = tmp_path / ".x.new"
    tmp.write_text("default")
    target = tmp_path / "x.conf"
    no_hardlinks(monkeypatch)
    assert deployguard.place_new_file(tmp, target) == "created"
    assert target.read_text() == "default"
    assert not tmp.exists()


def test_no_hardlink_and_no_noreplace_rename_skips(tmp_path, monkeypatch):
    root = drive(tmp_path)
    no_hardlinks(monkeypatch)
    monkeypatch.setattr(deployguard, "_renameat2_noreplace", lambda s, d: False)
    results = {r.name: r.status for r in deployguard.ensure_configs(root)}
    assert set(results.values()) == {"skipped"}
    assert not (root / "config").exists() or not any((root / "config").iterdir())


def test_other_link_errors_do_not_fall_back(tmp_path, monkeypatch):
    root = drive(tmp_path)
    no_hardlinks(monkeypatch, errno.EACCES)
    called = []
    monkeypatch.setattr(deployguard, "_renameat2_noreplace",
                        lambda s, d: called.append(1) or False)
    results = {r.name: r.status for r in deployguard.ensure_configs(root)}
    assert set(results.values()) == {"skipped"} and not called
    assert leftovers(root / "config") == []


def test_race_target_appears_before_link(tmp_path, monkeypatch):
    root = drive(tmp_path)
    real_link = os.link

    def racing_link(src, dst, *a, **k):
        Path(dst).write_text("written by the user meanwhile")
        return real_link(src, dst, *a, **k)
    monkeypatch.setattr(deployguard.os, "link", racing_link)
    results = {r.name: r.status for r in deployguard.ensure_configs(root)}
    assert set(results.values()) == {"kept"}
    for name in CONFIGS:
        assert (root / "config" / name).read_text() == "written by the user meanwhile"
    assert leftovers(root / "config") == []


def test_race_target_appears_on_no_hardlink_path(tmp_path, monkeypatch):
    root = drive(tmp_path)
    no_hardlinks(monkeypatch)
    real = deployguard._renameat2_noreplace

    def racing(src, dst):
        Path(dst).write_text("user")
        return real(src, dst)
    monkeypatch.setattr(deployguard, "_renameat2_noreplace", racing)
    results = {r.name: r.status for r in deployguard.ensure_configs(root)}
    assert set(results.values()) == {"kept"}
    for name in CONFIGS:
        assert (root / "config" / name).read_text() == "user"
    assert leftovers(root / "config") == []


def test_created_config_keeps_default_mode_and_unique_temp_names(tmp_path):
    root = drive(tmp_path)
    deployguard.ensure_configs(root)
    for name in CONFIGS:
        mode = stat.S_IMODE((root / "config" / name).stat().st_mode)
        assert mode == stat.S_IMODE((root / "scripts/defaults" / name).stat().st_mode)
    assert leftovers(root / "config") == []


def test_ensure_config_output_is_accurate(tmp_path, capsys):
    root = drive(tmp_path)
    assert deployguard.main(["ensure-config", str(root), "--plan"]) == 0
    out = capsys.readouterr().out
    assert "would create 5" in out and "created 5" not in out.replace("would create 5", "")
    assert deployguard.main(["ensure-config", str(root)]) == 0
    assert "created 5" in capsys.readouterr().out
    assert deployguard.main(["ensure-config", str(root)]) == 0
    out = capsys.readouterr().out
    assert "already present 5" in out and "created" not in out


# ---- clone: source-first seeding and --plan listing --------------------------------------
def test_clone_seeds_missing_target_config_from_source_drive_first(tmp_path):
    src = drive(tmp_path, "J", with_config=True)
    dst = drive(tmp_path, "I")
    (src / "config/clone.conf").write_text("[clone]\nmodels=all\n", encoding="utf-8")
    results = {r.name: r for r in deployguard.ensure_configs(dst, source_root=src)}
    assert (dst / "config/clone.conf").read_text() == "[clone]\nmodels=all\n"
    assert results["clone.conf"].origin == "the source drive's config/clone.conf"


def test_clone_uses_repo_default_when_source_has_no_config(tmp_path):
    src = drive(tmp_path, "J")
    dst = drive(tmp_path, "I")
    results = {r.name: r for r in deployguard.ensure_configs(dst, source_root=src)}
    assert "repo default" in results["clone.conf"].origin
    assert (dst / "config/clone.conf").read_bytes() == (REPO / "config/clone.conf").read_bytes()


def test_clone_never_overwrites_target_config(tmp_path):
    src = drive(tmp_path, "J", with_config=True)
    dst = drive(tmp_path, "I", with_config=True)
    (dst / "config/clone.conf").write_text("[clone]\nmodels=none\n", encoding="utf-8")
    deployguard.ensure_configs(dst, source_root=src)
    assert (dst / "config/clone.conf").read_text() == "[clone]\nmodels=none\n"


def test_clone_plan_lists_configs_it_would_create(tmp_path, monkeypatch, capsys):
    pytest.importorskip("libzim")
    from test_clone import Pair
    pair = Pair(tmp_path)
    j, i = pair.j.root, pair.i.root
    (j / "config").mkdir(exist_ok=True)
    (j / "config/clone.conf").write_text("[clone]\nmodels=all\n", encoding="utf-8")
    monkeypatch.setattr(cli, "find_root", lambda *a, **k: j)
    monkeypatch.setattr(cli, "load_settings", lambda root: pair.j.settings)
    assert cli.main(["clone", "--to", str(i), "--plan", "--headroom-gb", "0"]) == 0
    out = capsys.readouterr().out
    assert "config/clone.conf was missing on the target: would create it from the source drive's config/clone.conf" in out
    assert not (i / "config/clone.conf").exists()
    assert cli.main(["clone", "--to", str(i), "--plan", "--json", "--headroom-gb", "0"]) == 0
    data = json.loads(capsys.readouterr().out)
    names = {c["name"]: c["from"] for c in data["configs"]}
    assert names["clone.conf"] == "the source drive's config/clone.conf"


# ---- blocker 2: shell ln fallback ---------------------------------------------------------
def shell_init(root: Path, extra_env=None):
    e = dict(os.environ)
    e.pop("PROMETHEUS_ROOT", None)
    e.update({"PROMETHEUS_ROOT": str(root), "PROMETHEUS_PYTHON": "/nonexistent/python"})
    e.update(extra_env or {})
    return subprocess.run(["bash", "-c", f"set -euo pipefail; . '{root}/scripts/lib/prometheus.sh'; "
                                         "prometheus_init"],
                          capture_output=True, text=True, timeout=60, env=e)


def test_shell_ln_fallback_creates_missing_configs_and_logs_after_log_file(tmp_path):
    root = drive(tmp_path)
    r = shell_init(root)
    assert r.returncode == 0, r.stdout + r.stderr
    for name in CONFIGS:
        assert (root / "config" / name).read_bytes() == (REPO / "config" / name).read_bytes()
    log = (root / "run/logs/prometheus.log").read_text()
    assert "config/prometheus.conf was missing: created it from the repo default" in log
    assert leftovers(root / "config") == []


def test_shell_ln_fallback_never_overwrites(tmp_path):
    root = drive(tmp_path, with_config=True)
    (root / "config/prometheus.conf").write_text("# mine\n")
    shell_init(root)
    assert (root / "config/prometheus.conf").read_text() == "# mine\n"


def fake_bin(tmp_path: Path, name: str, body: str) -> Path:
    d = tmp_path / "fakebin"
    d.mkdir(exist_ok=True)
    f = d / name
    f.write_text("#!/bin/sh\n" + body)
    f.chmod(0o755)
    return d


def test_shell_ln_fallback_race_keeps_existing(tmp_path):
    root = drive(tmp_path)
    # ln fails because another process created the target just before
    d = fake_bin(tmp_path, "ln", 'for a; do last=$a; done\necho user > "$last"\nexit 1\n')
    r = shell_init(root, {"PATH": f"{d}:{os.environ['PATH']}"})
    assert r.returncode == 0, r.stdout + r.stderr
    for name in CONFIGS:
        assert (root / "config" / name).read_text() == "user\n"
    assert "appeared meanwhile: kept the existing file" in (r.stdout + r.stderr)
    assert leftovers(root / "config") == []


def test_shell_ln_fallback_without_hardlinks_skips(tmp_path):
    root = drive(tmp_path)
    d = fake_bin(tmp_path, "ln", "exit 1\n")
    r = shell_init(root, {"PATH": f"{d}:{os.environ['PATH']}"})
    out = r.stdout + r.stderr
    assert "hard links are not supported here; nothing was overwritten" in out
    assert not (root / "config/prometheus.conf").exists()
    assert leftovers(root / "config") == []


# ---- blocker 3: PowerShell GUID temp and try/catch ----------------------------------------
def pwsh(cmd, env=None):
    e = dict(os.environ)
    e.pop("PROMETHEUS_ROOT", None)
    e.update(env or {})
    return subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-Command", cmd],
                          capture_output=True, text=True, timeout=180, env=e)


@needs_pwsh
def test_powershell_restore_uses_guid_temp_and_non_overwriting_move():
    src = (REPO / "scripts/lib/prometheus.ps1").read_text(encoding="utf-8")
    body = src[src.index("function Restore-PrometheusMissingConfigs"):
               src.index("function Write-PrometheusPendingLog")]
    assert "[guid]::NewGuid()" in body
    assert "[System.IO.File]::Move($tmp, $target)" in body
    assert "Move-Item" not in body
    assert "catch" in body and "finally" in body


@needs_pwsh
def test_powershell_restore_race_keeps_existing_and_does_not_fail(tmp_path):
    root = drive(tmp_path)
    # Simulate the race: the copy step creates the target, as if another process did.
    cmd = (f". '{root}/scripts/lib/prometheus.ps1'; "
           f"$script:PROMETHEUS_ROOT = '{root}'; "
           "function Copy-Item { param([string]$LiteralPath, [string]$Destination, $ErrorAction) "
           "  Microsoft.PowerShell.Management\\Copy-Item -LiteralPath $LiteralPath -Destination $Destination; "
           "  $t = $Destination -replace '\\.new-[0-9a-f]{32}$', ''; "
           "  [IO.File]::WriteAllText($t, 'user') }; "
           "Restore-PrometheusMissingConfigs; 'RESTORE_DONE'; "
           "$script:PROMETHEUS_PENDING_LOG | ForEach-Object { \"$($_.Level): $($_.Message)\" }")
    r = pwsh(cmd)
    out = r.stdout + r.stderr
    assert "RESTORE_DONE" in out, out
    assert "appeared meanwhile: kept the existing file" in out, out
    for name in CONFIGS:
        assert (root / "config" / name).read_text() == "user"
    assert leftovers(root / "config") == []


@needs_pwsh
def test_powershell_created_config_logged_in_log_file(tmp_path):
    root = drive(tmp_path)
    r = pwsh(f"& '{root}/scripts/start-ai.ps1' -Tier low", env={"PROMETHEUS_ROOT": str(root)})
    log = root / "run/logs/prometheus.log"
    assert log.is_file(), r.stdout + r.stderr
    assert "config\\prometheus.conf was missing: created it from the repo default" in log.read_text()


# ---- GPU offload: pure decision -----------------------------------------------------------
GPU_CASES = [
    # mode, gpu_tier, args, expect -ngl 999
    ("auto", False, ["--server", "--nobrowser"], False),
    ("auto", True, ["--server", "--nobrowser"], True),
    ("always", False, ["--server"], True),
    ("never", True, ["--server"], False),
    ("auto", True, ["--server", "-ngl", "0"], False),
    ("always", True, ["--server", "-ngl", "0"], False),
    ("auto", True, ["-ngl=999"], False),
    ("auto", True, ["--gpu-layers", "0"], False),
    ("auto", True, ["--n-gpu-layers=10"], False),
    ("auto", True, ["--gpu", "disabled"], False),
    ("always", True, ["--gpu=auto"], False),
    ("auto", True, ["-NGL", "0"], False),
    ("auto", True, ["--cpu"], False),
    ("auto", True, ["-c"], True),    # -c is llama.cpp's context size, not CPU
    ("bogus", True, ["--server"], False),
]


def sh_decision(mode, gpu, args):
    quoted = " ".join(f"'{a}'" for a in [mode, "1" if gpu else "0", *args])
    r = subprocess.run(["bash", "-c", f". '{REPO}/scripts/lib/prometheus.sh'; "
                                      f"prometheus_gpu_offload_decision {quoted}"],
                       capture_output=True, text=True, timeout=30)
    return r.stdout.split()


@pytest.mark.parametrize("mode,gpu,args,expect", GPU_CASES)
def test_shell_gpu_offload_decision(mode, gpu, args, expect):
    assert sh_decision(mode, gpu, args) == (["-ngl", "999"] if expect else [])


@needs_pwsh
@pytest.mark.parametrize("mode,gpu,args,expect", GPU_CASES)
def test_powershell_gpu_offload_decision(mode, gpu, args, expect):
    toks = ",".join(f"'{a}'" for a in args) or ""
    arr = f"@({toks})" if toks else "@()"
    r = pwsh(f". '{REPO}/scripts/lib/prometheus.ps1'; "
             f"@(Get-PrometheusGpuOffloadDecision -Mode '{mode}' -GpuTier ${str(gpu).lower()} "
             f"-ArgTokens {arr}) -join ' '")
    got = r.stdout.split()
    assert got == (["-ngl", "999"] if expect else []), r.stdout + r.stderr


def test_shell_gpu_detection_zero_is_cpu(tmp_path):
    e = {"PROMETHEUS_VRAM_GB": "0", "PROMETHEUS_FORCE_GPU": "0"}
    r = subprocess.run(["bash", "-c", f". '{REPO}/scripts/lib/prometheus.sh'; "
                                      "prometheus_gpu_tier_detected; echo; "
                                      "prometheus_gpu_offload_args --server"],
                       capture_output=True, text=True, timeout=30, env={**os.environ, **e})
    assert r.stdout.split() == ["0"], r.stdout + r.stderr
    r = subprocess.run(["bash", "-c", f". '{REPO}/scripts/lib/prometheus.sh'; "
                                      "prometheus_gpu_tier_detected; echo; "
                                      "prometheus_gpu_offload_args --server"],
                       capture_output=True, text=True, timeout=30,
                       env={**os.environ, "PROMETHEUS_VRAM_GB": "16"})
    assert r.stdout.split() == ["1", "-ngl", "999"], r.stdout + r.stderr


@needs_pwsh
def test_powershell_gpu_detection_zero_is_cpu():
    base = f". '{REPO}/scripts/lib/prometheus.ps1'; "
    r = pwsh(base + "$env:PROMETHEUS_VRAM_GB='0'; $env:PROMETHEUS_FORCE_GPU='0'; "
             "[int](Test-PrometheusGpuTierDetected); "
             "@(Get-PrometheusGpuOffloadArgs -ArgTokens @('--server')) -join ' '",
             env={"PROMETHEUS_VRAM_GB": "0", "PROMETHEUS_FORCE_GPU": "0"})
    assert r.stdout.split() == ["0"], r.stdout + r.stderr
    r = pwsh(base + "$env:PROMETHEUS_VRAM_GB='16'; [int](Test-PrometheusGpuTierDetected); "
             "@(Get-PrometheusGpuOffloadArgs -ArgTokens @('--server')) -join ' '",
             env={"PROMETHEUS_VRAM_GB": "16"})
    assert r.stdout.split() == ["1", "-ngl", "999"], r.stdout + r.stderr


# ---- chat page: not-saved badge ------------------------------------------------------------
def test_chat_page_shows_not_saved_badge():
    html = (REPO / "scripts/prometheus_index/chat_page.html").read_text(encoding="utf-8")
    assert "if (r.data.saved === false) { addNotSavedBadge(card, r.data.save_error); }" in html
    assert "function addNotSavedBadge(card, reason)" in html
    css = html[html.index(".not-saved {"):]
    css = css[:css.index("}")]
    assert "var(--surface-highest)" in css and "blue" not in css


def test_chat_page_javascript_parses():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    html = (REPO / "scripts/prometheus_index/chat_page.html").read_text(encoding="utf-8")
    js = html[html.index("<script>") + len("<script>"):html.rindex("</script>")]
    r = subprocess.run([node, "--check", "-"], input=js, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


# ---- hostconf launcher test: run start-auto, start-library and stop with stubs ------------
STUBS = """
function Start-PrometheusLibrary { Write-Host 'STUB library'; return $true }
function Start-PrometheusAi { param([string]$Tier) Write-Host "STUB ai tier=$Tier"; return 0 }
function Stop-PrometheusAll { Write-Host 'STUB stop'; return $true }
function Select-PrometheusTier { return 'low' }
"""


def stubbed_launcher(root: Path, name: str) -> Path:
    src = (root / "scripts" / name).read_text(encoding="utf-8")
    marker = '. (Join-Path $PSScriptRoot "lib\\prometheus.ps1")'
    assert marker in src, name
    out = root / "scripts" / f"stub-{name}"
    out.write_text(src.replace(marker, marker + "\n" + STUBS, 1), encoding="utf-8")
    return out


@needs_pwsh
@pytest.mark.parametrize("name,stub", [("start-auto.ps1", "STUB ai"),
                                       ("start-library.ps1", "STUB library"),
                                       ("stop.ps1", "STUB stop")])
def test_launchers_run_past_hostconf_calls_with_stubs(tmp_path, name, stub):
    root = drive(tmp_path, with_config=True)
    script = stubbed_launcher(root, name)
    r = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", str(script)],
                       capture_output=True, text=True, timeout=180,
                       env={**{k: v for k, v in os.environ.items() if k != "PROMETHEUS_ROOT"},
                            "PROMETHEUS_ROOT": str(root), "PROMETHEUS_RAM_GB": "16"})
    out = r.stdout + r.stderr
    assert "is not recognized" not in out, out
    assert "host.conf section" in out, out          # Initialize-Prometheus -> Read-PrometheusHostConf
    assert stub in out, out                          # ran past the hostconf calls
    assert r.returncode == 0, out


@needs_pwsh
def test_start_auto_reaches_permitted_check_with_stubs(tmp_path):
    root = drive(tmp_path, with_config=True)
    (root / "config/host.conf").write_text("[default]\nlibrary_only=1\n", encoding="utf-8")
    script = stubbed_launcher(root, "start-auto.ps1")
    r = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", str(script)],
                       capture_output=True, text=True, timeout=180,
                       env={**{k: v for k, v in os.environ.items() if k != "PROMETHEUS_ROOT"},
                            "PROMETHEUS_ROOT": str(root)})
    out = r.stdout + r.stderr
    assert "is not recognized" not in out, out
    assert "library_only=1" in out, out              # Test-PrometheusAiPermitted ran
    assert "STUB ai" not in out
