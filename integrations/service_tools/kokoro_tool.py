"""
Kokoro TTS tool — 82M-parameter English-first voice, CPU or GPU.

Kokoro (https://huggingface.co/hexgrad/Kokoro-82M) is a tiny neural
TTS model that fits between Piper (fast but robotic) and the big
voice-clone engines (F5, Chatterbox, CosyVoice3). It runs at ~1x real
time on CPU with better quality than Piper's best voices, so it's the
right second rung on the English fallback ladder:

    chatterbox_turbo (GPU)  →  kokoro (CPU/GPU)  →  piper (CPU bundled)

Why it lives here instead of in Nunba:
  - It's a neural model; we isolate it in a subprocess the same way
    the other TTS engines are isolated via gpu_worker so a crash can't
    take down the main process.
  - Nunba's tts_engine.py routes to this via the shared
    `_SubprocessTTSBackend` adapter — no parallel in-process impl.

VRAM: ~200MB if GPU, else CPU-only.
Requires: pip install kokoro (from hexgrad/kokoro)

Public API (parent side):
  kokoro_synthesize(text, language, voice, output_path, speed) → JSON
  unload_kokoro() → None
"""

import json
import logging
import os
import sys
from typing import Optional

from core.process_supervisor import ProcessSupervisor
from integrations.service_tools.gpu_worker import ToolWorker

logger = logging.getLogger(__name__)


# ── Worker callbacks (run in subprocess) ──────────────────────────

# Default voice — Kokoro ships multiple English voices (af_bella,
# af_sarah, af_sky, af_nicole, am_adam, am_michael, bf_emma, bf_isabella,
# bm_george, bm_lewis, ...). 'af_bella' is a clean, neutral US female
# voice that matches the default feel of Piper's Lessac high-quality
# model, so the fallback ladder stays tonally consistent when Kokoro
# takes over from chatterbox_turbo.
_DEFAULT_VOICE = 'af_bella'
# A male avatar's voice (#123); Kokoro's ids carry the gender (af_ female, am_ male).
_MALE_VOICE = 'am_adam'


def _load():
    """Load Kokoro once at subprocess startup (~3-5s).

    Uses the GPU if CUDA is available and has room for it, otherwise the
    CPU (tts_router.gpu_preferred_device). This is the right
    place to burn one warm-up cost — subsequent synth calls amortise
    over the life of the worker process. On a modest consumer CPU the
    warm 82M model produces ~1x real-time speech, which beats every
    realtime-capable voice-clone engine at the same quality level.

    When Nunba's auto setup has fetched audio.cpp (_start_audio_cpp), the
    voice speaks through its server instead, and this pipeline is the
    fallback: it loads only when that server is not set up or does not start.
    """
    server = _start_audio_cpp()
    if server is not None:
        return server
    import torch
    try:
        from kokoro import KPipeline
    except ImportError as e:
        raise ImportError(
            "kokoro package not installed. "
            "Install with: pip install kokoro"
        ) from e

    # The GPU only when it has room (the registry says kokoro runs on the CPU).
    from integrations.channels.media.tts_router import gpu_preferred_device
    device = gpu_preferred_device('kokoro')
    # lang_code='a' = American English, 'b' = British English.
    # The worker is registered once with lang_code='a'; multi-accent
    # support would spawn a second worker — out of scope for MVP.
    pipeline = KPipeline(lang_code='a', device=device)
    # The male preset is fetched here, at the warm-up, never at a male line: offline and
    # not cached, that line would fail and count against kokoro (rv_f37).  Not there, a
    # male avatar speaks in the default voice.
    # utils: the path both 0.15 (this repo's venv) and 2.x (kokoro's venv) export it from;
    # its LocalEntryNotFoundError is the offline-and-not-cached case.
    from huggingface_hub.utils import EntryNotFoundError
    male_voice = None
    try:
        pipeline.load_voice(_MALE_VOICE)
        male_voice = _MALE_VOICE
    except EntryNotFoundError:
        logger.debug(
            "kokoro: %s not available (offline, not cached); male avatars speak in %s",
            _MALE_VOICE, _DEFAULT_VOICE, exc_info=True)
    return {'pipeline': pipeline, 'device': device, 'male_voice': male_voice}


