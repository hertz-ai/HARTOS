"""A model booked on the GPU and still starting holds its room (#305).

WHAT WENT WRONG (installed #52, 15 Dec 2026, 8 GB card)
  11:49:05 the talking face booked 1.0 GB and began loading (161 MB of it on
  the card).  11:49:44 Kokoro's next line asked can_fit, which reads measured
  free memory and held back only the chat model on its way: 2.25 GB free
  against Kokoro's 1.0 need said "gpu".  Kokoro's audio.cpp server grew to
  1439 MB, free fell to 677 MB, and the face never got its memory.

THE RULE (design_305_kokoro_book.md rev 4, rv_d305d G1/G2/G7)
  The one figure every placement subtracts, vram_manager.llm_reserve_gb (read
  by free_vram_for and ModelOrchestrator.select_best), also holds the whole
  booking of every row whose start is under way, from start_began until
  start_ended or release; never the asker's own row; never twice while the
  chat model is starting too.  Kokoro books its measured peak, 1.44 GB, so it
  needs 1.74 GB free.  Together: 2.25 - 1.0 = 1.25 < 1.74 -> the CPU.

Real VRAMManager; only the GPU probe is a stand-in.
    python -m pytest tests/unit/test_a_booked_model_on_its_way_holds_its_room.py --noconftest -q
"""
from __future__ import annotations

import importlib
import os
import sys

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

_VM = 'integrations.service_tools.vram_manager'
FACE = 'avatarforcing'
KOKORO = 'tts_kokoro'


def _manager(free_gb):
    vmod = importlib.import_module(_VM)
    vm = vmod.VRAMManager()
    vm._measured = {}
    vm._measured_declared = {}
    vm._mode_measured = {} if hasattr(vm, '_mode_measured') else None
    vm.get_free_vram = lambda: free_gb
    vm.detect_gpu = lambda: {'cuda_available': True, 'metal_available': False}
    return vm


def test_a_face_still_starting_keeps_kokoro_off_the_gpu():
    vm = _manager(2.25)                 # the reading can_fit used at 11:49:44.645
    vm._allocations[FACE] = 1.0
    assert vm.start_began(FACE)
    assert not vm.can_fit(KOKORO)       # 2.25 - 1.0 = 1.25 < 1.74


def _probed(free):
    """A real VRAMManager whose GPU probe reads ``free['gb']``, behind the real
    memo (detect_gpu) and the ledger revision that ends it (rv_305h F1)."""
    vm = _manager(0.0)
    del vm.get_free_vram, vm.detect_gpu          # the class's own again

    def probe():
        vm._gpu_info = {'name': 'probe', 'total_gb': 8.0, 'free_gb': free['gb'],
                        'cuda_available': True}
        return vm._gpu_info
    vm._probe_gpu = probe
    return vm


def test_the_hold_ends_when_the_start_ends():
    """Once the face is up it shows in a fresh reading, never in the one taken
    while it loaded (rv_305h F1: Kokoro was told "gpu" with 1.25 GB really
    free against its 1.74 GB need)."""
    free = {'gb': 2.25}                 # while the face loads
    vm = _probed(free)
    vm._allocations[FACE] = 1.0
    vm.start_began(FACE)
    assert not vm.can_fit(KOKORO)       # 2.25 - 1.0 held = 1.25 < 1.74
    free['gb'] = 1.25                   # the face is on the card now
    vm.start_ended(FACE)
    assert vm.free_vram_for(KOKORO) == 1.25
    assert not vm.can_fit(KOKORO)       # 1.25 < 1.74, read fresh


def test_the_hold_ends_with_the_booking():
    vm = _manager(2.25)
    vm._allocations[FACE] = 1.0
    vm.start_began(FACE)
    vm.release(FACE)
    assert vm.can_fit(KOKORO)
    vm._allocations[FACE] = 1.0         # a later booking of the same key is not held
    assert vm.can_fit(KOKORO)


def test_the_starting_row_is_not_held_against_itself():
    """rv_d305d G1: the face's own mode pick during its own start saw 0.35 GB."""
    vm = _manager(1.35)
    vm._allocations[FACE] = 1.0
    vm.start_began(FACE)
    assert vm.free_vram_for(FACE) == 1.35
    assert vm.free_vram_for(KOKORO) == 1.35 - 1.0


def test_a_start_that_never_booked_holds_nothing():
    vm = _manager(2.25)
    vm.start_began(FACE)
    assert vm.can_fit(KOKORO)


def test_the_chat_model_keeps_its_own_pair():
    """The 'llm' keys are llm_start_began's; start_began does not take them."""
    vm = _manager(2.25)
    assert not vm.start_began('llm_main')
    assert not vm.start_began('llm')
    assert vm.llm_reserve_gb() == 0.0


def test_a_row_starting_beside_a_chat_model_start_is_held_once():
    """rv_d305d G7: a row booked after the 4B's spawn baseline is counted in
    'added' and would be held a second time by its own start."""
    vm = _manager(4.0)
    vm.llm_start_began(on_gpu=True)
    vm.llm_spawn_began(4.0)             # the 4B spawns at 4.0 GB free
    vm._allocations[FACE] = 1.0         # the face books after the baseline
    vm.start_began(FACE)
    whole = vm.llm_whole_room_gb()
    assert whole > 2.0
    # Nothing has landed yet: the chat model's whole room plus the face's booking, once.
    assert abs(vm.llm_reserve_gb() - (whole + 1.0)) < 1e-9
    # 2.0 GB of the 4B is on the card: the face is held once, in rows_held, and
    # not again in 'added', where it would hide 1.0 GB of the 4B's load
    # (rv_305h F2: at 4.0 GB free both counts gave the same figure).
    vm.get_free_vram = lambda: 2.0
    assert abs(vm.llm_reserve_gb() - (whole - 2.0 + 1.0)) < 1e-9


def test_every_placement_reads_the_same_hold():
    """select_best subtracts llm_reserve_gb (model_orchestrator.py:208-209):
    the starting row is in that one figure, so the two readers agree."""
    vm = _manager(2.25)
    vm._allocations[FACE] = 1.0
    vm.start_began(FACE)
    assert vm.llm_reserve_gb() == 1.0
