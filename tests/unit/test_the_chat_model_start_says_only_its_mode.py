"""The chat model's start says only its mode; where it goes follows from it (#324 item 3).

WHAT WAS WRONG (audit 19 Dec, owner: "fold all of them, no parallel variables / but understand
the nuances")
  A start of the chat model told VRAMManager one fact twice: its MODE_LADDER['llm_main'] mode and
  whether it lands on the GPU (Nunba derives on_gpu from the mode: llama_config CHAT_MODES_ON_GPU).
  The manager kept four records of it: _llm_placement, _llm_start_outcome, _llm_start_mode and
  _llm_mode.  _llm_start_mode was the mode said LAST.  Starts overlap (Nunba's start_server says a
  start before it takes the start lock; the boot says one too), so a 'gpu' spawn still filling the
  card held only the room of a later 'cpu_projector' start, and the chat model "settled" in the
  mode said last, not in the mode of the start that worked.

THE RULE
  A start says its mode (llm_start_began(mode)); its end says the same mode
  (llm_start_ended(started, mode)).  The manager keeps each start's mode while it is under way, in
  the one record of starts under way (#324 item 2).  Room is held while ANY start under way said a
  mode on the GPU (every mode but 'cpu_only', HARTOS's word for off the GPU: suggest_offload_mode,
  model_lifecycle._on_tool_started), as much as the largest need among them.  llm_mode is the mode
  of the last start that worked; llm_placement follows from it.  hevolve-66e6, board 19 Dec
  06:01Z: pin two overlapping starts, a 'gpu' one still loading when a later one says 'cpu_only'.

Real VRAMManager on a temporary agent_data (never the app's own); only the GPU probe is a stand-in.
    python -m pytest tests/unit/test_the_chat_model_start_says_only_its_mode.py --noconftest -q
"""
from __future__ import annotations

import importlib
import inspect
import json
import os
import sys

import pytest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

vmod = importlib.import_module('integrations.service_tools.vram_manager')
SHARE_GB = 1.0      # the projector's share of the 4B, as Nunba records it at a GPU start


@pytest.fixture
def vm(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'agent_data').mkdir()
    (tmp_path / 'agent_data' / 'vram_measured.json').write_text(json.dumps({'__modes__': {
        'llm_main@cpu_projector': {'peak_gb': 0.0, 'rtf': [], 'share_gb': SHARE_GB},
    }}), encoding='utf-8')
    m = vmod.VRAMManager()
    m.get_free_vram = lambda: 3.0
    m.detect_gpu = lambda: {'cuda_available': True, 'metal_available': False}
    return m


def _needs(vm):
    gpu = vm.mode_need_gb('llm_main', 'gpu')
    projector = vm.mode_need_gb('llm_main', 'cpu_projector')
    assert gpu and projector and projector < gpu, (gpu, projector)
    return gpu, projector


def test_a_gpu_start_still_loading_keeps_its_room_when_a_later_start_says_cpu_only(vm):
    gpu, _ = _needs(vm)
    vm.llm_start_began(mode='gpu')
    vm.llm_start_began(mode='cpu_only')       # a mover's start, said while the 'gpu' one loads
    assert vm.llm_whole_room_gb() == gpu
    vm.llm_start_ended(True, mode='cpu_only')
    assert vm.llm_whole_room_gb() == gpu       # the 'gpu' spawn is still filling the card
    vm.llm_start_ended(True, mode='gpu')
    assert vm.llm_whole_room_gb() == 0.0
    assert vm.llm_mode() == 'gpu'


def test_the_room_held_is_the_largest_need_among_the_gpu_starts(vm):
    gpu, projector = _needs(vm)
    vm.llm_start_began(mode='gpu')
    vm.llm_start_began(mode='cpu_projector')   # said last, needs less: the 'gpu' spawn still loads
    assert vm.llm_whole_room_gb() == gpu
    vm.llm_start_ended(False, mode='gpu')
    assert vm.llm_whole_room_gb() == projector


def test_the_mode_settled_is_the_mode_of_the_start_that_worked(vm):
    vm.llm_start_began(mode='cpu_projector')
    vm.llm_start_began(mode='gpu')
    vm.llm_start_ended(True, mode='cpu_projector')
    vm.llm_start_ended(False, mode='gpu')
    assert vm.llm_mode() == 'cpu_projector'
    assert vm.llm_placement() == vmod.LLM_PLACEMENT_ON_GPU


def test_a_cpu_only_start_holds_no_room_and_settles_off_the_gpu(vm):
    vm.llm_start_began(mode='cpu_only')
    assert vm.llm_whole_room_gb() == 0.0
    vm.llm_start_ended(True, mode='cpu_only')
    assert vm.llm_mode() == 'cpu_only'
    assert vm.llm_placement() == vmod.LLM_PLACEMENT_NOT_ON_GPU


def test_a_cpu_only_start_after_a_gpu_one_holds_no_room(vm):
    vm.llm_start_began(mode='gpu')
    vm.llm_start_ended(True, mode='gpu')
    vm.llm_start_began(mode='cpu_only')        # the min_vram hold for it is dropped (66e6 agreed)
    assert vm.llm_whole_room_gb() == 0.0


def test_a_gpu_start_under_way_is_pending_and_nothing_said_is_unknown(vm):
    assert vm.llm_placement() == vmod.LLM_PLACEMENT_UNKNOWN
    vm.llm_start_began(mode='gpu')
    assert vm.llm_placement() == vmod.LLM_PLACEMENT_PENDING_GPU
    vm.llm_start_ended(False, mode='gpu')
    assert vm.llm_placement() == vmod.LLM_PLACEMENT_UNKNOWN


def test_an_end_that_says_no_mode_ends_the_start_off_the_gpu_first(vm):
    # Nunba main.py's last-resort close of the boot's start (its config raised) says no mode.
    gpu, _ = _needs(vm)
    vm.llm_start_began(mode='gpu')
    vm.llm_start_began(mode='cpu_only')
    vm.llm_start_ended(False)
    assert vm.llm_whole_room_gb() == gpu
    vm.llm_start_ended(True, mode='gpu')
    assert vm.llm_whole_room_gb() == 0.0


def test_one_record_of_where_the_chat_model_goes(vm):
    for gone in ('_llm_placement', '_llm_start_outcome', '_llm_start_mode', '_llm_starts'):
        assert not hasattr(vm, gone), gone
    assert 'on_gpu' not in inspect.signature(vm.llm_start_began).parameters
    assert 'on_gpu' not in inspect.signature(vm.llm_start_ended).parameters
