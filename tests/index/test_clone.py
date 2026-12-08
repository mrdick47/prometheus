"""`index clone`: drive-to-drive index copy (standalone mirror and shared BAC-187 layouts)."""
import json
import os
import shutil
import threading
import time
from pathlib import Path

import pytest
from conftest import Env, page_html

from prometheus_index import cli, ops
from prometheus_index.clone import (DRIVE_MARKER, Cloner, Options, build_plan, detect_layout,
                                    fit_plan, inspect_index, zim_uuid)
from prometheus_index.engine import Log, Run, SimulatedCrash, config_signature, job_path, write_control
from prometheus_index.fsutil import sha256_file
from prometheus_index.store import IndexStore

GIB = 1 << 30


class MemLog(Log):
    def __init__(self):
        super().__init__(None, echo=False)
        self.lines = []

    def _w(self, level, msg):
        self.lines.append(f"[{level}] {msg}")

    def text(self):
        return "\n".join(self.lines)


def pages(tag, n=8):
    return {f"A/{tag}{i}": page_html(f"{tag}{i}") for i in range(n)}


class Pair:
    """J (source drive, indexes built) and I (target drive)."""

    def __init__(self, tmp_path):
        self.j = Env(tmp_path / "J")
        self.i = Env(tmp_path / "I")
        self.log = MemLog()

    def source(self, name, tag, on_target=True, build=True):
        s = self.j.zim(name=f"{name}_en_2026-01.zim", pages=pages(tag))
        if build:
            assert Run(s, "build", self.j.emb, self.j.settings, Log(None, echo=False)).execute()["status"] == "ok"
        if on_target:
            self.put_on_target(s)
        return s

    def put_on_target(self, s):
        (self.i.root / "library").mkdir(parents=True, exist_ok=True)
        shutil.copy2(s.zim, self.i.root / "library" / s.zim.name)
        marker = f"{s.zim.name}.verified.json"
        shutil.copy2(self.j.root / "run" / "verified" / marker, self.i.root / "run" / "verified" / marker)

    def opts(self, **kw):
        kw.setdefault("headroom_bytes", 0)
        return Options(self.j.root, self.i.root, **kw)

    def plan(self, **kw):
        return build_plan(self.opts(**kw), self.log, self.j.settings)

    def cloner(self, plan, **kw):
        c = Cloner(plan, self.j.settings, self.log, **kw)
        c.ctl_interval = 0.0
        return c

    def clone(self, **kw):
        p = self.plan(**kw)
        c = self.cloner(p)
        return p, c.run(), c

    def target_index(self, sid):
        return self.i.root / "index" / sid


@pytest.fixture
def pair(tmp_path):
    return Pair(tmp_path)


def tree_hash(d: Path):
    return {p.name: sha256_file(p) for p in sorted(Path(d).iterdir()) if p.is_file() and p.name != ".clone.json"}


def by_id(plan, sid):
    return next(i for i in plan.items if i.id == sid)


def idx_bytes(src):
    return inspect_index(src.index_dir)["bytes"]


# ---- match -> copy ------------------------------------------------------------
def test_zim_uuid_reads_header(pair):
    s = pair.source("alpha", "alpha")
    from libzim.reader import Archive
    assert zim_uuid(s.zim) == str(Archive(str(s.zim)).uuid)
    assert zim_uuid(Path(__file__)) is None


def test_matching_zim_copies_index_verified(pair):
    s = pair.source("alpha", "alpha")
    before = tree_hash(s.index_dir)
    plan, code, _c = pair.clone()
    assert code == 0 and by_id(plan, s.id).status == "copied"
    t = pair.target_index(s.id)
    assert tree_hash(t) == before   # byte-identical to source
    st = IndexStore(t, readonly=True)
    assert st.verify_files(deep=True) == []
    st.close()
    assert ops.classify(Source_on(pair.i, s), config_signature(pair.j.emb))[0] == "up to date"
    # nothing left behind, source untouched, target ZIM untouched
    assert sorted(p.name for p in (pair.i.root / "index").iterdir() if p.name.startswith(".")) == []
    assert tree_hash(s.index_dir) == before
    assert not list(t.glob("*.tmp"))
    # second run is a no-op
    plan2, code2, _ = pair.clone()
    assert code2 == 0 and by_id(plan2, s.id).status == "up-to-date"


def Source_on(env, s):
    from prometheus_index.config import Source
    return Source(id=s.id, drive=env.root, zim=env.root / "library" / s.zim.name)


# ---- ZIM mismatch -> not copied, flagged ---------------------------------------
def test_zim_mismatch_is_skipped_and_flagged(pair):
    a = pair.source("alpha", "alpha")
    b = pair.source("bravo", "bravo", on_target=False)
    # target has a different build of bravo (same name, other content)
    other = Env(pair.i.root.parent / "scratch").zim(name=b.zim.name, pages=pages("different")).zim
    (pair.i.root / "library").mkdir(parents=True, exist_ok=True)
    shutil.copy2(other, pair.i.root / "library" / b.zim.name)
    plan, code, _ = pair.clone()
    assert code == 0
    assert by_id(plan, a.id).status == "copied"
    ib = by_id(plan, b.id)
    assert ib.status == "skipped" and ib.reason.startswith("zim-differs")
    assert not pair.target_index(b.id).exists()
    assert "zim-differs" in pair.log.text() or ib.reason


