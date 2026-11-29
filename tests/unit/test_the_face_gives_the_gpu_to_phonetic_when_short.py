"""The face gives the GPU up to the phonetic model when the two do not fit on it together (owner
2026-11-29: "AVATAR FORCING OR VIDEO FACE OFF WHEN PHONETIC MODEL LOADED" ... "BUT WITH MORE VRAM WE COULD
BRING THEM UP SIMULTANEOUSLY").

The rule is DATA on the catalog rows (ModelEntry.gpu_yields_to), read by model_orchestrator.load, which the
face's reply path asks too.  These tests use the REAL rows (the populators that ship them) and the REAL
matches_compute: the phonetic row also runs on the CPU, so a GPU that is short answers it 'cpu', not
'impossible' (review rv4: a rule tested against a fit the real row never produces held nothing).  The
taking is the REAL ModelLifecycleManager.request_swap (owner: "rerouting compute ... temporarily all using
existing mechanisms"; review rv_face2), with its real in-use guard.  Only the GPU reading, the process
start/stop and the person's notice channel are faked.
"""
import importlib
import time
from unittest.mock import MagicMock

import pytest

mc = importlib.import_module('integrations.service_tools.model_catalog')
mo = importlib.import_module('integrations.service_tools.model_orchestrator')
ma = importlib.import_module('integrations.service_tools.media_agent')
af = importlib.import_module('integrations.service_tools.avatarforcing_tool')
ml = importlib.import_module('integrations.service_tools.model_lifecycle')

FACE = 'video_gen-avatarforcing'
PHON = 'phonetic-pasketti'


@pytest.fixture
def world(tmp_path, monkeypatch):
    cat = mc.ModelCatalog(catalog_path=str(tmp_path / 'model_catalog.json'))
    ma.populate_videogen_catalog(cat)
    cat._populate_phonetic_models()
    gpu = {'free': 8.0}
    orch = mo.ModelOrchestrator(catalog=cat)
    orch._get_compute_state = lambda: {'vram_free_gb': gpu['free'], 'ram_free_gb': 10.0,
                                       'gpu_available': True}
    for name in ('_register_vram', '_register_lifecycle', '_register_service_tool'):
        setattr(orch, name, MagicMock(return_value=True))
    orch._release_vram = MagicMock()
    orch._deregister_service_tool = MagicMock()
    vm_mod = importlib.import_module('integrations.service_tools.vram_manager')
    refreshes = []
    monkeypatch.setattr(vm_mod.vram_manager, 'refresh_gpu_info',
                        lambda *a, **k: refreshes.append(k.get('force', a[0] if a else False)) or {})
    events = []

    def load(entry, fit):
        events.append(('load', entry.id, fit))
        gpu['free'] -= entry.vram_gb if fit == 'gpu' else 0.0
        return True

    def unload(entry):
        events.append(('unload', entry.id))
        gpu['free'] += entry.vram_gb if entry.device == 'gpu' else 0.0
    orch._dispatch_load = load
    orch._dispatch_unload = unload
    monkeypatch.setattr(mo, '_orchestrator_instance', orch)
    monkeypatch.setattr(mo.time, 'sleep', lambda s: None)  # _attempt_swap's settle wait
    notices = []
    lui = importlib.import_module('integrations.agent_engine.liquid_ui_service')
    monkeypatch.setattr(lui, 'push_agent_ui',
                        lambda agent_id, component, user_id=None: notices.append(
                            (component['title'], user_id)) or True)
    monkeypatch.setattr(af, '_face_off_told', {})

    class _NowThread:  # the face-off notice's own thread, run at once so the test can read it
        def __init__(self, target, name=None, daemon=None):
            self._target = target

        def start(self):
            self._target()
    monkeypatch.setattr(af, 'threading', type('T', (), {'Thread': _NowThread}))
    # The real lifecycle, whose stop of the face's sidecar is what RTM's stop + catalog sync do.
    mlm = ml.ModelLifecycleManager()
    by_name = {orch._lifecycle_name(cat.get(mid)): mid for mid in (FACE, PHON)}
    mlm._do_unload = lambda name: orch.unload(by_name[name])
    mlm._emit_event = lambda *a, **k: None
    restarts = []
    mlm._restart_rtm_tool = lambda name, mode: restarts.append((name, mode)) or True
    monkeypatch.setattr(vm_mod.vram_manager, 'get_free_vram', lambda: gpu['free'])
    monkeypatch.setattr(ml, 'get_model_lifecycle_manager', lambda: mlm)
    return {'cat': cat, 'orch': orch, 'gpu': gpu, 'events': events, 'refreshes': refreshes,
            'face': cat.get(FACE), 'phon': cat.get(PHON), 'mlm': mlm, 'notices': notices,
            'restarts': restarts}