def _synthesize(model, req: dict) -> dict:
    """Run one synthesis request inside the worker.

    Accumulates the generator output into a single waveform, writes
    it to output_path as WAV via soundfile. Kokoro returns PCM at
    24 kHz by default — matches the other neural engines.
    """
    text = req.get('text', '')
    if not text or not text.strip():
        return {'error': 'Text is required'}

    output_path = req.get('output_path')
    if not output_path:
        return {'error': 'output_path is required'}

    # No voice named: the avatar's gender picks the preset (#123: Einstein spoke as a woman),
    # the male one only if _load fetched it; unknown keeps the default.
    voice = req.get('voice') or ((model.get('male_voice') if req.get('voice_gender') == 'male'
                                  else None) or _DEFAULT_VOICE)
    # Kokoro's `speed` arg is a multiplier on phoneme duration: 1.0 is
    # natural speed, >1 speeds up, <1 slows down. Forward from the
    # parent so synthesize_text(..., speed=0.9) reaches Kokoro.
    speed = float(req.get('speed') or 1.0)

    if model.get('server'):
        return _synthesize_on_audio_cpp(model, text, voice, speed, output_path)

    import numpy as np
    import soundfile as sf

    pipeline = model['pipeline']
    # KPipeline returns a generator of (gs, ps, audio) tuples — one
    # per sentence. Concatenate into a single numpy array so we write
    # a single WAV. KPipeline itself does sentence splitting, so
    # long prompts work without us doing our own chunking.
    audio_segments = []
    sample_rate = 24000
    for _gs, _ps, audio in pipeline(text, voice=voice, speed=speed):
        if audio is None:
            continue
        # Some versions return torch tensors, others numpy arrays
        if hasattr(audio, 'cpu'):
            audio = audio.cpu().numpy()
        audio_segments.append(audio)

    if not audio_segments:
        return {'error': 'Kokoro returned no audio'}

    full_wave = np.concatenate(audio_segments)
    sf.write(output_path, full_wave, sample_rate)

    return {
        'path': output_path,
        'duration': round(len(full_wave) / sample_rate, 2),
        'sample_rate': sample_rate,
        'engine': 'kokoro',
        'device': model['device'],
        'voice': voice,
    }


# ── audio.cpp (github.com/0xShug0/audio.cpp, Apache-2.0, C++ on ggml) ──
# Nunba's auto setup fetches its server and the Kokoro GGUF the way it fetches
# llama.cpp, and names them in this worker's environment (Nunba
# tts/audio_cpp.py wire_worker): AUDIOCPP_SERVER and AUDIOCPP_MODEL, with
# AUDIOCPP_ESPEAK_LIBRARY / AUDIOCPP_ESPEAK_DATA, which the server reads itself
# for English (its src/models/kokoro_tts/g2p_multilingual.cpp).  The server is
# a child of this worker, started and stopped by core.process_supervisor's
# ProcessSupervisor (#110) and bound to the worker's life by
# hevolveai_supervisor.JobHandle: the worker's start, idle stop and shutdown
# are its own.
#
# It runs on the build Nunba installed (AUDIOCPP_BACKEND: cpu, cuda, vulkan or
# metal; owner 2026-12-14 approved the GPU builds, "not bespoke, shd work in a
# brand new installation of nunba in different machine") unless this worker
# was placed off the GPU (CUDA_VISIBLE_DEVICES = NO_GPU: the placement ladder
# found no room, kokoro_synthesize) or a GPU start failed in this worker's
# life; then on the CPU.  audiocpp_server's own --backend default is cuda, so
# the backend is always passed.  Measured 14 Dec on an RTX 3070 Laptop with
# the face, the 4B, the 0.8B and Whisper loaded: CPU 1.95x slower than real
# time, CUDA 12.4 4x faster at 941 MB of the GPU.

