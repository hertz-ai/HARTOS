"""Whisper goes back to the GPU between requests when room returns (#333, design rev 3).

Build #36, 8 Dec: free VRAM fell to 0.7 GB at 10:17 IST, the Whisper worker
restarted at 10:18:59 on the CPU, and it stayed there until 16:56.  Decodes took
5.3-21.8 s (p50) against 0.4-0.8 s on the GPU.  The ladder was asked only when
the worker was not alive, and the open mic kept it alive all day.

The move is decided under the worker's own lock (ToolWorker._get_or_start, rv_333
R1), so two requests in flight restart it once.  It books first (rv_sttgpu C1): a
refused booking keeps the CPU worker and frees nothing, because the ladder's
reading can be two minutes old and another model may have taken the room since.
"Spawned off the GPU" is read from the env the start gave the worker
(CUDA_VISIBLE_DEVICES=NO_GPU, rv_sttgpu C2); a worker with no env never moves.

The move starts the GPU worker while the CPU worker still answers, and swaps
only once it is READY (rv_333c M1).  Until then the worker reads as alive, so a
request in the gap decides nothing again: not the size, not the booked key.  A
move whose start fails keeps the CPU worker and gives the booking back (rv_m1d
F-own, C1); a failure that passes waits out its own back-off, any other stops
moves until the app restarts (C2, C3).

Through the real _stt_call and the real ToolWorker.  Only the worker process
(GPUWorker), the ladder's answer, the booking, the size resolver, the back-off's
clock and the in-app decode are stood in for, as
test_the_last_spoken_voice_outlives_its_idle_timer does; no GPU is read.
"""
import importlib
import logging
import threading
import time
import types

import pytest

from core import circuit_breaker
from core.subprocess_safe import NO_GPU
from integrations.service_tools import gpu_worker as gw
import integrations.service_tools.whisper_tool as wt

REQUEST = {'op': 'transcribe', 'audio_path': 'a.wav', 'language': 'en'}


class _Process:
    """The worker process, as GPUWorker: it keeps the env its start gave it
    (``env or {}``), and one lock serves a request and a stop, so a stop waits
    for the decode in flight.  Its reply names the device it decoded on."""

    #: Seconds a stop takes: a slow stop widens the window two requests race in.
    STOP_S = 0.2

    def __init__(self, name, module, startup_timeout=60.0, request_timeout=120.0,
                 python_exe=None, env=None, args=None):
        self.name = name
        self.env = env or {}
        self.args = list(args) if args else []
        self._lock = threading.Lock()
        self.alive = False
        self.stops = 0
        self.sizes = []         # the model_size of each request it answered

    def start(self):
        self.alive = True

    def is_alive(self):
        return self.alive

    def is_starting(self):
        # Its start is done at once: never a start left loading.
        return False

    def stop(self, timeout=5.0):
        with self._lock:
            time.sleep(self.STOP_S)
            self.stops += 1
            self.alive = False

    def call(self, request):
        with self._lock:
            if not self.alive:
                raise gw.WorkerNotReady(f'{self.name}: worker is not running')
            self.sizes.append(request.get('model_size'))
            hidden = self.env.get('CUDA_VISIBLE_DEVICES') == NO_GPU
            return {'text': 'ok', 'language': 'en', 'device': 'cpu' if hidden else 'cuda'}


class _Whisper:
    """The STT tool as the app has it, with what the test reads."""

    def __init__(self, tool):
        self.tool = tool
        self.made = []          # every worker process started, in order
        self.booked = []        # every booking asked: True granted, False refused
        self.grant = True
        self.booked_keys = []   # the key of every booking granted
        self.ledger = {}        # what is booked now, by key (allocate adds, release pops)
        self.headroom = []      # _ensure_vram_headroom calls
        self.freed = []         # try_free_vram calls
        self.ladder = 'cpu'
        self.hold_gpu_start = None              # an Event a GPU start waits on
        self.gpu_start_began = threading.Event()
        self.start_fails = None                 # makes the error a GPU start raises
        self.later = [0.0]                      # seconds the back-off's clock is moved on

    def start_on_the_cpu(self):
        """The first request, with the ladder at 'cpu': the worker starts on
        the CPU through the real start path."""
        self.ladder = 'cpu'
        out = wt._stt_call(dict(REQUEST))
        assert out.get('text') == 'ok', out
        cpu, = self.made
        assert self.tool.run_mode == 'cpu'
        assert cpu.env.get('CUDA_VISIBLE_DEVICES') == NO_GPU, 'the CPU start could see the GPU'
        return cpu


