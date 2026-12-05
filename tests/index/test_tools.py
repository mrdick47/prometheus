"""Drive tools (torch seed / torch tools): pinned manifest, offline seed, hash checks, staged
update with .prev and rollback, busy refusal, carry to another drive, OCR staleness.
Uses a small synthetic manifest (zip / wheel / embeddable-Python shaped artifacts) plus checks of
the real scripts/prometheus_index/tools-manifest.json. No network: fetch uses file:// URLs."""
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from prometheus_index import ocr, ocrid, tools

REPO = Path(__file__).resolve().parents[2]
REAL = json.loads((REPO / "scripts/prometheus_index/tools-manifest.json").read_text(encoding="utf-8"))


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def zbytes(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for k, v in files.items():
            z.writestr(k, v)
    return buf.getvalue()


class Kit:
    """A synthetic manifest whose artifacts live in <base>/store (file:// URLs)."""

    def __init__(self, base: Path, tess_version="5.4.0.20240606", eng=b"ENG-DATA-1", kx=b"serve-v1"):
        self.store = base / "store"
        self.store.mkdir(parents=True, exist_ok=True)
        tz = zbytes({"tesseract.exe": b"TESS " + tess_version.encode(), "tessdata/eng.traineddata": eng,
                     "tessdata/configs/txt": b"tessedit_create_txt 1", "doc/unused.html": b"x"})
        kz = zbytes({"kiwix-serve.exe": kx, "kiwix-manage.exe": b"manage"})
        rt = zbytes({"rt.data/data/msvcp140.dll": b"MSVCP"})
        whl = zbytes({"demo/__init__.py": b"VALUE = 1\n", "demo-1.0.dist-info/METADATA": b"Name: demo\nVersion: 1.0\n",
                      "demo-1.0.dist-info/RECORD": b"", "demo-1.0.data/data/demo.dll": b"DLL",
                      "demo-1.0.data/scripts/demo-cli": b"#!python"})
        emb = zbytes({"python.exe": b"PYEXE", "python310._pth": b"python310.zip\r\n.\r\n", "python310.zip": b"PK"})
        arts = {f"tess-{tess_version}.zip": tz, "kiwix.zip": kz, "rt.whl": rt, "demo-1.0-py3-none-any.whl": whl,
                "python-embed.zip": emb}
        for k, v in arts.items():
            (self.store / k).write_bytes(v)
        A = lambda name, **kw: {"file": name, "url": (self.store / name).as_uri(), "sha256": sha(arts[name]),  # noqa: E731
                                "size": len(arts[name]), **kw}
        self.man = {"format": 1, "tools": {
            "tesseract": {"version": tess_version, "dir": "apps/tesseract", "exe": "tesseract.exe",
                          "artifacts": [A(f"tess-{tess_version}.zip")],
                          "install": {"kind": "zip", "from": f"tess-{tess_version}.zip"},
                          "files": {"tesseract.exe": sha(b"TESS " + tess_version.encode()),
                                    "tessdata/eng.traineddata": sha(eng), "tessdata/configs/txt": sha(b"tessedit_create_txt 1")}},
            "kiwix-tools": {"version": "3.8.1", "dir": "apps/kiwix-tools", "exe": "kiwix-serve.exe",
                            "artifacts": [A("kiwix.zip"), A("rt.whl")],
                            "install": {"kind": "zip", "from": "kiwix.zip",
                                        "extra": [{"from": "rt.whl", "members": {"msvcp140.dll": "rt.data/data/msvcp140.dll"}}]},
                            "files": {"kiwix-serve.exe": sha(kx), "kiwix-manage.exe": sha(b"manage"), "msvcp140.dll": sha(b"MSVCP")}},
            "python": {"version": "3.10.11", "dir": "apps/python", "exe": "python.exe",
                       "artifacts": [A("python-embed.zip"), A("demo-1.0-py3-none-any.whl", wheel=True)],
                       "install": {"kind": "python-embed", "from": "python-embed.zip",
                                   "pth": ["python310.zip", ".", "Lib\\site-packages", "..\\..\\scripts", "import site"]},
                       "files": {"python.exe": sha(b"PYEXE")}},
        }}

    def write(self, path: Path) -> Path:
        path.write_text(json.dumps(self.man), encoding="utf-8")
        return path

    def stock(self, drive: Path, only=None):
        """Put the artifacts in <drive>/apps/_offline (what fetch or carry would do)."""
        for t, e in self.man["tools"].items():
            if only and t not in only:
                continue
            for a in e["artifacts"]:
                d = drive / "apps/_offline" / t / a["file"]
                d.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.store / a["file"], d)


def run(drive: Path, man: Path, *args, stdin=""):
    env = dict(os.environ, PROMETHEUS_TOOLS_MANIFEST=str(man), PYTHONPATH=str(REPO / "scripts"))
    return subprocess.run([sys.executable, "-m", "prometheus_index.tools", *args, "--drive", str(drive)],
                          capture_output=True, text=True, env=env, input=stdin, timeout=120)


@pytest.fixture
def kit(tmp_path):
    k = Kit(tmp_path)
    drive = tmp_path / "J"
    drive.mkdir()
    return k, drive, k.write(tmp_path / "manifest.json")


