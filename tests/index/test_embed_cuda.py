"""CUDA for the drive Python: the nvidia-*-cu12 wheels are loaded only from onnxruntime's own
site-packages (the drive's apps/python), and embedding falls back to CPU with one log line."""
from __future__ import annotations

import os
import sys
import types
from pathlib import Path

import pytest

from prometheus_index import embed

NV = ["cublas", "cuda_nvrtc", "cuda_runtime", "cudnn", "cufft", "curand", "nvjitlink"]


def _drive_python(root: Path) -> Path:
    """<root>/apps/python/Lib/site-packages with onnxruntime and the CUDA wheels' bin folders."""
    site = root / "apps" / "python" / "Lib" / "site-packages"
    (site / "onnxruntime").mkdir(parents=True)
    (site / "onnxruntime" / "__init__.py").write_text("")
    for n in NV:
        (site / "nvidia" / n / "bin").mkdir(parents=True)
        (site / "nvidia" / n / "bin" / f"{n}64.dll").write_bytes(b"x")
    (site / "nvidia" / "__init__.py").write_text("")
    return site


class FakeOrt(types.ModuleType):
    def __init__(self, site: Path, providers=("CUDAExecutionProvider", "CPUExecutionProvider"),
                 preload_out: str = "", started=None):
        super().__init__("onnxruntime")
        self.__file__ = str(site / "onnxruntime" / "__init__.py")
        self.providers = list(providers)
        self.preload_out = preload_out
        self.preload_calls: list[dict] = []
        self.session_providers: list[list[str]] = []
        self.started = started

    def get_available_providers(self):
        return list(self.providers)

    def preload_dlls(self, **kw):
        self.preload_calls.append(kw)
        print(self.preload_out, end="")

    class SessionOptions:
        pass

    def InferenceSession(self, path, so, providers):
        self.session_providers.append(list(providers))
        got = self.started if self.started is not None else providers
        return types.SimpleNamespace(get_providers=lambda: list(got), get_inputs=lambda: [])


@pytest.fixture
def dll_dirs(monkeypatch):
    added: list[str] = []
    monkeypatch.setattr(os, "add_dll_directory", lambda p: added.append(p) or object(), raising=False)
    monkeypatch.setattr(embed, "_DLL_DIRS", [])
    return added


def test_cuda_dll_dirs_only_point_under_the_drive(tmp_path, dll_dirs):
    drive = tmp_path / "J"
    site = _drive_python(drive)
    outside = tmp_path / "C" / "venv-index" / "Lib" / "site-packages" / "nvidia" / "cudnn" / "bin"
    outside.mkdir(parents=True)
    try:
        (site / "nvidia" / "evil").mkdir()
        (site / "nvidia" / "evil" / "bin").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pass                                                  # no symlinks here: the rest still holds
    dirs = embed.cuda_dll_dirs(site)
    assert [d.parent.name for d in dirs] == sorted(NV)
    ort = FakeOrt(site)
    assert embed.setup_cuda(ort) is None
    root = drive.resolve()
    assert dll_dirs == [str(d) for d in dirs] and len(dll_dirs) == len(NV)
    for d in dll_dirs:
        assert Path(d).resolve().is_relative_to(root / "apps" / "python" / "Lib" / "site-packages" / "nvidia")
        assert "venv-index" not in d and not d.upper().startswith("C:")
    # onnxruntime's own lookup: directory="" = <site-packages>/nvidia (no torch, no PC path)
    assert ort.preload_calls == [{"cuda": True, "cudnn": True, "msvc": False, "directory": ""}]


def test_no_venv_or_pc_path_in_the_cuda_setup():
    src = Path(embed.__file__).read_text(encoding="utf-8")
    assert "venv-index" not in src and "venv_index" not in src
    assert not any(t in src for t in ("C:\\", "C:/", "c:\\", "Program Files", "CUDA_PATH"))


def test_setup_cuda_reports_missing_wheels_or_dlls(tmp_path, dll_dirs):
    site = tmp_path / "J" / "apps" / "python" / "Lib" / "site-packages"
    (site / "onnxruntime").mkdir(parents=True)
    assert "no CUDA runtime wheels" in embed.setup_cuda(FakeOrt(site))
    site = _drive_python(tmp_path / "I")
    why = embed.setup_cuda(FakeOrt(site, preload_out="Failed to load cudnn64_9.dll: [WinError 126]\nPlease follow ...\n"))
    assert why == "Failed to load cudnn64_9.dll: [WinError 126]"


