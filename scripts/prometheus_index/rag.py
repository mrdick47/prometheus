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
                             "assistant", "content": TEXT}, ...], "think": bool,
                             "chat_id": ID | null, "save": bool}: same as GET /ask, plus the
                             last few conversation turns so follow-up questions keep context.
                             503 bodies also carry "llm_state". "think": true asks the model to
                             think first; the reasoning comes back as "thinking", separate from
                             the answer. With "save" true, "chat_id" names the saved chat to add
                             to (null = new chat); the saved id comes back as "chat_id".
                             "memory_proposals" are facts the model suggests remembering; they
                             are saved only by POST /memory.
  GET /chats                 saved chats on this drive, newest first
  GET|DELETE /chats/ID       one saved chat (messages with answer, thinking, sources) / delete it
  GET /memory                {"facts": [...], "max_chars": N}
  POST /memory               JSON {"text": TEXT, "source": "user" | "model"}: add a fact
  PUT|DELETE /memory/ID      JSON {"text": TEXT}: edit a fact / delete it
                             Chat and memory files live under CHAT_DATA_DIR (data/chat) on the
                             drive; see chatstore.py. All POST/PUT need a JSON Content-Type and
                             a local Host (localhost, 127.0.0.1, [::1]), and a same-host Origin
                             when the browser sends one.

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
from .chatstore import (DEFAULT_MEMORY_MAX_CHARS, ChatStore, StoreError, clean_fact_text,
                        data_dir, memory_prompt, valid_chat_id)
from .config import discover_sources, drives_from, find_root, load_settings
from .fsutil import atomic_write_json, safe_streams
from .embed import load_embedder
from .lockfile import pid_alive
from .thinking import align_with_stripper, split_thinking

PROMPT = ("You answer questions using only the numbered excerpts from an offline library. "
          "Cite excerpts like [1]. If the excerpts do not contain the answer, say so.")
FOLLOW_UP_PROMPT = (" Earlier turns of the conversation are included for context; the excerpts "
                    "are for the latest question.")

CHAT_PAGE = Path(__file__).with_name("chat_page.html")
MAX_POST_BYTES = 64 * 1024
MAX_HISTORY_TURNS = 6
MAX_TURN_CHARS = 2000
ALLOWED_HOSTS = ("localhost", "127.0.0.1", "[::1]")   # Host header values (any port) we answer
MEMORY_PROPOSAL_PROMPT = (
    " If the user states a lasting fact about themselves that would help in later chats (for "
    "example a medical condition, where they live or a skill), you may suggest saving it by "
    "ending your reply with one line: REMEMBER: <the fact>. Suggest at most one, only for "
    "facts the user said about themselves, never for library content. The user decides.")
MEMORY_USE_PROMPT = " Use these facts only when they are relevant to the question."
PROPOSAL_RE = re.compile(r"^[ \t>*_-]*REMEMBER:[ \t]*(.+?)[ \t*_]*$", re.I | re.M)
MAX_PROPOSALS = 3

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


def conf_int(conf: dict, key: str, default: int) -> int:
    """A non-negative integer setting; the default when missing or not a number."""
    try:
        return max(0, int(str(conf.get(key, "")).strip()))
    except ValueError:
        return default


def extract_proposals(answer: str, known: list[str] | None = None) -> tuple[str, list[str]]:
    """Take "REMEMBER: fact" lines out of an answer.

    Returns (answer without those lines, up to MAX_PROPOSALS new facts). Facts already saved
    (ignoring case) are dropped. Nothing is written here: the page shows each proposal with a
    confirm button and only the user's click saves it (POST /memory).
    """
    seen = {k.casefold() for k in (known or [])}
    found = []
    for m in PROPOSAL_RE.finditer(answer or ""):
        fact = clean_fact_text(m.group(1).strip().strip('"'))
        if fact and fact.casefold() not in seen:
            seen.add(fact.casefold())
            found.append(fact)
    rest = PROPOSAL_RE.sub("", answer or "")
    rest = re.sub(r"\n{3,}", "\n\n", rest).strip()
    return rest, found[:MAX_PROPOSALS]