# -- the real manifest -----------------------------------------------------------
def test_real_manifest_pins_everything():
    t = REAL["tools"]
    assert REAL["format"] == 1 and list(t) == ["7zip", "tesseract", "kiwix-tools", "python"]
    for name, e in t.items():
        assert e["dir"].startswith("apps/") and e["exe"] in e["files"] or name == "python"
        for a in e["artifacts"]:
            assert re.fullmatch(r"[0-9a-f]{64}", a["sha256"]) and a["size"] > 0, a
            assert a["url"].startswith("https://") and a["url"].endswith(a["file"]), a
        for f, h in e["files"].items():
            assert re.fullmatch(r"[0-9a-f]{64}", h) and ".." not in f, (name, f)
    tess = t["tesseract"]
    assert tess["install"]["kind"] == "7z" and re.fullmatch(r"\d+\.\d+\.\d+\.\d+", tess["version"])
    assert {"tesseract.exe", "libtesseract-5.dll", "tessdata/eng.traineddata", "tessdata/configs/txt"} <= set(tess["files"])
    assert "tessdata/osd.traineddata" not in tess["files"]     # default page segmentation: no OSD
    assert t["kiwix-tools"]["dir"] == "apps/kiwix-tools"        # not apps/windows-x86_64 (may hold other things)
    assert {"msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll"} <= set(t["kiwix-tools"]["files"])
    py = t["python"]
    assert py["install"]["pth"][3] == "..\\..\\scripts" and "msvcp140.dll" in py["files"]


def test_real_manifest_wheels_cover_requirements_and_match_ocr_pins():
    wheels = tools.identity_view(tools.pinned_packages(REAL))   # onnxruntime-gpu counts as onnxruntime
    req = (REPO / "scripts/prometheus_index/requirements.txt").read_text()
    for line in req.splitlines():
        m = re.match(r"([A-Za-z0-9_.-]+)\s*>=\s*([\d.]+)", line)
        if m:
            name = m.group(1).lower()
            assert name in wheels, name
            assert tuple(map(int, wheels[name].split(".")[:2])) >= tuple(map(int, m.group(2).split(".")[:2])), name
    ocr_req = (REPO / "scripts/prometheus_index/requirements-ocr.txt").read_text()
    hashes = set(re.findall(r"sha256:([0-9a-f]{64})", ocr_req))
    for name, ver in re.findall(r"^([a-z0-9-]+)==([\d.]+)", ocr_req, re.M):
        assert wheels[name] == ver, (name, wheels[name], ver)
        a = [a for a in REAL["tools"]["python"]["artifacts"] if a.get("wheel") and a["file"].lower().startswith(name + "-")][0]
        assert a["sha256"] in hashes, name        # the very file requirements-ocr.txt allows
    assert all("win_amd64" in a["file"] or "none-any" in a["file"] for a in REAL["tools"]["python"]["artifacts"] if a.get("wheel"))
    assert "pyreadline3" in wheels                # Windows-only dependency (resolved on Windows)


def test_tools_module_is_standard_library_only():
    """torch.ps1 runs it with a bare embeddable Python (no numpy) before anything is installed."""
    code = ("import sys, builtins; real = builtins.__import__\n"
            "def guard(n, *a, **k):\n"
            "    if n.split('.')[0] in ('numpy', 'libzim', 'onnxruntime', 'tokenizers', 'pypdf', 'PIL'): raise ImportError(n)\n"
            "    return real(n, *a, **k)\n"
            "builtins.__import__ = guard\n"
            "import prometheus_index.tools as t; print(t.pinned_engine(t.load_manifest(), 300, 'eng'))")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       env=dict(os.environ, PYTHONPATH=str(REPO / "scripts")))
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip().startswith("ocr-tesseract-v1-pdfium-r300-eng-t5.4.0.20240606-d")


# -- seed / status ----------------------------------------------------------------
def test_seed_refuses_without_offline_artifacts_then_installs_offline(kit):
    k, drive, man = kit
    r = run(drive, man, "seed")
    assert r.returncode == 1 and "missing" in r.stdout and not (drive / "apps/tesseract").exists()
    k.stock(drive)
    r = run(drive, man, "seed")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "before/after" in r.stdout and "5.4.0.20240606" in r.stdout
    assert (drive / "apps/tesseract/tessdata/eng.traineddata").read_bytes() == b"ENG-DATA-1"
    assert not (drive / "apps/tesseract/doc").exists()          # only the pinned files are kept
    assert (drive / "apps/kiwix-tools/msvcp140.dll").read_bytes() == b"MSVCP"
    py = drive / "apps/python"
    assert (py / "python310._pth").read_bytes() == b"python310.zip\r\n.\r\nLib\\site-packages\r\n..\\..\\scripts\r\nimport site\r\n"
    assert (py / "Lib/site-packages/demo/__init__.py").is_file() and (py / "demo.dll").read_bytes() == b"DLL"
    assert (py / "Lib/site-packages/demo-1.0.dist-info/INSTALLER").read_bytes() == b"prometheus-torch-tools\n"
    assert not list(py.rglob("demo-cli"))
    rec = json.loads((drive / "apps/tesseract/.torch-tool.json").read_text())
    assert rec["version"] == "5.4.0.20240606" and rec["tessdata"]["eng"] == sha(b"ENG-DATA-1")
    assert (drive / "apps/_offline/manifest.json").is_file()
    assert run(drive, man, "status", "--verify").returncode == 0
    assert "nothing to do" in run(drive, man, "seed").stdout
    (drive / "apps/tesseract/tesseract.exe").write_bytes(b"tampered")
    r = run(drive, man, "status", "--verify")
    assert r.returncode == 1 and "modified" in r.stdout
    assert run(drive, man, "resolve", "kiwix-tools").stdout.strip().endswith("kiwix-serve.exe")


def test_bad_artifact_hash_is_refused_and_nothing_swapped(kit):
    k, drive, man = kit
    k.stock(drive)
    p = drive / "apps/_offline/tesseract/tess-5.4.0.20240606.zip"
    b = bytearray(p.read_bytes())
    b[0] ^= 1
    p.write_bytes(bytes(b))
    r = run(drive, man, "seed", "tesseract")
    assert r.returncode == 1 and "sha256" in r.stdout and not (drive / "apps/tesseract").exists()


