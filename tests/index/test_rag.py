"""BAC-259: minimal RAG server (prometheus_index.rag) and the read-only metacheck helper."""
import json
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from prometheus_index import metacheck, rag
from prometheus_index.engine import Log, Run


LOG = Log(None, echo=False)
REPO = Path(__file__).resolve().parents[2]


def build(env, src):
    return Run(src, "build", env.emb, env.settings, LOG).execute()


def serve(handler_cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


@pytest.fixture
def two(env):
    a, b = env.zim(), env.zim(name="other_en_2026-01.zim")
    build(env, a); build(env, b)
    return a, b


def test_query_endpoint_returns_top_k_with_sources_and_kiwix_links(env, two):
    r = rag.Rag(list(two), env.emb, kiwix_base="http://127.0.0.1:8080", llm_url=None)
    srv, base = serve(rag.make_handler(r))
    try:
        code, h = get(base + "/health")
        assert code == 200 and h["ok"] and h["sources"] == 2 and h["llm"] is False
        code, res = get(base + "/query?q=gamma+paragraph+2&k=3")
        assert code == 200 and len(res["results"]) == 3 and "seconds" in res
        top = res["results"][0]
        assert top["path"] == "A/gamma" and "gamma" in top["snippet"]
        assert top["source"] in ("demo_en", "other_en")
        assert top["kiwix_url"].startswith("http://127.0.0.1:8080/content/")
        assert top["kiwix_url"].endswith("/A/gamma")
        assert "seg" not in top and "row" not in top
        code, res = get(base + "/query?q=gamma&k=5&source=other_en")
        assert code == 200 and res["results"] and {x["source"] for x in res["results"]} == {"other_en"}
        code, lst = get(base + "/sources")
        assert code == 200 and sorted(x["source"] for x in lst) == ["demo_en", "other_en"]
        assert all(x["articles"] >= 5 and x["chunks"] > 0 for x in lst)
    finally:
        srv.shutdown()


def test_bad_requests_and_ask_without_llm(env, two):
    r = rag.Rag(list(two), env.emb, llm_url="http://127.0.0.1:9")   # nothing listens on :9
    srv, base = serve(rag.make_handler(r))
    try:
        assert get(base + "/query")[0] == 400
        assert get(base + "/query?q=x&k=abc")[0] == 400
        assert get(base + "/nope")[0] == 404
        code, res = get(base + "/ask?q=alpha")
        assert code == 503 and "/query still works" in res["error"]
    finally:
        srv.shutdown()


def test_ask_uses_local_llm_with_retrieved_context(env, two):
    seen = {}

    class FakeLlm(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def _json(self, obj):
            d = json.dumps(obj).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(d))); self.end_headers()
            self.wfile.write(d)

        def do_GET(self): self._json({"data": [{"id": "local"}]})

        def do_POST(self):
            seen["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self._json({"choices": [{"message": {"content": "Gamma facts [1]."}}]})

    llm, llm_base = serve(FakeLlm)
    r = rag.Rag(list(two), env.emb, llm_url=llm_base)
    srv, base = serve(rag.make_handler(r))
    try:
        code, res = get(base + "/ask?q=gamma+fact&k=2")
        assert code == 200 and res["answer"] == "Gamma facts [1]." and len(res["sources"]) == 2
        user = seen["body"]["messages"][1]["content"]
        assert "[1]" in user and "Question: gamma fact" in user and "gamma" in user
    finally:
        srv.shutdown(); llm.shutdown()


def test_same_source_on_two_drives_is_searched_once(env, two, tmp_path):
    a, _ = two
    from prometheus_index.config import Source
    clone = Source(id=a.id, drive=tmp_path / "I", zim=a.zim)
    shutil.copytree(a.index_dir, clone.index_dir)
    r = rag.Rag([a, clone], env.emb)
    assert [s.drive for s in r.sources] == [a.drive]


def test_unbuilt_and_deferred_sources_are_skipped(env):
    s = env.zim()
    d = env.zim(name="deferred_en_2026-01.zim")
    d.reason = "deferred: scanned PDFs need OCR (not indexed yet)"
    build(env, d)
    assert rag.Rag([s, d], env.emb).sources == []


def test_kiwix_url_and_conf_reader(tmp_path, monkeypatch):
    assert rag.kiwix_url(None, "a.zim", "x") is None
    assert rag.kiwix_url("http://h:8080/", "wikipedia_en_all_maxi_2026-02.zim", "A/Water filter") == \
        "http://h:8080/content/wikipedia_en_all_maxi_2026-02/A/Water%20filter"
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "prometheus.conf").write_text("# c\nKIWIX_PORT=8080\nRAG_PORT=8082\nX=\n")
    monkeypatch.setenv("RAG_PORT", "9999")
    monkeypatch.delenv("KIWIX_PORT", raising=False)
    c = rag.read_conf(tmp_path)
    assert c["KIWIX_PORT"] == "8080" and c["RAG_PORT"] == "9999"


