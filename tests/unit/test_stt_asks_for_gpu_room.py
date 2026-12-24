"""A Whisper worker that starts on the CPU asks the chat model to step down for it, once (#393).

Build #40, 10 Dec 15:51 IST: Whisper came back from its idle stop with 0.87 GB
free beside the 4B, the 0.8B and the face, so the ladder answered 'cpu' and
it decoded there at p50 10.4 s, p90 26.8 s.  Nothing asked for room on its
behalf: only a load() asks, and Whisper's start does not come through load().
#333 moves a CPU worker back when room appears, but room never appeared by
itself.

So the start stays what it was (on the CPU, at once), and the room is asked
once per start on a thread of its own: the step waits for the chat model's gap
and restarts it, which inside the request would be the 12-02 hang again for
every open mic.  The #333 branch runs on every request and never asks.

What is asked is the chat model's step down and nothing else (owner, 10 Dec:
which model gives way "depends on what the primary functionality or task is",
"ideally no sensory loss", and that choice is the model's from context, never
a fixed order).  The step loses no sense; the lifecycle's evicting swap
(request_swap) would close another model, so it is never reached from here.

The step is given back when Whisper has left the GPU.  The lifecycle reads
that from Whisper's own record, so the parent's worker tells it where it runs
at its first reply of each start (review of fad2c4f8e: no record existed at
runtime, which read as "still holding" for ever).  That the worker stopped is
found by the lifecycle tick's own sync, which marks the record of a worker
that is no longer alive as unloaded (_refresh_memory_state).

Through the real _stt_call, the real ToolWorker, the real orchestrator methods
and a real ModelLifecycleManager (its queue, _chat_room_held, its tick's sync).
Stood in for: the worker process, the ladder's answer, the booking, the size
resolver, and the chat model's own move (its gap, its next mode, its restart);
no GPU is read.
"""
import importlib
import threading
import time
import types

import pytest

from core.subprocess_safe import NO_GPU
from integrations.service_tools import gpu_worker as gw
from integrations.service_tools import model_lifecycle as ml
from integrations.service_tools import model_orchestrator as mo
from integrations.service_tools.model_catalog import ModelCatalog, ModelEntry
import integrations.service_tools.whisper_tool as wt

vmod = importlib.import_module('integrations.service_tools.vram_manager')

REQUEST = {'op': 'transcribe', 'audio_path': 'a.wav', 'language': 'en'}
SMALL = 'stt-faster-whisper-small'
#: The thread the ask runs on (whisper_tool._ask_for_gpu_room).
ASK_THREAD = 'stt_gpu_room'


class _Process:
    """The worker process, as GPUWorker: it keeps the env its start gave it,
    and its reply names the device it decoded on, as the STT worker's does
    (whisper_tool._synthesize; pinned below by
    test_the_stt_worker_s_reply_names_its_device)."""

    def __init__(self, name, module, startup_timeout=60.0, request_timeout=120.0,
                 python_exe=None, env=None, args=None):
        self.name = name
        self.env = env or {}
        self.alive = False

    def start(self):
        self.alive = True

    def is_alive(self):
        return self.alive

    def is_starting(self):
        # Its start is done at once: never a start left loading.
        return False

    def stop(self, timeout=5.0):
        self.alive = False

    def call(self, request):
        if not self.alive:
            raise gw.WorkerNotReady(f'{self.name}: worker is not running')
        hidden = self.env.get('CUDA_VISIBLE_DEVICES') == NO_GPU
        return {'text': 'ok', 'language': 'en', 'device': 'cpu' if hidden else 'cuda'}


class _Orchestrator:
    """The orchestrator, as the STT tool and its worker reach it: the one
    entry for the ask (make_gpu_room), recorded with the thread it ran on and
    able to be held, and what the worker tells of its start (notify_loaded)."""

    def __init__(self):
        self.asked = []                     # the catalog id of every ask
        self.threads = []                   # the thread each ask ran on
        self.fits = []                      # what each ask's own ladder check answered
        self.told = []                      # (model_type, model_name, device) of every start told
        self.began = threading.Event()
        self.hold = None                    # an Event the ask waits on
        self.done = threading.Event()

    def make_gpu_room(self, model_id, fits_now):
        self.asked.append(model_id)
        self.threads.append(threading.current_thread().name)
        self.began.set()
        if self.hold is not None:
            assert self.hold.wait(10), 'the held ask was never let go'
        self.fits.append(fits_now())
        self.done.set()
        return True

    def notify_loaded(self, model_type, model_name, device='gpu', vram_gb=0):
        self.told.append((model_type, model_name, device))