def test_staged_file_not_matching_manifest_is_not_swapped_in(kit, tmp_path):
    k, drive, man = kit
    k.stock(drive)
    assert run(drive, man, "seed").returncode == 0
    k.man["tools"]["kiwix-tools"]["files"]["kiwix-serve.exe"] = "0" * 64
    k.man["tools"]["kiwix-tools"]["version"] = "3.8.2"
    k.write(man)
    r = run(drive, man, "update", "--yes")
    assert r.returncode == 1 and "does not verify" in r.stderr
    assert json.loads((drive / "apps/kiwix-tools/.torch-tool.json").read_text())["version"] == "3.8.1"
    assert not (drive / "apps/kiwix-tools.prev").exists()
    assert not (drive / "apps/_staging/kiwix-tools").exists()


# -- fetch ----------------------------------------------------------------------
def test_fetch_downloads_pinned_files_and_refuses_a_wrong_hash(kit):
    k, drive, man = kit
    r = run(drive, man, "fetch")
    assert r.returncode == 0, r.stderr
    assert not tools.missing_artifacts(drive, k.man, list(k.man["tools"]))
    (k.store / "kiwix.zip").write_bytes(b"evil")
    (drive / "apps/_offline/kiwix-tools/kiwix.zip").unlink()
    r = run(drive, man, "fetch", "kiwix-tools")
    assert r.returncode == 1 and "not kept" in r.stderr
    assert not (drive / "apps/_offline/kiwix-tools/kiwix.zip").exists()
    assert not list((drive / "apps/_offline/kiwix-tools").glob("*.part"))


# -- update / rollback / busy / OCR staleness -------------------------------------
def ocr_db(drive: Path, source: str, engines: list[str]):
    d = drive / "index" / source
    d.mkdir(parents=True)
    con = sqlite3.connect(d / "state.db")
    con.execute("CREATE TABLE ocr_text(path TEXT PRIMARY KEY, hash TEXT NOT NULL, engine TEXT, pages INTEGER, text BLOB, created REAL)")
    con.executemany("INSERT INTO ocr_text VALUES (?,?,?,?,?,?)", [(f"p{i}", "h", e, 1, b"", 0) for i, e in enumerate(engines)])
    con.commit()
    con.close()


def test_update_plan_counts_stale_ocr_then_applies_keeps_prev_and_rolls_back(kit, tmp_path):
    k, drive, man = kit
    k.stock(drive)
    assert run(drive, man, "seed").returncode == 0
    old_engine = tools.pinned_engine(k.man, 300, "eng")
    ocr_db(drive, "alpha", [old_engine, old_engine, "ocr-tesseract-v1-pdfium-r300-eng"])
    # a new Tesseract with the SAME language data: the version alone changes the engine ID
    k2 = Kit(tmp_path / "k2", tess_version="5.5.1.20260101")
    k.man["tools"]["tesseract"] = k2.man["tools"]["tesseract"]
    k.write(man)
    k2.stock(drive, only=["tesseract"])
    r = run(drive, man, "update", "--plan")
    assert r.returncode == 0 and "3 of 3 OCR'd article(s) would go stale" in r.stdout, r.stdout
    assert json.loads((drive / "apps/tesseract/.torch-tool.json").read_text())["version"] == "5.4.0.20240606"
    r = run(drive, man, "update", stdin="n\n")
    assert "cancelled; nothing changed" in r.stdout
    r = run(drive, man, "update", stdin="y\n")
    assert r.returncode == 0, r.stdout + r.stderr
    assert re.search(r"tesseract\s+5\.4\.0\.20240606\s+\w{12}\s+5\.5\.1\.20260101\s+\w{12}", r.stdout)
    assert (drive / "apps/tesseract.prev/tesseract.exe").read_bytes() == b"TESS 5.4.0.20240606"
    assert "nothing to update" in run(drive, man, "update", "--plan").stdout
    r = run(drive, man, "rollback", "tesseract")
    assert r.returncode == 0 and (drive / "apps/tesseract/tesseract.exe").read_bytes() == b"TESS 5.4.0.20240606"
    assert (drive / "apps/tesseract.prev/tesseract.exe").read_bytes() == b"TESS 5.5.1.20260101"
    assert run(drive, man, "rollback", "tesseract").returncode == 0          # and forward again
    assert (drive / "apps/tesseract/tesseract.exe").read_bytes() == b"TESS 5.5.1.20260101"


def test_same_tesseract_reinstalled_makes_nothing_stale(kit, tmp_path):
    k, drive, man = kit
    k.stock(drive)
    assert run(drive, man, "seed").returncode == 0
    ocr_db(drive, "alpha", [tools.pinned_engine(k.man, 300, "eng")] * 2)
    k.man["tools"]["kiwix-tools"]["version"] = "3.8.1-b"      # some other tool changes
    k.write(man)
    r = run(drive, man, "update", "--plan")
    assert "Tesseract is not in this update; no OCR'd article goes stale" in r.stdout
    assert tools.stale_ocr(drive, tools.pinned_engine(k.man, 300, "eng")) == (0, 2)


