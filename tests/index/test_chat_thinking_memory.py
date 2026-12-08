"""Chat page: Qwen3.5 thinking toggle, persistent chat history and the Memory list."""
import json
import os
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from prometheus_index import chatstore, deployguard, rag
from prometheus_index import clone as clonemod
from prometheus_index.chatstore import ChatStore, StoreError, memory_prompt
from prometheus_index.engine import Log
from prometheus_index.rag import strip_thinking      # #33's shared stripper decides the answer
from prometheus_index.thinking import ThinkSplitter, align_with_stripper, split_thinking

REPO = Path(__file__).resolve().parents[2]
CHAT_ID = "20261207-221500-0123abcd"


# ---- helpers -----------------------------------------------------------------------------
class FakeLlm(BaseHTTPRequestHandler):
    """OpenAI-style server: replies with FakeLlm.reply (a chat message dict)."""
    seen: list = []
    reply: dict = {"content": "ok"}

    def log_message(self, *a):
        pass

    def _json(self, obj):
        d = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(d)))
        self.end_headers()
        self.wfile.write(d)

    def do_GET(self):
        self._json({"data": [{"id": "local"}]})

    def do_POST(self):
        FakeLlm.seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self._json({"choices": [{"message": FakeLlm.reply}]})


def serve(handler_cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def call(url, method="GET", body=None, headers=None):
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    h = {"Content-Type": "application/json"} if body is not None else {}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read()), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read()), dict(e.headers)


@pytest.fixture
def server(tmp_path):
    """RAG server with no indexes (search returns nothing), a fake LLM and a chat store."""
    FakeLlm.seen = []
    FakeLlm.reply = {"content": "ok"}
    llm, llm_base = serve(FakeLlm)
    store = ChatStore(tmp_path / "data" / "chat")
    r = rag.Rag([], None, llm_url=llm_base, store=store, memory_max_chars=200)
    r.query = lambda q, k=5, only=None: [{"title": "Water", "path": "A/water", "source": "demo",
                                          "snippet": "boil it", "kiwix_url": "http://127.0.0.1:8080/x"}]
    srv, base = serve(rag.make_handler(r))
    yield r, store, base
    srv.shutdown()
    llm.shutdown()


# ---- think parsing ------------------------------------------------------------------------
CASES = [
    ("<think>step one\nstep two</think>\n\nThe answer.", "The answer.", "step one\nstep two", False),
    ("prefilled reasoning</think>\n\nAnswer here", "Answer here", "prefilled reasoning", False),
    ("<think>still thinking when the tokens ran out", "", "still thinking when the tokens ran out", True),
    ("<think>\n\n</think>\n\nNo thinking needed.", "No thinking needed.", "", False),
    ("<think></think>Answer", "Answer", "", False),
    ("Plain answer with no tags.", "Plain answer with no tags.", "", False),
    ("  \n<think>lead whitespace</think>A", "A", "lead whitespace", False),
    ("<think>a</think>B<think>c</think>D", "BD", "a\n\nc", False),
    ("Use x < y and <b>bold</b>", "Use x < y and <b>bold</b>", "", False),
    ("<thi", "<thi", "", False),
    ("", "", "", False),
]


@pytest.mark.parametrize("text,answer,thinking,truncated", CASES)
def test_split_thinking_cases(text, answer, thinking, truncated):
    r = split_thinking(text)
    assert (r.answer, r.thinking, r.truncated) == (answer, thinking, truncated)


@pytest.mark.parametrize("text,answer,thinking,truncated", CASES)
def test_split_thinking_same_result_at_every_chunk_boundary(text, answer, thinking, truncated):
    for i in range(len(text) + 1):
        for j in range(i, len(text) + 1):
            r = split_thinking(text, [text[:i], text[i:j], text[j:]])
            assert (r.answer, r.thinking, r.truncated) == (answer, thinking, truncated), (i, j)
    r = split_thinking(text, list(text))   # one character per chunk
    assert (r.answer, r.thinking, r.truncated) == (answer, thinking, truncated)


def test_streaming_deltas_never_leak_partial_tags_into_the_answer():
    text = "<think>reason</think>\n\nThe answer is 42."
    sp = ThinkSplitter()
    answer_deltas, thinking_deltas = [], []
    for ch in text:
        t, a = sp.feed(ch)
        thinking_deltas.append(t)
        answer_deltas.append(a)
        assert "<" not in "".join(answer_deltas)          # no "<thi" / "</th" shown as answer
    t, a = sp.close()
    thinking_deltas.append(t)
    answer_deltas.append(a)
    assert "".join(answer_deltas).strip() == "The answer is 42."
    assert "".join(thinking_deltas).strip() == "reason"
    assert "think" not in "".join(thinking_deltas)


