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


class _Health:
    def __init__(self, ready):
        self.ready = ready

    def json(self):
        return {'ok': True, 'ready': self.ready, 'running': False}


class _Rtm:
    def get_tool_port(self, tool):
        return None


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

    class _R:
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

    class _R:
        def get_tool_port(self, tool):  # where the loaded row's server listens
            return 5123
    af._start_setup(_R(), 'req1')  # no avatar
    fut.set_result(object())  # the row, loaded
    for t in started:
        t.join(timeout=5)
    assert ran == [(5123, None)]
