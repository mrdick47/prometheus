"""BAC-252: per-article chunk cap is recorded, stuck-cap indexes are flagged, and `update`
re-embeds only the articles that filled the old cap (atomic, crash-safe)."""
import shutil
import sqlite3

import pytest
from conftest import page_html

from prometheus_index import extract, ops
from prometheus_index.clone import inspect_index
from prometheus_index.engine import Log, Run, SimulatedCrash, config_signature
from prometheus_index.store import IndexStore

LOG = Log(None, echo=False)
OLD_CAP = 3


def run(env, src, mode="build", **kw):
    return Run(src, mode, env.emb, env.settings, LOG, **kw).execute()


def sig(env):
    return config_signature(env.emb)


def corpus():
    """3 long pages (well over OLD_CAP chunks) and 3 short ones (1-2 chunks)."""
    p = {f"A/long{i}": page_html(f"long{i}", n=40) for i in range(3)}
    p.update({f"A/short{i}": page_html(f"short{i}", n=2) for i in range(3)})
    return p


def rows(src):
    st = IndexStore(src.index_dir, readonly=True)
    try:
        return {p: (h, seg, row0, n) for p, h, seg, row0, n in
                st.db.execute("SELECT path,hash,seg,row0,nrows FROM articles")}
    finally:
        st.close()


def meta(src, k):
    st = IndexStore(src.index_dir, readonly=True)
    try:
        return st.get(k)
    finally:
        st.close()


def built_at_old_cap(env, monkeypatch, name="cap_en_2026-01.zim"):
    s = env.zim(name=name, pages=corpus())
    monkeypatch.setattr(extract, "MAX_CHUNKS_PER_ARTICLE", OLD_CAP)
    assert run(env, s)["status"] == "ok"
    monkeypatch.setattr(extract, "MAX_CHUNKS_PER_ARTICLE", 32768)
    return s


def full_chunks(src, path):
    from libzim.reader import Archive
    arc = Archive(str(src.zim))
    it = arc.get_entry_by_path(path).get_item()
    t, _ = extract.article_text(arc, None, path, it.mimetype, bytes(it.content))
    return len(extract.chunk_offsets(t.encode(), max_chunks=10 ** 9))


def test_cap_is_32768_and_recorded_in_index(env):
    assert extract.MAX_CHUNKS_PER_ARTICLE == 32768
    s = env.zim(pages=corpus())
    run(env, s)
    assert meta(s, "max_chunks") == "32768" and meta(s, "run_max_chunks") == "32768"
    assert IndexStore(s.index_dir, readonly=True).cap() == 32768
    assert ops.classify(s, sig(env))[0] == "up to date"
    assert all(n == full_chunks(s, p) for p, (_h, _s, _r, n) in rows(s).items() if p.startswith("A/"))


def test_stuck_cap_detected_in_status_and_verify(env, monkeypatch):
    s = built_at_old_cap(env, monkeypatch)
    assert meta(s, "max_chunks") == str(OLD_CAP)
    r = rows(s)
    assert all(r[f"A/long{i}"][3] == OLD_CAP for i in range(3))
    state, info = ops.classify(s, sig(env))
    assert state == "cap-stale" and info["cap_stuck"] == 3 and info["max_chunks"] == OLD_CAP
    out = ops.status([env.root], env.settings, sig(env))
    line = next(ln for ln in out.splitlines() if ln.startswith(s.id))
    assert "cap-stale" in line and f"3 article(s) truncated at cap {OLD_CAP}" in line
    assert f"run index update {s.id}" in line
    v = ops.verify_source(s, sig(env))
    assert v["state"] == "cap-stale" and not v["problems"]
    assert any("truncated at the old per-article cap" in n for n in v["notes"])


def test_legacy_index_without_cap_meta_reads_as_256_and_is_promoted(env):
    s = env.zim(pages=corpus())
    run(env, s)
    db = sqlite3.connect(str(s.index_dir / "state.db"))
    db.execute("DELETE FROM meta WHERE k IN ('max_chunks','run_max_chunks')")
    db.commit()
    db.close()
    assert IndexStore(s.index_dir, readonly=True).cap() == extract.LEGACY_MAX_CHUNKS == 256
    assert ops.classify(s, sig(env))[0] == "up to date"      # nothing reached 256: not flagged
    before = rows(s)
    r = run(env, s, "update")
    assert r["status"] == "ok" and r["recap"] and r["embedded_articles"] == 0
    assert meta(s, "max_chunks") == "32768" and rows(s) == before