def test_streaming_holds_text_until_a_tag_or_the_end_decides_it():
    sp = ThinkSplitter()
    assert sp.feed("maybe reasoning ") == ("", "")        # could be a prefilled <think> block
    assert sp.feed("</think>answer") == ("maybe reasoning ", "answer")
    sp2 = ThinkSplitter()
    sp2.feed("just an answer")
    assert sp2.close() == ("", "just an answer")


def test_reply_parts_prefers_reasoning_content_and_always_strips_think_text():
    a, t, tr = rag.reply_parts({"content": "Answer", "reasoning_content": " from llamafile "})
    assert (a, t, tr) == ("Answer", "from llamafile", False)
    a, t, tr = rag.reply_parts({"content": "<think>inline</think>Answer", "reasoning_content": ""})
    assert (a, t) == ("Answer", "inline")
    a, t, _ = rag.reply_parts({"content": "<think>x</think>Answer", "reasoning_content": "rc"})
    assert (a, t) == ("Answer", "rc")
    assert rag.reply_parts({"content": None}) == ("", "", False)
    assert strip_thinking("<think>hidden</think>shown") == "shown"


CASES_33 = ["<think>plan</think>Answer [1].", "<THINK>\nplan\n</Think>\n\nAnswer.",
            "Answer [1]. <think>half a thought", "plan from a prefilled template</think>\n\nAnswer.",
            "a<think>x</think>b<think>y</think>c", "<think>only reasoning", "plain answer",
            "a</think>b</think>c", "<think>a</think>b<think>c", "x </think> y </THINK> z"]


@pytest.mark.parametrize("text", CASES_33 + [c[0] for c in CASES])
def test_answer_is_always_the_shared_strippers_answer(text):
    """rag.reply_parts returns exactly rag.strip_thinking(content); the captured thinking is
    kept only when this module agrees with the shared stripper."""
    answer, thinking, _ = rag.reply_parts({"content": text})
    assert answer == strip_thinking(text)
    aligned = align_with_stripper(split_thinking(text), strip_thinking, text)
    if split_thinking(text).answer != strip_thinking(text):
        assert aligned.thinking == "" and thinking == ""
    else:
        assert aligned.thinking == split_thinking(text).thinking


# ---- thinking toggle over HTTP and history -----------------------------------------------
def test_ask_returns_thinking_separately_and_sends_enable_thinking(server):
    _, _, base = server
    FakeLlm.reply = {"content": "<think>I should boil it.</think>\n\nBoil water [1]."}
    code, res, _ = call(base + "/ask", "POST", {"q": "how to purify water", "think": True})
    assert code == 200 and res["answer"] == "Boil water [1]." and res["thinking"] == "I should boil it."
    assert res["thinking_truncated"] is False
    assert FakeLlm.seen[-1]["chat_template_kwargs"] == {"enable_thinking": True}
    code, res, _ = call(base + "/ask", "POST", {"q": "how to purify water"})
    assert FakeLlm.seen[-1]["chat_template_kwargs"] == {"enable_thinking": False}   # off by default
    FakeLlm.reply = {"content": "Boil water."}
    code, res, _ = call(base + "/ask", "POST", {"q": "x", "think": "yes"})          # only true turns it on
    assert FakeLlm.seen[-1]["chat_template_kwargs"] == {"enable_thinking": False}
    assert res["thinking"] is None                                                  # page hides the toggle
    code, res, _ = call(base + "/ask?q=water")
    assert code == 200 and FakeLlm.seen[-1]["chat_template_kwargs"] == {"enable_thinking": False}


def test_unclosed_think_block_gives_empty_answer_and_truncated_flag(server):
    _, _, base = server
    FakeLlm.reply = {"content": "<think>going on and on"}
    code, res, _ = call(base + "/ask", "POST", {"q": "x", "think": True})
    assert code == 200 and res["answer"] == "" and res["thinking"] == "going on and on"
    assert res["thinking_truncated"] is True


def test_reasoning_only_reply_is_graceful_only_when_thinking_is_on(server):
    _, _, base = server
    FakeLlm.reply = {"content": "<think>no final answer"}
    code, res, _ = call(base + "/ask", "POST", {"q": "x", "think": False})
    assert code == 502 and "answer" not in res and "thinking" not in res     # #33's rule
    code, res, _ = call(base + "/ask", "POST", {"q": "x"})
    assert code == 502
    code, res, _ = call(base + "/ask", "POST", {"q": "x", "think": True})
    assert code == 200 and res["answer"] == "" and res["thinking"] == "no final answer"
    assert res["thinking_truncated"] is True