def _on(w, mid, device='gpu'):
    w['cat'].mark_loaded(mid, device=device)


def test_the_rows_carry_the_rule_as_data(world):
    assert world['face'].gpu_yields_to == ['phonetic']
    assert world['cat'].get('video_gen-ltx2').gpu_yields_to == []  # only the face yields
    assert world['phon'].supports_cpu  # why a short GPU answers it 'cpu', not 'impossible'


def test_short_of_room_the_phonetic_model_takes_the_gpu_from_the_face(world):
    """The 8 GB laptop: the face holds the GPU, 1.5 GB left, the phonetic row needs more."""
    _on(world, FACE)
    world['gpu']['free'] = world['phon'].vram_gb - 0.5
    assert world['orch'].load(PHON) is world['phon']
    assert world['events'] == [('unload', FACE), ('load', PHON, 'gpu')]
    assert world['cat'].get(FACE).loaded is False
    # Review rv4: a face in an offload mode booked no VRAM, so only a FORCED reading sees its room.
    assert world['refreshes'] == [True]
    # The lifecycle's own swap: the face is queued to come back when the phonetic model idles.
    assert [(q['name'], q['evicted_for']) for q in world['mlm']._swap_queue] == [
        ('avatarforcing', PHON)]
    assert world['notices'] == [('Rerouting compute', None)]  # told, after the load (rv_face5 M1)


def _phonetic_record(w, seconds_ago):
    w['mlm']._models[PHON] = ml.ModelState(
        name=PHON, model_type='phonetic', device=ml.ModelDevice.UNLOADED,
        priority=ml.ModelPriority.IDLE, last_access_time=time.time() - seconds_ago)


def test_the_face_is_given_back_when_the_gpu_still_does_not_fit(world, monkeypatch):
    """Review rv_face5 M1: the face frees less than its row says; phonetic still goes to the CPU,
    so the face comes straight back and nobody is told the GPU was rerouted."""
    _on(world, FACE)
    world['gpu']['free'] = world['phon'].vram_gb - 0.5
    real_unload = world['orch']._dispatch_unload

    def frees_less(entry):
        real_unload(entry)
        world['gpu']['free'] -= 0.55  # it held 0.45 GB, not its row's 1.0
    world['orch']._dispatch_unload = frees_less
    world['orch'].load(PHON)
    assert world['events'][-1] == ('load', PHON, 'cpu')
    assert world['restarts'] == [('avatarforcing', 'gpu')]
    assert list(world['mlm']._swap_queue) == [] and world['notices'] == []


def test_the_face_is_given_back_when_the_phonetic_load_fails(world):
    """Review rv_face5 M1: the face was swapped out, the phonetic load failed: it comes back."""
    _on(world, FACE)
    world['gpu']['free'] = world['phon'].vram_gb - 0.5
    world['orch']._dispatch_load = lambda entry, fit: False
    assert world['orch'].load(PHON) is None
    assert world['restarts'] == [('avatarforcing', 'gpu')]
    assert list(world['mlm']._swap_queue) == [] and world['notices'] == []


def test_the_face_is_not_restored_while_phonetic_is_still_starting(world):
    """Review rv_face5 M2: a tick during phonetic's load read its OLD idle record as idle and
    restarted the face.  A record from before the swap is not "idle now"."""
    _on(world, FACE)
    _phonetic_record(world, seconds_ago=600)
    world['gpu']['free'] = world['phon'].vram_gb - 0.5
    real_load = world['orch']._dispatch_load

    def load_with_a_tick(entry, fit):
        world['gpu']['free'] += 5.0  # even with room, nothing is restored mid-load
        world['mlm']._process_swap_queue()
        world['gpu']['free'] -= 5.0
        return real_load(entry, fit)
    world['orch']._dispatch_load = load_with_a_tick
    world['orch'].load(PHON)
    assert world['restarts'] == []
    assert [q['name'] for q in world['mlm']._swap_queue] == ['avatarforcing']


def test_the_face_comes_back_when_phonetic_has_been_idle_with_room(world):
    """The swap queue's restore (review rv_face5 N6): phonetic used after the swap, then idle."""
    _on(world, FACE)
    world['gpu']['free'] = world['phon'].vram_gb - 0.5
    world['orch'].load(PHON)
    _phonetic_record(world, seconds_ago=0)  # its record, written after the swap, now idle
    world['mlm']._process_swap_queue()
    assert world['restarts'] == []  # no room yet: phonetic holds the GPU
    world['gpu']['free'] = 1.5
    world['mlm']._process_swap_queue()
    assert world['restarts'] == [('avatarforcing', 'gpu')] and list(world['mlm']._swap_queue) == []


