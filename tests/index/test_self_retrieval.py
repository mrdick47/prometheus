"""BAC-255: deep verify's self-retrieval check must not call an index corrupt because
boilerplate chunks (identical text in many articles) tie with the sample, while real
corruption (wrong vectors, wrong offsets) must still fail."""
import hashlib
import sqlite3

import numpy as np
from libzim.reader import Archive

from conftest import page_html
from prometheus_index import ops
from prometheus_index.engine import Log, Run, config_signature, zim_layout
from prometheus_index.store import REC_DTYPE, IndexStore

LOG = Log(None, echo=False)
BOILER = "<html><body><h2>Back Matter</h2><p>Index</p><p>Glossary</p><p>Detailed Licensing</p></body></html>"
PARA = ("Skip to main content. An official website of the United States government. "
        "Here is how you know. Official websites use .gov and secure https. ") * 12


def build(env, pages, name="dup_en_2026-01.zim"):
    s = env.zim(name=name, pages=pages)
    r = Run(s, "build", env.emb, env.settings, LOG).execute()
    assert r["status"] == "ok" and r["errors"] == 0
    return s


def dup_corpus(env, n=12):
    pages = {f"A/back-{i:02d}": BOILER for i in range(n)}
    pages.update({f"A/{t}": page_html(t) for t in ("alpha", "beta", "gamma")})
    return build(env, pages)


def sr(s, env, paths):
    st = IndexStore(s.index_dir, readonly=True)
    try:
        return ops.self_retrieval(st, Archive(str(s.zim)), zim_layout(s.zim), env.emb, paths)
    finally:
        st.close()


def boiler_paths(n=12):
    return [f"A/back-{i:02d}" for i in range(n)]


def tamper(s, path, fn):
    """Apply fn(vecs, recs, row0) to the segment holding path's first chunk, then re-record
    the segment checksums so file-level verify passes and only self-retrieval can notice."""
    st = IndexStore(s.index_dir, readonly=True)
    _aid, _h, seg, row0, _n = st.article_by_path(path)
    rows = st.db.execute("SELECT rows FROM segments WHERE seg=?", (seg,)).fetchone()[0]
    vp, rp = st.seg_paths(seg)
    dim = st.dim
    st.close()
    vecs = np.memmap(vp, dtype=np.int8, mode="r+", shape=(rows, dim))
    recs = np.memmap(rp, dtype=REC_DTYPE, mode="r+", shape=(rows,))
    fn(vecs, recs, row0)
    vecs.flush(); recs.flush()
    del vecs, recs
    db = sqlite3.connect(s.index_dir / "state.db")
    db.execute("UPDATE segments SET vec_sha=?, rec_sha=? WHERE seg=?",
               (hashlib.sha256(vp.read_bytes()).hexdigest(), hashlib.sha256(rp.read_bytes()).hexdigest(), seg))
    db.commit(); db.close()


def test_root_cause_identical_chunks_crowd_out_the_sample(env):
    s = dup_corpus(env)
    st = IndexStore(s.index_dir, readonly=True)
    arc = Archive(str(s.zim))
    missed = 0
    for p in boiler_paths():
        q = env.emb.embed([ops.read_chunk(st, arc, p)], is_query=False)[0]
        top = st.search(q, k=3)
        assert len({round(t["score"], 6) for t in top}) == 1          # exact ties
        missed += all(t["path"] != p for t in top)
    st.close()
    assert missed >= 9            # 12 identical chunks, 3 slots: the old rule failed most samples


def test_boilerplate_duplicates_count_as_retrieved(env):
    s = dup_corpus(env)
    r = sr(s, env, boiler_paths())
    assert r["ok"] == r["tried"] == 12 and r["ties"] >= 9, r
    v = ops.verify_source(s, config_signature(env.emb), deep=True, emb=env.emb, samples=15)
    assert v["state"] == "up to date" and not v["problems"], v


