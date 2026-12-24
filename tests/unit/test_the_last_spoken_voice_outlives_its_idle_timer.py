"""The voice last spoken stays loaded through idle time while it is the
active voice; memory pressure, an LRU eviction or an explicit stop still
take it down.

WHAT WENT WRONG (live walk, 23 Nov 2026, installed Nunba, local 4B)
  Nunba pins the active voice (J214, set_pressure_evict_only), and the pin
  never held for a voice served by a worker:
  * Nunba pinned 'tts_mms_tts' (the VRAM budget name, "tracked=False"); the
    lifecycle tracks the voice as 'tts-mms-tts' (its catalog id).
  * Each synth re-registers the voice (ModelOrchestrator._register_lifecycle)
    with a fresh state at default_idle_evict, wiping any pin; the idle sweep
    evicted 'tts-mms-tts' at 17:03:53 (idle 329 s > 300 s).
  * The worker's own idle timer (ToolWorker._on_idle, 300 s) asks nobody;
    it stopped the mms_tts worker at 17:03:27.
  So a voice warmed at boot was cold again 5 minutes later.

THE RULE
  * One name: the catalog id, tts_router._engine_id_to_catalog_id; the
    worker looks its pin up by it (ToolWorker._lifecycle_name).
  * A re-register keeps the pin the model holds, and takes one staged
    before the model was tracked.
  * The worker's idle timer keeps a worker whose model the lifecycle
    holds (ModelLifecycleManager.holds: pinned, or pressure_evict_only with
    no pressure on the memory it sits in) and looks again an idle period
    later.  Memory pressure, the lifecycle's pressure phase, LRU eviction
    (try_free_vram) and an explicit stop() still end it; so does moving the
    pin to another voice.
  * A voice on the CPU holds no VRAM, so idle time alone never stops it;
    RAM pressure still does (live 4 Dec 2026, mms_tts on the CPU).  Where
    it sits is the lifecycle record's device: a voice worker tells it the
    device its first reply names, once per start (notify_loaded, as
    whisper_tool does), and the lifecycle's one rule (holds() and
    _update_priorities) keeps it.  A record a lifecycle phase unloaded
    while its worker runs says nowhere, so either pressure ends a pin.

Real ModelLifecycleManager, ModelOrchestrator._register_lifecycle and
ToolWorker; stand-ins only for the worker process, the pressure readings
and the VRAM reading.

    python -m pytest tests/unit/test_the_last_spoken_voice_outlives_its_idle_timer.py -q --noconftest
"""
import threading
import time
import types

import pytest

VOICE = 'tts-mms-tts'
IDLE = 300.0


class _Process:
    """The worker subprocess: alive until stopped."""

    def __init__(self):
        self.alive = True
        self.stops = 0

    def is_alive(self):
        return self.alive

    def is_starting(self):
        # Never a start still loading: each start here is done at once.
        return False

    def stop(self, timeout=5.0):
        self.stops += 1
        self.alive = False


@pytest.fixture
def mlm(monkeypatch):
    """A fresh lifecycle manager as the process's one, empty, with the
    pressure readings set per test."""
    from integrations.service_tools import model_lifecycle as ml
    mgr = ml.ModelLifecycleManager()
    mgr._models.clear()
    mgr._persisted_hints.clear()
    pressure = {'vram': False, 'ram': False}
    monkeypatch.setattr(mgr, '_detect_vram_pressure', lambda: pressure['vram'])
    monkeypatch.setattr(mgr, '_detect_ram_pressure', lambda: pressure['ram'])
    unloaded = []
    monkeypatch.setattr(mgr, '_do_unload', unloaded.append)
    monkeypatch.setattr(ml, '_lifecycle_manager', mgr)
    return types.SimpleNamespace(mgr=mgr, pressure=pressure, unloaded=unloaded, ml=ml)


