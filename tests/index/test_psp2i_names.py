"""psp2i lessons 1 and 2 applied to names: a log line with a character the console code page lacks
must not crash a run, and names that differ only by case (one folder/file on NTFS/exFAT, the J:
and I: drives) are caught instead of overwriting each other. The tests simulate the case-insensitive
drive on this case-sensitive box by creating the two differently-cased names side by side."""
import io
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import Env, page_html

from prometheus_index import config, fsutil
from prometheus_index.clone import Options, build_plan
from prometheus_index.engine import Log, Run

REPO = Path(__file__).resolve().parents[2]
TITLE = "Tradici\u00f3n \u65e5\u672c\u8a9e"          # o-acute fits cp1252, the CJK part does not


class Cp1252Pipe(io.TextIOWrapper):
    """What stdout is when Windows pipes a console program: a legacy code page."""

    def __init__(self):
        self.raw_bytes = io.BytesIO()
        super().__init__(self.raw_bytes, encoding="cp1252", write_through=True)


# -- lesson 1: encoding ----------------------------------------------------------------------
def test_log_line_with_unencodable_characters_does_not_raise(monkeypatch):
    pipe = Cp1252Pipe()
    monkeypatch.setattr(sys, "stdout", pipe)
    with pytest.raises(UnicodeEncodeError):               # the failure this guards against
        print(TITLE, file=pipe)
    Log(None, echo=True).info(f"OCR {TITLE}")             # used to kill the job
    out = pipe.raw_bytes.getvalue().decode("cp1252")
    assert "OCR Tradici\u00f3n" in out and "\\u65e5" in out


def test_safe_streams_makes_stdout_and_stderr_tolerant(monkeypatch):
    out, err = Cp1252Pipe(), Cp1252Pipe()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    fsutil.safe_streams()
    print(TITLE)
    print(TITLE, file=sys.stderr)
    assert "\\u65e5" in out.raw_bytes.getvalue().decode("cp1252") and "\\u65e5" in err.raw_bytes.getvalue().decode("cp1252")


