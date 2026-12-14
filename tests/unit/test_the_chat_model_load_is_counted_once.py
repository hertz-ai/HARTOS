"""While the chat model loads, the part already on the card is counted once (#215, first half).

Measured 5 Dec 2026 12:06 IST on build #28 (8 GB card, hevolve-66e6's #333, design
stt_cpu_1206/design.md and its verdict): the 4B's llama-server started filling the card at
12:06:02 from 7.83 GB free.  At 12:06:10.875 speech recognition asked for room: 4.99 GB was
measured free, but the room held for the chat model (llm_reserve_gb) was still its whole need,
4.3 GB, because its row books only once the server serves.  The ~2.67 GB of the 4B already on
the card was counted twice, once in the measurement and once in the hold: 4.99 - 4.3 = 0.69 GB,
under whisper_small's 1.0 GB, so speech went to the CPU and stayed there (finals 2.4 s -> 50.7 s
median).  Counted once: 4.99 - (4.3 - 2.67) = 3.36 GB, and whisper fits.

The baseline is the spawn's own fresh reading (Nunba llama_config's pre-spawn read, handed over
with llm_spawn_began; verdict R1).  Rows booked or grown since the spawn are not the chat
model's (R3).  Nunba's voice gate keeps reading the whole room (llm_whole_room_gb, R2).

The manager is HARTOS's real VRAMManager; only the card's free reading is a stand-in.
"""
import importlib

import pytest

vmod = importlib.import_module('integrations.service_tools.vram_manager')

SPAWN_FREE = 7.83        # the spawn's fresh read, 12:06:03.406
MID_LOAD_FREE = 4.99     # nvidia-smi at 12:06:10.706-.870
LABELLER_GB = 0.169      # speaker-turns booked at 12:06:10.314, after the spawn


class _Card:
    def __init__(self):
        self.free = SPAWN_FREE


@pytest.fixture
def vm(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)          # the manager's own state file
    card = _Card()
    m = vmod.VRAMManager()
    m._measured = {}
    m.detect_gpu = lambda: {'cuda_available': True, 'metal_available': False,
                            'total_gb': 8.0, 'free_gb': card.free}
    m.get_free_vram = lambda: card.free
    m.refresh_gpu_info = lambda *a, **k: m.detect_gpu()
    m.card = card
    return m


def _whole(vm):
    """The room held before any of the 4B is on the card: today's figure."""
    return vm.llm_reserve_gb()


def test_the_1206_load_leaves_speech_on_the_gpu(vm):
    """RED today: no llm_spawn_began, and the hold stays the whole 4.3 GB mid-load."""
    vm.llm_start_began(on_gpu=True, mode='gpu')
    whole = _whole(vm)
    vm.llm_spawn_began(SPAWN_FREE)
    vm._allocations['speaker-turns-nemotron-3'] = LABELLER_GB
    vm.card.free = MID_LOAD_FREE
    loaded = SPAWN_FREE - MID_LOAD_FREE - LABELLER_GB
    assert vm.llm_reserve_gb() == pytest.approx(whole - loaded)
    assert vm.free_vram_for('whisper_small') == pytest.approx(MID_LOAD_FREE - whole + loaded)
    assert vm.suggest_offload_mode('whisper_small', need='live') == 'gpu'


def test_the_voice_gate_still_reads_the_whole_room_mid_load(vm):
    """Verdict R2: Nunba's _a_swap_could_make_room asks whether unloading could ever make room,
    against the card less the chat model's whole room, not what is left of it."""
    vm.llm_start_began(on_gpu=True, mode='gpu')
    whole = _whole(vm)
    vm.llm_spawn_began(SPAWN_FREE)
    vm.card.free = MID_LOAD_FREE
    assert vm.llm_whole_room_gb() == pytest.approx(whole)
    assert vm.llm_reserve_gb() < whole


def test_before_the_spawn_the_whole_room_is_held(vm, monkeypatch):
    """28 Nov 19:51 (the case the hold was made for): a 3.8 GB voice asking at 7.83 GB free,
    before the servers fill the card, is refused as today; and with no spawn said, a card that
    fills is not credited to the chat model."""
    monkeypatch.setitem(vmod.VRAM_BUDGETS, 'a_voice', (3.8, 3.8))
    vm.llm_start_began(on_gpu=True, mode='gpu')
    whole = _whole(vm)
    assert whole > 0
    assert vm.can_fit('a_voice') is False
    vm.card.free = MID_LOAD_FREE
    assert vm.llm_reserve_gb() == pytest.approx(whole)


