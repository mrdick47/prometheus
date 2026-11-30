"""OCR pass for scanned PDFs (BAC-258). The engine is mocked unless Tesseract, pypdfium2 and
Pillow are all present (test_real_tesseract_end_to_end skips otherwise)."""
import json
import shutil
import threading
import time

import pytest
from libzim.writer import Creator, Hint, Item, StringProvider

from prometheus_index import cli, extract, ocr, ops
from prometheus_index.config import Source, is_verified, source_id
from prometheus_index.engine import (Log, Run, SimulatedCrash, config_signature, job_path,
                                     write_control)
from prometheus_index.store import IndexStore

from pdfgen import blank_pdf, deep_chain_pdf, image_pdf

pytest.importorskip("pypdf")
LOG = Log(None, echo=False)
SCAN = "files/Rainwater (scan).pdf"


class _Any(Item):
    def __init__(self, path, mimetype, data):
        super().__init__()
        self._p, self._m, self._d = path, mimetype, data

    def get_path(self): return self._p
    def get_title(self): return self._p
    def get_mimetype(self): return self._m
    def get_contentprovider(self): return StringProvider(self._d)
    def get_hints(self): return {Hint.FRONT_ARTICLE: True}


def _zim(env, items, name="scans_en_2026-01.zim"):
    z = env.root / "library" / name
    if z.exists():
        z.unlink()
    with Creator(str(z)).config_indexing(False, "en") as c:
        c.set_mainpath(items[0][0])
        for p, m, d in items:
            c.add_item(_Any(p, m, d))
    (env.root / "run" / "verified" / (name + ".verified.json")).write_text(
        json.dumps({"filename": name, "size": z.stat().st_size}))
    s = Source(id=source_id(name), drive=env.root, zim=z)
    s.verified = is_verified(env.root, z)
    return s


def _items(scan_pages=5, scan=None):
    html = "<html><body><p>" + "ordinary page text about bridges " * 30 + "</p></body></html>"
    return [("A/page", "text/html", html),
            ("files/text-layer.pdf", "application/pdf", deep_chain_pdf(20)),
            (SCAN, "application/pdf", scan if scan is not None else blank_pdf(scan_pages)),
            ("A/empty", "text/html", "<html><body></body></html>")]


def page_text(i):
    return (f"Scanned page {i + 1}. Rainwater harvesting: a first-flush diverter keeps roof dirt "
            f"out of the cistern; slow sand filter layer {i + 1} removes turbidity. ") * 6


class FakeDoc:
    def __init__(self, pdf):
        import io
        import pypdf
        self.n = len(pypdf.PdfReader(io.BytesIO(pdf)).pages)
        self.closed = False

    def __len__(self): return self.n
    def image(self, i, dpi): return ("img", i, dpi)
    def close(self): self.closed = True


class Recognizer:
    def __init__(self, fail_pages=()):
        self.calls = []
        self.fail = set(fail_pages)
        self.lock = threading.Lock()

    def __call__(self, img):
        _tag, i, _dpi = img
        with self.lock:
            self.calls.append(i)
        if i in self.fail:
            raise RuntimeError("tesseract crashed")
        return page_text(i)


def _ocr(env, s, rec=None, **kw):
    settings = dict(env.settings, ocr_workers="2")
    return ocr.OcrRun(s, env.emb, settings, LOG, render=FakeDoc, recognize=rec or Recognizer(),
                      info={"engine": "fake"}, **kw).execute()


def _built(env, **kw):
    s = _zim(env, _items(**kw))
    r = Run(s, "build", env.emb, env.settings, LOG).execute()
    assert r["status"] == "ok" and r["errors"] == 0 and r["needs_ocr_pdfs"] == 1, r
    return s


def _nrows(s, path):
    st = IndexStore(s.index_dir, readonly=True)
    try:
        return st.article_by_path(path)[4]
    finally:
        st.close()