@pytest.fixture
def worker(monkeypatch):
    """The mms_tts ToolWorker with a live (stand-in) process, idle for
    longer than its idle timeout."""
    from integrations.service_tools.gpu_worker import ToolWorker
    made = []

    def make(tool_name='mms_tts'):
        tw = ToolWorker(tool_name=tool_name,
                        tool_module='integrations.service_tools.mms_tts_tool',
                        vram_budget='tts_mms_tts', output_subdir='pin_test',
                        engine='mms-tts', idle_timeout=IDLE)
        tw._release_vram = lambda: None
        tw._worker = _Process()
        tw._last_used = time.monotonic() - (IDLE + 1)
        made.append(tw)
        return tw

    yield make
    for tw in made:
        if tw._idle_timer is not None:
            tw._idle_timer.cancel()


def _register(device='cpu'):
    """What each synth of the voice does: the orchestrator registers it."""
    from integrations.service_tools.model_catalog import ModelEntry
    from integrations.service_tools.model_orchestrator import ModelOrchestrator
    # Its row's own idle time, as tts_router.populate_tts_catalog writes it:
    # the record takes its row's timeout (review of 5ecf725e8).
    entry = ModelEntry(id=VOICE, name='MMS-TTS', model_type='tts', idle_timeout_s=300.0)
    entry.device = device
    ModelOrchestrator()._register_lifecycle(entry)


def _idle_sweep(mgr, idle_s=400.0):
    """Phases 2 and 7 of the lifecycle tick, the model idle for idle_s."""
    with mgr._lock:
        mgr._models[VOICE].last_access_time = time.time() - idle_s
    mgr._update_priorities()
    mgr._evict_idle_models()


def test_one_name_for_the_voice_on_every_side(worker):
    from integrations.channels.media.tts_router import _engine_id_to_catalog_id
    assert _engine_id_to_catalog_id('mms_tts') == VOICE
    assert worker()._lifecycle_name() == VOICE
    # Not a voice: its own name, as the orchestrator tracks whisper.
    assert worker('whisper')._lifecycle_name() == 'whisper'


def test_the_active_voice_outlives_more_than_300_s_idle(mlm, worker):
    _register()
    mlm.mgr.set_pressure_evict_only(VOICE, True)      # Nunba, J214
    _register()                                         # the next synth
    with mlm.mgr._lock:
        assert mlm.mgr._models[VOICE].pressure_evict_only is True, (
            'a re-register wiped the pin')
    _idle_sweep(mlm.mgr)
    assert mlm.unloaded == [], 'the idle sweep evicted the pinned voice'
    tw = worker()
    tw._on_idle()
    assert tw._worker is not None and tw._worker.stops == 0, (
        'the worker idle timer stopped the pinned voice after 301 s')
    assert tw._idle_timer is not None and tw._idle_timer.is_alive(), (
        'the held worker is not looked at again')


def test_a_pin_staged_before_the_voice_is_tracked_holds_it(mlm, worker):
    """The boot warm-up pins the voice before any synth registers it."""
    r = mlm.mgr.set_pressure_evict_only(VOICE, True)
    assert r['tracked'] is False
    tw = worker()
    tw._on_idle()
    assert tw._worker is not None and tw._worker.stops == 0
    _register()
    with mlm.mgr._lock:
        assert mlm.mgr._models[VOICE].pressure_evict_only is True, (
            'the staged pin was not taken when the voice was registered')
        assert 'pressure_evict_only' not in mlm.mgr._persisted_hints.get(VOICE, {})


def test_an_unpinned_voice_still_stops_after_its_idle_time(mlm, worker):
    _register('gpu')    # on the CPU it is kept (test_idle_time_alone_...)
    tw = worker()
    tw._on_idle()
    assert tw._worker is None and tw._idle_timer is None


def test_a_moved_pin_lets_the_old_voice_go(mlm, worker):
    """Pins are bounded: set_language unpins the voice it leaves.  A voice
    on the GPU; one on the CPU stays until RAM pressure, pinned or not."""
    _register('gpu')
    mlm.mgr.set_pressure_evict_only(VOICE, True)
    mlm.mgr.set_pressure_evict_only(VOICE, False)
    _register('gpu')
    _idle_sweep(mlm.mgr)
    assert mlm.unloaded == [VOICE]
    tw = worker()
    tw._on_idle()
    assert tw._worker is None


