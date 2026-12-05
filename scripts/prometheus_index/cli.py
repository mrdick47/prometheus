"""index build|update|rebuild|verify|status|remove|query|pause|resume|cancel|jobs|fetch-model|clone|ocr"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import clone as clonemod
from . import ops
from .fsutil import safe_streams
from .config import discover_sources, drives_from, find_root, load_settings
from .embed import load_embedder
from .engine import (Cancelled, Interrupted, Log, Run, Stopper, config_signature,
                     write_control)

CMDS = ["build", "update", "rebuild", "verify", "status", "remove", "query", "pause",
        "resume", "cancel", "jobs", "fetch-model", "clone", "ocr"]


BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
POSIX_LOW_NICE = 19
# Long-running commands that honour --priority low (BAC-254: clone and verify were missing).
LOW_PRIORITY_CMDS = ("build", "update", "rebuild", "verify", "clone", "ocr")


def _windows_below_normal(k32=None, last_error=None) -> tuple[bool, str]:
    """Put this process in BELOW_NORMAL_PRIORITY_CLASS. Returns (ok, detail).

    BAC-254: the old call used ctypes.windll without prototypes, so GetCurrentProcess()'s
    pseudo-handle (-1) came back as a 32-bit int and reached SetPriorityClass as
    0x00000000FFFFFFFF on 64-bit Windows: an invalid handle. The call returned FALSE and
    nothing checked it. Declaring HANDLE/DWORD/BOOL prototypes passes the full handle, and
    the result is checked and read back with GetPriorityClass. Child processes inherit the
    class (CreateProcess passes BELOW_NORMAL on unless the child asks otherwise)."""
    import ctypes
    if k32 is None:
        from ctypes import wintypes
        # a private WinDLL instance, so these prototypes do not leak into ctypes.windll
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.GetCurrentProcess.argtypes = []
        k32.SetPriorityClass.restype = wintypes.BOOL
        k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.GetPriorityClass.restype = wintypes.DWORD
        k32.GetPriorityClass.argtypes = [wintypes.HANDLE]
        last_error = ctypes.get_last_error
    h = k32.GetCurrentProcess()
    if not k32.SetPriorityClass(h, BELOW_NORMAL_PRIORITY_CLASS):
        return False, f"SetPriorityClass failed (Windows error {last_error() if last_error else '?'})"
    got = k32.GetPriorityClass(h)
    if got != BELOW_NORMAL_PRIORITY_CLASS:
        return False, f"priority class is 0x{got:X} after SetPriorityClass, not BelowNormal"
    return True, "BelowNormal"


def _posix_nice(nice=None) -> tuple[bool, str]:
    """Raise this process's nice value to POSIX_LOW_NICE (inherited by children)."""
    nice = nice or os.nice
    cur = nice(0)
    if cur < POSIX_LOW_NICE:
        cur = nice(POSIX_LOW_NICE - cur)
    return True, f"nice {cur}"


