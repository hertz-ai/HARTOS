"""
gpu_worker.py — Persistent GPU subprocess worker for crash isolation.

Problem: PyTorch / CUDA OOM and DLL segfaults are C-level aborts that
Python's try/except CANNOT catch. When an in-process model crashes,
it takes the entire parent process with it. This is especially bad
for long-running services (Nunba, HARTOS backend) where one TTS
crash kills chat, STT, agents, and everything else.

Solution: run GPU models in a dedicated subprocess. When it crashes,
only the subprocess dies. The parent catches the exit code and falls
back to a CPU engine (Piper) or retries on the next request.

Architecture:
    Parent (Nunba/HARTOS)
        │
        │  JSON request (stdin)
        ▼
    Worker subprocess (python-embed or sys.executable)
        │  ├── load model once on startup
        │  ├── serve forever via stdin/stdout JSON lines
        │  └── exit non-zero on fatal error
        │
        │  JSON response (stdout) OR non-zero exit code
        ▼
    Parent catches failure → fallback

Usage:

    # Parent side
    worker = GPUWorker(
        name='f5_tts',
        module='integrations.service_tools.f5_tts_worker',
        startup_timeout=60,      # F5 takes ~40s to load
        request_timeout=120,     # longest inference we tolerate
    )
    worker.start()  # spawns subprocess, waits for READY handshake
    try:
        result = worker.call({
            'text': 'hello',
            'language': 'en',
            'voice': None,
            'output_path': '/tmp/out.wav',
        })
    except WorkerCrash:
        # Subprocess died — fall back to Piper
        pass

    # Worker side (in f5_tts_worker.py)
    from integrations.service_tools.gpu_worker import run_worker

    def load_model():
        from f5_tts.api import F5TTS
        return F5TTS()

    def synthesize(model, req):
        wav, sr, _ = model.infer(
            ref_file=req.get('voice') or '',
            ref_text='',
            gen_text=req['text'],
        )
        import soundfile as sf
        sf.write(req['output_path'], wav, sr)
        return {
            'path': req['output_path'],
            'duration': len(wav) / sr,
            'sample_rate': sr,
        }

    if __name__ == '__main__':
        run_worker(name='f5_tts', load=load_model, handle=synthesize)
"""

import collections
import json
import logging
import os
from core.error_advice import FAILED_STEP_PIP_INSTALL, FAILED_STEP_SETUP_OFFER
from core.subprocess_safe import NO_GPU, no_window_kwargs
import queue
import re
import subprocess
import sys
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════════
# Gated Hugging Face weights loaded inside a worker
# ═══════════════════════════════════════════════════════════════════
#
# The vault keeps the owner's Hugging Face token as HEVOLVE_HF_TOKEN, a
# name huggingface_hub does not read, so a worker that loads gated weights
# (Indic Parler, NeuTTS) never carried it, and its startup failure reached
# the caller as a raw 401 with nobody asked for the key.

def _gated_repo_in(text: str) -> str:
    """The Hugging Face repo a startup error says is gated, or ''.

    Only the hub's gated signal counts.  A missing or private repo (whose
    text says "If you are trying to access a private or gated repo") and a
    bare 401 are not gated: nobody is asked for a token over them
    (rv_66voice S1, review of fa6b4e22b)."""
    import re
    low = text.lower()
    if not ('cannot access gated repo' in low             # huggingface_hub
            or 'gatedrepoerror:' in low                    # its class, raised
            or 'trying to access a gated repo' in low      # transformers' wrap
            or re.search(r'access to model [\w.-]+/[\w.-]+ is restricted', low)):
        return ''
    m = (re.search(r'huggingface\.co/(?:api/models/)?([\w.-]+/[\w.-]+)', text)
         or re.search(r'(?:repo|model)\s+([\w.-]+/[\w.-]+)', text))
    return m.group(1).rstrip('.') if m else ''


# What a start died of when its cause passes by itself: the network, the
# disk, the GPU's memory or the machine's.  The voice is not broken.  Every
# start failure used to read the same to the caller ("worker startup
# failed"), and Nunba's voice ladder set the voice aside for 7 days after
# one such start (review rv_2ae3).
#
# Decided by the TYPE of the exception the child died of, or by a whole
# phrase of its message; never by a bare substring.  'timeout' and 'is not
# running' (media_agent's markers, borrowed in befa0bc31) made
# "ValueError: invalid timeout_s config value" a passing failure (review
# rv_vt): those markers read an HTTP call's error, not a traceback's last
# line, so they are not used here.
_PASSING_EXCEPTION_TYPES = frozenset((
    # memory
    'memoryerror', 'outofmemoryerror',
    # network (builtins, socket, urllib3, requests, httpx, http.client)
    'timeouterror', 'timeout', 'readtimeout', 'readtimeouterror',
    'connecttimeout', 'connecttimeouterror', 'connectionerror',
    'connectionreseterror', 'connectionabortederror',
    'connectionrefusederror', 'brokenpipeerror', 'gaierror', 'maxretryerror',
    'newconnectionerror', 'nameresolutionerror', 'protocolerror',
    'remotedisconnected', 'chunkedencodingerror', 'incompleteread',
    'connecterror', 'networkerror', 'proxyerror', 'sslerror',
    # urllib's "could not reach it" (torch.hub downloads raise it:
    # "URLError: <urlopen error timed out>"); an HTTP status is HTTPError,
    # another type
    'urlerror',
))
_PASSING_PHRASES = re.compile(
    r'\bout of memory\b'                    # CUDA's, in a RuntimeError
    r'|\bnot enough memory\b'               # torch's CPU allocator, Windows
    r"|\bcan(?:'t|not) allocate memory\b"   # ... and Linux
    r'|\bno space left on device\b|\[errno 28\]'
    r'|\bnot enough space on the disk\b|\[winerror 112\]'
    r'|\bdisk quota exceeded\b'
    r'|\bread timed out\b|\bconnection (?:timed out|reset|refused|aborted)\b'
    r'|\bmax retries exceeded\b|\bgetaddrinfo failed\b'
    r'|\btemporary failure in name resolution\b'
    r'|\bname or service not known\b|\bnetwork is unreachable\b'
    r"|\bcouldn't connect to\b")       # the hub's wrap of a dead network
_DISK_PHRASES = re.compile(
    r'\bno space left on device\b|\[errno 28\]'
    r'|\bnot enough space on the disk\b|\[winerror 112\]'
    r'|\bdisk quota exceeded\b')
# The machine's memory as Windows says it: error 1455, its commit limit
# (RAM plus the paging file) reached while torch loaded a DLL or the
# weights.  torch raises it as "OSError: [WinError 1455] The paging file is
# too small for this operation to complete. Error loading "...dll" ...";
# Python's loader as "ImportError: DLL load failed while importing _C: The
# paging file is too small ...", the same code's own words with no number.
# A memory cause like MemoryError and a CUDA out-of-memory, whatever type
# carries it: read as broken, it set a healthy voice aside for 7 days on a
# desktop near its commit limit.
_PAGING_FILE = re.compile(
    r'\[winerror 1455\]|\bthe paging file is too small\b')
# A start that died of one of these is broken until someone repairs it,
# whatever its message goes on to say.
_BROKEN_EXCEPTION_TYPES = frozenset((
    'modulenotfounderror', 'importerror', 'filenotfounderror',
))
# How long a voice whose start failed that way is left alone before it is
# started again: 30 s, doubling to 10 minutes, cleared by a start that
# works.  Without it "try again later" was "try again on the next line":
# a full disk cost one worker start per spoken line, with no end (review
# rv_4625: 20 lines, 20 starts).
_START_BACKOFF_INITIAL_S = 30.0
_START_BACKOFF_MAX_S = 600.0
# A disk that was full is worth one early start once this much more of it
# is free than when the start failed.
_DISK_FREED_BYTES = 256 * 1024 * 1024


# A line the worker's own log handler wrote (run_worker: "[<name>] message").
_WORKER_LOG_LINE = re.compile(r'\[[^\]\s]+\] ')


def _died_of(error) -> str:
    """The line that says what a dead child died of: the last line of its
    stderr that belongs to the exception it raised.

    Not simply the last line.  Python may print "Exception ignored in:
    <function ...>" with a traceback of its own, before or after the real
    exception (an object torn down while the child loads, or as the
    interpreter exits); read as the cause, that made a CUDA out-of-memory
    start a broken one (review rv_vt).  Those blocks are passed over, each
    to its own end.  The log lines above the exception are not it either
    (review rv_4625)."""
    lines = []
    in_ignored = False      # inside an "Exception ignored in" block
    for line in str(getattr(error, 'stderr_tail', '') or '').splitlines():
        if not line.strip():
            continue
        if line.startswith('Exception ignored in'):
            in_ignored = True
            continue
        if in_ignored:
            # The block is its header, then "Traceback ..." and indented
            # frames if any, then ONE line naming the ignored exception:
            # that line ends it.  Each block is skipped to its own end, so
            # one printed BEFORE the real exception does not hide it
            # (27c65d63c stopped reading at the first block: review
            # rv_d2x, a CUDA out-of-memory start read as broken again).
            if not (line.startswith('Traceback') or line[:1] in ' \t'):
                in_ignored = False
            continue
        lines.append(line.strip())
    # Nor what the worker's own logging says as the child exits, after the
    # exception.  Every worker child imports integrations.service_tools,
    # whose runtime manager stops its tools at exit and says so in the
    # worker's log format ("[indic_parler] whisper: worker stopped", "...
    # STT models unloaded", "... All runtime tools stopped").  Read as the
    # cause, every real start failure, a CUDA out-of-memory and a full disk
    # too, was broken and the agent was told "All runtime tools stopped".
    # Those lines are dropped only when they follow a traceback, so what
    # is left last is that traceback's exception.  A child that printed no
    # traceback (nothing but log lines, or the dispatcher's own "[gpu_worker]
    # import failed ..." under a library's warning) is read as before.
    last_tb = max((i for i, x in enumerate(lines)
                   if x.startswith('Traceback (most recent call last)')),
                  default=-1)
    if last_tb >= 0:
        while len(lines) - 1 > last_tb and _WORKER_LOG_LINE.match(lines[-1]):
            lines.pop()
    return lines[-1] if lines else ''


def _exception_type(line: str) -> str:
    """'outofmemoryerror' for "torch.OutOfMemoryError: CUDA ...": the last
    part of the dotted name that opens a traceback's final line, in lower
    case; '' when the line does not open with one."""
    m = re.match(r'([A-Za-z_][\w.]*)(?::|$)', line.strip())
    return m.group(1).rsplit('.', 1)[-1].lower() if m else ''


def _start_cause(error) -> str:
    """Why a worker did not start, in its own words, for whoever asked for
    the voice: the exception the child died of (_died_of), or the error
    itself when the child said nothing.

    Owner ruling 2026-11-22: "Real failure reasons should be available to
    the agent so that it can ask correct questions".  A child that died
    used to reach the caller as "died during startup (exit=1)" and nothing
    else; the full disk, the missing package or the refused key stayed in
    the log.  Nothing here decides what the cause means: the line is
    passed on.

    Made safe to answer with by the ONE helper that does that for a setup
    failure, runtime_manager._setup_reason: secrets masked
    (security.secret_redactor), this computer's home folder and every
    absolute path's folders cut, the file's name kept.  befa0bc31 cut paths
    with a pattern of its own, which left a folder's name behind when it
    held a space ("C:\\Users\\Jane Doe\\..." came out "Jane Doex.bin",
    review rv_vt)."""
    line = _died_of(error) or str(error)
    from integrations.service_tools.runtime_manager import _setup_reason
    return _setup_reason(line, limit=400)


def _passing_start_failure(error) -> bool:
    """True when a startup error names a cause that passes by itself: by
    the type of the exception the child died of, or a whole phrase of its
    message (or of the error's own, when the child said nothing).

    The worker's own startup deadline (WorkerTimeout) is not a passing
    failure: a worker that never answers would hold every later line for
    the whole deadline."""
    if isinstance(error, WorkerTimeout):
        return False
    line = _died_of(error) or str(error)
    if _PAGING_FILE.search(line.lower()):
        # Windows' memory (_PAGING_FILE), before the broken types: its
        # ImportError is a DLL that did not fit, not one that is missing.
        return True
    kind = _exception_type(line)
    if kind in _BROKEN_EXCEPTION_TYPES:
        return False
    return (kind in _PASSING_EXCEPTION_TYPES
            or bool(_PASSING_PHRASES.search(line.lower())))


def _disk_free_now(error) -> Optional[Dict[str, int]]:
    """{folder: free bytes} for the disks a start that died of a full disk
    may have been writing to: the drive its message names, the home folder's
    and the temporary folder's.  None when the start did not die of that."""
    line = _died_of(error) or str(error)
    if not _DISK_PHRASES.search(line.lower()):
        return None
    import shutil
    import tempfile
    roots = {os.path.expanduser('~'), tempfile.gettempdir()}
    named = re.search(r'([A-Za-z]:)[\\/]', line)
    if named:
        roots.add(named.group(1) + os.sep)
    free = {}
    for root in roots:
        try:
            free[root] = shutil.disk_usage(root).free
        except OSError as usage_err:
            logger.debug('disk %s free space not readable: %s', root, usage_err)
    return free