@pytest.mark.parametrize('device, pressure, stops', [
    ('cpu', 'ram', True),       # a CPU voice yields to RAM pressure
    ('gpu', 'vram', True),      # a GPU voice yields to VRAM pressure
    ('cpu', 'vram', False),     # stopping a CPU voice frees no VRAM
    ('gpu', 'ram', False),      # nor a GPU voice RAM (phase 4 takes CPU models)
])
def test_memory_pressure_still_stops_a_pinned_voice(mlm, worker, device, pressure, stops):
    _register(device)
    mlm.mgr.set_pressure_evict_only(VOICE, True)
    mlm.pressure[pressure] = True
    tw = worker()
    tw._on_idle()
    assert (tw._worker is None) is stops


def test_a_staged_pin_yields_to_either_pressure(mlm, worker):
    mlm.mgr.set_pressure_evict_only(VOICE, True)
    mlm.pressure['vram'] = True
    tw = worker()
    tw._on_idle()
    assert tw._worker is None


@pytest.mark.parametrize('pressure', [None, 'vram', 'ram'])
def test_a_temporary_pin_staged_before_the_voice_is_tracked_holds_it(mlm, worker, pressure):
    """#242, build #40: Nunba keeps the active voice with the lifecycle's
    temporary pin (set_pinned).  The boot warm-up sets it before any synth
    registers the voice; the worker's timer must keep it, whatever the
    pressure, as it keeps a tracked pinned record."""
    r = mlm.mgr.set_pinned(VOICE, True)
    assert r['tracked'] is False
    if pressure:
        mlm.pressure[pressure] = True
    tw = worker()
    tw._on_idle()
    assert tw._worker is not None and tw._worker.stops == 0
    tw._idle_timer.cancel()
    _register('gpu')
    with mlm.mgr._lock:
        assert mlm.mgr._models[VOICE].pinned is True
    tw._on_idle()
    assert tw._worker is not None and tw._worker.stops == 0
    tw._idle_timer.cancel()
    mlm.mgr.set_pinned(VOICE, False)    # its switch unloads it: idle time again
    tw._on_idle()
    assert tw._worker is None


def test_the_lifecycle_pressure_phase_still_takes_a_pinned_gpu_voice(mlm):
    _register('gpu')
    mlm.mgr.set_pressure_evict_only(VOICE, True)
    with mlm.mgr._lock:
        mlm.mgr._models[VOICE].last_access_time = time.time() - 400
    mlm.mgr._update_priorities()
    mlm.pressure['vram'] = True
    mlm.mgr._respond_to_vram_pressure()
    assert mlm.unloaded == [VOICE]


def test_lru_eviction_still_stops_a_pinned_voice(mlm, worker, monkeypatch):
    import importlib
    from integrations.service_tools import gpu_worker
    # The module, not the package's same-named VRAMManager attribute.
    vm = importlib.import_module('integrations.service_tools.vram_manager')
    _register('gpu')
    mlm.mgr.set_pressure_evict_only(VOICE, True)
    tw = worker()
    free = {'gb': 0.5}

    def _stop():
        tw._worker.stop()
        tw._worker = None
        free['gb'] = 3.0
    tw.stop = _stop
    monkeypatch.setattr(vm.vram_manager, 'get_free_vram', lambda: free['gb'])
    assert gpu_worker.try_free_vram(2.0, exclude_tool='indic_parler') is True
    assert tw._worker is None


def test_an_explicit_stop_still_stops_a_pinned_voice(mlm, worker):
    _register()
    mlm.mgr.set_pressure_evict_only(VOICE, True)
    tw = worker()
    proc = tw._worker
    tw.stop()
    assert tw._worker is None and proc.stops == 1


# ── A voice on the CPU holds no VRAM: idle time alone does not stop it ──
#
# Live, installed build #24, 4 Dec 2026: the mms_tts worker that loaded at
# 08:36 with 0.92 GB of the card free took the CPU (gpu_preferred_device, in
# its child), and its idle timer stopped it at 08:43:06 "to free VRAM" it
# never held.  The next reply paid a cold start: sentence 0 synth_ms=19484
# for 19 chars at 09:02:23, sentence 1 of the same reply 812 ms.
#
# Where a voice sits is its lifecycle record's device (ModelState.device),
# the one place holds(), the pressure phases and the dashboard read it; the
# worker tells it the device its first reply names (review rv_4b9e F1).