def test_the_cli_survives_a_cp1252_pipe_end_to_end(tmp_path):
    env = Env(tmp_path / "J")
    name = "demo_en_2026-01.zim"
    env.zim(name=name, pages={"A/" + TITLE: page_html("x")})
    (env.root / "scripts").mkdir()
    shutil.copytree(REPO / "scripts" / "prometheus_index", env.root / "scripts" / "prometheus_index",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (env.root / "config").mkdir()
    r = subprocess.run([sys.executable, "-m", "prometheus_index", "status"], cwd=env.root / "scripts",
                       env={"PYTHONPATH": str(env.root / "scripts"), "PYTHONIOENCODING": "cp1252", "PATH": "/usr/bin"},
                       capture_output=True, timeout=120)
    assert r.returncode in (0, 1), r.stderr.decode("cp1252", "replace")
    assert b"UnicodeEncodeError" not in r.stderr


# -- lesson 2: case collisions -----------------------------------------------------------------
def test_discover_marks_ids_that_differ_only_by_case(tmp_path):
    env = Env(tmp_path / "J")
    a = env.zim(name="Alpha_en_2026-01.zim")
    shutil.copy2(a.zim, env.root / "library" / "alpha_en_2026-01.zim")
    srcs = {s.zim.name: s for s in config.discover_sources([env.root], allow_unverified=True)}
    assert srcs["Alpha_en_2026-01.zim"].reason == ""                    # the first (by name) stays eligible
    r = srcs["alpha_en_2026-01.zim"].reason
    assert r.startswith("case-collision with Alpha_en_2026-01.zim") and "NTFS/exFAT" in r


def test_discover_leaves_distinct_ids_alone(tmp_path):
    env = Env(tmp_path / "J")
    a = env.zim(name="alpha_en_2026-01.zim")
    shutil.copy2(a.zim, env.root / "library" / "bravo_en_2026-01.zim")
    assert all(not s.reason for s in config.discover_sources([env.root], allow_unverified=True))


def clone_env(tmp_path):
    j, i = Env(tmp_path / "J"), Env(tmp_path / "I")
    s = j.zim(name="alpha_en_2026-01.zim")
    assert Run(s, "build", j.emb, j.settings, Log(None, echo=False)).execute()["status"] == "ok"
    return j, i, s


def plan(j, i):
    return build_plan(Options(j.root, i.root, headroom_bytes=0, with_content=True), Log(None, echo=False), j.settings)


def test_clone_plan_refuses_a_target_zim_that_differs_only_by_case(tmp_path):
    j, i, s = clone_env(tmp_path)
    shutil.copy2(s.zim, i.root / "library" / "Alpha_en_2026-01.zim")     # exFAT: same file as alpha_...
    it = {x.id: x for x in plan(j, i).items}["alpha_en"]
    assert it.action == "skip" and it.reason.startswith("case-collision: target has Alpha_en_2026-01.zim")


def test_clone_plan_refuses_a_target_index_folder_that_differs_only_by_case(tmp_path):
    j, i, s = clone_env(tmp_path)
    (i.root / "index" / "Alpha_en").mkdir(parents=True)
    it = {x.id: x for x in plan(j, i).items}["alpha_en"]
    assert it.action == "skip" and "index folder Alpha_en" in it.reason


def test_clone_plan_without_a_collision_still_copies(tmp_path):
    j, i, s = clone_env(tmp_path)
    assert {x.id: x for x in plan(j, i).items}["alpha_en"].action == "copy"


# -- torch.ps1 Update-KiwixLibrary ----------------------------------------------------------------
PWSH = shutil.which("pwsh")


def library_fn() -> str:
    src = (REPO / "scripts" / "torch.ps1").read_text(encoding="utf-8")
    m = re.search(r"^function Update-KiwixLibrary.*?(?=^function Invoke-Kiwix)", src, re.S | re.M)
    return m.group(0)


@pytest.fixture
def lib(tmp_path):
    drive = tmp_path / "J"
    (drive / "library").mkdir(parents=True)
    manage = tmp_path / "fake-manage.sh"
    manage.write_text('#!/bin/sh\ncase "$3" in *bad*) exit 3;; esac\necho "$3" >> "$1"\n')
    manage.chmod(0o755)
    return drive, manage


def run_lib(drive, manage):
    script = library_fn() + f"\n$xml = Update-KiwixLibrary '{drive}' @{{ Manage = '{manage}' }}\n'XML=' + $xml\n"
    r = subprocess.run([PWSH, "-NoProfile", "-Command", script], capture_output=True, text=True, timeout=120)
    r.stderr = r.stdout + r.stderr          # Write-Warning lands on stdout under -Command; one stream to assert on
    return r


@pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
def test_library_stamp_is_written_only_when_every_zim_was_added(lib):
    drive, manage = lib
    (drive / "library" / "good.zim").write_bytes(b"x")
    (drive / "library" / "bad.zim").write_bytes(b"x")
    stamp = drive / "run/kiwix/library.stamp"
    r = run_lib(drive, manage)
    assert "could not add bad.zim" in r.stderr and "missing 1 ZIM" in r.stderr, r.stdout + r.stderr
    assert not stamp.exists()                                           # not "current": retried next start
    r = run_lib(drive, manage)
    assert "building library.xml" in r.stdout                           # rebuilt, not skipped as current
    (drive / "library" / "bad.zim").unlink()
    r = run_lib(drive, manage)
    assert stamp.exists() and "building library.xml from 1 ZIMs" in r.stdout
    assert "library.xml is current" in run_lib(drive, manage).stdout


@pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
def test_library_warns_about_non_ascii_names_and_case_only_duplicates(lib):
    drive, manage = lib
    (drive / "library" / "Tradici\u00f3n.zim").write_bytes(b"x")
    (drive / "library" / "Tech.zim").write_bytes(b"x")
    (drive / "library" / "tech.zim").write_bytes(b"x")
    r = run_lib(drive, manage)
    assert "non-ASCII" in r.stderr and "differ only by case" in r.stderr, r.stderr
