"""A start under way has one record, for the chat model and every other row (#324).

WHAT WAS WRONG (audit 19 Dec, owner: "fold all of them, no parallel variables")
  VRAMManager kept two records of one fact, "a start of this ledger row is
  under way": a count for the chat model (_llm_starts, llm_start_began ..
  llm_start_ended) and a set for every other row (_starts_under_way,
  start_began .. start_ended, #305).  start_under_way('llm_main') answered
  False while the chat model was starting.

THE RULE
  One record, a count per ledger key.  Begin adds one, end takes one away and
  forgets the key at 0, an end at 0 does nothing (the face's start is ended
  from up to five places).  The chat model's starts may overlap (boot says it,
  then the start does), so its count must reach 0 before its hold ends.  The
  chat model's row is never held a second time as a "row still starting": its
  room is held through llm_whole_room_gb and its spawn baseline.  A release of
  the chat model's row never ends its start: llm_start_ended does.

Real VRAMManager; only the GPU probe is a stand-in.
    python -m pytest tests/unit/test_a_start_under_way_has_one_record.py --noconftest -q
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


def test_the_chat_model_starting_is_a_start_under_way():
    vm = _manager(6.0)
    assert not vm.start_under_way('llm_main')
    vm.llm_start_began(on_gpu=True, mode='gpu')
    assert vm.start_under_way('llm_main')
    assert vm.start_under_way('llm')
    vm.llm_start_ended(True, on_gpu=True)
    assert not vm.start_under_way('llm_main')


def test_overlapping_chat_model_starts_are_one_count():
    vm = _manager(6.0)
    vm.llm_start_began(on_gpu=True, mode='gpu')     # boot
    vm.llm_start_began(on_gpu=True, mode='gpu')     # the start
    vm.llm_start_ended(True, on_gpu=True)
    assert vm.start_under_way('llm_main')
    assert vm.llm_whole_room_gb() > 0.0             # the hold is still on
    vm.llm_start_ended(True, on_gpu=True)
    assert not vm.start_under_way('llm_main')
    assert vm.llm_whole_room_gb() == 0.0


def test_two_starts_of_one_row_hold_until_both_have_ended():
    vm = _manager(2.25)
    vm._allocations[KOKORO] = 1.44
    assert vm.start_began(KOKORO)
    assert vm.start_began(KOKORO)
    vm.start_ended(KOKORO)
    assert vm.start_under_way(KOKORO)
    assert abs(vm.llm_reserve_gb() - 1.44) < 1e-9
    vm.start_ended(KOKORO)
    assert not vm.start_under_way(KOKORO)
    assert vm.llm_reserve_gb() == 0.0


def test_a_start_ended_from_several_places_ends_once():
    """The face's start is ended by its warm-up, its ready and failed paths and
    two finally blocks: the extra ends do nothing, and the next start counts."""
    vm = _manager(6.0)
    vm.start_began(FACE)
    for _ in range(4):
        vm.start_ended(FACE)
    assert not vm.start_under_way(FACE)
    vm.start_began(FACE)
    assert vm.start_under_way(FACE)


def test_the_chat_model_row_is_not_held_again_as_a_row_starting():
    """Its server has booked its row mid-start: measured free VRAM already
    shows it, so nothing is held for it (one count, not two)."""
    vm = _manager(3.0)
    vm.llm_start_began(on_gpu=True, mode='gpu')
    vm._allocations['llm'] = 2.84
    assert vm.llm_reserve_gb() == 0.0
    assert vm.free_vram_for(KOKORO) == 3.0


def test_a_release_of_the_chat_model_row_does_not_end_its_start():
    vm = _manager(6.0)
    vm.llm_start_began(on_gpu=True, mode='gpu')
    vm.release('llm')
    assert vm.start_under_way('llm_main')
    assert vm.llm_whole_room_gb() > 0.0
    vm.llm_start_ended(True, on_gpu=True)
    assert vm.llm_whole_room_gb() == 0.0


def test_one_record_of_starts_under_way():
    vm = _manager(6.0)
    assert not hasattr(vm, '_llm_starts'), 'the chat model keeps no second count'
    assert isinstance(vm._starts_under_way, dict)
