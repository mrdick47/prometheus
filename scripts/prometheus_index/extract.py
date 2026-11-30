"""Deterministic text extraction and chunking.

The index stores (article path, start, end) byte offsets into the text this
module produces, so extraction must be reproducible: the extractor version is
recorded in each index and a mismatch forces a rebuild.
"""
from __future__ import annotations

import io
import re
from html.parser import HTMLParser

import importlib.util
import logging

# pypdf decodes some fonts differently when fontTools is installed, which moves
# offsets, so its presence is part of the extractor identity (a change flags the
# index as model-mismatch and asks for a rebuild instead of returning wrong text).
EXTRACTOR_VERSION = "html-v1+pdf-pypdf-v1" + (
    "+ft" if importlib.util.find_spec("fontTools") else "")
logging.getLogger("pypdf").setLevel(logging.ERROR)
CHUNK_MAX_BYTES = 1200
CHUNK_MIN_BYTES = 24
# Per-article chunk cap (BAC-252). 32768 x 1200 B is ~39 MB of text: a safety limit for
# pathological entries, above the longest real article (a 24,192-chunk Gutenberg book).
# The cap an index was built with is recorded in its meta ("max_chunks"); indexes from
# before BAC-252 have none and were built at LEGACY_MAX_CHUNKS.
MAX_CHUNKS_PER_ARTICLE = 32768
LEGACY_MAX_CHUNKS = 256

_SKIP = {"script", "style", "noscript", "svg", "head", "template", "nav", "footer"}
_BLOCK = {
    "p", "div", "br", "li", "ul", "ol", "tr", "table", "section", "article", "h1", "h2",
    "h3", "h4", "h5", "h6", "pre", "blockquote", "dd", "dt", "dl", "hr", "figure",
    "figcaption", "caption", "main", "aside", "header", "form", "body", "html",
}
_WS = re.compile(r"[ \t\r\f\v\u00a0]+")


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP:
            self.skip += 1
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag in _BLOCK and tag not in _SKIP:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def clean_text(s: str) -> str:
    """Make text encodable as UTF-8. Valid surrogate pairs are joined into their character and
    lone surrogates (e.g. a PDF ToUnicode CMap mapping a glyph to <D835>) become U+FFFD.
    Text that already encodes is returned unchanged, so existing indexes keep their offsets
    (text with a surrogate could never be indexed before: the UTF-8 encode raised)."""
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def to_utf8(s: str) -> bytes:
    """UTF-8 bytes of extracted text; every place that encodes article text uses this."""
    return clean_text(s).encode("utf-8")


def _normalize(raw: str) -> str:
    raw = clean_text(raw)
    lines = [_WS.sub(" ", ln).strip() for ln in raw.replace("\r", "\n").split("\n")]
    out: list[str] = []
    blank = 0
    for ln in lines:
        if ln:
            out.append(ln)
            blank = 0
        else:
            blank += 1
            if blank == 1 and out:
                out.append("")
    return "\n".join(out).strip()


def decode_bytes(b: bytes) -> str:
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode("utf-8", errors="replace")


def html_to_text(raw: bytes) -> str:
    p = _Text()
    try:
        p.feed(decode_bytes(raw))
        p.close()
    except Exception:
        pass
    # Single newlines from block tags become paragraph breaks via double newline.
    return _normalize("".join(p.parts).replace("\n", "\n\n"))


# pypdf stops at a page tree deeper than 100 levels (a guard against hostile files), but real
# PDFs have valid deeper trees: "files/Knots (11).pdf" in zimgit-post-disaster is a 160-level
# chain with one page per level. pypdf walks the tree iteratively and still rejects cycles and
# oversized trees (page_tree_maximum_entries), so a PDF that hits the depth limit is re-read
# once with this limit. Other PDFs never take this path, so their text is unchanged.
DEEP_PAGE_TREE_DEPTH = 10_000


def _is_page_tree_depth_error(ex: Exception) -> bool:
    return type(ex).__name__ == "LimitReachedError" and "page tree depth" in str(ex)


