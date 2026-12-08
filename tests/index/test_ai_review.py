"""PR #33 review fixes: mmproj never the model, wait bails on exit, tier file removed on stop,
bad -Tier / PROMETHEUS_VRAM_GB, StrictMode-safe property reads, pinned model manifest."""
import hashlib
import http.server
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from prometheus_index import clone, models
from prometheus_index.engine import Log

REPO = Path(__file__).resolve().parents[2]
PWSH = shutil.which("pwsh")
needs_pwsh = pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")


def sh(script, env=None, check=True):
    r = subprocess.run(["bash", "-c", f'source "{REPO}/scripts/lib/prometheus.sh"; {script}'],
                       capture_output=True, text=True, env=dict(os.environ, **(env or {})))
    if check:
        assert r.returncode == 0, r.stdout + r.stderr
    return r


def ps(script, env=None, check=True):
    r = subprocess.run([PWSH, "-NoProfile", "-Command", f'. "{REPO}/scripts/lib/prometheus.ps1"; {script}'],
                       capture_output=True, text=True, env=dict(os.environ, **(env or {})))
    if check:
        assert r.returncode == 0, r.stdout + r.stderr
    return r


def drive(tmp_path):
    root = tmp_path / "drive"
    for d in ("config", "run/logs", "models/low", "library"):
        (root / d).mkdir(parents=True)
    (root / "config" / "prometheus.conf").write_text("HEALTH_TIMEOUT_SEC=30\nHEALTH_POLL_SEC=0.2\n")
    return root


def free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---- mmproj is never the model -------------------------------------------------------------

def put(root, rel, data=b"x"):
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(data)


@pytest.mark.parametrize("files,expected", [
    (["mmproj-Qwen_Qwen3.5-2B-f16.gguf", "Qwen_Qwen3.5-2B-Q4_K_M.gguf"], "Qwen_Qwen3.5-2B-Q4_K_M.gguf"),
    (["Aaa-MMPROJ-f16.GGUF", "zzz-model.gguf"], "zzz-model.gguf"),            # any case, sorts first
    (["mmproj-a.gguf", "mmproj-b.gguf"], "none"),                             # only projectors
    (["mmproj-a.gguf", "b.gguf", "c.llamafile"], "c.llamafile"),              # llamafile still wins
    (["mmproj-x.llamafile"], "none"),
])
def test_shell_find_model_skips_mmproj(tmp_path, files, expected):
    root = drive(tmp_path)
    for f in files:
        put(root, f"models/low/{f}")
    out = sh('prometheus_init >/dev/null 2>&1; prometheus_find_model low && basename "${MODEL_BIN}" || echo none',
             {"PROMETHEUS_ROOT": str(root)}).stdout.strip().splitlines()[-1]
    assert out == expected


@needs_pwsh
@pytest.mark.parametrize("files,expected", [
    (["mmproj-Qwen_Qwen3.5-2B-f16.gguf", "Qwen_Qwen3.5-2B-Q4_K_M.gguf"], "Qwen_Qwen3.5-2B-Q4_K_M.gguf"),
    (["Aaa-MMPROJ-f16.GGUF", "zzz-model.gguf"], "zzz-model.gguf"),
    (["mmproj-a.gguf", "mmproj-b.gguf"], "none"),
    (["mmproj-a.gguf", "b.gguf", "c.llamafile"], "c.llamafile"),
])
def test_powershell_find_model_skips_mmproj(tmp_path, files, expected):
    root = drive(tmp_path)
    for f in files:
        put(root, f"models/low/{f}")
    out = ps("Initialize-Prometheus | Out-Null; "
             "if (Find-PrometheusModel -Tier low) { Split-Path -Leaf $script:MODEL_BIN } else { 'none' }",
             {"PROMETHEUS_ROOT": str(root)}).stdout.strip().splitlines()[-1]
    assert out == expected


# ---- wait bails when the process has exited ------------------------------------------------

def dead_pid_file(path):
    p = subprocess.Popen(["true"])
    p.wait()
    path.write_text(str(p.pid))


