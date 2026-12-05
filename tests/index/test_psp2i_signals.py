"""psp2i lesson 5 (Ctrl+C and stop requests): scripts/update must stop on INT/TERM and still
release its lock; the indexer's Stopper escalates on a second signal, also handles Ctrl+Break on
Windows; OCR waits for page results in short slices so a signal handler can run."""
import os
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import pytest

from prometheus_index import ocr
from prometheus_index.engine import Stopper

REPO = Path(__file__).resolve().parents[2]


# -- Stopper ------------------------------------------------------------------------------
def test_first_signal_sets_the_flag_second_signal_raises_keyboardinterrupt():
    s = Stopper()
    s._h(signal.SIGINT, None)
    assert s.flag is True
    with pytest.raises(KeyboardInterrupt):
        s._h(signal.SIGINT, None)


def test_second_signal_restores_the_default_handlers():
    old = signal.getsignal(signal.SIGINT)
    s = Stopper()
    s.install()
    try:
        s._h(signal.SIGINT, None)
        with pytest.raises(KeyboardInterrupt):
            s._h(signal.SIGINT, None)
        assert signal.getsignal(signal.SIGINT) is old
    finally:
        s.restore()
        signal.signal(signal.SIGINT, old)


def test_install_also_covers_ctrl_break_when_the_platform_has_it(monkeypatch):
    monkeypatch.setattr(signal, "SIGBREAK", signal.SIGUSR1, raising=False)
    s = Stopper()
    s.install()
    try:
        assert signal.getsignal(signal.SIGUSR1) == s._h
        os.kill(os.getpid(), signal.SIGUSR1)
        time.sleep(0.05)
        assert s.flag
    finally:
        s.restore()


# -- OCR waits ----------------------------------------------------------------------------
def test_wait_result_polls_in_short_slices_and_returns_the_result(monkeypatch):
    f = Future()
    seen = []

    def spy(fs, timeout=None):
        seen.append(timeout)
        if len(seen) == 3:
            f.set_result("text")
        return ocr.futures_wait.__wrapped__(fs, timeout=0) if hasattr(ocr.futures_wait, "__wrapped__") else None
    monkeypatch.setattr(ocr, "futures_wait", spy)
    assert ocr.wait_result(f) == "text"
    assert len(seen) == 3 and all(t is not None and t <= 0.25 for t in seen)   # never an unbounded wait


def test_wait_result_does_not_loop_on_a_worker_timeout_error():
    with ThreadPoolExecutor(1) as pool:
        f = pool.submit(lambda: (_ for _ in ()).throw(TimeoutError("tesseract timed out")))
        with pytest.raises(TimeoutError):
            ocr.wait_result(f)


def test_wait_result_reraises_the_worker_exception():
    with ThreadPoolExecutor(1) as pool:
        f = pool.submit(lambda: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            ocr.wait_result(f)


# -- scripts/update -----------------------------------------------------------------------
@pytest.mark.skipif(os.name == "nt" or not shutil.which("sh"), reason="POSIX shell script")
@pytest.mark.parametrize("sig,code", [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_update_exits_and_releases_its_lock_on_a_signal(tmp_path, sig, code):
    drive = tmp_path / "drive"
    shutil.copytree(REPO / "scripts", drive / "scripts", ignore=shutil.ignore_patterns("__pycache__", "prometheus_index"))
    shutil.copytree(REPO / "config", drive / "config")
    hook = drive / "scripts" / "reindex"
    hook.write_text("#!/bin/sh\nsleep 30\n")
    hook.chmod(0o755)
    p = subprocess.Popen(["sh", str(drive / "scripts" / "update"), "--force"], cwd=drive, start_new_session=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    lock = drive / "run" / "update.lock"
    t0 = time.time()
    while not (lock.is_dir() and "running incremental re-index" in (drive / "run/logs/update.log").read_text()
               if (drive / "run/logs/update.log").exists() else False):
        assert time.time() - t0 < 20, "update never reached the re-index step"
        time.sleep(0.1)
    os.killpg(p.pid, sig)                  # what Ctrl+C / a stop request does to the whole group
    out, _ = p.communicate(timeout=20)
    assert p.returncode == code, out
    assert not lock.exists(), "the lock must be released"
    assert not (drive / "run" / "last-update").exists()   # no success stamp for an interrupted run


# -- PowerShell stop paths ----------------------------------------------------------------
PWSH = shutil.which("pwsh")


@pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
def test_stop_processtree_ends_the_process_and_both_scripts_use_it(tmp_path):
    script = f"""
. '{REPO / "scripts/lib/prometheus.ps1"}'
$p = Start-Process -FilePath sleep -ArgumentList 60 -PassThru
Stop-ProcessTree $p.Id
Start-Sleep -Milliseconds 500
if (Get-Process -Id $p.Id -ErrorAction SilentlyContinue) {{ 'ALIVE' }} else {{ 'GONE' }}
"""
    r = subprocess.run([PWSH, "-NoProfile", "-Command", script], capture_output=True, text=True, timeout=60)
    assert r.stdout.strip().endswith("GONE"), r.stdout + r.stderr
    for f in ("scripts/torch.ps1", "scripts/lib/prometheus.ps1"):
        src = (REPO / f).read_text(encoding="utf-8")
        assert "function Stop-ProcessTree" in src and "taskkill.exe /PID $ProcId /T /F" in src, f
        assert "Stop-Process -Id $procId -Force" not in src, f      # the single-PID kill is gone
        src.encode("ascii")                                       # 5.1: ASCII only
