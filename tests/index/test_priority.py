"""BAC-254: --priority low must really lower priority (Windows BelowNormal, POSIX nice 19),
warn instead of failing silently, and apply to clone and verify too."""
import pytest

from prometheus_index import cli
from prometheus_index.engine import Log


WIN = cli._windows_below_normal
NICE = cli._posix_nice


class FakeKernel32:
    """Stands in for kernel32 with the prototypes the fix declares."""

    def __init__(self, set_ok=True, readback=cli.BELOW_NORMAL_PRIORITY_CLASS):
        self.calls = []
        self.set_ok, self.readback = set_ok, readback

    def GetCurrentProcess(self):
        return 0xFFFFFFFFFFFFFFFF        # the real pseudo-handle, full 64-bit width

    def SetPriorityClass(self, h, cls):
        self.calls.append(("set", h, cls))
        return 1 if self.set_ok else 0

    def GetPriorityClass(self, h):
        self.calls.append(("get", h))
        return self.readback


class MemLog(Log):
    def __init__(self, echo=True):
        super().__init__(None, echo=False)
        self.echo, self.lines = echo, []

    def _w(self, level, msg):
        self.lines.append((level, msg))


def test_windows_sets_below_normal_with_full_handle():
    k = FakeKernel32()
    assert cli._windows_below_normal(k, lambda: 0) == (True, "BelowNormal")
    assert k.calls[0] == ("set", 0xFFFFFFFFFFFFFFFF, 0x4000)
    assert k.calls[1] == ("get", 0xFFFFFFFFFFFFFFFF)


def test_windows_failure_is_reported_with_error_code():
    ok, detail = cli._windows_below_normal(FakeKernel32(set_ok=False), lambda: 6)
    assert not ok and "Windows error 6" in detail


def test_windows_readback_mismatch_is_reported():
    ok, detail = cli._windows_below_normal(FakeKernel32(readback=0x20), lambda: 0)
    assert not ok and "0x20" in detail


def test_set_low_priority_windows_success(monkeypatch):
    monkeypatch.setattr(cli, "_windows_below_normal", lambda: WIN(FakeKernel32(), lambda: 0))
    log = MemLog()
    assert cli.set_low_priority(log, platform="nt") == "BelowNormal"
    assert not log.lines


def test_set_low_priority_windows_failure_warns_never_silent(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_windows_below_normal",
                        lambda: WIN(FakeKernel32(set_ok=False), lambda: 5))
    log = MemLog()
    assert cli.set_low_priority(log, platform="nt") is None
    assert log.lines and log.lines[0][0] == "WARN" and "Windows error 5" in log.lines[0][1]
    assert capsys.readouterr().err == ""                        # echoing log already shows it
    quiet = MemLog(echo=False)                                  # e.g. clone --json
    cli.set_low_priority(quiet, platform="nt")
    assert "Windows error 5" in capsys.readouterr().err


def test_set_low_priority_exception_warns(monkeypatch, capsys):
    def boom():
        raise OSError("kernel32 not found")
    monkeypatch.setattr(cli, "_windows_below_normal", boom)
    assert cli.set_low_priority(None, platform="nt") is None
    assert "kernel32 not found" in capsys.readouterr().err


class FakeNice:
    def __init__(self, start):
        self.value, self.incs = start, []

    def __call__(self, inc):
        self.incs.append(inc)
        self.value = min(19, self.value + inc)
        return self.value


@pytest.mark.parametrize("start,incs", [(0, [0, 19]), (5, [0, 14]), (19, [0])])
def test_posix_nice_reaches_19(start, incs):
    n = FakeNice(start)
    assert cli._posix_nice(n) == (True, "nice 19")
    assert n.incs == incs


def test_set_low_priority_posix_uses_nice(monkeypatch):
    n = FakeNice(0)
    monkeypatch.setattr(cli, "_posix_nice", lambda: NICE(n))
    assert cli.set_low_priority(MemLog(), platform="posix") == "nice 19"


@pytest.mark.parametrize("argv,expect", [
    (["build", "x"], True), (["update", "x"], True), (["rebuild", "x"], True),
    (["verify", "all", "--deep"], True), (["clone", "--to", "MISSING", "--plan", "--json"], True),
    (["clone", "--to", "MISSING"], True),
    (["verify", "all", "--priority", "normal"], False), (["clone", "--to", "MISSING", "--priority", "normal"], False),
    (["status"], False), (["jobs"], False), (["query", "water"], False),
])
def test_long_commands_apply_priority(env, monkeypatch, argv, expect):
    calls = []
    monkeypatch.setattr(cli, "find_root", lambda *a, **k: env.root)
    monkeypatch.setattr(cli, "load_settings", lambda root: env.settings)
    monkeypatch.setattr(cli, "set_low_priority", lambda log=None, platform=None: calls.append(1) or "BelowNormal")
    argv = [str(env.root.parent / "nowhere") if x == "MISSING" else x for x in argv]
    cli.main(argv + ["--no-log-file"])
    assert bool(calls) is expect, argv
