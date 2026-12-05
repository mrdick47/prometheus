"""Read-only index meta check for chains and scripts: python -m prometheus_index.metacheck <drive> <src>...

Prints one JSON object {source: {present, errors, needs_ocr, ocr_pending, run_state, recap_state,
completed, extractor, max_chunks, articles, chunks, bytes}}. Opens state.db with
mode=ro&immutable=1, so it never writes and never takes a lock (safe while a job runs elsewhere).
Generalised from the 2026-11-29 run-chain's meta_check.py.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

from .fsutil import safe_streams


def check(drive: str | Path, sources: list[str]) -> dict:
    out = {}
    for s in sources:
        d = Path(drive) / "index" / s
        f = d / "state.db"
        if not f.is_file():
            out[s] = {"present": False}
            continue
        db = sqlite3.connect("file:" + f.as_posix() + "?mode=ro&immutable=1", uri=True)
        try:
            m = dict(db.execute("SELECT k, v FROM meta").fetchall())
            a, c = db.execute("SELECT COUNT(*), COALESCE(SUM(nrows),0) FROM articles").fetchone()
        finally:
            db.close()
        out[s] = {"present": True, "errors": int(m.get("errors") or 0),
                  "needs_ocr": int(m.get("needs_ocr_pdfs") or 0),
                  "ocr_pending": None if m.get("ocr_pending") is None else int(m["ocr_pending"]),
                  "ocr_engine": m.get("ocr_engine"),
                  "run_state": m.get("run_state"), "recap_state": m.get("recap_state") or "",
                  "completed": m.get("completed"), "extractor": m.get("extractor"),
                  "max_chunks": m.get("max_chunks"), "articles": int(a), "chunks": int(c),
                  "bytes": sum(p.stat().st_size for p in d.iterdir()
                               if p.is_file() and p.name != ".clone.json")}
    return out


def clean(info: dict, allowed_errors: int = 0) -> list[str]:
    """Reasons a source's meta is not clean (empty list = clean)."""
    if not info.get("present"):
        return ["no index"]
    bad = []
    if info["errors"] > allowed_errors:
        bad.append(f"errors={info['errors']} (allowed {allowed_errors})")
    if info["run_state"] != "idle":
        bad.append(f"run_state={info['run_state']}")
    if info["recap_state"]:
        bad.append(f"recap_state={info['recap_state']}")
    if not info["completed"]:
        bad.append("never completed")
    return bad


def main(argv: list[str] | None = None) -> int:
    safe_streams()
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) < 2:
        print("usage: python -m prometheus_index.metacheck <drive> <source>...", file=sys.stderr)
        return 2
    print(json.dumps(check(argv[0], argv[1:])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