class _Lifecycle:
    """The lifecycle manager, as the orchestrator's entry may ask it: the chat
    model's step down, undo_swap, and the evicting swap (request_swap), which
    says it made room so that a call to it could not pass unseen.  Signatures
    as model_lifecycle's."""

    def __init__(self):
        self.stepped = []                   # (for_id, for_names, need_gb)
        self.swaps = []
        self.undone = []
        self.step_moves = True

    def step_chat_model_down(self, for_id, for_names, for_label, need_gb):
        self.stepped.append((for_id, tuple(for_names), need_gb))
        return self.step_moves

    def request_swap(self, needed_model, needed_type='gpu', evict_target=None):
        self.swaps.append((needed_model, needed_type, evict_target))
        return True

    def undo_swap(self, evicted_for):
        self.undone.append(evicted_for)
        return ['llm']


def _settle():
    """Wait for every ask in flight, so a count read after it is final."""
    for t in threading.enumerate():
        if t.name == ASK_THREAD:
            t.join(timeout=10)
            assert not t.is_alive(), 'an ask for GPU room never ended'


@pytest.fixture
def lifecycle(monkeypatch, tmp_path):
    """A fresh, real lifecycle manager as the process's one, its state file in
    tmp_path.  The chat model's own move is stood in for (it holds GPU room,
    its next mode exists, its gap comes, its restart works), so what the step
    queues, what holds that room and what gives it back are the manager's own
    code.  ``swaps``: each call to its evicting swap, which nothing here may
    make."""
    monkeypatch.setattr(ml, 'LIFECYCLE_STATE_FILE', tmp_path / 'lifecycle_state.json')
    mgr = ml.ModelLifecycleManager()
    mgr._models.clear()
    mgr._persisted_hints.clear()
    mgr._swap_queue.clear()
    monkeypatch.setattr(ml, '_lifecycle_manager', mgr)
    w = types.SimpleNamespace(mgr=mgr, moves=[], restores=[], swaps=[],
                              on_move=lambda: None)

    ladder = vmod.MODE_LADDER[vmod.LLM_BUDGET_KEY]
    vm = vmod.vram_manager
    monkeypatch.setattr(vm, 'get_allocations', lambda: {vmod.LLM_LEDGER_KEY: 4.67})
    monkeypatch.setattr(vm, 'llm_mode', lambda: ladder[0])
    monkeypatch.setattr(vm, 'allocate', lambda key: True)
    monkeypatch.setattr(vm, 'refresh_gpu_info', lambda *a, **k: None)
    monkeypatch.setattr(mgr, '_chat_model_next_mode',
                        lambda current, leave_gb, below=None: ladder[1])
    monkeypatch.setattr(mgr, '_chat_model_gap', lambda wait=True: True)

    def _move(mode, words):
        w.moves.append(mode)
        w.on_move()
        return True

    def _swap(needed_model, needed_type='gpu', evict_target=None):
        w.swaps.append((needed_model, needed_type, evict_target))
        return True

    monkeypatch.setattr(mgr, '_move_chat_model', _move)
    monkeypatch.setattr(mgr, '_restore_chat_model', lambda wait: w.restores.append(wait) or True)
    monkeypatch.setattr(mgr, 'request_swap', _swap)
    return w


def _worker(monkeypatch, tool_name):
    """A ToolWorker over the stand-in process, with its booking stood in for."""
    tool = gw.ToolWorker(tool_name=tool_name, tool_module='integrations.service_tools.whisper_tool',
                         vram_budget='whisper_base', output_subdir='stt', engine='whisper',
                         idle_timeout=0)
    monkeypatch.setattr(tool, '_allocate_vram', lambda: True)
    monkeypatch.setattr(tool, '_ensure_vram_headroom', lambda: None)
    monkeypatch.setattr(tool, '_release_vram', lambda: None)
    return tool


