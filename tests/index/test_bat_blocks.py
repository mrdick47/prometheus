"""cmd.exe block check: no unescaped ( ) & | < > in echo text inside a ( ... ) block of a .bat."""
import subprocess
from pathlib import Path

from bat_blocks import scan_bat

REPO = Path(__file__).resolve().parents[2]


def _bats() -> list[str]:
    return subprocess.run(["git", "ls-files", "*.bat"], cwd=REPO,
                          capture_output=True, text=True).stdout.splitlines()


def test_every_bat_has_no_unescaped_metacharacters_in_echo_inside_blocks():
    bats = _bats()
    assert len(bats) >= 10, bats
    found = {}
    for f in bats:
        problems = scan_bat((REPO / f).read_bytes().decode("ascii"))
        if problems:
            found[f] = problems
    assert not found, found


def test_scanner_catches_the_original_start_ai_bug():
    original = (
        "@echo off\r\n"
        'if "%RC%"=="0" (\r\n'
        "    echo.\r\n"
        "    echo AI search (RAG): http://127.0.0.1:%APORT%/\r\n"
        ")\r\n"
    )
    problems = scan_bat(original)
    assert any("unescaped ')'" in p for p in problems), problems
    assert any("unescaped '('" in p for p in problems), problems
    fixed = original.replace("(RAG)", "^(RAG^)")
    assert scan_bat(fixed) == []
    current = (REPO / "Start AI.bat").read_bytes().decode("ascii")
    assert scan_bat(current) == []
    # the browser is opened only after a successful start, inside the success block
    assert 'start "" "http://127.0.0.1:%APORT%/"' in current


def test_scanner_other_metacharacters_and_block_balance():
    assert scan_bat('if 1==1 (\r\n    echo a & b\r\n)\r\n')
    assert scan_bat('if 1==1 (\r\n    echo a | b\r\n)\r\n')
    assert scan_bat('if 1==1 (\r\n    echo a > b\r\n)\r\n')
    assert scan_bat('if 1==1 (\r\n    echo a < b\r\n)\r\n')
    assert scan_bat('if 1==1 (\r\n    echo a ^& b ^| c ^> d ^(e^)\r\n)\r\n') == []
    assert scan_bat('if 1==1 (\r\n    echo "a > b (c)"\r\n)\r\n') == []
    # outside a block the same text is fine
    assert scan_bat("echo AI search (RAG): x\r\n") == []
    # for %%A in (...) is a set, not a block
    assert scan_bat('for /f "tokens=1" %%A in (`findstr /b "X=" c.conf`) do set "P=%%A"\r\n') == []
    assert scan_bat("if 1==1 (\r\n    echo x\r\n") == ["unclosed block at end of file (depth 1)"]


def test_stop_ai_launcher_is_clean_and_runs_ai_stop():
    stop_ai = (REPO / "Stop AI.bat").read_bytes()
    assert b"\r\n" in stop_ai and b"\n" not in stop_ai.replace(b"\r\n", b"")
    text = stop_ai.decode("ascii")
    assert scan_bat(text) == []
    assert 'powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\\torch.ps1" ai stop %*' in text