def test_candidates_are_only_scanned_pdfs(env):
    s = _built(env)
    p = ocr.plan(s, env.settings)
    assert [c["path"] for c in p["candidates"]] == [SCAN]          # not the empty HTML page
    assert p["pages"] == 5 and p["articles"] == 1 and p["ocr_done"] == 0


def test_build_does_not_create_ocr_table(env):
    s = _built(env)
    st = IndexStore(s.index_dir, readonly=True)
    try:
        assert not st.has_ocr_table()    # indexes that never ran OCR keep the same state.db
    finally:
        st.close()


def test_ocr_pass_embeds_text_and_query_verify_read_it(env):
    s = _built(env)
    sig_before = IndexStore(s.index_dir, readonly=True).get("sig")
    rec = Recognizer()
    r = _ocr(env, s, rec)
    assert r["status"] == "ok" and r["articles_ocrd"] == 1 and r["pages"] == 5, r
    assert r["pending"] == 0 and r["errors"] == 0 and r["chunks"] >= 2
    assert sorted(rec.calls) == [0, 1, 2, 3, 4]
    st = IndexStore(s.index_dir, readonly=True)
    try:
        assert st.get("sig") == sig_before                    # no model-mismatch, no rebuild
        assert st.get("extractor") == extract.extractor_id(None)
        assert st.get("ocr_engine") == ocr.engine_id() and st.get("ocr_pending") == "0"
        text, engine, pages = st.ocr_text(SCAN)
        assert engine == ocr.OCR_ENGINE and pages == 5 and "first-flush diverter" in text
    finally:
        st.close()
    hits = ops.query([s], env.emb, page_text(3)[:200], k=5)
    assert any(h["path"] == SCAN and "Rainwater harvesting" in h["snippet"] for h in hits), hits
    v = ops.verify_source(s, config_signature(env.emb), deep=True, emb=env.emb, samples=50)
    assert v["state"] == "up to date" and not v["problems"], v
    assert ocr.plan(s, env.settings)["articles"] == 0
    assert _ocr(env, s)["articles_ocrd"] == 0                 # idempotent
    assert not (env.root / "run" / "ocr-work" / s.id / "x").exists()
    assert ocr.cache_path(s, IndexStore(s.index_dir, readonly=True).article_by_path(SCAN)[1]).is_file()


def test_ocr_engine_id_is_its_own_suffix():
    assert ocr.engine_id().startswith("ocr-tesseract-v1-pdfium-r300-eng")
    assert ocr.engine_id(200, "eng+fra") != ocr.engine_id()
    assert "ocr" not in extract.EXTRACTOR_VERSION            # the source extractor ID is untouched


def test_ocr_resumes_from_page_checkpoints_after_crash(env):
    s = _built(env, scan_pages=6)
    rec1 = Recognizer()
    with pytest.raises(SimulatedCrash):
        _ocr(env, s, rec1, crash_after_pages=3)
    assert _nrows(s, SCAN) == 0                               # nothing half-committed
    work = list((env.root / "run" / "ocr-work" / s.id).glob("*/p*.txt"))
    assert len(work) >= 3
    done = {int(p.stem[1:]) - 1 for p in work}
    # the crash left a stale lock with a dead-looking owner? it is ours (same pid): drop it
    s.lock_path.unlink(missing_ok=True)
    rec2 = Recognizer()
    r = _ocr(env, s, rec2)
    assert r["status"] == "ok" and r["articles_ocrd"] == 1, r
    assert set(rec2.calls) == set(range(6)) - done            # finished pages are not redone
    assert _nrows(s, SCAN) >= 2


def test_ocr_cancel_keeps_pages_and_pause_resumes(env):
    s = _built(env, scan_pages=4)
    write_control(s.drive, s.id, "cancel")
    r = _ocr(env, s)
    assert r["status"] == "cancelled" and not r["discarded"]
    assert _nrows(s, SCAN) == 0
    write_control(s.drive, s.id, "pause")
    states = []

    def resume_later():
        for _ in range(100):
            j = json.loads(job_path(s.drive, s.id).read_text()) if job_path(s.drive, s.id).exists() else {}
            states.append(j.get("state"))
            if j.get("state") == "paused":
                break
            time.sleep(0.05)
        write_control(s.drive, s.id, "resume")

    t = threading.Thread(target=resume_later)
    t.start()
    r = _ocr(env, s)
    t.join()
    assert "paused" in states and r["status"] == "ok" and r["articles_ocrd"] == 1, (states, r)