@pytest.fixture
def stt(monkeypatch, lifecycle):
    """The STT tool as the app has it, with a dead worker and the ladder at
    'cpu'; ``orch`` stands where get_orchestrator() answers."""
    tool = _worker(monkeypatch, 'whisper')
    w = types.SimpleNamespace(tool=tool, made=[], ladder='cpu', asks=[], orch=_Orchestrator(),
                              lifecycle=lifecycle)

    class _Made(_Process):
        def __init__(self, **kw):
            super().__init__(**kw)
            w.made.append(self)

    def _ask(tool_name, need=None, running=False, below=None, leave_gb=0.0):
        w.asks.append(tool_name)
        return w.ladder

    vm = vmod.vram_manager
    monkeypatch.setattr(vm, 'suggest_offload_mode', _ask)
    monkeypatch.setattr(gw, 'GPUWorker', _Made)
    monkeypatch.setattr(gw, '_resolve_backend_venv_python', lambda name: None)
    monkeypatch.setattr(gw, 'try_free_vram', lambda *a, **k: True)
    monkeypatch.setattr(wt, '_stt_tool', tool)
    monkeypatch.setattr(wt, '_stt_worker_size', None)
    monkeypatch.setattr(wt, '_stt_worker_cannot_start', None)
    monkeypatch.setattr(wt, 'faster_whisper_model_size', lambda: 'small')
    monkeypatch.setattr(wt, '_synthesize',
                        lambda model, req: {'text': 'ok', 'language': 'en', 'device': 'app'})
    monkeypatch.setattr(mo, 'get_orchestrator', lambda: w.orch)
    yield w
    if getattr(w.orch, 'hold', None) is not None:
        w.orch.hold.set()
    _settle()
    tool.stop()


@pytest.fixture
def orchestrator(monkeypatch):
    """The real orchestrator's entry over Whisper small's row, with the
    lifecycle manager stood in for and a card that has a GPU."""
    row = ModelEntry(id=SMALL, name='Whisper Small (faster-whisper)', model_type='stt',
                     vram_gb=0.5, ram_gb=1.0)
    orch = object.__new__(mo.ModelOrchestrator)
    orch._catalog = {SMALL: row}
    world = types.SimpleNamespace(orch=orch, row=row, mlm=_Lifecycle(), gpu=True)
    orch._get_compute_state = lambda: {'gpu_available': world.gpu, 'vram_free_gb': 0.87,
                                       'ram_free_gb': 8.0}
    monkeypatch.setattr(ml, 'get_model_lifecycle_manager', lambda: world.mlm)
    monkeypatch.setattr(vmod.vram_manager, 'refresh_gpu_info', lambda *a, **k: None)
    return world


@pytest.fixture
def real(stt, tmp_path):
    """The whole path with nothing of it stood in for: the STT tool and its
    worker, a real orchestrator over a catalog in tmp_path that holds Whisper
    small's row, and the real lifecycle manager.  The chat model's move makes
    the room, so the ladder answers 'gpu' from then on (``makes_room`` False:
    the step moves and it still does not fit)."""
    cat = ModelCatalog(catalog_path=str(tmp_path / 'catalog.json'))
    cat.register(ModelEntry(id=SMALL, name='Whisper Small (faster-whisper)', model_type='stt',
                            vram_gb=0.5, ram_gb=1.0, downloaded=True), persist=False)
    orch = mo.ModelOrchestrator(cat)
    orch._get_compute_state = lambda: {'gpu_available': True, 'vram_free_gb': 0.87,
                                       'ram_free_gb': 8.0}
    stt.orch = orch
    stt.makes_room = True
    stt.lifecycle.on_move = lambda: stt.makes_room and setattr(stt, 'ladder', 'gpu')
    stt.mgr = stt.lifecycle.mgr
    return stt