def test_update_refuses_while_jobs_or_servers_run(kit):
    k, drive, man = kit
    k.stock(drive)
    assert run(drive, man, "seed").returncode == 0
    k.man["tools"]["kiwix-tools"]["version"] = "3.8.9"
    k.write(man)
    (drive / "run").mkdir()
    (drive / "run/kiwix-serve.pid").write_text(str(os.getpid()))
    r = run(drive, man, "update", "--yes")
    assert r.returncode == 3 and "kiwix-serve is running" in r.stdout
    (drive / "run/kiwix-serve.pid").unlink()
    (drive / "run/index-jobs").mkdir()
    (drive / "run/index-jobs/alpha.json").write_text(json.dumps({"state": "running", "mode": "ocr", "pid": os.getpid()}))
    r = run(drive, man, "update", "--yes")
    assert r.returncode == 3 and "ocr job for alpha is running" in r.stdout
    assert run(drive, man, "rollback", "kiwix-tools").returncode == 3
    (drive / "run/index-jobs/alpha.json").write_text(json.dumps({"state": "finished", "pid": os.getpid()}))
    (drive / "run/chains/c1").mkdir(parents=True)
    (drive / "run/chains/c1/launcher.pid").write_text("999999999")          # exited long ago
    assert run(drive, man, "update", "--yes").returncode == 0
    assert json.loads((drive / "apps/kiwix-tools/.torch-tool.json").read_text())["version"] == "3.8.9"


def test_carry_then_seed_the_other_drive_offline(kit, tmp_path):
    k, drive, man = kit
    k.stock(drive)
    other = tmp_path / "I"
    other.mkdir()
    r = run(drive, man, "carry", "--to", str(other))
    assert r.returncode == 0 and "copied" in r.stdout
    assert "0 artifact(s)" in run(drive, man, "carry", "--to", str(other)).stdout      # resumable / idempotent
    shutil.rmtree(k.store)                                                         # no "internet"
    assert run(other, man, "seed").returncode == 0
    assert run(other, man, "status", "--verify").returncode == 0


def test_compare_venv(kit, tmp_path):
    k, drive, man = kit
    venv = tmp_path / "venv"
    (venv / "Lib/site-packages/demo-1.0.dist-info").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = C:\\Program Files\\Python310\nversion = 3.10.11\n")
    r = run(drive, man, "compare-venv", "--venv", str(venv))
    assert r.returncode == 0 and "home = C:\\Program Files\\Python310" in r.stdout    # the base the venv needs
    assert re.search(r"demo\s+1\.0\s+1\.0", r.stdout)
    (venv / "Lib/site-packages/numpy-1.26.4.dist-info").mkdir()                    # index-relevant and not pinned
    r = run(drive, man, "compare-venv", "--venv", str(venv))
    assert r.returncode == 1 and re.search(r"numpy\s+1\.26\.4\s+-\s+<- differs", r.stdout)


@pytest.mark.skipif(not (shutil.which("7z") or shutil.which("7za")), reason="7-Zip (p7zip) not installed")
def test_7z_kind_unpacks_with_7zip_and_keeps_only_pinned_files(kit, tmp_path):
    k, drive, man = kit
    src = tmp_path / "inst"
    (src / "tessdata").mkdir(parents=True)
    (src / "tesseract.exe").write_bytes(b"T7")
    (src / "tessdata/eng.traineddata").write_bytes(b"E7")
    (src / "uninstall.exe").write_bytes(b"U")
    arc = k.store / "setup.7z"
    subprocess.run([shutil.which("7z") or shutil.which("7za"), "a", str(arc), "."], cwd=src, check=True, capture_output=True)
    b = arc.read_bytes()
    k.man["tools"] = {"tesseract": {"version": "9.9.9.1", "dir": "apps/tesseract", "exe": "tesseract.exe",
                                    "artifacts": [{"file": "setup.7z", "url": arc.as_uri(), "sha256": sha(b), "size": len(b)}],
                                    "install": {"kind": "7z", "from": "setup.7z"},
                                    "files": {"tesseract.exe": sha(b"T7"), "tessdata/eng.traineddata": sha(b"E7")}}}
    k.write(man)
    assert run(drive, man, "fetch").returncode == 0
    r = run(drive, man, "seed")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "7-Zip from PATH" in r.stderr                       # off Windows: said out loud
    assert sorted(p.name for p in (drive / "apps/tesseract").rglob("*") if p.is_file()) == \
        [".torch-tool.json", "eng.traineddata", "tesseract.exe"]


# -- OCR engine identity / Tesseract resolution -----------------------------------
def test_engine_fingerprint_and_matching():
    fp = ocrid.fingerprint("5.4.0.20240606", {"eng": "a" * 64})
    assert re.fullmatch(r"t5\.4\.0\.20240606-d[0-9a-f]{12}", fp)
    base, full = ocrid.engine_id(), ocrid.engine_id(300, "eng", fp)
    assert full == f"{base}-{fp}" and ocr.engine_id is ocrid.engine_id
    assert ocrid.engine_matches(full, full) and ocrid.engine_matches(full, base) and ocrid.engine_matches(base, base)
    assert not ocrid.engine_matches(base, full)                  # an article OCR'd before fingerprints: stale
    assert not ocrid.engine_matches(ocrid.engine_id(300, "eng", ocrid.fingerprint("5.5.0", {"eng": "a" * 64})), full)
    assert not ocrid.engine_matches(ocrid.engine_id(300, "eng+fra"), base)
    assert ocrid.fingerprint("5.4.0", {"eng": "a" * 64}) != ocrid.fingerprint("5.4.0", {"eng": "b" * 64})
    pinned = REAL["tools"]["tesseract"]
    assert tools.pinned_engine(REAL, 300, "eng") == ocrid.engine_id(
        300, "eng", ocrid.fingerprint(pinned["version"], {"eng": pinned["files"]["tessdata/eng.traineddata"]}))


