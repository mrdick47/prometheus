"""psp2i lessons 1, 3, 4, 5, 7, 8 applied to the drive-tools fetch/seed path: URLs are encoded once,
a 404 never retries, transient errors retry a bounded number of times, partial files never count,
an installed tool is "ok" only when its pinned files are really on disk, sleeps are sliced so
Ctrl+C works on Windows, and paths past the 260-character limit are caught before writing.
No network: downloads are faked; Kit artifacts live in a file:// store."""
import io
import json
import os
import socket
import time
import http.client
import urllib.error
from pathlib import Path

import pytest

from prometheus_index import ops, tools

from test_tools import Kit, kit, run, sha, zbytes   # noqa: F401  (kit is a fixture)


class NoSleep:
    def __init__(self):
        self.calls = []

    def __call__(self, s):
        self.calls.append(s)


def art(data=b"payload", name="a.bin", url="https://example.invalid/a.bin"):
    return {"file": name, "url": url, "sha256": sha(data), "size": len(data)}


# -- lesson 1: URLs ----------------------------------------------------------------
def test_safe_url_encodes_non_ascii_once_and_never_double_encodes():
    assert tools.safe_url("https://h/Tradici\u00f3n.html") == "https://h/Tradici%C3%B3n.html"
    already = "https://h/Tradici%C3%B3n.html?a=1&b=%20x"
    assert tools.safe_url(already) == already                    # %C3%B3 stays %C3%B3, not %C3%83%C2%B3
    assert tools.safe_url(tools.safe_url("https://h/\u00e9")) == "https://h/%C3%A9"   # idempotent


