"""BAC-260: the README stays in step with the code (links resolve, every prom.ps1 verb is documented)."""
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


PROM = REPO / "scripts" / "prom.ps1"


@pytest.mark.skipif(not PROM.is_file(), reason="scripts/prom.ps1 not on this branch")
def test_every_prom_verb_is_in_the_readme():
    src = PROM.read_text(encoding="utf-8")
    verbs = set(re.findall(r"'([a-z][a-z-]+)'", src.split("# ---- dispatch")[1]))
    verbs -= {"help"}
    missing = [v for v in sorted(verbs) if not re.search(rf"prom(\.ps1)? {re.escape(v)}\b", README)
               and f"`{v}`" not in README and f"prom {v}" not in README]
    assert missing == []
    for sub in ("start", "stop", "status"):
        assert f"prom kiwix {sub}" in README and f"prom ai {sub}" in README
