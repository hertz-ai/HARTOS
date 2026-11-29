"""A crashed face restarts in the mode its own start would get (critic review, 29 Nov).

model_lifecycle restarted every crashed sidecar on a generic ladder: an OOM-class exit (137, or the
Windows access violation a CUDA fault exits with) from 'gpu' restarted it in 'cpu_offload'.  For
avatarforcing that is cpu_audio, 0.40x real time on the measuring laptop, and every live reply after
it stalled with its face (the voice is muxed into the face stream).  For a model with measured modes
(vram_manager.MODE_LADDER) now: an OOM-class exit is no restart (the pick right after it may be the
mode that just ran out, and a successful start resets crash_count, so it looped; review rv2); any
other exit restarts in the measured pick setup_tool and start_tool make; a pick of 'cpu_only' or one
that cannot be read is no restart.  Its next use starts it through its setup and back-offs.

The same 'cpu_only' pick reaching _start_sidecar from setup_tool or start_tool spawned a server that
exits 3 at once (avatarforcing_server refuses it); it is refused before spawning now (review rv_face4
of d300b86b5).
"""
import importlib
from unittest.mock import MagicMock

import pytest

ml = importlib.import_module('integrations.service_tools.model_lifecycle')
rm = importlib.import_module('integrations.service_tools.runtime_manager')


vm = importlib.import_module('integrations.service_tools.vram_manager')
FACE = 'avatarforcing'
OOM_EXIT = 3221225477  # in ModelLifecycleManager._OOM_EXIT_CODES: a Windows access violation


@pytest.fixture
def mgr(monkeypatch):
    m = ml.ModelLifecycleManager()
    events = []
    monkeypatch.setattr(m, '_emit_event', lambda kind, data=None, **k: events.append((kind, data)))
    restarts = []
    monkeypatch.setattr(m, '_restart_rtm_tool',
                        lambda name, mode: restarts.append((name, mode)) or True)
    m.restarts, m.events = restarts, events
    return m


def _picks(monkeypatch, answer):
    asked = []

    def suggest(tool, need=None):
        asked.append((tool, need))
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(rm.runtime_tool_manager.vram, 'suggest_offload_mode', suggest)
    return asked


def _queue_restart(m, name, oom, old_device='gpu'):
    m._restart_pending[name] = {'retry_after': 0, 'downgrade': oom, 'old_device': old_device,
                                'in_progress': False}


def _a_row_without_measured_modes():
    for name, cfg in rm.TOOL_CONFIGS.items():
        if name not in vm.MODE_LADDER and not (cfg or {}).get('offload_need') \
                and not (cfg or {}).get('is_inprocess'):
            return name
    pytest.skip('every sidecar row has measured modes')


def test_an_oom_crashed_face_is_not_restarted_in_any_mode(mgr, monkeypatch):
    """The pick right after an OOM-class exit may be the mode that just ran out (review rv2)."""
    asked = _picks(monkeypatch, 'gpu')
    _queue_restart(mgr, FACE, oom=True)
    mgr._process_restart_queue()
    assert mgr.restarts == [] and asked == []
    assert FACE not in mgr._restart_pending  # no re-queue: its next use starts it
    assert [k for k, _ in mgr.events] == ['model.restart_skipped']


def test_a_face_that_keeps_running_out_of_memory_is_restarted_never(mgr, monkeypatch):
    """Review rv2 must-fix: a successful start resets crash_count, so only a rule that never
    restarts an OOM-class exit bounds this.  The real crash path, start after start."""
    _picks(monkeypatch, 'gpu')
    for _ in range(10):
        mgr._on_tool_started(FACE, device='gpu', offload_mode='gpu', model_type='video_gen')
        mgr._handle_dead_process(FACE, OOM_EXIT, 'sidecar')
        for info in mgr._restart_pending.values():
            info['retry_after'] = 0
        mgr._process_restart_queue()
    assert mgr.restarts == []


def test_a_face_that_crashed_otherwise_restarts_in_the_measured_pick(mgr, monkeypatch):
    asked = _picks(monkeypatch, 'gpu')
    _queue_restart(mgr, FACE, oom=False, old_device='cpu_audio')
    mgr._process_restart_queue()
    assert mgr.restarts == [(FACE, 'gpu')]
    assert asked == [(FACE, (rm.TOOL_CONFIGS.get(FACE) or {}).get('offload_need'))]
    assert FACE not in mgr._restart_pending


def test_a_face_with_no_mode_that_fits_is_not_restarted(mgr, monkeypatch):
    _picks(monkeypatch, 'cpu_only')
    _queue_restart(mgr, FACE, oom=False)
    mgr._process_restart_queue()
    assert mgr.restarts == [] and FACE not in mgr._restart_pending
    assert [k for k, _ in mgr.events] == ['model.restart_skipped']


def test_a_face_whose_mode_cannot_be_chosen_is_not_restarted(mgr, monkeypatch):
    """Review rv2: an error there kept the generic 'cpu_offload', the 0.40x restart."""
    _picks(monkeypatch, RuntimeError('no reading'))
    _queue_restart(mgr, FACE, oom=False)
    mgr._process_restart_queue()
    assert mgr.restarts == [] and FACE not in mgr._restart_pending


def test_a_row_without_measured_modes_keeps_the_generic_downgrade(mgr, monkeypatch):
    asked = _picks(monkeypatch, 'gpu')
    other = _a_row_without_measured_modes()
    _queue_restart(mgr, other, oom=True)
    mgr._process_restart_queue()
    assert mgr.restarts == [(other, 'cpu_offload')] and asked == []


def _manager(tmp_path, monkeypatch):
    vram = MagicMock()
    vram.can_fit.return_value = True
    vram.get_free_vram.return_value = 0.5
    storage = MagicMock()
    storage.is_downloaded.return_value = True
    storage.get_tool_dir.return_value = tmp_path
    m = rm.RuntimeToolManager(storage=storage, vram=vram)
    spawned = []
    monkeypatch.setattr(rm.subprocess, 'Popen', lambda *a, **k: spawned.append(a) or pytest.fail(
        'a start its server refuses was spawned'))
    return m, spawned


def test_a_face_start_with_no_mode_that_fits_is_refused_before_spawning(tmp_path, monkeypatch):
    m, spawned = _manager(tmp_path, monkeypatch)
    script = tmp_path / 'server.py'
    script.write_text('')
    got = m._start_sidecar('avatarforcing', {'server_script': str(script)}, 'cpu_only')
    assert got.get('oom') is True and 'running' not in got and spawned == []
