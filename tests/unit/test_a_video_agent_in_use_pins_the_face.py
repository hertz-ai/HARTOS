"""While a video agent is in use, the face is kept through idle time (#181).

Owner 12-08: "a video agent usage shd pin the model isn;t" / "while starting or swapping itself it
shd be set".  Live (installed Nunba 5814cdd7 + HARTOS 51cd8e2e7, server.log 12-08): the face was
registered default_idle_evict, held only while a reply's face streamed, and the 600 s idle sweep
took it between turns; the next reply was "heard, not seen".

The keep is the lifecycle's EXISTING pin (ModelState.pinned), set and cleared at run time as a
temporary pin (set_pinned): owner 12-08, "a video agent in use pins the face; every model
start/swap sets its priority and a temporary or permanent pin via the lifecycle".  It used to be
set_pressure_evict_only, which VRAM pressure still took: on build #37 (8 Dec 22:26:48 IST) the
open mic's Whisper took the kept face that way (#220).  It is set when the face's setup starts it
and on every video turn.  Real ModelLifecycleManager; stand-ins for the sidecar, the
orchestrator's load and the portrait lookup.

    python -m pytest tests/unit/test_a_video_agent_in_use_pins_the_face.py --noconftest -q
"""
import concurrent.futures
import importlib
import threading
import types

import pytest

from tests.unit.face_start_marks import start_marks as _start_marks

af = importlib.import_module('integrations.service_tools.avatarforcing_tool')
ml = importlib.import_module('integrations.service_tools.model_lifecycle')
rm = importlib.import_module('integrations.service_tools.runtime_manager')


@pytest.fixture
def mlm(tmp_path, monkeypatch):
    """A fresh lifecycle manager with the face tracked on the GPU, the one the face tool asks."""
    monkeypatch.setattr(ml, 'LIFECYCLE_STATE_FILE', tmp_path / 'lifecycle_state.json')
    m = ml.ModelLifecycleManager()
    m._models[af.TOOL] = ml.ModelState(name=af.TOOL, model_type='video_gen',
                                       device=ml.ModelDevice.GPU)
    monkeypatch.setattr(ml, 'get_model_lifecycle_manager', lambda: m)
    monkeypatch.setattr(af, '_setup', {'started_at': 0.0, 'failed': False, 'future': None})
    monkeypatch.setattr(af, '_portraits', {})
    monkeypatch.setattr(af, '_backoff', {'until': 0.0})
    return m


def _kept(m) -> bool:
    """The keep is the record's pin (#220: it was kept_through_idle, which pressure ignores)."""
    return m._models[af.TOOL].pinned


def test_a_setup_that_starts_the_face_keeps_it_through_idle(mlm, monkeypatch):
    """The face's start (the orchestrator's load returned its row) sets the keep.
    Red today: _start_setup's _done (avatarforcing_tool :623-642) sets nothing."""
    started = []

    def _thread(*a, **k):
        t = threading.Thread(*a, **k)
        started.append(t)
        return t
    monkeypatch.setattr(af, 'threading', types.SimpleNamespace(Thread=_thread))
    monkeypatch.setattr(af, '_warm_when_ready', lambda rtm, port, aid: None)
    fut = concurrent.futures.Future()
    monkeypatch.setattr(af, '_begin_load', lambda: fut)

    class _R:
        vram = _start_marks()

        def get_tool_port(self, tool):
            return 5123
    assert not _kept(mlm)
    af._start_setup(_R(), 'req1', 7)
    fut.set_result(object())          # the row, loaded
    for t in started:
        t.join(timeout=5)
    assert _kept(mlm)


def test_a_failed_setup_sets_no_keep(mlm, monkeypatch):
    """A load that returned no row started nothing: nothing to keep."""
    fut = concurrent.futures.Future()
    monkeypatch.setattr(af, '_begin_load', lambda: fut)
    af._start_setup(types.SimpleNamespace(get_tool_port=lambda t: None, vram=_start_marks()),
                    'req1', 7)
    fut.set_result(None)
    assert not _kept(mlm)


class _Resp:
    status_code = 200

    def json(self):
        return {'sid': 'abcdef012345', 'frames': 25, 'fps': 25}


