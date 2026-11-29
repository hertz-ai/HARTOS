"""
STT tool — in-process speech-to-text.

Engine priority (first available wins):
  1. faster-whisper (CTranslate2) — preferred, 4x faster than openai-whisper,
     multilingual, GPU+CPU, auto-downloads models from HuggingFace.
  2. sherpa-onnx — lightweight ONNX alternative, no PyTorch dependency.
  3. openai-whisper — legacy fallback (requires PyTorch).

Model selection by hardware (via select_whisper_model):
  - CPU, low RAM  → tiny / moonshine-tiny (English, fastest)
  - CPU, 4-8GB    → base / whisper-tiny (multilingual)
  - GPU, 2-5GB    → small (multilingual)
  - GPU, 5-10GB   → medium (multilingual)
  - GPU, 10+GB    → large-v3 (multilingual, best accuracy)

Models downloaded lazily on first use to ~/.hevolve/models/stt/
100% local, zero cloud costs — Nunba is forever free.
"""

import array
import json
import logging
import math
import os
import re
import shutil
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import wave
from collections import deque
from pathlib import Path
from typing import Optional

from .registry import ServiceToolInfo, service_tool_registry

logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════════
# Model registry — sherpa-onnx model configurations
# ═══════════════════════════════════════════════════════════════

_SHERPA_MODEL_BASE = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models"
)

_SHERPA_MODELS = {
    "moonshine-tiny": {
        "type": "moonshine",
        "archive": "sherpa-onnx-moonshine-tiny-en-int8.tar.bz2",
        "dir": "sherpa-onnx-moonshine-tiny-en-int8",
        "files": {
            "preprocessor": "preprocess.onnx",
            "encoder": "encode.int8.onnx",
            "uncached_decoder": "uncached_decode.int8.onnx",
            "cached_decoder": "cached_decode.int8.onnx",
            "tokens": "tokens.txt",
        },
        "multilingual": False,
    },
    "moonshine-base": {
        "type": "moonshine",
        "archive": "sherpa-onnx-moonshine-base-en-int8.tar.bz2",
        "dir": "sherpa-onnx-moonshine-base-en-int8",
        "files": {
            "preprocessor": "preprocess.onnx",
            "encoder": "encode.int8.onnx",
            "uncached_decoder": "uncached_decode.int8.onnx",
            "cached_decoder": "cached_decode.int8.onnx",
            "tokens": "tokens.txt",
        },
        "multilingual": False,
    },
    "whisper-tiny": {
        "type": "whisper",
        "archive": "sherpa-onnx-whisper-tiny.tar.bz2",
        "dir": "sherpa-onnx-whisper-tiny",
        "files": {
            "encoder": "tiny-encoder.int8.onnx",
            "decoder": "tiny-decoder.int8.onnx",
            "tokens": "tiny-tokens.txt",
        },
        "multilingual": True,
    },
    "whisper-base": {
        "type": "whisper",
        "archive": "sherpa-onnx-whisper-base.tar.bz2",
        "dir": "sherpa-onnx-whisper-base",
        "files": {
            "encoder": "base-encoder.int8.onnx",
            "decoder": "base-decoder.int8.onnx",
            "tokens": "base-tokens.txt",
        },
        "multilingual": True,
    },
    "whisper-small": {
        "type": "whisper",
        "archive": "sherpa-onnx-whisper-small.tar.bz2",
        "dir": "sherpa-onnx-whisper-small",
        "files": {
            "encoder": "small-encoder.int8.onnx",
            "decoder": "small-decoder.int8.onnx",
            "tokens": "small-tokens.txt",
        },
        "multilingual": True,
    },
    "whisper-medium": {
        "type": "whisper",
        "archive": "sherpa-onnx-whisper-medium.tar.bz2",
        "dir": "sherpa-onnx-whisper-medium",
        "files": {
            "encoder": "medium-encoder.int8.onnx",
            "decoder": "medium-decoder.int8.onnx",
            "tokens": "medium-tokens.txt",
        },
        "multilingual": True,
    },
}

# ═══════════════════════════════════════════════════════════════
# Cached recognizers (avoid reloading on every call)
# ═══════════════════════════════════════════════════════════════

# Import names of every STT engine this module can actually drive, in
# preference order. ONE source of truth: the startup availability gate reads
# this, and a drift guard pins it against the loaders defined below, so the gate
# can never again declare STT dead while an implemented engine is installed.
#
# WHY THIS EXISTS (2026-08-10): the gate probed only 'sherpa_onnx' and 'whisper'
# and never 'faster_whisper' — which IS bundled and IS a first-class engine here
# (see _get_faster_whisper_model). So it logged "STT engine NOT installed ...
# EVERY transcribe returns ''" on every boot regardless of truth, and even
# prescribed adding onnxruntime, which was already installed. Successive
# sessions chased that message into the environment (torn ctranslate2, torn
# numpy, torn torch) while the message was never contingent on any of it.
STT_ENGINE_IMPORTS = ('sherpa_onnx', 'faster_whisper', 'whisper')

_sherpa_recognizer = None
_sherpa_model_name = None

# Legacy openai-whisper fallback
_whisper_model = None
_whisper_model_name = None

# faster-whisper (CTranslate2) — preferred engine.  The cache is keyed by the
# REQUESTED size; device and loaded size say what actually sits behind it
# (a cuda failure serves the CPU rung under the requested key).
_faster_whisper_model = None
_faster_whisper_model_size = None
_faster_whisper_model_device = None
_faster_whisper_model_loaded_size = None
# Why cuda is off for the rest of this process, or None while it is untried
# or working.  Set by a cuda LOAD that raised and by a cuda DECODE that raised
# (ctranslate2 resolves cuBLAS lazily, at the first encode, so a model can
# load on cuda and still be unable to decode there).
_faster_whisper_cuda_error: Optional[str] = None

# Backoff + circuit-breaker for the model-load retry storm.
# Symptom #10 (Stage-A, 2026-04-16): frozen_debug.log showed ~2Hz
# 'faster-whisper transcription failed: HF_HUB_OFFLINE' spam because
# every realtime transcribe call re-hit the network. Now:
#   - backoff: 1s -> 2s -> 4s -> ... capped at 300s
#   - breaker: after 5 consecutive model-load failures, OPEN for 300s
# The backoff is KEYED by model_size so changing size resets the timer.
# The breaker is a process-wide single instance (one faster-whisper
# model at a time in this module).
try:
    from core.circuit_breaker import CircuitBreaker, PeerBackoff
    _whisper_load_backoff = PeerBackoff(initial=1.0, maximum=300.0)
    _whisper_load_breaker = CircuitBreaker(
        name='faster_whisper_load', threshold=5, cooldown=300.0,
    )
except ImportError:  # dev tree without HARTOS core — defense-in-depth
    _whisper_load_backoff = None
    _whisper_load_breaker = None

# Track the last user-visible error so /api/admin/stt/status can
# surface it instead of the UI silently limping along. This is the
# 'visible error to the user' half of the symptom #10 mandate.
_whisper_last_error: Optional[str] = None


def get_whisper_last_error() -> Optional[str]:
    """Return the most recent faster-whisper failure reason, or None.

    Exposed so the admin/status UI can show a concrete error to the
    user instead of letting the retry storm accumulate silently in
    the log. Cleared on the next successful load or transcribe.
    """
    return _whisper_last_error


def _record_whisper_failure(reason: str) -> None:
    """Record a whisper failure across backoff + breaker + last-error."""
    global _whisper_last_error
    _whisper_last_error = reason
    if _whisper_load_breaker is not None:
        _whisper_load_breaker.record_failure()
    if _whisper_load_backoff is not None:
        _whisper_load_backoff.record_failure('faster_whisper')


def _record_whisper_success() -> None:
    """Reset backoff + breaker + clear last-error on success."""
    global _whisper_last_error
    _whisper_last_error = None
    if _whisper_load_breaker is not None:
        _whisper_load_breaker.record_success()
    if _whisper_load_backoff is not None:
        _whisper_load_backoff.record_success('faster_whisper')


# ═══════════════════════════════════════════════════════════════
# faster-whisper (primary engine)
# ═══════════════════════════════════════════════════════════════

# The size faster-whisper loads when nothing better fits: the CPU rung of the
# module's ladder (CPU, 4-8 GB -> base), and the rung a failed CUDA load
# falls back to.
STT_CPU_MODEL_SIZE = 'base'


def faster_whisper_model_size() -> str:
    """The faster-whisper size to load on this box -- the ONE resolver.

    1. ``HEVOLVE_STT_MODEL_SIZE`` when set: the admin's explicit choice.
    2. Else the catalog's best faster-whisper entry for the current compute
       state (``ModelOrchestrator.select_best('stt')``, sherpa-onnx ids
       excluded so the answer is in this engine's namespace), mapped
       through ``_CATALOG_ID_TO_FASTER_WHISPER_SIZE``.  The catalog already
       encodes the ladder: medium/large are GPU-only and need their VRAM
       free after the main LLM's reserve, so a CPU box or a full GPU gets
       small/base from the same call.
    3. Else ``STT_CPU_MODEL_SIZE``.

    Two guards on the catalog's answer, both from measurements on the
    owner's RTX 3070 box (2026-09-16):
      - never below ``STT_CPU_MODEL_SIZE``: with the main LLM resident the
        catalog's budget is 0.00 GB (its 4.3 GB llm_main reserve is taken
        again although free VRAM already excludes the loaded LLM) and a
        zero-VRAM entry scores as a GPU fit, so it answers 'tiny' -- a
        downgrade from the 'base' every box ran until now;
      - an upgrade only when its model is already on disk: a size never
        fetched is downloaded inside the 180 s request window (#677).
        A size that is not on disk is fetched off the request path by the
        one background fetch, the catalog's pick and the floor alike, and
        the next worker life finds it.

    The floor is ``STT_MULTILINGUAL_MODEL_SIZE`` for every person, whatever
    language their profile stores (owner 2026-11-24: "transcription shd be
    language agnostic based on language spoken it used to work earlier
    regardless of which language i spoke").  The phones send speech with no
    language (auto-detect), and 'base' misdetected Tamil and English as
    jw/ko/ja/zh/hi/ne on the owner's desktop (server.log 11-22..11-24).  When
    the floor is not on disk, _download_in_background fetches it off the
    request path and this worker life stays on 'base'; the next worker life
    (idle-out or restart) finds it on disk.  This replaces the 11-20 rule
    that gave the floor only to a person stored as non-English.

    Until 2026-09-16 the size was this env's default 'base' and nothing in
    either repo ever set the env (the comment beside it named an admin UI
    producer that was never written).  The parent resolves this once per
    worker life (``_stt_call``); a per-request re-resolve would reload -- or
    download -- a different size every time free VRAM moved.
    """
    override = (os.environ.get('HEVOLVE_STT_MODEL_SIZE') or '').strip()
    if override:
        return override
    entry = _catalog_stt_entry(exclude=list(_CATALOG_ID_TO_SHERPA))
    size = _CATALOG_ID_TO_FASTER_WHISPER_SIZE.get(getattr(entry, 'id', None))
    ladder = list(_CATALOG_ID_TO_FASTER_WHISPER_SIZE.values())   # tiny .. large-v3
    # Language-agnostic floor (owner 2026-11-24): every person gets at least
    # 'small', whatever language their profile stores.
    floor = STT_MULTILINGUAL_MODEL_SIZE
    if size is None or ladder.index(size) <= ladder.index(floor):
        size = floor
    if _faster_whisper_model_cached(size):
        return size
    if size != floor and _faster_whisper_model_cached(floor):
        # The catalog's bigger pick is not on disk, but the floor is.  The
        # pick is fetched off the request path, as the floor is below, so the
        # next worker life finds it: before 2026-11-29 this branch started no
        # fetch, and a node whose catalog picked a bigger size stayed on the
        # floor for good (the state _download_in_background exists to end).
        started = _download_in_background(f'faster-whisper:{size}')
        logger.info("STT: the catalog's pick '%s' is not on disk; this worker "
                    "stays on '%s'%s", size, floor,
                    "; fetching the pick in the background" if started
                    else " (the pick's fetch is running or waiting to retry)")
        return floor
    # The floor is fetched off the request path through the one background
    # fetch (#677: a size fetched inside the request window crashes the
    # worker); this worker stays on 'base', the next worker life finds the
    # floor on disk.
    _download_in_background(f'faster-whisper:{floor}')
    logger.info("STT: faster-whisper '%s' is not downloaded yet (fetching "
                "in the background); staying on '%s'", floor, STT_CPU_MODEL_SIZE)
    return STT_CPU_MODEL_SIZE


#: The floor for every person (owner 2026-11-24, language agnostic).
STT_MULTILINGUAL_MODEL_SIZE = 'small'


def _faster_whisper_model_cached(model_size: str) -> bool:
    """True when faster-whisper's repo for ``model_size`` is in the local
    HuggingFace cache (the same lookup WhisperModel resolves through).
    Pure huggingface_hub -- no ctranslate2 DLLs enter the parent process."""
    try:
        from huggingface_hub import try_to_load_from_cache
        hit = try_to_load_from_cache(f'Systran/faster-whisper-{model_size}', 'model.bin')
        return isinstance(hit, str)
    except Exception as e:
        logger.debug("_faster_whisper_model_cached(%s): %s", model_size, e)
        return False


def fetch_faster_whisper(model_size: str) -> bool:
    """Fetch the faster-whisper repo for ``model_size`` into the local
    HuggingFace cache and say whether it is there afterwards.

    The ONE fetch of these weights: the background fetch
    (_download_in_background) and the model page's download
    (Nunba STTLoader.download) both call it.  Until 2026-11-29 the model
    page's download installed the libraries and answered "complete" without
    fetching any weights: measured on the installed build, a download of
    stt-faster-whisper-large reported 100% in five seconds with only
    'base' and 'small' on disk.  The answer here is read back from the
    cache, never taken from the call returning.  huggingface_hub alone, so
    no ctranslate2 DLLs enter the calling process.  Raises what the fetch
    raises; the caller words the failure."""
    from huggingface_hub import snapshot_download
    snapshot_download(repo_id=f'Systran/faster-whisper-{model_size}')
    return _faster_whisper_model_cached(model_size)


def _vram_key_for_size(model_size: str) -> str:
    """The ``VRAM_BUDGETS`` key for a faster-whisper size, via the
    orchestrator's catalog-id -> budget-key map (no second table)."""
    from .model_orchestrator import ModelOrchestrator
    for catalog_id, size in _CATALOG_ID_TO_FASTER_WHISPER_SIZE.items():
        if size == model_size:
            return ModelOrchestrator._CATALOG_TO_VRAM_KEY.get(catalog_id, 'whisper_base')
    return 'whisper_base'


def _gpu_compute_type(offered) -> str:
    """The precision Whisper runs at on the GPU, out of what CTranslate2
    says this card can run (``get_supported_compute_types('cuda')``):
    int8_float16 where offered, then float16, then float32.

    It was float16 first.  Measured 2026-11-29 on an 8 GB card, Whisper
    small, the same 20 room clips, the app's decode settings: float16 added
    about 859 MiB and int8_float16 about 603 MiB, with the same 43 of 48
    words right and the same five wrong, clip for clip.  On that card, full
    but for about 1 GB, float16 ran into the paging range (median 3.1 s a
    clip) and int8_float16 stayed under it (0.3 s).  A card that offers no
    int8_float16 lands on float16 as before; nothing is asked of a card that
    it did not offer."""
    for kind in ('int8_float16', 'float16'):
        if kind in offered:
            return kind
    return 'float32'


def _get_faster_whisper_model(model_size: str = STT_CPU_MODEL_SIZE):
    """Lazy-load faster-whisper model (CTranslate2, auto-downloads from HuggingFace).

    Device selection:
      - NVIDIA GPU (CUDA): CTranslate2 uses its own CUDA runtime (not torch)
      - AMD GPU: CTranslate2 doesn't support ROCm/Vulkan -> CPU fallback
      - CPU: int8 quantization for speed

    Retry semantics (Symptom #10, 2026-04-16):
      - Backoff-gated: if the last load failed, refuses to retry until
        the exponential backoff window elapses.
      - Circuit-breaker-gated: after 5 consecutive failures, the
        breaker OPENS for 300s; calls raise RuntimeError instead of
        hitting the network on every streaming chunk.
      - Raises on refusal so the caller can log ONCE and skip the
        realtime path cleanly instead of absorbing the exception 2x
        per second.
    """
    global _faster_whisper_model, _faster_whisper_model_size
    global _faster_whisper_model_device, _faster_whisper_model_loaded_size
    global _faster_whisper_cuda_error
    # A model whose decode raised is dropped by _decode_on_faster_whisper,
    # so this cache can only hand out a model that has not failed.
    if _faster_whisper_model is not None and _faster_whisper_model_size == model_size:
        return _faster_whisper_model

    # Gate 1: circuit breaker. If OPEN, refuse without even importing.
    if _whisper_load_breaker is not None and _whisper_load_breaker.is_open():
        raise RuntimeError(
            f"faster-whisper circuit breaker OPEN (stats="
            f"{_whisper_load_breaker.get_stats()}, last_error="
            f"{_whisper_last_error!r})"
        )

    # Gate 2: exponential backoff keyed by model name. If recently
    # failed, refuse until the window elapses. Caller gets a clear
    # single log line per refusal, not 2Hz spam.
    if (_whisper_load_backoff is not None
            and _whisper_load_backoff.is_backed_off('faster_whisper')):
        raise RuntimeError(
            f"faster-whisper load is backed off (last_error="
            f"{_whisper_last_error!r})"
        )

    try:
        from faster_whisper import WhisperModel
    except ImportError as e:
        _record_whisper_failure(f"faster_whisper import failed: {e}")
        raise

    # Detect if CUDA is available for CTranslate2 (separate from torch CUDA).
    #
    # CTranslate2 is the engine faster-whisper actually runs on, so its own
    # probe is the AUTHORITATIVE GPU gate — torch CUDA being present is
    # neither necessary nor sufficient.  ``get_cuda_device_count()`` says
    # whether a usable device exists; ``get_supported_compute_types('cuda')``
    # then says which precisions it can run and picks float16 when offered.
    # (Until 2026-09-16 this tested ``'cuda' in get_supported_compute_types
    # ('cuda')`` -- a set of compute TYPES never contains the device name, so
    # the GPU branch was unreachable and an RTX 3070 box decoded on CPU int8
    # while warning that ctranslate2 had no CUDA.)  When the probe says no
    # CUDA, we fall back to CPU int8 AND emit ONE clear warning naming WHY, so
    # an operator on a CUDA box immediately sees that the GPU isn't engaged
    # and what to install.
    device = "cpu"
    compute_type = "int8"
    _cuda_reason = ""
    loaded_size = model_size
    if _faster_whisper_cuda_error:
        # cuda already failed in this process: the CPU rung, at the CPU size,
        # without asking the probe again (it answers yes -- that is how the
        # failed model got loaded on cuda in the first place).
        _cuda_reason = f"cuda failed earlier in this process: {_faster_whisper_cuda_error}"
        loaded_size = STT_CPU_MODEL_SIZE
    else:
        try:
            import ctranslate2
            if ctranslate2.get_cuda_device_count() > 0:
                device = "cuda"
                _types = set(ctranslate2.get_supported_compute_types('cuda'))
                compute_type = _gpu_compute_type(_types)
                logger.info("CTranslate2 CUDA available — loading faster-whisper on GPU")
            else:
                _cuda_reason = (
                    "ctranslate2 reports no CUDA device "
                    "(CPU-only ctranslate2 build, or no NVIDIA driver/runtime)"
                )
        except ImportError as e:
            _cuda_reason = f"ctranslate2 not importable ({e})"
        except Exception as e:
            # The probes can raise on a broken CUDA runtime; treat as CPU and
            # surface the reason rather than silently swallowing.
            _cuda_reason = f"ctranslate2 CUDA probe failed ({e})"

    if device == "cpu":
        logger.warning(
            "ctranslate2 CUDA not available — STT on CPU (int8); %s. "
            "Install the ctranslate2 CUDA build for GPU whisper "
            "(see whisper_tool GPU-install note).",
            _cuda_reason or "reason unknown",
        )

    logger.info(f"Loading faster-whisper model '{loaded_size}' on {device} ({compute_type})...")
    try:
        _faster_whisper_model = WhisperModel(
            loaded_size, device=device, compute_type=compute_type
        )
    except Exception as e:
        if device != "cuda":
            reason = f"WhisperModel({loaded_size}, {device}, {compute_type}) failed: {e}"
            logger.warning(reason)
            _record_whisper_failure(reason)
            raise
        # A CUDA load that fails (out of memory, a bad CUDA runtime) must
        # not take STT down: retry the CPU rung, and keep cuda off for the
        # rest of this process.  The cache below is keyed by the REQUESTED
        # size, so the next request for the same size reuses this model
        # instead of re-running the failing CUDA load on every 2 s interim
        # window; the worker's idle restart (5 min) is when CUDA gets tried
        # again (where this process decodes itself, _stt_call, only an app
        # restart does).  A missing cuBLAS DLL does NOT land here -- ctranslate2
        # loads cuBLAS at the first encode, so that one surfaces in
        # _decode_on_faster_whisper.
        logger.warning(
            "faster-whisper '%s' failed to load on cuda (%s) — falling back "
            "to '%s' on CPU (int8) until the process holding the model "
            "restarts (the STT worker, or the app where it decodes itself)",
            model_size, e, STT_CPU_MODEL_SIZE)
        _faster_whisper_cuda_error = f"load: {e}"
        device, compute_type, loaded_size = "cpu", "int8", STT_CPU_MODEL_SIZE
        try:
            _faster_whisper_model = WhisperModel(
                loaded_size, device=device, compute_type=compute_type
            )
        except Exception as e2:
            reason = f"WhisperModel({loaded_size}, cpu, int8) failed after the cuda failure: {e2}"
            logger.warning(reason)
            _record_whisper_failure(reason)
            raise
    _faster_whisper_model_size = model_size
    _faster_whisper_model_device = device
    _faster_whisper_model_loaded_size = loaded_size
    logger.info(f"faster-whisper model '{loaded_size}' loaded on {device}")
    _record_whisper_success()

    # Register with the orchestrator, which books the VRAM from the catalog
    # entry's own budget row (notify_loaded -> _register_vram -> _vram_key);
    # its device vocabulary is 'gpu' | 'cpu', not ctranslate2's 'cuda'.
    try:
        from .model_orchestrator import get_orchestrator
        get_orchestrator().notify_loaded(
            'stt', f'whisper-{loaded_size}',
            device='gpu' if device == 'cuda' else 'cpu')
    except Exception:
        logger.exception("_get_faster_whisper_model: swallowed Exception")

    return _faster_whisper_model


