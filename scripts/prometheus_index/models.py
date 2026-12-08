"""Pinned AI model files: list, verify and fetch against scripts/models.manifest.

    python -m prometheus_index.models verify [--root DIR] [--manifest FILE]
        sha256 and size of every manifest file that is present under DIR. Exit 1 on a mismatch;
        a file that is absent is only reported (not every drive carries every tier).
    python -m prometheus_index.models fetch [--root DIR] [--tier low,mid,high|all] [--manifest FILE]
        download the pinned files that are missing (online) into DIR, each sha256/size checked
        through a .part file that is never kept on a failure. The llamafile runtime always comes
        with it. Needs the network and writes to DIR: run it on purpose.

The manifest is tab separated (kind, dir, file, sha256, size_bytes, url); see its header.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

from . import tools
from .fsutil import safe_streams, sha256_file

MANIFEST = Path(__file__).resolve().parent.parent / "models.manifest"
TIERS = ("low", "mid", "high")


@dataclass(frozen=True)
class Entry:
    kind: str       # model | runtime | runtime-alt
    dir: str        # relative to the drive root, forward slashes
    file: str
    sha256: str
    size: int
    url: str        # "-" = not downloadable (an alias of another entry)

    @property
    def rel(self) -> str:
        return f"{self.dir}/{self.file}"

    @property
    def tier(self) -> str | None:
        parts = self.dir.split("/")
        return parts[1] if parts[0] == "models" and len(parts) > 1 else None


def load_manifest(path: Path | None = None) -> list[Entry]:
    entries = []
    for n, raw in enumerate(Path(path or MANIFEST).read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip("\r\n")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        cols = [c.strip() for c in line.split("\t")]
        if len(cols) != 6 or len(cols[3]) != 64 or not cols[4].isdigit():
            raise ValueError(f"models.manifest line {n}: want kind, dir, file, sha256, size, url "
                             f"separated by tabs")
        entries.append(Entry(cols[0], cols[1].strip("/"), cols[2], cols[3].lower(), int(cols[4]), cols[5]))
    return entries


def check_file(path: Path, e: Entry) -> str | None:
    """None when ``path`` matches the pinned size and sha256, else a one-line reason."""
    size = path.stat().st_size
    if size != e.size:
        return f"size {size} != pinned {e.size}"
    got = sha256_file(path)
    if got != e.sha256:
        return f"sha256 {got[:12]} != pinned {e.sha256[:12]}"
    return None


def lookup(entries: list[Entry], rel: str) -> Entry | None:
    rel = rel.replace("\\", "/").lower()
    return next((e for e in entries if e.rel.lower() == rel), None)


def verify(root: Path, entries: list[Entry]) -> tuple[list[str], list[str], list[str]]:
    """(ok, absent, bad): relative paths, bad as 'path: reason'."""
    ok, absent, bad = [], [], []
    for e in entries:
        p = Path(root) / e.rel
        if not p.is_file():
            absent.append(e.rel)
            continue
        why = check_file(p, e)
        (bad.append(f"{e.rel}: {why}") if why else ok.append(e.rel))
    return ok, absent, bad


def wanted(entries: list[Entry], tiers: list[str]) -> list[Entry]:
    return [e for e in entries
            if e.url != "-" and (e.kind != "model" or "all" in tiers or e.tier in tiers)]


def fetch(root: Path, entries: list[Entry], tiers: list[str]) -> int:
    rc = 0
    for e in wanted(entries, tiers):
        dest = Path(root) / e.rel
        if dest.is_file() and check_file(dest, e) is None:
            print(f"ok       {e.rel} (already present, hash matches)")
            continue
        print(f"fetching {e.rel} ({e.size:,} bytes) from {e.url}")
        try:
            tools.download(e.url, dest, {"file": e.file, "sha256": e.sha256, "size": e.size})
        except tools.ToolError as err:
            print(f"FAILED   {e.rel}: {err}", file=sys.stderr)
            rc = 1
            continue
        print(f"ok       {e.rel} (sha256 verified)")
    return rc


def main(argv: list[str] | None = None) -> int:
    safe_streams()
    p = argparse.ArgumentParser(prog="prometheus_index.models", description=__doc__.splitlines()[0])
    p.add_argument("verb", choices=("verify", "fetch"))
    p.add_argument("--root", default=".", help="drive root (default: current directory)")
    p.add_argument("--manifest", default=None)
    p.add_argument("--tier", default="all", help="fetch: low,mid,high or all (default all)")
    a = p.parse_args(argv)
    try:
        entries = load_manifest(Path(a.manifest) if a.manifest else None)
    except (OSError, ValueError) as e:
        print(f"models: {e}", file=sys.stderr)
        return 2
    root = Path(a.root)
    if a.verb == "fetch":
        tiers = [t.strip().lower() for t in a.tier.split(",") if t.strip()]
        if not tiers or any(t not in (*TIERS, "all") for t in tiers):
            print(f"models: --tier must be low, mid, high or all (got: {a.tier})", file=sys.stderr)
            return 2
        return fetch(root, entries, tiers)
    ok, absent, bad = verify(root, entries)
    for rel in ok:
        print(f"ok       {rel}")
    for rel in absent:
        print(f"absent   {rel}")
    for line in bad:
        print(f"MISMATCH {line}", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
