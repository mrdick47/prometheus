"""llamafile 0.10.7 rejects --nobrowser; CoS #35 follow-up nits (2026-12-08)."""
import errno
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from prometheus_index import cli, deployguard

REPO = Path(__file__).resolve().parents[2]
PWSH = shutil.which("pwsh") or (str(Path("/workspace/tools/pwsh/pwsh"))
                                if Path("/workspace/tools/pwsh/pwsh").is_file() else None)
needs_pwsh = pytest.mark.skipif(not PWSH, reason="PowerShell (pwsh) not installed")


def drive(tmp_path: Path, name: str = "drive") -> Path:
    root = tmp_path / name
    shutil.copytree(REPO / "scripts", root / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for d in ("models/low", "library", "run"):
        (root / d).mkdir(parents=True, exist_ok=True)
    return root


def clean_env(**extra):
    e = {k: v for k, v in os.environ.items() if not k.startswith("PROMETHEUS_")}
    e.update(extra)
    return e


def pwsh(cmd, env=None):
    return subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-Command", cmd],
                          capture_output=True, text=True, timeout=180, env=clean_env(**(env or {})))


def bash(cmd, env=None):
    return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=120,
                          env=clean_env(**(env or {})))


def conf_value(path: Path, key: str) -> str:
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith(key + "="):
            return line.split("=", 1)[1]
    raise AssertionError(key)


# ---- 1. defaults ---------------------------------------------------------------------------
def test_default_llamafile_args_have_no_nobrowser():
    for f in ("config/prometheus.conf", "scripts/defaults/prometheus.conf"):
        assert conf_value(REPO / f, "LLAMAFILE_ARGS") == "--server", f
    assert (REPO / "scripts/defaults/prometheus.conf").read_bytes() == (REPO / "config/prometheus.conf").read_bytes()


# ---- 2. launchers drop --nobrowser -----------------------------------------------------------
def test_shell_drops_nobrowser():
    r = bash(f". '{REPO}/scripts/lib/prometheus.sh'; "
             "prometheus_split_llamafile_args --server --nobrowser --NoBrowser=1 --nobrowserx; "
             "echo kept:${PROMETHEUS_LLAMAFILE_KEPT[*]}; echo dropped:${PROMETHEUS_LLAMAFILE_DROPPED[*]}")
    assert "kept:--server --nobrowserx" in r.stdout, r.stdout + r.stderr
    assert "dropped:--nobrowser --NoBrowser=1" in r.stdout


@needs_pwsh
def test_powershell_drops_nobrowser():
    r = pwsh(f". '{REPO}/scripts/lib/prometheus.ps1'; "
             "$r = Select-PrometheusLlamafileArgs -Tokens @('--server','--nobrowser','--NoBrowser=1','--nobrowserx'); "
             "'kept:' + ($r.Kept -join ' '); 'dropped:' + ($r.Dropped -join ' ')")
    assert "kept:--server --nobrowserx" in r.stdout, r.stdout + r.stderr
    assert "dropped:--nobrowser --NoBrowser=1" in r.stdout


def _fake_llamafile(root: Path, record: Path) -> None:
    """A stand-in model that records its arguments; it fails like 0.10.7 on --nobrowser."""
    f = root / "models/low/fake.llamafile"
    f.write_text("#!/bin/sh\n"
                 f"echo \"$@\" > '{record}'\n"
                 "for a in \"$@\"; do\n"
                 "  if [ \"$a\" = --nobrowser ]; then echo 'error: invalid argument: --nobrowser' >&2; exit 1; fi\n"
                 "done\n"
                 "exit 1\n")
    f.chmod(0o755)


def test_shell_launcher_drops_nobrowser_and_reports_stderr_line(tmp_path):
    root = drive(tmp_path)
    shutil.copytree(REPO / "config", root / "config")
    conf = root / "config/prometheus.conf"
    conf.write_text(conf.read_text().replace("LLAMAFILE_ARGS=--server\n",
                                             "LLAMAFILE_ARGS=--server --nobrowser\n"))
    record = tmp_path / "args.txt"
    _fake_llamafile(root, record)
    r = bash(f"set -uo pipefail; . '{root}/scripts/lib/prometheus.sh'; prometheus_init; "
             "prometheus_start_llamafile low; cat \"${RUN_DIR}/ai-tier.json\"",
             {"PROMETHEUS_ROOT": str(root), "PROMETHEUS_VRAM_GB": "0", "PROMETHEUS_FORCE_GPU": "0",
              "HEALTH_TIMEOUT_SEC": "2"})
    out = r.stdout + r.stderr
    args = record.read_text().split() if record.exists() else []
    assert "--server" in args and "--nobrowser" not in args, (args, out)
    assert "[WARN] LLAMAFILE_ARGS: dropping --nobrowser" in out, out


