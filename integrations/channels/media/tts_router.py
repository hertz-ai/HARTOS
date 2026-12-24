"""Smart TTS Router — selects the best TTS engine based on constraints.

Decision factors (in priority order):
1. Language — which engines support the target language?
2. Availability — is the engine installed locally?
3. Hardware — GPU present? Enough VRAM? CPU-only fallback?
4. Compute policy — local_only | local_preferred | any (hive offload)
5. Latency — instant (espeak/browser) vs quality (neural); live (a call:
   this node's best voice, no LLM text rewrite)
6. Voice cloning — only clone-capable engines if voice requested
7. Hive peers — offload to GPU peer when local can't serve
"""

import importlib.machinery
import importlib.util
import json
import logging
import os
import shutil
import sys
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field, replace as _dc_replace
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════════
# Source → Urgency mapping (backend auto-infers, frontends send source)
# ═══════════════════════════════════════════════════════════════

SOURCE_URGENCY: Dict[str, str] = {
    'chat_response': 'normal',       # Agent reply in chat
    'notification': 'instant',       # System notification
    'greeting': 'instant',           # Boot/login greeting
    'read_aloud': 'quality',         # User clicked "speak this"
    'channel': 'normal',             # Discord/Telegram response
    'cli': 'quality',                # hart voice "text"
    'agent_tool': 'normal',          # Agent using TTS tool
    'call': 'live',                  # Agent speaking in a live call
}


def llm_rewrite_allowed(urgency: str) -> bool:
    """Whether text spoken at ``urgency`` may take normalize_for_tts's LLM
    rewrite (numbers, units and the like the fast rule pass cannot say).

    Not for 'instant', where the fastest engine is the point, nor for 'live',
    where a person is waiting on the line and the rewrite would be another
    round trip on the model that has just answered them.  The one rule:
    TTSRouter.synthesize and the chat reply's own normalisation
    (hart_intelligence_entry._tts_synthesize_and_publish) both ask it."""
    return urgency not in ('instant', 'live')

# ═══════════════════════════════════════════════════════════════
# Engine Registry — static capabilities of every TTS engine
# ═══════════════════════════════════════════════════════════════

class TTSDevice(Enum):
    GPU_ONLY = "gpu_only"
    GPU_PREFERRED = "gpu_preferred"  # works on CPU too, GPU better
    CPU_ONLY = "cpu_only"
    CLOUD = "cloud"


@dataclass(frozen=True)
class TTSEngineSpec:
    """Static specification of a TTS engine's capabilities."""
    engine_id: str
    device: TTSDevice
    vram_key: str               # key in VRAM_BUDGETS (vram_manager.py)
    languages: Tuple[str, ...]  # ISO 639-1 codes, or ('*',) for all
    quality: float              # 0.0-1.0 subjective quality score
    voice_clone: bool
    latency_gpu_ms: int         # estimated latency on GPU (0 if N/A)
    latency_cpu_ms: int         # estimated latency on CPU (0 if N/A)
    latency_cloud_ms: int       # estimated latency on cloud (0 if N/A)
    tool_module: Optional[str]  # Python module path for the tool
    tool_function: Optional[str]  # parent-side synthesize function name
    tool_worker_attr: Optional[str] = None  # ToolWorker attribute name
                                             # on the tool module; None for
                                             # CPU-only engines that have no
                                             # subprocess worker.
    tool_placement: Optional[str] = None     # function on the tool module,
                                             # no arguments, saying where its
                                             # worker runs now: 'gpu', 'cpu'
                                             # or None (cannot tell).  Nunba's
                                             # voice order asks it instead of
                                             # re-deriving the rule (conf_1215
                                             # F-PLACE); None here = the order
                                             # gives the voice no GPU room.
    required_package: Optional[str] = None   # pip package name that must be
                                             # importable at runtime; None
                                             # for engines whose deps are
                                             # bundled (e.g. piper) or CPU-only
                                             # with no extra deps.
    required_symbol: Optional[str] = None    # attribute that must resolve on
                                             # `required_package` for the
                                             # engine to actually serve.  Only
                                             # needed where the package is
                                             # shared with the rest of the app
                                             # and can be present but broken:
                                             # `transformers` imports fine with
                                             # a huggingface_hub newer than
                                             # _HF_HUB_PIN, and only fails when
                                             # a model class is touched
                                             # (measured 2026-09-21:
                                             # `module 'huggingface_hub.
                                             # constants' has no attribute
                                             # 'HF_HUB_CACHE'`).  Leave None
                                             # when the package being present
                                             # is the whole answer.
    pip_install_plan: Tuple[str, ...] = ()   # canonical pip-spec list to make
                                             # `required_package` actually
                                             # importable + synth-functional —
                                             # includes transitive deps the
                                             # upstream package may forget to
                                             # declare in its install_requires
                                             # (e.g. chatterbox-tts ships
                                             # `import librosa` in tts.py but
                                             # doesn't list librosa as a hard
                                             # dep, so a no-deps pip install
                                             # leaves a broken package on disk
                                             # that imports far enough for
                                             # find_spec() but blows up on
                                             # actual synthesize calls — see
                                             # ~/Documents/Nunba/logs/probe_
                                             # chatterbox_turbo.err).  Single
                                             # source of truth for the desktop
                                             # installer (Nunba) so it doesn't
                                             # carry a parallel dict that
                                             # drifts.  Empty tuple = nothing
                                             # to install (bundled / CPU stub).
    install_target: str = 'main'             # WHERE pip_install_plan should
                                             # land on the desktop installer.
                                             # Valid values:
                                             #   'main'      — into the main
                                             #                 python-embed
                                             #                 site-packages
                                             #                 (legacy default;
                                             #                 risky, dep
                                             #                 conflicts mask
                                             #                 silent failures)
                                             #   'venv'      — into a private
                                             #                 venv at
                                             #                 ~/Documents/
                                             #                 Nunba/data/
                                             #                 venvs/<engine>/.
                                             #                 Requires a
                                             #                 per-engine
                                             #                 worker file
                                             #                 (tts/<engine>_
                                             #                 worker.py) that
                                             #                 the parent
                                             #                 dispatches into
                                             #                 via backend_
                                             #                 venv.invoke_in_
                                             #                 venv().
                                             #   'bundled'   — already on
                                             #                 disk via the
                                             #                 frozen build
                                             #                 (piper voices,
                                             #                 luxtts, espeak)
                                             #   'cloud'     — HTTP-only,
                                             #                 nothing to
                                             #                 install
                                             #                 (makeittalk)
                                             #   'git_clone' — needs git clone
                                             #                 of an upstream
                                             #                 repo + pip
                                             #                 install -e
                                             #                 (cosyvoice3 →
                                             #                 FunAudioLLM/
                                             #                 CosyVoice)
                                             # Default 'main' preserves
                                             # current behavior; flipping a
                                             # GPU engine to 'venv' requires
                                             # the matching worker file in
                                             # Nunba (or the dispatch falls
                                             # back to in-process import,
                                             # which only works if the engine
                                             # is also installed in main).
    sample_rate: int = 24000


# Shared pip-spec constants — keep here so the install plans below stay
# readable and so a single edit updates every engine that pins them.
#
# huggingface_hub 0.29+ removes is_offline_mode that transformers <5.x
# still imports, so we cap below 0.29 for the chatterbox / kokoro chain.
_HF_HUB_PIN = 'huggingface_hub>=0.27.0,<0.29.0'

# llama-cpp-python as the project's prebuilt CPU wheel for the interpreter
# Nunba's Windows installer ships (python-embed 3.12), so a venv never has to
# compile it (see neutts_air below).  0.3.19 is the newest cp312 win_amd64
# wheel on https://abetlen.github.io/llama-cpp-python/whl/cpu/ as of
# 2026-11-29; PyPI has only sdists.  The marker makes pip skip it anywhere
# the wheel cannot install.
_LLAMA_CPP_PREBUILT_WHEEL = (
    'llama-cpp-python @ https://github.com/abetlen/llama-cpp-python/'
    'releases/download/v0.3.19/llama_cpp_python-0.3.19-cp312-cp312-'
    'win_amd64.whl ; sys_platform == "win32" and python_version == "3.12"'
)

# Chatterbox plan — `chatterbox-tts` on PyPI omits MULTIPLE runtime
# imports from its install_requires.  Each one only surfaces when the
# install proceeds far enough for the next one to be reached:
#
#   chatterbox/__init__.py:9 → from .tts import ChatterboxTTS
#   chatterbox/tts.py:4       → import librosa     (missing #1)
#   chatterbox/tts.py:6       → import perth       (missing #2)
#
# Each was discovered from a real failed install at
# ~/Documents/Nunba/logs/probe_chatterbox_turbo.err on the user's
# desktop — first librosa, then once that was added, perth.  Listing
# them all here means a fresh chatterbox install completes in one
# pip pass instead of needing 2-3 self-heal iterations (each of
# which downloads ~10 MB of pip metadata).  The Nunba self-heal
# loop catches future un-declared transitives on the install screen
# without surfacing a synth failure to the user.
_CHATTERBOX_PIP_PLAN: Tuple[str, ...] = (
    _HF_HUB_PIN,
    'torchaudio',
    'chatterbox-tts',
    'librosa',     # missing transitive #1 — chatterbox/tts.py:4
    'soundfile',   # librosa needs it on Windows for non-WAV outputs
    'resemble-perth',  # missing transitive #2 — chatterbox/tts.py:6
                       # `import perth`; PyPI pkg name = resemble-perth
                       # (the watermark library Resemble AI uses to
                       # tag synthesized audio).
    # NOTE on the rest of chatterbox-tts==0.1.7's requires_dist
    # (omegaconf, conformer, pyloudnorm, pykakasi, spacy-pkuseg,
    # diffusers, einops, s3tokenizer, etc.):
    # We deliberately do NOT pre-install them in one pip pass.
    # When pip is asked to install many at once with
    # `--no-build-isolation` (frozen build constraint, see
    # package_installer._run_pip), and one of the transitives needs
    # a source build (omegaconf → antlr4-python3-runtime==4.9.* is
    # sdist-only on PyPI), pip's parallel-builds path races against
    # the bundle's setuptools and surfaces as
    #   BackendUnavailable: Cannot import 'setuptools.build_meta'
    # (observed 2026-04-28 on the user's bundle f2d4567 — full pip
    # invocation aborts rc=2, no transitive gets installed).
    # _self_heal_missing_transitives in package_installer.py handles
    # them one-at-a-time AFTER the chatterbox-tts top-level install
    # — single-package mode never triggers the parallel-build race.
    # Combined with the PYTHONNOUSERSITE=1 fix in tts/_torch_probe.py
    # (probe no longer leaks system Python's site-packages), each
    # heal cycle finds a REAL missing transitive, not a phantom one.
    # The original 5-cycle trail (librosa → perth → einops →
    # s3tokenizer → omegaconf) is fine because each cycle resolves
    # in ~10-30s of single-package pip work, not 5 minutes of
    # parallel-build resolver thrash.
)


