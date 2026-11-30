"""Write scripts/prometheus_index/tools-manifest.json from downloaded artifacts (developer tool).

Not part of the deploy set (deploys copy scripts/ only). Run it on a machine with internet when a
pinned drive tool changes, then open a PR with the new manifest; `torch tools update` on a drive
applies exactly what the manifest pins (hash-checked) and nothing else.

    python devtools/make_tools_manifest.py <store dir> [--out scripts/prometheus_index/tools-manifest.json]

<store dir> holds the artifacts named below plus `wheels/` (the Windows cp310 wheel closure,
resolved ON WINDOWS or under a Windows Python so platform markers such as pyreadline3 are right):

    python.exe -m pip download --only-binary=:all: -d wheels -r scripts/prometheus_index/requirements.txt \
        -r <plain pins of requirements-ocr.txt>
    # then swap the CPU onnxruntime wheel for the GPU build the drives' indexes were made with,
    # plus its CUDA 12 / cuDNN 9 runtime wheels at the exact CUDA_SET versions below:
    Remove-Item wheels/onnxruntime-*.whl
    python.exe -m pip download --only-binary=:all: --no-deps -d wheels onnxruntime-gpu==<ORT> \
        nvidia-cublas-cu12==<v> nvidia-cuda-nvrtc-cu12==<v> ...   (every CUDA_SET entry)

Every artifact's sha256 is computed here from the file; every file a tool installs is hashed from
an extraction done here (7z / unzip), so the manifest pins upstream bytes, not anything rebuilt.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

PY = "3.10.11"
TESS = "5.4.0.20240606"
# onnxruntime build pinned for the drive Python: the GPU build, because the drive indexes were
# embedded with onnxruntime-gpu on CUDA (POSEIDON run\venv-index, 2026-11-30). Its base
# dependencies equal the CPU build's.
ORT = "1.23.2"
# The CUDA 12 / cuDNN 9 runtime that onnxruntime-gpu loads (its [cuda,cudnn] extras plus their
# dependencies), at the exact versions installed in POSEIDON's run\venv-index on 2026-11-30.
# Required whenever onnxruntime-gpu is pinned; embed.setup_cuda loads them from the drive.
CUDA_SET = {
    "nvidia_cublas_cu12": "12.9.2.10",
    "nvidia_cuda_nvrtc_cu12": "12.9.86",
    "nvidia_cuda_runtime_cu12": "12.9.79",
    "nvidia_cudnn_cu12": "9.28.1.4",
    "nvidia_cufft_cu12": "11.4.1.4",
    "nvidia_curand_cu12": "10.3.10.19",
    "nvidia_nvjitlink_cu12": "12.9.86",
}
# What `tesseract --version` prints for that build ("tesseract v5.4.0.20240606", seen on the
# unpacked tesseract.exe under wine, 2026-11-30). OCR engine IDs use this string on both paths
# (a real run and tools.pinned_engine), so re-check it whenever TESS moves.
TESS_RUNTIME = "5.4.0.20240606"
KIWIX = "3.8.1"
SEVENZIP = "26.06"
MSVC = "14.51.36231"

# files of the UB Mannheim installer that tesseract.exe needs at run time (closure of its DLL
# imports, checked with objdump: only Windows system DLLs remain), plus the eng language data
# and the configs pytesseract passes (txt, tsv, ...). osd.traineddata is left out: Prometheus
# OCR runs the default page segmentation, which does not use OSD.
TESS_FILES = """tesseract.exe libLerc.dll libarchive-13.dll libb2-1.dll libbz2-1.dll libcrypto-3-x64.dll
libdeflate.dll libexpat-1.dll libgcc_s_seh-1.dll libgif-7.dll libiconv-2.dll libjbig-0.dll libjpeg-8.dll
libleptonica-6.dll liblz4.dll liblzma-5.dll libopenjp2-7.dll libpng16-16.dll libsharpyuv-0.dll
libstdc++-6.dll libtesseract-5.dll libtiff-6.dll libwebp-7.dll libwebpmux-3.dll libwinpthread-1.dll
libzstd.dll zlib1.dll tessdata/eng.traineddata tessdata/pdf.ttf""".split()


def sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def art(store: Path, name: str, url: str) -> dict:
    p = store / name
    return {"file": name, "url": url, "sha256": sha(p), "size": p.stat().st_size}


def tree(d: Path, only: list[str] | None = None) -> dict:
    if only is None:
        only = sorted(str(p.relative_to(d)).replace("\\", "/") for p in d.rglob("*") if p.is_file())
    return {f: sha(d / f) for f in only}


def seven_zip() -> str:
    for c in ("7z", "7za"):
        if shutil.which(c):
            return shutil.which(c)
    sys.exit("7z (p7zip-full) is needed to hash the installer contents")


def pypi_url(fname: str) -> str:
    name, ver = fname.split("-")[0], fname.split("-")[1]
    d = json.load(urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{ver}/json", timeout=60))
    for u in d["urls"]:
        if u["filename"] == fname:
            return u["url"]
    raise SystemExit(f"{fname} is not on PyPI")


def check_wheels(wheels: list[str]) -> str | None:
    """The onnxruntime build and its CUDA runtime: exactly onnxruntime-gpu <ORT>, and because it is
    the GPU build, exactly the CUDA_SET wheels at their pinned versions (no more, no fewer)."""
    ort = [w for w in wheels if w.lower().startswith(("onnxruntime-", "onnxruntime_"))]
    if ort != [f"onnxruntime_gpu-{ORT}-cp310-cp310-win_amd64.whl"]:
        return f"expected exactly onnxruntime_gpu-{ORT}-cp310-cp310-win_amd64.whl, found {ort}"
    want = {f"{n}-{v}-py3-none-win_amd64.whl" for n, v in CUDA_SET.items()}
    have = {w for w in wheels if w.lower().startswith("nvidia_")}
    if have != want:
        return (f"onnxruntime-gpu needs exactly the CUDA_SET wheels; missing {sorted(want - have)}, "
                f"unexpected {sorted(have - want)}")
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("store", type=Path)
    ap.add_argument("--out", type=Path,
                    default=Path(__file__).resolve().parents[1] / "scripts" / "prometheus_index" / "tools-manifest.json")
    a = ap.parse_args()
    s = a.store
    sz = seven_zip()
    tmp = Path(tempfile.mkdtemp())
    try:
        # 7-Zip: 7zr.exe (7z format only) unpacks the full 7-Zip from its 7z-SFX installer
        subprocess.run([sz, "x", "-y", f"-o{tmp / '7z'}", str(s / "7z2606-x64.exe"), "7z.exe", "7z.dll", "License.txt"],
                       check=True, stdout=subprocess.DEVNULL)
        sevenzip = {
            "version": SEVENZIP, "dir": "apps/7zip", "exe": "7z.exe",
            "artifacts": [art(s, "7zr.exe", f"https://github.com/ip7z/7zip/releases/download/{SEVENZIP}/7zr.exe"),
                          art(s, "7z2606-x64.exe", f"https://github.com/ip7z/7zip/releases/download/{SEVENZIP}/7z2606-x64.exe")],
            "install": {"kind": "7z-sfx", "with": "7zr.exe", "from": "7z2606-x64.exe"},
            "files": tree(tmp / "7z"),
            "upstream": {"kind": "github", "repo": "ip7z/7zip"},
        }
        # Tesseract: the UB Mannheim NSIS installer, unpacked with 7-Zip (never run)
        tname = f"tesseract-ocr-w64-setup-{TESS}.exe"
        subprocess.run([sz, "x", "-y", f"-o{tmp / 'tess'}", str(s / tname)], check=True, stdout=subprocess.DEVNULL)
        tess = {
            "version": TESS, "runtime_version": TESS_RUNTIME, "dir": "apps/tesseract", "exe": "tesseract.exe",
            "artifacts": [art(s, tname, f"https://github.com/UB-Mannheim/tesseract/releases/download/v{TESS}/{tname}")],
            "install": {"kind": "7z", "from": tname},
            "files": {**tree(tmp / "tess", TESS_FILES),
                      **{f"tessdata/configs/{p.name}": sha(p) for p in sorted((tmp / "tess" / "tessdata" / "configs").iterdir())}},
            "upstream": {"kind": "listing", "url": "https://digi.bib.uni-mannheim.de/tesseract/",
                         "pattern": r"tesseract-ocr-w64-setup-(\d+\.\d+\.\d+\.\d+)\.exe"},
        }
        msvc_name = f"msvc_runtime-{MSVC}-cp312-cp312-win_amd64.whl"
        msvc = art(s, msvc_name, pypi_url(msvc_name))
        dd = f"msvc_runtime-{MSVC}.data/data/"
        # kiwix-tools: the official zip; its ICU and kiwix exes need the VC++ 2015-2022 runtime,
        # which goes next to them (app-local) from the msvc-runtime wheel (Microsoft's DLLs).
        kname = f"kiwix-tools_win-x86_64-{KIWIX}.zip"
        with zipfile.ZipFile(s / kname) as z:
            z.extractall(tmp / "kx")
        kx_extra = {"from": msvc_name, "members": {"msvcp140.dll": dd + "msvcp140.dll",
                                                    "vcruntime140.dll": dd + "Scripts/vcruntime140.dll",
                                                    "vcruntime140_1.dll": dd + "Scripts/vcruntime140_1.dll"}}
        with zipfile.ZipFile(s / msvc_name) as z:
            for k, m in kx_extra["members"].items():
                (tmp / "kx" / k).write_bytes(z.read(m))
        kiwix = {
            "version": KIWIX, "dir": "apps/kiwix-tools", "exe": "kiwix-serve.exe",
            "artifacts": [art(s, kname, f"https://download.kiwix.org/release/kiwix-tools/{kname}"), msvc],
            "install": {"kind": "zip", "from": kname, "extra": [kx_extra]},
            "files": tree(tmp / "kx"),
            "upstream": {"kind": "listing", "url": "https://download.kiwix.org/release/kiwix-tools/",
                         "pattern": r"kiwix-tools_win-x86_64-(\d+\.\d+\.\d+)\.zip"},
        }
        # Python: the official embeddable CPython + every wheel of the index/OCR closure
        ename = f"python-{PY}-embed-amd64.zip"
        wheels = sorted(p.name for p in (s / "wheels").glob("*.whl") if not p.name.startswith("pip-"))
        bad = check_wheels(wheels)
        if bad:
            sys.exit(f"wheels/: {bad}")
        py_extra = {"from": msvc_name, "members": {"msvcp140.dll": dd + "msvcp140.dll",
                                                    "msvcp140_1.dll": dd + "msvcp140_1.dll",
                                                    "msvcp140_2.dll": dd + "msvcp140_2.dll"}}
        python = {
            "version": PY, "dir": "apps/python", "exe": "python.exe",
            "artifacts": [art(s, ename, f"https://www.python.org/ftp/python/{PY}/{ename}"), msvc]
                         + [dict(art(s / "wheels", w, pypi_url(w)), wheel=True) for w in wheels],
            "install": {"kind": "python-embed", "from": ename,
                        "pth": ["python310.zip", ".", "Lib\\site-packages", "..\\..\\scripts", "import site"],
                        "extra": [py_extra]},
            "files": {"python.exe": None, "python310.dll": None},   # filled below from the zip
            "upstream": {"kind": "python", "series": "3.10"},
        }
        with zipfile.ZipFile(s / ename) as z:
            for f in list(python["files"]):
                python["files"][f] = hashlib.sha256(z.read(f)).hexdigest()
        with zipfile.ZipFile(s / msvc_name) as z:
            for k, m in py_extra["members"].items():
                python["files"][k] = hashlib.sha256(z.read(m)).hexdigest()
        man = {"format": 1,
               "note": "Pinned drive tools (torch seed / torch tools). Generated by devtools/make_tools_manifest.py; "
                       "edit by regenerating, never by hand.",
               "tools": {"7zip": sevenzip, "tesseract": tess, "kiwix-tools": kiwix, "python": python}}
        a.out.write_text(json.dumps(man, indent=1, sort_keys=False) + "\n", encoding="utf-8")
        print(f"wrote {a.out}: " + ", ".join(f"{k} {v['version']}" for k, v in man["tools"].items())
              + f"; {len(wheels)} wheels")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
