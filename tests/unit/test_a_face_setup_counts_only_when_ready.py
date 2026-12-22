"""A face setup counts only when its model is ready (critic review, 29 Nov, finding 3).

stream_server prints PORT= before it loads the model, and the runtime manager reports the tool
running once the socket accepts, so _start_setup recorded success for a sidecar that then died
while loading: the 600 s failure back-off never applied, every video turn 120 s later started it
again, and the warm thread polled the dead port for 300 s.  Now the setup is done only when
/health says ready; a sidecar that stops answering, or never gets ready, is a failed setup.
"""
import importlib

import pytest

af = importlib.import_module('integrations.service_tools.avatarforcing_tool')
rm = importlib.import_module('integrations.service_tools.runtime_manager')
vmod = importlib.import_module('integrations.service_tools.vram_manager')


def _vram():
    """A real VRAMManager, where the setup's start mark lives (#305, rv_jvface F1); only the GPU
    probe is a stand-in, as tests/unit/test_a_booked_model_on_its_way_holds_its_room.py builds it."""
    vm = vmod.VRAMManager()
    vm._measured = {}
    vm._measured_declared = {}
    vm.get_free_vram = lambda: 8.0
    vm.detect_gpu = lambda: {'cuda_available': True, 'metal_available': False}
    return vm


class _Health:
    def __init__(self, ready):
        self.ready = ready

    def json(self):
        return {'ok': True, 'ready': self.ready, 'running': False}


class _Rtm:
    """The runtime manager as the face sees it: no port answered, its process alive."""

    def __init__(self):
        self.vram = _vram()

    def get_tool_port(self, tool):
        return None

    def has_live_process(self, tool):
        return True


@pytest.fixture
def setup_state(monkeypatch):
    state = {'started_at': 0.0, 'failed': False, 'future': None}
    monkeypatch.setattr(af, '_setup', state)
    monkeypatch.setattr(af.time, 'sleep', lambda s: None)
    warmed = []
    monkeypatch.setattr('integrations.service_tools.avatarforcing_idle.warm_session',
                        lambda aid, port: warmed.append((aid, port)) or True)
    return state, warmed


def _health(monkeypatch, answers):
    calls = []

    def get(url, timeout=None):
        calls.append(url)
        a = answers[min(len(calls), len(answers)) - 1]
        if isinstance(a, Exception):
            raise a
        return _Health(a)
    monkeypatch.setattr('core.http_pool.pooled_get', get)
    return calls


def test_a_sidecar_that_dies_while_loading_is_a_failed_setup(setup_state, monkeypatch):
    state, warmed = setup_state
    clock = iter(range(0, 100_000))  # a second per look
    monkeypatch.setattr(af.time, 'monotonic', lambda: next(clock))
    failed_at = []
    real = af._setup_did_not_finish
    monkeypatch.setattr(af, '_setup_did_not_finish',
                        lambda why: failed_at.append(len(calls)) or real(why))
    calls = _health(monkeypatch, [False, False] + [ConnectionError('refused')])
    af._warm_when_ready(_Rtm(), 5123, 7)
    assert state['failed'] is True and state['started_at'] > 0  # the 600 s back-off applies
    assert warmed == [] and failed_at == [2 + af.DEAD_AFTER_REFUSALS]  # said once, promptly


def test_timeouts_during_a_slow_load_are_not_death(setup_state, monkeypatch):
    """Review of the fix: a load holding the GIL times /health out; only a refusal is death."""
    import requests
    state, warmed = setup_state
    _health(monkeypatch, [requests.exceptions.ReadTimeout('busy')] * 8 + [True])
    af._warm_when_ready(_Rtm(), 5123, 7)
    assert state['failed'] is False and warmed == [(7, 5123)]


def test_a_restart_on_a_new_port_that_comes_up_clears_the_failure(setup_state, monkeypatch):
    """The lifecycle restarts a crashed sidecar itself, possibly on another port."""
    state, warmed = setup_state
    ports = iter([None] * 7 + [6000] * 50)

    class _R(_Rtm):
        def get_tool_port(self, tool):
            return next(ports)
    seen = []

    def get(url, timeout=None):
        seen.append(url)
        if ':5123/' in url:
            raise ConnectionError('refused')
        return _Health(True)
    monkeypatch.setattr('core.http_pool.pooled_get', get)
    af._warm_when_ready(_R(), 5123, 7)
    assert state['failed'] is False and warmed == [(7, 6000)]
    assert any(':6000/' in u for u in seen)