def test_reasoning_content_only_reply_with_thinking_on(server):
    _, _, base = server
    FakeLlm.reply = {"content": "", "reasoning_content": "planned but stopped"}
    code, res, _ = call(base + "/ask", "POST", {"q": "x", "think": True})
    assert code == 200 and res["answer"] == "" and res["thinking"] == "planned but stopped"
    code, res, _ = call(base + "/ask", "POST", {"q": "x", "think": False})
    assert code == 502


def test_request_think_overrides_server_hook_and_hook_is_the_default(server):
    r, _, base = server
    FakeLlm.reply = {"content": "<think>why</think>Answer"}
    r.enable_thinking = True
    call(base + "/ask", "POST", {"q": "x"})                                   # not sent: hook
    assert FakeLlm.seen[-1]["chat_template_kwargs"] == {"enable_thinking": True}
    call(base + "/ask", "POST", {"q": "x", "think": False})                   # sent: request wins
    assert FakeLlm.seen[-1]["chat_template_kwargs"] == {"enable_thinking": False}
    r.enable_thinking = False
    call(base + "/ask", "POST", {"q": "x"})
    assert FakeLlm.seen[-1]["chat_template_kwargs"] == {"enable_thinking": False}
    call(base + "/ask", "POST", {"q": "x", "think": True})
    assert FakeLlm.seen[-1]["chat_template_kwargs"] == {"enable_thinking": True}


def test_thinking_off_keeps_reasoning_out_of_the_reply(server):
    _, _, base = server
    FakeLlm.reply = {"content": "secret plan</think>\n\nGamma facts [1]."}
    code, res, _ = call(base + "/ask", "POST", {"q": "gamma", "think": False})
    assert code == 200 and res["answer"] == "Gamma facts [1]." and res["thinking"] is None
    assert "secret plan" not in json.dumps(res)
    code, res, _ = call(base + "/ask", "POST", {"q": "gamma", "think": True})
    assert code == 200 and res["thinking"] == "secret plan"


def test_thinking_is_never_sent_back_to_the_model(server):
    _, _, base = server
    history = [{"role": "user", "content": "first question"},
               {"role": "assistant", "content": "<think>SECRET-REASONING</think>visible answer",
                "thinking": "SECRET-THINKING-FIELD"},
               {"role": "assistant", "content": "orphan reasoning</think>second answer"}]
    code, _, _ = call(base + "/ask", "POST", {"q": "and then?", "history": history})
    assert code == 200
    sent = json.dumps(FakeLlm.seen[-1]["messages"])
    assert "SECRET" not in sent and "orphan reasoning" not in sent
    assert "visible answer" in sent and "second answer" in sent
    assert all(set(m) == {"role", "content"} for m in FakeLlm.seen[-1]["messages"])
    cleaned = rag.clean_history([{"role": "assistant", "content": "<think>only thinking</think>"}])
    assert cleaned == []                                      # nothing left to send


def test_page_keeps_thinking_out_of_history_and_hides_empty_toggle():
    html = rag.CHAT_PAGE.read_text(encoding="utf-8")
    pushes = re.findall(r"history\.push\(([^)]*)\)", html)
    assert pushes and all("thinking" not in p for p in pushes)
    assert "Show thinking" in html and "<details" not in html     # built by script, closed by default
    assert re.search(r"if \(typeof thinking !== 'string' \|\| !thinking\.trim\(\)\) \{ return; \}", html)
    assert "think: thinkToggle.checked" in html


# ---- escaping -------------------------------------------------------------------------------
def test_model_text_is_data_not_markup(server):
    _, _, base = server
    evil = "<script>alert(1)</script><img src=x onerror=alert(2)>"
    FakeLlm.reply = {"content": f"<think>{evil}</think>{evil}"}
    code, res, headers = call(base + "/ask", "POST", {"q": "x", "think": True})
    assert code == 200 and res["thinking"] == evil and res["answer"] == evil   # verbatim JSON data
    assert headers["Content-Type"].startswith("application/json")
    assert headers["X-Content-Type-Options"] == "nosniff"


def test_page_renders_model_text_only_through_text_content():
    html = rag.CHAT_PAGE.read_text(encoding="utf-8")
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(",
                 "new Function"):
        assert sink not in html, sink
    assert "node.textContent = String(text)" in html
    assert "el('div', 'thoughts-body', thinking)" in html


