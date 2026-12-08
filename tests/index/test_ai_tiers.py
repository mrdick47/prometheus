"""Three AI chat tiers (low, mid, high): hardware-based auto pick and stepwise fallback."""
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PWSH = shutil.which("pwsh")


def sh(script: str, env: dict | None = None) -> str:
    e = dict(os.environ)
    e.update(env or {})
    r = subprocess.run(["bash", "-c", f'source "{REPO}/scripts/lib/prometheus.sh"; {script}'],
                       capture_output=True, text=True, env=e)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout.strip()


def ps(script: str, env: dict | None = None) -> str:
    e = dict(os.environ)
    e.update(env or {})
    r = subprocess.run([PWSH, "-NoProfile", "-Command",
                        f'. "{REPO}/scripts/lib/prometheus.ps1"; {script}'],
                       capture_output=True, text=True, env=e)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout.strip()


@pytest.mark.parametrize("text,expected", [
    ("16376\n", "16.0"),                 # POSEIDON RTX 4070 Ti SUPER (16 GB)
    ("16376 MiB\n", "16.0"),
    ("2048\n4096\n", "4.0"),             # two GPUs: largest wins
    ("", "0.0"),                         # no GPU / no output
    ("[N/A]\n", "0.0"),
    ("No devices were found\n", "0.0"),
])
def test_shell_parses_nvidia_smi_memory(text, expected):
    e = dict(os.environ)
    r = subprocess.run(["bash", "-c", f'source "{REPO}/scripts/lib/prometheus.sh"; '
                                      'prometheus_parse_nvidia_smi_memory'],
                       input=text, capture_output=True, text=True, env=e)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == expected


@pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
@pytest.mark.parametrize("text,expected", [
    ("16376\n", "16"),
    ("16376 MiB\n", "16"),
    ("2048\n4096\n", "4"),
    ("", "0"),
    ("[N/A]\n", "0"),
])
def test_powershell_parses_nvidia_smi_memory(text, expected):
    assert ps("ConvertFrom-NvidiaSmiMemory $env:TEST_SMI_TEXT", {"TEST_SMI_TEXT": text}) == expected


@pytest.mark.parametrize("vram,ram,threads,tier", [
    ("15.9", "31", "16", "high"),  # POSEIDON: 16 GiB NVIDIA GPU
    ("12", "16", "8", "high"),     # exactly at the high VRAM threshold
    ("8", "16", "8", "mid"),       # 6-8 GiB GPU
    ("6", "8", "4", "mid"),        # exactly at the mid VRAM threshold
    ("0", "32", "16", "mid"),      # strong CPU with lots of RAM, no GPU
    ("0", "32", "8", "low"),       # lots of RAM but not a strong CPU
    ("0", "15", "8", "low"),       # ZEUS-class laptop, CPU-only
    ("0", "16", "8", "low"),       # modern laptop, CPU-only, 16 GB
    ("0", "8", "4", "low"),        # 8 GB laptop
    ("2", "15", "8", "low"),       # small NVIDIA GPU (e.g. GTX 860M)
])
def test_shell_auto_tier_rule(vram, ram, threads, tier):
    out = sh("prometheus_select_chat_tier; echo \"$CHAT_TIER|$CHAT_TIER_REASON\"",
             {"PROMETHEUS_VRAM_GB": vram, "PROMETHEUS_RAM_GB": ram,
              "PROMETHEUS_CPU_THREADS": threads})
    got, reason = out.split("|", 1)
    assert got == tier and reason.startswith("auto:")


@pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
@pytest.mark.parametrize("vram,ram,threads,tier", [
    ("15.9", "31", "16", "high"), ("8", "16", "8", "mid"), ("0", "32", "16", "mid"),
    ("0", "15", "8", "low"), ("0", "16", "8", "low"), ("2", "15", "8", "low"),
])
def test_powershell_auto_tier_rule(vram, ram, threads, tier):
    out = ps("$p = Select-PrometheusChatTier; \"$($p.Tier)|$($p.Reason)\"",
             {"PROMETHEUS_VRAM_GB": vram, "PROMETHEUS_RAM_GB": ram,
              "PROMETHEUS_CPU_THREADS": threads})
    got, reason = out.split("|", 1)
    assert got == tier and reason.startswith("auto:")


@pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
def test_powershell_requested_tier_keeps_mid():
    assert ps("Resolve-PrometheusRequestedTier -Tier mid") == "mid"
    assert ps("Resolve-PrometheusRequestedTier -Tier HIGH") == "high"
    assert ps("Resolve-PrometheusRequestedTier -Tier auto") == "auto"
    assert ps("Resolve-PrometheusRequestedTier -Tier ''") == "auto"