def test_failed_page_is_logged_not_fatal(env):
    s = _built(env, scan_pages=3)
    r = _ocr(env, s, Recognizer(fail_pages={1}))
    assert r["status"] == "ok" and r["page_errors"] == 1 and r["articles_ocrd"] == 1, r


def test_every_page_failing_is_an_error_and_stays_pending(env):
    s = _built(env, scan_pages=2)
    r = _ocr(env, s, Recognizer(fail_pages={0, 1}))
    assert r["status"] == "partial" and r["errors"] == 1 and r["pending"] == 1, r
    assert _nrows(s, SCAN) == 0


def test_rebuild_reuses_ocr_cache_instead_of_ocr_again(env):
    s = _built(env)
    assert _ocr(env, s)["articles_ocrd"] == 1
    r = Run(s, "rebuild", env.emb, env.settings, LOG).execute()
    assert r["status"] == "ok" and r["ocr_from_cache"] == 1 and r["needs_ocr_pdfs"] == 0, r
    assert _nrows(s, SCAN) >= 2
    hits = ops.query([s], env.emb, page_text(1)[:200], k=5)
    assert any(h["path"] == SCAN and "first-flush" in h["snippet"] for h in hits)
    v = ops.verify_source(s, config_signature(env.emb), deep=True, emb=env.emb, samples=50)
    assert not v["problems"], v


def test_update_keeps_ocr_text_of_unchanged_pdf(env):
    s = _built(env)
    _ocr(env, s)
    n = _nrows(s, SCAN)
    st = IndexStore(s.index_dir)
    st.set_many({"errors": "1"})          # forces the full rescan path (no fast path)
    st.close()
    r = Run(s, "update", env.emb, env.settings, LOG).execute()
    assert r["status"] == "ok" and r["needs_ocr_pdfs"] == 0, r
    assert _nrows(s, SCAN) == n
    st = IndexStore(s.index_dir, readonly=True)
    try:
        assert st.ocr_text(SCAN) is not None
    finally:
        st.close()


def test_changed_pdf_needs_ocr_again(env):
    s = _built(env)
    _ocr(env, s)
    s = _zim(env, _items(scan_pages=7))   # a new ZIM release with a different scan
    r = Run(s, "update", env.emb, env.settings, LOG).execute()
    assert r["needs_ocr_pdfs"] == 1 and _nrows(s, SCAN) == 0, r
    p = ocr.plan(s, env.settings)
    assert p["articles"] == 1 and p["pages"] == 7


def test_ocr_refuses_unfinished_or_stale_index(env):
    s = _built(env)
    st = IndexStore(s.index_dir)
    st.set_many({"run_state": "running"})
    st.close()
    assert _ocr(env, s)["status"] == "busy"


def test_ocr_is_a_low_priority_command():
    assert "ocr" in cli.LOW_PRIORITY_CMDS and "ocr" in cli.CMDS


def test_missing_tesseract_gives_clear_error(monkeypatch, tmp_path):
    pytest.importorskip("pytesseract")
    pytest.importorskip("pypdfium2")
    monkeypatch.setattr(shutil, "which", lambda *_a, **_k: None)
    monkeypatch.delenv("PROMETHEUS_TESSERACT", raising=False)
    monkeypatch.setattr(ocr, "WINDOWS_TESSERACT", ())
    with pytest.raises(ocr.OcrUnavailable, match="tesseract binary not found"):
        ocr.real_engine({"tesseract_cmd": str(tmp_path / "nope.exe")}, tmp_path)


