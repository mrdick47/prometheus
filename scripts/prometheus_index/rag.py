"""Minimal local RAG server over the Prometheus vector indexes (BAC-259).

    python -m prometheus_index.rag [--host 127.0.0.1] [--port 8082] [--drive I:\\] [-k 5]

Started and stopped by ``scripts\\torch.ps1 ai start|stop|status``. Standard library only
(http.server); the embedding model is loaded once at start-up.

  GET /  or /health          {"ok": true, "sources": N, "model": ..., "llm": bool}
  GET /sources               indexes this server searches (source, drive, articles, chunks)
  GET /query?q=TEXT&k=5[&source=a,b]
                             top-k chunks: score, source, title, path, snippet, stale, and
                             kiwix_url (a link into kiwix-serve for the full article)
  GET /ask?q=TEXT&k=5        retrieve, then ask a local OpenAI-compatible LLM (llamafile on
                             LLAMAFILE_PORT, 8081) to answer from those chunks, with sources.
                             503 when no local model is running; /query always works.

Search is the indexer's brute-force int8 scan (store.search) over every searched index, so
latency grows with the number of chunks; narrow it with &source= on large drive sets.
Binds 127.0.0.1 only: --host must be a loopback address (127.0.0.0/8, ::1 or localhost); the
API is never offered to the LAN. Nothing here downloads or installs a model.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import ops
from .config import discover_sources, drives_from, find_root, load_settings
from .fsutil import safe_streams
from .embed import load_embedder

PROMPT = ("You answer questions using only the numbered excerpts from an offline library. "
          "Cite excerpts like [1]. If the excerpts do not contain the answer, say so.")


def read_conf(root: Path) -> dict:
    """KEY=VALUE pairs from config/prometheus.conf (environment wins, like the launchers)."""
    conf = {}
    f = root / "config" / "prometheus.conf"
    if f.is_file():
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            conf[k.strip()] = os.environ.get(k.strip()) or v.strip()
    return conf


def kiwix_url(base: str | None, zim_name: str, path: str) -> str | None:
    """kiwix-serve 3.x URL of an article: /content/<book>/<path>, book = ZIM file stem."""
    if not base:
        return None
    book = zim_name[:-4] if zim_name.lower().endswith(".zim") else zim_name
    return f"{base.rstrip('/')}/content/{urllib.parse.quote(book)}/{urllib.parse.quote(path)}"


class Rag:
    def __init__(self, sources, emb, kiwix_base: str | None = None, llm_url: str | None = None,
                 llm_timeout: float = 120.0):
        seen, self.sources = set(), []
        for s in sources:   # same id on two drives (J: and its I: clone): first drive wins
            if s.reason or s.id in seen or not (s.index_dir / "state.db").is_file():
                continue
            seen.add(s.id)
            self.sources.append(s)
        self.emb = emb
        self.kiwix_base = kiwix_base
        self.llm_url = llm_url
        self.llm_timeout = llm_timeout
        self.lock = threading.Lock()   # one search at a time: the scan is memory-bound anyway

    def info(self) -> dict:
        return {"ok": True, "sources": len(self.sources), "model": getattr(self.emb, "name", None),
                "llm": self.llm_ok()}

    def list_sources(self) -> list[dict]:
        from .store import IndexStore
        out = []
        for s in self.sources:
            try:
                st = IndexStore(s.index_dir, readonly=True)
                try:
                    a, c = st.db.execute("SELECT COUNT(*), COALESCE(SUM(nrows),0) FROM articles").fetchone()
                finally:
                    st.close()
            except Exception:
                a = c = None
            out.append({"source": s.id, "drive": str(s.drive), "zim": s.zim.name,
                        "articles": a, "chunks": c})
        return out

    def query(self, q: str, k: int = 5, only: list[str] | None = None) -> list[dict]:
        srcs = [s for s in self.sources if not only or s.id in only]
        with self.lock:
            hits = ops.query(srcs, self.emb, q, k=k)
        zims = {(s.id, str(s.drive)): s.zim.name for s in srcs}
        for h in hits:
            h["kiwix_url"] = kiwix_url(self.kiwix_base, zims.get((h["source"], h["drive"]), ""),
                                       h["path"])
            for key in ("seg", "row", "hash"):
                h.pop(key, None)
        return hits

    def llm_ok(self) -> bool:
        if not self.llm_url:
            return False
        try:
            with urllib.request.urlopen(self.llm_url.rstrip("/") + "/v1/models", timeout=2) as r:
                return 200 <= r.status < 300
        except Exception:
            return False

    def ask(self, q: str, k: int = 5, only: list[str] | None = None) -> tuple[int, dict]:
        if not self.llm_ok():
            return 503, {"error": "no local LLM is running (start one with scripts\\start-ai.ps1 "
                                  "<low|mid|high>); /query still works", "llm_url": self.llm_url}
        hits = self.query(q, k, only)
        ctx = "\n\n".join(f"[{i + 1}] {h['title'] or h['path']} ({h['source']})\n{h['snippet']}"
                          for i, h in enumerate(hits))
        body = json.dumps({"model": "local", "temperature": 0.2, "messages": [
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": f"Excerpts:\n{ctx}\n\nQuestion: {q}"}]}).encode()
        req = urllib.request.Request(self.llm_url.rstrip("/") + "/v1/chat/completions", data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.llm_timeout) as r:
                resp = json.loads(r.read().decode("utf-8"))
            answer = resp["choices"][0]["message"]["content"]
        except Exception as e:
            return 502, {"error": f"LLM call failed: {type(e).__name__}: {e}", "sources": hits}
        return 200, {"answer": answer, "sources": hits}


def make_handler(rag: Rag, default_k: int = 5):
    class H(BaseHTTPRequestHandler):
        server_version = "PrometheusRAG/1"

        def log_message(self, fmt, *a):
            try:
                sys.stderr.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {self.address_string()} {fmt % a}\n")
                sys.stderr.flush()
            except (OSError, ValueError):   # a closed console/pipe must not break requests
                pass

        def _send(self, code: int, obj):
            data = json.dumps(obj, indent=1).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(u.query)
            q = (qs.get("q") or [""])[0].strip()
            try:
                k = max(1, min(50, int((qs.get("k") or [default_k])[0])))
            except ValueError:
                return self._send(400, {"error": "k must be a number"})
            only = [x for x in (qs.get("source") or [""])[0].split(",") if x] or None
            try:
                if u.path in ("/", "/health"):
                    return self._send(200, rag.info())
                if u.path == "/sources":
                    return self._send(200, rag.list_sources())
                if u.path in ("/query", "/ask"):
                    if not q:
                        return self._send(400, {"error": "missing q"})
                    t0 = time.time()
                    if u.path == "/query":
                        res = {"query": q, "k": k, "results": rag.query(q, k, only)}
                        code = 200
                    else:
                        code, res = rag.ask(q, k, only)
                        res["query"] = q
                    res["seconds"] = round(time.time() - t0, 3)
                    return self._send(code, res)
                return self._send(404, {"error": "unknown path", "paths": ["/health", "/sources",
                                                                          "/query?q=", "/ask?q="]})
            except Exception as e:  # never let one request kill the server
                return self._send(500, {"error": f"{type(e).__name__}: {e}"})

    return H


def is_loopback(host: str) -> bool:
    """True for addresses that only this computer can reach (the RAG API never listens on the LAN)."""
    import ipaddress
    h = (host or "").strip().strip("[]")
    if h.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def main(argv: list[str] | None = None) -> int:
    safe_streams()
    p = argparse.ArgumentParser(prog="prometheus_index.rag", description=__doc__.splitlines()[0])
    p.add_argument("--host", default="127.0.0.1",
                   help="loopback only (127.0.0.1, ::1, localhost); anything else is refused")
    p.add_argument("--port", type=int, default=0, help="default RAG_PORT from prometheus.conf (8082)")
    p.add_argument("--drive", action="append", default=[], help="extra drive root (repeatable)")
    p.add_argument("-k", type=int, default=5)
    p.add_argument("--model", help="embedding model dir name under models/embed/")
    p.add_argument("--device", choices=["auto", "cpu", "cuda"])
    p.add_argument("--kiwix-url", help="base URL of kiwix-serve for article links "
                                       "(default http://127.0.0.1:KIWIX_PORT)")
    p.add_argument("--llm-url", help="OpenAI-compatible server (default http://127.0.0.1:LLAMAFILE_PORT)")
    p.add_argument("--log", help="append output and the access log to this file (torch.ps1 ai start "
                                 "uses run\\logs\\rag.log)")
    a = p.parse_args(argv)
    if not is_loopback(a.host):
        print(f"refused: --host {a.host} is not a loopback address. The RAG API (port 8082) only "
              f"listens on this computer; use 127.0.0.1. For the LAN, share the Kiwix library "
              f"(torch kiwix start -Lan) instead.", file=sys.stderr)
        return 2
    if a.log:
        Path(a.log).parent.mkdir(parents=True, exist_ok=True)
        sys.stdout = sys.stderr = open(a.log, "a", encoding="utf-8", buffering=1)
    root = find_root()
    conf = read_conf(root)
    settings = load_settings(root)
    drives = drives_from(root, a.drive)
    emb = load_embedder(drives, a.model or settings.get("model") or None,
                        device=a.device or settings.get("index_device", "auto"),
                        threads=int(settings.get("index_threads", 0) or 0))
    srcs = discover_sources(drives, settings=settings)
    rag = Rag(srcs, emb,
              kiwix_base=a.kiwix_url or f"http://127.0.0.1:{conf.get('KIWIX_PORT', '8080')}",
              llm_url=a.llm_url or f"http://127.0.0.1:{conf.get('LLAMAFILE_PORT', '8081')}")
    port = a.port or int(conf.get("RAG_PORT") or 8082)
    srv = ThreadingHTTPServer((a.host, port), make_handler(rag, a.k))
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] RAG listening on http://{a.host}:{port}/ "
          f"({len(rag.sources)} indexes, model {emb.name}, device {getattr(emb, 'device', '?')})",
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