def test_page_script_parses():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    html = rag.CHAT_PAGE.read_text(encoding="utf-8")
    js = re.search(r"<script>(.*)</script>", html, re.S).group(1)
    r = subprocess.run([node, "--check", "-"], input=js, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


def test_page_keeps_dark_material_theme_without_blue():
    html = rag.CHAT_PAGE.read_text(encoding="utf-8")
    assert 'data-theme="dark"' in html and "--primary: #e53935" in html
    css = re.sub(r"/\*.*?\*/", "", html, flags=re.S)
    assert not re.search(r"\b(blue|navy|azure|dodgerblue|royalblue)\b", css, re.I)
    for hex_colour in re.findall(r"#([0-9a-fA-F]{6})\b", html):
        r_, g_, b_ = (int(hex_colour[i:i + 2], 16) for i in (0, 2, 4))
        assert not (b_ > r_ + 24 and b_ > g_ + 24), hex_colour
    assert not re.search(r"(src|href)=\"https?://", html)


# ---- history ------------------------------------------------------------------------------
def test_history_crud_in_the_store(tmp_path):
    st = ChatStore(tmp_path / "chat")
    assert st.list_chats() == []
    chat = st.append_turn(None, "How do I purify water?", "Boil it.", "think text",
                          [{"title": "W", "snippet": "s" * 1000, "seg": 3}])
    cid = chat["id"]
    assert chatstore.valid_chat_id(cid) and chat["title"] == "How do I purify water?"
    assert chat["messages"][1]["thinking"] == "think text"
    assert chat["messages"][1]["sources"] == [{"title": "W", "snippet": "s" * 300}]
    st.append_turn(cid, "And for kids?", "Same.")
    again = st.get_chat(cid)
    assert [m["role"] for m in again["messages"]] == ["user", "assistant"] * 2
    assert "thinking" not in again["messages"][3]
    second = st.append_turn(None, "Other", "Answer")["id"]
    assert {c["id"] for c in st.list_chats()} == {cid, second}
    assert st.list_chats()[0]["messages"] in (2, 4)
    assert st.delete_chat(cid) is True and st.delete_chat(cid) is False
    assert st.get_chat(cid) is None and [c["id"] for c in st.list_chats()] == [second]


@pytest.mark.parametrize("bad", ["../../etc/passwd", "..", "20261207-221500-0123abcd/../x",
                                 "20261207-221500-0123ABCD", "20261207-221500-0123abcd\n",
                                 "20261207-221500-0123abc", "C:\\x", "", None, 5,
                                 "20261207-221500-0123abcd.json"])
def test_chat_ids_are_validated_strictly(tmp_path, bad):
    st = ChatStore(tmp_path / "chat")
    assert not chatstore.valid_chat_id(bad)
    with pytest.raises(StoreError):
        st.get_chat(bad)
    with pytest.raises(StoreError):
        st.delete_chat(bad)
    if bad is not None:
        with pytest.raises(StoreError):
            st.append_turn(bad, "q", "a")


def test_history_over_http_and_path_traversal(server, tmp_path):
    _, store, base = server
    FakeLlm.reply = {"content": "<think>t</think>Answer one"}
    code, res, _ = call(base + "/ask", "POST", {"q": "first", "save": True, "chat_id": None,
                                                "think": True})
    assert code == 200 and chatstore.valid_chat_id(res["chat_id"])
    cid = res["chat_id"]
    code, res, _ = call(base + "/ask", "POST", {"q": "second", "save": True, "chat_id": cid})
    assert code == 200 and res["chat_id"] == cid
    code, lst, _ = call(base + "/chats")
    assert code == 200 and [c["id"] for c in lst["chats"]] == [cid] and lst["chats"][0]["messages"] == 4
    code, chat, _ = call(base + f"/chats/{cid}")
    assert code == 200 and chat["messages"][1]["thinking"] == "t"
    assert chat["messages"][1]["content"] == "Answer one"
    # no "save": true: nothing saved (GET /ask, old clients, "Don't save this chat")
    call(base + "/ask", "POST", {"q": "unsaved"})
    call(base + "/ask", "POST", {"q": "unsaved too", "save": False})
    assert len(store.list_chats()) == 1
    # bad ids and traversal never touch a file
    outside = tmp_path / "data" / "secret.json"
    outside.write_text("{}")
    for path in ("/chats/..%2Fsecret", "/chats/..", "/chats/x.json", "/chats/%2e%2e"):
        assert call(base + path)[0] in (400, 404), path
        assert call(base + path, "DELETE")[0] in (400, 404), path
    assert call(base + "/chats/../secret")[0] == 404
    assert call(base + "/ask", "POST", {"q": "x", "save": True, "chat_id": "../secret"})[0] == 400
    assert outside.exists()
    assert call(base + "/chats/20991231-000000-00000000")[0] == 404
    code, res, _ = call(base + f"/chats/{cid}", "DELETE")
    assert code == 200 and call(base + "/chats")[1]["chats"] == []


def test_dont_save_this_chat_writes_no_history(server):
    """The page's per-chat "Don't save this chat" switch sends "save": false; the server then
    writes nothing to the drive, even when a chat id is sent along."""
    _, store, base = server
    FakeLlm.reply = {"content": "Answer"}
    code, res, _ = call(base + "/ask", "POST", {"q": "saved one", "save": True})
    assert code == 200 and chatstore.valid_chat_id(res["chat_id"])
    cid = res["chat_id"]
    before = sorted(p.name for p in store.history_dir.iterdir())
    content_before = (store.history_dir / f"{cid}.json").read_bytes()
    for body in ({"q": "private", "save": False}, {"q": "not a bool", "save": "true"},
                 {"q": "missing save"}, {"q": "unknown chat", "save": False,
                                         "chat_id": "20991231-000000-00000000"}):
        code, res, _ = call(base + "/ask", "POST", body)
        assert code == 200 and "chat_id" not in res, body
    code, res, _ = call(base + "/ask", "POST", {"q": "private too", "save": False, "chat_id": cid})
    assert code == 200 and res["chat_id"] == cid     # id echoed, but nothing written
    assert sorted(p.name for p in store.history_dir.iterdir()) == before
    assert (store.history_dir / f"{cid}.json").read_bytes() == content_before
    assert [c["messages"] for c in store.list_chats()] == [2]
    # switching saving back on continues in the saved chat
    code, res, _ = call(base + "/ask", "POST", {"q": "saved again", "save": True, "chat_id": cid})
    assert code == 200 and res["chat_id"] == cid
    assert [c["messages"] for c in store.list_chats()] == [4]


def test_dont_save_on_a_drive_without_data_folder_creates_nothing(server):
    _, store, base = server
    FakeLlm.reply = {"content": "Answer"}
    assert not store.base.exists()
    call(base + "/ask", "POST", {"q": "private", "save": False})
    assert not store.base.exists()


def test_page_has_dont_save_switch_off_by_default():
    html = rag.CHAT_PAGE.read_text(encoding="utf-8")
    m = re.search(r'<input id="no-save-toggle" type="checkbox"([^>]*)>', html)
    assert m and "checked" not in m.group(1)
    assert "Don&rsquo;t save this chat" in html
    assert "save: saving(), chat_id: currentChatId" in html
    assert "function saving() { return !noSaveToggle.checked; }" in html
    assert "noSaveToggle.checked = false;   // a new chat starts with saving on" in html


def test_store_endpoints_refuse_foreign_host_and_origin(server):
    _, _, base = server
    port = base.rsplit(":", 1)[1]
    assert call(base + "/chats", headers={"Host": "evil.example"})[0] == 403        # DNS rebinding
    assert call(base + "/memory", "POST", {"text": "x"},
                headers={"Origin": "http://evil.example"})[0] == 403
    assert call(base + "/memory", "POST", {"text": "x"},
                headers={"Origin": f"http://127.0.0.1:{port}"})[0] == 201
    assert call(base + "/memory", "POST", b'{"text": "y"}', headers={"Content-Type": "text/plain"})[0] == 415
    assert call(base + "/ask", "POST", {"q": "x", "save": True, "chat_id": None},
                headers={"Origin": "http://evil.example"})[0] == 403


def test_store_endpoints_say_unavailable_without_a_store():
    r = rag.Rag([], None, llm_url=None)
    srv, base = serve(rag.make_handler(r))
    try:
        assert call(base + "/chats")[0] == 503 and call(base + "/memory")[0] == 503
        assert call(base + "/health")[1]["chat_store"] is False
    finally:
        srv.shutdown()


# ---- atomic writes ------------------------------------------------------------------------
def test_writes_are_atomic_temp_fsync_replace(tmp_path, monkeypatch):
    st = ChatStore(tmp_path / "chat")
    cid = st.append_turn(None, "q", "a")["id"]
    path = st.history_dir / f"{cid}.json"
    before = path.read_bytes()
    calls = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (calls.append("fsync"), real_fsync(fd))[1])

    def replace(src, dst):
        calls.append(("replace", Path(src).parent == Path(dst).parent, Path(src).name))
        return real_replace(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    st.append_turn(cid, "q2", "a2")
    assert calls[0] == "fsync" and calls[1] == ("replace", True, f"{cid}.json.tmp")

    def boom(src, dst):
        raise OSError("power cut during rename")
    monkeypatch.setattr(os, "replace", boom)
    after_ok = path.read_bytes()
    assert after_ok != before
    with pytest.raises(OSError):
        st.append_turn(cid, "q3", "a3")
    assert path.read_bytes() == after_ok                        # old file intact
    monkeypatch.setattr(os, "replace", real_replace)
    assert (st.history_dir / f"{cid}.json.tmp").exists()        # leftover temp ...
    assert [c["id"] for c in st.list_chats()] == [cid]          # ... is ignored by readers
    with pytest.raises(OSError):
        monkeypatch.setattr(os, "replace", boom)
        st.add_fact("x")
    monkeypatch.setattr(os, "replace", real_replace)
    assert not st.memory_file.exists() and st.list_facts() == []


# ---- memory -------------------------------------------------------------------------------
def test_memory_crud_and_dedupe(tmp_path):
    st = ChatStore(tmp_path / "chat")
    fact, created = st.add_fact("  I am allergic\n to penicillin ")
    assert created and fact["text"] == "I am allergic to penicillin" and fact["source"] == "user"
    same, created = st.add_fact("i am ALLERGIC to penicillin")
    assert not created and same["id"] == fact["id"]
    with pytest.raises(StoreError):
        st.add_fact("   ")
    with pytest.raises(StoreError):
        st.update_fact("nothex", "x")
    assert st.add_fact("x" * 1000)[0]["text"] == "x" * chatstore.MAX_FACT_CHARS
    upd = st.update_fact(fact["id"], "Allergic to penicillin and sulfa")
    assert upd["text"] == "Allergic to penicillin and sulfa"
    assert st.update_fact("0" * 12, "x") is None
    assert st.delete_fact(fact["id"]) is True and st.delete_fact(fact["id"]) is False
    assert [f["text"] for f in st.list_facts()] == ["x" * chatstore.MAX_FACT_CHARS]
    data = json.loads(st.memory_file.read_text(encoding="utf-8"))
    assert data["version"] == 1 and len(data["facts"]) == 1


def test_corrupt_memory_file_is_kept_not_overwritten(tmp_path):
    st = ChatStore(tmp_path / "chat")
    st.memory_file.parent.mkdir(parents=True)
    st.memory_file.write_text("{not json", encoding="utf-8")
    assert st.list_facts() == []
    st.add_fact("new fact")
    kept = list(st.base.glob("memory.json.corrupt-*"))
    assert len(kept) == 1 and kept[0].read_text(encoding="utf-8") == "{not json"
    assert [f["text"] for f in st.list_facts()] == ["new fact"]


def test_memory_over_http(server):
    _, _, base = server
    code, res, _ = call(base + "/memory", "POST", {"text": "I live in Green Bay"})
    assert code == 201 and res["created"] is True
    fid = res["fact"]["id"]
    assert call(base + "/memory", "POST", {"text": "i live in green bay"})[0] == 200
    assert call(base + "/memory", "POST", {"text": ""})[0] == 400
    code, res, _ = call(base + f"/memory/{fid}", "PUT", {"text": "I live near Green Bay"})
    assert code == 200 and res["fact"]["text"] == "I live near Green Bay"
    code, res, _ = call(base + "/memory")
    assert code == 200 and res["max_chars"] == 200 and [f["text"] for f in res["facts"]] == [
        "I live near Green Bay"]
    assert call(base + "/memory/../x", "DELETE")[0] == 404
    assert call(base + "/memory/zzz", "DELETE")[0] == 400
    assert call(base + f"/memory/{fid}", "DELETE")[0] == 200
    assert call(base + f"/memory/{fid}", "DELETE")[0] == 404


def test_model_proposals_need_a_confirm_click(server):
    _, store, base = server
    store.add_fact("I have a dog")
    FakeLlm.reply = {"content": "<think>REMEMBER: from thinking</think>Boil it for a minute.\n\n"
                                "REMEMBER: I am diabetic\n- remember: I have a dog\n**REMEMBER:** x"}
    code, res, _ = call(base + "/ask", "POST", {"q": "I am diabetic, how to purify water?",
                                                "think": True})
    assert code == 200 and res["answer"] == "Boil it for a minute."
    assert "I am diabetic" in res["memory_proposals"]
    assert "I have a dog" not in res["memory_proposals"]          # already saved
    assert "from thinking" not in res["memory_proposals"]          # only the answer counts
    assert [f["text"] for f in store.list_facts()] == ["I have a dog"]   # no silent write
    code, res, _ = call(base + "/memory", "POST", {"text": "I am diabetic", "source": "model"})
    assert code == 201 and res["fact"]["source"] == "model"
    assert [f["text"] for f in store.list_facts()] == ["I have a dog", "I am diabetic"]


def test_proposals_off_and_extraction_unit():
    text, found = rag.extract_proposals("Answer.\nREMEMBER: a\nREMEMBER: b\nREMEMBER: c\nREMEMBER: d",
                                        known=["B"])
    assert text == "Answer." and found == ["a", "c", "d"]
    assert rag.extract_proposals("I remember: nothing", []) == ("I remember: nothing", [])
    r = rag.Rag([], None, store=None)
    assert "REMEMBER:" not in r.system_prompt(False)[0]


def test_memory_prompt_cap_is_deterministic():
    facts = [{"text": f"fact number {i}"} for i in range(10)]
    block, used = memory_prompt(facts, 120)
    assert block.startswith(chatstore.MEMORY_HEADER) and len(block) <= 120
    assert used == block.count("\n- ") and used < 10
    assert block.splitlines()[1] == "- fact number 0"              # oldest first
    assert memory_prompt(facts, 120) == (block, used)
    # stops at the first fact that does not fit (never skips ahead to a shorter one)
    block2, used2 = memory_prompt([{"text": "short"}, {"text": "y" * 500}, {"text": "z"}], 200)
    assert used2 == 1 and "- z" not in block2
    assert memory_prompt(facts, 0) == ("", 0)
    assert memory_prompt([{"text": "y" * 500}], 100) == ("", 0)
    full, n = memory_prompt(facts, 10_000)
    assert n == 10


def test_saved_facts_reach_the_system_prompt_within_the_cap(server):
    r, store, base = server
    for i in range(20):
        store.add_fact(f"remembered fact {i:02d}")
    call(base + "/ask", "POST", {"q": "x"})
    system = FakeLlm.seen[-1]["messages"][0]["content"]
    block = system[system.index(chatstore.MEMORY_HEADER):]
    assert len(block) <= 200 and "remembered fact 00" in block and "remembered fact 19" not in block
    r.memory_max_chars = 0
    _, res, _ = call(base + "/ask", "POST", {"q": "x"})
    assert chatstore.MEMORY_HEADER not in FakeLlm.seen[-1]["messages"][0]["content"]
    assert res["memory_facts_used"] == 0


def test_config_keys_and_conf_int():
    conf = rag.read_conf(REPO)
    assert conf["CHAT_DATA_DIR"] == "data/chat" and conf["CHAT_MEMORY_MAX_CHARS"] == "1500"
    assert conf["CHAT_MEMORY_PROPOSALS"] == "1"
    assert rag.conf_int({"K": " 300 "}, "K", 5) == 300
    assert rag.conf_int({"K": "lots"}, "K", 5) == 5 and rag.conf_int({}, "K", 5) == 5
    assert rag.conf_int({"K": "-4"}, "K", 5) == 0


def test_data_dir_stays_inside_the_drive_and_out_of_managed_trees(tmp_path):
    d = chatstore.data_dir
    assert d(tmp_path) == tmp_path / "data" / "chat"
    assert d(tmp_path, {"CHAT_DATA_DIR": "data\\mychats"}) == tmp_path / "data" / "mychats"
    for bad in ("/etc", "C:\\chat", "J:chat", "../chat", "data/../../x", "scripts/chat",
                "apps\\chat", "config", "Library/x", "index/chat"):
        assert d(tmp_path, {"CHAT_DATA_DIR": bad}) == tmp_path / "data" / "chat", bad


# ---- clone and deploy -----------------------------------------------------------------------
class MemLog(Log):
    def __init__(self):
        super().__init__(None, echo=False)
        self.lines = []

    def _w(self, level, msg):
        self.lines.append(f"[{level}] {msg}")


def _drive_with_chats(root: Path, chats: dict, memory: str | None):
    st = chatstore.data_dir(root)
    for name, body in chats.items():
        (st / "history").mkdir(parents=True, exist_ok=True)
        (st / "history" / name).write_text(body, encoding="utf-8")
    if memory is not None:
        st.mkdir(parents=True, exist_ok=True)
        (st / "memory.json").write_text(memory, encoding="utf-8")
    return st


def test_clone_skips_chat_data_by_default(tmp_path):
    j, i = tmp_path / "J", tmp_path / "I"
    _drive_with_chats(j, {f"{CHAT_ID}.json": "{}"}, '{"facts": []}')
    log = MemLog()
    res = clonemod.carry_chat_data(j, i, "skip", log)
    assert res["copied"] == 0 and not (i / "data").exists()
    assert "per-drive, not copied" in "\n".join(log.lines)
    assert clonemod.load_preset(tmp_path / "none", tmp_path / "none").chat_data == "skip"
    assert not any(t == "data" or t.startswith("data/") for t in clonemod.DRIVE_TREES)


def test_clone_copy_missing_never_overwrites_or_deletes(tmp_path):
    j, i = tmp_path / "J", tmp_path / "I"
    other = "20261101-080000-ffffffff.json"
    _drive_with_chats(j, {f"{CHAT_ID}.json": '{"from": "J"}', other: '{"from": "J2"}',
                          "notes.txt": "x", f"{CHAT_ID}.json.tmp": "partial"}, '{"facts": ["J"]}')
    _drive_with_chats(i, {other: '{"from": "I"}', "20250101-000000-00000000.json": '{"only": "I"}'},
                      '{"facts": ["I"]}')
    log = MemLog()
    res = clonemod.carry_chat_data(j, i, "copy-missing", log)
    hist = i / "data" / "chat" / "history"
    assert res == {"mode": "copy-missing", "copied": 1, "kept": 2, "failed": []}
    assert (hist / f"{CHAT_ID}.json").read_text(encoding="utf-8") == '{"from": "J"}'
    assert (hist / other).read_text(encoding="utf-8") == '{"from": "I"}'          # target wins
    assert (hist / "20250101-000000-00000000.json").exists()                     # nothing deleted
    assert (i / "data" / "chat" / "memory.json").read_text(encoding="utf-8") == '{"facts": ["I"]}'
    assert not (hist / "notes.txt").exists() and not (hist / f"{CHAT_ID}.json.tmp").exists()
    # memory copied when the target has none
    k = tmp_path / "K"
    clonemod.carry_chat_data(j, k, "copy-missing", MemLog())
    assert (k / "data" / "chat" / "memory.json").read_text(encoding="utf-8") == '{"facts": ["J"]}'
    log = MemLog()
    assert clonemod.carry_chat_data(j, tmp_path / "L", "mirror", log)["mode"] == "skip"
    assert not (tmp_path / "L").exists() and "unknown chat_data" in "\n".join(log.lines)


def test_clone_cli_plan_and_run_respect_chat_data(tmp_path, monkeypatch):
    pytest.importorskip("libzim")
    from test_clone import Pair
    from prometheus_index import cli
    pair = Pair(tmp_path)
    j, i = pair.j.root, pair.i.root
    _drive_with_chats(j, {f"{CHAT_ID}.json": '{"from": "J"}'}, '{"facts": []}')
    _drive_with_chats(i, {}, '{"facts": ["I own this"]}')
    monkeypatch.setattr(cli, "find_root", lambda *a, **k: j)
    monkeypatch.setattr(cli, "load_settings", lambda root: pair.j.settings)
    (j / "config").mkdir(exist_ok=True)
    (j / "config" / "clone.conf").write_text("[clone]\nmodels=none\n", encoding="utf-8")
    assert cli.main(["clone", "--to", str(i), "--headroom-gb", "0"]) == 0
    assert not (i / "data" / "chat" / "history").exists()                      # default: skip
    assert (i / "data" / "chat" / "memory.json").read_text(encoding="utf-8") == '{"facts": ["I own this"]}'
    (j / "config" / "clone.conf").write_text("[clone]\nmodels=none\nchat_data=copy-missing\n",
                                             encoding="utf-8")
    # the first run seeded the target's missing clone.conf from the source drive's; the target's
    # own clone.conf wins from then on, so set chat_data there too
    (i / "config" / "clone.conf").write_text("[clone]\nmodels=none\nchat_data=copy-missing\n",
                                             encoding="utf-8")
    assert cli.main(["clone", "--to", str(i), "--headroom-gb", "0", "--plan"]) == 0
    assert not (i / "data" / "chat" / "history").exists()                      # --plan writes nothing
    assert cli.main(["clone", "--to", str(i), "--headroom-gb", "0"]) == 0
    assert (i / "data" / "chat" / "history" / f"{CHAT_ID}.json").exists()
    assert (i / "data" / "chat" / "memory.json").read_text(encoding="utf-8") == '{"facts": ["I own this"]}'


def test_repo_clone_conf_documents_chat_data_skip():
    conf = REPO / "config" / "clone.conf"
    assert re.search(r"(?m)^chat_data=skip$", conf.read_text(encoding="utf-8"))
    assert clonemod.load_preset(REPO / "nonexistent-target", REPO).chat_data == "skip"


def test_deploy_guard_never_deploys_data_or_run():
    bad = ["data/chat/memory.json", "data\\chat\\history\\x.json", "run/ai-tier.json",
           "scripts/../data/chat/memory.json"]
    assert deployguard.outside_deploy_set(bad) == bad
    assert deployguard.outside_deploy_set(["scripts/prometheus_index/chatstore.py",
                                           "scripts/prometheus_index/thinking.py"]) == []


def test_data_folder_is_gitignored_except_readme():
    gi = (REPO / ".gitignore").read_text(encoding="utf-8")
    assert "/data/**" in gi and "!/data/README.md" in gi
    assert (REPO / "data" / "README.md").is_file()
