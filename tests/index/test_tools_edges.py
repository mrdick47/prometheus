"""Data-loss edges of the .prev/.damaged swap (CoS round 2 on #26): with no current copy a lone .prev
is the only copy and must survive; a failed rename must not cost the older verified slot copy;
`tools status` shows a .damaged slot."""
import shutil
from pathlib import Path

import pytest

from prometheus_index import tools

from test_tools import Kit, _seeded_with_prev, kit, run   # noqa: F401  (kit is a fixture)


def exe(drive, suffix=""):
    return drive / f"apps/tesseract{suffix}/tesseract.exe"


def _two_versions(kit, tmp_path):
    """current 5.5 and .prev 5.4, both verified."""
    k, drive = _seeded_with_prev(kit, tmp_path)
    assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0
    assert exe(drive).read_bytes() == b"TESS 5.5.1.20260101" and exe(drive, ".prev").read_bytes() == b"TESS 5.4.0.20240606"
    return k, drive


def _pin_newer(k, drive, tmp_path):
    """The manifest now pins tesseract 5.6, so the verified 5.5 current copy is due an update."""
    k3 = Kit(tmp_path / "k3", tess_version="5.6.0.20270101")
    k.man["tools"]["tesseract"] = k3.man["tools"]["tesseract"]
    k3.stock(drive, only=["tesseract"])


# -- edge 1: no current copy -----------------------------------------------------------------
def test_a_lone_prev_survives_a_reinstall_when_the_current_copy_is_missing(kit, tmp_path):
    k, drive = _two_versions(kit, tmp_path)
    shutil.rmtree(drive / "apps/tesseract")                      # current gone, .prev is the only copy
    assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0
    assert tools.tool_state(drive, k.man, "tesseract", verify=True)["state"] == "ok"
    assert exe(drive).read_bytes() == b"TESS 5.5.1.20260101"
    assert exe(drive, ".prev").read_bytes() == b"TESS 5.4.0.20240606"        # used to be deleted
    assert not (drive / "apps/tesseract.damaged").exists()


def test_a_lone_prev_survives_a_failed_install_with_no_current_copy(kit, tmp_path, monkeypatch):
    k, drive = _two_versions(kit, tmp_path)
    shutil.rmtree(drive / "apps/tesseract")
    orig = tools._rename

    def staged_fails(a, b, tries=20):
        if Path(a).parent.name == "_staging":
            raise tools.ToolError("cannot rename: a program from it is running")
        return orig(a, b, tries)
    monkeypatch.setattr(tools, "_rename", staged_fails)
    with pytest.raises(tools.ToolError, match="running"):
        tools.update(drive, k.man, ["tesseract"], "apply", True, True)
    assert exe(drive, ".prev").read_bytes() == b"TESS 5.4.0.20240606"        # the only copy is still there


# -- edge 2: the staged rename fails -------------------------------------------------------------
@pytest.mark.parametrize("damage_current", [False, True])
def test_a_failed_staged_rename_keeps_the_older_slot_copy_and_the_current_copy(kit, tmp_path, monkeypatch, damage_current):
    k, drive = _two_versions(kit, tmp_path)
    if not damage_current:
        _pin_newer(k, drive, tmp_path)                           # a healthy current copy: the slot is .prev
    if damage_current:
        exe(drive).write_bytes(b"BITROT")                        # current does not verify: slot is .damaged
        (drive / "apps/tesseract.damaged").mkdir()
        (drive / "apps/tesseract.damaged/marker.txt").write_text("older damaged copy")
    orig = tools._rename

    def staged_fails(a, b, tries=20):
        if Path(a).parent.name == "_staging":
            raise tools.ToolError("cannot rename: a program from it is running")
        return orig(a, b, tries)
    monkeypatch.setattr(tools, "_rename", staged_fails)
    with pytest.raises(tools.ToolError, match="running"):
        tools.update(drive, k.man, ["tesseract"], "apply", True, True)
    assert exe(drive).read_bytes() == (b"BITROT" if damage_current else b"TESS 5.5.1.20260101")   # current back
    assert exe(drive, ".prev").read_bytes() == b"TESS 5.4.0.20240606"        # the verified .prev kept (was lost)
    if damage_current:
        assert (drive / "apps/tesseract.damaged/marker.txt").read_text() == "older damaged copy"
    assert not list((drive / "apps").glob("tesseract*.old"))                 # nothing left aside


