"""A vision failure says why (owner 2026-07-15: no exception is gulped silently).

integrations/vision/vision_service.py caught these failures with `pass`, so a
broken install or a dead dependency left no line at all:

Once per start, stop or construction, each now logs one warning with its
traceback and keeps its fallback:
- the model catalog's notice that the vision model loaded (start), which is
  also what tells the page "I can see";
- its notice that the vision model stopped (stop);
- the hardware tier read that picks the mode (falls back to 'full');
- the embodied AI config read (falls back to no config).

Once per caption, each now logs at the one pace (core.failure_log_pace):
the first failure with its traceback, then one summary line every
REPEATED_FAILURE_SUMMARY_S while it keeps failing, until one works:
- posting the caption row to the database;
- recording the caption with the world model;
- handing the frame to the world model;
- announcing the caption on the event bus.

Nothing in this service starts the MiniCPM sidecar any more, so it is often
absent: a health probe or a describe it does not answer logs one debug line
naming its port and the reason (never a warning, never nothing), and still
counts toward the circuit.

A call that works logs nothing.

    python -m pytest tests/unit/test_a_vision_failure_says_why.py -q
"""
import json
import logging
import os
import sys
from types import SimpleNamespace

import pytest
import requests

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import integrations.vision.vision_service as vsmod  # noqa: E402
from integrations.vision.vision_service import VisionService  # noqa: E402
# DRY (Gate 2): the one fresh-pace fixture lives with the pace's own tests.
from tests.unit.test_the_camera_is_on_only_while_an_agent_needs_it import (  # noqa: E402
    _a_fresh_failure_pace,
)


def _broken(*_a, **_k):
    raise RuntimeError('the dependency is broken')


def _service(**fields):
    """A VisionService without __init__ (no consent DB read), with the fields
    the method under test reads."""
    vs = VisionService.__new__(VisionService)
    vs._running = False
    vs._minicpm_process = None
    vs._vision_backend = None
    vs._frames_described = 0
    vs._frames_skipped = 0
    vs._callback_url = 'http://127.0.0.1:9'
    for k, v in fields.items():
        setattr(vs, k, v)
    return vs


def _warnings(caplog):
    return [r for r in caplog.records
            if r.name == vsmod.logger.name and r.levelno >= logging.WARNING]


def _one_with_traceback(caplog, words):
    said = [r for r in _warnings(caplog) if words in r.getMessage().lower()]
    assert len(said) == 1, [r.getMessage() for r in _warnings(caplog)]
    assert said[0].exc_info is not None, said[0].getMessage()


@pytest.fixture(autouse=True)
def _vision_log(caplog):
    caplog.set_level(logging.WARNING, logger=vsmod.logger.name)


# ── Once per start, stop or construction ────────────────────────────────

class _Backend:
    name = 'fake'
    ram_mb = 1
    requires_gpu = False

    def start(self):
        return True

    def stop(self):
        pass


def _start_without_threads(monkeypatch):
    """start('lite') on a fake backend, its socket, caption and screen
    threads replaced by no-ops."""
    monkeypatch.setattr(vsmod, 'get_vision_backend', lambda: _Backend())
    for name in ('_run_ws_server', '_description_loop', '_start_screen_capture'):
        monkeypatch.setattr(VisionService, name, lambda self, *_: None)
    vs = _service(_ws_thread=None, _describe_times=[], _description_interval=4.0,
                  _configured_interval=4.0)
    vs.start(mode='lite')
    return vs


def test_a_catalog_that_cannot_be_told_of_the_start_says_why(monkeypatch, caplog):
    from integrations.service_tools import model_orchestrator
    monkeypatch.setattr(model_orchestrator, 'get_orchestrator', _broken)

    vs = _start_without_threads(monkeypatch)

    assert vs.is_running()
    _one_with_traceback(caplog, 'loaded')


def test_a_catalog_told_of_the_start_logs_nothing(monkeypatch, caplog):
    from integrations.service_tools import model_orchestrator
    told = []
    monkeypatch.setattr(model_orchestrator, 'get_orchestrator', lambda: SimpleNamespace(
        notify_loaded=lambda *a, **k: told.append((a, k))))

    _start_without_threads(monkeypatch)

    assert told == [(('vlm', 'fake'), {'device': 'cpu'})]
    assert _warnings(caplog) == []


def test_a_catalog_that_cannot_be_told_of_the_stop_says_why(monkeypatch, caplog):
    from integrations.service_tools import model_orchestrator
    monkeypatch.setattr(model_orchestrator, 'get_orchestrator', _broken)
    vs = _service(_running=True)

    vs.stop()

    assert not vs.is_running()
    _one_with_traceback(caplog, 'stopped')