def _disk_has_room_again(was_free: Optional[Dict[str, int]]) -> bool:
    """True when one of the disks that were full has _DISK_FREED_BYTES more
    free than when the start failed."""
    if not was_free:
        return False
    import shutil
    for root, before in was_free.items():
        try:
            if shutil.disk_usage(root).free - before >= _DISK_FREED_BYTES:
                return True
        except OSError as usage_err:
            logger.debug('disk %s free space not readable: %s', root, usage_err)
    return False


# ═══════════════════════════════════════════════════════════════════
# Cross-worker VRAM eviction registry
# ═══════════════════════════════════════════════════════════════════
#
# Every ToolWorker instance registers itself here so that when a new
# worker needs GPU memory and the VRAM manager reports insufficient
# headroom, we can evict the least-recently-used OTHER worker(s) to
# make room. Without this, spawning F5 on top of a loaded Chatterbox
# ML would OOM the subprocess — correct crash isolation, but wasted
# time because nobody told Chatterbox to step aside.

_REGISTRY_LOCK = threading.Lock()
_ALL_WORKERS: "List[weakref.ref['ToolWorker']]" = []


def _register_tool_worker(tw: "ToolWorker") -> None:
    """Register a ToolWorker so the cross-worker eviction sees it.

    Uses weakref so dropping a ToolWorker doesn't keep it alive.
    """
    with _REGISTRY_LOCK:
        # Prune dead refs opportunistically
        _ALL_WORKERS[:] = [r for r in _ALL_WORKERS if r() is not None]
        _ALL_WORKERS.append(weakref.ref(tw))


def _live_tool_workers() -> "List[ToolWorker]":
    """Return currently-alive ToolWorker instances (worker subprocess up)."""
    with _REGISTRY_LOCK:
        out = []
        for r in _ALL_WORKERS:
            tw = r()
            if tw is not None and tw.is_alive():
                out.append(tw)
        return out


def try_free_vram(needed_gb: float, exclude_tool: Optional[str] = None) -> bool:
    """Stop LRU workers until `needed_gb` GB of GPU VRAM is free.

    Called BEFORE spawning a heavy worker when the VRAM manager reports
    insufficient free VRAM. Iterates live workers sorted by last-used
    ascending (oldest first), skipping the worker identified by
    `exclude_tool`, and stops each one until free VRAM meets the
    threshold — or the registry runs out.

    Returns True if the required headroom was reached, False otherwise.
    """
    try:
        from integrations.service_tools.vram_manager import vram_manager
    except ImportError:
        return False

    free_gb = vram_manager.get_free_vram()
    if free_gb >= needed_gb:
        return True

    # Sort LRU first (smallest _last_used = longest idle).  A worker the
    # orchestrator put off the GPU (run_mode) holds no VRAM to free.  A worker
    # whose model is pinned or in use (an open mic holds its speech model:
    # ToolWorker._pinned_or_in_use, which asks the rule every lifecycle
    # eviction path reads) is not stopped either: on 2026-12-08 at 10:17 IST this path stopped Whisper under
    # an open mic to make room for the Tamil voice, and every later final was
    # decoded on the CPU.  A voice kept only through idle time (J214) may still
    # go.  When nothing else can go, the new worker is not booked
    # (_allocate_vram) and its child places itself: gpu_preferred_device takes
    # the CPU for mms_tts, kokoro and melotts; Whisper and the GPU-only voices
    # still load on cuda.
    candidates = sorted(
        (tw for tw in _live_tool_workers()
         if tw.tool_name != exclude_tool and tw.run_mode in (None, 'gpu')
         and not tw._pinned_or_in_use()),
        key=lambda w: w._last_used or 0.0,
    )

    for tw in candidates:
        logger.info(
            f"VRAM eviction: stopping {tw.tool_name} to free memory for "
            f"{exclude_tool or 'new worker'} "
            f"(need {needed_gb:.1f}GB, have {vram_manager.get_free_vram():.1f}GB)"
        )
        try:
            tw.stop()
        except Exception as e:
            logger.warning(f"eviction: failed to stop {tw.tool_name}: {e}")
            continue

        free_gb = vram_manager.get_free_vram()
        if free_gb >= needed_gb:
            logger.info(
                f"VRAM eviction: freed enough ({free_gb:.1f}GB) for "
                f"{exclude_tool or 'new worker'}"
            )
            return True

    logger.warning(
        f"VRAM eviction: couldn't free enough ({vram_manager.get_free_vram():.1f}GB "
        f"free, need {needed_gb:.1f}GB)"
    )
    return False


# ═══════════════════════════════════════════════════════════════════
# Exceptions
# ═══════════════════════════════════════════════════════════════════

class WorkerError(Exception):
    """Base for worker errors."""


class WorkerCrash(WorkerError):
    """Subprocess died (exit code != 0 or stdout closed)."""


class WorkerTimeout(WorkerError):
    """Worker did not respond within the timeout."""


class WorkerNotReady(WorkerError):
    """Worker has not completed startup handshake."""


# ═══════════════════════════════════════════════════════════════════
# Parent-side: spawns and talks to the worker
# ═══════════════════════════════════════════════════════════════════

