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

from tests.unit.face_start_marks import start_marks as _start_marks

mc = importlib.import_module('integrations.service_tools.model_catalog')
mo = importlib.import_module('integrations.service_tools.model_orchestrator')
ma = importlib.import_module('integrations.service_tools.media_agent')
af = importlib.import_module('integrations.service_tools.avatarforcing_tool')
ml = importlib.import_module('integrations.service_tools.model_lifecycle')

FACE = 'video_gen-avatarforcing'
PHON = 'phonetic-xlsr53'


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
    monkeypatch.setattr(mc, 'get_catalog', lambda: cat)  # the one catalog, as in production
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
    # The rule under test is the GPU's: the phonetic row runs on the CPU while the CPU keeps up
    # (cpu_when_live, owner 11-30), so these tests are a machine whose CPU is measured slow for
    # it, and never read this machine's own measurements.
    monkeypatch.setattr(vm_mod.vram_manager, 'cpu_keeps_up', lambda name: False)
    monkeypatch.setattr(ml, 'get_model_lifecycle_manager', lambda: mlm)
    # The GPU booking ledger: _register_vram books, a loader that runs on the CPU gives its booking
    # back (the phonetic loader, when torch has no CUDA); the REAL _still_booked reads it through
    # vram_manager.get_allocations (review rv_face5 T2).
    booked, released = set(), set()

    def register_vram(entry, fit):  # keyed as production keys it (_vram_key; review rv_face5 T3)
        if fit == 'gpu' and entry.vram_gb > 0:
            booked.add(orch._vram_key(entry))
            released.discard(orch._vram_key(entry))
        return True
    orch._register_vram = register_vram
    monkeypatch.setattr(vm_mod.vram_manager, 'get_allocations',
                        lambda: {k: 1.0 for k in booked - released})
    return {'cat': cat, 'orch': orch, 'gpu': gpu, 'events': events, 'refreshes': refreshes,
            'face': cat.get(FACE), 'phon': cat.get(PHON), 'mlm': mlm, 'notices': notices,
            'restarts': restarts, 'released': released, 'booked': booked}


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
    # Two forced readings: the load's own before its fit (a saved one goes stale when a process
    # takes memory without a booking change; msg_1796355120657_ydt6ng), then the swap's.  Review
    # rv4: a face in an offload mode booked no VRAM, so only a FORCED reading sees its room.
    assert world['refreshes'] == [True, True]
    # The lifecycle's own swap: the face is queued to come back when the phonetic model idles.
    assert [(q['name'], q['evicted_for']) for q in world['mlm']._swap_queue] == [
        ('avatarforcing', PHON)]
    assert world['notices'] == [('Rerouting compute', None)]  # told, after the load (rv_face5 M1)


def test_while_its_cpu_keeps_up_the_phonetic_model_never_takes_the_gpu_from_the_face(world,
                                                                                    monkeypatch):
    """Owner 11-30: "any AI inference in CPU which is not realtime shd not be used for a realtime
    task"; live, a GPU phonetic worker beside the 4B stalled it for 10 minutes.  While the phonetic
    model's CPU keeps up here it loads there, so the same short GPU cuts no face and tells no one."""
    vm_mod = importlib.import_module('integrations.service_tools.vram_manager')
    monkeypatch.setattr(vm_mod.vram_manager, 'cpu_keeps_up', lambda name: True)
    _on(world, FACE)
    world['gpu']['free'] = world['phon'].vram_gb - 0.5
    assert world['orch'].load(PHON) is world['phon']
    assert world['events'] == [('load', PHON, 'cpu')]
    assert world['cat'].get(FACE).loaded is True
    assert list(world['mlm']._swap_queue) == [] and world['notices'] == []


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


def test_a_phonetic_model_that_runs_on_the_cpu_cuts_no_face(world):
    """Review rv_face5 R9: torch without CUDA runs the phonetic model on the CPU, its loader gives
    the GPU booking back and returns True.  It is recorded on the CPU, the face comes back, and
    nobody is told the GPU was rerouted."""
    _on(world, FACE)
    world['gpu']['free'] = world['phon'].vram_gb - 0.5
    real_load = world['orch']._dispatch_load

    def runs_on_cpu(entry, fit):
        ok = real_load(entry, fit)
        world['released'].add(entry.id)
        return ok
    world['orch']._dispatch_load = runs_on_cpu
    assert world['orch'].load(PHON) is world['phon']
    assert world['cat'].get(PHON).device == 'cpu'
    assert world['restarts'] == [('avatarforcing', 'gpu')]
    assert list(world['mlm']._swap_queue) == [] and world['notices'] == []