def test_a_spawn_with_nothing_loaded_yet_holds_the_whole_room(vm, monkeypatch):
    monkeypatch.setitem(vmod.VRAM_BUDGETS, 'a_voice', (3.8, 3.8))
    vm.llm_start_began(on_gpu=True, mode='gpu')
    whole = _whole(vm)
    vm.llm_spawn_began(SPAWN_FREE)
    assert vm.llm_reserve_gb() == pytest.approx(whole)
    assert vm.can_fit('a_voice') is False


def test_a_row_booked_inside_the_window_is_not_the_chat_models(vm):
    vm.llm_start_began(on_gpu=True, mode='gpu')
    whole = _whole(vm)
    vm.llm_spawn_began(SPAWN_FREE)
    vm._allocations['a_voice'] = 1.0
    vm.card.free = SPAWN_FREE - 1.0      # only the voice's memory landed
    assert vm.llm_reserve_gb() == pytest.approx(whole)


def test_a_row_released_without_loading_does_not_shrink_the_hold(vm):
    """Verdict R3: build #28 booked tts_melotts 1.0 GB and released it 0.1 s later, never
    loaded.  Only rows added or grown since the spawn count."""
    vm.llm_start_began(on_gpu=True, mode='gpu')
    whole = _whole(vm)
    vm._allocations['tts_melotts'] = 1.0
    vm.llm_spawn_began(SPAWN_FREE)
    vm.release('tts_melotts')
    assert vm.llm_reserve_gb() == pytest.approx(whole)


def test_the_hold_stays_between_none_and_the_whole_room(vm):
    vm.llm_start_began(on_gpu=True, mode='gpu')
    whole = _whole(vm)
    vm.llm_spawn_began(SPAWN_FREE)
    vm.card.free = 0.5                   # more went than the chat model's need
    assert vm.llm_reserve_gb() == 0.0
    vm.card.free = 7.95                  # something else left the card
    assert vm.llm_reserve_gb() == pytest.approx(whole)


def test_a_spawn_that_dies_holds_the_whole_room_and_a_respawn_measures_again(vm):
    vm.llm_start_began(on_gpu=True, mode='gpu')
    whole = _whole(vm)
    vm.llm_spawn_began(SPAWN_FREE)
    vm.card.free = MID_LOAD_FREE
    vm.card.free = SPAWN_FREE            # the server died; its memory is free again
    assert vm.llm_reserve_gb() == pytest.approx(whole)
    vm.llm_spawn_began(7.5)              # the retry's own fresh read
    vm.card.free = 6.5
    assert vm.llm_reserve_gb() == pytest.approx(whole - 1.0)


def test_nothing_is_held_once_the_row_is_booked(vm):
    vm.llm_start_began(on_gpu=True, mode='gpu')
    vm.llm_spawn_began(SPAWN_FREE)
    vm.card.free = 3.0
    vm._allocations['llm'] = 4.79
    assert vm.llm_reserve_gb() == 0.0


def test_the_baseline_ends_with_the_last_start(vm):
    """Boot says a start, then the start itself: the hold, and the spawn's baseline with it,
    last until both have ended.  A later start without a spawn of its own holds the whole room."""
    vm.llm_start_began(on_gpu=True, mode='gpu')      # boot
    vm.llm_start_began(on_gpu=True, mode='gpu')      # the start
    whole = _whole(vm)
    vm.llm_spawn_began(SPAWN_FREE)
    vm.card.free = MID_LOAD_FREE
    vm.llm_start_ended(started=False)
    assert vm.llm_reserve_gb() == pytest.approx(whole - (SPAWN_FREE - MID_LOAD_FREE))
    vm.llm_start_ended(started=False)
    assert vm.llm_reserve_gb() == 0.0
    vm.llm_start_began(on_gpu=True, mode='gpu')
    assert vm.llm_reserve_gb() == pytest.approx(whole)