def test_tesseract_resolution_order(tmp_path, monkeypatch):
    drive = tmp_path / "D"
    exe = drive / "apps/tesseract" / ("tesseract.exe" if os.name == "nt" else "tesseract")
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"x")
    monkeypatch.delenv("PROMETHEUS_TESSERACT", raising=False)
    monkeypatch.setattr(shutil, "which", lambda *_a, **_k: "/usr/bin/tesseract")
    assert ocr.locate_tesseract({}, drive) == (str(exe), "drive")                     # drive before PATH
    other = tmp_path / "t.exe"
    other.write_bytes(b"x")
    assert ocr.locate_tesseract({"tesseract_cmd": str(other)}, drive) == (str(other), "tesseract_cmd")
    assert ocr.locate_tesseract({}, tmp_path / "nodrive") == ("/usr/bin/tesseract", "PATH")


def test_real_tesseract_probe_fingerprint():
    cmd = shutil.which("tesseract")
    if not cmd:
        pytest.skip("tesseract not installed")
    p = ocr.probe_tesseract(cmd)
    assert re.fullmatch(r"\d+(\.\d+)+", p["version"]) and "eng" in p["langs"] and len(p["traineddata"]["eng"]) == 64
    assert ocr.current_engine({}, None) == ocrid.engine_id(300, "eng", ocrid.fingerprint(p["version"], p["traineddata"]))


# `tesseract --version` / `--list-langs` of the pinned UB Mannheim 5.4.0.20240606 build, verbatim
# (tesseract.exe sha256 babb405f..., unpacked by torch seed, run under wine on 2026-11-30; CRLF).
REAL_VERSION_OUTPUT = (
    "tesseract v5.4.0.20240606\r\n leptonica-1.84.1\r\n  libgif 5.2.1 : libjpeg 8d (libjpeg-turbo 3.0.1) : "
    "libpng 1.6.43 : libtiff 4.6.0 : zlib 1.3 : libwebp 1.4.0 : libopenjp2 2.5.2\r\n Found AVX512BW\r\n"
    " Found AVX512F\r\n Found AVX512VNNI\r\n Found AVX2\r\n Found AVX\r\n Found FMA\r\n Found SSE4.1\r\n"
    " Found libarchive 3.7.4 zlib/1.3.1 liblzma/5.6.1 bz2lib/1.0.8 liblz4/1.9.4 libzstd/1.5.6\r\n")
REAL_LIST_LANGS = 'List of available languages in "{tessdata}/" (1):\r\neng\r\n'


def test_run_and_manifest_stamp_the_same_engine_for_the_real_probe_format(tmp_path):
    """CoS review: a real OCR run (probe of `tesseract --version`) and `tools update --plan`
    (tools.pinned_engine from the manifest) must produce the SAME engine ID for the pinned
    build, or every OCR'd article would look stale after an update plan."""
    e = REAL["tools"]["tesseract"]
    assert e["runtime_version"] == ocrid.parse_tesseract_version(REAL_VERSION_OUTPUT) == "5.4.0.20240606"
    tessdata = tmp_path / "tessdata"
    tessdata.mkdir()
    (tessdata / "eng.traineddata").write_bytes(b"ENG")
    (tmp_path / "version.txt").write_bytes(REAL_VERSION_OUTPUT.encode())
    (tmp_path / "langs.txt").write_bytes(REAL_LIST_LANGS.format(tessdata=tessdata).encode())
    fake = tmp_path / "tesseract"
    fake.write_text(f"#!{sys.executable}\nimport sys\nf = 'version.txt' if sys.argv[1] == '--version' else 'langs.txt'\n"
                    f"sys.stdout.buffer.write(open({str(tmp_path)!r} + '/' + f, 'rb').read())\n")
    fake.chmod(0o755)
    if os.name == "nt":
        pytest.skip("shebang fake needs a POSIX host")
    p = ocr.probe_tesseract(str(fake))
    assert p["version"] == "5.4.0.20240606" and p["langs"] == ["eng"] and p["traineddata"]["eng"] == sha(b"ENG")
    man = json.loads(json.dumps(REAL))
    man["tools"]["tesseract"]["files"]["tessdata/eng.traineddata"] = sha(b"ENG")
    run_id = ocrid.engine_id(300, "eng", ocrid.fingerprint(p["version"], p["traineddata"]))
    assert tools.pinned_engine(man, 300, "eng") == run_id
    # the release name is not what a run stamps for every build: runtime_version wins
    man["tools"]["tesseract"]["version"] = "5.4.0-release-name"
    assert tools.pinned_engine(man, 300, "eng") == run_id
    assert ocrid.parse_tesseract_version("tesseract 5.3.4\n leptonica-1.82.0\n") == "5.3.4"   # Linux format
    assert ocrid.parse_tesseract_version("no such program") is None


def _seeded_with_prev(kit, tmp_path):
    """J with tesseract 5.4 seeded, then updated to 5.5 (so apps/tesseract.prev = 5.4)."""
    k, drive, man = kit
    k.stock(drive)
    assert run(drive, man, "seed").returncode == 0
    k2 = Kit(tmp_path / "k2", tess_version="5.5.1.20260101")
    k.man["tools"]["tesseract"] = k2.man["tools"]["tesseract"]
    k2.stock(drive, only=["tesseract"])
    return k, drive