def test_shell_error_line_prefers_err_file(tmp_path):
    (tmp_path / "llamafile.log").write_text("from log\n")
    (tmp_path / "llamafile.log.err").write_text("\n\nerror: invalid argument: --nobrowser\nx\n")
    r = bash(f". '{REPO}/scripts/lib/prometheus.sh'; "
             f"prometheus_llamafile_error_line '{tmp_path}/llamafile.log'")
    assert r.stdout.strip() == "error: invalid argument: --nobrowser"
    (tmp_path / "llamafile.log.err").unlink()
    r = bash(f". '{REPO}/scripts/lib/prometheus.sh'; "
             f"prometheus_llamafile_error_line '{tmp_path}/llamafile.log'")
    assert r.stdout.strip() == "from log"


def test_shell_tier_fallback_message_includes_stderr_line(tmp_path):
    root = drive(tmp_path)
    shutil.copytree(REPO / "config", root / "config")
    for tier in ("low", "mid"):
        f = root / f"models/{tier}/fake.llamafile"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("#!/bin/sh\necho 'error: invalid argument: --nobrowser' >&2\nexit 1\n")
        f.chmod(0o755)
    r = bash(f"set -uo pipefail; . '{root}/scripts/lib/prometheus.sh'; prometheus_init; "
             "prometheus_start_llamafile mid",
             {"PROMETHEUS_ROOT": str(root), "PROMETHEUS_VRAM_GB": "0", "PROMETHEUS_FORCE_GPU": "0",
              "HEALTH_TIMEOUT_SEC": "2"})
    state = (root / "run/ai-tier.json").read_text()
    assert "mid tier failed to load (llamafile: error: invalid argument: --nobrowser), fell back to low" in state, state
    assert "low tier failed to load (llamafile: error: invalid argument: --nobrowser)" in state, state


@needs_pwsh
def test_powershell_error_line_and_suffix(tmp_path):
    (tmp_path / "llamafile.log.err").write_text("\nerror: invalid argument: --nobrowser\n")
    r = pwsh(f". '{REPO}/scripts/lib/prometheus.ps1'; $script:LOG_DIR = '{tmp_path}'; "
             "'line:' + (Get-PrometheusLlamafileErrorLine -LogFile (Join-Path $script:LOG_DIR 'llamafile.log')); "
             "'suffix:' + (Get-PrometheusLlamafileErrorSuffix)")
    assert "line:error: invalid argument: --nobrowser" in r.stdout, r.stdout + r.stderr
    assert "suffix: (llamafile: error: invalid argument: --nobrowser)" in r.stdout


@needs_pwsh
def test_powershell_launcher_code_uses_filtered_args_and_suffix():
    src = (REPO / "scripts/lib/prometheus.ps1").read_text(encoding="utf-8")
    assert "$filtered = Select-PrometheusLlamafileArgs -Tokens $argTokens" in src
    assert src.count("$(Get-PrometheusLlamafileErrorSuffix)") == 2


# ---- 3. CoS #35 nits -----------------------------------------------------------------------
def test_ensure_config_skipped_exits_3(tmp_path, monkeypatch):
    root = drive(tmp_path)

    def link(*a, **k):
        raise OSError(errno.EACCES, "denied")
    monkeypatch.setattr(deployguard.os, "link", link)
    assert deployguard.main(["ensure-config", str(root)]) == 3


def test_shell_missing_module_exit_1_runs_ln_fallback(tmp_path):
    root = drive(tmp_path)
    fake = tmp_path / "fakepy"
    fake.write_text("#!/bin/sh\necho \"python3: No module named 'prometheus_index'\" >&2\nexit 1\n")
    fake.chmod(0o755)
    r = bash(f"set -euo pipefail; . '{root}/scripts/lib/prometheus.sh'; prometheus_init",
             {"PROMETHEUS_ROOT": str(root), "PROMETHEUS_PYTHON": str(fake)})
    out = r.stdout + r.stderr
    assert "ensure-config exited 1; trying hard links instead" in out, out
    for name in deployguard.CONFIG_FILES:
        assert (root / "config" / name).is_file(), name


def test_shell_skipped_exit_3_does_not_retry_with_ln(tmp_path):
    root = drive(tmp_path)
    fake = tmp_path / "fakepy"
    fake.write_text("#!/bin/sh\necho 'config/prometheus.conf is missing and was not created: x; nothing was overwritten'\nexit 3\n")
    fake.chmod(0o755)
    r = bash(f"set -uo pipefail; . '{root}/scripts/lib/prometheus.sh'; prometheus_restore_missing_configs; "
             "printf '%s\\n' \"${PROMETHEUS_PENDING_LOG[@]}\"",
             {"PROMETHEUS_ROOT": str(root), "PROMETHEUS_PYTHON": str(fake)})
    out = r.stdout + r.stderr
    assert "trying hard links" not in out, out
    assert not (root / "config/prometheus.conf").exists()