def test_shell_wait_healthy_bails_when_process_exited(tmp_path):
    root = drive(tmp_path)
    pidf = root / "run" / "x.pid"
    dead_pid_file(pidf)
    t0 = time.time()
    r = sh(f'prometheus_init >/dev/null 2>&1; prometheus_wait_healthy test {free_port()} / 30 "{pidf}"; echo "rc=$?"',
           {"PROMETHEUS_ROOT": str(root)})
    assert "rc=1" in r.stdout and "exited before it became healthy" in r.stdout + r.stderr
    assert time.time() - t0 < 15          # not the 30 s timeout


def test_shell_wait_healthy_without_pid_file_still_times_out(tmp_path):
    root = drive(tmp_path)
    t0 = time.time()
    r = sh(f'prometheus_init >/dev/null 2>&1; prometheus_wait_healthy test {free_port()} / 2; echo "rc=$?"',
           {"PROMETHEUS_ROOT": str(root)})
    assert "rc=1" in r.stdout and "did not become healthy" in r.stdout + r.stderr
    assert time.time() - t0 >= 1      # whole-second clock in the script


@needs_pwsh
def test_powershell_wait_healthy_bails_when_process_exited(tmp_path):
    root = drive(tmp_path)
    pidf = root / "run" / "x.pid"
    dead_pid_file(pidf)
    t0 = time.time()
    r = ps(f'Initialize-Prometheus | Out-Null; '
           f'$ok = Wait-PrometheusHealthy -Name test -Port {free_port()} -Path / -TimeoutSec 30 -PidFile "{pidf}"; '
           f'"ok=$ok"', {"PROMETHEUS_ROOT": str(root)})
    assert "ok=False" in r.stdout and "exited before it became healthy" in r.stdout
    assert time.time() - t0 < 15


# ---- stop removes the tier file ------------------------------------------------------------

def test_shell_stop_all_removes_tier_file(tmp_path):
    root = drive(tmp_path)
    (root / "run" / "ai-tier.json").write_text('{"tier":"low"}')
    sh('prometheus_init >/dev/null 2>&1; prometheus_stop_all >/dev/null 2>&1 || true',
       {"PROMETHEUS_ROOT": str(root), "KIWIX_PORT": str(free_port())})
    assert not (root / "run" / "ai-tier.json").exists()


@needs_pwsh
def test_powershell_stop_all_removes_tier_file(tmp_path):
    root = drive(tmp_path)
    (root / "run" / "ai-tier.json").write_text('{"tier":"low"}')
    ps('Initialize-Prometheus | Out-Null; [void](Stop-PrometheusAll)',
       {"PROMETHEUS_ROOT": str(root), "KIWIX_PORT": str(free_port())})
    assert not (root / "run" / "ai-tier.json").exists()


# ---- bad -Tier / PROMETHEUS_VRAM_GB ----------------------------------------------------------

def start_ai_sh(tmp_path, *args, env=None):
    root = drive(tmp_path)
    return subprocess.run(["bash", str(REPO / "scripts" / "start-ai.sh"), *args], capture_output=True,
                          text=True, env=dict(os.environ, PROMETHEUS_ROOT=str(root), **(env or {})))


@pytest.mark.parametrize("args,env,message", [
    (["ultra"], {}, "use auto, low, mid or high"),
    (["--tier=ultra"], {}, "use auto, low, mid or high"),
    (["auto"], {"PROMETHEUS_VRAM_GB": "abc"}, "PROMETHEUS_VRAM_GB must be a number"),
    (["auto"], {"PROMETHEUS_VRAM_GB": "-4"}, "PROMETHEUS_VRAM_GB must be a number"),
])
def test_start_ai_sh_rejects_bad_tier_and_vram(tmp_path, args, env, message):
    r = start_ai_sh(tmp_path, *args, env=env)
    assert r.returncode == 2 and message in r.stderr + r.stdout


def test_shell_select_chat_tier_rejects_bad_vram(tmp_path):
    r = sh("prometheus_select_chat_tier; echo rc=$?", {"PROMETHEUS_VRAM_GB": "lots"}, check=False)
    assert "rc=2" in r.stdout and "PROMETHEUS_VRAM_GB must be a number" in r.stderr