class _Replying(_Process):
    """The worker subprocess, answering from the device its model sits on
    (None: a tool whose replies name no device)."""

    def __init__(self, device):
        super().__init__()
        self.device = device

    def call(self, request):
        out = {'path': request.get('output_path'), 'duration': 1.0}
        if self.device is not None:
            out['device'] = self.device
        return out


@pytest.fixture
def clock(monkeypatch):
    """A fake monotonic clock for gpu_worker's idle check, nothing else."""
    from integrations.service_tools import gpu_worker
    now = {'t': 1000.0}
    fake = types.SimpleNamespace(**{k: getattr(time, k) for k in dir(time)
                                    if not k.startswith('_')})
    fake.monotonic = lambda: now['t']
    monkeypatch.setattr(gpu_worker, 'time', fake)
    return now


def _reply_then_idle_out(tw, clock):
    """A reply, then the idle time passes on the fake clock and the idle
    timer fires (run here instead of waited for)."""
    tw.call({'text': 'hi', 'output_path': 'x.wav'})
    clock['t'] += IDLE + 1
    tw._idle_timer.cancel()
    tw._on_idle()


def _said(caplog, words):
    return [r for r in caplog.records if words in r.getMessage()]


@pytest.fixture
def orch(monkeypatch, tmp_path):
    """The orchestrator a voice worker tells, over a catalog in tmp_path
    that holds the voice's row: nothing of the real catalog is read or
    written.  ``told`` lists each notify_loaded the worker made."""
    from integrations.service_tools import model_orchestrator as mo
    from integrations.service_tools.model_catalog import ModelCatalog, ModelEntry
    cat = ModelCatalog(catalog_path=str(tmp_path / 'catalog.json'))
    cat.register(ModelEntry(id=VOICE, name='MMS-TTS', model_type='tts',
                            idle_timeout_s=IDLE, downloaded=True), persist=False)
    o = mo.ModelOrchestrator(cat)
    told = []
    real = o.notify_loaded

    def notify_loaded(model_type, model_name, device='gpu', vram_gb=0):
        told.append((model_type, model_name, device))
        real(model_type, model_name, device=device, vram_gb=vram_gb)
    monkeypatch.setattr(o, 'notify_loaded', notify_loaded)
    monkeypatch.setattr(mo, 'get_orchestrator', lambda: o)
    return types.SimpleNamespace(orch=o, told=told)


def _device(mlm):
    """Where the lifecycle record says the voice sits (None: no record)."""
    with mlm.mgr._lock:
        state = mlm.mgr._models.get(VOICE)
        return state.device.value if state is not None else None


def test_a_worker_on_the_cpu_is_not_stopped_by_idle_time(mlm, orch, worker, clock, caplog):
    caplog.set_level('INFO', logger='integrations.service_tools.gpu_worker')
    tw = worker()
    tw._worker = proc = _Replying('cpu')
    tw.call({'text': 'first', 'output_path': 'x.wav'})
    _reply_then_idle_out(tw, clock)
    assert _device(mlm) == 'cpu', 'the lifecycle was not told the voice sits on the CPU'
    assert orch.told == [('tts', 'mms_tts', 'cpu')], (
        'the lifecycle is told once per start, not on every reply')
    assert tw._worker is proc and proc.stops == 0, (
        'the idle timer stopped a CPU voice: it frees no VRAM and the next '
        'reply waits for a cold start')
    assert tw._idle_timer is not None and tw._idle_timer.is_alive(), (
        'the kept worker is not looked at again, so RAM pressure could not end it')
    assert not _said(caplog, 'stopping worker')


def test_a_worker_on_the_gpu_still_stops_after_its_idle_time(mlm, orch, worker, clock, caplog):
    caplog.set_level('INFO', logger='integrations.service_tools.gpu_worker')
    tw = worker()
    tw._worker = proc = _Replying('cuda')
    _reply_then_idle_out(tw, clock)
    assert _device(mlm) == 'gpu'
    assert tw._worker is None and proc.stops == 1
    assert len(_said(caplog, 'stopping worker to free VRAM')) == 1