def _drop_faster_whisper_model() -> None:
    """Forget the cached faster-whisper model, giving back a GPU booking.

    The drop half of the rule that a model whose decode raised is never
    handed out again.  Only the cache reference goes; ctranslate2 frees the
    model when the last reference does.
    """
    global _faster_whisper_model, _faster_whisper_model_size
    global _faster_whisper_model_device, _faster_whisper_model_loaded_size
    device, loaded = _faster_whisper_model_device, _faster_whisper_model_loaded_size
    _faster_whisper_model = None
    _faster_whisper_model_size = None
    _faster_whisper_model_device = None
    _faster_whisper_model_loaded_size = None
    if device == 'cuda':
        try:
            from .model_orchestrator import get_orchestrator
            get_orchestrator().notify_unloaded('stt', f'whisper-{loaded}')
        except Exception:
            logger.exception("_drop_faster_whisper_model: swallowed Exception")


# ctranslate2's wording when it cannot load a CUDA library it needs (cuBLAS is
# loaded lazily, at the first encode).  The library it names is the one
# _cuda_library_report asks about.
_CT2_LIBRARY_LOAD_ERROR_RE = re.compile(r'Library (\S+) is not found or cannot be loaded')


def _cuda_library_report(error) -> Optional[str]:
    """For a cuda error naming a library ctranslate2 could not load, what this
    process gets when it loads that library itself, and the search path.

    None when the error names no library.  Diagnosis only: on the one box
    where it was logged (2026-09-25/26), ctranslate2 reported "Library
    cublas64_12.dll is not found or cannot be loaded" although the installed
    python-embed hook puts torch/lib first on the worker's PATH and torch/lib
    held that DLL since 2026-09-01; why it still did not resolve was never
    measured.  A plain load (``winmode=0``: LoadLibrary, which searches PATH
    as ctranslate2's own load does) either names the file it resolved to or
    gives the loader's own error -- either answer narrows the cause.

    Never raises: it runs inside the cuda-failure branch, and a diagnosis
    must not cost the request its CPU answer.
    """
    m = _CT2_LIBRARY_LOAD_ERROR_RE.search(str(error))
    if not m:
        return None
    name = m.group(1)
    import ctypes
    search_var = 'PATH' if sys.platform == 'win32' else 'LD_LIBRARY_PATH'
    try:
        if sys.platform == 'win32':
            lib = ctypes.CDLL(name, winmode=0)
            kernel32 = ctypes.WinDLL('kernel32')
            kernel32.GetModuleFileNameW.argtypes = (
                ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32)
            buf = ctypes.create_unicode_buffer(32768)
            kernel32.GetModuleFileNameW(lib._handle, buf, len(buf))
            outcome = f"loads in this process from {buf.value or '?'}"
        else:
            ctypes.CDLL(name)
            outcome = "loads in this process"
    except OSError as e:
        outcome = f"does not load in this process either: {e}"
    except Exception as e:  # noqa: BLE001 -- see "Never raises" above
        outcome = f"could not be probed ({type(e).__name__}: {e})"
    return f"{name} {outcome}; {search_var}={os.environ.get(search_var, '')}"


def _decode_on_faster_whisper(model_size: str, decode):
    """Run ``decode(model)`` on the cached faster-whisper model -- the ONE
    place a faster-whisper decode runs (transcribe and language detection).

    A model whose decode raised is dropped from the cache, so it is never
    decoded on again.  That matters most on cuda: ctranslate2 loads cuBLAS
    lazily at the first encode, and after "Library cublas64_12.dll is not
    found or cannot be loaded" a second encode on that model never returns
    (measured on the installed python-embed, ctranslate2 4.8.2; live, the STT
    worker hung until gpu_worker killed it at 180 s, and every streaming
    window queued behind it came back '').  So a cuda decode failure is a
    cuda failure like a cuda load failure: cuda goes off for this process and
    the request is decoded again on the CPU rung, which was measured to work
    in the same process once the failed model is dropped.

    ``decode`` must consume the segment generator itself -- faster-whisper
    encodes lazily, so an error can surface while iterating.  Load failures
    propagate from ``_get_faster_whisper_model`` (which records them); a
    decode failure that the CPU rung cannot absorb is recorded here and
    propagates after the drop.
    """
    global _faster_whisper_cuda_error
    # At most two passes: a cuda failure sets _faster_whisper_cuda_error, so
    # the second load is on CPU, and a CPU failure re-raises.
    while True:
        model = _get_faster_whisper_model(model_size)
        device = _faster_whisper_model_device
        try:
            return decode(model)
        except Exception as e:
            _drop_faster_whisper_model()
            if device != 'cuda':
                logger.warning(f"faster-whisper decode failed on {device}: {e}")
                _record_whisper_failure(f"decode on {device} failed: {e}")
                raise
            _faster_whisper_cuda_error = f"decode: {e}"
            logger.warning(
                "faster-whisper decode failed on cuda (%s) — dropping that "
                "model; STT decodes on CPU (int8) until the process "
                "holding the model restarts (the STT worker, or the app "
                "where it decodes itself)", e)
            report = _cuda_library_report(e)
            if report:
                logger.warning("faster-whisper cuda library: %s", report)


# ── Anti-hallucination gate: "did a human actually speak, or is this noise?" ──
# faster-whisper's vad_filter strips silent AUDIO regions before decoding, but a
# short noise/music burst that VAD mis-reads as speech still decodes to a
# hallucinated phrase (the classic "さて、さて、もみ" / "Thank you for watching" on
# near-silence — submitted as a chat message, it makes the model reply in the
# hallucinated language).  The reliable post-decode signals are the per-segment
# no_speech_prob (P[this window is non-speech]) and avg_logprob (token
# confidence).  These are Whisper's OWN thresholds, so the gate matches the
# model's internal silence definition rather than inventing new numbers.
NO_SPEECH_PROB_MAX = 0.6   # openai-whisper's default no_speech_threshold
AVG_LOGPROB_MIN = -1.0     # openai-whisper's default logprob_threshold
# How sure the model itself must be that a window it was asked about, where
# the VAD heard no speech, holds speech (_faster_whisper_transcribe, a closed
# utterance only).  Measured 2026-11-29 on the installed build's model (small,
# int8, CPU, this module's decode) over the 20 room clips and Windows' 70
# system sounds (D:/claude_scratch/66e67cad/build16_1129/stt_no_precheck.json):
# of the two words the VAD refused, "dog" came back "Dog." at no_speech_prob
# 0.121 and "mama" came back "Amen." at 0.133 (misheard: the line cannot
# tell a right word from a wrong one), and the two texts the model wrote
# for alarms ("You") at 0.546 and 0.592.  A measured bound, picked on those clips, not one derived from the
# model; it is re-measured on audio it was not picked on before it ships.
NO_SPEECH_PROB_SURE = 0.3


def _filter_speech_text(segments, no_speech_max: float = NO_SPEECH_PROB_MAX) -> str:
    """Join only the segments that are real speech; drop silence/noise.

    ``segments`` is an iterable of ``(text, no_speech_prob, avg_logprob)``.
    Single source for the anti-hallucination gate shared by the faster-whisper
    and openai-whisper (legacy) transcribe paths — no parallel filter.  A
    segment is kept only when BOTH signals look like speech; a missing signal
    (None) is treated as speech so we never over-drop when a backend doesn't
    report it.  ``no_speech_max`` is NO_SPEECH_PROB_SURE where the VAD heard
    no speech in the window and the model alone is asked.
    """
    kept = []
    for text, no_speech_prob, avg_logprob in segments:
        nsp = no_speech_prob if no_speech_prob is not None else 0.0
        alp = avg_logprob if avg_logprob is not None else 0.0
        if nsp <= no_speech_max and alp >= AVG_LOGPROB_MIN:
            kept.append((text or '').strip())
    return " ".join(t for t in kept if t).strip()


# ── Anti-annotation gate: Whisper's own non-speech ANNOTATIONS ──────────────
# A second, textual layer over the probabilistic gate above, and NOT redundant
# with it: Whisper is trained to caption non-speech audio as "[Music]" /
# "(applause)" / "♪♪", and it emits those CONFIDENTLY — no_speech_prob stays
# low and avg_logprob stays high, so _filter_speech_text passes them through as
# if a human had said them.
#
# Live 2026-08-04 on the shipped build: the composer held "(sad music)" and the
# assistant answered a turn whose whole content was "(audience laughing)".
# Auto-send fires 1s after a final transcript, so an annotation becomes a user
# message with nobody in the room.
#
# The three end-anchored alternatives cover an annotation the STREAMING path
# truncated MID-TOKEN, so its closer never arrives: live "(swoosh" (2026-08-04
# composer), "(sizzling) (sizzling) (s" (#615 — the balanced pair matched but
# the "(s" tail kept the whole string alive), and "(crick" (2026-08-07,
# auto-SENT on the installed build; the assistant replied with a
# "Crickets/Cricket/cramp?" menu to an empty room).  They are anchored at
# end-of-string on purpose: an opener that is closed later in the text still
# only matches the balanced alternatives, and real words before an unclosed
# tail keep the whole utterance via the all-or-nothing rule in
# _drop_non_speech_text — only an utterance that is ENTIRELY annotation
# (balanced or truncated) is dropped.
_ANNOTATION_SPAN_RE = re.compile(
    r'\[[^\[\]]*\]|\([^()]*\)|♪[^♪]*♪|♪|\*[^*]*\*'
    r'|\([^()]*$|\[[^\[\]]*$|\*[^*]*$'
)


# How many repeats of ONE annotation span mark a decoder loop rather than
# speech.  3 is deliberately low: repeating an identical parenthetical even
# twice is already unnatural, and the cost of acting is only that the
# annotations are stripped while the real words are kept.
_REPEATED_ANNOTATION_LIMIT = 3


def _drop_non_speech_text(text: str) -> str:
    """Drop an utterance that is ENTIRELY non-speech annotation.

    Conservative by construction.  Annotation spans are removed only to ASK
    whether anything else was said; if any word character survives, the
    ORIGINAL text is returned untouched.  So a real sentence that happens to
    contain brackets ("I paid fifty (fifty!) dollars") can never be damaged —
    the only utterance this drops is one with no speech outside the
    annotations.  ``\\w`` is Unicode-aware, so CJK / Devanagari / Cyrillic
    speech counts as words and survives.

    Deliberately NOT a vocabulary list of known tags: Whisper annotates in the
    detected language ("(音楽)"), so matching the bracket SHAPE generalises
    where a wordlist of English tags would not.
    """
    if not text:
        return ''
    remainder = _ANNOTATION_SPAN_RE.sub(' ', text)
    if not re.search(r'\w', remainder):
        return ''

    # HALLUCINATION LOOP (added 2026-08-04 after the all-or-nothing rule above
    # let this reach live chat verbatim):
    #     "(clippers clacking) (clippers clacking) ... x25 ... (c Thank you."
    # Two real words at the end ("Thank you.") satisfied the `\w` test, so the
    # WHOLE string — 25 repeats included — was returned untouched.  The rule
    # was doing exactly what it says; what it says is insufficient.
    #
    # Rather than strip every bracket span (which would break the documented
    # "I paid fifty (fifty!) dollars" case this function deliberately
    # protects), key on the thing that distinguishes a decoder loop from
    # speech: ONE span repeated many times.  Human speech does not repeat an
    # identical parenthetical three times in a single utterance; a stuck
    # Whisper decode does nothing else.
    spans = [s.strip().lower() for s in _ANNOTATION_SPAN_RE.findall(text)]
    if spans:
        counts = {}
        for s in spans:
            counts[s] = counts.get(s, 0) + 1
        if max(counts.values()) >= _REPEATED_ANNOTATION_LIMIT:
            # Keep only the speech, collapse the whitespace the removals left,
            # and drop a dangling unmatched opener ("(c") from a span the
            # decoder truncated mid-emit.
            cleaned = re.sub(r'\s+', ' ', remainder).strip()
            cleaned = re.sub(r'[(\[{]\s*\w{0,2}\s*$', '', cleaned).strip()
            cleaned = re.sub(r'^\s*[(\[{]\s*\w{0,2}\s+', '', cleaned).strip()
            return cleaned

    return text


# Whisper tokens per second of speech, measured 2026-11-27 on the installed
# faster-whisper small (CPU int8, this module's own decode settings) over
# synthetic Tamil, English and Tamil-then-English clips at a normal and a
# fast speaking rate (D:/claude_scratch/66e67cad/stt_lang_agnostic/measure/
# results.json): Tamil emitted at most 18.6 tokens per second of speech
# after the VAD (median 12.5), English 6.1, the mixed clips 7.7.  A decode
# may emit twice the fastest, so a fast Tamil speaker is never cut, while a
# decode that loops on noise (11-27 12:52-12:53: 21 and 27 s per window,
# holding every window behind it) stops after a few seconds' worth.
_DECODE_TOKENS_PER_SPEECH_SECOND = 2 * 18.6
# What the library does with max_new_tokens, measured 2026-11-28 by rv_fwd on
# ctranslate2 4.7.1 and 4.9.1 (15 of 15 cut windows on each, and every capped
# attempt of a 65 s clip: 221 at max_length 443, 107 at 214): a window
# stopped by the bound emits floor((max_new_tokens + prompt) / 2) tokens,
# prompt being start-of-transcript, language and task.  So the figure passed
# is not the figure emitted.  _decode_token_bound asks for the max_new_tokens
# whose real cap is the tokens wanted, and _decode_emit_cap is that real cap,
# the one a cut is recognised by.
_DECODE_PROMPT_TOKENS = 3
# Whisper decodes at most 448 positions per window and its prompt
# (start-of-transcript, language, task) takes the first few.
_DECODE_TOKENS_MAX = 440
# The shortest word still needs a few tokens, timestamps around it included.
_DECODE_TOKENS_MIN = 8
# The VAD-cannot-run warning has been logged in this process.
_vad_failure_warned = False


def _decode_emit_cap(max_new_tokens: int) -> int:
    """The tokens a window really emits when ``max_new_tokens`` stops it."""
    return (int(max_new_tokens) + _DECODE_PROMPT_TOKENS) // 2


def _decode_token_bound(speech_seconds: float) -> int:
    """The max_new_tokens for a decode of ``speech_seconds`` of speech: the
    value whose real cap (_decode_emit_cap) is the tokens that much speech
    may emit, inside what one Whisper window holds."""
    wanted = max(_DECODE_TOKENS_MIN,
                 math.ceil(speech_seconds * _DECODE_TOKENS_PER_SPEECH_SECOND))
    return int(min(_DECODE_TOKENS_MAX, 2 * wanted - _DECODE_PROMPT_TOKENS))


# Windows this process has seen cut at their token bound (decode_cuts()).
_decode_cut_windows = 0


def decode_cuts() -> int:
    """How many decode windows were cut at their token bound since start."""
    return _decode_cut_windows


# What the speech model reads in one go: Whisper's own window, at the rate
# _speech_in decodes to.  Not a limit of ours.
_DECODE_WINDOW_SAMPLES = 30 * 16000


def _fits_one_decode_window(audio) -> bool:
    """Is ``audio`` (16 kHz mono, as _speech_in returns it) no longer than
    the one window the speech model reads at a time?  Longer audio holds
    whole windows that may be silent, and a silent window is where Whisper
    invents text, so it keeps the VAD's cut.  Audio whose length cannot be
    read keeps the cut too."""
    try:
        return len(audio) <= _DECODE_WINDOW_SAMPLES
    except TypeError:
        return False


#: What the VAD last said, (audio path, seconds of speech): the decode asks
#: it (_faster_whisper_transcribe) and the post-filter reads the same answer
#: for the same clip instead of running the VAD a second time (_no_speech_in).
#: One tuple, replaced whole and read once, so a reader never pairs one
#: clip's path with another's seconds.
_vad_said = (None, None)


def _no_speech_in(audio_path) -> bool:
    """True when the clip holds no speech, by the VAD's word (_speech_in:
    the bundled Silero model).  The post-filter's guard against text an
    engine invents from an empty room (_transcribe_impl).

    It was a loudness line: peak RMS under 400 called the clip silent
    (_audio_is_silent).  Speech is judged by models, not by loudness (owner,
    2026-11-26), and the line cut real words: "ball" said at RMS about 297
    came back '' (review of Nunba 713d4658, rv_stt1, C2), with ordinary
    room clips only 11-13 dB above it.  The loudness reading is kept for
    the one install that has no VAD to ask (no faster_whisper: sherpa-onnx
    or openai-whisper alone), where the choice is that or no guard.  Fails
    open like the line it replaces: a clip the VAD cannot read is not
    called empty."""
    said_of, seconds = _vad_said
    if said_of == audio_path and seconds is not None:
        return seconds <= 0
    try:
        return _speech_in(audio_path)[1] <= 0
    except ImportError:
        return _audio_is_silent(audio_path)
    except Exception:
        return False


def _speech_in(audio_path):
    """(audio, seconds of speech) for ``audio_path``: the clip as 16 kHz mono
    float, and how much of it the bundled Silero VAD hears as speech.  It is
    faster-whisper's own get_speech_timestamps with its default options, the
    VAD transcribe runs itself (vad_filter), asked once before any decode.
    Raises when the audio or the VAD cannot be read."""
    from faster_whisper.audio import decode_audio
    from faster_whisper.vad import get_speech_timestamps
    global _vad_heard_with
    audio = decode_audio(audio_path, sampling_rate=16000)
    chunks, heard_with = get_speech_timestamps(audio), None
    if not chunks:
        # Nothing at the VAD's start threshold.  Before the window is called
        # empty (an interim or a long window is then refused; a closed
        # utterance of one window goes to the model alone), the VAD is asked
        # once more at its own lower threshold (_second_look): quiet or flat
        # speech sits between the two.
        heard_with = _second_look()
        chunks = get_speech_timestamps(audio, heard_with)
    _vad_heard_with = heard_with if chunks else None
    return audio, sum(c['end'] - c['start'] for c in chunks) / 16000.0


#: The VAD options the last _speech_in heard its speech with: None at the
#: first look (the library's defaults), the second look's options where only
#: that heard it.  The decode of audio longer than one window keeps the
#: library's own cut (vad_filter) and must cut with the same options, or it
#: finds nothing in audio the pre-check let through (review of c9cce48b4,
#: rv_stt3, F3: one model pass for an empty answer).
_vad_heard_with = None


#: Silero's own gap between the probability at which speech STARTS and the
#: one at which it ENDS: faster_whisper.vad uses ``threshold - 0.15`` for
#: ``neg_threshold`` when none is given.  It is that library's number, not a
#: tuning of ours; the second look reads VadOptions' own value where set.
_VAD_END_GAP = 0.15