class GPUWorker:
    """Persistent GPU subprocess worker.

    Thread-safe: one lock serializes requests (GPU inference is not
    parallelizable on a single device anyway).
    """

    # Signal line the worker prints to stdout when ready to serve.
    READY_MARKER = '__WORKER_READY__'
    # Emitted immediately after READY — carries the post-load GPU VRAM
    # measurement in GB as a float.  Parent captures and forwards to
    # vram_manager.record_actual_usage.  Workers that can't measure emit
    # 0.0 and the parent ignores the reading.
    VRAM_MARKER_PREFIX = '__WORKER_VRAM_GB__'

    # A worker still loading when startup_timeout passes is NOT killed: the
    # caller gets WorkerTimeout, and the next start() keeps waiting on the
    # same process.  Killing it and spawning again restarted the cold import
    # from zero every time, so on a busy CPU it never got there (Nunba,
    # 2026-10-01: whisper respawned every 60s for minutes while llama-server
    # held the CPU, and the mic returned empty text).  Only a worker that is
    # still not ready after this many startup_timeouts is treated as hung.
    STARTUP_GIVE_UP_FACTOR = 5

    def __init__(
        self,
        name: str,
        module: str,
        startup_timeout: float = 60.0,
        request_timeout: float = 120.0,
        python_exe: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        args: Optional[list] = None,
    ):
        """
        Args:
            name: Worker name (for logs).
            module: Dotted module path to run via -m (e.g. 'tts.f5_worker').
            startup_timeout: Seconds to wait for READY marker.
            request_timeout: Seconds to wait for each request response.
            python_exe: Python to use. Defaults to python-embed if present,
                       else sys.executable.
            env: Extra env vars to pass to the subprocess.
            args: Extra CLI args appended after `-m module` (for variant
                  dispatch in modules with multiple worker entry points).
        """
        self.name = name
        self.module = module
        self.startup_timeout = startup_timeout
        self.request_timeout = request_timeout
        self.python_exe = python_exe or _resolve_python_exe()
        self.env = env or {}
        self.args = list(args) if args else []

        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._ready = False
        self._starting_since: Optional[float] = None
        self._stderr_thread: Optional[threading.Thread] = None
        # The child's last stderr lines: a startup death carries them, so the
        # parent can read why (a gated repo) and not only the exit code.
        self._stderr_tail: collections.deque = collections.deque(maxlen=40)
        self._stderr_last_at = 0.0   # when the drain last read a line
        self._stdout_thread: Optional[threading.Thread] = None
        self._stdout_queue: queue.Queue = queue.Queue()

    # ── Lifecycle ──────────────────────────────────────────────────

    def start(self) -> None:
        """Spawn the subprocess and wait for READY handshake."""
        with self._lock:
            if self._proc and self._proc.poll() is None:
                if self._ready:
                    return  # already running
                # A previous start() timed out while this process was still
                # loading: keep waiting on it rather than spawning again.
            else:
                self._spawn()
                self._starting_since = time.monotonic()
            self._wait_ready()

    def is_starting(self) -> bool:
        """True if the subprocess is alive but has not reported READY yet."""
        return (
            self._proc is not None
            and self._proc.poll() is None
            and not self._ready
        )

    def is_alive(self) -> bool:
        """True if subprocess is running and READY."""
        return (
            self._proc is not None
            and self._proc.poll() is None
            and self._ready
        )

    def startup_give_up_left(self) -> float:
        """Seconds until a start that is still loading is treated as hung
        (startup_timeout x STARTUP_GIVE_UP_FACTOR from the spawn); 0 when no
        start is loading."""
        if not self.is_starting() or self._starting_since is None:
            return 0.0
        give_up = self.startup_timeout * self.STARTUP_GIVE_UP_FACTOR
        return max(0.0, give_up - (time.monotonic() - self._starting_since))

    def stop(self, timeout: float = 5.0) -> None:
        """Gracefully stop the worker. Falls back to kill after timeout."""
        with self._lock:
            if not self._proc:
                return
            if self._proc.poll() is None and not self._ready:
                # Still loading: the worker reads stdin only once its load is
                # done (run_worker), so a shutdown line would go unread and
                # the wait below would run its whole timeout, under the
                # caller's lock (a move to the GPU that failed held every
                # request 5 s longer, review of #141's main merge, 14 Dec).
                # Killed at once, as _wait_ready did before a loading worker
                # was kept.
                self._reap(force=True)
                return
            if self._proc.poll() is None:
                try:
                    # Send shutdown request. Worker exits on its own.
                    self._write_line(json.dumps({'op': 'shutdown'}))
                except Exception:
                    logger.exception("stop: swallowed Exception")
                try:
                    self._proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    logger.warning(f"{self.name}: shutdown timeout, killing")
                    self._proc.kill()
                    try:
                        self._proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        logger.warning("stop: swallowed subprocess.TimeoutExpired", exc_info=True)
            self._proc = None
            self._ready = False
            self._starting_since = None

    # ── Request/response ───────────────────────────────────────────

    def call(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Send a request to the worker and return the response.

        Raises:
            WorkerCrash: subprocess died or closed stdout.
            WorkerTimeout: no response within request_timeout.
            WorkerNotReady: worker not started or crashed during startup.
        """
        with self._lock:
            if not self.is_alive():
                raise WorkerNotReady(f"{self.name}: worker is not running")

            # Send request
            payload = json.dumps(request)
            try:
                self._write_line(payload)
            except (BrokenPipeError, OSError) as e:
                self._reap()
                raise WorkerCrash(f"{self.name}: write failed: {e}")

            # Poll loop: wake up every 250ms to check if process died.
            # This lets us distinguish "timeout" (worker stuck) from
            # "crash" (worker died) without waiting the full request_timeout
            # when the subprocess has already exited.
            deadline = time.monotonic() + self.request_timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logger.error(f"{self.name}: request timeout, killing stuck worker")
                    self._reap(force=True)
                    raise WorkerTimeout(
                        f"{self.name}: no response within {self.request_timeout}s"
                    )

                line = self._read_line_with_timeout(min(0.25, remaining))
                if line is not None:
                    break  # got a response

                # No line yet — is the process still alive?
                if self._proc is None or self._proc.poll() is not None:
                    code = self._proc.returncode if self._proc else -1
                    self._reap()
                    raise WorkerCrash(
                        f"{self.name}: subprocess died (exit={code})"
                    )

            try:
                return json.loads(line)
            except json.JSONDecodeError as e:
                raise WorkerError(
                    f"{self.name}: invalid JSON response: {e}: {line[:200]}"
                )

    # ── Internals ──────────────────────────────────────────────────

    def _spawn(self) -> None:
        """Launch the subprocess.

        IMPORTANT: propagates the parent process's current sys.path to the
        child via PYTHONPATH. Before the subprocess-isolation refactor, TTS
        engines ran in-process and inherited any runtime sys.path mutations
        automatically (e.g. Nunba's app.py prepends ~/.nunba/site-packages/
        where CUDA torch, regex, transformers, parler_tts actually live).
        Spawned subprocesses boot fresh from the python binary's default
        sys.path and can't see those entries — every transformers-based
        worker then crashes on `import regex` / `import transformers`.
        Fixing at the spawn layer means every worker (TTS, STT, VLM, any
        future engine) benefits without each one re-implementing the same
        path plumbing.
        """
        env = os.environ.copy()
        env.update(self.env)
        # Unbuffered so stdout/stderr come through immediately
        env['PYTHONUNBUFFERED'] = '1'
        # Gated weights loaded in the worker read HF_TOKEN; the vault keeps
        # the owner's token as HEVOLVE_HF_TOKEN.
        if not env.get('HF_TOKEN'):
            from hartos.ai_key_vault import hf_token
            _hf = hf_token()
            if _hf:
                env['HF_TOKEN'] = _hf

        # Propagate parent sys.path via PYTHONPATH so the child inherits
        # runtime-added package dirs (e.g. ~/.nunba/site-packages for CUDA
        # torch + TTS deps). Include real dirs AND zip / egg archives —
        # cx_Freeze bundles application packages (HARTOS's ``integrations``
        # tree) inside ``library.zip``; excluding files broke worker
        # spawn under frozen Nunba.exe with ModuleNotFoundError on the
        # central dispatcher itself. Preserve an existing PYTHONPATH by
        # appending our paths to the front (caller-set overrides last).
        _extra_paths = [
            p for p in sys.path
            if p and (
                os.path.isdir(p)
                or (os.path.isfile(p) and p.lower().endswith(('.zip', '.egg')))
            )
        ]
        if _extra_paths:
            _existing = env.get('PYTHONPATH', '')
            _joined = os.pathsep.join(_extra_paths)
            if _existing:
                env['PYTHONPATH'] = _joined + os.pathsep + _existing
            else:
                env['PYTHONPATH'] = _joined

        # Windows: don't pop a console window
        creationflags = 0
        if sys.platform == 'win32':
            creationflags = 0x08000000  # CREATE_NO_WINDOW

        cmd = [self.python_exe, '-u', '-m', self.module, *self.args]
        logger.info(f"{self.name}: spawning {' '.join(cmd)}")

        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            creationflags=creationflags,
            bufsize=1,                     # line-buffered
            text=True,
            encoding='utf-8',
            errors='replace',
        )
        # Die with this process.  Nunba quits via os._exit(0), and a worker
        # left behind holds its RAM until reboot.
        from core.child_lifecycle import bind_to_parent
        bind_to_parent(self._proc)

        # Drain stderr in a thread so it doesn't fill the pipe buffer.
        # Also forward worker log lines to our logger.
        self._stderr_tail.clear()
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr,
            daemon=True,
        )
        self._stderr_thread.start()

        # Single persistent stdout reader thread that pumps lines into
        # a queue. Only ONE thread ever reads from proc.stdout — this
        # is essential because creating a new reader per-poll leaves
        # blocked readline() threads that corrupt subsequent reads.
        self._stdout_queue = queue.Queue()
        self._stdout_thread = threading.Thread(
            target=self._drain_stdout,
            daemon=True,
        )
        self._stdout_thread.start()
        self._ready = False

    def _drain_stderr(self) -> None:
        """Background thread: read worker stderr, log it, and surface
        structured failure signals to the central error_advice system.

        Specifically: when a worker subprocess dies because of a missing
        Python package (``ModuleNotFoundError: No module named 'X'``),
        we forward the event to:

          1. ``core.error_advice.handle_exception(agent_remediation=True)``
             — creates a ``goal_type='self_heal'`` AgentGoal so the
             local coding agent can investigate WHY the package wasn't
             pre-installed (improves the freeze pip plan over time).
          2. Nunba's deterministic self-heal (``tts.package_installer
             ._self_heal_missing_transitives`` if importable) — pip-
             installs the missing package immediately, so the next
             worker spawn succeeds without waiting for the agent loop.

        Why here and not in the worker subprocess: the worker is a
        sandboxed child with no DB session, no GoalManager, no agent
        engine.  The parent has all of those, plus the ability to
        kick off a deterministic pip install.  Single chokepoint per
        worker instance, idempotent via ``_self_heal_seen_modules``.

        See ``core/error_advice.py`` for the full advice fan-out
        contract.  See ``tts/package_installer.py`` for the
        deterministic-install sibling.
        """
        if not self._proc or not self._proc.stderr:
            return
        try:
            for line in self._proc.stderr:
                line = line.rstrip()
                if line:
                    logger.info(f"[{self.name}] {line}")
                    self._stderr_tail.append(line)
                    self._stderr_last_at = time.monotonic()
                    self._maybe_self_heal_from_line(line)
        except Exception:
            logger.exception("_drain_stderr: swallowed Exception")  # pipe closed, process dead

    def _maybe_self_heal_from_line(self, line: str) -> None:
        """Pattern-match worker stderr for ``ModuleNotFoundError`` and
        kick off agentic + deterministic remediation.  Idempotent per
        ``(worker, package)`` so a flood of identical traceback frames
        produces exactly one heal attempt."""
        import re
        match = re.search(
            r"ModuleNotFoundError: No module named ['\"]([\w.\-]+)['\"]",
            line,
        )
        if not match:
            return
        pkg = match.group(1)
        # Lazy-init the idempotency set here so the method is
        # self-contained — callable directly, not only via _drain_stderr.
        if not hasattr(self, '_self_heal_seen_modules'):
            self._self_heal_seen_modules = set()
        if pkg in self._self_heal_seen_modules:
            return
        self._self_heal_seen_modules.add(pkg)

        # A module this process imports from its OWN tree cannot be
        # missing from the child for lack of a dependency: the child's
        # module path is wrong.  pip has nothing to install (measured
        # 2026-09-20: ``pip install integrations`` rc=1, then an agentic
        # self-heal goal dispatched for a path defect), so say what is
        # wrong and stop here.
        try:
            from core.venv_paths import parent_package_root_of
            app_root = parent_package_root_of(pkg)
        except Exception as e:
            logger.debug(f"{self.name}: parent-package check skipped: {e}")
            app_root = None
        if app_root:
            logger.error(
                f"{self.name}: worker interpreter {self.python_exe} cannot "
                f"import '{pkg}', which this process loads from {app_root}: "
                f"that is the worker's module path, not a missing "
                f"dependency; no pip install, no self-heal goal"
            )
            return

        # An engine declared to live in its OWN venv (tts_router
        # install_target='venv') that ran on any other interpreter has no
        # usable venv: none was built, or another interpreter built it and
        # core.venv_paths refused it.  The engine is not installed, and a
        # --target pip into the shared user site is the place its venv
        # exists to keep it out of (measured 2026-09-25: f5_tts and TTS,
        # both rc=1, then an agentic goal each).  Installing an engine is
        # the owner's call: offer it through capability_setup, whose
        # consent-gated work runs repair_backend_venv -> install_backend_full.
        if self._engine_is_outside_its_venv():
            self._offer_engine_setup(pkg)
            return

        logger.warning(
            f"{self.name}: subprocess missing Python package '{pkg}' — "
            f"dispatching to error_advice + deterministic self-heal"
        )

        # Remediation is deterministic-FIRST, agentic-FALLBACK.  A
        # ``ModuleNotFoundError`` is a missing *dependency*, not a code
        # bug — the canonical fix is to pip-install it, NOT to spin up a
        # code-writing agent that edits source (which can never summon a
        # package and just loops, churning the GIL — witnessed 2026-06-24
        # with pyloudnorm).  So we install in this daemon thread and only
        # dispatch the agentic self-heal goal if the install actually
        # FAILED (rc != 0).  Single chokepoint; no parallel remediation
        # paths.  Spawned in a daemon thread so we don't block the stderr
        # drain loop.
        def _install_async():
            rc = None
            try:
                # Install where the CHILD reads.  For a python-embed
                # worker that is the user site (`--target`, the pattern
                # tts.package_installer uses: bundled python-embed is
                # read-only under Program Files, and the child reaches
                # the user site through python-embed's sitecustomize).
                # A per-backend venv never sees the user site (isolated
                # interpreter, measured 2026-09-20), so a --target there
                # would land a package the worker can never import; its
                # own site-packages is user-writable, so pip's default
                # destination under the venv's python is the right one.
                if self._child_is_backend_venv():
                    target = None
                else:
                    target = self._user_site_packages_dir()
                pip_args = [
                    self.python_exe, '-m', 'pip', 'install',
                    '--no-build-isolation', '--progress-bar', 'off',
                    '--disable-pip-version-check',
                    # pip's scripts-not-on-PATH scan resolves every PATH
                    # entry; a junction on PATH raised WinError 448 and
                    # rolled venv installs back (2026-10-03).  --target
                    # skips the scan already; the venv branch needs this.
                    '--no-warn-script-location',
                ]
                if target:
                    pip_args.extend(['--target', target])
                dist = self._pip_name_for(pkg)
                pip_args.append(dist)
                logger.info(
                    f"{self.name}: deterministic pip install: {dist}"
                    f"{'' if dist == pkg else f' (import {pkg})'} → "
                    f"{target or '<default site>'}"
                )
                rc = subprocess.run(
                    pip_args, capture_output=True, text=True, timeout=180,
                 **no_window_kwargs()).returncode
            except Exception as e:
                logger.debug(
                    f"{self.name}: deterministic pip install for '{pkg}' "
                    f"skipped: {e}"
                )

            if rc == 0:
                # P2: the dep is present now — reap the crashed/stale
                # subprocess so the NEXT call() respawns a fresh worker
                # that imports the newly-installed package.  Lazy respawn
                # (vs. eager) avoids holding VRAM for a tool that may not
                # be used again soon.  No agentic goal is dispatched — the
                # loop a code agent would otherwise spin on is eliminated.
                logger.info(
                    f"{self.name}: '{pkg}' installed; reaping worker so the "
                    f"next call respawns with the dependency present."
                )
                try:
                    self.stop()
                except Exception as e:
                    logger.debug(
                        f"{self.name}: post-install reap skipped: {e}"
                    )
                return

            # Install failed (or was skipped) — NOW fall back to the
            # agentic self-heal goal.  Throttled per-fingerprint inside
            # error_advice, so a flood of identical frames is safe.  The
            # prompt (goal_manager._build_self_heal_prompt) routes the
            # missing_package case to dependency remediation, not source
            # editing.
            logger.warning(
                f"{self.name}: deterministic install of '{pkg}' failed "
                f"(rc={rc}); dispatching agentic self-heal fallback."
            )
            self._raise_missing_package_goal(
                pkg,
                f"Deterministic `pip install {pkg}` FAILED. "
                f"Do NOT edit source to fix a missing package. "
                f"Diagnose the pip failure (network / build "
                f"deps / wrong index), then add '{pkg}' to the "
                f"freeze pip plan (Nunba "
                f"scripts/setup_freeze_nunba.py _tts_deps or "
                f"the appropriate _<X>_deps tuple) AND to "
                f"tts/package_installer.py legacy fallback "
                f"plan so the next build bundles it.",
                failed_step=FAILED_STEP_PIP_INSTALL,
            )

        threading.Thread(
            target=_install_async, daemon=True,
            name=f"self-heal-{self.name}-{pkg}",
        ).start()

    @staticmethod
    def _pip_name_for(import_name: str) -> str:
        """The distribution to pip-install for a missing import: Nunba's
        one alias table (``tts.package_installer._PIP_TO_IMPORT``, read
        backwards by ``pip_name_for_import``) when present, else the
        import name itself, which pip reads with '-' and '_' alike.
        Measured 2026-09-20: `import coqpit` failed, the heal installed
        the PyPI package `coqpit`, and coqui-tts, which needs the fork
        `coqpit-config`, then refused to import at all."""
        try:
            from tts.package_installer import pip_name_for_import  # type: ignore
            return pip_name_for_import(import_name)
        except Exception as e:
            logger.debug(
                f"pip name for '{import_name}' fell back to the import "
                f"name: {e}"
            )
            return import_name

    def _child_is_backend_venv(self) -> bool:
        """True when this worker's interpreter is the per-backend venv
        for ``self.name`` (``core.venv_paths``), which does not read the
        user site-packages that python-embed workers share with the
        parent."""
        try:
            from core.venv_paths import venv_python_if_exists
            venv_py = venv_python_if_exists(self.name)
        except Exception as e:
            logger.debug(f"{self.name}: backend venv lookup skipped: {e}")
            return False
        if not venv_py or not self.python_exe:
            return False
        return (os.path.normcase(os.path.abspath(venv_py))
                == os.path.normcase(os.path.abspath(self.python_exe)))

    def _engine_is_outside_its_venv(self) -> bool:
        """True when ``self.name`` is a TTS engine declared to run from its
        own venv (``tts_router.ENGINE_REGISTRY[...].install_target ==
        'venv'``) and this worker's interpreter is not that venv."""
        try:
            from integrations.channels.media.tts_router import ENGINE_REGISTRY
            spec = ENGINE_REGISTRY.get(self.name)
        except Exception as e:
            logger.debug(f"{self.name}: engine spec lookup skipped: {e}")
            return False
        if getattr(spec, 'install_target', None) != 'venv':
            return False
        return not self._child_is_backend_venv()

    def _offer_engine_setup(self, pkg: str) -> None:
        """Say why this worker cannot run, and offer the engine's setup to
        the owner once per worker (``capability_setup`` dedupes the card
        across workers and turns)."""
        if getattr(self, '_engine_setup_offered', False):
            return
        self._engine_setup_offered = True
        logger.error(
            f"{self.name}: worker ran on {self.python_exe}, not its own "
            f"venv, and cannot import '{pkg}': the engine is not installed "
            f"(no venv, or one another interpreter built).  No pip into the "
            f"shared site; offering its setup to the owner"
        )

        def _offer():
            try:
                from integrations.agent_engine.capability_setup import (
                    request_capability_setup,
                )
                outcome = request_capability_setup(
                    f'tts:{self.name}',
                    reason=(
                        f"The {self.name} voice is not installed on this "
                        f"computer, so it could not speak. Set it up? It "
                        f"downloads and installs here; until then replies "
                        f"use another voice."
                    ),
                    category='subprocess.tool_load',
                    context={'backend': self.name, 'missing_package': pkg},
                )
            except Exception as e:
                self._setup_offer_failed(pkg, f"{type(e).__name__}: {e}")
                return
            if outcome == 'unavailable':
                # request_capability_setup's return for "nobody could be
                # asked" (no owner, consent unreachable): no card was filed.
                self._setup_offer_failed(
                    pkg,
                    "request_capability_setup returned 'unavailable' (no "
                    "owner to ask, or consent could not be reached)")
                return
            # 'asked' (card filed), 'declined' (the owner said no; a goal
            # would override that), 'provisioning' (the work is raised).
            logger.info(f"{self.name}: setup offer: {outcome}")

        threading.Thread(
            target=_offer, daemon=True, name=f"setup-offer-{self.name}",
        ).start()

    def _setup_offer_failed(self, pkg: str, cause: str) -> None:
        """The owner could not be offered the engine's setup.  The once-flag
        is already set, so this worker never offers again: tell the owner
        through the goal instead of falling back to another voice in
        silence."""
        logger.error(
            f"{self.name}: setup could not be offered: {cause}; raising the "
            f"missing-package goal instead")
        self._raise_missing_package_goal(
            pkg,
            f"The {self.name} engine is not installed (its worker ran on "
            f"{self.python_exe}, not its own venv, and cannot import "
            f"'{pkg}'), and offering its setup to the owner failed: {cause}. "
            f"Do NOT pip '{pkg}' into the shared site. Diagnose why "
            f"capability_setup.request_capability_setup failed so the owner "
            f"can be asked to set up tts:{self.name}.",
            failed_step=FAILED_STEP_SETUP_OFFER,
        )

    def _raise_missing_package_goal(self, pkg: str, hint: str, *,
                                    failed_step: str) -> None:
        """Raise the agentic self-heal goal for a package this worker could
        not import (``core.error_advice``, throttled per failure shape).
        ``failed_step`` (core.error_advice.FAILED_STEP_*) is what the goal's
        prompt reads to say which step failed.  The context names no
        ``backend``, so the prompt takes the missing-dependency route,
        never ``repair_backend_venv`` (an install without the owner's yes)."""
        try:
            from core.error_advice import handle_exception
            synthetic = ModuleNotFoundError(f"No module named '{pkg}'")
            synthetic.name = pkg  # type: ignore[attr-defined]
            handle_exception(
                synthetic,
                category='subprocess.tool_load',
                severity='high',
                agent_remediation=True,
                context={
                    'worker_name': self.name,
                    'worker_module': self.module,
                    'missing_package': pkg,
                    'failed_step': failed_step,
                    'remediation_hint': hint,
                },
            )
        except Exception as e:
            logger.error(
                f"{self.name}: the '{pkg}' self-heal goal could not be "
                f"raised: {type(e).__name__}: {e}")

    def _user_site_packages_dir(self) -> Optional[str]:
        """Return the user-writable site-packages dir for runtime
        installs, or None if Nunba's platform_paths helper isn't
        importable (HARTOS-only deploys).
        """
        try:
            from tts.package_installer import get_user_site_packages  # type: ignore
            return get_user_site_packages()
        except Exception:
            return None

    def _drain_stdout(self) -> None:
        """Background thread: read worker stdout into the line queue.

        Single reader thread guarantees no interleaved reads. Sentinel
        value None marks EOF so the main thread knows to stop waiting.
        """
        if not self._proc or not self._proc.stdout:
            return
        try:
            for line in self._proc.stdout:
                self._stdout_queue.put(line.rstrip('\n'))
        except Exception:
            logger.exception("_drain_stdout: swallowed Exception")  # pipe closed
        finally:
            self._stdout_queue.put(None)  # EOF sentinel

    def _wait_ready(self) -> None:
        """Block until worker prints READY marker or exits."""
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if self._proc is None or self._proc.poll() is not None:
                code = self._proc.returncode if self._proc else -1
                # Let the drain read the dead child's last words first, for
                # as long as it is still reading them (0.1 s of quiet), never
                # until the pipe's end: a grandchild that inherited stderr
                # holds that open (rv_66voice S3: +2.0 s on such a death).
                if self._stderr_thread is not None:
                    seen = time.monotonic()
                    while (self._stderr_thread.is_alive()
                           and time.monotonic() - seen < 2.0
                           and time.monotonic()
                           - max(seen, self._stderr_last_at) < 0.1):
                        self._stderr_thread.join(timeout=0.02)
                crash = WorkerCrash(f"{self.name}: died during startup (exit={code})")
                crash.stderr_tail = '\n'.join(self._stderr_tail)
                raise crash

            line = self._read_line_with_timeout(0.5)
            if line is None:
                continue
            if self._take_startup_line(line):
                return

        # Timeout.  Still loading and within the give-up budget: fail this
        # caller but leave the process running for the next start().
        started = self._starting_since or 0.0
        give_up = self.startup_timeout * self.STARTUP_GIVE_UP_FACTOR
        if (self._proc is not None and self._proc.poll() is None
                and time.monotonic() - started < give_up):
            raise WorkerTimeout(
                f"{self.name}: startup timeout ({self.startup_timeout}s), still starting")
        self._reap(force=True)
        raise WorkerTimeout(f"{self.name}: startup timeout ({self.startup_timeout}s)")

    def _take_startup_line(self, line: str) -> bool:
        """One line a starting worker printed: True when it is the READY
        marker (the worker is then ready)."""
        stripped = line.strip()
        if stripped == self.READY_MARKER:
            self._ready = True
            self._starting_since = None
            logger.info(f"{self.name}: worker ready")
            return True
        # VRAM-measurement marker — emitted by workers BEFORE READY.
        # Forward the measurement and keep looking for READY.
        if stripped.startswith(self.VRAM_MARKER_PREFIX):
            self._handle_vram_marker(stripped)
            return False
        # Ignore any other startup chatter
        logger.debug(f"[{self.name}] startup: {stripped}")
        return False

    def poll_ready(self) -> bool:
        """Read, without waiting, what a loading worker has printed since
        its start timed out; True once it is ready.  A worker that finished
        loading with no start() waiting on it has said READY into its stdout
        queue, where only a start() looked until now."""
        with self._lock:
            while not self._ready:
                if self._proc is None or self._proc.poll() is not None:
                    return False
                line = self._read_line_with_timeout(0)
                if line is None:
                    return False
                self._take_startup_line(line)
            return True

    def _handle_vram_marker(self, stripped_line: str) -> None:
        """Parse a '__WORKER_VRAM_GB__<n>' startup marker and forward the
        measurement to vram_manager.record_actual_usage.

        Non-fatal on parse error: older workers don't emit this marker;
        a failed parse just means we fall back to the declared
        VRAM_BUDGETS entry.
        """
        payload = stripped_line[len(self.VRAM_MARKER_PREFIX):].strip()
        try:
            gb = float(payload)
        except ValueError:
            logger.debug(f"{self.name}: unparseable VRAM marker '{payload}'")
            return
        try:
            from integrations.service_tools.vram_manager import vram_manager
            vram_manager.record_actual_usage(self.name, gb)
        except Exception as e:
            logger.debug(f"{self.name}: VRAM marker forward failed: {e}")

    def _write_line(self, line: str) -> None:
        if not self._proc or not self._proc.stdin:
            raise WorkerCrash(f"{self.name}: stdin closed")
        self._proc.stdin.write(line + '\n')
        self._proc.stdin.flush()

    def _read_line_with_timeout(self, timeout: float) -> Optional[str]:
        """Read one line from stdout with a timeout.

        Reads from the stdout queue populated by `_drain_stdout`. The
        queue handles the timeout natively and there's only ever one
        reader thread touching proc.stdout, so no corruption.

        Returns:
            The line (without trailing newline), or None if timeout or EOF.
        """
        try:
            line = self._stdout_queue.get(timeout=timeout)
        except queue.Empty:
            return None
        # None is the EOF sentinel from _drain_stdout
        if line is None:
            return None
        return line

    def _reap(self, force: bool = False) -> None:
        """Clean up after a crashed/stuck worker."""
        if not self._proc:
            return
        if self._proc.poll() is None:
            if force:
                self._proc.kill()
            else:
                self._proc.terminate()
            try:
                self._proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None
        self._ready = False
        self._starting_since = None


