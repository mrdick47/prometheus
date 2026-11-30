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
    ai = torch[torch.index("function Invoke-Ai("):torch.index("# ---- dispatch")]
    assert "'prometheus_index.rag', '--host', '127.0.0.1'" in ai
    assert "prometheus_index.rag --host 127.0.0.1 --port $port" in ai
    assert "$env:PROMETHEUS_BIND = '127.0.0.1'" in ai
    assert not re.search(r"--host'?,?\s*\$", ai)                   # no variable host anywhere