_AUDIO_CPP_MODEL_ID = 'kokoro'
# Its /health answered 12-23 s after the start on the owner's desktop
# (2026-12-11, the GGUF on a disk drive, the CPU shared): it loads the model
# first.  Under the ToolWorker's startup_timeout below, with room left for
# the Python pipeline if the server never answers.
_AUDIO_CPP_START_S = 40.0
# A GPU start loads its backend first (CUDA's ggml-cuda.dll is 1.09 GB): /health
# answered 28 s after a cold CUDA start on 14 Dec.  It and one CPU retry fit
# the ToolWorker's startup_timeout.
_AUDIO_CPP_GPU_START_S = 45.0
# The server's three predictor graph arenas, in MiB (duration, text, tail; the
# tail size is taken three times).  audio.cpp cuts a line into 240-character
# chunks and sizes these graphs for the largest one.  Measured 15 Dec 2026 on
# the owner's desktop, with the app running and 4.3-5.3 GB of free commit,
# build v0.9.8-mr3-acemusic, kokoro-82m-q8_0.gguf, speed 0.90 (#305; file
# D:/claude_scratch/60687043/fixers/kokoro_arena_measured.md):
# - on the CPU build the arenas are claimed in full once lines are spoken, not
#   at the start; there the defaults (384, 256, 640) could not speak one
#   217-240 character line (its compute buffers failed to allocate, the server
#   exited; that commit ran out is inferred, not sampled at the moment);
# - 12/8/20 aborts (GGML_ASSERT obj_new); 24/16/40 is the smallest size that
#   spoke phoneme-dense 240-character chunks on the CPU and on CUDA, and these
#   sizes are 4x that.
# The same sizes for every backend (rv_jvtts F8); the weights arena keeps its
# default, as audio.cpp takes it only when the GGUF's contract lists it (F7).
# A newer audio.cpp tag may change its defaults or keys: measure again then.
_AUDIO_CPP_PREDICTOR_ARENAS_MB = (
    ('predictor_duration_graph_arena_mb', 96),
    ('predictor_text_graph_arena_mb', 64),
    ('predictor_tail_graph_arena_mb', 160),
)
# A GPU start that failed sends this worker's later starts to the CPU at once.
_GPU_START_FAILED = False
# One job for every server this worker starts: the server ends when this
# worker ends, however it ends (a request timeout kills the worker, and no
# atexit runs then).  Made at the first start; None off Windows or when it
# cannot be made (the atexit stop is left).
_AUDIO_CPP_JOB = None


def _audio_cpp_job():
    global _AUDIO_CPP_JOB
    if _AUDIO_CPP_JOB is None and sys.platform == 'win32':
        from integrations.agent_engine.hevolveai_supervisor import JobHandle
        job = JobHandle(memory_ceiling=False)
        if job.create() is not None:
            _AUDIO_CPP_JOB = job
    return _AUDIO_CPP_JOB


class _AudioCppServer(ProcessSupervisor):
    """audiocpp_server for this worker's Kokoro, run once: its output goes to
    this worker's log, and a server that exits is started again only by the
    next line (_synthesize_on_audio_cpp), never by a respawn loop."""

    name = 'audiocpp_kokoro'
    # A server that cannot be started (a file cut short): the Python pipeline speaks.
    fatal_spawn_errors = (OSError,)

    def __init__(self, exe: str, gguf: str, port: int, backend: str = 'cpu',
                 device_name: Optional[str] = None) -> None:
        super().__init__()
        self.exe, self.gguf, self.port = exe, gguf, port
        self.backend, self.device_name = backend, device_name

    def start(self) -> None:
        self._spawn_thread()

    def _build_popen(self):
        import subprocess

        from core.subprocess_safe import no_window_kwargs
        # Half the cores: llamacpp_manager's rule for the local server beside
        # a GPU, as dvitts_tool's CPU voice takes it; not audio.cpp's fixed 4.
        threads = max(1, (os.cpu_count() or 4) // 2)
        cmd = [self.exe, '--host', '127.0.0.1', '--port', str(self.port),
               '--backend', self.backend, '--no-ui', '--task', 'tts', '--family', 'kokoro_tts',
               '--mode', 'offline', '--model', self.gguf,
               '--model-id', _AUDIO_CPP_MODEL_ID, '--threads', str(threads)]
        for arena, mb in _AUDIO_CPP_PREDICTOR_ARENAS_MB:
            cmd += ['--session-option', f'kokoro_tts.{arena}={mb}']
        if self.device_name:
            cmd += ['--device-name', self.device_name]
        # Its own stdin: this worker's stdin and stdout are the parent's protocol.
        return cmd, dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, cwd=os.path.dirname(self.exe),
                         text=True, encoding='utf-8', errors='replace',
                         **no_window_kwargs())

    def _on_started(self, proc) -> None:
        job = _audio_cpp_job()
        if job is not None:
            job.assign(getattr(proc, '_handle', 0))

    def _on_child_exit(self, rc, uptime) -> bool:
        return True


