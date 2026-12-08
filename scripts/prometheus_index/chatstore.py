"""Chat history and the user's memory list for the library chat page (offline, per drive).

Layout under the drive root (``CHAT_DATA_DIR`` in config/prometheus.conf, default
``data/chat``)::

    data/chat/history/<chat id>.json   one conversation per file
    data/chat/memory.json              {"version": 1, "facts": [{"id", "text", ...}, ...]}

This is the drive's own user data. Deploys never copy it (they copy scripts\\ and six
drive-root files only) and the drive clone skips it unless ``chat_data=copy-missing`` is
set in clone.conf; even then it never overwrites or deletes anything on the target.

Every write goes through ``fsutil.atomic_write_bytes`` (temp file in the same directory,
fsync, ``os.replace``, directory fsync), under one lock per store. Readers tolerate leftover
``*.tmp`` files and corrupt JSON. Chat and fact ids are generated here and validated with a
strict pattern before they are used in a path, so a request can never name a file outside
the history folder. Standard library only.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from pathlib import Path, PurePosixPath

from .fsutil import atomic_write_bytes, replace_retry

DEFAULT_DATA_DIR = "data/chat"
DEFAULT_MEMORY_MAX_CHARS = 1500
# drive trees that deploys, the clone or the indexer manage: chat data must never live there
RESERVED_TOP = frozenset({"scripts", "apps", "config", "library", "index", "models", "maps",
                          "iso", "docs", "tests", ".git"})
HISTORY_DIR = "history"
MEMORY_FILE = "memory.json"
VERSION = 1

CHAT_ID_RE = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{8}")
FACT_ID_RE = re.compile(r"[0-9a-f]{12}")

MAX_TITLE_CHARS = 80
MAX_MESSAGES = 400           # oldest messages are dropped beyond this (keeps files small)
MAX_MESSAGE_CHARS = 20000
MAX_SOURCES = 10
MAX_SNIPPET_CHARS = 300
MAX_FACT_CHARS = 300
MAX_FACTS = 200
MEMORY_HEADER = "Facts the user asked you to remember about them:"


class StoreError(ValueError):
    """A request the store refuses (bad id, empty text, too many facts)."""


def valid_chat_id(chat_id) -> bool:
    return isinstance(chat_id, str) and CHAT_ID_RE.fullmatch(chat_id) is not None


def valid_fact_id(fact_id) -> bool:
    return isinstance(fact_id, str) and FACT_ID_RE.fullmatch(fact_id) is not None


def new_chat_id(now: float | None = None) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S",
                          time.localtime(now if now is not None else time.time()))
    return f"{stamp}-{secrets.token_hex(4)}"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def clean_fact_text(text) -> str:
    """One line, collapsed whitespace, at most MAX_FACT_CHARS; '' when not usable."""
    if not isinstance(text, str):
        return ""
    return " ".join(text.split())[:MAX_FACT_CHARS]


def data_dir(root: Path, conf: dict | None = None) -> Path:
    """The chat data folder of a drive: ``CHAT_DATA_DIR`` (drive-relative) or data/chat.

    Only a relative path inside the drive is accepted; an absolute path, a drive letter,
    ``..`` or a folder inside a managed tree (scripts, apps, config, library, index, models,
    ...) falls back to the default, so chat data stays on its drive and out of what deploys
    and the clone copy.
    """
    raw = ((conf or {}).get("CHAT_DATA_DIR") or DEFAULT_DATA_DIR).strip().replace("\\", "/")
    p = PurePosixPath(raw)
    if (p.is_absolute() or ".." in p.parts or re.match(r"^[A-Za-z]:", raw) or not p.parts
            or p.parts[0].lower() in RESERVED_TOP):
        p = PurePosixPath(DEFAULT_DATA_DIR)
    return Path(root).joinpath(*p.parts)


def memory_prompt(facts: list[dict], max_chars: int) -> tuple[str, int]:
    """System-prompt block for the saved facts, capped at ``max_chars`` characters.

    Facts are taken in their saved order (oldest first) and the block stops before the first
    fact that would push it past the cap, so the same facts always give the same prompt.
    Returns (block, number of facts included); ('', 0) when the cap is 0 or nothing fits.
    """
    if max_chars <= 0:
        return "", 0
    lines, used = [], len(MEMORY_HEADER)
    for f in facts:
        text = clean_fact_text(f.get("text"))
        if not text:
            continue
        line = "- " + text
        if used + 1 + len(line) > max_chars:
            break
        lines.append(line)
        used += 1 + len(line)
    if not lines:
        return "", 0
    return MEMORY_HEADER + "\n" + "\n".join(lines), len(lines)


def _clean_sources(sources) -> list[dict]:
    out = []
    for s in (sources or [])[:MAX_SOURCES]:
        if not isinstance(s, dict):
            continue
        item = {k: s[k] for k in ("title", "path", "source", "kiwix_url")
                if isinstance(s.get(k), str)}
        if isinstance(s.get("snippet"), str):
            item["snippet"] = s["snippet"][:MAX_SNIPPET_CHARS]
        out.append(item)
    return out


def _read_json(path: Path):
    """Parsed JSON; None when the file is missing; False when present but unreadable."""
    try:
        with open(path, "rb") as f:
            return json.loads(f.read().decode("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return False


def _write_json(path: Path, obj) -> None:
    atomic_write_bytes(path, json.dumps(obj, indent=1, ensure_ascii=False).encode("utf-8"))


def is_store_file(name: str) -> bool:
    """True for the file names this module writes (the clone's copy-missing step uses it)."""
    return name == MEMORY_FILE or (name.endswith(".json") and valid_chat_id(name[:-5]))


class ChatStore:
    """History and memory files of one drive. Thread safe within one server process."""

    def __init__(self, base: Path):
        self.base = Path(base)
        self.history_dir = self.base / HISTORY_DIR
        self.memory_file = self.base / MEMORY_FILE
        self.lock = threading.Lock()

    def _chat_path(self, chat_id: str) -> Path:
        if not valid_chat_id(chat_id):
            raise StoreError("invalid chat id")
        return self.history_dir / f"{chat_id}.json"

    # ---- history ---------------------------------------------------------------------
    def list_chats(self) -> list[dict]:
        """Newest first: id, title, created, updated and the message count."""
        try:
            names = os.listdir(self.history_dir)
        except OSError:
            return []
        out = []
        for name in names:
            if not name.endswith(".json") or not valid_chat_id(name[:-5]):
                continue   # leftovers (*.tmp) and anything this module did not write
            data = _read_json(self.history_dir / name)
            if not isinstance(data, dict):
                continue
            out.append({"id": name[:-5], "title": str(data.get("title") or "Untitled chat"),
                        "created": data.get("created"), "updated": data.get("updated"),
                        "messages": len(data.get("messages") or [])})
        out.sort(key=lambda c: (str(c["updated"] or ""), c["id"]), reverse=True)
        return out

    def get_chat(self, chat_id: str) -> dict | None:
        data = _read_json(self._chat_path(chat_id))
        return data if isinstance(data, dict) else None

    def append_turn(self, chat_id: str | None, question: str, answer: str,
                    thinking: str = "", sources=None) -> dict:
        """Add a question and its answer to a chat (a new chat when ``chat_id`` is None).

        ``thinking`` is stored for display only; it is never part of what the page sends
        back to the model.
        """
        with self.lock:
            now = _now()
            chat = None
            if chat_id is None:
                chat_id = new_chat_id()
                while self._chat_path(chat_id).exists():
                    chat_id = new_chat_id()
            else:
                path = self._chat_path(chat_id)
                chat = _read_json(path)
                if chat is False or (chat is not None and not isinstance(chat, dict)):
                    raise StoreError("chat file is unreadable")
            if chat is None:
                title = " ".join(question.split())[:MAX_TITLE_CHARS] or "Untitled chat"
                chat = {"version": VERSION, "id": chat_id, "title": title, "created": now,
                        "messages": []}
            assistant = {"role": "assistant", "content": answer[:MAX_MESSAGE_CHARS],
                         "time": now}
            if thinking:
                assistant["thinking"] = thinking[:MAX_MESSAGE_CHARS]
            src = _clean_sources(sources)
            if src:
                assistant["sources"] = src
            messages = list(chat.get("messages") or [])
            messages.append({"role": "user", "content": question[:MAX_MESSAGE_CHARS],
                             "time": now})
            messages.append(assistant)
            chat["messages"] = messages[-MAX_MESSAGES:]
            chat["updated"] = now
            _write_json(self._chat_path(chat_id), chat)
            return chat

    def delete_chat(self, chat_id: str) -> bool:
        path = self._chat_path(chat_id)
        with self.lock:
            try:
                path.unlink()
            except FileNotFoundError:
                return False
            return True

    # ---- memory ----------------------------------------------------------------------
    def _load_facts(self) -> tuple[list[dict], bool]:
        """(facts, file_ok). file_ok is False when memory.json exists but cannot be read."""
        data = _read_json(self.memory_file)
        if data is None:
            return [], True
        if not isinstance(data, dict) or not isinstance(data.get("facts"), list):
            return [], False
        facts = [f for f in data["facts"]
                 if isinstance(f, dict) and valid_fact_id(f.get("id"))
                 and clean_fact_text(f.get("text"))]
        return facts, True

    def _save_facts(self, facts: list[dict], file_ok: bool) -> None:
        if not file_ok:
            # never silently replace a file we could not read: keep it beside the new one
            stamp = time.strftime("%Y%m%d-%H%M%S")
            replace_retry(self.memory_file,
                          self.memory_file.with_name(f"{MEMORY_FILE}.corrupt-{stamp}"))
        _write_json(self.memory_file, {"version": VERSION, "facts": facts})

    def list_facts(self) -> list[dict]:
        return self._load_facts()[0]

    def add_fact(self, text, source: str = "user") -> tuple[dict, bool]:
        """(fact, created). An equal fact (ignoring case) is returned instead of a copy."""
        text = clean_fact_text(text)
        if not text:
            raise StoreError("fact text is empty")
        with self.lock:
            facts, ok = self._load_facts()
            for f in facts:
                if f["text"].casefold() == text.casefold():
                    return f, False
            if len(facts) >= MAX_FACTS:
                raise StoreError(f"memory is full ({MAX_FACTS} facts); delete one first")
            fid = secrets.token_hex(6)
            while any(f["id"] == fid for f in facts):
                fid = secrets.token_hex(6)
            now = _now()
            fact = {"id": fid, "text": text,
                    "source": "model" if source == "model" else "user",
                    "created": now, "updated": now}
            facts.append(fact)
            self._save_facts(facts, ok)
            return fact, True

    def update_fact(self, fact_id: str, text) -> dict | None:
        if not valid_fact_id(fact_id):
            raise StoreError("invalid fact id")
        text = clean_fact_text(text)
        if not text:
            raise StoreError("fact text is empty")
        with self.lock:
            facts, ok = self._load_facts()
            for f in facts:
                if f["id"] == fact_id:
                    f["text"], f["updated"] = text, _now()
                    self._save_facts(facts, ok)
                    return f
            return None

    def delete_fact(self, fact_id: str) -> bool:
        if not valid_fact_id(fact_id):
            raise StoreError("invalid fact id")
        with self.lock:
            facts, ok = self._load_facts()
            kept = [f for f in facts if f["id"] != fact_id]
            if len(kept) == len(facts):
                return False
            self._save_facts(kept, ok)
            return True