def set_low_priority(log: Log | None = None, platform: str | None = None) -> str | None:
    """Lower CPU priority for this process and its children. Returns what was applied
    ("BelowNormal" / "nice 19"), or None after logging a warning: never fails silently."""
    platform = platform or os.name
    try:
        ok, detail = _windows_below_normal() if platform == "nt" else _posix_nice()
    except Exception as ex:  # e.g. no kernel32 / os.nice unsupported
        ok, detail = False, f"{type(ex).__name__}: {ex}"
    if ok:
        return detail
    msg = f"--priority low could not be applied ({detail}); running at normal priority"
    if log is not None:
        log.warn(msg)
    if log is None or not log.echo:
        print(f"warning: {msg}", file=sys.stderr)
    return None


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="index", description=__doc__)
    p.add_argument("command", choices=CMDS)
    p.add_argument("args", nargs="*", help="source ids, 'all', or the query text")
    p.add_argument("--drive", action="append", default=[], metavar="PATH",
                   help="extra drive root (repeatable; also PROMETHEUS_DRIVES)")
    p.add_argument("--device", choices=["auto", "cpu", "cuda"], help="override host.conf index_device")
    p.add_argument("--model", help="embedding model dir name under models/embed/")
    p.add_argument("--max-source-gb", type=float, default=0, help="skip ZIMs larger than this")
    p.add_argument("--allow-unverified", action="store_true",
                   help="also index ZIMs without a run/verified marker (tests only)")
    p.add_argument("--priority", choices=["low", "normal"], default="low")
    p.add_argument("--yes", action="store_true", help="do not ask for confirmation (remove)")
    p.add_argument("--discard", action="store_true", help="with cancel: drop partial work")
    p.add_argument("--deep", action="store_true", help="verify: re-hash every segment")
    p.add_argument("--samples", type=int, default=5, help="verify: articles to spot-check")
    p.add_argument("-k", type=int, default=5, help="query: number of hits")
    p.add_argument("--to", metavar="PATH", help="clone: target drive root")
    p.add_argument("--from", dest="src_drive", metavar="PATH",
                   help="clone: source drive root (default: the drive this script is on)")
    p.add_argument("--plan", "--dry-run", dest="plan", action="store_true",
                   help="clone: show what would be copied and why, write nothing")
    p.add_argument("--layout", choices=clonemod.LAYOUTS, default="auto",
                   help="clone: standalone (mirror) or shared (BAC-187 drive set); auto reads "
                        "prometheus-drive.json on both drives, else standalone")
    p.add_argument("--with-content", action="store_true",
                   help="clone: also copy a source's ZIM when the target lacks it")
    p.add_argument("--budget-gb", type=float, default=0,
                   help="clone: max GiB to add (content + indexes); default target free - headroom")
    p.add_argument("--headroom-gb", type=float, default=None, help="clone: free space to leave")
    p.add_argument("--replace", action="store_true",
                   help="clone: overwrite a different finished index on the target")
    p.add_argument("--no-defer", action="store_true",
                   help="build/update/rebuild/ocr: include sources listed in defer_ocr (index.conf); "
                        "a deferred source that already has an index is used normally by "
                        "verify, query, status and clone")
    p.add_argument("--max-pages", type=int, default=0,
                   help="ocr: skip PDFs with more pages than this (0 = no limit)")
    p.add_argument("--max-articles", type=int, default=0,
                   help="ocr: stop after this many PDFs (0 = all; for a trial run)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-log-file", action="store_true")
    p.add_argument("--crash-after", type=int, default=None, help=argparse.SUPPRESS)
    return p


def select(srcs, names: list[str], cmd: str, max_gb: float, log: Log, sig_state):
    want_all = not names or names == ["all"]
    out, byid = [], set(names)
    for s in sorted(srcs, key=lambda s: (s.zim.stat().st_size, s.id)):
        if not want_all and s.id not in byid:
            continue
        if s.reason:
            log.info(f"skip {s.label}: {s.reason}")
            continue
        if s.deferred and cmd in ("build", "update", "rebuild"):
            log.info(f"skip {s.label}: deferred (defer_ocr in index.conf); {cmd} it with --no-defer")
            continue
        if max_gb and s.zim.stat().st_size > max_gb * (1 << 30):
            log.info(f"skip {s.label}: ZIM {s.zim.stat().st_size / (1 << 30):.1f} GiB > "
                     f"--max-source-gb {max_gb} (queued)")
            continue
        if want_all:
            state = sig_state(s)
            if cmd == "build" and state not in ("none", "building", "failed"):
                continue
            if cmd in ("update", "rebuild") and state == "none":
                continue
        out.append(s)
    missing = byid - {s.id for s in srcs} if not want_all else set()
    for m in missing:
        log.warn(f"source not found on connected drives: {m}")
    return out