def test_update_reembeds_only_capped_articles(env, monkeypatch):
    s = built_at_old_cap(env, monkeypatch)
    before = rows(s)
    r = run(env, s, "update")
    assert r["status"] == "ok" and r["recap"] and r["embedded_articles"] == 3
    assert r["recap_articles"] == 3 and r["errors"] == 0
    after = rows(s)
    assert set(after) == set(before)
    for p in before:
        if p.startswith("A/short") or not p.startswith("A/"):
            assert after[p] == before[p], p                    # untouched: same segment rows
        else:
            assert after[p][1] != before[p][1]                 # moved to a new segment
            assert after[p][0] == before[p][0]                 # same content hash
            assert after[p][3] == full_chunks(s, p) > OLD_CAP
    assert meta(s, "max_chunks") == "32768" and meta(s, "recap_state") == ""
    assert ops.classify(s, sig(env))[0] == "up to date"
    v = ops.verify_source(s, sig(env), deep=True, emb=env.emb)
    assert v["state"] == "up to date" and not v["problems"]
    assert v["self_retrieval"].split("/")[0] != "0"
    # text past the old cap is now searchable and reads back through its offsets
    hits = ops.query([s], env.emb, "long1 paragraph 37: fact number 37 about long1", k=3)
    assert hits and hits[0]["path"] == "A/long1" and "long1" in hits[0]["snippet"]
    assert run(env, s, "update")["status"] == "up-to-date"     # nothing left to do


def test_recap_crash_resumes_and_matches_clean_recap(env, monkeypatch, tmp_path):
    s = built_at_old_cap(env, monkeypatch)
    clean_dir = tmp_path / "clean"
    shutil.copytree(s.index_dir, clean_dir)
    with pytest.raises(SimulatedCrash):
        run(env, s, "update", crash_after=1)
    # mid-recap: still flagged, old cap kept, clone sees it as incomplete, queries work
    assert meta(s, "recap_state") == "running" and meta(s, "max_chunks") == str(OLD_CAP)
    state, info = ops.classify(s, sig(env))
    assert state == "cap-stale" and info["cap_stuck"] < 3
    assert inspect_index(s.index_dir)["state"] == "incomplete"
    assert ops.query([s], env.emb, "short1 paragraph", k=2)
    done_first = 3 - info["cap_stuck"]
    lock = s.lock_path
    if lock.exists():
        lock.unlink()                                         # crashed process left its lock
    r = run(env, s, "update")
    assert r["status"] == "ok" and r["embedded_articles"] == 3 - done_first
    assert meta(s, "max_chunks") == "32768" and meta(s, "recap_state") == ""
    # same article chunk counts as an uninterrupted recap of the same index
    final = {p: v[3] for p, v in rows(s).items()}
    assert ops.verify_source(s, sig(env), deep=True)["problems"] == []
    shutil.rmtree(s.index_dir)                                # replay on the pre-crash copy
    shutil.copytree(clean_dir, s.index_dir)
    assert run(env, s, "update")["status"] == "ok"
    assert {p: v[3] for p, v in rows(s).items()} == final


def test_full_update_after_zim_change_also_lifts_cap(env, monkeypatch):
    s = built_at_old_cap(env, monkeypatch)
    p = corpus()
    p["A/new"] = page_html("new", n=2)
    s = env.zim(name=s.zim.name, pages=p)                    # new ZIM: full-scan update path
    r = run(env, s, "update")
    assert r["status"] == "ok" and not r.get("recap")
    after = rows(s)
    assert all(after[f"A/long{i}"][3] == full_chunks(s, f"A/long{i}") for i in range(3))
    assert meta(s, "max_chunks") == "32768"
    assert ops.classify(s, sig(env))[0] == "up to date"


def test_search_returns_at_most_two_hits_per_article(env):
    pages = {"A/book": page_html("alpha", n=60)}
    pages.update({f"A/note{i}": page_html(f"alpha note{i}", n=2) for i in range(4)})
    s = env.zim(name="book_en_2026-01.zim", pages=pages)
    run(env, s)
    st = IndexStore(s.index_dir, readonly=True)
    try:
        import numpy as np
        q = env.emb.embed(["alpha paragraph alpha fact number about alpha"], is_query=True)[0]
        unlimited = st.search(np.asarray(q, dtype=np.float32), k=6, per_article=0)
        limited = st.search(np.asarray(q, dtype=np.float32), k=6)
    finally:
        st.close()
    assert sum(h["path"] == "A/book" for h in unlimited) > 2   # the book would dominate
    counts = {}
    for h in limited:
        counts[h["path"]] = counts.get(h["path"], 0) + 1
    assert max(counts.values()) <= 2 and len(limited) == 6
    hits = ops.query([s], env.emb, "alpha paragraph alpha fact number about alpha", k=6)
    assert max(sum(h["path"] == p for h in hits) for p in {h["path"] for h in hits}) <= 2