def test_metacheck_reads_meta_without_writing(env, two, capsys):
    a, _ = two
    db = a.index_dir / "state.db"
    before = (db.stat().st_mtime_ns, db.stat().st_size)
    assert metacheck.main([str(env.root), a.id, "missing_src"]) == 0
    out = json.loads(capsys.readouterr().out)
    info = out[a.id]
    assert info["present"] and info["errors"] == 0 and info["run_state"] == "idle"
    assert info["articles"] >= 5 and info["chunks"] > 0 and info["bytes"] > 0
    assert metacheck.clean(info) == []
    assert out["missing_src"] == {"present": False}
    assert metacheck.clean(out["missing_src"]) == ["no index"]
    assert metacheck.clean(dict(info, errors=2)) == ["errors=2 (allowed 0)"]
    assert metacheck.clean(dict(info, errors=2), allowed_errors=2) == []
    assert (db.stat().st_mtime_ns, db.stat().st_size) == before
    assert metacheck.main(["x"]) == 2


PWSH = shutil.which("pwsh")
SCRIPTS = ["torch.ps1", "torch-chain.ps1"]


@pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
@pytest.mark.parametrize("name", SCRIPTS)
def test_powershell_scripts_parse_and_are_ascii(name):
    p = REPO / "scripts" / name
    # Windows PowerShell 5.1 reads BOM-less files as ANSI: keep them ASCII
    assert all(b < 128 for b in p.read_bytes()), f"{name} has non-ASCII bytes"
    cmd = ("$e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile("
           f"'{p}', [ref]$null, [ref]$e); if ($e) {{ $e | ForEach-Object {{ $_.ToString() }}; exit 1 }}")
    r = subprocess.run([PWSH, "-NoProfile", "-Command", cmd], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")
def test_torch_help_and_unknown_verb():
    p = str(REPO / "scripts" / "torch.ps1")
    r = subprocess.run([PWSH, "-NoProfile", "-File", p, "help"], capture_output=True, text=True)
    assert r.returncode == 0
    for verb in ("status", "clone -To", "chain start", "kiwix start", "ai start", "ocr"):
        assert verb in r.stdout
    r = subprocess.run([PWSH, "-NoProfile", "-File", p, "frobnicate"], capture_output=True, text=True)
    assert r.returncode == 2 and "unknown verb" in r.stdout


def test_ai_server_never_binds_a_non_loopback_address(capsys):
    """The RAG API (8082) is localhost only; only the Kiwix library is ever offered to the LAN."""
    for h in ("127.0.0.1", "127.0.0.2", "::1", "[::1]", "localhost", "LOCALHOST"):
        assert rag.is_loopback(h), h
    for h in ("0.0.0.0", "::", "", "192.168.1.20", "10.0.0.5", "poseidon", "0", "fe80::1"):
        assert not rag.is_loopback(h), h
        assert rag.main(["--host", h, "--port", "1"]) == 2         # refused before anything binds
    assert "not a loopback address" in capsys.readouterr().err
    # default and every torch path pin 127.0.0.1; PROMETHEUS_BIND (0.0.0.0, older launchers) is
    # never handed to the RAG server, and llamafile started by `ai start -Tier` is pinned too
    import inspect
    assert '"--host", default="127.0.0.1"' in inspect.getsource(rag.main)
    torch = (Path(__file__).resolve().parents[2] / "scripts" / "torch.ps1").read_text()
    ai = torch[torch.index("function Test-PortOpen("):torch.index("# ---- dispatch")]   # incl. Start-AiTierModel
    assert "'prometheus_index.rag', '--host', '127.0.0.1'" in ai
    assert "prometheus_index.rag --host 127.0.0.1 --port $port" in ai
    assert "$env:PROMETHEUS_BIND = '127.0.0.1'" in ai
    assert not re.search(r"--host'?,?\s*\$", ai)                   # no variable host anywhere


def get_raw(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def post_json(url, obj):
    code, _, body = get_raw(url, json.dumps(obj).encode(), {"Content-Type": "application/json"})
    return code, json.loads(body)


class FakeLlm(BaseHTTPRequestHandler):
    """OpenAI-compatible stand-in for llamafile; records each chat request body."""
    ready = True
    seen: list = []

    def log_message(self, *a): pass

    def _json(self, code, obj):
        d = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(d))); self.end_headers()
        self.wfile.write(d)

    def do_GET(self):
        self._json(200 if self.ready else 503, {"data": [{"id": "local"}]})

    def do_POST(self):
        FakeLlm.seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self._json(200, {"choices": [{"message": {"content": "Gamma facts [1]."}}]})