def test_rollback_restores_the_current_copy_when_the_prev_rename_fails(kit, tmp_path, monkeypatch):
    """CoS review: a locked exe in .prev must not leave apps/tesseract missing."""
    k, drive = _seeded_with_prev(kit, tmp_path)
    assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0
    cur, prev = drive / "apps/tesseract", drive / "apps/tesseract.prev"
    orig = tools._rename

    def locked(a, b, tries=20):
        if Path(a) == prev:
            raise tools.ToolError(f"cannot rename {a} -> {b}: a program from it is running")
        return orig(a, b, tries)
    monkeypatch.setattr(tools, "_rename", locked)
    with pytest.raises(tools.ToolError, match="rollback failed, nothing changed"):
        tools.rollback(drive, k.man, "tesseract")
    assert (cur / "tesseract.exe").read_bytes() == b"TESS 5.5.1.20260101"       # still there, unchanged
    assert (prev / "tesseract.exe").read_bytes() == b"TESS 5.4.0.20240606"
    assert not (drive / "apps/tesseract.rollback").exists()
    assert tools.tool_state(drive, k.man, "tesseract", verify=True)["state"] == "ok"


def test_rollback_reverts_when_the_previous_copy_does_not_verify(kit, tmp_path):
    k, drive = _seeded_with_prev(kit, tmp_path)
    assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0
    (drive / "apps/tesseract.prev/tesseract.exe").write_bytes(b"DAMAGED")      # .prev no longer matches its record
    with pytest.raises(tools.ToolError, match="does not verify \\(modified\\); rollback reverted"):
        tools.rollback(drive, k.man, "tesseract")
    assert (drive / "apps/tesseract/tesseract.exe").read_bytes() == b"TESS 5.5.1.20260101"
    assert (drive / "apps/tesseract.prev/tesseract.exe").read_bytes() == b"DAMAGED"
    assert not (drive / "apps/tesseract.rollback").exists()


def test_update_auto_reverts_when_the_swapped_copy_fails_its_digest_check(kit, tmp_path, monkeypatch):
    k, drive = _seeded_with_prev(kit, tmp_path)
    orig = tools.swap_in

    def swap_then_damage(drive_, man_, tool, staged):
        orig(drive_, man_, tool, staged)
        (tools.tool_dir(drive_, man_["tools"][tool]) / "tesseract.exe").write_bytes(b"BITROT")
    monkeypatch.setattr(tools, "swap_in", swap_then_damage)
    with pytest.raises(tools.ToolError, match="does not verify \\(modified\\); reverted to the previous copy"):
        tools.update(drive, k.man, ["tesseract"], "apply", True, True)
    assert (drive / "apps/tesseract/tesseract.exe").read_bytes() == b"TESS 5.4.0.20240606"
    assert json.loads((drive / "apps/tesseract/.torch-tool.json").read_text())["version"] == "5.4.0.20240606"
    assert not (drive / "apps/tesseract.failed").exists()
    st = tools.tool_state(drive, k.man, "tesseract", verify=True)
    assert st["state"] == "update" and st["installed"] == "5.4.0.20240606"         # the old pin, intact
    # and with no copy before the swap (first install), a failed check leaves nothing half-installed
    shutil.rmtree(drive / "apps/tesseract")
    with pytest.raises(tools.ToolError, match="reverted"):
        tools.update(drive, k.man, ["tesseract"], "apply", True, True)
    assert not (drive / "apps/tesseract").exists()


def test_current_engine_and_ocr_plan_warn_about_a_path_tesseract(tmp_path, monkeypatch, capsys):
    """CoS review: not only a real run - the engine lookup and `ocr --plan` say so too."""
    fake = tmp_path / "tesseract"
    fake.write_text(f"#!{sys.executable}\nprint('tesseract 5.3.4')\n")
    fake.chmod(0o755)
    monkeypatch.delenv("PROMETHEUS_TESSERACT", raising=False)
    monkeypatch.setattr(shutil, "which", lambda *_a, **_k: str(fake))
    monkeypatch.setattr(ocr, "_WARNED", set())
    ocr.current_engine({}, tmp_path / "nodrive")
    err = capsys.readouterr().err
    assert f"WARNING: OCR uses tesseract from PATH ({fake})" in err and "torch seed" in err
    ocr.current_engine({}, tmp_path / "nodrive")
    assert capsys.readouterr().err == ""                          # once per process and binary
    monkeypatch.setattr(ocr, "_WARNED", set())
    ocr.current_engine({"tesseract_cmd": str(fake)}, tmp_path / "nodrive")
    assert "WARNING" not in capsys.readouterr().err               # named on purpose: no warning
    # ocr --plan goes through current_engine for each drive
    from prometheus_index import cli
    import inspect
    assert "current_engine(settings, s.drive)" in inspect.getsource(cli.ocr_plan)


VENV_FIXTURE = Path(__file__).parent / "fixtures" / "J-venv-index-dist-info-20261130.txt"


def _fake_venv(root: Path, dist_infos: list[str]) -> Path:
    for d in dist_infos:
        (root / "Lib/site-packages" / d).mkdir(parents=True)
    (root / "pyvenv.cfg").write_text("home = C:\\Python310\nversion = 3.10.11\n")
    return root


def _fixture_dist_infos() -> list[str]:
    return [l.strip() for l in VENV_FIXTURE.read_text(encoding="utf-8").splitlines()
            if l.strip() and not l.startswith("#")]