def test_target_zim_with_other_version_name_is_a_mismatch(pair):
    a = pair.source("alpha", "alpha", on_target=False)
    z = Env(pair.i.root.parent / "scratch2").zim(name="alpha_en_2025-06.zim", pages=pages("old")).zim
    (pair.i.root / "library").mkdir(parents=True, exist_ok=True)
    shutil.copy2(z, pair.i.root / "library" / z.name)
    plan = pair.plan()
    assert by_id(plan, a.id).reason.startswith("zim-differs")


# ---- priority preset ------------------------------------------------------------
def test_priority_preset_filters_and_orders(pair):
    pair.source("alpha", "alpha")
    pair.source("bravo", "bravo")
    pair.source("charlie", "charlie")
    (pair.i.root / "config").mkdir()
    (pair.i.root / "config" / "clone.conf").write_text(
        "[clone]\nsources=bravo_en, alpha_en\n")
    plan = pair.plan()
    assert [i.id for i in plan.items] == ["bravo_en", "alpha_en"]       # priority order, charlie dropped
    assert "charlie_en: not in the target's priority preset" in pair.log.text()
    _p, code, _ = pair.clone()
    assert code == 0
    assert pair.target_index("bravo_en").exists() and pair.target_index("alpha_en").exists()
    assert not pair.target_index("charlie_en").exists()


def test_preset_glob_and_positional_filter(pair):
    pair.source("alpha", "alpha")
    pair.source("alphabet", "abc")
    pair.source("bravo", "bravo")
    (pair.i.root / "config").mkdir()
    (pair.i.root / "config" / "clone.conf").write_text("[clone]\nsources=alpha*\n")
    assert sorted(i.id for i in pair.plan().items) == ["alpha_en", "alphabet_en"]
    assert [i.id for i in pair.plan(only=["alpha_en"]).items] == ["alpha_en"]


def test_unverified_and_unbuilt_deferred_sources_never_cloned(pair):
    pair.source("alpha", "alpha", build=False)
    pair.j.settings["defer_ocr"] = "alpha_en"
    assert pair.plan().items == []


def test_deferred_source_built_on_purpose_is_an_ordinary_index(pair):
    """Phase 2 (Survivor Library): defer_ocr keeps `all` runs from starting it, but once it was
    built with --no-defer, verify / query / status / clone / RAG use it like any other index;
    build, update, rebuild and ocr still need --no-defer."""
    from types import SimpleNamespace
    from prometheus_index.config import discover_sources
    s = pair.source("alpha", "alpha")                      # built (as `build --no-defer` would)
    pair.j.settings["defer_ocr"] = "alpha_en"
    [src] = discover_sources([pair.j.root], settings=pair.j.settings)
    assert src.deferred and not src.reason
    assert [(i.id, i.action) for i in pair.plan().items] == [("alpha_en", "copy")]
    for cmd in ("build", "update", "rebuild"):
        log = MemLog()
        assert cli.select([src], ["alpha_en"], cmd, 0, log, lambda _s: "ok") == []
        assert any(f"{cmd} it with --no-defer" in m for m in log.lines), log.lines
    assert cli.select([src], ["alpha_en"], "verify", 0, MemLog(), lambda _s: "ok") == [src]
    assert cli._ocr_targets(SimpleNamespace(args=["alpha_en"]), [src]) == []
    # --no-defer (cli clears defer_ocr) makes it a plain source again for every command
    [plain] = discover_sources([pair.j.root], settings=dict(pair.j.settings, defer_ocr=""))
    assert not plain.deferred and cli._ocr_targets(SimpleNamespace(args=["alpha_en"]), [plain]) == [plain]
    assert cli.select([plain], ["alpha_en"], "update", 0, MemLog(), lambda _s: "ok") == [plain]
    _ = s


# ---- standalone vs shared ---------------------------------------------------------
def test_standalone_skips_source_without_local_content_shared_copies_it(pair):
    s = pair.source("alpha", "alpha", on_target=False)
    sp = pair.plan(layout="standalone")
    it = by_id(sp, s.id)
    assert it.action == "skip" and it.reason.startswith("no-local-content")
    _p, code, _ = pair.clone(layout="standalone")
    assert code == 0 and not pair.target_index(s.id).exists()
    # shared: index copied, ZIM stays on the other drive
    plan, code, _ = pair.clone(layout="shared")
    assert code == 0 and by_id(plan, s.id).status == "copied"
    assert pair.target_index(s.id).exists()
    assert not (pair.i.root / "library" / s.zim.name).exists()
    assert IndexStore(pair.target_index(s.id), readonly=True).verify_files(deep=True) == []


def test_layout_detection_from_drive_markers_and_safe_default(pair, tmp_path):
    log = MemLog()
    assert detect_layout(pair.j.root, pair.i.root, "auto", "auto", log) == "standalone"
    (pair.j.root / DRIVE_MARKER).write_text(json.dumps({"set_id": "S1", "drive_id": "j"}))
    assert detect_layout(pair.j.root, pair.i.root, "auto", "auto", log) == "standalone"   # one marker only
    (pair.i.root / DRIVE_MARKER).write_text(json.dumps({"set_id": "OTHER", "drive_id": "i"}))
    assert detect_layout(pair.j.root, pair.i.root, "auto", "auto", log) == "standalone"
    (pair.i.root / DRIVE_MARKER).write_text(json.dumps({"set_id": "S1", "drive_id": "i"}))
    assert detect_layout(pair.j.root, pair.i.root, "auto", "auto", log) == "shared"
    assert detect_layout(pair.j.root, pair.i.root, "standalone", "auto", log) == "standalone"  # flag wins
    assert detect_layout(pair.j.root, pair.i.root, "auto", "standalone", log) == "standalone"  # preset wins markers