def test_root_serves_chat_page_and_health_moves_to_health(env, two):
    r = rag.Rag(list(two), env.emb, llm_url="http://127.0.0.1:9")
    srv, base = serve(rag.make_handler(r))
    try:
        for path in ("/", "/index.html"):
            code, headers, body = get_raw(base + path)
            assert code == 200 and headers["Content-Type"].startswith("text/html"), path
            html = body.decode("utf-8")
            assert "<!DOCTYPE html>" in html and 'id="ask-form"' in html and 'id="question"' in html
            assert "AI model is still starting" in html and "No AI model found" in html
            assert 'data-theme="dark"' in html                       # dark by default
            assert not re.search(r'(src|href)="https?://', html)     # self-contained: no external assets
            assert "innerHTML" not in html                           # model/source text via textContent
        code, headers, body = get_raw(base + "/health")
        assert code == 200 and headers["Content-Type"].startswith("application/json")
        h = json.loads(body)
        assert h["ok"] and h["sources"] == 2 and h["llm"] is False and h["llm_state"] == "missing"
    finally:
        srv.shutdown()


def test_chat_page_uses_dark_material_theme_without_blue():
    html = rag.CHAT_PAGE.read_text(encoding="utf-8")
    assert "--primary: #e53935" in html                  # red accent
    assert "border-radius: 16px" in html                 # rounded cards
    assert "system-ui" in html                           # system font stack (no web fonts)
    assert "prefers-color-scheme" in html                # light palette available, dark stays default
    assert 'localStorage.getItem(\'prometheus-chat-theme\')' in html
    # crude blue check: no CSS colour named blue and no hex with a dominant blue channel
    css_values = re.sub(r"/\*.*?\*/", "", html, flags=re.S)       # comments may say "no blue"
    assert not re.search(r"\b(blue|navy|azure|dodgerblue|royalblue)\b", css_values, re.I)
    for hex_colour in re.findall(r"#([0-9a-fA-F]{6})\b", html):
        r_, g_, b_ = (int(hex_colour[i:i + 2], 16) for i in (0, 2, 4))
        assert not (b_ > r_ + 24 and b_ > g_ + 24), f"bluish colour #{hex_colour}"