def test_a_hardware_tier_that_cannot_be_read_starts_full_and_says_why(monkeypatch, caplog):
    from security import system_requirements
    monkeypatch.setattr(system_requirements, 'get_capabilities', _broken)

    assert _service()._detect_mode() == 'full'
    _one_with_traceback(caplog, 'hardware tier')


@pytest.mark.parametrize('tier, mode', [('embedded', 'headless'), ('lite', 'lite'),
                                        ('standard', 'full')])
def test_a_readable_hardware_tier_logs_nothing(monkeypatch, caplog, tier, mode):
    from security import system_requirements
    monkeypatch.setattr(system_requirements, 'get_capabilities',
                        lambda: SimpleNamespace(tier_name=tier))

    assert _service()._detect_mode() == mode
    assert _warnings(caplog) == []


@pytest.fixture
def no_home_config(monkeypatch, tmp_path):
    """~ points at an empty folder, so the default config is absent."""
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('USERPROFILE', str(home))
    monkeypatch.setenv('HOME', str(home))
    return home


def test_a_config_that_cannot_be_parsed_is_ignored_and_says_why(no_home_config, tmp_path, caplog):
    bad = tmp_path / 'embodied.json'
    bad.write_text('{not json', encoding='utf-8')

    assert _service()._load_config(str(bad)) == {}
    _one_with_traceback(caplog, 'config')
    assert str(bad) in _warnings(caplog)[0].getMessage()


def test_a_default_config_that_cannot_be_parsed_says_why(no_home_config, caplog):
    folder = no_home_config / '.hevolve'
    folder.mkdir()
    (folder / 'embodied_ai_config.json').write_text('[1,', encoding='utf-8')

    assert _service()._load_config(None) == {}
    _one_with_traceback(caplog, 'config')


def test_a_readable_or_absent_config_logs_nothing(no_home_config, tmp_path, caplog):
    good = tmp_path / 'embodied.json'
    good.write_text(json.dumps({'database_url': 'http://x'}), encoding='utf-8')

    assert _service()._load_config(str(good)) == {'database_url': 'http://x'}
    assert _service()._load_config(str(tmp_path / 'absent.json')) == {}
    assert _service()._load_config(None) == {}
    assert _warnings(caplog) == []


# ── Once per caption: paced ─────────────────────────────────────────────

class _Bridge:
    def __init__(self):
        self.recorded = []

    def record_interaction(self, **kw):
        self.recorded.append(kw)

    def submit_sensor_frame(self, *a):
        pass


class _Executor:
    def __init__(self, broken):
        self.broken = broken
        self.submitted = []

    def submit(self, fn, *args):
        if self.broken:
            raise RuntimeError('cannot schedule new futures after shutdown')
        self.submitted.append(args)


def _caption_post(monkeypatch, vs, broken):
    def post(url, **kw):
        if broken:
            raise requests.ConnectionError('database server refused')
    monkeypatch.setattr(vsmod, 'pooled_post', post)
    vs._post_description_to_db('10202', 'a red ball on a table')


def _world_model_record(monkeypatch, vs, broken):
    from integrations.agent_engine import world_model_bridge
    monkeypatch.setattr(world_model_bridge, 'get_world_model_bridge',
                        _broken if broken else (lambda: _Bridge()))
    vs._record_to_world_model('10202', 'a red ball on a table', 'camera')


def _frame_forward(monkeypatch, vs, broken):
    vs._frame_forward_executor = _Executor(broken)
    vs._flush_executor_submit(print, '10202', b'jpeg', 'camera', 1.0)


def _event_bus(emitted):
    """A stand-in for core.platform.events: its emit_event records."""
    return SimpleNamespace(emit_event=lambda topic, data: emitted.append((topic, data)))


def _perception_event(monkeypatch, vs, broken):
    # None in sys.modules: the import fails, as on an install without it.
    monkeypatch.setitem(sys.modules, 'core.platform.events',
                        None if broken else _event_bus([]))
    vs._emit_perception_event('10202', 'a red ball on a table', 'camera')


_PER_CAPTION = {
    'caption post': (_caption_post, 'caption row', 'database server refused'),
    'world model record': (_world_model_record, 'world model', 'the dependency is broken'),
    'frame forward': (_frame_forward, 'frame', 'cannot schedule new futures'),
    'perception event': (_perception_event, 'event bus', 'ModuleNotFoundError'),
}


@pytest.fixture(params=sorted(_PER_CAPTION))
def per_caption(request):
    return _PER_CAPTION[request.param]


def test_a_caption_side_step_that_keeps_failing_is_logged_once_then_summarised(
        monkeypatch, caplog, per_caption):
    from core.failure_log_pace import REPEATED_FAILURE_SUMMARY_S
    call, words, reason = per_caption
    pace = _a_fresh_failure_pace(monkeypatch)
    vs = _service()

    for _ in range(4):
        call(monkeypatch, vs, broken=True)
    pace.now += REPEATED_FAILURE_SUMMARY_S
    call(monkeypatch, vs, broken=True)

    logged = [r for r in _warnings(caplog) if words in r.getMessage()]
    assert [r.exc_info is not None for r in logged] == [True, False], (
        [r.getMessage() for r in _warnings(caplog)])
    assert 'failed 4 more times' in logged[1].getMessage()
    assert reason in logged[1].getMessage()


