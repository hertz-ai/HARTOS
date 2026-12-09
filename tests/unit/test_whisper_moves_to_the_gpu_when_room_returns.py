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

Through the real _stt_call and the real ToolWorker.  Only the worker process
(GPUWorker), the ladder's answer and the booking are stood in for, as
test_the_last_spoken_voice_outlives_its_idle_timer does; no GPU is read.
"""
import importlib
import threading
import time

import pytest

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

    def start(self):
        self.alive = True

    def is_alive(self):
        return self.alive

    def stop(self, timeout=5.0):
        with self._lock:
            time.sleep(self.STOP_S)
            self.stops += 1
            self.alive = False

    def call(self, request):
        with self._lock:
            if not self.alive:
                raise gw.WorkerNotReady(f'{self.name}: worker is not running')
            hidden = self.env.get('CUDA_VISIBLE_DEVICES') == NO_GPU
            return {'text': 'ok', 'language': 'en', 'device': 'cpu' if hidden else 'cuda'}


class _Whisper:
    """The STT tool as the app has it, with what the test reads."""

    def __init__(self, tool):
        self.tool = tool
        self.made = []          # every worker process started, in order
        self.booked = []        # every booking asked: True granted, False refused
        self.grant = True
        self.headroom = []      # _ensure_vram_headroom calls
        self.freed = []         # try_free_vram calls
        self.ladder = 'cpu'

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

    def _allocate():
        w.booked.append(w.grant)
        return w.grant

    def _ask(tool_name, need=None, running=False, below=None, leave_gb=0.0):
        return w.ladder

    vm = importlib.import_module('integrations.service_tools.vram_manager').vram_manager
    monkeypatch.setattr(vm, 'suggest_offload_mode', _ask)
    monkeypatch.setattr(gw, 'GPUWorker', _Made)
    # No real per-tool venv is read or repaired.
    monkeypatch.setattr(gw, '_resolve_backend_venv_python', lambda name: None)
    monkeypatch.setattr(gw, 'try_free_vram', lambda *a, **k: w.freed.append((a, k)) or True)
    monkeypatch.setattr(tool, '_allocate_vram', _allocate)
    monkeypatch.setattr(tool, '_ensure_vram_headroom', lambda: w.headroom.append(1))
    monkeypatch.setattr(tool, '_release_vram', lambda: None)
    monkeypatch.setattr(wt, '_stt_tool', tool)
    monkeypatch.setattr(wt, '_stt_worker_size', None)
    monkeypatch.setattr(wt, '_stt_worker_cannot_start', None)
    monkeypatch.setattr(wt, 'faster_whisper_model_size', lambda: 'small')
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