def test_a_worker_that_is_not_a_voice_tells_the_lifecycle_nothing(mlm, orch, worker):
    """Its own load registers it (phonetic_tool, whisper_tool); the keep is
    for a voice only (review rv_4b9e F2: only a voice was seen live)."""
    tw = worker('phonetic')
    tw._worker = _Replying('cpu')
    tw.call({'text': 'x', 'output_path': 'x.wav'})
    assert orch.told == []


@pytest.mark.parametrize('model_type, device, kept', [
    ('tts', 'cpu', True),        # a voice on the CPU: unloading it frees no VRAM
    ('tts', 'gpu', False),       # a voice on the GPU: its VRAM goes to the next model
    ('phonetic', 'cpu', False),  # not a voice: swept as before
])
def test_idle_time_alone_never_sweeps_a_voice_on_the_cpu(mlm, model_type, device, kept):
    """One rule for the lifecycle's idle sweep and a worker's idle timer
    (holds()): the two give one answer for the same record."""
    from integrations.service_tools.model_lifecycle import ModelDevice, ModelState
    with mlm.mgr._lock:
        mlm.mgr._models['m'] = ModelState(
            name='m', model_type=model_type, device=ModelDevice(device),
            last_access_time=time.time() - 400, idle_timeout_s=IDLE)
    mlm.mgr._update_priorities()
    mlm.mgr._evict_idle_models()
    assert (mlm.unloaded == []) is kept
    assert mlm.mgr.holds('m') is kept


def test_ram_pressure_still_stops_a_worker_on_the_cpu(mlm, orch, worker, clock):
    """The rule above (a CPU voice yields to RAM pressure) holds for a voice
    whose worker said it runs on the CPU: by its idle timer, and by the
    lifecycle's own RAM-pressure phase, which now sees it."""
    tw = worker()
    tw._worker = proc = _Replying('cpu')
    tw.call({'text': 'first', 'output_path': 'x.wav'})
    mlm.pressure['ram'] = True
    mlm.mgr._respond_to_ram_pressure()
    assert mlm.unloaded == [VOICE], 'the RAM-pressure phase cannot see the CPU voice'
    _reply_then_idle_out(tw, clock)
    assert tw._worker is None and proc.stops == 1


def test_a_new_start_tells_the_lifecycle_its_device_again(mlm, orch, worker, monkeypatch):
    """A restarted worker may land elsewhere: each start tells the lifecycle
    the device its own first reply names."""
    from integrations.service_tools import gpu_worker

    class _Started(_Replying):
        def __init__(self, **kwargs):
            super().__init__('cuda')

        def start(self):
            pass

    tw = worker()
    tw._worker = _Replying('cpu')
    tw.call({'text': 'first', 'output_path': 'x.wav'})
    assert _device(mlm) == 'cpu'
    tw.stop()
    monkeypatch.setattr(gpu_worker, 'GPUWorker', _Started)
    # No real per-voice venv is read or repaired.
    monkeypatch.setattr(gpu_worker, '_resolve_backend_venv_python', lambda name: None)
    monkeypatch.setattr(tw, '_allocate_vram', lambda: True)
    monkeypatch.setattr(tw, '_ensure_vram_headroom', lambda: None)
    tw.call({'text': 'again', 'output_path': 'x.wav'})
    assert orch.told == [('tts', 'mms_tts', 'cpu'), ('tts', 'mms_tts', 'cuda')]
    assert _device(mlm) == 'gpu'


def test_a_voice_in_use_is_not_idle_to_the_lifecycle(mlm, orch, worker):
    """Each reply marks the voice used in its record, as phonetic_tool and
    voiceprint mark theirs.  A record the start registered and nothing
    touched again read as idle mid-conversation, and the CPU-pressure phase
    (it takes IDLE records) would let a voice in use go."""
    tw = worker()
    tw._worker = _Replying('cpu')
    tw.call({'text': 'first', 'output_path': 'x.wav'})
    assert _device(mlm) == 'cpu'
    with mlm.mgr._lock:
        mlm.mgr._models[VOICE].last_access_time = time.time() - 400
    tw.call({'text': 'again', 'output_path': 'x.wav'})
    mlm.mgr._update_priorities()
    mlm.mgr._respond_to_cpu_pressure()
    assert mlm.unloaded == []


