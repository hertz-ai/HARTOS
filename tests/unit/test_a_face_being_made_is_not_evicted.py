"""A reply's face holds the lifecycle's in-use count while it is being made (critic review, 29 Nov).

live_session only called notify_access, so a face being streamed was WARM with no active work, and
request_swap / ensure_inference_headroom may evict that: the stream ended early and the rest of the
spoken reply was lost.  _hold_while_streaming takes model_lifecycle.inference_guard for THIS
session's lifetime (the sidecar's /health names the session it is generating) and lets go when the
face is kept, when it stops, when no viewer comes, or at a bound.
"""
import contextlib
import importlib

import pytest

af = importlib.import_module('integrations.service_tools.avatarforcing_tool')


class _Lifecycle:
    def __init__(self):
        self.active = 0
        self.peak = 0

    @contextlib.contextmanager
    def inference_guard(self, tool):
        assert tool == 'avatarforcing'
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            yield
        finally:
            self.active -= 1


class _Health:
    def __init__(self, running, sid=None):
        self.running, self.sid = running, sid

    def json(self):
        return {'ok': True, 'ready': True, 'running': self.running,
                'sid': self.sid if self.running else None}


@pytest.fixture
def world(monkeypatch, tmp_path):
    life = _Lifecycle()
    monkeypatch.setattr('integrations.service_tools.model_lifecycle.get_model_lifecycle_manager',
                        lambda: life)
    monkeypatch.setattr(af, 'face_output_dir', lambda: tmp_path)
    monkeypatch.setattr(af, '_measured_rtf', lambda: 1.0)
    monkeypatch.setattr(af.time, 'sleep', lambda s: None)
    return life, tmp_path


def _health(monkeypatch, answers, on_call=None):
    calls = []

    def get(url, timeout=None):
        calls.append(url)
        if on_call:
            on_call(len(calls))
        running, sid = answers[min(len(calls), len(answers)) - 1]
        return _Health(running, sid)
    monkeypatch.setattr('core.http_pool.pooled_get', get)
    return calls


OURS, OTHER = 'abc123', 'zzz999'


def test_the_face_is_held_while_it_streams_and_let_go_when_it_is_kept(world, monkeypatch):
    life, out = world
    seen = []

    def on_call(n):
        seen.append(life.active)  # the hold is on while the sidecar is asked
        if n == 3:
            (out / f'{OURS}.mp4').write_bytes(b'face')  # the sidecar keeps the finished face
    calls = _health(monkeypatch, [(True, OURS)] * 4, on_call)
    af._hold_while_streaming(4321, OURS, 100, 25)
    assert seen == [1, 1, 1] and life.active == 0 and len(calls) == 3


def test_another_face_running_first_is_a_wait_not_ours(world, monkeypatch):
    """Review of the fix: a shared 'running' let go too early on back-to-back replies."""
    life, _ = world
    # another reply's face, then the sidecar free a moment, then ours, then ours done
    calls = _health(monkeypatch, [(True, OTHER), (True, OTHER), (False, None),
                                  (True, OURS), (True, OURS), (False, None)])
    af._hold_while_streaming(4321, OURS, 100, 25)
    assert len(calls) == 6 and life.peak == 1 and life.active == 0


def test_a_viewer_that_never_comes_does_not_pin_the_model(world, monkeypatch):
    life, _ = world
    clock = iter(range(0, 100_000, 10))  # 10 s per look
    monkeypatch.setattr(af.time, 'monotonic', lambda: next(clock))
    calls = _health(monkeypatch, [(False, None)])
    af._hold_while_streaming(4321, OURS, 100, 25)  # free sidecar, no viewer: start grace 30 s
    assert life.active == 0 and 1 <= len(calls) <= 4


def test_a_face_far_slower_than_measured_is_let_go(world, monkeypatch):
    life, _ = world
    clock = iter(range(0, 100_000, 10))
    monkeypatch.setattr(af.time, 'monotonic', lambda: next(clock))
    calls = _health(monkeypatch, [(True, OURS)])  # ours runs and never ends
    af._hold_while_streaming(4321, OURS, 100, 25)  # 4 s at 1.0x: bound 2*4 + 30 = 38 s of ours
    assert life.active == 0 and len(calls) <= 8


def test_a_sidecar_that_is_gone_ends_the_hold(world, monkeypatch):
    life, _ = world

    def boom(url, timeout=None):
        raise ConnectionError('refused')
    monkeypatch.setattr('core.http_pool.pooled_get', boom)
    af._hold_while_streaming(4321, OURS, 100, 25)
    assert life.peak == 1 and life.active == 0


def test_a_held_face_is_not_swapped_out_by_the_real_lifecycle(monkeypatch):
    """The real manager's request_swap reads the in-use count the hold sets (review should-fix)."""
    ml = importlib.import_module('integrations.service_tools.model_lifecycle')
    mgr = ml.ModelLifecycleManager()
    mgr._on_tool_started('avatarforcing', device='gpu', offload_mode='gpu', model_type='video_gen')
    unloaded = []
    monkeypatch.setattr(mgr, '_do_unload', lambda name: unloaded.append(name))
    monkeypatch.setattr(mgr, '_emit_event', lambda *a, **k: None)
    with mgr.inference_guard('avatarforcing'):
        assert mgr.request_swap('some_other_model') is False
    assert unloaded == []
    assert mgr.request_swap('some_other_model') is True and unloaded == ['avatarforcing']


def test_an_open_session_starts_the_hold(monkeypatch, tmp_path):
    """live_session's success path hands the session to the hold (one thread per reply's face)."""
    started = []

    class _T:
        def __init__(self, target=None, args=(), name=None, daemon=None):
            self.target, self.args, self.name = target, args, name

        def start(self):
            started.append((self.target, self.args, self.name))

    import types
    monkeypatch.setattr(af, 'threading', types.SimpleNamespace(Thread=_T, Lock=af.threading.Lock))
    portrait = tmp_path / 'face.png'
    portrait.write_bytes(b'png')
    audio = tmp_path / 'reply.wav'
    audio.write_bytes(b'wav')
    monkeypatch.setattr(af, '_portrait', lambda a: str(portrait))

    class _Rtm:
        def tool_enabled(self, t):
            return True

        def get_tool_port(self, t):
            return 4321
    monkeypatch.setattr('integrations.service_tools.runtime_manager.runtime_tool_manager', _Rtm())
    monkeypatch.setattr(af, '_record_last_run', lambda port: None)

    class _Post:
        status_code = 200

        def json(self):
            return {'sid': OURS, 'frames': 100, 'fps': 25}
    monkeypatch.setattr('core.http_pool.pooled_post_once', lambda *a, **k: _Post())
    got = af.live_session(str(audio), 7, 'video', request_id='r1')
    assert got == {'sid': OURS, 'frames': 100, 'fps': 25}
    assert started == [(af._hold_while_streaming, (4321, OURS, 100, 25), 'avatar-face-hold')]
