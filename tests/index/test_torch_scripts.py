"""BAC-259: end-to-end runs of scripts/torch.ps1 and scripts/torch-chain.ps1 under PowerShell 7
(pwsh) on a throwaway J:/I: pair with a hash embedder. Skipped when pwsh is not installed.
Windows-only parts (detached Win32_Process launch, kiwix-serve.exe) are not exercised here."""
import json
import re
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
        r = self.ps("torch-chain.ps1", "-Dir", d, *args)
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


def test_chain_no_defer_builds_and_clones_a_deferred_source(drives):
    """Phase 2: Survivor Library is in defer_ocr. Without -NoDefer a chain that names it refuses to
    start; with -NoDefer every index step gets --no-defer, and once built the source is verified,
    planned and cloned like any other (no --no-defer needed there)."""
    s = drives.j.zim(name="charlie_en_2026-01.zim", pages={f"A/charlie{k}": page_html(f"charlie{k}") for k in range(4)})
    shutil.copy2(s.zim, drives.i.root / "library" / s.zim.name)
    shutil.copy2(drives.j.root / "run/verified" / f"{s.zim.name}.verified.json", drives.i.root / "run/verified")
    conf = drives.j.root / "config/index.conf"
    conf.write_text(conf.read_text() + "defer_ocr = charlie_en\n")
    r, st, log = drives.chain("nd1", "-Build", "charlie_en", "-Ocr", "charlie_en", "-CloneTo", drives.i.root)
    assert r.returncode == 2 and st is None and "refused: charlie_en is in defer_ocr" in r.stdout + log
    assert not (s.index_dir / "state.db").exists()
    r, st, log = drives.chain("nd2", "-Build", "charlie_en", "-NoDefer", "-CloneTo", drives.i.root,
                              "-ExpectCopy", "*")
    assert r.returncode == 0, r.stdout + r.stderr + log
    assert st["state"] == "finished-ok" and st["no_defer"] is True
    assert "RUN index build charlie_en --no-defer --priority low" in log
    assert "VERIFY charlie_en@" in log and "PLAN OK: 3 copies" in log and on_i(drives, "charlie_en")
    # a plain `index status` / `torch clone` (no --no-defer) now sees the built deferred source
    r = drives.ps("torch.ps1", "status")
    assert "charlie_en" in r.stdout and "defer_ocr: update/rebuild/ocr need --no-defer" in r.stdout
    # the OCR step gets the flag too (checked on the script: a real OCR run needs Tesseract)
    src = (REPO / "scripts" / "torch-chain.ps1").read_text()
    assert "Run-Index 4 'ocr' 'ocr' $Ocr $DeferArgs" in src and "Run-Index 1 'build' 'build' $Build $DeferArgs" in src


def test_stop_file_and_refuse_second_start(drives):
    d = drives.j.root / "run" / "chains" / "stopme"
    d.mkdir(parents=True)
    (d / "STOP").write_text("x")
    r, st, _ = drives.chain("stopme", "-Update", "alpha_en")
    assert r.returncode == 1 and st["message"] == "STOP file present" and st["step"] == "0-jobs"
    r, _, log = drives.chain("stopme", "-Update", "alpha_en")
    assert r.returncode == 2 and "status.json exists" in log
    assert drives.chain("bad", "-AllowErrors", "alpha_en")[0].returncode == 2
    assert drives.ps("torch-chain.ps1", "-Help").returncode == 0


def test_torch_passthrough_and_clone_with_confirmation(drives):
    r = drives.ps("torch.ps1", "status")
    assert r.returncode == 0 and "alpha_en" in r.stdout
    r = drives.ps("torch.ps1", "clone", "-To", drives.i.root, "-NoTools", "alpha_en", stdin="n\n")
    assert r.returncode == 0 and "cancelled; nothing copied" in r.stdout and not on_i(drives, "alpha_en")
    r = drives.ps("torch.ps1", "clone", "-To", drives.i.root, "-Yes", "-NoTools", "alpha_en")
    assert r.returncode == 0, r.stdout + r.stderr
    assert on_i(drives, "alpha_en") and not on_i(drives, "bravo_en")
    assert "deep verify of" in r.stdout
    r = drives.ps("torch.ps1", "clone")
    assert r.returncode == 2 and "usage" in r.stdout