# All known TTS engines
ENGINE_REGISTRY: Dict[str, TTSEngineSpec] = {
    'chatterbox_turbo': TTSEngineSpec(
        engine_id='chatterbox_turbo',
        device=TTSDevice.GPU_ONLY,
        vram_key='tts_chatterbox_turbo',
        languages=('en',),
        quality=0.95,
        voice_clone=True,
        latency_gpu_ms=150,
        latency_cpu_ms=0,
        latency_cloud_ms=0,
        tool_module='integrations.service_tools.chatterbox_tool',
        tool_function='chatterbox_synthesize',
        tool_worker_attr='_turbo',
        required_package='chatterbox',
        pip_install_plan=_CHATTERBOX_PIP_PLAN,
        # chatterbox-tts 0.1.7 hard-pins torch==2.6.0, transformers==5.2.0,
        # numpy<2.0.0, diffusers==0.29.0, safetensors==0.5.3 — all in
        # direct conflict with HARTOS's main interpreter (torch 2.11,
        # transformers 5.1, numpy 2.4, diffusers 0.37, safetensors 0.7).
        # Auto-heal can never satisfy these because main-interpreter
        # downgrades would break llama-server, indic_parler, faster-whisper,
        # and every other ML stack.  Quarantine into its own venv —
        # same pattern indic_parler uses (parler-tts pinned
        # transformers<4.47).  Nunba's tts/package_installer.py routes
        # the install into ~/.nunba/venvs/chatterbox_turbo/, and the
        # HARTOS ToolWorker's python_exe is set to the venv's python
        # at runtime via desktop/_wire_venv_engines.py at boot, so the
        # synth subprocess sees the pinned chatterbox-compatible deps
        # instead of the main interpreter's incompatible newer ones.
        install_target='venv',
    ),
    # luxtts REMOVED — poor audio quality, not suitable for any use case.
    'cosyvoice3': TTSEngineSpec(
        engine_id='cosyvoice3',
        device=TTSDevice.GPU_ONLY,
        vram_key='tts_cosyvoice3',
        languages=('zh', 'ja', 'ko', 'de', 'es', 'fr', 'it', 'ru', 'en'),
        quality=0.92,
        voice_clone=True,
        latency_gpu_ms=200,
        latency_cpu_ms=0,
        latency_cloud_ms=0,
        tool_module='integrations.service_tools.cosyvoice_tool',
        tool_function='cosyvoice_synthesize',
        tool_worker_attr='_tool',
        required_package='cosyvoice',
        # cosyvoice is NOT pip-installable — needs a `git clone` of
        # FunAudioLLM/CosyVoice plus model weight download via
        # huggingface_hub.  Empty plan + install_target='git_clone'
        # signals Nunba to skip the pip path entirely and route
        # through its git-clone install handler instead.  The
        # verify-synth probe must also short-circuit on git_clone
        # engines when the package isn't importable (current Nunba
        # bug: probe runs `import cosyvoice` blindly + always fails).
        pip_install_plan=(),
        install_target='git_clone',
    ),
    'f5_tts': TTSEngineSpec(
        engine_id='f5_tts',
        device=TTSDevice.GPU_ONLY,
        vram_key='tts_f5',
        languages=('en', 'zh'),
        quality=0.91,
        voice_clone=True,
        latency_gpu_ms=200,
        latency_cpu_ms=0,
        latency_cloud_ms=0,
        tool_module='integrations.service_tools.f5_tts_tool',
        tool_function='f5_synthesize',
        tool_worker_attr='_tool',
        required_package='f5_tts',
        pip_install_plan=('torchaudio', 'f5-tts'),
        # install_target='venv' so f5-tts + its torchaudio pin land in
        # their own venv at ~/Documents/Nunba/data/venvs/f5_tts/ rather
        # than colliding with the bundled main-interpreter torch.
        # f5-tts itself was task #85 (worker dies on startup); the
        # quarantine here is what kept that fix stable.
        install_target='venv',
    ),
    'indic_parler': TTSEngineSpec(
        engine_id='indic_parler',
        device=TTSDevice.GPU_ONLY,
        vram_key='tts_indic_parler',
        languages=(
            'hi', 'ta', 'te', 'bn', 'gu', 'kn', 'ml', 'mr', 'or', 'pa', 'ur',
            'as', 'bho', 'doi', 'kok', 'mai', 'mni', 'ne', 'sa', 'sat', 'sd', 'en',
        ),
        quality=0.90,
        voice_clone=False,
        latency_gpu_ms=300,
        latency_cpu_ms=0,
        latency_cloud_ms=0,
        tool_module='integrations.service_tools.indic_parler_tool',
        tool_function='indic_parler_synthesize',
        tool_worker_attr='_tool',
        required_package='parler_tts',
        # Indic Parler quarantines into its own venv on the desktop —
        # parler-tts 0.2.2 hard-pins transformers<4.47 which conflicts
        # with the main interpreter's transformers 5.1.0.  The full
        # pip plan lives here so it travels with the engine spec; the
        # desktop installer routes the install into the venv when
        # install_target='venv'.  Worker file:
        # tts/indic_parler_worker.py (Nunba).  HARTOS server side runs
        # Indic Parler in its own subprocess worker so the main
        # interpreter pin doesn't apply there either.
        pip_install_plan=(
            # tqdm + colorama pinned FIRST to stop pip's resolver from
            # backtracking through colorama 0.1.x (no setup.py, breaks
            # install).  Witnessed user-facing failure:
            #   "Indic Parler TTS unavailable — using fallback voice engine"
            # Root-caused from ~/Documents/Nunba/logs/venv_indic_parler.log.
            'colorama>=0.4.6',
            'tqdm>=4.65',
            'transformers==4.46.1',  # parler-tts 0.2.2 requires <4.47
            'torch',                  # CPU-ish fallback; replaced by CUDA if GPU
            'torchaudio',
            'sentencepiece',
            'descript-audio-codec',
            'parler-tts==0.2.2',      # 0.2.3 has DacModel.decode() API mismatch
            'soundfile',
            _HF_HUB_PIN,
        ),
        install_target='venv',
    ),
    'chatterbox_ml': TTSEngineSpec(
        engine_id='chatterbox_ml',
        device=TTSDevice.GPU_ONLY,
        vram_key='tts_chatterbox_ml',
        languages=(
            'en', 'zh', 'ja', 'ko', 'de', 'es', 'fr', 'it', 'ru', 'pt',
            'ar', 'nl', 'pl', 'sv', 'tr', 'hi', 'ta', 'te', 'bn', 'id',
            'th', 'vi', 'cs',
        ),
        quality=0.94,
        voice_clone=True,
        latency_gpu_ms=300,
        latency_cpu_ms=0,
        latency_cloud_ms=0,
        tool_module='integrations.service_tools.chatterbox_tool',
        tool_function='chatterbox_ml_synthesize',
        tool_worker_attr='_ml',
        required_package='chatterbox',
        pip_install_plan=_CHATTERBOX_PIP_PLAN,
    ),
    'pocket_tts': TTSEngineSpec(
        engine_id='pocket_tts',
        device=TTSDevice.CPU_ONLY,
        vram_key='',
        languages=('en',),
        quality=0.85,
        voice_clone=True,
        latency_gpu_ms=0,
        latency_cpu_ms=200,
        latency_cloud_ms=0,
        tool_module='integrations.service_tools.pocket_tts_tool',
        tool_function='pocket_tts_synthesize',
        # `pocket-tts` on PyPI ships the `pocket_tts` import root.  Declared
        # so the installed check can ask for the ENGINE: the wrapper module
        # is HARTOS source and always imports, which is what made this
        # engine read installed on every node that had never installed it.
        required_package='pocket_tts',
        pip_install_plan=('pocket-tts',),
    ),
    # NeuTTS Air — Neuphonic 748M-param Qwen2 backbone with NeuCodec
    # decoder, Apache 2.0.  GGUF Q4 (~600MB) / Q8 (~800MB).  RTF<0.5
    # on CPU (Intel i5 / RPi 5), 24kHz output, instant voice cloning
    # from 3-15s reference audio.  English primary.  Slots between
    # omnivoice and kokoro on the English ladder per quality
    # (kokoro=0.88, neutts=0.91, omnivoice~0.93, chatterbox=0.95).
    #
    # Reference voice contract: NeuTTS requires a reference audio +
    # transcript per call (no built-in 'alba'-style zero-config
    # voices).  The wrapper resolves 'jo' (upstream sample shipped
    # with the package), any path to a .wav with companion .txt,
    # or a custom name from ~/.hevolve/models/tts/neutts/voices/.
    # See integrations/service_tools/neutts_tool.py for resolution.
    'neutts_air': TTSEngineSpec(
        engine_id='neutts_air',
        device=TTSDevice.GPU_PREFERRED,
        vram_key='tts_neutts',
        languages=('en',),
        quality=0.91,
        voice_clone=True,
        latency_gpu_ms=150,
        latency_cpu_ms=400,
        latency_cloud_ms=0,
        tool_module='integrations.service_tools.neutts_tool',
        tool_function='neutts_synthesize',
        # Worker attribute — Nunba's `_SubprocessTTSBackend` needs this
        # to drive the subprocess.  Without it the spec falls into the
        # `_InProcessTTSBackend` path (line ~2408 of Nunba's tts_engine
        # .py) which in turn does `import neutts` from the MAIN
        # interpreter — a guaranteed ImportError because `install_target
        # ='venv'` lands the package in the per-engine venv, not the
        # main python-embed.  Setting `_tool` here pairs cleanly with
        # the ToolWorker singleton in integrations.service_tools.neutts
        # _tool, mirroring kokoro / chatterbox / f5 / indic_parler.
        tool_worker_attr='_tool',
        required_package='neutts',
        # `neutts[all]` pulls llama-cpp-python (for GGUF inference)
        # plus soundfile + onnxruntime.  The base `neutts` package
        # alone is not enough for synth — the codec decoder needs
        # onnxruntime.  Pin huggingface_hub via _HF_HUB_PIN so the
        # transformers chain stays consistent with the rest of the
        # English ladder (chatterbox / kokoro use the same pin).
        #
        # Measured 2026-11-29 (installed app's python-embed 3.12, Windows,
        # Nunba's install_into_venv into a scratch venv):
        # - PyPI has only an sdist of llama-cpp-python 0.3.38, so pip built
        #   it from source: a 283-char path broke it without Windows long
        #   paths, and with them its scikit-build-core backend could not be
        #   imported (venvs from python-embed ignore PYTHONPATH, which pip's
        #   build isolation relies on); a C++ toolchain would come next.
        #   The project's prebuilt CPU wheel goes in first instead; pip then
        #   counts neutts[all]'s llama-cpp-python as satisfied.  Its marker
        #   limits it to the interpreter the wheel is built for; elsewhere
        #   pip skips the line and neutts[all] resolves it as before.
        # - neutts imports torchtune 0.6.1, which imports
        #   torchao.dtypes.nf4tensor; torchao 0.18 removed it ("No module
        #   named 'torchao.dtypes.nf4tensor'").  0.17.0 imports.
        # With this plan: llama_cpp 0.3.19, torch 2.15.0+cpu and neutts
        # all import in the venv.  Speech synthesis not yet run with it.
        pip_install_plan=(
            _HF_HUB_PIN,
            _LLAMA_CPP_PREBUILT_WHEEL,
            'torchao<0.18',
            'neutts[all]',
            'soundfile',  # explicit — wrapper requires soundfile.write
        ),
        # Quarantine into its own venv on the desktop installer.
        # NeuTTS pulls llama-cpp-python which can drift from the
        # main interpreter's torch / numpy stack.  Same pattern as
        # chatterbox_turbo and indic_parler.
        install_target='venv',
    ),
    # Kokoro 82M — tiny neural English TTS. Runs on CPU (≈1× real-time,
    # 200MB RAM) or GPU (≈0.1× real-time, 200MB VRAM). Quality sits
    # above Piper and below the big voice-clone engines, so it's the
    # right second rung on the English ladder — tried when the GPU
    # engines can't run (no CUDA, VRAM full, package missing) but
    # BEFORE we fall all the way down to Piper.
    #
    # Benchmark context (vs piper, on English):
    #   - quality:     kokoro 0.88   vs  piper 0.70   (subjective MOS gap)
    #   - cpu latency: kokoro 400ms  vs  piper 200ms  (per ~10 words)
    #   - disk:        kokoro 160MB  vs  piper 60MB   (per voice)
    #   - voices:      kokoro ~25    vs  piper ~15    (per-language catalog)
    # Piper still wins on raw CPU speed and disk, which is why it
    # stays the absolute last-resort fallback.
    'kokoro': TTSEngineSpec(
        engine_id='kokoro',
        device=TTSDevice.GPU_PREFERRED,
        vram_key='tts_kokoro',
        languages=('en',),
        quality=0.88,
        voice_clone=False,
        latency_gpu_ms=120,
        latency_cpu_ms=400,
        latency_cloud_ms=0,
        tool_module='integrations.service_tools.kokoro_tool',
        tool_function='kokoro_synthesize',
        tool_worker_attr='_tool',
        tool_placement='kokoro_placement',
        required_package='kokoro',
        pip_install_plan=(
            _HF_HUB_PIN,
            'kokoro',     # pulls misaki phonemizer transitively
            'espeakng',   # espeak-ng Python bindings (ships binary on Windows)
        ),
        # install_target='venv' so the kokoro + misaki phonemizer chain
        # (incl. its pinned numpy/torch transitive set) lands in a
        # private venv at ~/Documents/Nunba/data/venvs/kokoro/ instead
        # of the bundled python-embed.  Closes the "ModuleNotFoundError:
        # No module named 'kokoro'" probe-fallback path that left this
        # engine permanently uninstalled on every Nunba install (#83).
        install_target='venv',
    ),
    # OmniVoice — universal TTS.  Qwen3-0.6B backbone + diffusion head,
    # 646 languages (581k training hours spanning every Indic script,
    # zh/ja/ko, European, Arabic, low-resource).  Zero-shot voice cloning
    # from 3-10 s of reference audio.  Apache 2.0.
    #
    # Languages tuple is ('*',) — same wildcard convention as espeak —
    # but select_engines() only considers engines explicitly listed in
    # LANG_ENGINE_PREFERENCE for the resolved language.  We prepend
    # 'omnivoice' to every Indic + non-English entry + _DEFAULT_PREFERENCE
    # so it wins unless it's uninstalled or the GPU can't hold it.
    #
    # VRAM is stubbed at 3.0 GB in vram_manager.VRAM_BUDGETS; the worker
    # self-reports actual usage on first load via '__WORKER_VRAM_GB__'
    # and vram_manager.record_actual_usage tightens the budget.
    'omnivoice': TTSEngineSpec(
        engine_id='omnivoice',
        device=TTSDevice.GPU_ONLY,
        vram_key='tts_omnivoice',
        languages=('*',),  # 646 languages
        quality=0.93,
        voice_clone=True,
        latency_gpu_ms=250,
        latency_cpu_ms=0,
        latency_cloud_ms=0,
        tool_module='integrations.service_tools.omnivoice_tool',
        tool_function='omnivoice_synthesize',
        tool_worker_attr='_tool',
        required_package='omnivoice',
        # See omnivoice_tool.py docstring: "Requires: pip install
        # omnivoice torch soundfile".  torch is bundled.
        pip_install_plan=('omnivoice', 'soundfile'),
        # install_target='venv' — omnivoice pulls Qwen3-0.6B + diffusion
        # head with their own torch/transformers transitives that conflict
        # with the bundled main interpreter pins.  Quarantine in
        # ~/Documents/Nunba/data/venvs/omnivoice/.
        install_target='venv',
    ),
    'espeak': TTSEngineSpec(
        engine_id='espeak',
        device=TTSDevice.CPU_ONLY,
        vram_key='',
        languages=('*',),  # 100+ languages
        quality=0.40,
        voice_clone=False,
        latency_gpu_ms=0,
        latency_cpu_ms=10,
        latency_cloud_ms=0,
        tool_module='integrations.service_tools.pocket_tts_tool',
        tool_function='pocket_tts_synthesize',  # espeak is fallback inside pocket
        install_target='bundled',
    ),
    'makeittalk': TTSEngineSpec(
        engine_id='makeittalk',
        device=TTSDevice.CLOUD,
        vram_key='',
        languages=('en',),
        quality=0.88,
        voice_clone=False,
        latency_gpu_ms=0,
        latency_cpu_ms=0,
        latency_cloud_ms=5000,
        tool_module=None,  # Special cloud path in model_bus_service
        tool_function=None,
        install_target='cloud',
    ),
    # Piper — bundled CPU engine, multilingual via downloadable voice
    # files. Uses ('*',) wildcard (same convention as espeak) so one
    # spec covers every language Piper has voices for — no parallel
    # per-language list. Runtime synth attempt raises on missing voice
    # files and the router falls through to a neural engine.
    'piper': TTSEngineSpec(
        engine_id='piper',
        device=TTSDevice.CPU_ONLY,
        vram_key='',
        languages=('*',),
        quality=0.70,
        voice_clone=False,
        latency_gpu_ms=0,
        latency_cpu_ms=200,
        latency_cloud_ms=0,
        tool_module=None,  # In-process via Nunba tts/piper_tts.py —
                           # no subprocess worker, no required_package.
        tool_function=None,
        install_target='bundled',
    ),
    # ── Mid-VRAM coverage tier (1–3 GB) ───────────────────────────
    # These three engines fill the gap so every SUPPORTED_LANG_DICT
    # code has at least one engine with vram_gb≤3.0 in its preference
    # ladder.  Indic Parler (2.0) + F5 (2.5) cover en/zh + 22 Indic;
    # the trio below adds the rest of the major language families
    # without forcing users onto the 12-14 GB Chatterbox-ML or the
    # uninstallable git-clone CosyVoice path.
    'melotts': TTSEngineSpec(
        engine_id='melotts',
        device=TTSDevice.GPU_PREFERRED,   # works on CPU at real-time too
        vram_key='tts_melotts',
        languages=('en', 'es', 'fr', 'zh', 'ja', 'ko'),
        quality=0.86,
        voice_clone=False,
        latency_gpu_ms=180,
        latency_cpu_ms=600,
        latency_cloud_ms=0,
        tool_module='integrations.service_tools.melotts_tool',
        tool_function='melotts_synthesize',
        tool_worker_attr='_tool',
        required_package='melo',          # `from melo.api import TTS`
        pip_install_plan=(
            _HF_HUB_PIN,
            'melotts',                    # PyPI package; ships `melo` import root
            'soundfile',                  # used for duration probe
        ),
        # install_target='venv' so the melotts wheel + its `melo`
        # phonemizer chain (jieba, MeCab, mecab-ko) land in a private
        # venv rather than the bundled python-embed.  Closes the
        # "ModuleNotFoundError: No module named 'melo'" probe-fallback
        # path that left this engine permanently uninstalled (#84).
        install_target='venv',
    ),
    'xtts_v2': TTSEngineSpec(
        engine_id='xtts_v2',
        device=TTSDevice.GPU_ONLY,
        vram_key='tts_xtts_v2',
        languages=(
            'en', 'es', 'fr', 'de', 'it', 'pt', 'pl', 'tr', 'ru', 'nl',
            'cs', 'ar', 'zh', 'hu', 'ko', 'ja', 'hi',
        ),
        quality=0.92,
        voice_clone=True,
        latency_gpu_ms=350,
        latency_cpu_ms=0,
        latency_cloud_ms=0,
        tool_module='integrations.service_tools.xtts_tool',
        tool_function='xtts_synthesize',
        tool_worker_attr='_tool',
        required_package='TTS',           # `from TTS.api import TTS`
        # Measured 2026-11-29 (installed app's python-embed 3.12, Windows,
        # Nunba's install_into_venv into a scratch venv, then speech through
        # xtts_tool._load/_synthesize, transcribed back with faster-whisper):
        # - coqui-tts 0.28.0 does not depend on torch, so the venv had none
        #   ("Coqui TTS requires the PyTorch and Torchaudio libraries").
        # - With torch 2.15 it needs torchcodec (its `codec` extra), and
        #   torchcodec needs FFmpeg's SHARED DLLs, which a Windows user does
        #   not have: voice cloning failed reading the reference clip
        #   ("Could not load libtorchcodec").  Below 2.9 torchaudio reads it
        #   through soundfile, so torch / torchaudio are held < 2.9.
        # - coqui-tts asks for transformers>=4.57 with no ceiling; with 5.24
        #   generation failed ("'NoneType' object has no attribute
        #   'get_seq_length'"), so transformers is held < 5, BEFORE
        #   coqui-tts (each entry is its own pip run, so a later entry would
        #   otherwise pull 5.x back in).
        # - TTS.api imports `six`, which nothing declares.
        # - No _HF_HUB_PIN: coqui-tts requires huggingface-hub>=0.36, so the
        #   pin's <0.29 only contradicted it.
        # With this plan: torch 2.8.0+cpu, transformers 4.57.6; English and
        # Hindi spoken and transcribed back close to the input.
        pip_install_plan=(
            'torch<2.9',
            'torchaudio<2.9',
            'transformers>=4.57,<5',
            'coqui-tts',                  # idiap-maintained 2026 fork on PyPI;
                                          # ships `from TTS.api import TTS` so
                                          # the import path is stable.
            'six',
            'soundfile',
        ),
        # install_target='venv' — coqui-tts pulls trainer/encodec/etc.
        # with their own torch/transformers pins; quarantine in
        # ~/Documents/Nunba/data/venvs/xtts_v2/ so the main interpreter
        # transformers pin stays free for the chatterbox-family path.
        install_target='venv',
    ),
    'mms_tts': TTSEngineSpec(
        engine_id='mms_tts',
        device=TTSDevice.GPU_PREFERRED,   # CPU works, GPU faster
        vram_key='tts_mms_tts',
        languages=(
            # Roman-script languages where mms_tts_tool routes without
            # uroman.  Non-Roman scripts (ar/hi/ko/...) ALSO have
            # mms-tts checkpoints but require uroman pre-processing —
            # the tool gracefully fails when uroman isn't installed and
            # the router falls through to the next preference.  We list
            # the broader set here because the tool decides per-call
            # whether it can serve; the router's job is to attempt.
            # Only languages in mms_tts_tool.ISO1_TO_ISO3 (checked
            # 2026-11-28): MMS has no model for it, cs, zh, ja, ne, sd,
            # sa or si, so they are not listed.
            'en', 'es', 'fr', 'de', 'pt', 'pl', 'tr', 'ru', 'nl',
            'hu', 'sv', 'fi', 'el', 'ro', 'bg', 'uk', 'cy', 'is',
            'ko', 'vi', 'th', 'id', 'ms', 'km', 'lo', 'my',
            'hi', 'bn', 'ta', 'te', 'mr', 'gu', 'kn', 'ml', 'pa', 'or',
            'as', 'ur', 'mai',
            'ar', 'fa', 'he', 'sw',
            'lv',
        ),
        quality=0.78,
        voice_clone=False,
        latency_gpu_ms=200,
        latency_cpu_ms=500,
        latency_cloud_ms=0,
        tool_module='integrations.service_tools.mms_tts_tool',
        tool_function='mms_tts_synthesize',
        tool_worker_attr='_tool',
        required_package='transformers',  # already bundled — no install plan
        # transformers is shared with the rest of the app, so its presence
        # says nothing about whether it works: resolve the model class this
        # engine actually needs.
        required_symbol='VitsModel',
        pip_install_plan=(
            _HF_HUB_PIN,
            'soundfile',                  # for WAV write
            # uroman is OPTIONAL — only needed for non-Roman scripts.
            # The tool falls through cleanly when missing, so we don't
            # bundle the perl repo + extra pip dep into every install.
            # Users who want broad Indic/Arabic/CJK coverage from MMS
            # specifically can `pip install uroman` separately.
        ),
    ),
    # DviTTS-Nano (owner 2026-12-03: IndiCodec-Lite "for realtime speech" in
    # ten Indian languages; owner's choice "DviTTS-Nano on CPU for speed").
    # The ONNX build of DviTTS on the IndiCodec-Lite decoder: CPU only, no
    # torch, 18 preset voices, no cloning.  It speaks hi/mr/bn/pa/gu/or (and
    # English, not routed to it); NOT ta/te/kn/ml.  Its own venv with exact
    # pins (the app env holds numpy 1.26 and an onnxruntime that chromadb,
    # faster_whisper and piper share); weights through
    # model_storage at a pinned revision (dvitts_tool.NANO_REVISION).
    # Full DviTTS (GPU, cloning) waits for CUDA torch inside a venv and the
    # agent-has-a-sample rule (design_127_dvitts.md, hevolve-66e6).
    'dvitts_nano': TTSEngineSpec(
        engine_id='dvitts_nano',
        device=TTSDevice.CPU_ONLY,
        vram_key='',
        languages=('hi', 'mr', 'bn', 'pa', 'gu', 'or'),
        quality=0.85,
        voice_clone=False,
        latency_gpu_ms=0,
        latency_cpu_ms=600,      # card figure (~1x real time, x86 ONNX), not yet measured here
        latency_cloud_ms=0,
        tool_module='integrations.service_tools.dvitts_tool',
        tool_function='dvitts_nano_synthesize',
        tool_worker_attr='_tool',
        required_package='onnxruntime',
        # requests: the worker runs gpu_worker from the app root, and
        # core/__init__ imports core.http_pool -> requests; every other venv
        # has it through torch/transformers, this one has neither (review
        # a3a3e08b A1).  Same pin as integrations/trends/daily_job.py.
        pip_install_plan=(
            'onnxruntime==1.32.0', 'tokenizers==0.23.3', 'numpy==2.5.5',
            'soundfile==0.14.0', 'num2words==0.5.14', 'indic-numtowords==1.1.0',
            'requests==2.34.2',
        ),
        install_target='venv',
    ),
}