def _pdf_pages(pypdf, raw: bytes) -> list[str]:
    reader = pypdf.PdfReader(io.BytesIO(raw))
    pages = []
    for page in reader.pages:  # the first access flattens the page tree; may raise
        try:
            pages.append(page.extract_text() or "")
        except Exception:
            pages.append("")
    return pages


def pdf_to_text(raw: bytes) -> str:
    try:
        import pypdf  # optional dependency
    except ImportError:
        raise RuntimeError("pypdf is required to index PDF entries (pip install pypdf)")
    try:
        pages = _pdf_pages(pypdf, raw)
    except Exception as ex:
        # Only the depth guard is retried. Any other page-list failure (cycles, broken xref,
        # too many entries) still raises, so the engine counts the entry as an error.
        apply = getattr(pypdf, "apply_configuration", None)
        if not _is_page_tree_depth_error(ex) or apply is None:
            raise
        with apply(page_tree_maximum_depth=DEEP_PAGE_TREE_DEPTH):
            pages = _pdf_pages(pypdf, raw)
    return _normalize("\n\n".join(pages))


INDEXABLE = ("text/html", "application/xhtml+xml", "text/plain", "application/pdf")


def is_indexable(mimetype: str) -> bool:
    m = mimetype.split(";")[0].strip().lower()
    return m in INDEXABLE


def entry_to_text(mimetype: str, content: bytes) -> str:
    m = mimetype.split(";")[0].strip().lower()
    if m in ("text/html", "application/xhtml+xml"):
        return html_to_text(content)
    if m == "text/plain":
        return _normalize(decode_bytes(content))
    if m == "application/pdf":
        return pdf_to_text(content)
    return ""


def chunk_offsets(text_bytes: bytes, max_bytes: int = CHUNK_MAX_BYTES,
                  min_bytes: int = CHUNK_MIN_BYTES,
                  max_chunks: int = MAX_CHUNKS_PER_ARTICLE) -> list[tuple[int, int]]:
    """Return [(start, end)] byte offsets into text_bytes. Cuts at ASCII boundaries."""
    n = len(text_bytes)
    out: list[tuple[int, int]] = []
    pos = 0
    ws = b" \n\t"
    while pos < n and len(out) < max_chunks:
        while pos < n and text_bytes[pos] in ws:
            pos += 1
        if pos >= n:
            break
        end = min(pos + max_bytes, n)
        if end < n:
            floor = pos + max_bytes // 3
            cut = text_bytes.rfind(b"\n\n", floor, end)
            if cut < 0:
                cut = text_bytes.rfind(b"\n", floor, end)
            if cut < 0:
                cut = text_bytes.rfind(b". ", floor, end)
                if cut >= 0:
                    cut += 1
            if cut < 0:
                cut = text_bytes.rfind(b" ", floor, end)
            if cut > pos:
                end = cut
            else:
                while end > pos and (text_bytes[end] & 0xC0) == 0x80:
                    end -= 1
        e = end
        while e > pos and text_bytes[e - 1] in ws:
            e -= 1
        if e - pos >= min_bytes or (not out and e > pos):
            out.append((pos, e))
        pos = max(end, pos + 1)
    return out


# -- SPA-style ZIMs (BAC-250) ---------------------------------------------------
# Some openZIM scrapers ship a JavaScript app: every front article is a tiny
# meta-refresh stub into index.html#/..., and the real text lives in a JSON
# sidecar entry. html-v1 sees an empty <body>, so those sources index nothing.
# For a recognised layout the indexer reads the sidecar instead and keeps the
# stub's path, so hits still open the right page in Kiwix. Only sources with
# such a layout carry the "+spa-v1-<layout>" extractor suffix, so every other
# index keeps its identity and needs no rebuild.
SPA_VERSION = "spa-v1"
_REFRESH = re.compile(rb"<meta[^>]+http-equiv=[\"']?refresh", re.I)
_TITLE = re.compile(r"<title>(.*?)</title>", re.I | re.S)
_MT_PAGE = re.compile(r"index/page_(\d+)")
_YT_PAGE = re.compile(r"index/([^/]+)")


def _metadata(arc, key: str) -> str:
    try:
        if key in arc.metadata_keys:
            return bytes(arc.get_metadata(key)).decode("utf-8", "replace")
    except Exception:
        pass
    return ""