def test_a_reload_whose_loader_respawns_its_worker_stays_on_the_gpu(world):
    """Review rv_face5 follow-up: Nunba's STT loader stops a running worker so it respawns at the
    chosen size, which releases a booking that stood BEFORE this load; that is not "ran on the
    CPU".  The row stays 'gpu'."""
    world['gpu']['free'] = 6.0
    world['booked'].add(PHON)  # its worker already running and booked
    real_load = world['orch']._dispatch_load

    def stop_and_respawn(entry, fit):
        world['released'].add(entry.id)  # ToolWorker.stop() releases the key
        return real_load(entry, fit)
    world['orch']._dispatch_load = stop_and_respawn
    assert world['orch'].load(PHON) is world['phon']
    assert world['cat'].get(PHON).device == 'gpu'


def test_the_face_comes_back_through_the_real_lifecycle_record(world):
    """Review rv_face5 T1: the come-back depends on the stamp the REAL _register_lifecycle writes
    after the swap (notify_access), not on a hand-written record."""
    orch = world['orch']
    orch._register_lifecycle = mo.ModelOrchestrator._register_lifecycle.__get__(orch)
    _on(world, FACE)
    world['gpu']['free'] = world['phon'].vram_gb - 0.5
    orch.load(PHON)
    rec = world['mlm']._models[orch._lifecycle_name(world['phon'])]
    assert rec.last_access_time >= world['mlm']._swap_queue[0]['timestamp']
    rec.priority = ml.ModelPriority.IDLE  # phonetic has gone idle
    world['gpu']['free'] = 1.5
    world['mlm']._process_swap_queue()
    assert world['restarts'] == [('avatarforcing', 'gpu')]


def test_a_generic_swap_is_given_back_when_its_load_fails(world, monkeypatch):
    """Review rv_face5 G1: the stale-record guard holds every queue entry, so a generic swap
    (a GPU-only row, no yield rule) followed by a failed load is undone at once, not left for the
    needed model's next use."""
    import dataclasses
    gpu_only = dataclasses.replace(world['face'], id='video_gen-gpu-only', supports_cpu=False,
                                   supports_cpu_offload=False, gpu_yields_to=[], vram_gb=2.0)
    world['cat'].register(gpu_only, persist=False)
    _on(world, FACE)  # the swap's candidate: an idle GPU face record
    world['mlm']._models['avatarforcing'] = ml.ModelState(
        name='avatarforcing', model_type='video_gen', device=ml.ModelDevice.GPU,
        priority=ml.ModelPriority.WARM)
    world['gpu']['free'] = 0.5
    real_unload = world['mlm']._do_unload

    def unload_and_free(name):
        real_unload(name)
        world['gpu']['free'] = 3.0
    world['mlm']._do_unload = unload_and_free
    world['orch']._dispatch_load = lambda entry, fit: False
    assert world['orch'].load('video_gen-gpu-only') is None
    assert world['restarts'] == [('avatarforcing', 'gpu')]
    assert list(world['mlm']._swap_queue) == []


def test_an_undo_that_cannot_restart_yet_keeps_the_face_queued(world):
    """Review rv_face5 R10: the failed load can still hold memory, so the undo's restart fails;
    the entry stays (marked undone) and the next tick with room restores it."""
    _on(world, FACE)
    world['gpu']['free'] = world['phon'].vram_gb - 0.5
    world['orch']._dispatch_load = lambda entry, fit: False
    tries = []
    world['mlm']._restart_rtm_tool = lambda name, mode: (tries.append(name), len(tries) > 1)[1]
    world['orch'].load(PHON)
    assert tries == ['avatarforcing']
    assert [(q['name'], q.get('undone')) for q in world['mlm']._swap_queue] == [
        ('avatarforcing', True)]
    world['gpu']['free'] = 1.5  # room again
    world['mlm']._process_swap_queue()
    assert tries == ['avatarforcing', 'avatarforcing'] and list(world['mlm']._swap_queue) == []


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


@pytest.fixture
def turn():
    """This thread as user u7's request; cleared after."""
    from hartos.threadlocal import thread_local_data as tld
    yield tld
    tld.set_user_id(None)
    tld.set_request_id(None)


def test_the_rerouting_card_goes_to_the_person_whose_turn_made_the_load(world, turn):
    """Review hartos-91 design_d9 finding 6: with no user_id the card goes to the node's single
    owner, which is nobody on a node with more than one person.  The real path: the speech agent's
    turn asks ensure_loaded_async, whose worker thread now carries the turn (review rv_face5)."""
    import threading
    _on(world, FACE)
    world['gpu']['free'] = world['phon'].vram_gb - 0.5
    turn.set_user_id('u7')
    turn.set_request_id('r-u7')
    world['orch'].ensure_loaded_async('phonetic', caller='test')
    for t in threading.enumerate():
        if t.name == 'ensure_loaded_phonetic':
            t.join(timeout=30)
    assert world['notices'] == [('Rerouting compute', 'u7')]