def test_verify_sampling_many_seeds_never_corrupt_on_clean_duplicates(env):
    s = dup_corpus(env)
    for seed in range(8):
        v = ops.verify_source(s, config_signature(env.emb), deep=True, emb=env.emb, seed=seed)
        assert v["state"] == "up to date" and not v["problems"], (seed, v)


def test_per_article_limit_with_identical_chunks(env):
    # each article is the same paragraph repeated, so every chunk is identical; search keeps at
    # most 2 hits per article, so siblings of other articles fill the top 3
    body = "".join(f"<p>{PARA}</p>" for _ in range(6))
    pages = {f"A/gov-{i}": f"<html><body>{body}</body></html>" for i in range(6)}
    pages["A/other"] = page_html("other")
    s = build(env, pages)
    r = sr(s, env, [f"A/gov-{i}" for i in range(6)])
    assert r["ok"] == r["tried"] == 6, r


def test_normal_corpus_unchanged(env):
    s = build(env, {f"A/{t}": page_html(t) for t in ("alpha", "beta", "gamma", "delta", "epsilon")})
    r = sr(s, env, ["A/alpha", "A/beta", "A/gamma"])
    assert r == {"ok": 3, "tried": 3, "ties": 0}


def test_wrong_vectors_still_detected(env):
    s = build(env, {f"A/{t}": page_html(t) for t in ("alpha", "beta", "gamma", "delta", "epsilon")})
    tamper(s, "A/alpha", lambda v, r, row0: v.__setitem__(slice(None), np.roll(np.asarray(v), 7, axis=0)))
    v = ops.verify_source(s, config_signature(env.emb), deep=True, emb=env.emb, samples=5)
    assert not any("checksum" in p for p in v["problems"])
    assert v["state"] == "corrupt" and any("self-retrieval failed" in p for p in v["problems"]), v


def test_wrong_vector_on_a_duplicate_still_detected(env):
    s = dup_corpus(env)
    st = IndexStore(s.index_dir, readonly=True)
    _a, _h, seg_b, row_b, _n = st.article_by_path("A/beta")
    vp, _rp = st.seg_paths(seg_b)
    rows_b = st.db.execute("SELECT rows FROM segments WHERE seg=?", (seg_b,)).fetchone()[0]
    beta = np.array(np.memmap(vp, dtype=np.int8, mode="r", shape=(rows_b, st.dim))[row_b])
    st.close()
    tamper(s, "A/back-05", lambda v, r, row0: v.__setitem__(row0, beta))
    r = sr(s, env, ["A/back-05"])
    assert r == {"ok": 0, "tried": 1, "ties": 0}, r


def test_wrong_offsets_still_detected(env):
    # chunk 0 is about alpha, chunk 1 about zebra; point chunk 0's record at chunk 1's text.
    # The re-read text then matches chunk 1's row, a sibling in the same article: the pre-BAC-255
    # rule ("any hit from the same path") passed this; the exact-row rule must fail it.
    a = " ".join(f"alpha fact {i} about alpha topics." for i in range(30))
    z = " ".join(f"zebra stripe {i} on savanna zebras." for i in range(30))
    pages = {"A/two": f"<html><body><p>{a}</p><p>{z}</p></body></html>"}
    pages.update({f"A/{t}": page_html(t) for t in ("beta", "gamma", "delta")})
    s = build(env, pages)
    st = IndexStore(s.index_dir, readonly=True)
    assert st.article_by_path("A/two")[4] >= 2
    st.close()
    assert sr(s, env, ["A/two"]) == {"ok": 1, "tried": 1, "ties": 0}
    def repoint(v, r, row0):
        r[row0]["start"], r[row0]["end"] = int(r[row0 + 1]["start"]), int(r[row0 + 1]["end"])
    tamper(s, "A/two", repoint)
    v = ops.verify_source(s, config_signature(env.emb), deep=True, emb=env.emb, samples=1)
    assert not any("checksum" in p for p in v["problems"])
    assert sr(s, env, ["A/two"]) == {"ok": 0, "tried": 1, "ties": 0}