def test_a_video_turn_keeps_the_face_through_idle(mlm, monkeypatch, tmp_path):
    """Every video turn the face serves sets the keep (beside the access stamp it already made).
    Red today: live_session (:738-742) only calls notify_access."""
    face = tmp_path / 'face.png'
    face.write_bytes(b'png')
    audio = tmp_path / 'a.wav'
    audio.write_bytes(b'wav')
    monkeypatch.setattr(rm.runtime_tool_manager, 'tool_enabled', lambda t: True)
    monkeypatch.setattr(rm.runtime_tool_manager, 'get_tool_port', lambda t: 4321)
    monkeypatch.setattr('core.teacher_avatar.image_reference', lambda a: str(face))
    monkeypatch.setattr(af, '_record_last_run', lambda port: None)
    monkeypatch.setattr(af, '_hold_while_streaming', lambda *a, **k: None)
    monkeypatch.setattr('integrations.service_tools.avatarforcing_idle.cancel_idle', lambda: False)
    monkeypatch.setattr('core.http_pool.pooled_post_once', lambda url, timeout=None, json=None: _Resp())
    assert not _kept(mlm)
    out = af.live_session(str(audio), 7, 'video', request_id='r1')
    assert out and out['sid'] == 'abcdef012345'
    assert _kept(mlm)


def test_the_kept_face_survives_the_idle_sweep_and_pressure(mlm):
    """What the keep buys, read from the lifecycle's own phases: past its idle timeout a kept face
    is left by the idle sweep AND by VRAM pressure.  CHANGED by the owner's 12-08 rule, "a video
    agent in use pins the face; every model start/swap sets its priority and a temporary or
    permanent pin via the lifecycle": this test used to be ..._and_not_pressure and asserted that
    pressure took the kept face (the #181 keep was set_pressure_evict_only), which is how the open
    mic's Whisper took it on build #37, 8 Dec 22:26:48 IST (#220).  Red on the old keep: no
    set_pinned (AttributeError)."""
    mlm.set_pinned(af.TOOL, True)
    state = mlm._models[af.TOOL]
    state.last_access_time = 1.0          # long past its idle timeout
    unloaded = []
    mlm._do_unload = lambda name: unloaded.append(name)
    mlm._do_offload_to_cpu = lambda name: unloaded.append(name)
    mlm._update_priorities()
    mlm._evict_idle_models()
    assert unloaded == []
    calls = iter([True, False])
    mlm._detect_vram_pressure = lambda: next(calls, False)
    mlm._respond_to_vram_pressure()
    assert unloaded == []


def test_a_pinned_face_leaves_the_open_mics_whisper_running(mlm):
    """The pin's consequence on an 8 GB card (#220): pressure from the open mic's Whisper takes
    neither the pinned face nor Whisper (the mic holds it: inference_guard, counts_as_use=False),
    and frees room from an unpinned model, in the lifecycle's own order.  Where Whisper starts is
    not the pin's business: the placement ladder puts it on the CPU when the free VRAM (the face's
    booking already out of it) is short (whisper_tool._stt_placement,
    test_whisper_never_starts_on_a_card_it_does_not_fit), so the person is still heard.
    Red on the old keep: no set_pinned."""
    mlm.set_pinned(af.TOOL, True)
    mlm._models[af.TOOL].last_access_time = 1.0
    mlm._models['whisper_small'] = ml.ModelState(name='whisper_small', model_type='stt',
                                                 device=ml.ModelDevice.GPU)
    mlm._models['tts-idle-voice'] = ml.ModelState(name='tts-idle-voice', model_type='tts',
                                                  device=ml.ModelDevice.GPU,
                                                  last_access_time=1.0)
    taken = []
    mlm._do_unload = lambda name: taken.append(('unload', name))
    mlm._do_offload_to_cpu = lambda name: taken.append(('offload', name))
    with mlm.inference_guard('whisper_small', counts_as_use=False):
        mlm._update_priorities()
        calls = iter([True, True, False])
        mlm._detect_vram_pressure = lambda: next(calls, False)
        mlm._respond_to_vram_pressure()
    assert [n for _, n in taken] == ['tts-idle-voice']