def _step(mgr):
    """The chat model's one step down on the swap queue."""
    (entry,) = [e for e in mgr._swap_queue if e.get('name') == 'llm']
    return entry


def _record(mgr, name='whisper'):
    with mgr._lock:
        return mgr._models.get(name)


def _the_idle_time_stops_whisper(world):
    """Whisper's own idle time passes and its worker stops."""
    world.tool.idle_timeout = 300.0
    world.tool._last_used = time.monotonic() - 301.0
    world.tool._on_idle()
    assert not world.tool.is_alive()


# ── the request ──────────────────────────────────────────────────────

def test_a_cpu_start_answers_before_the_ask_ends(stt):
    """(a) The step waits for the chat model's gap and restarts it: the request
    that started the worker is answered on the CPU while that still runs, so
    the ask is on its own thread and never in the request's."""
    stt.orch.hold = threading.Event()
    out = wt._stt_call(dict(REQUEST))

    assert out.get('text') == 'ok' and out.get('device') == 'cpu', out
    assert stt.tool.run_mode == 'cpu'
    assert stt.orch.began.wait(5), 'a CPU start asked nobody for GPU room'
    assert stt.orch.threads == [ASK_THREAD], (
        f'the ask ran inside the request ({stt.orch.threads}): every open mic would wait out '
        f'the chat model\'s gap and restart')
    assert not stt.orch.done.is_set(), 'the request waited for the ask'
    stt.orch.hold.set()
    assert stt.orch.done.wait(5)


def test_a_cpu_start_asks_once_for_its_own_row(stt):
    """(b) One ask for one start, under the catalog row of the size it runs."""
    wt._stt_call(dict(REQUEST))
    _settle()

    assert stt.orch.asked == [SMALL], stt.orch.asked
    assert wt._CATALOG_ID_TO_FASTER_WHISPER_SIZE[SMALL] == wt._stt_worker_size


def test_the_ask_is_told_by_the_ladder_whether_it_now_fits(stt):
    """What the ask checks afterwards is the ladder's own answer for the key
    the worker books, the one question the start asked."""
    wt._stt_call(dict(REQUEST))
    _settle()
    assert stt.orch.fits == [False]
    assert set(stt.asks) == {'whisper_small'}, stt.asks

    stt.tool.stop()
    stt.orch.hold = threading.Event()
    wt._stt_call(dict(REQUEST))
    assert stt.orch.began.wait(5)
    stt.ladder = 'gpu'                      # the step made the room
    stt.orch.hold.set()
    _settle()
    assert stt.orch.fits == [False, True]


def test_the_per_request_reask_never_asks_for_room(stt):
    """(c) #333 asks the ladder on every request while on the CPU.  It runs
    under an open mic all day: it must only read, whatever the ladder says."""
    wt._stt_call(dict(REQUEST))
    _settle()
    assert stt.orch.asked == [SMALL], 'the start did not ask'

    for _ in range(3):                      # alive on the CPU, card still short
        assert wt._stt_call(dict(REQUEST)).get('device') == 'cpu'
    stt.ladder = 'gpu'                      # room returned: #333 moves it
    assert wt._stt_call(dict(REQUEST)).get('device') == 'cuda'
    assert wt._stt_call(dict(REQUEST)).get('device') == 'cuda'
    _settle()

    assert stt.orch.asked == [SMALL], f'asked again on a live worker: {stt.orch.asked}'
    assert len(stt.made) == 2, 'the move to the GPU did not happen by #333 alone'