def _generator():
    import importlib.util
    spec = importlib.util.spec_from_file_location("make_tools_manifest", REPO / "devtools/make_tools_manifest.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _dist_name(f: str) -> str:
    return f.split("-")[0].lower().replace("_", "-")


def test_manifest_and_the_index_venv_agree_on_every_content_shaping_package(tmp_path):
    """The drive Python (seeded from the manifest) and J:'s run/venv-index (which built every
    index) must pin the same build of every package that shapes index content."""
    venv = tools.identity_view(tools.venv_packages(_fake_venv(tmp_path / "v", _fixture_dist_infos())))
    pinned = tools.identity_view(tools.pinned_packages(REAL))
    for name in tools.IDENTITY:
        assert venv.get(name) == pinned.get(name), (name, venv.get(name), pinned.get(name))
    assert pinned["onnxruntime"] == "1.23.2 (gpu)"
    gpu = [a for a in REAL["tools"]["python"]["artifacts"] if a["file"].startswith("onnxruntime")]
    assert [(a["file"], a["sha256"], a["size"]) for a in gpu] == [
        ("onnxruntime_gpu-1.23.2-cp310-cp310-win_amd64.whl",
         "deba091e15357355aa836fd64c6c4ac97dd0c4609c38b08a69675073ea46b321", 244505340)]


# The CUDA 12 / cuDNN 9 runtime onnxruntime-gpu 1.23.2 loads, at the versions installed in POSEIDON's
# run/venv-index on 2026-11-30, with the sha256 of each PyPI py3-none-win_amd64 wheel.
CUDA_PINS = {
    "nvidia_cublas_cu12-12.9.2.10": ("623f43027d40d44ceadf0043f002bd25cf353e8f13ce90b9a87057019f560661", 553162896),
    "nvidia_cuda_nvrtc_cu12-12.9.86": ("72972ebdcf504d69462d3bcd67e7b81edd25d0fb85a2c46d3ea3517666636349", 76408187),
    "nvidia_cuda_runtime_cu12-12.9.79": ("8e018af8fa02363876860388bd10ccb89eb9ab8fb0aa749aaf58430a9f7c4891", 3591604),
    "nvidia_cudnn_cu12-9.28.1.4": ("3467aafa9b260e6adf5fbbfc0e21d180133305b42032aa1160be2d3142bb8b09", 696300805),
    "nvidia_cufft_cu12-11.4.1.4": ("8e5bfaac795e93f80611f807d42844e8e27e340e0cde270dcb6c65386d795b80", 200067309),
    "nvidia_curand_cu12-10.3.10.19": ("e8129e6ac40dc123bd948e33d3e11b4aa617d87a583fa2f21b3210e90c743cde", 68774847),
    "nvidia_nvjitlink_cu12-12.9.86": ("cc6fcec260ca843c10e34c936921a1c426b351753587fdd638e8cff7b16bb9db", 35584936),
}


def test_manifest_pins_the_cuda_set_whenever_onnxruntime_gpu_is_pinned():
    arts = REAL["tools"]["python"]["artifacts"]
    ort = [a["file"] for a in arts if a["file"].startswith("onnxruntime")]
    nv = {a["file"]: a for a in arts if a["file"].lower().startswith("nvidia")}
    if any(f.startswith("onnxruntime_gpu-") for f in ort):
        assert sorted(nv) == sorted(f"{k}-py3-none-win_amd64.whl" for k in CUDA_PINS)
        for k, (digest, size) in CUDA_PINS.items():
            a = nv[f"{k}-py3-none-win_amd64.whl"]
            assert (a["sha256"], a["size"], a["wheel"]) == (digest, size, True)
            assert a["url"].startswith("https://files.pythonhosted.org/") and a["url"].endswith(a["file"])
    # the versions are exactly the index venv's (fixture read from J:\run\venv-index)
    venv_nv = {d[:-len(".dist-info")] for d in _fixture_dist_infos() if d.startswith("nvidia_")}
    assert venv_nv == set(CUDA_PINS)
    # the generator refuses a GPU build without the exact set, and refuses an extra / wrong one
    gen = _generator()
    assert {f"{n}-{v}" for n, v in gen.CUDA_SET.items()} == set(CUDA_PINS)
    wheels = sorted(a["file"] for a in arts if a.get("wheel"))
    assert gen.check_wheels(wheels) is None
    no_cuda = [w for w in wheels if not w.startswith("nvidia")]
    assert "missing" in gen.check_wheels(no_cuda) and "nvidia_cudnn_cu12-9.28.1.4" in gen.check_wheels(no_cuda)
    wrong = [w.replace("nvidia_cudnn_cu12-9.28.1.4", "nvidia_cudnn_cu12-9.1.0.70") for w in wheels]
    assert "unexpected ['nvidia_cudnn_cu12-9.1.0.70" in gen.check_wheels(wrong)
    cpu = [w.replace("onnxruntime_gpu-", "onnxruntime-") for w in wheels]
    assert "expected exactly onnxruntime_gpu" in gen.check_wheels(cpu)


def test_compare_venv_expects_full_parity_with_the_real_venv(tmp_path):
    env = dict(os.environ, PYTHONPATH=str(REPO / "scripts"))
    drive = tmp_path / "J"
    drive.mkdir()

    def cmp(venv):
        return subprocess.run([sys.executable, "-m", "prometheus_index.tools", "compare-venv", "--venv", str(venv),
                               "--drive", str(drive)], capture_output=True, text=True, env=env, timeout=120)
    fx = _fixture_dist_infos()
    r = cmp(_fake_venv(tmp_path / "gpu", fx))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "OK: full parity with the pinned wheels" in r.stdout
    assert re.search(r"onnxruntime\s+1\.23\.2 \(gpu\)\s+1\.23\.2 \(gpu\)\s*$", r.stdout, re.M)
    assert re.search(r"nvidia-cudnn-cu12\s+9\.28\.1\.4\s+9\.28\.1\.4\s*$", r.stdout, re.M)
    # every pinned wheel is in the venv at the same version (full parity, not only index-relevant)
    pinned = tools.identity_view(tools.pinned_packages(REAL))
    venv = tools.identity_view(tools.venv_packages(tmp_path / "gpu"))
    assert {k: venv.get(k) for k in pinned} == pinned
    # a CPU build (no CUDA wheels) fails
    cpu = [d.replace("onnxruntime_gpu-", "onnxruntime-") for d in fx if not d.startswith("nvidia_")]
    r = cmp(_fake_venv(tmp_path / "cpu", cpu))
    assert r.returncode == 1 and re.search(r"onnxruntime\s+1\.23\.2\s+1\.23\.2 \(gpu\)\s+<- differs \(affects", r.stdout)
    assert re.search(r"nvidia-cudnn-cu12\s+-\s+9\.28\.1\.4\s+<- differs \(CUDA runtime", r.stdout)
    # one CUDA wheel missing, or at another version, fails too (not index-relevant, still a difference)
    r = cmp(_fake_venv(tmp_path / "less", [d for d in fx if not d.startswith("nvidia_cufft")]))
    assert r.returncode == 1 and "1 package(s) differ (0 index-relevant)" in r.stdout
    r = cmp(_fake_venv(tmp_path / "other", [d.replace("cudnn_cu12-9.28.1.4", "cudnn_cu12-9.1.0.70") for d in fx]))
    assert r.returncode == 1 and re.search(r"nvidia-cudnn-cu12\s+9\.1\.0\.70\s+9\.28\.1\.4\s+<- differs", r.stdout)
    # a non-CUDA, non-content wheel at another version also breaks parity
    r = cmp(_fake_venv(tmp_path / "tqdm", [d.replace("tqdm-4.70.1", "tqdm-4.0.0") for d in fx]))
    assert r.returncode == 1 and re.search(r"tqdm\s+4\.0\.0\s+4\.70\.1\s+<- differs$", r.stdout, re.M)


# -- a damaged copy must not replace the verified .prev (CoS decision, BAC-269) ---------------
def _exe(drive, suffix=""):
    return drive / f"apps/tesseract{suffix}/tesseract.exe"


def test_reinstalling_a_damaged_tool_keeps_the_verified_prev(kit, tmp_path):
    k, drive = _seeded_with_prev(kit, tmp_path)
    assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0     # current 5.5, .prev 5.4
    _exe(drive).write_bytes(b"BITROT-1")                                         # current no longer verifies
    (drive / "apps/tesseract/extra.txt").write_text("evidence")
    assert tools.tool_state(drive, k.man, "tesseract")["state"] == "modified"
    assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0     # reinstall
    assert tools.tool_state(drive, k.man, "tesseract", verify=True)["state"] == "ok"
    assert _exe(drive).read_bytes() == b"TESS 5.5.1.20260101"                    # reinstalled
    assert _exe(drive, ".prev").read_bytes() == b"TESS 5.4.0.20240606"           # the good .prev survived
    assert tools.tool_state(drive, k.man, "tesseract")["prev"] == "5.4.0.20240606"
    assert _exe(drive, ".damaged").read_bytes() == b"BITROT-1"                   # the bad copy was kept
    assert (drive / "apps/tesseract.damaged/extra.txt").read_text() == "evidence"


def test_damaged_slot_is_single_and_replaced_each_time(kit, tmp_path):
    k, drive = _seeded_with_prev(kit, tmp_path)
    assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0
    for n in (1, 2):
        _exe(drive).write_bytes(b"BITROT-%d" % n)
        assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0
        assert _exe(drive, ".damaged").read_bytes() == b"BITROT-%d" % n          # only the newest
    assert sorted(p.name for p in (drive / "apps").glob("tesseract*")) == [
        "tesseract", "tesseract.damaged", "tesseract.prev"]
    assert _exe(drive, ".prev").read_bytes() == b"TESS 5.4.0.20240606"


def test_a_missing_file_counts_as_damaged_too(kit, tmp_path):
    k, drive = _seeded_with_prev(kit, tmp_path)
    assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0
    _exe(drive).unlink()
    assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0
    assert _exe(drive, ".prev").read_bytes() == b"TESS 5.4.0.20240606"
    assert (drive / "apps/tesseract.damaged").is_dir() and not _exe(drive, ".damaged").exists()


def test_a_healthy_copy_still_becomes_prev_and_makes_no_damaged_slot(kit, tmp_path):
    k, drive = _seeded_with_prev(kit, tmp_path)
    assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0
    assert _exe(drive, ".prev").read_bytes() == b"TESS 5.4.0.20240606"
    assert not (drive / "apps/tesseract.damaged").exists()


def test_an_unmanaged_folder_does_not_replace_the_prev_either(kit, tmp_path):
    k, drive = _seeded_with_prev(kit, tmp_path)
    assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0     # .prev = 5.4
    (drive / "apps/tesseract/.torch-tool.json").unlink()                         # an old manual unpack
    assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0
    assert _exe(drive, ".prev").read_bytes() == b"TESS 5.4.0.20240606"
    assert (drive / "apps/tesseract.damaged").is_dir()


def test_auto_revert_after_a_damaged_replace_restores_the_damaged_copy_not_the_prev(kit, tmp_path, monkeypatch):
    k, drive = _seeded_with_prev(kit, tmp_path)
    assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0
    _exe(drive).write_bytes(b"BITROT-1")
    orig = tools.swap_in

    def swap_then_damage(drive_, man_, tool, staged):
        orig(drive_, man_, tool, staged)
        _exe(drive_).write_bytes(b"BITROT-2")                                    # the new copy fails its check
    monkeypatch.setattr(tools, "swap_in", swap_then_damage)
    with pytest.raises(tools.ToolError, match="reverted"):
        tools.update(drive, k.man, ["tesseract"], "apply", True, True)
    assert _exe(drive).read_bytes() == b"BITROT-1"                               # what was there before
    assert _exe(drive, ".prev").read_bytes() == b"TESS 5.4.0.20240606"           # untouched
    assert not (drive / "apps/tesseract.damaged").exists()
    assert not (drive / "apps/tesseract.failed").exists()