def _second_look():
    """VadOptions for the second look of the speech pre-check: speech may
    START at the probability the VAD itself treats as "still speech" (its
    lower, ending threshold).

    Why: a window the VAD hears no speech in is refused (a live interim, or
    audio longer than one window) or put to the model alone under the sure
    line (a closed utterance, _faster_whisper_transcribe).  At the start
    threshold alone it refused real speech.
    Measured 2026-11-29 on the 20 room clips (build #14, the app at 31 of
    48 words): five clips came back empty, 13 of the 17 wrong words.  Their
    highest VAD probability was 0.25-0.50, under the 0.5 start threshold; an
    empty room peaks at 0.07.  With the second look three of the five are
    heard (2.1-2.8 s of speech each: "apple", "I want the red ball." twice),
    which the model alone transcribes right.  Two ("dog", "mama", peak 0.25)
    are still not heard by the VAD.  As closed utterances they go to the
    model alone: "dog" comes back "Dog." (no speech 0.121, right), "mama"
    comes back "Amen." (0.133, wrong, where it was empty before).

    The cost, measured the same day on Windows' 70 system sounds (decoded
    on the CPU, int8): 19 reach the model where 8 did, so 11 more decodes of
    sounds that are not speech.  Behind the segment gate the model wrote
    text for one of the 11 (a ringtone: "Let me know what you think in the
    comments down below and I'll see you in the next one."); for the other
    ten, and for the 8 that already passed, nothing or text the gate drops.
    Silence is refused as before and costs no decode.

    Who catches that sentence, and who does not.  On the ALWAYS-ON mic a
    final reaches /chat marked open_mic, and there the turn's model judges
    it before the agent replies (integrations/audio/addressee).  The
    judge's own question, put to the local model with that sentence and
    three other texts Whisper invents ("Thank you for watching!", "I'll
    see you in the next video.", "You"), called all of them room talk,
    with and without an open question (8 of 8), while "Apple." under "Can
    you say apple?" and "Nunba, can you hear me?" were taken as said to
    the agent.

    That judge does NOT stand in front of everything a decode reaches
    (review of c9cce48b4, rv_stt3, F2).  These are older than the second
    look; it raises how often non-speech gets to them (8 -> 19 of 70
    sounds reach the model):
      * a mic the person clicked on, or the native mic: its finals carry
        no open_mic mark and are sent as the person's own words;
      * the voice window: every desktop-mic final is kept two minutes
        (_hear_voice) and read into the agent's next prompt;
      * the learner (_maybe_ingest_audio_sensor): the sound is paired
        with the invented words as if they were said;
      * call streams (_maybe_enqueue_call_segment): no judge;
      * a question the agent has open, when the judge cannot say (a busy
        one-slot model): the words are answered as the reply, so in a
        drill a chime's invented sentence can be taken for the child's
        answer (addressee.decide_open_mic_turn);
      * uploads: the phone route, Nunba's /voice/transcribe and its audio
        watchers, channel voice notes, the shell's voice route.
    The post-filter also keeps sherpa-onnx text on a second-look window,
    and sherpa has no no_speech gate of its own (F4).

    Speech is judged by the model and the context, not by a line of ours
    (owner 2026-11-26), and a modality is not filtered ahead of that
    judgment (owner 2026-11-29): this moves the refusal to where the VAD
    itself stops calling it speech."""
    from faster_whisper.vad import VadOptions
    first = VadOptions()
    lower = getattr(first, 'neg_threshold', None)
    if lower is None:
        lower = first.threshold - _VAD_END_GAP
    return VadOptions(threshold=lower)


def _faster_whisper_transcribe(audio_path: str, language: str = None,
                               model_size: Optional[str] = None,
                               closed: bool = False) -> Optional[str]:
    """Transcribe using faster-whisper. Returns JSON string or None on failure.

    ``model_size`` is the size the parent decided for this worker's life
    (stamped on the request by ``_stt_call``); a caller without one gets
    the same resolver's answer.

    ``closed`` is truthy for a finished utterance and False for a live
    interim; the stream and the upload route pass how it ended ('pause',
    'client', 'flush', 'upload') so the log can count each kind.  A closed
    utterance the VAD hears no speech in is still put to the model, and a
    segment is kept only when the model is sure it is speech
    (NO_SPEECH_PROB_SURE).

    Symptom #10 guard (2026-04-16): each call is gated by the module
    circuit breaker, so after N consecutive load failures we refuse
    silently (one log every cooldown window, not 2Hz spam). The
    backoff is shared with _get_faster_whisper_model so a model-load
    refusal here shortcircuits the full transcribe path too.
    """
    # Fast-path refusal: if breaker is OPEN, skip the whole try block.
    if _whisper_load_breaker is not None and _whisper_load_breaker.is_open():
        return None

    # Anti-hallucination params (fixes the "1.5% 1.5% 1.5%…" repetition
    # loop on silence/non-speech, reported 2026-06-12):
    #   - vad_filter=True → Silero VAD strips non-speech BEFORE decoding,
    #     so a silent/noise window transcribes to '' instead of a
    #     hallucinated repeated token. This is the #1 fix.
    #   - condition_on_previous_text=False → don't feed the model its own
    #     prior output back; that feedback is what makes whisper get stuck
    #     repeating a token in an autoregressive loop.
    # Matters most on the realtime streaming path, where a bounded window
    # is re-decoded every 2s and frequently contains gaps/silence.
    kwargs = {
        "beam_size": 5,
        "vad_filter": True,
        "condition_on_previous_text": False,
    }
    if language:
        kwargs["language"] = language
    else:
        # Language agnostic (owner 2026-11-27: "multilanguage lang
        # agnostic"): no language is pinned; Whisper detects it.  This does
        # NOT hear two languages in one window as themselves: measured
        # 2026-11-28 on the real small model, multilingual=True changed
        # nothing on 4/4 Tamil-then-English clips (each came out in one
        # language, the English half dropped on 3/4).  Code-switching
        # inside one window is an open defect of the model, not fixed here.
        kwargs["multilingual"] = True

    # No speech, no decode (D22): the VAD runs first.  A window it hears no
    # speech in is answered '' at once: no model load, no decode, and no
    # language guessed from room noise (11-27: 'ko', 'nn', 'jw', 'ml' at
    # 0.16-0.47 on noise, each followed by a long decode).  A window with
    # speech is decoded with a bound that grows with its speech seconds.
    # A VAD that cannot run leaves the decode as it was.
    global _vad_failure_warned, _vad_said
    source = audio_path
    speech_seconds = None
    # The VAD heard no speech in a closed utterance and the model alone is
    # asked about it (owner 2026-11-29: "nothing shd be missed ... our
    # filtering shd not make em worser than what the model allows").
    unheard = False
    try:
        audio, speech_seconds = _speech_in(audio_path)
        _vad_said = (audio_path, speech_seconds)
    except Exception as e:
        # Said once per process: without the VAD every window, room noise
        # included, is decoded with no bound, and the log must say why.
        if not _vad_failure_warned:
            _vad_failure_warned = True
            logger.warning(f"faster-whisper: the VAD before decode cannot "
                           f"run ({e}); every window is decoded with no "
                           f"speech check and no token bound")
        else:
            logger.debug(f"faster-whisper: VAD before decode skipped for "
                         f"{audio_path}: {e}")
    else:
        if speech_seconds <= 0:
            # A live interim on a quiet window is never decoded: a final
            # decides, and a quiet room is not decoded every 2 s.  Audio
            # longer than one window keeps the refusal too: there the
            # library's own VAD cut would find nothing to decode.  A closed
            # utterance of one window is put to the model.  Measured
            # 2026-11-29 on the installed model (20 room clips, 70 Windows
            # sounds): the VAD refused "dog" and "mama".  The model hears
            # "Dog." (no speech 0.121, right) and "Amen." for "mama" (0.133,
            # wrong: empty before, misheard now); 44 of 48 words where 43
            # were, and no text kept for any sound under NO_SPEECH_PROB_SURE.
            # Cost: one CPU decode per such utterance, median 4.85 s, max
            # 10.35 s (rv_asrA, 2026-11-29), where the refusal took ~0.1 s.
            if not (closed and _fits_one_decode_window(audio)):
                return json.dumps({"text": "", "language": "unknown"})
            unheard = True
        source = audio
        kwargs["max_new_tokens"] = _decode_token_bound(speech_seconds)
        if _fits_one_decode_window(audio):
            # The VAD has answered the question it is good at (is anybody
            # speaking in here?); which words were said is the speech
            # model's to answer, on the whole window.  The VAD's cut took a
            # soft first word with it: measured 2026-11-29 on the installed
            # build's own model, "Hello! Can you hear me?" came back as
            # "Can you hear me?" for both voices (speech "started" 2.1 and
            # 2.5 s in), and "Zoey" as "Zoe".  Same 15 room clips, cut
            # against whole: 6 word errors against 3 of 35; the 8 Windows
            # rings and alarms the VAD wrongly hears speech in gave no words
            # either way; 7% more decode seconds in all.  The whole window
            # lets nothing new in: what reaches the model here is a window
            # the VAD heard speech in, or a closed utterance the branch
            # above put to it under the sure line.
            kwargs["vad_filter"] = False
        elif _vad_heard_with is not None:
            kwargs["vad_parameters"] = _vad_heard_with

    def _decode(model):
        segments, info = model.transcribe(source, **kwargs)
        # Tokens each window emitted (faster-whisper stamps every segment
        # with its window's seek and its tokens); the bound is per window.
        emitted = {}

        def _counted():
            for seg in segments:
                seek = getattr(seg, 'seek', 0)
                emitted[seek] = emitted.get(seek, 0) + len(
                    getattr(seg, 'tokens', None) or ())
                yield (seg.text, getattr(seg, 'no_speech_prob', None),
                       getattr(seg, 'avg_logprob', None))

        # Speech-only join: drop silence/noise hallucinations via the shared
        # no_speech_prob/avg_logprob gate (vad_filter alone still lets a short
        # noise burst decode to a hallucinated phrase).  Consumed HERE: the
        # encode runs while the segments iterate.
        text = _filter_speech_text(
            _counted(), NO_SPEECH_PROB_SURE if unheard else NO_SPEECH_PROB_MAX)
        bound = kwargs.get("max_new_tokens")
        cap = _decode_emit_cap(bound) if bound else 0
        cut = [n for n in emitted.values() if cap and n >= cap]
        # A window the VAD heard no speech in whose every segment the sure
        # line dropped lost nothing worth a warning: the cap stopped the
        # model writing text that was thrown away.  Measured 2026-11-29 on
        # 10 such windows of room noise, fan and quiet (asr_a_unseen.json):
        # every one ran to the cap, none kept a word, and each said "words
        # may be missing" when none were.
        if cut and (text or not unheard):
            # Words may be lost here.  A window whose segments carry the
            # whole real cap was stopped with no timestamp to go back to;
            # one that had timestamps drops its unfinished tail, decodes it
            # again, and its segments carry fewer tokens than the cap (rv_fwd:
            # 107 generated, 83 kept, nothing lost).  Seconds, bound and
            # tokens are logged so the tokens-per-second the bound is built
            # on can be re-measured from live speech.
            global _decode_cut_windows
            _decode_cut_windows += len(cut)
            logger.warning(
                f"faster-whisper: a decode reached its token bound and may "
                f"be cut: speech {speech_seconds:.2f} s, bound {bound}, "
                f"real cap {cap}, emitted {max(cut)}, windows cut "
                f"{len(cut)} ({_decode_cut_windows} since start); the rest of a cut "
                f"window's 30 s is not decoded again, so more than the cut "
                f"words may be missing")
        return text, info

    started = time.monotonic()
    try:
        text, info = _decode_on_faster_whisper(
            model_size or faster_whisper_model_size(), _decode)
    except Exception as e:
        # A load failure is recorded + warned by _get_faster_whisper_model,
        # a decode failure by _decode_on_faster_whisper. Don't re-log at 2Hz.
        logger.debug(f"faster-whisper transcribe({audio_path}) gave nothing: {e}")
        return None
    _record_whisper_success()
    if unheard:
        # One line per closed utterance the VAD heard no speech in: how it
        # ended, what the decode cost (the worker decodes one request at a
        # time, so this is how long the next one waited) and whether a word
        # was kept.  Counted per hour on the installed build, it says how
        # often the model is asked about the room, by kind of final.
        logger.info(
            "STT unheard utterance (%s): decoded in %.2f s, %s",
            closed if isinstance(closed, str) else 'closed',
            time.monotonic() - started,
            f"kept {len(text.split())} word(s)" if text else "nothing kept")
    out = {
        "text": text,
        # Nothing survived the speech gate → the window was noise/silence.
        # Report 'unknown', not the language Whisper hallucinated from the
        # noise (fixes wrong-language replies to non-speech audio).
        "language": (info.language if (text and info.language) else "unknown"),
    }
    if unheard and text:
        # The model was sure of speech the VAD did not hear; the post-filter
        # (_transcribe_impl) would drop it again on the VAD's word.
        out[_MODEL_HEARD_SPEECH] = True
    return json.dumps(out)


#: The mark _faster_whisper_transcribe puts on text the model was sure of in
#: a window the VAD heard no speech in.  Only that decode sets it, and
#: _transcribe_impl removes it before any caller sees the result.
_MODEL_HEARD_SPEECH = 'model_heard_speech'


# ═══════════════════════════════════════════════════════════════
# Model download (sherpa-onnx)
# ═══════════════════════════════════════════════════════════════

def _get_stt_dir() -> Path:
    """The STT model storage directory (a path only; nothing is created).

    The folder is made by the one code that writes into it, _download_model,
    at the moment it writes.  A read such as _sherpa_model_cached used to
    create it, so a boot-time catalog read left an empty
    ~/.hevolve/models/stt on a fresh install (rv_dlf minor, 11-24).
    """
    from .model_storage import model_storage
    return model_storage.get_tool_dir("stt")


def _sherpa_model_cached(model_name: str) -> bool:
    """True when this sherpa-onnx model is already downloaded and extracted.

    Same check _download_model uses to skip re-downloading, exposed so
    select_whisper_model can prefer an already-cached model over the
    catalog's raw top score. ModelCatalog.select_best only gives
    "downloaded" a +50 scoring bonus (not a hard requirement, see
    model_catalog.py select_best), so a large not-yet-downloaded model
    can outscore a small cached one and trigger a live multi-GB download
    inside the request's timeout window. Found 2026-09-25.
    """
    try:
        cfg = _SHERPA_MODELS[model_name]
    except KeyError:
        return False
    model_dir = _get_stt_dir() / cfg["dir"]
    # EVERY file the recognizer loads, not just tokens: an extraction cut
    # short (crash, full disk) used to leave a folder with tokens.txt and no
    # encoder, which then read as cached forever and failed every load.
    return model_dir.exists() and all(
        (model_dir / f).exists() for f in cfg["files"].values())


# One lock per model: a background fetch and a foreground one for the same
# model must not write the same archive and folder at once.
_model_download_locks: dict = {}
_model_download_locks_guard = threading.Lock()


def _model_download_lock(model_name: str) -> threading.Lock:
    with _model_download_locks_guard:
        return _model_download_locks.setdefault(model_name, threading.Lock())


def _download_model(model_name: str) -> Path:
    """Download and extract a sherpa-onnx model if not already present.

    The archive is fetched and unpacked in a private work folder, checked for
    every file the recognizer loads, and only then moved into place, so the
    model folder is either absent or complete -- never half-written for a
    concurrent selection to pick up.

    Returns the path to the extracted model directory.
    """
    cfg = _SHERPA_MODELS[model_name]
    stt_dir = _get_stt_dir()
    model_dir = stt_dir / cfg["dir"]

    if _sherpa_model_cached(model_name):
        return model_dir

    with _model_download_lock(model_name):
        if _sherpa_model_cached(model_name):  # another thread just finished it
            return model_dir

        archive_url = f"{_SHERPA_MODEL_BASE}/{cfg['archive']}"
        stt_dir.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=f".{cfg['dir']}.", dir=str(stt_dir)))
        archive_path = work / cfg["archive"]

        logger.info(f"Downloading STT model '{model_name}' from {archive_url}...")
        try:
            urllib.request.urlretrieve(archive_url, str(archive_path))
            logger.info(f"Extracting {cfg['archive']}...")
            with tarfile.open(str(archive_path), "r:bz2") as tar:
                tar.extractall(path=str(work))
            extracted = work / cfg["dir"]
            missing = [f for f in cfg["files"].values()
                       if not (extracted / f).exists()]
            if missing:
                raise RuntimeError(
                    f"archive {cfg['archive']} lacks {missing}")
            if model_dir.exists():
                # An incomplete leftover: it failed the cache check above.
                shutil.rmtree(model_dir)
            os.replace(str(extracted), str(model_dir))
            logger.info(f"STT model '{model_name}' ready at {model_dir}")
        except Exception as e:
            logger.error(f"Failed to download model '{model_name}': {e}")
            raise
        finally:
            shutil.rmtree(work, ignore_errors=True)

    return model_dir


# ═══════════════════════════════════════════════════════════════
# sherpa-onnx recognizer creation
# ═══════════════════════════════════════════════════════════════

def _get_sherpa_recognizer(model_name: str = "whisper-tiny"):
    """Create or return cached sherpa-onnx OfflineRecognizer."""
    global _sherpa_recognizer, _sherpa_model_name
    if _sherpa_recognizer is not None and _sherpa_model_name == model_name:
        return _sherpa_recognizer

    import sherpa_onnx

    cfg = _SHERPA_MODELS[model_name]
    model_dir = _download_model(model_name)

    num_threads = min(os.cpu_count() or 2, 4)

    if cfg["type"] == "moonshine":
        _sherpa_recognizer = sherpa_onnx.OfflineRecognizer.from_moonshine(
            preprocessor=str(model_dir / cfg["files"]["preprocessor"]),
            encoder=str(model_dir / cfg["files"]["encoder"]),
            uncached_decoder=str(model_dir / cfg["files"]["uncached_decoder"]),
            cached_decoder=str(model_dir / cfg["files"]["cached_decoder"]),
            tokens=str(model_dir / cfg["files"]["tokens"]),
            num_threads=num_threads,
        )
    elif cfg["type"] == "whisper":
        _sherpa_recognizer = sherpa_onnx.OfflineRecognizer.from_whisper(
            encoder=str(model_dir / cfg["files"]["encoder"]),
            decoder=str(model_dir / cfg["files"]["decoder"]),
            tokens=str(model_dir / cfg["files"]["tokens"]),
            num_threads=num_threads,
        )
    else:
        raise ValueError(f"Unknown model type: {cfg['type']}")

    _sherpa_model_name = model_name
    logger.info(f"sherpa-onnx recognizer ready: {model_name}")
    return _sherpa_recognizer


def read_wav_f32(audio_path: str):
    """Read a WAV into ``(sample_rate, float32 mono samples in [-1, 1])``.

    sherpa-onnx's ``OfflineStream.accept_waveform`` wants normalized float32
    samples + the source sample rate.  The realtime STT pipeline writes 16-bit
    PCM WAV (see the streaming writer ~L1229).  Uses ONLY stdlib ``wave`` +
    numpy — no libsndfile / ffmpeg native dependency — so it behaves
    identically in the frozen bundle on Windows, macOS and Linux.

    Also the reader for a TTS engine's output (agent_voice_bridge speaks it
    into a call).  Engines that write a float tensor write an IEEE-float WAV
    (scipy.io.wavfile in pocket_tts_tool and gpu_worker's numpy_24k,
    torchaudio.save in chatterbox_tool and cosyvoice_tool), which ``wave``
    refuses with 'unknown format: 3'; _read_wav_float reads those.
    (gpu_worker still keeps its own scipy fallback for a file's duration.)
    """
    import wave
    import numpy as np
    try:
        with wave.open(audio_path, 'rb') as wf:
            sample_rate = wf.getframerate()
            n_channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            raw = wf.readframes(wf.getnframes())
    except wave.Error:
        sample_rate, n_channels, data = _read_wav_float(audio_path)
    else:
        if sampwidth == 2:
            data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        elif sampwidth == 4:
            data = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
        elif sampwidth == 3:  # 24-bit PCM: three little-endian bytes, signed
            b = np.frombuffer(raw[:len(raw) - len(raw) % 3], dtype=np.uint8)
            b = b.reshape(-1, 3).astype(np.int32)
            ints = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
            ints = np.where(ints >= 1 << 23, ints - (1 << 24), ints)
            data = ints.astype(np.float32) / 8388608.0
        elif sampwidth == 1:  # 8-bit PCM is unsigned, centred at 128
            data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
        else:
            raise ValueError(f"unsupported WAV sample width: {sampwidth} bytes")
    if n_channels > 1:  # down-mix to mono
        data = data.reshape(-1, n_channels).mean(axis=1)
    return sample_rate, data


#: WAV format tags (the fmt chunk's first field).  WAVE_FORMAT_EXTENSIBLE
#: names its real format in the first two bytes of its sub-format GUID.
_WAVE_FORMAT_IEEE_FLOAT = 3
_WAVE_FORMAT_EXTENSIBLE = 0xFFFE


