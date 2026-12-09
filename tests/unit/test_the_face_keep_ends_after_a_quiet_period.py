"""The face's keep ends after a quiet period, and every use restarts that period (#181).

Owner's #181 direction (A_task, 12-08): the keep a video agent in use sets ends "on close/switch-away
or after a quiet period using an existing idle constant".  The period is voiceprint.IDLE_S (a person
silent this long starts a fresh set of voices), longer than the face's own idle timeout, so the
keep outlasts it.  When it ends, the face is no longer kept, as an open of an agent with no face
ends it.  A fake timer (no sleeps) and a real ModelLifecycleManager.

    python -m pytest tests/unit/test_the_face_keep_ends_after_a_quiet_period.py --noconftest -q
"""
import importlib

import pytest

af = importlib.import_module('integrations.service_tools.avatarforcing_tool')
ml = importlib.import_module('integrations.service_tools.model_lifecycle')
vp = importlib.import_module('integrations.audio.voiceprint')


class _FakeTimer:
    """threading.Timer's surface: made, started, cancelled; fire() runs it as the timer would."""
    made = []

    def __init__(self, interval, function, args=None, kwargs=None):
        self.interval, self.function = interval, function
        self.args, self.kwargs = args or (), kwargs or {}
        self.started = self.cancelled = False
        self.daemon = False
        _FakeTimer.made.append(self)

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True

    def fire(self):
        self.function(*self.args, **self.kwargs)


@pytest.fixture
def mlm(tmp_path, monkeypatch):
    monkeypatch.setattr(ml, 'LIFECYCLE_STATE_FILE', tmp_path / 'lifecycle_state.json')
    m = ml.ModelLifecycleManager()
    m._models[af.TOOL] = ml.ModelState(name=af.TOOL, model_type='video_gen',
                                       device=ml.ModelDevice.GPU)
    monkeypatch.setattr(ml, 'get_model_lifecycle_manager', lambda: m)
    _FakeTimer.made = []
    monkeypatch.setattr(af, 'Timer', _FakeTimer)
    monkeypatch.setattr(af, '_keep_period', {'timer': None, 'n': 0})
    return m


def _kept(m) -> bool:
    """The keep is the record's temporary pin (#220, owner 12-08: "a video agent in use pins the
    face"); it was kept_through_idle, which VRAM pressure ignored."""
    return m._models[af.TOOL].pinned


def test_the_quiet_period_ends_the_keep(mlm):
    """Red today: avatarforcing_tool has no Timer and no quiet period (the keep never ends on its
    own: monkeypatch.setattr(af, 'Timer', ...) raises AttributeError)."""
    af._keep_face(True)
    assert _kept(mlm)
    [timer] = _FakeTimer.made
    assert timer.started and timer.daemon
    assert timer.interval == vp.IDLE_S
    timer.fire()                       # the person was silent for the whole period
    assert not _kept(mlm)


def test_a_use_before_the_period_ends_restarts_it(mlm):
    """A second use (a video turn, an agent's open) cancels the first period and starts a new one;
    the first timer, had it already begun to run, ends nothing.  Red today: as above."""
    af._keep_face(True)
    af._keep_face(True)
    first, second = _FakeTimer.made
    assert first.cancelled and second.started and not second.cancelled
    first.fire()                       # a timer a later use replaced
    assert _kept(mlm)
    second.fire()
    assert not _kept(mlm)


def test_the_period_is_longer_than_the_faces_own_idle_timeout(mlm):
    """A period shorter than the face's idle timeout would end the keep before the idle sweep
    could take the face, so the keep would do nothing."""
    assert vp.IDLE_S > ml.DEFAULT_IDLE_TIMEOUTS[af.TOOL]


def test_a_timer_that_cannot_start_still_leaves_the_face_kept(mlm, monkeypatch):
    """The keep is set before its quiet period starts: a timer that fails to start (no thread
    left) loses only the quiet end, never the keep (review rv_a37, run 3 delta)."""
    def no_thread(self):
        raise RuntimeError("can't start new thread")
    monkeypatch.setattr(_FakeTimer, 'start', no_thread)
    af._keep_face(True)
    assert _kept(mlm)
    assert af._keep_period['timer'] is None


def test_ending_the_keep_stops_its_timer(mlm):
    """Opening an agent with no face ends the keep and its period together."""
    af._keep_face(True)
    [timer] = _FakeTimer.made
    af._keep_face(False, 'agent 12 opened, which has no face')
    assert timer.cancelled and not _kept(mlm)
    assert len(_FakeTimer.made) == 1