def test_torch_ai_query_falls_back_to_direct_search(drives):
    r = drives.ps("torch.ps1", "ai", "query", "alpha2", "fact", "-K", "2")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "RAG server not running" in r.stdout and "alpha_en" in r.stdout


def free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_torch_ai_start_status_query_stop(drives, monkeypatch):
    monkeypatch.setenv("RAG_PORT", str(free_port()))
    monkeypatch.setenv("KIWIX_PORT", "18080")
    monkeypatch.setenv("LLAMAFILE_PORT", str(free_port()))
    try:
        r = drives.ps("torch.ps1", "ai", "start")
        assert r.returncode == 0 and "RAG PID" in r.stdout, r.stdout + r.stderr
        assert (drives.j.root / "run" / "rag.pid").is_file()
        r = drives.ps("torch.ps1", "ai", "status")
        assert r.returncode == 0 and "up;" in r.stdout and "down (optional)" in r.stdout
        r = drives.ps("torch.ps1", "ai", "query", "alpha2", "fact", "-K", "2", "-Source", "alpha_en")
        assert r.returncode == 0 and "[1]" in r.stdout and "alpha_en" in r.stdout
        assert "http://127.0.0.1:18080/content/alpha_en_2026-01/A/alpha2" in r.stdout
        assert "RAG server not running" not in r.stdout
    finally:
        r = drives.ps("torch.ps1", "ai", "stop")
    assert r.returncode == 0 and "RAG: stopped" in r.stdout
    assert not (drives.j.root / "run" / "rag.pid").exists()
    assert drives.ps("torch.ps1", "ai", "status").returncode == 1
    assert "GET /query" in (drives.j.root / "run" / "logs" / "rag.log").read_text()


KIWIX = os.environ.get("PROMETHEUS_TEST_KIWIX_DIR")   # dir with kiwix-serve + kiwix-manage binaries


@pytest.mark.skipif(not KIWIX, reason="set PROMETHEUS_TEST_KIWIX_DIR to a kiwix-tools 3.8 directory")
def test_torch_kiwix_start_status_refresh_stop(drives, tmp_path):
    import urllib.request
    bin_dir = drives.i.root / "apps" / "windows-x86_64"   # serve the I: drive from J:'s scripts
    bin_dir.mkdir(parents=True)
    for n in ("kiwix-serve", "kiwix-manage"):
        (bin_dir / f"{n}.exe").symlink_to(Path(KIWIX) / n)
    port = str(free_port())
    try:
        r = drives.ps("torch.ps1", "kiwix", "start", "-Drive", drives.i.root, "-Port", port)
        assert r.returncode == 0 and "building library.xml from 2 ZIMs" in r.stdout, r.stdout + r.stderr
        xml = drives.i.root / "run" / "kiwix" / "library.xml"
        assert xml.is_file() and xml.read_text().count("<book ") == 2
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/content/alpha_en_2026-01/A/alpha2", timeout=10) as u:
            assert b"alpha2" in u.read()
        r = drives.ps("torch.ps1", "kiwix", "status", "-Drive", drives.i.root, "-Port", port)
        assert r.returncode == 0 and "answers" in r.stdout
        assert "already running" in drives.ps("torch.ps1", "kiwix", "start", "-Drive", drives.i.root, "-Port", port).stdout
    finally:
        r = drives.ps("torch.ps1", "kiwix", "stop", "-Drive", drives.i.root)
    assert "kiwix-serve: stopped" in r.stdout
    assert drives.ps("torch.ps1", "kiwix", "status", "-Drive", drives.i.root, "-Port", port).returncode == 1
    # a restart with the same ZIM set reuses library.xml
    try:
        r = drives.ps("torch.ps1", "kiwix", "start", "-Drive", drives.i.root, "-Port", port)
        assert r.returncode == 0 and "library.xml is current (2 ZIMs)" in r.stdout
    finally:
        drives.ps("torch.ps1", "kiwix", "stop", "-Drive", drives.i.root)