def test_download_sends_the_encoded_url(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(tools, "_download_once", lambda url, part, t: (seen.append(url), part.write_bytes(b"payload")))
    # _download_once is where the encoding happens; check the real one with a fake urlopen
    monkeypatch.undo()
    reqs = []

    class R(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(tools.urllib.request, "urlopen", lambda req, timeout: (reqs.append((req.full_url, timeout)), R(b"payload"))[1])
    tools.download("https://h/Tradici\u00f3n.zip", tmp_path / "x" / "a.bin", art(), tries=1)
    assert reqs == [("https://h/Tradici%C3%B3n.zip", tools.NET_TIMEOUT)]
    assert (tmp_path / "x" / "a.bin").read_bytes() == b"payload"


# -- lesson 4: retries ---------------------------------------------------------------
def http_err(code):
    return urllib.error.HTTPError("https://h/a", code, "x", {}, None)


def test_404_fails_at_once_without_retrying(tmp_path, monkeypatch):
    n = []
    def once(url, part, t):
        n.append(1)
        raise http_err(404)
    monkeypatch.setattr(tools, "_download_once", once)
    nap = NoSleep()
    with pytest.raises(tools.ToolError, match="not retried"):
        tools.download("https://h/a", tmp_path / "a.bin", art(), sleep=nap)
    assert len(n) == 1 and nap.calls == []


def test_transient_errors_retry_with_backoff_then_succeed(tmp_path, monkeypatch):
    n = []
    def once(url, part, t):
        n.append(1)
        if len(n) < 3:
            raise urllib.error.URLError("connection reset")
        part.write_bytes(b"payload")
    monkeypatch.setattr(tools, "_download_once", once)
    nap = NoSleep()
    tools.download("https://h/a", tmp_path / "a.bin", art(), sleep=nap)
    assert len(n) == 3 and nap.calls == [5, 10]
    assert (tmp_path / "a.bin").read_bytes() == b"payload"
    assert not list(tmp_path.glob("*.part"))


def test_gives_up_after_the_bounded_number_of_tries(tmp_path, monkeypatch):
    n = []
    def once(url, part, t):
        n.append(1)
        part.write_bytes(b"half")
        raise TimeoutError("timed out")
    monkeypatch.setattr(tools, "_download_once", once)
    with pytest.raises(tools.ToolError, match=f"{tools.FETCH_TRIES} tries failed"):
        tools.download("https://h/a", tmp_path / "a.bin", art(), sleep=NoSleep())
    assert len(n) == tools.FETCH_TRIES
    assert not (tmp_path / "a.bin").exists() and not list(tmp_path.glob("*.part"))


def test_5xx_is_transient_but_403_is_not(tmp_path, monkeypatch):
    seq = iter([503, 200])
    def once(url, part, t):
        if next(seq) == 503:
            raise http_err(503)
        part.write_bytes(b"payload")
    monkeypatch.setattr(tools, "_download_once", once)
    tools.download("https://h/a", tmp_path / "a.bin", art(), sleep=NoSleep())
    assert tools._permanent(http_err(403)) and not tools._permanent(http_err(503))


def test_interrupt_leaves_no_partial_file(tmp_path, monkeypatch):
    def once(url, part, t):
        part.write_bytes(b"half")
        raise KeyboardInterrupt
    monkeypatch.setattr(tools, "_download_once", once)
    with pytest.raises(KeyboardInterrupt):
        tools.download("https://h/a", tmp_path / "a.bin", art(), sleep=NoSleep())
    assert not list(tmp_path.glob("*"))


def test_fetch_gives_up_on_a_gone_artifact_but_keeps_the_rest(kit):
    k, drive, man = kit
    (k.store / "kiwix.zip").unlink()                            # file:// URL that no longer exists
    r = run(drive, man, "fetch")
    assert r.returncode == 1 and "kiwix-tools/kiwix.zip" in r.stderr and "not retried" in r.stderr
    assert (drive / "apps/_offline/tesseract").is_dir() and (drive / "apps/_offline/python/python-embed.zip").is_file()
    (k.store / "kiwix.zip").write_bytes(zbytes({"kiwix-serve.exe": b"serve-v1", "kiwix-manage.exe": b"manage"}))
    assert run(drive, man, "fetch").returncode == 0             # a second run fetches only what was missing


def test_fetch_removes_stale_partials_first(kit):
    k, drive, man = kit
    stale = drive / "apps/_offline/kiwix-tools/kiwix.zip.part"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"half a zip")
    os.utime(stale, (time.time() - 120, time.time() - 120))   # older than PART_BUSY_SEC
    r = run(drive, man, "fetch")
    assert r.returncode == 0 and "removed 1 partial download" in r.stdout
    assert not stale.exists()


# -- lesson 7: preflight -------------------------------------------------------------
def test_preflight_names_the_unreachable_host_before_any_download(monkeypatch):
    def boom(addr, timeout):
        raise OSError("network unreachable")
    monkeypatch.setattr(tools.socket, "create_connection", boom)
    todo = [("t", art(url="https://example.invalid/a"), "missing"), ("t", art(url="https://example.invalid/b"), "missing")]
    with pytest.raises(tools.ToolError, match=r"cannot reach example\.invalid.*nothing was downloaded"):
        tools.preflight(todo)


def test_preflight_checks_each_host_once_and_skips_file_urls(monkeypatch):
    calls = []
    class C:
        def close(self): pass
    monkeypatch.setattr(tools.socket, "create_connection", lambda addr, timeout: (calls.append(addr), C())[1])
    todo = [("t", art(url="https://h1/a"), "m"), ("t", art(url="https://h1/b"), "m"),
            ("t", art(url="http://h2:8080/c"), "m"), ("t", art(url="file:///x/y"), "m")]
    tools.preflight(todo)
    assert calls == [("h1", 443), ("h2", 8080)]


# -- lesson 5: sliced sleeps ------------------------------------------------------------
def test_nap_sleeps_in_short_slices(monkeypatch):
    slices = []
    real = time.sleep
    monkeypatch.setattr(tools.time, "sleep", lambda s: (slices.append(s), real(0))[1])
    t0 = time.monotonic()
    monkeypatch.setattr(tools.time, "monotonic", lambda: t0 + 0.05 * len(slices))   # fake clock: 0.05 s per slice
    tools.nap(1.0)
    assert slices and max(slices) <= 0.2 and len(slices) >= 5


# -- lesson 3: installed means really on disk ---------------------------------------------
def test_deleted_or_truncated_pinned_file_is_damaged_and_seed_reinstalls_it(kit):
    k, drive, man = kit
    k.stock(drive)
    assert run(drive, man, "seed").returncode == 0
    exe = drive / "apps/kiwix-tools/kiwix-serve.exe"
    assert tools.tool_state(drive, k.man, "kiwix-tools")["state"] == "ok"
    exe.unlink()                                                  # the record file is still there
    st = tools.tool_state(drive, k.man, "kiwix-tools")
    assert st["state"] == "damaged" and "kiwix-serve.exe missing" in st["problem"]
    r = run(drive, man, "seed")
    assert r.returncode == 0 and "is damaged" in r.stderr and exe.read_bytes() == b"serve-v1"
    assert tools.tool_state(drive, k.man, "kiwix-tools", verify=True)["state"] == "ok"
    exe.write_bytes(b"serve")                                     # truncated: a different size
    assert tools.tool_state(drive, k.man, "kiwix-tools")["state"] == "modified"
    assert run(drive, man, "seed").returncode == 0 and exe.read_bytes() == b"serve-v1"


def test_old_records_without_sizes_still_check_existence(kit):
    k, drive, man = kit
    k.stock(drive)
    assert run(drive, man, "seed").returncode == 0
    rec = drive / "apps/tesseract/.torch-tool.json"
    d = json.loads(rec.read_text())
    d.pop("sizes")
    rec.write_text(json.dumps(d))
    assert tools.tool_state(drive, k.man, "tesseract")["state"] == "ok"
    (drive / "apps/tesseract/tessdata/eng.traineddata").unlink()
    assert tools.tool_state(drive, k.man, "tesseract")["state"] == "damaged"


def test_status_lists_a_damaged_tool(kit):
    k, drive, man = kit
    k.stock(drive)
    run(drive, man, "seed")
    (drive / "apps/tesseract/tesseract.exe").unlink()
    r = run(drive, man, "status")
    assert r.returncode == 1 and "damaged" in r.stdout


# -- lesson 8: 260-character paths ---------------------------------------------------------
def test_check_paths_refuses_past_the_limit_and_warns_near_it(capsys):
    root = Path("J:/apps/_staging/python")
    assert tools.check_paths("python", root, ["Lib/site-packages/x.py"], limit=259) < 100
    with pytest.raises(tools.ToolError, match=r"past the Windows limit of 260"):
        tools.check_paths("python", root, ["a/" * 130 + "x.py"], limit=259)
    near = "d" * (259 - len(str(root)) - 1 - 20) + "/f"
    tools.check_paths("python", root, [near], limit=259)
    assert "characters" in capsys.readouterr().err
    assert tools.check_paths("python", root, ["a/" * 300], limit=0) > 259          # limit 0 = off (not Windows)


def test_wheel_install_checks_its_longest_path_before_writing(tmp_path, monkeypatch):
    whl = tmp_path / "demo-1.0-py3-none-any.whl"
    whl.write_bytes(zbytes({"demo/" + "sub/" * 20 + "deep.py": b"x", "demo-1.0.dist-info/METADATA": b"Name: demo\n"}))
    real = tools.check_paths
    monkeypatch.setattr(tools, "check_paths", lambda label, root, rels, limit=None: real(label, root, rels, limit=50))
    with pytest.raises(tools.ToolError, match="past the Windows limit"):
        tools.install_wheel(whl, tmp_path / "site", tmp_path)
    assert not (tmp_path / "site").exists()


# -- ops.fetch_model (models/embed download) --------------------------------------------
class Resp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False


@pytest.fixture
def model(monkeypatch, tmp_path):
    good_tok = json.dumps({"version": "1.0"}).encode()
    onnx = b"ONNX" * 10
    spec = {"base": "https://h/m/", "files": {"model.onnx": "onnx/model.onnx", "tokenizer.json": "tokenizer.json"},
            "sha256": {"model.onnx": sha(onnx)}, "embed": {"name": "m"}}
    monkeypatch.setitem(ops.MODEL_FILES, "m", spec)
    monkeypatch.setattr(tools, "nap", lambda s: None)
    return spec, onnx, good_tok


def fake_urlopen(monkeypatch, handler):
    urls = []
    def f(url, timeout=None):
        urls.append((url, timeout))
        return handler(url, len(urls))
    monkeypatch.setattr(ops.urllib.request, "urlopen", f)
    return urls


def test_fetch_model_downloads_with_a_timeout_and_validates(model, monkeypatch, tmp_path):
    spec, onnx, tok = model
    urls = fake_urlopen(monkeypatch, lambda u, n: Resp(onnx if u.endswith("model.onnx") else tok))
    d = ops.fetch_model(tmp_path, "m", log=lambda *a: None)
    assert (d / "model.onnx").read_bytes() == onnx and json.loads((d / "tokenizer.json").read_text())
    assert all(t == tools.NET_TIMEOUT for _, t in urls) and not list(d.glob("*.part"))


def test_fetch_model_does_not_trust_an_existing_broken_tokenizer(model, monkeypatch, tmp_path):
    spec, onnx, tok = model
    d = tmp_path / "models/embed/m"
    d.mkdir(parents=True)
    (d / "model.onnx").write_bytes(onnx)
    (d / "tokenizer.json").write_bytes(b'{"version": "1.0", "truncat')     # exists, but cut short
    urls = fake_urlopen(monkeypatch, lambda u, n: Resp(tok))
    ops.fetch_model(tmp_path, "m", log=lambda *a: None)
    assert [u for u, _ in urls] == ["https://h/m/tokenizer.json"]            # model.onnx kept (sha ok)
    assert json.loads((d / "tokenizer.json").read_text())["version"] == "1.0"


def test_fetch_model_retries_transient_errors_and_stops_on_404(model, monkeypatch, tmp_path):
    spec, onnx, tok = model
    def flaky(u, n):
        if n == 1:
            raise urllib.error.URLError("reset")
        return Resp(onnx if u.endswith("model.onnx") else tok)
    fake_urlopen(monkeypatch, flaky)
    ops.fetch_model(tmp_path, "m", log=lambda *a: None)
    gone = tmp_path / "other"
    def nope(u, n):
        raise urllib.error.HTTPError(u, 404, "Not Found", {}, None)
    urls = fake_urlopen(monkeypatch, nope)
    with pytest.raises(RuntimeError, match="cannot download onnx/model.onnx"):
        ops.fetch_model(gone, "m", log=lambda *a: None)
    assert len(urls) == 1 and not list((gone / "models/embed/m").glob("*.part"))


def test_fetch_model_rejects_a_wrong_checksum_and_keeps_nothing(model, monkeypatch, tmp_path):
    spec, onnx, tok = model
    fake_urlopen(monkeypatch, lambda u, n: Resp(b"evil"))
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        ops.fetch_model(tmp_path, "m", log=lambda *a: None)
    d = tmp_path / "models/embed/m"
    assert not (d / "model.onnx").exists() and not list(d.glob("*.part"))


# -- follow-up nits (CoS review of #23 / #25, BAC-269) -----------------------------------
def test_incomplete_read_is_retried_then_succeeds(tmp_path, monkeypatch):
    n = []
    def once(url, part, t):
        n.append(1)
        if len(n) < 2:
            raise http.client.IncompleteRead(b"half")
        part.write_bytes(b"payload")
    monkeypatch.setattr(tools, "_download_once", once)
    tools.download("https://h/a", tmp_path / "a.bin", art(), sleep=NoSleep())
    assert len(n) == 2 and (tmp_path / "a.bin").read_bytes() == b"payload"


def test_a_local_write_error_is_not_retried(tmp_path, monkeypatch):
    n = []
    def once(url, part, t):
        n.append(1)
        part.write_bytes(b"half")
        raise tools.LocalWriteError(f"cannot write {part}: [Errno 28] No space left on device")
    monkeypatch.setattr(tools, "_download_once", once)
    with pytest.raises(tools.ToolError, match="not retried"):
        tools.download("https://h/a", tmp_path / "a.bin", art(), sleep=NoSleep())
    assert len(n) == 1
    assert not (tmp_path / "a.bin").exists() and not list(tmp_path.glob("*.part"))


def test_clear_partials_skips_an_in_flight_part_and_removes_a_stale_one(tmp_path):
    root = tmp_path / "apps/_offline/t"
    root.mkdir(parents=True)
    fresh, stale = root / "live.bin.part", root / "old.bin.part"
    fresh.write_bytes(b"live")
    stale.write_bytes(b"old")
    now = 1_700_000_000.0
    os.utime(fresh, (now - 10, now - 10))
    os.utime(stale, (now - 120, now - 120))
    n = tools.clear_partials(tmp_path, now=now)
    assert n == 1 and fresh.exists() and not stale.exists()
    assert tools.PART_BUSY_SEC == 60


def test_fetch_model_retries_incomplete_read(model, monkeypatch, tmp_path):
    spec, onnx, tok = model
    def flaky(u, n):
        if n == 1:
            raise http.client.IncompleteRead(b"half")
        return Resp(onnx if u.endswith("model.onnx") else tok)
    fake_urlopen(monkeypatch, flaky)
    ops.fetch_model(tmp_path, "m", log=lambda *a: None)
    assert (tmp_path / "models/embed/m/model.onnx").read_bytes() == onnx
    assert not list((tmp_path / "models/embed/m").glob("*.part"))


def test_fetch_model_does_not_retry_a_full_disk(model, monkeypatch, tmp_path):
    import builtins
    spec, onnx, tok = model
    fake_urlopen(monkeypatch, lambda u, n: Resp(onnx if u.endswith("model.onnx") else tok))
    real = builtins.open
    hits = []
    def limited(path, mode="r", *a, **k):
        if str(path).endswith(".part") and "w" in str(mode):
            hits.append(str(path))
            raise OSError(28, "No space left on device")
        return real(path, mode, *a, **k)
    monkeypatch.setattr(builtins, "open", limited)
    with pytest.raises(RuntimeError, match="not retried"):
        ops.fetch_model(tmp_path, "m", log=lambda *a: None)
    assert len(hits) == 1
    assert not list((tmp_path / "models/embed/m").glob("*.part"))


def test_tools_rag_deployguard_and_metacheck_mains_call_safe_streams():
    import inspect
    from prometheus_index import deployguard, metacheck, rag
    for mod in (tools, rag, deployguard, metacheck):
        lines = [ln.strip() for ln in inspect.getsource(mod.main).splitlines()
                 if ln.strip() and not ln.strip().startswith("#") and not ln.strip().startswith('"""')]
        assert lines[0].startswith("def main"), mod.__name__
        assert lines[1] == "safe_streams()", f"{mod.__name__}.main must call safe_streams() first, got {lines[1:4]}"


# -- CoS round 2 on #27: a network error mid-read is NOT a local write error ---------------
class ResetMidRead(io.BytesIO):
    """A response that delivers part of the body, then the connection dies."""
    def __init__(self, data, exc):
        super().__init__(data)
        self._exc, self._sent = exc, False

    def __enter__(self): return self
    def __exit__(self, *a): return False

    def read(self, n=-1):
        if not self._sent:
            self._sent = True
            return b"half"
        raise self._exc


MID_READ_ERRORS = [ConnectionResetError("connection reset by peer"), socket.timeout("timed out"),
                   TimeoutError("timed out"), http.client.IncompleteRead(b"half")]


@pytest.mark.parametrize("exc", MID_READ_ERRORS, ids=lambda e: type(e).__name__)
def test_download_retries_a_network_error_in_the_middle_of_the_body(tmp_path, monkeypatch, exc):
    calls = []
    def fake(req, timeout=None):
        calls.append(1)
        return ResetMidRead(b"payload", exc) if len(calls) == 1 else Resp(b"payload")
    monkeypatch.setattr(tools.urllib.request, "urlopen", fake)
    nap = NoSleep()
    tools.download("https://h/a.bin", tmp_path / "a.bin", art(), sleep=nap)
    assert len(calls) == 2 and nap.calls == [5]                 # retried once, with the normal backoff
    assert (tmp_path / "a.bin").read_bytes() == b"payload" and not list(tmp_path.glob("*.part"))


def _full_disk(monkeypatch, fail_on):
    """open() of a .part file in 'wb' works, but the first write (fail_on='write') or the open
    itself (fail_on='open') hits ENOSPC."""
    import builtins
    real = builtins.open
    hits = []

    class Full:
        def __init__(self, f): self._f = f
        def __enter__(self): return self
        def __exit__(self, *a): self._f.close(); return False
        def write(self, b): hits.append("write"); raise OSError(28, "No space left on device")
        def flush(self): self._f.flush()
        def fileno(self): return self._f.fileno()

    def fake_open(path, mode="r", *a, **k):
        if str(path).endswith(".part") and "w" in str(mode):
            hits.append("open")
            if fail_on == "open":
                raise OSError(28, "No space left on device")
            return Full(real(path, mode, *a, **k))
        return real(path, mode, *a, **k)
    monkeypatch.setattr(builtins, "open", fake_open)
    return hits


@pytest.mark.parametrize("fail_on", ["open", "write"])
def test_download_does_not_retry_a_full_disk(tmp_path, monkeypatch, fail_on):
    monkeypatch.setattr(tools.urllib.request, "urlopen", lambda req, timeout=None: Resp(b"payload"))
    hits = _full_disk(monkeypatch, fail_on)
    with pytest.raises(tools.ToolError, match="not retried"):
        tools.download("https://h/a.bin", tmp_path / "a.bin", art(), sleep=NoSleep())
    assert hits.count("open") == 1                               # one attempt only
    assert not (tmp_path / "a.bin").exists() and not list(tmp_path.glob("*.part"))


@pytest.mark.parametrize("exc", MID_READ_ERRORS, ids=lambda e: type(e).__name__)
def test_fetch_model_retries_a_network_error_in_the_middle_of_the_body(model, monkeypatch, tmp_path, exc):
    spec, onnx, tok = model
    n = []
    def flaky(u, k):
        n.append(1)
        if len(n) == 1:
            return ResetMidRead(onnx, exc)
        return Resp(onnx if u.endswith("model.onnx") else tok)
    fake_urlopen(monkeypatch, flaky)
    ops.fetch_model(tmp_path, "m", log=lambda *a: None)
    d = tmp_path / "models/embed/m"
    assert (d / "model.onnx").read_bytes() == onnx and not list(d.glob("*.part"))
    assert len(n) == 3                                           # one retry for model.onnx + tokenizer.json


@pytest.mark.parametrize("fail_on", ["open", "write"])
def test_fetch_model_does_not_retry_a_full_disk_on_open_or_write(model, monkeypatch, tmp_path, fail_on):
    spec, onnx, tok = model
    urls = fake_urlopen(monkeypatch, lambda u, n: Resp(onnx if u.endswith("model.onnx") else tok))
    hits = _full_disk(monkeypatch, fail_on)
    with pytest.raises(RuntimeError, match="not retried"):
        ops.fetch_model(tmp_path, "m", log=lambda *a: None)
    assert hits.count("open") == 1 and len(urls) == 1
    assert not list((tmp_path / "models/embed/m").glob("*.part"))


def test_download_flushes_and_fsyncs_the_part_file(tmp_path, monkeypatch):
    """_download_once must flush+fsync the .part file after the write loop, like fetch_model."""
    seen = []
    real = os.fsync

    def spy(fd):
        seen.append(fd)
        return real(fd)
    monkeypatch.setattr(tools.os, "fsync", spy)
    monkeypatch.setattr(tools.urllib.request, "urlopen", lambda req, timeout=None: Resp(b"payload"))
    tools.download("https://h/a.bin", tmp_path / "a.bin", art(), sleep=NoSleep())
    assert seen, "os.fsync was not called on the .part file"
    assert (tmp_path / "a.bin").read_bytes() == b"payload" and not list(tmp_path.glob("*.part"))


def test_download_does_not_retry_a_failed_fsync(tmp_path, monkeypatch):
    monkeypatch.setattr(tools.urllib.request, "urlopen", lambda req, timeout=None: Resp(b"payload"))

    def boom(fd):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(tools.os, "fsync", boom)
    nap = NoSleep()
    with pytest.raises(tools.ToolError, match="not retried"):
        tools.download("https://h/a.bin", tmp_path / "a.bin", art(), sleep=nap)
    assert nap.calls == []
    assert not (tmp_path / "a.bin").exists() and not list(tmp_path.glob("*.part"))