@pytest.fixture
def whisper(monkeypatch):
    tool = gw.ToolWorker(tool_name='whisper', tool_module='integrations.service_tools.whisper_tool',
                         vram_budget='whisper_base', output_subdir='stt', engine='whisper',
                         idle_timeout=0)
    w = _Whisper(tool)

    class _Made(_Process):
        def __init__(self, **kw):
            super().__init__(**kw)
            w.made.append(self)

        def start(self):
            # A GPU start (its env shows the GPU) can be held or made to fail;
            # a CPU start always comes up.
            if self.env.get('CUDA_VISIBLE_DEVICES') != NO_GPU:
                if w.start_fails is not None:
                    raise w.start_fails()
                if w.hold_gpu_start is not None:
                    w.gpu_start_began.set()
                    assert w.hold_gpu_start.wait(10), 'the held GPU start was never let go'
            super().start()

    def _allocate():
        # As vram_manager books: under the tool's key, once.
        w.booked.append(w.grant)
        if w.grant:
            w.booked_keys.append(tool.vram_budget)
            w.ledger[tool.vram_budget] = True
        return w.grant

    def _ask(tool_name, need=None, running=False, below=None, leave_gb=0.0):
        return w.ladder

    # The back-off's own clock, moved on by w.later; nothing else reads it.
    clock = types.SimpleNamespace(**{k: getattr(time, k) for k in dir(time)
                                     if not k.startswith('_')})
    clock.monotonic = lambda: time.monotonic() + w.later[0]
    monkeypatch.setattr(circuit_breaker, 'time', clock)

    vm = importlib.import_module('integrations.service_tools.vram_manager').vram_manager
    monkeypatch.setattr(vm, 'suggest_offload_mode', _ask)
    monkeypatch.setattr(gw, 'GPUWorker', _Made)
    # No real per-tool venv is read or repaired.
    monkeypatch.setattr(gw, '_resolve_backend_venv_python', lambda name: None)
    monkeypatch.setattr(gw, 'try_free_vram', lambda *a, **k: w.freed.append((a, k)) or True)
    monkeypatch.setattr(tool, '_allocate_vram', _allocate)
    monkeypatch.setattr(tool, '_ensure_vram_headroom', lambda: w.headroom.append(1))
    monkeypatch.setattr(tool, '_release_vram', lambda: w.ledger.pop(tool.vram_budget, None))
    monkeypatch.setattr(wt, '_stt_tool', tool)
    monkeypatch.setattr(wt, '_stt_worker_size', None)
    monkeypatch.setattr(wt, '_stt_worker_cannot_start', None)
    monkeypatch.setattr(wt, 'faster_whisper_model_size', lambda: 'small')
    # Where no worker can start, _stt_call decodes in the app: stood in for, so
    # that answer shows as device 'app' and no real engine runs here.
    monkeypatch.setattr(wt, '_synthesize',
                        lambda model, req: {'text': 'ok', 'language': 'en', 'device': 'app'})
    return w


def test_two_requests_while_on_the_cpu_restart_the_worker_once(whisper):
    """The desktop mic and a phone clip in flight when room returns: one
    stop, one GPU start, both answered (rv_333 R1)."""
    cpu = whisper.start_on_the_cpu()
    whisper.ladder = 'gpu'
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

    assert cpu.stops == 1, f'the CPU worker was stopped {cpu.stops} times'
    assert len(whisper.made) == 2, f'{len(whisper.made) - 1} restarts, not one'
    gpu = whisper.made[-1]
    assert 'CUDA_VISIBLE_DEVICES' not in gpu.env and gpu.alive
    assert whisper.booked == [True], 'booked more than once for one move'
    assert whisper.headroom == [] and whisper.freed == [], 'the move made room by stopping others'
    assert sorted(a.get('text') for a in answers) == ['ok', 'ok'], answers