# ═══════════════════════════════════════════════════════════════════
# Worker-side: helper to run a model in a loop
# ═══════════════════════════════════════════════════════════════════

def run_worker(
    name: str,
    load: Callable[[], Any],
    handle: Callable[[Any, Dict[str, Any]], Dict[str, Any]],
) -> None:
    """Main loop for a worker subprocess.

    Args:
        name: Worker name (for logs written to stderr).
        load: Called once to load the model. Return anything — it's
              passed to `handle` as the first arg.
        handle: Called once per request. Receives (model, request_dict)
                and must return a JSON-serializable dict.

    Protocol:
        1. Worker loads the model.
        2. Worker writes READY marker to the protected protocol channel.
        3. For each stdin line (JSON request):
             - If op == 'shutdown', exit cleanly.
             - Otherwise call handle(model, request), write JSON response.
        4. Load failure → exit code 2.
        5. Recoverable handler error → error JSON on protocol channel, continue.
        6. stdin EOF → exit code 0.
        7. Unexpected fatal error → exit code 3.

    Stdout isolation:
        Before loading the model, we duplicate fd 1 to a private file
        handle (_protocol) and redirect fd 1 + sys.stdout to stderr.
        This means ANY library inside the worker (torch, F5, HF,
        transformers, CUDA init messages) that writes to stdout is
        safely rerouted to stderr, where the parent drains it into a
        log stream. The protocol channel stays 100% clean for JSON.
    """
    # ── Stdout isolation (C5 fix) ──────────────────────────────────
    # Save a private writer pointing at the ORIGINAL fd 1, then
    # redirect fd 1 and sys.stdout to stderr so no stray prints
    # corrupt the JSON protocol.
    _protocol_fd = os.dup(1)
    _protocol = os.fdopen(_protocol_fd, 'w', buffering=1, encoding='utf-8')
    try:
        os.dup2(2, 1)  # fd 1 -> fd 2 (stderr) — catches C-level writes too
    except OSError:
        logger.warning("run_worker: swallowed OSError", exc_info=True)  # unusual platforms / closed stderr
    sys.stdout = sys.stderr  # catches Python-level print()

    def _emit(obj) -> None:
        """Write one protocol message (JSON or marker string)."""
        if isinstance(obj, str):
            _protocol.write(obj + '\n')
        else:
            _protocol.write(json.dumps(obj) + '\n')
        _protocol.flush()

    # Route all logging to stderr to keep the protocol channel clean.
    # Explicit handler setup (not basicConfig) because other modules
    # imported by the worker may have already called basicConfig, which
    # would make ours a silent no-op.
    _root_logger = logging.getLogger()
    for h in list(_root_logger.handlers):
        _root_logger.removeHandler(h)
    _h = logging.StreamHandler(sys.stderr)
    _h.setFormatter(logging.Formatter(f'[{name}] %(message)s'))
    _root_logger.addHandler(_h)
    _root_logger.setLevel(logging.INFO)
    worker_log = logging.getLogger(f'worker.{name}')

    # Self-identify: which Python is running this worker, and which
    # site-packages it can see.  Required for #92 — venv-spawn pickup
    # confirmation.  Pre-2026-05-07 trace evidence (older
    # tts_chatterbox_turbo.err showed C:\miniconda3\Lib\unittest\mock.py
    # in the stack) suggested the worker was sometimes loaded from the
    # WRONG Python interpreter (host miniconda) instead of the engine's
    # quarantine venv (~/Documents/Nunba/data/venvs/<engine>/).
    # Logging sys.executable + sys.prefix at startup makes this
    # observable: every TTS engine's worker stderr should now show
    # the venv path, NOT the main interpreter.
    try:
        worker_log.info(
            f'startup: python={sys.executable} prefix={sys.prefix} '
            f'site_packages_top3={sys.path[:3]!r}'
        )
    except Exception:
        # Never let a logging blunder block model load
        logger.exception("run_worker: swallowed Exception")

    # ── Phase 1: load model ────────────────────────────────────────
    try:
        worker_log.info('loading model...')
        t0 = time.time()
        model = load()
        worker_log.info(f'loaded in {time.time() - t0:.1f}s')
    except Exception as e:
        worker_log.exception(f'load failed: {e}')
        sys.exit(2)

    # ── Phase 2a: self-report post-load VRAM ──────────────────────
    # Emitted BEFORE READY so the parent's _wait_ready loop sees it
    # in-order on the stdout queue.  (Placing it after READY races
    # against the next call(): if 'ready' arrives first and the
    # marker follows late, the marker ends up being consumed as a
    # response payload → invalid-JSON error.)
    #
    # Best-effort: workers that can't measure (CPU-only, Metal,
    # torch missing) emit 0.0 and the parent ignores the reading.
    # Lets us stub conservative budgets (e.g. new OmniVoice at
    # 3.0 GB) and auto-correct after the first real load.
    #
    # Reads torch only when the model's own load brought it in.  The
    # figure is torch's own allocator, so a worker that never loaded
    # torch (CTranslate2 speech-in, ONNX voices) has nothing to report,
    # and importing torch here just to read 0.0 cost that worker about
    # 1.1 GB of committed memory and several seconds before READY
    # (measured 2026-11-28 in the installed interpreter).
    try:
        _torch_vram_probe = sys.modules.get('torch')
        if _torch_vram_probe is None:
            _measured = 0.0
        elif _torch_vram_probe.cuda.is_available():
            _measured = _torch_vram_probe.cuda.memory_allocated(0) / (1024 ** 3)
        else:
            _measured = 0.0
    except Exception:
        _measured = 0.0
    _emit(f'{GPUWorker.VRAM_MARKER_PREFIX}{_measured:.3f}')

    # ── Phase 2b: announce ready ───────────────────────────────────
    _emit(GPUWorker.READY_MARKER)

    # ── Phase 3: serve requests ────────────────────────────────────
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue

            try:
                req = json.loads(line)
            except json.JSONDecodeError as e:
                _emit({'error': f'invalid JSON: {e}'})
                continue

            if req.get('op') == 'shutdown':
                worker_log.info('shutdown requested')
                sys.exit(0)

            try:
                t0 = time.time()
                result = handle(model, req)
                if isinstance(result, dict):
                    result.setdefault('latency_ms', round((time.time() - t0) * 1000, 1))
                else:
                    result = {'result': result}
            except Exception as e:
                worker_log.exception('handler failed')
                result = {'error': f'{type(e).__name__}: {e}'}

            # Serialize defensively — a non-JSON-serializable field in the
            # result would otherwise raise inside this try and take down the
            # worker. Catch that and return a structured error.
            try:
                _emit(result)
            except (TypeError, ValueError) as e:
                _emit({'error': f'response serialization failed: {e}'})

            # The answer is out: hand torch's spare blocks back to the card,
            # where the other models look for room.  Torch keeps them for
            # good otherwise (#414, measured 2026-12-22: the Tamil voice held
            # 1,442 MB for a 147 MB model after one long line; 0 to 10 ms).
            # Does nothing where this worker's model loaded no torch.
            from integrations.service_tools.vram_manager import clear_cuda_cache
            clear_cuda_cache()

    except KeyboardInterrupt:
        logger.warning("run_worker: swallowed KeyboardInterrupt", exc_info=True)
    except Exception as e:
        worker_log.exception(f'fatal: {e}')
        sys.exit(3)

    sys.exit(0)


