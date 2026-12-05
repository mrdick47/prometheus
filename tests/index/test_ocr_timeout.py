"""OCR per-page timeout (ocr_page_timeout, default 180 s, 0 = off).

A page that times out is a page error and a warning, but no blank cache file is written, so a resume
retries it; the article stays unfinished. A second timeout on the same page accepts a blank and marks
the article partial."""
import gzip
import json

import pytest

from prometheus_index import config, ocr
from prometheus_index.store import IndexStore

from test_ocr import Recognizer, SCAN, _built, _ocr, page_text

pytest.importorskip("pypdf")


class TimingOut(Recognizer):
    def __init__(self, hang_pages=(), **kw):
        super().__init__(**kw)
        self.hang = set(hang_pages)

    def __call__(self, img):
        if img[1] in self.hang:
            with self.lock:
                self.calls.append(img[1])
            raise ocr.OcrTimeout("no result after 180 s")
        return super().__call__(img)


def _wd(s):
    """The article's work dir (kept only while the article is unfinished), or None."""
    base = s.drive / "run" / "ocr-work" / s.id
    kids = [p for p in base.iterdir() if p.is_dir()] if base.exists() else []
    return kids[0] if kids else None


def _done(s):
    st = IndexStore(s.index_dir, readonly=True)
    try:
        return st.ocr_done()                 # {path: hash}
    finally:
        st.close()


def test_page_timeout_setting_parses_with_a_180_default():
    assert ocr.page_timeout({}) == 180 and ocr.page_timeout(None) == 180
    assert ocr.page_timeout({"ocr_page_timeout": ""}) == 180
    assert ocr.page_timeout({"ocr_page_timeout": "abc"}) == 180
    assert ocr.page_timeout({"ocr_page_timeout": "0"}) == 0
    assert ocr.page_timeout({"ocr_page_timeout": "45"}) == 45
    assert ocr.page_timeout({"ocr_page_timeout": "-5"}) == 0
    assert config.DEFAULTS["ocr_page_timeout"] == "180"


def test_the_pytesseract_call_gets_the_timeout_and_a_timeout_becomes_ocrtimeout():
    seen = {}

    def fake(img, lang, timeout):
        seen.update(lang=lang, timeout=timeout)
        return "ok"
    assert ocr.tesseract_page(fake, "img", "eng", 90) == "ok" and seen == {"lang": "eng", "timeout": 90}

    def hangs(img, lang, timeout):
        raise RuntimeError("Tesseract process timeout")
    with pytest.raises(ocr.OcrTimeout, match="90 s"):
        ocr.tesseract_page(hangs, "img", "eng", 90)

    def other(img, lang, timeout):
        raise RuntimeError("Tesseract process exited with code 1")
    with pytest.raises(RuntimeError, match="exited with code 1") as e:
        ocr.tesseract_page(other, "img", "eng", 90)
    assert not isinstance(e.value, ocr.OcrTimeout)


def test_first_timeout_writes_no_blank_cache_and_a_resume_retries_the_page(env):
    s = _built(env)
    rec = TimingOut(hang_pages=[2])
    r = _ocr(env, s, rec)
    assert r["status"] == "partial" and r["errors"] == 1, r
    assert r["page_errors"] == 1 and r["page_timeouts"] == 1 and r["articles_ocrd"] == 0
    assert r["pending"] == 1                                    # not marked done: the article is still to do
    wd = _wd(s)
    assert wd is not None
    assert not (wd / "p00003.txt").exists()                     # no blank page 3 on disk
    assert {p.name for p in wd.glob("p0000?.txt")} == {"p00001.txt", "p00002.txt", "p00004.txt", "p00005.txt"}
    assert (wd / "p00003.timeouts").read_text() == "1"
    # resume: only the missing page is OCR'd, and this time it works
    rec2 = Recognizer()
    r2 = _ocr(env, s, rec2)
    assert r2["status"] == "ok" and r2["articles_ocrd"] == 1 and r2["errors"] == 0, r2
    assert r2["pending"] == 0 and r2["partial_articles"] == 0
    assert rec2.calls == [2]
    assert not wd.exists()                                       # work dir cleaned after the checkpoint


def test_second_timeout_accepts_a_blank_page_and_marks_the_article_partial(env):
    s = _built(env)
    assert _ocr(env, s, TimingOut(hang_pages=[2]))["status"] == "partial"
    rec = TimingOut(hang_pages=[2])
    r = _ocr(env, s, rec)                                        # the resume times out on the same page
    assert r["articles_ocrd"] == 1 and r["partial_articles"] == 1 and r["pending"] == 0, r
    assert r["errors"] == 0 and r["status"] == "partial"        # done, but flagged (the CLI exits 1)
    assert r["page_errors"] == 1 and r["page_timeouts"] == 1
    assert rec.calls == [2]                                      # only the timed-out page was retried
    done = _done(s)
    assert list(done) == [SCAN]
    meta = json.loads(gzip.decompress(ocr.cache_path(s, done[SCAN]).read_bytes()))
    assert meta["partial_pages"] == [3] and meta["pages"] == 5
    assert page_text(0)[:30] in meta["text"] and page_text(2)[:30] not in meta["text"]


def test_other_page_errors_keep_the_old_blank_cache_behaviour(env):
    s = _built(env)
    rec = Recognizer(fail_pages=[1])
    r = _ocr(env, s, rec)
    assert r["status"] == "ok" and r["page_errors"] == 1 and r["articles_ocrd"] == 1
    assert r["page_timeouts"] == 0 and r["partial_articles"] == 0