def test_real_tesseract_end_to_end(env):
    pytest.importorskip("PIL")
    pytest.importorskip("pypdfium2")
    pytest.importorskip("pytesseract")
    try:
        render, recognize, info = ocr.real_engine(env.settings, env.root)
    except ocr.OcrUnavailable as e:
        pytest.skip(f"real OCR engine not available: {e}")
    lines = [["RAINWATER HARVESTING GUIDE", "Build a first flush diverter", "before the cistern inlet"],
             ["SLOW SAND FILTER", "Fine sand removes turbidity", "and most pathogens"]]
    s = _zim(env, _items(scan=image_pdf(lines)))
    r = Run(s, "build", env.emb, env.settings, LOG).execute()
    assert r["needs_ocr_pdfs"] == 1, r
    assert ocr.plan(s, env.settings)["pages"] == 2
    t0 = time.time()
    res = ocr.OcrRun(s, env.emb, env.settings, LOG, render=render, recognize=recognize,
                     info=info).execute()
    assert res["status"] == "ok" and res["pages"] == 2, res
    st = IndexStore(s.index_dir, readonly=True)
    try:
        text = st.ocr_text(SCAN)[0].upper()
    finally:
        st.close()
    assert "RAINWATER" in text and "SAND FILTER" in text, text
    assert info["fingerprint"].startswith("t") and IndexStore(s.index_dir, readonly=True).ocr_text(SCAN)[1] == \
        ocr.engine_id(300, "eng", info["fingerprint"])                   # the real Tesseract is in the ID
    print(f"real OCR: 2 pages in {time.time() - t0:.1f}s, tesseract {info['tesseract_version']}")


def test_cli_ocr_plan_json(env, capsys):
    s = _built(env)
    rc = cli.main(["ocr", "--plan", "--json", "--drive", str(env.root), "--no-log-file"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    mine = [p for p in out if p["source"] == s.id]
    assert mine and mine[0]["articles"] == 1 and mine[0]["pages"] == 5
    assert mine[0]["candidates"][0]["path"] == SCAN


def test_changed_tesseract_makes_ocrd_articles_stale_and_rebuild_keeps_the_engine(env):
    """Engine ID = base + Tesseract fingerprint (version + language data hash): the same engine
    is never redone, a changed one makes the article stale; a rebuild re-uses the cache and keeps
    the engine that made it (builds do not run Tesseract)."""
    s = _built(env)
    fa, fb = ocr.fingerprint("5.4.0.20240606", {"eng": "a" * 64}), ocr.fingerprint("5.5.0", {"eng": "a" * 64})
    ea, eb = ocr.engine_id(300, "eng", fa), ocr.engine_id(300, "eng", fb)

    def run_with(fp):
        return ocr.OcrRun(s, env.emb, dict(env.settings, ocr_workers="2"), LOG, render=FakeDoc,
                          recognize=Recognizer(), info={"fingerprint": fp}).execute()

    assert run_with(fa)["articles_ocrd"] == 1
    assert IndexStore(s.index_dir, readonly=True).ocr_text(SCAN)[1] == ea
    assert ocr.plan(s, env.settings, engine=ea)["articles"] == 0
    assert ocr.plan(s, env.settings, engine=eb)["articles"] == 1          # stale for a new Tesseract
    assert ocr.plan(s, env.settings)["articles"] == 0                     # engine unknown: not stale
    assert run_with(fa)["articles_ocrd"] == 0                              # same engine: nothing redone
    r = run_with(fb)
    assert r["articles_ocrd"] == 1 and r["from_cache"] == 0, r             # the old cache is not re-used
    assert IndexStore(s.index_dir, readonly=True).ocr_text(SCAN)[1] == eb
    v = ops.verify_source(s, config_signature(env.emb), deep=True, emb=env.emb, samples=50)
    assert v["state"] == "up to date" and not v["problems"], v              # re-OCR replaced in place
    assert ocr.plan(s, env.settings, engine=eb)["articles"] == 0
    r = Run(s, "rebuild", env.emb, env.settings, LOG).execute()
    assert r["ocr_from_cache"] == 1, r
    assert IndexStore(s.index_dir, readonly=True).ocr_text(SCAN)[1] == eb
