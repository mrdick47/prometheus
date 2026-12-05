"""OCR pass for scanned PDFs (BAC-258).

A PDF whose text layer is shorter than ``min_text_bytes_for_pdf`` is indexed with no
chunks (counted as needs_ocr). ``index ocr <source>`` finds those articles, renders each
page with pypdfium2 (no poppler), reads it with Tesseract (pytesseract), and re-embeds
only those articles, in place:

* The source signature / extractor ID do not change, so no index goes model-mismatch and
  nothing is rebuilt. The OCR engine has its own ID (engine_id), stored per article in the
  ``ocr_text`` table of state.db and in meta ``ocr_engine``. A real run adds the Tesseract
  fingerprint (version + language-data sha256), so an article goes stale - and is OCR'd again -
  only when the engine really changes (``torch tools update --plan`` counts them first).
* Tesseract comes from the drive (apps/tesseract, installed by ``torch seed``) unless
  tesseract_cmd / $PROMETHEUS_TESSERACT name one; PATH and Program Files are a loud fallback.
* Query, verify and clone read OCR'd text from ``ocr_text`` (the PDF itself has none), so
  stored offsets keep pointing at the text that was embedded.
* Resumable: every finished page is written to ``run/ocr-work/<source>/<hash>/``; every
  finished article is one index checkpoint (vectors + ocr_text in one transaction). A crash
  or cancel loses at most the pages in flight.
* Pausable: ``index pause|resume|cancel <source>`` (the same control files as build).
* Low priority: the CLI applies set_low_priority (BAC-254) first; Tesseract child processes
  inherit BelowNormal / nice 19.
* Re-usable: finished text is also cached in ``run/ocr-cache/<source>/<hash>.json.gz``, so a
  later rebuild (which starts a fresh state.db) picks it up without OCRing again.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import wait as futures_wait
from pathlib import Path
from typing import Callable

from . import extract
from .config import Source
from .engine import (Cancelled, Interrupted, Log, Stopper, control_path, embed_chunks, job_path,
                     pack_pending, zim_layout)
from .fsutil import atomic_write_bytes, atomic_write_json, rmtree_retry
from .lockfile import LockBusy, SourceLock, hostname
from .ocrid import (DEFAULT_DPI, DEFAULT_LANG, OCR_VERSION, engine_id, engine_matches,  # noqa: F401
                    fingerprint, parse_tesseract_version)
from .store import IndexStore

WINDOWS_TESSERACT = (r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                     r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe")


class OcrUnavailable(RuntimeError):
    """pytesseract / pypdfium2 / the tesseract binary is missing."""


class OcrTimeout(Exception):
    """One page took longer than ``ocr_page_timeout`` (the Tesseract child was killed)."""


def tesseract_page(image_to_string: Callable, img, lang: str, limit: int) -> str:
    """One page through pytesseract. ``limit`` seconds (0 = none): pytesseract kills the Tesseract child
    when it expires and raises RuntimeError('Tesseract process timeout'), which becomes OcrTimeout."""
    try:
        return image_to_string(img, lang=lang, timeout=limit)
    except RuntimeError as e:
        if str(e) == "Tesseract process timeout":
            raise OcrTimeout(f"no result after {limit} s") from None
        raise


class ArticleIncomplete(Exception):
    """Pages timed out for the first time: the article is left unfinished so a resume retries them."""


DEFAULT_PAGE_TIMEOUT = 180


def page_timeout(settings: dict | None) -> int:
    """``ocr_page_timeout`` in seconds: 180 when unset or unreadable, 0 = no limit."""
    raw = (settings or {}).get("ocr_page_timeout")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_PAGE_TIMEOUT
    try:
        return max(0, int(float(str(raw).strip())))
    except ValueError:
        return DEFAULT_PAGE_TIMEOUT


def partial_exit(settings: dict | None) -> bool:
    """``ocr_partial_exit`` (default 1): does a run whose only problem is articles finished with
    timed-out blank pages exit 1 (the long-standing behaviour: a chain stops there) or 0?"""
    raw = str((settings or {}).get("ocr_partial_exit", "1")).strip().lower()
    return raw not in ("0", "no", "false", "off")


OCR_ENGINE = engine_id()


def is_pdf(mimetype: str) -> bool:
    return mimetype.split(";")[0].strip().lower() == "application/pdf"


# -- engine (real) -------------------------------------------------------------
def drive_tesseract(root: Path | None) -> Path | None:
    """The drive's own Tesseract (apps/tesseract, installed by torch seed), if present."""
    if not root:
        return None
    d = Path(root) / "apps" / "tesseract"
    for name in (("tesseract.exe",) if os.name == "nt" else ("tesseract", "tesseract.exe")):
        if (d / name).is_file():
            return d / name
    return None