# ═══════════════════════════════════════════════════════════════════
# Python resolver: prefer python-embed in frozen builds
# ═══════════════════════════════════════════════════════════════════

def _resolve_python_exe() -> str:
    """Return the Python executable to use for workers.

    Preference:
      1. $HARTOS_WORKER_PYTHON env var (explicit override)
      2. the interpreter that builds backend venvs
         (``core.venv_paths.venv_creator_python``): python-embed next to
         the frozen exe, sys.executable from source
      3. sys.executable (a frozen build with no python-embed)
    """
    override = os.environ.get('HARTOS_WORKER_PYTHON')
    if override and os.path.isfile(override):
        return override

    from core.venv_paths import venv_creator_python
    return venv_creator_python() or sys.executable


def _resolve_backend_venv_python(tool_name: Optional[str]) -> Optional[str]:
    """Return the per-backend venv's python.exe if one exists.

    Thin shim over ``core.venv_paths.venv_python_if_exists`` — kept as
    a module-local name so the spawn-site call signature is stable.
    The single source of truth lives in ``core.venv_paths`` and is
    shared with ``tts.backend_venv`` so install + spawn paths can
    never drift apart.

    When a venv exists, its ``nunba_parent_packages.pth`` is brought up
    to date first (``core.venv_paths.ensure_parent_packages_visible``).
    A venv made from python-embed runs isolated and ignores the
    PYTHONPATH that ``_spawn`` sets (measured 2026-09-20), so that file
    is the only way the worker can import the dispatcher it is started
    with.  Venvs created before the file existed (chatterbox_turbo,
    2026-05-03) are repaired here on their next spawn.
    """
    from core.venv_paths import (
        ensure_parent_packages_visible, venv_python_if_exists,
    )
    python_exe = venv_python_if_exists(tool_name)
    if python_exe:
        ensure_parent_packages_visible(tool_name)
    return python_exe


# ═══════════════════════════════════════════════════════════════════
# High-level helper: one-call tool wrapper
# ═══════════════════════════════════════════════════════════════════
#
# Each GPU tool (F5, Chatterbox, CosyVoice, Indic Parler, Whisper, ...)
# needs the same parent-side boilerplate:
#   - Lazy singleton GPUWorker
#   - Thread-safe get-or-start
#   - Call → catch crash → return transient error
#   - VRAM budget allocation
#   - Output path auto-generation
#   - Uniform result JSON shape
#
# `ToolWorker` encapsulates ALL of it. Per-tool modules only specify:
#   - worker module name
#   - VRAM tool name (for budget allocation)
#   - output subdir (for auto-generated paths)
#   - engine display name
#
# Single responsibility: GPUWorker = IPC. ToolWorker = tool lifecycle.

