"""Smoke-test fixes (2026-12-08): hostconf functions in script scope, logging before the log
file is set, missing config files created from the repo defaults, and a failed history save
that still returns the answer."""
import json
import os
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from prometheus_index import deployguard, rag
from prometheus_index.chatstore import ChatStore

REPO = Path(__file__).resolve().parents[2]
PWSH = shutil.which("pwsh") or (str(Path("/workspace/tools/pwsh/pwsh"))
                                if Path("/workspace/tools/pwsh/pwsh").is_file() else None)
needs_pwsh = pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
CONFIGS = ("prometheus.conf", "clone.conf", "host.conf", "index.conf", "sources.conf")


def fake_drive(tmp_path: Path, with_config: bool = True, host_conf: str | None = None) -> Path:
    """A drive root with scripts/ (incl. scripts/defaults) and, optionally, config/."""
    root = tmp_path / "drive"
    shutil.copytree(REPO / "scripts", root / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for d in ("models/low", "models/mid", "models/high", "library", "run"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "models/low/fake-low.gguf").write_bytes(b"not a real model")
    if with_config:
        shutil.copytree(REPO / "config", root / "config")
    if host_conf is not None:
        (root / "config").mkdir(exist_ok=True)
        (root / "config/host.conf").write_text(host_conf, encoding="utf-8")
    return root


def pwsh(args, env=None, cwd=None):
    e = dict(os.environ)
    e.pop("PROMETHEUS_ROOT", None)
    e.update(env or {})
    return subprocess.run([PWSH, "-NoProfile", "-NonInteractive", *args], capture_output=True,
                          text=True, timeout=180, env=e, cwd=cwd)


# ---- 1. hostconf functions are available in the script scope ----------------------------
@needs_pwsh
def test_start_ai_passes_the_permitted_check_in_a_child_scope(tmp_path):
    root = fake_drive(tmp_path)
    # child scope: run start-ai.ps1 from inside a function, as torch.ps1 does with &
    cmd = f"function Invoke-Child {{ & '{root}/scripts/start-ai.ps1' -Tier low }}; Invoke-Child"
    r = pwsh(["-Command", cmd], env={"PROMETHEUS_ROOT": str(root)})
    out = r.stdout + r.stderr
    assert "is not recognized" not in out, out
    assert "library is not healthy" in out, out      # got past Test-PrometheusAiPermitted


@needs_pwsh
def test_start_ai_still_honours_host_conf_library_only(tmp_path):
    root = fake_drive(tmp_path, host_conf="[default]\nlibrary_only=1\n")
    r = pwsh(["-File", str(root / "scripts/start-ai.ps1"), "-Tier", "low"],
             env={"PROMETHEUS_ROOT": str(root)})
    out = r.stdout + r.stderr
    assert "is not recognized" not in out, out
    assert "library_only=1" in out, out
    assert r.returncode == 0


@needs_pwsh
def test_torch_ai_start_path_reaches_start_ai_without_missing_function(tmp_path):
    root = fake_drive(tmp_path)
    # torch ai start starts the RAG server first; make it think it is already running so only
    # the model step (Start-AiTierModel -> & start-ai.ps1) runs.
    (root / "run").mkdir(exist_ok=True)
    (root / "run/rag.pid").write_text(str(os.getpid()))
    r = pwsh(["-File", str(root / "scripts/torch.ps1"), "ai", "start", "-Tier", "low"],
             env={"PROMETHEUS_ROOT": str(root)})
    out = r.stdout + r.stderr
    assert "is not recognized" not in out, out
    assert "library is not healthy" in out, out


@needs_pwsh
def test_start_auto_and_other_launchers_see_hostconf_functions(tmp_path):
    root = fake_drive(tmp_path)
    for name in ("start-auto.ps1", "start-library.ps1", "stop.ps1"):
        script = root / "scripts" / name
        if not script.exists():
            continue
        r = pwsh(["-Command", f". '{root}/scripts/lib/prometheus.ps1'; "
                              "if (Get-Command Test-PrometheusAiPermitted -ErrorAction SilentlyContinue) "
                              "{ 'HOSTCONF_OK' } else { 'HOSTCONF_MISSING' }"])
        assert "HOSTCONF_OK" in r.stdout, (name, r.stdout, r.stderr)


# ---- 2. logging before the log file is set ----------------------------------------------
@needs_pwsh
def test_write_prometheus_log_without_log_file_does_not_crash_under_strictmode(tmp_path):
    cmd = (f". '{REPO}/scripts/lib/prometheus.ps1'; "
           "Remove-Variable -Name PROMETHEUS_LOG_FILE -Scope Script -ErrorAction SilentlyContinue; "
           "Write-PrometheusLog -Level ERROR -Message 'early message'; 'LOG_OK'")
    r = pwsh(["-Command", cmd])
    out = r.stdout + r.stderr
    assert "cannot be retrieved" not in out, out
    assert "early message" in out and "LOG_OK" in out, out


# ---- 3. missing config files are created from the repo defaults -------------------------
def test_repo_defaults_match_the_repo_config_files():
    for name in CONFIGS:
        assert (REPO / "scripts/defaults" / name).read_bytes() == (REPO / "config" / name).read_bytes(), name


def test_deployguard_ensure_config_creates_only_missing_files(tmp_path):
    root = fake_drive(tmp_path, with_config=False)
    (root / "config").mkdir()
    (root / "config/clone.conf").write_text("[clone]\nlayout=shared\n", encoding="utf-8")
    assert deployguard.main(["ensure-config", str(root), "--plan"]) == 0
    assert not (root / "config/prometheus.conf").exists()           # --plan writes nothing
    assert deployguard.main(["ensure-config", str(root)]) == 0
    for name in CONFIGS:
        assert (root / "config" / name).is_file(), name
    assert (root / "config/clone.conf").read_text(encoding="utf-8") == "[clone]\nlayout=shared\n"
    assert (root / "config/prometheus.conf").read_bytes() == (REPO / "config/prometheus.conf").read_bytes()
    assert not list((root / "config").glob("*.tmp"))


@needs_pwsh
def test_powershell_launcher_creates_missing_configs_and_logs_it(tmp_path):
    root = fake_drive(tmp_path, with_config=False)
    r = pwsh(["-File", str(root / "scripts/start-ai.ps1"), "-Tier", "low"],
             env={"PROMETHEUS_ROOT": str(root)})
    out = r.stdout + r.stderr
    assert "cannot be retrieved" not in out and "config not found" not in out, out
    assert "config\\prometheus.conf was missing: created it from the repo default" in out, out
    for name in CONFIGS:
        assert (root / "config" / name).read_bytes() == (REPO / "config" / name).read_bytes(), name


@needs_pwsh
def test_powershell_launcher_never_overwrites_existing_config(tmp_path):
    root = fake_drive(tmp_path)
    mine = "# my own settings\r\nRAG_PORT=8099\r\n"
    (root / "config/prometheus.conf").write_bytes(mine.encode())
    pwsh(["-File", str(root / "scripts/start-ai.ps1"), "-Tier", "low"],
         env={"PROMETHEUS_ROOT": str(root)})
    assert (root / "config/prometheus.conf").read_bytes() == mine.encode()


def test_shell_launcher_creates_missing_configs(tmp_path):
    root = fake_drive(tmp_path, with_config=False)
    e = dict(os.environ)
    e.pop("PROMETHEUS_ROOT", None)
    e["PROMETHEUS_ROOT"] = str(root)
    r = subprocess.run(["bash", "-c", f". '{root}/scripts/lib/prometheus.sh'; prometheus_init"],
                       capture_output=True, text=True, timeout=60, env=e)
    out = r.stdout + r.stderr
    assert "config/prometheus.conf was missing: created it from the repo default" in out, out
    for name in CONFIGS:
        assert (root / "config" / name).read_bytes() == (REPO / "config" / name).read_bytes(), name


# ---- 4. CoS #34 follow-up: a failed save still returns the answer -----------------------
class FakeLlm(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj):
        d = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(d)))
        self.end_headers()
        self.wfile.write(d)

    def do_GET(self):
        self._json({"data": [{"id": "local"}]})

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self._json({"choices": [{"message": {"content": "Boil water [1]."}}]})


def test_history_save_failure_still_returns_the_answer(tmp_path, monkeypatch):
    llm = ThreadingHTTPServer(("127.0.0.1", 0), FakeLlm)
    threading.Thread(target=llm.serve_forever, daemon=True).start()
    store = ChatStore(tmp_path / "chat")
    r = rag.Rag([], None, llm_url=f"http://127.0.0.1:{llm.server_address[1]}", store=store)
    r.query = lambda q, k=5, only=None: []

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(store, "append_turn", boom)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), rag.make_handler(r))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{srv.server_address[1]}/ask",
            data=json.dumps({"q": "water", "save": True}).encode(), method="POST",
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            code, body = resp.status, json.loads(resp.read())
        assert code == 200 and body["answer"] == "Boil water [1]."
        assert body["saved"] is False and "disk full" in body["save_error"]
        assert "chat_id" not in body
    finally:
        srv.shutdown()
        llm.shutdown()