def test_a_face_mid_reply_is_never_swapped_out(world):
    """Review rv_face2 F2: the face holds inference_guard for a whole streamed reply; a phonetic load
    then (the mic is always on) must not cut it.  The phonetic model runs where it fits now."""
    _on(world, FACE)
    world['mlm']._models['avatarforcing'] = ml.ModelState(
        name='avatarforcing', model_type='video_gen', device=ml.ModelDevice.GPU)
    world['gpu']['free'] = world['phon'].vram_gb - 0.5
    with world['mlm'].inference_guard('avatarforcing'):
        world['orch'].load(PHON)
    assert world['events'] == [('load', PHON, 'cpu')]
    assert world['cat'].get(FACE).loaded is True
    assert list(world['mlm']._swap_queue) == [] and world['notices'] == []


def test_the_face_is_not_cut_when_the_gpu_would_not_fit_anyway(world):
    """Review rv4 P2b: freeing the face must make the GPU fit, or it stays."""
    _on(world, FACE)
    world['gpu']['free'] = world['phon'].vram_gb - world['face'].vram_gb - 0.5
    world['orch'].load(PHON)
    assert ('unload', FACE) not in world['events'] and world['cat'].get(FACE).loaded is True
    assert world['events'] == [('load', PHON, 'cpu')]  # the phonetic model runs on the CPU
    assert world['notices'] == []


def test_with_room_for_both_the_face_keeps_running(world):
    _on(world, FACE)
    world['gpu']['free'] = world['phon'].vram_gb + 1.0
    world['orch'].load(PHON)
    assert world['events'] == [('load', PHON, 'gpu')] and world['cat'].get(FACE).loaded is True


def test_short_of_room_the_face_never_takes_the_gpu_from_the_phonetic_model(world):
    _on(world, PHON)
    world['gpu']['free'] = 0.5
    world['orch']._attempt_swap = MagicMock(side_effect=AssertionError('no swap at the phonetic model'))
    assert world['orch'].load(FACE) is None
    assert world['events'] == [] and world['cat'].get(PHON).loaded is True


def test_with_room_the_face_loads_beside_the_phonetic_model(world):
    _on(world, PHON)
    world['gpu']['free'] = 3.0
    assert world['orch'].load(FACE) is world['face']
    assert world['events'] == [('load', FACE, 'gpu')]


def test_a_phonetic_model_on_the_cpu_is_never_in_the_face_s_way(world):
    """Review rv4 P3b: it holds no GPU memory."""
    _on(world, PHON, device='cpu')
    world['gpu']['free'] = 0.5
    assert world['orch'].gpu_yielded_to(world['face']) is None


def _turn(w, monkeypatch, tmp_path, room):
    class _Rtm:
        def tool_enabled(self, t):
            return True

        def get_tool_port(self, t):
            return None
    monkeypatch.setattr('integrations.service_tools.runtime_manager.runtime_tool_manager', _Rtm())
    monkeypatch.setattr(af, '_can_run_here', lambda rtm: room)
    monkeypatch.setattr(af, '_portrait', lambda a: str(tmp_path / 'face.png'))
    said, setups = [], []
    monkeypatch.setattr(af, '_say', lambda rid, why: said.append(why))
    monkeypatch.setattr(af, '_start_setup', lambda rtm, rid, aid: setups.append(rid))
    audio = tmp_path / 'reply.wav'
    audio.write_bytes(b'wav')
    af.live_session(str(audio), 7, 'video', request_id='r1', user_id='u9')
    return said, setups


def test_a_video_turn_short_of_room_beside_the_phonetic_model_says_so(world, monkeypatch, tmp_path):
    _on(world, PHON)
    said, setups = _turn(world, monkeypatch, tmp_path, room=False)
    assert said == [f'{PHON} is loaded and there is no room for the face beside it'] and setups == []
    assert world['notices'] == [('Rerouting compute', 'u9')]  # the person is told, by their id
    _turn(world, monkeypatch, tmp_path, room=False)
    assert world['notices'] == [('Rerouting compute', 'u9')]  # once per stretch, not per turn


def test_a_video_turn_with_room_beside_the_phonetic_model_sets_the_face_up(world, monkeypatch, tmp_path):
    _on(world, PHON)
    said, setups = _turn(world, monkeypatch, tmp_path, room=True)
    assert setups == ['r1']


def test_the_rule_reaches_a_face_row_an_earlier_build_persisted(world):
    """The face row is persisted (Documents/Nunba/data/model_catalog.json) and the populator skips a
    row that is already there; the yield rule is its own data, so it is kept in step (override())."""
    cat = world['cat']
    cat.override(FACE, gpu_yields_to=[], vram_gb=1.7)  # an older row + an owner's admin edit
    ma.populate_videogen_catalog(cat)
    assert cat.get(FACE).gpu_yields_to == ['phonetic'] and cat.get(FACE).vram_gb == 1.7