@needs_pwsh
@pytest.mark.parametrize("value", ["abc", "-1", "1e"])
def test_powershell_bad_vram_override_is_a_clear_error(value):
    r = ps("try { Get-PrometheusVramOverride } catch { 'ERR: ' + $_.Exception.Message }", {"PROMETHEUS_VRAM_GB": value})
    assert "ERR: PROMETHEUS_VRAM_GB must be a number of GiB" in r.stdout


@needs_pwsh
def test_powershell_good_vram_override_and_unset():
    assert ps("Get-PrometheusVramOverride", {"PROMETHEUS_VRAM_GB": "15.9"}).stdout.strip() == "15.9"
    assert ps("if ($null -eq (Get-PrometheusVramOverride)) { 'null' }", {"PROMETHEUS_VRAM_GB": ""}).stdout.strip() == "null"


@needs_pwsh
def test_powershell_requested_tier_rejects_unknown_value():
    r = ps("try { Resolve-PrometheusRequestedTier -Tier ultra } catch { 'ERR: ' + $_.Exception.Message }")
    assert "ERR: invalid tier 'ultra': use auto, low, mid or high" in r.stdout


@needs_pwsh
def test_start_ai_ps1_bad_vram_exits_2_with_message(tmp_path):
    root = drive(tmp_path)
    shutil.copytree(REPO / "scripts", root / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    r = subprocess.run([PWSH, "-NoProfile", "-File", str(root / "scripts" / "start-ai.ps1"), "-Tier", "auto"],
                       capture_output=True, text=True,
                       env=dict(os.environ, PROMETHEUS_ROOT=str(root), PROMETHEUS_VRAM_GB="abc"))
    assert r.returncode == 2 and "PROMETHEUS_VRAM_GB must be a number" in r.stdout


# ---- StrictMode-safe property reads ----------------------------------------------------------

@needs_pwsh
def test_powershell_property_read_is_strictmode_safe():
    out = ps("$o = [pscustomobject]@{ DriverDesc = 'NVIDIA X' }; "
             "(Get-PrometheusProperty -Object $o -Name DriverDesc) + '|' + "
             "[string]($null -eq (Get-PrometheusProperty -Object $o -Name 'HardwareInformation.qwMemorySize'))").stdout.strip()
    assert out == "NVIDIA X|True"      # a missing property is $null, not a StrictMode error


# ---- tier keys in prometheus.conf ------------------------------------------------------------

def test_tier_threshold_keys_are_in_prometheus_conf_with_the_script_defaults():
    conf = dict(re.findall(r"^([A-Z_]+)=(.*)$", (REPO / "config" / "prometheus.conf").read_text(), re.M))
    assert {k: conf[k] for k in ("HIGH_MIN_VRAM_GB", "MID_MIN_VRAM_GB", "MID_CPU_MIN_RAM_GB", "MID_CPU_MIN_THREADS")} == \
        {"HIGH_MIN_VRAM_GB": "12", "MID_MIN_VRAM_GB": "6", "MID_CPU_MIN_RAM_GB": "32", "MID_CPU_MIN_THREADS": "12"}


def test_shell_tier_thresholds_come_from_prometheus_conf(tmp_path):
    root = drive(tmp_path)
    with open(root / "config" / "prometheus.conf", "a") as f:
        f.write("HIGH_MIN_VRAM_GB=20\n")
    out = sh('prometheus_init >/dev/null 2>&1; prometheus_select_chat_tier; echo "$CHAT_TIER"',
             {"PROMETHEUS_ROOT": str(root), "PROMETHEUS_VRAM_GB": "16", "PROMETHEUS_RAM_GB": "31",
              "PROMETHEUS_CPU_THREADS": "16"}).stdout.strip().splitlines()[-1]
    assert out == "mid"     # 16 GiB is below the configured 20


# ---- pinned model manifest -------------------------------------------------------------------

def test_manifest_pins_three_qwen_ggufs_from_one_source_and_the_llamafile_runtime():
    entries = models.load_manifest()
    by_rel = {e.rel: e for e in entries}
    want = {
        "models/low/Qwen_Qwen3.5-2B-Q4_K_M.gguf": ("bartowski/Qwen_Qwen3.5-2B-GGUF", 1396198496),
        "models/mid/Qwen_Qwen3.5-4B-Q4_K_M.gguf": ("bartowski/Qwen_Qwen3.5-4B-GGUF", 3013027808),
        "models/high/Qwen_Qwen3.5-9B-Q5_K_M.gguf": ("bartowski/Qwen_Qwen3.5-9B-GGUF", 7111487520),
    }
    for rel, (repo, size) in want.items():
        e = by_rel[rel]
        assert e.size == size and e.url == f"https://huggingface.co/{repo}/resolve/main/{e.file}"
        assert re.fullmatch(r"[0-9a-f]{64}", e.sha256)
    rt = by_rel["apps/llamafile.exe"]
    assert rt.url == "https://github.com/mozilla-ai/llamafile/releases/download/0.10.7/llamafile-0.10.7"
    assert rt.size == 367091253 and by_rel["apps/llamafile"].sha256 == rt.sha256
    assert "mmproj" not in " ".join(by_rel)
    # models/README.md quotes exactly the manifest's hashes and sizes
    readme = (REPO / "models" / "README.md").read_text()
    for e in entries:
        assert e.sha256 in readme and f"{e.size:,}" in readme, e.rel


def test_manifest_loader_rejects_bad_lines(tmp_path):
    bad = tmp_path / "m"
    bad.write_text("model\tmodels/low\tx.gguf\tnothex\t12\thttps://x\n")
    with pytest.raises(ValueError):
        models.load_manifest(bad)


def make_manifest(tmp_path, name, data, url="-"):
    m = tmp_path / "m"
    m.write_text(f"# c\nmodel\tmodels/low\t{name}\t{hashlib.sha256(data).hexdigest()}\t{len(data)}\t{url}\n")
    return m


def test_verify_reports_ok_absent_and_mismatch(tmp_path):
    root = tmp_path / "d"
    data = b"weights" * 100
    m = make_manifest(tmp_path, "a.gguf", data)
    entries = models.load_manifest(m)
    assert models.verify(root, entries) == ([], ["models/low/a.gguf"], [])
    put(root, "models/low/a.gguf", data)
    assert models.verify(root, entries)[0] == ["models/low/a.gguf"]
    put(root, "models/low/a.gguf", b"weights" * 99 + b"WEIGHTS")          # same size, other bytes
    ok, absent, bad = models.verify(root, entries)
    assert not ok and "sha256" in bad[0]
    put(root, "models/low/a.gguf", b"short")
    assert "size 5" in models.verify(root, entries)[2][0]
    assert models.main(["verify", "--root", str(root), "--manifest", str(m)]) == 1


class Serve(http.server.BaseHTTPRequestHandler):
    body = b""

    def log_message(self, *a): pass

    def do_GET(self):
        self.send_response(200); self.send_header("Content-Length", str(len(Serve.body))); self.end_headers()
        self.wfile.write(Serve.body)


def test_fetch_downloads_checks_hash_and_never_keeps_a_bad_file(tmp_path):
    data = b"good weights" * 1000
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Serve)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/a.gguf"
    root = tmp_path / "d"
    try:
        m = make_manifest(tmp_path, "a.gguf", data, url)
        Serve.body = b"tampered" * 1000
        assert models.main(["fetch", "--root", str(root), "--manifest", str(m), "--tier", "low"]) == 1
        assert not (root / "models/low/a.gguf").exists() and not list(root.rglob("*.part"))
        Serve.body = data
        assert models.main(["fetch", "--root", str(root), "--manifest", str(m), "--tier", "low"]) == 0
        assert (root / "models/low/a.gguf").read_bytes() == data
        # a second run finds the file present and valid and downloads nothing
        Serve.body = b"must not be fetched"
        assert models.main(["fetch", "--root", str(root), "--manifest", str(m)]) == 0
        assert (root / "models/low/a.gguf").read_bytes() == data
        # other tiers are not fetched
        assert models.wanted(models.load_manifest(m), ["high"]) == []
        assert models.main(["fetch", "--tier", "huge", "--manifest", str(m)]) == 2
    finally:
        srv.shutdown()


