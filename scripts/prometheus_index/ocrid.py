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


def fingerprint(version: str, traineddata_sha256: dict, lang: str = DEFAULT_LANG) -> str:
    """Tesseract identity in the engine ID: t<version>-d<12 hex of the language data hashes>.
    tools.pinned_engine computes the same from tools-manifest.json (no Tesseract run needed)."""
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
