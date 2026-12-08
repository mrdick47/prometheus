"""Deploy guard (BAC-260): what a deploy may copy, and config changes it must refuse.

    python -m prometheus_index.deployguard files <repo-relative path>...
        exit 0 when every path is inside the deploy set (scripts/ plus the six drive-root
        files "Start Library.bat", "Stop Library.bat", "Start AI.bat", "Stop AI.bat",
        "Search.bat", "README.txt", by exact name), else 1 and the offending paths. config/ (clone.conf, index.conf, host.conf, prometheus.conf, ...)
        is never deployed: drive configs are changed on purpose, one key at a time. data/
        (chat history and memory) and run/ are never deployed either.
        Run it on the files a deploy deletes too (renamed away or removed in the PR): the
        same rule applies, so a deploy never deletes anything outside scripts/.
    python -m prometheus_index.deployguard clone-conf <deployed clone.conf> <candidate>
        exit 0 when the candidate is not weaker than the deployed file, else 1 with reasons:
        a lower headroom_gb, a higher (or newly non-zero) budget_gb, a different layout, or a
        source the deployed file lists that the candidate drops. Adding sources (or
        reordering them) is accepted: that is how new indexes reach the clone.

    python -m prometheus_index.deployguard ensure-config <drive root> [--plan]
        The deploy's last step (Richard, 2026-12-08: "If there are ever any missing files, they
        should be generated new."): create each config file the drive lacks (prometheus.conf,
        clone.conf, host.conf, index.conf, sources.conf) from the repo default in
        <drive root>/scripts/defaults/ (copied by the deploy), and log each one. An existing
        config file is never overwritten. --plan only lists what would be created.
        Exit 0 when every config exists afterwards, 1 when a default is missing.

Both checks only read files.
"""
from __future__ import annotations

import configparser
import sys
from pathlib import Path, PurePosixPath

import os

from .fsutil import TMP_SUFFIX, atomic_write_bytes, safe_streams

DEPLOY_ROOTS = ("scripts/",)
# the six drive-root files, by exact name (double-click launchers + plain README.txt)
DEPLOY_ROOT_FILES = ("Start Library.bat", "Stop Library.bat", "Start AI.bat", "Stop AI.bat",
                     "Search.bat", "README.txt")
# config/ is changed on purpose per drive; data/ is the drive's own user data (chat history
# and memory, CHAT_DATA_DIR) and run/ its runtime state: a deploy never writes either.
NEVER_DEPLOY = ("config/", "data/", "run/")
DEFAULT_HEADROOM_GB = 10.0   # clone.load_preset's default when the key is missing


def norm(path: str) -> str:
    p = str(PurePosixPath(path.replace("\\", "/")))
    return p[2:] if p.startswith("./") else p


def outside_deploy_set(paths: list[str]) -> list[str]:
    """Paths a deploy must not copy (anything not under scripts/, and always config/)."""
    bad = []
    for raw in paths:
        p = norm(raw)
        if (p.startswith(NEVER_DEPLOY) or ".." in PurePosixPath(p).parts
                or not (p.startswith(DEPLOY_ROOTS) or p in DEPLOY_ROOT_FILES)):
            bad.append(raw)
    return bad


def read_clone(text: str) -> dict:
    cp = configparser.ConfigParser(interpolation=None)
    cp.read_string(text)
    c = dict(cp.items("clone")) if cp.has_section("clone") else {}
    return {"layout": (c.get("layout") or "auto").strip().lower(),
            "budget_gb": float(c.get("budget_gb") or 0),
            "headroom_gb": float(c.get("headroom_gb") or DEFAULT_HEADROOM_GB),
            "sources": [x.strip() for x in (c.get("sources") or "").split(",") if x.strip()]}