def locate_tesseract(settings: dict | None = None, root: Path | None = None) -> tuple[str | None, str]:
    """(binary, where from). Order: tesseract_cmd (index.conf) or $PROMETHEUS_TESSERACT when set
    on purpose; the drive's apps/tesseract; then PATH and the standard Windows install dirs,
    which are off the drive and only a fallback (the caller warns)."""
    for c, how in (((settings or {}).get("tesseract_cmd") or "", "tesseract_cmd"),
                   (os.environ.get("PROMETHEUS_TESSERACT", ""), "PROMETHEUS_TESSERACT")):
        if c and Path(c).is_file():
            return c, how
    d = drive_tesseract(root)
    if d:
        return str(d), "drive"
    which = shutil.which("tesseract")
    if which:
        return which, "PATH"
    if os.name == "nt":
        for c in WINDOWS_TESSERACT:
            if Path(c).is_file():
                return c, "Program Files"
    return None, ""


def find_tesseract(settings: dict | None = None, root: Path | None = None) -> str | None:
    return locate_tesseract(settings, root)[0]


def probe_tesseract(cmd: str, lang: str = DEFAULT_LANG) -> dict:
    """version, tessdata dir and language-data hashes of a tesseract binary (runs it twice)."""
    kw = {"capture_output": True, "text": True, "timeout": 60}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000    # CREATE_NO_WINDOW
    v = subprocess.run([cmd, "--version"], **kw)
    version = parse_tesseract_version((v.stdout or "") + (v.stderr or ""))
    if not version:
        raise OcrUnavailable(f"tesseract at {cmd} does not run: {(v.stderr or v.stdout or '').strip()[:200]}")
    ll = subprocess.run([cmd, "--list-langs"], **kw)
    out = (ll.stdout or "") + (ll.stderr or "")
    md = re.search(r'languages in "([^"]+)"', out)
    langs = [x.strip() for x in out.splitlines()[1:] if x.strip()]
    tessdata = Path(md.group(1)) if md else None
    shas = {}
    for l in lang.split("+"):
        f = tessdata / f"{l}.traineddata" if tessdata else None
        if f and f.is_file():
            h = hashlib.sha256()
            with open(f, "rb") as fh:
                for b in iter(lambda: fh.read(1 << 20), b""):
                    h.update(b)
            shas[l] = h.hexdigest()
    return {"version": version, "tessdata": str(tessdata) if tessdata else None, "langs": langs,
            "traineddata": shas}


_WARNED: set = set()


def warn_not_drive(how: str, cmd: str) -> None:
    """One WARNING line (stderr) per process and binary when OCR would use a Tesseract that is not
    the drive's and was not named on purpose (PATH or Program Files; tesseract_cmd is explicit):
    its engine ID differs from a seeded drive's."""
    if how not in ("PATH", "Program Files") or (how, cmd) in _WARNED:
        return
    _WARNED.add((how, cmd))
    print(f"WARNING: OCR uses tesseract from {how} ({cmd}), not the drive: run `torch seed` to "
          f"install the drive's pinned Tesseract (apps/tesseract)", file=sys.stderr, flush=True)


