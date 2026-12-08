"""clone.conf `models=`: the clone copies a model (default: the smallest) from the source models\\."""
import json

import pytest
from conftest import Env

from prometheus_index import cli
from prometheus_index import clone as clonemod
from prometheus_index.clone import load_preset, model_units
from prometheus_index.fsutil import sha256_file

MIB = 1 << 20


class Drives:
    def __init__(self, tmp_path):
        self.j = Env(tmp_path / "J").root
        self.i = Env(tmp_path / "I").root
        self.settings = None

    def put(self, rel, size=None, data=None):
        f = self.j / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data if data is not None else (rel.encode() * (size // len(rel) + 1))[:size])
        return f

    def conf(self, models):
        (self.j / "config").mkdir(parents=True, exist_ok=True)
        (self.j / "config" / "clone.conf").write_text(
            f"[clone]\nsources=\nlayout=standalone\nbudget_gb=0\nheadroom_gb=0\nmodels={models}\n")

    def run(self, monkeypatch, capsys, *args):
        monkeypatch.setattr(cli, "find_root", lambda *a, **k: self.j)
        monkeypatch.setattr(cli, "load_settings", lambda root: {})
        code = cli.main(["clone", "--to", str(self.i), "--headroom-gb", "0", *args])
        return code, capsys.readouterr().out

    def on_target(self, rel):
        return (self.i / rel).exists()


@pytest.fixture
def drives(tmp_path):
    return Drives(tmp_path)


def seed_models(d):
    """Embedding model dir (small), a small .llamafile and a bigger .gguf."""
    d.put("models/embed/README.md", data=b"placeholder")
    d.put("models/embed/mini/embed.json", data=b'{"name": "mini"}')
    d.put("models/embed/mini/model.onnx", size=1 * MIB)
    d.put("models/embed/mini/tokenizer.json", size=200 * 1024)
    d.put("models/low/small.llamafile", size=3 * MIB)
    d.put("models/mid/big.gguf", size=6 * MIB)


def test_smallest_embedding_model_picked_with_its_directory(drives, monkeypatch, capsys):
    seed_models(drives)
    code, out = drives.run(monkeypatch, capsys)
    assert code == 0
    assert "models (models=smallest): copy embed/mini" in out
    for rel in ("models/embed/mini/embed.json", "models/embed/mini/model.onnx",
                "models/embed/mini/tokenizer.json"):
        assert sha256_file(drives.i / rel) == sha256_file(drives.j / rel), rel
    assert not drives.on_target("models/low/small.llamafile")
    assert not drives.on_target("models/mid/big.gguf")
    assert not drives.on_target("models/embed/README.md")


def test_smallest_compares_model_file_not_directory_total(drives):
    seed_models(drives)
    drives.put("models/low/tiny.llamafile", size=int(1.1 * MIB))   # between onnx (1 MiB) and dir total
    units = {u.name: u for u in model_units(drives.j)}
    assert set(units) == {"embed/mini", "low/small.llamafile", "mid/big.gguf", "low/tiny.llamafile"}
    assert min(units.values(), key=lambda u: u.size).name == "embed/mini"


def test_smallest_gguf_brings_mmproj_and_llamafile_runtime(drives, monkeypatch, capsys):
    drives.put("models/low/tiny.gguf", size=1 * MIB)
    drives.put("models/low/mmproj-tiny.gguf", size=100 * 1024)
    drives.put("models/high/big.llamafile", size=5 * MIB)
    drives.put("apps/llamafile.exe", size=3 * MIB)
    code, out = drives.run(monkeypatch, capsys)
    assert code == 0
    assert "models (models=smallest): copy low/tiny.gguf" in out
    for rel in ("models/low/tiny.gguf", "models/low/mmproj-tiny.gguf", "apps/llamafile.exe"):
        assert drives.on_target(rel), rel
    assert not drives.on_target("models/high/big.llamafile")


def test_explicit_override_and_none(drives, monkeypatch, capsys):
    seed_models(drives)
    drives.conf("low\\small.llamafile, mid/big.gguf")
    code, out = drives.run(monkeypatch, capsys)
    assert code == 0
    assert drives.on_target("models/low/small.llamafile") and drives.on_target("models/mid/big.gguf")
    assert not drives.on_target("models/embed/mini/model.onnx")

    drives.conf("none")
    # the first run seeded the target's missing clone.conf from the source drive's; the target's
    # own clone.conf wins from then on, so change it there too
    if (drives.i / "config" / "clone.conf").exists():
        (drives.i / "config" / "clone.conf").write_text(
            "[clone]\nsources=\nlayout=standalone\nbudget_gb=0\nheadroom_gb=0\nmodels=none\n")
    for rel in ("models/low/small.llamafile", "models/mid/big.gguf"):
        (drives.i / rel).unlink()
    code, out = drives.run(monkeypatch, capsys)
    assert code == 0
    assert "models (models=none): none" in out
    assert not drives.on_target("models/low/small.llamafile")
    assert not drives.on_target("models/embed/mini/model.onnx")


def test_missing_explicit_model_warns_and_clone_succeeds(drives, monkeypatch, capsys):
    seed_models(drives)
    drives.conf("nope.gguf")
    code, out = drives.run(monkeypatch, capsys)
    assert code == 0
    assert "WARN" in out and "models=nope.gguf: not found" in out


def test_does_not_fit_warns_and_skips_without_changing_exit(drives, monkeypatch, capsys):
    seed_models(drives)
    base, _ = drives.run(monkeypatch, capsys)
    for p in (drives.i / "models").rglob("*"):
        if p.is_file():
            p.unlink()
    # budget smaller than the embedding model (~1.2 MiB)
    code, out = drives.run(monkeypatch, capsys, "--budget-gb", str(512 * 1024 / (1 << 30)))
    assert code == base == 0
    assert "[WARN] models: embed/mini does not fit the budget" in out
    assert "models (models=smallest): skip embed/mini" in out
    assert not drives.on_target("models/embed/mini/model.onnx")


def test_fit_budget_counts_model_after_indexes(drives, monkeypatch, capsys):
    seed_models(drives)
    monkeypatch.setattr(cli, "find_root", lambda *a, **k: drives.j)
    monkeypatch.setattr(cli, "load_settings", lambda root: {})
    assert cli.main(["clone", "--to", str(drives.i), "--headroom-gb", "0", "--plan", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    m = data["models"]
    assert m["action"] == "copy" and m["units"] == ["embed/mini"]
    want = sum((drives.j / f).stat().st_size for f in m["files"])
    index_used = sum(i["cost"] for i in data["items"] if i["action"] == "copy")
    assert m["cost"] == want > 0
    assert m["remaining"] == data["budget"] - index_used

    # the budget exactly fits the model: copied; one byte less: skipped
    code, out = drives.run(monkeypatch, capsys, "--budget-gb", repr(want / (1 << 30)))
    assert code == 0 and drives.on_target("models/embed/mini/model.onnx")
    for p in (drives.i / "models").rglob("*"):
        if p.is_file():
            p.unlink()
    code, out = drives.run(monkeypatch, capsys, "--budget-gb", repr((want - 1) / (1 << 30)))
    assert code == 0 and not drives.on_target("models/embed/mini/model.onnx")
    assert "does not fit the budget" in out


def test_identical_target_copy_is_skipped_and_stale_one_replaced(drives, monkeypatch, capsys):
    seed_models(drives)
    assert drives.run(monkeypatch, capsys)[0] == 0
    code, out = drives.run(monkeypatch, capsys)
    assert "models (models=smallest): up-to-date embed/mini" in out
    (drives.i / "models/embed/mini/tokenizer.json").write_bytes(b"stale")
    code, out = drives.run(monkeypatch, capsys)
    assert code == 0
    assert "models (models=smallest): copied 1, already identical 2" in out
    assert sha256_file(drives.i / "models/embed/mini/tokenizer.json") == \
        sha256_file(drives.j / "models/embed/mini/tokenizer.json")


def test_model_copy_failure_is_a_warning_only(drives, monkeypatch, capsys):
    seed_models(drives)
    orig = clonemod._copy_verified

    def boom(s, d):
        if "models" in s.parts:
            raise OSError("disk error")
        return orig(s, d)
    monkeypatch.setattr(clonemod, "_copy_verified", boom)
    code, out = drives.run(monkeypatch, capsys)
    assert code == 0
    assert "disk error" in out and "the clone continues" in out


def test_plan_shows_model_and_writes_nothing(drives, monkeypatch, capsys):
    seed_models(drives)
    before = sorted(str(p) for p in drives.i.rglob("*"))
    code, out = drives.run(monkeypatch, capsys, "--plan")
    assert code == 0
    assert "models (models=smallest): copy embed/mini" in out
    assert "models/embed/mini/model.onnx" in out and "nothing was written" in out
    assert sorted(str(p) for p in drives.i.rglob("*")) == before


def test_shipped_clone_conf_defaults_to_smallest():
    from pathlib import Path
    repo = Path(__file__).resolve().parents[2]
    assert "\nmodels=smallest\n" in (repo / "config" / "clone.conf").read_text()
    assert load_preset(repo / "no-such-target", repo).models == "smallest"


def test_models_all_copies_every_model(drives, monkeypatch, capsys):
    seed_models(drives)
    drives.conf("all")
    code, out = drives.run(monkeypatch, capsys)
    assert code == 0
    for rel in ("models/embed/mini/model.onnx", "models/low/small.llamafile", "models/mid/big.gguf"):
        assert drives.on_target(rel), rel


def test_tier_folder_names_copy_every_model_in_that_tier(drives, monkeypatch, capsys):
    seed_models(drives)
    drives.put("models/high/large.gguf", size=9 * MIB)
    drives.conf("low, high")
    code, out = drives.run(monkeypatch, capsys)
    assert code == 0
    assert drives.on_target("models/low/small.llamafile")
    assert drives.on_target("models/high/large.gguf")
    assert not drives.on_target("models/mid/big.gguf")
    assert not drives.on_target("models/embed/mini/model.onnx")


def test_empty_tier_folder_warns(drives, monkeypatch, capsys):
    seed_models(drives)
    (drives.j / "models" / "high").mkdir(parents=True, exist_ok=True)
    drives.conf("high")
    code, out = drives.run(monkeypatch, capsys)
    assert code == 0
    assert "no model in" in out