def test_one_refused_look_is_not_death(setup_state, monkeypatch):
    state, warmed = setup_state
    _health(monkeypatch, [False, ConnectionError('busy'), False, True])
    af._warm_when_ready(_Rtm(), 5123, 7)
    assert state['failed'] is False and warmed == [(7, 5123)]


def test_a_model_never_ready_in_time_is_a_failed_setup(setup_state, monkeypatch):
    state, warmed = setup_state
    clock = iter(range(0, 100_000, 60))  # a minute per look
    monkeypatch.setattr(af.time, 'monotonic', lambda: next(clock))
    _health(monkeypatch, [False])
    af._warm_when_ready(_Rtm(), 5123, 7)
    assert state['failed'] is True and warmed == []


def test_ready_with_no_avatar_is_a_done_setup_and_warms_nothing(setup_state, monkeypatch):
    state, warmed = setup_state
    _health(monkeypatch, [False, True])
    af._warm_when_ready(_Rtm(), 5123, None)
    assert state['failed'] is False and warmed == []


def test_no_port_is_a_failed_setup(setup_state, monkeypatch):
    state, _ = setup_state
    monkeypatch.setattr('core.http_pool.pooled_get', lambda *a, **k: pytest.fail('nothing to ask'))
    af._warm_when_ready(_Rtm(), None, 7)
    assert state['failed'] is True


def test_every_setup_is_confirmed_even_without_an_avatar(monkeypatch):
    """The readiness check runs for any setup that returned, not only one a video turn named."""
    import concurrent.futures
    import threading
    import types
    started = []

    def _thread(*a, **k):
        t = threading.Thread(*a, **k)
        started.append(t)
        return t
    monkeypatch.setattr(af, 'threading', types.SimpleNamespace(Thread=_thread))
    monkeypatch.setattr(af, '_can_run_here', lambda rtm: True)
    monkeypatch.setattr(af, '_setup', {'future': None, 'started_at': 0.0, 'failed': False})
    ran = []
    monkeypatch.setattr(af, '_warm_when_ready', lambda rtm, port, aid: ran.append((port, aid)))
    fut = concurrent.futures.Future()
    monkeypatch.setattr(af, '_begin_load', lambda: fut)  # the orchestrator's load (F-D3-1)

    class _R(_Rtm):
        def get_tool_port(self, tool):  # where the loaded row's server listens
            return 5123
    af._start_setup(_R(), 'req1')  # no avatar
    fut.set_result(object())  # the row, loaded
    for t in started:
        t.join(timeout=5)
    assert ran == [(5123, None)]


# ── One record of "the setup is still on its way" (rv_jvface F1, #305's start mark) ──

def _setup_rig(monkeypatch):
    """_start_setup with the orchestrator's load and the warm thread as stand-ins: each load is a
    Future the test finishes; the warm is still running (it never ends the mark)."""
    import concurrent.futures
    import types
    monkeypatch.setattr(af, '_setup', {'future': None, 'started_at': 0.0, 'failed': False})
    monkeypatch.setattr(af, '_keep_face', lambda *a, **k: None)
    monkeypatch.setattr(af, 'threading', types.SimpleNamespace(
        Thread=lambda *a, **k: types.SimpleNamespace(start=lambda: None)))
    loads, said, now = [], [], [1000.0]

    def begin():
        loads.append(concurrent.futures.Future())
        return loads[-1]
    monkeypatch.setattr(af, '_begin_load', begin)
    monkeypatch.setattr(af, '_say', lambda rid, why: said.append((rid, why)))
    monkeypatch.setattr(af.time, 'time', lambda: now[0])
    return loads, said, now