def clone_conf_weakens(deployed: str, candidate: str) -> list[str]:
    """Reasons the candidate clone.conf would weaken the deployed one (empty = acceptable)."""
    d, c = read_clone(deployed), read_clone(candidate)
    why = []
    if c["headroom_gb"] < d["headroom_gb"]:
        why.append(f"headroom_gb would drop from {d['headroom_gb']:g} to {c['headroom_gb']:g}")
    if c["layout"] != d["layout"]:
        why.append(f"layout would change from {d['layout']} to {c['layout']}")
    if (d["budget_gb"] == 0 and c["budget_gb"] != 0) or (d["budget_gb"] and c["budget_gb"] > d["budget_gb"]):
        why.append(f"budget_gb would change from {d['budget_gb']:g} to {c['budget_gb']:g}")
    # sources: an empty list means "every source" (clone.load_preset). Entries are compared as
    # written (wildcards included), so dropping or rewriting a deployed entry is a removal.
    if c["sources"]:
        if not d["sources"]:
            why.append(f"sources would narrow from all to {len(c['sources'])} listed")
        else:
            gone = [s for s in d["sources"] if s not in set(c["sources"])]
            if gone:
                why.append("would remove sources: " + ", ".join(gone))
    return why


CONFIG_FILES = ("prometheus.conf", "clone.conf", "host.conf", "index.conf", "sources.conf")


def ensure_configs(root: Path, plan_only: bool = False) -> tuple[list[str], list[str], list[str]]:
    """Create config files missing on a drive from scripts/defaults (never overwrites).

    Returns (created, already present, defaults missing).
    """
    root = Path(root)
    created, present, missing = [], [], []
    for name in CONFIG_FILES:
        target = root / "config" / name
        if target.exists():
            present.append(name)
            continue
        default = root / "scripts" / "defaults" / name
        if not default.is_file():
            missing.append(name)
            continue
        if not plan_only:
            target.parent.mkdir(parents=True, exist_ok=True)
            data = default.read_bytes()
            # write a temp file then link it into place only if the target is still absent
            tmp = target.with_name(f"{target.name}.{os.getpid()}{TMP_SUFFIX}")
            atomic_write_bytes(tmp, data)
            try:
                os.link(tmp, target)       # fails if target appeared meanwhile: never overwrite
            except FileExistsError:
                present.append(name)
                tmp.unlink(missing_ok=True)
                continue
            except OSError:
                # file systems without hard links (exFAT): re-check, then rename
                if target.exists():
                    present.append(name)
                    tmp.unlink(missing_ok=True)
                    continue
                os.replace(tmp, target)
            tmp.unlink(missing_ok=True)
        created.append(name)
    return created, present, missing


def main(argv: list[str] | None = None) -> int:
    safe_streams()
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["files"] and len(argv) > 1:
        bad = outside_deploy_set(argv[1:])
        for b in bad:
            print(f"REFUSED (not in the deploy set: scripts/ plus the six drive-root files "
              f"Start Library.bat, Stop Library.bat, Start AI.bat, Stop AI.bat, Search.bat, README.txt): {b}")
        return 1 if bad else 0
    if argv[:1] == ["clone-conf"] and len(argv) == 3:
        why = clone_conf_weakens(Path(argv[1]).read_text(encoding="utf-8"),
                                 Path(argv[2]).read_text(encoding="utf-8"))
        for w in why:
            print(f"REFUSED: {w}")
        return 1 if why else 0
    if argv[:1] == ["ensure-config"] and len(argv) in (2, 3) and (len(argv) == 2 or argv[2] == "--plan"):
        plan_only = len(argv) == 3
        created, present, missing = ensure_configs(Path(argv[1]), plan_only)
        verb = "would create" if plan_only else "created"
        for n in created:
            print(f"config/{n} was missing: {verb} it from the repo default (scripts/defaults/{n})")
        print(f"config: {verb} {len(created)}, already present {len(present)}, "
              f"no default {len(missing)}" + (f" ({', '.join(missing)})" if missing else ""))
        return 1 if missing else 0
    print(__doc__.strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