def _discrete_device(exe: str, backend: str) -> Optional[str]:
    """The name (--device-name) of the discrete GPU with the most memory that
    ``exe`` lists for ``backend`` (audiocpp_server --list-devices --json), or
    None: a laptop's Vulkan device 0 is its integrated GPU (14 Dec: the RTX 3070
    laptop's Intel UHD, which spoke 1.39x slower than real time)."""
    import json
    import subprocess

    from core.subprocess_safe import no_window_kwargs
    # 10 s: the listing runs inside the start, before the GPU try (45 s) and
    # the CPU retry (40 s), all under the ToolWorker's 100 s startup_timeout
    # (rv_67f6 F8: 30 s left the three over it).  A reply in any other shape
    # is no discrete device, never a failed start.
    try:
        out = subprocess.run([exe, '--backend', backend, '--list-devices', '--json'],
                             capture_output=True, text=True, timeout=10,
                             cwd=os.path.dirname(exe), **no_window_kwargs()).stdout
        devices = json.loads(out[out.find('{'):]).get('devices') or []
        gpus = [d for d in devices
                if isinstance(d, dict) and d.get('backend') == backend and d.get('type') == 'gpu']
        if not gpus:
            return None
        return max(gpus, key=lambda d: (d.get('memory') or {}).get('total_bytes') or 0).get('name')
    except Exception as e:
        logger.warning("kokoro: audio.cpp's %s devices could not be listed: %s", backend, e)
        return None


def _audio_cpp_backend(exe: str) -> tuple:
    """(backend, device name) for this worker's server: the build Nunba
    installed, unless this worker was placed off the GPU or a GPU start failed
    in its life (then the CPU); a Vulkan build on its discrete GPU, or the CPU
    when there is none."""
    from core.subprocess_safe import NO_GPU
    backend = (os.environ.get('AUDIOCPP_BACKEND') or 'cpu').strip().lower()
    if backend == 'cpu' or _GPU_START_FAILED or os.environ.get('CUDA_VISIBLE_DEVICES') == NO_GPU:
        return 'cpu', None
    if backend != 'vulkan':
        return backend, None
    name = _discrete_device(exe, backend)
    return (backend, name) if name else ('cpu', None)


