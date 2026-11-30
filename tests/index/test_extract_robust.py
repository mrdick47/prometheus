"""Extractor robustness: deep PDF page trees and lone surrogates (two entries that failed on
POSEIDON on Nov 29 2026):
  zimgit-post-disaster_en  files/Knots (11).pdf  sha256 235ba6d8...4a5b
      LimitReachedError: Maximum page tree depth reached: 101 > 100.
  wikiversity_en_all_maxi  _assets_/.../FOL3.A.Semantics.20170916.pdf  sha256 dd434335...84b3
      UnicodeEncodeError: ... '\\ud835' ... surrogates not allowed
The real PDFs are not vendored (licensing unclear); pdfgen builds PDFs with the same defects."""
import io
import json

import pytest
from libzim.writer import Creator, Hint, Item, StringProvider

from prometheus_index import extract, ops
from prometheus_index.config import Source, is_verified, source_id
from prometheus_index.engine import Log, Run, config_signature
from prometheus_index.store import IndexStore

from pdfgen import deep_chain_pdf, surrogate_cmap_pdf

pypdf = pytest.importorskip("pypdf")
LOG = Log(None, echo=False)


def test_extractor_identity_unchanged():
    # Must not change: a new ID would flag every index as model-mismatch and force rebuilds.
    assert extract.EXTRACTOR_VERSION in ("html-v1+pdf-pypdf-v1", "html-v1+pdf-pypdf-v1+ft")


def test_deep_page_tree_fixture_trips_pypdf_default_limit():
    with pytest.raises(Exception) as ei:
        len(pypdf.PdfReader(io.BytesIO(deep_chain_pdf())).pages)
    assert extract._is_page_tree_depth_error(ei.value), ei.value


def test_deep_page_tree_pdf_extracts_every_page_in_order():
    text = extract.pdf_to_text(deep_chain_pdf(160))
    pos = [text.index(f"knot page {i} of the chain") for i in range(1, 161)]
    assert pos == sorted(pos)


def test_deep_retry_does_not_leak_the_raised_limit():
    extract.pdf_to_text(deep_chain_pdf(160))
    assert pypdf.get_configuration().page_tree_maximum_depth == 100


def test_shallow_pdf_text_identical_to_plain_pypdf():
    raw = deep_chain_pdf(20)              # under the default limit: the normal path
    r = pypdf.PdfReader(io.BytesIO(raw))
    plain = extract._normalize("\n\n".join(p.extract_text() or "" for p in r.pages))
    assert extract.pdf_to_text(raw) == plain


def test_cyclic_page_tree_still_fails():
    # a corrupt tree must stay an error (counted by the engine), not silently become "no text"
    with pytest.raises(Exception, match="(?i)cycl"):
        extract.pdf_to_text(deep_chain_pdf(160, cycle=True))


def test_other_page_list_errors_are_not_swallowed():
    with pytest.raises(Exception):
        extract.pdf_to_text(b"%PDF-1.4\nthis is not a pdf\n%%EOF\n")


@pytest.mark.parametrize("raw,want", [
    ("plain ascii", "plain ascii"),
    ("caf\u00e9 \U0001D504", "caf\u00e9 \U0001D504"),                 # already valid: untouched
    ("A structure \ud835 for \u03c4", "A structure \ufffd for \u03c4"),  # lone high surrogate
    ("tail \udd04", "tail \ufffd"),                                       # lone low surrogate
    ("pair \ud835\udd04 joined", "pair \U0001D504 joined"),               # split pair is rejoined
    ("\udcff\udc80", "\ufffd\ufffd"),                                     # surrogateescape debris
])
def test_clean_text(raw, want):
    got = extract.clean_text(raw)
    assert got == want
    got.encode("utf-8")
    assert extract.to_utf8(raw) == want.encode("utf-8")


def test_clean_text_returns_same_object_when_valid():
    s = "unchanged text \u2014 offsets stay put"
    assert extract.clean_text(s) is s


def test_surrogate_pdf_text_is_utf8_encodable():
    raw = pypdf.PdfReader(io.BytesIO(surrogate_cmap_pdf())).pages[0].extract_text()
    assert "\ud835" in raw                           # the fixture reproduces the defect
    text = extract.pdf_to_text(surrogate_cmap_pdf())
    assert "\ufffd" in text and "\ud835" not in text
    assert "MODEL THEORY LINE 3" in text
    text.encode("utf-8")


def test_sidecar_json_with_lone_surrogate():
    raw = json.dumps({"htmlBody": "<p>Set \\ud835 of models, long enough to keep.</p>"}).replace("\\\\", "\\")
    assert "\\ud835" in raw
    text = extract.sidecar_text("mindtouch", b"<html><head><title>T</title></head></html>", raw.encode())
    assert "Set \ufffd of models" in text
    text.encode("utf-8")


class _Any(Item):
    def __init__(self, path, mimetype, data, front=True):
        super().__init__()
        self._p, self._m, self._d, self._f = path, mimetype, data, front

    def get_path(self): return self._p
    def get_title(self): return self._p
    def get_mimetype(self): return self._m
    def get_contentprovider(self): return StringProvider(self._d)
    def get_hints(self): return {Hint.FRONT_ARTICLE: self._f}


def _zim(env, name, items):
    z = env.root / "library" / name
    with Creator(str(z)).config_indexing(False, "en") as c:
        c.set_mainpath(items[0][0])
        for p, m, d in items:
            c.add_item(_Any(p, m, d))
    (env.root / "run" / "verified" / (name + ".verified.json")).write_text(
        json.dumps({"filename": name, "size": z.stat().st_size}))
    s = Source(id=source_id(name), drive=env.root, zim=z)
    s.verified = is_verified(env.root, z)
    return s


def test_engine_indexes_both_pdfs_with_zero_errors(env):
    html = "<html><body><p>" + "ordinary page text " * 30 + "</p></body></html>"
    s = _zim(env, "pdfs_en_2026-01.zim", [
        ("A/page", "text/html", html),
        ("files/Knots (11).pdf", "application/pdf", deep_chain_pdf(160)),
        ("_assets_/x/FOL3.A.Semantics.20170916.pdf", "application/pdf", surrogate_cmap_pdf()),
    ])
    r = Run(s, "build", env.emb, env.settings, LOG).execute()
    assert r["status"] == "ok" and r["errors"] == 0, r
    st = IndexStore(s.index_dir, readonly=True)
    try:
        n = dict(st.db.execute("SELECT path,nrows FROM articles"))
        assert st.get("errors") == "0"
    finally:
        st.close()
    assert n["files/Knots (11).pdf"] >= 2 and n["_assets_/x/FOL3.A.Semantics.20170916.pdf"] >= 1, n
    hits = ops.query([s], env.emb, "knot page 150 of the chain", k=5)
    assert any(h["path"] == "files/Knots (11).pdf" and "knot page" in h["snippet"] for h in hits)
    v = ops.verify_source(s, config_signature(env.emb), deep=True, emb=env.emb)
    assert v["state"] == "up to date" and not v["problems"], v
