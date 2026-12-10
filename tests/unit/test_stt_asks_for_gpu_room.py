"""A Whisper worker that starts on the CPU asks the existing swap for GPU room, once (#393).

Build #40, 10 Dec 15:51 IST: Whisper came back from its idle stop with 0.87 GB
free beside the 4B, the 0.8B and the face, so the ladder answered 'cpu' and
it decoded there at p50 10.4 s, p90 26.8 s.  The swap that makes GPU room (the
chat model steps down one mode, then the lifecycle's request_swap) was never
asked for it: only a load() asks, and Whisper's start does not come through
load().  #333 moves a CPU worker back when room appears, but room never
appeared by itself.

So the start stays what it was (on the CPU, at once), and the swap is asked
once per start on a thread of its own: the step waits for the chat model's gap
and restarts it, which inside the request would be the 12-02 hang again for
every open mic.  The #333 branch runs on every request and never asks.

Through the real _stt_call, the real ToolWorker and the real orchestrator
method.  Stood in for: the worker process, the ladder's answer, the booking,
the size resolver, and the lifecycle manager the swap is asked of; no GPU is
read.
"""
import importlib
import threading
import types

import pytest

from core.subprocess_safe import NO_GPU
from integrations.service_tools import gpu_worker as gw
from integrations.service_tools import model_lifecycle as ml
from integrations.service_tools import model_orchestrator as mo
from integrations.service_tools.model_catalog import ModelEntry
import integrations.service_tools.whisper_tool as wt

REQUEST = {'op': 'transcribe', 'audio_path': 'a.wav', 'language': 'en'}
SMALL = 'stt-faster-whisper-small'
#: The thread the ask runs on (whisper_tool._ask_for_gpu_room).
ASK_THREAD = 'stt_gpu_room'


class _Process:
    """The worker process, as GPUWorker: it keeps the env its start gave it,
    and its reply names the device it decoded on."""

    def __init__(self, name, module, startup_timeout=60.0, request_timeout=120.0,
                 python_exe=None, env=None, args=None):
        self.name = name
        self.env = env or {}
        self.alive = False

    def start(self):
        self.alive = True

    def is_alive(self):
        return self.alive

    def stop(self, timeout=5.0):
        self.alive = False

    def call(self, request):
        if not self.alive:
            raise gw.WorkerNotReady(f'{self.name}: worker is not running')
        hidden = self.env.get('CUDA_VISIBLE_DEVICES') == NO_GPU
        return {'text': 'ok', 'language': 'en', 'device': 'cpu' if hidden else 'cuda'}


class _Orchestrator:
    """The orchestrator's one entry for this ask, as whisper_tool reaches it
    (get_orchestrator().make_gpu_room): it records each ask and can be held."""

    def __init__(self):
        self.asked = []                     # the catalog id of every ask
        self.fits = []                      # what each ask's own ladder check answered
        self.began = threading.Event()
        self.hold = None                    # an Event the swap waits on
        self.done = threading.Event()

    def make_gpu_room(self, model_id, fits_now):
        self.asked.append(model_id)
        self.began.set()
        if self.hold is not None:
            assert self.hold.wait(10), 'the held swap was never let go'
        self.fits.append(fits_now())
        self.done.set()
        return True