def _start_audio_cpp() -> Optional[dict]:
    """Start audio.cpp's server with the Kokoro GGUF, when this worker's
    environment names both and they are on disk, and say one line through it
    (_warm_audio_cpp); the model ``_load`` returns, or None (nothing set up, or
    a server that did not answer /health: the Python pipeline speaks).  It
    starts on _audio_cpp_backend's backend; a GPU server that does not answer
    is started once on the CPU, which this worker's later starts then use."""
    global _GPU_START_FAILED
    exe = os.environ.get('AUDIOCPP_SERVER') or ''
    gguf = os.environ.get('AUDIOCPP_MODEL') or ''
    if not (os.path.isfile(exe) and os.path.isfile(gguf)):
        return None
    import atexit
    import time
    import urllib.request

    from core.port_registry import find_free_port
    backend, device_name = _audio_cpp_backend(exe)
    attempts = [(backend, device_name, _AUDIO_CPP_GPU_START_S)] if backend != 'cpu' else []
    attempts.append(('cpu', None, _AUDIO_CPP_START_S))
    why = 'no answer in time'
    for backend, device_name, start_s in attempts:
        server = _AudioCppServer(exe, gguf, find_free_port(), backend, device_name)
        server.start()
        atexit.register(server.stop)
        url = f'http://127.0.0.1:{server.port}'
        deadline = time.monotonic() + start_s
        why = 'no answer in time'
        while time.monotonic() < deadline:
            proc = server.proc
            if not server.thread.is_alive() and (proc is None or proc.poll() is not None):
                why = server.last_error or 'it exited'
                break  # it could not be started, or it exited
            try:
                urllib.request.urlopen(url + '/health', timeout=1).close()
            except OSError:
                time.sleep(0.2)
                continue
            warm_from = time.monotonic()
            failed = _warm_audio_cpp(url, deadline)
            # server.proc read again: on Windows a connect to a port not yet
            # listening keeps retrying inside the 1 s timeout, so the server can
            # answer in the pass that read proc before it was started (hartos-91,
            # 2026-12-12 11:25Z).
            pid = getattr(server.proc, 'pid', None)
            if failed is None:
                logger.info("kokoro: speaking through audio.cpp on %s (%s, pid %s); "
                            "its first line, nobody hears, took %.2f s",
                            backend, url, pid, time.monotonic() - warm_from)
            else:
                # Kept all the same: a server that ended on that line is started
                # again by the next one (_synthesize_on_audio_cpp), as before the
                # warm line, and one that ran out of time is only not warm.  The
                # Python pipeline here would speak on its venv's torch, CPU on this
                # desktop, for the worker's life (review rv_K1213 finding 2).
                logger.warning("kokoro: speaking through audio.cpp on %s (%s, pid %s); "
                               "its first line, nobody hears, failed (%s): the next line "
                               "starts it again if it stopped", backend, url, pid, failed)
            return {'server': url, 'supervisor': server, 'device': backend,
                    'male_voice': _MALE_VOICE}
        server.stop()
        if backend != 'cpu':
            _GPU_START_FAILED = True
            logger.warning("kokoro: the audio.cpp server did not answer on %s (%s); "
                           "starting it on the CPU, for this worker's life", backend, why)
    logger.warning("kokoro: the audio.cpp server did not answer (%s); "
                   "the Python pipeline speaks", why)
    return None


# The line the start says to the server, which nobody hears.
_AUDIO_CPP_WARM_LINE = 'Hello.'


def _speech_request(url: str, text: str, voice: str, speed: float):
    """One line for the server: POST /v1/audio/speech as audio.cpp's API
    documents it (app/server/api.md), a WAV back."""
    import urllib.request
    body = json.dumps({'model': _AUDIO_CPP_MODEL_ID, 'input': text, 'voice': voice,
                       'response_format': 'wav', 'speed': speed}).encode('utf-8')
    return urllib.request.Request(url + '/v1/audio/speech', data=body,
                                  headers={'Content-Type': 'application/json'})


def _warm_audio_cpp(url: str, deadline: float) -> Optional[str]:
    """Say one short line through a server that just answered /health, before
    any line a person hears.  A server's first request is its cold one (on
    2026-12-11 two of them ended the server with GGML_ASSERT(ctx->mem_buffer
    != NULL)), so it is paid here, inside the worker's start (owner
    2026-12-13: "a warm up during startup to remove the first sentence
    delay").  None when the server said it; else why not (the start keeps the
    server either way: _start_audio_cpp)."""
    import http.client
    import time
    import urllib.request
    request = _speech_request(url, _AUDIO_CPP_WARM_LINE, _DEFAULT_VOICE, 1.0)
    try:
        with urllib.request.urlopen(
                request, timeout=max(1.0, deadline - time.monotonic())) as response:
            response.read()
    except (OSError, http.client.HTTPException) as e:
        # HTTPError, URLError and timeouts are OSErrors; a server that ends
        # mid-answer gives IncompleteRead, an HTTPException.
        return f'its first line failed: {e!r}'
    return None