# Pristine snapshot of the code-shipped seed, captured BEFORE any runtime
# mutation.  `populate_tts_catalog` rebuilds ENGINE_REGISTRY in place from
# the catalog (#58 snapshot semantics), and the catalog round trip must
# never degrade a code-shipped engine: dispatch identity (tool_module,
# tool_worker_attr, required_package, pip_install_plan, install_target)
# is CODE-OWNED and restored from here — a catalog entry can tune
# capability metadata but can never redirect a seed engine's dispatch
# target.  Seed engines with tool_module=None (piper, makeittalk) are
# dispatched in-process by engine-specific branches, a third shape the
# foreign-manifest caps validation does not model — membership here is
# what marks them dispatchable.
_SEED_SPECS: Dict[str, TTSEngineSpec] = dict(ENGINE_REGISTRY)


def _engine_id_to_catalog_id(engine_id: str) -> str:
    """Canonical registry-key → catalog-id map: 'f5_tts' → 'tts-f5-tts'."""
    return 'tts-' + engine_id.replace('_', '-')


def catalog_id_to_engine_id(catalog_id: str) -> str:
    """Inverse of `_engine_id_to_catalog_id`: 'tts-f5-tts' → 'f5_tts'.

    THE catalog-id → engine-name rule, public because Nunba converts the
    same ids (tts_engine.catalog_entry_backend, TTSLoader) and must not
    carry a second rule: a hand-rolled ``replace('tts-', '', 1)`` kept the
    dashes, so a multi-word id named one engine here and another there.

    Registry keys are underscore-canonical (they must match the names in
    LANG_ENGINE_PREFERENCE); catalog ids are dash-canonical.  Dropping the
    underscore restoration was the root cause of language_priority={} on
    every populate after the first (task #16).  Only a LEADING 'tts-' is
    a prefix.
    """
    raw = catalog_id[4:] if catalog_id.startswith('tts-') else catalog_id
    return raw.replace('-', '_')


# ═══════════════════════════════════════════════════════════════
# Language → Engine Preference Table
# ═══════════════════════════════════════════════════════════════

