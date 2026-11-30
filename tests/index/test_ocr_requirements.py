"""BAC-258/259 follow-up: requirements-ocr.txt must work with `pip install --require-hashes`:
every package, including pytesseract's dependency packaging, pinned with == and sha256 hashes."""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
REQ = REPO / "scripts" / "prometheus_index" / "requirements-ocr.txt"
# the exact files pip picks on POSEIDON (CPython 3.10, win_amd64); deployed 2026-11-30
WINDOWS_WHEELS = {
    "pytesseract": "7a99c6c2ac598360693d83a416e36e0b33a67638bb9d77fdcac094a3589d4b34",
    "pypdfium2": "74d1bace34fb01c660d0b64344d5a4b7d276942b7c6623c88ab59ea21c5acfbd",
    "pillow": "300557495eb45ebb8aec96c2da9c4be642fbf7cd937278b4013ba894ea8eb0eb",
}


def requirements():
    """name -> (version, [hashes]) using pip's line rules (backslash continuation, # comments)."""
    logical, cur = [], ""
    for line in REQ.read_text(encoding="ascii").splitlines():
        line = re.sub(r"(^|\s)#.*$", "", line).rstrip()
        if line.endswith("\\"):
            cur += line[:-1] + " "
            continue
        cur += line
        if cur.strip():
            logical.append(cur.strip())
        cur = ""
    assert not cur.strip(), "file ends inside a continuation"
    out = {}
    for req in logical:
        m = re.fullmatch(r"([A-Za-z0-9._-]+)==([0-9][0-9A-Za-z.]*)((?:\s+--hash=sha256:[0-9a-f]{64})+)", req)
        assert m, f"not a hash-pinned requirement: {req!r}"
        hashes = re.findall(r"--hash=sha256:([0-9a-f]{64})", m.group(3))
        out[m.group(1).lower()] = (m.group(2), hashes)
    return out


def test_every_requirement_is_pinned_with_hashes():
    r = requirements()
    assert set(r) == {"pytesseract", "pypdfium2", "pillow", "packaging"}
    assert r["pytesseract"][0] == "0.3.13" and r["pypdfium2"][0] == "5.15.2" and r["pillow"][0] == "12.3.0"
    for name, (_, hashes) in r.items():
        assert hashes and len(hashes) == len(set(hashes)), name


def test_dependency_pins_satisfy_pytesseract():
    # pytesseract 0.3.13 requires packaging>=21.3 and Pillow>=8.0.0; with --require-hashes pip
    # refuses any dependency that is not pinned with hashes in the same file
    r = requirements()
    major, minor = (int(x) for x in r["packaging"][0].split(".")[:2])
    assert (major, minor) >= (21, 3)
    assert int(r["pillow"][0].split(".")[0]) >= 8


def test_poseidon_wheels_are_allowed():
    r = requirements()
    for name, h in WINDOWS_WHEELS.items():
        assert h in r[name][1], name


def test_docs_use_require_hashes():
    for doc in (REPO / "README.md", REPO / "docs" / "INDEX.md"):
        lines = [ln for ln in doc.read_text(encoding="utf-8").splitlines() if "requirements-ocr.txt" in ln and "pip install" in ln]
        assert lines and all("--require-hashes" in ln for ln in lines), doc.name