def _has(arc, path: str) -> bool:
    try:
        return bool(arc.has_entry_by_path(path))
    except Exception:
        return False


def zim_layout(arc) -> str | None:
    """'mindtouch' (LibreTexts), 'youtube' (youtube2zim) or None for ordinary ZIMs."""
    scraper = _metadata(arc, "Scraper").lower()
    if scraper.startswith("mindtouch2zim") and _has(arc, "content/shared.json"):
        return "mindtouch"
    if scraper.startswith("youtube2zim") and _has(arc, "channel.json"):
        return "youtube"
    return None


def extractor_id(layout: str | None) -> str:
    return EXTRACTOR_VERSION + (f"+{SPA_VERSION}-{layout}" if layout else "")


def is_refresh_stub(content: bytes) -> bool:
    return len(content) < 4096 and bool(_REFRESH.search(content))


def _read(arc, path: str) -> bytes | None:
    try:
        e = arc.get_entry_by_path(path)
        if e.is_redirect:
            e = e.get_redirect_entry()
        return bytes(e.get_item().content)
    except Exception:
        return None


def _stub_title(content: bytes) -> str:
    m = _TITLE.search(decode_bytes(content))
    return html_to_text(to_utf8(m.group(1))) if m else ""


def _join(*parts: str) -> str:
    return _normalize("\n\n".join(p for p in parts if p and p.strip()))


def _youtube_text(meta: dict) -> str:
    chapters = [c.get("title", "") for c in meta.get("chapterList") or []
                if c.get("title") and not c["title"].startswith("<Untitled")]
    videos = [v.get("title", "") for v in meta.get("videos") or [] if isinstance(v, dict)]
    return _join(meta.get("title") or "", meta.get("description") or "",
                 ("Chapters:\n" + "\n".join(chapters)) if chapters else "",
                 ("Videos:\n" + "\n".join(videos)) if videos else "")


def _sidecar_path(layout: str, path: str, arc) -> str | None:
    if layout == "mindtouch":
        m = _MT_PAGE.fullmatch(path)
        return f"content/page_content_{m.group(1)}.json" if m else None
    if layout == "youtube":
        m = _YT_PAGE.fullmatch(path)
        if not m:
            return None
        for cand in (f"videos/{m.group(1)}.json", f"playlists/{m.group(1)}.json"):
            if _has(arc, cand):
                return cand
    return None


def sidecar_raw(arc, layout: str | None, path: str, mimetype: str, content: bytes) -> bytes | None:
    """Raw JSON sidecar for a stub article of a known SPA layout, else None (cheap: no parsing)."""
    if not layout or mimetype.split(";")[0].strip().lower() not in ("text/html", "application/xhtml+xml"):
        return None
    if not is_refresh_stub(content):
        return None
    sp = _sidecar_path(layout, path, arc)
    return _read(arc, sp) if sp else None


def sidecar_text(layout: str, content: bytes, raw: bytes) -> str:
    import json
    title = _stub_title(content)
    try:
        meta = json.loads(decode_bytes(raw))
    except ValueError:
        return title
    if not isinstance(meta, dict):
        return title
    if layout == "mindtouch":
        body = meta.get("htmlBody") or ""
        return _join(title, html_to_text(to_utf8(body)))
    if layout == "youtube":
        return _youtube_text(meta) or title
    return title


def article_hash(content: bytes, raw: bytes | None) -> str:
    """Content hash that detects changes; covers the sidecar so a JSON edit re-embeds the page."""
    import hashlib
    return hashlib.sha256(content if raw is None else content + b"\0" + raw).hexdigest()[:32]


def article_text(arc, layout: str | None, path: str, mimetype: str,
                 content: bytes) -> tuple[str, str]:
    """(text, hash) for one entry. Search and verify must use this, not entry_to_text,
    so stored offsets line up with the text that was indexed."""
    raw = sidecar_raw(arc, layout, path, mimetype, content)
    text = entry_to_text(mimetype, content) if raw is None else sidecar_text(layout, content, raw)
    return text, article_hash(content, raw)