class _Lifecycle:
    """The lifecycle manager, as the swap asks it: the chat model's step down,
    request_swap, undo_swap.  Signatures as model_lifecycle's."""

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
        return False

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
def stt(monkeypatch):
    """The STT tool as the app has it, with a dead worker and the ladder at
    'cpu'; ``orch`` stands where get_orchestrator() answers."""
    tool = gw.ToolWorker(tool_name='whisper', tool_module='integrations.service_tools.whisper_tool',
                         vram_budget='whisper_base', output_subdir='stt', engine='whisper',
                         idle_timeout=0)
    w = types.SimpleNamespace(tool=tool, made=[], ladder='cpu', asks=[], orch=_Orchestrator())

    class _Made(_Process):
        def __init__(self, **kw):
            super().__init__(**kw)
            w.made.append(self)

    def _ask(tool_name, need=None, running=False, below=None, leave_gb=0.0):
        w.asks.append(tool_name)
        return w.ladder

    vm = importlib.import_module('integrations.service_tools.vram_manager').vram_manager
    monkeypatch.setattr(vm, 'suggest_offload_mode', _ask)
    monkeypatch.setattr(vm, 'refresh_gpu_info', lambda *a, **k: None)
    monkeypatch.setattr(gw, 'GPUWorker', _Made)
    monkeypatch.setattr(gw, '_resolve_backend_venv_python', lambda name: None)
    monkeypatch.setattr(gw, 'try_free_vram', lambda *a, **k: True)
    monkeypatch.setattr(tool, '_allocate_vram', lambda: True)
    monkeypatch.setattr(tool, '_ensure_vram_headroom', lambda: None)
    monkeypatch.setattr(tool, '_release_vram', lambda: None)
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
    """The real orchestrator's swap entry over Whisper small's row, with the
    lifecycle manager stood in for and a card that has a GPU."""
    row = ModelEntry(id=SMALL, name='Whisper Small (faster-whisper)', model_type='stt',
                     vram_gb=0.5, ram_gb=1.0)
    orch = object.__new__(mo.ModelOrchestrator)
    orch._catalog = {SMALL: row}
    world = types.SimpleNamespace(orch=orch, row=row, mlm=_Lifecycle(), gpu=True)
    orch._get_compute_state = lambda: {'gpu_available': world.gpu, 'vram_free_gb': 0.87,
                                       'ram_free_gb': 8.0}
    monkeypatch.setattr(ml, 'get_model_lifecycle_manager', lambda: world.mlm)
    vm = importlib.import_module('integrations.service_tools.vram_manager').vram_manager
    monkeypatch.setattr(vm, 'refresh_gpu_info', lambda *a, **k: None)
    return world


# ── the request ──────────────────────────────────────────────────────

def test_a_cpu_start_answers_before_the_swap_ends(stt):
    """(a) The swap waits for the chat model's gap and restarts it: the request
    that started the worker is answered on the CPU while that still runs."""
    stt.orch.hold = threading.Event()
    out = wt._stt_call(dict(REQUEST))

    assert out.get('text') == 'ok' and out.get('device') == 'cpu', out
    assert stt.tool.run_mode == 'cpu'
    assert stt.orch.began.wait(5), 'a CPU start asked nobody for GPU room'
    assert not stt.orch.done.is_set(), 'the request waited for the swap'
    stt.orch.hold.set()
    assert stt.orch.done.wait(5)


def test_a_cpu_start_asks_the_swap_once_for_its_own_row(stt):
    """(b) One ask for one start, under the catalog row of the size it runs."""
    wt._stt_call(dict(REQUEST))
    _settle()

    assert stt.orch.asked == [SMALL], stt.orch.asked
    assert wt._CATALOG_ID_TO_FASTER_WHISPER_SIZE[SMALL] == wt._stt_worker_size


def test_the_ask_is_told_by_the_ladder_whether_it_now_fits(stt):
    """What the swap checks afterwards is the ladder's own answer for the key
    the worker books, the one question the start asked."""
    wt._stt_call(dict(REQUEST))
    _settle()
    assert stt.orch.fits == [False]
    assert set(stt.asks) == {'whisper_small'}, stt.asks

    stt.tool.stop()
    stt.orch.hold = threading.Event()
    wt._stt_call(dict(REQUEST))
    assert stt.orch.began.wait(5)
    stt.ladder = 'gpu'                      # the swap made the room
    stt.orch.hold.set()
    _settle()
    assert stt.orch.fits == [False, True]


def test_the_per_request_reask_never_asks_for_a_swap(stt):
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


def test_a_gpu_start_asks_for_no_swap(stt):
    """(f) The card has the room: nothing is asked of anyone."""
    stt.ladder = 'gpu'
    out = wt._stt_call(dict(REQUEST))
    _settle()

    assert out.get('device') == 'cuda', out
    assert stt.orch.asked == []