def _read_wav_float(audio_path: str):
    """``(sample_rate, channels, float32 interleaved samples)`` of an
    IEEE-float WAV, 32 or 64 bit, plain or WAVE_FORMAT_EXTENSIBLE.  Anything
    else raises ValueError naming what the file holds."""
    import struct
    import numpy as np
    with open(audio_path, 'rb') as f:
        blob = f.read()
    if blob[:4] != b'RIFF' or blob[8:12] != b'WAVE':
        raise ValueError(f"not a WAV file: {audio_path}")
    fmt = samples = None
    pos = 12
    while pos + 8 <= len(blob):
        chunk_id = blob[pos:pos + 4]
        size = struct.unpack('<I', blob[pos + 4:pos + 8])[0]
        body = blob[pos + 8:pos + 8 + size]
        if chunk_id == b'fmt ':
            fmt = body
        elif chunk_id == b'data':
            samples = body
        pos += 8 + size + (size & 1)  # chunks are word-aligned
    if fmt is None or len(fmt) < 16 or samples is None:
        raise ValueError(f"WAV has no fmt or data chunk: {audio_path}")
    tag, n_channels, sample_rate = struct.unpack('<HHI', fmt[:8])
    bits = struct.unpack('<H', fmt[14:16])[0]
    if tag == _WAVE_FORMAT_EXTENSIBLE and len(fmt) >= 26:
        tag = struct.unpack('<H', fmt[24:26])[0]
    if tag != _WAVE_FORMAT_IEEE_FLOAT or bits not in (32, 64):
        raise ValueError(
            f"unsupported WAV format {tag} at {bits} bits: {audio_path}")
    dtype = '<f4' if bits == 32 else '<f8'
    frame = (bits // 8) * max(n_channels, 1)
    usable = len(samples) - len(samples) % frame  # a cut-off last frame
    data = np.frombuffer(samples[:usable], dtype=dtype).astype(np.float32)
    return sample_rate, max(n_channels, 1), data


def _sherpa_transcribe(audio_path: str, model_name: str) -> Optional[str]:
    """Transcribe using sherpa-onnx. Returns JSON string or None on failure."""
    try:
        recognizer = _get_sherpa_recognizer(model_name)
        # sherpa-onnx OfflineStream has NO ``accept_wave_file`` (verified
        # sherpa_onnx 1.13.1 — methods are accept_waveform/result/…); the
        # canonical API is ``accept_waveform(sample_rate, float_samples)``.
        # The old call raised AttributeError on every utterance, so STT
        # returned empty text — mic captured, nothing transcribed/sent/shown
        # (incident 2026-06-17).
        sample_rate, samples = read_wav_f32(audio_path)
        stream = recognizer.create_stream()
        stream.accept_waveform(sample_rate, samples)
        recognizer.decode_stream(stream)
        text = stream.result.text.strip()

        # Language: Moonshine is English-only, Whisper auto-detects
        cfg = _SHERPA_MODELS.get(model_name, {})
        lang = "en" if not cfg.get("multilingual") else "auto"

        return json.dumps({"text": text, "language": lang})
    except Exception as e:
        logger.warning(f"sherpa-onnx transcription failed ({model_name}): {e}")
        return None


# ═══════════════════════════════════════════════════════════════
# Legacy openai-whisper fallback
# ═══════════════════════════════════════════════════════════════

def _get_whisper_model(model_name: str = "base"):
    """Lazy-load openai-whisper model (fallback if sherpa-onnx unavailable)."""
    global _whisper_model, _whisper_model_name
    if _whisper_model is not None and _whisper_model_name == model_name:
        return _whisper_model

    import whisper

    from .model_storage import model_storage
    model_dir = model_storage.get_tool_dir("whisper")
    model_dir.mkdir(parents=True, exist_ok=True)

    os.environ.setdefault("XDG_CACHE_HOME", str(model_dir.parent))
    logger.info(f"Loading openai-whisper model '{model_name}' (fallback)...")
    _whisper_model = whisper.load_model(model_name, download_root=str(model_dir))
    _whisper_model_name = model_name
    logger.info(f"openai-whisper model '{model_name}' loaded")
    return _whisper_model


def _legacy_transcribe(audio_path: str, language: str = None) -> Optional[str]:
    """Transcribe using openai-whisper (fallback). Returns JSON string or None."""
    try:
        model_name = _select_legacy_model()
        model = _get_whisper_model(model_name)
        # Same anti-hallucination guard as the faster-whisper path. openai-
        # whisper has no vad_filter, but condition_on_previous_text=False is
        # the key lever that breaks the repeat-on-silence loop.
        kwargs = {"condition_on_previous_text": False}
        if language:
            kwargs["language"] = language
        result = model.transcribe(audio_path, **kwargs)
        # Same speech-only gate as the faster-whisper path (shared helper).
        # openai-whisper exposes per-segment no_speech_prob/avg_logprob in
        # result['segments']; if segments are absent, fall back to raw text.
        segs = result.get("segments") or []
        if segs:
            text = _filter_speech_text(
                (s.get("text", ""), s.get("no_speech_prob"), s.get("avg_logprob"))
                for s in segs
            )
        else:
            text = (result.get("text") or "").strip()
        return json.dumps({
            "text": text,
            "language": (result.get("language", "unknown") if text else "unknown"),
        })
    except ImportError:
        return None
    except Exception as e:
        logger.warning(f"openai-whisper fallback failed: {e}")
        return None


def _select_legacy_model() -> str:
    """Select openai-whisper model by VRAM (legacy path)."""
    try:
        from .vram_manager import vram_manager
        gpu = vram_manager.detect_gpu()
        if not gpu["cuda_available"]:
            return "base"
        free = vram_manager.get_free_vram()
        if free >= 10:
            return "large-v3"
        elif free >= 5:
            return "medium"
        elif free >= 2:
            return "small"
    except Exception:
        logger.exception("_select_legacy_model: swallowed Exception")
    return "base"


# ═══════════════════════════════════════════════════════════════
# Public API (same interface for all callers)
# ═══════════════════════════════════════════════════════════════

def populate_stt_catalog(catalog) -> int:
    """Register all STT model variants into the ModelCatalog.

    Called by ModelCatalog._populate_stt_models() so the catalog is the
    single source of truth for model names, VRAM requirements, and tier gates.
    Replaces the hardcoded VRAM thresholds in select_whisper_model().

    Returns number of new entries added.
    """
    from integrations.service_tools.model_catalog import ModelEntry, ModelType

    # (id, name, vram_gb, ram_gb, disk_gb, quality, speed, tags, min_tier)
    models = [
        # faster-whisper (primary engine, CTranslate2 INT8)
        ('stt-faster-whisper-tiny',   'Whisper Tiny (faster-whisper)',   0.0, 0.3, 0.15,
         0.60, 0.98, ['multilingual', 'cpu-friendly', 'faster-whisper'], 'lite'),
        ('stt-faster-whisper-base',   'Whisper Base (faster-whisper)',   0.2, 0.5, 0.30,
         0.72, 0.95, ['multilingual', 'cpu-friendly', 'faster-whisper'], 'lite'),
        ('stt-faster-whisper-small',  'Whisper Small (faster-whisper)',  0.5, 1.0, 0.46,
         0.80, 0.85, ['multilingual', 'faster-whisper'], 'lite'),
        ('stt-faster-whisper-medium', 'Whisper Medium (faster-whisper)', 1.5, 2.0, 1.50,
         0.87, 0.72, ['multilingual', 'faster-whisper'], 'standard'),
        ('stt-faster-whisper-large',  'Whisper Large v3 (faster-whisper)', 3.0, 4.0, 3.10,
         0.94, 0.55, ['multilingual', 'faster-whisper'], 'full'),
        # sherpa-onnx (lightweight ONNX, no PyTorch)
        ('stt-sherpa-moonshine-tiny', 'Moonshine Tiny (sherpa-onnx, EN)', 0.0, 0.2, 0.08,
         0.62, 0.99, ['english-only', 'onnx', 'sherpa-onnx', 'cpu-friendly'], 'lite'),
        ('stt-sherpa-moonshine-base', 'Moonshine Base (sherpa-onnx, EN)', 0.0, 0.3, 0.15,
         0.68, 0.96, ['english-only', 'onnx', 'sherpa-onnx', 'cpu-friendly'], 'lite'),
        ('stt-sherpa-whisper-tiny',   'Whisper Tiny (sherpa-onnx)',      0.0, 0.3, 0.15,
         0.61, 0.97, ['multilingual', 'onnx', 'sherpa-onnx', 'cpu-friendly'], 'lite'),
        ('stt-sherpa-whisper-base',   'Whisper Base (sherpa-onnx)',      0.0, 0.4, 0.30,
         0.72, 0.92, ['multilingual', 'onnx', 'sherpa-onnx'], 'lite'),
        ('stt-sherpa-whisper-small',  'Whisper Small (sherpa-onnx)',     0.0, 0.7, 0.46,
         0.79, 0.80, ['multilingual', 'onnx', 'sherpa-onnx'], 'lite'),
        ('stt-sherpa-whisper-medium', 'Whisper Medium (sherpa-onnx)',    0.0, 1.5, 1.50,
         0.86, 0.65, ['multilingual', 'onnx', 'sherpa-onnx'], 'standard'),
    ]

    added = 0
    for (mid, name, vram, ram, disk, quality, speed, tags, min_tier) in models:
        # Claiming skip -- see populate_tts_catalog for why `get` is not
        # enough: an entry no populator claims is swept as stale.
        if catalog.already_registered(mid):
            continue
        entry = ModelEntry(
            id=mid, name=name, model_type=ModelType.STT,
            source='github' if 'sherpa' in mid else 'huggingface',
            vram_gb=vram, ram_gb=ram, disk_gb=disk,
            min_capability_tier=min_tier,
            backend='onnx' if 'sherpa' in mid else 'torch',
            supports_gpu=(vram > 0),
            # faster-whisper medium/large (CTranslate2, >=1 GB VRAM) are
            # GPU-oriented: on CPU int8 they're too slow for interactive STT,
            # so exclude them from AUTO compute-fit selection on CPU-only boxes
            # (matches this module's documented ladder: CPU->tiny/base,
            # GPU->medium/large).  sherpa-onnx (ONNX, vram 0) and the light
            # faster-whisper sizes stay CPU-capable.  Manual admin selection
            # still works (load() bypasses matches_compute).
            supports_cpu=not ('faster-whisper' in tags and vram >= 1.0),
            supports_cpu_offload=False,
            idle_timeout_s=300,
            capabilities={
                'realtime': True,
                'diarization': False,
                'multilingual': ('multilingual' in tags),
            },
            quality_score=quality, speed_score=speed,
            languages=['multilingual'] if 'multilingual' in tags else ['en'],
            tags=tags,
        )
        catalog.register(entry, persist=False)
        added += 1
    return added


# ── Catalog-aware model name → sherpa-onnx key mapping ─────────────────────
_CATALOG_ID_TO_SHERPA = {
    'stt-sherpa-moonshine-tiny': 'moonshine-tiny',
    'stt-sherpa-moonshine-base': 'moonshine-base',
    'stt-sherpa-whisper-tiny':   'whisper-tiny',
    'stt-sherpa-whisper-base':   'whisper-base',
    'stt-sherpa-whisper-small':  'whisper-small',
    'stt-sherpa-whisper-medium': 'whisper-medium',
}

_CATALOG_ID_TO_FASTER_WHISPER_SIZE = {
    'stt-faster-whisper-tiny':   'tiny',
    'stt-faster-whisper-base':   'base',
    'stt-faster-whisper-small':  'small',
    'stt-faster-whisper-medium': 'medium',
    'stt-faster-whisper-large':  'large-v3',
}


#: What the page is told while the speech model a request needs is not on
#: disk yet.  Nothing is transcribed until it is: a model fetched inside the
#: request crashes the worker on the request timeout (#677), and an
#: English-only model writes any other language as English words.
STT_MODEL_DOWNLOADING_NOTICE = (
    'The voice model is still downloading. Speech will be heard once it is ready.')

#: What the page is told when no multilingual model fits this computer and
#: the request is not English: the English-only model it can run would write
#: any other language as English words.
STT_NO_MODEL_FOR_LANGUAGE_NOTICE = (
    'This computer cannot run a voice model for that language yet.')


def _is_english(language) -> bool:
    """Whether the person speaks English: the request's language ('en',
    'en-US', 'en_IN'), or, when the request names none (the page's own mic
    sends none), the person's language from core.user_lang
    (hart_language.json, then the env, then onboarding).  English, or no
    language set anywhere, is English, as before 6811f6467 (coordinator #284,
    2026-11-26)."""
    if not language:
        try:
            from core.user_lang import get_preferred_lang
            language = get_preferred_lang()
        except Exception:
            logger.debug("_is_english: core.user_lang unavailable", exc_info=True)
    code = str(language or 'en').strip().lower().replace('_', '-')
    return code.split('-', 1)[0] == 'en'


def _catalog_stt_entry(exclude=None, multilingual=True):
    """The catalog's best STT entry for the current compute state, or None
    when the catalog is unavailable or nothing fits.  The ONE catalog query
    for STT: select_whisper_model (sherpa key or size) and
    faster_whisper_model_size (faster-whisper size) both read through it.
    ``multilingual=False`` drops the multilingual requirement: for an
    English request's cached stand-in (_best_cached_sherpa_after), and where
    no multilingual model fits this computer (select_whisper_model,
    _no_multilingual_model_fits)."""
    try:
        from integrations.service_tools.model_orchestrator import get_orchestrator
        # Only a multilingual model may transcribe a person (owner 2026-11-24,
        # "language agnostic").  Live 2026-11-25 12:28 IST: Whisper small heard
        # Tamil (detected 'ta' 0.76), then this pick chose the already-loaded,
        # English-only Moonshine Tiny (+1000 for being loaded beat Whisper's
        # 380), which wrote the Tamil as English words and the agent answered
        # in English.
        return get_orchestrator().select_best(
            'stt', exclude=exclude,
            require_capability={'multilingual': True} if multilingual else None)
    except Exception:
        logger.exception("_catalog_stt_entry: swallowed Exception")
        return None


def _no_multilingual_model_fits() -> bool:
    """True when the catalog answers but no multilingual STT model fits this
    computer, only an English-only one.  False when one fits, or when the
    catalog cannot answer at all (Whisper tiny is then tried)."""
    return (_catalog_stt_entry() is None
            and _catalog_stt_entry(multilingual=False) is not None)


_background_lock = threading.Lock()
_background_downloads: set = set()
# model -> (consecutive failures, time.monotonic() of the last one)
_background_failures: dict = {}
_BACKGROUND_RETRY_BASE_S = 300.0
_BACKGROUND_RETRY_MAX_S = 6 * 3600.0


def _background_retry_wait(failures: int) -> float:
    """Seconds a failed pick waits before a selection may fetch it again:
    5 min, doubling per consecutive failure, at most 6 h."""
    return min(_BACKGROUND_RETRY_BASE_S * (2 ** max(failures - 1, 0)),
               _BACKGROUND_RETRY_MAX_S)


def _download_in_background(model_name: str) -> bool:
    """Fetch a sherpa model off the request path, one fetch per model.

    select_whisper_model serves a cached model when the catalog's pick is
    not on disk (a live multi-GB fetch would outlast the request).  Without
    this, nothing ever downloaded the pick, since _download_model runs only
    for the model actually chosen, so the node stayed on the smaller cached
    model for good.  Once this finishes, the next selection finds the pick
    cached.  A failed fetch is logged and retried by a later selection once
    its wait (_background_retry_wait) has passed -- every STT request
    selects, so without the wait an offline node restarted a multi-GB fetch
    on each one.  Returns whether a download was started.
    """
    with _background_lock:
        if model_name in _background_downloads:
            return False
        failed = _background_failures.get(model_name)
        if failed and (time.monotonic() - failed[1]
                       < _background_retry_wait(failed[0])):
            return False
        _background_downloads.add(model_name)

    def _run():
        try:
            if model_name.startswith('faster-whisper:'):
                # The faster-whisper repo the worker's WhisperModel loads
                # from (fetch_faster_whisper: the one fetch of it).
                _size = model_name.split(':', 1)[1]
                if not fetch_faster_whisper(_size):
                    raise RuntimeError(
                        f"faster-whisper '{_size}' is not in the cache "
                        f"after its fetch returned")
            else:
                _download_model(model_name)
            with _background_lock:
                _background_failures.pop(model_name, None)
            logger.info("STT model '%s' downloaded in the background; the next "
                        "selection uses it", model_name)
        except Exception as e:
            with _background_lock:
                failures = (_background_failures.get(model_name) or (0, 0))[0] + 1
                _background_failures[model_name] = (failures, time.monotonic())
            logger.warning("Background download of STT model '%s' failed; a "
                           "selection retries it in %ds: %s", model_name,
                           int(_background_retry_wait(failures)), e)
        finally:
            with _background_lock:
                _background_downloads.discard(model_name)

    try:
        threading.Thread(target=_run, name=f'stt-download-{model_name}',
                         daemon=True).start()
    except Exception as e:
        with _background_lock:
            _background_downloads.discard(model_name)
        logger.warning("Background download of STT model '%s' could not "
                       "start: %s", model_name, e)
        return False
    return True


def _best_cached_sherpa_after(first_id: str, english: bool = False):
    """The catalog's next-best sherpa STT model that is already on disk.

    Walks the catalog's own ranking (select_best with a growing exclude list)
    rather than a hardcoded preference list, so model choice stays owned by
    the catalog; "on disk" is read from the files (_sherpa_model_cached), not
    the catalog's downloaded flag, which depends on a loader HARTOS itself
    does not register.  Multilingual models come first.  Only for an English
    request (``english``) does the walk go on to the English-only models
    (Moonshine) when no multilingual one is on disk: Moonshine writes any
    other language as English words.  Returns None when no cached sherpa
    model fits.
    """
    # Walk the WHOLE ranking: non-sherpa entries (faster-whisper) are ranked
    # alongside, so bounding the walk by the sherpa count could stop before
    # reaching a cached sherpa model.  It ends when the catalog runs out,
    # since every returned id is excluded from the next query.
    excluded = [first_id]
    passes = [{}]                                # the multilingual ranking
    if english:
        passes.append({'multilingual': False})   # then English-only models
    for extra in passes:
        while True:
            entry = _catalog_stt_entry(exclude=excluded, **extra)
            if entry is None:
                break
            if entry.id in excluded:
                logger.warning(
                    "select_whisper_model: the catalog returned %r although "
                    "it was excluded; stopping the cached-model search", entry.id)
                return None
            excluded.append(entry.id)
            key = _CATALOG_ID_TO_SHERPA.get(entry.id)
            if key in _SHERPA_MODELS and _sherpa_model_cached(key):
                return key
    return None


def select_whisper_model(language=None) -> str:
    """Select best STT model for this hardware.

    Tries ModelCatalog first (single source of truth for VRAM thresholds).
    Falls back to direct VRAM query if catalog is unavailable.

    Returns a sherpa-onnx model key (from _SHERPA_MODELS) when sherpa-onnx
    is available, or an openai-whisper model name as a legacy fallback.
    ``language`` is the request's: a cached English-only model (Moonshine)
    stands in for a pick not yet on disk only when it is English.
    """
    # ── Primary path: ask the catalog ───────────────────────────────────────
    entry = _catalog_stt_entry()
    if entry is None:
        # No multilingual model fits this computer: the catalog's English-only
        # pick (Moonshine) is its STT model.  The transcription step serves it
        # to an English request only (_run_engine_chain).
        entry = _catalog_stt_entry(multilingual=False)
    if entry:
        # Map catalog entry ID back to the engine-specific key
        sherpa_key = _CATALOG_ID_TO_SHERPA.get(entry.id)
        if sherpa_key and sherpa_key in _SHERPA_MODELS:
            try:
                import sherpa_onnx  # noqa: F401
                if _sherpa_model_cached(sherpa_key):
                    return sherpa_key
                # Catalog's top pick isn't downloaded — downloading it now
                # would take far longer than the request's timeout window
                # (#677-style: a multi-GB model fetched on-demand crashes
                # the worker on timeout instead of ever answering). Prefer
                # whichever sherpa model is already on disk instead of
                # kicking off a live download. Found 2026-09-25.
                fallback_key = _best_cached_sherpa_after(
                    entry.id, english=_is_english(language))
                if fallback_key:
                    started = _download_in_background(sherpa_key)
                    logger.warning(
                        "select_whisper_model: catalog picked '%s' but it "
                        "is not downloaded; using cached '%s' for now%s",
                        sherpa_key, fallback_key,
                        "; downloading the pick in the background" if started
                        else " (the pick's download is running or waiting "
                             "to retry)")
                    return fallback_key
                logger.warning(
                    "select_whisper_model: catalog picked '%s' but it is not "
                    "downloaded and no cached sherpa model fits this "
                    "request's language; returning '%s' (the STT request "
                    "fetches it in the background and decodes nothing "
                    "until it is on disk)", sherpa_key, sherpa_key)
                return sherpa_key
            except ImportError:
                logger.warning(
                    "select_whisper_model: catalog picked sherpa model '%s' "
                    "but sherpa_onnx is not installed; falling back to the "
                    "catalog's faster-whisper/whisper mapping", sherpa_key)
        # faster-whisper size
        fw_size = _CATALOG_ID_TO_FASTER_WHISPER_SIZE.get(entry.id)
        if fw_size:
            return fw_size

    # ── Fallback: direct VRAM query (no catalog dependency) ─────────────────
    try:
        import sherpa_onnx  # noqa: F401 — check availability
    except ImportError:
        return _select_legacy_model()

    from .vram_manager import vram_manager
    gpu = vram_manager.detect_gpu()

    if gpu["cuda_available"]:
        free = vram_manager.get_free_vram()
        if free >= 5:
            return "whisper-medium"
        elif free >= 2:
            return "whisper-small"
        else:
            return "whisper-base"
    else:
        # CPU-only: Whisper tiny, multilingual (owner 2026-11-24: transcription
        # is language agnostic).  While it is not on disk, a cached Moonshine
        # (English only) stands in for an English request and Whisper tiny is
        # fetched in the background.
        if (_is_english(language) and not _sherpa_model_cached("whisper-tiny")
                and _sherpa_model_cached("moonshine-tiny")):
            _download_in_background("whisper-tiny")
            return "moonshine-tiny"
        return "whisper-tiny"


# ═══════════════════════════════════════════════════════════════
# Subprocess isolation
# ═══════════════════════════════════════════════════════════════
#
# STT engines (faster-whisper / sherpa-onnx / openai-whisper) all have
# native C runtimes that can crash the parent process on CUDA OOM,
# DLL conflicts, or audio decoder edge cases. Running them in a worker
# subprocess contains those crashes: the worker dies, the parent catches
# the exit code and returns an error JSON without bringing Nunba down.

from .gpu_worker import ToolWorker  # noqa: E402

_stt_tool = ToolWorker(
    tool_name='whisper',
    tool_module='integrations.service_tools.whisper_tool',
    vram_budget='whisper_base',
    output_subdir='stt',   # not used — STT doesn't generate files
    engine='whisper',
    startup_timeout=60.0,
    request_timeout=180.0,  # long audio files can take a while
    idle_timeout=300.0,     # free the model after 5 min idle
)


def _run_engine_chain(audio_path: str, language: str = None,
                      model_size: Optional[str] = None,
                      closed: bool = False) -> str:
    """Try each STT engine in priority order; return the first that answers.

    Engine priority: faster-whisper → sherpa-onnx → openai-whisper.
    ``model_size`` is the faster-whisper size the parent decided for this
    worker (see ``_stt_call``); the other engines pick their own.

    Returns JSON string with 'text' and 'language' keys.  Callers should go
    through _transcribe_impl, which post-filters this result.
    """
    # 1. Try faster-whisper (preferred — CTranslate2, 4x faster, multilingual)
    try:
        import faster_whisper  # noqa: F401
        result = _faster_whisper_transcribe(audio_path, language, model_size,
                                            closed=closed)
        if result:
            return result
    except ImportError:
        logger.debug("_transcribe_impl: swallowed ImportError")
    except Exception as e:
        logger.warning(f"faster-whisper failed, trying fallback: {e}")

    # 2. Try sherpa-onnx (lightweight ONNX, no PyTorch)
    still_downloading = False
    no_model_for_language = False
    try:
        import sherpa_onnx  # noqa: F401

        model_name = select_whisper_model(language)

        # select_whisper_model() answers in TWO namespaces — a sherpa key from
        # _SHERPA_MODELS, or a faster-whisper size like "large-v3" (its own
        # docstring says so).  Only the former means anything here: handing a
        # faster-whisper size to _get_sherpa_recognizer evaluates
        # _SHERPA_MODELS["large-v3"] -> KeyError, which _sherpa_transcribe
        # swallows into a warning and returns None — silently disabling this
        # whole engine rather than falling back inside it.
        #
        # Live 2026-08-04 on a shipped build: 582 such failures in 19.5 minutes,
        # one every ~2s, while sherpa-onnx 1.12.29 was installed and healthy and
        # BOTH neighbouring engines were unavailable (faster-whisper raised
        # ImportError on a partially-initialised ctranslate2; openai-whisper was
        # not installed).  The one working engine was the one this disabled, so
        # STT returned nothing at all.
        #
        # This is the same membership test select_whisper_model already applies
        # to its own sherpa branch, and "whisper-tiny" is the multilingual
        # default this module already falls back to just below and at the
        # transcribe-retry site.
        if model_name not in _SHERPA_MODELS:
            model_name = "whisper-tiny"

        # An English-only model (Moonshine) transcribes only an English
        # speaker (_is_english: the request's language, else the person's
        # from core.user_lang); any other language needs a multilingual
        # Whisper (Moonshine wrote Tamil as English words).
        cfg = _SHERPA_MODELS.get(model_name, {})
        if not _is_english(language) and not cfg.get("multilingual"):
            if _no_multilingual_model_fits():
                # This computer runs only the English-only model: nothing
                # is decoded, and nothing is fetched that cannot run here.
                no_model_for_language = True
            else:
                model_name = "whisper-tiny"

        if no_model_for_language:
            pass
        elif _sherpa_model_cached(model_name):
            result = _sherpa_transcribe(audio_path, model_name)
            if result:
                return result
        else:
            # Never fetched inside the request: the worker crashes on the
            # request timeout (#677) and the mic is deaf until the fetch
            # ends.  It downloads in the background; until it is on disk
            # nothing is transcribed and the page is told why.
            _download_in_background(model_name)
            still_downloading = True
    except ImportError:
        logger.debug("_transcribe_impl: swallowed ImportError")
    except Exception as e:
        logger.warning(f"sherpa-onnx failed, trying openai-whisper: {e}")

    # 3. Fallback: openai-whisper (PyTorch) — the risky path
    result = _legacy_transcribe(audio_path, language)
    if result:
        return result

    if no_model_for_language or still_downloading:
        return json.dumps({'text': '', 'language': 'unknown', 'notice': (
            STT_NO_MODEL_FOR_LANGUAGE_NOTICE if no_model_for_language
            else STT_MODEL_DOWNLOADING_NOTICE)})
    return json.dumps({"error": "No STT engine available (install faster-whisper)"})


def _transcribe_impl(audio_path: str, language: str = None,
                     model_size: Optional[str] = None,
                     closed: bool = False) -> str:
    """Transcribe audio — runs inside the worker subprocess (or in the
    parent, where no worker could be started: _stt_call).

    The ONE place every engine's result is post-filtered.  Both callers reach
    STT through here (`whisper_transcribe` for files, `_transcribe_buffer` for
    the realtime stream that feeds the composer), so the annotation gate covers
    the whole surface and an engine added to the ladder later cannot skip it —
    unlike the per-segment gate, which `_sherpa_transcribe` has never applied.

    Returns JSON string with 'text' and 'language' keys.
    """
    raw = _run_engine_chain(audio_path, language, model_size, closed=closed)
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if 'text' not in payload:
        return raw                       # {"error": ...} — pass through verbatim
    # Text the model was sure of in a window the VAD heard no speech in
    # (_faster_whisper_transcribe, closed utterances only).  The mark is
    # read here and never leaves: the VAD's word does not drop it again.
    model_heard = bool(payload.pop(_MODEL_HEARD_SPEECH, False))
    if model_heard:
        raw = json.dumps(payload)

    # Energy gate, ahead of the text gates: Whisper invents fluent prose from
    # silence and scores it as confident speech, so neither
    # _filter_speech_text (no_speech_prob / avg_logprob) nor
    # _drop_non_speech_text (annotation shape) can see it.  Live 2026-08-17
    # conv 730fa326 answered four phantom utterances on a voice turn
    # ("I'm really happy with the reaction." and three more) whose audio
    # measured 0-86 RMS against a threshold of 400.  Fails open on formats it
    # cannot decode — see _audio_is_silent.
    # sherpa-onnx and openai-whisper have no such mark (sherpa gives no
    # no-speech estimate at all), so their text on such a window is dropped
    # as before.
    if payload.get('text') and not model_heard and _no_speech_in(audio_path):
        logger.info(
            "STT silence gate: dropped %r — the VAD hears no speech in the audio",
            (payload.get('text') or '')[:80])
        payload['text'] = ''
        payload['language'] = 'unknown'
        return json.dumps(payload)

    kept = _drop_non_speech_text(payload.get('text') or '')
    if kept == payload.get('text'):
        return raw                       # untouched → keep the engine's own bytes
    payload['text'] = kept
    if not kept:
        # Same convention the engines already use when their own gate empties a
        # window: don't report a language inferred from non-speech audio.
        payload['language'] = 'unknown'
    return json.dumps(payload)


# The faster-whisper size the live worker was spawned for.  Decided by
# _stt_call at the request that (re)spawns the worker and held for the
# worker's life (and, where no worker could be started and this process
# decodes, for the app's life), so free-VRAM movement between requests cannot flip the
# worker between sizes (each flip is a reload; a size never fetched is a
# download inside the request window, #677).
_stt_worker_size: Optional[str] = None


def _stt_call(req: dict) -> dict:
    """The ONE parent-side entry to the STT worker.

    Every STT request (file transcribe, language detect, the streaming
    buffer) goes through here so each carries the faster-whisper size the
    parent decided for this worker, and the worker's VRAM booking key
    matches that size before the spawn books it.

    It is also the one place that decides WHERE a request is answered.  On
    the worker, always, except where no worker could be started
    (_worker_cannot_start: cx_Freeze on macOS, a missing package, a start
    that ran out of its time).  There this process answers it with the
    worker's own handler (_synthesize: the same engines and post-filter),
    and no worker is started again until the app restarts.  The rule sat in
    whisper_transcribe alone (db59d1ec3), so after one such failure the
    file route decoded in the app while the always-on stream and the
    language detect went on starting a worker: two Whispers again (review
    rv_stt1, probe B2).
    """
    global _stt_worker_size, _stt_worker_cannot_start
    if _stt_worker_cannot_start is None:
        if not _stt_tool.is_alive() or _stt_worker_size is None:
            _stt_worker_size = faster_whisper_model_size()
            _stt_tool.vram_budget = _vram_key_for_size(_stt_worker_size)
        req['model_size'] = _stt_worker_size
        result = _stt_tool.call(req)
        if not _worker_cannot_start(result):
            if (_stt_worker_cannot_start is not None
                    and not result.get('start_failed')):
                # This request was already waiting on the worker when
                # another one's start failed and moved STT into this
                # process; its own start then worked.  Its answer is good,
                # but the worker it started would hold a second model
                # beside the one here until its idle stop (review of
                # 8681582db, rv_stt2, F1: 2 starts, 2 models).
                logger.info("STT: stopping a worker that started after "
                            "speech moved into this process")
                try:
                    _stt_tool.stop()
                except Exception:
                    logger.warning("STT: the late worker did not stop",
                                   exc_info=True)
            return result
        _stt_worker_cannot_start = str(
            result.get('cause') or result.get('error') or 'unknown')
        logger.warning(
            "STT: no worker could be started (%s); speech is decoded in "
            "this process from now on, and no worker is started again "
            "until the app restarts", _stt_worker_cannot_start)
    # One size for the life of whoever holds the model, the worker or this
    # process (review rv_stt2, F2: it was resolved again on every request).
    # So after a start failure the size stays what it was then, until the
    # app restarts: a size chosen later (settings, a freed GPU) is not
    # picked up by the in-process model, where a worker would take it at
    # its next start.
    if _stt_worker_size is None:
        _stt_worker_size = faster_whisper_model_size()
    req.setdefault('model_size', _stt_worker_size)
    try:
        return _synthesize(None, req)
    except Exception as e:
        return {
            'error': (f'STT worker cannot start ({_stt_worker_cannot_start}) '
                      f'and the decode in this process failed: {e}'),
            'cause': _stt_worker_cannot_start, 'start_failed': True}


def whisper_transcribe(audio_path: str, language: str = None) -> str:
    """Transcribe audio file to text, on the STT worker.

    Runs the STT engine chain in a dedicated worker subprocess so that
    CUDA OOM / CTranslate2 crashes / PyTorch DLL segfaults can't kill
    the parent process.  Only where no worker could be started (a build
    that cannot run one, a missing package, a start that ran out of its
    time) is it answered in this process (_stt_call).

    Args:
        audio_path: Path to audio file (WAV, MP3, WebM, etc.)
        language: Optional language code. Auto-detect if None.

    Returns:
        JSON string with 'text' and 'language' keys.
    """
    result = _stt_call({
        'op': 'transcribe',
        'audio_path': audio_path,
        'language': language,
        # An uploaded clip is a whole utterance (the phone route, Nunba's
        # /voice/transcribe, channel voice notes): the same rule as a
        # stream's final, so both hear the same words.
        'closed': 'upload',
    })
    if 'error' in result:
        return json.dumps(result)
    raw = result.get('raw_json', json.dumps(result))
    _audit_transcript(audio_path, raw, language)
    return raw


#: Why no STT worker can start in this build, once a start failed for a
#: reason that does not pass; None while a worker may still run.
_stt_worker_cannot_start = None


def _worker_cannot_start(result: dict) -> bool:
    """True when the worker's answer says no worker can start HERE: a start
    that failed for a reason that will not pass by itself (cx_Freeze on
    macOS: the frozen binary has no ``-m module`` entry, so the child exits
    before it loads a model; a missing package).

    Not a start that may pass (a full disk, a paging file, a worker that
    stopped between start and call: ``transient``): decoding here then would
    load a second model beside the worker's once it is back (review of
    Nunba 713d4658, rv_stt1: two Whispers on the GPU and two bookings after
    a recovered start).  Not a gated model either (``needs_key``): that
    waits for the owner's key, and a decode here would fail on the same
    repo.  And never a worker that started: what failed in it would run
    inside the app."""
    return bool(result.get('start_failed') and not result.get('transient')
                and not result.get('needs_key'))


def _audit_transcript(audio_path: str, raw: str, language: Optional[str]) -> None:
    """One audit-trail line (security.audit_trail) for a finished
    transcription: the words heard and the sha256 of the audio they came
    from, never the audio itself.  The audio is hashed here, not in the
    trail's writer thread, because callers often delete a temporary WAV as
    soon as this returns (a few-second clip hashes in about a millisecond)."""
    try:
        payload = json.loads(raw)
        text = payload.get('text') if isinstance(payload, dict) else None
        if not text:
            return
        from security.audit_trail import current_request_id, record, sha256_file
        sha, size = sha256_file(audio_path)
        record('transcript', direction='in', text=text, ref=str(audio_path),
               sha256=sha, size=size, request_id=current_request_id(),
               language=payload.get('language') or language,
               faster_whisper_size=_stt_worker_size)
    except Exception:
        logger.warning('audit trail: a transcript was not recorded', exc_info=True)


def _detect_language_impl(audio_path: str, model_size: Optional[str] = None) -> str:
    """Language detection — runs inside the worker subprocess (or in the
    parent, where no worker could be started: _stt_call).

    Returns JSON string with 'language' and 'probability' keys.
    """
    # Try faster-whisper first (has built-in language detection)
    try:
        from faster_whisper import WhisperModel  # noqa: F401
        # transcribe() runs the language-detection encode before it returns,
        # so the info is complete without iterating the segments.
        info = _decode_on_faster_whisper(
            model_size or faster_whisper_model_size(),
            lambda model: model.transcribe(audio_path, beam_size=1)[1])
        return json.dumps({
            "language": info.language if info.language else "unknown",
            "probability": round(info.language_probability, 4) if info.language_probability else 0.0,
        })
    except ImportError:
        logger.debug("_detect_language_impl: swallowed ImportError")
    except Exception as e:
        logger.debug(f"faster-whisper language detection failed: {e}")

    try:
        import whisper
        model = _get_whisper_model()
        audio = whisper.load_audio(audio_path)
        audio = whisper.pad_or_trim(audio)
        mel = whisper.log_mel_spectrogram(audio).to(model.device)
        _, probs = model.detect_language(mel)
        lang = max(probs, key=probs.get)
        return json.dumps({
            "language": lang,
            "probability": round(probs[lang], 4),
        })
    except ImportError:
        # No openai-whisper — transcribe with multilingual Whisper and infer
        try:
            import sherpa_onnx  # noqa: F401
            result = _sherpa_transcribe(audio_path, "whisper-tiny")
            if result:
                parsed = json.loads(result)
                return json.dumps({
                    "language": parsed.get("language", "unknown"),
                    "probability": 0.8,
                })
        except Exception:
            logger.exception("_detect_language_impl: swallowed Exception")
        return json.dumps({"error": "Language detection unavailable"})
    except Exception as e:
        return json.dumps({"error": f"Language detection failed: {e}"})


def whisper_detect_language(audio_path: str) -> str:
    """Detect the language of an audio file, on the STT worker (in this
    process only where no worker could be started: _stt_call)."""
    result = _stt_call({
        'op': 'detect_language',
        'audio_path': audio_path,
    })
    if 'error' in result:
        return json.dumps(result)
    return result.get('raw_json', json.dumps(result))


def unload_whisper():
    """Unload all STT models to free memory.

    The models live inside the `_stt_tool` subprocess (see the
    SUBPROCESS ISOLATION section above), so there the authoritative unload
    is stopping that worker.  Where no worker could be started this process
    holds the model itself (_stt_call), and clearing the parent-side
    globals below is what frees it.  The size decided for the in-process
    model is not reset here: it holds until the app restarts.
    """
    # 1. Stop the worker subprocess — the real VRAM release while a worker
    #    holds the model (where this process holds it, step 2 is).
    try:
        _stt_tool.stop()
    except Exception as e:
        logger.warning(f"failed to stop STT worker: {e}")

    # 2. Also clear parent-side caches: populated here where no worker
    #    could be started and this process decodes (_stt_call).
    global _sherpa_recognizer, _sherpa_model_name
    global _whisper_model, _whisper_model_name
    _drop_faster_whisper_model()
    _sherpa_recognizer = None
    _sherpa_model_name = None
    _whisper_model = None
    _whisper_model_name = None

    from .vram_manager import clear_cuda_cache
    clear_cuda_cache()
    logger.info("STT models unloaded")


# ═══════════════════════════════════════════════════════════════
# Streaming STT WebSocket Server (faster-whisper with VAD)
#
# Pattern: same as diarization_server.py — standalone asyncio WebSocket
# server started as a daemon thread by DiarizationService-style manager.
#
# Protocol:
#   Client → Server: binary PCM16 audio chunks (16kHz mono) OR
#                     binary WebM/Opus blobs (auto-detected, converted via ffmpeg)
#   Server → Client: JSON {"text": "...", "language": "en", "is_final": true/false}
#
# The server accumulates audio in a per-connection buffer. When VAD detects
# a speech pause (or buffer exceeds 30s), it transcribes the buffer with
# faster-whisper and sends back the result. Partial results are sent
# every 2s of accumulated audio for low-latency interim display.
# ═══════════════════════════════════════════════════════════════

_stt_ws_server = None
_stt_ws_port = None

STREAM_SAMPLE_RATE = 16000
STREAM_BYTES_PER_SAMPLE = 2
STREAM_CHANNELS = 1
# Transcribe every 2s of audio for interim results
STREAM_CHUNK_SECONDS = 2
STREAM_CHUNK_BYTES = STREAM_SAMPLE_RATE * STREAM_BYTES_PER_SAMPLE * STREAM_CHANNELS * STREAM_CHUNK_SECONDS
# Max buffer before forced transcription (30s)
STREAM_MAX_BUFFER_BYTES = STREAM_SAMPLE_RATE * STREAM_BYTES_PER_SAMPLE * STREAM_CHANNELS * 30
# Realtime guard: interim results re-decode only the most-recent N seconds of
# audio, NOT the whole accumulated buffer.  Without this bound, each interim
# pass at t=Ns re-transcribes all N seconds — O(n²) total work over an
# utterance, so latency grows the longer the user speaks (the live symptom:
# "responding but VERY DELAYED").  Capping the interim window makes per-interim
# cost flat (O(window)) regardless of utterance length.  The FINAL pass (control
# 'final' + MAX_BUFFER force-flush) still decodes the full buffer for accuracy.
STREAM_INTERIM_WINDOW_SECONDS = 6
STREAM_INTERIM_WINDOW_BYTES = (
    STREAM_SAMPLE_RATE * STREAM_BYTES_PER_SAMPLE * STREAM_CHANNELS
    * STREAM_INTERIM_WINDOW_SECONDS
)
# When a stream ends, its last interim/final may still be decoding; the
# handler waits this long for it (the worker's own bound is 180 s).
STREAM_DRAIN_TIMEOUT_S = 30

# ── Server-side VAD pause-finalization (#131) ────────────────────────
# The streaming server finalizes on three signals: an explicit client
# {control:final}, a 30s max-buffer flush, OR — added here — a detected
# end-of-utterance silence.  The first relied entirely on the client being
# smart enough to send {control:final}; a raw-PCM feeder (or a client that
# never signals end-of-speech) would otherwise only ever finalize on the 30s
# overflow.  Energy-based silence detection lets a client that never sends
# {control:final} still finalize on time, without changing the client-driven
# path (both still fire).
STREAM_VAD_RMS_THRESHOLD = 400      # PCM16 RMS below this == silence (speech ~1-5k)
STREAM_VAD_SILENCE_MS = 800         # trailing silence after speech that ends an utterance
# Require this much speech first (ignore leading silence).  One page frame
# (4096 samples, 256 ms) is a word: a child's "yes" or one syllable of a drill
# often fits in it, and at 300 it was forgotten like a click and waited for
# the 30 s flush (rv_1c17 on 1c1792a2f).
STREAM_VAD_MIN_SPEECH_MS = 250
# The pause gate hears the room (owner 2026-11-24: "it shd be adaptive based
# on voice activity and energy").  Speech is sound this many times louder than
# the room's own noise floor, and never quieter than STREAM_VAD_RMS_THRESHOLD:
# that one line is also what _audio_is_silent calls silence (one definition;
# it is what stopped Whisper inventing sentences from 0-173 RMS noise on
# 2026-08-17).  A fixed 400 never saw a pause in a room whose fan sits above
# 400, so every utterance there waited for the 30 s flush.
STREAM_VAD_SPEECH_OVER_FLOOR = 1.4  # speech at 1.5x the room is heard
STREAM_VAD_WARMUP_MS = 1000         # the room is heard this long before any decision
# ...and longer, up to this, while every chunk heard is at or above the
# silence line: a first second that is all speech would otherwise become the
# floor, so "hello" said as the mic opens was never speech (rv_1c17).  The
# first chunk under the silence line (STREAM_VAD_RMS_THRESHOLD) ends the
# warm-up; a room at or above that line (a fan, or a room at 450) ends it
# here, so speech at mic-open there gets its final when the warm-up ends,
# not at its own pause (rv_987c).
STREAM_VAD_WARMUP_MAX_MS = 5000
STREAM_VAD_FLOOR_RISE_MS = 4000     # on chunks that are not speech the floor may at most double this often
STREAM_VAD_ROOM_WINDOW_MS = 20000   # a room louder than the floor for this long becomes the floor
STREAM_VAD_NEAR_FLOOR = 1.2         # only audio this close to the floor is quiet enough to drop
# Cap the per-chunk RMS sum to a bounded tail so the GIL-held Python loop on
# the async STT handler doesn't scale with chunk size (~100ms @ 16kHz).
STREAM_RMS_MAX_SAMPLES = int(os.environ.get('HEVOLVE_STT_RMS_MAX_SAMPLES', '1600'))


def _pcm_rms(pcm: bytes) -> float:
    """Root-mean-square amplitude of PCM16LE mono ``pcm`` (0.0 == digital silence).

    Pure + stdlib-only (``array``) so ``_StreamVadGate`` stays unit-testable
    without numpy / faster-whisper loaded.  Single source for "how loud is this
    chunk" — the handler calls this, not its own inline RMS.
    """
    n = len(pcm) - (len(pcm) % 2)
    if n <= 0:
        return 0.0
    samples = array.array('h')
    samples.frombytes(pcm[:n])
    if not samples:
        return 0.0
    # Bound the GIL-held sum to a recent tail — end-of-utterance VAD only needs
    # recent energy, and an unbounded per-chunk loop on the async handler would
    # grow with chunk size.
    if len(samples) > STREAM_RMS_MAX_SAMPLES:
        samples = samples[-STREAM_RMS_MAX_SAMPLES:]
    acc = 0
    for s in samples:
        acc += s * s
    return math.sqrt(acc / len(samples))


def _pcm_peak_rms(pcm: bytes, window_samples: int = STREAM_RMS_MAX_SAMPLES) -> float:
    """Highest windowed RMS across ``pcm`` — "was there speech ANYWHERE?".

    The whole-file counterpart to _pcm_rms, which answers a different question
    and must not be used here: _pcm_rms reads only the trailing
    STREAM_RMS_MAX_SAMPLES (~100ms), because end-of-utterance VAD only cares
    about recent energy.  On a file, that would score speech ending in a quiet
    tail as silence.

    A single RMS over the whole file is also wrong: 2s of speech inside 30s of
    silence averages below the threshold, so a real utterance would be dropped.
    Peak-over-windows has neither failure — it asks whether ANY window carried
    speech energy.

    Same units and threshold as _pcm_rms (PCM16LE mono, compare against
    STREAM_VAD_RMS_THRESHOLD), so there is one definition of "how loud is
    silence" in this module.
    """
    n = len(pcm) - (len(pcm) % 2)
    if n <= 0:
        return 0.0
    samples = array.array('h')
    samples.frombytes(pcm[:n])
    if not samples:
        return 0.0
    win = max(1, int(window_samples))
    peak = 0.0
    for start in range(0, len(samples), win):
        chunk = samples[start:start + win]
        if not chunk:
            break
        acc = 0
        for s in chunk:
            acc += s * s
        rms = math.sqrt(acc / len(chunk))
        if rms > peak:
            peak = rms
    return peak


def _audio_is_silent(audio_path: str) -> bool:
    """True when ``audio_path`` carries no speech-level energy in any window.

    Whisper invents fluent, grammatical sentences from silence and scores them
    as confident speech, so neither existing gate catches them:
    _filter_speech_text keys on no_speech_prob / avg_logprob, and
    _drop_non_speech_text keys on annotation shape (brackets, music notes).
    Live 2026-08-17 conv 730fa326 answered four such phantom utterances on a
    voice turn; the inputs measured 0-86 RMS against a threshold of 400.

    FAILS OPEN.  Only WAV is decoded here (stdlib ``wave``); whisper_transcribe
    also accepts WebM/MP3, and calling an undecodable container "silent" would
    swallow real speech.  Anything unreadable returns False so the transcript
    survives.  The realtime path already converts container chunks to PCM16
    via ffmpeg (_container_to_pcm) and wraps them in WAV, and the file path
    writes WAV temp files, so the common cases are covered.
    """
    try:
        with wave.open(audio_path, 'rb') as w:
            if w.getsampwidth() != 2:
                return False          # not PCM16 — _pcm_peak_rms assumes it
            channels = w.getnchannels() or 1
            pcm = w.readframes(w.getnframes())
    except Exception:
        return False
    if not pcm:
        return False
    if channels > 1:
        # Take one channel; interleaved frames are channel-major per sample.
        samples = array.array('h')
        samples.frombytes(pcm[:len(pcm) - (len(pcm) % 2)])
        pcm = samples[::channels].tobytes()
    return _pcm_peak_rms(pcm) < STREAM_VAD_RMS_THRESHOLD


class _StreamVadGate:
    """Energy-based end-of-utterance detector for the streaming STT server.

    Pure decision logic (no I/O, no model) so it is unit-testable in isolation:
    feed each chunk's RMS energy + duration; ``update`` returns True exactly
    once per utterance — when enough speech has been seen AND a trailing
    silence gap then exceeds the threshold.  Fires once, then re-arms on the
    next speech (auto-reset), so continued silence does not re-fire.

    What counts as speech follows the room.  For its first
    STREAM_VAD_WARMUP_MS the gate only listens: the floor is the quietest
    chunk heard, and those chunks are then judged against the line that floor
    sets (so a stream that opens on a fan never finalizes the fan).  While
    every chunk so far is at or above the silence line it listens on, up to
    STREAM_VAD_WARMUP_MAX_MS, so speech from the moment the mic opens is
    judged against the quiet after it, not taken for the room.  After
    that the floor drops at once to any quieter chunk and rises, at most 2x
    per STREAM_VAD_FLOOR_RISE_MS, only on chunks that are not speech, so
    speech never lifts the line over itself; a room that stays louder than
    the floor for STREAM_VAD_ROOM_WINDOW_MS (a fan switched on) becomes the
    floor.  Speech is STREAM_VAD_SPEECH_OVER_FLOOR times the floor and never
    under ``rms_threshold``, the line _audio_is_silent also uses.
    """

    def __init__(self, rms_threshold: float = STREAM_VAD_RMS_THRESHOLD,
                 silence_ms: float = STREAM_VAD_SILENCE_MS,
                 min_speech_ms: float = STREAM_VAD_MIN_SPEECH_MS):
        self.rms_threshold = rms_threshold
        self.silence_ms = silence_ms
        self.min_speech_ms = min_speech_ms
        self._speech_ms = 0.0
        self._silence_ms = 0.0
        self._floor = None
        self._heard_ms = 0.0
        # (rms, ms) heard while the room is learned, judged when the warm-up
        # ends; None once it has.
        self._warmup = []
        self._room = deque()        # (rms, ms) of the last STREAM_VAD_ROOM_WINDOW_MS
        self._room_ms = 0.0

    def speech_line(self) -> float:
        """The RMS at or above which a chunk is speech in this room now."""
        if self._floor is None:
            return self.rms_threshold
        return max(self.rms_threshold, self._floor * STREAM_VAD_SPEECH_OVER_FLOOR)

    @property
    def floor(self) -> Optional[float]:
        """The room's floor now (None before the first chunk)."""
        return self._floor

    def near_floor(self, rms: float, floor: Optional[float] = None) -> bool:
        """Quiet enough to be the room itself: nothing here is speech by any
        line this module uses, so it may be dropped while nobody speaks.
        ``floor`` is the room's floor to judge by; left out, the floor now."""
        if floor is None:
            floor = self._floor if self._floor is not None else 0.0
        return rms < max(self.rms_threshold, floor * STREAM_VAD_NEAR_FLOOR)

    @property
    def heard_speech(self) -> bool:
        """Speech has been heard since the last final."""
        return self._speech_ms > 0

    def update(self, rms: float, chunk_ms: float) -> bool:
        """Feed one audio chunk. Returns True iff this chunk completes an
        end-of-utterance pause (speech seen, then silence ≥ threshold)."""
        self._heard_ms += chunk_ms
        self._room.append((rms, chunk_ms))
        self._room_ms += chunk_ms
        while self._room and self._room_ms - self._room[0][1] >= STREAM_VAD_ROOM_WINDOW_MS:
            self._room_ms -= self._room.popleft()[1]
        if self._warmup is not None:
            self._floor = rms if self._floor is None else min(self._floor, rms)
            self._warmup.append((rms, chunk_ms))
            if self._heard_ms < STREAM_VAD_WARMUP_MS:
                return False
            if (self._floor >= self.rms_threshold
                    and self._heard_ms < STREAM_VAD_WARMUP_MAX_MS):
                return False   # all loud so far: wait for a quieter chunk
            # The room is heard: judge what came in meanwhile by its line.
            # Ended by the chunk that reaches the warm-up, whatever its size
            # (the page sends 256 ms frames, which never land on 1000 ms).
            line, fired = self.speech_line(), False
            heard, self._warmup = self._warmup, None
            for r, ms in heard:
                fired = self._account(r >= line, ms) or fired
            return fired
        is_speech = rms >= self.speech_line()
        if rms < self._floor:
            self._floor = rms
        elif not is_speech:
            self._floor = min(self._floor * 2 ** (chunk_ms / STREAM_VAD_FLOOR_RISE_MS), rms)
        if self._room_ms >= STREAM_VAD_ROOM_WINDOW_MS - chunk_ms:
            self._floor = max(self._floor, min(r for r, _ in self._room))
        return self._account(is_speech, chunk_ms)

    def _account(self, is_speech: bool, chunk_ms: float) -> bool:
        """Speech/silence bookkeeping for one judged chunk."""
        if is_speech:
            self._speech_ms += chunk_ms
            self._silence_ms = 0.0
            return False
        # Silence only counts after speech, so leading silence never
        # finalizes an empty buffer.  Speech too short to be an utterance (a
        # click) is forgotten after the same pause, instead of holding the
        # stream in "speech heard" until the 30 s flush.
        if self._speech_ms <= 0:
            return False
        self._silence_ms += chunk_ms
        if self._silence_ms >= self.silence_ms:
            fired = self._speech_ms >= self.min_speech_ms
            self.reset()  # one final per utterance; next speech re-arms
            return fired
        return False

    def reset(self):
        """Forget the utterance (what the room sounds like is kept)."""
        self._speech_ms = 0.0
        self._silence_ms = 0.0
        if self._warmup is not None:
            self._warmup = []


async def _emit_final(websocket, audio_buffer, stt_lang, call_id, user_id,
                      kind: str = 'final') -> bool:
    """Transcribe the FULL accumulated buffer and emit one final result.

    Single source for finalization, shared by the {control:final}, 30s
    max-buffer flush, and VAD pause-finalize paths so all three behave
    identically (no parallel finalization logic — #131 Gate-2/4).  Returns
    whether a non-empty transcription was sent.  Caller resets the buffer +
    VAD gate (those are caller-local).

    The learner's read of the utterance's PCM (``pcm``, handed to
    _maybe_ingest_audio_sensor below) comes BEFORE the transcribe:
    _transcribe_buffer reads the buffer for the STT worker and then, on
    this final path (keep_buffer=False) and when the buffer holds at least
    1 s of audio, EMPTIES it.  Both reads see the same bytes.  From
    fd3cbe670 (2026-06-20) until
    2026-10-29 the learner's read came after the transcribe, so every
    final handed the ingest b'' and it returned at its first line: no mic
    audio reached HevolveAI through this producer, while the unit tests
    called the ingest directly with audio and stayed green.  Guarded by
    test_whisper_stream_call_id.FinalizeFeedsTheLearnerTheUtteranceTest,
    which pins the learner's bytes equal to the WAV the STT worker read.
    """
    import asyncio
    import functools
    loop = asyncio.get_running_loop()
    pcm = audio_buffer.getvalue()
    # On a thread, not the loop: the loop also reads every stream's audio and
    # answers its keepalive, and a decode held it (owner's mic 2026-11-24
    # 14:39: audio arrived in bursts, then the socket closed unseen).  The STT
    # worker client queues concurrent calls under its own lock.
    text, lang = await loop.run_in_executor(None, functools.partial(
        _transcribe_buffer, audio_buffer, language=stt_lang, kind=kind))
    # Non-speech annotations must not leave the server.  The WS streaming legs
    # were the only STT routes that never passed through this gate — it was
    # wired solely into the enqueue path — so "(clippers clacking)" and friends
    # reached the SPA composer verbatim via setInputMessage (Nunba
    # Demopage.js:3156).  Reuses the canonical filter; do not reimplement.
    text = _drop_non_speech_text(text)
    notice = _stt_last_notice
    if text:
        await websocket.send(json.dumps({
            'text': text, 'language': lang, 'is_final': True,
        }))
        _maybe_enqueue_call_segment(call_id, user_id, text, lang, True)
        # Feed this finalized mic segment to HevolveAI's world model for
        # continual learning. The bridge call does a SYNCHRONOUS HTTP POST and
        # the consent lookup reads the DB, so both run on the default executor
        # to avoid blocking the realtime STT event loop. ``pcm`` is the
        # snapshot taken above, before the transcribe emptied the buffer.
        #
        # INTENT REVERSAL (owner, 2026-09-10). This was gated on call_id "so
        # the push-to-talk chat mic is untouched". The owner has since directed
        # that existing consent must not be re-litigated as friction, so the
        # chat mic now feeds learning too, behind the SAME consent the voice
        # agents already require. The gate moved into
        # _maybe_ingest_audio_sensor, where it can read ConsentService off the
        # event loop. A call stream's speaker needs the same consent (see
        # _maybe_ingest_audio_sensor). The
        # call-segment enqueue above stays keyed by call_id: a chat-mic segment
        # belongs to no call, so there is nothing to file it under.
        loop.run_in_executor(
            None, _maybe_ingest_audio_sensor,
            call_id, user_id, pcm, text, lang)
        # Which voice said it, for the person's voice window (the one place,
        # core.resonance_identifier; a hint for the agent's turn, never a
        # gate).  The phone's transcribe route already does this; the desktop
        # mic's stream never did, so nothing it heard reached the window.  A
        # call's speakers are told apart by the diarization sidecar instead.
        if user_id and not call_id:
            loop.run_in_executor(None, _hear_voice, user_id, pcm, text)
    elif user_id and not call_id and _phones_wanted(user_id):
        # A finished utterance Whisper wrote no words for still goes to the
        # phonetic model while the person's agent works on speech: a soft or
        # short child sound reaches the agent as sounds, on a line with no
        # words (design asr_nothing_missed v3, B1).  Nothing is sent to the
        # page; voiceprint.hear keeps the line only when there are sounds.
        loop.run_in_executor(None, _hear_voice, user_id, pcm, '')
        if notice:
            await websocket.send(json.dumps({'notice': notice}))
    elif notice:
        # Nothing was heard, and the worker said why in plain words (the
        # voice model is still downloading).  Its own message, never a
        # transcript, so no page takes it for speech.
        await websocket.send(json.dumps({'notice': notice}))
    return bool(text)


def _phones_wanted(user_id) -> bool:
    """phonetic_tool.phones_wanted for this stream's person: a failure means
    no phones, never a failed final."""
    try:
        from integrations.service_tools.phonetic_tool import phones_wanted
        return phones_wanted(str(user_id))
    except Exception:
        logger.warning('STT stream: could not tell whether phones are wanted',
                       exc_info=True)
        return False


def _hear_voice(user_id, pcm: bytes, words: str) -> None:
    """Tell apart the voice of one finalized mic utterance (PCM16 16 kHz
    mono, in memory: nothing is written) for ``user_id``'s voice window."""
    try:
        from core.resonance_identifier import ResonanceIdentifier
        ResonanceIdentifier().hear_voice(str(user_id), pcm, words)
    except Exception:
        logger.warning('STT stream: the voice was not told apart', exc_info=True)


def _ws_path(websocket) -> str:
    """Best-effort URL-path extractor across websockets lib versions.

    websockets 11+ moved the request to ``websocket.request.path``;
    earlier versions exposed ``websocket.path`` directly.  We probe
    both and fall back to empty string when neither is available.
    Never raises.
    """
    for getter in (
        lambda ws: ws.request.path,
        lambda ws: ws.path,
    ):
        try:
            val = getter(websocket)
            if isinstance(val, str):
                return val
        except Exception:
            continue
    return ''


def _parse_call_context(ws_path: str) -> tuple:
    """Parse ``?call_id=<id>&user_id=<u>`` from a WS request path.

    UNIF-G7 / W1.7 Producer C — the RN mic stream (and any other
    browser/mobile audio source) opens the streaming-STT WebSocket
    with these query params attached when the audio belongs to a
    voice room.  Without the params, behavior is unchanged (today's
    one-shot transcription clients still work).

    Returns ``(call_id, user_id)`` — either may be ``None``.  Never
    raises.
    """
    if not ws_path:
        return (None, None)
    from urllib.parse import urlparse, parse_qs
    try:
        parsed = urlparse(ws_path)
        qs = parse_qs(parsed.query or '')
        call_id = (qs.get('call_id') or [None])[0]
        user_id = (qs.get('user_id') or [None])[0]
        return (call_id or None, user_id or None)
    except Exception:
        return (None, None)


def _maybe_enqueue_call_segment(
    call_id: Optional[str],
    user_id: Optional[str],
    text: str,
    lang: str,
    is_final: bool,
) -> None:
    """If the WS client opted in via ``?call_id=`` AND this is a final
    segment, land it in the canonical per-call queue so the
    AgentBridgeWorker can drain it (UNIF-G3 / W1.2 consumer).

    Single canonical writer for browser/mobile-mic-driven transcripts —
    same sink as the future Discord-voice-recv (Producer A) and
    LiveKit-RTC (Producer B) audio paths.  No parallel queue.

    Best-effort: never raises out of the WS handler hot path.
    """
    if not call_id or not is_final or not text:
        return
    try:
        enqueue_stt_segment(call_id, {
            'text': text,
            'lang': lang,
            'author_id': user_id or 'unknown',
            'is_final': True,
            # t0/t1/speaker stay None — RN mic stream is single-speaker
            # by definition (the user typing into the SPA); future
            # multi-speaker producers will set speaker.
        })
    except Exception as e:
        logger.debug(
            "whisper_tool._maybe_enqueue_call_segment failed "
            "(call=%s): %s", call_id, e)


def _mic_learning_consented(user: str, ask: bool = True) -> bool:
    """True when ``user`` holds the consent the voice agents already require.

    Mirrors security/hive_guardrails.py for require_consent goals: the SAME
    consent type ('data_access') and scope ('*'), so a user who has granted the
    speech-therapy or spoken-English agent its microphone consent is not asked
    a second time. On a deny it files the pending ask exactly as the screen
    channel does (vision_service._start_screen_capture): request_consent
    dedupes and re-emits ONE card, so the UserConsent UI shows a single ask and
    granting it takes effect on the next utterance.

    ``ask=False`` checks without filing the ask: a call speaker's id (a
    Discord user, a LiveKit participant) may name no local person, so an ask
    filed for it would be a pending row nobody can answer.

    FAIL-CLOSED: any error in the consent machinery means no ingest. A child's
    voice is not fed to learning on a guess.
    """
    try:
        from integrations.social.consent_service import ConsentService
        from integrations.social.models import db_session
        with db_session(commit=True) as db:
            if ConsentService.check_consent(db, str(user), 'data_access',
                                            scope='*'):
                return True
            if ask:
                ConsentService.request_consent(db, str(user), 'data_access',
                                               scope='*')
            return False
    except Exception as e:
        logger.debug("whisper_tool mic-learning consent check failed "
                     "(user=%s): %s", user, e)
        return False


def _maybe_ingest_audio_sensor(
    call_id: Optional[str],
    user_id: Optional[str],
    pcm_bytes: bytes,
    transcript: str,
    lang: str,
) -> None:
    """Feed a finalized mic segment (raw PCM16 16kHz mono + its transcript) to
    HevolveAI's world model for continual learning.

    This is the producer for the audio sensor path: live mic PCM otherwise
    lands only in the STT queue (_maybe_enqueue_call_segment) and never
    reaches the embodied learner.  It rides the EXISTING
    WorldModelBridge.ingest_sensor_batch -> /v1/sensor/ingest (audio) transport
    using the unified SensorReading schema (sensor_model.py 'audio') -- no new
    bridge method, no new endpoint, no parallel path.  The bridge maps the
    transcript onto the request's ``text`` field, which is what lets the
    learner ground the spoken WORD and not only the sound.

    Who is heard, and on whose consent:
      * Call stream (``call_id`` set): the speaker is the WS ``user_id``,
        and a call carries OTHER people's voices (the Discord receiver and
        the LiveKit subscriber forward every remote speaker).  Ingested only
        when that speaker holds the same consent, checked without filing an
        ask; a call stream with no speaker is skipped.  Until 2026-10-31 a
        call was ingested with no consent lookup, which cost nothing only
        because every final reached here as b'' until 5aa2c905f.
      * Chat mic (``call_id`` None): ingested only when the speaker's user
        holds the consent checked by _mic_learning_consented. The user is the
        WS ``user_id`` param when the client sends one, else the boot-declared
        owner (HEVOLVE_OWNER_USER_ID). That fallback is bounded: the STT server
        binds 127.0.0.1 only (start_stt_stream_server), so an identity-less
        connection is a process on the owner's own machine, the same trust
        source hive_guardrails uses for daemon goals. With no owner declared
        it skips rather than guesses. The reading records where the identity
        came from (``identity_source``, also folded into ``sensor_id``) so an
        owner-attributed segment stays identifiable later.
      * HEVOLVE_MIC_LEARNING=0 switches the chat-mic path off; call streams
        are unaffected by it.

    One learner session per speaker: HevolveAI pairs each post with the
    previous post of the same session, and the bridge builds the session
    from ``sensor_id``, so the speaker is part of ``sensor_id``
    (``mic_<call_id>_<speaker>`` for a call, ``mic_<identity_source>_
    <speaker>`` for the chat mic).  A per-call id blended every speaker of a
    call into one voice (owner, 2026-10-31: without knowing who is who it
    cannot attend to each speaker).  ``<speaker>`` is
    security.edge_privacy.pseudonym (salted, stable on this node), never the
    raw user or platform id.

    Runs on a thread-pool executor (the bridge call does a blocking HTTP POST
    and the consent check reads the DB); best-effort, never raises out of the
    WS handler hot path.
    """
    if not pcm_bytes:
        return
    if call_id:
        if not user_id:
            return
        subject, identity_source = str(user_id), 'call'
        if not _mic_learning_consented(subject, ask=False):
            return
        sensor_prefix = f'mic_{call_id}'
    else:
        if os.environ.get('HEVOLVE_MIC_LEARNING', '1') == '0':
            return
        if user_id:
            subject, identity_source = str(user_id), 'ws_param'
        else:
            owner = os.environ.get('HEVOLVE_OWNER_USER_ID')
            if not owner:
                return
            subject, identity_source = str(owner), 'owner_fallback'
        if not _mic_learning_consented(subject):
            return
        sensor_prefix = f'mic_{identity_source}'
    try:
        import base64
        from security.edge_privacy import pseudonym
        sensor_id = f"{sensor_prefix}_{pseudonym(subject, 'mic.speaker')}"
        from integrations.agent_engine.world_model_bridge import (
            get_world_model_bridge)
        from integrations.robotics.sensor_model import SensorReading
        reading = SensorReading(
            sensor_id=sensor_id,
            sensor_type='audio',
            data={
                'pcm_base64': base64.b64encode(pcm_bytes).decode('ascii'),
                'sample_rate': STREAM_SAMPLE_RATE,
                'channels': 1,
                'stream_source': 'mic',
                'transcript': transcript,
                'lang': lang,
                'identity_source': identity_source,
            },
        )
        get_world_model_bridge().ingest_sensor_batch([reading.to_dict()])
    except Exception as e:
        logger.debug(
            "whisper_tool._maybe_ingest_audio_sensor failed "
            "(subject=%s): %s", subject, e)


async def _stt_stream_handler(websocket):
    """Handle a single streaming STT WebSocket connection.

    Accepts:
      - Raw PCM16 16kHz mono binary frames
      - WebM/Opus blobs (auto-converted to PCM via temp file + faster-whisper)
      - JSON {"control": "reset"} to clear buffer
      - JSON {"control": "final"} to force final transcription

    Sends back:
      - {"text": "...", "language": "en", "is_final": false} for interim
      - {"text": "...", "language": "en", "is_final": true} for final (pause detected)

    Optional UNIF-G7 hook (Producer C):
      The connection URL MAY include ``?call_id=<id>&user_id=<u>``.
      When present, every final segment is ALSO landed in the per-call
      STT queue (whisper_tool.enqueue_stt_segment) so the
      AgentBridgeWorker can drain it and emit the meet_copilot card.
      Absence of the params preserves today's behavior exactly — RN
      one-shot transcription clients are unaffected.

    CRASH ISOLATION:
      - Model crashes are isolated while a worker runs: _transcribe_buffer
        goes through _stt_call, whose worker call handles subprocess
        crashes and returns empty strings on failure.  Where no worker
        could be started the decode is in this process, and a C-level
        crash in it is not isolated.
      - Protocol-level code (websocket frames, VAD, buffering) runs
        in the daemon thread with an outer try/except (below) so
        Python exceptions are caught and the connection closes cleanly.
      - Remaining risks are C-level crashes in the websockets library
        or audio decoders — low-probability and would require moving
        the entire server into a subprocess with per-frame IPC, which
        costs realtime latency. Deferred until evidence of actual crashes.
    """
    import io
    import tempfile
    import numpy as np

    audio_buffer = io.BytesIO()
    last_transcribe_size = 0
    # Server-side VAD: auto-finalizes on a detected end-of-utterance silence
    # so finalization no longer depends solely on the client sending
    # {control:final} (#131).  Re-arms after each final.
    vad = _StreamVadGate()
    # Connection-level forced language, honoured from a {"type":"config",
    # "language":"<code>"} control message (the docstring's promise — the code
    # previously ignored it).  None => faster-whisper auto-detects per utterance.
    stt_lang = None
    # UNIF-G7 Producer C: extract optional call context from the
    # WS request path.  When absent (call_id is None), the
    # _maybe_enqueue_call_segment helper degrades to a no-op so plain
    # transcription clients see ZERO behavior change.
    call_id, user_id = _parse_call_context(_ws_path(websocket))
    import asyncio
    import functools
    # A mic that stays open (one the page opened by itself) is not
    # push-to-talk: nobody releases it, so its utterance ends at a pause, as a
    # call's does.  The stream says so in its {type:config, continuous:true}.
    continuous = False
    # The reader never waits on a decode (owner's mic 2026-11-24 14:39: audio
    # arrived in bursts and the socket closed unseen).  Interims run one at a
    # time beside it, a window it could not start is skipped for a newer one;
    # finals run beside it too and leave in the order spoken.
    interim_task = None
    final_task = None
    received = 0
    ended_by = None
    # (bytes, rms) of each chunk now in audio_buffer, for a stream that ends
    # at pauses: what may be dropped while nobody speaks is decided per chunk.
    held = deque()
    # Which utterance is open (counted from 0), and the one the page was last
    # shown words for by an interim.  An utterance it was shown words for
    # always ends on the page: with its final's words, or, when it ends with
    # none kept (nothing left after the gates, only the room, dropped), with
    # {"text": "", "is_final": true}.  Without that the page kept the last
    # interim on screen for good (rv_livemic MF-1, 2026-11-29).  Every page
    # reader skips a final with no text (Nunba useSpeechRecognition and
    # Demopage both guard on the text); only the live words read it.
    shown = {'utterance': 0, 'words_for': None}

    def _words_shown(utterance):
        shown['words_for'] = utterance

    def _close_utterance():
        utterance = shown['utterance']
        shown['utterance'] += 1
        return utterance

    async def _end_shown(utterance, sent_words):
        if shown['words_for'] != utterance:
            return
        shown['words_for'] = None
        if not sent_words:
            try:
                await websocket.send(json.dumps({'text': '', 'is_final': True}))
            except Exception as e:
                logger.debug(f"STT stream: an utterance's end was not sent: {e}")

    def _finalize(buf, kind):
        # ``kind``: how the utterance ended ('client': the page ended it;
        # 'pause': the gate heard a pause; 'flush': the buffer reached its
        # most), carried to the decode's log line.
        nonlocal final_task
        # A final leaves after the final before it and after any interim
        # still decoding, so a stale interim never lands after its final.
        before = [t for t in (final_task, interim_task) if t is not None]
        lang_now = stt_lang
        utterance = _close_utterance()

        async def _run():
            if before:
                await asyncio.gather(*before, return_exceptions=True)
            sent = False
            try:
                sent = await _emit_final(websocket, buf, lang_now, call_id,
                                         user_id, kind=kind)
            except Exception as e:
                logger.warning(f"STT stream: a final was not sent: {e}")
            await _end_shown(utterance, sent)

        final_task = asyncio.ensure_future(_run())

    def _drop_utterance():
        # The open utterance is dropped undecoded (only the room was held, or
        # the page reset): its shown words come off the page, in order after
        # anything still being decoded.
        nonlocal final_task
        before = [t for t in (final_task, interim_task) if t is not None]
        utterance = _close_utterance()

        async def _run():
            if before:
                await asyncio.gather(*before, return_exceptions=True)
            await _end_shown(utterance, False)

        final_task = asyncio.ensure_future(_run())

    logger.info("STT stream opened (%s)", 'call' if call_id else 'mic')
    try:
        async for message in websocket:
            # Control messages (JSON)
            if isinstance(message, str):
                try:
                    ctrl = json.loads(message)
                    if ctrl.get('control') == 'reset':
                        _drop_utterance()
                        audio_buffer = io.BytesIO()
                        held.clear()
                        last_transcribe_size = 0
                        vad.reset()
                        continue
                    if ctrl.get('control') == 'final':
                        # Force final transcription of remaining buffer.
                        # A stream that ends utterances at pauses (a mic left
                        # open, a call) holds only the room between them: the
                        # quiet trim keeps anything louder.  When every chunk
                        # it holds is near the room's floor, a client final
                        # ends nothing, and that audio is dropped, not decoded
                        # (#289 rv_2e86 F2: the chat page ends the open
                        # utterance each time the agent starts speaking, and a
                        # fan at RMS 600 passed the 400 silence gate into the
                        # model's own filters).  A voice under the speech line
                        # is not near the floor and is still decoded (rv_4594);
                        # push-to-talk holds no room levels and decodes as
                        # before.  Each chunk is judged at its loudest 100 ms
                        # and against the lowest floor the room had while this
                        # audio was held, never the floor a soft voice under
                        # the speech line has lifted toward itself (hartos-17
                        # on 0c7673852: a syllable early in a frame, and a
                        # quiet voice over a fan, read as the room).  A noise
                        # that starts while quieter room audio is still held (a
                        # fan switched on) is judged against that quieter room
                        # and decoded, as before 0c7673852, until the held
                        # window has turned over: energy alone cannot tell a new
                        # fan from a soft voice, and dropping the voice loses
                        # the person's words.
                        floors = [f for _, _, _, f in held if f is not None]
                        room = min(floors) if floors else None
                        room_only = (
                            (call_id or continuous)
                            and sum(n for n, _, _, _ in held) == audio_buffer.getbuffer().nbytes
                            and all(vad.near_floor(loudest, room) for _, _, loudest, _ in held))
                        if not room_only:
                            _finalize(audio_buffer, 'client')
                        else:
                            # Counted beside "STT unheard utterance": how often
                            # this loudness line drops a final before any model
                            # hears it (the owner decides the 'client' kind from
                            # these counts; hartos-91 on 603717b6d).
                            logger.info(
                                "STT room-only hold dropped (%s): %.1f s held",
                                'call' if call_id else 'client',
                                audio_buffer.getbuffer().nbytes
                                / (2.0 * STREAM_SAMPLE_RATE))
                            _drop_utterance()
                        audio_buffer = io.BytesIO()
                        held.clear()
                        last_transcribe_size = 0
                        vad.reset()
                        continue
                    if ctrl.get('type') == 'config':
                        # Honour the documented {type:config, language} message:
                        # set the forced language once for this connection.
                        _cfg_lang = ctrl.get('language')
                        if _cfg_lang:
                            stt_lang = _cfg_lang
                        if ctrl.get('continuous') is True:
                            continuous = True
                        continue
                except (json.JSONDecodeError, ValueError):
                    logger.debug("_stt_stream_handler: swallowed json.JSONDecodeError, ValueError", exc_info=True)
                continue

            # Binary audio data
            if not isinstance(message, (bytes, bytearray)):
                continue

            # Detect format: WebM/Opus starts with 0x1A45DFA3 (EBML header)
            # or "OggS" (Ogg container). Raw PCM has no header.
            is_container = (
                message[:4] == b'\x1a\x45\xdf\xa3' or  # WebM/Matroska
                message[:4] == b'OggS' or               # Ogg/Opus
                message[:4] == b'RIFF'                   # WAV
            )

            if is_container:
                # Decoded to PCM16 16 kHz mono by ffmpeg; a chunk it cannot
                # decode adds nothing (container bytes are not samples)
                chunk_pcm = _container_to_pcm(message) or b''
            else:
                # Raw PCM16 mono 16kHz
                chunk_pcm = bytes(message)
            if chunk_pcm:
                audio_buffer.write(chunk_pcm)
                received += len(chunk_pcm)

            buf_size = audio_buffer.getbuffer().nbytes

            # Force transcription if buffer exceeds max
            if buf_size >= STREAM_MAX_BUFFER_BYTES:
                _finalize(audio_buffer, 'flush')
                audio_buffer = io.BytesIO()
                held.clear()
                last_transcribe_size = 0
                vad.reset()
                continue

            # VAD pause-finalize: when this chunk completes an end-of-utterance
            # silence, flush a final immediately (don't wait for the client's
            # {control:final} or the 30s overflow).  Energy on the decoded PCM
            # of THIS chunk; chunk_ms = bytes / (16kHz * 2 bytes/ms).
            #
            # GATED to streams nobody releases: voice-room calls (call_id
            # present) and a mic that stays open (continuous).  The
            # push-to-talk chat mic finalizes client-side via {control:final}
            # on mic-release; the client fires onResult (which submits) on
            # every is_final, so an auto-final on a mid-utterance thinking
            # pause would split one utterance into two chat submissions.  An
            # open mic has no release: without this its only final was the
            # 30 s flush (owner 2026-11-24, "Nunba, hello" could wait 30 s).
            if (call_id or continuous) and chunk_pcm:
                chunk_ms = len(chunk_pcm) / (
                    STREAM_SAMPLE_RATE * STREAM_BYTES_PER_SAMPLE / 1000.0)
                rms = _pcm_rms(chunk_pcm)
                # Each held chunk keeps the level the pause gate hears (its
                # last 100 ms), its loudest 100 ms window (the silence gate's
                # own measure) and the room's floor before this chunk could
                # move it.  The quiet trim below drops the room by the first,
                # as the pause gate hears it, so a knock early in a frame goes
                # with the room and never holds the front until the 30 s
                # flush (hartos-17 on 861465ab5).  A client final judges "only
                # the room" by the other two: a syllable early in a frame, or a
                # soft voice that lifted the floor, is not the room.
                held.append((len(chunk_pcm), rms, _pcm_peak_rms(chunk_pcm), vad.floor))
                if vad.update(rms, chunk_ms):
                    _finalize(audio_buffer, 'pause')
                    audio_buffer = io.BytesIO()
                    held.clear()
                    last_transcribe_size = 0
                    continue
                # Nobody has spoken since the last final: the oldest audio is
                # dropped while it is the room itself (near its floor, under
                # every speech line), so a long quiet spell never sits in
                # front of the next utterance and the 30 s flush cannot cut
                # that utterance in two.  Anything louder stops the drop and
                # stays for the final or the 30 s flush (rv_4594: speech just
                # under the line was trimmed away).  The newest interim
                # window always stays, so interims still run on the quiet and
                # the STT worker stays loaded while the mic is open.
                if (not vad.heard_speech
                        and buf_size > STREAM_INTERIM_WINDOW_BYTES + STREAM_CHUNK_BYTES):
                    dropped = 0
                    while (held and vad.near_floor(held[0][1])
                           and buf_size - dropped - held[0][0] >= STREAM_INTERIM_WINDOW_BYTES):
                        dropped += held.popleft()[0]
                    if dropped:
                        rest = audio_buffer.getvalue()[dropped:]
                        audio_buffer = io.BytesIO()
                        audio_buffer.write(rest)
                        buf_size -= dropped
                        last_transcribe_size = max(0, last_transcribe_size - dropped)
                        # Only the room is left: words an interim showed came
                        # from it (or from speech too short to be an utterance)
                        # and nothing will finalize them.  A voice under the
                        # speech line is not the room, so it keeps its words.
                        if all(vad.near_floor(h[1]) for h in held):
                            _drop_utterance()

            # Interim transcription every STREAM_CHUNK_BYTES.
            #
            # Realtime fix: decode ONLY the most-recent
            # STREAM_INTERIM_WINDOW_BYTES of audio, not the whole buffer
            # from t=0.  This caps per-interim cost to O(window) so latency
            # stays flat no matter how long the user has been speaking.  The
            # accumulating ``audio_buffer`` is left untouched (the FINAL pass
            # still decodes the full utterance for accuracy); we transcribe a
            # throwaway BytesIO holding just the tail window.  While one
            # interim is still decoding, no second one starts: the next starts
            # on the newest window once it is done, so interims never queue up
            # behind the speaker.
            if (buf_size - last_transcribe_size >= STREAM_CHUNK_BYTES
                    and (interim_task is None or interim_task.done())):
                interim_buf = _tail_window_buffer(
                    audio_buffer, STREAM_INTERIM_WINDOW_BYTES)
                last_transcribe_size = buf_size
                interim_task = asyncio.ensure_future(_send_interim(
                    websocket, interim_buf, stt_lang,
                    on_words=functools.partial(_words_shown, shown['utterance'])))

    except Exception as e:
        ended_by = e
    finally:
        pending = [t for t in (interim_task, final_task) if t is not None]
        if pending:
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True),
                                       timeout=STREAM_DRAIN_TIMEOUT_S)
            except asyncio.TimeoutError:
                logger.warning("STT stream: the last decode did not finish within %s s",
                               STREAM_DRAIN_TIMEOUT_S)
        # Seen at INFO: on 2026-11-24 the owner's mic socket ended at ~14:39
        # with only a DEBUG line, and the page kept showing Stop.
        logger.info(
            "STT stream ended (%s): close code %s %r, %.1f s of audio received%s",
            'call' if call_id else 'mic',
            getattr(websocket, 'close_code', None),
            getattr(websocket, 'close_reason', '') or '',
            received / float(STREAM_SAMPLE_RATE * STREAM_BYTES_PER_SAMPLE),
            f", ended by {type(ended_by).__name__}: {ended_by}" if ended_by else '')


