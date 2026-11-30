"""OCR engine IDs (standard library only: torch tools uses them with a bare Python).

engine_id = ocr-tesseract-<OCR_VERSION>-pdfium-r<dpi>-<lang>[-t<tesseract version>-d<data hash>]
The fingerprint part is what makes an OCR'd article stale when Tesseract really changes.
"""
from __future__ import annotations

import hashlib
import re

OCR_VERSION = "v1"
DEFAULT_DPI = 300
DEFAULT_LANG = "eng"


def engine_id(dpi: int = DEFAULT_DPI, lang: str = DEFAULT_LANG, fingerprint: str = "") -> str:
    base = f"ocr-tesseract-{OCR_VERSION}-pdfium-r{int(dpi)}-{lang}"
    return f"{base}-{fingerprint}" if fingerprint else base


_VERSION = re.compile(r"tesseract\s+v?(\d+(?:\.\d+)+)")


def parse_tesseract_version(text: str) -> str | None:
    """The version as `tesseract --version` prints it - the ONE string engine IDs use, on both
    paths: a real OCR run (ocr.probe_tesseract) and the manifest (tools.pinned_engine reads
    tools-manifest.json's runtime_version, recorded from this output of the pinned build).
    UB Mannheim 5.4.0.20240606 for Windows prints 'tesseract v5.4.0.20240606' (CRLF)."""
    m = _VERSION.search(text or "")
    return m.group(1) if m else None


def fingerprint(version: str, traineddata_sha256: dict, lang: str = DEFAULT_LANG) -> str:
    """Tesseract identity in the engine ID: t<version>-d<12 hex of the language data hashes>.
    `version` is parse_tesseract_version() of `tesseract --version`; tools.pinned_engine computes
    the same from tools-manifest.json's runtime_version (no Tesseract run needed)."""
    d = hashlib.sha256("|".join(f"{l}:{traineddata_sha256[l]}" for l in lang.split("+")).encode()).hexdigest()
    return f"t{version}-d{d[:12]}"


def engine_matches(stored: str | None, current: str) -> bool:
    """stored == current; when the current fingerprint is unknown (a build that does not run
    Tesseract), any fingerprint of the same base ID matches."""
    if not stored:
        return False
    return stored == current or (not _FP.search(current) and stored.startswith(current + "-t")
                                 and bool(_FP.search(stored)))


_FP = re.compile(r"-t\d[\w.]*-d[0-9a-f]{12}$")