def _fake_model(path: Path, healthy: bool) -> None:
    """A stand-in llamafile: healthy ones answer HTTP on --port, others exit at once."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if healthy:
        path.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "port = int(sys.argv[sys.argv.index('--port') + 1])\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def log_message(self, *a): pass\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.end_headers(); self.wfile.write(b'{}')\n"
            "HTTPServer(('127.0.0.1', port), H).serve_forever()\n")
    else:
        path.write_text("#!/usr/bin/env bash\necho 'fake model failed to load' >&2\nexit 1\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _drive(tmp_path: Path, models: dict[str, bool]) -> Path:
    root = tmp_path / "drive"
    for d in ("config", "run/logs", "models/low", "models/mid", "models/high", "library"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "config" / "prometheus.conf").write_text("HEALTH_TIMEOUT_SEC=3\nHEALTH_POLL_SEC=0.2\n")
    for tier, healthy in models.items():
        _fake_model(root / "models" / tier / f"{tier}.llamafile", healthy)
    return root


def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start(root: Path, tier: str, port: int, shell: str) -> str:
    env = dict(os.environ, PROMETHEUS_ROOT=str(root), LLAMAFILE_PORT=str(port),
               PROMETHEUS_VRAM_GB="16", PROMETHEUS_RAM_GB="31", PROMETHEUS_CPU_THREADS="16")
    if shell == "bash":
        cmd = ["bash", "-c", f'source "{REPO}/scripts/lib/prometheus.sh"; prometheus_init; '
                             f'prometheus_start_llamafile {tier} >/dev/null 2>&1; echo "rc=$?"']
    else:
        raise ValueError(shell)
    r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=90)
    return r.stdout + r.stderr


def _stop(root: Path, shell: str):
    env = dict(os.environ, PROMETHEUS_ROOT=str(root))
    if shell == "bash":
        cmd = ["bash", "-c", f'source "{REPO}/scripts/lib/prometheus.sh"; prometheus_init; '
                             'prometheus_stop_pid llamafile "$LLAMAFILE_PID_FILE"']
    else:
        cmd = [PWSH, "-NoProfile", "-Command", f'. "{REPO}/scripts/lib/prometheus.ps1"; '
                                              'Initialize-Prometheus; '
                                              'Stop-PrometheusPid -Name llamafile -PidFile $script:LLAMAFILE_PID_FILE']
    subprocess.run(cmd, capture_output=True, text=True, env=env)


def _state(root: Path) -> dict:
    import json
    return json.loads((root / "run" / "ai-tier.json").read_text(encoding="utf-8-sig"))


# Starting a model goes through Start-Process -WindowStyle Hidden, which PowerShell on Linux
# does not support, so the fallback runs are exercised with bash only. The tier rule itself is
# tested for both shells above.
SHELLS = ["bash"]


@pytest.mark.parametrize("shell", SHELLS)
def test_auto_high_falls_back_one_tier_at_a_time_to_low(tmp_path, shell):
    # hardware says high; the high and mid models fail to load; the low one answers
    root = _drive(tmp_path, {"high": False, "mid": False, "low": True})
    try:
        out = _start(root, "auto", _free_port(), shell)
        assert "rc=0" in out, out
        state = _state(root)
        assert state["tier"] == "low"
        # the message now carries the first line of llamafile's stderr in parentheses
        assert re.search(r"high tier failed to load( \(llamafile: [^)]*\))?, fell back to mid",
                         state["tier_reason"])
        assert re.search(r"mid tier failed to load( \(llamafile: [^)]*\))?, fell back to low",
                         state["tier_reason"])
    finally:
        _stop(root, shell)


@pytest.mark.parametrize("shell", SHELLS)
def test_auto_high_falls_back_to_mid_when_high_missing(tmp_path, shell):
    root = _drive(tmp_path, {"mid": True, "low": True})
    try:
        out = _start(root, "auto", _free_port(), shell)
        assert "rc=0" in out, out
        state = _state(root)
        assert state["tier"] == "mid"
        assert "no model in models" in state["tier_reason"] and "trying mid" in state["tier_reason"]
    finally:
        _stop(root, shell)


@pytest.mark.parametrize("shell", SHELLS)
def test_explicit_low_does_not_use_higher_tiers(tmp_path, shell):
    root = _drive(tmp_path, {"high": True, "mid": True})
    out = _start(root, "low", _free_port(), shell)
    assert "rc=1" in out, out
    state = _state(root)
    assert state["tier"] == "none" and "requested -Tier low" in state["tier_reason"]


@pytest.mark.parametrize("shell", SHELLS)
def test_explicit_high_overrides_low_hardware(tmp_path, shell):
    root = _drive(tmp_path, {"high": True})
    try:
        out = _start(root, "high", _free_port(), shell)
        assert "rc=0" in out, out
        state = _state(root)
        assert state["tier"] == "high" and state["tier_reason"] == "requested -Tier high"
    finally:
        _stop(root, shell)


def test_rag_health_reports_tier_from_state_file(tmp_path):
    from prometheus_index import rag
    f = tmp_path / "ai-tier.json"
    f.write_text('{"tier":"high","tier_reason":"auto: NVIDIA GPU with 16 GiB VRAM"}')
    r = rag.Rag([], None, tier_state_files=[f])
    info = r.info()
    assert info["tier"] == "high" and "NVIDIA" in info["tier_reason"]
    r = rag.Rag([], None, tier_state_files=[tmp_path / "missing.json"])
    assert r.info()["tier"] is None and r.info()["tier_reason"] is None