async def _send_interim(websocket, interim_buf, stt_lang, on_words=None) -> None:
    """Decode one interim window on a thread and send its words, if any.

    Runs beside the stream's reader (see _stt_stream_handler), never in it.
    ``on_words``: called once the words are sent, so the handler knows the
    page was shown words for this utterance."""
    import asyncio
    import functools
    try:
        text, lang = await asyncio.get_running_loop().run_in_executor(
            None, functools.partial(
                _transcribe_buffer, interim_buf, keep_buffer=True, language=stt_lang))
        # Same gate as the final leg.  This is the one that actually reached
        # the user: interim chunks stream straight into the composer, so a
        # pure-annotation window rendered as a dangling "(crashing" in the
        # input box.  Empty result here is safe: the `if text:` below skips
        # the send, and the SPA also guards with `if (data.text?.trim())`.
        text = _drop_non_speech_text(text)
        if text:
            await websocket.send(json.dumps({
                'text': text, 'language': lang, 'is_final': False,
            }))
            if on_words is not None:
                on_words()
    except Exception as e:
        logger.debug(f"STT stream: an interim was not sent: {e}")


#: Bound on converting one container chunk from the streaming socket.
CONTAINER_DECODE_TIMEOUT_S = 10.0
#: Set when a container chunk first finds no ffmpeg at all.  The socket
#: carries several chunks a second, so that is said once, not per chunk.
_container_ffmpeg_missing_warned = False


