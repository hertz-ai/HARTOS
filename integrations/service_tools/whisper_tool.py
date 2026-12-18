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

import json
import logging
import os
import re
import shutil
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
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
#
# The speech catalog rows carry these names as their backend
# (populate_stt_catalog: 'faster_whisper', 'sherpa_onnx'; 'whisper', the legacy
# fallback, names no row), and Nunba's STTLoader downloads and validates a row
# only when its backend is one of them (owner 2026-12-08: "whisper is not the
# only STT").  model_catalog.BACKENDS lists them.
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
# True only inside the STT worker: _load sets it, and gpu_worker calls _load
# there, once, before the first request; nothing calls it in the parent.  The
# worker leaves model bookings to the parent, which booked the model when it
# spawned the worker, as the phone worker does (phonetic_tool.py: "Never
# builds an orchestrator: lifecycle registration is the parent's").  Building
# one here only to book cost about 10 s of the cold first word (rv_stt, 12-07).
_in_stt_worker = False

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
    from core.circuit_breaker import CircuitBreaker, CircuitState, PeerBackoff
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
        hit = try_to_load_from_cache(_faster_whisper_repo(model_size), 'model.bin')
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
    snapshot_download(repo_id=_faster_whisper_repo(model_size))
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
        # Marked only once the CPU rung loaded: a load that fails on both
        # devices (a locked model drive at boot, 2026-12-12) says nothing
        # about cuda, and the next load tries it again.
        _faster_whisper_cuda_error = f"load: {e}"
    _faster_whisper_model_size = model_size
    _faster_whisper_model_device = device
    _faster_whisper_model_loaded_size = loaded_size
    logger.info(f"faster-whisper model '{loaded_size}' loaded on {device}")
    _record_whisper_success()

    # Register with the orchestrator, which books the VRAM from the catalog
    # entry's own budget row (notify_loaded -> _register_vram -> _vram_key);
    # its device vocabulary is 'gpu' | 'cpu', not ctranslate2's 'cuda'.
    # Not in the STT worker (_in_stt_worker): the parent holds that booking.
    if not _in_stt_worker:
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
    # Not in the STT worker (_in_stt_worker): the parent holds that booking,
    # and every worker exit comes through here (stop_all -> unload_whisper).
    if device == 'cuda' and not _in_stt_worker:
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


# Whisper's own "is this speech?" line: history, and what is left of it.
# It came back on 2026-12-04 as it was until 2026-11-30
# (owner 2026-12-04: "on Nov 30th I meant we remove our loudness filter etc";
# OUR filters stay out: loudness floor, quiet-audio trim, the Silero
# pre-check, the token cap).  Its built-in speech detector (vad_filter) stays
# OFF: owner 2026-12-04 ~22:35 IST picked "Line only" after a bench of the real
# decode on the 20 recorded room clips, where the detector alone lost 14 of 48
# words (whole "I want the red ball." on both voices, "apple", "dog", "Hello")
# and the line alone kept all 44 the decode got without it.  Do not turn the
# detector back on without a held-out bench that loses no words.
# Whisper's own two scores for a segment, at its default thresholds.  Until
# 2026-12-17 a segment was kept only when both passed (owner 12-04 "Line
# only", after room sound became turns: "thank you for watching", number
# strings, at no_speech 0.81-0.88).  That line dropped real words wholesale
# (build #53, see _segment_is_speech) and the owner retired it.  The scores
# now only say whether a decode got the words (_segment_passed_whispers_checks),
# which decides the one more decode in the person's next language, and they
# still travel with each kept word (KEPT_WORDS) for whatever judges after.
NO_SPEECH_PROB_MAX = 0.6   # openai-whisper's default no_speech_threshold
AVG_LOGPROB_MIN = -1.0     # openai-whisper's default logprob_threshold
# Whisper's own repetition score for a segment (how far its text compresses):
# over this it calls the decode failed.  In the library the only action on it
# is a retry at a higher temperature, which the first-pass-only ruling took
# away (see the decode params below), so a looped segment was kept: live on
# build #49, 2026-12-14, one word and "please" ten times (2.93) and a Tamil
# compound repeated to the length limit reached the agent as the person's
# words (owner: "lets remove loop since it always makes it worse").  Known
# costs: faster-whisper scores one 30 s window's text as a whole and gives
# every segment of it that score, so real words said in the same window as a
# loop go with it (another window of a long final is kept); and a drill that
# repeats one short word many times in one window can score over the line
# and is dropped with the loops.  Clean Tamil finals replayed that day
# scored 1.2 to 2.0.  Read on what is sent on, not on a caption (see
# _faster_whisper_transcribe).
COMPRESSION_RATIO_MAX = 2.4   # openai-whisper's default compression_ratio_threshold
# Whisper's own language guess is used for a window when it is at least this
# sure (owner 2026-12-05 ~10:02 IST: "0.65 is confid3nce threshold for this
# ajto lang detect").  A less sure guess is narrowed to the person's languages
# (those they speak and those they are learning, as their agent saved them,
# plus their preferred language) and English (_narrowed_language): on build
# #28 room sound guessed as
# Norwegian (0.40) and Javanese (0.20) reached the agent as "ʔ ʔ ʔ ..." x75
# and "ლლლ..." (2026-12-05 11:57 and 12:01).
LANGUAGE_CONFIDENT_MIN = 0.65


def _segment_is_speech(no_speech_prob, avg_logprob, compression_ratio=None) -> bool:
    """Whether a segment's text is kept: the one test both transcribe paths
    keep text by and the pause is timed by.  Every segment with text is kept
    unless it looped (owner 2026-12-17: "transcribing the room word for word
    for what any one says"; "ypur rules are only ever hrting").  The no-speech
    and log-probability scores no longer drop text: on build #53 that line
    left 20 words of 61 finals, and a replay of the 69 recorded finals kept
    132 words in 22 finals without it against 31 in 10 with it, while no
    English segment failed both scores.  Deliberately retired with it, on
    every path with no speech labels (push to talk, an upload, a phone clip,
    the openai-whisper path) and for captions too: the 12-04 "room sound
    scored no speech is dropped" behaviour, and "language unknown" for such
    text.  Room sound Whisper writes text for is now in the transcript and
    can time a pause; where speech labels act they still decide after."""
    return not _segment_looped(compression_ratio)


def _segment_passed_whispers_checks(no_speech_prob, avg_logprob,
                                    compression_ratio=None) -> bool:
    """Whisper's own verdict on one segment (its default thresholds): scored
    as speech, decoded with enough confidence, not looped.  It drops nothing;
    it says only whether this decode got the words, which is what the one
    more decode in the person's next language is decided by.  A missing
    signal counts as passed."""
    nsp = no_speech_prob if no_speech_prob is not None else 0.0
    alp = avg_logprob if avg_logprob is not None else 0.0
    return (nsp <= NO_SPEECH_PROB_MAX and alp >= AVG_LOGPROB_MIN
            and not _segment_looped(compression_ratio))


def _segment_looped(compression_ratio) -> bool:
    """Whisper's own repetition line: the segment's text repeats itself."""
    return compression_ratio is not None and compression_ratio > COMPRESSION_RATIO_MAX


def _speech_decoded_badly(no_speech_prob, avg_logprob, compression_ratio=None) -> bool:
    """A segment Whisper scored as speech and its own checks then failed (its
    log probability, or its repetition): something was said and this decode
    did not get it, which is what a decode in the wrong language looks like.
    Room sound it scored as no speech is not this."""
    nsp = no_speech_prob if no_speech_prob is not None else 0.0
    return (nsp <= NO_SPEECH_PROB_MAX
            and not _segment_passed_whispers_checks(
                no_speech_prob, avg_logprob, compression_ratio))