def test_verify_models_sh_uses_sha256sum_and_exit_codes(tmp_path):
    root = tmp_path / "d"
    data = b"weights" * 100
    m = make_manifest(tmp_path, "a.gguf", data)
    script = str(REPO / "scripts" / "verify-models.sh")
    run = lambda: subprocess.run(["bash", script, str(root), str(m)], capture_output=True, text=True)  # noqa: E731
    r = run()
    assert r.returncode == 0 and "absent   models/low/a.gguf" in r.stdout
    put(root, "models/low/a.gguf", data)
    r = run()
    assert r.returncode == 0 and "ok       models/low/a.gguf" in r.stdout
    put(root, "models/low/a.gguf", b"weights" * 99 + b"WEIGHTS")
    r = run()
    assert r.returncode == 1 and "MISMATCH models/low/a.gguf : sha256" in r.stdout
    put(root, "models/low/a.gguf", b"x")
    assert "size 1" in run().stdout
    m.write_text("model\tmodels/low\tx\tbad\t1\t-\n")
    assert run().returncode == 2


@needs_pwsh
def test_verify_models_ps1_uses_get_filehash_and_exit_codes(tmp_path):
    root = tmp_path / "d"
    data = b"weights" * 100
    m = make_manifest(tmp_path, "a.gguf", data)
    script = str(REPO / "scripts" / "verify-models.ps1")
    run = lambda: subprocess.run([PWSH, "-NoProfile", "-File", script, "-Root", str(root), "-Manifest", str(m)],  # noqa: E731
                                 capture_output=True, text=True)
    assert "Get-FileHash" in (REPO / "scripts" / "verify-models.ps1").read_text()
    r = run()
    assert r.returncode == 0 and "absent   models/low/a.gguf" in r.stdout
    put(root, "models/low/a.gguf", data)
    r = run()
    assert r.returncode == 0 and "ok       models/low/a.gguf" in r.stdout
    put(root, "models/low/a.gguf", b"weights" * 99 + b"WEIGHTS")
    r = run()
    assert r.returncode == 1 and "MISMATCH models/low/a.gguf : sha256" in r.stdout
    m.write_text("model\tmodels/low\tx\tbad\t1\t-\n")
    assert run().returncode == 2