class ToolWorker:
    """Reusable parent-side wrapper for GPU tools.

    Holds a lazily-started GPUWorker and exposes a single `synthesize()`
    method that handles: worker start, crash recovery, VRAM budget,
    output path generation, and result JSON shaping.

    One instance per tool, module-level singleton is typical.
    """

    # Central entry module — every worker spawns through here
    _DISPATCHER = 'integrations.service_tools.gpu_worker'

    def __init__(
        self,
        *,
        tool_name: str,
        tool_module: Optional[str] = None,
        vram_budget: str,
        output_subdir: str,
        engine: str,
        variant: Optional[str] = None,
        startup_timeout: float = 90.0,
        request_timeout: float = 120.0,
        idle_timeout: float = 300.0,
        python_exe: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        # Back-compat aliases — callers on the old API still work
        worker_module: Optional[str] = None,
        worker_args: Optional[list] = None,
    ):
        """
        Args:
            tool_name: Logical tool name (e.g. 'f5_tts').
            tool_module: Dotted path to the library module that defines
                         `_load` / `_synthesize` (and variant-suffixed
                         versions). The parent spawns the centralized
                         dispatcher which imports this module in the
                         subprocess. No `__main__` block needed in the
                         tool module itself.
            vram_budget: Key in VRAM_BUDGETS (e.g. 'tts_f5').
            output_subdir: Subdir under ~/.hevolve/models for auto outputs.
            engine: Display name for the result JSON (e.g. 'f5-tts').
            variant: Optional variant suffix (e.g. 'turbo', 'ml'). When
                     set, the dispatcher picks `_load_<variant>` and
                     `_synthesize_<variant>` instead of the plain names.
            startup_timeout: Seconds to wait for worker READY handshake.
            request_timeout: Max seconds for a single request.
            idle_timeout: Seconds of inactivity after which the worker is
                          auto-stopped to free VRAM. Default 5 min.
                          Set to 0 to disable auto-stop.
            python_exe: Python interpreter to spawn the worker subprocess
                        under. None (default) = `_resolve_python_exe()`,
                        which picks python-embed when present else
                        sys.executable. Use this to run the worker inside
                        a per-engine venv (e.g. parler-tts needs
                        transformers==4.46.x while main has 5.x; pass
                        the venv's python.exe path here so the dispatch
                        subprocess sees the pinned deps). Read at
                        `_get_or_start` time, so callers may set
                        `tool.python_exe = '...'` after construction
                        before first synth.
            env: Variables the worker's process starts with, over this
                 process's own (GPUWorker's env).  Read at each start, so a
                 numeric pool is sized from them before anything is
                 imported (speaker_turns: one OpenMP thread).

            worker_module / worker_args: DEPRECATED — legacy aliases. If
                `tool_module` is not given, we fall back to `worker_module`.
                If `worker_args=['<variant>']` is given, we fall back to
                that for `variant`. New callers should use `tool_module`
                + `variant` directly.
        """
        # Resolve the library module the worker should import
        self.tool_module = tool_module or worker_module
        if self.tool_module is None:
            raise ValueError(
                f'{tool_name}: ToolWorker needs tool_module (library to run)'
            )

        # Resolve the variant — prefer explicit, fall back to legacy args
        if variant is None and worker_args:
            variant = worker_args[0] if worker_args else None
        self.variant = variant

        self.tool_name = tool_name
        self.vram_budget = vram_budget
        self.output_subdir = output_subdir
        self.engine = engine
        self.startup_timeout = startup_timeout
        self.request_timeout = request_timeout
        self.idle_timeout = idle_timeout
        self.python_exe = python_exe
        self.env: Dict[str, str] = dict(env or {})
        # The device the orchestrator decided ('gpu', 'cpu'), handed over by
        # the model's loader before the start and read at _get_or_start time.
        # None (a tool started any other way) books VRAM as before.  'gpu' set
        # over a live worker that was started off the GPU moves that worker
        # onto the GPU at the next call (whisper_tool._stt_call, #333).
        self.run_mode: Optional[str] = None
        # The start (worker process) whose device the lifecycle was told
        # (_note_device): a voice picks its device in its child at load
        # (mms_tts, gpu_preferred_device) and names it only in its replies.
        self._device_told_for: Optional[GPUWorker] = None
        # Why a move onto the GPU (_get_or_start) did not start, when that
        # cause does not pass by itself (a start that ran out of its time, a
        # child killed with no traceback): no move is tried again until the
        # app restarts, and the worker it would have replaced keeps answering.
        # Set only there and read only by the move; a cause that passes waits
        # out the '<tool>:move' back-off in _start_backoff instead.
        self._no_more_moves: Optional[str] = None

        self._worker: Optional[GPUWorker] = None
        self._lock = threading.Lock()
        # Init to NOW so a brand-new worker isn't LRU-evicted immediately.
        # The old 0.0 default made fresh workers look like the oldest idle
        # in the LRU sort, causing premature eviction before first use.
        self._last_used: float = time.monotonic()
        self._idle_timer: Optional[threading.Timer] = None
        # Armed when a start timed out on a cold load that is still running
        # (_start_worker): stops that worker at its give-up time if no later
        # call has waited on it by then.
        self._give_up_timer: Optional[threading.Timer] = None
        # The start whose room vram_manager holds (start_began, #305), until
        # that start ends: READY, failed, given up or stopped.  A cold start
        # that timed out while still loading keeps it, so no other model takes
        # the room it is about to fill (review of #141, 22 Dec).  None: none.
        self._start_hold: Optional[GPUWorker] = None
        # State change observers. Listeners receive (tool_name, event)
        # where event is 'spawned' | 'stopped' | 'crashed'. Fired AFTER
        # the state transition is complete so observers can probe
        # is_alive() and get the new state.
        self._observers: list = []
        # A start that failed for a reason that passes is not tried again
        # on the next call (see _START_BACKOFF_INITIAL_S).  One per worker,
        # and a worker is one voice.
        from core.circuit_breaker import PeerBackoff
        self._start_backoff = PeerBackoff(
            initial=_START_BACKOFF_INITIAL_S, maximum=_START_BACKOFF_MAX_S)
        # What that start answered, and how much disk was free then when
        # it died of a full one.
        self._held_back_after: Optional[Dict[str, Any]] = None
        self._disk_free_then: Optional[Dict[str, int]] = None

        # Register with the cross-worker registry so the LRU eviction
        # policy can see this worker when other tools need VRAM.
        _register_tool_worker(self)

    # Back-compat shims for properties the tests still read
    @property
    def worker_module(self) -> str:
        """Compat alias — old tests read this."""
        return self.tool_module

    @property
    def worker_args(self) -> list:
        """Compat alias — old tests read this as ['<variant>'] or []."""
        return [self.variant] if self.variant else []

    # ── Observer API ──────────────────────────────────────────────

    def add_observer(self, callback: Callable[[str, str], None]) -> None:
        """Register a state change listener.

        The callback will be invoked with (tool_name, event) on every
        state transition: 'spawned' when the worker subprocess becomes
        READY, 'stopped' when it's cleanly stopped (user action or
        idle auto-stop), 'crashed' when the subprocess dies mid-call.

        Called after the transition so listeners can call .is_alive()
        and see ground truth. Exceptions in listeners are swallowed —
        a broken observer must never take down the worker.
        """
        self._observers.append(callback)

    def remove_observer(self, callback: Callable[[str, str], None]) -> None:
        """Unregister a previously-added observer (no-op if not present)."""
        try:
            self._observers.remove(callback)
        except ValueError:
            logger.debug("remove_observer: swallowed ValueError", exc_info=True)

    def _notify(self, event: str) -> None:
        """Fire a state-change event to every registered observer."""
        for cb in list(self._observers):
            try:
                cb(self.tool_name, event)
            except Exception as e:
                logger.debug(f"observer {cb} failed for {event}: {e}")

    # ── Public API ────────────────────────────────────────────────

    def _end_start_wait(self) -> None:
        """No start is being waited for any more: the worker started, or
        its start died of something that does not pass by itself."""
        if self._held_back_after is not None:
            self._held_back_after = None
            self._disk_free_then = None
            self._start_backoff.record_success(self.tool_name)

    def call(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Send a request to the worker. Handles start, crash, timeout.

        Returns the worker's raw response dict (with an 'error' key on
        transient failure). Does NOT shape the result — callers that
        want uniform JSON output should use `synthesize()` instead.
        """
        # VRAM allocation moved INSIDE _get_or_start (after the _worker is
        # None check) to prevent double-counting when two concurrent call()
        # invocations both allocate before either enters the lock. See T138.
        # Left alone after a start that failed for a passing reason: no
        # child is spawned.  Whoever reads the answer needs no rule of its
        # own for this, so a caller from before the ``transient`` flag on a
        # start is covered too.
        #
        # The answer says what is true NOW: the voice is held back, after
        # what, and when it is tried again.  The failed start's own answer
        # served again went stale: with the disk long freed it still said
        # "No space left on device" and never said a wait was on (review
        # rv_vt).  And when what it died of can be checked for nothing and
        # is gone (the disk has room again), the start is let through now.
        if self._held_back_after is not None:
            left = self._start_backoff.seconds_left(self.tool_name)
            if left > 0 and _disk_has_room_again(self._disk_free_then):
                # One early start per freeing: if it fails the disk is
                # measured again, and the wait doubles.
                self._disk_free_then = None
                left = 0
            if left > 0:
                cause = self._held_back_after.get('cause') or ''
                retry_at = time.time() + left
                return {
                    'error': (
                        f"{self.tool_name} is held back after a failed start"
                        f"{': ' + cause if cause else ''}; it is tried again "
                        f"at {time.strftime('%H:%M:%S', time.localtime(retry_at))}"),
                    'cause': cause,
                    'transient': True,
                    'held_back': True,
                    'start_failed': True,
                    'retry_at': round(retry_at, 1),
                }
        try:
            worker = self._get_or_start()
        except (WorkerCrash, WorkerTimeout, WorkerError) as e:
            loading = self._worker
            if (isinstance(e, WorkerTimeout) and loading is not None
                    and loading.is_starting()):
                # The start ran out of its time, but the worker is still
                # loading and the next call waits on it (GPUWorker.start).
                # So a worker IS running: no 'start_failed', which says none
                # is, and no back-off, which would hold back the call that
                # finds it ready.  Answered with start_failed, Whisper read
                # it as "no worker can start here" and decoded in this
                # process while the worker went on loading: two models
                # (review of #141, 12 Dec).
                return {'error': f'{self.tool_name} worker is still loading: {e}',
                        'transient': True}
            said = f"{e}\n{getattr(e, 'stderr_tail', '')}"
            gated = _gated_repo_in(said)
            if gated:
                # No key stored: the owner is asked once.  A stored key the
                # repo refuses: its terms were never accepted, said plainly
                # instead of the raw 401.  Both answers are the vault's,
                # with which of the two it is as fields.
                from hartos.ai_key_vault import gated_weights_failure
                answer = gated_weights_failure(gated, voice=self.tool_name)
                answer['cause'] = _start_cause(e)
                answer['start_failed'] = True
                answer['died_of'] = _exception_type(_died_of(e) or str(e))
                self._end_start_wait()
                return answer
            # 'cause': what the child died of, for whoever asked (see
            # _start_cause).  'error' keeps its words.
            # 'start_failed': no worker is running, said as a field so a
            # caller need not read the words.  A crash or an error of a
            # worker that DID start never carries it.
            # 'died_of': the type of the exception it died of, in lower case
            # ('' when the line names none), as _passing_start_failure reads
            # it: for a caller that acts on the kind of failure.  'cause' is
            # written for people (masked, cut at 400 characters) and is never
            # to be cut apart for its type (rv_b1c6 F1).
            answer = {'error': f'{self.tool_name} worker startup failed: {e}',
                      'cause': _start_cause(e), 'start_failed': True,
                      'died_of': _exception_type(_died_of(e) or str(e))}
            if _passing_start_failure(e):
                # The same flag a crash mid-request carries: try again
                # later, the voice is not broken.  Later, not on the next
                # call.
                answer['transient'] = True
                self._held_back_after = dict(answer)
                self._disk_free_then = _disk_free_now(e)
                self._start_backoff.record_failure(self.tool_name)
                return answer
            # A start that died of something else ends any wait: what is
            # answered from now on is this failure, not the one before it.
            # A start let through early for a freed disk that then died of
            # a missing package kept answering "held back ... No space left
            # on device" until the old window ran out (review rv_d2x).
            self._end_start_wait()
            return answer
        # It started: the next failure begins at the shortest wait.
        self._end_start_wait()

        try:
            result = worker.call(request)
        except WorkerNotReady as e:
            # It stopped between the start and this call (idle stop, or it
            # died with nothing asked of it): no worker is running, and the
            # next call starts one.  Review of fec453630 (rv_stt1, A8): this
            # answered a bare "worker error", neither start_failed nor
            # transient, so a caller could not tell it from a refusal.
            return {'error': f'{self.tool_name} worker error: {e}',
                    'transient': True, 'start_failed': True}
        except (WorkerCrash, WorkerTimeout) as e:
            # Subprocess died. Worker will respawn on next call.
            logger.warning(f"{self.tool_name}: worker crash: {e}")
            self._notify('crashed')
            return {'error': f'{self.tool_name} crashed: {e}', 'transient': True}
        except WorkerError as e:
            return {'error': f'{self.tool_name} worker error: {e}'}

        # Request succeeded: tell the lifecycle where a voice runs and that
        # it was used, reset idle timer
        self._note_device(result)
        self._touch_idle()
        return result

    def synthesize(
        self,
        *,
        text: str,
        language: str = 'en',
        voice: Optional[str] = None,
        output_path: Optional[str] = None,
        default_sample_rate: int = 24000,
        extra_request: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Complete TTS synthesis with uniform JSON output.

        Handles all the per-tool boilerplate (text validation, output
        path generation, result shaping) so the tool module is ~10 lines.

        Returns a JSON string matching the original in-process tool
        output shape for drop-in compatibility.
        """
        if not text or not text.strip():
            return json.dumps({'error': 'Text is required'})

        if output_path is None:
            output_path = str(
                self._get_output_dir() / f'{self.tool_name}_{int(time.time() * 1000)}.wav'
            )

        request = {
            'text': text,
            'language': language,
            'voice': voice,
            'output_path': output_path,
        }
        if extra_request:
            request.update(extra_request)

        t0 = time.time()
        result = self.call(request)
        elapsed = time.time() - t0

        if 'error' in result:
            return json.dumps(result)

        duration = result.get('duration', 0)
        return json.dumps({
            'path': result.get('path', output_path),
            'duration': duration,
            'engine': result.get('engine', self.engine),
            'device': result.get('device', 'cuda'),
            'sample_rate': result.get('sample_rate', default_sample_rate),
            'voice': voice or 'default',
            'language': language,
            'latency_ms': round(elapsed * 1000, 1),
            'rtf': round(elapsed / duration, 4) if duration > 0 else 0,
        })

    def is_alive(self) -> bool:
        """True if the worker subprocess is running and READY."""
        w = self._worker
        return w is not None and w.is_alive()

    def set_idle_timeout(self, seconds: float) -> None:
        """Update the idle auto-stop threshold.

        Called by the model loader when the catalog entry's
        idle_timeout_s changes, so admin-UI edits take effect without
        restarting the worker. If a worker is currently running and
        the timeout was previously disabled, arms the timer now.
        """
        self.idle_timeout = max(0.0, float(seconds))
        if self.idle_timeout > 0 and self.is_alive():
            # Re-arm timer with the new deadline
            self._touch_idle()
        elif self.idle_timeout <= 0 and self._idle_timer is not None:
            with self._lock:
                self._idle_timer.cancel()
                self._idle_timer = None

    def stop(self) -> None:
        """Stop the worker and release VRAM."""
        was_running = False
        with self._lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            self._cancel_start_give_up()
            if self._worker is not None:
                was_running = True
                try:
                    self._worker.stop()
                except Exception:
                    logger.exception("stop: swallowed Exception")
                self._worker = None
            self._end_start_hold()
        self._release_vram()
        logger.info(f"{self.tool_name}: worker stopped")
        if was_running:
            self._notify('stopped')

    # ── Idle timeout ─────────────────────────────────────────────

    def _touch_idle(self) -> None:
        """Record that the worker was just used; (re)arm the idle timer."""
        if self.idle_timeout <= 0:
            return
        with self._lock:
            self._last_used = time.monotonic()
            if self._idle_timer is not None:
                self._idle_timer.cancel()
            self._idle_timer = threading.Timer(self.idle_timeout, self._on_idle)
            self._idle_timer.daemon = True
            self._idle_timer.start()

    def _on_idle(self) -> None:
        """Fired when idle_timeout elapses with no requests.

        TOCTOU fix (T138): the elapsed-time check AND the stop decision
        both run INSIDE the lock. The old code checked elapsed under the
        lock, then called stop() OUTSIDE it — a concurrent call() could
        update _last_used between the check and the stop, killing a
        worker that was actively serving a request.
        """
        if self.idle_timeout <= 0:
            return
        # Asked before taking our lock: the lifecycle manager takes its own.
        held = self._held_by_its_pin()
        with self._lock:
            elapsed = time.monotonic() - self._last_used
            if elapsed + 0.5 < self.idle_timeout:
                return  # someone used it recently, skip
            if held and self._worker is not None and self._worker.is_alive():
                # Its model is held (ModelLifecycleManager.holds: pinned, the
                # active voice or a voice on the CPU, with no pressure on the
                # memory it sits in): look again after another idle period.
                # _last_used is left as it is: a voice kept only through idle
                # time stays an LRU candidate (try_free_vram), while a pinned
                # or in-use one is skipped there too (_pinned_or_in_use), and
                # an explicit stop() still stops it.  This timer used to stop
                # the pinned voice after 300 s (walk 2026-11-23, mms_tts).
                self._idle_timer = threading.Timer(self.idle_timeout, self._on_idle)
                self._idle_timer.daemon = True
                self._idle_timer.start()
                return
            # Stop INSIDE the lock so no concurrent call() can slip in
            # between the elapsed check and the actual termination.
            if self._worker is not None and self._worker.is_alive():
                logger.info(
                    f"{self.tool_name}: idle for {self.idle_timeout:.0f}s, "
                    f"stopping worker to free VRAM"
                )
                try:
                    self._worker.stop()
                except Exception:
                    logger.exception("_on_idle: swallowed Exception")
                self._worker = None
                self._release_vram()
        # Notify OUTSIDE the lock (observers may call back into us)
        self._notify('stopped')

    def _lifecycle_name(self) -> str:
        """The name ModelLifecycleManager tracks this worker's model under.
        A voice: its catalog id, by tts_router's one rule
        (_engine_id_to_catalog_id), the id the orchestrator registers it
        by and Nunba pins it by.  Any other tool: its own name."""
        from integrations.channels.media.tts_router import (
            ENGINE_REGISTRY, _engine_id_to_catalog_id)
        if self.tool_name in ENGINE_REGISTRY:
            return _engine_id_to_catalog_id(self.tool_name)
        return self.tool_name

    def _held_by_its_pin(self) -> bool:
        """The lifecycle manager keeps this worker's model through idle time
        (ModelLifecycleManager.holds)."""
        from integrations.service_tools.model_lifecycle import (
            get_model_lifecycle_manager)
        return get_model_lifecycle_manager().holds(self._lifecycle_name())

    def _pinned_or_in_use(self) -> bool:
        """This worker's model is pinned or in use
        (ModelLifecycleManager.pinned_or_in_use: its record answers, by the
        rule every lifecycle eviction path reads), so no make-room eviction
        stops it.  An answer that cannot be read counts as not held, as
        before this check."""
        try:
            from integrations.service_tools.model_lifecycle import (
                get_model_lifecycle_manager)
            return bool(get_model_lifecycle_manager().pinned_or_in_use(
                self._lifecycle_name()))
        except Exception:
            logger.exception(f"VRAM eviction: could not read whether "
                             f"{self.tool_name} is in use; it may be stopped")
            return False

    def _note_device(self, result: Dict[str, Any]) -> None:
        """For a voice: tell the lifecycle, once per start, the device its
        reply names, as whisper_tool tells its own load (notify_loaded); and
        on every reply that it was used, as phonetic_tool marks its own.
        Its record (ModelState.device) is the one place holds(), the
        pressure phases and the dashboard read where it sits.

        The same for a runtime tool whose model this worker holds
        (_runtime_tool_row: Whisper).  Its worker process leaves bookings
        and records to the parent (whisper_tool._in_stt_worker), and its
        start comes from its own tool, never through a load, so nothing
        told the lifecycle of it: build #40 had no record of Whisper across
        14 worker starts, and the chat model's step down made for it reads
        a missing record as "still holding" (review of fad2c4f8e, #393).

        Any other tool: its own load registers it, and nothing is told here."""
        from integrations.channels.media.tts_router import ENGINE_REGISTRY
        said = result.get('device') if isinstance(result, dict) else None
        worker = self._worker
        try:
            if self.tool_name in ENGINE_REGISTRY:
                row = ('tts', self.tool_name)
            else:
                row = self._runtime_tool_row()
                if row is None:
                    return
            if said and worker is not None and self._device_told_for is not worker:
                self._device_told_for = worker
                from integrations.service_tools.model_orchestrator import (
                    get_orchestrator)
                # The reply's own word ('cuda', 'cpu'): notify_loaded is the
                # one place it is read as the catalog's 'gpu'.
                get_orchestrator().notify_loaded(*row, device=said)
            from integrations.service_tools.model_lifecycle import (
                get_model_lifecycle_manager)
            get_model_lifecycle_manager().notify_access(self._lifecycle_name())
        except Exception:
            # The reply stands; only the lifecycle's record of it is missing.
            logger.exception(f"{self.tool_name}: the lifecycle was not told of "
                             f"this reply")

    def _runtime_tool_row(self) -> Optional[tuple]:
        """What notify_loaded is told for a runtime tool whose model this
        worker holds: (its model type, the catalog row that books the key
        this worker books).  None for a tool the runtime tool table does not
        list, or one with no such row.  Both come from tables that exist:
        the type as the lifecycle reads it for a runtime tool
        (_tool_model_type), the row from the orchestrator's row-to-key map,
        read the other way round from whisper_tool._vram_key_for_size.  Its
        first match is the faster-whisper row, the engine the worker runs."""
        from integrations.service_tools.runtime_manager import TOOL_CONFIGS
        if self.tool_name not in TOOL_CONFIGS:
            return None
        from integrations.service_tools.model_lifecycle import _tool_model_type
        from integrations.service_tools.model_orchestrator import ModelOrchestrator
        for catalog_id, key in ModelOrchestrator._CATALOG_TO_VRAM_KEY.items():
            if key == self.vram_budget:
                return _tool_model_type(self.tool_name), catalog_id
        return None

    # ── Internals ─────────────────────────────────────────────────

    def _get_or_start(self) -> GPUWorker:
        """Lazy singleton: start the worker on first call or after a crash.

        Spawns the centralized dispatcher (`gpu_worker` module) with the
        target tool module (+ optional variant) as CLI args. Tool modules
        do NOT need their own `if __name__ == '__main__':` blocks — the
        dispatcher imports them and picks up `_load` / `_synthesize`.

        Also moves a running worker onto the GPU: one started off the GPU
        while run_mode now says 'gpu' (whisper_tool._stt_call sets it when
        room returns, #333).  The GPU worker starts while the running one
        still answers and takes its place only once it is READY; a move whose
        start fails keeps the running worker.
        """
        spawned = False
        moving = False
        move_key = f'{self.tool_name}:move'
        with self._lock:
            # A start that died while loading, with no call waiting on it,
            # ends its hold here, before anything is started in its place.
            self._end_start_hold_unless_loading()
            live = self._worker
            if live is not None and live.is_starting():
                # The last call timed out on a cold start that is still
                # loading.  Wait on it -- a second GPUWorker would orphan
                # this process and start a new import from zero.
                try:
                    self._start_worker(live)
                finally:
                    self._end_start_hold_unless_loading()
                # It is READY now (a start still loading raises): a new
                # process, as far as observers are concerned -- the call that
                # spawned it timed out and told them nothing.
                spawned = True
            elif (self.run_mode == 'gpu' and live is not None and live.is_alive()
                    and (getattr(live, 'env', None) or {}).get(
                        'CUDA_VISIBLE_DEVICES') == NO_GPU):
                # Its start hid the GPU from it (the env below), and its
                # owner now says 'gpu'.  Decided here, under the lock that
                # owns the worker, so two requests in flight restart it once.
                # A move that failed before is held first: one whose cause
                # passes waits out its back-off, any other is not tried again
                # until the app restarts.  Asked before the booking, so
                # nothing is booked while a hold is on.
                # Then booked: the owner's reading of the card can be two
                # minutes old, and another model may have taken the room
                # since.  A refused booking keeps the running worker and
                # frees nothing, so no other model is pushed out for it.
                held = (self._no_more_moves is not None
                        or self._start_backoff.seconds_left(move_key) > 0)
                if held or not self._allocate_vram():
                    self.run_mode = 'cpu'
                else:
                    moving = True
            if moving or self._worker is None or not self._worker.is_alive():
                # A worker the orchestrator put off the GPU (run_mode) books
                # no VRAM, stops no other worker, and its child sees no GPU
                # (design 1125 H2).
                on_gpu = self.run_mode in (None, 'gpu')
                # A move above is booked already and takes only that room:
                # it books nothing twice and stops no other worker.
                # Allocate VRAM INSIDE the lock so concurrent call()
                # invocations don't double-count. T138 fix (c).
                # If allocate() returns False (GPU full), try evicting
                # LRU workers first, then retry. If still False after
                # eviction, the spawn will proceed but on CPU fallback
                # path (subprocess self-detects VRAM at _load time).
                allocated = self._allocate_vram() if on_gpu and not moving else True

                # Cross-worker VRAM eviction: if our budget won't fit
                # in current free VRAM, stop LRU other workers to make
                # room BEFORE spawning. Prevents a predictable OOM in
                # the new subprocess while older idle workers hold
                # memory they're not actively using.
                if on_gpu and not moving:
                    self._ensure_vram_headroom()

                # Retry allocate after eviction so the budget is tracked.
                if not allocated:
                    self._allocate_vram()

                cli_args = [self.tool_module]
                if self.variant:
                    cli_args.append(self.variant)
                # Resolve the spawn interpreter at start time, not at
                # ToolWorker.__init__ time: the per-backend venv is
                # typically created lazily on first install, AFTER the
                # ToolWorker singleton has been constructed.  Order:
                #   1. Explicit self.python_exe (test override / caller-set)
                #   2. Per-backend venv at <data>/venvs/<tool_name>/  ← venv-installed deps
                #   3. GPUWorker default = _resolve_python_exe() (python-embed)
                spawn_python = (
                    self.python_exe
                    or _resolve_backend_venv_python(self.tool_name)
                )
                # The tool's own variables; a worker put off the GPU sees no GPU.
                env = dict(self.env)
                if not on_gpu:
                    env['CUDA_VISIBLE_DEVICES'] = NO_GPU
                started = GPUWorker(
                    name=self.tool_name,
                    module=self._DISPATCHER,
                    startup_timeout=self.startup_timeout,
                    request_timeout=self.request_timeout,
                    python_exe=spawn_python,
                    args=cli_args,
                    env=env or None,
                )
                # A start takes the slot before it runs, as it always has.  A
                # move takes it only once READY: until then is_alive() reads
                # the running worker, so a request in the gap decides nothing
                # again, neither the size nor the booked key (rv_333c M1).
                if not moving:
                    self._worker = started
                # Its booking is held while it starts, so a placement asked
                # meanwhile does not take the room it is about to fill (#305).
                # The hold ends with the start (_end_start_hold_unless_loading):
                # in the finally below when it is READY or failed, and later
                # for a cold start that timed out still loading.
                from integrations.service_tools.vram_manager import get_vram_manager
                if get_vram_manager().start_began(self.vram_budget):
                    self._start_hold = started
                try:
                    if moving:
                        started.start()
                    else:
                        # A cold start that times out while still loading
                        # stays for the next call; _start_worker arms its
                        # give-up timer.  A move never does: it takes the
                        # slot only once READY, and a move that fails to
                        # start is stopped below.
                        self._start_worker(started)
                except (WorkerError, OSError) as e:
                    if not moving:
                        raise
                    # The move did not start, and the running worker never
                    # stopped: it answers this request, so the person is still
                    # heard.  What half-started is stopped and the booking is
                    # given back.  OSError is a Popen that failed (Windows'
                    # commit limit, error 1455), which is not a WorkerError.
                    try:
                        started.stop()
                    except Exception:
                        logger.exception("_get_or_start: swallowed Exception")
                    self._release_vram()
                    self.run_mode = 'cpu'
                    cause = _start_cause(e)
                    # The cold start's classifier.  The move's back-off has its
                    # own key, so call()'s held-back gate, which reads the
                    # tool's key, never holds a healthy running worker back.
                    if _passing_start_failure(e):
                        self._start_backoff.record_failure(move_key)
                        logger.warning(
                            f"{self.tool_name}: the move to the GPU did not "
                            f"start ({cause}); the worker stays on the CPU and "
                            f"the move is tried again in "
                            f"{self._start_backoff.seconds_left(move_key):.0f} s")
                    else:
                        self._no_more_moves = cause
                        logger.warning(
                            f"{self.tool_name}: the move to the GPU did not "
                            f"start ({cause}); the worker stays on the CPU, and "
                            f"no move is tried again until the app restarts")
                else:
                    if moving:
                        self._worker = started
                        logger.info(f"{self.tool_name}: room on the GPU again; "
                                    f"the worker moves there from the CPU")
                        # Its stop waits for the request in flight: GPUWorker's
                        # call holds the same lock for the whole request.
                        try:
                            live.stop()
                        except Exception:
                            logger.exception("_get_or_start: swallowed Exception")
                        # Cleared, so a later failed move waits the first span
                        # again and not a doubled one.
                        self._start_backoff.record_success(move_key)
                    spawned = True
                finally:
                    self._end_start_hold_unless_loading()
            worker = self._worker
        if spawned:
            # Fire observer event OUTSIDE the lock so callbacks can
            # safely call back into this ToolWorker without deadlocking.
            self._notify('spawned')
        return worker

    def _end_start_hold(self) -> None:
        """End the room vram_manager holds for this tool's start
        (start_ended), once."""
        if self._start_hold is None:
            return
        self._start_hold = None
        from integrations.service_tools.vram_manager import get_vram_manager
        get_vram_manager().start_ended(self.vram_budget)

    def _end_start_hold_unless_loading(self) -> None:
        """End the hold unless its start is still loading: it is READY, it
        failed, or its process died since."""
        if self._start_hold is not None and not self._start_hold.is_starting():
            self._end_start_hold()

    def _start_worker(self, worker: GPUWorker) -> None:
        """``worker.start()``, under our lock.  A start that timed out on a
        cold load that is still running leaves the process loading for the
        next call (GPUWorker.start); if no call comes, nothing else would
        stop it: _on_idle stops only live workers, and the give-up check runs
        only inside a later start.  So that case arms a timer that stops it
        at its give-up time and frees its VRAM (review of #141, 29 Nov: a
        TTS engine tried once kept its VRAM until Quit)."""
        try:
            worker.start()
        except WorkerTimeout:
            if worker.is_starting():
                self._arm_start_give_up(worker)
            raise
        self._cancel_start_give_up()

    def _arm_start_give_up(self, worker: GPUWorker) -> None:
        self._cancel_start_give_up()
        timer = threading.Timer(worker.startup_give_up_left(),
                                self._give_up_start, args=(worker,))
        timer.daemon = True
        self._give_up_timer = timer
        timer.start()

    def _cancel_start_give_up(self) -> None:
        if self._give_up_timer is not None:
            self._give_up_timer.cancel()
            self._give_up_timer = None

    def _give_up_start(self, worker: GPUWorker) -> None:
        """The give-up time of a start nobody has waited on since it timed
        out: stop it if it is still loading.  Inside the lock, like _on_idle,
        so a call that took the worker in the meantime keeps it."""
        became_ready = False
        with self._lock:
            # Forget the timer only if it is this one (a Timer is the thread
            # its function runs on): a later call may have armed a newer one,
            # which stop() must still be able to cancel.
            if self._give_up_timer is threading.current_thread():
                self._give_up_timer = None
            if self._worker is not worker or not worker.is_starting():
                self._end_start_hold_unless_loading()
                return
            became_ready = worker.poll_ready()
            self._end_start_hold_unless_loading()
        if became_ready:
            # It finished loading with no call since: it is now an idle
            # worker like any other, under the idle timer, and a new process
            # observers have not heard of (the start that spawned it timed out).
            self._touch_idle()
            self._notify('spawned')
            return
        with self._lock:
            if self._worker is not worker or not worker.is_starting():
                self._end_start_hold_unless_loading()
                return
            logger.warning(
                f"{self.tool_name}: still loading at its give-up time "
                f"({worker.startup_timeout * worker.STARTUP_GIVE_UP_FACTOR:.0f}s) "
                f"with no call waiting on it; stopping it to free its memory")
            try:
                worker.stop(timeout=2.0)
            except Exception:
                logger.exception("_give_up_start: swallowed Exception")
            self._worker = None
            self._end_start_hold()
            self._release_vram()

    def _ensure_vram_headroom(self) -> None:
        """Evict LRU workers if VRAM is too tight for this tool to fit.

        Looks up this tool's declared VRAM budget from vram_manager.
        If current free VRAM is below that budget, calls try_free_vram
        to stop other workers (oldest-idle first). Silent no-op when
        the tool has no registered budget or vram_manager is unavailable.
        """
        try:
            from integrations.service_tools.vram_manager import (
                vram_manager, VRAM_BUDGETS,
            )
        except ImportError:
            return
        budget = VRAM_BUDGETS.get(self.vram_budget)
        if not budget:
            return
        _min_vram, model_gb = budget
        free_gb = vram_manager.get_free_vram()
        if free_gb >= model_gb:
            return
        try_free_vram(needed_gb=model_gb, exclude_tool=self.tool_name)

    def _get_output_dir(self) -> Path:
        # HEVOLVE_MODEL_DIR is resolved by model_storage.get_base_dir(),
        # the single authority for the model-storage root, so a worker's
        # output/ and its weights can never land on different drives.
        from integrations.service_tools.model_storage import get_base_dir
        d = get_base_dir() / self.output_subdir
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _allocate_vram(self) -> bool:
        """Attempt to reserve VRAM. Returns True on success, False if
        the allocation was refused (caller may fall back to CPU).

        This honors the vram_manager.allocate contract: False means
        'won't fit', not 'error'. Exceptions during import/allocation
        are treated as 'unknown state -> allow', matching prior
        default-allow behavior while still surfacing real refusals.
        """
        try:
            from integrations.service_tools.vram_manager import get_vram_manager
            return bool(get_vram_manager().allocate(self.vram_budget))
        except ImportError:
            return True
        except Exception:
            return True

    def _release_vram(self) -> None:
        try:
            from integrations.service_tools.vram_manager import get_vram_manager
            get_vram_manager().release(self.vram_budget)
        except (ImportError, Exception):
            logger.exception("_release_vram: swallowed ImportError, Exception")