def _synthesize_on_audio_cpp(model, text, voice, speed, output_path) -> dict:
    """One line through the server's POST /v1/audio/speech, the WAV written to
    ``output_path``; the same answer _synthesize gives, or its error.  A
    server that has exited (live 2026-12-11: GGML_ASSERT on an allocation that
    failed) is started once again first."""
    if not model['supervisor'].is_running():
        why = model['supervisor'].last_error
        again = _start_audio_cpp()
        if again is None:
            return {'error': f"the audio.cpp server stopped ({why}) "
                             f"and did not start again"}
        model.update(again)
    import urllib.error
    import urllib.request
    import wave
    request = _speech_request(model['server'], text, voice, speed)
    try:
        with urllib.request.urlopen(request, timeout=40) as response:
            audio = response.read()
    except urllib.error.HTTPError as e:
        return {'error': f'audio.cpp answered {e.code}: '
                         f'{e.read()[:300].decode("utf-8", "replace")}'}
    except OSError as e:
        return {'error': f'audio.cpp did not answer: {e}'}
    with open(output_path, 'wb') as f:
        f.write(audio)
    try:
        with wave.open(output_path, 'rb') as w:
            sample_rate = w.getframerate()
            duration = w.getnframes() / float(sample_rate)
    except (wave.Error, EOFError) as e:
        return {'error': f'audio.cpp gave no WAV: {e}'}
    return {
        'path': output_path,
        'duration': round(duration, 2),
        'sample_rate': sample_rate,
        'engine': 'kokoro',
        'device': model['device'],
        'voice': voice,
    }


# ── Parent-side: one ToolWorker instance ─────────────────────────

_tool = ToolWorker(
    tool_name='kokoro',
    tool_module='integrations.service_tools.kokoro_tool',
    vram_budget='tts_kokoro',
    output_subdir='kokoro/output',
    engine='kokoro',
    # A GPU start (_AUDIO_CPP_GPU_START_S) and one CPU retry (_AUDIO_CPP_START_S),
    # then the Python pipeline's load.
    startup_timeout=100.0,
    request_timeout=45.0,
)


def kokoro_placement() -> Optional[str]:
    """Where the worker runs: the one rule, asked by kokoro_synthesize before
    each start and by Nunba's voice order (tts_engine's English ladder), which
    re-derived it and drifted twice (conf_1215 F-PLACE; rv_471c A, rv_bea1 A2).

    A running worker is where it was placed (its run_mode): it is placed at
    each start, never while it speaks, so one on the CPU stays there when the
    card frees up and one on the GPU holds its own booking.  Otherwise, when
    Nunba installed a GPU build of audio.cpp:
    'gpu' when the card has Kokoro's room (vram_manager.can_fit, the test its
    booking is refused by, ToolWorker._allocate_vram), else 'cpu', where the
    worker books no VRAM, stops no other worker and its server runs on the CPU
    (gpu_worker's NO_GPU; _audio_cpp_backend).  rv_67f6 F1: suggest_offload_mode
    read 0.2 GB of model_size for this row, not on MODE_LADDER, so 0.3-0.99 GB
    free placed it on the GPU while the booking was refused and the CUDA server
    started anyway.  The CPU build is 'cpu' without asking: it books no GPU room
    it never uses and stops no idle GPU worker for it (rv_daf4 S6).  None
    (placed as before) for the Python pipeline, or a VRAM book that cannot be
    asked."""
    if _tool.is_alive() and _tool.run_mode:
        return _tool.run_mode
    env = _tool.env or {}
    if not env.get('AUDIOCPP_SERVER'):
        return None
    if (env.get('AUDIOCPP_BACKEND') or 'cpu') == 'cpu':
        return 'cpu'
    try:
        from .vram_manager import vram_manager
        fits = vram_manager.can_fit(_tool.vram_budget)
    except Exception:
        logger.warning("kokoro: the VRAM book could not be asked; the worker "
                       "is placed as before", exc_info=True)
        return None
    return 'gpu' if fits else 'cpu'