def _container_to_pcm(data: bytes) -> Optional[bytes]:
    """A WebM/Opus, Ogg/Opus or WAV chunk -> raw PCM16 16 kHz mono, or None.

    Runs ffmpeg through core.media_bin, the one runner, which also finds
    the bundled imageio-ffmpeg binary where PATH has none; the chunk goes in
    and the PCM comes out through temp files.  None when there is no ffmpeg
    at all, or it fails or passes CONTAINER_DECODE_TIMEOUT_S.  Container
    bytes are never samples, so such a chunk is dropped rather than written
    into the PCM buffer (raw PCM16 frames on the socket still transcribe).

    Until 2026-10-14 this shelled a bare 'ffmpeg'.  With none on PATH (the
    development desktop) it returned the container bytes themselves, and
    the stream buffered them as audio.
    """
    global _container_ffmpeg_missing_warned
    import tempfile

    from core import media_bin

    tmp_in = None
    tmp_out = None
    try:
        tmp_in = tempfile.NamedTemporaryFile(suffix='.webm', delete=False)
        tmp_in.write(data)
        tmp_in.close()

        tmp_out = tempfile.NamedTemporaryFile(suffix='.pcm', delete=False)
        tmp_out.close()

        result = media_bin.run_ffmpeg([
            '-y', '-loglevel', 'error', '-i', tmp_in.name,
            '-ar', str(STREAM_SAMPLE_RATE), '-ac', '1', '-f', 's16le',
            tmp_out.name,
        ], timeout_s=CONTAINER_DECODE_TIMEOUT_S)

        if result.returncode == 0 and not result.timed_out:
            with open(tmp_out.name, 'rb') as f:
                return f.read()
        logger.debug("PCM conversion failed (rc=%s, timed_out=%s): %s",
                     result.returncode, result.timed_out, result.stderr.strip()[-300:])
    except media_bin.MediaToolMissing as e:
        if _container_ffmpeg_missing_warned:
            logger.debug("PCM conversion skipped: %s", e)
        else:
            _container_ffmpeg_missing_warned = True
            logger.warning("streaming STT: %s; WebM/Ogg/WAV chunks are dropped until "
                           "ffmpeg is available (raw PCM16 frames still transcribe)", e)
    except Exception as e:
        logger.debug(f"PCM conversion failed: {e}")
    finally:
        for p in (tmp_in, tmp_out):
            if p:
                try:
                    os.unlink(p.name)
                except Exception:
                    logger.exception("_container_to_pcm: swallowed Exception")
    return None


