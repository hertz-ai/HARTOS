"""The NVIDIA driver's CUDA level is read only when an install asks for it.

Nunba's voice-venv setup chooses the torch build a GPU can run from the
highest CUDA version the driver runs ('13.1'), and never runs nvidia-smi
itself (review of design_venv_gpu_torch, finding 5).  nvidia-smi's
--query-gpu has no field for it; the plain nvidia-smi header prints it
("CUDA Version: 13.1").  Reading it costs a second nvidia-smi run, so it is
not part of detect_gpu(), which every start makes: driver_cuda_level() reads
it when asked, once per driver version.  nvidia_smi_cuda_version() is the one
parser of that line (Nunba's desktop/ai_installer.py uses it too).

nvidia-smi is a fake here; nothing is run.
"""
import importlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest

HEADER = (
    "Fri Dec  4 14:52:48 2026\n"
    "+-----------------------------------------------------------------------------------------+\n"
    "| NVIDIA-SMI 591.44                 Driver Version: 591.44         CUDA Version: 13.1     |\n"
    "+-----------------------------------------+------------------------+----------------------+\n"
)


def _nvidia_smi(calls, header=HEADER, header_rc=0, driver="591.44"):
    def run(cmd, timeout=None, **kwargs):
        calls.append(list(cmd))
        if any(str(a).startswith("--query-gpu") for a in cmd):
            return SimpleNamespace(returncode=0, timed_out=False, stderr="",
                                   stdout=f"NVIDIA GeForce RTX 3070 Laptop GPU, 8192, 7000, {driver}\n")
        if len(cmd) == 1:
            return SimpleNamespace(returncode=header_rc, stdout=header, stderr="",
                                   timed_out=False)
        raise FileNotFoundError(cmd[0])
    return run


@pytest.fixture
def vm(monkeypatch):
    # The module itself: integrations.service_tools' own 'vram_manager' name
    # is the shared VRAMManager instance.
    module = importlib.import_module("integrations.service_tools.vram_manager")
    monkeypatch.setattr(module, "_DRIVER_CUDA_LEVELS", {}, raising=False)
    manager = module.VRAMManager()
    manager._vendor_tools_absent = False
    monkeypatch.setattr(module, "vram_manager", manager)
    return module


def _header_calls(calls):
    return [c for c in calls if len(c) == 1]


def test_a_gpu_reading_stays_one_nvidia_smi_run(vm):
    """Every start reads the GPU; the CUDA level is not part of that reading."""
    calls = []
    with patch("core.subprocess_safe.run_bounded", _nvidia_smi(calls)):
        info = vm.vram_manager.detect_gpu()
    assert info["cuda_available"] is True
    assert len(calls) == 1
    assert "driver_cuda" not in info


def test_the_drivers_cuda_level_is_read_when_asked(vm):
    calls = []
    with patch("core.subprocess_safe.run_bounded", _nvidia_smi(calls)):
        assert vm.driver_cuda_level() == "13.1"
    assert len(_header_calls(calls)) == 1


def test_the_level_is_read_once_per_driver(vm):
    calls = []
    with patch("core.subprocess_safe.run_bounded", _nvidia_smi(calls)):
        levels = [vm.driver_cuda_level() for _ in range(3)]
    assert levels == ["13.1"] * 3
    assert len(_header_calls(calls)) == 1
    # A new driver is asked again.
    calls.clear()
    vm.vram_manager._gpu_info = None
    vm.vram_manager._gpu_info_seq = None
    with patch("core.subprocess_safe.run_bounded",
               _nvidia_smi(calls, header=HEADER.replace("13.1", "13.2"), driver="595.10")):
        assert vm.driver_cuda_level() == "13.2"
    assert len(_header_calls(calls)) == 1


def test_a_level_that_cannot_be_read_is_none_and_a_failed_run_is_asked_again(vm):
    calls = []
    with patch("core.subprocess_safe.run_bounded", _nvidia_smi(calls, header_rc=1)):
        assert vm.driver_cuda_level() is None
        assert vm.driver_cuda_level() is None
    assert len(_header_calls(calls)) == 2
    calls.clear()
    vm._DRIVER_CUDA_LEVELS.clear()
    with patch("core.subprocess_safe.run_bounded", _nvidia_smi(calls, header="no header")):
        assert vm.driver_cuda_level() is None


def test_no_nvidia_driver_means_no_level_and_no_run(vm, monkeypatch):
    calls = []
    monkeypatch.setattr(vm.vram_manager, "detect_gpu",
                        lambda: {"name": None, "cuda_available": False})
    with patch("core.subprocess_safe.run_bounded", _nvidia_smi(calls)):
        assert vm.driver_cuda_level() is None
    assert calls == []


@pytest.mark.parametrize("text, level", [
    (HEADER, "13.1"),
    ("| NVIDIA-SMI 551.86   Driver Version: 551.86   CUDA Version: 12.4 |", "12.4"),
    ("NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver.", None),
    ("", None),
    (None, None),
])
def test_the_one_parser_of_the_cuda_version_line(vm, text, level):
    assert vm.nvidia_smi_cuda_version(text) == level