def test_a_refused_booking_keeps_the_cpu_worker_and_frees_nothing(whisper):
    """C1: the ladder's reading can be up to 120 s old, and the face may have
    taken the room since.  A refused booking must push no other model out."""
    cpu = whisper.start_on_the_cpu()
    whisper.ladder = 'gpu'
    whisper.grant = False
    out = wt._stt_call(dict(REQUEST))

    assert whisper.booked == [False], 'the move did not book before it stopped anything'
    assert cpu.stops == 0 and cpu.alive, 'the CPU worker was stopped for a refused booking'
    assert whisper.headroom == [] and whisper.freed == [], 'room was made for a refused booking'
    assert whisper.tool.run_mode == 'cpu'
    assert len(whisper.made) == 1
    assert out.get('text') == 'ok' and out.get('device') == 'cpu', out


def test_a_worker_whose_start_hid_the_gpu_moves(whisper):
    """C2: the start that put the worker off the GPU wrote NO_GPU into its
    env; that is the one fact read, and no new field holds it."""
    cpu = whisper.start_on_the_cpu()
    whisper.ladder = 'gpu'
    out = wt._stt_call(dict(REQUEST))

    assert cpu.stops == 1
    assert len(whisper.made) == 2
    assert whisper.tool.run_mode == 'gpu'
    assert out.get('device') == 'cuda', out


def test_a_worker_with_no_env_does_not_move(whisper):
    """C2: a worker with no env (a test fake put straight into the slot)
    counts as not off the GPU: it is neither booked for nor restarted."""

    class _NoEnv:
        def __init__(self):
            self.stops = 0

        def is_alive(self):
            return True

        def is_starting(self):
            # Put straight into the slot, already running: never a start left
            # loading.
            return False

        def stop(self, timeout=5.0):
            self.stops += 1

        def call(self, request):
            return {'text': 'ok', 'language': 'en'}

    whisper.tool._worker = fake = _NoEnv()
    whisper.tool.run_mode = 'cpu'
    whisper.ladder = 'gpu'
    out = wt._stt_call(dict(REQUEST))

    assert fake.stops == 0 and whisper.tool._worker is fake
    assert whisper.booked == [] and whisper.made == []
    assert out.get('text') == 'ok', out


# ── the move lets go of the CPU worker only once the GPU worker is READY ────

#: Windows' commit limit at a Popen (error 1455; this box hit it live on 12-08
#: 19:47).  The start classifier reads it as a failure that passes.
PAGING_FILE = (None, 'The paging file is too small for this operation to complete', None, 1455)