def _tail_window_buffer(audio_buffer, window_bytes: int):
    """Return a fresh BytesIO holding only the last ``window_bytes`` of audio.

    Used by the interim transcription path to bound re-decode cost: instead of
    re-transcribing the entire accumulated utterance every chunk (O(n²) over
    the utterance), we decode just the recent window (O(window)).

    The source ``audio_buffer`` is read non-destructively — its position and
    contents are unchanged, so ongoing accumulation in the WS handler is not
    corrupted.

    Audio at this stage is raw PCM16 mono 16kHz (already decoded), so a byte
    tail == a time tail.  The slice is aligned DOWN to an even
    ``STREAM_BYTES_PER_SAMPLE`` boundary so we never split a sample frame.
    """
    import io
    data = audio_buffer.getvalue()
    if window_bytes <= 0 or len(data) <= window_bytes:
        tail = data
    else:
        start = len(data) - window_bytes
        # Align to a whole-sample boundary so we don't slice mid-sample.
        start -= start % STREAM_BYTES_PER_SAMPLE
        tail = data[start:]
    return io.BytesIO(tail)


#: The plain words the STT worker's latest answer gave instead of a
#: transcript (STT_MODEL_DOWNLOADING_NOTICE), or None.  Set by
#: _transcribe_buffer from every answer; _emit_final sends it to the page
#: when a final has no words.  One value for the process, as the models on
#: disk are.
_stt_last_notice: Optional[str] = None