def test_a_temporary_pin_is_not_saved_so_a_restart_ends_it(mlm, tmp_path):
    """The keep's pin is temporary: the quiet-period timer that ends it is not saved, so the pin
    is not either (a restart ends the keep, as before).  A permanent pin is still saved.  Red on
    the old code: no set_pinned; and the saved state wrote every pin."""
    import json
    import time
    mlm.set_pinned(af.TOOL, True)
    mlm._models[af.TOOL].last_access_time = time.time()
    mlm._models['vlm-qwen08b'] = ml.ModelState(name='vlm-qwen08b', model_type='vlm',
                                               device=ml.ModelDevice.GPU, pinned=True,
                                               last_access_time=time.time())
    mlm._persist_state_to_disk(force=True)
    saved = json.loads((tmp_path / 'lifecycle_state.json').read_text(encoding='utf-8'))['models']
    assert saved[af.TOOL]['pinned'] is False
    assert saved['vlm-qwen08b']['pinned'] is True


def test_ending_the_keep_never_clears_a_permanent_pin(mlm):
    """Only the pin the keep set is cleared: a model pinned by its row (permanent) stays pinned
    when a keep on it ends.  Red on the old code: no set_pinned."""
    mlm._models[af.TOOL].pinned = True    # e.g. its catalog row's own pin
    mlm.set_pinned(af.TOOL, True)
    mlm.set_pinned(af.TOOL, False)
    assert mlm._models[af.TOOL].pinned


def test_a_keep_set_before_the_face_is_tracked_is_taken_by_its_registration(mlm):
    """An agent opened before the face runs sets the keep first (agent_opened); the face's
    registration (ModelOrchestrator._register_lifecycle) takes it as a temporary pin, so the keep's
    end clears it.  Red on the old code: no set_pinned."""
    from integrations.service_tools.model_catalog import ModelEntry
    from integrations.service_tools.model_orchestrator import ModelOrchestrator
    del mlm._models[af.TOOL]
    mlm.set_pinned(af.TOOL, True)                      # staged: not tracked yet
    entry = ModelEntry(id='video_gen-avatarforcing', name='AvatarForcing',
                       model_type='video_gen')
    entry.device = 'gpu'
    ModelOrchestrator.__new__(ModelOrchestrator)._register_lifecycle(entry)
    state = mlm._models[af.TOOL]
    assert state.pinned and state.pin_temporary
    mlm.set_pinned(af.TOOL, False)
    assert not mlm._models[af.TOOL].pinned


def test_a_rebuild_of_the_running_face_keeps_its_temporary_pin(mlm):
    """A (re)start's rebuild of the record (_on_tool_started) does not end the keep.  On #37 the
    face registered twice at 22:18:35, the second time without the keep (a record rebuilt after the
    first registration had taken the staged flag); only _keep_face's set 4 ms later put it back.
    Red on the old code: no set_pinned; and the rebuild carried no pin from the standing record."""
    mlm.set_pinned(af.TOOL, True)
    mlm._on_tool_started(af.TOOL, device='gpu')
    state = mlm._models[af.TOOL]
    assert state.pinned and state.pin_temporary


def test_a_face_taken_by_vram_pressure_says_why_in_the_log(mlm, caplog):
    """#220 (build #37, 8 Dec 22:26:48 IST): the open mic loaded speech on the GPU (1.02 GB free),
    VRAM pressure took the kept face, and the log showed only "Killed avatarforcing" and
    "Lifecycle: unloaded", so the loss read as a crash with no error.  The CPU-pressure and idle
    paths name their reason; the VRAM-pressure path must too.  Red today:
    _respond_to_vram_pressure logs nothing before _do_unload.  Since the keep became a pin (the
    set_pinned tests above), pressure takes the face only once its keep has ended, as here."""
    mlm._models[af.TOOL].last_access_time = 1.0
    mlm._do_unload = lambda name: True
    mlm._update_priorities()
    calls = iter([True, False])
    mlm._detect_vram_pressure = lambda: next(calls, False)
    with caplog.at_level('INFO', logger=ml.logger.name):
        mlm._respond_to_vram_pressure()
    assert any(af.TOOL in r.getMessage() and 'VRAM pressure' in r.getMessage()
               for r in caplog.records), [r.getMessage() for r in caplog.records]
