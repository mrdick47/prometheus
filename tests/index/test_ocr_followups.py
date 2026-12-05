"""Follow-ups to the OCR page timeout (CoS round 2 on #24): accepted timeout blanks are not failures,
a stale marker does not make a good page "partial", the first Ctrl+C says what happens, and the
exit code of a partial-only run is a setting (ocr_partial_exit, default = the old behaviour)."""
import gzip
import inspect
import json
import signal
from types import SimpleNamespace

import pytest

from prometheus_index import cli, config, ocr
from prometheus_index.engine import Log, Stopper

from test_ocr import Recognizer, SCAN, _built, _ocr
from test_ocr_timeout import TimingOut, _done, _wd

pytest.importorskip("pypdf")


# (1) every page times out twice ----------------------------------------------------------------
def test_a_one_page_article_whose_page_times_out_twice_finishes_on_run_two(env):
    s = _built(env, scan_pages=1)
    r1 = _ocr(env, s, TimingOut(hang_pages=[0]))
    assert r1["status"] == "partial" and r1["errors"] == 1 and r1["pending"] == 1, r1
    r2 = _ocr(env, s, TimingOut(hang_pages=[0]))                 # used to raise "every page failed OCR"
    assert r2["errors"] == 0 and r2["articles_ocrd"] == 1 and r2["pending"] == 0, r2
    assert r2["partial_articles"] == 1 and r2["status"] == "partial"
    r3 = _ocr(env, s, Recognizer())                              # nothing left: no third run needed
    assert r3["articles_ocrd"] == 0 and r3["pending"] == 0


def test_all_pages_of_a_longer_article_timing_out_twice_also_finishes(env):
    s = _built(env, scan_pages=3)
    _ocr(env, s, TimingOut(hang_pages=[0, 1, 2]))
    r = _ocr(env, s, TimingOut(hang_pages=[0, 1, 2]))
    assert r["errors"] == 0 and r["articles_ocrd"] == 1 and r["pending"] == 0 and r["partial_articles"] == 1, r


def test_real_failures_still_count_when_all_pages_are_blank(env):
    s = _built(env, scan_pages=2)
    r = _ocr(env, s, Recognizer(fail_pages={0, 1}))              # not timeouts: old behaviour kept
    assert r["errors"] == 1 and r["pending"] == 1, r


# (2) a leftover "2" marker ------------------------------------------------------------------------
def test_a_stale_second_timeout_marker_does_not_mark_a_good_page_partial(env):
    s = _built(env)
    assert _ocr(env, s, TimingOut(hang_pages=[2]))["status"] == "partial"
    wd = _wd(s)
    (wd / "p00003.timeouts").write_text("2")                     # a crash left the marker, not the page file
    assert not (wd / "p00003.txt").exists()
    r = _ocr(env, s, Recognizer())                               # the retry OCRs page 3 fine
    assert r["articles_ocrd"] == 1 and r["errors"] == 0 and r["partial_articles"] == 0 and r["status"] == "ok", r
    meta = json.loads(gzip.decompress(ocr.cache_path(s, _done(s)[SCAN]).read_bytes()))
    assert "partial_pages" not in meta


def test_a_blank_page_with_the_second_marker_is_still_partial(env):
    s = _built(env)
    _ocr(env, s, TimingOut(hang_pages=[2]))
    r = _ocr(env, s, TimingOut(hang_pages=[2]))
    assert r["partial_articles"] == 1
    meta = json.loads(gzip.decompress(ocr.cache_path(s, _done(s)[SCAN]).read_bytes()))
    assert meta["partial_pages"] == [3]


# (3) the first Ctrl+C says so ----------------------------------------------------------------------
MSG = "stopping after this page; Ctrl+C again to stop now"


def test_first_signal_prints_the_message_once_and_the_second_does_not(capsys):
    s = Stopper(MSG)
    s._h(signal.SIGINT, None)
    assert capsys.readouterr().err.strip() == MSG and s.flag
    with pytest.raises(KeyboardInterrupt):
        s._h(signal.SIGINT, None)
    assert capsys.readouterr().err == ""


def test_a_stopper_without_a_message_stays_silent(capsys):
    s = Stopper()
    s._h(signal.SIGINT, None)
    assert capsys.readouterr().err == ""


def test_the_ocr_command_uses_the_message():
    assert f'Stopper("{MSG}")' in inspect.getsource(cli.ocr_run)


# (4) ocr_partial_exit -------------------------------------------------------------------------------
def test_partial_exit_setting_parses_with_default_one():
    assert ocr.partial_exit({}) and ocr.partial_exit(None) and ocr.partial_exit({"ocr_partial_exit": "1"})
    assert not ocr.partial_exit({"ocr_partial_exit": "0"}) and not ocr.partial_exit({"ocr_partial_exit": "off"})
    assert config.DEFAULTS["ocr_partial_exit"] == "1"


def _run_cli(env, s, monkeypatch, hang, **settings):
    a = SimpleNamespace(args=[s.id], max_articles=0, max_pages=0, json=False)
    monkeypatch.setattr(ocr, "real_engine", lambda st, root: (
        __import__("test_ocr").FakeDoc, TimingOut(hang_pages=hang), {"engine": "fake"}))
    st = dict(env.settings, ocr_workers="2", **settings)
    return cli.ocr_run(a, [env.root], st, [s], env.emb, Log(None, echo=False), env.root)


def test_partial_only_run_exits_1_by_default(env, monkeypatch):
    s = _built(env, scan_pages=1)
    assert _run_cli(env, s, monkeypatch, [0]) == 1               # first timeout: unfinished article
    assert _run_cli(env, s, monkeypatch, [0]) == 1               # second: finished, partial -> still 1


def test_partial_only_run_exits_0_when_the_setting_is_off_but_errors_still_exit_1(env, monkeypatch):
    s = _built(env, scan_pages=1)
    assert _run_cli(env, s, monkeypatch, [0], ocr_partial_exit="0") == 1     # unfinished article: always 1
    assert _run_cli(env, s, monkeypatch, [0], ocr_partial_exit="0") == 0     # partial only: 0
