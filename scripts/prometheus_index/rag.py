"""Minimal local RAG server over the Prometheus vector indexes (BAC-259).

    python -m prometheus_index.rag [--host 127.0.0.1] [--port 8082] [--drive I:\\] [-k 5]

Started and stopped by ``scripts\\torch.ps1 ai start|stop|status``. Standard library only
(http.server); the embedding model is loaded once at start-up.

  GET /                      the library chat page (HTML; talks to /ask, /query and /health)
  GET /health                {"ok": true, "sources": N, "model": ..., "llm": bool,
                             "llm_state": "up" | "loading" | "missing"}
                             up = llamafile answers; loading = its process runs or its port is
                             open but /v1/models is not ready; missing = no llamafile running
  GET /sources               indexes this server searches (source, drive, articles, chunks)
  GET /query?q=TEXT&k=5[&source=a,b]
                             top-k chunks: score, source, title, path, snippet, stale, and
                             kiwix_url (a link into kiwix-serve for the full article)
  GET /ask?q=TEXT&k=5        retrieve, then ask a local OpenAI-compatible LLM (llamafile on
                             LLAMAFILE_PORT, 8081) to answer from those chunks, with sources.
                             503 when no local model is running; /query always works.
  POST /ask                  JSON {"q": TEXT, "k": 5, "history": [{"role": "user" |
                             "assistant", "content": TEXT}, ...]}: same as GET /ask, plus the
                             last few conversation turns so follow-up questions keep context.
                             503 bodies also carry "llm_state".

Search is the indexer's brute-force int8 scan (store.search) over every searched index, so
latency grows with the number of chunks; narrow it with &source= on large drive sets.
Binds 127.0.0.1 only: --host must be a loopback address (127.0.0.0/8, ::1 or localhost); the
API is never offered to the LAN. Nothing here downloads or installs a model.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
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
from .lockfile import pid_alive

PROMPT = ("You answer questions using only the numbered excerpts from an offline library. "
          "Cite excerpts like [1]. If the excerpts do not contain the answer, say so.")
FOLLOW_UP_PROMPT = (" Earlier turns of the conversation are included for context; the excerpts "
                    "are for the latest question.")

CHAT_PAGE = Path(__file__).with_name("chat_page.html")
MAX_POST_BYTES = 64 * 1024
MAX_HISTORY_TURNS = 6
MAX_TURN_CHARS = 2000
ALLOWED_HOSTS = ("localhost", "127.0.0.1", "[::1]")   # Host header values (any port) we answer

_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def strip_thinking(text: str) -> str:
    """Remove model reasoning from text: <think>...</think> blocks, an unterminated <think>
    (everything after it), and a stray </think> (everything before it: the chat template had
    already opened the think block). The one place that decides what counts as reasoning."""
    text = _THINK_BLOCK.sub("", text)
    start = text.lower().find("<think>")
    if start >= 0:
        text = text[:start]
    end = text.lower().rfind("</think>")
    if end >= 0:
        text = text[end + len("</think>"):]
    return text.strip()
SHORT_FOLLOW_UP_WORDS = 4     # "and for children?" needs the previous question for retrieval

LLM_UP = "up"
LLM_LOADING = "loading"
LLM_MISSING = "missing"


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


def clean_history(raw) -> list[dict]:
    """Last few well-formed user/assistant turns from a POST /ask body (anything else dropped)."""
    if not isinstance(raw, list):
        return []
    turns = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        role, content = item.get("role"), item.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            continue
        if role == "assistant":
            content = strip_thinking(content)   # never feed old reasoning back to the model
        content = content.strip()
        if content:
            turns.append({"role": role, "content": content[:MAX_TURN_CHARS]})
    return turns[-MAX_HISTORY_TURNS:]


def retrieval_text(q: str, history: list[dict]) -> str:
    """Text used for the library search: a short follow-up adds the previous user question."""
    previous = [t["content"] for t in history if t["role"] == "user"]
    if previous and len(q.split()) <= SHORT_FOLLOW_UP_WORDS:
        return f"{previous[-1]} {q}"
    return q


def read_pid(path: Path | None) -> int | None:
    try:
        return int(path.read_text(encoding="ascii", errors="replace").strip()) if path else None
    except (OSError, ValueError):
        return None


class Rag:
    def __init__(self, sources, emb, kiwix_base: str | None = None, llm_url: str | None = None,
                 llm_timeout: float = 120.0, llamafile_pid_files: list[Path] | None = None,
                 tier_state_files: list[Path] | None = None, enable_thinking: bool = False):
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
        self.llamafile_pid_files = list(llamafile_pid_files or [])
        self.tier_state_files = list(tier_state_files or [])
        self.enable_thinking = enable_thinking   # asked of the model; answers are stripped anyway
        self.lock = threading.Lock()   # one search at a time: the scan is memory-bound anyway

    def tier_state(self) -> dict:
        """tier / tier_reason written by start-ai (run/ai-tier.json); nulls when absent."""
        for f in self.tier_state_files:
            try:
                data = json.loads(f.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                tier = data.get("tier")
                reason = data.get("tier_reason")
                return {"tier": tier if isinstance(tier, str) else None,
                        "tier_reason": reason if isinstance(reason, str) else None}
        return {"tier": None, "tier_reason": None}

    def info(self) -> dict:
        state = self.llm_state()
        info = {"ok": True, "sources": len(self.sources), "model": getattr(self.emb, "name", None),
                "llm": state == LLM_UP, "llm_state": state}
        info.update(self.tier_state())
        return info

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

    def llm_state(self) -> str:
        """'up' (llamafile answers /v1/models), 'loading' (started, not ready) or 'missing'."""
        if self.llm_ok():
            return LLM_UP
        if any(pid_alive(pid) for pid in map(read_pid, self.llamafile_pid_files) if pid):
            return LLM_LOADING
        if self._llm_port_open():
            return LLM_LOADING
        return LLM_MISSING

    def _llm_port_open(self) -> bool:
        if not self.llm_url:
            return False
        u = urllib.parse.urlparse(self.llm_url)
        try:
            with socket.create_connection((u.hostname or "127.0.0.1", u.port or 80), timeout=0.5):
                return True
        except OSError:
            return False

    def ask(self, q: str, k: int = 5, only: list[str] | None = None,
            history: list[dict] | None = None) -> tuple[int, dict]:
        state = self.llm_state()
        if state != LLM_UP:
            error = ("the AI model is still starting" if state == LLM_LOADING else
                     "no local LLM is running (start one with scripts\\start-ai.ps1 "
                     "<low|mid|high>); /query still works")
            return 503, {"error": error, "llm_state": state, "llm_url": self.llm_url}
        history = history or []
        hits = self.query(retrieval_text(q, history), k, only)
        ctx = "\n\n".join(f"[{i + 1}] {h['title'] or h['path']} ({h['source']})\n{h['snippet']}"
                          for i, h in enumerate(hits))
        messages = [{"role": "system", "content": PROMPT + (FOLLOW_UP_PROMPT if history else "")}]
        messages += history
        messages.append({"role": "user", "content": f"Excerpts:\n{ctx}\n\nQuestion: {q}"})
        body = json.dumps({"model": "local", "temperature": 0.2, "messages": messages,
                           "chat_template_kwargs": {"enable_thinking": self.enable_thinking}}).encode()
        req = urllib.request.Request(self.llm_url.rstrip("/") + "/v1/chat/completions", data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.llm_timeout) as r:
                resp = json.loads(r.read().decode("utf-8"))
            answer = strip_thinking(resp["choices"][0]["message"]["content"])
        except Exception as e:
            return 502, {"error": f"LLM call failed: {type(e).__name__}: {e}", "sources": hits}
        if not answer:
            return 502, {"error": "the model returned no answer (only reasoning)", "sources": hits}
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

        def _send_html(self, code: int, html: bytes):
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            # the page is self-contained; nothing may load from or post to other sites
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'unsafe-inline'; "
                             "style-src 'unsafe-inline'; connect-src 'self'; "
                             "img-src 'self' data:; base-uri 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(html)

        def _chat_page(self):
            try:
                return self._send_html(200, CHAT_PAGE.read_bytes())
            except OSError as e:
                return self._send(500, {"error": f"chat page missing: {type(e).__name__}: {e}"})

        def _host_ok(self) -> bool:
            """Host header must be localhost, 127.0.0.1 or [::1] (optional port): a web page on
            another site that rebinds its DNS name to this computer is refused."""
            host = (self.headers.get("Host") or "").strip().lower()
            name = host.rsplit(":", 1)[0] if not host.endswith("]") and ":" in host else host
            return name in ALLOWED_HOSTS

        @staticmethod
        def _k(raw, default: int) -> int:
            return max(1, min(50, int(raw if raw is not None else default)))

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, {"error": "unexpected Host header (use localhost or 127.0.0.1)"})
            u = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(u.query)
            q = (qs.get("q") or [""])[0].strip()
            try:
                k = self._k((qs.get("k") or [None])[0], default_k)
            except ValueError:
                return self._send(400, {"error": "k must be a number"})
            only = [x for x in (qs.get("source") or [""])[0].split(",") if x] or None
            try:
                if u.path in ("/", "/index.html"):
                    return self._chat_page()
                if u.path == "/health":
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
                return self._send(404, {"error": "unknown path", "paths": ["/", "/health", "/sources",
                                                                          "/query?q=", "/ask?q="]})
            except Exception as e:  # never let one request kill the server
                return self._send(500, {"error": f"{type(e).__name__}: {e}"})

        def do_POST(self):
            """POST /ask with JSON {"q", "k"?, "history"?, "source"?} (used by the chat page)."""
            if not self._host_ok():
                return self._send(403, {"error": "unexpected Host header (use localhost or 127.0.0.1)"})
            u = urllib.parse.urlparse(self.path)
            if u.path != "/ask":
                return self._send(404, {"error": "unknown path", "paths": ["POST /ask"]})
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return self._send(415, {"error": "Content-Type must be application/json"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > MAX_POST_BYTES:
                return self._send(413, {"error": "request body too large"})
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except (UnicodeDecodeError, ValueError):
                return self._send(400, {"error": "body must be JSON"})
            if not isinstance(body, dict):
                return self._send(400, {"error": "body must be a JSON object"})
            q = body.get("q")
            q = q.strip() if isinstance(q, str) else ""
            if not q:
                return self._send(400, {"error": "missing q"})
            try:
                k = self._k(body.get("k"), default_k)
            except (TypeError, ValueError):
                return self._send(400, {"error": "k must be a number"})
            src = body.get("source")
            only = [x for x in src.split(",") if x] if isinstance(src, str) and src else None
            history = clean_history(body.get("history"))
            try:
                t0 = time.time()
                code, res = rag.ask(q, k, only, history)
                res["query"] = q
                res["seconds"] = round(time.time() - t0, 3)
                return self._send(code, res)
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
    # start-ai.ps1 / start-ai.sh write <drive>/run/llamafile.pid on the drive they run from
    pid_files = [d / "run" / "llamafile.pid" for d in drives]
    tier_files = [d / "run" / "ai-tier.json" for d in drives]
    rag = Rag(srcs, emb,
              kiwix_base=a.kiwix_url or f"http://127.0.0.1:{conf.get('KIWIX_PORT', '8080')}",
              llm_url=a.llm_url or f"http://127.0.0.1:{conf.get('LLAMAFILE_PORT', '8081')}",
              llamafile_pid_files=pid_files, tier_state_files=tier_files)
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
