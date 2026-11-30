"""BAC-260 / CoS review: deploys copy scripts/ only and never weaken the drive's clone.conf."""
import re
from pathlib import Path

from prometheus_index import clone as clonemod
from prometheus_index import deployguard as g

REPO = Path(__file__).resolve().parents[2]
CONF = REPO / "config" / "clone.conf"

# J:\config\clone.conf as deployed on POSEIDON (read-only copy, 2026-11-30). Byte-exact: the
# hash is checked below, so this file can only change together with the drive.
DEPLOYED_FILE = Path(__file__).parent / "fixtures" / "J-clone.conf.deployed-20261130"
DEPLOYED_SHA256 = "8775f75a261197ee2e36e61ef0cfe2505fb066feb42a0c4f0775aa305a8fda31"
DEPLOYED = {"layout": "standalone", "budget_gb": 0.0, "headroom_gb": 25.0, "n_sources": 38,
            "first": "wikipedia_en_medicine_maxi", "last": "superuser.com_en_all"}
# Phase 2 (Rick, 2026-11-30): these five are added after the deployed 38, in this order.
# Exact source ids, i.e. config.source_id() of the ZIM names on I:\library.
PHASE2 = ["mdwiki_en_all", "wiktionary_en_all_nopic", "wikipedia_en_all_maxi",
          "stackoverflow.com_en_all", "survivorlibrary.com_en_all"]
PHASE2_ZIMS = ["mdwiki_en_all_2025-11.zim", "wiktionary_en_all_nopic_2026-11.zim",
               "wikipedia_en_all_maxi_2026-08.zim", "stackoverflow.com_en_all_2026-07.zim",
               "survivorlibrary.com_en_all_2026-09.zim"]


def test_deployed_fixture_is_the_drive_file():
    import hashlib
    assert hashlib.sha256(DEPLOYED_FILE.read_bytes()).hexdigest() == DEPLOYED_SHA256
    c = g.read_clone(DEPLOYED_FILE.read_text(encoding="utf-8"))
    assert (c["layout"], c["budget_gb"], c["headroom_gb"], len(c["sources"])) == (
        DEPLOYED["layout"], DEPLOYED["budget_gb"], DEPLOYED["headroom_gb"], DEPLOYED["n_sources"])
    assert c["sources"][0] == DEPLOYED["first"] and c["sources"][-1] == DEPLOYED["last"]


def test_repo_clone_conf_is_the_deployed_preset_plus_phase2():
    from prometheus_index.config import source_id
    assert [source_id(z) for z in PHASE2_ZIMS] == PHASE2
    d = g.read_clone(DEPLOYED_FILE.read_text(encoding="utf-8"))
    c = g.read_clone(CONF.read_text(encoding="utf-8"))
    assert c["layout"] == "standalone" and c["budget_gb"] == 0.0
    assert c["headroom_gb"] >= 25 and c["headroom_gb"] == DEPLOYED["headroom_gb"]
    assert c["sources"] == d["sources"] + PHASE2 and len(set(c["sources"])) == 43
    assert "gutenberg_en_all" not in c["sources"]
    assert re.search(r"(?m)^#.*gutenberg_en_all stays on J:\\ only", CONF.read_text(encoding="utf-8"))
    # the guard accepts the change it is meant to carry ...
    assert g.clone_conf_weakens(DEPLOYED_FILE.read_text(encoding="utf-8"),
                                CONF.read_text(encoding="utf-8")) == []
    assert g.main(["clone-conf", str(DEPLOYED_FILE), str(CONF)]) == 0
    # ... and the indexer reads the same values
    p = clonemod.load_preset(REPO / "nonexistent-target", REPO)
    assert (p.layout, p.budget_gb, p.headroom_gb, p.sources) == ("standalone", 0.0, 25.0, c["sources"])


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


def test_guard_accepts_added_sources():
    for cand in (BASE.replace("a, b", "a, b, c"), BASE.replace("a, b", "c, b, a, d"),
                 BASE.replace("headroom_gb=25", "headroom_gb=40"), BASE):
        assert g.clone_conf_weakens(BASE, cand) == [], cand