def test_a_turn_while_the_model_still_loads_starts_no_second_setup(monkeypatch):
    """15 Dec 11:49:05 a setup began; its load's Future ended when the server came up (11:49:41)
    while the model still loaded, and a video turn 156 s after the start began a SECOND setup at
    11:51:41, whose "started on port None" failed the setup and shut the face out for 10 min."""
    loads, said, now = _setup_rig(monkeypatch)
    rtm = _Rtm()
    af._start_setup(rtm, 'r1', 7)
    loads[0].set_result(object())  # the server is up; its model loads on
    now[0] += 156.5
    af._start_setup(rtm, 'r2', 7)
    assert len(loads) == 1
    assert said[-1] == ('r2', 'not running; its setup is still running')


@pytest.mark.parametrize('outcome', ['no-warm-thread', 'load-failed'])
def test_a_setup_that_ends_without_a_warm_shuts_no_later_setup(monkeypatch, outcome):
    """A done-callback cannot raise to anyone: a warm thread that could not start (no thread can
    be made, the memory pressure of 15 Dec) or a failed load must still end the mark, or every
    later setup would answer "still running" until the app restarts (rv_jvface F2)."""
    import types
    loads, said, now = _setup_rig(monkeypatch)

    class _NoThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")
    monkeypatch.setattr(af, 'threading', types.SimpleNamespace(Thread=_NoThread))
    rtm = _Rtm()
    af._start_setup(rtm, 'r1', 7)
    assert rtm.vram.start_under_way(af.TOOL)
    loads[0].set_result(object() if outcome == 'no-warm-thread' else None)
    assert not rtm.vram.start_under_way(af.TOOL)


# ── A face whose process is gone is dead at once, on the runtime manager's own answer ──

class _Exited:
    """The face's launcher after its model process crashed (15 Dec 11:51: 0xC0000005)."""
    pid = 24784

    def poll(self):
        return 3221225477


@pytest.mark.parametrize('gone', ['exited', 'popped'])
def test_a_face_gone_while_loading_is_a_failed_setup_within_a_few_looks(setup_state, monkeypatch,
                                                                        gone):
    """15 Dec the warm polled the dead face's port from about 11:51:47 to 11:54:42: its looks
    timed out instead of being refused, and a timeout is not death.  No live process (it
    exited, or the lifecycle already popped it, model_lifecycle phase 10) is death (rv_jvface
    T2/T2b, F3).  Real RuntimeToolManager: its own exit rule answers."""
    import requests
    state, warmed = setup_state
    clock = iter(range(0, 100_000))  # a second per look
    monkeypatch.setattr(af.time, 'monotonic', lambda: next(clock))
    rtm = rm.RuntimeToolManager(storage=object(), vram=_vram())
    rtm._ports[af.TOOL] = 60117
    if gone == 'exited':
        rtm._processes[af.TOOL] = _Exited()
    failed_at = []
    real = af._setup_did_not_finish
    monkeypatch.setattr(af, '_setup_did_not_finish',
                        lambda why: failed_at.append(len(calls)) or real(why))
    calls = _health(monkeypatch, [requests.exceptions.ReadTimeout('no answer')])
    af._warm_when_ready(rtm, 60117, 7)
    assert state['failed'] is True and warmed == []
    assert failed_at == [af.DEAD_AFTER_REFUSALS]  # said once, after five looks, not at 300 s


class _Alive:
    pid = 24784

    def poll(self):
        return None


def test_a_live_face_that_accepts_nothing_yet_is_still_loading(setup_state, monkeypatch):
    """14 Dec 20:41:50 and 20:42:28 the runtime manager said "NOTHING accepts" on a face that was
    loading and became ready on the same port at 20:42:41: its accept answer is not death, and
    timeouts while its process lives are a load holding the GIL (rv_jvface T3)."""
    import requests
    import socket
    state, warmed = setup_state
    with socket.socket() as s:  # a port nothing listens on
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    rtm = rm.RuntimeToolManager(storage=object(), vram=_vram())
    rtm._processes[af.TOOL] = _Alive()
    rtm._ports[af.TOOL] = port
    assert rtm.get_tool_port(af.TOOL) is None  # "NOTHING accepts", as on 14 Dec
    _health(monkeypatch, [requests.exceptions.ReadTimeout('busy')] * 8 + [True])
    af._warm_when_ready(rtm, port, 7)
    assert state['failed'] is False and warmed == [(7, port)]