def test_shell_no_default_is_warn(tmp_path):
    root = drive(tmp_path)
    shutil.rmtree(root / "scripts/defaults")
    fake = tmp_path / "fakepy"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    r = bash(f"set -uo pipefail; . '{root}/scripts/lib/prometheus.sh'; prometheus_init",
             {"PROMETHEUS_ROOT": str(root), "PROMETHEUS_PYTHON": str(fake)})
    assert "[WARN] config/prometheus.conf is missing and there is no default" in r.stdout + r.stderr


@needs_pwsh
def test_powershell_no_default_and_could_not_create_are_warn(tmp_path):
    root = drive(tmp_path)
    shutil.rmtree(root / "scripts/defaults")
    r = pwsh(f". '{root}/scripts/lib/prometheus.ps1'; $script:PROMETHEUS_ROOT = '{root}'; "
             "Restore-PrometheusMissingConfigs; Write-PrometheusPendingLog")
    assert "[WARN] config\\prometheus.conf is missing and there is no default" in r.stdout + r.stderr, r.stdout + r.stderr

    root2 = drive(tmp_path, "drive2")
    r = pwsh(f". '{root2}/scripts/lib/prometheus.ps1'; $script:PROMETHEUS_ROOT = '{root2}'; "
             "function Copy-Item { throw 'copy failed' }; "
             "Restore-PrometheusMissingConfigs; Write-PrometheusPendingLog")
    assert "[WARN] config\\prometheus.conf is missing and could not be created: copy failed" in r.stdout + r.stderr, r.stdout + r.stderr


def test_gpu_flag_list_has_no_dash_c():
    for f in ("scripts/lib/prometheus.ps1", "scripts/lib/prometheus.sh"):
        src = (REPO / f).read_text(encoding="utf-8")
        assert '"-c"' not in src and "|-c|" not in src, f
    r = bash(f". '{REPO}/scripts/lib/prometheus.sh'; "
             "prometheus_gpu_offload_decision auto 1 --server -c; echo rc=$?")
    assert r.stdout.split() == ["-ngl", "999", "rc=0"]


def test_clone_exits_nonzero_when_configs_skipped(tmp_path, monkeypatch, capsys):
    pytest.importorskip("libzim")
    from test_clone import Pair
    pair = Pair(tmp_path)
    j, i = pair.j.root, pair.i.root
    monkeypatch.setattr(cli, "find_root", lambda *a, **k: j)
    monkeypatch.setattr(cli, "load_settings", lambda root: pair.j.settings)
    # the source drive carries the repo defaults, so the missing target configs have a seed
    shutil.copytree(REPO / "scripts/defaults", j / "scripts" / "defaults")

    def link(*a, **k):
        raise OSError(errno.EACCES, "denied")
    monkeypatch.setattr(deployguard.os, "link", link)
    code = cli.main(["clone", "--to", str(i), "--headroom-gb", "0"])
    out = capsys.readouterr().out
    assert code == 1, out
    assert "config: not created on the target:" in out, out


# ---- tier-aware llamafile health wait ------------------------------------------------------
TIMEOUT_CASES = [
    # tier, env, expected
    ("high", {}, "180"),
    ("mid", {}, "45"),
    ("low", {}, "45"),
    ("high", {"LLAMAFILE_HEALTH_TIMEOUT": "90"}, "90"),
    ("mid", {"LLAMAFILE_HEALTH_TIMEOUT": "90"}, "90"),
    ("high", {"LLAMAFILE_HEALTH_TIMEOUT": "90", "LLAMAFILE_HEALTH_TIMEOUT_HIGH": "240"}, "240"),
    ("mid", {"LLAMAFILE_HEALTH_TIMEOUT_HIGH": "240"}, "45"),
    ("high", {"LLAMAFILE_HEALTH_TIMEOUT": "abc"}, "180"),
    ("high", {"LLAMAFILE_HEALTH_TIMEOUT": "0"}, "180"),
]


@pytest.mark.parametrize("tier,env,expect", TIMEOUT_CASES)
def test_shell_llamafile_health_timeout(tier, env, expect):
    r = bash(f". '{REPO}/scripts/lib/prometheus.sh'; HEALTH_TIMEOUT_SEC=45; "
             f"prometheus_llamafile_health_timeout {tier}", env)
    assert r.stdout.strip().splitlines()[-1] == expect, r.stdout + r.stderr