class _Lines(logging.Handler):
    """The messages one logger wrote while attached."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def _answered_on_the_cpu(out):
    """The running CPU worker answered: no error, not held back, no failed start."""
    assert out.get('text') == 'ok' and out.get('device') == 'cpu', out
    assert not out.get('held_back') and not out.get('start_failed') and 'error' not in out, out


def test_a_request_during_the_moves_start_decides_nothing_again(whisper, monkeypatch, caplog):
    """T5 (rv_333c M1, probe P2): a phone clip lands while the move's GPU
    worker is starting.  It must find the worker alive, so it keeps the size,
    the booked key and the place.  The size resolver answers something else on
    a second call, as it can here (medium is in the HF cache).

    Since requests take turns at _stt_call (_DecodeTurns, 2026-12-14) the
    clip waits for the request that is starting the worker, and decides
    after it: it never meets a start half done."""
    sizes = iter(['small', 'medium'])
    monkeypatch.setattr(wt, 'faster_whisper_model_size', lambda: next(sizes, 'medium'))
    cpu = whisper.start_on_the_cpu()
    whisper.ladder = 'gpu'
    whisper.hold_gpu_start = threading.Event()
    reached = threading.Event()
    real_call = whisper.tool.call

    def _call(request):
        # _stt_call has decided size, key and place by the time it hands over.
        if request.get('audio_path') == 'phone.wav':
            reached.set()
        return real_call(request)
    monkeypatch.setattr(whisper.tool, 'call', _call)
    caplog.set_level(logging.INFO, logger=wt.logger.name)
    lines = _Lines()
    wt.logger.addHandler(lines)
    answers = {}

    def _request(name):
        answers[name] = wt._stt_call(dict(REQUEST, audio_path=f'{name}.wav'))
    try:
        mic = threading.Thread(target=_request, args=('mic',), daemon=True)
        mic.start()
        assert whisper.gpu_start_began.wait(5), 'the move never started a GPU worker'
        phone = threading.Thread(target=_request, args=('phone',), daemon=True)
        phone.start()
        assert not reached.wait(0.3), 'the phone clip decided while the start was half done'
        # rv_333c M1 itself (rv_c2a9 F2): the worker reads as alive while its GPU start is
        # half done, for any reader that does not take a turn (the lifecycle's tick).
        assert whisper.tool.is_alive(), 'the worker read as dead while its move was starting'
        whisper.hold_gpu_start.set()
        assert reached.wait(5), 'the phone clip never reached the worker'
        for t in (mic, phone):
            t.join(timeout=10)
    finally:
        whisper.hold_gpu_start.set()
        wt.logger.removeHandler(lines)
    assert not mic.is_alive() and not phone.is_alive(), 'a request never came back'

    assert wt._stt_worker_size == 'small', 'a request during the start decided the size again'
    assert whisper.tool.vram_budget == 'whisper_small'
    assert whisper.booked_keys == ['whisper_small']
    assert [m for m in lines.messages if 'starts on' in m] == [], 'a start was logged that never happened'
    gpu = whisper.made[-1]
    assert len(whisper.made) == 2 and cpu.stops == 1
    assert gpu.sizes == ['small', 'small'], gpu.sizes
    assert [answers[n].get('device') for n in ('mic', 'phone')] == ['cuda', 'cuda'], answers
    whisper.tool.stop()
    assert whisper.ledger == {}, 'a booking was left behind after the stop'


def test_a_move_whose_start_fails_for_a_passing_cause_keeps_the_cpu_worker(whisper):
    """T6 (rv_m1d F-own, C1, C2): the GPU start fails at the Popen with the
    commit limit.  The CPU worker answers, the booking is given back, and the
    move waits out its own back-off: nothing is booked inside it, and the first
    request after it books and moves."""
    assert gw._passing_start_failure(OSError(*PAGING_FILE))
    cpu = whisper.start_on_the_cpu()
    whisper.ladder = 'gpu'
    whisper.start_fails = lambda: OSError(*PAGING_FILE)
    _answered_on_the_cpu(wt._stt_call(dict(REQUEST, audio_path='moving.wav')))
    assert cpu.alive and cpu.stops == 0 and whisper.tool._worker is cpu
    assert whisper.made[-1].stops == 1, 'the half-started worker was not stopped'
    assert whisper.booked == [True] and whisper.ledger == {}, 'the booking outlived the failed start'
    assert whisper.tool.run_mode == 'cpu'

    whisper.start_fails = None
    _answered_on_the_cpu(wt._stt_call(dict(REQUEST, audio_path='inside.wav')))
    assert whisper.booked == [True] and len(whisper.made) == 2, 'a move was tried inside its back-off'
    assert whisper.tool.run_mode == 'cpu'

    whisper.later[0] = gw._START_BACKOFF_INITIAL_S + 1
    out = wt._stt_call(dict(REQUEST, audio_path='after.wav'))
    assert whisper.booked == [True, True] and len(whisper.made) == 3
    assert cpu.stops == 1 and whisper.tool._worker is whisper.made[-1]
    assert out.get('device') == 'cuda', out
    # C5: the move that worked clears its back-off, so a later failure waits
    # the first span again, not a doubled one.
    assert 'whisper:move' not in whisper.tool._start_backoff._entries


def test_a_move_that_timed_out_is_not_tried_again(whisper):
    """T6b (rv_m1d C3): a start that ran out of its time does not pass by
    itself, and each try would hold the worker's lock for the whole deadline.
    No move is tried again until the app restarts; the CPU worker answers."""
    cpu = whisper.start_on_the_cpu()
    whisper.ladder = 'gpu'
    whisper.start_fails = lambda: gw.WorkerTimeout('whisper: startup timeout (60.0s)')
    _answered_on_the_cpu(wt._stt_call(dict(REQUEST, audio_path='moving.wav')))
    assert cpu.alive and whisper.tool._worker is cpu and whisper.ledger == {}
    assert whisper.tool.run_mode == 'cpu'

    whisper.start_fails = None
    whisper.later[0] = gw._START_BACKOFF_MAX_S + 1     # past the longest back-off span
    for n in range(3):
        _answered_on_the_cpu(wt._stt_call(dict(REQUEST, audio_path=f'{n}.wav')))
    assert whisper.booked == [True] and len(whisper.made) == 2, 'a move was tried after a timeout'
    assert cpu.stops == 0