def test_llm_state_loading_when_llamafile_process_runs_but_is_not_ready(env, two, tmp_path):
    import os
    import socket
    FakeLlm.ready = False
    llm, llm_base = serve(FakeLlm)
    dead_pid = tmp_path / "llamafile.pid"
    try:
        # port open, /v1/models not ready -> loading
        r = rag.Rag(list(two), env.emb, llm_url=llm_base)
        assert r.llm_state() == "loading"
        # pid file of a live process, nothing listening -> loading
        closed = socket.socket(); closed.bind(("127.0.0.1", 0)); port = closed.getsockname()[1]; closed.close()
        live_pid = tmp_path / "live.pid"
        live_pid.write_text(f"{os.getpid()}\r\n")
        r = rag.Rag(list(two), env.emb, llm_url=f"http://127.0.0.1:{port}", llamafile_pid_files=[dead_pid, live_pid])
        assert r.llm_state() == "loading"
        code, res = r.ask("gamma")
        assert code == 503 and res["llm_state"] == "loading" and "still starting" in res["error"]
        # stale pid (not running) and nothing listening -> missing
        dead_pid.write_text("999999999")
        r = rag.Rag(list(two), env.emb, llm_url=f"http://127.0.0.1:{port}", llamafile_pid_files=[dead_pid])
        assert r.llm_state() == "missing"
        FakeLlm.ready = True
        r = rag.Rag(list(two), env.emb, llm_url=llm_base)
        assert r.llm_state() == "up" and r.info()["llm"] is True
    finally:
        FakeLlm.ready = True
        llm.shutdown()


def test_post_ask_sends_recent_history_for_follow_ups(env, two):
    FakeLlm.seen.clear()
    llm, llm_base = serve(FakeLlm)
    r = rag.Rag(list(two), env.emb, llm_url=llm_base)
    srv, base = serve(rag.make_handler(r))
    try:
        history = [{"role": "user", "content": "gamma fact"},
                   {"role": "assistant", "content": "Gamma facts [1]."},
                   {"role": "system", "content": "ignored"}, "junk"]
        code, res = post_json(base + "/ask", {"q": "and beta?", "k": 2, "history": history})
        assert code == 200 and res["answer"] == "Gamma facts [1]." and res["query"] == "and beta?"
        msgs = FakeLlm.seen[-1]["messages"]
        assert [m["role"] for m in msgs] == ["system", "user", "assistant", "user"]
        assert msgs[1]["content"] == "gamma fact" and "Question: and beta?" in msgs[3]["content"]
        assert post_json(base + "/ask", {"q": "  "})[0] == 400
        assert post_json(base + "/query", {"q": "x"})[0] == 404
        code, _, body = get_raw(base + "/ask", b"not json", {"Content-Type": "application/json"})
        assert code == 400
    finally:
        srv.shutdown(); llm.shutdown()


def test_post_ask_reports_llm_state_when_no_model(env, two):
    r = rag.Rag(list(two), env.emb, llm_url="http://127.0.0.1:9")
    srv, base = serve(rag.make_handler(r))
    try:
        code, res = post_json(base + "/ask", {"q": "alpha"})
        assert code == 503 and res["llm_state"] == "missing"
        code, res = get(base + "/ask?q=alpha")
        assert code == 503 and res["llm_state"] == "missing"
    finally:
        srv.shutdown()


def test_history_cleaning_and_follow_up_retrieval_text():
    raw = [{"role": "user", "content": f"q{i}"} for i in range(10)]
    cleaned = rag.clean_history(raw)
    assert len(cleaned) == rag.MAX_HISTORY_TURNS and cleaned[-1]["content"] == "q9"
    assert rag.clean_history("nope") == []
    hist = [{"role": "user", "content": "how to purify water"}, {"role": "assistant", "content": "boil"}]
    assert rag.retrieval_text("and for children?", hist) == "how to purify water and for children?"
    assert rag.retrieval_text("how do I build a solar oven from cardboard", hist) == \
        "how do I build a solar oven from cardboard"
    assert rag.retrieval_text("short", []) == "short"


@pytest.mark.parametrize("raw,expected", [
    ("<think>plan</think>Answer [1].", "Answer [1]."),
    ("<THINK>\nplan\n</Think>\n\nAnswer.", "Answer."),
    ("Answer [1]. <think>half a thought", "Answer [1]."),         # unterminated
    ("plan from a prefilled template</think>\n\nAnswer.", "Answer."),   # stray leading </think>
    ("a<think>x</think>b<think>y</think>c", "abc"),
    ("<think>only reasoning", ""),
    ("plain answer", "plain answer"),
])
def test_strip_thinking(raw, expected):
    assert rag.strip_thinking(raw) == expected