def current_engine(settings: dict | None, root: Path | None) -> str:
    """Engine ID an OCR run would use now; the base ID (no fingerprint) when it cannot tell."""
    dpi = int((settings or {}).get("ocr_dpi", DEFAULT_DPI) or DEFAULT_DPI)
    lang = (settings or {}).get("ocr_lang") or DEFAULT_LANG
    cmd, how = locate_tesseract(settings, root)
    if not cmd:
        return engine_id(dpi, lang)
    if how == "drive":
        os.environ.setdefault("TESSDATA_PREFIX", str(Path(cmd).parent / "tessdata"))
    else:
        warn_not_drive(how, cmd)
    try:
        p = probe_tesseract(cmd, lang)
        if all(l in p["traineddata"] for l in lang.split("+")):
            return engine_id(dpi, lang, fingerprint(p["version"], p["traineddata"], lang))
    except (OSError, subprocess.SubprocessError, OcrUnavailable):
        pass
    return engine_id(dpi, lang)


def real_engine(settings: dict | None = None, root: Path | None = None):
    """(render, recognize, info) using pypdfium2 + pytesseract. Raises OcrUnavailable."""
    try:
        import pypdfium2 as pdfium
        import pytesseract
    except ImportError as e:
        raise OcrUnavailable(f"{e.name} is not installed (pip install -r "
                             f"scripts/prometheus_index/requirements-ocr.txt)") from e
    cmd, how = locate_tesseract(settings, root)
    if not cmd:
        raise OcrUnavailable("tesseract binary not found (expected the drive's apps/tesseract: run "
                             "`torch seed`; or set tesseract_cmd in config/index.conf)")
    if how == "drive":
        # the drive's language data, whatever a system install or the user environment says
        os.environ["TESSDATA_PREFIX"] = str(Path(cmd).parent / "tessdata")
    else:
        warn_not_drive(how, cmd)
    pytesseract.pytesseract.tesseract_cmd = cmd
    lang = (settings or {}).get("ocr_lang") or DEFAULT_LANG
    try:
        probe = probe_tesseract(cmd, lang)
    except (OSError, subprocess.SubprocessError) as e:
        raise OcrUnavailable(f"tesseract at {cmd} does not run: {e}") from e
    version, langs = probe["version"], probe["langs"]
    for l in lang.split("+"):
        if l not in langs or l not in probe["traineddata"]:
            raise OcrUnavailable(f"tesseract language data '{l}' missing ({l}.traineddata in "
                                 f"{probe['tessdata']})")
    fp = fingerprint(version, probe["traineddata"], lang)
    # One Tesseract thread per page; pages run in parallel instead (better on many cores).
    os.environ.setdefault("OMP_THREAD_LIMIT", "1")

    class Doc:
        """pdfium document: len(), image(i, dpi) -> PIL image, close(). Not thread-safe:
        pages are rendered on the calling thread, OCR runs in the pool."""

        def __init__(self, pdf: bytes):
            self.doc = pdfium.PdfDocument(pdf)

        def __len__(self):
            return len(self.doc)

        def image(self, i: int, dpi: int):
            page = self.doc[i]
            try:
                return page.render(scale=dpi / 72.0, grayscale=True).to_pil()
            finally:
                page.close()

        def close(self):
            self.doc.close()

    def render(pdf: bytes):
        return Doc(pdf)

    limit = page_timeout(settings)

    def recognize(img) -> str:
        return tesseract_page(pytesseract.image_to_string, img, lang, limit)

    return render, recognize, {"tesseract": cmd, "tesseract_from": how, "tesseract_version": version,
                               "tessdata": probe["tessdata"], "fingerprint": fp, "page_timeout": limit,
                               "pypdfium2": getattr(pdfium, "V_PYPDFIUM2", "?"), "lang": lang}