def _transcribe_buffer(audio_buffer, keep_buffer: bool = False,
                       language: Optional[str] = None,
                       kind: str = 'final') -> tuple:
    """Transcribe accumulated audio buffer on the STT worker (in this
    process only where no worker could be started: _stt_call).

    Returns (text, language) tuple.  ``language`` is an optional forced
    language code (from the stream's {type:config} message); None lets
    faster-whisper auto-detect per utterance.

    With ``keep_buffer`` False (the final path) the caller's buffer is
    EMPTIED before the decode, so a caller that also needs the utterance's
    audio must read it first (_emit_final does, for the learner).  Every
    current caller rebinds its buffer after a final anyway, so this truncate
    is a leftover of the shared-buffer design of 54d568719; folding
    ``keep_buffer`` out is its own change (the window tests key on it).

    Goes through _stt_call, so with a worker a CUDA OOM or a
    faster-whisper/CTranslate2 crash on the realtime path only kills the
    worker subprocess — the streaming WebSocket server (and the whole Nunba
    process) stay alive.  Where no worker could be started the decode is in
    this process and has no such wall.
    Each answer also sets _stt_last_notice (its plain-words notice, or None).
    """
    global _stt_last_notice
    import tempfile

    buf_bytes = audio_buffer.getvalue()
    if len(buf_bytes) < STREAM_SAMPLE_RATE * 2:  # < 1s of audio, skip
        return ('', 'unknown')

    if not keep_buffer:
        audio_buffer.seek(0)
        audio_buffer.truncate(0)

    # Write PCM to a temp WAV file — the decode (the worker, or this
    # process) reads by path (simpler than shipping raw bytes over JSON). For realtime
    # workloads this is still cheap (local disk, a few KB per chunk).
    tmp = None
    try:
        import wave
        tmp = tempfile.NamedTemporaryFile(suffix='.wav', delete=False)
        with wave.open(tmp.name, 'wb') as wf:
            wf.setnchannels(STREAM_CHANNELS)
            wf.setsampwidth(STREAM_BYTES_PER_SAMPLE)
            wf.setframerate(STREAM_SAMPLE_RATE)
            wf.writeframes(buf_bytes)
        tmp.close()

        result = _stt_call({
            'op': 'transcribe',
            'audio_path': tmp.name,
            'language': language,
            # A final (keep_buffer False) is a finished utterance, named by
            # how it ended (``kind``); an interim is ghost text a final will
            # replace.
            'closed': False if keep_buffer else kind,
        })
        _stt_last_notice = None
        if 'error' in result and not result.get('raw_json'):
            logger.warning(f"Streaming STT transcribe failed (returning empty text): {result.get('error')}")
            return ('', 'unknown')
        raw = result.get('raw_json') or json.dumps(result)
        try:
            parsed = json.loads(raw)
            _stt_last_notice = parsed.get('notice') or None
            return (parsed.get('text', ''), parsed.get('language', 'unknown'))
        except json.JSONDecodeError:
            return ('', 'unknown')
    except Exception as e:
        logger.warning(f"Streaming STT transcribe failed (returning empty text): {e}", exc_info=True)
        return ('', 'unknown')
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp.name)
            except Exception:
                logger.exception("_transcribe_buffer: swallowed Exception")


def start_stt_stream_server(port: int = 0) -> Optional[int]:
    """Start the streaming STT WebSocket server in a daemon thread.

    Same pattern as DiarizationService — asyncio event loop in a thread.

    Args:
        port: Port to bind (0 = auto-select from port registry or dynamic)

    Returns:
        Actual port number, or None if failed.
    """
    global _stt_ws_server, _stt_ws_port

    if _stt_ws_port is not None:
        return _stt_ws_port  # already running

    if port == 0:
        try:
            from core.port_registry import get_port
            port = get_port('stt_stream')
        except Exception:
            port = 8005  # default fallback

    # Surface STT-engine availability LOUDLY at startup. A missing engine is why
    # streaming STT silently returned '' "for so long" — the per-transcribe
    # failure was only logged at debug (below). sherpa-onnx is primary,
    # openai-whisper the fallback. find_spec checks importability without the
    # cost of importing.
    try:
        import importlib.util as _ilu
        _present = [m for m in STT_ENGINE_IMPORTS if _ilu.find_spec(m) is not None]
        if _present:
            # At least one implemented engine is importable, so streaming STT has
            # something to decode with. Say WHICH — a bare "ok" is unfalsifiable.
            logger.info(
                "STT engines importable: %s (preferred: %s)",
                ', '.join(_present), _present[0])
        else:
            logger.error(
                "STT engine NOT installed: none of %s is importable. The :%s "
                "streaming STT server will bind but EVERY transcribe returns '' "
                "(empty) — bundle one of them.",
                ', '.join(STT_ENGINE_IMPORTS), port)
    except Exception:
        logger.exception("start_stt_stream_server: swallowed Exception")

    import asyncio
    import threading

    def _run_server():
        global _stt_ws_server, _stt_ws_port
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        try:
            import websockets

            async def _serve():
                global _stt_ws_server, _stt_ws_port
                server = await websockets.serve(
                    _stt_stream_handler, '127.0.0.1', port,
                    max_size=2 * 1024 * 1024,  # 2MB max message (30s audio ~960KB)
                )
                actual_port = port
                if server.sockets:
                    actual_port = server.sockets[0].getsockname()[1]
                _stt_ws_server = server
                _stt_ws_port = actual_port
                logger.info(f"Streaming STT WebSocket server on ws://127.0.0.1:{actual_port}")
                await asyncio.Future()  # run forever

            loop.run_until_complete(_serve())
        except Exception as e:
            logger.error(f"STT stream server failed: {e}")
            _stt_ws_port = None

    thread = threading.Thread(target=_run_server, daemon=True, name='stt-stream-ws')
    thread.start()

    # Wait for port to be assigned
    import time
    for _ in range(30):
        if _stt_ws_port is not None:
            return _stt_ws_port
        time.sleep(0.1)

    logger.warning("STT stream server did not start within 3s")
    return None


def get_stt_stream_port() -> Optional[int]:
    """Get the port of the running streaming STT WebSocket server."""
    return _stt_ws_port


# ═══════════════════════════════════════════════════════════════
# Per-call STT segment queue (UNIF-G3 / W1.2)
# ═══════════════════════════════════════════════════════════════
#
# When a call has subscribers (LiveKit room, Discord voice channel,
# Teams meet, etc.), an audio-frame producer feeds frames through the
# streaming STT WebSocket above and receives ``{text, language,
# is_final}`` events back.  ``enqueue_stt_segment`` is the canonical
# place to land FINAL segments so the AgentBridgeWorker (which doesn't
# care which adapter produced the audio) can drain them via
# ``dequeue_segments`` from its tick loop.
#
# This is the single canonical home for STT-segment buffering — every
# audio-source adapter (LiveKit subscriber, Discord voice receiver,
# RN mic stream) lands segments here; every consumer (agent_voice_bridge
# worker, transcript recorder) reads here.  No parallel queues.

import threading
from collections import deque
from typing import Any, Dict, List, Tuple

# Per-call queues of (segment_id, segment_dict) tuples.  Bounded by the
# bridge worker drain cadence (~250ms) so unbounded growth is a bug
# elsewhere; we still keep a soft cap to defend against producer leaks.
_STT_SEGMENT_QUEUE: Dict[str, deque] = {}
_STT_SEGMENT_NEXT_ID: Dict[str, int] = {}
_STT_SEGMENT_LOCK = threading.Lock()
_STT_SEGMENT_CAP_PER_CALL = 1024  # segments; older are evicted with WARN


def enqueue_stt_segment(call_id: str, segment: Dict[str, Any]) -> int:
    """Append a final STT segment for ``call_id``.

    Producer-side: any audio-adapter that has decoded a final transcript
    chunk calls this.  ``segment`` SHOULD include:
      - ``text``    : transcript text
      - ``lang``    : detected language (BCP-47-ish)
      - ``t0``,``t1``: float seconds (segment span on the call timeline)
      - ``speaker`` : optional speaker id / name (None ⇒ unknown)
      - ``author_id``: caller-supplied participant identifier — used by
                       the consumer to skip self-authored segments
      - ``is_final``: optional, defaults True on enqueue (interim
                       segments don't belong here)

    Returns the assigned segment_id (monotonic int per call) so the
    producer can correlate downstream events.

    Best-effort: never raises.  Caller's ``call_id`` is required.
    """
    if not call_id:
        return -1
    seg = dict(segment or {})
    seg.setdefault('is_final', True)
    with _STT_SEGMENT_LOCK:
        next_id = _STT_SEGMENT_NEXT_ID.get(call_id, 0) + 1
        _STT_SEGMENT_NEXT_ID[call_id] = next_id
        seg['segment_id'] = next_id
        q = _STT_SEGMENT_QUEUE.setdefault(call_id, deque())
        q.append((next_id, seg))
        # Evict oldest if soft cap exceeded — defends against a leaked
        # producer that never has its consumer attach.  Real flows
        # drain at 250ms cadence so this should never fire.
        while len(q) > _STT_SEGMENT_CAP_PER_CALL:
            _evicted = q.popleft()
            logger.warning(
                "whisper_tool.enqueue_stt_segment: call=%s queue cap "
                "%d exceeded; evicted seg_id=%s",
                call_id, _STT_SEGMENT_CAP_PER_CALL, _evicted[0])
    return next_id


def dequeue_segments(
    call_id: str,
    since: int | None = None,
) -> List[Dict[str, Any]]:
    """Drain final STT segments for ``call_id`` newer than ``since``.

    Consumer-side: the agent_voice_bridge worker calls this on each
    tick.  Returns segments in arrival order (FIFO).  Each returned
    dict carries the ``segment_id`` the producer was given so the
    caller can update its ``since`` watermark for the next tick.

    ``since=None`` returns all queued segments and resets the queue
    for that call.  ``since=N`` returns only segments with id > N
    AND prunes those segments from the queue.

    Best-effort: missing call_id → ``[]``.
    """
    if not call_id:
        return []
    with _STT_SEGMENT_LOCK:
        q = _STT_SEGMENT_QUEUE.get(call_id)
        if not q:
            return []
        if since is None:
            drained = [seg for (_sid, seg) in q]
            q.clear()
            return drained
        # Prune everything ≤ since, return everything > since.
        drained: List[Dict[str, Any]] = []
        # Iterate from left; any item with id ≤ since is consumed but
        # not returned (already-acked).  Items > since are returned
        # AND removed (so the next dequeue with the same since is a
        # no-op, but normally callers update their watermark).
        keep: deque = deque()
        for sid, seg in q:
            if sid > since:
                drained.append(seg)
            # else: already acked; drop
        # Replace the queue contents with whatever's still > since
        # but un-drained (none currently — we drained ALL items > since).
        # Future-proofing for partial drains: keep is empty here, but
        # the structure makes the intent explicit.
        q.clear()
        q.extend(keep)
        return drained


def reset_stt_segment_queue(call_id: str) -> None:
    """Drop all queued segments for a call (called on detach / hangup).

    Best-effort: missing call_id is a no-op.
    """
    if not call_id:
        return
    with _STT_SEGMENT_LOCK:
        _STT_SEGMENT_QUEUE.pop(call_id, None)
        _STT_SEGMENT_NEXT_ID.pop(call_id, None)


# ═══════════════════════════════════════════════════════════════
# Service tool registration
# ═══════════════════════════════════════════════════════════════
#
# The registry reaches an IN-PROCESS tool through `native_handler`, the
# same contract crawl4ai_tool._native_crawl / gh_pr_tool.gh_pr_open /
# seo_audit_tool.seo_audit_score already use: registry.
# create_endpoint_function calls it with `json.dumps(kwargs)` and skips
# the URL branch entirely.
#
# Whisper declares base_url 'inprocess://whisper' but supplied no
# handler, so every agent-side call through get_autogen_tools() /
# get_langchain_tools() fell through to pooled_post('inprocess://
# whisper/transcribe') and came back
#   {"success": false, "error": "No connection adapters were found for
#    'inprocess://whisper/transcribe'"}
# — measured 2026-09-21 right after a setup_tool('whisper') whose own
# module entry point (whisper_transcribe) transcribed the same file
# fine.  So STT worked for every direct importer (hart_intelligence_
# entry, model_bus_service, channels/media/audio, …) and was dead for
# every LLM-driven agent.  Guarded by
# tests/unit/test_whisper_native_handler.py.


def _native_params(params_json) -> dict:
    """Parse a registry native_handler payload into a params dict.

    Tolerates a dict handed in directly and a bare string path, matching
    the leniency of ``crawl4ai_tool._native_crawl`` — one shape rule for
    in-process handlers, no second convention.
    """
    if isinstance(params_json, dict):
        return params_json
    try:
        parsed = json.loads(params_json)
    except (json.JSONDecodeError, TypeError):
        return {'audio_path': str(params_json)}
    return parsed if isinstance(parsed, dict) else {'audio_path': str(parsed)}


def _native_transcribe(params_json: str) -> str:
    """Registry native handler → ``whisper_transcribe`` (in-process).

    Thin adapter only: the worker isolation, engine chain and the
    silence / annotation gates all stay in whisper_transcribe, so the
    registry surface and the direct importers run the SAME path.
    """
    params = _native_params(params_json)
    return whisper_transcribe(params.get('audio_path'), params.get('language'))


def _native_detect_language(params_json: str) -> str:
    """Registry native handler → ``whisper_detect_language`` (in-process)."""
    params = _native_params(params_json)
    return whisper_detect_language(params.get('audio_path'))


class WhisperTool:
    """Register STT as an in-process service tool.

    Unlike other tools, STT runs in-process (no sidecar server).
    The tool functions are registered directly as callables.
    """

    @classmethod
    def register_functions(cls):
        """Register STT functions directly with service_tool_registry."""
        whisper_transcribe.__name__ = "whisper_transcribe"
        whisper_transcribe.__doc__ = (
            "Transcribe audio file to text using STT. "
            "Input: audio_path (string path to WAV/MP3/WebM file), "
            "language (optional language code like 'en'). "
            "Returns JSON with 'text' and 'language'."
        )

        whisper_detect_language.__name__ = "whisper_detect_language"
        whisper_detect_language.__doc__ = (
            "Detect the language spoken in an audio file. "
            "Input: audio_path (string path to audio file). "
            "Returns JSON with 'language' code and 'probability'."
        )

        tool_info = ServiceToolInfo(
            name="whisper",
            description=(
                "Speech-to-text transcription. Converts audio files to text "
                "using sherpa-onnx (Moonshine/Whisper ONNX) or OpenAI Whisper. "
                "Supports 100+ languages with automatic language detection."
            ),
            base_url="inprocess://whisper",
            endpoints={
                "transcribe": {
                    "path": "/transcribe",
                    "method": "POST",
                    "description": whisper_transcribe.__doc__,
                    "params_schema": {
                        "audio_path": {"type": "string", "description": "Path to audio file"},
                        "language": {"type": "string", "description": "Language code (optional)"},
                    },
                    "native_handler": _native_transcribe,
                },
                "detect_language": {
                    "path": "/detect_language",
                    "method": "POST",
                    "description": whisper_detect_language.__doc__,
                    "params_schema": {
                        "audio_path": {"type": "string", "description": "Path to audio file"},
                    },
                    "native_handler": _native_detect_language,
                },
            },
            health_endpoint="/health",
            tags=["stt", "speech", "transcription", "audio", "whisper", "sherpa-onnx"],
            timeout=60,
        )
        tool_info.is_healthy = True
        service_tool_registry._tools["whisper"] = tool_info
        return True


# ═══════════════════════════════════════════════════════════════
# Worker callbacks (picked up by the centralized gpu_worker dispatcher)
# ═══════════════════════════════════════════════════════════════
#
# The STT worker has no upfront load — each transcribe call lazy-
# initializes the appropriate engine (faster-whisper / sherpa / legacy)
# inside the subprocess (or in the parent, where no worker could be
# started: _stt_call). `_load` is a no-op; `_synthesize` dispatches
# on the request op so one worker handles transcribe + detect_language.

def _load():
    """No upfront load — engines lazy-initialize per request."""
    return None


def _synthesize(_model, req: dict) -> dict:
    """Dispatch STT requests: inside the worker subprocess, or in the
    parent where no worker could be started (_stt_call)."""
    op = req.get('op', 'transcribe')
    model_size = req.get('model_size')     # stamped by the parent's _stt_call
    if op == 'transcribe':
        raw = _transcribe_impl(req.get('audio_path'), req.get('language'),
                               model_size, closed=req.get('closed') or False)
    elif op == 'detect_language':
        raw = _detect_language_impl(req.get('audio_path'), model_size)
    else:
        return {'error': f'Unknown op: {op}'}
    # Return both the raw JSON (for pass-through) and parsed fields
    try:
        return {'raw_json': raw, **json.loads(raw)}
    except json.JSONDecodeError:
        return {'error': f'Invalid engine response: {raw[:200]}'}

# NOTE: no `if __name__ == '__main__':` block — the centralized
# dispatcher at integrations.service_tools.gpu_worker imports this
# module and calls _load / _synthesize on spawn.
