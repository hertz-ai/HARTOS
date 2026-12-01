"""A sidecar whose process has exited is reported by a real lifecycle tick (#58).

Build #14, 29 Nov: the face's interpreter was ended with exit code 1 at 12:47:33; the lifecycle ticked
every 120 s for 16 minutes and never logged it dead, and its catalog row stayed loaded.  The cause
(review rv_58, probe on the real classes): phase 1 of every tick (_refresh_memory_state) asked
_is_server_alive, which is False once the process exits, and marked the state UNLOADED with no line;
phase 10 (_check_process_health) skips UNLOADED states, so _handle_dead_process never ran.  Every
tick-level test stubbed phase 1, which is how it survived.

Also pinned: one tool's error no longer ends the sync or the scan for the tools after it, and the
failures that end a tick or a tool's check are logged at WARNING / ERROR, not at debug.
"""
import importlib
import logging
import subprocess
import sys

import pytest

from integrations.service_tools import model_lifecycle as ml
from integrations.service_tools import runtime_manager as rm

vm = importlib.import_module('integrations.service_tools.vram_manager')

SIDECARS = [n for n, c in rm.TOOL_CONFIGS.items() if not c.get('is_inprocess')]


@pytest.fixture
def mlm(monkeypatch):
    monkeypatch.setattr(vm.vram_manager, 'refresh_gpu_info', lambda *a, **k: None)  # no nvidia-smi
    m = ml.ModelLifecycleManager()
    m.seen = []
    monkeypatch.setattr(m, '_handle_dead_process',
                        lambda name, code, kind: m.seen.append((name, code, kind)))
    monkeypatch.setattr(m, '_check_llm_health', lambda dead_models: None)  # not under test
    return m


def _loaded(m, name):
    m._models[name] = ml.ModelState(name=name, model_type='video_gen',
                                    device=ml.ModelDevice.GPU, priority=ml.ModelPriority.WARM)


def _exited(code=1):
    """What TerminateProcess(child, code) leaves: the venv launcher exits with its child's code."""
    p = subprocess.Popen([sys.executable, '-c', f'import sys; sys.exit({code})'])
    p.wait(timeout=60)
    return p


def _only_phases_1_and_10(m, monkeypatch):
    """The real _tick, with the phases that touch the GPU, the network or the home dir stubbed;
    phase 1 (_refresh_memory_state) and phase 10 (_check_process_health) run for real."""
    for name in ('_evict_idle_models', '_apply_hive_hints', '_report_to_federation',
                 '_process_swap_queue', '_emit_pressure_alerts', '_persist_state_to_disk',
                 '_wd_heartbeat', '_emit_event', '_maybe_prune_spoken_media',
                 '_wait_for_due_llm_restart', '_process_restart_queue', '_update_priorities'):
        monkeypatch.setattr(m, name, lambda *a, **k: None)
    for name in ('_detect_vram_pressure', '_detect_ram_pressure', '_detect_cpu_pressure',
                 '_detect_disk_pressure'):
        monkeypatch.setattr(m, name, lambda: False)
    m._running = True


class _BrokenHandle:
    def poll(self):
        raise OSError('the handle is invalid')


class _UpButNotServing:
    def poll(self):
        return None


def test_a_real_tick_reports_a_face_that_died_between_ticks(mlm, monkeypatch):
    _loaded(mlm, 'avatarforcing')
    monkeypatch.setitem(rm.runtime_tool_manager._processes, 'avatarforcing', _exited(1))
    _only_phases_1_and_10(mlm, monkeypatch)
    mlm._tick()
    assert mlm.seen == [('avatarforcing', 1, 'sidecar')]


def test_a_process_up_but_not_serving_is_still_recorded_unloaded(mlm, monkeypatch, caplog):
    """Phase 1's own job is kept: a wrapper that stays up while nothing serves its port."""
    name = SIDECARS[0]
    _loaded(mlm, name)
    monkeypatch.setitem(rm.runtime_tool_manager._processes, name, _UpButNotServing())
    monkeypatch.setattr(rm.runtime_tool_manager, '_is_server_alive', lambda t: t != name)
    with caplog.at_level(logging.INFO):
        mlm._refresh_memory_state()
    assert mlm._models[name].device == ml.ModelDevice.UNLOADED
    assert any(f"'{name}' is not serving" in r.getMessage() for r in caplog.records)