def test_shared_layout_via_markers_copies_index_without_content(pair):
    s = pair.source("alpha", "alpha", on_target=False)
    for env, d in ((pair.j, "j"), (pair.i, "i")):
        (env.root / DRIVE_MARKER).write_text(json.dumps({"set_id": "S1", "drive_id": d}))
    plan, code, _ = pair.clone()           # layout auto
    assert plan.layout == "shared" and code == 0 and pair.target_index(s.id).exists()


def test_with_content_copies_zim_marker_and_index(pair):
    s = pair.source("alpha", "alpha", on_target=False)
    plan, code, _ = pair.clone(layout="standalone", with_content=True)
    assert code == 0 and by_id(plan, s.id).copy_zim
    z = pair.i.root / "library" / s.zim.name
    assert sha256_file(z) == sha256_file(s.zim)
    assert (pair.i.root / "run" / "verified" / (s.zim.name + ".verified.json")).is_file()
    assert not list((pair.i.root / "library").glob("*.tmp"))
    assert pair.target_index(s.id).exists()


# ---- fit budget: content + index together --------------------------------------
def test_budget_counts_index_bytes_with_content(pair):
    s = pair.source("alpha", "alpha", on_target=False)
    z, ix = s.zim.stat().st_size, idx_bytes(s)
    assert ix > 0
    # fits without its index but not with it -> excluded
    plan = pair.plan(layout="standalone", with_content=True, budget_bytes=z + ix - 1)
    it = by_id(plan, s.id)
    assert it.action == "excluded" and "over budget" in it.reason and it.cost == z + ix
    _p, code, _ = pair.clone(layout="standalone", with_content=True, budget_bytes=z + ix - 1)
    assert not (pair.i.root / "library" / s.zim.name).exists() and not pair.target_index(s.id).exists()
    # exactly content + index fits
    plan = pair.plan(layout="standalone", with_content=True, budget_bytes=z + ix)
    assert by_id(plan, s.id).action == "copy"


def test_budget_counts_index_bytes_in_shared_layout_and_skips_to_next(pair):
    big = pair.source("alpha", "a" * 1, on_target=False)
    small = pair.source("bravo", "b", on_target=False)
    # make "big" actually bigger: more pages
    pages_big = {f"A/x{i}": page_html(f"x{i}", n=20) for i in range(240)}
    s3 = pair.j.zim(name="zulu_en_2026-01.zim", pages=pages_big)
    Run(s3, "build", pair.j.emb, pair.j.settings, Log(None, echo=False)).execute()
    sizes = {"zulu_en": idx_bytes(s3), "alpha_en": idx_bytes(big), "bravo_en": idx_bytes(small)}
    assert sizes["zulu_en"] > sizes["alpha_en"]
    (pair.i.root / "config").mkdir(parents=True, exist_ok=True)
    (pair.i.root / "config" / "clone.conf").write_text("[clone]\nsources=zulu_en,alpha_en,bravo_en\n")
    budget = sizes["alpha_en"] + sizes["bravo_en"]            # not enough for zulu's index first
    plan = pair.plan(layout="shared", budget_bytes=budget)
    assert by_id(plan, "zulu_en").action == "excluded"
    assert by_id(plan, "alpha_en").action == "copy" and by_id(plan, "bravo_en").action == "copy"
    assert all(i.zim_bytes and not i.copy_zim for i in plan.items)    # ZIM bytes not charged in shared
    assert sum(i.cost for i in plan.items if i.action == "copy") <= budget


def test_fit_plan_unit():
    from prometheus_index.clone import Item
    a = Item("a", "a.zim", copy_zim=True, zim_bytes=100, index_bytes=30)
    b = Item("b", "b.zim", copy_zim=False, zim_bytes=500, index_bytes=40)
    c = Item("c", "c.zim", action="up-to-date", index_bytes=0)
    used = fit_plan([a, b, c], 120)
    assert (a.action, b.action, c.action) == ("excluded", "copy", "up-to-date") and used == 40


def test_default_budget_is_free_space_minus_headroom(pair, monkeypatch):
    pair.source("alpha", "alpha")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10 * GIB, 0, 3 * GIB))
    p = pair.plan(headroom_bytes=1 * GIB)
    assert p.budget == 2 * GIB and p.free == 3 * GIB


# ---- existing target index -----------------------------------------------------
def test_different_target_index_needs_replace(pair):
    s = pair.source("alpha", "alpha")
    # target index built with another model/config
    ts = Source_on(pair.i, s)
    from prometheus_index.embed import HashEmbedder
    other = HashEmbedder({"dim": 16})
    Run(ts, "build", other, pair.i.settings, Log(None, echo=False)).execute()
    assert by_id(pair.plan(), s.id).action == "skip"
    plan, code, _ = pair.clone(replace=True)
    assert code == 0 and by_id(plan, s.id).status == "copied"
    assert IndexStore(pair.target_index(s.id), readonly=True).get("sig") == config_signature(pair.j.emb)
    assert not (pair.i.root / "index" / f".{s.id}.old").exists()


def test_partial_target_build_is_replaced(pair):
    s = pair.source("alpha", "alpha")
    ts = Source_on(pair.i, s)
    with pytest.raises(SimulatedCrash):
        Run(ts, "build", pair.i.emb, pair.i.settings, Log(None, echo=False), crash_after=1).execute()
    assert inspect_index(ts.index_dir)["state"] == "incomplete"
    plan, code, _ = pair.clone()
    assert code == 0 and inspect_index(ts.index_dir)["state"] == "ready"