def test_paths_with_spaces_are_quoted_once(tmp_path, monkeypatch):
    """CoS review of #11: --library/--log/--drive values are quoted only when they need it."""
    d = Drives(tmp_path / "with space")
    src = (d.j.root / "scripts" / "torch.ps1").read_text()
    assert '"`"$xml`""' not in src and "@('--library', $xml," in src
    monkeypatch.setenv("RAG_PORT", str(free_port()))
    monkeypatch.setenv("LLAMAFILE_PORT", str(free_port()))
    try:
        r = d.ps("torch.ps1", "ai", "start")
        assert r.returncode == 0 and "RAG PID" in r.stdout, r.stdout + r.stderr
        log = d.j.root / "run" / "logs" / "rag.log"
        assert log.is_file() and "RAG listening" in log.read_text()
        assert not any(p.name.startswith('"') for p in (d.j.root / "run" / "logs").iterdir())
    finally:
        d.ps("torch.ps1", "ai", "stop")
    if KIWIX:
        bin_dir = d.j.root / "apps" / "windows-x86_64"
        bin_dir.mkdir(parents=True)
        for n in ("kiwix-serve", "kiwix-manage"):
            (bin_dir / f"{n}.exe").symlink_to(Path(KIWIX) / n)
        port = str(free_port())
        try:
            r = d.ps("torch.ps1", "kiwix", "start", "-Port", port)
            assert r.returncode == 0 and "serving" in r.stdout, r.stdout + r.stderr
        finally:
            d.ps("torch.ps1", "kiwix", "stop")


# ---- BAC-259 follow-up: detached start through Win32_Process.Create ------------------------

WIN32_HARNESS = r"""
param($Torch, $OutFile)
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Torch, [ref]$null, [ref]$null)
foreach ($n in 'ConvertTo-WinArg', 'Get-DetachedCmdLine', 'Start-DetachedWin32', 'Get-ChildEnv') {
    $f = $ast.Find({ param($x) $x -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $x.Name -eq $n }, $true)
    . ([scriptblock]::Create($f.Extent.Text))
}
$global:calls = @{}
$global:kids = @()
$global:rv = 0
function New-CimInstance { param($ClassName, [switch]$ClientOnly, $Property) $global:calls.startup = @{ class = $ClassName; client = [bool]$ClientOnly; prio = $Property.PriorityClass; show = $Property.ShowWindow }; return 'SI' }
function Invoke-CimMethod { param($ClassName, $MethodName, $Arguments)
    $global:calls.create = @{ class = $ClassName; method = $MethodName; cmd = $Arguments.CommandLine; cwd = $Arguments.CurrentDirectory; si = $Arguments.ProcessStartupInformation }
    return [pscustomobject]@{ ReturnValue = $global:rv; ProcessId = 4242 } }
function Get-CimInstance { param($ClassName, $Filter) $global:calls.filter = $Filter; return $global:kids }
function Get-Process { param($Id, $ErrorAction) return $null }
$out = @{}
$global:kids = @([pscustomobject]@{ Name = 'conhost.exe'; ProcessId = 11 }, [pscustomobject]@{ Name = 'kiwix-serve.exe'; ProcessId = 4343 })
$out.pid = Start-DetachedWin32 'C:\Program Files\kiwix\kiwix-serve.exe' @('--library', 'J:\run\kiwix dir\library.xml', '--port', '8080', '--drive', 'I:\', '--dir', 'D:\with space\', '--url', 'http://127.0.0.1:8080/a&b', '') 'J:\run\logs dir\kiwix-serve' 'J:\scripts' @{ PYTHONPATH = 'J:\my scripts'; RAG_PORT = '8082' }
$out.calls = $global:calls.Clone()
$global:kids = @()
$out.nochild = Start-DetachedWin32 'C:\py\python.exe' @('-m', 'x') 'J:\run\logs\rag-console' $null @{} 3>$null
$out.nocwd = $global:calls.create.cwd
$global:rv = 9
try { Start-DetachedWin32 'C:\x.exe' @() 'J:\l' $null @{} | Out-Null; $out.failed = 'no' } catch { $out.failed = "$_" }
$env:PROMETHEUS_DRIVES = 'J:\;I:\'; $env:RAG_PORT = '9999'; $env:UNRELATED_X = '1'; $env:PROMETHEUS_PCT = '50%'
$out.childenv = Get-ChildEnv @{ RAG_PORT = '8082'; KIWIX_PORT = '8080' } @{ PYTHONPATH = 'J:\scripts' } 3>$null
$out | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $OutFile -Encoding utf8
"""