# ═══════════════════════════════════════════════════════════════════
# Centralized worker entry point
# ═══════════════════════════════════════════════════════════════════
#
# ONE `if __name__ == '__main__':` block for ALL GPU workers. When the
# parent spawns `python -m integrations.service_tools.gpu_worker
# <tool_module> [variant]`, this dispatcher:
#
#   1. Dynamically imports the tool module.
#   2. Picks the right load/handle callbacks via convention:
#        - no variant      → module._load,  module._synthesize
#        - variant='turbo' → module._load_turbo, module._synthesize_turbo
#        - variant='<v>'   → module._load_<v>,   module._synthesize_<v>
#      (Fallback: if the variant-specific name doesn't exist, use the
#       plain _load / _synthesize.)
#   3. Calls run_worker(...) — the infinite request loop.
#
# Tool modules do NOT need their own `if __name__ == '__main__':` block.
# They just define `_load` and `_synthesize` (plus variants if needed).
# This keeps the "entry point" concern in exactly one place.

def _dispatch_and_run(tool_module_name: str, variant: Optional[str] = None) -> None:
    """Import a tool module and run its worker loop.

    Picks `_load_<variant>` + `_synthesize_<variant>` when variant is
    set, else `_load` + `_synthesize`. Worker name is the module's
    last segment plus the variant suffix.
    """
    import importlib

    try:
        mod = importlib.import_module(tool_module_name)
    except Exception as e:
        # Log to stderr and exit non-zero so parent sees WorkerCrash
        print(f'[gpu_worker] import failed for {tool_module_name}: {e}', file=sys.stderr)
        sys.exit(2)

    suffix = f'_{variant}' if variant else ''
    load_name = f'_load{suffix}'
    handle_name = f'_synthesize{suffix}'

    load = getattr(mod, load_name, None) or getattr(mod, '_load', None)
    handle = getattr(mod, handle_name, None) or getattr(mod, '_synthesize', None)

    if load is None or handle is None:
        missing = []
        if load is None:
            missing.append(load_name if variant else '_load')
        if handle is None:
            missing.append(handle_name if variant else '_synthesize')
        print(
            f'[gpu_worker] {tool_module_name} missing callbacks: {missing}',
            file=sys.stderr,
        )
        sys.exit(2)

    base_name = tool_module_name.rsplit('.', 1)[-1]
    worker_name = f'{base_name}{suffix}' if variant else base_name
    run_worker(name=worker_name, load=load, handle=handle)