@needs_pwsh
@pytest.mark.parametrize("tier,env,expect", TIMEOUT_CASES)
def test_powershell_llamafile_health_timeout(tier, env, expect):
    sets = "; ".join(f"$script:{k} = '{v}'" for k, v in env.items())
    r = pwsh(f". '{REPO}/scripts/lib/prometheus.ps1'; $script:HEALTH_TIMEOUT_SEC = '45'; {sets}; "
             f"Get-PrometheusLlamafileHealthTimeout -Tier {tier}")
    assert r.stdout.strip().splitlines()[-1] == expect, r.stdout + r.stderr


def _slow_model(root: Path, tier: str, delay: int, die: bool = False) -> None:
    f = root / f"models/{tier}/fake.llamafile"
    f.parent.mkdir(parents=True, exist_ok=True)
    if die:
        f.write_text("#!/bin/sh\necho 'error: model crashed' >&2\nexit 1\n")
    else:
        # stays alive without answering HTTP, like a model that is still loading
        f.write_text(f"#!/bin/sh\nsleep {delay}\n")
    f.chmod(0o755)


def test_shell_high_tier_still_loading_is_left_running(tmp_path):
    root = drive(tmp_path)
    shutil.copytree(REPO / "config", root / "config")
    _slow_model(root, "high", 30)
    r = bash(f"set -uo pipefail; . '{root}/scripts/lib/prometheus.sh'; prometheus_init; "
             "prometheus_start_llamafile high; cat \"${RUN_DIR}/ai-tier.json\"; "
             "pid=$(cat \"${LLAMAFILE_PID_FILE}\"); kill -0 \"$pid\" && echo ALIVE; kill \"$pid\"",
             {"PROMETHEUS_ROOT": str(root), "LLAMAFILE_HEALTH_TIMEOUT_HIGH": "1"})
    out = r.stdout + r.stderr
    assert "within 1s" in out, out
    assert "model still loading" in out and "ALIVE" in out, out


def test_shell_dead_model_falls_back_with_err_line(tmp_path):
    root = drive(tmp_path)
    shutil.copytree(REPO / "config", root / "config")
    _slow_model(root, "high", 0, die=True)
    _slow_model(root, "mid", 0, die=True)
    r = bash(f"set -uo pipefail; . '{root}/scripts/lib/prometheus.sh'; prometheus_init; "
             "prometheus_start_llamafile high; cat \"${RUN_DIR}/ai-tier.json\"",
             {"PROMETHEUS_ROOT": str(root), "LLAMAFILE_HEALTH_TIMEOUT": "60"})
    state = (root / "run/ai-tier.json").read_text()
    assert "high tier failed to load (llamafile: error: model crashed), fell back to mid" in state, state


def test_error_line_reads_err_file_when_log_is_empty(tmp_path):
    (tmp_path / "llamafile.log").write_text("")          # 0.10.7 on Windows: stdout log is empty
    (tmp_path / "llamafile.log.err").write_text("error: invalid argument: --nobrowser\n")
    r = bash(f". '{REPO}/scripts/lib/prometheus.sh'; "
             f"prometheus_llamafile_error_line '{tmp_path}/llamafile.log'")
    assert r.stdout.strip() == "error: invalid argument: --nobrowser"




# ---- /health refreshes "model still loading" ------------------------------------------------
def _rag_with_tier(tmp_path, reason):
    import json
    from prometheus_index import rag
    tier_file = tmp_path / "ai-tier.json"
    tier_file.write_text(json.dumps({"tier": "high", "tier_reason": reason}), encoding="utf-8")
    r = rag.Rag([], None, store=None, tier_state_files=[tier_file])
    return r, tier_file


def test_health_refreshes_still_loading_reason_when_up(tmp_path, monkeypatch):
    import json
    r, tier_file = _rag_with_tier(tmp_path, "auto: x; model still loading")
    monkeypatch.setattr(r, "llm_state", lambda: "up")
    info = r.info()
    assert info["llm_state"] == "up"
    assert "model still loading" not in info["tier_reason"]
    assert "model ready" in info["tier_reason"]
    assert "model ready" in json.loads(tier_file.read_text())["tier_reason"]


def test_health_keeps_still_loading_reason_while_loading(tmp_path, monkeypatch):
    r, tier_file = _rag_with_tier(tmp_path, "auto: x; model still loading")
    monkeypatch.setattr(r, "llm_state", lambda: "loading")
    assert r.info()["tier_reason"] == "auto: x; model still loading"
    assert "model still loading" in tier_file.read_text()