def _signal(value) -> str:
    """A score for a log line: two decimals, or '-' when it is missing."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return '%.2f' % value
    return '-'


def _log_dropped_segment(seg, info) -> None:
    """One line for a segment with text that was dropped (since 2026-12-17
    only a looped one): its signals and how many characters it had, never
    its words (C1).  So a dropped segment names the check that dropped
    it (owner 2026-12-05: two lines before "I'm Satish" went missing, and
    nothing said why).  A window faster-whisper skips by itself, before any
    segment exists, leaves no line here."""
    try:
        logger.info(
            "STT segment dropped: no_speech=%s logprob=%s ratio=%s temperature=%s "
            "language=%s start=%s end=%s characters=%d",
            _signal(getattr(seg, 'no_speech_prob', None)),
            _signal(getattr(seg, 'avg_logprob', None)),
            _signal(getattr(seg, 'compression_ratio', None)),
            _signal(getattr(seg, 'temperature', None)),
            # No probability here: faster-whisper sets it to 1 whenever it is
            # given a language, so it read as "sure" on every narrowed window;
            # Whisper's own guess and score are on the "Detected language"
            # line before it.
            getattr(info, 'language', None) or '-',
            _signal(getattr(seg, 'start', None)), _signal(getattr(seg, 'end', None)),
            len((getattr(seg, 'text', '') or '').strip()))
    except Exception:
        logger.debug('STT: a dropped segment could not be logged', exc_info=True)


def _segments_text(texts) -> str:
    """The text of the kept segments, joined: the one join the faster-whisper
    and openai-whisper paths share (each keeps a segment by
    _segment_is_speech before it reaches here)."""
    return " ".join(t.strip() for t in texts if t and t.strip()).strip()


def _narrowed_language(model, audio_path, languages):
    """(audio, code, next_code): the window, read once, the language to decode
    it in, and, when Whisper was unsure, the one of ``languages`` it scored
    next (None when it was sure or there is no other): the one more language
    a final that decoded badly is tried in (_faster_whisper_transcribe).  The
    code, by the owner's 12-05 rule: Whisper's own guess when it is at least
    LANGUAGE_CONFIDENT_MIN sure, else whichever of ``languages`` (the
    person's languages and English, core.user_lang.stt_languages) Whisper
    scores highest, so a language they are learning is chosen when it scores
    highest, as the one they speak is.  code None decodes the window as
    before, from the same array: a model with no language head has nothing
    to choose, and a person whose own
    language Whisper cannot decode (Konkani, Odia, ...) keeps Whisper's own
    guess instead of being pushed into English (owner 2026-12-05: the
    narrower "shd not penalise" a person's language).

    A window longer than the model's own 30 s segment is decoded by the same
    rule (live 2026-12-13: left to per-segment detection, such windows were
    decoded in nn and jw and looped).  Two costs: the whole window gets one
    code, so a turn that changes language after a segment is decoded in the
    first language; and the code is chosen from the window's first 30 s
    (what detect_language scores), so when those hold only room sound the
    choice rests on it.

    Costs what the decode it replaces did: one encoder pass for the guess and
    one for the decode, which no longer guesses (faster-whisper detects
    whenever no language is passed).  A code Whisper does not know is never
    passed to it (it raises, and a raise on cuda turns cuda off)."""
    from faster_whisper.audio import decode_audio
    extractor = model.feature_extractor
    audio = decode_audio(audio_path, sampling_rate=extractor.sampling_rate)
    if not getattr(model.model, 'is_multilingual', False):
        return audio, None, None
    known = set(model.supported_languages)
    allowed = [code for code in languages if code in known]
    if len(allowed) < len(languages):
        return audio, None, None
    top, sure, scores = model.detect_language(audio=audio)
    scores = dict(scores)
    code, next_code = top, None
    if sure < LANGUAGE_CONFIDENT_MIN:
        ranked = sorted(allowed, key=lambda c: scores.get(c, 0.0), reverse=True)
        code, next_code = ranked[0], (ranked[1] if len(ranked) > 1 else None)
    # faster-whisper says this line itself when it guesses; it does not guess
    # once given a language, so the line is said here, in its words
    # (build_28\stt_live_stats.py and the live baselines read it).
    logger.info("Detected language '%s' with probability %.2f; decoded in '%s' (%.2f) of %s",
                top, sure, code, scores.get(code, 0.0), ','.join(allowed) or '-')
    return audio, code, next_code


def _faster_whisper_transcribe(audio_path: str, language: str = None,
                               model_size: Optional[str] = None,
                               closed: bool = False,
                               languages=None) -> Optional[str]:
    """Transcribe using faster-whisper. Returns JSON string or None on failure.

    ``model_size`` is the size the parent decided for this worker's life
    (stamped on the request by ``_stt_call``); a caller without one gets
    the same resolver's answer.

    ``closed`` is truthy for a finished utterance and False for a live
    interim; the stream and the upload route pass how it ended ('pause',
    'client', 'flush', 'upload').  A stream final (STREAM_FINAL_KINDS) is
    answered with the words the model kept and their times (KEPT_WORDS).

    Symptom #10 guard (2026-04-16): each call is gated by the module
    circuit breaker, so after N consecutive load failures we refuse
    silently (one log every cooldown window, not 2Hz spam). The
    backoff is shared with _get_faster_whisper_model so a model-load
    refusal here shortcircuits the full transcribe path too.
    """
    # Fast-path refusal: while the breaker is OPEN (its cooldown running),
    # skip the whole try block.  Read the state, never is_open(): is_open()
    # hands out the breaker's one retry after the cooldown, and this check
    # does not go on to load, so it would spend the retry and leave the
    # breaker HALF_OPEN for the life of the worker (#388, live 2026-12-09:
    # Whisper never tried again after F: came back).  The one is_open() is
    # in _get_faster_whisper_model, the last check before the load, where
    # every path records success or failure (core/circuit_breaker.py, the
    # KeyedCircuitBreaker.state rule).
    if (_whisper_load_breaker is not None
            and _whisper_load_breaker.state is CircuitState.OPEN):
        return None

    # Decode params:
    #   - vad_filter=False → the whole window reaches the model; faster-whisper's
    #     built-in detector lost 14 of 48 real words on the room clips (owner
    #     2026-12-04 picked "Line only"; see NO_SPEECH_PROB_MAX).
    #   - condition_on_previous_text=False → don't feed the model its own
    #     prior output back; that feedback is what makes whisper get stuck
    #     repeating a token in an autoregressive loop.
    #   - temperature=0.0 → Whisper's first answer only (owner 12-05 "New
    #     build before demo").  faster-whisper's default re-decodes a window
    #     up to 5 more times when its checks fail; on the 20 room clips +
    #     70 sounds + 44 held-out clips those retries found 0 words, made one
    #     sign-off up, and cost ~21% of the noise decode time (most of it one
    #     sound looping through all six passes).  It bounds the passes (6 to
    #     1), not a pass's length.  A retry at the next temperature was benched
    #     12-05 for the looping first passes #28 let through and dropped: both
    #     live loops were decoded in a wrong language (nn 0.40, jw 0.20), which
    #     a retry keeps, and repeated drills paid a second pass, some looping
    #     to the length limit.  The language is what ``languages`` narrows.
    # Matters most on the realtime streaming path, where a bounded window
    # is re-decoded every 2s and frequently contains gaps/silence.
    kwargs = {
        "beam_size": 5,
        "temperature": 0.0,
        "vad_filter": False,
        "condition_on_previous_text": False,
        # Word times, so the stream can read a pause off the model's own
        # last word (measured 2026-11-30: +3% decode time on 20 clips).
        "word_timestamps": True,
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

    # None of OUR rules stands between the audio and the model (owner
    # 2026-11-30, as he meant it on 12-04: no Silero pre-check refusing a
    # window, no 8-token cap, no 0.3 no-speech line, no loudness floor), and
    # not Whisper's own detector either (owner 12-04 "Line only").  Whisper's
    # own repetition line alone decides afterwards (_segment_is_speech).
    source = audio_path

    # The words of the segments the model returned, with their times: a
    # stream final's (KEPT_WORDS).
    kept_words = []

    # The person's languages and English (core.user_lang.stt_languages): a
    # window Whisper is unsure of is decoded in the one of these it scores
    # highest (_narrowed_language).  None or empty, and always when a
    # language is forced: as before.
    narrow = [] if language else [c for c in (languages or ()) if c]

    def _one_decode(model, audio, options):
        """One decode of the window: (text, info, end of its last kept word,
        its kept word rows, whether Whisper scored a segment as speech that
        its own checks then failed, whether any segment passed them)."""
        segments, info = model.transcribe(audio, **options)
        last_word_end = [None]
        rows, failed, passed = [], [False], [False]

        def _counted():
            for seg in segments:
                words = getattr(seg, 'words', None) or ()
                end = words[-1].end if words else getattr(seg, 'end', None)
                seg_signals = (getattr(seg, 'no_speech_prob', None),
                               getattr(seg, 'avg_logprob', None))
                # The repetition line is read on what is sent on (a final, an
                # upload), not on a caption: where speech labels do not act
                # (a call) the pause is timed from a caption's text, and a
                # window that keeps looping would never hear its pause.
                ratio = getattr(seg, 'compression_ratio', None) if closed else None
                # A segment with text that is kept (_segment_is_speech) is a word
                # said: the pause is timed from the last one, as the text
                # keeps it.
                said = bool((seg.text or '').strip())
                kept = said and _segment_is_speech(*seg_signals, ratio)
                if said and not kept:
                    _log_dropped_segment(seg, info)
                if said and _speech_decoded_badly(*seg_signals, ratio):
                    failed[0] = True
                if said and _segment_passed_whispers_checks(*seg_signals, ratio):
                    passed[0] = True
                if kept and end is not None:
                    last_word_end[0] = end
                if kept:
                    # C13: Whisper's own signals for each word, which the
                    # decode used to throw away: the word's probability and
                    # its segment's no-speech probability and log probability.
                    # Speech or not is judged by them (speech_confidence);
                    # without all three the row carries the times only.
                    for w in words:
                        w_start, w_end = getattr(w, 'start', None), getattr(w, 'end', None)
                        if w_start is not None and w_end is not None:
                            row = [round(float(w_start), 2), round(float(w_end), 2),
                                   getattr(w, 'word', '') or '']
                            signals = (getattr(w, 'probability', None),) + seg_signals
                            if all(isinstance(v, (int, float)) and not isinstance(v, bool)
                                   for v in signals):
                                row += [round(float(v), 4) for v in signals]
                            rows.append(row)
                yield seg.text if kept else ''

        # Consumed HERE: the encode runs while the segments iterate.
        text = _segments_text(_counted())
        return (text, info, (last_word_end[0] if text else None), rows,
                failed[0], passed[0])

    def _decode(model):
        audio, options, next_code = source, kwargs, None
        if narrow:
            audio, code, next_code = _narrowed_language(model, source, narrow)
            if code is not None:
                options = dict(kwargs, language=code)
                options.pop('multilingual', None)
        text, info, word_end, rows, failed, passed = _one_decode(model, audio, options)
        # A final Whisper was unsure of, in whose decode nothing passed
        # Whisper's own checks and a segment it scored as speech failed them,
        # is decoded once more in the person's next language, and that decode
        # is the final when something in it passed (live 2026-12-14, build
        # #49: Tamil guessed tl 0.53 was decoded in English at a log
        # probability of -1.06; replayed in Tamil it gave clean words at
        # -0.61), or when the first decode kept no words at all and this one
        # kept some.  A final whose first decode has a segment that passed is
        # never replaced: those words are the person's (rv_95e7 F1).  A
        # caption is never decoded twice, nor is a window whose first decode
        # was called no speech, so room sound costs what it did.  One more
        # decode at most.
        if next_code and failed and not passed and closed in STREAM_FINAL_KINDS:
            first_code = options.get('language')
            (again_text, again_info, again_word_end, again_rows,
             _again_failed, again_passed) = _one_decode(
                 model, audio, dict(options, language=next_code))
            # The next language's decode is the final when something in it
            # passed, or when the first decode kept no words (it only
            # looped) and this one kept some (rv_87c6 F1: such a final went
            # out empty).
            take_next = again_passed or (not text and bool(again_text))
            logger.info("Decoded again in '%s': Whisper's checks failed the decode in '%s' "
                        "on a segment it scored as speech; kept '%s'",
                        next_code, first_code, next_code if take_next else first_code)
            if take_next:
                text, info, word_end, rows = (again_text, again_info,
                                              again_word_end, again_rows)
        kept_words[:] = rows
        return text, info, word_end

    try:
        text, info, word_end = _decode_on_faster_whisper(
            model_size or faster_whisper_model_size(), _decode)
    except Exception as e:
        # A load failure is recorded + warned by _get_faster_whisper_model,
        # a decode failure by _decode_on_faster_whisper. Don't re-log at 2Hz.
        logger.debug(f"faster-whisper transcribe({audio_path}) gave nothing: {e}")
        return None
    _record_whisper_success()
    out = {
        "text": text,
        # The model kept no words: report 'unknown', not the language it
        # detected in a window with nothing said.
        "language": (info.language if (text and info.language) else "unknown"),
    }
    quiet = _quiet_after_last_word(word_end, getattr(info, 'duration', None))
    if quiet is not None:
        out[QUIET_AFTER_WORDS] = quiet
    # A stream final only: the ceiling cuts in the longest quiet between them,
    # and every final keeps the words its speech labels call speech
    # (_emit_final).  Every other caller, the agents' whisper tool among them,
    # hands the whole answer on, so it gets none (rv_85b8 N2).
    if text and kept_words and closed in STREAM_FINAL_KINDS:
        out[KEPT_WORDS] = list(kept_words)
    return json.dumps(out)


#: Seconds of the decoded audio that came after the model's last kept word.
#: The stream ends an utterance on it (STREAM_PAUSE_SECONDS): the pause is
#: "the words stopped", read off the decode already run, with no loudness
#: rule and no second decode.  Measured 2026-11-30 on the 20 room clips: one
#: more second of room after the words moved this by 1.00 s on 20 of 20.
QUIET_AFTER_WORDS = 'quiet_after_words_s'


#: The words the model kept, as [start_s, end_s, word, probability,
#: no_speech_prob, avg_logprob] (the last three, Whisper's own signals, only
#: when the engine gives all of them; C13), in the decode's answer (worker
#: JSON only, never sent to a page).  Every reader reads fields 0-2 alone but
#: speech_confidence.  The stream cuts a buffer that
#: reached its 60 s ceiling in the longest quiet between them
#: (_cut_at_longest_quiet), so the ceiling never splits a word or a sentence
#: the pause would have ended (owner 2026-11-30: "we have auto pause based on
#: pause duration"); and a final keeps the ones its speech labels call speech
#: (_HeardSpeech), judging the ones they leave undecided (_speech_or_not).
KEPT_WORDS = 'kept_words'
#: How a stream's utterance ended, as the stream names its finals: the page
#: ended it, its pause ended it, or its 60 s ceiling did.  Only these finals
#: are answered with KEPT_WORDS.
STREAM_FINAL_KINDS = ('client', 'pause', 'flush')


def _cut_at_longest_quiet(words, duration_s, not_before_s=0.0):
    """Where to cut audio of ``duration_s`` seconds whose kept words are
    ``words`` ([start_s, end_s, word], in order), at the longest quiet the
    model heard, the quiet before the first word counting:
    (start_of_the_carry_s, words_sent).

    The final is everything before that point and the carry everything
    after it: nothing is dropped, because the quiet is quiet only to the
    recogniser and may hold a child's sounds it wrote no words for, which
    the phonetic model, the voice window and the learner still need
    (review rv_36c0 F1; owner 11-29: "nothing shd be missed neither by
    phonetic model nor by whisper").  The carry starts the way an
    utterance after a pause starts, STREAM_PAUSE_SECONDS before its first
    word, or half the quiet when that is shorter.  Measured 2026-11-30 on
    20 real recordings scored against their lines
    (design_1130/cut_truth_result.json): carried from the next word's own
    time the recogniser read 15/20 lines right, one pause before it 16/20
    (the uncut clips: 16/20).  Halving a long room instead carried most of
    it again at every ceiling (review rv_85b8 N1).

    The quiet is chosen among those whose next word starts at or after
    ``not_before_s`` (audio already carried once, at the front of this
    buffer), and the carry never starts before that point: no word lands in
    two finals or in none, and no audio is carried twice.

    None when the longest quiet is the one after the last word, or there are
    no words, or no quiet that may be cut (the whole buffer is one
    utterance, as before)."""
    if not words:
        return None
    best = None
    prev_end = 0.0
    for i, w in enumerate(words):
        start = float(w[0])
        gap = start - prev_end
        if gap > 0 and start >= float(not_before_s) and (best is None or gap > best[0]):
            best = (gap, start, i)
        prev_end = max(prev_end, float(w[1]))
    if best is None or float(duration_s) - prev_end >= best[0]:
        return None
    gap, quiet_to, sent = best
    carry_from = max(quiet_to - min(gap / 2.0, STREAM_PAUSE_SECONDS),
                     float(not_before_s))
    return (round(carry_from, 2), sent)


def _quiet_after_last_word(word_end, duration) -> Optional[float]:
    """Seconds between the model's last kept word and the end of the audio,
    or None when it kept no words or the audio's length is not known."""
    if word_end is None or duration is None:
        return None
    return round(max(0.0, float(duration) - float(word_end)), 2)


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
        # The segments that are kept (_segment_is_speech), joined
        # as the faster-whisper path joins them; with no segments, its raw
        # text.
        segs = result.get("segments") or []
        if segs:
            text = _segments_text(
                s.get("text", "") for s in segs
                if _segment_is_speech(s.get("no_speech_prob"), s.get("avg_logprob"),
                                      s.get("compression_ratio")))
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

    Returns number of new entries added.  A row already in the catalog (a
    saved one) is updated to these definitions, as the LLM seed does
    (ModelCatalog._populate_llm_models), so a corrected ranking reaches an
    install that saved the old one; what the owner set (enabled, pinned,
    auto_load, idle_timeout_s) and what the machine knows (downloaded,
    loaded, the measured residency) stay as they are.
    """
    from integrations.service_tools.model_catalog import ModelEntry, ModelType

    # The ranking is select_best's: quality * 100 + priority (+200 on the GPU,
    # +50 on disk).  Every row is at the default priority 50 but the approved
    # size.  Whisper small int8_float16 is the 12-01 pipeline ablation's pick
    # (codemix_1201/pipeline_ablation.py, owner's "best combination"): 44/48
    # words at normal pitch and 24/48 at child pitch in 288 MiB, 0.15 s an
    # utterance, where medium int8 heard 44/33 in 960 MiB at 0.28 s.  At 50
    # medium (87 + 50) beat it (80 + 50) wherever it fit, so build #20 decoded
    # with medium.  65 puts small above every bigger faster-whisper row by more
    # than its quality gap: 145 over medium's 137 and large's 144.
    # (id, name, vram_gb, ram_gb, disk_gb, quality, speed, tags, min_tier, priority)
    models = [
        # faster-whisper (primary engine, CTranslate2 INT8)
        ('stt-faster-whisper-tiny',   'Whisper Tiny (faster-whisper)',   0.0, 0.3, 0.15,
         0.60, 0.98, ['multilingual', 'cpu-friendly', 'faster-whisper'], 'lite', 50),
        ('stt-faster-whisper-base',   'Whisper Base (faster-whisper)',   0.2, 0.5, 0.30,
         0.72, 0.95, ['multilingual', 'cpu-friendly', 'faster-whisper'], 'lite', 50),
        ('stt-faster-whisper-small',  'Whisper Small (faster-whisper)',  0.5, 1.0, 0.46,
         0.80, 0.85, ['multilingual', 'faster-whisper'], 'lite', 65),
        ('stt-faster-whisper-medium', 'Whisper Medium (faster-whisper)', 1.5, 2.0, 1.50,
         0.87, 0.72, ['multilingual', 'faster-whisper'], 'standard', 50),
        # large-v3-turbo (2026-12-07, #358): here so the registry can fetch and
        # bench it, not to decode live.  Priority 0 keeps small the pick in
        # every state where the small row can be picked: turbo on disk scores
        # 92 + 0 + 200 (GPU fit) + 50 (on disk) = 342, under small not on
        # disk at 80 + 65 + 200 = 345.  A swap waits on the bench and the owner.
        ('stt-faster-whisper-turbo',  'Whisper Large v3 Turbo (faster-whisper)', 1.2, 2.0, 1.62,
         0.92, 0.70, ['multilingual', 'faster-whisper'], 'standard', 0),
        ('stt-faster-whisper-large',  'Whisper Large v3 (faster-whisper)', 3.0, 4.0, 3.10,
         0.94, 0.55, ['multilingual', 'faster-whisper'], 'full', 50),
        # sherpa-onnx (lightweight ONNX, no PyTorch)
        ('stt-sherpa-moonshine-tiny', 'Moonshine Tiny (sherpa-onnx, EN)', 0.0, 0.2, 0.08,
         0.62, 0.99, ['english-only', 'onnx', 'sherpa-onnx', 'cpu-friendly'], 'lite', 50),
        ('stt-sherpa-moonshine-base', 'Moonshine Base (sherpa-onnx, EN)', 0.0, 0.3, 0.15,
         0.68, 0.96, ['english-only', 'onnx', 'sherpa-onnx', 'cpu-friendly'], 'lite', 50),
        ('stt-sherpa-whisper-tiny',   'Whisper Tiny (sherpa-onnx)',      0.0, 0.3, 0.15,
         0.61, 0.97, ['multilingual', 'onnx', 'sherpa-onnx', 'cpu-friendly'], 'lite', 50),
        ('stt-sherpa-whisper-base',   'Whisper Base (sherpa-onnx)',      0.0, 0.4, 0.30,
         0.72, 0.92, ['multilingual', 'onnx', 'sherpa-onnx'], 'lite', 50),
        ('stt-sherpa-whisper-small',  'Whisper Small (sherpa-onnx)',     0.0, 0.7, 0.46,
         0.79, 0.80, ['multilingual', 'onnx', 'sherpa-onnx'], 'lite', 50),
        ('stt-sherpa-whisper-medium', 'Whisper Medium (sherpa-onnx)',    0.0, 1.5, 1.50,
         0.86, 0.65, ['multilingual', 'onnx', 'sherpa-onnx'], 'standard', 50),
    ]

    added = 0
    for (mid, name, vram, ram, disk, quality, speed, tags, min_tier, priority) in models:
        definition = dict(
            name=name, model_type=ModelType.STT,
            source='github' if 'sherpa' in mid else 'huggingface',
            vram_gb=vram, ram_gb=ram, disk_gb=disk,
            min_capability_tier=min_tier,
            # The engine that runs the row, by its STT_ENGINE_IMPORTS name.
            backend='sherpa_onnx' if 'sherpa' in mid else 'faster_whisper',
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
            capabilities={
                'realtime': True,
                'diarization': False,
                'multilingual': ('multilingual' in tags),
            },
            quality_score=quality, speed_score=speed, priority=priority,
            languages=['multilingual'] if 'multilingual' in tags else ['en'],
            tags=tags,
        )
        # A saved row is brought up to this definition and claimed for this
        # populate run, the way the LLM seed's rows are (update_seeded): this
        # install's rows were all priority 50, so build #20 decoded with medium.
        if catalog.update_seeded(mid, **definition):
            continue
        catalog.register(ModelEntry(id=mid, idle_timeout_s=300, **definition), persist=False)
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
    'stt-faster-whisper-turbo':  'large-v3-turbo',
    'stt-faster-whisper-large':  'large-v3',
}


#: Sizes whose CTranslate2 weights are not under Systran's name.  Systran never
#: published large-v3-turbo; faster-whisper's own size map (1.2.1) loads it from
#: this repo, so the fetch and the on-disk check must look there too.  Kept in
#: code, not on the catalog row: an admin edit of a row must not move the fetch
#: away from what WhisperModel(size) loads, and importing faster_whisper for
#: its map would load ctranslate2 into the parent.
_FASTER_WHISPER_REPOS = {
    'large-v3-turbo': 'mobiuslabsgmbh/faster-whisper-large-v3-turbo',
}


def _faster_whisper_repo(model_size: str) -> str:
    """The Hugging Face repo that holds faster-whisper's weights for a size."""
    return _FASTER_WHISPER_REPOS.get(model_size, f'Systran/faster-whisper-{model_size}')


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
                      closed: bool = False, languages=None) -> str:
    """Try each STT engine in priority order; return the first that answers.

    Engine priority: faster-whisper → sherpa-onnx → openai-whisper.
    ``model_size`` is the faster-whisper size the parent decided for this
    worker (see ``_stt_call``); the other engines pick their own.
    ``languages``: the person's languages and English, which an unsure
    faster-whisper window is decoded in (_narrowed_language); the other
    engines decode as before.

    Returns JSON string with 'text' and 'language' keys.  Callers go
    through _transcribe_impl, which hands this result on as it is.
    """
    # 1. Try faster-whisper (preferred — CTranslate2, 4x faster, multilingual)
    try:
        import faster_whisper  # noqa: F401
        result = _faster_whisper_transcribe(audio_path, language, model_size,
                                            closed=closed, languages=languages)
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


# Who spoke when (integrations/audio/speaker_turns.py) is NOT asked here: a
# window handed to the decode is decoded.  HARTOS 36c049749 asked it about
# every window before the decode and skipped the decode when it answered
# "nobody"; a word that starts at the first sample of a window was missed (10
# of 36 cases, review rv_36c0, 30 Nov 2026), and asking about the whole
# window cost 0.4 s at 6 s of audio and 4 s at 20 s.
#
# On an open mic its labels now decide what is kept, earlier, in the stream
# handler (_SpeechLabels).  Owner 2026-12-01, on 60 s of room sound decoded as
# 'jw': "we added NeMo for exactly this and benchmarked".  Fresh 4 s windows
# stepping 1 s answer the first-sample miss: every second is labelled in 4
# windows and 3 of them have audio in front of it.  Measured 12-01 on a 699 s
# real-room timeline (window_bench.py): child 20/20, soft 20/20,
# slow+fan+quiet 48/48 found; 2.9 s of 396 s of room called speech; 0.34
# CPU-seconds per audio second on one thread.  The stream's first second has
# no window with audio in front of it, and it is judged like any other (C2).
# What is measured about it: with the union reading, speech running past the
# stream's first second is labelled after 1 s in 55 of 55 clips longer than
# 1 s (the default reading missed 5; n1_bench 12-02, which skips clips of 1 s
# or less and does not score the first second).  A word wholly inside the
# first second was measured once: on installed build #24 (12-04 03:24Z, real
# time, the S_edge probe, ablation_1203/runs/sedge_1204) a child's "ball" at
# sample 0 was labelled (final start=0.00 end=2.30 judged=yes voices=1).


def _transcribe_impl(audio_path: str, language: str = None,
                     model_size: Optional[str] = None,
                     closed: bool = False, languages=None) -> str:
    """Transcribe audio — runs inside the worker subprocess (or in the
    parent, where no worker could be started: _stt_call).

    The one place every engine's result leaves through.  Both callers reach
    STT through here (`whisper_transcribe` for files, `_transcribe_buffer` for
    the realtime stream that feeds the composer); engine selection stays in
    `_run_engine_chain`.

    Returns JSON string with 'text' and 'language' keys.
    """
    # Nothing drops or rewrites the model's text after the decode (owner
    # 2026-11-30: "ingest each seperated source so that the agent decides
    # what to respond to").  Until then an "energy gate" emptied it when a
    # voice detector had heard no speech, and a text rule emptied lines that
    # were only a sound tag such as "(applause)".
    return _run_engine_chain(audio_path, language, model_size, closed=closed,
                             languages=languages)


# The faster-whisper size the live worker was spawned for.  Decided by
# _stt_call at the request that (re)spawns the worker and held for the
# worker's life (and, where no worker could be started and this process
# decodes, for the app's life), so free-VRAM movement between requests cannot flip the
# worker between sizes (each flip is a reload; a size never fetched is a
# download inside the request window, #677).
_stt_worker_size: Optional[str] = None


def _stt_placement(vram_key: str) -> Optional[str]:
    """Where the next STT worker starts: the one placement ladder's answer for a live stream
    (vram_manager.suggest_offload_mode, asked as the speech labeller asks it,
    speaker_turns._ask_the_ladder).  'gpu' when the card's free VRAM covers this size's need,
    else 'cpu' at the same size, which is where every box without NVIDIA already decodes.  A
    'cpu_only' answer (the CPU is measured below real time for it) starts on the CPU too, so
    speech input is never switched off (rv_ladder F1; whether it should be is the owner's call).

    The worker's run_mode is its own contract (gpu_worker): off the GPU it books no VRAM, stops
    no other worker, and its child sees no CUDA, so the model loads on the CPU.  Build #20
    (12-02): with run_mode left unset, a refused booking still started Whisper on a full card;
    it hung 180 s twice and every open mic behind it got nothing.  None (the start as before)
    only when the ladder cannot be asked.

    _stt_call asks it at each start, and on every request while the worker runs on the CPU
    (#333), so an answer logs nothing here: the start is logged where it is decided
    (_stt_call), and a move where it happens (gpu_worker.ToolWorker._get_or_start)."""
    try:
        from .vram_manager import vram_manager
        mode = vram_manager.suggest_offload_mode(vram_key, need='live')
    except Exception:
        logger.warning("STT: the placement ladder could not be asked for %s; the worker "
                       "is placed as before", vram_key, exc_info=True)
        return None
    return 'gpu' if mode == 'gpu' else 'cpu'


# Held from the start that asks until its ask ends, so two requests that find the worker dead
# together, or a start that comes while an ask still waits for the chat model, ask once.
_stt_room_ask = threading.Lock()


def _ask_for_gpu_room(model_size: str, vram_key: str) -> None:
    """A worker that starts on the CPU asks for GPU room, once, on a thread of its own
    (model_orchestrator.make_gpu_room: the chat model steps down one mode, and no other model
    is closed for it).  Build #40 (10 Dec 15:51 IST): back from its idle stop with 0.87 GB
    free, Whisper decoded on the CPU at p50 10.4 s, p90 26.8 s, and the room never came by
    itself because nothing asked for it (#393).

    Never inside the request: the step waits for the chat model's gap and restarts it, which
    here would be the 12-02 hang again for every open mic.  The start goes on at once on the
    CPU, and nothing is restarted from here: when the step made the room, the next request's
    own question to the ladder moves the worker (#333, _stt_call).  When the ladder still says
    'cpu' after the step, the orchestrator gives it back.  The room is the worker's until it
    stops: its ToolWorker tells the lifecycle where it runs (gpu_worker._note_device), the
    lifecycle's tick finds a worker that is no longer alive and marks its record unloaded
    (_refresh_memory_state), and the chat model then moves back up."""
    if not _stt_room_ask.acquire(blocking=False):
        return

    def _ask():
        try:
            from .model_orchestrator import get_orchestrator
            for catalog_id, size in _CATALOG_ID_TO_FASTER_WHISPER_SIZE.items():
                if size == model_size:
                    made = get_orchestrator().make_gpu_room(
                        catalog_id, lambda: _stt_placement(vram_key) == 'gpu')
                    logger.info("STT: GPU room asked for %s: %s", catalog_id,
                                'made, the worker moves at its next request' if made
                                else 'none made, the worker stays on the CPU')
                    break
        except Exception:
            logger.warning("STT: GPU room could not be asked for %s; the worker stays on "
                           "the CPU", vram_key, exc_info=True)
        finally:
            _stt_room_ask.release()

    try:
        threading.Thread(target=_ask, daemon=True, name='stt_gpu_room').start()
    except Exception:
        # No thread could be started: the request goes on, and a later start can ask.
        _stt_room_ask.release()
        logger.warning("STT: GPU room was not asked for %s", vram_key, exc_info=True)


class _LiveTurn:
    """One live decode's place in the line (_DecodeTurns).  Its stream gives
    it up when the utterance's final is asked; ``undecoded`` says the decode
    was still waiting then and never ran."""
    __slots__ = ('given_up', 'undecoded')

    def __init__(self):
        self.given_up = False
        self.undecoded = False


class _DecodeTurns:
    """Whose audio the one Whisper decodes next.

    The worker answers one request at a time and took them in whatever order
    its lock handed out, so a final could wait behind another stream's live
    decodes.  c9eb2fc0b kept Whisper free for the final by spacing live
    decodes out by their own cost; live 2026-12-14 08:46 IST that left a
    phone's 3.5 s utterance one live decode.  Owner 2026-12-14: "spacing shd
    not be always , we just queue and prioritise the segment cancelling old
    when final segment arrives".

    One request is answered at a time, as before.  A request whose words
    someone waits for (a final, an upload, a language detect) goes before
    every waiting live decode, in the order asked; live decodes go in the
    order asked when no such request waits.  A live decode still waiting when
    its stream gave it up is never decoded: the final holds the same audio
    and more.  One the worker has begun is not stopped (it cannot be), and
    its words are true.

    Scalability: two short lists under one condition; a stream has at most
    one live decode waiting, so the lists are as long as the open streams.
    """

    def __init__(self):
        self._changed = threading.Condition()
        self._decoding = False
        self._waited_for = []
        self._live = []

    @staticmethod
    def live() -> _LiveTurn:
        return _LiveTurn()

    def take(self, turn: Optional[_LiveTurn] = None, live: bool = False) -> bool:
        """Wait for this request's turn.  False: a live decode given up while
        it waited (nothing is held, done() is not owed)."""
        place = object()
        line = self._live if live else self._waited_for
        with self._changed:
            line.append(place)
            try:
                while True:
                    if turn is not None and turn.given_up:
                        turn.undecoded = True
                        return False
                    if (not self._decoding and line[0] is place
                            and not (live and self._waited_for)):
                        self._decoding = True
                        return True
                    self._changed.wait()
            finally:
                line.remove(place)
                self._changed.notify_all()

    def done(self) -> None:
        with self._changed:
            self._decoding = False
            self._changed.notify_all()

    def give_up(self, turn: _LiveTurn) -> None:
        with self._changed:
            turn.given_up = True
            self._changed.notify_all()


_stt_turns = _DecodeTurns()

#: In an answer from _stt_call: the request was a live decode given up before
#: its turn, so nothing was decoded (_DecodeTurns).
UNDECODED = 'undecoded'


def _stt_call(req: dict) -> dict:
    """The ONE parent-side entry to the STT worker.

    Every STT request (file transcribe, language detect, the streaming
    buffer) goes through here, in its turn (_DecodeTurns): a live decode
    (a transcribe with ``closed`` False) gives way to every other request,
    and carries its stream's _LiveTurn on this thread (_decode_timing).
    """
    live = req.get('op') == 'transcribe' and req.get('closed') is False
    turn = getattr(_decode_timing, 'live_turn', None) if live else None
    if not _stt_turns.take(turn, live):
        return {'text': '', UNDECODED: True}
    try:
        return _stt_answer(req)
    finally:
        _stt_turns.done()


def _stt_answer(req: dict) -> dict:
    """One STT request answered, at the size and in the place decided here.

    Each request carries the faster-whisper size the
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
        # One reading of the worker's life decides both the size and the place, so a worker
        # that dies between two readings is never sized for one life and placed for another.
        alive = _stt_tool.is_alive()
        if not alive or _stt_worker_size is None:
            _stt_worker_size = faster_whisper_model_size()
            _stt_tool.vram_budget = _vram_key_for_size(_stt_worker_size)
        if not alive:
            _stt_tool.run_mode = _stt_placement(_stt_tool.vram_budget)
            if _stt_tool.run_mode is not None:
                logger.info("STT: the worker starts on %s (%s)",
                            'the GPU' if _stt_tool.run_mode == 'gpu' else 'the CPU',
                            _stt_tool.vram_budget)
            if _stt_tool.run_mode == 'cpu':
                _ask_for_gpu_room(_stt_worker_size, _stt_tool.vram_budget)
        elif (_stt_tool.run_mode == 'cpu'
              and _stt_placement(_stt_tool.vram_budget) == 'gpu'):
            # The card has room for this worker again.  Under an open mic the worker is in use
            # all day, so the idle stop that would have asked the ladder at the next start never
            # comes: build #36 (8 Dec) stayed on the CPU from 10:18 to 16:56 IST, decoding at
            # 5.3-21.8 s against 0.4-0.8 s on the GPU (#333).  Only the place is said here: the
            # worker's own lock decides the restart and books the room first, so two requests in
            # flight restart it once (ToolWorker._get_or_start).  A 'cpu' or no answer changes
            # nothing.
            _stt_tool.run_mode = 'gpu'
        req['model_size'] = _stt_worker_size
        result = _stt_tool.call(req)
        if not _worker_cannot_start(result):
            # No second request can have moved STT into this process while this
            # one waited on the worker (rv_stt2 F1's two starts, two models):
            # requests take turns here (_DecodeTurns), and the move is decided
            # inside a turn.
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


def whisper_transcribe(audio_path: str, language: str = None, person=None) -> str:
    """Transcribe audio file to text, on the STT worker.

    Runs the STT engine chain in a dedicated worker subprocess so that
    CUDA OOM / CTranslate2 crashes / PyTorch DLL segfaults can't kill
    the parent process.  Only where no worker could be started (a build
    that cannot run one, a missing package, a start that ran out of its
    time) is it answered in this process (_stt_call).

    Args:
        audio_path: Path to audio file (WAV, MP3, WebM, etc.)
        language: Optional language code. Auto-detect if None.
        person: the signed-in person the clip is from (the phone's upload;
            owner 2026-12-05: the child speaks on the phone).  A clip
            Whisper is unsure of is decoded in their languages and English,
            as their own mic's stream is (_narrowing_languages).  None
            decodes as before.

    Returns:
        JSON string with 'text' and 'language' keys.
    """
    languages = _narrowing_languages(person, language)
    result = _stt_call({
        'op': 'transcribe',
        'audio_path': audio_path,
        'language': language,
        'languages': list(languages) if languages else None,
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


def _clip_pcm(data: bytes) -> Optional[bytes]:
    """A clip's bytes as the stream's PCM16 16 kHz mono: a WAV already in
    that format as it is (a phone records it so), anything else through
    _container_to_pcm, the stream's own converter.  None when it is not
    audio."""
    import io
    import wave
    try:
        with wave.open(io.BytesIO(data), 'rb') as wf:
            if (wf.getnchannels() == STREAM_CHANNELS
                    and wf.getsampwidth() == STREAM_BYTES_PER_SAMPLE
                    and wf.getframerate() == STREAM_SAMPLE_RATE
                    and wf.getcomptype() == 'NONE'):
                return wf.readframes(wf.getnframes()) or None
    except (wave.Error, EOFError) as e:
        logger.debug("STT clip: not a plain WAV (%s); the stream's converter reads it", e)
    return _container_to_pcm(data) or None


def transcribe_clip(audio_path: str, language: str = None, person=None,
                    mic: Optional[str] = None) -> str:
    """A finished clip from a person's device (the phone's upload to
    /api/voice/transcribe), heard by the same speech loop as the desktop
    mic.  Owner 2026-12-05: "the line of code where the two streams from
    desktop and phone ... shd be the same place where all our enhancements
    shd be".

    The clip goes through _stt_stream_handler on the stream server's own
    loop, the way the call producers send theirs
    (livekit_transcript_subscriber, discord_voice_recv_sink): one
    connection for ``person`` (its user_id), {type:config, clip:true} so no
    interim is decoded for it, the clip's PCM, {control:final}, and the
    answer at {flushed:true}.  Its final is _emit_final's, every layer
    included: the decode in the person's languages, the voice heard, the
    sounds a speech agent wants (a clip Whisper wrote no words for too),
    the learner under the person's consent, the hearing record (``mic``
    names the device there) and the log line.  The clip becomes PCM here,
    on the caller's thread, never in the stream's reader, which also reads
    the desktop mic.

    Returns JSON as whisper_transcribe does: {'text', 'language'}, 'text'
    '' when nothing was said, and 'error' when the clip was not heard (not
    audio, no speech loop, no answer within STREAM_DRAIN_TIMEOUT_S, or a
    decode that failed).  An uploaded clip's audit line
    (_audit_transcript) is written as before.
    """
    from urllib.parse import urlencode
    out = {'text': '', 'language': 'unknown'}
    try:
        with open(audio_path, 'rb') as f:
            pcm = _clip_pcm(f.read())
    except OSError as e:
        pcm = None
        logger.warning("STT clip: the upload was not read: %s", e)
    if not pcm:
        out['error'] = 'the clip could not be read as audio'
        return json.dumps(out)
    port = get_stt_stream_port() or start_stt_stream_server()
    if not port:
        out['error'] = 'the speech loop is not running'
        return json.dumps(out)
    url = f'ws://127.0.0.1:{port}/'
    if person:
        url += '?' + urlencode({'user_id': str(person)})
    config = {'type': 'config', 'clip': True}
    if language:
        config['language'] = language
    if mic:
        config['mic'] = {'label': str(mic)}
    texts = []
    try:
        from websockets.sync.client import connect
        with connect(url, max_size=2 * 1024 * 1024,
                     open_timeout=STREAM_DRAIN_TIMEOUT_S) as ws:
            ws.send(json.dumps(config))
            for at in range(0, len(pcm), STREAM_CHUNK_BYTES):
                ws.send(pcm[at:at + STREAM_CHUNK_BYTES])
            ws.send(json.dumps({'control': 'final'}))
            while True:
                answer = json.loads(ws.recv(timeout=STREAM_DRAIN_TIMEOUT_S))
                if answer.get('flushed'):
                    break
                if answer.get('error'):
                    out['error'] = str(answer['error'])
                elif answer.get('notice'):
                    out['notice'] = answer['notice']
                elif answer.get('is_final') and answer.get('text'):
                    texts.append(answer['text'])
                    out['language'] = answer.get('language') or out['language']
    except TimeoutError:
        out['error'] = ('the speech loop did not answer within %s s'
                        % STREAM_DRAIN_TIMEOUT_S)
    except Exception as e:
        logger.warning("STT clip: not heard through the speech loop", exc_info=True)
        out['error'] = 'the speech loop failed: %s' % (str(e) or type(e).__name__)
    out['text'] = ' '.join(texts)
    if out['text']:
        out.pop('error', None)
        _audit_transcript(audio_path, json.dumps(out), language)
    return json.dumps(out)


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
# Streaming STT WebSocket Server (faster-whisper)
#
# Pattern: a standalone asyncio WebSocket server started in a daemon thread.
#
# Protocol:
#   Client → Server: binary PCM16 audio chunks (16kHz mono) OR
#                     binary WebM/Opus blobs (auto-detected, converted via ffmpeg)
#   Server → Client: JSON {"text": "...", "language": "en", "is_final": true/false},
#                     and {"flushed": true} after the final(s) of each
#                     {"control": "final"} the client sends
#
# The server accumulates audio in a per-connection buffer. When the model's
# words stop (or the buffer reaches its ceiling), it transcribes the buffer with
# faster-whisper and sends back the result. Partial results are sent
# every 2s of accumulated audio for low-latency interim display.
# ═══════════════════════════════════════════════════════════════

_stt_ws_server = None
_stt_ws_port = None

STREAM_SAMPLE_RATE = 16000
STREAM_BYTES_PER_SAMPLE = 2
STREAM_CHANNELS = 1
# Transcribe every 2s of audio for interim results
# 1 s (2 s until 2026-11-30): a pause is read off an interim decode, so it is
# noticed at most one tick after it happens.
STREAM_CHUNK_SECONDS = 1
# The words have stopped for this long = the utterance is over.  The chat page
# of 2026-10-30 sent after 1 s with no new words ("Auto-send after 1s of
# silence (fast conversational flow)"); the owner 2026-11-30: "ideally the
# pause shd decide them".
STREAM_PAUSE_SECONDS = 1.0
STREAM_CHUNK_BYTES = STREAM_SAMPLE_RATE * STREAM_BYTES_PER_SAMPLE * STREAM_CHANNELS * STREAM_CHUNK_SECONDS
# Max buffer before forced transcription (60 s)
# Owner 2026-11-30: "or 60 seconds fixed interval" when no pause ends it (30 until then).
STREAM_MAX_BUFFER_BYTES = STREAM_SAMPLE_RATE * STREAM_BYTES_PER_SAMPLE * STREAM_CHANNELS * 60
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
# An open mic's speech labels are counted per this much audio: the resolution
# the label rules were replayed at on the 699 s real-room timeline
# (replay_bench.py 12-01: 0 s of labelled speech cut, the closest cut 2.31 s
# before a clip's first label).
STREAM_LABEL_BIN_SECONDS = 0.05


def _narrowing_languages(person, language=None):
    """The languages an unsure window of ``person``'s own mic is decoded in
    (core.user_lang.stt_languages: the languages their agent saved for them,
    their preferred language and English, owner 2026-12-05), or None: a
    forced language (the stream's {type:config}) decides alone, and a
    stream with no person of its own (a call's speakers
    chose nothing here) decodes as before.  Read on the decode's thread,
    never the stream's loop: the person's store is a file.  A failure means
    no narrowing for this window, never a failed decode."""
    if language or not person:
        return None
    try:
        from core.user_lang import stt_languages
        from integrations.service_tools.phonetic_tool import current_agent
        return stt_languages(person, current_agent(person))
    except Exception:
        logger.warning('STT: the language set could not be read; this window '
                       'decodes as before', exc_info=True)
        return None


def _transcribe_final(audio_buffer, language=None, kind='final', person=None):
    """One final decode on this thread: (words, language, the model's kept
    words with their times, or None when the decode gave none, and why the
    decode failed, or None when it did not: _transcribe_buffer).  ``person``:
    the user whose own mic this is (None for a call), for the languages an
    unsure window is decoded in (_narrowing_languages)."""
    _decode_timing.kept_words = None
    _decode_timing.failed = None
    text, lang = _transcribe_buffer(audio_buffer, language=language, kind=kind,
                                    languages=_narrowing_languages(person, language))
    return (text, lang, getattr(_decode_timing, 'kept_words', None),
            getattr(_decode_timing, 'failed', None))


def _carry_in_front(buf, carried: bytes) -> None:
    """Put ``carried`` in front of what ``buf`` holds, in the same object, so
    whoever holds it (the reader, or a final waiting on this one) reads the
    carried audio first and then what arrived after it."""
    after = buf.getvalue()
    buf.seek(0)
    buf.truncate(0)
    buf.write(carried)
    buf.write(after)
    # The next ceiling never carries this audio again (_cut_at_longest_quiet,
    # not_before_s), so no audio is decoded more than twice.
    buf.carried_bytes = len(carried)


def _cut_head(buf, nbytes: int) -> None:
    """Take ``nbytes`` off the front of ``buf``, in the same object, so
    whoever holds it keeps it; audio carried in front of it
    (_carry_in_front) is less by what went."""
    rest = buf.getvalue()[nbytes:]
    buf.seek(0)
    buf.truncate(0)
    buf.write(rest)
    carried = getattr(buf, 'carried_bytes', 0)
    if carried:
        buf.carried_bytes = max(0, carried - nbytes)


async def _emit_final(websocket, audio_buffer, stt_lang, call_id, user_id,
                      kind: str = 'final', carry_into=None, heard=None,
                      end: Optional[int] = None, lane=None, tail=None,
                      closed=None, record=None, clip: bool = False,
                      live=None) -> bool:
    """Transcribe the FULL accumulated buffer and emit one final result.

    Single source for finalization, shared by the {control:final}, 60 s
    max-buffer flush, and pause-finalize paths so all three behave
    identically (no parallel finalization logic — #131 Gate-2/4).  Returns
    whether a non-empty transcription was sent.  Caller resets the buffer
    (it is caller-local).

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

    ``heard``: an open mic's speech labels for this final, snapshotted when
    it closed (_HeardSpeech), and ``end``: where its audio ends in the
    connection, in bytes.  The final keeps the words they place in labelled
    speech, does not send those in audio they settled silent, and has the
    words they leave undecided (near speech, or not yet settled) judged by
    speech_confidence (C13, _speech_or_not); after the send the camera may
    teach it about those (_taught_by_sight).  The words it does not send
    are not lost: on a signed-in person's own mic they go, once a final and
    off its path, to that person's voice window as heard and not sent
    (_heard_unsent; voiceprint.heard_unsent), on a '?' line.  They are
    never in the final, its tags, its log line or its record.  Its start is
    taken here, after the finals before it are done, since a ceiling final
    may have carried audio in front of it.
    Its voice is heard by the labelled speech in it (_HeardSpeech.speech_of,
    C8): the voiceprint never takes the room around the speech, and the
    phones still hear all of it.  A final with labelled speech that Whisper
    wrote no words for is heard too (voiceprint keeps it for a stream with
    an agent).

    ``lane``: that open mic's _SpeechLabels, given with ``heard``.  For a
    mic final (design_1201 speaker_turns_live.md):
      * No hint goes to the decode (rv_1ab3 F1: a chat hint rewrote one-word
        answers, "ball" as "No. All.", and wrote the agent's own line in as
        the person's words).  Nor do a speech agent's lesson words (C12,
        removed by the owner 12-04 on rv_c12's measurement: 13 of 18 near
        words right unhinted, 10 of 18 hinted, "bowl" heard as "ball").
        The phones are never hinted: they hear the audio alone.
      * S4: after the ONE decode, when a label window over the utterance
        heard two or more voices (_HeardSpeech.two_voices), the final waits
        for who spoke when in it (_SpeechLabels.diarize, at most
        DIARIZE_TIMEOUT_S); a one-voice final goes out at once.  With two or
        more voices ONE final carries the words grouped by voice, the
        voices in the order they first spoke (_grouped_final).  Each
        voice's own audio is heard for the voice window, and the phones a
        speech agent wants are worked out per voice there.  No answer, or
        one voice: today's final.

    ``tail``: the label window over this final's end (_SpeechLabels.tail,
    C1 plan 12-03), asked as it closed so it labels while the decode runs;
    None when the labels were not acting then (off, lapsed, or a label
    running past its step).  Its answer is in ``heard`` before the keep rule
    and two_voices read it, so the final is judged up to its last sample.
    The keep rule still drops a word only where ``needed`` windows answered:
    the tail is one more answer, never a verdict on its own (hevolve-66e6
    12-03).  A final whose window did not answer goes as today.

    ``record``: the stream's hearing record (#336), or None.  It is given the
    bytes Whisper decoded, the labelled speech the voiceprint was given, each
    voice's audio after who spoke when, this final's counts and tags (the
    log line's), and the text that was sent, when something was.

    ``closed``: (time.monotonic(), the connection bytes received) when the
    final closed, so its connection seconds map to the camera's frame times
    (C11, identity design 12-03).  After an open mic's final is sent, when
    its labels heard one voice and no persona profile named that voice, the
    voice goes once, off the final's path, to ResonanceIdentifier
    .bind_by_sight with the time of its longest labelled span: a camera frame
    from that span may bind the first voice of one of the agent's personas
    (owner 12-03: "leverage vision service for first voice signature
    acquisition").  One at a time per stream, never a loop; the stream's end
    waits for it as it waits for who spoke when (_SpeechLabels.close).

    ``clip``: the connection carries one finished clip from a person's
    device (transcribe_clip), answered at {"flushed": true}, after which the
    phone sends the words as a turn at once.  Such a final's voice is heard
    before this returns, so that turn's voice window already holds it, with
    the sounds a speech agent wants, as the phone's route heard a clip
    before it answered.  Any other stream's final with no labels (the
    page's push-to-talk, an open mic before its labels act) is heard off
    the path as before: the page acts on the final itself.  A labelled
    final already waits for its voice; a call's is not heard here.

    Every final logs one line of counts and tags, never its words (ablation
    plan 12-03, 2.1): its start and end in connection seconds, its kind,
    words decoded and sent, whether the label window over its end answered
    before the send (tail=yes|no; a sent final with no answer ends "no tail
    label"), its voices and their tags, the hint (none is applied), the
    decode's ms, and the ms from the decode to the send (the tail, who
    spoke when and each voice's hearing), and (C13) how many words the
    labels left undecided, how many of those speech_confidence dropped
    (judged_out), and its state (confidence=none|learning|ready).  tail=yes is not a verdict on
    every word: the keep rule drops a word only where ``needed`` windows
    answered, so the newest 1 to 1.5 s still goes out unjudged
    (hevolve-66e6 12-03; rv_9403 F1).
    """
    import asyncio
    import functools
    loop = asyncio.get_running_loop()
    pcm = audio_buffer.getvalue()
    decoded_pcm = pcm       # what Whisper decodes, before any flush cut
    bytes_per_s = float(STREAM_SAMPLE_RATE * STREAM_BYTES_PER_SAMPLE)
    start_s = (end - len(pcm)) / bytes_per_s if end is not None else None
    # On a thread, not the loop: the loop also reads every stream's audio and
    # answers its keepalive, and a decode held it (owner's mic 2026-11-24
    # 14:39: audio arrived in bursts, then the socket closed unseen).  Requests
    # take turns at _stt_call (_DecodeTurns), a final before any live decode.
    decode_from = time.perf_counter()
    text, lang, kept, failed = await loop.run_in_executor(None, functools.partial(
        _transcribe_final, audio_buffer, language=stt_lang, kind=kind,
        person=user_id if user_id and not call_id else None))
    decoded_at = time.perf_counter()
    notice = _stt_last_notice
    # ``live``: this utterance's interim, when one was still in flight as the
    # final was asked.  The final asked for Whisper without waiting for it
    # (_finalize), and Whisper answered the interim first; but the two answers
    # come back on two threads, so the final's could reach this loop first
    # (rv_bce3 A1: 11 of 150 finals were sent before their own interim, and 2
    # of 100 wordless finals left the late live words on the page).  Nothing
    # of this final is sent until that interim has sent or dropped its own.
    # An interim that is done already is not waited for: asyncio.wait gives
    # the loop a pass even then, and the final goes on as if it had none.
    if live is not None and not live.done():
        await asyncio.wait({live})
    # The 60 s ceiling (kind 'flush') is cut in the longest quiet the model
    # heard, never where the bytes ran out: the words and audio before the
    # cut are this final, the audio after it goes in front of the next
    # utterance (``carry_into``) and is decoded with it.  Nothing is dropped,
    # and everything below hears only this final's own audio, so each byte
    # is heard once (hartos-91; rv_36c0 F1).  A final with no words before
    # the cut goes on the way any final with no words does.
    words = kept
    if kind == 'flush' and carry_into is not None and text:
        seconds = len(pcm) / bytes_per_s
        carried_before = getattr(audio_buffer, 'carried_bytes', 0) / bytes_per_s
        cut = (_cut_at_longest_quiet(kept, seconds, not_before_s=carried_before)
               if kept else None)
        if kept is None:
            logger.info("STT final (flush): the decode gave no word times; "
                        "cut at the %.1f s ceiling", seconds)
        elif cut is not None:
            carry_from = int(cut[0] * STREAM_SAMPLE_RATE) * STREAM_BYTES_PER_SAMPLE
            if 0 < carry_from < len(pcm):
                _carry_in_front(carry_into, pcm[carry_from:])
                pcm = pcm[:carry_from]
                words = kept[:cut[1]]
                text = ''.join(w[2] for w in words).strip()
                logger.info("STT final (flush): cut in the longest quiet at "
                            "%.2f s; %d word(s) sent, %.1f s carried to the "
                            "next utterance", cut[0], cut[1], seconds - cut[0])
    # C1: the label window over this final's end has been labelling while it
    # decoded; the final waits for its answer (owner 12-03: NeMo is faster
    # than real time), at most DIARIZE_TIMEOUT_S from the close.  A final
    # with no words never waits past its decode.  A mic stop's final waits
    # like any other (C2b, rv_a255 F1): the page closes the socket on the
    # {"flushed": true} sent after it (Nunba e6c363a6), not on a timer.
    judged = False
    if tail is not None:
        if not tail.done() and not text:
            tail.set_result(None)
        judged = bool(await tail)
    decoded = len(words) if words else len(text.split())
    # An open mic's final keeps the words its speech labels place in labelled
    # speech (_HeardSpeech; owner 11-30, "keep only the spkdn") and drops the
    # ones in audio they settled silent; the words they leave undecided are
    # judged by cross-modal confidence learned on this device (C13,
    # _speech_or_not, on a thread).  A final with no labels, or no word
    # times, is sent as the model wrote it.
    undecided, judged_out, unsent = [], 0, []
    if heard is not None and words and text and start_s is not None:
        said, undecided, judged_out, unsent = await loop.run_in_executor(
            None, _speech_or_not, heard, start_s, words)
        if len(said) < len(words):
            text = ''.join(w[2] for w in said).strip()
            words = said
    # C8: the labelled speech in this final, which its voice is heard by (the
    # phones still hear all of it).  None for a final with no labels, which
    # is heard whole as before.
    voiced = (heard.speech_of(start_s, pcm)
              if heard is not None and start_s is not None else None)
    labelled = voiced       # the labels' speech, before C8b (#336's record)
    # C8b: labelled speech under voiceprint's MIN_SECONDS (a one-word answer,
    # "Ball!") gives CAM++ too little to take a voiceprint from, so the final
    # is heard whole, as before C8 and as a final with no labels.  A final
    # with no labelled speech at all (b'') still gets none.
    from integrations.audio.voiceprint import MIN_SECONDS
    if voiced and len(voiced) < MIN_SECONDS * STREAM_SAMPLE_RATE * STREAM_BYTES_PER_SAMPLE:
        voiced = None
    sent =len(words) if words and text else len(text.split())
    tags, out_at = [], None
    # What the voice hearing got (#336's record): 'voices' (each voice's
    # audio, S4), 'whole', 'speech' (the labelled speech) or 'none' (no
    # voiceprint); None when nothing was heard.  Each voice's clip is kept
    # for the record, which writes after the send.
    handed, voices = None, []
    # Each voice's print, for the record's row: its tag, its score against
    # the voices known and whether it founded a new one.  Numbers only; the
    # same-voice line is tuned from them (owner 2026-12-11, two people shown
    # as voices A to F).
    prints = []
    if text:
        # S4: who spoke when, before the send, only when a label window over
        # this utterance heard two or more voices (rv_1ab3 F2); a one-voice
        # final goes out at once, its audio kept as the next request's
        # history.  Each voice's audio is heard (its voiceprint letter names
        # it, its phones are worked out for a speech agent), and the one
        # final carries every word by voice.
        shown, each_heard = text, False
        if lane is not None and user_id and not call_id and words:
            asked = lane.diarize(pcm, ask=heard.two_voices(
                start_s, start_s + len(pcm) / bytes_per_s) if start_s is not None else False)
            turns = None
            if asked is not None:
                answer, offset_s = asked
                turns = await answer
            sources = _sources_of(turns, offset_s, pcm, words) if turns else None
            if sources:
                named = []
                for audio, said in sources:
                    told = await loop.run_in_executor(
                        None, _hear_voice, user_id, audio,
                        ''.join(str(w[2]) for w in said).strip())
                    named.append((told, said))
                    tag = (told or {}).get('voice') or '?'
                    prints.append(_print_row(tag, told))
                    if said and tag not in tags:
                        tags.append(tag)
                    if record is not None:
                        voices.append((tag, audio))
                each_heard, handed = True, 'voices'
                shown = _grouped_final(named) or text
        out_at = time.perf_counter()
        await websocket.send(json.dumps({
            'text': shown, 'language': lang, 'is_final': True,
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
        # gate).  Every device's speech is heard here, the desktop mic's
        # stream and a phone's clip alike (transcribe_clip; owner 2026-12-05:
        # one place where the two meet).  A call stream is not heard here.  An open mic's final with two or
        # more voices was heard voice by voice above (S4); with one voice or
        # no answer it is heard whole, as before, and the stream waits for
        # that line so its end does not cut it off.
        if user_id and not call_id and not each_heard:
            if lane is not None:
                told = await loop.run_in_executor(None, functools.partial(
                    _hear_voice, user_id, pcm, text, voiced=voiced))
                handed = 'whole' if voiced is None else 'speech' if voiced else 'none'
                tags = [(told or {}).get('voice') or '?']
                prints.append(_print_row(tags[0], told))
                # C11: a voice no persona profile named, alone in its labels,
                # may be bound by sight; bind_by_sight decides the rest (the
                # agent, its personas, the camera, a frame in the span).
                end_s = start_s + len(pcm) / bytes_per_s if start_s is not None else None
                if (told and not told.get('persona') and voiced and closed is not None
                        and not heard.two_voices(start_s, end_s)
                        and (lane.sight is None or lane.sight.done())):
                    s, e = max(heard.spans_in(start_s, end_s), key=lambda span: span[1] - span[0])
                    back = closed[1] / bytes_per_s
                    lane.sight = loop.run_in_executor(
                        None, _bind_by_sight, user_id, voiced,
                        closed[0] - (back - s), closed[0] - (back - e))
            else:
                hearing = loop.run_in_executor(None, _hear_voice, user_id, pcm, text)
                if clip:
                    await hearing   # a clip is answered at flushed (``clip``)
                handed = 'whole'
    elif pcm and user_id and not call_id and (voiced or _phones_wanted(user_id)):
        # A finished utterance Whisper wrote no words for still goes to the
        # phonetic model while the person's agent works on speech: a soft or
        # short child sound reaches the agent as sounds, on a line with no
        # words (design asr_nothing_missed v3, B1).  It is also heard when its
        # labels place speech in it, from that speech (C8): voiceprint grows
        # the voice's profile from it for a stream with an agent, words or
        # not (owner 11-30).  Nothing is sent to the page; voiceprint.hear
        # keeps the line only when there are sounds.  A final with no labels
        # is heard as before.
        hear = (_hear_voice if voiced is None
                else functools.partial(_hear_voice, voiced=voiced))
        loop.run_in_executor(None, hear, user_id, pcm, '')
        handed = 'whole' if voiced is None else 'speech' if voiced else 'none'
        if notice:
            await websocket.send(json.dumps({'notice': notice}))
    elif notice:
        # Nothing was heard, and the worker said why in plain words (the
        # voice model is still downloading).  Its own message, never a
        # transcript, so no page takes it for speech.
        await websocket.send(json.dumps({'notice': notice}))
    if failed and not text:
        # The decode failed (the worker crashed, timed out or was held back),
        # which is not "nothing was said".  Its own message, never a
        # transcript: the desktop page's open mic acts on text, a notice and
        # an empty final, push-to-talk on text alone, and neither reads
        # 'error', so the desktop mic sees nothing new; a phone's clip
        # (transcribe_clip) answers it as a failure, so the phone falls back
        # as before.
        await websocket.send(json.dumps({'error': failed}))
    # The words this final did not send, on a signed-in person's own mic:
    # kept once in their voice window as heard and not sent (owner 12-17,
    # 12-07), after the send and never waited for.  A call's are not kept.
    if unsent and user_id and not call_id:
        loop.run_in_executor(None, _heard_unsent, user_id,
                             ''.join(str(w[2]) for w in unsent))
    # C13: the camera, where an agent already has it on, teaches speech or
    # not about the words NeMo left undecided, kept or dropped: after the
    # send, off the final's path, as the stream's one camera question in
    # flight (lane.sight, shared with C11's binding), never a wait.
    from integrations.audio import speech_confidence
    confidence = speech_confidence.state()
    if (undecided and lane is not None and closed is not None and user_id and not call_id
            and start_s is not None and confidence != 'none'
            and (lane.sight is None or lane.sight.done())):
        signals = [speech_confidence.signals(w) for w in undecided]
        if any(x is not None for x in signals):
            back = closed[1] / bytes_per_s
            s = start_s + min(w[0] for w in undecided)
            e = start_s + max(w[1] for w in undecided)
            lane.sight = loop.run_in_executor(
                None, _taught_by_sight, user_id, signals,
                closed[0] - (back - s), closed[0] - (back - e))
    if record is not None:
        # #336: this final's audio as each model got it, the log line's
        # counts and tags, and the text the page got as the person's message
        # (only when something was sent: a tag is checked against its words;
        # words that were not sent stay out), written after the send.
        record.final(
            decoded_pcm, end, len(pcm), labelled,
            heard.spans_in(start_s, start_s + len(pcm) / bytes_per_s)
            if heard is not None and start_s is not None else None,
            voices=voices, kind=kind, decoded=decoded, sent=sent, language=lang,
            tags=tags, undecided=len(undecided), judged_out=judged_out,
            tail=judged, voiceprint=handed, person=bool(user_id),
            **({'prints': prints} if prints else {}),
            **({'sent_text': shown} if text else {}))
    # One line per final, counts and tags only, never its words (C1).
    logger.info(
        "STT final (%s): start=%s end=%s decoded=%d sent=%d tail=%s voices=%d tags=%s "
        "hint=no decode_ms=%d diarize_wait_ms=%d undecided=%d judged_out=%d "
        "confidence=%s%s", kind,
        '-' if start_s is None else '%.2f' % start_s,
        '-' if start_s is None else '%.2f' % (start_s + len(pcm) / bytes_per_s),
        decoded, sent, 'yes' if judged else 'no', len(tags), ','.join(tags) or '-',
        (decoded_at - decode_from) * 1000, ((out_at or time.perf_counter()) - decoded_at) * 1000,
        len(undecided), judged_out, confidence,
        '' if judged or not sent else ' (no tail label)')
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


def _print_row(tag, told) -> dict:
    """One voice's print as the hearing record keeps it: its tag, its score
    against the nearest voice already known (None for a voice with no score:
    unplaced, or heard when no voice was known) and whether it founded a new
    voice.  A new voice keeps its score too: it is the one under the
    same-voice line."""
    told = told or {}
    return {'tag': str(tag), 'score': told.get('score'), 'new': bool(told.get('new'))}


def _hear_voice(user_id, pcm: bytes, words: str, voiced: Optional[bytes] = None):
    """Tell apart the voice of one finalized mic utterance (PCM16 16 kHz
    mono, in memory: nothing is written) for ``user_id``'s voice window.
    ``voiced``: its labelled speech, which the voiceprint is taken from (C8);
    None for a final with no labels, heard whole.
    Returns voiceprint's answer ({'voice': 'A', ...}), or None."""
    try:
        from core.resonance_identifier import ResonanceIdentifier
        return ResonanceIdentifier().hear_voice(str(user_id), pcm, words, voiced=voiced)
    except Exception:
        logger.warning('STT stream: the voice was not told apart', exc_info=True)
        return None


def _heard_unsent(user_id, words: str) -> None:
    """voiceprint.heard_unsent for one final, on a thread: the words it
    decoded and did not send stay in ``user_id``'s voice window as heard and
    not sent.  A failure is logged by its class alone (an error's text could
    hold the words), never raised."""
    try:
        from integrations.audio import voiceprint
        voiceprint.heard_unsent(str(user_id), words)
    except Exception as e:
        logger.warning('STT stream: the unsent words were not kept (%s)', type(e).__name__)


def _bind_by_sight(user_id, voiced: bytes, seen_from: float, seen_to: float):
    """ResonanceIdentifier.bind_by_sight for one final's voice, on a thread
    (C11): ``voiced`` its labelled speech, ``seen_from``..``seen_to`` its
    longest labelled span on the camera's clock.  The persona bound, or
    None; any error is logged, never raised."""
    try:
        from core.resonance_identifier import ResonanceIdentifier
        return ResonanceIdentifier().bind_by_sight(str(user_id), voiced, seen_from, seen_to)
    except Exception:
        logger.warning('STT stream: the voice was not bound by sight', exc_info=True)
        return None


def _speech_or_not(heard, start_s: float, words):
    """C13 (identity design 12-03 as review F6 changed it; owner 12-03:
    "based on cross modal confidence in realtime ... we can do adaptive
    confidence tuning realtime"): which of a final's ``words`` (KEPT_WORDS
    rows, times from the final's start ``start_s``) are sent, by its labels
    ``heard`` and the device's speech_confidence (HevolveAI's
    RealityDiscriminator), on a thread:
      * a word in labelled speech is sent, and teaches REAL;
      * a word in audio the labels settled silent with no speech near
        (_HeardSpeech.keeps says no) is not sent, as before, and teaches
        GENERATED;
      * a word NeMo leaves undecided (near labelled speech but not in it, or
        in audio too few windows answered over) is judged by the
        discriminator's reading, taken before this final teaches it: not
        sent only on a reading of generated, kept with none (as before C13).
    A word that is not sent is not thrown away: it is returned, and
    _emit_final keeps it in the person's voice window as heard and not sent
    (voiceprint.heard_unsent).
    Returns (the words sent, the undecided words, how many of those were
    not sent, every word not sent, in the order decoded)."""
    from integrations.audio import speech_confidence
    said, undecided, lessons, dropped, unsent = [], [], [], 0, []
    for w in words:
        s, e = start_s + w[0], start_s + w[1]
        x = speech_confidence.signals(w)
        if heard.in_speech(s, e):
            said.append(w)
            lessons.append((x, speech_confidence.REAL))
        elif not heard.keeps(s, e):
            lessons.append((x, speech_confidence.GENERATED))
            unsent.append(w)
        else:
            undecided.append(w)
            if speech_confidence.judge(x) is False:
                dropped += 1
                unsent.append(w)
            else:
                said.append(w)
    speech_confidence.teach(lessons)
    return said, undecided, dropped, unsent


def _taught_by_sight(user_id, signals, seen_from: float, seen_to: float):
    """C13, on a thread after a final is sent: the camera teaches the
    device's speech_confidence about the words NeMo left undecided
    (``signals``, one per word, None for a word with none) from what one
    frame in ``seen_from``..``seen_to`` (the camera's clock) shows
    (ResonanceIdentifier.talking_by_sight): 'real', 'generated', or None
    (nothing taught).  Any error is logged, never raised."""
    try:
        from core.resonance_identifier import ResonanceIdentifier
        taught = ResonanceIdentifier().talking_by_sight(str(user_id), seen_from, seen_to)
        if taught:
            from integrations.audio import speech_confidence
            speech_confidence.teach([(x, taught) for x in signals])
        return taught
    except Exception:
        logger.warning('STT stream: the camera did not teach speech or not', exc_info=True)
        return None


def _sources_of(turns, offset_s: float, pcm: bytes, words):
    """One final's audio and words per voice, from who spoke when (C3), or
    None when the answer places fewer than two voices in it.

    ``turns``: (start_s, end_s, speaker) over the request, whose last
    len(pcm) bytes are this final (``offset_s``: where the final starts in
    it); the history before it is context for the model only.  ``words``:
    the words sent, [start_s, end_s, text] from the final's first sample.

    A voice's audio is its turns inside the final.  A word goes to the voice
    whose turn overlaps it most; a word no turn overlaps (before the first,
    between two, after the last) goes to the turn nearest it in time
    (design_1201 S4).  No word is ever dropped.  Returned in the order the
    voices first speak: [(audio, [word, ...]), ...]."""
    bps = STREAM_SAMPLE_RATE * STREAM_BYTES_PER_SAMPLE
    duration = len(pcm) / float(bps)
    spans = []
    for s, e, k in turns:
        s, e = max(0.0, s - offset_s), min(duration, e - offset_s)
        if e > s:
            spans.append((s, e, k))
    spans.sort()
    voices = []
    for _s, _e, k in spans:
        if k not in voices:
            voices.append(k)
    if len(voices) < 2:
        return None
    placed = []
    for w in words:
        ws, we = float(w[0]), float(w[1])
        # How much a turn overlaps the word; less than 0 is the gap to it, so
        # the largest is the turn it overlaps most, else the nearest.
        _reach, k = max((min(we, e) - max(ws, s), k) for s, e, k in spans)
        placed.append(k)
    sources = []
    for k in voices:
        audio = b''.join(pcm[int(round(s * STREAM_SAMPLE_RATE)) * STREAM_BYTES_PER_SAMPLE:
                             int(round(e * STREAM_SAMPLE_RATE)) * STREAM_BYTES_PER_SAMPLE]
                         for s, e, v in spans if v == k)
        sources.append((audio, [w for w, v in zip(words, placed) if v == k]))
    return sources


def _grouped_final(named) -> Optional[str]:
    """ONE final's text with its words grouped by voice (design_1201 S4),
    or None when the voices it names are fewer than two (the final is then
    today's).

    ``named``: [(voiceprint's answer for a voice's audio, its words), ...]
    from _sources_of, each word [start_s, end_s, text].  A voice that matched
    one of the agent's persona profiles is named by the persona ("Child:
    ball"; C9, identity design 12-03); any other by voiceprint's letter
    ("voice B: ball"); one it could not place is 'voice ?', and its words
    stay (no decoded word is dropped).  Two labels voiceprint calls the same
    voice are one group.  Each group's words are in time order, and the
    groups are in the order the voices first spoke in the utterance, as a
    transcript reads.  Only CAM++'s match to a persona profile names a
    persona (owner 11-30); no "signed-in", "first" or "most-heard" voice
    rule stands in for it, and the name is a hint, never a gate."""
    groups = {}
    for told, words in named:
        if not words:
            continue        # a voice with no words was heard, but has nothing to show
        told = told or {}
        tag = (told['voice'] if told.get('persona')
               else 'voice %s' % (told.get('voice') or '?'))
        groups.setdefault(tag, []).extend(words)
    if len(groups) < 2:
        return None
    for words in groups.values():
        words.sort(key=lambda w: float(w[0]))
    order = sorted(groups, key=lambda k: float(groups[k][0][0]))
    return '\n'.join('%s: %s' % (k, ''.join(str(w[2]) for w in groups[k]).strip())
                     for k in order)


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
        connection is a process on this machine, the same trust source
        hive_guardrails uses for daemon goals.  Since 5f610cb00 that includes
        transcribe_clip relaying an uploaded clip whose sender the route
        could not name: on the desktop only a local caller can send one; on
        central, a caller whose token names no user.  Such a clip is taken
        as the owner's like any identity-less stream. With no owner declared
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
            from integrations.agent_engine.capability_setup import setup_owner
            owner = setup_owner()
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


def _speech_labels_ready() -> bool:
    """speaker_turns.labels_ready, for a thread: any error is a no."""
    try:
        from integrations.audio import speaker_turns
        return bool(speaker_turns.labels_ready())
    except Exception:
        logger.warning('STT stream: could not tell whether speech labels can run',
                       exc_info=True)
        return False


def _ask_for_the_speaker_model() -> None:
    """voiceprint.ready, for a thread: model setup is asked for the speaker
    model (CAM++, on the CPU, no GPU memory) in the background when it is not
    loaded.  Any error is logged, never raised."""
    try:
        from integrations.audio import voiceprint
        voiceprint.ready()
    except Exception:
        logger.warning('STT stream: the speaker model could not be asked for',
                       exc_info=True)


def _speech_labeller_loaded() -> bool:
    """The speech labeller's loader has its files (SpeakerTurnsLoader.is_loaded,
    true once model setup's load() finished): any error is a no.  Read on the
    loop; it reads one flag."""
    try:
        from integrations.audio import speaker_turns
        return bool(speaker_turns.SpeakerTurnsLoader().is_loaded(None))
    except Exception:
        logger.debug('STT stream: could not tell whether the speech labeller is loaded',
                     exc_info=True)
        return False


def _place_label(answer, start: int, end: int, bps: int, bin_bytes: int,
                 spans, voiced, answers) -> None:
    """One label window's answer over connection bytes [start, end), placed
    by the window's own start, so an answer that comes late lands where its
    audio was: its speech goes on ``spans`` (connection seconds), the window
    on ``voiced`` when it heard two or more voices (speech_in's ``voices``),
    and each bin it labelled counts one more answer in ``answers``.  The
    lane (_SpeechLabels.harvest) and a closing final's own copy of the
    labels (_HeardSpeech.add) place an answer the same way."""
    a, b = start / bps, end / bps
    for s, e in answer:
        s, e = max(a, a + s), min(b, a + e)
        if e > s:
            spans.append((s, e))
    if getattr(answer, 'voices', 1) >= 2:
        voiced.append((a, b))
    for i in range(-(-start // bin_bytes), end // bin_bytes):
        answers[i] = answers.get(i, 0) + 1


class _HeardSpeech:
    """What an open mic's speech labels said about a final's audio, taken
    when the final closed (_SpeechLabels.snapshot) and joined by the answer
    of the window over its end (add; C1 plan 12-03): the labelled speech,
    and how many windows answered over each bin, in connection time.

    A final keeps the words Whisper gave it that lie in labelled speech
    (owner 2026-11-30: "keep only the spkdn"), with two allowances so no word
    the model would get is lost (owner 11-29):
      * an unlabelled word near labelled speech takes the nearest span: within
        STREAM_PAUSE_SECONDS of one, the reach an utterance has by its own
        pause rule (it ends only after that much labelled silence), which is
        also more than Whisper's word times are off;
      * a word in audio fewer than ``needed`` windows answered over (rule 1's
        count: the newest seconds, or a labeller that was starting) is kept,
        as without labels.  The window over the final's end counts as one
        more answer there, never as a verdict on its own (hevolve-66e6
        12-03: no drop on fewer answers than ``needed``).
    So a word is dropped where the labels settled the audio as silent and no
    labelled speech is near (room Whisper wrote words for), or where
    speech_confidence reads an undecided word as generated (C13,
    _speech_or_not).

    ``voiced``: the label windows, (start_s, end_s), that heard two or more
    voices (speaker_turns.speech_in's ``voices``)."""

    def __init__(self, spans, answers, needed: int, bin_bytes: int, bps: int, voiced=()):
        self.spans, self.answers, self.needed = spans, answers, needed
        self.bin_bytes, self.bps = bin_bytes, bps
        self.voiced = list(voiced)

    def add(self, start: int, end: int, answer) -> None:
        """One more window's answer, over connection bytes [start, end)."""
        _place_label(answer, start, end, self.bps, self.bin_bytes,
                     self.spans, self.voiced, self.answers)

    def two_voices(self, start_s: float, end_s: float) -> bool:
        """A label window over [start_s, end_s] heard two or more voices: the
        final waits for who spoke when (rv_1ab3 F2; design_1201 S4)."""
        return any(e > start_s and s < end_s for s, e in self.voiced)

    def speech_of(self, start_s: float, pcm: bytes) -> bytes:
        """The audio of the labelled speech inside a final that starts at
        ``start_s`` (connection seconds) and holds ``pcm``: each stretch once,
        however many windows labelled it, in time order.  b'' when the labels
        place no speech in it.  What the final's voice is heard by (C8,
        identity design 12-03): never the room around the speech."""
        end_s = start_s + len(pcm) / float(self.bps)
        return b''.join(
            pcm[int(round((s - start_s) * STREAM_SAMPLE_RATE)) * STREAM_BYTES_PER_SAMPLE:
                int(round((e - start_s) * STREAM_SAMPLE_RATE)) * STREAM_BYTES_PER_SAMPLE]
            for s, e in self.spans_in(start_s, end_s))

    def spans_in(self, start_s: float, end_s: float) -> list:
        """The labelled speech between ``start_s`` and ``end_s`` (connection
        seconds), each stretch once however many windows labelled it, in time
        order: [[start_s, end_s], ...].  What speech_of takes, and where the
        first voice bound by sight looks for a frame (C11)."""
        merged = []
        for s, e in sorted((max(s, start_s), min(e, end_s)) for s, e in self.spans):
            if e <= s:
                continue
            if merged and s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        return merged

    def in_speech(self, start_s: float, end_s: float) -> bool:
        """The word Whisper timed at [start_s, end_s] (connection seconds)
        lies in labelled speech: NeMo heard someone there.  Always sent, and
        speech_confidence's REAL lesson (C13)."""
        return any(end_s >= s and start_s <= e for s, e in self.spans)

    def keeps(self, start_s: float, end_s: float) -> bool:
        """The word Whisper timed at [start_s, end_s] (connection seconds)
        stays in its final by the labels alone (before C13, the whole rule;
        since C13 a word this keeps outside labelled speech is judged by
        speech_confidence, _speech_or_not)."""
        for s, e in self.spans:
            if end_s >= s - STREAM_PAUSE_SECONDS and start_s <= e + STREAM_PAUSE_SECONDS:
                return True
        first = int(start_s * self.bps) // self.bin_bytes
        end_byte = -(-(end_s * self.bps) // 1)        # where the word ends, rounded up
        last = max(first, int(end_byte - 1) // self.bin_bytes)
        return any(self.answers.get(i, 0) < self.needed for i in range(first, last + 1))


class _SpeechLabels:
    """Where one open mic's audio holds speech, as the speaker-turns model
    labels it, for the stream handler's label rules (design D10).

    Owner 2026-12-01, on 60 s of room sound decoded as 'jw' (349 such decodes
    in one triage, and 0 finals for 28 of 30 clips stuck behind them): "we
    added NeMo for exactly this and benchmarked".

    * Every LABEL_STEP_SECONDS of audio received, the last LABEL_WINDOW_SECONDS
      are labelled on their own (speaker_turns.speech_in), ending exactly on
      the step.  The page's 0.256 s frames cross a step mid-frame; windows on
      frame edges drift 1.024 s a step, which left about one bin in ten with
      too few windows, and the cut stalled there.
    * One label call at a time, on a thread, so the reader never waits.  A
      step passed while a call was in flight is skipped; a catch-up window
      fills what it would have labelled.
    * Places are connection bytes (spans in connection seconds).  A window's
      spans are placed by the window's own start, so an answer that comes
      late lands where its audio was, and the buffer's start is always
      computed from its length (received minus buffered).
    * Every answer that arrives counts, late or not; the utterance it was
      asked for decides only whether it may act (the handler checks that).
    * Who spoke when (C3, S4): each final with word times asks here
      (diarize) and waits for the answer, at most DIARIZE_TIMEOUT_S, before
      it is sent.  One request at a time, over the stream's history and the
      utterance, at most DIARIZE_MAX_SECONDS, sent only when no label call
      is running (at the hand-over) or in flight or due (ask), so labels go
      first on the worker they share.
    * Every final is judged up to its last sample (C1, plan 12-03): as it
      closes, the window ending where it ends is asked (tail) unless the
      windows answered reach there.  It takes the one slot like any label,
      before any window due after it, and the final waits for its answer at
      most DIARIZE_TIMEOUT_S.
    """

    def __init__(self, received: int, hears_voices: bool = False):
        import asyncio
        from integrations.audio import speaker_turns
        self._turns = speaker_turns
        # The stream's finals are heard for the person's voice window
        # (_emit_final: a signed-in person, never a call), so it wants the
        # speaker model once its labels go on (on(), C7).
        self.hears_voices = hears_voices
        self._loop = asyncio.get_running_loop()
        self.bps = STREAM_SAMPLE_RATE * STREAM_BYTES_PER_SAMPLE
        self.window = int(speaker_turns.LABEL_WINDOW_SECONDS * self.bps)
        self.step = int(speaker_turns.LABEL_STEP_SECONDS * self.bps)
        # A bin is judged once every window over it has had its step to
        # answer (5 s)...
        self.settled = self.window + self.step
        # ...and cut when all but one of those windows answered (3 of 4), so
        # one skipped or late step delays a cut and never stops it.
        self.needed = self.window // self.step - 1
        self.bin = int(round(STREAM_LABEL_BIN_SECONDS * self.bps))
        # 8 s: the earliest catch-up window of a bin just settled (ending one
        # step after it) starts this far back.
        self.ring_max = self.settled + self.window - self.step
        self.ring = bytearray()
        self.spans = []            # (start_s, end_s) of labelled speech
        self.voiced = []           # (start_s, end_s) of windows that heard 2+ voices
        self.answers = {}          # bin -> windows that answered over it
        self.answered_ends = set()  # where the windows that answered ended
        self.grid = received - received % self.step   # the last step asked
        self.task = None           # (future, utterance, start, end, asked at)
        self.tail_due = None       # a closing final's tail, waiting for the slot (C1)
        self.lapsed = False        # the newest window got no answer
        self._said = False
        # Who spoke when (C3, S4): the audio of the finals asked about so far,
        # newest last, at most DIARIZE_MAX_SECONDS; the final waiting to be
        # asked about; and the request in flight.
        self.history = b''
        self.pending = None        # (request, the final's answer future)
        self.asked = None
        # A final's voice being bound by sight (C11): one at a time.
        self.sight = None
        # The stream's check, off the loop (it reads the files).  Whether the
        # labeller's loader was loaded is taken as the check is sent, for
        # on()'s one re-check.
        self.loaded_at_check = _speech_labeller_loaded()
        self.rechecked = False
        self.gate = self._loop.run_in_executor(None, _speech_labels_ready)

    def on(self) -> bool:
        """The stream's check said yes.

        Asked as the stream opens, and once more if it said no while the
        labeller's loader was not loaded and the loader has loaded since: a
        "not yet" is not kept as a "no" for the whole stream.  Live 12-03, the
        open mic's first stream opened while the labeller's files were being
        fetched; they were here a minute later, and the stream stayed
        unlabelled for 629 s and decoded room at the 60 s ceiling three times.

        The re-check goes through the executor as the first one does (this
        runs on the reader's loop, where _pins_hold never hashes), and its
        answer is logged as the first one's is.  At most once per stream, and
        never for a stream whose loader was already loaded when its check
        said no ('cpu_only', pins that do not hold): nothing changed for it.

        When a check says yes on a stream that hears voices, the speaker
        model is asked for (C7, identity design 12-03), so it is loaded
        before the stream's first labelled final; until then it was asked
        for only inside that final's hear (live 12-03: loaded 07:22:44.494,
        after the first turn left at 07:22:43.877).  Its own executor call,
        sent once the answer is read: the labels never wait for it."""
        if not self.gate.done():
            return False
        ok = bool(self.gate.result())
        if not self._said:
            self._said = True
            logger.info('STT stream: speech labels %s', 'on' if ok else
                        'off (a test process, no pinned runtime, or the files are not here)')
            if ok and self.hears_voices:
                self._loop.run_in_executor(None, _ask_for_the_speaker_model)
        if (not ok and not self.rechecked and not self.loaded_at_check
                and _speech_labeller_loaded()):
            self.rechecked = True
            self._said = False
            self.gate = self._loop.run_in_executor(None, _speech_labels_ready)
        return ok

    def hear_voices(self) -> None:
        """The stream has a person now: the page named them after it opened
        (#345, the {type:config} user_id).  Its finals are heard for that
        person's voice window from here on.  If the labels already went on,
        the speaker model is asked for now, the same call on() makes when
        they go on with a person (C7), so the first finals after sign-in do
        not wait for its load; if they have not gone on yet, on() asks as
        usual.  Once per stream: a second person name changes nothing here."""
        if self.hears_voices:
            return
        self.hears_voices = True
        if self._said and self.gate.done() and bool(self.gate.result()):
            self._loop.run_in_executor(None, _ask_for_the_speaker_model)

    def hear(self, pcm: bytes) -> None:
        self.ring += pcm
        if len(self.ring) > self.ring_max:
            del self.ring[:len(self.ring) - self.ring_max]

    def harvest(self):
        """Keep what the label call in flight answered, if it has: its spans
        and the bins it labelled.  Returns (the utterance it was asked for,
        the connection byte its window ended at), or None."""
        if self.task is None or not self.task[0].done():
            return None
        future, utterance, start, end, _asked_at = self.task
        self.task = None
        try:
            answer = future.result()
        except Exception:
            logger.warning('STT stream: a label call failed', exc_info=True)
            answer = None
        if answer is None:
            if not self.lapsed:
                logger.info('STT stream: a window got no speech labels; the stream goes '
                            'on as without them until one does')
            self.lapsed = True
            return None
        self.lapsed = False
        _place_label(answer, start, end, self.bps, self.bin,
                     self.spans, self.voiced, self.answers)
        self.answered_ends.add(end)
        return utterance, end

    def acting(self, received: int) -> bool:
        """Labels arrive: the check said yes, the newest window answered, and
        the call in flight is not past its step."""
        if not self.on() or self.lapsed:
            return False
        return self.task is None or received - self.task[4] < self.step

    def holds_speech(self, head: int) -> bool:
        head_s = head / self.bps
        return any(e > head_s for _s, e in self.spans)

    def paused(self, head: int, end: int) -> bool:
        """Rule 3: the buffer holds labelled speech, and the window that
        ended at ``end``, STREAM_PAUSE_SECONDS or more after its last span,
        labelled nothing after it."""
        head_s = head / self.bps
        ends = [e for _s, e in self.spans if e > head_s]
        return bool(ends) and end / self.bps >= max(ends) + STREAM_PAUSE_SECONDS

    def silent_until(self, head: int, received: int):
        """Rule 1, for a buffer that holds no labelled speech (so every window
        that answered over it called it silent): how far its head may be cut,
        and the first settled bin that stopped the cut for want of answers
        (None when none did).  The stream's first second is cut like any
        other (C2, pipeline plan 12-03): the floor that kept it was there
        because windows starting on the stream's first sample missed a word
        there in 10 of 36 cases (rv_36c0).  The labels' union reading labels
        speech running past the first second, after 1 s, in 55 of 55 clips
        longer than 1 s (n1_bench 12-02, which does not score the first
        second), and labelled a child's "ball" at sample 0 in the one S_edge
        probe on installed build #24 (12-04)."""
        start = head
        limit = received - self.settled
        i = start // self.bin
        while (i + 1) * self.bin <= limit and self.answers.get(i, 0) >= self.needed:
            i += 1
        short = i if (i + 1) * self.bin <= limit else None
        end = i * self.bin
        return (end if end > start else head), short

    def ask(self, received: int, utterance: int, buf=None) -> None:
        """Send the next label call when none is in flight (_ask_label); when
        none went out and none is in flight, the waiting final's who-spoke-
        when request (_send_diarize).  So that request never goes out while a
        label is in flight or due, and a label due after it waits at most its
        answer, under one step in every mode (gate 2)."""
        self._ask_label(received, utterance, buf)
        if self.task is None:
            self._send_diarize()

    def _ask_label(self, received: int, utterance: int, buf=None) -> None:
        """Send the next label call when none is in flight: the newest window
        ending on the step grid, if one is due; else, given the open buffer
        (``buf``, while rule 1 may cut it), a catch-up window for the first
        settled bin with too few answers.  A closing final's tail goes
        first (C1)."""
        if self.task is not None or not self.on():
            return
        if self.tail_due is not None and self._send_tail(received):
            return
        ring_start = received - len(self.ring)
        grid = received - received % self.step
        if grid > self.grid:
            self.grid = grid
            start = max(grid - self.window, ring_start, 0)
            if grid > start:
                self._send(utterance, start, grid,
                           bytes(self.ring[start - ring_start:grid - ring_start]), received)
            return
        if buf is None:
            return
        head = received - buf.getbuffer().nbytes
        _end, short = self.silent_until(head, received)
        if short is None:
            return
        # The bin sits 2 s into the catch-up window, with audio on both sides
        # of it; if that window already answered, 1 s or 3 s in.
        half = self.window // 2
        for ahead in (half, half - self.step, half + self.step):
            end = (short + 1) * self.bin + ahead
            if end in self.answered_ends or end > received:
                continue
            start = max(end - self.window, 0)
            if start >= ring_start or head >= ring_start:
                start = max(start, ring_start)
                pcm = bytes(self.ring[start - ring_start:end - ring_start])
            else:
                # The ring no longer reaches back (labels were away a while):
                # the open buffer holds the same audio further back.
                start = max(start, head)
                pcm = buf.getvalue()[start - head:end - head]
            if pcm:
                self._send(utterance, start, end, pcm, received)
            return

    def _send(self, utterance, start, end, pcm, received) -> None:
        future = self._loop.run_in_executor(None, self._turns.speech_in, pcm)
        self.task = (future, utterance, start, end, received)

    def tail(self, heard: '_HeardSpeech', end: int, utterance: int, received: int):
        """C1 (plan 12-03): the label window ending where a closing final
        ends (connection byte ``end``), so the final is judged up to its
        last sample.  Returns a future of True once that window's answer is
        in the final's ``heard``, or at once when the windows answered
        already reach ``end``; of None when it has no answer within
        DIARIZE_TIMEOUT_S (diarize's limit), and the final goes as today.

        Through the one slot (_send), as every label goes: out now when no
        label is in flight, else as soon as the one in flight is answered
        (_chain_tail), before any window due after it (_ask_label), so never
        two label calls at once.  It is asked for the utterance that closed,
        so harvest() counts its answer like any window's and it acts on
        nothing in the next one.  A final still waiting for its window when
        the next one closes gets None: one waits at most."""
        answer = self._loop.create_future()
        if end <= max(self.answered_ends, default=-1):
            answer.set_result(True)
            return answer
        if self.tail_due is not None and not self.tail_due[-1].done():
            self.tail_due[-1].set_result(None)
        ring_start = received - len(self.ring)
        start = max(end - self.window, ring_start, 0)
        self.tail_due = (heard, utterance, start, end,
                         bytes(self.ring[start - ring_start:end - ring_start]), answer)
        self._loop.call_later(self._turns.DIARIZE_TIMEOUT_S,
                              lambda: answer.done() or answer.set_result(None))
        if self.task is None:
            self._send_tail(received)
        else:
            self.task[0].add_done_callback(lambda _label: self._chain_tail(received))
        return answer

    def _chain_tail(self, received: int) -> None:
        """The label that was in flight when a final closed is answered: the
        final's tail goes next.  That label was asked before the close, so it
        acts on nothing now; it is counted here (harvest) because no frame
        may come to count it (a mic stop).  When it got no answer the labels
        have lapsed, and the final goes as today."""
        if self.tail_due is None:
            return
        if self.task is not None:
            if not self.task[0].done():
                self.task[0].add_done_callback(lambda _label: self._chain_tail(received))
                return
            self.harvest()
        if self.lapsed:
            answer, self.tail_due = self.tail_due[-1], None
            if not answer.done():
                answer.set_result(None)
            return
        self._send_tail(received)

    def _send_tail(self, received: int) -> bool:
        """Send the waiting tail window, unless its final stopped waiting for
        it.  Its answer goes into that final's ``heard`` as it arrives."""
        heard, utterance, start, end, pcm, answer = self.tail_due
        self.tail_due = None
        if answer.done():
            return False        # its final stopped waiting before it could go
        self._send(utterance, start, end, pcm, received)

        def _answered(label):
            if answer.done():
                return
            failed = label.cancelled() or label.exception() is not None
            said = None if failed else label.result()
            if said is not None:
                heard.add(start, end, said)
            answer.set_result(None if said is None else True)
        self.task[0].add_done_callback(_answered)
        return True

    def diarize(self, pcm: bytes, ask: bool = True):
        """Who spoke when in a final with word times (_emit_final, S4):
        (a future of the answer's turns, or of None when there is none within
        DIARIZE_TIMEOUT_S from now; where this final starts in the request, in
        seconds).  ``pcm`` is the final's own audio (after a ceiling's cut).
        The request is the stream's history and this audio together, at most
        DIARIZE_MAX_SECONDS, ending with this audio; it goes out now when no
        label call is running, else at the next ask with no label in flight
        or due.  None at once when the utterance alone is longer than the
        request may be.  A final still waiting when the next one comes gets
        None: one waits at most.

        ``ask`` False (a one-voice final, rv_1ab3 F2): its audio only joins
        the history, so the next request has it as context; returns None."""
        cap = int(self._turns.DIARIZE_MAX_SECONDS * STREAM_SAMPLE_RATE) * STREAM_BYTES_PER_SAMPLE
        self.history = (self.history + pcm)[-cap:]
        if not ask:
            return None
        answer = self._loop.create_future()
        if len(pcm) > cap:
            answer.set_result(None)
            return answer, 0.0
        if self.pending is not None and not self.pending[1].done():
            self.pending[1].set_result(None)
        self.pending = (self.history, answer)
        # The final waits at most DIARIZE_TIMEOUT_S, whether its request is
        # out or still waiting for a label to finish.
        self._loop.call_later(self._turns.DIARIZE_TIMEOUT_S,
                              lambda: answer.done() or answer.set_result(None))
        # Out now when no label call is running (rv_c3 F2): a mic stop sends
        # {control: final} and then no frame, so waiting for the next frame's
        # ask would hold this final until the page closed the socket.
        # .done(), not harvest(): the finished label's
        # answer is the handler's to read on its next frame.  With a label
        # running, it goes out when that label is answered, so it never
        # waits for a frame that may not come.
        if self.task is None or self.task[0].done():
            self._send_diarize()
        else:
            self.task[0].add_done_callback(lambda _label: self._send_diarize())
        return answer, (len(self.history) - len(pcm)) / float(self.bps)

    def _send_diarize(self) -> None:
        """Send the waiting final's request, when there is one and no other
        request is in flight (the worker answers one at a time).  Its answer,
        or None on a failure, settles the final's future unless its time ran
        out first; a late request is never cancelled."""
        if self.pending is None or (self.asked is not None and not self.asked.done()):
            return
        (request, answer), self.pending = self.pending, None
        if answer.done():
            return              # its time ran out before it could go
        self.asked = self._loop.run_in_executor(None, self._turns.diarize, request)

        def _answered(asked):
            failed = asked.cancelled() or asked.exception() is not None
            if failed and not asked.cancelled():
                logger.warning('STT stream: who spoke when was not answered; the final '
                               'is sent as today', exc_info=asked.exception())
            if not answer.done():
                answer.set_result(None if failed else asked.result())
        self.asked.add_done_callback(_answered)

    async def close(self) -> None:
        """The stream ended: the waiting final's request goes out now (no
        label will be due again), then the request in flight and a voice
        being bound by sight (C11) are waited for, at most
        STREAM_DRAIN_TIMEOUT_S, as the last decode is.  Never raises."""
        import asyncio
        try:
            if self.pending is not None:
                self._send_diarize()
            waiting = [t for t in [self.asked, self.sight] if t is not None and not t.done()]
            if waiting:
                _done, left = await asyncio.wait(waiting, timeout=STREAM_DRAIN_TIMEOUT_S)
                if left:
                    logger.warning('STT stream: who spoke when or a voice bound by sight was '
                                   'still running %s s after the stream ended',
                                   STREAM_DRAIN_TIMEOUT_S)
        except Exception:
            logger.warning('STT stream: who spoke when did not close cleanly', exc_info=True)

    def snapshot(self) -> Optional[_HeardSpeech]:
        """What the labels say about the audio so far, for a final closed now
        (copies: the stream goes on pruning its own).  None while the
        stream's check has not said yes, so a stream without labels keeps
        every word, exactly as before them."""
        if not self.on():
            return None
        return _HeardSpeech(list(self.spans), dict(self.answers), self.needed,
                            self.bin, self.bps, self.voiced)

    def prune(self, head: int) -> None:
        """Forget what lies before the buffer's start."""
        head_s = head / self.bps
        self.spans = [(s, e) for s, e in self.spans if e > head_s]
        self.voiced = [(s, e) for s, e in self.voiced if e > head_s]
        first = head // self.bin
        for i in [i for i in self.answers if i < first]:
            del self.answers[i]
        self.answered_ends = {e for e in self.answered_ends if e > head}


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
      - {"flushed": true} after the final(s) of each {"control": "final"}, so
        a page that asked for the flush closes the socket when it is done
        (S-flush a255b25eb; the desktop page since Nunba e6c363a6)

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
      - Protocol-level code (websocket frames, buffering) runs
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
    # Connection-level forced language, honoured from a {"type":"config",
    # "language":"<code>"} control message (the docstring's promise — the code
    # previously ignored it).  None => faster-whisper auto-detects per utterance.
    stt_lang = None
    # UNIF-G7 Producer C: extract optional call context from the
    # WS request path.  When absent (call_id is None), the
    # _maybe_enqueue_call_segment helper degrades to a no-op so plain
    # transcription clients see ZERO behavior change.
    call_id, user_id = _parse_call_context(_ws_path(websocket))
    # A person the URL named is final: a phone's stream arrives over its link
    # with the URL's user_id set by this desktop to the admitted link's user
    # (livekit_link, #253 rv_253a F1), so a config may not rename it.
    url_named_user = user_id is not None
    import asyncio
    import functools
    # A mic that stays open (one the page opened by itself) is not
    # push-to-talk: nobody releases it, so its utterance ends at a pause, as a
    # call's does.  The stream says so in its {type:config, continuous:true}.
    continuous = False
    # A connection that carries one finished clip (a phone's upload,
    # transcribe_clip) says so in its {type:config, clip:true}: nobody watches
    # live words for it, so no interim is decoded, and its final does not
    # wait behind one (owner 2026-12-05: the phone's speech meets the desktop
    # mic's here, at the same final).
    clip = False
    # The reader never waits on a decode (owner's mic 2026-11-24 14:39: audio
    # arrived in bursts and the socket closed unseen).  Interims run one at a
    # time beside it, a window it could not start is skipped for a newer one;
    # finals run beside it too and leave in the order spoken.
    interim_task = None
    # The newest interim's place in Whisper's line (_DecodeTurns): given up
    # when its utterance's final is asked, so one still waiting is not decoded.
    interim_turn = None
    final_task = None
    received = 0
    ended_by = None
    # Which utterance is open (counted from 0), and the one the page was last
    # shown words for by an interim.  An utterance it was shown words for
    # always ends on the page: with its final's words, or, when it ends with
    # none kept (the model wrote no words, or the page reset), with
    # {"text": "", "is_final": true}.  Without that the page kept the last
    # interim on screen for good (rv_livemic MF-1, 2026-11-29).  Every page
    # reader skips a final with no text (Nunba useSpeechRecognition and
    # Demopage both guard on the text); only the live words read it.
    shown = {'utterance': 0, 'words_for': None}
    # The label lane (design D10, _SpeechLabels): the speaker-turns model's
    # speech labels decide what an open mic keeps and when its utterance
    # ends.  Made on the first audio of a stream nobody releases (a call, a
    # continuous mic); its rules act only while labels arrive, so a stream
    # with no labels (no pinned runtime, no files, a test process, a worker
    # that does not answer) goes on exactly as without them.
    labels = None
    # The last 'flush' final: until it is done it may still carry audio in
    # front of the open buffer, so no label rule acts (the buffer's start is
    # computed from its length).
    flush_task = None
    # #336: what the models hear on this device's own mic, kept as audio
    # while the device's owner has switched it on (hearing_record); never a
    # call's, which carries other people's voices.  Off, it only reads the
    # switch.  It never raises into the stream.
    record = None
    try:
        from integrations.audio import hearing_record
        if not call_id:
            record = hearing_record.Record('mic', rate=STREAM_SAMPLE_RATE,
                                           width=STREAM_BYTES_PER_SAMPLE)
    except Exception:
        hearing_record = None
        logger.warning("STT stream: no hearing record for this stream", exc_info=True)

    # Every open stream holds Whisper in use for as long as it is open: every mic
    # listens while its switch is on (owner 12-07: "I want a robust Speech to
    # text"; "all ways are always listening, there is a switch to control the
    # mic listens or not that's it").  The STT worker's idle timer asks holds()
    # (ToolWorker._held_by_its_pin), and the eviction paths skip a model in use
    # (the lifecycle's own, and gpu_worker.try_free_vram since 12-08, when it
    # stopped Whisper for the Tamil voice).  On 12-07 at 16:24:59 the timer stopped Whisper under an open,
    # quiet mic, and the next words were decoded on the CPU.  The hold is taken
    # when the stream opens and released first thing in its finally.
    mic_hold = None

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

    def _finalize(buf, kind, carry_into=None, end=None):
        # ``kind``: how the utterance ended ('client': the page ended it;
        # 'pause': the model's words stopped; 'flush': the buffer reached its
        # most), carried to the decode's log line.  ``end``: where ``buf``
        # ends in the connection, in bytes (all received so far by default).
        # Every open-mic final is judged by its labels, the stream's first
        # second too (C2).
        nonlocal final_task
        # The interim still waiting for Whisper is given up: this final holds
        # its audio and more.  One already decoding goes on, and the final
        # asks for Whisper without waiting for it, so it stands in the line
        # when that interim ends and is next, before any other stream's live
        # decode (rv_c2a9 F1: held behind its own interim it was not in the
        # line, and another stream's was taken first).  The stale interim
        # still never lands after its final: the final waits for it after its
        # own decode, before it sends anything (_emit_final, ``live``).
        if interim_turn is not None:
            _stt_turns.give_up(interim_turn)
        live_now = interim_task
        # A final leaves after the final before it.
        before = [t for t in (final_task,) if t is not None]
        lang_now = stt_lang
        clip_now = clip
        utterance = _close_utterance()
        # The speech labels as they stand when this utterance closes: its
        # words are kept by them (_HeardSpeech).  Its start is taken by
        # _emit_final, after ``before``.
        heard = labels.snapshot() if labels is not None else None
        end = received if end is None else end
        # C11: when it closed on the camera's clock, and how much the stream
        # had received by then, so its seconds map to camera frame times.
        closed = (time.monotonic(), received)
        # C1: the window over its end is asked now, so it labels while the
        # final decodes.  Labels that are not acting (off, lapsed, a label
        # running past its step) ask nothing: the final goes as today.
        tail = (labels.tail(heard, end, utterance, received)
                if heard is not None and labels.acting(received) else None)

        async def _run():
            if before:
                await asyncio.gather(*before, return_exceptions=True)
            sent = False
            try:
                sent = await _emit_final(websocket, buf, lang_now, call_id,
                                         user_id, kind=kind, carry_into=carry_into,
                                         heard=heard, end=end,
                                         lane=labels if heard is not None else None,
                                         tail=tail, closed=closed, record=record,
                                         clip=clip_now, live=live_now)
            except Exception as e:
                logger.warning(f"STT stream: a final was not sent: {e}")
            await _end_shown(utterance, sent)
            if kind == 'client':
                # S-flush (rv_9403 F2): the flush the page asked for is over.
                # One {"flushed": true} after its final and its end, every
                # time, so a mic stop's page can close the socket when the
                # server is done, not on a timer.  No text and no is_final,
                # so no reader takes it for words.
                try:
                    await websocket.send(json.dumps({'flushed': True}))
                except Exception as e:
                    logger.debug(f"STT stream: a flush's end was not sent: {e}")

        final_task = asyncio.ensure_future(_run())

    def _drop_utterance():
        # The open utterance is dropped undecoded (the page reset): its shown
        # words come off the page, in order after anything still being
        # decoded.
        nonlocal final_task
        before = [t for t in (final_task, interim_task) if t is not None]
        utterance = _close_utterance()

        async def _run():
            if before:
                await asyncio.gather(*before, return_exceptions=True)
            await _end_shown(utterance, False)

        final_task = asyncio.ensure_future(_run())

    # The utterance whose words an interim decode found stopped: set by the
    # interim's own task, read (and acted on) by the reader loop.
    pause_due = {'utterance': None}

    def _quiet_heard(utterance, quiet_s):
        if quiet_s >= STREAM_PAUSE_SECONDS and utterance == shown['utterance']:
            pause_due['utterance'] = utterance

    logger.info("STT stream opened (%s)", 'call' if call_id else 'mic')
    try:
        try:
            from .model_lifecycle import get_model_lifecycle_manager
            hold = get_model_lifecycle_manager().inference_guard(
                _stt_tool._lifecycle_name(), counts_as_use=False)
            hold.__enter__()
            mic_hold = hold
        except Exception:
            logger.warning("STT stream: Whisper is not held for this open mic",
                           exc_info=True)
        async for message in websocket:
            # Control messages (JSON)
            if isinstance(message, str):
                try:
                    ctrl = json.loads(message)
                    if ctrl.get('control') == 'reset':
                        _drop_utterance()
                        audio_buffer = io.BytesIO()
                        last_transcribe_size = 0
                        continue
                    if ctrl.get('control') == 'final':
                        # The page ended the utterance: everything it sent is decoded,
                        # whatever its loudness.  Until 2026-11-30 a hold whose chunks
                        # were all near the room's loudness floor was dropped here as
                        # "room only" before any model heard it; that rule threw away
                        # real speech (owner: "its filtering out geunine speech",
                        # "remove all the frigging hand crafted filters").  What the
                        # audio holds is the model's to say.
                        _finalize(audio_buffer, 'client')
                        audio_buffer = io.BytesIO()
                        last_transcribe_size = 0
                        continue
                    if ctrl.get('type') == 'config':
                        # Honour the documented {type:config, language} message:
                        # set the forced language once for this connection.
                        _cfg_lang = ctrl.get('language')
                        if _cfg_lang:
                            stt_lang = _cfg_lang
                        if ctrl.get('continuous') is True:
                            continuous = True
                        if ctrl.get('clip') is True:
                            clip = True
                        # Whose mic this is, named by the page once it knows
                        # (#345, live 2026-12-09: a stream opened before the
                        # page knew who was signed in had no person for 2.5 h,
                        # so nothing was narrowed to the person's languages and
                        # room noise looped).  Same meaning and trust as the
                        # URL's user_id: it labels whose voice window the audio
                        # is, it authorizes nothing.  A stream whose URL named
                        # a person (a call's speaker, a phone's link user)
                        # keeps it; only a non-empty text id counts.
                        _named = ctrl.get('user_id')
                        if (not call_id and not url_named_user and isinstance(_named, str)
                                and _named.strip() and _named.strip() != user_id):
                            logger.info('STT stream: the page named the person (%s)',
                                        'changed' if user_id else 'was none')
                            user_id = _named.strip()
                            if labels is not None:
                                labels.hear_voices()
                        # Which mic the page opened, as it says (#336): the
                        # device's name and its echo, noise and gain processing.
                        if hearing_record is not None and isinstance(ctrl.get('mic'), dict):
                            logger.info("STT stream mic: %s", hearing_record.mic_line(ctrl['mic']))
                        if record is not None:
                            record.config(ctrl)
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
                if (call_id or continuous) and labels is None:
                    labels = _SpeechLabels(received, hears_voices=bool(user_id) and not call_id)
                audio_buffer.write(chunk_pcm)
                received += len(chunk_pcm)
                if labels is not None:
                    labels.hear(chunk_pcm)
                if record is not None:
                    record.frames(chunk_pcm, received - len(chunk_pcm))

            buf_size = audio_buffer.getbuffer().nbytes
            labels_act = False

            # The 60 s ceiling: the final is cut in the longest quiet the model
            # heard, and what follows the cut goes in front of the next buffer
            # (_emit_final, carry_into), so the ceiling never splits a word.
            if buf_size >= STREAM_MAX_BUFFER_BYTES:
                next_buffer = io.BytesIO()
                _finalize(audio_buffer, 'flush', carry_into=next_buffer)
                flush_task = final_task
                audio_buffer = next_buffer
                last_transcribe_size = 0
                continue

            # Pause-finalize: the pause is the model's own.  An interim decode
            # said its words have been stopped for STREAM_PAUSE_SECONDS
            # (_quiet_heard); the final is flushed here, in the reader, never
            # inside the interim's own task (a final sends nothing until the
            # interim that is running has).  No loudness rule decides it (owner
            # 2026-11-30: "ideally the pause shd decide them"); until
            # 2026-12-01 a loudness meter still ran on every chunk here with
            # its answer thrown away.
            #
            # GATED to streams nobody releases: voice-room calls (call_id
            # present) and a mic that stays open (continuous).  The
            # push-to-talk chat mic finalizes client-side via {control:final}
            # on mic-release; the client fires onResult (which submits) on
            # every is_final, so an auto-final on a mid-utterance thinking
            # pause would split one utterance into two chat submissions.  An
            # open mic has no release: without this its only final was the
            # 30 s flush (owner 2026-11-24, "Nunba, hello" could wait 30 s).
            #
            # While speech labels arrive (_SpeechLabels, design D10), they
            # decide instead, and the words' pause waits: no loudness rule
            # either way.  Until 2026-11-30 audio under a loudness line was cut
            # down to the newest interim window here, so a quiet voice lost
            # everything older than ~6 s before any model heard it (owner
            # 2026-11-30); what is cut now is only what the model's own labels
            # called silent, in 3 or more windows.
            if (call_id or continuous) and chunk_pcm:
                heard = labels.harvest() if labels is not None else None
                labels_act = (labels is not None and labels.acting(received)
                              and (flush_task is None or flush_task.done()))
                if labels_act:
                    pause_due['utterance'] = None
                    head = received - buf_size          # the buffer's start, computed
                    labels.prune(head)
                    # The utterance an answer was asked for guards what it
                    # does: one asked before the utterance ended acts on
                    # nothing after it (its spans and bins still count).
                    if heard is not None and heard[0] == shown['utterance']:
                        if labels.holds_speech(head):
                            # Rule 3: a labelled pause ends the utterance.
                            if labels.paused(head, heard[1]):
                                _finalize(audio_buffer, 'pause')
                                audio_buffer = io.BytesIO()
                                last_transcribe_size = 0
                                continue
                        else:
                            # Rule 1: what every answered window called
                            # silent is cut from the head, in place (whoever
                            # holds the buffer keeps it).  Only while the
                            # buffer holds no labelled speech, so the room
                            # before speech stays in front of it (nothing
                            # younger than a window and a step is cut).  The
                            # stream's first second too (C2): until 12-03 it
                            # went to Whisper on its own at the first cut and
                            # its words were sent unjudged, and room in it
                            # became a turn ("Thank you.", build #24 20:19:09).
                            cut_to, _short = labels.silent_until(head, received)
                            if cut_to > head:
                                if shown['words_for'] == shown['utterance']:
                                    # Words were shown for it: they come off the page.
                                    _drop_utterance()
                                _cut_head(audio_buffer, cut_to - head)
                                if record is not None:
                                    record.cut(head, cut_to)
                                # The interim tick counts bytes received since
                                # the last interim: a cut comes off its mark too.
                                last_transcribe_size -= cut_to - head
                                buf_size -= cut_to - head
                    labels.ask(received, shown['utterance'],
                               buf=None if labels.holds_speech(received - buf_size)
                               else audio_buffer)
                elif pause_due['utterance'] == shown['utterance']:
                    pause_due['utterance'] = None
                    _finalize(audio_buffer, 'pause')
                    audio_buffer = io.BytesIO()
                    last_transcribe_size = 0
                    continue
                elif labels is not None:
                    # Asked on while they do not act, so they come back.
                    labels.ask(received, shown['utterance'])

            # Interim transcription every STREAM_CHUNK_BYTES.
            #
            # Rule 2 of the labels: while they act, an interim is decoded only
            # once the buffer holds speech they labelled.  They decide the pause
            # then, so the interim only shows words early, as the phone does
            # while a person speaks (owner 2026-12-12: "i want how android wrks
            # now"); a buffer of room alone never reaches Whisper, and the turn
            # stays the one whole decode at the labelled pause.  The room kept
            # in front of the speech (Rule 1) is in an interim's window as it is
            # in the final's.  Live 2026-12-12, build #43: the tick ran on every
            # second received, room or speech; interims were two of every three
            # decodes, each final waited behind the one running (5 to 29 s), and
            # the chat model on the same GPU slowed with them.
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
            #
            # Nothing spaces the interims further (c9eb2fc0b followed each by
            # as much audio as it took to come back, which left a phone's
            # 3.5 s utterance one live decode, 2026-12-14).  Whisper is kept
            # for the final by the order requests are answered in: a final
            # goes before every waiting live decode, and this stream's own is
            # given up when its final is asked (_DecodeTurns, _finalize).
            if (not clip and buf_size - last_transcribe_size >= STREAM_CHUNK_BYTES
                    and (interim_task is None or interim_task.done())
                    and (not labels_act or labels.holds_speech(received - buf_size))):
                interim_buf = _tail_window_buffer(
                    audio_buffer, STREAM_INTERIM_WINDOW_BYTES)
                last_transcribe_size = buf_size
                interim_turn = _stt_turns.live()
                interim_task = asyncio.ensure_future(_send_interim(
                    websocket, interim_buf, stt_lang,
                    on_words=functools.partial(_words_shown, shown['utterance']),
                    on_quiet=functools.partial(_quiet_heard, shown['utterance']),
                    person=user_id if user_id and not call_id else None,
                    record=record, end=received, turn=interim_turn))

    except Exception as e:
        ended_by = e
    finally:
        # Released before any await, so a cancelled stream cannot leave it held.
        if mic_hold is not None:
            mic_hold.__exit__(None, None, None)
            mic_hold = None
        pending = [t for t in (interim_task, final_task) if t is not None]
        if pending:
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True),
                                       timeout=STREAM_DRAIN_TIMEOUT_S)
            except asyncio.TimeoutError:
                logger.warning("STT stream: the last decode did not finish within %s s",
                               STREAM_DRAIN_TIMEOUT_S)
        if labels is not None:
            # Who spoke when (C3, S4): a request still in flight finishes
            # before the stream ends.
            await labels.close()
        if record is not None:
            record.close()
        # Seen at INFO: on 2026-11-24 the owner's mic socket ended at ~14:39
        # with only a DEBUG line, and the page kept showing Stop.
        logger.info(
            "STT stream ended (%s): close code %s %r, %.1f s of audio received%s",
            'call' if call_id else 'mic',
            getattr(websocket, 'close_code', None),
            getattr(websocket, 'close_reason', '') or '',
            received / float(STREAM_SAMPLE_RATE * STREAM_BYTES_PER_SAMPLE),
            f", ended by {type(ended_by).__name__}: {ended_by}" if ended_by else '')


async def _send_interim(websocket, interim_buf, stt_lang, on_words=None,
                        on_quiet=None, person=None, record=None, end=None,
                        turn=None) -> None:
    """Decode one interim window on a thread and send its words, if any.

    Runs beside the stream's reader (see _stt_stream_handler), never in it.
    ``on_words``: called as the words are sent (just before the send), so the
    handler knows the page was shown words for this utterance.  ``person``: the user whose own
    mic this is, None for a call (_narrowing_languages).  ``record``: the
    stream's hearing record (#336), told where the window ends in the
    connection (``end``, bytes) and how many words it decoded.  ``turn``:
    this decode's place in Whisper's line (_DecodeTurns); given up while it
    waited, nothing was decoded and nothing is recorded."""
    import asyncio

    def _decode():
        # The turn rides this thread to _stt_call, as the decode's timing
        # rides it back; the thread is the pool's, so it is cleared after.
        _decode_timing.live_turn = turn
        try:
            return _transcribe_with_quiet(interim_buf, stt_lang, person=person)
        finally:
            _decode_timing.live_turn = None
    try:
        text, lang, quiet = await asyncio.get_running_loop().run_in_executor(
            None, _decode)
        if turn is not None and turn.undecoded:
            return
        nbytes = interim_buf.getbuffer().nbytes
        # ``on_quiet``: how long the model's words have been stopped; the
        # handler ends the utterance on it (STREAM_PAUSE_SECONDS).
        if (text or '').strip() and quiet is not None and on_quiet is not None:
            on_quiet(quiet)
        if text:
            # Told before the send, not after it: the utterance's final may be
            # decoding by now, and it ends what the page was shown
            # (_end_shown) only if it knows of these words.
            if on_words is not None:
                on_words()
            await websocket.send(json.dumps({
                'text': text, 'language': lang, 'is_final': False,
            }))
        if record is not None and end is not None:
            record.interim(end, nbytes, text, lang)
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

#: What the last _transcribe_buffer call ON THIS THREAD learned beside its
#: words: quiet_s, the seconds of quiet after the model's last word (None when
#: it kept no words).  Per thread, so two streams' decodes never read each
#: other's; read through _transcribe_with_quiet on the thread that decoded.
_decode_timing = threading.local()


def _transcribe_with_quiet(audio_buffer, language=None, person=None):
    """One interim decode: (words, language, quiet seconds after the last word).
    ``person`` as for _transcribe_final, so a caption and the final it turns
    into are narrowed to the same languages (the final alone is decoded once
    more, in the person's next language, when its first decode failed
    Whisper's own checks on speech)."""
    text, lang = _transcribe_buffer(audio_buffer, keep_buffer=True, language=language,
                                    languages=_narrowing_languages(person, language))
    return text, lang, getattr(_decode_timing, 'quiet_s', None)


def _transcribe_buffer(audio_buffer, keep_buffer: bool = False,
                       language: Optional[str] = None,
                       kind: str = 'final', languages=None) -> tuple:
    """Transcribe accumulated audio buffer on the STT worker (in this
    process only where no worker could be started: _stt_call).

    Returns (text, language) tuple.  ``language`` is an optional forced
    language code (from the stream's {type:config} message); None lets
    faster-whisper auto-detect per utterance.  ``languages``: the person's
    languages and English, which a window Whisper is unsure of is decoded in
    (_narrowed_language, in the worker).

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
    A decode that failed (the worker crashed, timed out or was held back, or
    answered with no transcript) is still ('', 'unknown'), and says why on
    this thread's _decode_timing.failed, so a final can tell its client it
    was not heard, which is not the same as nothing said (_emit_final).
    """
    global _stt_last_notice
    import tempfile

    _decode_timing.quiet_s = None
    _decode_timing.kept_words = None
    _decode_timing.failed = None
    buf_bytes = audio_buffer.getvalue()
    # Only an empty buffer is skipped.  Until 2026-11-30 anything under one
    # second came back empty with no decode, which lost one-word answers
    # (owner 2026-11-30: no hand-written rule refuses audio before the model).
    if not buf_bytes:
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
            'languages': list(languages) if languages else None,
            # A final (keep_buffer False) is a finished utterance, named by
            # how it ended (``kind``); an interim is ghost text a final will
            # replace.
            'closed': False if keep_buffer else kind,
        })
        if result.get(UNDECODED):
            # A live decode given up before its turn: nothing was decoded, so
            # the last answer's notice stands.
            return ('', 'unknown')
        _stt_last_notice = None
        # The phone route's own rule (voice_transcribe, hart_intelligence_
        # entry): an error with no words is a failed decode, whatever its
        # shape.  The engine chain's
        # "No STT engine available" comes back through _synthesize as
        # {'raw_json': raw, **parsed}, which the old test (no raw_json)
        # passed as "nothing said": a phone's clip got a 200 with no words
        # and no fallback (rv_5f61 F1).  A notice ("the voice model is still
        # downloading") carries no error and stays a notice.  An interim's
        # failure is not logged: its final's is, once per utterance.
        if result.get('error') and not result.get('text'):
            if not keep_buffer:
                logger.warning(f"Streaming STT transcribe failed (returning empty text): {result.get('error')}")
            _decode_timing.failed = str(result.get('error') or 'the speech worker failed')
            return ('', 'unknown')
        raw = result.get('raw_json') or json.dumps(result)
        try:
            parsed = json.loads(raw)
            _stt_last_notice = parsed.get('notice') or None
            _decode_timing.quiet_s = parsed.get(QUIET_AFTER_WORDS)
            _decode_timing.kept_words = parsed.get(KEPT_WORDS)
            return (parsed.get('text', ''), parsed.get('language', 'unknown'))
        except json.JSONDecodeError:
            _decode_timing.failed = 'the speech worker answered with no transcript'
            return ('', 'unknown')
    except Exception as e:
        logger.warning(f"Streaming STT transcribe failed (returning empty text): {e}", exc_info=True)
        _decode_timing.failed = str(e) or type(e).__name__
        return ('', 'unknown')
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp.name)
            except Exception:
                logger.exception("_transcribe_buffer: swallowed Exception")


#: One start of the stream server at a time (start_stt_stream_server).
_stt_ws_start_lock = threading.Lock()


def start_stt_stream_server(port: int = 0) -> Optional[int]:
    """Start the streaming STT WebSocket server in a daemon thread.

    An asyncio event loop in a thread.

    Args:
        port: Port to bind (0 = auto-select from port registry or dynamic)

    Returns:
        Actual port number, or None if failed.

    One start at a time (_stt_ws_start_lock): transcribe_clip starts the
    server from request threads on a node where nothing else did, and two
    starts at once raced for the one port; the start that lost the bind
    cleared the winner's port, so every later clip found no server
    (rv_5f61 P1, 4 of 8 trials).
    """
    if _stt_ws_port is not None:
        return _stt_ws_port  # already running
    with _stt_ws_start_lock:
        if _stt_ws_port is not None:
            return _stt_ws_port
        return _start_stt_stream_server(port)


def _start_stt_stream_server(port: int) -> Optional[int]:
    """start_stt_stream_server's start, under _stt_ws_start_lock."""
    global _stt_ws_server, _stt_ws_port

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
        bound = []      # this thread's own port, once its server bound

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
                bound.append(actual_port)
                logger.info(f"Streaming STT WebSocket server on ws://127.0.0.1:{actual_port}")
                # This node serves live speech now, so a person's own phone
                # may stream to it over its link (#253, owner 10 Dec:
                # "everywhere"): the one tunnel install, idempotent, which
                # offers 'stt' only while this socket serves.  Never stops
                # the server.
                try:
                    from integrations.social.livekit_link import install as install_tunnel
                    install_tunnel()
                except Exception:
                    logger.warning("STT stream: the phone tunnel was not offered",
                                   exc_info=True)
                await asyncio.Future()  # run forever

            loop.run_until_complete(_serve())
        except Exception as e:
            logger.error(f"STT stream server failed: {e}")
            # Only a server that bound here clears the port.  A start that
            # lost the bind (one that outlived its 3 s wait, beside a later
            # start) never set it, and must not clear the winner's
            # (rv_5f61 P1).
            if bound:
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
# started: _stt_call). `_load` only marks the process as the STT worker;
# `_synthesize` dispatches on the request op so one worker handles
# transcribe + detect_language.

def _load():
    """No upfront load — engines lazy-initialize per request.  Marks this
    process as the STT worker (_in_stt_worker): gpu_worker calls _load here
    only, once, before the first request (run_worker), and from then on the
    model is booked by the parent alone."""
    global _in_stt_worker
    _in_stt_worker = True
    return None


def _synthesize(_model, req: dict) -> dict:
    """Dispatch STT requests: inside the worker subprocess, or in the
    parent where no worker could be started (_stt_call)."""
    op = req.get('op', 'transcribe')
    model_size = req.get('model_size')     # stamped by the parent's _stt_call
    if op == 'transcribe':
        raw = _transcribe_impl(req.get('audio_path'), req.get('language'),
                               model_size, closed=req.get('closed') or False,
                               languages=req.get('languages'))
    elif op == 'detect_language':
        raw = _detect_language_impl(req.get('audio_path'), model_size)
    else:
        return {'error': f'Unknown op: {op}'}
    # Return both the raw JSON (for pass-through) and parsed fields
    try:
        out = {'raw_json': raw, **json.loads(raw)}
    except json.JSONDecodeError:
        return {'error': f'Invalid engine response: {raw[:200]}'}
    # The worker's reply names the device its model sits on, as a voice's does: the parent
    # holds this worker's booking and its lifecycle record, and this word is how it learns
    # where the model went (gpu_worker.ToolWorker._note_device).  With no record the chat
    # model's step down made for Whisper was never given back (#393).  Not where the app
    # decodes itself: that load registers its own (_get_faster_whisper_model).
    if _in_stt_worker and _faster_whisper_model_device:
        out['device'] = _faster_whisper_model_device
    return out

# NOTE: no `if __name__ == '__main__':` block — the centralized
# dispatcher at integrations.service_tools.gpu_worker imports this
# module and calls _load / _synthesize on spawn.
