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


LIBP = REPO / "scripts/lib/process-tree.ps1"


def _pwsh(script):
    return subprocess.run([PWSH, "-NoProfile", "-Command", script], capture_output=True, text=True, timeout=60)


@pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
def test_stop_processtree_ends_the_process_from_either_entry_point():
    for entry in ("scripts/lib/prometheus.ps1", "scripts/lib/process-tree.ps1"):
        r = _pwsh(f"""
. '{REPO / entry}'
$p = Start-Process -FilePath sleep -ArgumentList 60 -PassThru
Stop-ProcessTree $p.Id
Start-Sleep -Milliseconds 500
if (Get-Process -Id $p.Id -ErrorAction SilentlyContinue) {{ 'ALIVE' }} else {{ 'GONE' }}
""")
        assert r.stdout.strip().endswith("GONE"), entry + r.stdout + r.stderr


@pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
def test_stop_processtree_runs_taskkill_first_and_survives_its_failure():
    """On Windows the tree must be killed while the parent is still alive (afterwards /T finds no
    children), and taskkill's stderr must not abort a script running with ErrorActionPreference=Stop
    (Windows PowerShell 5.1 makes stderr output of a native command a terminating error)."""
    r = _pwsh(f"""
$ErrorActionPreference = 'Stop'
. '{LIBP}'
function Test-WindowsHost {{ $true }}                       # pretend: this is a Windows host
$p = Start-Process -FilePath sleep -ArgumentList 60 -PassThru
$script:aliveAtTaskkill = $null
function taskkill.exe {{ $script:aliveAtTaskkill = [bool](Get-Process -Id $p.Id -ErrorAction SilentlyContinue); throw 'ERROR: access denied' }}
Stop-ProcessTree $p.Id                                       # must not throw
Start-Sleep -Milliseconds 500
"alive-at-taskkill=$($script:aliveAtTaskkill)"
if (Get-Process -Id $p.Id -ErrorAction SilentlyContinue) {{ 'ALIVE' }} else {{ 'GONE' }}
""")
    out = r.stdout.strip().splitlines()
    assert out[-2:] == ["alive-at-taskkill=True", "GONE"], r.stdout + r.stderr


def test_one_shared_stop_processtree_used_before_any_bare_stop_process():
    defs = [f for f in (REPO / "scripts").rglob("*.ps1")
            if "function Stop-ProcessTree" in f.read_text(encoding="utf-8")]
    assert [f.name for f in defs] == ["process-tree.ps1"]
    shared = LIBP.read_text(encoding="utf-8")
    assert shared.index("taskkill.exe /PID $ProcId /T /F") < shared.index("Stop-Process -Id $ProcId")
    assert "try { & taskkill.exe" in shared                         # 5.1: guarded against stderr
    for f, fn in (("scripts/torch.ps1", "function Stop-FromPidFile"),
                  ("scripts/lib/prometheus.ps1", "function Stop-PrometheusPid")):
        src = (REPO / f).read_text(encoding="utf-8")
        assert "process-tree.ps1" in src, f
        body = src[src.index(fn):]
        body = body[:body.index("\n}\n")]
        assert "Stop-Process " not in body, f                       # always through Stop-ProcessTree
        assert body.count("Stop-ProcessTree") == 2 and "Stop-ProcessTree $procId -Force" in body, f
    for f in (LIBP, REPO / "scripts/torch.ps1", REPO / "scripts/lib/prometheus.ps1"):
        f.read_bytes().decode("ascii")                              # 5.1: ASCII only


# -- OCR: a hard interrupt never waits for a hung Tesseract call ---------------------------
def test_hard_interrupt_does_not_wait_for_a_hung_recognize_call(tmp_path):
    import threading
    release = threading.Event()
    pool_calls = []

    class Doc:
        def __len__(self): return 3
        def image(self, i, dpi): return i
        def close(self): pass

    def hang(img):
        pool_calls.append(img)
        release.wait(30)
        return "text"

    from prometheus_index import ocr
    from prometheus_index.engine import Log, Stopper
    run = ocr.OcrRun.__new__(ocr.OcrRun)
    run.workers, run.dpi, run.render, run.recognize = 1, 72, lambda pdf: Doc(), hang
    run.stopper, run.log = Stopper(), Log(None, echo=False)
    run.pages_done, run.crash_after_pages, run.max_pages = 0, None, 0
    run.src = type("S", (), {"id": "s", "drive": tmp_path})()
    run.engine = "fake"

    class Arc:
        def get_entry_by_path(self, p):
            return type("E", (), {"get_item": lambda s: type("I", (), {"content": b"%PDF"})()})()

    class Lock:
        def heartbeat(self): pass

    import prometheus_index.ocr as o
    o_work = o.work_dir
    o.work_dir = lambda src, h: tmp_path / "wd"
    run.stopper.install()
    t0 = time.time()
    # two Ctrl+C: the first asks for a clean stop (which waits for the running call), the second is "now"
    timers = [threading.Timer(0.6, lambda: signal.raise_signal(signal.SIGINT)),
              threading.Timer(1.2, lambda: signal.raise_signal(signal.SIGINT)),
              threading.Timer(25, release.set)]           # safety net so a regression cannot hang the suite
    for t in timers:
        t.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            run._article(Arc(), {"path": "a.pdf", "hash": "h"}, Lock(), {}, {"page_errors": 0, "pages": 0})
        took = time.time() - t0
    finally:
        for t in timers:
            t.cancel()
        run.stopper.restore()
        o.work_dir = o_work
    try:
        assert took < 10, f"hard interrupt waited {took:.1f}s for the hung call"
        assert ocr.hung_workers() is True       # cli.run now exits without joining the stuck thread
    finally:
        release.set()
        time.sleep(0.3)
        ocr._ABANDONED.clear()


def test_cli_run_exits_130_at_once_when_a_worker_was_abandoned():
    """Interpreter exit joins concurrent.futures worker threads; cli.run must not wait for one that a
    hard stop abandoned (here: a thread stuck for 60 s)."""
    code = """
import sys, time
sys.path.insert(0, %r)
from concurrent.futures import ThreadPoolExecutor
from prometheus_index import cli, ocr
pool = ThreadPoolExecutor(1)
fut = pool.submit(time.sleep, 60)
def fake_main(argv=None):
    ocr.abandon([fut])
    raise KeyboardInterrupt
cli.main = fake_main
sys.exit(cli.run([]))
""" % str(REPO / "scripts")
    t0 = time.time()
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=40)
    assert r.returncode == 130, r.stdout + r.stderr
    assert time.time() - t0 < 20