# ---- interrupted copy resumes; torn partial file ---------------------------------
def small_chunks(c):
    c.chunk = 256
    return c


def test_interrupted_copy_resumes_not_restarts(pair):
    s = pair.source("alpha", "alpha")
    plan = pair.plan()
    c = small_chunks(pair.cloner(plan))
    n = {"k": 0}

    def crash(_id, _b):
        n["k"] += 1
        if n["k"] == 40:
            raise SimulatedCrash()
    c.hooks["chunk"] = crash
    with pytest.raises(SimulatedCrash):
        c.run()
    cd = pair.i.root / "index" / f".{s.id}.clone"
    assert cd.is_dir() and not pair.target_index(s.id).exists()          # never looks complete
    assert json.loads((cd / ".clone.json").read_text())["verified"] is False
    assert not ops.classify(Source_on(pair.i, s), None)[0] == "up to date"
    # a half-written file with a torn tail
    parts = sorted(cd.glob("*.tmp"))
    for p in parts:
        with open(p, "ab") as f:
            f.write(b"\xde\xad" * 50)
    pair.log.lines.clear()
    plan2 = pair.plan()
    c2 = small_chunks(pair.cloner(plan2))
    assert c2.run() == 0
    assert "resuming" in pair.log.text()
    assert tree_hash(pair.target_index(s.id)) == tree_hash(s.index_dir)
    assert not cd.exists()


def test_source_changed_between_runs_restarts_clean(pair):
    s = pair.source("alpha", "alpha")
    c = small_chunks(pair.cloner(pair.plan()))
    n = {"k": 0}

    def crash(_i, _b):
        n["k"] += 1
        if n["k"] == 30:
            raise SimulatedCrash()
    c.hooks["chunk"] = crash
    with pytest.raises(SimulatedCrash):
        c.run()
    # source gets updated meanwhile (new ZIM content + update)
    z = pair.j.zim(name=s.zim.name, pages=pages("fresh", 9))
    pair.put_on_target(s)
    Run(s, "rebuild", pair.j.emb, pair.j.settings, Log(None, echo=False)).execute()
    pair.log.lines.clear()
    p2, code, _ = pair.clone()
    assert code == 0 and "discarding unusable partial clone" in pair.log.text()
    assert tree_hash(pair.target_index(s.id)) == tree_hash(s.index_dir)
    _ = z


