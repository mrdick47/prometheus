"""BAC-260 / CoS review: deploys copy scripts/ only and never weaken the drive's clone.conf."""
import re
from pathlib import Path

from prometheus_index import clone as clonemod
from prometheus_index import deployguard as g

REPO = Path(__file__).resolve().parents[2]
CONF = REPO / "config" / "clone.conf"

# J:\config\clone.conf as deployed on POSEIDON (read-only check, 2026-11-30, sha256 8775f75a...).
DEPLOYED = {"layout": "standalone", "budget_gb": 0.0, "headroom_gb": 25.0, "n_sources": 38,
            "first": "wikipedia_en_medicine_maxi", "last": "superuser.com_en_all"}


def test_repo_clone_conf_matches_the_deployed_preset():
    c = g.read_clone(CONF.read_text(encoding="utf-8"))
    assert c["layout"] == DEPLOYED["layout"]
    assert c["budget_gb"] == DEPLOYED["budget_gb"]
    assert c["headroom_gb"] >= 25 and c["headroom_gb"] == DEPLOYED["headroom_gb"]
    assert len(c["sources"]) == DEPLOYED["n_sources"] == len(set(c["sources"]))
    assert c["sources"][0] == DEPLOYED["first"] and c["sources"][-1] == DEPLOYED["last"]
    # the indexer reads the same values
    p = clonemod.load_preset(REPO / "nonexistent-target", REPO)
    assert (p.layout, p.budget_gb, p.headroom_gb, len(p.sources)) == ("standalone", 0.0, 25.0, 38)


def test_deploy_set_is_scripts_only():
    assert g.outside_deploy_set(["scripts/torch.ps1", "scripts\\prometheus_index\\rag.py",
                                 "./scripts/torch.cmd"]) == []
    assert g.outside_deploy_set(["config/clone.conf", "config\\index.conf", "README.md",
                                 "scripts/../config/clone.conf", "J:/config/clone.conf"]) == [
        "config/clone.conf", "config\\index.conf", "README.md", "scripts/../config/clone.conf",
        "J:/config/clone.conf"]
    assert g.main(["files", "scripts/torch.ps1"]) == 0
    assert g.main(["files", "scripts/torch.ps1", "config/clone.conf"]) == 1
    assert g.main([]) == 2


def test_files_check_covers_removals_of_renamed_scripts():
    # the prom -> torch rename deletes the old front door from J:\scripts after the backup; the
    # same scripts/-only rule must allow that and still refuse deleting anything outside scripts/
    removed = ["scripts/prom.cmd", "scripts/prom.ps1", "scripts/prom-chain.ps1"]
    assert g.main(["files", *removed]) == 0
    assert all(not (REPO / p).exists() for p in removed)          # really gone from the repo
    assert g.main(["files", "scripts/prom.cmd", "config/prometheus.conf"]) == 1


BASE = "[clone]\nsources=a, b\nlayout=standalone\nbudget_gb=0\nheadroom_gb=25\n"


def test_guard_refuses_weaker_clone_conf(tmp_path):
    ok = [BASE, BASE.replace("headroom_gb=25", "headroom_gb=40"), BASE.replace("a, b", "a, b, c"),
          BASE.replace("a, b", "a")]
    for cand in ok:
        assert g.clone_conf_weakens(BASE, cand) == [], cand
    assert g.clone_conf_weakens(BASE, BASE.replace("headroom_gb=25", "headroom_gb=10")) == [
        "headroom_gb would drop from 25 to 10"]
    # a missing key falls back to the indexer default (10): also a drop
    assert "headroom_gb would drop from 25 to 10" in g.clone_conf_weakens(
        BASE, BASE.replace("headroom_gb=25\n", ""))
    assert g.clone_conf_weakens(BASE, BASE.replace("standalone", "shared")) == [
        "layout would change from standalone to shared"]
    assert g.clone_conf_weakens(BASE, BASE.replace("layout=standalone\n", "")) == [
        "layout would change from standalone to auto"]
    assert g.clone_conf_weakens(BASE, BASE.replace("budget_gb=0", "budget_gb=500")) == [
        "budget_gb would change from 0 to 500"]
    # the old repo default (auto, headroom 10) would have been refused
    old = "[clone]\nsources=\nlayout=auto\nbudget_gb=0\nheadroom_gb=10\n"
    assert len(g.clone_conf_weakens(CONF.read_text(encoding="utf-8"), old)) == 2
    d, c = tmp_path / "d.conf", tmp_path / "c.conf"
    d.write_text(BASE); c.write_text(BASE.replace("25", "5"))
    assert g.main(["clone-conf", str(d), str(c)]) == 1
    assert g.main(["clone-conf", str(d), str(d)]) == 0


def test_readme_deploy_section_keeps_config_out():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    sec = readme.split("## Deploying changes to POSEIDON", 1)[1].split("\n## ", 1)[0]
    assert "scripts\\" in sec and "never" in sec.lower() and "config" in sec
    assert "deployguard" in sec
    assert re.search(r"-HeadroomGB.*separate|separate.*-HeadroomGB", readme, flags=re.S)