# ── #58 Scope-2: reflection dispatch via catalog id ────────────────
#
# The Python-tool path (above) covers every code-shipped engine —
# each *_tool.py defines `_load[_<variant>]` + `_synthesize[_<variant>]`
# by convention.  Adding a NEW engine that fits a homogeneous load+
# synth API used to require writing a whole new *_tool.py just to wrap
# the import + method call.  This was friction for engines whose synth
# API is reflection-friendly (Kokoro, Pocket-TTS, etc.).
#
# Reflection path: a catalog entry with no `tool_module` but the full
# 5-field contract (`import_path`, `init_args`, `synth_method`,
# `params_map`, `output_format`) is dispatchable via the catalog
# alone.  The 5-field contract lives in `tts_router._REFLECTION_FIELDS`
# and the canonical output formats in `tts_router._OUTPUT_FORMATS`.
# Validation fires at catalog-ingest (single source of truth in
# `tts_router._validate_engine_caps`); the dispatcher trusts what
# made it past the gate.

def _normalize_to_wav_file(
    raw: Any,
    output_format: str,
    output_path: str,
    sample_rate: int = 24000,
) -> tuple:
    """Normalize a reflection-dispatched engine's raw output to a WAV
    file on disk.  Returns ``(output_path, duration_seconds)``.

    Canonical ``output_format`` values mirror
    ``tts_router._OUTPUT_FORMATS``:

    * ``'wav_bytes'`` — bytes object holding a WAV byte stream;
      written verbatim.
    * ``'numpy_24k'`` — 1-D float32 numpy array @ 24 kHz mono;
      written via scipy.io.wavfile at 24000 Hz regardless of the
      caller's ``sample_rate`` arg (the contract pins the rate).
    * ``'file_path'`` — str path the engine already wrote to;
      copied to ``output_path`` if different.
    * ``'bytesio'`` — io.BytesIO containing wav bytes; written
      verbatim.

    Raises TypeError on shape mismatch (engine declared one format
    but returned another) and ValueError on unknown ``output_format``
    so the caller can surface a precise wire error rather than a
    silent miswrite.
    """
    import shutil

    if output_format == 'wav_bytes':
        if not isinstance(raw, (bytes, bytearray)):
            raise TypeError(
                f"output_format='wav_bytes' but raw is "
                f"{type(raw).__name__}"
            )
        with open(output_path, 'wb') as fh:
            fh.write(raw)
    elif output_format == 'bytesio':
        import io as _io
        if not isinstance(raw, _io.BytesIO):
            raise TypeError(
                f"output_format='bytesio' but raw is "
                f"{type(raw).__name__}"
            )
        with open(output_path, 'wb') as fh:
            fh.write(raw.getvalue())
    elif output_format == 'file_path':
        if not isinstance(raw, str) or not raw:
            raise TypeError(
                f"output_format='file_path' but raw is "
                f"{type(raw).__name__!r}"
            )
        if raw != output_path:
            shutil.copyfile(raw, output_path)
    elif output_format == 'numpy_24k':
        try:
            import scipy.io.wavfile  # type: ignore
        except ImportError as e:
            raise RuntimeError(
                f"output_format='numpy_24k' requires scipy: {e}"
            )
        if not hasattr(raw, 'dtype'):
            raise TypeError(
                f"output_format='numpy_24k' but raw is "
                f"{type(raw).__name__}"
            )
        # Pin to 24 kHz per contract; cast to float32 (canonical type).
        scipy.io.wavfile.write(output_path, 24000, raw.astype('float32'))
    else:
        raise ValueError(
            f"unknown output_format {output_format!r}; canonical set is "
            f"wav_bytes / numpy_24k / file_path / bytesio"
        )

    # Duration: try wave header (PCM only — stdlib's wave module
    # rejects float WAV with `wave.Error: unknown format: 3`).  scipy
    # writes float32 for numpy_24k, so fall back to scipy.io.wavfile
    # for that format.  Either path lands on a real number; only when
    # both fail does duration default to 0.0.
    duration = 0.0
    try:
        import wave
        with wave.open(output_path, 'rb') as wf:
            n_frames = wf.getnframes()
            sr = wf.getframerate()
            duration = n_frames / sr if sr > 0 else 0.0
    except Exception:
        try:
            import scipy.io.wavfile  # type: ignore
            sr, data = scipy.io.wavfile.read(output_path)
            duration = len(data) / sr if sr > 0 else 0.0
        except Exception:
            duration = 0.0

    return output_path, duration


def _build_reflection_callbacks(
    catalog_id: str,
    entry_capabilities: Dict[str, Any],
    output_dir: Optional[str] = None,
) -> tuple:
    """Build ``(load, handle)`` callbacks for a reflection-only catalog
    entry.  No on-disk *_tool.py needed.

    Validation runs against `tts_router._validate_engine_caps` first;
    raises RuntimeError on any contract violation so the caller can
    exit cleanly via the shared error path (printing to stderr +
    sys.exit(2) — same shape as `_dispatch_and_run`'s missing-callbacks
    path).

    The 5-field contract:

    * ``import_path``    — ``'pkg.module:ClassName'``
    * ``init_args``      — ``{}`` kwargs for ``ClassName(**init_args)``
    * ``synth_method``   — instance method name on the loaded model
    * ``params_map``     — ``{payload_key → method_kwarg}`` translation
    * ``output_format``  — one of `tts_router._OUTPUT_FORMATS`

    The handler accepts the same wire payload existing TTS workers do —
    ``request['text']`` is required; optional ``output_path``,
    ``sample_rate``, plus any keys named in ``params_map``.  Returns
    the same shape (``{path, duration, sample_rate, engine}``) so any
    caller routing through the reflection path is wire-compatible with
    the on-disk *_tool.py path.
    """
    from integrations.channels.media.tts_router import _validate_engine_caps
    err = _validate_engine_caps(entry_capabilities)
    if err is not None:
        raise RuntimeError(f'catalog entry {catalog_id!r}: {err}')

    import_path = entry_capabilities['import_path']
    init_args = entry_capabilities.get('init_args') or {}
    synth_method = entry_capabilities['synth_method']
    params_map = entry_capabilities.get('params_map') or {}
    output_format = entry_capabilities['output_format']

    if ':' not in import_path:
        raise RuntimeError(
            f"catalog entry {catalog_id!r}: import_path must be "
            f"'pkg.module:ClassName', got {import_path!r}"
        )
    mod_name, cls_name = import_path.split(':', 1)

    # Output dir resolution — mirrors pocket_tts_tool's fallback shape.
    if output_dir is None:
        try:
            from core.platform_paths import get_data_dir  # type: ignore
            output_dir = os.path.join(
                get_data_dir(), 'tts_outputs', 'reflection'
            )
        except Exception:
            output_dir = os.path.join(
                os.path.expanduser('~'), '.hevolve', 'models',
                'reflection_outputs',
            )
    try:
        os.makedirs(output_dir, exist_ok=True)
    except OSError:
        # ENOSPC / read-only home — fall back to tempdir so the worker
        # can still respond (a synth that can't write its WAV will fail
        # later with a clearer ENOSPC error than os.makedirs would).
        import tempfile as _tempfile
        output_dir = _tempfile.gettempdir()

    def _load_reflection() -> Any:
        import importlib
        mod = importlib.import_module(mod_name)
        cls = getattr(mod, cls_name, None)
        if cls is None:
            raise RuntimeError(
                f'catalog entry {catalog_id!r}: class {cls_name!r} not '
                f'found in module {mod_name!r}'
            )
        return cls(**init_args)

    def _handle_reflection(model: Any, request: Dict[str, Any]) -> Dict[str, Any]:
        text = request.get('text', '')
        if not text or not isinstance(text, str):
            return {'error': 'text is required'}

        # Translate request → method kwargs via params_map.  Keys NOT
        # named in params_map are ignored (engines opt into what they
        # see).  Plus 'text' under whatever name the engine declared.
        kwargs: Dict[str, Any] = {}
        for payload_key, method_arg in params_map.items():
            if payload_key in request:
                kwargs[method_arg] = request[payload_key]
        # If the engine didn't declare 'text' in params_map, default to
        # passing it as 'text' — most reflection-friendly engines name
        # the arg that exact way.
        if 'text' not in params_map:
            kwargs.setdefault('text', text)

        method = getattr(model, synth_method, None)
        if method is None or not callable(method):
            return {'error': f'method {synth_method!r} not found on model'}

        # Output path: respect request override; else hash-derived under
        # the resolved output_dir.
        out_path = request.get('output_path')
        if not out_path:
            import hashlib as _h
            digest = _h.md5(
                f"{text[:50]}:{catalog_id}".encode()
            ).hexdigest()[:12]
            out_path = os.path.join(
                output_dir, f'{catalog_id}_{digest}.wav'
            )

        try:
            raw = method(**kwargs)
            path, duration = _normalize_to_wav_file(
                raw, output_format, out_path,
                sample_rate=request.get('sample_rate', 24000),
            )
        except Exception as e:
            import traceback as _tb
            return {
                'error': f'{type(e).__name__}: {e}',
                'traceback': _tb.format_exc()[-2000:],
            }

        return {
            'path': path,
            'duration': round(duration, 3),
            'sample_rate': request.get('sample_rate', 24000),
            'engine': f'reflection:{catalog_id}',
        }

    return _load_reflection, _handle_reflection


def _dispatch_catalog_id(catalog_id: str) -> None:
    """Run a worker loop for a reflection-only catalog entry.

    Spawned by the parent process via:
        python -m integrations.service_tools.gpu_worker --catalog-id <id>

    Exit codes mirror `_dispatch_and_run`:
      2 — diagnostic on stderr (catalog unreachable, entry not found,
          validation failed); parent sees WorkerCrash on next call.
    """
    try:
        from integrations.service_tools.model_catalog import get_catalog
    except Exception as e:
        print(
            f'[gpu_worker] cannot import model_catalog: {e}',
            file=sys.stderr,
        )
        sys.exit(2)

    try:
        catalog = get_catalog()
        entry = catalog.get(catalog_id)
    except Exception as e:
        print(
            f'[gpu_worker] catalog load failed for {catalog_id!r}: {e}',
            file=sys.stderr,
        )
        sys.exit(2)

    if entry is None:
        print(
            f'[gpu_worker] catalog has no entry {catalog_id!r}',
            file=sys.stderr,
        )
        sys.exit(2)

    try:
        load, handle = _build_reflection_callbacks(
            catalog_id, entry.capabilities or {},
        )
    except RuntimeError as e:
        print(f'[gpu_worker] {e}', file=sys.stderr)
        sys.exit(2)

    run_worker(name=f'reflection.{catalog_id}', load=load, handle=handle)


if __name__ == '__main__':
    # Usage:
    #   python -m integrations.service_tools.gpu_worker <module> [variant]
    #   python -m integrations.service_tools.gpu_worker --catalog-id <id>
    if len(sys.argv) >= 3 and sys.argv[1] == '--catalog-id':
        _dispatch_catalog_id(sys.argv[2])
    elif len(sys.argv) >= 2 and not sys.argv[1].startswith('--'):
        _tool_module = sys.argv[1]
        _variant = sys.argv[2] if len(sys.argv) > 2 else None
        _dispatch_and_run(_tool_module, _variant)
    else:
        print(
            'usage: python -m integrations.service_tools.gpu_worker '
            '<tool.module.path> [variant]\n'
            '   or: python -m integrations.service_tools.gpu_worker '
            '--catalog-id <id>',
            file=sys.stderr,
        )
        sys.exit(2)