def main(argv: list[str] | None = None) -> int:
    safe_streams()      # a log line with a character the console code page lacks must not crash a run
    a = parser().parse_args(argv)
    root = find_root()
    settings = load_settings(root)
    if a.no_defer:
        settings["defer_ocr"] = ""
    drives = drives_from(root, a.drive)
    cmd = a.command
    echo_json = a.json

    log_path = None
    if (cmd in ("build", "update", "rebuild", "verify") or (cmd in ("clone", "ocr") and not a.plan)) \
            and not a.no_log_file:
        log_path = root / "run" / "logs" / "index" / f"{time.strftime('%Y%m%d-%H%M%S')}-{cmd}.log"
    log = Log(log_path)
    if cmd in ("clone", "ocr") and echo_json:
        log.echo = False   # clone --json keeps stdout pure JSON (run_cli does the same)
    if cmd in LOW_PRIORITY_CMDS:
        if a.priority == "low":
            applied = set_low_priority(log)
            if applied:
                log.info(f"priority: {applied} (--priority low)")
        else:
            log.info("priority: normal (--priority normal)")

    if cmd == "jobs":
        js = ops.jobs(drives)
        if echo_json:
            print(json.dumps(js, indent=1))
        for j in js:
            eta = j.get("eta_sec")
            print(f"{j.get('source')}@{j.get('drive')}  {j.get('mode')}  {j.get('state')}  "
                  f"entry {j.get('entry', '-')}/{j.get('total', '-')}  "
                  f"eta {int(eta) if eta else '-'}s  pid {j.get('pid')} on {j.get('host')}")
        if not js:
            print("no jobs")
        return 0

    if cmd in ("pause", "resume", "cancel"):
        names = a.args
        if not names:
            print("usage: index pause|resume|cancel <source...>", file=sys.stderr)
            return 2
        srcs = discover_sources(drives, allow_unverified=True, settings=settings)
        n = 0
        for s in srcs:
            if s.id in names or names == ["all"]:
                action = {"cancel": "cancel-discard" if a.discard else "cancel"}.get(cmd, cmd)
                write_control(s.drive, s.id, action)
                print(f"{cmd} requested for {s.label}")
                n += 1
        return 0 if n else 1

    if cmd == "clone":
        return clonemod.run_cli(a, root, settings, log)

    if cmd == "fetch-model":
        name = a.model or "bge-small-en-v1.5"
        d = ops.fetch_model(root if len(drives) == 1 else drives[0], name, log=print)
        print(f"model ready: {d}")
        return 0

    if cmd == "ocr" and a.plan:
        return ocr_plan(a, drives, settings)

    # commands that need the embedder (config signature) -------------------------
    need_emb = cmd in ("build", "update", "rebuild", "query", "verify", "status", "ocr")
    emb, sig = None, None
    if need_emb:
        try:
            emb = load_embedder(drives, a.model or settings.get("model") or None,
                                device=a.device or settings.get("index_device", "auto"),
                                threads=int(settings.get("index_threads", 0) or 0))
            sig = config_signature(emb)
        except FileNotFoundError as e:
            if cmd in ("build", "update", "rebuild", "query", "ocr"):
                log.error(str(e))
                return 1
            # status/verify still work without a model; they just cannot flag mismatch.

    if cmd == "status":
        print(ops.status(drives, settings, sig, as_json=echo_json))
        return 0

    srcs = discover_sources(drives, allow_unverified=a.allow_unverified, settings=settings)

    if cmd == "query":
        if not a.args:
            print("usage: index query <text> [-k N]", file=sys.stderr)
            return 2
        res = ops.query([s for s in srcs if not s.reason], emb, " ".join(a.args), k=a.k)
        if echo_json:
            print(json.dumps(res, indent=1))
        else:
            for r in res:
                flag = " [stale]" if r["stale"] else ""
                print(f"{r['score']:.3f}  {r['source']}  {r['title']!r}  {r['path']} "
                      f"@{r['start']}-{r['end']}{flag}\n        {r['snippet'][:160]!r}")
        return 0

    def state_of(s):
        return ops.classify(s, sig)[0]

    if cmd == "ocr":
        return ocr_run(a, drives, settings, srcs, emb, log, root)

    if cmd == "remove":
        targets = select(srcs, a.args, "remove", 0, log, state_of)
        if not a.args or a.args == ["all"]:
            print("remove needs an explicit source id", file=sys.stderr)
            return 2
        for s in targets:
            if not a.yes:
                ans = input(f"Delete index {s.index_dir}? [y/N] ") if sys.stdin.isatty() else "n"
                if ans.strip().lower() != "y":
                    print("kept")
                    continue
            ops.remove_index(s)
            print(f"removed {s.label}")
        return 0

    if cmd == "verify":
        targets = select(srcs, a.args, "verify", 0, log, lambda s: state_of(s))
        bad = 0
        results = []
        for s in targets:
            if state_of(s) == "none":
                continue
            r = ops.verify_source(s, sig, deep=a.deep, samples=a.samples, emb=emb)
            results.append(r)
            line = f"{s.label}: {r['state']}"
            for p in r["problems"]:
                line += f"\n    PROBLEM {p}"
            for n in r["notes"]:
                line += f"\n    note: {n}"
            if "self_retrieval" in r:
                line += f"\n    self-retrieval {r['self_retrieval']}"
            log.info(line)
            if r["state"] in ("corrupt", "failed"):
                bad += 1
            # stale / model-mismatch are reported but are not integrity failures
        # missing and orphaned
        full = discover_sources(drives, allow_unverified=True, settings=settings)
        for s in full:
            if not s.reason and state_of(s) == "none":
                log.warn(f"{s.label}: missing (no index yet)")
        if echo_json:
            print(json.dumps(results, indent=1))
        return 1 if bad else 0

    # build / update / rebuild ---------------------------------------------------
    targets = select(srcs, a.args, cmd, a.max_source_gb, log, state_of)
    if not targets:
        log.info("nothing to do")
        return 0
    stopper = Stopper()
    stopper.install()
    failed = 0
    for s in targets:
        if stopper.flag:
            break
        try:
            r = Run(s, cmd, emb, settings, log, stopper=stopper, crash_after=a.crash_after,
                    discard=a.discard).execute()
        except Exception as e:  # one bad source must not stop the rest
            log.error(f"{s.label}: failed: {type(e).__name__}: {e}")
            failed += 1
            continue
        log.info(f"result {json.dumps(r)}")
        if r.get("status") in ("interrupted",):
            return 130
        if r.get("status") == "cancelled":
            return 3
    return 1 if failed else 0