def test_after_a_caption_side_step_that_worked_the_next_failure_is_logged_in_full(
        monkeypatch, caplog, per_caption):
    call, words, _ = per_caption
    _a_fresh_failure_pace(monkeypatch)
    vs = _service()

    call(monkeypatch, vs, broken=True)
    call(monkeypatch, vs, broken=False)
    assert len(_warnings(caplog)) == 1, [r.getMessage() for r in _warnings(caplog)]
    call(monkeypatch, vs, broken=True)

    logged = [r for r in _warnings(caplog) if words in r.getMessage()]
    assert [r.exc_info is not None for r in logged] == [True, True], (
        [r.getMessage() for r in _warnings(caplog)])


def test_a_caption_the_world_model_cannot_record_says_its_frame_is_lost_too(
        monkeypatch, caplog):
    """The frame is handed off after the caption is recorded, in the same
    step, so a failed record loses both (review of 6fc2272a9, finding 1)."""
    _a_fresh_failure_pace(monkeypatch)
    from integrations.agent_engine import world_model_bridge
    monkeypatch.setattr(world_model_bridge, 'get_world_model_bridge', _broken)
    vs = _service()
    vs._frame_forward_executor = _Executor(broken=False)

    vs._record_to_world_model('10202', 'a red ball', 'camera', b'jpeg')

    assert vs._frame_forward_executor.submitted == []
    said = [r.getMessage() for r in _warnings(caplog)]
    assert len(said) == 1 and 'frame' in said[0], said


def test_the_side_steps_that_work_do_their_work(monkeypatch, caplog):
    _a_fresh_failure_pace(monkeypatch)
    from integrations.agent_engine import world_model_bridge
    bridge = _Bridge()
    monkeypatch.setattr(world_model_bridge, 'get_world_model_bridge', lambda: bridge)
    posted, emitted = [], []
    monkeypatch.setattr(vsmod, 'pooled_post',
                        lambda url, **kw: posted.append((url, kw['json'])))
    monkeypatch.setitem(sys.modules, 'core.platform.events', _event_bus(emitted))
    vs = _service()
    vs._frame_forward_executor = _Executor(broken=False)

    vs._post_description_to_db('10202', 'a red ball')
    vs._record_to_world_model('10202', 'a red ball', 'camera', b'jpeg')
    vs._emit_perception_event('10202', 'a red ball', 'camera')

    assert posted == [('http://127.0.0.1:9/create_action', {
        'user_id': '10202', 'conv_id': '0', 'action': 'a red ball',
        'zeroshot_label': 'Video Reasoning', 'gpt3_label': 'Visual Context'})]
    assert bridge.recorded and bridge.recorded[0]['response'] == 'a red ball'
    assert vs._frame_forward_executor.submitted == [('10202', b'jpeg', 'camera', 1.0)]
    assert [(t, d['content']) for t, d in emitted] == [
        ('perception.vision.present', 'a red ball')]
    assert _warnings(caplog) == []


# ── The MiniCPM sidecar that does not answer ────────────────────────────

def _debugs(caplog):
    return [r for r in caplog.records
            if r.name == vsmod.logger.name and r.levelno == logging.DEBUG]


def _refused(*_a, **_k):
    raise requests.ConnectionError('connection refused')


def _absent_sidecar():
    return _service(_minicpm_port=9891, _consecutive_failures=0,
                    _max_failures=5, _circuit_open=False)


def test_a_sidecar_health_probe_that_gets_no_answer_logs_one_debug_line(
        monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger=vsmod.logger.name)
    monkeypatch.setattr(vsmod, 'pooled_get', _refused)
    vs = _absent_sidecar()

    assert vs._check_minicpm_health() is False

    said = [r.getMessage() for r in _debugs(caplog)]
    assert len(said) == 1 and '9891' in said[0] and 'connection refused' in said[0], said
    assert vs._consecutive_failures == 1
    assert _warnings(caplog) == []


def test_a_sidecar_describe_that_gets_no_answer_logs_one_debug_line(
        monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger=vsmod.logger.name)
    monkeypatch.setattr(vsmod, 'pooled_post', _refused)
    vs = _absent_sidecar()

    assert vs._describe_frame('10202', b'jpeg') is None

    said = [r.getMessage() for r in _debugs(caplog)]
    assert len(said) == 1 and '9891' in said[0] and 'connection refused' in said[0], said
    assert vs._consecutive_failures == 1
    assert _warnings(caplog) == []