def test_a_ladder_that_cannot_be_asked_asks_for_no_swap(stt, monkeypatch):
    """No answer places the worker as before, and makes no room for it."""
    vm = importlib.import_module('integrations.service_tools.vram_manager').vram_manager

    def _broken(*a, **k):
        raise RuntimeError('no reading')
    monkeypatch.setattr(vm, 'suggest_offload_mode', _broken)
    out = wt._stt_call(dict(REQUEST))
    _settle()

    assert out.get('text') == 'ok', out
    assert stt.tool.run_mode is None
    assert stt.orch.asked == []


def test_a_swap_that_raises_leaves_the_cpu_worker_answering(stt):
    """The ask is beside the request, never in it: its failure changes no
    answer, and the next start can ask again."""
    def _raises(model_id, fits_now):
        stt.orch.asked.append(model_id)
        raise RuntimeError('the swap broke')
    stt.orch.make_gpu_room = _raises

    assert wt._stt_call(dict(REQUEST)).get('device') == 'cpu'
    _settle()
    assert wt._stt_call(dict(REQUEST)).get('device') == 'cpu'
    stt.tool.stop()
    assert wt._stt_call(dict(REQUEST)).get('device') == 'cpu'
    _settle()

    assert stt.orch.asked == [SMALL, SMALL], 'a later start could not ask after a failed ask'


# ── the orchestrator's entry ─────────────────────────────────────────

def test_the_entry_is_the_existing_swap(orchestrator):
    """The chat model's step down first, for this row; when it moves and the
    ladder then fits, the room stays made."""
    made = orchestrator.orch.make_gpu_room(SMALL, lambda: True)

    assert made is True
    (for_id, _names, need), = orchestrator.mlm.stepped
    assert for_id == SMALL
    assert need >= orchestrator.row.vram_gb
    assert orchestrator.mlm.swaps == [], 'a model was evicted although the step made the room'
    assert orchestrator.mlm.undone == []


def test_a_swap_that_still_does_not_fit_is_undone(orchestrator):
    """(d) The ladder still answers 'cpu' after the swap: what it moved is
    given back at once, as load() gives back a swap whose load does not fit."""
    made = orchestrator.orch.make_gpu_room(SMALL, lambda: False)

    assert made is False
    assert orchestrator.mlm.undone == [SMALL]


def test_no_swap_made_means_nothing_to_undo(orchestrator):
    """The chat model did not step and nothing could be evicted: the ladder is
    not asked again and no undo runs."""
    orchestrator.mlm.step_moves = False
    asked = []
    made = orchestrator.orch.make_gpu_room(SMALL, lambda: asked.append(1) or True)

    assert made is False
    assert orchestrator.mlm.swaps == [(SMALL, 'gpu', None)], 'the lifecycle swap was not asked'
    assert asked == [] and orchestrator.mlm.undone == []


def test_a_box_with_no_gpu_asks_for_no_swap(orchestrator):
    """Every box without NVIDIA is answered 'cpu' at each start: no swap is
    asked where there is no card to make room on, as in load()."""
    orchestrator.gpu = False
    assert orchestrator.orch.make_gpu_room(SMALL, lambda: True) is False
    assert orchestrator.mlm.stepped == [] and orchestrator.mlm.swaps == []


def test_a_row_the_catalog_does_not_have_asks_for_no_swap(orchestrator):
    assert orchestrator.orch.make_gpu_room('stt-not-a-row', lambda: True) is False
    assert orchestrator.mlm.stepped == [] and orchestrator.mlm.swaps == []


# ── the name ─────────────────────────────────────────────────────────

def test_the_swap_names_whisper_as_its_own_worker_does(stt, orchestrator):
    """(e) The chat model's step is given back when its holder has left the
    GPU, and a holder the lifecycle cannot find reads as still holding
    (model_lifecycle._chat_room_held).  Whisper's worker marks its use, its
    hold and its mic under its own name; the swap must name it the same, or
    the projector never moves back.  End to end: the real request, the real
    entry."""
    stt.orch = orchestrator.orch
    wt._stt_call(dict(REQUEST))
    _settle()

    (for_id, names, _need), = orchestrator.mlm.stepped
    assert for_id == SMALL
    assert names[0] == stt.tool._lifecycle_name() == 'whisper', names
    assert names[1] == 'whisper_small', names
    assert orchestrator.mlm.undone == [SMALL], 'the ladder still said cpu and nothing was undone'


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