def _ocr_targets(a, srcs):
    want_all = not a.args or a.args == ["all"]
    out = [s for s in srcs if (want_all or s.id in a.args) and not s.reason and not s.deferred
           and (s.index_dir / "state.db").is_file()]
    return sorted(out, key=lambda s: s.id)


def ocr_plan(a, drives, settings) -> int:
    """index ocr --plan: read-only list of scanned PDFs still waiting for OCR."""
    from . import ocr as ocrmod
    srcs = discover_sources(drives, allow_unverified=a.allow_unverified, settings=settings)
    plans = []
    engines: dict = {}
    for s in _ocr_targets(a, srcs):
        try:
            if s.drive not in engines:   # what a run would use now (drive Tesseract first)
                engines[s.drive] = ocrmod.current_engine(settings, s.drive)
            plans.append({**ocrmod.plan(s, settings, engine=engines[s.drive]), "engine": engines[s.drive]})
        except Exception as e:
            plans.append({"source": s.id, "drive": str(s.drive), "error": f"{type(e).__name__}: {e}"})
    if a.json:
        print(json.dumps(plans, indent=1))
        return 0
    tot_a = tot_p = 0
    for p in plans:
        if "error" in p:
            print(f"{p['source']}@{p['drive']}: ERROR {p['error']}")
            continue
        if not p["articles"]:
            continue
        tot_a += p["articles"]
        tot_p += p["pages"]
        print(f"{p['source']}@{p['drive']}: {p['articles']} PDF(s), {p['pages']} page(s); "
              f"{p['ocr_done']} already OCR'd")
        for c in p["candidates"]:
            print(f"    {c.get('pages', '?'):>5} p  {c['bytes'] / (1 << 20):8.1f} MiB  {c['path']}"
                  + ("  (cached)" if c.get("cached") else ""))
    print(f"total: {tot_a} PDF(s), {tot_p} page(s) waiting for OCR")
    return 0


def ocr_run(a, drives, settings, srcs, emb, log, root) -> int:
    from . import ocr as ocrmod
    targets = _ocr_targets(a, srcs)
    if not targets:
        log.info("ocr: nothing to do (no finished index for the given sources)")
        return 0
    try:
        render, recognize, info = ocrmod.real_engine(settings, root)
    except ocrmod.OcrUnavailable as e:
        log.error(f"ocr: {e}")
        return 2
    stopper = Stopper("stopping after this page; Ctrl+C again to stop now")
    stopper.install()
    failed = 0
    results = []
    for s in targets:
        if stopper.flag:
            break
        try:
            r = ocrmod.OcrRun(s, emb, settings, log, stopper=stopper, render=render,
                              recognize=recognize, info=info, max_articles=a.max_articles,
                              max_pages=a.max_pages).execute()
        except Exception as e:
            log.error(f"{s.label}: OCR failed: {type(e).__name__}: {e}")
            failed += 1
            continue
        results.append(r)
        log.info(f"result {json.dumps(r)}")
        if r.get("status") == "interrupted":
            return 130
        if r.get("status") == "cancelled":
            return 3
        if r.get("status") in ("partial", "busy", "stale"):
            if (r.get("status") == "partial" and not r.get("errors")
                    and not ocrmod.partial_exit(settings)):
                log.warn(f"{s.label}: {r.get('partial_articles', 0)} article(s) finished with blank pages "
                         f"(timeouts); exit 0 because ocr_partial_exit=0")
                continue
            failed += 1
    if a.json:
        print(json.dumps(results, indent=1))
    return 1 if failed else 0


def run(argv: list[str] | None = None) -> int:
    """Entry point: main(), a hard Ctrl+C as exit code 130, and no wait for abandoned workers."""
    from . import winjob
    winjob.attach()     # Windows: children (Tesseract, etc.) die with this process; no-op elsewhere
    try:
        rc = main(argv)
    except KeyboardInterrupt:
        rc = 130
    from . import ocr
    if ocr.hung_workers():
        # A hard stop left a Tesseract call running; a normal exit would join its thread and hang.
        # Everything durable is already written (atomic writes, checkpoints), so leave now.
        for st in (sys.stdout, sys.stderr):
            try:
                st.flush()
            except Exception:
                pass
        os._exit(rc)
    return rc


if __name__ == "__main__":
    sys.exit(run())