def crt_split(s: str) -> list:
    """MSVCRT / CommandLineToArgvW rules for the arguments of a Windows command line."""
    args, i, n = [], 0, len(s)
    while i < n:
        while i < n and s[i] in " \t":
            i += 1
        if i >= n:
            break
        cur, inq, started = "", False, False
        while i < n and (inq or s[i] not in " \t"):
            started = True
            if s[i] == "\\":
                j = i
                while j < n and s[j] == "\\":
                    j += 1
                nb = j - i
                if j < n and s[j] == '"':
                    cur += "\\" * (nb // 2)
                    if nb % 2:
                        cur += '"'
                        i = j + 1
                    else:
                        i = j
                else:
                    cur += "\\" * nb
                    i = j
            elif s[i] == '"':
                inq = not inq
                i += 1
            else:
                cur += s[i]
                i += 1
        if started:
            args.append(cur)
    return args


def test_crt_split_reference():
    assert crt_split(r'a "b c" "d\\" e\\f ""') == ["a", "b c", "d\\", r"e\\f", ""]


def test_win32_create_command_line_pid_and_priority(tmp_path):
    """kiwix/ai start go through Win32_Process.Create (no inherited pipe), at BelowNormal and
    hidden, log to <base>.log/.log.err via cmd.exe, carry the env they need, and track the
    server's PID (cmd.exe's child), not cmd.exe's. CIM is mocked: pwsh on Linux has none."""
    h = tmp_path / "h.ps1"
    h.write_text(WIN32_HARNESS)
    out = tmp_path / "out.json"
    r = subprocess.run([PWSH, "-NoProfile", "-File", str(h), str(REPO / "scripts" / "torch.ps1"), str(out)],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    o = json.loads(out.read_text(encoding="utf-8-sig"))
    assert o["pid"] == 4343                                  # the server, found under cmd.exe 4242
    c = o["calls"]
    assert c["startup"] == {"class": "Win32_ProcessStartup", "client": True, "prio": 16384, "show": 0}
    assert c["create"]["class"] == "Win32_Process" and c["create"]["method"] == "Create"
    assert c["create"]["si"] == "SI" and c["create"]["cwd"] == "J:\\scripts"
    assert c["filter"] == "ParentProcessId=4242"
    cmd = c["create"]["cmd"]
    pre = 'cmd.exe /d /s /c "'
    assert cmd.startswith(pre) and cmd.endswith('"')
    inner = cmd[len(pre):-1]                                 # what cmd /s runs after stripping
    sets, rest = inner.split('"C:\\Program Files', 1)
    assert sets == 'set "PYTHONPATH=J:\\my scripts" && set "RAG_PORT=8082" && '
    prog, redir = rest.split(' > "', 1)
    assert redir == 'J:\\run\\logs dir\\kiwix-serve.log" 2> "J:\\run\\logs dir\\kiwix-serve.log.err" < NUL'
    argv = crt_split('"C:\\Program Files' + prog)
    assert argv == ["C:\\Program Files\\kiwix\\kiwix-serve.exe", "--library", "J:\\run\\kiwix dir\\library.xml",
                    "--port", "8080", "--drive", "I:\\", "--dir", "D:\\with space\\",
                    "--url", "http://127.0.0.1:8080/a&b", ""]
    # outside quotes cmd.exe sees only our own && > 2> < operators
    bare = "".join(inner.split('"')[0::2])
    assert set(bare) & set("&|<>^()") <= set("&<>")
    assert bare.count("&") == 4 and "|" not in bare
    # no child found (server exited at once): falls back to cmd.exe's PID; no -WorkDir, no cwd
    assert o["nochild"] == 4242 and o["nocwd"] is None
    assert "Win32_Process.Create returned 9" in o["failed"]
    e = o["childenv"]
    assert e["PYTHONPATH"] == "J:\\scripts" and e["RAG_PORT"] == "9999" and e["PROMETHEUS_DRIVES"] == "J:\\;I:\\"
    assert "UNRELATED_X" not in e and "PROMETHEUS_PCT" not in e and "KIWIX_PORT" not in e


def test_kiwix_and_ai_start_use_the_detached_launcher():
    src = (REPO / "scripts" / "torch.ps1").read_text()
    assert "Start-Hidden" not in src
    assert src.count("Start-Detached $tools.Serve") == 1 and src.count("Start-Detached $py $args2") == 1
    assert src.count("Start-Process @sp") == 1                # only the non-Windows branch
    body = src[src.index("function Start-Detached("):]
    assert "-lt 6 -or $IsWindows) { return Start-DetachedWin32" in body[:600]


def listening_addrs(port: int) -> set:
    """Local addresses with a LISTEN socket on port (Linux /proc; empty elsewhere)."""
    import ipaddress
    out = set()
    for f, v6 in (("/proc/net/tcp", False), ("/proc/net/tcp6", True)):
        try:
            lines = Path(f).read_text().splitlines()[1:]
        except OSError:
            continue
        for ln in lines:
            parts = ln.split()
            addr, p = parts[1].split(":")
            if parts[3] != "0A" or int(p, 16) != port:
                continue
            raw = bytes.fromhex(addr)
            # /proc stores each 32-bit word little-endian
            raw = b"".join(raw[i:i + 4][::-1] for i in range(0, len(raw), 4))
            out.add(str(ipaddress.ip_address(raw)))
    return out


def test_ai_start_returns_at_once_with_output_piped(drives, monkeypatch):
    """A captured/piped `torch ai start` must return while the server keeps running."""
    import time
    import urllib.request
    port = free_port()
    monkeypatch.setenv("RAG_PORT", str(port))
    monkeypatch.setenv("LLAMAFILE_PORT", str(free_port()))
    env = dict(os.environ, PROMETHEUS_PYTHON=sys.executable)
    env.pop("PYTHONPATH", None)
    t = time.monotonic()
    p = subprocess.Popen([PWSH, "-NoProfile", "-File", str(drives.j.root / "scripts" / "torch.ps1"), "ai", "start"],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
    try:
        out, _ = p.communicate(timeout=120)                    # EOF on the pipe = nobody holds it
        assert p.returncode == 0 and "RAG PID" in out, out
        assert time.monotonic() - t < 120
        pid = int((drives.j.root / "run" / "rag.pid").read_text().strip())
        assert f"RAG PID {pid} " in out
        os.kill(pid, 0)                                        # still running after we returned
        assert json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=10).read())["ok"]
        if sys.platform.startswith("linux"):                   # 8082 stays on localhost
            assert listening_addrs(port) == {"127.0.0.1"}
        logs = drives.j.root / "run" / "logs"
        assert f"RAG listening on http://127.0.0.1:{port}/" in (logs / "rag.log").read_text()
        assert (logs / "rag.log").is_file() and (logs / "rag-console.log").is_file() and (logs / "rag-console.log.err").is_file()
        if sys.platform != "win32":
            assert os.getpriority(os.PRIO_PROCESS, pid) > 0       # BelowNormal = niced (or inherited nice)
    finally:
        p.kill() if p.poll() is None else None
        drives.ps("torch.ps1", "ai", "stop", "-Drive", drives.j.root)


def test_torch_seed_tools_and_clone_carries_the_tools(drives, monkeypatch, tmp_path):
    """torch seed / torch tools on a synthetic manifest; torch clone copies apps\\_offline to the
    target and seeds it there (offline); torch tools update asks y/N before changing anything."""
    from test_tools import Kit
    k = Kit(tmp_path / "kit")
    man = k.write(tmp_path / "manifest.json")
    monkeypatch.setenv("PROMETHEUS_TOOLS_MANIFEST", str(man))
    j, i = drives.j.root, drives.i.root
    r = drives.ps("torch.ps1", "clone", "-To", i, "-Yes", "alpha_en")
    assert r.returncode == 1 and "refused before planning" in r.stdout   # J has no tools store: preflight refuses
    assert not on_i(drives, "alpha_en")
    r = drives.ps("torch.ps1", "tools", "fetch")
    assert r.returncode == 0, r.stdout + r.stderr
    r = drives.ps("torch.ps1", "seed")
    assert r.returncode == 0 and "before/after" in r.stdout, r.stdout + r.stderr
    r = drives.ps("torch.ps1", "tools", "status", "-Verify")
    assert r.returncode == 0 and re.search(r"tesseract\s+ok", r.stdout), r.stdout
    r = drives.ps("torch.ps1", "clone", "-To", i, "-Yes", "alpha_en")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (i / "apps/_offline/manifest.json").is_file() and (i / "apps/tesseract/tesseract.exe").is_file()
    assert "carry:" in r.stdout
    r = drives.ps("torch.ps1", "tools", "status", "-Drive", i)
    assert r.returncode == 0, r.stdout
    k.man["tools"]["kiwix-tools"]["version"] = "3.8.2"
    k.write(man)
    r = drives.ps("torch.ps1", "tools", "update", "-Plan")
    assert r.returncode == 0 and "kiwix-tools" in r.stdout and "no OCR'd article goes stale" in r.stdout
    r = drives.ps("torch.ps1", "tools", "update", stdin="n\n")
    assert "cancelled; nothing changed" in r.stdout
    assert json.loads((j / "apps/kiwix-tools/.torch-tool.json").read_text())["version"] == "3.8.1"
    r = drives.ps("torch.ps1", "tools", "update", stdin="y\n")
    assert r.returncode == 0 and "before/after" in r.stdout, r.stdout + r.stderr
    assert json.loads((j / "apps/kiwix-tools/.torch-tool.json").read_text())["version"] == "3.8.2"
    r = drives.ps("torch.ps1", "tools", "rollback", "kiwix-tools")
    assert r.returncode == 0 and json.loads((j / "apps/kiwix-tools/.torch-tool.json").read_text())["version"] == "3.8.1"
    assert drives.ps("torch.ps1", "tools", "bogus").returncode == 2


def test_clone_refuses_in_preflight_without_a_tools_store(drives):
    """CoS review: with no apps\\_offline store, `torch clone` (without -NoTools) refuses before
    the plan, any copy or any verify; the chain's -SeedTarget refuses at step 0 the same way."""
    before = sorted(str(p) for p in drives.i.root.rglob("*"))
    r = drives.ps("torch.ps1", "clone", "-To", drives.i.root, "-Yes", "alpha_en")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "refused before planning" in r.stdout and "-NoTools" in r.stdout
    assert "no complete tools store" in r.stdout + r.stderr
    assert "copy" not in r.stdout.split("refused before planning")[0].lower().replace("carry --check", "")
    assert "deep verify" not in r.stdout and "RUN" not in r.stdout
    assert sorted(str(p) for p in drives.i.root.rglob("*")) == before        # nothing written on I:
    assert not list((drives.j.root / "run" / "logs" / "index").glob("*-clone.log")) if (drives.j.root / "run" / "logs" / "index").is_dir() else True
    r, st, log = drives.chain("seedpre", "-Update", "alpha_en", "-CloneTo", drives.i.root, "-ExpectCopy", "alpha_en",
                              "-SeedTarget")
    assert r.returncode == 1 and st["step"] == "0-jobs" and "-SeedTarget: no complete drive-tools store" in st["message"]
    assert "RUN index update" not in log and "3-update" not in st["exit_codes"]
    assert sorted(str(p) for p in drives.i.root.rglob("*")) == before


def test_python_and_tool_resolution_is_drive_first():
    lib = (REPO / "scripts/lib/drive-tools.ps1").read_text(encoding="utf-8")
    body = lib[lib.index("if ($env:PROMETHEUS_PYTHON)"):]
    order = [body.index(x) for x in ("$env:PROMETHEUS_PYTHON", "apps\\python\\python.exe", "run\\venv-index", "Get-Command $n")]
    assert order == sorted(order)
    assert lib.count("Write-Warning") >= 3                                 # never a silent fallback
    for f in ("torch.ps1", "index.ps1", "torch-chain.ps1"):
        src = (REPO / "scripts" / f).read_text(encoding="utf-8")
        assert "lib\\drive-tools.ps1" in src and "Get-PrometheusPython" in src, f
        assert "venv-index\\Scripts\\python.exe" not in src, f        # only through the shared helper
    torch = (REPO / "scripts/torch.ps1").read_text(encoding="utf-8")
    assert torch.index("apps\\kiwix-tools") < torch.index("apps\\windows-x86_64")


def test_chain_seed_target_carries_and_seeds_the_tools(drives, monkeypatch, tmp_path):
    from test_tools import Kit
    k = Kit(tmp_path / "kit")
    monkeypatch.setenv("PROMETHEUS_TOOLS_MANIFEST", str(k.write(tmp_path / "manifest.json")))
    k.stock(drives.j.root)
    r, st, log = drives.chain("seed", "-Update", "alpha_en", "-CloneTo", drives.i.root, "-ExpectCopy", "*",
                              "-NoVerify", "-SeedTarget")
    assert r.returncode == 0 and st["state"] == "finished-ok", r.stdout + r.stderr + log
    assert st["exit_codes"]["10-seed-target"] == 0 and "RUN tools carry" in log and "RUN tools seed" in log
    assert (drives.i.root / "apps/python/python.exe").is_file()


def test_tools_runner_is_unpacked_from_the_pinned_zip_only(tmp_path):
    """Windows runs `torch tools` with apps\\_runner, a bare copy of the pinned embeddable Python
    (so apps\\python can be swapped). The unpack step is OS-neutral; check it here."""
    from test_tools import Kit
    k = Kit(tmp_path / "kit")
    a = [x for x in k.man["tools"]["python"]["artifacts"] if x["file"] == "python-embed.zip"][0]
    zip_, runner = k.store / "python-embed.zip", tmp_path / "apps" / "_runner"
    lib = REPO / "scripts/lib/drive-tools.ps1"
    ps = lambda sha: subprocess.run([PWSH, "-NoProfile", "-Command",                            # noqa: E731
                                     f". '{lib}'; Install-ToolsRunner '{zip_}' '{sha}' '{runner}'"],
                                    capture_output=True, text=True, timeout=120)
    r = ps("0" * 64)
    assert r.returncode != 0 and "is not the pinned" in (r.stdout + r.stderr) and not runner.exists()
    r = ps(a["sha256"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert (runner / "python310._pth").read_bytes() == b"python310.zip\r\n.\r\n..\\..\\scripts\r\n"
    assert (runner / ".runner-sha256").read_text() == a["sha256"] and (runner / "python.exe").is_file()
