"""No path that stops a model takes one in use: one rule, read by every path.

A model is in use while a holder is inside ModelLifecycleManager.inference_guard
(an open stream, a streamed reply).  The rule lived as seven inline copies in
model_lifecycle.py, and two of them read it only through the record's priority,
which _update_priorities refreshes once per tick: between ticks the VRAM and RAM
pressure responses unloaded a model in use, and the idle sweep's re-check before
each unload looked at the pin only.  Every path now asks the record itself
(ModelState.in_use; ModelState.pinned_or_in_use for a path that picks by
itself), _do_unload refuses a model in use at the moment it would act, and a
rebuilt record takes over the use through ModelState.carry_in_use_from, which
both builders call.

What each path refuses, pinned here so the fold changes nothing else:
- a path that picks a model by itself (request_swap's own pick, VRAM / RAM /
  CPU pressure, the idle sweep, _update_priorities): pinned or in use;
- a caller that names the model (request_swap's evict_target, the CPU
  offload): in use only, so a named pinned model still moves.

Names are placeholders: the rule is about records, never about which model.
"""
import time
from unittest.mock import MagicMock

from integrations.service_tools import model_lifecycle as ml
from integrations.service_tools.model_lifecycle import (
    ModelDevice, ModelLifecycleManager, ModelPriority, ModelState,
)


def _mgr():
    mlm = ModelLifecycleManager()
    mlm._models.clear()
    mlm._persisted_hints.clear()
    mlm._do_unload = MagicMock()
    mlm._emit_event = MagicMock()
    mlm._persist_state_to_disk = lambda force=False: None
    return mlm


def _record(mlm, name, device=ModelDevice.GPU, priority=ModelPriority.IDLE,
            idle_s=900, pinned=False):
    mlm._models[name] = ModelState(
        name=name, model_type='tts', device=device, priority=priority,
        last_access_time=time.time() - idle_s, idle_timeout_s=300.0,
        pinned=pinned)


def _hold(mlm, name):
    """Enter inference_guard for ``name`` and stay inside (a held stream).  The
    guard is kept on the manager: a dropped generator guard is collected, and
    its ``finally`` would release the hold at once."""
    guard = mlm.inference_guard(name, counts_as_use=False)
    guard.__enter__()
    mlm.__dict__.setdefault('_test_holds', []).append(guard)
    return guard


def _unloaded(mlm):
    return [c.args[0] for c in mlm._do_unload.call_args_list]


# ── paths that pick by themselves: pinned or in use ────────────────────

def test_gpu_pressure_never_unloads_a_model_in_use_before_the_next_tick(monkeypatch):
    mlm = _mgr()
    _record(mlm, 'in_use', idle_s=5000)          # priority still IDLE: no tick since the hold
    _record(mlm, 'idle')
    _hold(mlm, 'in_use')
    pressure = iter([True, True, False])
    monkeypatch.setattr(mlm, '_detect_vram_pressure', lambda: next(pressure, False))

    mlm._respond_to_vram_pressure()

    assert _unloaded(mlm) == ['idle']


def test_ram_pressure_never_unloads_a_model_in_use_before_the_next_tick(monkeypatch):
    mlm = _mgr()
    _record(mlm, 'in_use', device=ModelDevice.CPU, idle_s=5000)
    _record(mlm, 'idle', device=ModelDevice.CPU)
    _hold(mlm, 'in_use')
    pressure = iter([True, True, False])
    monkeypatch.setattr(mlm, '_detect_ram_pressure', lambda: next(pressure, False))

    mlm._respond_to_ram_pressure()

    assert _unloaded(mlm) == ['idle']


def test_cpu_pressure_never_unloads_a_model_in_use_or_pinned():
    mlm = _mgr()
    _record(mlm, 'in_use')
    _record(mlm, 'pinned', pinned=True)
    _record(mlm, 'idle')
    _hold(mlm, 'in_use')

    mlm._respond_to_cpu_pressure()

    assert _unloaded(mlm) == ['idle']


def test_the_idle_sweep_never_unloads_a_model_taken_into_use_during_the_sweep():
    """The sweep lists its candidates, then unloads them one by one; a hold
    taken while it unloads the first must keep the second."""
    mlm = _mgr()
    _record(mlm, 'first', priority=ModelPriority.EVICTABLE, idle_s=5000)
    _record(mlm, 'second', priority=ModelPriority.EVICTABLE, idle_s=4000)
    mlm._do_unload = MagicMock(side_effect=lambda name: _hold(mlm, 'second'))

    mlm._evict_idle_models()

    assert _unloaded(mlm) == ['first']