# Ordered by quality for each language — first available wins
LANG_ENGINE_PREFERENCE: Dict[str, List[str]] = {
    # English ladder (quality-then-speed):
    #   1. chatterbox_turbo — big GPU voice-clone, highest quality
    #   2. kokoro           — 82M neural, CPU-friendly, best non-GPU quality
    #   3. pocket_tts       — small cloneable fallback
    #   4. cosyvoice3       — big multilingual GPU, usable for EN
    #   5. piper            — bundled CPU fallback, always ships
    #   6. espeak           — absolute last-resort phoneme synth
    # luxtts dropped from default ladder (poor naturalness); still available
    # for explicit voice-clone requests via direct engine selection.
    # chatterbox_turbo wins on English quality; omnivoice sits above
    # kokoro/pocket/cosyvoice for cross-engine consistency when the
    # user also runs non-English traffic and we want to avoid swapping
    # engines on every language switch.
    # neutts_air slotted between omnivoice and melotts:
    #   - quality:  chatterbox_turbo=0.95 > omnivoice~0.93 > neutts=0.91 > kokoro=0.88
    #   - cpu RTF:  neutts <0.5 (acceptable on CPU for 8GB+ machines)
    #   - install:  pip neutts[all] (GGUF Q4 ~600MB), Apache 2.0
    # Behavior on missing package: wrapper returns clean {error: ...}
    # JSON; ladder traverses to next engine — verified against
    # tts/package_installer.py per-engine independent install
    # contract + tts_engine._synthesize_with_fallback ladder walk.
    # f5_tts (English + Chinese voice clone, 2.5 GB, quality 0.91) sits
    # right after xtts_v2 (0.92).  It was missing from this ladder while
    # listed for 'zh': on an 8 GB card with the LLM resident (3.2 GB free,
    # 2026-09-20) it is the only cloner whose budget fits, and the voiced
    # turn that day never considered it (owner: "f5 tts shd be started").
    'en': ['chatterbox_turbo', 'omnivoice', 'neutts_air', 'melotts', 'xtts_v2', 'f5_tts', 'kokoro', 'pocket_tts', 'cosyvoice3', 'mms_tts', 'piper', 'espeak'],
    # Indic languages — omnivoice replaces indic_parler as the primary
    # (parler kept as fallback for one release cycle).  OmniVoice has
    # 100-400 training hours per major Indic language vs parler's ~10,
    # and adds voice cloning which parler lacks entirely.  XTTS-v2
    # adds Hindi (only); MMS-TTS adds the rest as 1 GB-tier coverage.
    # dvitts_nano heads hi/mr/bn/pa/gu/or (owner 2026-12-03, "DviTTS-Nano on
    # CPU for speed"): realtime on the CPU, so a reply in those languages
    # never waits for GPU memory; it does not speak ta/te/kn/ml.
    'hi': ['dvitts_nano', 'omnivoice', 'indic_parler', 'xtts_v2', 'chatterbox_ml', 'cosyvoice3', 'mms_tts', 'espeak'],
    'ta': ['omnivoice', 'indic_parler', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'te': ['omnivoice', 'indic_parler', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'bn': ['dvitts_nano', 'omnivoice', 'indic_parler', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'gu': ['dvitts_nano', 'omnivoice', 'indic_parler', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'kn': ['omnivoice', 'indic_parler', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'ml': ['omnivoice', 'indic_parler', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'mr': ['dvitts_nano', 'omnivoice', 'indic_parler', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'or': ['dvitts_nano', 'omnivoice', 'indic_parler', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'pa': ['dvitts_nano', 'omnivoice', 'indic_parler', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'ur': ['omnivoice', 'indic_parler', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'as': ['omnivoice', 'indic_parler', 'chatterbox_ml', 'mms_tts', 'espeak'],
    # mms_tts is named only for a language in mms_tts_tool.ISO1_TO_ISO3
    # (checked 2026-11-28).  MMS has no model for ne, sa, si, sd, zh, ja,
    # it or cs, and none this tool can load for the extra codes at the
    # end of this table, so those ladders do not name it: a Japanese line
    # that picked it started its worker cold (15 s) and then failed.
    'ne': ['omnivoice', 'indic_parler', 'chatterbox_ml', 'espeak'],
    'sa': ['omnivoice', 'indic_parler', 'chatterbox_ml', 'espeak'],
    'si': ['omnivoice', 'chatterbox_ml', 'espeak'],  # Sinhala
    'sd': ['omnivoice', 'indic_parler', 'chatterbox_ml', 'espeak'],  # Sindhi — Indic Parler
    # CJK — omnivoice has 500k+ hours of CJK in training; promote over cosyvoice.
    # MeloTTS slots above the heavy Chatterbox-ML for the 1.5 GB tier.
    'zh': ['omnivoice', 'melotts', 'cosyvoice3', 'f5_tts', 'xtts_v2', 'chatterbox_ml', 'espeak'],
    'ja': ['omnivoice', 'melotts', 'cosyvoice3', 'xtts_v2', 'chatterbox_ml', 'espeak'],
    'ko': ['omnivoice', 'melotts', 'cosyvoice3', 'xtts_v2', 'chatterbox_ml', 'mms_tts', 'espeak'],
    # European — XTTS-v2 (2.5 GB, voice clone) and MeloTTS (1.5 GB)
    # slot above the 12 GB Chatterbox-ML so users on 4-8 GB GPUs get
    # quality TTS without the 14 GB allocation that pushes other
    # workers off the GPU.
    'de': ['omnivoice', 'xtts_v2', 'cosyvoice3', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'es': ['omnivoice', 'melotts', 'xtts_v2', 'cosyvoice3', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'fr': ['omnivoice', 'melotts', 'xtts_v2', 'cosyvoice3', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'it': ['omnivoice', 'xtts_v2', 'cosyvoice3', 'chatterbox_ml', 'espeak'],
    'ru': ['omnivoice', 'xtts_v2', 'cosyvoice3', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'pt': ['omnivoice', 'xtts_v2', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'ar': ['omnivoice', 'xtts_v2', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'nl': ['omnivoice', 'xtts_v2', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'pl': ['omnivoice', 'xtts_v2', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'sv': ['omnivoice', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'tr': ['omnivoice', 'xtts_v2', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'id': ['omnivoice', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'th': ['omnivoice', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'vi': ['omnivoice', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'cs': ['omnivoice', 'xtts_v2', 'chatterbox_ml', 'espeak'],
    # Newly-covered SUPPORTED_LANG_DICT entries — these had no
    # explicit ladder before and would have hit _DEFAULT_PREFERENCE
    # (omnivoice → chatterbox_ml → espeak), where chatterbox_ml needs
    # 14 GB.  MMS-TTS at 1 GB now provides the always-runnable fallback.
    'hu': ['omnivoice', 'xtts_v2', 'chatterbox_ml', 'mms_tts', 'espeak'],
    'el': ['omnivoice', 'mms_tts', 'chatterbox_ml', 'espeak'],
    'fi': ['omnivoice', 'mms_tts', 'espeak'],
    'ro': ['omnivoice', 'mms_tts', 'espeak'],
    'bg': ['omnivoice', 'mms_tts', 'espeak'],
    'uk': ['omnivoice', 'mms_tts', 'espeak'],
    'cy': ['omnivoice', 'mms_tts', 'espeak'],          # Welsh
    'is': ['omnivoice', 'mms_tts', 'espeak'],          # Icelandic
    'ms': ['omnivoice', 'mms_tts', 'espeak'],          # Malay
    'fa': ['omnivoice', 'mms_tts', 'espeak'],          # Persian (uroman)
    'he': ['omnivoice', 'mms_tts', 'espeak'],          # Hebrew (uroman)
    'sw': ['omnivoice', 'mms_tts', 'espeak'],          # Swahili
    'km': ['omnivoice', 'mms_tts', 'espeak'],          # Khmer (uroman)
    'lo': ['omnivoice', 'mms_tts', 'espeak'],          # Lao (uroman)
    'my': ['omnivoice', 'mms_tts', 'espeak'],          # Burmese (uroman)
    # Additional Indic codes that exist in SUPPORTED_LANG_DICT but
    # weren't in the language preference table previously — these
    # ride Indic Parler's 22-language coverage.  None of them is in
    # mms_tts_tool.ISO1_TO_ISO3, so the tool answers "no mapped
    # checkpoint" for each; checked 2026-11-28, MMS has no model for
    # brx, doi, kok, mni, sat, kas or srp (401).  It has mai and lav
    # (307), and the table maps both.
    'brx': ['omnivoice', 'indic_parler', 'espeak'],   # Bodo
    'doi': ['omnivoice', 'indic_parler', 'espeak'],   # Dogri
    'kok': ['omnivoice', 'indic_parler', 'espeak'],   # Konkani
    'mai': ['omnivoice', 'indic_parler', 'mms_tts', 'espeak'],   # Maithili
    'mni': ['omnivoice', 'indic_parler', 'espeak'],   # Manipuri
    'sat': ['omnivoice', 'indic_parler', 'espeak'],   # Santali
    'ks':  ['omnivoice', 'espeak'],                    # Kashmiri
    # Misc that were previously routed via _DEFAULT_PREFERENCE only.
    'lv': ['omnivoice', 'mms_tts', 'espeak'],          # Latvian
    'sr': ['omnivoice', 'chatterbox_ml', 'espeak'],   # Serbian
    'zh-cn': ['omnivoice', 'melotts', 'cosyvoice3', 'f5_tts', 'xtts_v2', 'chatterbox_ml', 'espeak'],
}

# Fallback for unlisted languages — omnivoice covers 646 + mms_tts covers
# 1100+, so this is reached only when both are uninstalled / can't fit.
# chatterbox_ml is the heaviest local clone, espeak is the absolute floor.
_DEFAULT_PREFERENCE = ['omnivoice', 'mms_tts', 'chatterbox_ml', 'espeak']


# ═══════════════════════════════════════════════════════════════
# Route result
# ═══════════════════════════════════════════════════════════════

class TTSLocation(Enum):
    LOCAL = "local"
    HIVE_PEER = "hive_peer"
    CLOUD = "cloud"


@dataclass
class TTSCandidate:
    """A scored TTS engine candidate."""
    engine: TTSEngineSpec
    location: TTSLocation
    device: str                 # 'gpu', 'cpu', 'cloud'
    estimated_latency_ms: int
    quality_score: float
    peer_address: Optional[str] = None  # if location == HIVE_PEER
    warnings: List[str] = field(default_factory=list)


def _audit_speech(text, result, candidate, lang, voice, source) -> None:
    """One audit-trail line per spoken reply (owner 2026-11-20,
    security.audit_trail): the words as spoken, the engine and voice, and a
    pointer to the WAV that the trail's writer hashes.  Queued only."""
    try:
        from security.audit_trail import current_request_id, record
        record('speech_out', direction='out', text=text,
               ref=result.get('path') or None, hash_ref=bool(result.get('path')),
               mime='audio/wav', model=candidate.engine.engine_id,
               request_id=current_request_id(), language=lang,
               voice=result.get('voice', voice or 'default'), source=source,
               seconds=result.get('duration'))
    except Exception:
        logger.warning('a spoken reply was not put on the audit trail', exc_info=True)


@dataclass
class TTSResult:
    """Result of a TTS synthesis."""
    path: str
    duration: float
    engine_id: str
    device: str
    location: str
    latency_ms: float
    sample_rate: int
    voice: str
    quality_score: float
    warnings: List[str] = field(default_factory=list)
    error: Optional[str] = None
    #: running_only found no engine loaded: the engine being brought up for later calls, or the
    #: ladder's head when none is started now (``error`` says which and why).
    warming: str = ''

    def to_dict(self) -> Dict[str, Any]:
        d = {
            'path': self.path,
            'duration': self.duration,
            'engine': self.engine_id,
            'device': self.device,
            'location': self.location,
            'latency_ms': self.latency_ms,
            'sample_rate': self.sample_rate,
            'voice': self.voice,
            'quality_score': self.quality_score,
        }
        if self.warnings:
            d['warnings'] = self.warnings
        if self.error:
            d['error'] = self.error
        if self.warming:
            d['warming'] = self.warming
        return d


def engine_running(spec: 'TTSEngineSpec') -> bool:
    """Whether ``spec``'s engine is loaded and serving now.  Asks only: nothing
    is started or imported, and a tool module not yet imported has nothing
    running.

    Read from the engine's own registry entry, as Nunba's subprocess backend
    resolves it: a subprocess engine is up when its ToolWorker
    (``tool_module``.``tool_worker_attr``) is alive and READY; an in-process
    engine (no worker) answers through its tool module's ``is_loaded()``.
    The code-shipped entry is the one read (_SEED_SPECS), as for dispatch."""
    seed = _SEED_SPECS.get(spec.engine_id, spec)
    mod = sys.modules.get(seed.tool_module) if seed.tool_module else None
    if mod is None:
        return False
    try:
        if seed.tool_worker_attr:
            worker = getattr(mod, seed.tool_worker_attr, None)
            return bool(worker is not None and worker.is_alive())
        probe = getattr(mod, 'is_loaded', None)
        return bool(probe()) if callable(probe) else False
    except Exception:
        return False


#: A short voiced result is remembered: the phrases a conversation repeats (a
#: greeting, praise, "try again", a word to say back) are heard again at once,
#: with no engine -- also by a realtime caller while no cloner is loaded.
VOICED_MEMO_MAX_CHARS = 160
VOICED_MEMO_ENTRIES = 64
#: Remembered files are never deleted here: the folder (tts_memo/output) is on
#: core.spoken_media's prune list, the ONE deleter, which keeps it within its share
#: of the disk oldest first (review rv_tts: a sweep here was a second deleter with
#: a second rule).  Each hand-out refreshes a file's time, so a file in use is the
#: last it removes, and one it removed is spoken again (_remembered).
_voiced_memo: 'OrderedDict[tuple, TTSResult]' = OrderedDict()
_voiced_memo_lock = threading.Lock()
_voiced_memo_dir: Dict[str, str] = {}

#: running_only brings an engine up off the caller's path: one at a time, each
#: engine with a stamp of its own.  An engine that did not come up (it failed to
#: start, or answered without staying up) is not tried again for this long; one
#: that came up may be brought up again WARM_UP_FLOOR_S after, once it stops
#: (idle, evicted) -- not this long after (review rv_b6 F2) and not on every
#: reply (review rv_tts R3).  The walk skips engines still throttled, so a head
#: that can never start never holds back the engine below it (review rv_tts R4).
WARM_UP_EVERY_S = 600.0
WARM_UP_FLOOR_S = 60.0
_warm_up_lock = threading.Lock()
_warmed_at: Dict[str, float] = {}


def _warming_text(head: str, started: Optional[str], why: str) -> str:
    """What a running_only miss says about the warm-up (review rv_tts N4, N6)."""
    if started:
        return f'{head}; {started} is being brought up'
    if why == 'busy':
        return f'{head}; none is started now (another warm-up is running)'
    return f'{head}; none is started now (each was tried a moment ago)'


def _voiced_memo_key(text: str, lang: str, voice: Optional[str]) -> Optional[tuple]:
    """(text, language, the recording's exact version) for a short reply in a
    recorded voice; None for anything else (a saved voice name has no version
    to check, so it is never remembered)."""
    if not voice or len(text) > VOICED_MEMO_MAX_CHARS:
        return None
    try:
        st = os.stat(voice)
    except (OSError, TypeError, ValueError):
        return None
    return (text, (lang or '')[:2].lower(), os.path.abspath(voice), st.st_mtime_ns, st.st_size)


def _memo_dir() -> str:
    """Where remembered audio lives: beside the engines' own output folders
    (model_storage.get_base_dir(), the one models-root resolver, <name>/output),
    which Nunba's /tts/audio serves and core.spoken_media prunes.  Nothing is
    cleared here: another process on this node shares the folder and a file it
    handed out may still be served (review rv_b6 F1); the old first use deleted
    every *.wav."""
    path = _voiced_memo_dir.get('path')
    if path is None:
        from integrations.service_tools.model_storage import get_base_dir
        path = os.path.join(str(get_base_dir()), 'tts_memo', 'output')
        os.makedirs(path, exist_ok=True)
        _voiced_memo_dir['path'] = path
    return path


def _remembered(key: Optional[tuple], output_path: Optional[str] = None) -> Optional['TTSResult']:
    """The remembered result for ``key``: the remembered file itself, or a
    copy at ``output_path`` when the caller names one.  One file per
    remembered reply, never a copy per call (review rv_b6 F1: 101 files after
    100 repeats).  Every caller only reads, plays or serves what it is given
    -- hart_intelligence_entry._speak_in_voice (Nunba's /tts/audio,
    add_live_avatar), /api/voice/speak and the model bus hand the path on --
    so the file is shared; one a caller deleted is spoken again.  Handing it
    out refreshes its time, so a file in use is never stale."""
    if key is None:
        return None
    with _voiced_memo_lock:
        hit = _voiced_memo.get(key)
        if hit is None:
            return None
        if not os.path.isfile(hit.path):
            _voiced_memo.pop(key, None)
            return None
        _voiced_memo.move_to_end(key)
    if output_path:
        try:
            shutil.copyfile(hit.path, output_path)
        except OSError:
            return None
        dest = output_path
    else:
        dest = hit.path
        try:
            os.utime(dest)
        except FileNotFoundError:  # cleared a moment ago: spoken again
            with _voiced_memo_lock:
                _voiced_memo.pop(key, None)
            return None
        except OSError as e:
            logger.debug("remembered reply's time not refreshed (only freshness lost): %s", e)
    return _dc_replace(hit, path=dest, latency_ms=0.0,
                       warnings=list(hit.warnings) + ['remembered'])


def _remember(key: Optional[tuple], result: 'TTSResult') -> None:
    """Keep a private copy of a voiced result (the caller's file may be
    overwritten by its next call); the oldest entry goes first.  A dropped
    entry's file may have been handed out and still be playing, so it is left
    to core.spoken_media's pruner, the folder's one deleter."""
    if key is None or not result.path or not os.path.isfile(result.path):
        return
    try:
        own = os.path.join(_memo_dir(), f'{uuid.uuid4().hex}.wav')
        shutil.copyfile(result.path, own)
    except OSError:
        return
    with _voiced_memo_lock:
        _voiced_memo.pop(key, None)
        _voiced_memo[key] = _dc_replace(result, path=own)
        while len(_voiced_memo) > VOICED_MEMO_ENTRIES:
            _voiced_memo.popitem(last=False)


# ═══════════════════════════════════════════════════════════════
# Language Detection
# ═══════════════════════════════════════════════════════════════

def detect_language(text: str) -> str:
    """Detect language of text. Returns ISO 639-1 code (e.g. 'en', 'hi').

    Uses langdetect if available, falls back to heuristics.
    """
    if not text or not text.strip():
        return 'en'
    try:
        from langdetect import detect
        return detect(text)
    except ImportError:
        pass
    except Exception:
        pass

    # Heuristic fallback: check Unicode script ranges
    sample = text[:500]
    devanagari = sum(1 for c in sample if '\u0900' <= c <= '\u097F')
    cjk = sum(1 for c in sample if '\u4E00' <= c <= '\u9FFF')
    hangul = sum(1 for c in sample if '\uAC00' <= c <= '\uD7AF')
    katakana = sum(1 for c in sample if '\u30A0' <= c <= '\u30FF')
    hiragana = sum(1 for c in sample if '\u3040' <= c <= '\u309F')
    tamil = sum(1 for c in sample if '\u0B80' <= c <= '\u0BFF')
    telugu = sum(1 for c in sample if '\u0C00' <= c <= '\u0C7F')
    arabic = sum(1 for c in sample if '\u0600' <= c <= '\u06FF')
    cyrillic = sum(1 for c in sample if '\u0400' <= c <= '\u04FF')
    bengali = sum(1 for c in sample if '\u0980' <= c <= '\u09FF')
    # Gurmukhi (Punjabi): without it Punjabi text read as 'en' and was
    # spoken by an English voice, though 'pa' has its own engine ladder.
    gurmukhi = sum(1 for c in sample if '\u0A00' <= c <= '\u0A7F')
    gujarati = sum(1 for c in sample if '\u0A80' <= c <= '\u0AFF')
    kannada = sum(1 for c in sample if '\u0C80' <= c <= '\u0CFF')
    malayalam = sum(1 for c in sample if '\u0D00' <= c <= '\u0D7F')

    threshold = max(3, len(sample) * 0.1)
    if devanagari > threshold:
        return 'hi'
    if tamil > threshold:
        return 'ta'
    if telugu > threshold:
        return 'te'
    if bengali > threshold:
        return 'bn'
    if gurmukhi > threshold:
        return 'pa'
    if gujarati > threshold:
        return 'gu'
    if kannada > threshold:
        return 'kn'
    if malayalam > threshold:
        return 'ml'
    if cjk > threshold:
        return 'zh'
    if hangul > threshold:
        return 'ko'
    if (katakana + hiragana) > threshold:
        return 'ja'
    if arabic > threshold:
        return 'ar'
    if cyrillic > threshold:
        return 'ru'
    return 'en'


# ═══════════════════════════════════════════════════════════════
# Engine Availability Detection
# ═══════════════════════════════════════════════════════════════

# Cache for engine availability (avoid repeated import checks)
_engine_available_cache: Dict[str, Tuple[bool, float]] = {}
_CACHE_TTL = 60.0  # seconds


def _package_importable(package: str,
                        search_path: Optional[List[str]] = None) -> bool:
    """Whether ``package`` resolves as a top-level import.

    ``search_path`` restricts the search to those directories, which is how
    a venv-quarantined engine is looked for in ITS venv rather than in this
    interpreter.  Nothing is imported: only the finder runs, so a heavyweight
    engine is never loaded to answer a routing question.

    An ``pip install -e`` editable install writes a ``.pth`` that only the
    ``site`` module processes at interpreter start, so it is invisible to a
    ``search_path`` lookup.  No engine installs that way into a venv today
    (the git_clone engine resolves through this interpreter, where ``site``
    has already run); an engine that starts to would need its own probe.
    """
    if not package:
        return False
    try:
        if search_path is None:
            return importlib.util.find_spec(package) is not None
        return importlib.machinery.PathFinder.find_spec(
            package, search_path) is not None
    except (ImportError, ValueError, AttributeError, OSError) as e:
        logger.debug("%s not resolvable in %s: %s", package,
                     search_path or 'this interpreter', e)
        return False


def _symbol_resolves(package: str, symbol: str) -> bool:
    """Whether ``symbol`` can be reached on ``package``.

    Unlike ``_package_importable`` this DOES import, because that is the
    point: a shared package can be installed and still be unusable, and the
    only way to find out is to touch the attribute the engine needs.
    """
    try:
        module = importlib.import_module(package)
        getattr(module, symbol)
        return True
    except Exception as e:
        logger.debug("%s.%s does not resolve: %s", package, symbol, e)
        return False


def _bundled_engine_present(engine_id: str) -> bool:
    """Whether an engine that ships with the host is on THIS node.

    'Bundled' is a promise the shipped OS keeps and a desktop may not, so it
    is measured rather than assumed.
    """
    if engine_id == 'espeak':
        return (shutil.which('espeak-ng') is not None
                or shutil.which('espeak') is not None)
    # piper is synthesised in-process by the Nunba host and this router has
    # no dispatch branch for it, so HARTOS never offers it: claiming it would
    # put a candidate on the ladder that `_execute` answers with
    # 'Unknown engine'.
    return False


def _cloud_engine_configured(engine_id: str) -> bool:
    """Whether a cloud engine has somewhere to send a request.  A cloud
    engine is configured, never installed; there is nothing on disk."""
    if engine_id == 'makeittalk':
        return bool(os.environ.get('MAKEITTALK_API_URL'))
    return False


def _is_engine_installed(engine_id: str) -> bool:
    """Whether this node can actually run ``engine_id`` right now.

    Answered from the spec the engine already carries -- ``install_target``
    says WHERE it lives, ``required_package`` says WHAT has to be there --
    so adding an engine means declaring it once, not writing a branch here.

    Until 2026-09-21 this was a per-engine if/elif, and several of its
    branches imported the HARTOS wrapper (``integrations.service_tools.
    pocket_tts_tool``) instead of the engine.  Those modules are HARTOS
    source: they always import, so the engine always read installed.
    Measured that day on the owner's desktop with no `pocket_tts` package
    and no espeak binary, the English ladder offered exactly pocket_tts and
    espeak, tried both, and returned 'All TTS engines failed' in 0.1 s --
    while `clone_engines_not_installed` skipped pocket_tts as installed, so
    the on-demand setup card for the one engine that fits this machine was
    never filed.

    TODO REFACTOR: move to model_catalog as ModelEntry.is_installed() —
    a model that isn't pip-importable shouldn't be selectable by any caller.
    """
    now = time.time()
    cached = _engine_available_cache.get(engine_id)
    if cached and (now - cached[1]) < _CACHE_TTL:
        return cached[0]

    spec = ENGINE_REGISTRY.get(engine_id)
    if spec is None:
        _engine_available_cache[engine_id] = (False, now)
        return False

    target = getattr(spec, 'install_target', 'main')
    try:
        if target == 'cloud':
            available = _cloud_engine_configured(engine_id)
        elif target == 'bundled':
            available = _bundled_engine_present(engine_id)
        elif not spec.required_package:
            # An engine that names nothing to look for cannot be found, and
            # saying yes here is the wrapper-import lie this function was
            # rewritten to remove.  Foreign catalog entries land here.
            logger.debug(
                "%s names no required_package, so this node cannot tell "
                "whether it is installed; treating it as absent", engine_id)
            available = False
        elif target == 'venv':
            # The worker runs from its own venv, so the engine is looked for
            # THERE, through the same resolver the spawn and the installer
            # share (core.venv_paths).  The venv existing only proves a
            # directory: a failed install leaves one behind, and the turn
            # then pays a worker startup to die at import.
            from core.venv_paths import (
                venv_python_if_exists, venv_site_packages,
            )
            if venv_python_if_exists(engine_id) is None:
                available = False
            else:
                available = _package_importable(
                    spec.required_package, [venv_site_packages(engine_id)])
        else:
            # 'main' and 'git_clone' both resolve in this interpreter.
            available = _package_importable(spec.required_package)
            if available and spec.required_symbol:
                available = _symbol_resolves(
                    spec.required_package, spec.required_symbol)
    except Exception as e:
        logger.warning(
            "%s: cannot tell whether it is installed (%s); treating the "
            "engine as absent", engine_id, e)
        available = False

    _engine_available_cache[engine_id] = (available, now)
    return available


def _get_gpu_info() -> Dict[str, Any]:
    """Get GPU info from VRAMManager (cached singleton)."""
    try:
        from integrations.service_tools.vram_manager import get_vram_manager
        mgr = get_vram_manager()
        return mgr.detect_gpu()
    except (ImportError, Exception):
        return {'cuda_available': False, 'total_gb': 0, 'free_gb': 0}


def clone_engines_not_installed(language: Optional[str] = None) -> List[str]:
    """The cloning engines this node could run for ``language`` but has not
    installed, in ladder order.

    A different question from ``select_engines``, which answers "what can I
    use right now".  This one answers "what would have to be set up before a
    voice can be cloned here", so an on-demand setup offer
    (integrations.agent_engine.capability_setup) can name the engine that
    will actually work on this machine instead of the first one in the list.

    It applies exactly the gates installing cannot change -- the language
    ladder, ``voice_clone``, and, for a GPU-only engine, whether its budget
    fits this card right now -- and no others.  So the list never offers a
    12 GB engine to an 8 GB machine that is already holding an LLM, and a
    cloud engine, which is not a local setup, is never in it.

    Measured 2026-09-20 on the owner's desktop: no cloning engine was
    installed, every one of them was skipped, and each voiced turn fell to
    the default voice without saying why.
    """
    lang = (language or 'en')[:2].lower()
    has_gpu = _get_gpu_info().get('cuda_available', False)
    missing: List[str] = []
    for engine_id in LANG_ENGINE_PREFERENCE.get(lang, _DEFAULT_PREFERENCE):
        spec = ENGINE_REGISTRY.get(engine_id)
        if spec is None or not spec.voice_clone:
            continue
        if spec.device == TTSDevice.CLOUD:
            continue
        if _is_engine_installed(engine_id):
            continue
        if spec.device == TTSDevice.GPU_ONLY and not (
                has_gpu and _can_fit_on_gpu(engine_id)):
            continue
        if engine_id not in missing:
            missing.append(engine_id)
    return missing


def _can_fit_on_gpu(engine_id: str) -> bool:  # TODO REFACTOR: remove — duplicates catalog.matches_compute()
    """Check if this engine's model fits in available VRAM."""
    spec = ENGINE_REGISTRY.get(engine_id)
    if not spec or not spec.vram_key:
        return False
    try:
        from integrations.service_tools.vram_manager import get_vram_manager
        return get_vram_manager().can_fit(spec.vram_key)
    except (ImportError, Exception):
        return False


def gpu_preferred_device(engine_id: str) -> str:
    """The torch device a GPU_PREFERRED engine's worker loads on: 'cuda' when
    torch sees a GPU with room for it (_can_fit_on_gpu, this router's own
    rule), else 'cpu'.  The workers took CUDA whenever a GPU was visible, so
    on a GPU the local LLMs had filled (1 GB of 8 free on the owner's desktop,
    14 Nov 2026) an engine this registry says runs on the CPU loaded onto the
    full GPU instead (review of Nunba f885318e)."""
    try:
        import torch
        has_cuda = bool(torch.cuda.is_available())
    except Exception:
        has_cuda = False
    return 'cuda' if has_cuda and _can_fit_on_gpu(engine_id) else 'cpu'


def _get_compute_policy() -> Dict[str, Any]:
    """Get user's compute policy (local_only / local_preferred / any)."""
    try:
        from integrations.agent_engine.compute_config import get_compute_policy
        return get_compute_policy()
    except (ImportError, Exception):
        return {'compute_policy': 'local_preferred'}


# ═══════════════════════════════════════════════════════════════
# Hive Peer TTS Offload
# ═══════════════════════════════════════════════════════════════

def _find_hive_peer_for_tts(language: str) -> Optional[Dict[str, Any]]:
    # TODO REFACTOR: move to orchestrator as find_peer_for(model_type, language) —
    # hive peer offloading applies to all model types (STT, VLM, LLM), not just TTS.
    """Find a hive peer with GPU that can serve TTS for this language.

    Returns peer info dict or None.
    """
    try:
        from integrations.agent_engine.compute_mesh_service import get_compute_mesh
        mesh = get_compute_mesh()
        if not mesh or not mesh.peers:
            return None

        for peer in mesh.peers.values():
            if not peer.available_compute or peer.available_compute < 0.1:
                continue
            # Peer has GPU and capacity
            caps = peer.capabilities or {}
            if caps.get('gpu'):
                return {
                    'peer_id': peer.peer_id,
                    'address': peer.address,
                    'latency_ms': peer.latency_ms or 500,
                    'gpu': caps.get('gpu', 'unknown'),
                }
        return None
    except (ImportError, Exception):
        return None


def _offload_tts_to_peer(peer: Dict, text: str, language: str,
                         voice: Optional[str] = None) -> Optional[Dict]:
    """Offload TTS synthesis to a hive peer via compute mesh (DRY — reuses mesh service)."""
    try:
        from integrations.agent_engine.compute_mesh_service import get_compute_mesh
        mesh = get_compute_mesh()
        if not mesh:
            return None
        result = mesh.offload_to_best_peer(
            model_type='tts',
            prompt=text,
            options={'language': language, 'voice': voice or 'default'},
        )
        if result and 'error' not in result:
            return result
    except (ImportError, Exception) as e:
        logger.debug("Hive TTS offload failed: %s", e)
    return None


# ═══════════════════════════════════════════════════════════════
# TTSRouter — the brain
# ═══════════════════════════════════════════════════════════════

class TTSRouter:
    """Smart TTS engine selector and dispatcher.

    Considers language, hardware, compute policy, latency, and hive peers
    to select the best engine for each synthesis request.
    """

    def select_engines(  # TODO REFACTOR: remove — catalog.select_best() is the single selector.
        # Language preferences feed into catalog via populate_tts_catalog()'s language_priority.
        # Move _is_engine_installed() to catalog, _find_hive_peer to orchestrator.
        self,
        text: str,
        language: Optional[str] = None,
        voice: Optional[str] = None,
        urgency: str = 'normal',
        require_clone: bool = False,
    ) -> List[TTSCandidate]:
        """Select and rank TTS engines for the given request.

        Args:
            text: Text to synthesize
            language: ISO 639-1 code (auto-detected if None)
            voice: Voice reference (triggers clone-capable filter)
            urgency: 'instant' (fastest), 'normal', 'quality' (best quality),
                'live' (best quality among engines on this node, a hive
                peer only when none here can speak)
            require_clone: Only return engines with voice cloning

        Returns:
            Ranked list of TTSCandidate (best first).  EMPTY when this node
            has nothing that can serve the language -- the caller offers to
            set an engine up rather than being handed a candidate that is
            known to be absent.
        """
        # Step 1: Detect language
        lang = language or detect_language(text)
        lang = lang[:2].lower()  # normalize to 2-char code

        # Step 2: Get preferred engines for this language
        preferred = LANG_ENGINE_PREFERENCE.get(lang, _DEFAULT_PREFERENCE)

        # Step 3: Gather constraints
        gpu_info = _get_gpu_info()
        has_gpu = gpu_info.get('cuda_available', False)
        policy = _get_compute_policy()
        compute_mode = policy.get('compute_policy', 'local_preferred')

        # Step 4: Score each candidate
        candidates: List[TTSCandidate] = []
        seen = set()

        for engine_id in preferred:
            if engine_id in seen:
                continue
            seen.add(engine_id)

            spec = ENGINE_REGISTRY.get(engine_id)
            if not spec:
                continue

            # Voice cloning filter
            if require_clone and not spec.voice_clone:
                continue

            warnings: List[str] = []

            # --- LOCAL availability ---
            if spec.device == TTSDevice.CLOUD:
                # Cloud engines: skip if local_only
                if compute_mode == 'local_only':
                    continue
                if _is_engine_installed(engine_id):
                    candidates.append(TTSCandidate(
                        engine=spec,
                        location=TTSLocation.CLOUD,
                        device='cloud',
                        estimated_latency_ms=spec.latency_cloud_ms,
                        quality_score=spec.quality,
                    ))
                continue

            if spec.device == TTSDevice.GPU_ONLY:
                if has_gpu and _can_fit_on_gpu(engine_id):
                    if _is_engine_installed(engine_id):
                        candidates.append(TTSCandidate(
                            engine=spec,
                            location=TTSLocation.LOCAL,
                            device='gpu',
                            estimated_latency_ms=spec.latency_gpu_ms,
                            quality_score=spec.quality,
                        ))
                        continue

                # GPU engine not available locally — try hive peer
                if compute_mode != 'local_only':
                    peer = _find_hive_peer_for_tts(lang)
                    if peer:
                        candidates.append(TTSCandidate(
                            engine=spec,
                            location=TTSLocation.HIVE_PEER,
                            device='gpu',
                            estimated_latency_ms=spec.latency_gpu_ms + peer['latency_ms'],
                            quality_score=spec.quality * 0.95,  # slight penalty for network
                            peer_address=peer['address'],
                            warnings=[f"Offloaded to hive peer {peer['peer_id']}"],
                        ))
                continue

            if spec.device == TTSDevice.GPU_PREFERRED:
                if not _is_engine_installed(engine_id):
                    continue
                if has_gpu and _can_fit_on_gpu(engine_id):
                    candidates.append(TTSCandidate(
                        engine=spec,
                        location=TTSLocation.LOCAL,
                        device='gpu',
                        estimated_latency_ms=spec.latency_gpu_ms,
                        quality_score=spec.quality,
                    ))
                else:
                    # CPU fallback
                    candidates.append(TTSCandidate(
                        engine=spec,
                        location=TTSLocation.LOCAL,
                        device='cpu',
                        estimated_latency_ms=spec.latency_cpu_ms,
                        quality_score=spec.quality * 0.9,  # CPU quality slightly lower
                        warnings=['Running on CPU (slower, install GPU for better perf)'],
                    ))
                continue

            if spec.device == TTSDevice.CPU_ONLY:
                if _is_engine_installed(engine_id):
                    candidates.append(TTSCandidate(
                        engine=spec,
                        location=TTSLocation.LOCAL,
                        device='cpu',
                        estimated_latency_ms=spec.latency_cpu_ms,
                        quality_score=spec.quality,
                    ))
                continue

        # Step 5: espeak is the ultimate fallback WHERE IT EXISTS.  It is
        # bundled on the shipped OS, so the rung is nearly always there; a
        # desktop without the binary is the exception, and appending it
        # anyway put a candidate on the ladder the router had just been told
        # was missing.  Measured 2026-09-21: selection returned espeak plus
        # one other absent engine, tried both, and answered 'All TTS engines
        # failed' in 0.1 s.  An empty list is the honest answer, and it is
        # what lets the caller offer to set an engine up.
        if (not any(c.engine.engine_id == 'espeak' for c in candidates)
                and _is_engine_installed('espeak')):
            espeak_spec = ENGINE_REGISTRY['espeak']
            candidates.append(TTSCandidate(
                engine=espeak_spec,
                location=TTSLocation.LOCAL,
                device='cpu',
                estimated_latency_ms=10,
                quality_score=espeak_spec.quality,
                warnings=['Fallback: no neural TTS available for this language'],
            ))

        if not candidates:
            logger.warning(
                "no TTS engine on this node can serve %r: nothing in its "
                "ladder is installed and espeak is not present either", lang)
            return candidates

        # Step 6: Sort by urgency-weighted score
        if urgency == 'instant':
            # Minimize latency — instant response
            candidates.sort(key=lambda c: (c.estimated_latency_ms, -c.quality_score))
        elif urgency == 'quality':
            # Maximize quality — don't care about latency
            candidates.sort(key=lambda c: (-c.quality_score, c.estimated_latency_ms))
        elif urgency == 'live':
            # A person on the line hears this node's best voice.  Ranked by
            # latency, espeak (quality 0.4, 10 ms) spoke every call where it
            # is installed; here it is the last engine this node has.  The
            # words stay on this node unless nothing here can speak them: a
            # hive peer, ranked by quality, would win over every CPU engine.
            candidates.sort(key=lambda c: (c.location != TTSLocation.LOCAL,
                                           -c.quality_score,
                                           c.estimated_latency_ms))
        else:
            # Balance: quality * 0.6 + inverse_latency * 0.4
            max_latency = max(c.estimated_latency_ms for c in candidates) or 1
            candidates.sort(key=lambda c: -(
                c.quality_score * 0.6 +
                (1 - c.estimated_latency_ms / max_latency) * 0.4
            ))

        return candidates

    def synthesize(
        self,
        text: str,
        language: Optional[str] = None,
        voice: Optional[str] = None,
        output_path: Optional[str] = None,
        source: Optional[str] = None,
        urgency: str = 'normal',
        engine_override: Optional[str] = None,
        running_only: bool = False,
    ) -> TTSResult:
        """Synthesize text using the best available TTS engine.

        Tries engines in ranked order until one succeeds.

        ``running_only``: someone is waiting on this call (a realtime reply,
        a blocking action).  Only engines already loaded and serving speak
        (engine_running); none is started for it.  With none loaded, the best
        engine for the request not throttled is brought up off the caller's
        path (one at a time; a failed engine waits WARM_UP_EVERY_S, one that
        came up WARM_UP_FLOOR_S) and the result names it in ``warming``, so
        the caller speaks another way now and this engine serves the calls
        after it (owner 2026-11-26).  A short reply already
        spoken in the recorded voice is answered from memory either way.

        Args:
            text: Text to synthesize
            language: ISO 639-1 code (auto-detected if None)
            voice: Voice reference for cloning (path or saved name)
            output_path: Where to write WAV (auto-generated if None)
            source: Context hint (e.g. 'chat_response', 'greeting') —
                    auto-maps to urgency via SOURCE_URGENCY
            urgency: 'instant' | 'normal' | 'quality' | 'live' (used if
                     source not set)
            engine_override: Force a specific engine (bypasses selection)

        Returns:
            TTSResult with synthesis details
        """
        # Auto-infer urgency from source hint
        if source:
            urgency = SOURCE_URGENCY.get(source, urgency)
        if not text or not text.strip():
            return TTSResult(
                path='', duration=0, engine_id='none', device='none',
                location='none', latency_ms=0, sample_rate=0, voice='',
                quality_score=0, error='Text is required',
            )

        lang = language or detect_language(text)

        # Normalize numbers, currency, URLs, units to spoken form BEFORE
        # engine selection — every TTS engine benefits (single converging
        # path).  Latency-sensitive urgencies skip the LLM fallback but keep
        # the fast rule pass (llm_rewrite_allowed).
        try:
            from integrations.channels.media.tts_text_normalizer import (
                language_marked_on_every_word, normalize_for_tts,
                words_without_media_tags,
            )
            # One engine says this whole text with one voice, and no
            # segmenter is behind this router.  A reply marked whole as
            # another language ('<lang es>Hola</lang>') is spoken in that
            # language (speech design review 1, MUST 6), by its base code:
            # select_engines keys its ladders on the base code only.  A
            # reply marked in parts is still said in ``lang``, its marks
            # taken out below.
            lang = language_marked_on_every_word(text) or lang
            # No engine behind this router sings (Nunba's segmenter does):
            # a sung part's words are spoken here, and a <music> part goes
            # (owner 28 Nov 2026: a sung part is never dropped or read out).
            text = normalize_for_tts(
                words_without_media_tags(text), lang,
                use_llm=llm_rewrite_allowed(urgency), source=source,
            )
        except Exception as _e:  # never let normalization block synthesis
            logger.debug(f'tts normalization skipped: {_e}')

        # Nothing SPEAKABLE left -> skip before engine selection.  Same
        # converging-path rationale as normalization above: punctuation-only
        # fragments ('.', '-', '...', a lone emoji) arrive from sentence
        # splitting, and every engine answers them with zero audio.  Piper
        # raised on it and its caller then logged "No synthesis method
        # available", which read as a DEAD ENGINE and sent several debugging
        # sessions after an install that was never broken (2026-08-10 17:09:37).
        #
        # Placed AFTER normalize_for_tts on purpose: normalization CREATES
        # speakable content ('%' -> 'percent', '$5' -> 'five dollars'), so
        # checking earlier would reject text that was about to become sayable.
        #
        # Placed BEFORE engine selection on purpose: otherwise the ladder picks
        # an engine and can reserve VRAM for a GPU backend just to discover
        # there is nothing to say.
        #
        # Content-based, NOT length-based — a 1-char '5' is speakable.
        # isalnum() is unicode-aware, so CJK / Indic / Cyrillic pass unharmed.
        from integrations.channels.media.tts_text_normalizer import (
            nothing_to_say,
        )
        if nothing_to_say(text):
            logger.debug('tts skipped - no speakable content in %r', text[:40])
            return TTSResult(
                path='', duration=0, engine_id='none', device='none',
                location='none', latency_ms=0, sample_rate=0, voice='',
                quality_score=0, error='No speakable content',
            )

        require_clone = voice is not None and voice not in ('default', '', None)

        # Heard before in this recording: the same words again, no engine
        # (a call that names its engine gets that engine).
        memo_key = _voiced_memo_key(text, lang, voice) if require_clone else None
        hit = None if engine_override else _remembered(memo_key, output_path)
        if hit is not None:
            spec = ENGINE_REGISTRY.get(hit.engine_id)
            if spec is not None:
                _audit_speech(text, {'path': hit.path, 'voice': hit.voice,
                                     'duration': hit.duration},
                              TTSCandidate(engine=spec, location=TTSLocation.LOCAL,
                                           device=hit.device, estimated_latency_ms=0,
                                           quality_score=hit.quality_score),
                              lang, voice, source)
            return hit

        # Engine override
        if engine_override and engine_override in ENGINE_REGISTRY:
            spec = ENGINE_REGISTRY[engine_override]
            candidates = [TTSCandidate(
                engine=spec,
                location=TTSLocation.LOCAL,
                device='gpu' if spec.device in (TTSDevice.GPU_ONLY, TTSDevice.GPU_PREFERRED) else 'cpu',
                estimated_latency_ms=spec.latency_gpu_ms or spec.latency_cpu_ms,
                quality_score=spec.quality,
            )]
        else:
            candidates = self.select_engines(
                text, lang, voice, urgency, require_clone,
            )

        if running_only:
            # This node's engines that can serve the request at all, best first.
            able = [c for c in candidates if c.location == TTSLocation.LOCAL
                    and (c.engine.voice_clone or not require_clone)]
            ready = [c for c in able if engine_running(c.engine)]
            if not ready and able:
                started, why = self._warm_up(able, text, lang, voice, memo_key)
                return TTSResult(
                    path='', duration=0, engine_id='none', device='none',
                    location='none', latency_ms=0, sample_rate=0, voice='',
                    quality_score=0, warming=started or able[0].engine.engine_id,
                    error=_warming_text('No engine is running for this request', started, why),
                )
            candidates = ready

        # Try each candidate in order
        all_warnings = []
        for candidate in candidates:
            t0 = time.time()
            try:
                result = self._execute(candidate, text, lang, voice, output_path)
                elapsed = (time.time() - t0) * 1000
                if result and not result.get('error'):
                    all_warnings.extend(candidate.warnings)
                    _audit_speech(text, result, candidate, lang, voice, source)
                    spoken = TTSResult(
                        path=result.get('path', ''),
                        duration=result.get('duration', 0),
                        engine_id=candidate.engine.engine_id,
                        device=candidate.device,
                        location=candidate.location.value,
                        latency_ms=round(elapsed, 1),
                        sample_rate=result.get('sample_rate', candidate.engine.sample_rate),
                        voice=result.get('voice', voice or 'default'),
                        quality_score=candidate.quality_score,
                        warnings=all_warnings,
                    )
                    if candidate.engine.voice_clone:
                        _remember(memo_key, spoken)
                    return spoken
                else:
                    err = result.get('error', 'unknown') if result else 'no result'
                    # What the engine's worker died of, when it says so
                    # (gpu_worker._start_cause): the reason itself reaches
                    # whoever asked for speech, beside the engine's answer.
                    cause = (result or {}).get('cause')
                    if cause and cause not in str(err):
                        err = f"{err} (cause: {cause})"
                    all_warnings.append(
                        f"{candidate.engine.engine_id} failed: {err}"
                    )
            except Exception as e:
                all_warnings.append(f"{candidate.engine.engine_id} error: {e}")
                logger.debug("TTS engine %s failed: %s", candidate.engine.engine_id, e)

        if running_only and candidates:
            # Every running engine failed -- one this router cannot run answers
            # 'Unknown engine' at once (a worker another caller started, review
            # rv_b6) -- so bring up one that is not running yet, as when none
            # was: otherwise "something runs" would block every warm-up.
            rest = [c for c in able if c not in candidates]
            if rest:
                started, why = self._warm_up(rest, text, lang, voice, memo_key)
                return TTSResult(
                    path='', duration=0, engine_id='none', device='none',
                    location='none', latency_ms=0, sample_rate=0, voice='',
                    quality_score=0, warnings=all_warnings,
                    warming=started or rest[0].engine.engine_id,
                    error=_warming_text('No running engine could speak this', started, why),
                )

        # Nothing served the turn.  Say WHICH of the two it was: no engine
        # is installed here (the owner can be offered one), or engines were
        # tried and failed (a defect in one of them).  'All TTS engines
        # failed' read as the second while it was usually the first.
        return TTSResult(
            path='', duration=0, engine_id='none', device='none',
            location='none', latency_ms=0, sample_rate=0, voice='',
            quality_score=0, warnings=all_warnings,
            error=('No TTS engine is installed for this language'
                   if not candidates else 'All TTS engines failed'),
        )

    def _warm_up(self, candidates: List[TTSCandidate], text: str, lang: str,
                 voice: Optional[str], memo_key: Optional[tuple]) -> Tuple[Optional[str], str]:
        """Bring an engine up on a thread of its own by speaking ``text`` once
        (an engine loads on its first call): the candidates in order, as the
        caller's own loop would try them, until one answers (one this router
        cannot run answers at once and the next is tried).  The result is not
        spoken to anyone, so it is not put on the audit trail, but a voiced one
        is remembered for the call that repeats it.  One warm-up at a time;
        each engine has a stamp of its own: one that did not come up is not
        tried again for WARM_UP_EVERY_S, one that came up may be WARM_UP_FLOOR_S
        later once it stops, and the walk skips engines still throttled (review
        rv_b6 F2, rv_tts R3, R4).  ``(engine tried first, 'started')``, or
        ``(None, 'throttled')`` when every engine was tried a moment ago, or
        ``(None, 'busy')`` when another warm-up is running."""
        now = time.time()
        walk = [c for c in candidates
                if now - _warmed_at.get(c.engine.engine_id, 0.0) >= WARM_UP_EVERY_S]
        if not walk:
            return None, 'throttled'
        if not _warm_up_lock.acquire(blocking=False):
            return None, 'busy'
        _warmed_at[walk[0].engine.engine_id] = now

        def _run():
            try:
                for candidate in walk:
                    engine_id = candidate.engine.engine_id
                    _warmed_at[engine_id] = time.time()  # an attempt: blocks it unless it comes up
                    try:
                        result = self._execute(candidate, text, lang, voice, None)
                    except Exception as e:
                        result = {'error': str(e)}
                    if result and not result.get('error') and result.get('path'):
                        if candidate.engine.voice_clone:
                            _remember(memo_key, TTSResult(
                                path=result['path'], duration=result.get('duration', 0),
                                engine_id=engine_id, device=candidate.device,
                                location=candidate.location.value, latency_ms=0,
                                sample_rate=result.get('sample_rate', candidate.engine.sample_rate),
                                voice=result.get('voice', voice or 'default'),
                                quality_score=candidate.quality_score))
                        if engine_running(candidate.engine):
                            # Up: once it stops (idle, evicted) a realtime
                            # reply may bring it up again after the floor.  An
                            # answer that left nothing running keeps the full
                            # stamp, or every reply would start another warm-up.
                            _warmed_at[engine_id] = time.time() - (WARM_UP_EVERY_S - WARM_UP_FLOOR_S)
                        logger.info('tts warm-up: %s is up', engine_id)
                        return
                    logger.info('tts warm-up: %s did not start: %s', engine_id,
                                (result or {}).get('error'))
            finally:
                _warm_up_lock.release()
        threading.Thread(target=_run, daemon=True, name='tts-warm-up').start()
        return walk[0].engine.engine_id, 'started'

    def _execute(
        self, candidate: TTSCandidate, text: str,
        language: str, voice: Optional[str], output_path: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """Execute TTS on a specific candidate engine."""

        # Hive peer offload
        if candidate.location == TTSLocation.HIVE_PEER:
            peer_info = {
                'address': candidate.peer_address,
                'peer_id': 'hive',
                'latency_ms': candidate.estimated_latency_ms,
            }
            result = _offload_tts_to_peer(peer_info, text, language, voice)
            return result

        # Cloud (MakeItTalk)
        if candidate.location == TTSLocation.CLOUD:
            return self._execute_makeittalk(text, voice)

        # Local engine
        engine_id = candidate.engine.engine_id
        spec = candidate.engine

        if engine_id == 'luxtts':
            return self._call_luxtts(text, voice, output_path, candidate.device)
        elif engine_id == 'pocket_tts':
            return self._call_pocket_tts(text, voice, output_path)
        elif engine_id == 'espeak':
            return self._call_espeak(text, language, output_path)
        elif engine_id == 'cosyvoice3':
            return self._call_gpu_engine(
                'integrations.service_tools.cosyvoice_tool',
                'cosyvoice_synthesize',
                text, language, voice, output_path,
            )
        elif engine_id == 'indic_parler':
            return self._call_gpu_engine(
                'integrations.service_tools.indic_parler_tool',
                'indic_parler_synthesize',
                text, language, voice, output_path,
            )
        elif engine_id == 'chatterbox_turbo':
            return self._call_gpu_engine(
                'integrations.service_tools.chatterbox_tool',
                'chatterbox_synthesize',
                text, language, voice, output_path,
            )
        elif engine_id == 'chatterbox_ml':
            return self._call_gpu_engine(
                'integrations.service_tools.chatterbox_tool',
                'chatterbox_ml_synthesize',
                text, language, voice, output_path,
            )
        elif engine_id == 'f5_tts':
            return self._call_gpu_engine(
                'integrations.service_tools.f5_tts_tool',
                'f5_synthesize',
                text, language, voice, output_path,
            )
        elif engine_id == 'kokoro':
            return self._call_gpu_engine(
                'integrations.service_tools.kokoro_tool',
                'kokoro_synthesize',
                text, language, voice, output_path,
            )
        elif engine_id == 'melotts':
            return self._call_gpu_engine(
                'integrations.service_tools.melotts_tool',
                'melotts_synthesize',
                text, language, voice, output_path,
            )
        elif engine_id == 'xtts_v2':
            return self._call_gpu_engine(
                'integrations.service_tools.xtts_tool',
                'xtts_synthesize',
                text, language, voice, output_path,
            )
        elif engine_id == 'mms_tts':
            return self._call_gpu_engine(
                'integrations.service_tools.mms_tts_tool',
                'mms_tts_synthesize',
                text, language, voice, output_path,
            )
        elif engine_id == 'dvitts_nano':   # CPU worker; the generic tool call (#127)
            return self._call_gpu_engine(
                'integrations.service_tools.dvitts_tool',
                'dvitts_nano_synthesize',
                text, language, voice, output_path,
            )
        return {'error': f'Unknown engine: {engine_id}'}

    def _call_luxtts(self, text, voice, output_path, device):
        from integrations.service_tools.luxtts_tool import luxtts_synthesize
        result_str = luxtts_synthesize(
            text, voice_audio=voice, output_path=output_path, device=device,
        )
        return json.loads(result_str)

    def _call_pocket_tts(self, text, voice, output_path):
        from integrations.service_tools.pocket_tts_tool import pocket_tts_synthesize
        voice_name = voice if voice and voice != 'default' else 'alba'
        result_str = pocket_tts_synthesize(text, voice_name, output_path)
        return json.loads(result_str)

    def _call_espeak(self, text, language, output_path):
        """Call espeak-ng via pocket_tts_tool (DRY — reuses existing impl)."""
        import os

        if not output_path:
            out_dir = os.environ.get('TTS_TEMP_DIR', '/tmp/tts')
            os.makedirs(out_dir, exist_ok=True)
            output_path = os.path.join(out_dir, f'espeak_{int(time.time()*1000)}.wav')

        try:
            from integrations.service_tools.pocket_tts_tool import _espeak_synthesize
            espeak_lang = language if language else 'en'
            if _espeak_synthesize(text[:5000], output_path, voice=espeak_lang):
                return {
                    'path': output_path,
                    'duration': len(text.split()) / 150 * 60,  # estimate
                    'sample_rate': 22050,
                    'voice': espeak_lang,
                    'engine': 'espeak-ng',
                }
            return {'error': 'espeak-ng not installed'}
        except (ImportError, Exception):
            return {'error': 'espeak-ng not available'}

    def _call_gpu_engine(self, module_path, function_name, text, language,
                         voice, output_path):
        """Generic caller for GPU TTS service tools."""
        import importlib
        try:
            mod = importlib.import_module(module_path)
            fn = getattr(mod, function_name)
            result_str = fn(text, language=language, voice=voice,
                            output_path=output_path)
            return json.loads(result_str)
        except ImportError as e:
            return {'error': f'{module_path} not installed: {e}'}
        except Exception as e:
            return {'error': str(e)}

    def _execute_makeittalk(self, text, voice):
        """Cloud TTS via MakeItTalk API."""
        import os
        base_url = os.environ.get('MAKEITTALK_API_URL')
        if not base_url:
            return {'error': 'MAKEITTALK_API_URL not set'}
        try:
            import requests
            resp = requests.post(
                f"{base_url}/video-gen/",
                json={
                    'text': text,
                    'voiceName': voice or 'af_bella',
                    'audio_only': True,
                },
                timeout=30,
            )
            if resp.status_code == 200:
                data = resp.json()
                audio_url = data.get('audio_url') or data.get('url', '')
                return {
                    'path': audio_url,
                    'duration': data.get('duration', 0),
                    'voice': voice or 'af_bella',
                    'engine': 'makeittalk',
                    'sample_rate': 24000,
                }
            return {'error': f'MakeItTalk HTTP {resp.status_code}'}
        except Exception as e:
            return {'error': f'MakeItTalk: {e}'}

    def get_engine_status(self) -> List[Dict[str, Any]]:
        """Report status of all TTS engines for diagnostics."""
        gpu_info = _get_gpu_info()
        has_gpu = gpu_info.get('cuda_available', False)
        statuses = []

        for eid, spec in ENGINE_REGISTRY.items():
            installed = _is_engine_installed(eid)
            can_run = False
            device = 'n/a'

            if spec.device == TTSDevice.CPU_ONLY:
                can_run = installed
                device = 'cpu'
            elif spec.device == TTSDevice.GPU_ONLY:
                can_run = installed and has_gpu and _can_fit_on_gpu(eid)
                device = 'gpu' if can_run else 'n/a'
            elif spec.device == TTSDevice.GPU_PREFERRED:
                can_run = installed
                device = 'gpu' if (has_gpu and _can_fit_on_gpu(eid)) else 'cpu'
            elif spec.device == TTSDevice.CLOUD:
                can_run = installed
                device = 'cloud'

            statuses.append({
                'engine': eid,
                'installed': installed,
                'can_run': can_run,
                'device': device,
                'languages': list(spec.languages),
                'quality': spec.quality,
                'voice_clone': spec.voice_clone,
                'vram_gb': spec.vram_key,
            })

        return statuses

    def get_all_voices(self) -> List[Dict[str, Any]]:
        """Aggregate available voices from all installed TTS engines."""
        voices: List[Dict[str, Any]] = []
        try:
            from integrations.service_tools.pocket_tts_tool import (
                _BUILTIN_VOICES,
            )
            for v in _BUILTIN_VOICES:
                voices.append({'id': v, 'engine': 'pocket_tts', 'type': 'builtin'})
        except (ImportError, Exception):
            pass
        try:
            from integrations.service_tools.luxtts_tool import luxtts_list_voices
            import json as _json
            result = _json.loads(luxtts_list_voices())
            for v in result.get('voices', []):
                voices.append({'id': v.get('id', ''), 'engine': 'luxtts', 'type': 'cloned'})
        except (ImportError, Exception):
            pass
        return voices


# ═══════════════════════════════════════════════════════════════
# Singleton
# ═══════════════════════════════════════════════════════════════

_router_instance: Optional[TTSRouter] = None


def get_tts_router() -> TTSRouter:
    """Get the singleton TTS router."""
    global _router_instance
    if _router_instance is None:
        _router_instance = TTSRouter()
    return _router_instance


# ═══════════════════════════════════════════════════════════════
# ModelCatalog integration — populate_tts_catalog()
# ═══════════════════════════════════════════════════════════════

# Reflection-dispatch contract for catalog entries that have NO
# `tool_module` (pure-JSON model registration via admin UI / hive
# federation / model_catalog.json edit).  An entry without `tool_module`
# MUST declare every field below in its `capabilities` dict — otherwise
# the dispatcher has no way to know how to instantiate the class, marshal
# the request, or normalize the return.  See task #58 for the full
# rationale; the schema is finalized at 5 fields, no more.
_REFLECTION_FIELDS: Tuple[str, ...] = (
    'import_path',     # 'pkg.module:ClassName'
    'init_args',       # dict — kwargs for ClassName(**init_args); {} OK
    'synth_method',    # str — instance method name
    'params_map',      # dict — {payload_key → method_kwarg}
    'output_format',   # canonical id (see _OUTPUT_FORMATS below)
)

# Canonical return-shape identifiers the reflection dispatcher knows
# how to normalize into a wire-format wav (or path).  Engines that
# return shapes outside this set MUST use the `tool_module` escape
# hatch instead — the dispatcher won't guess.
_OUTPUT_FORMATS: Tuple[str, ...] = (
    'wav_bytes',       # bytes object holding a WAV-formatted byte stream
    'numpy_24k',       # 1-D float32 numpy array @ 24 kHz mono
    'file_path',       # str path to a wav file the engine wrote
    'bytesio',         # io.BytesIO containing wav bytes
)


def _validate_engine_caps(caps: Dict[str, Any]) -> Optional[str]:
    """Validate a TTS catalog entry's capabilities dict.

    Returns None when the entry is dispatchable, OR a human-readable
    error string when it is not.  Two valid shapes:

      1. Python-tool path (escape hatch):
            caps['tool_module'] = 'pkg.module'  # required
         The entry will be dispatched via the existing
         `gpu_worker._dispatch_and_run` path: import the module, pick
         up `_load[_<variant>]` / `_synthesize[_<variant>]` callbacks
         by convention.  Most code-shipped engines in ENGINE_REGISTRY
         use this.  (Seed engines with tool_module=None — piper,
         makeittalk — are a THIRD shape: in-process engine-specific
         dispatch.  They are exempt from this validator by seed
         membership at the call sites; this function only models the
         two FOREIGN-manifest shapes.)

      2. Pure-config / reflection path:
            caps lacks tool_module BUT declares ALL of _REFLECTION_FIELDS.
         The dispatcher will use reflection to instantiate the class
         and call the synth method — no .py file needed for adding
         new models that fit a homogeneous load+method API (Kokoro,
         Pocket-TTS, etc., evaluated empirically per engine).

    Validation fires at INGEST time (populate_tts_catalog upsert path
    AND _catalog_entry_to_spec read path) so a malformed entry cannot
    reach the dispatcher.  This guards against the "user discovers the
    error only when they request the voice" failure mode.
    """
    if not isinstance(caps, dict):
        return f'capabilities must be a dict, got {type(caps).__name__}'

    if caps.get('tool_module'):
        # Python-tool entry — tool_module on its own is sufficient.  The
        # dispatcher will pick up _load / _synthesize via convention.
        return None

    # Reflection entry — every field is required.  No partial schemas.
    missing = [f for f in _REFLECTION_FIELDS if f not in caps]
    if missing:
        return (
            f'entry has no tool_module and is missing reflection fields '
            f'{missing}; reflection dispatch needs the full 5-field '
            f'contract: {list(_REFLECTION_FIELDS)}'
        )

    # Cheap shape sanity — early-fail with a precise message rather than
    # let the dispatcher trip on a bad type at synth time.
    if not isinstance(caps.get('init_args'), dict):
        return f'init_args must be a dict, got {type(caps.get("init_args")).__name__}'
    if not isinstance(caps.get('params_map'), dict):
        return f'params_map must be a dict, got {type(caps.get("params_map")).__name__}'
    if not isinstance(caps.get('synth_method'), str) or not caps['synth_method']:
        return 'synth_method must be a non-empty str'
    if not isinstance(caps.get('import_path'), str) or ':' not in caps['import_path']:
        return (
            f'import_path must be "pkg.module:ClassName", got '
            f'{caps.get("import_path")!r}'
        )
    if caps.get('output_format') not in _OUTPUT_FORMATS:
        return (
            f'output_format must be one of {list(_OUTPUT_FORMATS)}, got '
            f'{caps.get("output_format")!r}'
        )
    return None


# Human-readable display names for each engine (used in admin UI)
_ENGINE_DISPLAY_NAMES: Dict[str, str] = {
    'chatterbox_turbo': 'Chatterbox Turbo (GPU, English, voice-clone)',
    'luxtts':           'LuxTTS (CPU, English, voice-clone)',
    'cosyvoice3':       'CosyVoice 3 (GPU, multilingual, voice-clone)',
    'f5_tts':           'F5-TTS (GPU, EN/ZH, voice-clone)',
    'indic_parler':     'Indic Parler-TTS (GPU, 22 Indic languages)',
    'chatterbox_ml':    'Chatterbox Multilingual (GPU, 23 languages, voice-clone)',
    'pocket_tts':       'Pocket TTS (CPU, English, voice-clone)',
    'kokoro':           'Kokoro 82M (CPU/GPU, English, neural)',
    'espeak':           'eSpeak-NG (CPU, 100+ languages, instant fallback)',
    'makeittalk':       'MakeItTalk (Cloud, English)',
    'melotts':          'MeloTTS (CPU/GPU, 6 langs, neural)',
    'xtts_v2':          'XTTS-v2 (GPU, 17 langs, voice-clone)',
    'mms_tts':          'MMS-TTS (CPU/GPU, 50+ langs via VITS)',
    'dvitts_nano':      'DviTTS-Nano (CPU, 6 Indian languages, realtime)',
}

# Extra capabilities per engine that don't map 1-to-1 onto TTSEngineSpec fields
_ENGINE_EXTRA_CAPS: Dict[str, Dict[str, Any]] = {
    'chatterbox_turbo': {
        'streaming': False,
        'paralinguistic': ['emotion_happy', 'emotion_sad', 'emotion_angry',
                           'emotion_surprised', 'laughing', 'whispering'],
        'emotion_tags': True,
    },
    'luxtts': {
        'streaming': False,
        'paralinguistic': [],
        'emotion_tags': False,
    },
    'cosyvoice3': {
        'streaming': True,
        'paralinguistic': ['emotion_happy', 'emotion_sad', 'whispering'],
        'emotion_tags': True,
    },
    'f5_tts': {
        'streaming': False,
        'paralinguistic': [],
        'emotion_tags': False,
    },
    'indic_parler': {
        'streaming': False,
        'paralinguistic': [],
        'emotion_tags': False,
    },
    'chatterbox_ml': {
        'streaming': False,
        'paralinguistic': ['emotion_happy', 'emotion_sad', 'whispering'],
        'emotion_tags': True,
    },
    'pocket_tts': {
        'streaming': False,
        'paralinguistic': [],
        'emotion_tags': False,
    },
    'kokoro': {
        'streaming': False,
        'paralinguistic': [],
        'emotion_tags': False,
    },
    'espeak': {
        'streaming': False,
        'paralinguistic': [],
        'emotion_tags': False,
    },
    'makeittalk': {
        'streaming': False,
        'paralinguistic': [],
        'emotion_tags': False,
    },
    'melotts': {
        'streaming': False,
        'paralinguistic': [],
        'emotion_tags': False,
    },
    'xtts_v2': {
        'streaming': False,
        'paralinguistic': [],
        'emotion_tags': False,
    },
    'mms_tts': {
        'streaming': False,
        'paralinguistic': [],
        'emotion_tags': False,
    },
}

# Device → backend string mapping for ModelEntry.backend field
_DEVICE_TO_BACKEND: Dict[str, str] = {
    TTSDevice.GPU_ONLY.value:       'torch',
    TTSDevice.GPU_PREFERRED.value:  'torch',
    TTSDevice.CPU_ONLY.value:       'in_process',
    TTSDevice.CLOUD.value:          'api',
}

# Device → supports_gpu / supports_cpu flags
_DEVICE_TO_COMPUTE: Dict[str, Tuple[bool, bool]] = {
    # (supports_gpu, supports_cpu)
    TTSDevice.GPU_ONLY.value:       (True,  False),
    TTSDevice.GPU_PREFERRED.value:  (True,  True),
    TTSDevice.CPU_ONLY.value:       (False, True),
    TTSDevice.CLOUD.value:          (False, False),
}

# DEPRECATED: VRAM specs now live in vram_manager.VRAM_BUDGETS (single
# source of truth). Use _engine_vram_gb(engine_id) helper below.
# This dict is kept for backward compatibility but should NOT be edited.
_ENGINE_VRAM_GB: Dict[str, float] = {}  # populated lazily by _engine_vram_gb


def _engine_vram_gb(engine_id: str) -> float:
    """Single source of truth for engine VRAM requirement.

    Reads from vram_manager.VRAM_BUDGETS — the canonical specs — under the
    key the engine's own spec declares (TTSEngineSpec.vram_key: 'tts_f5'
    for f5_tts, 'tts_neutts' for neutts_air).  'tts_<engine_id>' is used
    only when the spec declares none; guessing it for every engine read
    F5 and NeuTTS as 0.0 GB, so they were picked as if they cost nothing.
    Returns 0.0 only if engine has no GPU requirement (CPU-only engine).
    Logs a warning if engine is GPU-capable but missing from VRAM_BUDGETS
    (catches drift between the two registries).
    """
    if engine_id in _ENGINE_VRAM_GB:
        return _ENGINE_VRAM_GB[engine_id]
    try:
        from integrations.service_tools.vram_manager import VRAM_BUDGETS
        # The shipped spec first: ENGINE_REGISTRY may have been rebuilt
        # from a persisted catalog row by an earlier populate.
        spec = _SEED_SPECS.get(engine_id) or ENGINE_REGISTRY.get(engine_id)
        key = (spec.vram_key if spec is not None and spec.vram_key
               else f'tts_{engine_id}')
        if key in VRAM_BUDGETS:
            vram = VRAM_BUDGETS[key][0]  # (min_vram_gb, model_size_gb): the room it needs
            _ENGINE_VRAM_GB[engine_id] = vram
            return vram
        # Engine not registered in vram_manager — log once, assume CPU
        logger.debug(
            "TTS engine %r has no VRAM_BUDGETS entry (key=%r) — "
            "assuming CPU-only. Add to vram_manager.VRAM_BUDGETS if GPU-capable.",
            engine_id, key,
        )
    except ImportError:
        logger.debug("vram_manager unavailable, assuming CPU-only for %r", engine_id)
    _ENGINE_VRAM_GB[engine_id] = 0.0
    return 0.0

# Approximate disk footprint per engine (GB)
_ENGINE_DISK_GB: Dict[str, float] = {
    'chatterbox_turbo': 2.0,
    'luxtts':           0.5,
    'cosyvoice3':       3.5,
    'f5_tts':           2.5,
    'indic_parler':     4.0,
    'chatterbox_ml':    3.0,
    'pocket_tts':       0.1,
    'espeak':           0.05,
    'makeittalk':       0.0,
    'melotts':          1.5,    # 6 per-lang checkpoints, ~250 MB each
    'xtts_v2':          2.0,    # weights + speakers + config
    'mms_tts':          0.2,    # ~150 MB per lang lazy-downloaded
    'dvitts_nano':      0.33,   # dvitts_tool.NANO_FILES at 64d8dc3: 331 MB
}

# Approximate RAM needed for CPU-capable engines (GB)
_ENGINE_RAM_GB: Dict[str, float] = {
    'chatterbox_turbo': 2.0,
    'luxtts':           2.0,
    'cosyvoice3':       4.0,
    'f5_tts':           2.0,
    'indic_parler':     4.0,
    'chatterbox_ml':    4.0,
    'pocket_tts':       0.5,
    'espeak':           0.1,
    'makeittalk':       0.1,
    'melotts':          2.0,
    'xtts_v2':          3.0,
    'mms_tts':          1.5,
    'dvitts_nano':      1.0,    # four ONNX sessions (~290 MB) + runtime; estimate, not measured
}


def populate_tts_catalog(catalog) -> int:
    """Convert ENGINE_REGISTRY into ModelEntry objects and register them.

    Called by ModelCatalog.populate_from_subsystems() via the populator
    plugin mechanism — keeps tts_router as the single source of truth for
    TTS engine capabilities.

    Validation contract (#58): admin- or hive-supplied catalog entries
    that exist BEFORE this populator runs are validated against
    `_validate_engine_caps`.  Invalid entries are removed from the
    catalog with a logged WARNING — they cannot reach the dispatcher.
    This is the "fail-fast at catalog ingest, not synth time" half of
    the contract; the other half (validation on every read) lives in
    `_catalog_entry_to_spec`.

    Args:
        catalog: ModelCatalog instance (accepts Any to avoid a hard import
                 at module level — the catalog is passed in by the caller).

    Returns:
        Number of new entries added (skips already-registered IDs).
    """
    # Lazy import inside function body — avoids circular import at module load
    from integrations.service_tools.model_catalog import ModelEntry, ModelType

    # Pre-pass: validate any existing TTS entries (admin/hive seeded the
    # catalog before us).  Invalid entries are removed + logged so they
    # don't poison `_refresh_engine_registry_from_catalog` below.  The
    # gate exists for FOREIGN manifests only: seed engines are exempt —
    # they are dispatchable by construction (piper/makeittalk ship with
    # tool_module=None and in-process dispatch, a shape the caps
    # validator does not model), and `_catalog_entry_to_spec` restores
    # their dispatch identity from _SEED_SPECS regardless of what the
    # catalog entry claims, so the exemption cannot be abused to smuggle
    # a foreign dispatch target under a seed id.  Before this exemption
    # the pre-pass UNREGISTERED tts-piper/tts-makeittalk from the
    # persisted catalog on every boot (task #16).
    _drop_ids: List[str] = []
    for entry in list(catalog.list_by_type('tts')):
        if catalog_id_to_engine_id(entry.id) in _SEED_SPECS:
            continue
        err = _validate_engine_caps(entry.capabilities or {})
        if err:
            logger.warning(
                'TTS catalog entry %r rejected at ingest: %s', entry.id, err,
            )
            _drop_ids.append(entry.id)
    # #58 Scope-2 (2026-05-07): reflection-only entries (caps lack
    # tool_module but declare the full 5-field contract) are now
    # dispatchable via `gpu_worker._dispatch_catalog_id` (`python -m
    # gpu_worker --catalog-id <id>`).  They survive ingest as long as
    # `_validate_engine_caps` passes; they are EXCLUDED from the
    # ENGINE_REGISTRY snapshot by `_refresh_engine_registry_from_catalog`
    # because TTSEngineSpec carries `tool_module` as a non-optional
    # dispatch handle for the existing call sites.  The catalog reads
    # them via the --catalog-id path instead.
    for _eid in _drop_ids:
        try:
            catalog.unregister(_eid, persist=False)
        except Exception as _re:
            logger.debug('failed to unregister invalid TTS entry %r: %s',
                         _eid, _re)

    added = 0
    for engine_id, spec in ENGINE_REGISTRY.items():
        # Build language_priority from LANG_ENGINE_PREFERENCE:
        # lower rank in the preference list → lower priority number → preferred
        lang_priority: Dict[str, int] = {}
        for lang, engine_list in LANG_ENGINE_PREFERENCE.items():
            if engine_id in engine_list:
                rank = engine_list.index(engine_id)   # 0 = most preferred
                lang_priority[lang] = rank * 10       # 0, 10, 20, ...

        # An existing row keeps the owner's admin-UI edits (enabled, pinned,
        # auto_load, purposes) and its runtime state, but takes what the
        # shipped seed owns, as the LLM seed does ("UPDATE, do not skip",
        # model_catalog.py): a row persisted before a seed fix kept the old
        # value forever (F5 and NeuTTS at 0.0 GB, written 2026-09-23), and
        # ENGINE_REGISTRY is rebuilt from that row below.  Only shipped
        # engines; a hive or admin row's values are its own.
        # Ask the CLAIMING question: an engine this populator updates or
        # skips is still owned by it, and the stale sweep removes what
        # nobody claims.
        catalog_id = _engine_id_to_catalog_id(engine_id)
        if catalog.already_registered(catalog_id):
            seed = _SEED_SPECS.get(engine_id)
            row = catalog.get(catalog_id)
            if seed is not None and row is not None:
                catalog.override(
                    catalog_id, persist=False,
                    vram_gb=_engine_vram_gb(engine_id),
                    ram_gb=_ENGINE_RAM_GB.get(engine_id, 0.5),
                    languages=list(seed.languages),
                    language_priority=lang_priority,
                    capabilities={**(row.capabilities or {}),
                                  'vram_key': seed.vram_key},
                )
            continue

        device_value = spec.device.value
        supports_gpu, supports_cpu = _DEVICE_TO_COMPUTE.get(
            device_value, (False, True)
        )
        backend = _DEVICE_TO_BACKEND.get(device_value, 'in_process')

        # Pick the best latency figure for quality/speed scores
        best_latency_ms = min(
            (v for v in (spec.latency_gpu_ms, spec.latency_cpu_ms,
                          spec.latency_cloud_ms) if v > 0),
            default=5000,
        )
        # speed_score: 1.0 = instant (≤10 ms), 0.0 = very slow (≥5000 ms)
        speed_score = max(0.0, 1.0 - (best_latency_ms - 10) / 4990)

        # Build capabilities dict — TTS-specific fields + extras
        extra = _ENGINE_EXTRA_CAPS.get(engine_id, {})
        capabilities: Dict[str, Any] = {
            'voice_clone':    spec.voice_clone,
            'sample_rate':    spec.sample_rate,
            'latency_gpu_ms': spec.latency_gpu_ms,
            'latency_cpu_ms': spec.latency_cpu_ms,
            'latency_cloud_ms': spec.latency_cloud_ms,
            'tool_module':    spec.tool_module,
            'tool_function':  spec.tool_function,
            'vram_key':       spec.vram_key,
            'streaming':      extra.get('streaming', False),
            'paralinguistic': extra.get('paralinguistic', []),
            'emotion_tags':   extra.get('emotion_tags', False),
        }

        # languages list — ('*',) means "all"; store as-is so select_best
        # language matching still works (catalog treats '*' as wildcard)
        languages = list(spec.languages)

        entry = ModelEntry(
            id=_engine_id_to_catalog_id(engine_id),
            name=_ENGINE_DISPLAY_NAMES.get(engine_id, engine_id),
            model_type=ModelType.TTS,
            version='1.0',
            source='cloud' if spec.device == TTSDevice.CLOUD else 'local',
            vram_gb=_engine_vram_gb(engine_id),
            ram_gb=_ENGINE_RAM_GB.get(engine_id, 0.5),
            disk_gb=_ENGINE_DISK_GB.get(engine_id, 0.0),
            min_capability_tier='lite' if supports_cpu else 'standard',
            backend=backend,
            supports_gpu=supports_gpu,
            supports_cpu=supports_cpu,
            supports_cpu_offload=False,
            idle_timeout_s=300.0,
            capabilities=capabilities,
            quality_score=spec.quality,
            speed_score=round(speed_score, 3),
            priority=50,
            languages=languages,
            language_priority=lang_priority,
            tags=['tts', 'local' if spec.device != TTSDevice.CLOUD else 'cloud'],
            enabled=True,
            auto_load=False,
        )
        catalog.register(entry, persist=False)
        added += 1

    # Post-upsert: rebuild ENGINE_REGISTRY in place so it reflects the
    # current catalog state (admin/hive-edited entries become visible
    # to existing call sites).  Snapshot semantics — runtime catalog
    # mutations after this point do NOT auto-propagate; a re-bootstrap
    # is required.  Matches the dict-iter assumption every existing
    # ENGINE_REGISTRY caller relies on.  See task #58 acceptance #5.
    _refresh_engine_registry_from_catalog(catalog)

    return added


def _refresh_engine_registry_from_catalog(catalog) -> int:
    """Rebuild ENGINE_REGISTRY in place from the post-upsert catalog.

    Reflection-only entries (no tool_module) are excluded — they live
    only in the catalog and are dispatched via the `--catalog-id`
    path.  TTSEngineSpec callers continue to see only spec-shaped
    entries, exactly as before this refactor.

    Returns the number of entries in the rebuilt registry.

    Idempotent: calling twice with the same catalog state produces the
    same registry contents.
    """
    new_entries: Dict[str, TTSEngineSpec] = {}
    for entry in catalog.list_by_type('tts'):
        spec = _catalog_entry_to_spec(entry)
        if spec is None:
            continue  # validation failed, or reflection-only entry
        new_entries[spec.engine_id] = spec
    ENGINE_REGISTRY.clear()
    ENGINE_REGISTRY.update(new_entries)
    return len(new_entries)


def _catalog_entry_to_spec(entry) -> Optional[TTSEngineSpec]:
    """Convert a ModelCatalog ModelEntry back to a TTSEngineSpec.

    Used by code that needs a TTSEngineSpec but only has a catalog entry
    (e.g. when the router consults the catalog for dynamically registered
    engines that were not present in ENGINE_REGISTRY at startup).

    Code-shipped engines (id maps into _SEED_SPECS) round-trip via the
    pristine seed spec with catalog-tunable knobs overlaid — never via
    the lossy from-caps reconstruction below, and never dropped.

    Returns None (foreign entries only) if:
      * the entry's capabilities fail validation (#58 contract — see
        `_validate_engine_caps`); the caller should NOT see that entry
        because the dispatcher cannot route to it.
      * the entry uses the reflection-only dispatch path (no tool_module).
        TTSEngineSpec carries `tool_module` as a non-optional dispatch
        handle for the existing call sites; reflection-only entries are
        dispatched directly from the catalog and are intentionally
        excluded from the ENGINE_REGISTRY snapshot.
    """
    caps = entry.capabilities or {}
    engine_id = catalog_id_to_engine_id(entry.id)

    seed = _SEED_SPECS.get(engine_id)
    if seed is not None:
        # Code-shipped engine: dispatch identity (tool_module,
        # tool_worker_attr, required_package, pip_install_plan,
        # install_target, device) is CODE-OWNED — restored from the
        # pristine seed, never from the catalog entry.  Overlay only the
        # catalog-tunable capability knobs so admin/hive edits stay
        # visible (#58) while a catalog entry can never redirect a seed
        # engine's dispatch target.  The from-caps path below would also
        # silently zero every field populate does not persist (task #16).
        return _dc_replace(
            seed,
            languages=tuple(entry.languages) if entry.languages else seed.languages,
            quality=entry.quality_score if entry.quality_score else seed.quality,
            voice_clone=caps.get('voice_clone', seed.voice_clone),
            latency_gpu_ms=caps.get('latency_gpu_ms', seed.latency_gpu_ms),
            latency_cpu_ms=caps.get('latency_cpu_ms', seed.latency_cpu_ms),
            latency_cloud_ms=caps.get('latency_cloud_ms', seed.latency_cloud_ms),
            sample_rate=caps.get('sample_rate', seed.sample_rate),
            vram_key=caps.get('vram_key', seed.vram_key),
        )

    err = _validate_engine_caps(caps)
    if err:
        # Loud at ingest, silent on subsequent re-reads — the catalog
        # populator/loader already logged this; don't spam every read.
        return None
    tool_module = caps.get('tool_module')
    if not tool_module:
        # Valid reflection-only entry, but TTSEngineSpec needs a
        # tool_module.  Caller (`_refresh_engine_registry_from_catalog`)
        # will skip None entries and dispatch reflection-only IDs via
        # the catalog path instead.
        return None
    tool_function = caps.get('tool_function')

    # Determine TTSDevice from backend + supports_* flags
    if caps.get('latency_cloud_ms', 0) > 0 and not entry.supports_gpu and not entry.supports_cpu:
        device = TTSDevice.CLOUD
    elif entry.supports_gpu and not entry.supports_cpu:
        device = TTSDevice.GPU_ONLY
    elif entry.supports_gpu and entry.supports_cpu:
        device = TTSDevice.GPU_PREFERRED
    else:
        device = TTSDevice.CPU_ONLY

    return TTSEngineSpec(
        engine_id=engine_id,
        device=device,
        vram_key=caps.get('vram_key', ''),
        languages=tuple(entry.languages) if entry.languages else ('en',),
        quality=entry.quality_score,
        voice_clone=caps.get('voice_clone', False),
        latency_gpu_ms=caps.get('latency_gpu_ms', 0),
        latency_cpu_ms=caps.get('latency_cpu_ms', 0),
        latency_cloud_ms=caps.get('latency_cloud_ms', 0),
        tool_module=tool_module,
        tool_function=tool_function,
        sample_rate=caps.get('sample_rate', 24000),
    )