def test_clone_checks_copied_models_against_the_manifest(tmp_path, monkeypatch):
    data = b"pinned" * 50
    m = make_manifest(tmp_path, "a.gguf", data)
    monkeypatch.setattr(models, "MANIFEST", m)
    msgs = []

    class L(Log):
        def warn(self, msg): msgs.append(("warn", msg))
        def info(self, msg): msgs.append(("info", msg))
    log = L(None, echo=False)
    f = tmp_path / "copy.gguf"
    f.write_bytes(data)
    clone._check_pinned(f, "models/low/a.gguf", log)
    assert msgs[-1][0] == "info" and "matches" in msgs[-1][1]
    f.write_bytes(b"other bytes entirely")
    clone._check_pinned(f, "models/low/a.gguf", log)
    assert msgs[-1][0] == "warn" and "models.manifest" in msgs[-1][1]
    n = len(msgs)
    clone._check_pinned(f, "models/low/unpinned.gguf", log)      # not in the manifest: silent
    assert len(msgs) == n


def test_new_scripts_are_in_the_deploy_set_and_manifest_is_text():
    from prometheus_index import deployguard
    paths = ["scripts/models.manifest", "scripts/verify-models.ps1", "scripts/verify-models.sh",
             "scripts/prometheus_index/models.py"]
    assert deployguard.outside_deploy_set(paths) == []
    assert b"\r" not in (REPO / "scripts" / "models.manifest").read_bytes()