def test_the_older_slot_copy_is_deleted_only_after_the_swap_worked(kit, tmp_path):
    k, drive = _two_versions(kit, tmp_path)
    (drive / "apps/tesseract/.torch-tool.json").unlink()         # current is "unmanaged": the slot is .damaged
    (drive / "apps/tesseract.damaged").mkdir()
    (drive / "apps/tesseract.damaged/old.txt").write_text("older")
    assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0
    assert not (drive / "apps/tesseract.damaged/old.txt").exists()           # replaced by the newest
    assert (drive / "apps/tesseract.damaged").is_dir()
    assert not list((drive / "apps").glob("tesseract*.old"))


def test_a_crash_that_left_the_slot_aside_is_recovered_by_the_next_swap(kit, tmp_path):
    k, drive = _two_versions(kit, tmp_path)
    _pin_newer(k, drive, tmp_path)
    shutil.move(drive / "apps/tesseract.prev", drive / "apps/tesseract.prev.old")   # as if killed mid-swap
    assert not (drive / "apps/tesseract.prev").exists()
    assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0
    assert not list((drive / "apps").glob("tesseract*.old"))     # recovered, then replaced; never left behind
    assert exe(drive, ".prev").read_bytes() == b"TESS 5.5.1.20260101"       # the 5.5 that was current



def test_auto_revert_after_a_verify_failure_keeps_the_older_prev(kit, tmp_path, monkeypatch):
    """swap_in used to delete <slot>.old right after the renames, before apply verifies.
    A verify failure plus auto-revert then lost the older .prev (CoS round 3 on #29)."""
    k, drive = _two_versions(kit, tmp_path)
    _pin_newer(k, drive, tmp_path)                               # healthy 5.5 current: the slot is .prev
    orig = tools.swap_in

    def swap_then_damage(drive_, man_, tool, staged):
        orig(drive_, man_, tool, staged)
        exe(drive_).write_bytes(b"BITROT-NEW")                   # the new copy fails its check
        # the older copy must still be aside until verify succeeds
        assert exe(drive_, ".prev.old").read_bytes() == b"TESS 5.4.0.20240606"

    monkeypatch.setattr(tools, "swap_in", swap_then_damage)
    with pytest.raises(tools.ToolError, match="reverted"):
        tools.update(drive, k.man, ["tesseract"], "apply", True, True)
    assert exe(drive).read_bytes() == b"TESS 5.5.1.20260101"     # previous current restored
    assert exe(drive, ".prev").read_bytes() == b"TESS 5.4.0.20240606"  # used to be lost
    assert not list((drive / "apps").glob("tesseract*.old"))
    assert not (drive / "apps/tesseract.failed").exists()


# -- status shows .damaged ----------------------------------------------------------------------------
def test_status_shows_a_damaged_slot(kit, tmp_path, capsys):
    k, drive = _two_versions(kit, tmp_path)
    exe(drive).write_bytes(b"BITROT")
    assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0     # current -> .damaged
    capsys.readouterr()
    tools.status(drive, k.man, ["tesseract"], False)
    out = capsys.readouterr().out
    assert "damaged" in out.splitlines()[1]                                       # a column header
    row = next(ln for ln in out.splitlines() if ln.strip().startswith("tesseract"))
    assert row.split()[-1] != "-"                                                 # the slot's version or "yes"
    assert "tesseract.damaged holds a copy that did not verify" in out
    shutil.rmtree(drive / "apps/tesseract.damaged")
    tools.status(drive, k.man, ["tesseract"], False)
    out2 = capsys.readouterr().out
    assert "tesseract.damaged holds" not in out2


def test_only_a_leftover_aside_is_recovered_not_deleted_when_dest_and_prev_are_missing(kit, tmp_path):
    """dest and .prev both missing, only <slot>.old remains: the early path in swap_in used to
    skip _recover_aside, and a successful verify then had _commit_swap delete the only previous
    copy. Recover it onto .prev; leftover asides on both slots are cleared after verify."""
    k, drive = _two_versions(kit, tmp_path)
    shutil.rmtree(drive / "apps/tesseract")
    shutil.move(drive / "apps/tesseract.prev", drive / "apps/tesseract.prev.old")
    (drive / "apps/tesseract.damaged.old").mkdir()
    (drive / "apps/tesseract.damaged.old/stale.txt").write_text("leftover")
    assert not (drive / "apps/tesseract").exists() and not (drive / "apps/tesseract.prev").exists()
    assert exe(drive, ".prev.old").read_bytes() == b"TESS 5.4.0.20240606"
    assert tools.update(drive, k.man, ["tesseract"], "apply", True, True) == 0
    assert tools.tool_state(drive, k.man, "tesseract", verify=True)["state"] == "ok"
    assert exe(drive).read_bytes() == b"TESS 5.5.1.20260101"
    assert exe(drive, ".prev").read_bytes() == b"TESS 5.4.0.20240606"        # used to be deleted
    assert not list((drive / "apps").glob("tesseract*.old"))
