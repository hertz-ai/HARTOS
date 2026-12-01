"""A model whose load changed is booked by its new load, not the old one's peak.

WHAT WENT WRONG (review of aa81bfb4f, 12-01)
  Phonetic moved from fp32 to fp16 on the GPU and its declared budget went from
  (2.0, 1.3) to (1.2, 0.65).  But record_mode_measurement keeps the MAX 'gpu' peak
  ever seen, and get_effective_budget books that peak whenever it exceeds the
  post-load reading.  A machine that had run fp32 on the GPU (peak ~1.44-1.66 GB)
  kept booking the fp32 peak forever: the fp16 saving reached fresh installs
  only, and the five-model 7 GB goal could never see it.

THE RULE
  A mode reading (its peak and its speeds) belongs to the load it was measured
  under.  The tool's declared budget (VRAM_BUDGETS) is the code's own statement
  of that load: whoever changes how a model loads changes its declaration, as
  aa81bfb4f did.  So a reading taken under another declaration (or under none,
  written before this rule) is not booked; the next run measures the new load.
  Under the same declaration the peak keeps its max, across restarts, as before
  (the 11-30 case: booked at the load reading, the worker filled the card).

    python -m pytest tests/unit/test_a_load_change_rebooks_its_gpu_peak.py -q --noconftest
"""
import importlib
import json
import os
import tempfile
from pathlib import Path

import pytest

# The package exports the vram_manager INSTANCE under the module's name, so
# the module itself is taken from the import system.
vm_mod = importlib.import_module('integrations.service_tools.vram_manager')

TOOL = 'load-change-probe'
FP32 = (2.0, 1.3)
FP16 = (1.2, 0.65)


@pytest.fixture
def vram(monkeypatch):
    """A VRAMManager whose measurements live in a throwaway folder, never this
    machine's own vram_measured.json; ``vram.restart()`` reads the file back as
    a new process would.  The folder is removed file by file (pytest's tmp_path
    clean-up goes through this machine's broken stdlib shutil, task #35)."""
    folder = Path(tempfile.mkdtemp(prefix='vram_load_change_'))
    path = folder / 'vram_measured.json'
    monkeypatch.setattr(vm_mod.VRAMManager, '_resolve_measured_path',
                        staticmethod(lambda: path))
    monkeypatch.setitem(vm_mod.VRAM_BUDGETS, TOOL, FP32)
    box = {'m': vm_mod.VRAMManager()}

    class _V:
        path = None

        def __getattr__(self, name):
            return getattr(box['m'], name)

        def restart(self):
            box['m'] = vm_mod.VRAMManager()

        def declare(self, budget):
            monkeypatch.setitem(vm_mod.VRAM_BUDGETS, TOOL, budget)

    v = _V()
    v.path = path
    yield v
    for leftover in folder.iterdir():
        os.remove(leftover)
    os.rmdir(folder)


def _booked(vram):
    return vram.get_effective_budget(TOOL)[1]


def test_under_one_declaration_the_peak_still_raises_the_booking(vram):
    vram.record_actual_usage(TOOL, 1.18)
    vram.record_mode_measurement(TOOL, 'gpu', peak_gb=1.44)
    assert _booked(vram) == pytest.approx(1.44)
    vram.restart()
    assert _booked(vram) == pytest.approx(1.44), 'the peak survives a restart'


def test_a_new_declaration_books_the_new_load_not_the_old_peak(vram):
    vram.record_actual_usage(TOOL, 1.18)
    vram.record_mode_measurement(TOOL, 'gpu', peak_gb=1.44)
    vram.declare(FP16)
    vram.restart()
    vram.record_actual_usage(TOOL, 0.62)
    assert _booked(vram) == pytest.approx(0.62)
    vram.record_mode_measurement(TOOL, 'gpu', peak_gb=0.74)
    assert _booked(vram) == pytest.approx(0.74)
    vram.restart()
    assert _booked(vram) == pytest.approx(0.74)


def test_a_new_declaration_measures_the_gpu_speed_again(vram):
    for rtf in (20.0, 18.0, 21.0):
        vram.record_mode_measurement(TOOL, 'gpu', rtf=rtf)
    assert vram.typical_rtf(TOOL, 'gpu') == pytest.approx(20.0)
    vram.declare(FP16)
    assert vram.typical_rtf(TOOL, 'gpu') is None
    assert vram.mode_measurement(TOOL, 'gpu') == (None, None)


def test_a_new_declaration_keeps_the_cpu_speeds(vram):
    """The declaration states the GPU load; the CPU stays fp32 for phonetic.
    Dropping a CPU speed would let an unmeasured CPU take live turns
    (cpu_keeps_up) against the owner's 11-30 rule (hartos-91, 12-01)."""
    for rtf in (0.6, 0.7, 0.5):
        vram.record_mode_measurement(TOOL, 'cpu', rtf=rtf)
    vram.declare(FP16)
    vram.restart()
    assert vram.typical_rtf(TOOL, 'cpu') == pytest.approx(0.6)


def test_a_reading_written_before_the_rule_is_not_booked(vram):
    """This desktop's file and every installed one: a flat load reading and
    mode rows with no declaration.  Both may be the old load's (the fp32
    case), so the tool is booked by its declaration until it is measured
    again."""
    vram.path.write_text(json.dumps({
        TOOL: 1.18,
        '__modes__': {f'{TOOL}@gpu': {'peak_gb': 1.44, 'rtf': [20.0]}}}),
        encoding='utf-8')
    vram.restart()
    assert vram.get_effective_budget(TOOL) == FP32


def test_a_new_declaration_books_its_own_budget_before_any_new_load(vram):
    """Review of 64aefb15f, F1: the post-load reading was as stale as the
    peak.  An fp32-era 1.18 GB reading under the new fp16 declaration booked
    (1.48, 1.18), so with 1.2-1.48 GB free -- the tight 7 GB regime -- the
    first fp16 start was refused and no fp16 reading ever replaced it.
    Under the new declaration it books (1.2, 0.65) until it loads."""
    vram.record_actual_usage(TOOL, 1.18)
    assert vram.get_effective_budget(TOOL) == (pytest.approx(2.0), pytest.approx(1.18))
    vram.declare(FP16)
    vram.restart()
    assert vram.get_effective_budget(TOOL) == FP16
    vram.record_actual_usage(TOOL, 0.62)
    vram.restart()
    assert _booked(vram) == pytest.approx(0.62)
