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
        Exit 0 when every config exists afterwards, 3 when a default is missing or a file
        was skipped (1 means python could not run it, e.g. the module is missing).

The two checks only read files; ensure-config creates missing config files and never
overwrites an existing one.
"""
from __future__ import annotations

import configparser
import ctypes
import errno
import os
import platform
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .fsutil import safe_streams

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

# errnos from os.link on file systems without hard links (exFAT: EPERM; some network and
# FUSE mounts: ENOTSUP/EOPNOTSUPP or EINVAL; a link across devices: EXDEV). Only these switch
# to the no-replace rename below; any other error is reported and nothing is placed.
NO_HARDLINK_ERRNOS = frozenset(
    e for e in (getattr(errno, n, None)
                for n in ("EPERM", "ENOTSUP", "EOPNOTSUPP", "EINVAL", "EXDEV"))
    if e is not None)
RENAME_NOREPLACE = 1          # linux/fs.h
AT_FDCWD = -100
# renameat2 syscall numbers: x86_64 316, aarch64 276 (asm-generic)
RENAMEAT2_SYSCALLS = {"x86_64": 316, "amd64": 316, "aarch64": 276, "arm64": 276}


@dataclass(frozen=True)
class ConfigResult:
    """One config file checked by ensure_configs.

    status: created | would-create | present | kept (appeared meanwhile) | skipped (could
    not be placed without risking an overwrite) | no-default.
    origin: where a created file came from, e.g. "the source drive's config/clone.conf".
    """
    name: str
    status: str
    origin: str = ""
    detail: str = ""


def _renameat2_noreplace(src: Path, dst: Path) -> bool:
    """Linux renameat2(RENAME_NOREPLACE). Returns False when it is not available."""
    if not sys.platform.startswith("linux"):
        return False
    libc = ctypes.CDLL(None, use_errno=True)
    fn = getattr(libc, "renameat2", None)
    args = (AT_FDCWD, os.fsencode(src), AT_FDCWD, os.fsencode(dst), RENAME_NOREPLACE)
    if fn is None:
        nr = RENAMEAT2_SYSCALLS.get(platform.machine().lower())
        if nr is None:
            return False
        fn = libc.syscall
        args = (nr, *args)
    rc = fn(*args)
    if rc == 0:
        return True
    err = ctypes.get_errno()
    if err == errno.ENOSYS:
        return False          # kernel without renameat2
    raise OSError(err, os.strerror(err), str(dst))


def place_new_file(tmp: Path, target: Path) -> str:
    """Move tmp to target only if target does not exist; tmp is removed on every path.

    Returns "created", or "kept" when target already exists. Raises OSError when no
    no-overwrite method is available (the caller reports it as skipped).
    1. os.link fails with FileExistsError when target exists (POSIX, and Windows on NTFS).
    2. When hard links are not supported: on Windows os.rename, which never replaces an
       existing file (exFAT included); on Linux renameat2(RENAME_NOREPLACE).
    """
    try:
        try:
            os.link(tmp, target)
            return "created"
        except FileExistsError:
            return "kept"
        except OSError as e:
            if e.errno not in NO_HARDLINK_ERRNOS:
                raise
        if os.name == "nt":
            try:
                os.rename(tmp, target)      # Windows: fails if target exists
                return "created"
            except FileExistsError:
                return "kept"
        try:
            if _renameat2_noreplace(tmp, target):
                return "created"
        except FileExistsError:
            return "kept"
        raise OSError(errno.ENOTSUP, "no rename that refuses to overwrite is available here")
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _write_temp(target: Path, data: bytes, mode_from: Path | None = None) -> Path:
    """Write data to a new, uniquely named temp file next to target, with the source's mode."""
    fd, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".new", dir=target.parent)
    if mode_from is not None and os.name != "nt":
        try:
            os.fchmod(fd, mode_from.stat().st_mode & 0o777)
        except (OSError, AttributeError):
            pass
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    return Path(name)


def _seed_source(name: str, root: Path, source_root: Path | None) -> tuple[Path, str] | None:
    """Where a missing config comes from: the source drive's own config first (clone), then
    the repo default in scripts/defaults (on the target, else on the source drive)."""
    candidates = []
    if source_root is not None and Path(source_root) != root:
        candidates.append((Path(source_root) / "config" / name,
                           f"the source drive's config/{name}"))
    candidates.append((root / "scripts" / "defaults" / name,
                       f"the repo default (scripts/defaults/{name})"))
    if source_root is not None:
        candidates.append((Path(source_root) / "scripts" / "defaults" / name,
                           f"the repo default (source drive scripts/defaults/{name})"))
    for path, origin in candidates:
        if path.is_file():
            return path, origin
    return None


def ensure_configs(root: Path, plan_only: bool = False,
                   source_root: Path | None = None) -> list[ConfigResult]:
    """Create config files missing on a drive (never overwrites an existing file).

    Each missing file is seeded from the source drive's own config when source_root is given
    (the clone), else from the repo default in scripts/defaults. Returns one ConfigResult per
    config file.
    """
    root = Path(root)
    results = []
    for name in CONFIG_FILES:
        target = root / "config" / name
        if target.exists():
            results.append(ConfigResult(name, "present"))
            continue
        seed = _seed_source(name, root, source_root)
        if seed is None:
            results.append(ConfigResult(name, "no-default"))
            continue
        src, origin = seed
        if plan_only:
            results.append(ConfigResult(name, "would-create", origin))
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = _write_temp(target, src.read_bytes(), src)
        try:
            status = place_new_file(tmp, target)
        except OSError as e:
            results.append(ConfigResult(name, "skipped", origin, str(e)))
            continue
        results.append(ConfigResult(name, status, origin if status == "created" else ""))
    return results


def describe_config_result(r: ConfigResult, where: str = "") -> str | None:
    """Log line for one result, or None when there is nothing to say (already present)."""
    if r.status in ("created", "would-create"):
        verb = "created it" if r.status == "created" else "would create it"
        return f"config/{r.name} was missing{where}: {verb} from {r.origin}"
    if r.status == "kept":
        return f"config/{r.name} appeared meanwhile{where}: kept the existing file"
    if r.status == "skipped":
        return (f"config/{r.name} is missing{where} and was not created: {r.detail}; "
                "nothing was overwritten")
    if r.status == "no-default":
        return f"config/{r.name} is missing{where} and there is no default in scripts/defaults"
    return None


def summarize_config_results(results: list[ConfigResult]) -> str:
    counts: dict[str, int] = {}
    for r in results:
        counts[r.status] = counts.get(r.status, 0) + 1
    labels = (("created", "created"), ("would-create", "would create"),
              ("present", "already present"), ("kept", "kept existing"),
              ("skipped", "skipped"), ("no-default", "no default"))
    return "config: " + ", ".join(f"{label} {counts[k]}" for k, label in labels if counts.get(k))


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
        results = ensure_configs(Path(argv[1]), plan_only=len(argv) == 3)
        for r in results:
            line = describe_config_result(r)
            if line:
                print(line)
        summary = summarize_config_results(results)
        print(summary if summary != "config: " else "config: nothing to do")
        # 3, not 1: python itself exits 1 when it cannot load the module, so the shell
        # launchers can tell "skipped / no default" (3) from "ensure-config did not run" (1).
        return 3 if any(r.status in ("no-default", "skipped") for r in results) else 0
    print(__doc__.strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
