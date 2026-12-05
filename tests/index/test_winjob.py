"""Windows Job Object (KILL_ON_JOB_CLOSE) and stale-PID process-name check.

The job-object path is ctypes + kernel32, used only on Windows; tests mock kernel32.
The PID-name logic lives in process-tree.ps1 and is exercised with pwsh when available.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from prometheus_index import winjob

REPO = Path(__file__).resolve().parents[2]
PWSH = shutil.which("pwsh")
LIBP = REPO / "scripts/lib/process-tree.ps1"


class FakeKernel32:
    """Stands in for kernel32: records Job Object calls and LimitFlags."""

    def __init__(self, create_ok=True, setinfo_ok=True, assign_ok=True):
        self.create_ok, self.setinfo_ok, self.assign_ok = create_ok, setinfo_ok, assign_ok
        self.calls = []
        self.limit_flags = None
        self.job = 0xBEEF
        self.current = 0xFFFFFFFFFFFFFFFF
        self.closed = []

    def CreateJobObjectW(self, sa, name):
        self.calls.append(("create", sa, name))
        return self.job if self.create_ok else 0

    def SetInformationJobObject(self, h, info_class, info_ptr, length):
        self.calls.append(("setinfo", h, info_class, length))
        obj = getattr(info_ptr, "_obj", None)
        if obj is not None:
            self.limit_flags = obj.BasicLimitInformation.LimitFlags
        return 1 if self.setinfo_ok else 0

    def AssignProcessToJobObject(self, job, proc):
        self.calls.append(("assign", job, proc))
        return 1 if self.assign_ok else 0

    def GetCurrentProcess(self):
        return self.current

    def CloseHandle(self, h):
        self.closed.append(h)
        return 1


@pytest.fixture(autouse=True)
def _reset_job():
    winjob._JOB = None
    yield
    winjob._JOB = None


def test_attach_is_noop_off_windows():
    k = FakeKernel32()
    assert winjob.attach(k32=k, platform="posix") is None
    assert winjob.attach(platform="posix") is None
    assert k.calls == []


def test_attach_creates_a_job_with_kill_on_close():
    k = FakeKernel32()
    h = winjob.attach(k32=k, platform="nt")
    assert h == k.job
    assert k.calls[0][0] == "create"
    assert any(c[0] == "setinfo" and c[2] == winjob.JobObjectExtendedLimitInformation for c in k.calls)
    assert k.limit_flags == winjob.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE == 0x2000
    assert ("assign", k.job, k.current) in k.calls
    assert k.closed == []                        # handle stays open until process exit
    assert winjob.attach(k32=k, platform="nt") is h   # idempotent


def test_attach_failure_does_not_raise_on_the_real_path(monkeypatch):
    def boom():
        raise OSError("kernel32 not found")
    monkeypatch.setattr(winjob, "_kernel32", boom)
    assert winjob.attach(platform="nt") is None


def test_cli_run_and_tools_main_call_attach():
    for rel, fn in (("scripts/prometheus_index/cli.py", "def run("),
                    ("scripts/prometheus_index/tools.py", "def main(")):
        src = (REPO / rel).read_text(encoding="utf-8")
        body = src[src.index(fn):]
        assert "winjob.attach()" in body[:600], rel


def _pwsh(script):
    return subprocess.run([PWSH, "-NoProfile", "-Command", script], capture_output=True, text=True, timeout=60)


@pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
def test_pid_image_matches_sleep_and_rejects_a_wrong_name():
    r = _pwsh(f"""
. '{LIBP}'
$p = Start-Process -FilePath sleep -ArgumentList 60 -PassThru
try {{
  $ok = Test-PidImage -ProcId $p.Id -Expected @('sleep')
  $bad = Test-PidImage -ProcId $p.Id -Expected @('kiwix-serve')
  $llama = Test-PidImage -ProcId $p.Id -Expected @('llamafile')
  "ok=$ok bad=$bad llama=$llama name=$($p.ProcessName)"
  Confirm-PidImage -ProcId $p.Id -Name 'kiwix-serve' | Out-Null
}} finally {{
  Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
}}
""")
    line = [ln for ln in r.stdout.splitlines() if ln.startswith("ok=")]
    assert line and "ok=True" in line[0] and "bad=False" in line[0] and "llama=False" in line[0], r.stdout + r.stderr
    assert "not kiwix-serve" in (r.stderr + r.stdout) and "PID was reused" in (r.stderr + r.stdout)


@pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
def test_stop_from_pidfile_skips_a_reused_pid():
    """A pidfile pointing at sleep, stopped as kiwix-serve, must not kill sleep."""
    # Do not source torch.ps1 (it is a front door). Inline Stop-FromPidFile the same way
    # the script defines it, on top of process-tree.ps1.
    r = _pwsh(f"""