def page_count(pdf: bytes) -> int:
    try:
        import pypdfium2 as pdfium
        doc = pdfium.PdfDocument(pdf)
        try:
            return len(doc)
        finally:
            doc.close()
    except ImportError:
        import io

        import pypdf
        with pypdf.apply_configuration(page_tree_maximum_depth=extract.DEEP_PAGE_TREE_DEPTH):
            return len(pypdf.PdfReader(io.BytesIO(pdf)).pages)


# -- cache / work dirs ---------------------------------------------------------
def cache_path(src: Source, h: str) -> Path:
    return src.drive / "run" / "ocr-cache" / src.id / f"{h}.json.gz"


def work_dir(src: Source, h: str) -> Path:
    return src.drive / "run" / "ocr-work" / src.id / h


def read_cache(src: Source, h: str, engine: str) -> tuple[str, int, str] | None:
    """(text, pages, engine the text was made with) of a cached OCR result, or None."""
    p = cache_path(src, h)
    try:
        d = json.loads(gzip.decompress(p.read_bytes()).decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not engine_matches(d.get("engine"), engine) or d.get("hash") != h:
        return None
    return d["text"], int(d.get("pages", 0)), d["engine"]


def write_cache(src: Source, h: str, engine: str, text: str, pages: int, path: str,
                partial_pages: list[int] | None = None) -> None:
    meta = {"engine": engine, "hash": h, "path": path, "pages": pages, "text": text, "created": time.time()}
    if partial_pages:
        meta["partial_pages"] = partial_pages        # pages accepted blank after two timeouts (1-based)
    body = json.dumps(meta).encode("utf-8")
    atomic_write_bytes(cache_path(src, h), gzip.compress(body, 6))


def indexed_text(st: IndexStore, arc, layout, path: str, mimetype: str,
                 content: bytes) -> tuple[str, str]:
    """(text, hash) that an article's stored offsets point into: the OCR text when this exact
    content was OCR'd, otherwise the extractor's text. Query and verify use this."""
    text, h = extract.article_text(arc, layout, path, mimetype, content)
    if is_pdf(mimetype):
        o = st.ocr_text(path, h)
        if o is not None:
            return o[0], h
    return text, h


# -- candidates ----------------------------------------------------------------
def candidates(st: IndexStore, arc, min_bytes: int, engine: str | None = None) -> list[dict]:
    """PDF articles with (almost) no text that are not OCR'd for their current content (and,
    given ``engine``, not by that engine: a changed Tesseract makes them stale)."""
    done = st.ocr_done_engines()
    rows = list(st.low_text_articles(min_bytes))
    if engine is not None:
        # OCR'd by another engine: its (OCR) text is long, so low_text_articles does not list it
        low = {r[1] for r in rows}
        for path, (oh, oe) in sorted(done.items()):
            if path not in low and not engine_matches(oe, engine):
                a = st.db.execute("SELECT id, hash, nrows FROM articles WHERE path=?", (path,)).fetchone()
                if a and a[1] == oh:
                    rows.append((int(a[0]), path, a[1], int(a[2] or 0)))
    out = []
    for aid, path, h, n in rows:
        d = done.get(path)
        if d and d[0] == h and (engine is None or engine_matches(d[1], engine)):
            continue
        try:
            it = arc.get_entry_by_path(path).get_item()
        except Exception:
            continue
        if not is_pdf(it.mimetype):
            continue
        out.append({"id": aid, "path": path, "hash": h, "nrows": n, "bytes": int(it.size)})
    return out


# -- the pass ------------------------------------------------------------------
class OcrRun:
    def __init__(self, src: Source, emb, settings: dict, log: Log, stopper: Stopper | None = None,
                 render: Callable | None = None, recognize: Callable | None = None,
                 info: dict | None = None, max_articles: int = 0, max_pages: int = 0,
                 crash_after_pages: int | None = None):
        self.src, self.emb, self.settings, self.log = src, emb, settings, log
        self.stopper = stopper or Stopper()
        self.render, self.recognize, self.info = render, recognize, info or {}
        self.dpi = int(settings.get("ocr_dpi", DEFAULT_DPI) or DEFAULT_DPI)
        self.lang = settings.get("ocr_lang") or DEFAULT_LANG
        self.engine = engine_id(self.dpi, self.lang, (info or {}).get("fingerprint", ""))
        w = int(settings.get("ocr_workers", 0) or 0)
        self.workers = w if w > 0 else max(1, (os.cpu_count() or 2) // 2)
        self.min_pdf = int(settings.get("min_text_bytes_for_pdf", 200))
        self.batch = int(settings.get("embed_batch", 64))
        self.stale_after = int(settings.get("lock_stale_after_sec", 21600))
        self.max_articles, self.max_pages = max_articles, max_pages
        self.crash_after_pages = crash_after_pages
        self.pages_done = 0
        self._partial: dict[str, list[int]] = {}      # article hash -> pages accepted blank (timeouts)
        self.t0 = time.time()
        self.job: dict = {}

    def _job(self, state: str, **kw):
        self.job.update({"source": self.src.id, "drive": str(self.src.drive), "mode": "ocr",
                         "state": state, "pid": os.getpid(), "host": hostname(),
                         "updated": time.time(), "started": self.t0, **kw})
        try:
            atomic_write_json(job_path(self.src.drive, self.src.id), self.job)
        except OSError:
            pass

    def _ctl(self) -> str | None:
        try:
            return control_path(self.src.drive, self.src.id).read_text(encoding="utf-8").strip() or None
        except OSError:
            return None

    def _check(self, lock: SourceLock, where: dict):
        """Stop/pause/cancel between pages (the page files already on disk are kept)."""
        if self.stopper.flag:
            raise Interrupted()
        ctl = self._ctl()
        if ctl is None:
            return
        if ctl.startswith("cancel"):
            raise Cancelled(discard=ctl == "cancel-discard")
        if ctl == "pause":
            self.log.info(f"{self.src.label}: OCR paused")
            self._job("paused", **where)
            while True:
                time.sleep(1.0)
                lock.heartbeat()
                if self.stopper.flag:
                    raise Interrupted()
                c2 = self._ctl()
                if c2 is None:
                    self.log.info(f"{self.src.label}: OCR resumed")
                    self._job("running", **where)
                    return
                if c2.startswith("cancel"):
                    raise Cancelled(discard=c2 == "cancel-discard")

    def execute(self) -> dict:
        src = self.src
        res = {"source": src.id, "drive": str(src.drive), "mode": "ocr"}
        if not (src.index_dir / "state.db").is_file():
            return {**res, "status": "missing", "detail": "no index; run build first"}
        lock = SourceLock(src.lock_path, self.stale_after)
        try:
            lock.acquire()
        except LockBusy as e:
            self.log.warn(f"{src.label}: OCR skipped, {e}")
            return {**res, "status": "locked", "detail": str(e)}
        try:
            return {**res, **self._run(lock)}
        except Interrupted:
            self._job("interrupted")
            self.log.warn(f"{src.label}: OCR interrupted; finished pages kept, rerun to resume")
            return {**res, "status": "interrupted"}
        except Cancelled as c:
            try:
                control_path(src.drive, src.id).unlink()
            except OSError:
                pass
            if c.discard:
                rmtree_retry(src.drive / "run" / "ocr-work" / src.id)
            self._job("cancelled", discarded=c.discard)
            self.log.warn(f"{src.label}: OCR cancelled" + (", unfinished pages discarded" if c.discard
                                                           else "; finished pages kept"))
            return {**res, "status": "cancelled", "discarded": c.discard}
        finally:
            lock.release()

    def _run(self, lock: SourceLock) -> dict:
        from libzim.reader import Archive

        src, log = self.src, self.log
        st = IndexStore(src.index_dir)
        try:
            if st.get("run_state") != "idle" or st.get("completed") is None \
                    or st.get("recap_state") == "running" or src.rebuild_dir.exists():
                return {"status": "busy", "detail": "index is not finished (build/update/rebuild "
                                                    "running or interrupted); finish it first"}
            arc = Archive(str(src.zim))
            if st.get("zim_uuid") != str(arc.uuid):
                return {"status": "stale", "detail": "source ZIM changed; run index update first"}
            todo = candidates(st, arc, self.min_pdf, self.engine)
            if self.max_articles:
                todo = todo[:self.max_articles]
            total = len(todo)
            counters = {"articles_ocrd": 0, "from_cache": 0, "pages": 0, "page_errors": 0,
                        "still_empty": 0, "errors": 0, "chunks": 0, "page_timeouts": 0,
                        "partial_articles": 0}
            log.info(f"{src.label}: OCR {total} scanned PDF(s) with {self.engine}, "
                     f"{self.workers} worker(s) {json.dumps(self.info)}")
            self._job("running", entry=0, total=total, counters=counters)
            for i, c in enumerate(todo):
                where = {"entry": i, "total": total, "article": c["path"], "counters": dict(counters)}
                self._check(lock, where)
                try:
                    text, pages, cached = self._article(arc, c, lock, where, counters)
                except (Interrupted, Cancelled):
                    raise
                except ArticleIncomplete as ex:
                    counters["errors"] += 1          # left unfinished on purpose; the next run retries
                    log.warn(f"{src.id}: OCR {c['path']}: {ex}")
                    continue
                except Exception as ex:
                    counters["errors"] += 1
                    log.warn(f"{src.id}: OCR {c['path']}: {type(ex).__name__}: {ex}")
                    continue
                tb = extract.to_utf8(text)
                offs = extract.chunk_offsets(tb)
                chunks = [tb[s:e].decode("utf-8") for s, e in offs]
                if not chunks:
                    counters["still_empty"] += 1
                pending = [(c["path"], c["hash"], chunks, offs)]
                recs, arts = pack_pending(pending)
                st.checkpoint(embed_chunks(self.emb, chunks, self.batch), recs, arts, [], -1,
                              extra_meta={"state_note": "ocr checkpoint"},
                              ocr_rows=[(c["path"], c["hash"], self.engine, pages, text)])
                lock.heartbeat()
                if not cached:
                    write_cache(src, c["hash"], self.engine, text, pages, c["path"],
                                self._partial.get(c["hash"]))
                rmtree_retry(work_dir(src, c["hash"]))
                counters["articles_ocrd"] += 1
                counters["from_cache"] += int(cached)
                counters["chunks"] += len(chunks)
                el = max(time.time() - self.t0, 1e-6)
                log.info(f"{src.id}: OCR {i + 1}/{total} {c['path']}: {pages} pages -> "
                         f"{len(tb)} B, {len(chunks)} chunks" + (" (cache)" if cached else ""))
                self._job("running", entry=i + 1, total=total, counters=dict(counters),
                          eta_sec=(total - i - 1) * el / (i + 1))
            left = len(candidates(st, arc, self.min_pdf, self.engine))
            st.set_many({"ocr_engine": self.engine, "ocr_articles": len(st.ocr_done()),
                         "ocr_pending": left, "ocr_completed": time.time()})
            stats = st.stats()
            log.info(f"{src.label}: OCR done. {counters['articles_ocrd']} article(s), "
                     f"{counters['pages']} page(s), {counters['chunks']} chunks, "
                     f"{counters['errors']} error(s), {left} still pending")
            self._job("done", entry=total, total=total, counters=counters)
            return {"status": "ok" if not (counters["errors"] or counters["partial_articles"]) else "partial", **counters,
                    "pending": left, **stats}
        finally:
            st.close()

    def _article(self, arc, c: dict, lock: SourceLock, where: dict, counters: dict):
        """OCR one PDF page by page. Returns (text, pages, from_cache)."""
        src = self.src
        hit = read_cache(src, c["hash"], self.engine)
        if hit is not None:
            return hit[0], hit[1], True
        if self.render is None or self.recognize is None:
            raise OcrUnavailable("no OCR engine")
        pdf = bytes(arc.get_entry_by_path(c["path"]).get_item().content)
        wd = work_dir(src, c["hash"])
        wd.mkdir(parents=True, exist_ok=True)
        meta = wd / "meta.json"
        if not meta.exists():
            atomic_write_json(meta, {"path": c["path"], "hash": c["hash"], "engine": self.engine})
        doc = self.render(pdf)
        n = len(doc)
        if self.max_pages and n > self.max_pages:
            doc.close()
            raise RuntimeError(f"{n} pages > --max-pages {self.max_pages}")
        texts: dict[int, str] = {}
        for i in range(n):
            pf = wd / f"p{i + 1:05d}.txt"
            if pf.exists():
                texts[i] = pf.read_text(encoding="utf-8")
        inflight: dict = {}
        page_where = dict(where)

        retry_pages: list[int] = []         # first timeout: no blank cache, the article stays unfinished
        partial_pages: list[int] = []       # second timeout: blank accepted, the article is partial

        def timeout_marker(i: int) -> Path:
            return wd / f"p{i + 1:05d}.timeouts"

        def drain(block_all: bool):
            for i in sorted(list(inflight)):
                fut = inflight[i]
                if not block_all and not fut.done():
                    continue
                try:
                    t = wait_result(fut) or ""
                except OcrTimeout as ex:
                    counters["page_errors"] += 1
                    counters["page_timeouts"] += 1
                    mk = timeout_marker(i)
                    seen = mk.exists()               # kept across runs: this is the second timeout
                    where_ = f"{src.id}: OCR {c['path']} page {i + 1}"
                    if not seen:
                        atomic_write_bytes(mk, b"1")
                        retry_pages.append(i)
                        self.log.warn(f"{where_}: timed out ({ex}); not cached, a resume retries it")
                        del inflight[i]
                        continue
                    partial_pages.append(i)
                    atomic_write_bytes(mk, b"2")     # accepted blank (survives a crash before the checkpoint)
                    self.log.warn(f"{where_}: timed out again ({ex}); accepted as blank, article is partial")
                    t = ""
                except Exception as ex:
                    counters["page_errors"] += 1
                    self.log.warn(f"{src.id}: OCR {c['path']} page {i + 1}: {type(ex).__name__}: {ex}")
                    t = ""
                atomic_write_bytes(wd / f"p{i + 1:05d}.txt", t.encode("utf-8"))
                texts[i] = t
                counters["pages"] += 1
                self.pages_done += 1
                del inflight[i]
                if self.crash_after_pages is not None and self.pages_done >= self.crash_after_pages:
                    from .engine import SimulatedCrash
                    raise SimulatedCrash()

        pool = ThreadPoolExecutor(max_workers=self.workers)
        hard = False
        try:
            try:
                for i in range(n):
                    if i in texts:               # finished before an interruption
                        continue
                    img = doc.image(i, self.dpi)  # render here: pdfium is not thread-safe
                    while len(inflight) >= self.workers * 2:
                        drain(False)
                        if len(inflight) >= self.workers * 2:
                            time.sleep(0.05)
                    inflight[i] = pool.submit(self.recognize, img)
                    drain(False)
                    page_where.update(page=i + 1, pages=n)
                    self._check(lock, page_where)
                    lock.heartbeat()
                drain(True)
            except BaseException as ex:
                hard = isinstance(ex, KeyboardInterrupt)    # the second Ctrl+C (Stopper._h)
                if not hard:
                    # a clean stop or an error: keep finished pages, let running Tesseract calls
                    # end before unwinding (a Ctrl+C during this wait is a hard stop, not swallowed)
                    for f in inflight.values():
                        f.cancel()
                    try:
                        drain(True)
                    except KeyboardInterrupt:
                        hard = True
                    except BaseException:
                        pass
                if hard:
                    # "stop now": never wait for a hung Tesseract call (on Windows that wait cannot
                    # be interrupted). Finished pages are already on disk; the rest is redone on resume.
                    abandon(inflight.values())
                raise
        finally:
            doc.close()
            pool.shutdown(wait=not hard, cancel_futures=hard)
        if retry_pages:
            nums = ", ".join(str(i + 1) for i in sorted(retry_pages))
            raise ArticleIncomplete(f"page(s) {nums} of {n} timed out ({page_timeout(self.settings)} s each); "
                                    f"the article is left unfinished, run `ocr` again to retry them")
        # blank = accepted after two timeouts AND still empty: a leftover "2" marker (a crash between the
        # marker and the page file) must not mark a page that OCR'd fine on the retry as partial
        blank = [i + 1 for i in range(n) if not texts.get(i) and timeout_marker(i).exists()
                 and timeout_marker(i).read_text(encoding="ascii", errors="replace").strip() == "2"]
        if blank:
            self._partial[c["hash"]] = blank
            counters["partial_articles"] += 1
            self.log.warn(f"{src.id}: OCR {c['path']}: PARTIAL, page(s) {', '.join(map(str, blank))} of {n} "
                          f"timed out twice and are blank")
        # timeouts that were accepted as blank are not failures (otherwise an article whose every page
        # times out twice, e.g. a 1-page PDF, raised here on run 2 and only finished on run 3)
        if counters["page_errors"] - counters["page_timeouts"] and all(not texts.get(i) for i in range(n)) and n:
            raise RuntimeError(f"every page failed OCR ({n} pages)")
        text = extract._normalize("\n\n".join(texts.get(i, "") for i in range(n)))
        return text, n, False


_ABANDONED: list = []


def abandon(futures) -> None:
    """Remember workers that were still running at a hard stop (see ``hung_workers``)."""
    for f in futures:
        f.cancel()
        if not f.done():
            _ABANDONED.append(f)


def hung_workers() -> bool:
    """True if a hard stop left a worker thread running. The interpreter would wait for it at exit
    (concurrent.futures joins its threads), so the entry point exits without waiting: see cli.run."""
    return any(not f.done() for f in _ABANDONED)


def wait_result(fut, slice_s: float = 0.2):
    """fut.result(), waiting in short slices. On Windows a wait with no timeout is not interrupted
    by Ctrl+C (the signal handler only runs when the wait returns), so a hung Tesseract call would
    make the run unstoppable."""
    while not fut.done():
        futures_wait([fut], timeout=slice_s)
    return fut.result()      # done: returns at once, or re-raises the worker's own exception


def plan(src: Source, settings: dict, count_pages: bool = True, engine: str | None = None) -> dict:
    """Read-only: OCR candidates of one source with page counts (``engine``: the engine a run
    would use, so articles OCR'd by another Tesseract count as waiting; see current_engine)."""
    from libzim.reader import Archive

    st = IndexStore(src.index_dir, readonly=True)
    try:
        arc = Archive(str(src.zim))
        cs = candidates(st, arc, int(settings.get("min_text_bytes_for_pdf", 200)), engine)
        pages = 0
        for c in cs:
            c["cached"] = read_cache(src, c["hash"], engine or engine_id(
                int(settings.get("ocr_dpi", DEFAULT_DPI) or DEFAULT_DPI),
                settings.get("ocr_lang") or DEFAULT_LANG)) is not None
            if count_pages:
                try:
                    c["pages"] = page_count(bytes(arc.get_entry_by_path(c["path"]).get_item().content))
                except Exception as e:
                    c["pages"] = None
                    c["error"] = f"{type(e).__name__}: {e}"
                pages += c.get("pages") or 0
        return {"source": src.id, "drive": str(src.drive), "candidates": cs, "articles": len(cs),
                "pages": pages, "ocr_done": len(st.ocr_done())}
    finally:
        st.close()
