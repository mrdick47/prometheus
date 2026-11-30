"""BAC-259: end-to-end runs of scripts/prom.ps1 and scripts/prom-chain.ps1 under PowerShell 7
(pwsh) on a throwaway J:/I: pair with a hash embedder. Skipped when pwsh is not installed.
Windows-only parts (detached Win32_Process launch, kiwix-serve.exe) are not exercised here."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import Env, page_html

from prometheus_index.engine import Log, Run

PWSH = shutil.which("pwsh")
pytestmark = pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
REPO = Path(__file__).resolve().parents[2]


class Drives:
    def __init__(self, base: Path):
        self.j, self.i = Env(base / "J"), Env(base / "I")
        for d in (self.j.root, self.i.root):
            (d / "models/embed/hash").mkdir(parents=True)
            (d / "models/embed/hash/embed.json").write_text(json.dumps({"type": "hash", "dim": 32}))
        shutil.copytree(REPO / "scripts", self.j.root / "scripts",
                        ignore=shutil.ignore_patterns("__pycache__"))
        (self.j.root / "config").mkdir()
        (self.j.root / "config/index.conf").write_text("[index]\ncheckpoint_chunks = 6\nembed_batch = 8\n")
        self.src = {}
        for n in ("alpha", "bravo"):
            s = self.j.zim(name=f"{n}_en_2026-01.zim", pages={f"A/{n}{k}": page_html(f"{n}{k}") for k in range(4)})
            assert Run(s, "build", self.j.emb, self.j.settings, Log(None, echo=False)).execute()["status"] == "ok"
            shutil.copy2(s.zim, self.i.root / "library" / s.zim.name)
            shutil.copy2(self.j.root / "run/verified" / f"{s.zim.name}.verified.json", self.i.root / "run/verified")
            self.src[n] = s

    def ps(self, script, *args, stdin=None):
        env = dict(os.environ, PROMETHEUS_PYTHON=sys.executable)
        env.pop("PYTHONPATH", None)
        return subprocess.run([PWSH, "-NoProfile", "-File", str(self.j.root / "scripts" / script), *map(str, args)],
                              capture_output=True, text=True, env=env, input=stdin, timeout=300)

    def chain(self, name, *args):
        d = self.j.root / "run" / "chains" / name
        r = self.ps("prom-chain.ps1", "-Dir", d, *args)
        st = json.loads((d / "status.json").read_text(encoding="utf-8-sig")) if (d / "status.json").exists() else None
        log = (d / "chain.log").read_text() if (d / "chain.log").exists() else ""
        return r, st, log


@pytest.fixture
def drives(tmp_path):
    return Drives(tmp_path)


def on_i(drives, sid):
    return (drives.i.root / "index" / sid / "state.db").is_file()


def test_chain_update_clone_verify_end_to_end(drives):
    r, st, log = drives.chain("ok", "-Update", "alpha_en,bravo_en", "-CloneTo", drives.i.root)
    assert r.returncode == 0, r.stdout + r.stderr + log
    assert st["state"] == "finished-ok" and st["exit_codes"] == {
        "3-update": 0, "6-verify": 0, "7-plan": 0, "8-clone": 0, "9-verify-target": 0}
    assert "PLAN OK: 2 copies" in log and "VERIFY alpha_en@" in log
    assert on_i(drives, "alpha_en") and on_i(drives, "bravo_en")


def test_plan_gate_stops_on_copy_outside_expected_set(drives):
    r, st, log = drives.chain("gate", "-Update", "alpha_en", "-CloneTo", drives.i.root, "-NoVerify")
    assert r.returncode == 1 and st["state"] == "stopped"
    assert "outside the expected set: bravo_en" in st["message"]
    assert not on_i(drives, "alpha_en") and not on_i(drives, "bravo_en")
    # an explicit expected set that names a source the plan cannot copy also stops
    r, st, _ = drives.chain("gate2", "-ExpectCopy", "alpha_en,bravo_en,nope_en", "-CloneTo", drives.i.root)
    assert r.returncode == 1 and "not copyable: nope_en" in st["message"]


def test_meta_allow_list_and_selftest_write_nothing(drives):
    db = drives.src["alpha"].index_dir / "state.db"
    c = sqlite3.connect(db); c.execute("UPDATE meta SET v='1' WHERE k='errors'"); c.commit(); c.close()
    r, st, log = drives.chain("t1", "-SelfTest", "-Update", "alpha_en", "-CloneTo", drives.i.root, "-ExpectCopy", "*")
    assert r.returncode == 1 and "meta not clean" in st["message"] and "alpha_en" in st["message"]
    r, st, log = drives.chain("t2", "-SelfTest", "-Update", "alpha_en", "-AllowErrors", "alpha_en=1",
                              "-CloneTo", drives.i.root, "-ExpectCopy", "*")
    assert r.returncode == 0 and st["state"] == "selftest-done", log
    assert "on the allow-list - accepted" in log and "PLAN OK: 2 copies" in log
    assert "RUN index update" not in log and "RUN index clone --to" in log and "--plan" in log
    assert not (drives.i.root / "index").exists() or not any((drives.i.root / "index").iterdir())


def test_stop_file_and_refuse_second_start(drives):
    d = drives.j.root / "run" / "chains" / "stopme"
    d.mkdir(parents=True)
    (d / "STOP").write_text("x")
    r, st, _ = drives.chain("stopme", "-Update", "alpha_en")
    assert r.returncode == 1 and st["message"] == "STOP file present" and st["step"] == "0-jobs"
    r, _, log = drives.chain("stopme", "-Update", "alpha_en")
    assert r.returncode == 2 and "status.json exists" in log
    assert drives.chain("bad", "-AllowErrors", "alpha_en")[0].returncode == 2
    assert drives.ps("prom-chain.ps1", "-Help").returncode == 0


def test_prom_passthrough_and_clone_with_confirmation(drives):
    r = drives.ps("prom.ps1", "status")
    assert r.returncode == 0 and "alpha_en" in r.stdout
    r = drives.ps("prom.ps1", "clone", "-To", drives.i.root, "alpha_en", stdin="n\n")
    assert r.returncode == 0 and "cancelled; nothing copied" in r.stdout and not on_i(drives, "alpha_en")
    r = drives.ps("prom.ps1", "clone", "-To", drives.i.root, "-Yes", "alpha_en")
    assert r.returncode == 0, r.stdout + r.stderr
    assert on_i(drives, "alpha_en") and not on_i(drives, "bravo_en")
    assert "deep verify of" in r.stdout
    r = drives.ps("prom.ps1", "clone")
    assert r.returncode == 2 and "usage" in r.stdout


def test_prom_ai_query_falls_back_to_direct_search(drives):
    r = drives.ps("prom.ps1", "ai", "query", "alpha2", "fact", "-K", "2")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "RAG server not running" in r.stdout and "alpha_en" in r.stdout


def free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_prom_ai_start_status_query_stop(drives, monkeypatch):
    monkeypatch.setenv("RAG_PORT", str(free_port()))
    monkeypatch.setenv("KIWIX_PORT", "18080")
    monkeypatch.setenv("LLAMAFILE_PORT", str(free_port()))
    try:
        r = drives.ps("prom.ps1", "ai", "start")
        assert r.returncode == 0 and "RAG PID" in r.stdout, r.stdout + r.stderr
        assert (drives.j.root / "run" / "rag.pid").is_file()
        r = drives.ps("prom.ps1", "ai", "status")
        assert r.returncode == 0 and "up;" in r.stdout and "down (optional)" in r.stdout
        r = drives.ps("prom.ps1", "ai", "query", "alpha2", "fact", "-K", "2", "-Source", "alpha_en")
        assert r.returncode == 0 and "[1]" in r.stdout and "alpha_en" in r.stdout
        assert "http://127.0.0.1:18080/content/alpha_en_2026-01/A/alpha2" in r.stdout
        assert "RAG server not running" not in r.stdout
    finally:
        r = drives.ps("prom.ps1", "ai", "stop")
    assert r.returncode == 0 and "RAG: stopped" in r.stdout
    assert not (drives.j.root / "run" / "rag.pid").exists()
    assert drives.ps("prom.ps1", "ai", "status").returncode == 1
    assert "GET /query" in (drives.j.root / "run" / "logs" / "rag.log").read_text()


KIWIX = os.environ.get("PROMETHEUS_TEST_KIWIX_DIR")   # dir with kiwix-serve + kiwix-manage binaries


@pytest.mark.skipif(not KIWIX, reason="set PROMETHEUS_TEST_KIWIX_DIR to a kiwix-tools 3.8 directory")
def test_prom_kiwix_start_status_refresh_stop(drives, tmp_path):
    import urllib.request
    bin_dir = drives.i.root / "apps" / "windows-x86_64"   # serve the I: drive from J:'s scripts
    bin_dir.mkdir(parents=True)
    for n in ("kiwix-serve", "kiwix-manage"):
        (bin_dir / f"{n}.exe").symlink_to(Path(KIWIX) / n)
    port = str(free_port())
    try:
        r = drives.ps("prom.ps1", "kiwix", "start", "-Drive", drives.i.root, "-Port", port)
        assert r.returncode == 0 and "building library.xml from 2 ZIMs" in r.stdout, r.stdout + r.stderr
        xml = drives.i.root / "run" / "kiwix" / "library.xml"
        assert xml.is_file() and xml.read_text().count("<book ") == 2
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/content/alpha_en_2026-01/A/alpha2", timeout=10) as u:
            assert b"alpha2" in u.read()
        r = drives.ps("prom.ps1", "kiwix", "status", "-Drive", drives.i.root, "-Port", port)
        assert r.returncode == 0 and "answers" in r.stdout
        assert "already running" in drives.ps("prom.ps1", "kiwix", "start", "-Drive", drives.i.root, "-Port", port).stdout
    finally:
        r = drives.ps("prom.ps1", "kiwix", "stop", "-Drive", drives.i.root)
    assert "kiwix-serve: stopped" in r.stdout
    assert drives.ps("prom.ps1", "kiwix", "status", "-Drive", drives.i.root, "-Port", port).returncode == 1
    # a restart with the same ZIM set reuses library.xml
    try:
        r = drives.ps("prom.ps1", "kiwix", "start", "-Drive", drives.i.root, "-Port", port)
        assert r.returncode == 0 and "library.xml is current (2 ZIMs)" in r.stdout
    finally:
        drives.ps("prom.ps1", "kiwix", "stop", "-Drive", drives.i.root)


def test_paths_with_spaces_are_quoted_once(tmp_path, monkeypatch):
    """CoS review of #11: --library/--log/--drive values are quoted only when they need it."""
    d = Drives(tmp_path / "with space")
    src = (d.j.root / "scripts" / "prom.ps1").read_text()
    assert '"`"$xml`""' not in src and "Format-Arg $xml" in src
    monkeypatch.setenv("RAG_PORT", str(free_port()))
    monkeypatch.setenv("LLAMAFILE_PORT", str(free_port()))
    try:
        r = d.ps("prom.ps1", "ai", "start")
        assert r.returncode == 0 and "RAG PID" in r.stdout, r.stdout + r.stderr
        log = d.j.root / "run" / "logs" / "rag.log"
        assert log.is_file() and "RAG listening" in log.read_text()
        assert not any(p.name.startswith('"') for p in (d.j.root / "run" / "logs").iterdir())
    finally:
        d.ps("prom.ps1", "ai", "stop")
    if KIWIX:
        bin_dir = d.j.root / "apps" / "windows-x86_64"
        bin_dir.mkdir(parents=True)
        for n in ("kiwix-serve", "kiwix-manage"):
            (bin_dir / f"{n}.exe").symlink_to(Path(KIWIX) / n)
        port = str(free_port())
        try:
            r = d.ps("prom.ps1", "kiwix", "start", "-Port", port)
            assert r.returncode == 0 and "serving" in r.stdout, r.stdout + r.stderr
        finally:
            d.ps("prom.ps1", "kiwix", "stop")