$ErrorActionPreference = 'Stop'
. '{LIBP}'
function Get-PidFromFile([string]$File) {{
    if (-not (Test-Path -LiteralPath $File)) {{ return $null }}
    $raw = (Get-Content -LiteralPath $File -Raw).Trim()
    if (-not $raw) {{ return $null }}
    $p = Get-Process -Id ([int]$raw) -ErrorAction SilentlyContinue
    if ($p) {{ return [int]$raw }}
    return $null
}}
function Stop-FromPidFile([string]$Name, [string]$File, [string[]]$Image = @()) {{
    $procId = Get-PidFromFile $File
    if (-not $procId) {{ Write-Host "${{Name}}: not running"; return }}
    if (-not (Confirm-PidImage -ProcId $procId -Name $Name -Image $Image)) {{
        if (Test-Path -LiteralPath $File) {{ Remove-Item -LiteralPath $File -Force }}
        if (Get-Process -Id $procId -ErrorAction SilentlyContinue) {{
            Write-Host "${{Name}}: stale PID $procId is not ${{Name}}; PID file removed, process left alone"
        }}
        return
    }}
    Stop-ProcessTree $procId
}}
$dir = Join-Path ([IO.Path]::GetTempPath()) ("prometheus-stale-pid-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force $dir | Out-Null
$pidFile = Join-Path $dir 'kiwix-serve.pid'
$p = Start-Process -FilePath sleep -ArgumentList 60 -PassThru
Set-Content -LiteralPath $pidFile -Value $p.Id
try {{
  Stop-FromPidFile 'kiwix-serve' $pidFile
  $alive = [bool](Get-Process -Id $p.Id -ErrorAction SilentlyContinue)
  $goneFile = -not (Test-Path -LiteralPath $pidFile)
  "alive=$alive goneFile=$goneFile"
}} finally {{
  Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
  Remove-Item -Recurse -Force $dir -ErrorAction SilentlyContinue
}}
""")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "alive=True" in r.stdout and "goneFile=True" in r.stdout, r.stdout + r.stderr
    assert "not kiwix-serve" in (r.stderr + r.stdout)


def test_stop_paths_check_the_image_before_taskkill():
    for f, fn in (("scripts/torch.ps1", "function Stop-FromPidFile"),
                  ("scripts/lib/prometheus.ps1", "function Stop-PrometheusPid")):
        src = (REPO / f).read_text(encoding="utf-8")
        body = src[src.index(fn):]
        body = body[:body.index("\n}\n")]
        assert "Confirm-PidImage" in body, f
        assert body.index("Confirm-PidImage") < body.index("Stop-ProcessTree"), f
        assert "Stop-Process " not in body, f
    # shared helper lives next to Stop-ProcessTree
    shared = LIBP.read_text(encoding="utf-8")
    assert "function Confirm-PidImage" in shared and "function Test-PidImage" in shared
    LIBP.read_bytes().decode("ascii")
    for rel in ("scripts/torch.ps1", "scripts/lib/prometheus.ps1", "scripts/prometheus_index/winjob.py"):
        (REPO / rel).read_bytes().decode("ascii")


@pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
def test_process_tree_and_windows_checks_parse_on_pwsh():
    files = [
        LIBP,
        REPO / "scripts/torch.ps1",
        REPO / "scripts/lib/prometheus.ps1",
    ]
    for f in files:
        r = _pwsh(
            "$e = $null; $t = $null; "
            "[void][System.Management.Automation.Language.Parser]::ParseFile("
            f"'{f}', [ref]$t, [ref]$e); "
            "if ($e) { $e | ForEach-Object { $_.ToString() } } else { 'PARSE_OK' }"
        )
        assert r.returncode == 0, f.name + r.stderr
        assert "PARSE_OK" in r.stdout, f.name + r.stdout + r.stderr


def test_extended_limit_information_is_144_bytes_on_x64():
    """Windows x64 ABI: JOBOBJECT_EXTENDED_LIMIT_INFORMATION is 144 bytes. DWORD fields
    must be c_uint32 so this is true on Linux LP64 too (wintypes.DWORD is 8 bytes there)."""
    import ctypes
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        pytest.skip("x64 only")
    _, ext = winjob._structs()
    assert ctypes.sizeof(ext) == 144


@pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
def test_rag_pid_accepts_drive_python_and_rag_command_line_and_skips_unreadable():
    """Confirm-PidImage for RAG: drive apps/python/python.exe, or a command line containing
    prometheus_index.rag. If path and command line cannot be read, skip (do not kill)."""
    r = _pwsh(f"""
$ErrorActionPreference = 'Stop'
. '{LIBP}'
$root = Join-Path ([IO.Path]::GetTempPath()) ("prometheus-stale-pid-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force (Join-Path $root 'apps/python') | Out-Null
$drivePy = Join-Path $root 'apps/python/python.exe'
Set-Content -LiteralPath $drivePy -Value 'fake'
$p = Start-Process -FilePath sleep -ArgumentList 60 -PassThru
try {{
  function Get-PidCommandInfo([int]$ProcId) {{
    return @{{ Path = $drivePy; CommandLine = '' }}
  }}
  $drive = Confirm-PidImage -ProcId $p.Id -Name 'RAG' -Root $root

  function Get-PidCommandInfo([int]$ProcId) {{
    return @{{ Path = '/usr/bin/python3'; CommandLine = 'python -m prometheus_index.rag --host 127.0.0.1' }}
  }}
  $cmd = Confirm-PidImage -ProcId $p.Id -Name 'RAG' -Root $root

  function Get-PidCommandInfo([int]$ProcId) {{ return $null }}
  $unread = Confirm-PidImage -ProcId $p.Id -Name 'RAG' -Root $root

  function Get-PidCommandInfo([int]$ProcId) {{
    return @{{ Path = '/usr/bin/python3'; CommandLine = 'python -m http.server' }}
  }}
  $other = Confirm-PidImage -ProcId $p.Id -Name 'RAG' -Root $root

  $alive = [bool](Get-Process -Id $p.Id -ErrorAction SilentlyContinue)
  "drive=$drive cmd=$cmd unread=$unread other=$other alive=$alive"
}} finally {{
  Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
  Remove-Item -Recurse -Force $root -ErrorAction SilentlyContinue
}}
""")
    assert r.returncode == 0, r.stdout + r.stderr
    line = [ln for ln in r.stdout.splitlines() if ln.startswith("drive=")]
    assert line and line[0] == "drive=True cmd=True unread=False other=False alive=True", r.stdout + r.stderr
    assert "cannot read image path or command line" in (r.stderr + r.stdout)
    assert "not the drive python or prometheus_index.rag" in (r.stderr + r.stdout)