def reply_parts(message: dict) -> tuple[str, str, bool]:
    """(answer, thinking, truncated) from an OpenAI-style chat message.

    The answer is always ``strip_thinking(content)``. The thinking is llamafile / llama.cpp's
    separate "reasoning_content" when it sends one, otherwise the <think> text that
    ``thinking.py`` captures; it is dropped if the capture disagrees with ``strip_thinking``.
    """
    content = message.get("content") if isinstance(message, dict) else None
    content = content if isinstance(content, str) else ""
    reasoning = message.get("reasoning_content") if isinstance(message, dict) else None
    split = align_with_stripper(split_thinking(content), strip_thinking, content)
    thinking = (reasoning.strip() if isinstance(reasoning, str) and reasoning.strip()
                else split.thinking)
    return strip_thinking(content), thinking, split.truncated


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



STILL_LOADING_SUFFIX = "model still loading"
READY_SUFFIX = "model ready (finished loading after the start script's health wait)"


def refresh_loading_reason(reason: str) -> str:
    """tier_reason with the start script's "model still loading" replaced by a ready note."""
    return reason.replace(STILL_LOADING_SUFFIX, READY_SUFFIX)


class Rag:
    def __init__(self, sources, emb, kiwix_base: str | None = None, llm_url: str | None = None,
                 llm_timeout: float = 120.0, llamafile_pid_files: list[Path] | None = None,
                 tier_state_files: list[Path] | None = None, enable_thinking: bool = False,
                 store: ChatStore | None = None,
                 memory_max_chars: int = DEFAULT_MEMORY_MAX_CHARS,
                 memory_proposals: bool = True):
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
        self.store = store             # chat history + memory (None: features off)
        self.memory_max_chars = memory_max_chars
        self.memory_proposals = memory_proposals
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
                "llm": state == LLM_UP, "llm_state": state, "chat_store": self.store is not None}
        tier = self.tier_state()
        if state == LLM_UP and isinstance(tier.get("tier_reason"), str) \
                and STILL_LOADING_SUFFIX in tier["tier_reason"]:
            tier["tier_reason"] = refresh_loading_reason(tier["tier_reason"])
            self._refresh_tier_state_file()
        info.update(tier)
        return info

    def _refresh_tier_state_file(self) -> None:
        """Rewrite run/ai-tier.json when the model that was "still loading" is ready now."""
        for f in self.tier_state_files:
            try:
                data = json.loads(f.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            reason = data.get("tier_reason")
            if isinstance(reason, str) and STILL_LOADING_SUFFIX in reason:
                data["tier_reason"] = refresh_loading_reason(reason)
                try:
                    atomic_write_json(f, data)
                except OSError:
                    pass
            return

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

    def system_prompt(self, has_history: bool) -> tuple[str, int, list[str]]:
        """(system prompt, facts included, all saved fact texts)."""
        prompt = PROMPT + (FOLLOW_UP_PROMPT if has_history else "")
        facts = self.store.list_facts() if self.store else []
        if self.store and self.memory_proposals:
            prompt += MEMORY_PROPOSAL_PROMPT
        block, used = memory_prompt(facts, self.memory_max_chars)
        if block:
            prompt += MEMORY_USE_PROMPT + "\n\n" + block
        return prompt, used, [f["text"] for f in facts]

    def ask(self, q: str, k: int = 5, only: list[str] | None = None,
            history: list[dict] | None = None, think: bool | None = None) -> tuple[int, dict]:
        """Retrieve, then ask the local LLM.

        ``think`` is the page's Thinking switch for this request; None uses the server's
        ``enable_thinking`` hook (default false).
        """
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
        system, facts_used, known = self.system_prompt(bool(history))
        messages = [{"role": "system", "content": system}]
        messages += history   # answers only: clean_history already stripped any reasoning
        messages.append({"role": "user", "content": f"Excerpts:\n{ctx}\n\nQuestion: {q}"})
        want_thinking = self.enable_thinking if think is None else bool(think)
        body = json.dumps({"model": "local", "temperature": 0.2, "messages": messages,
                           "chat_template_kwargs": {"enable_thinking": want_thinking}}).encode()
        req = urllib.request.Request(self.llm_url.rstrip("/") + "/v1/chat/completions", data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.llm_timeout) as r:
                resp = json.loads(r.read().decode("utf-8"))
            message = resp["choices"][0]["message"]
            if not isinstance(message, dict):
                raise ValueError("no message in the reply")
        except Exception as e:
            return 502, {"error": f"LLM call failed: {type(e).__name__}: {e}", "sources": hits}
        answer, thinking, truncated = reply_parts(message)
        proposals = []
        if self.store and self.memory_proposals:
            answer, proposals = extract_proposals(answer, known)
        if not want_thinking:
            thinking, truncated = "", False   # thinking off: no reasoning in the reply (as in #33)
        if not answer and not thinking:
            # #33's rule; with thinking on, a reasoning-only reply is shown with its thinking
            return 502, {"error": "the model returned no answer (only reasoning)", "sources": hits}
        return 200, {"answer": answer, "thinking": thinking or None,
                     "thinking_truncated": truncated, "memory_proposals": proposals,
                     "memory_facts_used": facts_used, "sources": hits}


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
            self.send_header("X-Content-Type-Options", "nosniff")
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

        def _origin_ok(self) -> bool:
            """A browser on another site cannot post here: if an Origin is sent it must be this
            server's own (same host and port, http)."""
            origin = self.headers.get("Origin")
            if origin is None:
                return True
            o = urllib.parse.urlsplit(origin)
            host = (self.headers.get("Host") or "").strip().lower()
            return o.scheme == "http" and o.netloc.lower() == host

        def _store_route(self, method: str, path: str) -> bool:
            """/chats and /memory (GET, POST, PUT, DELETE). False when the path is not ours."""
            parts = path.strip("/").split("/")
            if parts[0] not in ("chats", "memory") or len(parts) > 2:
                return False
            try:
                self._store_dispatch(method, parts)
            except Exception as e:  # never let one request kill the server
                self._send(500, {"error": f"{type(e).__name__}: {e}"})
            return True

        def _store_dispatch(self, method: str, parts: list[str]) -> None:
            if method in ("POST", "PUT"):
                ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if ctype != "application/json":
                    return self._send(415, {"error": "Content-Type must be application/json"})
            if method != "GET" and not self._origin_ok():
                return self._send(403, {"error": "cross-site request refused"})
            store = rag.store
            if store is None:
                return self._send(503, {"error": "chat history and memory are not available"})
            item = parts[1] if len(parts) == 2 else None
            try:
                if parts[0] == "chats":
                    if item is None and method == "GET":
                        return self._send(200, {"chats": store.list_chats()})
                    if item is not None and not valid_chat_id(item):
                        return self._send(400, {"error": "invalid chat id"})
                    if item is not None and method == "GET":
                        chat = store.get_chat(item)
                        return self._send(200, chat) if chat else self._send(
                            404, {"error": "no such chat"})
                    if item is not None and method == "DELETE":
                        if store.delete_chat(item):
                            return self._send(200, {"deleted": item})
                        return self._send(404, {"error": "no such chat"})
                    return self._send(405, {"error": "method not allowed"})
                # memory
                if item is None and method == "GET":
                    return self._send(200, {"facts": store.list_facts(),
                                            "max_chars": rag.memory_max_chars})
                if item is None and method == "POST":
                    body, err = self._json_body()
                    if err:
                        return self._send(*err)
                    fact, created = store.add_fact(body.get("text"),
                                                   str(body.get("source") or "user"))
                    return self._send(201 if created else 200,
                                      {"fact": fact, "created": created})
                if item is not None and method in ("PUT", "DELETE"):
                    if method == "DELETE":
                        if store.delete_fact(item):
                            return self._send(200, {"deleted": item})
                        return self._send(404, {"error": "no such fact"})
                    body, err = self._json_body()
                    if err:
                        return self._send(*err)
                    fact = store.update_fact(item, body.get("text"))
                    return self._send(200, {"fact": fact}) if fact else self._send(
                        404, {"error": "no such fact"})
                return self._send(405, {"error": "method not allowed"})
            except StoreError as e:
                return self._send(400, {"error": str(e)})

        def _json_body(self):
            """(body dict, None) or (None, (code, error object)). Content type already checked."""
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > MAX_POST_BYTES:
                return None, (413, {"error": "request body too large"})
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except (UnicodeDecodeError, ValueError):
                return None, (400, {"error": "body must be JSON"})
            if not isinstance(body, dict):
                return None, (400, {"error": "body must be a JSON object"})
            return body, None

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
                if u.path.startswith(("/chats", "/memory")) and self._store_route("GET", u.path):
                    return None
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
                                                                          "/query?q=", "/ask?q=", "/chats",
                                                                          "/memory"]})
            except Exception as e:  # never let one request kill the server
                return self._send(500, {"error": f"{type(e).__name__}: {e}"})

        def do_PUT(self):
            self._write_method("PUT")

        def do_DELETE(self):
            self._write_method("DELETE")

        def _write_method(self, method: str) -> None:
            if not self._host_ok():
                return self._send(403, {"error": "unexpected Host header (use localhost or 127.0.0.1)"})
            if not self._store_route(method, urllib.parse.urlparse(self.path).path):
                return self._send(404, {"error": "unknown path"})

        def do_POST(self):
            """POST /ask with JSON {"q", "k"?, "history"?, "source"?, "think"?, "save"?,
            "chat_id"?} (used by the chat page), and POST /memory."""
            if not self._host_ok():
                return self._send(403, {"error": "unexpected Host header (use localhost or 127.0.0.1)"})
            u = urllib.parse.urlparse(self.path)
            if u.path != "/ask":
                if self._store_route("POST", u.path):
                    return None
                return self._send(404, {"error": "unknown path", "paths": ["POST /ask",
                                                                          "POST /memory"]})
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return self._send(415, {"error": "Content-Type must be application/json"})
            body, err = self._json_body()
            if err:
                return self._send(*err)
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
            think = body.get("think") if isinstance(body.get("think"), bool) else None
            save = body.get("save") is True
            chat_id = body.get("chat_id")
            save_echo = None
            if not save and valid_chat_id(chat_id):
                # "Don't save this chat", but this chat is already on the drive: give its id
                # back so switching saving on again continues in the same chat
                if rag.store is not None and rag.store.get_chat(chat_id) is not None:
                    save_echo = chat_id
            if save:
                if chat_id is not None and not valid_chat_id(chat_id):
                    return self._send(400, {"error": "invalid chat id"})
                if not self._origin_ok():
                    return self._send(403, {"error": "cross-site request refused"})
            try:
                t0 = time.time()
                code, res = rag.ask(q, k, only, history, think=think)
                res["query"] = q
                if code == 200 and not save and save_echo is not None:
                    res["chat_id"] = save_echo
                if code == 200 and save and rag.store is not None:
                    try:
                        chat = rag.store.append_turn(chat_id, q, res["answer"],
                                                     res.get("thinking") or "",
                                                     res.get("sources"))
                        res["chat_id"] = chat["id"]
                        res["saved"] = True
                    except (OSError, StoreError) as e:
                        # the answer is already computed: return it, and say it was not saved
                        res["saved"] = False
                        res["save_error"] = f"{type(e).__name__}: {e}"
                res["seconds"] = round(time.time() - t0, 3)
                return self._send(code, res)
            except StoreError as e:
                return self._send(400, {"error": str(e)})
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
              llamafile_pid_files=pid_files, tier_state_files=tier_files,
              store=ChatStore(data_dir(root, conf)),
              memory_max_chars=conf_int(conf, "CHAT_MEMORY_MAX_CHARS", DEFAULT_MEMORY_MAX_CHARS),
              memory_proposals=conf.get("CHAT_MEMORY_PROPOSALS", "1").strip() != "0")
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