def test_one_tools_error_hides_no_later_tools_death(mlm, monkeypatch, caplog):
    early, late = SIDECARS[0], SIDECARS[1]
    _loaded(mlm, early)
    _loaded(mlm, late)
    monkeypatch.setitem(rm.runtime_tool_manager._processes, early, _BrokenHandle())
    monkeypatch.setitem(rm.runtime_tool_manager._processes, late, _exited(1))
    _only_phases_1_and_10(mlm, monkeypatch)

    with caplog.at_level(logging.WARNING):
        mlm._tick()

    assert (late, 1, 'sidecar') in mlm.seen
    named = [r for r in caplog.records if early in r.getMessage() and r.levelno >= logging.WARNING]
    assert named and all(r.exc_info for r in named), 'the failing tool is named, with its traceback'
    # phase 1 itself went on past the failing tool (it used to stop at the first error)
    assert any(f"'{early}' not synced" in r.getMessage() for r in named)


def test_a_sidecar_that_opens_its_port_then_dies_stops_after_max_restarts(monkeypatch, tmp_path,
                                                                          caplog):
    """Review rv_58b of a21ac349a: every successful start rebuilt the model's record with
    crash_count 0 (RTM's start hook, _on_tool_started, and the orchestrator's _register_lifecycle
    with its notify_access), so max_crash_restarts never tripped.  The face opens its port before
    loading its model, so a failing load restarted it onto the GPU forever.  The real crash
    handler, restart queue and both record builders; each start leaves a process that exited 1."""
    mc = importlib.import_module('integrations.service_tools.model_catalog')
    mo = importlib.import_module('integrations.service_tools.model_orchestrator')
    ma = importlib.import_module('integrations.service_tools.media_agent')
    monkeypatch.setattr(vm.vram_manager, 'refresh_gpu_info', lambda *a, **k: None)
    cat = mc.ModelCatalog(catalog_path=str(tmp_path / 'model_catalog.json'))
    ma.populate_videogen_catalog(cat)
    orch = mo.ModelOrchestrator(catalog=cat)
    monkeypatch.setattr(mo, '_orchestrator_instance', orch)
    m = ml.ModelLifecycleManager()
    monkeypatch.setattr(ml, 'get_model_lifecycle_manager', lambda: m)
    monkeypatch.setattr(m, '_check_llm_health', lambda dead_models: None)
    monkeypatch.setattr(m, '_emit_event', lambda *a, **k: None)
    monkeypatch.setattr(m, '_base_backoff_s', 0.0)  # restart at once: the count is under test
    monkeypatch.setattr(rm.runtime_tool_manager.vram, 'suggest_offload_mode',
                        lambda tool, need=None: 'gpu')
    face_row = cat.get(rm.TOOL_CONFIGS['avatarforcing']['catalog_id'])
    starts = []

    def start(name, mode):  # what RTM's start does: process, start hook, catalog sync
        starts.append(mode)
        rm.runtime_tool_manager._processes[name] = _exited(1)
        m._on_tool_started(name, offload_mode=mode, model_type='video_gen')
        orch._register_lifecycle(face_row)
        return True
    monkeypatch.setattr(m, '_restart_rtm_tool', start)
    monkeypatch.setitem(rm.runtime_tool_manager._processes, 'avatarforcing', _exited(1))
    m._on_tool_started('avatarforcing', model_type='video_gen')
    orch._register_lifecycle(face_row)

    with caplog.at_level(logging.INFO):
        for _ in range(12):
            m._check_process_health()
            m._process_restart_queue()

    assert len(starts) == m._max_crash_restarts
    assert any('exceeded max restarts' in r.getMessage() for r in caplog.records)
    # a real use is what proves it healthy again
    m._models['avatarforcing'].crash_count = 2
    m.notify_access('avatarforcing')
    assert m._models['avatarforcing'].crash_count == 0


def test_a_tick_error_is_logged_at_warning_with_its_traceback(mlm, monkeypatch, caplog):
    def tick():
        mlm._running = False
        raise RuntimeError('phase 7 broke')
    monkeypatch.setattr(mlm, '_tick', tick)
    monkeypatch.setattr(mlm, '_wd_sleep', lambda seconds: None)
    monkeypatch.setattr(mlm, '_wd_heartbeat', lambda: None)
    mlm._running = True

    with caplog.at_level(logging.WARNING):
        mlm._loop()

    errs = [r for r in caplog.records if 'tick error: phase 7 broke' in r.getMessage()]
    assert errs and errs[0].levelno == logging.WARNING and errs[0].exc_info