def test_guard_refuses_removed_sources(tmp_path):
    assert g.clone_conf_weakens(BASE, BASE.replace("a, b", "a")) == ["would remove sources: b"]
    assert g.clone_conf_weakens(BASE, BASE.replace("a, b", "a, c")) == ["would remove sources: b"]
    assert g.clone_conf_weakens(BASE, BASE.replace("a, b", "a*")) == ["would remove sources: a, b"]
    # deployed "all" (empty list) narrowed to a list is a removal too
    allc = BASE.replace("a, b", "")
    assert g.clone_conf_weakens(allc, BASE) == ["sources would narrow from all to 2 listed"]
    assert g.clone_conf_weakens(allc, allc) == []
    d, c = tmp_path / "d.conf", tmp_path / "c.conf"
    d.write_text(BASE); c.write_text(BASE.replace("a, b", "b"))
    assert g.main(["clone-conf", str(d), str(c)]) == 1
    # the Phase 2 file without one of the deployed 38 is refused even though it adds five
    text = CONF.read_text(encoding="utf-8").replace("ifixit_en_all, ", "")
    assert g.clone_conf_weakens(DEPLOYED_FILE.read_text(encoding="utf-8"), text) == [
        "would remove sources: ifixit_en_all"]


def test_guard_refuses_a_missing_or_empty_sources_line(tmp_path):
    """A candidate that drops sources= (or empties it) would clone every source: refused."""
    dropped = BASE.replace("sources=a, b\n", "")
    assert g.clone_conf_weakens(BASE, dropped) == [
        "the sources= line is missing (the deployed file lists 2; a missing line would clone every source)"]
    assert g.clone_conf_weakens(BASE, BASE.replace("a, b", "")) == [
        "sources= is empty (the deployed file lists 2; empty would clone every source)"]
    d, c = tmp_path / "d.conf", tmp_path / "c.conf"
    d.write_text(DEPLOYED_FILE.read_text(encoding="utf-8"))
    c.write_text("\n".join(l for l in CONF.read_text(encoding="utf-8").splitlines()
                           if not l.startswith("sources=")) + "\n")
    assert g.main(["clone-conf", str(d), str(c)]) == 1
    # a deployed file that never had a list ("all") is unaffected
    assert g.clone_conf_weakens(dropped, dropped) == []


def test_guard_refuses_lower_headroom(tmp_path):
    assert g.clone_conf_weakens(BASE, BASE.replace("headroom_gb=25", "headroom_gb=10")) == [
        "headroom_gb would drop from 25 to 10"]
    # a missing key falls back to the indexer default (10): also a drop
    assert g.clone_conf_weakens(BASE, BASE.replace("headroom_gb=25\n", "")) == [
        "headroom_gb would drop from 25 to 10"]
    d, c = tmp_path / "d.conf", tmp_path / "c.conf"
    d.write_text(BASE); c.write_text(BASE.replace("25", "5"))
    assert g.main(["clone-conf", str(d), str(c)]) == 1
    assert g.main(["clone-conf", str(d), str(d)]) == 0


def test_guard_refuses_changed_layout():
    assert g.clone_conf_weakens(BASE, BASE.replace("standalone", "shared")) == [
        "layout would change from standalone to shared"]
    assert g.clone_conf_weakens(BASE, BASE.replace("layout=standalone\n", "")) == [
        "layout would change from standalone to auto"]


def test_guard_refuses_higher_budget():
    assert g.clone_conf_weakens(BASE, BASE.replace("budget_gb=0", "budget_gb=500")) == [
        "budget_gb would change from 0 to 500"]
    capped = BASE.replace("budget_gb=0", "budget_gb=100")
    assert g.clone_conf_weakens(capped, capped.replace("100", "150")) == [
        "budget_gb would change from 100 to 150"]
    assert g.clone_conf_weakens(capped, capped.replace("100", "80")) == []


def test_guard_reports_every_reason_at_once():
    # the old repo default (auto, headroom 10, all sources) is refused three times
    old = "[clone]\nsources=\nlayout=auto\nbudget_gb=0\nheadroom_gb=10\n"
    assert len(g.clone_conf_weakens(CONF.read_text(encoding="utf-8"), old)) == 3
    worst = "[clone]\nsources=a\nlayout=shared\nbudget_gb=9\nheadroom_gb=1\n"
    assert len(g.clone_conf_weakens(BASE, worst)) == 4


def test_readme_deploy_section_keeps_config_out():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    sec = readme.split("## Deploying changes to POSEIDON", 1)[1].split("\n## ", 1)[0]
    assert "scripts\\" in sec and "never" in sec.lower() and "config" in sec
    assert "deployguard" in sec
    assert re.search(r"-HeadroomGB.*separate|separate.*-HeadroomGB", readme, flags=re.S)