class ThinkingLlm(FakeLlm):
    """Stand-in whose answers carry reasoning, as a template-prefilled Qwen3.5 would send."""
    reply = "secret plan</think>\n\nGamma facts [1]."

    def do_POST(self):
        FakeLlm.seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self._json(200, {"choices": [{"message": {"content": ThinkingLlm.reply}}]})


def test_reasoning_reaches_neither_the_answer_nor_the_history(env, two):
    FakeLlm.seen.clear()
    llm, llm_base = serve(ThinkingLlm)
    r = rag.Rag(list(two), env.emb, llm_url=llm_base)
    srv, base = serve(rag.make_handler(r))
    try:
        ThinkingLlm.reply = "secret plan</think>\n\nGamma facts [1]."
        code, res = post_json(base + "/ask", {"q": "gamma fact", "k": 2})
        assert code == 200 and res["answer"] == "Gamma facts [1]."
        assert "secret plan" not in json.dumps(res)
        # the request asks the template not to think by default
        assert FakeLlm.seen[-1]["chat_template_kwargs"] == {"enable_thinking": False}
        # an old assistant turn that still carries reasoning is cleaned before it is sent back
        history = [{"role": "user", "content": "gamma fact"},
                   {"role": "assistant", "content": "<think>old secret</think>Gamma facts [1]."},
                   {"role": "assistant", "content": "<think>nothing but reasoning"}]
        code, res = post_json(base + "/ask", {"q": "and beta?", "k": 2, "history": history})
        assert code == 200
        sent = json.dumps(FakeLlm.seen[-1]["messages"])
        assert "old secret" not in sent and "nothing but reasoning" not in sent
        assert [m["role"] for m in FakeLlm.seen[-1]["messages"]] == ["system", "user", "assistant", "user"]
        # a reply that is only reasoning is an error, not an empty answer
        ThinkingLlm.reply = "<think>no final answer"
        code, res = post_json(base + "/ask", {"q": "gamma fact", "k": 2})
        assert code == 502 and "answer" not in res
    finally:
        srv.shutdown(); llm.shutdown()


def raw_request(base, method, path, headers, body=b""):
    import http.client
    c = http.client.HTTPConnection(base.split("//")[1], timeout=10)
    c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    for k, v in headers.items():
        c.putheader(k, v)
    c.putheader("Content-Length", str(len(body)))
    c.endheaders(body)
    resp = c.getresponse()
    out = resp.status, resp.read()
    c.close()
    return out


def test_post_requires_json_content_type_and_a_local_host_header(env, two):
    llm, llm_base = serve(ThinkingLlm)
    r = rag.Rag(list(two), env.emb, llm_url=llm_base)
    srv, base = serve(rag.make_handler(r))
    port = base.rsplit(":", 1)[1]
    body = json.dumps({"q": "gamma fact", "k": 2}).encode()
    ok = {"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"}
    try:
        ThinkingLlm.reply = "Gamma facts [1]."
        assert raw_request(base, "POST", "/ask", ok, body)[0] == 200
        for host in ("localhost", f"localhost:{port}", "127.0.0.1", f"[::1]:{port}"):
            assert raw_request(base, "POST", "/ask", dict(ok, Host=host), body)[0] == 200, host
        assert raw_request(base, "POST", "/ask", dict(ok, **{"Content-Type": "application/json; charset=utf-8"}), body)[0] == 200
        for ctype in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
            assert raw_request(base, "POST", "/ask", dict(ok, **{"Content-Type": ctype}), body)[0] == 415, ctype
        assert raw_request(base, "POST", "/ask", {"Host": f"127.0.0.1:{port}"}, body)[0] == 415   # none
        for host in ("evil.example", f"evil.example:{port}", "127.0.0.1.evil.example", "192.168.1.20:8082"):
            assert raw_request(base, "POST", "/ask", dict(ok, Host=host), body)[0] == 403, host
            assert raw_request(base, "GET", "/health", {"Host": host})[0] == 403, host
        assert raw_request(base, "GET", "/health", {"Host": f"localhost:{port}"})[0] == 200
    finally:
        srv.shutdown(); llm.shutdown()