def kokoro_synthesize(
    text: str,
    language: str = 'en',
    voice: Optional[str] = None,
    output_path: Optional[str] = None,
    speed: float = 1.0,
    voice_gender: Optional[str] = None,
) -> str:
    """Synthesize speech using Kokoro 82M (CPU or GPU subprocess).

    Args:
        text: Text to speak.
        language: ISO code — 'en' for now (Kokoro supports other
                  lang_codes but each needs its own pipeline).
        voice: Optional voice preset (e.g. 'af_bella', 'am_adam').
               Defaults to 'af_bella'.
        output_path: Where to write the WAV.
        speed: Speed multiplier passed through to KPipeline.
        voice_gender: The avatar's gender ('female' | 'male'); with no
                      ``voice``, 'male' speaks am_adam.

    Returns JSON. On subprocess crash the response contains
    `{"error": ..., "transient": true}` so the caller can fall back
    to the next engine in the English chain (piper).
    """
    extra = {'speed': speed} if speed != 1.0 else {}
    if voice_gender:
        extra['voice_gender'] = voice_gender
    if not _tool.is_alive():
        # Placed at each start, never while it speaks: a move restarts the
        # server (a cold CUDA start answered after 28 s on 14 Dec).
        place = kokoro_placement()
        if place is not None:
            _tool.run_mode = place
            logger.info("kokoro: the worker starts on %s",
                        'the GPU' if place == 'gpu' else 'the CPU')
    out = _tool.synthesize(
        text=text,
        language=language,
        voice=voice,
        output_path=output_path,
        extra_request=extra or None,
    )
    if _tool.run_mode == 'gpu':
        # Placed on the GPU, speaking on the CPU: its GPU start failed and the
        # server was retried on the CPU (_start_audio_cpp).  As phonetic_tool's
        # load: the booking is given back and a restart books none (rv_67f6 F6:
        # it held 1 GB and stayed a GPU eviction candidate holding nothing).
        # ToolWorker.synthesize always answers a JSON object, so nothing here
        # is guarded (conf_1215 N5: the catch said nothing).
        if json.loads(out).get('device') == 'cpu':
            logger.info("kokoro: its GPU start fell back to the CPU, so its GPU "
                        "booking is given back")
            _tool.run_mode = 'cpu'
            from .vram_manager import vram_manager
            vram_manager.release(_tool.vram_budget)
    return out


def unload_kokoro():
    """Stop the Kokoro worker subprocess and free its memory."""
    _tool.stop()


class KokoroTool:
    """Register Kokoro as an in-process service tool."""

    @classmethod
    def register_functions(cls):
        from .registry import ServiceToolInfo, service_tool_registry
        tool_info = ServiceToolInfo(
            name="kokoro",
            description=(
                "Kokoro 82M: small neural English TTS. "
                "Runs on CPU at ~1x real-time or GPU at ~0.1x real-time. "
                "Quality sits between Piper and the big voice-clone engines. "
                "Requires: pip install kokoro"
            ),
            base_url="inprocess://kokoro",
            endpoints={
                "synthesize": {
                    "path": "/synthesize",
                    "method": "POST",
                    "description": "Synthesize with Kokoro (English, CPU or GPU).",
                    "params_schema": {
                        "text": {"type": "string"},
                        "language": {"type": "string"},
                        "voice": {"type": "string", "description": "Voice preset name"},
                        "speed": {"type": "number"},
                    },
                },
            },
            tags=["tts", "speech", "english", "small-model", "kokoro"],
            timeout=45,
        )
        tool_info.is_healthy = True
        service_tool_registry._tools["kokoro"] = tool_info
        return True

# NOTE: no `if __name__ == '__main__':` block here. The centralized
# dispatcher at integrations.service_tools.gpu_worker imports this
# module and calls `_load` / `_synthesize` directly when spawned.