@pytest.mark.parametrize('pressure, stops', [('vram', True), (None, False)])
def test_a_pinned_voice_a_lifecycle_phase_unloaded_still_yields_to_pressure(
        mlm, worker, monkeypatch, pressure, stops):
    """A lifecycle unload of a voice row stops no worker: stop_tool knows no
    voice worker, and on_tool_stopped marks the record unloaded.  The worker
    then asks holds() about a record that says nowhere, and as for a staged
    pin either pressure ends it.  It read as on the CPU, so a GPU voice the
    VRAM-pressure phase had let go was kept under that pressure by its own
    timer: the live 09:50-09:55 case once every start registers the voice."""
    _register('gpu')
    mlm.mgr.set_pressure_evict_only(VOICE, True)
    monkeypatch.setattr(mlm.mgr, '_persist_state_to_disk', lambda **kw: None)
    monkeypatch.setattr(mlm.mgr, '_emit_event', lambda *a, **kw: None)
    monkeypatch.setattr(mlm.mgr, '_get_model_capabilities', lambda name: {})
    monkeypatch.setattr(mlm.mgr, '_do_unload', mlm.mgr._on_tool_stopped)
    with mlm.mgr._lock:
        mlm.mgr._models[VOICE].last_access_time = time.time() - 400
    mlm.mgr._update_priorities()
    mlm.pressure['vram'] = True
    mlm.mgr._respond_to_vram_pressure()
    assert _device(mlm) == 'unloaded'
    mlm.pressure['vram'] = pressure == 'vram'
    tw = worker()
    tw._on_idle()
    assert (tw._worker is None) is stops


# ── One word for the GPU (rv_5218, review of 521896865) ──────────────────
# A voice's reply names its device as torch does: 'cuda' (gpu_preferred_device
# and the fixed-GPU tools).  The voice engine passes that word on
# (Nunba TTSEngine.speaks_on, read by the read-aloud route), and so does the
# worker.  The catalog row, the VRAM book and the lifecycle record each read
# 'gpu' only, so a voice that said 'cuda' was booked nowhere on the GPU and
# recorded as on the CPU, which the keep rule holds through idle and through
# VRAM pressure.  notify_loaded is the one place the word is translated.
# Kokoro on audio.cpp names the build its server runs on (kokoro_tool's
# _start_audio_cpp): 'vulkan' and 'metal' are GPUs too, booked by its worker
# like 'cuda' (conf_1215 K1).

@pytest.mark.parametrize('said, on', [
    ('cuda', 'gpu'), ('cuda:0', 'gpu'), ('gpu', 'gpu'), ('cpu', 'cpu'),
    ('vulkan', 'gpu'), ('metal', 'gpu')])
def test_a_voice_that_says_cuda_is_on_the_gpu_in_all_three_books(
        mlm, orch, monkeypatch, said, on):
    from integrations.service_tools.vram_manager import vram_manager
    booked = []
    monkeypatch.setattr(vram_manager, 'allocate',
                        lambda key: booked.append(key) or True)
    entry = orch.orch._catalog.get(VOICE)
    entry.vram_gb = 1.5
    orch.orch.notify_loaded('tts', 'mms_tts', device=said)
    assert entry.device == on, 'the catalog row'
    assert _device(mlm) == on, 'the lifecycle record'
    assert booked == ([orch.orch._vram_key(entry)] if on == 'gpu' else []), (
        'the VRAM book')


@pytest.mark.parametrize('said', ['cuda', 'cuda:0'])
def test_a_cuda_worker_is_a_gpu_voice_that_vram_pressure_releases(
        mlm, orch, worker, clock, said):
    tw = worker()
    tw._worker = proc = _Replying(said)
    tw.call({'text': 'first', 'output_path': 'x.wav'})
    assert orch.told == [('tts', 'mms_tts', said)], (
        "the worker passes its reply's word on; notify_loaded translates it")
    assert _device(mlm) == 'gpu'
    mlm.mgr.set_pressure_evict_only(VOICE, True)       # the active voice, J214
    assert mlm.mgr.holds(VOICE) is True
    mlm.pressure['vram'] = True
    assert mlm.mgr.holds(VOICE) is False, (
        'a GPU voice was kept under VRAM pressure: its memory is never freed')
    _reply_then_idle_out(tw, clock)
    assert tw._worker is None and proc.stops == 1