def test_a_stale_thread_user_gets_no_card(world, turn):
    """Review rv_face5: nothing clears a pooled thread's user; outside a request (no request id,
    which the request teardown clears) the card goes to the owner rule, not to a past person."""
    _on(world, FACE)
    world['gpu']['free'] = world['phon'].vram_gb - 0.5
    turn.set_user_id('u1')  # a chat this thread served earlier
    world['orch'].load(PHON)
    assert world['notices'] == [('Rerouting compute', None)]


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
    assert world['cat'].get(FACE).device == 'gpu'  # its booking stands under its own key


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


# -- Fold review F-D3-1 (hartos-91, 29 Nov): the face's setup on a GPU short of room is offered the
# orchestrator's own load, whose swap makes room, instead of refusing.  Only a model the face gives
# the GPU up to (owner 2026-11-29), or a node with no CUDA GPU, keeps a video turn heard.

class _Inline:
    """The setup's own threads, run at once (with their args) so a test reads what they did."""

    def __init__(self, target, args=(), kwargs=None, name=None, daemon=None):
        self._target, self._args, self._kwargs = target, args, kwargs or {}

    def start(self):
        self._target(*self._args, **self._kwargs)


class _CudaRtm:
    """runtime_tool_manager as the reply path sees it: a CUDA GPU, the face not running."""

    def __init__(self):
        self.vram = _start_marks(detect_gpu=lambda: {'cuda_available': True})

    def tool_enabled(self, t):
        return True

    def get_tool_port(self, t):
        return None


@pytest.fixture
def setup_world(world, monkeypatch):
    monkeypatch.setattr(af, 'threading', type('T', (), {'Thread': _Inline}))
    monkeypatch.setattr(af, '_setup', {'future': None, 'started_at': 0.0, 'failed': False})
    warmed = []
    monkeypatch.setattr(af, '_warm_when_ready', lambda rtm, port, aid: warmed.append(aid))
    world['warmed'] = warmed
    return world


def _idle_whisper_on_the_gpu(w, frees_gb):
    """An idle speech model on the GPU, the kind of model a swap may take room from."""
    w['mlm']._models['whisper'] = ml.ModelState(
        name='whisper', model_type='stt', device=ml.ModelDevice.GPU, priority=ml.ModelPriority.WARM)
    real = w['mlm']._do_unload

    def unload(name):
        if name == 'whisper':
            w['events'].append(('unload', 'whisper'))
            w['gpu']['free'] += frees_gb
            return
        real(name)
    w['mlm']._do_unload = unload


def test_a_short_gpu_makes_room_for_the_face_with_the_lifecycle_swap(setup_world, monkeypatch):
    """Live on build #12 (board 04:17Z, 29 Nov): with whisper resident (GPU 7662/8192 MiB) two
    video turns were heard; the face ran only after whisper was unloaded by hand."""
    w = setup_world
    _idle_whisper_on_the_gpu(w, 2.0)
    w['gpu']['free'] = w['face'].vram_gb - 1.0
    monkeypatch.setattr(af, '_can_run_here', lambda rtm: False)  # no room for it right now
    af._start_setup(_CudaRtm(), 'r1', 7)
    assert ('unload', 'whisper') in w['events']
    assert ('load', FACE, 'gpu') in w['events']
    # the lifecycle's own swap: whisper is queued to come back when the face idles
    assert [(q['name'], q['evicted_for']) for q in w['mlm']._swap_queue] == [('whisper', FACE)]
    assert af._setup['failed'] is False and w['warmed'] == [7]


def test_a_short_gpu_held_by_the_phonetic_model_still_refuses_the_face(setup_world):
    """load()'s own refusal beside the model the face yields to: the owner's 11-29 rule holds."""
    w = setup_world
    _on(w, PHON)
    w['gpu']['free'] = w['face'].vram_gb - 1.0
    af._start_setup(_CudaRtm(), 'r1', 7)
    assert ('load', FACE, 'gpu') not in w['events']
    assert af._setup['failed'] is True and w['warmed'] == []


def test_a_video_turn_on_a_short_gpu_with_no_yield_holder_goes_to_setup(world, monkeypatch, tmp_path):
    monkeypatch.setattr('integrations.service_tools.runtime_manager.runtime_tool_manager', _CudaRtm())
    monkeypatch.setattr(af, '_can_run_here', lambda rtm: False)
    monkeypatch.setattr(af, '_portrait', lambda a: str(tmp_path / 'face.png'))
    monkeypatch.setattr(af, '_say', lambda rid, why: None)
    setups = []
    monkeypatch.setattr(af, '_start_setup', lambda rtm, rid, aid: setups.append(rid))
    audio = tmp_path / 'reply.wav'
    audio.write_bytes(b'wav')
    af.live_session(str(audio), 7, 'video', request_id='r1', user_id='u9')
    assert setups == ['r1']