# ---- verify catches corruption -------------------------------------------------------
def corrupt(path: Path):
    b = bytearray(path.read_bytes())
    b[len(b) // 2] ^= 0xFF
    path.write_bytes(bytes(b))


def test_verify_repairs_a_file_corrupted_once(pair):
    s = pair.source("alpha", "alpha")
    c = pair.cloner(pair.plan())
    seen = {"done": False}

    def hook(path):
        if not seen["done"] and path.name.startswith("seg-"):
            seen["done"] = True
            corrupt(path)
    c.hooks["after_copy"] = hook
    assert c.run() == 0
    assert "verify found" in pair.log.text()
    assert tree_hash(pair.target_index(s.id)) == tree_hash(s.index_dir)


def test_verify_failure_never_publishes_index(pair):
    s = pair.source("alpha", "alpha")
    c = pair.cloner(pair.plan())
    c.hooks["after_copy"] = lambda path: corrupt(path) if path.name.startswith("seg-000001") else None
    assert c.run() == 1
    it = c.plan.items[0]
    assert it.status == "failed" and "VerifyFailed" in it.detail
    assert not pair.target_index(s.id).exists()
    assert not (pair.i.root / "index" / f".{s.id}.clone").exists()       # staging removed, redo next run
    # next run (no fault) succeeds
    assert pair.clone()[1] == 0 and pair.target_index(s.id).exists()


def test_corrupt_source_is_not_propagated_and_not_modified(pair):
    s = pair.source("alpha", "alpha")
    seg = sorted(s.index_dir.glob("seg-*.vec"))[0]
    corrupt(seg)                      # same size: quick checks pass, checksum does not
    before = tree_hash(s.index_dir)
    plan, code, _ = pair.clone()
    assert code == 1 and plan.items[0].status == "failed"
    assert "SourceCorrupt" in plan.items[0].detail
    assert not pair.target_index(s.id).exists()
    assert tree_hash(s.index_dir) == before


# ---- unplugged drive -------------------------------------------------------------------
def test_unplugged_target_stops_cleanly_and_resumes_after_replug(pair, tmp_path):
    pair.source("alpha", "alpha")
    pair.source("bravo", "bravo")
    before = {x: tree_hash(Path(pair.j.root / "index" / x)) for x in ("alpha_en", "bravo_en")}
    plan = pair.plan()
    first = plan.items[0].id
    c = small_chunks(pair.cloner(plan))
    unplugged = tmp_path / "I_unplugged"
    n = {"k": 0}

    def pull(_id, _b):
        n["k"] += 1
        if n["k"] == 25:
            os.rename(pair.i.root, unplugged)       # drive vanishes mid copy
    c.hooks["chunk"] = pull
    code = c.run()
    assert code == 4
    assert [i.status for i in plan.items] == ["unplugged", "not-run"]
    assert "unplugged" in pair.log.text()
    assert not pair.i.root.exists()
    for x, h in before.items():                      # source index never touched
        assert tree_hash(pair.j.root / "index" / x) == h
    assert not (pair.j.root / "index" / f"{first}.lock").exists()   # source lock released
    os.rename(unplugged, pair.i.root)               # replug
    staging = pair.i.root / "index" / f".{first}.clone"
    assert staging.is_dir() and not pair.target_index(first).exists()
    # the lock file on the unplugged drive could not be removed; its owner (this test's
    # "previous process") is gone, which is what a real rerun sees
    lock = pair.i.root / "index" / f"{first}.lock"
    if lock.exists():
        lock.write_text(json.dumps({"host": "x", "pid": 2 ** 22 + 99, "heartbeat": 0}))
    pair.log.lines.clear()
    plan2, code2, _ = pair.clone()
    assert code2 == 0, (pair.log.text(), [(i.id, i.status, i.detail) for i in plan2.items])
    assert [i.status for i in plan2.items] == ["copied", "copied"]
    assert "resuming" in pair.log.text()
    for x in before:
        assert tree_hash(pair.target_index(x)) == tree_hash(pair.j.root / "index" / x)


def test_target_missing_at_start_is_an_error(pair, tmp_path):
    pair.source("alpha", "alpha")
    shutil.rmtree(pair.i.root)
    from prometheus_index.clone import CloneError
    with pytest.raises(CloneError, match="not found"):
        pair.plan()


# ---- pause / cancel (BAC-189 control files) -------------------------------------------------
def test_pause_then_resume(pair):
    s = pair.source("alpha", "alpha")
    plan = pair.plan()
    c = small_chunks(pair.cloner(plan))
    write_control(pair.j.root, s.id, "pause")
    out = {}
    t = threading.Thread(target=lambda: out.update(code=c.run()))
    t.start()
    j = {}
    for _ in range(200):
        p = job_path(pair.i.root, s.id)
        j = json.loads(p.read_text()) if p.exists() else {}
        if j.get("state") == "paused":
            break
        time.sleep(0.05)
    assert j.get("state") == "paused" and j.get("mode") == "clone"
    assert not pair.target_index(s.id).exists()
    write_control(pair.j.root, s.id, "resume")
    t.join(timeout=30)
    assert out.get("code") == 0 and pair.target_index(s.id).exists()


def test_pause_file_on_target_drive_also_works(pair):
    s = pair.source("alpha", "alpha")
    c = small_chunks(pair.cloner(pair.plan()))
    write_control(pair.i.root, s.id, "cancel")      # `index cancel --drive <target>` writes it there
    assert c.run() == 3
    assert c.plan.items[0].status == "cancelled"
    assert (pair.i.root / "index" / f".{s.id}.clone").is_dir()      # progress kept
    assert pair.clone()[1] == 0


def test_cancel_discard_removes_staging(pair):
    s = pair.source("alpha", "alpha")
    c = small_chunks(pair.cloner(pair.plan()))
    write_control(pair.j.root, s.id, "cancel-discard")
    assert c.run() == 3
    assert not (pair.i.root / "index" / f".{s.id}.clone").exists()
    assert not pair.target_index(s.id).exists()


def test_stop_signal_checkpoints_and_exit_130(pair):
    s = pair.source("alpha", "alpha")
    c = small_chunks(pair.cloner(pair.plan()))
    c.stopper.install = lambda: None
    c.stopper.flag = True
    assert c.run() == 130
    assert pair.clone()[1] == 0


def test_running_index_job_on_source_blocks_clone(pair):
    from prometheus_index.lockfile import SourceLock
    s = pair.source("alpha", "alpha")
    lk = SourceLock(s.lock_path)
    lk.acquire()
    try:
        plan, code, _ = pair.clone()
    finally:
        lk.release()
    assert code == 1 and plan.items[0].status == "locked"
    assert not pair.target_index(s.id).exists()


# ---- plan mode and CLI ---------------------------------------------------------------------------
def snapshot(root: Path):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*"))


def test_plan_mode_writes_nothing(pair, monkeypatch, capsys):
    s = pair.source("alpha", "alpha")
    pair.source("bravo", "bravo", on_target=False)
    monkeypatch.setattr(cli, "find_root", lambda *a, **k: pair.j.root)
    monkeypatch.setattr(cli, "load_settings", lambda root: pair.j.settings)
    pre_i, pre_j = snapshot(pair.i.root), snapshot(pair.j.root)
    assert cli.main(["clone", "--to", str(pair.i.root), "--plan", "--headroom-gb", "0"]) == 0
    out = capsys.readouterr().out
    assert "alpha_en" in out and "no-local-content" in out and "nothing was written" in out
    assert snapshot(pair.i.root) == pre_i and snapshot(pair.j.root) == pre_j
    assert cli.main(["clone", "--to", str(pair.i.root), "--dry-run", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert {i["source"]: i["action"] for i in data["items"]} == {"alpha_en": "copy", "bravo_en": "skip"}
    _ = s


def test_cli_clone_runs_and_logs_summary(pair, monkeypatch, capsys):
    pair.source("alpha", "alpha")
    pair.source("bravo", "bravo", on_target=False)
    monkeypatch.setattr(cli, "find_root", lambda *a, **k: pair.j.root)
    monkeypatch.setattr(cli, "load_settings", lambda root: pair.j.settings)
    assert cli.main(["clone", "--to", str(pair.i.root), "--headroom-gb", "0"]) == 0
    out = capsys.readouterr().out
    assert "clone summary" in out and "copied 1" in out and "skipped 1" in out
    logs = list((pair.j.root / "run" / "logs" / "index").glob("*-clone.log"))
    assert len(logs) == 1 and "clone summary" in logs[0].read_text()
    assert pair.target_index("alpha_en").exists() and not pair.target_index("bravo_en").exists()
    # usage / bad target
    assert cli.main(["clone"]) == 2
    assert cli.main(["clone", "--to", str(pair.i.root / "nope")]) == 2
    assert cli.main(["clone", "--to", str(pair.j.root)]) == 2          # same drive


def test_cli_exit_code_4_when_unplugged(pair, monkeypatch, tmp_path):
    s = pair.source("alpha", "alpha")
    monkeypatch.setattr(cli, "find_root", lambda *a, **k: pair.j.root)
    monkeypatch.setattr(cli, "load_settings", lambda root: pair.j.settings)
    orig = Cloner._copy

    def pulled(self, it, locks, src, tmp):
        os.rename(pair.i.root, tmp_path / "gone")
        return orig(self, it, locks, src, tmp)
    monkeypatch.setattr(Cloner, "_copy", pulled)
    assert cli.main(["clone", "--to", str(pair.i.root), "--headroom-gb", "0"]) == 4
    _ = s


def test_shipped_clone_conf_is_the_deployed_i_preset():
    # CoS review (BAC-260): the repo file is J:\config\clone.conf (38 sources) plus the five
    # Phase 2 sources, instead of the old all-defaults template; see test_deploy_guard.py.
    from prometheus_index.clone import load_preset
    repo = Path(__file__).resolve().parents[2]
    p = load_preset(repo / "nonexistent-target", repo)
    assert len(p.sources) == 43 and p.layout == "standalone" and p.budget_gb == 0 and p.headroom_gb == 25


# ---- BAC-251: stale target index (same ZIM and sig, different result) ----------------
def build_target(pair, s, monkeypatch=None, fail_tags=(), extractor=None):
    """Build the target's own index from its copy of the ZIM, optionally failing some
    entries (like armypubs before the cryptography fix) or with another extractor id."""
    from prometheus_index import engine, extract
    ts = Source_on(pair.i, s)
    with pytest.MonkeyPatch.context() as mp:
        if fail_tags:
            orig = extract.entry_to_text

            def flaky(mt, content):
                if any(t.encode() in bytes(content) for t in fail_tags):
                    raise RuntimeError("DependencyError: cryptography>=3.1 is required for AES algorithm")
                return orig(mt, content)
            mp.setattr(engine.extract, "entry_to_text", flaky)
        if extractor:
            mp.setattr(engine.extract, "EXTRACTOR_VERSION", extractor)
        res = Run(ts, "build", pair.i.emb, pair.i.settings, Log(None, echo=False)).execute()
    assert res["status"] == "ok"
    return ts


def test_stale_fields_unit():
    from prometheus_index.clone import stale_fields
    src = {"extractor": "html-v1+pdf-pypdf-v1+ft", "chunks": 291751, "bytes": 125695216, "errors": "0"}
    assert stale_fields(src, dict(src)) == []
    assert stale_fields(src, {**src, "errors": 0}) == []            # "0" vs 0 is equal
    tgt = {"extractor": "html-v1+pdf-pypdf-v1", "chunks": 288387, "bytes": 124120240, "errors": "1237"}
    assert stale_fields(src, tgt) == ["extractor html-v1+pdf-pypdf-v1 != html-v1+pdf-pypdf-v1+ft",
                                      "chunks 288387 != 291751", "bytes 124120240 != 125695216",
                                      "errors 1237 != 0"]
    assert stale_fields(src, {**src, "extractor": None}) == [
        "extractor missing != html-v1+pdf-pypdf-v1+ft"]


def test_sig_core_drops_only_the_extractor():
    from prometheus_index.clone import sig_core
    a = "bge|onnx:bge:1|384|int8|html-v1+pdf-pypdf-v1+ft|chunk1200"
    b = "bge|onnx:bge:1|384|int8|html-v1+pdf-pypdf-v1|chunk1200"
    c = "bge|onnx:bge:1|384|int8|html-v1+pdf-pypdf-v1+ft|chunk800"
    assert sig_core(a) == sig_core(b) != sig_core(c)
    assert sig_core(None) is None and sig_core("odd") == "odd"


def test_target_index_with_failed_entries_is_stale_and_recopied(pair):
    """armypubs on I: same ZIM, same sig, but 2 entries failed -> fewer chunks, errors>0."""
    s = pair.source("alpha", "alpha")
    ts = build_target(pair, s, fail_tags=("alpha3", "alpha5"))
    t0, s0 = inspect_index(ts.index_dir), inspect_index(s.index_dir)
    assert t0["state"] == "ready" and t0["sig"] == s0["sig"] and t0["zim_uuid"] == s0["zim_uuid"]
    assert t0["chunks"] < s0["chunks"] and int(t0["errors"]) == 2 and int(s0["errors"]) == 0
    it = by_id(pair.plan(), s.id)
    assert it.action == "copy" and it.index_bytes == s0["bytes"]       # charged to the budget
    assert "stale target index" in it.note and f"chunks {t0['chunks']} != {s0['chunks']}" in it.note
    assert "errors 2 != 0" in it.note and "recopy replaces it" in it.note
    before = tree_hash(s.index_dir)
    plan, code, _ = pair.clone()                                       # no --replace needed
    assert code == 0 and by_id(plan, s.id).status == "copied"
    assert tree_hash(ts.index_dir) == before
    assert not [p for p in (pair.i.root / "index").iterdir() if p.name.startswith(".")]
    plan2, code2, _ = pair.clone()
    assert code2 == 0 and by_id(plan2, s.id).status == "up-to-date"


def test_old_extractor_target_index_is_stale_and_recopied(pair):
    s = pair.source("alpha", "alpha")
    ts = build_target(pair, s, extractor="html-v1+pdf-pypdf-v0")
    t0, s0 = inspect_index(ts.index_dir), inspect_index(s.index_dir)
    assert t0["sig"] != s0["sig"] and t0["extractor"] == "html-v1+pdf-pypdf-v0"
    it = by_id(pair.plan(), s.id)
    assert it.action == "copy" and "old extractor" in it.note
    assert f"extractor html-v1+pdf-pypdf-v0 != {s0['extractor']}" in it.note
    plan, code, _ = pair.clone()
    assert code == 0 and by_id(plan, s.id).status == "copied"
    t1 = inspect_index(ts.index_dir)
    assert t1["sig"] == s0["sig"] and t1["extractor"] == s0["extractor"]
    assert tree_hash(ts.index_dir) == tree_hash(s.index_dir)


def test_bytes_only_difference_is_stale(pair):
    import sqlite3
    s = pair.source("alpha", "alpha")
    pair.clone()
    db = sqlite3.connect(str(pair.target_index(s.id) / "state.db"))
    db.execute("INSERT INTO meta(k,v) VALUES('padding', ?)", ("x" * 200_000,))
    db.commit()
    db.close()
    t0, s0 = inspect_index(pair.target_index(s.id)), inspect_index(s.index_dir)
    assert t0["state"] == "ready" and t0["chunks"] == s0["chunks"] and t0["bytes"] > s0["bytes"]
    it = by_id(pair.plan(), s.id)
    assert it.action == "copy" and f"bytes {t0['bytes']} != {s0['bytes']}" in it.note
    assert "chunks" not in it.note and "errors" not in it.note
    plan, code, _ = pair.clone()
    assert code == 0 and by_id(plan, s.id).status == "copied"
    assert inspect_index(pair.target_index(s.id))["bytes"] == s0["bytes"]


def test_plan_output_says_why_each_stale_index_is_recopied(pair):
    from prometheus_index.clone import format_plan
    a = pair.source("alpha", "alpha")
    b = pair.source("bravo", "bravo")
    build_target(pair, a, fail_tags=("alpha1",))
    pair.clone(only=[b.id])                          # bravo becomes a true copy
    out = format_plan(pair.plan())
    line_a = next(ln for ln in out.splitlines() if ln.startswith(a.id))
    line_b = next(ln for ln in out.splitlines() if ln.startswith(b.id))
    assert " copy " in line_a and "stale target index" in line_a and "errors 1 != 0" in line_a
    assert "up-to-date" in line_b and "target already has this index" in line_b


def test_model_change_still_needs_replace_not_stale(pair):
    s = pair.source("alpha", "alpha")
    from prometheus_index.embed import HashEmbedder
    Run(Source_on(pair.i, s), "build", HashEmbedder({"dim": 16}), pair.i.settings,
        Log(None, echo=False)).execute()
    it = by_id(pair.plan(), s.id)
    assert it.action == "skip" and "--replace" in it.reason and "stale" not in it.note


# ---- BAC-252: a target index at another per-article chunk cap is stale ---------------
def test_stale_fields_include_max_chunks():
    from prometheus_index.clone import stale_fields
    src = {"extractor": "x", "max_chunks": 32768, "chunks": 10, "bytes": 5, "errors": "0"}
    assert stale_fields(src, {**src, "max_chunks": "256"}) == ["max_chunks 256 != 32768"]


def test_target_index_at_old_cap_is_stale_and_recopied(pair, monkeypatch):
    from prometheus_index import extract
    s = pair.source("alpha", "alpha")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(extract, "MAX_CHUNKS_PER_ARTICLE", 1)
        ts = build_target(pair, s)
    t0, s0 = inspect_index(ts.index_dir), inspect_index(s.index_dir)
    assert t0["sig"] == s0["sig"] and t0["max_chunks"] == 1 and s0["max_chunks"] == 32768
    it = by_id(pair.plan(), s.id)
    assert it.action == "copy" and "max_chunks 1 != 32768" in it.note
    plan, code, _ = pair.clone()
    assert code == 0 and by_id(plan, s.id).status == "copied"
    assert inspect_index(ts.index_dir)["max_chunks"] == 32768
    assert tree_hash(ts.index_dir) == tree_hash(s.index_dir)


def test_cap_only_difference_is_stale(pair):
    """Same chunks and rows, only the recorded cap differs (e.g. the source was recapped
    and nothing grew): still recopied so I: carries the new cap."""
    import sqlite3
    s = pair.source("alpha", "alpha")
    pair.clone()
    db = sqlite3.connect(str(pair.target_index(s.id) / "state.db"))
    db.execute("DELETE FROM meta WHERE k='max_chunks'")       # legacy target = cap 256
    db.commit()
    db.close()
    t0 = inspect_index(pair.target_index(s.id))
    assert t0["max_chunks"] == 256
    it = by_id(pair.plan(), s.id)
    assert it.action == "copy" and "max_chunks 256 != 32768" in it.note
    plan, code, _ = pair.clone()
    assert code == 0 and by_id(plan, s.id).status == "copied"
    assert inspect_index(pair.target_index(s.id))["max_chunks"] == 32768


def test_clone_copies_drive_root_launchers_and_readme(pair, monkeypatch, capsys):
    """A successful clone also puts the drive-root double-click launchers and README.txt on the
    target; --plan writes nothing; a stale target copy is replaced."""
    from prometheus_index.clone import ROOT_FILES
    pair.source("alpha", "alpha")
    for i, name in enumerate(ROOT_FILES):
        (pair.j.root / name).write_bytes(f"root file {i}\r\n".encode())
    (pair.i.root / "README.txt").write_bytes(b"old readme\r\n")
    monkeypatch.setattr(cli, "find_root", lambda *a, **k: pair.j.root)
    monkeypatch.setattr(cli, "load_settings", lambda root: pair.j.settings)

    assert cli.main(["clone", "--to", str(pair.i.root), "--headroom-gb", "0", "--plan"]) == 0
    assert not (pair.i.root / "Start Library.bat").exists()
    assert (pair.i.root / "README.txt").read_bytes() == b"old readme\r\n"

    assert cli.main(["clone", "--to", str(pair.i.root), "--headroom-gb", "0"]) == 0
    for name in ROOT_FILES:
        assert (pair.i.root / name).read_bytes() == (pair.j.root / name).read_bytes(), name
    assert "drive files (root launchers, README.txt" in capsys.readouterr().out


def _drive_files_fixture(pair):
    from prometheus_index.clone import ROOT_FILES
    j = pair.j.root
    for i, name in enumerate(ROOT_FILES):
        (j / name).write_bytes(f"root file {i}\r\n".encode())
    for rel, data in {
        "scripts/torch.ps1": b"# torch\n",
        "scripts/torch.cmd": b"@echo off\r\n",
        "scripts/lib/drive-tools.ps1": b"# lib\n",
        "scripts/prometheus_index/cli.py": b"# cli\n",
        "scripts/prometheus_index/__pycache__/cli.cpython-310.pyc": b"pyc",
        "apps/kiwix-tools/kiwix-serve.exe": b"kiwix-serve binary",
        "apps/python/python.exe": b"python binary",
        "apps/tesseract/tesseract.exe": b"tesseract binary",
        "apps/7zip/7z.exe": b"7z binary",
        "apps/_offline/python/python.zip": b"offline store (carried by torch clone)",
        "models/mid/model.llamafile": b"large model",
        "library/alpha_en.zim": b"zim",
    }.items():
        f = j / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
    return ROOT_FILES


DRIVE_FILES_EXPECTED = (
    "scripts/torch.ps1", "scripts/torch.cmd", "scripts/lib/drive-tools.ps1",
    "scripts/prometheus_index/cli.py", "apps/kiwix-tools/kiwix-serve.exe",
    "apps/python/python.exe", "apps/tesseract/tesseract.exe", "apps/7zip/7z.exe",
)
DRIVE_FILES_EXCLUDED = (
    "scripts/prometheus_index/__pycache__/cli.cpython-310.pyc",
    "apps/_offline/python/python.zip",
)
# models\mid\model.llamafile is not a drive file, but the default models=smallest model step
# now copies it (see test_clone_models.py).


def test_clone_root_files_include_stop_ai():
    from prometheus_index.clone import ROOT_FILES
    assert "Stop AI.bat" in ROOT_FILES
    assert sorted(ROOT_FILES) == ["README.txt", "Search.bat", "Start AI.bat", "Start Library.bat",
                                  "Stop AI.bat", "Stop Library.bat"]


def test_clone_carries_root_files_scripts_and_tools_with_empty_plan(pair, monkeypatch, capsys):
    """The drive-files step runs even when no index is copied (empty plan), verifies by
    SHA-256, skips identical files on rerun, replaces a stale copy, and --plan writes nothing."""
    from prometheus_index.fsutil import sha256_file
    root_files = _drive_files_fixture(pair)
    monkeypatch.setattr(cli, "find_root", lambda *a, **k: pair.j.root)
    monkeypatch.setattr(cli, "load_settings", lambda root: pair.j.settings)
    i = pair.i.root
    (i / "scripts").mkdir(parents=True, exist_ok=True)
    (i / "scripts" / "torch.ps1").write_bytes(b"# stale torch\n")

    assert cli.main(["clone", "--to", str(i), "--headroom-gb", "0", "--plan"]) == 0
    assert not (i / "Start Library.bat").exists() and not (i / "apps").exists()
    assert (i / "scripts" / "torch.ps1").read_bytes() == b"# stale torch\n"

    assert cli.main(["clone", "--to", str(i), "--headroom-gb", "0"]) == 0   # no sources: empty plan
    for rel in list(root_files) + list(DRIVE_FILES_EXPECTED):
        assert sha256_file(i / rel) == sha256_file(pair.j.root / rel), rel
    for rel in DRIVE_FILES_EXCLUDED:
        assert not (i / rel).exists(), rel
    out = capsys.readouterr().out
    assert "drive files" in out and "failed 0" in out

    assert (i / "models/mid/model.llamafile").read_bytes() == b"large model"   # models=smallest
    # rerun: everything identical -> nothing copied
    assert cli.main(["clone", "--to", str(i), "--headroom-gb", "0"]) == 0
    out = capsys.readouterr().out
    assert "copied 0," in out
    assert "models: mid/model.llamafile already identical on target" in out


def test_clone_carries_drive_files_when_index_clone_fails(pair, monkeypatch):
    """The drive-files step does not depend on the index clone's exit code."""
    from prometheus_index import clone as clonemod
    root_files = _drive_files_fixture(pair)
    monkeypatch.setattr(cli, "find_root", lambda *a, **k: pair.j.root)
    monkeypatch.setattr(cli, "load_settings", lambda root: pair.j.settings)
    monkeypatch.setattr(clonemod.Cloner, "run", lambda self: 4)
    assert cli.main(["clone", "--to", str(pair.i.root), "--headroom-gb", "0"]) == 4
    for rel in list(root_files) + list(DRIVE_FILES_EXPECTED):
        assert (pair.i.root / rel).read_bytes() == (pair.j.root / rel).read_bytes(), rel
