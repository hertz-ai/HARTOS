"""While a video agent is in use, the face is kept through idle time (#181).

Owner 12-08: "a video agent usage shd pin the model isn;t" / "while starting or swapping itself it
shd be set".  Live (installed Nunba 5814cdd7 + HARTOS 51cd8e2e7, server.log 12-08): the face was
registered default_idle_evict, held only while a reply's face streamed, and the 600 s idle sweep
took it between turns; the next reply was "heard, not seen".

The keep is the lifecycle's EXISTING runtime keep, set_pressure_evict_only (model_lifecycle :3070,
ModelState.kept_through_idle): the idle sweep never takes the face, VRAM pressure still may (lane
rule: on 8 GB pressure must still be able to free room for speech).  It is set when the face's
setup starts it and on every video turn.  Real ModelLifecycleManager; stand-ins for the sidecar,
the orchestrator's load and the portrait lookup.

    python -m pytest tests/unit/test_a_video_agent_in_use_pins_the_face.py --noconftest -q
"""
import concurrent.futures
import importlib
import threading
import types

import pytest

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
    return m._models[af.TOOL].kept_through_idle()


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
    af._start_setup(types.SimpleNamespace(get_tool_port=lambda t: None), 'req1', 7)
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


def test_the_kept_face_survives_the_idle_sweep_and_not_pressure(mlm):
    """What the keep buys, read from the lifecycle's own phases: past its idle timeout a kept face
    is IDLE, not EVICTABLE, so the idle sweep leaves it; VRAM pressure still takes an IDLE face
    that cannot offload (_respond_to_vram_pressure).  Guard on the existing mechanism."""
    mlm.set_pressure_evict_only(af.TOOL, True)
    state = mlm._models[af.TOOL]
    state.last_access_time = 1.0          # long past its idle timeout
    unloaded = []
    mlm._do_unload = lambda name: unloaded.append(name)
    mlm._update_priorities()
    assert state.priority == ml.ModelPriority.IDLE
    mlm._evict_idle_models()
    assert unloaded == []
    calls = iter([True, False])
    mlm._detect_vram_pressure = lambda: next(calls, False)
    mlm._respond_to_vram_pressure()
    assert unloaded == [af.TOOL]
