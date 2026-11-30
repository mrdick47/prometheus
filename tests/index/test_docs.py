"""BAC-260: the README stays in step with the code (links resolve, every torch.ps1 verb is documented)."""
import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
README = (REPO / "README.md").read_text(encoding="utf-8")


def slug(title: str) -> str:
    s = title.strip().lower()
    s = re.sub(r"[^\w\- ]", "", s)
    return s.replace(" ", "-")


def test_readme_anchor_links_resolve():
    anchors = {slug(h) for h in re.findall(r"^#{1,6} (.+)$", README, flags=re.M)}
    links = re.findall(r"\]\(#([^)]+)\)", README)
    assert links
    assert sorted(set(links) - anchors) == []


def test_readme_relative_file_links_exist():
    for target in re.findall(r"\]\((?!https?:|#)([^)#]+)", README):
        assert (REPO / target).exists(), target


def test_readme_documents_ports_and_contributing_rule():
    for needle in ("8080", "8081", "8082", "CONTRIBUTING.md", "headroom_gb", "layout=standalone",
                   "New-NetFirewallRule", "kiwix-desktop", "/search?books.name="):
        assert needle in README, needle
    assert "README" in (REPO / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "README.md updated" in (REPO / ".github" / "pull_request_template.md").read_text(encoding="utf-8")


TORCH = REPO / "scripts" / "torch.ps1"


@pytest.mark.skipif(not TORCH.is_file(), reason="scripts/torch.ps1 not on this branch")
def test_every_torch_verb_is_in_the_readme():
    src = TORCH.read_text(encoding="utf-8")
    verbs = set(re.findall(r"'([a-z][a-z-]+)'", src.split("# ---- dispatch")[1]))
    verbs -= {"help"}
    missing = [v for v in sorted(verbs) if not re.search(rf"torch(\.ps1)? {re.escape(v)}\b", README)
               and f"`{v}`" not in README and f"torch {v}" not in README]
    assert missing == []
    for sub in ("start", "stop", "status"):
        assert f"torch kiwix {sub}" in README and f"torch ai {sub}" in README


def test_front_door_is_torch_only():
    """prom -> torch rename (2026-11-30): one front door; no stray old name except the rename note."""
    import subprocess
    scripts = REPO / "scripts"
    assert (scripts / "torch.ps1").is_file() and (scripts / "torch.cmd").is_file() and (scripts / "torch-chain.ps1").is_file()
    assert not [p.name for p in scripts.iterdir() if p.name.startswith("prom") and not p.name.startswith("prometheus")]
    assert '"%~dp0torch.ps1"' in (scripts / "torch.cmd").read_text(encoding="utf-8")
    assert "Join-Path $ScriptDir 'torch-chain.ps1'" in (scripts / "torch.ps1").read_text(encoding="utf-8")
    files = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True).stdout.split()
    if not files:   # not a git checkout (e.g. an exported tree): scan the usual places
        files = [str(p.relative_to(REPO)) for d in ("scripts", "docs", "config", "tests", ".github")
                 for p in (REPO / d).rglob("*") if p.is_file()] + ["README.md", "CONTRIBUTING.md"]
    old = re.compile(r"\bprom\b|prom\.ps1|prom\.cmd|prom-chain|\\prom\b")
    allowed = {"tests/index/test_deploy_guard.py", "tests/index/test_docs.py"}   # name the old files on purpose
    hits = []
    for f in files:
        p = REPO / f
        if f in allowed or not p.is_file() or p.suffix in (".zim", ".png", ".jpg", ".zip"):
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if old.search(line) and not (f == "README.md" and "front door was called `prom`" in line):
                hits.append(f"{f}:{n}: {line.strip()}")
    assert hits == []


def test_readme_documents_seeding_and_tool_updates():
    for anchor in ("## Setup", "### Setup / seeding a drive", "### Keeping tools updated"):
        assert anchor in README
    for phrase in ("torch seed", "torch tools fetch", "torch tools update --check", "torch tools update --plan",
                   "torch tools rollback", "torch tools carry", "torch tools compare-venv", "apps\\_offline",
                   "apps\\_staging", ".prev", "-SeedTarget", "-NoTools", "go stale", "y/N",
                   "devtools/make_tools_manifest.py", "with a warning"):
        assert phrase in README, phrase
    man = json.loads((REPO / "scripts/prometheus_index/tools-manifest.json").read_text(encoding="utf-8"))
    for t in man["tools"].values():
        assert t["version"] in README, t["version"]       # the table shows the pinned versions