@pytest.mark.parametrize("env,providers,driver,want", [
    ({"CUDA_VISIBLE_DEVICES": "-1"}, ["CUDAExecutionProvider", "CPUExecutionProvider"], True, "CUDA_VISIBLE_DEVICES=-1"),
    ({"CUDA_VISIBLE_DEVICES": ""}, ["CUDAExecutionProvider", "CPUExecutionProvider"], True, "CUDA_VISIBLE_DEVICES=(empty)"),
    ({}, ["CPUExecutionProvider"], True, "this onnxruntime build has no CUDA provider"),
    ({}, ["CUDAExecutionProvider", "CPUExecutionProvider"], False, "no NVIDIA driver"),
    ({"CUDA_VISIBLE_DEVICES": "0"}, ["CUDAExecutionProvider", "CPUExecutionProvider"], True, None),
])
def test_cuda_skip_reason(env, providers, driver, want):
    why = embed.cuda_skip_reason(providers, env=env, driver=lambda: driver)
    assert (why is None) if want is None else why.startswith(want)


def _embedder(monkeypatch, tmp_path, ort, device="auto"):
    tok = types.SimpleNamespace(enable_truncation=lambda **k: None, enable_padding=lambda **k: None)
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    monkeypatch.setitem(sys.modules, "tokenizers", types.SimpleNamespace(
        Tokenizer=types.SimpleNamespace(from_file=lambda p: tok)))
    model = tmp_path / "model"
    model.mkdir(exist_ok=True)
    (model / "model.onnx").write_bytes(b"onnx")
    return embed.OnnxEmbedder(model, {"name": "m", "dim": 4}, device=device)


@pytest.mark.parametrize("case", ["hidden", "no-driver", "cpu-build", "dll-missing", "provider-failed"])
def test_cpu_fallback_logs_one_clear_line(monkeypatch, tmp_path, capsys, dll_dirs, case):
    site = _drive_python(tmp_path / "J")
    ort = FakeOrt(site)
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    monkeypatch.setattr(embed, "_driver_present", lambda: True)
    if case == "hidden":
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")
    elif case == "no-driver":
        monkeypatch.setattr(embed, "_driver_present", lambda: False)
    elif case == "cpu-build":
        ort.providers = ["CPUExecutionProvider"]
    elif case == "dll-missing":
        ort.preload_out = "Failed to load cublasLt64_12.dll: not found\n"
    else:
        ort.started = ["CPUExecutionProvider"]
    e = _embedder(monkeypatch, tmp_path, ort)
    assert e.device == "cpu"
    out, err = capsys.readouterr()
    lines = err.strip().splitlines()
    assert len(lines) == 1 and lines[0].startswith("embed: CUDA not used (") and lines[0].endswith("); embedding on CPU")
    assert "Failed to load" not in out                         # onnxruntime's own prints are swallowed
    if case in ("hidden", "no-driver", "cpu-build"):
        assert ort.preload_calls == [] and dll_dirs == []      # no CUDA DLL touched
    with pytest.raises(RuntimeError, match="device=cuda requested"):
        _embedder(monkeypatch, tmp_path, ort, device="cuda")


def test_cuda_used_when_everything_is_there(monkeypatch, tmp_path, capsys, dll_dirs):
    site = _drive_python(tmp_path / "J")
    ort = FakeOrt(site)
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    monkeypatch.setattr(embed, "_driver_present", lambda: True)
    e = _embedder(monkeypatch, tmp_path, ort)
    assert e.device == "cuda" and ort.session_providers == [["CUDAExecutionProvider", "CPUExecutionProvider"]]
    assert capsys.readouterr().err == "" and len(dll_dirs) == len(NV)
    e = _embedder(monkeypatch, tmp_path, FakeOrt(site), device="cpu")    # explicit cpu: silent, no CUDA
    assert e.device == "cpu" and capsys.readouterr().err == ""