def test_a_swap_picks_neither_a_model_in_use_nor_a_pinned_one():
    mlm = _mgr()
    _record(mlm, 'in_use', priority=ModelPriority.EVICTABLE, idle_s=9000)
    _record(mlm, 'pinned', priority=ModelPriority.EVICTABLE, idle_s=8000, pinned=True)
    _record(mlm, 'idle', priority=ModelPriority.EVICTABLE, idle_s=10)
    _hold(mlm, 'in_use')

    assert mlm.request_swap('newcomer') is True
    assert _unloaded(mlm) == ['idle']


def test_a_model_in_use_or_pinned_ranks_active():
    mlm = _mgr()
    _record(mlm, 'in_use', priority=ModelPriority.EVICTABLE, idle_s=9000)
    _record(mlm, 'pinned', priority=ModelPriority.EVICTABLE, idle_s=9000, pinned=True)
    _record(mlm, 'idle', idle_s=9000)
    _hold(mlm, 'in_use')

    mlm._update_priorities()

    assert mlm._models['in_use'].priority == ModelPriority.ACTIVE
    assert mlm._models['pinned'].priority == ModelPriority.ACTIVE
    assert mlm._models['idle'].priority == ModelPriority.EVICTABLE


# ── callers that name the model: in use only ───────────────────────────

def test_a_named_swap_target_is_refused_while_in_use_and_taken_when_only_pinned():
    mlm = _mgr()
    _record(mlm, 'in_use')
    _record(mlm, 'pinned', pinned=True)
    _hold(mlm, 'in_use')

    assert mlm.request_swap('newcomer', evict_target='in_use') is False
    assert mlm.request_swap('newcomer', evict_target='pinned') is True
    assert _unloaded(mlm) == ['pinned']


def test_the_cpu_offload_refuses_a_model_in_use():
    mlm = _mgr()
    name = next(k for k, v in ml.CPU_OFFLOAD_TABLE.items() if v[0])
    _record(mlm, name)
    _hold(mlm, name)
    mlm._offload_torch_to_cpu = MagicMock(return_value=True)
    mlm._offload_via_restart = MagicMock(return_value=True)

    assert mlm._do_offload_to_cpu(name) is False
    mlm._offload_torch_to_cpu.assert_not_called()
    mlm._offload_via_restart.assert_not_called()


def test_the_unload_itself_refuses_a_model_in_use(monkeypatch):
    """_do_unload, the act every stopping path above ends in, refuses a record
    in use when it would act: nothing is asked to stop it and the record
    stays.  The same call on a free record reaches the stop, so the stop is
    where this test watches."""
    from integrations.service_tools import model_orchestrator, runtime_manager
    mlm = _mgr()
    del mlm._do_unload                     # the real act, not _mgr's stub
    _record(mlm, 'in_use')
    _record(mlm, 'free')
    _hold(mlm, 'in_use')
    orch = MagicMock()
    orch._catalog.get.return_value = None  # no loader row: the runtime-tool stop
    rtm = MagicMock()
    monkeypatch.setattr(model_orchestrator, '_orchestrator_instance', orch,
                        raising=False)
    monkeypatch.setattr(runtime_manager, 'runtime_tool_manager', rtm)

    assert mlm._do_unload('in_use') is False
    assert mlm._models['in_use'].device == ModelDevice.GPU
    orch._catalog.get.assert_not_called()
    orch.unload.assert_not_called()
    rtm.stop_tool.assert_not_called()

    assert mlm._do_unload('free') is True
    rtm.stop_tool.assert_called_once_with('free')


# ── the answer by name, and a rebuilt record ───────────────────────────

def test_pinned_or_in_use_by_name_counts_a_mark_taken_before_the_model_was_tracked():
    mlm = _mgr()
    guard = _hold(mlm, 'not_tracked_yet')
    assert mlm.pinned_or_in_use('not_tracked_yet') is True
    guard.__exit__(None, None, None)
    assert mlm.pinned_or_in_use('not_tracked_yet') is False
    _record(mlm, 'pinned', pinned=True)
    assert mlm.pinned_or_in_use('pinned') is True


def test_a_start_keeps_the_use_and_takes_a_mark_staged_before_it():
    """Both holds survive the record _on_tool_started builds: one taken on the
    standing record, one staged before the model was tracked."""
    mlm = _mgr()
    mlm._get_model_capabilities = MagicMock(return_value={})
    _hold(mlm, 'restarted')                       # staged: not tracked yet
    mlm._on_tool_started('restarted', model_type='tts')
    assert mlm._models['restarted'].active_inference_count == 1
    _hold(mlm, 'restarted')                       # on the standing record
    mlm._on_tool_started('restarted', model_type='tts')
    assert mlm._models['restarted'].active_inference_count == 2
    assert 'restarted' not in mlm._persisted_hints