def test_two_requests_starting_one_worker_ask_once(stt):
    """The desktop mic and a phone clip both find the worker dead: one start,
    one ask."""
    stt.orch.hold = threading.Event()
    together = threading.Barrier(2)
    answers = []

    def _request(n):
        together.wait()
        answers.append(wt._stt_call(dict(REQUEST, audio_path=f'{n}.wav')))

    threads = [threading.Thread(target=_request, args=(n,), daemon=True) for n in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not any(t.is_alive() for t in threads), 'a request never came back'
    stt.orch.hold.set()
    _settle()

    assert sorted(a.get('text') for a in answers) == ['ok', 'ok'], answers
    assert stt.orch.asked == [SMALL], stt.orch.asked


def test_a_gpu_start_asks_for_no_room(stt):
    """(f) The card has the room: nothing is asked of anyone."""
    stt.ladder = 'gpu'
    out = wt._stt_call(dict(REQUEST))
    _settle()

    assert out.get('device') == 'cuda', out
    assert stt.orch.asked == []


def test_a_ladder_that_cannot_be_asked_asks_for_no_room(stt, monkeypatch):
    """No answer places the worker as before, and makes no room for it."""
    def _broken(*a, **k):
        raise RuntimeError('no reading')
    monkeypatch.setattr(vmod.vram_manager, 'suggest_offload_mode', _broken)
    out = wt._stt_call(dict(REQUEST))
    _settle()

    assert out.get('text') == 'ok', out
    assert stt.tool.run_mode is None
    assert stt.orch.asked == []


def test_an_ask_that_raises_leaves_the_cpu_worker_answering(stt):
    """The ask is beside the request, never in it: its failure changes no
    answer, and the next start can ask again."""
    def _raises(model_id, fits_now):
        stt.orch.asked.append(model_id)
        raise RuntimeError('the step broke')
    stt.orch.make_gpu_room = _raises

    assert wt._stt_call(dict(REQUEST)).get('device') == 'cpu'
    _settle()
    assert wt._stt_call(dict(REQUEST)).get('device') == 'cpu'
    stt.tool.stop()
    assert wt._stt_call(dict(REQUEST)).get('device') == 'cpu'
    _settle()

    assert stt.orch.asked == [SMALL, SMALL], 'a later start could not ask after a failed ask'


# ── the orchestrator's entry ─────────────────────────────────────────

def test_the_entry_is_the_chat_model_s_step_down(orchestrator):
    """The chat model's step down, for this row; when it moves and the ladder
    then fits, the room stays made."""
    made = orchestrator.orch.make_gpu_room(SMALL, lambda: True)

    assert made is True
    (for_id, _names, need), = orchestrator.mlm.stepped
    assert for_id == SMALL
    assert need >= orchestrator.row.vram_gb
    assert orchestrator.mlm.swaps == [], 'a model was evicted although the step made the room'
    assert orchestrator.mlm.undone == []


def test_a_step_that_still_does_not_fit_is_undone(orchestrator):
    """(d) The ladder still answers 'cpu' after the step: it is given back at
    once, as load() gives back a swap whose load does not fit."""
    made = orchestrator.orch.make_gpu_room(SMALL, lambda: False)

    assert made is False
    assert orchestrator.mlm.undone == [SMALL]
    assert orchestrator.mlm.swaps == []


@pytest.mark.parametrize('step_moves', [True, False])
@pytest.mark.parametrize('fits', [True, False])
def test_asking_for_room_never_reaches_the_evicting_swap(orchestrator, step_moves, fits):
    """Owner, 10 Dec: which model gives way depends on the task and is the
    model's choice from context, never a fixed order.  The ask does only the
    step that loses no sense; whatever the step and the ladder answer, the
    lifecycle's evicting swap is not called."""
    orchestrator.mlm.step_moves = step_moves
    orchestrator.orch.make_gpu_room(SMALL, lambda: fits)

    assert orchestrator.mlm.swaps == [], (
        f'request_swap was asked to evict a model for Whisper: {orchestrator.mlm.swaps}')


def test_no_step_made_means_no_room_and_nothing_to_undo(orchestrator):
    """The chat model did not step: no room was made, the ladder is not asked
    again, no undo runs, and no other model is closed in its place."""
    orchestrator.mlm.step_moves = False
    asked = []
    made = orchestrator.orch.make_gpu_room(SMALL, lambda: asked.append(1) or True)

    assert made is False
    assert asked == [] and orchestrator.mlm.undone == []
    assert orchestrator.mlm.swaps == []


def test_a_box_with_no_gpu_asks_for_nothing(orchestrator):
    """Every box without NVIDIA is answered 'cpu' at each start: nothing is
    asked where there is no card to make room on, as in load()."""
    orchestrator.gpu = False
    assert orchestrator.orch.make_gpu_room(SMALL, lambda: True) is False
    assert orchestrator.mlm.stepped == [] and orchestrator.mlm.swaps == []


def test_a_row_the_catalog_does_not_have_asks_for_nothing(orchestrator):
    assert orchestrator.orch.make_gpu_room('stt-not-a-row', lambda: True) is False
    assert orchestrator.mlm.stepped == [] and orchestrator.mlm.swaps == []


# ── the worker tells the lifecycle ───────────────────────────────────

def test_the_stt_worker_s_reply_names_its_device(monkeypatch):
    """What the parent's worker passes on is the worker process's own word
    for where its model sits, as a voice's reply names it.  The process the
    app itself decodes in (no worker could start) registers its own load, and
    its reply stays as it was."""
    monkeypatch.setattr(wt, '_transcribe_impl', lambda *a, **k: '{"text": "ok", "language": "en"}')
    monkeypatch.setattr(wt, '_faster_whisper_model_device', 'cuda')

    monkeypatch.setattr(wt, '_in_stt_worker', True)
    assert wt._synthesize(None, dict(REQUEST)).get('device') == 'cuda'
    monkeypatch.setattr(wt, '_faster_whisper_model_device', 'cpu')
    assert wt._synthesize(None, dict(REQUEST)).get('device') == 'cpu'

    monkeypatch.setattr(wt, '_in_stt_worker', False)
    assert 'device' not in wt._synthesize(None, dict(REQUEST))


def test_the_worker_tells_where_it_runs_once_per_start(stt):
    """The STT worker's own load registers nothing (the parent holds its
    booking), and its start does not come through load().  So the parent's
    worker tells the orchestrator at the first reply of each start: the row
    that books the key it holds, and the device its reply names."""
    wt._stt_call(dict(REQUEST))
    wt._stt_call(dict(REQUEST))
    assert stt.orch.told == [('stt', SMALL, 'cpu')], stt.orch.told

    stt.ladder = 'gpu'                      # #333 moves it: a new start
    wt._stt_call(dict(REQUEST))
    wt._stt_call(dict(REQUEST))
    _settle()
    assert stt.orch.told == [('stt', SMALL, 'cpu'), ('stt', SMALL, 'cuda')], stt.orch.told


def test_a_worker_that_is_no_runtime_tool_tells_nothing(stt, monkeypatch):
    """Every other worker is as it was: its own load registers it.  Here a
    worker the runtime tool table does not list, whose reply names a device."""
    other = _worker(monkeypatch, 'speaker-campplus-zh-en')
    try:
        assert other.call(dict(REQUEST)).get('device') == 'cuda'
    finally:
        other.stop()

    assert stt.orch.told == []


# ── the step is given back ───────────────────────────────────────────

def test_the_room_is_held_under_the_name_whisper_s_record_has(real):
    """(e) The chat model's step is given back when its holder has left the
    GPU, and a holder the lifecycle cannot find reads as still holding
    (model_lifecycle._chat_room_held).  The step names its holder by the
    orchestrator's rule; the record is written by the worker's own telling.
    Both are the real code here, and they must meet in one name.  A stopped
    worker's record is marked unloaded by the tick's own sync.

    One utterance and no more speech: the step ends after Whisper's only reply
    (it waits for the chat model's gap and restart), so nothing uses Whisper
    after the step, and the room still goes back when it stops (rv_181c F1)."""
    moved = real.lifecycle.on_move
    replied = threading.Event()

    def _the_move_ends_after_the_reply():
        # The call returns only once its reply has told the lifecycle, so the
        # step is stamped after the reply's own mark.  The record alone is too
        # early to go by: it is there from the registration, before that mark.
        assert replied.wait(timeout=10), "Whisper's only reply never came"
        moved()

    real.lifecycle.on_move = _the_move_ends_after_the_reply
    wt._stt_call(dict(REQUEST))
    replied.set()
    _settle()

    step = _step(real.mgr)
    assert step['evicted_for'] == SMALL
    assert step['holder'] == real.tool._lifecycle_name() == 'whisper', step
    record = _record(real.mgr, step['holder'])
    assert record is not None, (
        f"the step is held for {step['holder']!r} and the lifecycle has no record of that "
        f"name ({sorted(real.mgr._models)}): it reads as held for ever")
    assert real.mgr._chat_room_held(step) is True, 'a running Whisper does not hold its room'
    assert record.last_access_time == step['timestamp'], (
        'the step did not mark its running holder as using the room from the step on')

    real.tool.stop()
    real.mgr._refresh_memory_state()        # the tick's sync finds it not alive
    assert real.mgr._chat_room_held(step) is False, (
        'Whisper has stopped and the chat model\'s room still reads as held')


def test_whisper_s_idle_stop_gives_the_chat_model_its_room_back(real):
    """The 15:51 card, to its end: a CPU start, the step makes the room, #333
    moves the worker to the GPU, and when its idle time stops it the next tick
    moves the chat model back up.  Before this the projector stayed on the CPU
    until the app restarted."""
    assert wt._stt_call(dict(REQUEST)).get('device') == 'cpu'
    _settle()
    step = _step(real.mgr)
    assert real.lifecycle.moves == [vmod.MODE_LADDER[vmod.LLM_BUDGET_KEY][1]]

    assert wt._stt_call(dict(REQUEST)).get('device') == 'cuda'      # #333 moves it
    assert _record(real.mgr).device == ml.ModelDevice.GPU
    real.mgr._process_swap_queue()                                  # a tick while it runs
    assert real.lifecycle.restores == [], 'the room was taken back from a running Whisper'

    _the_idle_time_stops_whisper(real)

    real.mgr._refresh_memory_state()                                # the tick's sync
    assert _record(real.mgr).device == ml.ModelDevice.UNLOADED
    assert real.mgr._chat_room_held(step) is False
    real.mgr._process_swap_queue()                                  # the next tick
    assert real.lifecycle.restores == [False], 'the chat model was not moved back up'
    assert list(real.mgr._swap_queue) == []
    assert real.lifecycle.swaps == [], 'a model was evicted for Whisper'


def test_a_second_life_keeps_its_room_until_whisper_stops(real, monkeypatch):
    """Whisper's second life on the full card.  Its first life left a record,
    marked unloaded by the tick.  The second start is on the CPU again and asks
    again; this time the step ends before the first reply is told (a slow CPU
    decode), and a tick runs in between.  That old record is not a use of the
    new room: the room stays Whisper's while it lives, and goes back when it
    stops.  One step down and one move back up per life (review rv_five, F1 of
    700a20544: the room was handed back at that tick, so Whisper stayed on the
    CPU for the whole life and the chat model restarted twice for nothing)."""
    assert wt._stt_call(dict(REQUEST)).get('device') == 'cpu'       # the first life, to its end
    _settle()
    assert wt._stt_call(dict(REQUEST)).get('device') == 'cuda'
    _the_idle_time_stops_whisper(real)
    real.mgr._refresh_memory_state()
    real.mgr._process_swap_queue()
    assert list(real.mgr._swap_queue) == []
    assert _record(real.mgr).device == ml.ModelDevice.UNLOADED
    restores_of_the_first_life = list(real.lifecycle.restores)
    assert len(real.lifecycle.moves) == 1 and restores_of_the_first_life == [False]
    real.ladder = 'cpu'                     # the chat model is back up: the card is full again
    time.sleep(0.05)                        # the second life starts later than the first one's last use

    seen = {}
    plain_call = _Process.call

    def _the_first_reply_comes_after_the_step(self, request):
        if not seen:
            _settle()                       # the ask's step ends first
            step = _step(real.mgr)
            record = _record(real.mgr)
            seen['record'] = record.device
            seen['used_after_the_step'] = record.last_access_time >= step['timestamp']
            seen['held'] = real.mgr._chat_room_held(step)
            real.mgr._process_swap_queue()  # a tick before the first reply
            seen['queue'] = list(real.mgr._swap_queue)
            seen['restores'] = list(real.lifecycle.restores)
        return plain_call(self, request)

    monkeypatch.setattr(_Process, 'call', _the_first_reply_comes_after_the_step)
    assert wt._stt_call(dict(REQUEST)).get('device') == 'cpu'       # the second life starts
    _settle()

    assert seen['record'] == ml.ModelDevice.UNLOADED, (
        f'not the order under test: the step ended with the record at {seen["record"]}')
    assert seen['used_after_the_step'] is False, (
        'the first life\'s unloaded record was marked as a use of the new room')
    assert seen['held'] is True, 'a Whisper that is starting does not hold the room made for it'
    assert seen['restores'] == restores_of_the_first_life and len(seen['queue']) == 1, (
        f'the room was handed back while Whisper was starting: restores {seen["restores"]}, '
        f'queue {seen["queue"]}')

    step = _step(real.mgr)
    assert wt._stt_call(dict(REQUEST)).get('device') == 'cuda'      # #333 moves it into the room
    real.mgr._process_swap_queue()                                  # a tick while it runs
    assert real.lifecycle.restores == restores_of_the_first_life, (
        'the room was taken back from a running Whisper')
    assert real.mgr._chat_room_held(step) is True

    _the_idle_time_stops_whisper(real)
    real.mgr._refresh_memory_state()
    real.mgr._process_swap_queue()
    assert list(real.mgr._swap_queue) == [], 'the second life\'s room was not handed back'
    assert real.lifecycle.restores == restores_of_the_first_life + [False]
    assert len(real.lifecycle.moves) == 2, (
        f'the chat model stepped down more than once per life: {real.lifecycle.moves}')
    assert real.lifecycle.swaps == [], 'a model was evicted for Whisper'


def test_a_step_that_did_not_make_the_room_is_given_back_at_once(real):
    """The chat model stepped and the ladder still says 'cpu': the manager's
    own undo moves it back up now, the worker stays on the CPU, and no other
    model is closed for it."""
    real.makes_room = False
    assert wt._stt_call(dict(REQUEST)).get('device') == 'cpu'
    _settle()

    assert len(real.lifecycle.moves) == 1
    assert real.lifecycle.restores == [True], 'the step that made no room was not undone'
    assert list(real.mgr._swap_queue) == []
    assert real.lifecycle.swaps == []
    assert wt._stt_call(dict(REQUEST)).get('device') == 'cpu'


# ── the name ─────────────────────────────────────────────────────────

def test_every_faster_whisper_row_is_the_whisper_worker(stt):
    """One worker decodes every faster-whisper size."""
    for catalog_id in wt._CATALOG_ID_TO_FASTER_WHISPER_SIZE:
        row = types.SimpleNamespace(id=catalog_id)
        assert mo.ModelOrchestrator._lifecycle_name(row) == stt.tool._lifecycle_name(), catalog_id


def test_every_other_row_keeps_the_name_it_had():
    """The rule before #393, written out: the second word of the id when the
    offload table has it, else the id.  Every row the orchestrator maps, and
    the rows other tests name, still answer exactly that."""
    def _before(row_id):
        name = row_id.split('-')[1] if '-' in row_id else row_id
        return name if name in ml.CPU_OFFLOAD_TABLE else row_id

    others = [i for i in mo.ModelOrchestrator._CATALOG_TO_VRAM_KEY
              if i not in wt._CATALOG_ID_TO_FASTER_WHISPER_SIZE]
    others += ['tts-piper', 'tts-mms-tts', 'tts-dvitts-nano', 'tts-neutts-air', 'vlm-qwen08b',
               'llm-qwen3.5-4b-vl-recommended', 'phonetic-xlsr53', 'speaker-campplus-zh-en',
               'audio_gen-acestep', 'embodied-qwen-robotnav', 'whisper', 'llm']
    assert len(others) > 30
    for row_id in others:
        assert mo.ModelOrchestrator._lifecycle_name(
            types.SimpleNamespace(id=row_id)) == _before(row_id), row_id
    # The rows the old rule already read as their tool stay so.
    assert _before('stt-whisper-large') == 'whisper'
    assert _before('video_gen-avatarforcing') == 'avatarforcing'
    assert _before('stt-sherpa-whisper-small') == 'stt-sherpa-whisper-small'
