"""
VRAM Manager — GPU memory tracking, allocation, and offload strategy.

Tracks which tools have reserved GPU memory and decides whether new
tools can fit. Provides offload mode suggestions (gpu / cpu_offload / cpu_only).

Pattern from: integrations/vision/minicpm_installer.py (detect_gpu)
              ltx2_server.py (VRAM stats, cpu_offload, tiling)
"""

import logging
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Fraction of a model's size that must be free on the GPU for it to run in
# 'cpu_offload' mode — the rest streams from system RAM.  Named so the
# threshold that defines the mode is not an unexplained 0.5 literal.
CPU_OFFLOAD_MIN_FREE_RATIO = 0.5


def offload_fits(free_gb: float, model_gb: float) -> bool:
    """THE 'cpu_offload' rule: at least CPU_OFFLOAD_MIN_FREE_RATIO of the model is free on the
    GPU (the rest streams from system RAM).  suggest_offload_mode and the catalog's
    matches_compute both ask it, so the two answers cannot drift apart."""
    return free_gb >= model_gb * CPU_OFFLOAD_MIN_FREE_RATIO


#: Models that run in several measured modes, best first (each mode is the model's own flag set:
#: avatarforcing_server.OFFLOAD_FLAGS).  suggest_offload_mode(need=...) picks among these by
#: MEASURED fit and speed on this machine; models not listed keep the gpu/cpu_offload/cpu_only rule.
#: Two modes are not CUDA modes (_suggest_measured_mode checks each mode's own device first):
#: 'igpu', an integrated GPU through Vulkan, whose memory is the system's RAM; and 'cpu'.
MODE_LADDER: Dict[str, Tuple[str, ...]] = {
    'avatarforcing': ('gpu', 'cpu_audio', 'cpu_audio_ft_int8'),
    # The open mic's speech labeller (integrations/audio/speaker_turns.py).  Owner 2026-12-02
    # 09:14 IST: NVIDIA when its free VRAM covers the model's measured need, then the iGPU when
    # the running system's RAM leaves room for its measured footprint, and the CPU only last
    # (and only when it keeps real time, owner 11-30).  d10_placement_v3.md.
    'speaker-turns-nemotron-3': ('gpu', 'igpu', 'cpu'),
    # The chat model (llama-server, Qwen3.5-4B with its vision projector), under its budget row
    # 'llm_main' (LLM_BUDGET_KEY; its ledger row is 'llm', _ledger_key).  'cpu_projector' keeps the
    # weights and KV cache on the GPU and runs the projector in RAM, its images capped at the owner's
    # 1024 px (Nunba llama_config._mode_flags).  Owner 12-02 ~11:00 IST: "The face's swap moves the
    # 4B projector to the CPU at 1024 px first; the 0.8B pauses (captions on the 4B) only if it
    # still doesn't fit. Both revert the moment room returns."  projector_offload.md D1.
    'llm_main': ('gpu', 'cpu_projector', 'cpu_only'),
    # Whisper (speech to text), one row per faster-whisper budget key the catalog can pick
    # (whisper_tool._vram_key_for_size): NVIDIA when its free VRAM covers that size's need, else
    # the CPU at the same size.  CTranslate2 has no Vulkan, so there is no 'igpu' rung.  Build #20
    # (12-02) started Whisper on a full card twice; each start hung 180 s and every open mic
    # behind it got nothing (design_1202/whisper_on_the_ladder.md, rv_ladder_verdict.md).
    'whisper_tiny': ('gpu', 'cpu'),
    'whisper_base': ('gpu', 'cpu'),
    'whisper_small': ('gpu', 'cpu'),
    'whisper_medium': ('gpu', 'cpu'),
    'whisper_large_turbo': ('gpu', 'cpu'),
    'whisper_large': ('gpu', 'cpu'),
}
#: A live session (a person watching) needs this real-time factor or better: frames made per
#: frame shown.  A mode that cannot reach it here is not started for a live turn (_live_enough).
LIVE_RTF = 1.0
#: A live mode's speed gates it only once this many runs are kept (_live_enough); fewer, and the
#: mode is judged by its fit alone, as an unmeasured 'gpu' always was.
MIN_RUNS_FOR_SPEED = 3
#: A 'gpu' mode refused only for its typical speed is tried again this often, for this long
#: (_speed_probe_open): new runs can then replace old slow readings.
SPEED_PROBE_EVERY_S = 3600.0
SPEED_PROBE_WINDOW_S = 600.0
#: The speed kept per (model, mode) is the MINIMUM of the last RTF_SAMPLES runs on this machine:
#: one slow run (a busy CPU) is enough to keep a live face off an OFFLOAD mode.  The 'gpu' and
#: 'igpu' modes are gated by the second-best kept run instead (_live_enough, after
#: MIN_RUNS_FOR_SPEED runs): the minimum let one slow run turn the live face off for good.
RTF_SAMPLES = 5
#: Over a mode's measured CUDA peak (torch's allocated peak): activations beyond the steady peak --
#: the same 0.3 GB get_effective_budget allows over a measured model size.  It does NOT cover the
#: whole CUDA context: the face process measured 0.971-0.989 GB against a 0.535 GB peak, so the
#: 'gpu' mode is also floored at the budget's min_vram (_suggest_measured_mode).
MODE_HEADROOM_GB = 0.3
#: The key the per-mode measurements live under in vram_measured.json.  The old loader keeps only
#: numeric values, so a file with this key stays readable by it (and its model-only records by us).
_MODES_KEY = '__modes__'
#: The key the post-load readings' declarations live under (VRAMManager._load_reading); like
#: _MODES_KEY it is not numeric, so the old loader keeps reading the flat values beside it.
_MEASURED_DECLARED_KEY = '__measured_declared__'

# VRAM budget table: tool_name -> (min_vram_gb, model_size_gb)
# CHANGE A ROW WHEN THE TOOL'S GPU LOAD CHANGES (dtype, quant, weights): the row is the
# code's own statement of that load, and the 'gpu' peak measured under the old row is
# then measured again instead of booked forever (VRAMManager._mode_row).
VRAM_BUDGETS: Dict[str, Tuple[float, float]] = {
    "acestep":              (6.0,  4.0),
    "diffrhythm":           (6.0,  4.0),    # singing voice synthesis
    "wan2gp":               (8.0,  8.0),
    # LTX-Video (Lightricks/LTX-Video, diffusers LTXPipeline).  MEASURED
    # 2026-09-21 from the safetensors headers of the downloaded pipeline,
    # not estimated: text_encoder (T5-XXL) 4.762 B params, transformer
    # 1.923 B, vae 0.419 B — all stored F32 (28.42 GB on disk), so at the
    # bf16 the server loads them in, residency is 9.52 + 3.85 + 0.84 =
    # 14.21 GB, and the largest SINGLE module (the ceiling for
    # enable_model_cpu_offload, which swaps whole models) is the 9.52 GB
    # text encoder.
    #
    # This row read (6.0, 4.0), which is the transformer alone — it left
    # out the text encoder that is more than twice its size.  The effect
    # was not a missing warning but the wrong ROUTE: on this box, with
    # 2.97 GB free beside a resident LLM, suggest_offload_mode compared
    # 2.97 against 4.0*0.5 and answered 'cpu_offload', an offload that
    # needs 9.52 GB and would have OOM'd; _start_sidecar then refused the
    # spawn anyway because can_fit compared 2.97 against min_vram 6.0.
    # So the tool neither ran on the GPU nor fell back to the CPU.  With
    # the measured numbers the same box answers 'cpu_only' and starts.
    #
    # min_vram is the least free VRAM at which ANY GPU mode works (the
    # 9.52 GB offload peak, rounded), matching llm_main's reading of the
    # field; model_size is full residency, which is what
    # suggest_offload_mode weighs when choosing gpu vs offload.
    "ltx2":                 (9.6,  14.2),
    # AvatarForcing talking avatar: MEASURED 2026-11-25, the whole process's
    # dedicated GPU memory (Windows GPU counters, CUDA context included)
    # peaked at 971-989 MB streaming 512x512 (int8 weights, CUDA graphs).
    "avatarforcing":        (1.0,  1.0),
    "minicpm":              (6.0,  4.0),
    # Speaker turns (Nemotron-3-Diarization through NeMo-Speech.cpp's Vulkan
    # build): MEASURED 2026-12-02 (b12_vk1, 7b) on the RTX 3070 Laptop, the
    # label op's whole process peaked at 160 MiB of dedicated memory
    # (nvidia-smi and the Windows GPU counters agree).  Booked only while the
    # ladder (MODE_LADDER) places it on NVIDIA; its 'igpu' and 'cpu' modes
    # take system RAM and book none.
    "speaker-turns-nemotron-3": (160 / 1024, 160 / 1024),
    # Primary LLM (llama-server, Qwen3.5-4B Q4).  It is served by
    # llama_config/llamacpp_manager, not RuntimeToolManager, so nothing
    # calls allocate() for it -- but every OTHER selector must still
    # subtract it or boot order decides quality.  MEASURED 2026-08-18:
    # STT was selected 6s before llama-server started, took 3.0 GB as
    # stt-faster-whisper-large, and the LLM ladder then computed
    # 3.1 - 2.8 = 0.2 GB free and set n_ctx=4096 -- under the ~6.5k
    # tokens a tool-carrying turn needs, so every agentic request failed
    # with "request (6477 tokens) exceeds the available context size".
    # model 2.8 GB + ~1.5 GB KV at the 12288 ctx cap = 4.3 GB min_vram.
    "llm_main":             (4.3,  2.8),
    # STT engines -- one row per faster-whisper size the catalog can pick
    # (model_orchestrator._CATALOG_TO_VRAM_KEY names every one; the tiny and
    # small rows were missing, so a small-on-GPU worker booked nothing).
    "whisper":              (2.0,  1.5),
    "whisper_tiny":         (0.3,  0.1),    # faster-whisper tiny
    "whisper_base":         (0.5,  0.2),    # faster-whisper base (CPU-friendly)
    "whisper_small":        (1.0,  0.5),    # faster-whisper small
    "whisper_medium":       (2.0,  1.5),    # faster-whisper medium
    "whisper_large_turbo":  (1.5,  1.2),    # faster-whisper large-v3-turbo (809M, 4 decoder layers)
    "whisper_large":        (4.0,  3.0),    # faster-whisper large-v3 (the full model)
    # TTS engines
    "tts_chatterbox_turbo": (5.6,  3.8),    # English, [laugh]/[chuckle] tags
    "tts_f5":               (2.5,  1.3),    # English+Chinese, voice cloning
    "tts_indic_parler":     (2.0,  1.8),    # 21 Indic languages + English
    "tts_cosyvoice3":       (4.0,  3.5),    # zh/ja/ko/de/es/fr/it/ru, zero-shot
    "tts_chatterbox_ml":    (14.0, 12.0),   # 23 languages, needs 16GB+
    "tts_kokoro":           (1.74, 1.44),   # 82M neural English, CPU or GPU; audio.cpp
                                             # CUDA 12.4 whole-process peak 1439 MB, held
                                             # 8-79 s after READY while it spoke (PDH,
                                             # RTX 3070 Laptop, 15 Dec 11:50:19-11:51:30);
                                             # 941 MB speaking on 14 Dec.  Booked at 0.2
                                             # it restarted on the GPU into a loading
                                             # face's room (#305).
    "tts_neutts":           (0.7,  0.4),    # NeuTTS Air 748M, Q4 GGUF ~600MB
                                             # — CPU-friendly (RTF<0.5 on i5),
                                             # GPU optional.  Budget covers
                                             # GGUF-on-CPU + neucodec onnx
                                             # workspace; auto-tightens via
                                             # record_actual_usage on first
                                             # successful load.
    "tts_omnivoice":        (3.5,  3.0),    # 646 langs, Qwen3-0.6B+diffusion
                                             # — stub budget, auto-tightens
                                             # via record_actual_usage on
                                             # first successful load.
    # Mid-VRAM coverage tier (1–3 GB) — bridges the gap between F5/Indic
    # Parler/Kokoro (≤2.5 GB) and the heavy clone engines so EVERY
    # SUPPORTED_LANG_DICT code has at least one engine with vram_gb≤3.
    "tts_melotts":          (1.5,  1.0),    # en/es/fr/zh/ja/ko, neural CPU/GPU
    "tts_xtts_v2":          (2.5,  1.8),    # 17 langs, voice cloning (Coqui)
    "tts_mms_tts":          (1.0,  0.7),    # ~50+ langs (per-lang VITS, Meta)
    # Phonetic transcriber (facebook/wav2vec2-xlsr-53-espeak-cv-ft, wav2vec2
    # XLSR-53 CTC over eSpeak phonemes, any language; owner 2026-12-08 "Swap to
    # XLSR-53"), keyed by its catalog id, which is also its worker's tool name.
    # On the GPU it loads in fp16 (phonetic_tool._load), on the CPU fp32.  The
    # numbers are the ones measured 2026-12-01 for the model it replaced
    # (Pasketti, WavLM Large CTC): the same size class, 1.26 GB of fp32 weights
    # (0.63 in fp16) against 1.26, which in fp16 peaked at 0.74 GB on the bench
    # clips; the floor adds the worker's own CUDA context (~0.45 GB, as the face
    # process measured; see MODE_HEADROOM_GB).  Not yet measured for XLSR-53
    # on the GPU; auto-tightens via record_actual_usage.
    "phonetic-xlsr53":      (1.2,  0.65),
}


# NVIDIA driver floors for the CUDA-12.0 runtime that our llama.cpp (cu12) and
# torch (cu12) TTS/STT builds require.  A GPU on an OLDER driver is real but
# cannot load a CUDA-12 build, so detect_gpu() reports it as CPU-only — this is
# the SINGLE runtime GPU-usability signal read by LLM/TTS/STT selection.
# (Mirrors desktop/ai_installer.py::_CUDA12_MIN_DRIVER_WIN — see the audit FLAG:
# ai_installer.detect_gpu should REUSE detect_gpu()['driver_cuda_ok'] so there is
# one implementation; HARTOS cannot import Nunba, so the canonical home is here.)
_CUDA12_MIN_DRIVER_WIN = 527.41    # Windows
_CUDA12_MIN_DRIVER_LINUX = 525.60  # Linux


def _declaration(tool_name: str) -> Optional[List[float]]:
    """``tool_name``'s VRAM_BUDGETS row as stored beside its mode readings (a list, as JSON
    keeps it), or None for a tool with no declaration.  The load those readings belong to
    (VRAMManager._mode_row)."""
    declared = VRAM_BUDGETS.get(tool_name)
    return [float(x) for x in declared] if declared else None


def _same_load(recorded: Optional[List[float]], tool_name: str) -> bool:
    """A reading stored with ``recorded`` (the declaration it was taken under, or None when it
    was written before readings carried one) belongs to the load ``tool_name`` declares today.
    The one rule behind VRAMManager._load_reading and VRAMManager._mode_row."""
    return recorded == _declaration(tool_name)


#: Where a Linux system keeps the Vulkan loader a GPU driver needs (libvulkan.so.1).
_LINUX_LIBRARY_DIRS = ('/usr/lib/x86_64-linux-gnu', '/usr/lib/aarch64-linux-gnu', '/usr/lib64',
                       '/usr/lib', '/lib/x86_64-linux-gnu', '/lib/aarch64-linux-gnu', '/lib64',
                       '/lib')


def _vulkan_loader_paths() -> List[str]:
    """Where this system's Vulkan loader would be: Windows' System32\\vulkan-1.dll, Linux's
    libvulkan.so.1 in the standard library folders; none on macOS (it has no system loader)."""
    if sys.platform == 'win32':
        root = os.environ.get('SystemRoot') or os.environ.get('WINDIR') or r'C:\Windows'
        return [os.path.join(root, 'System32', 'vulkan-1.dll')]
    if sys.platform.startswith('linux'):
        return [os.path.join(folder, 'libvulkan.so.1') for folder in _LINUX_LIBRARY_DIRS]
    return []


def _free_ram_gb() -> Optional[float]:
    """The system RAM free now, in GB, read the way the orchestrator reads it
    (psutil.virtual_memory().available, model_orchestrator._get_compute_state); None when it
    cannot be read."""
    try:
        import psutil
        return psutil.virtual_memory().available / (1024 ** 3)
    except Exception as e:
        logger.debug(f"free RAM could not be read: {e}")
        return None


def _declared_ram_gb(tool_name: str) -> Optional[float]:
    """The RAM ``tool_name`` declares: its catalog row's ram_gb, the one declared RAM figure (read
    lazily, as the catalog's fit reads this module).  None when there is no row: nothing guessed.

    A ladder key that is a budget key ('whisper_small') finds its row through the orchestrator's
    one catalog-id to budget-key map, the first id it lists for that key ('stt-faster-whisper-
    small'): without it the 'cpu' rung found no row for Whisper and never passed (rv_ladder F1)."""
    try:
        from integrations.service_tools.model_catalog import get_catalog
        catalog = get_catalog()
        row = catalog.get(tool_name)
        if row is None:
            from integrations.service_tools.model_orchestrator import ModelOrchestrator
            row = next((catalog.get(cid) for cid, key
                        in ModelOrchestrator._CATALOG_TO_VRAM_KEY.items()
                        if key == tool_name and catalog.get(cid) is not None), None)
    except Exception as e:
        logger.debug(f"{tool_name}: its catalog row could not be read: {e}")
        return None
    ram = getattr(row, 'ram_gb', None)
    return float(ram) if isinstance(ram, (int, float)) and ram > 0 else None


def _peak_working_set_bytes(pid: Optional[int] = None) -> Optional[int]:
    """The most system RAM the process ``pid`` (default: this one) has held: Windows' peak working
    set; elsewhere this process's own maximum resident size.  None when it cannot be read."""
    try:
        import psutil
        peak = getattr(psutil.Process(pid).memory_info(), 'peak_wset', None)
        if peak:
            return int(peak)
    except Exception as e:
        logger.debug(f"the peak working set could not be read: {e}")
    if pid not in (None, os.getpid()):
        return None
    try:
        import resource
        most = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(most) * (1 if sys.platform == 'darwin' else 1024)   # macOS: bytes; Linux: KiB
    except Exception:
        return None


def _gpu_process_memory_bytes(pid: Optional[int] = None) -> Optional[Tuple[int, int]]:
    """(dedicated, shared) GPU memory the process ``pid`` (default: this one) holds, in bytes, from
    Windows' own "GPU Process Memory" counters (pdh.dll), summed over its adapters: the counters the
    7b bench read, since nvidia-smi answers N/A per process under WDDM.  A process holding no GPU
    memory has no counter instance: (0, 0).  None off Windows or when the counters cannot be read.
    About 0.2-0.3 s (pdh lists every instance), so a worker reads it once, after its start."""
    if sys.platform != 'win32':
        return None
    import ctypes
    from ctypes import wintypes

    class _Value(ctypes.Structure):
        _fields_ = [('CStatus', wintypes.DWORD), ('largeValue', ctypes.c_longlong)]

    class _Item(ctypes.Structure):
        _fields_ = [('szName', ctypes.c_wchar_p), ('FmtValue', _Value)]

    fmt_large, more_data, no_data = 0x00000400, 0x800007D2, 0x800007D5
    pid = os.getpid() if pid is None else int(pid)
    try:
        pdh = ctypes.WinDLL('pdh')
        for name in ('PdhOpenQueryW', 'PdhAddEnglishCounterW', 'PdhCollectQueryData',
                     'PdhGetFormattedCounterArrayW', 'PdhCloseQuery'):
            getattr(pdh, name).restype = wintypes.DWORD
        query = ctypes.c_void_p()
        if pdh.PdhOpenQueryW(None, None, ctypes.byref(query)) != 0:
            return None
    except Exception as e:
        logger.debug(f"the GPU process counters could not be opened: {e}")
        return None
    try:
        counters = []
        for kind in ('Dedicated Usage', 'Shared Usage'):
            counter = ctypes.c_void_p()
            path = '\\GPU Process Memory(pid_%d_*)\\%s' % (pid, kind)
            if pdh.PdhAddEnglishCounterW(query, ctypes.c_wchar_p(path), None,
                                         ctypes.byref(counter)) != 0:
                return None
            counters.append(counter)
        status = pdh.PdhCollectQueryData(query)
        if status == no_data:
            return 0, 0
        if status != 0:
            return None
        totals = []
        for counter in counters:
            size, count = wintypes.DWORD(0), wintypes.DWORD(0)
            status = pdh.PdhGetFormattedCounterArrayW(counter, fmt_large, ctypes.byref(size),
                                                      ctypes.byref(count), None)
            if status != more_data:
                totals.append(0)
                continue
            buf = ctypes.create_string_buffer(size.value)
            if pdh.PdhGetFormattedCounterArrayW(counter, fmt_large, ctypes.byref(size),
                                                ctypes.byref(count), buf) != 0:
                return None
            items = ctypes.cast(buf, ctypes.POINTER(_Item * count.value)).contents
            totals.append(sum(i.FmtValue.largeValue for i in items if i.FmtValue.CStatus in (0, 1)))
        return totals[0], totals[1]
    except Exception as e:
        logger.debug(f"the GPU process counters could not be read: {e}")
        return None
    finally:
        pdh.PdhCloseQuery(query)


def mode_footprint_gb(mode: str, pid: Optional[int] = None) -> Optional[float]:
    """What the process ``pid`` (default: this one) holds where ``mode`` puts it, in GB: the peak a
    worker reports with its runs (VRAMManager.record_mode_measurement), which the ladder reads.
      * 'cpu': system RAM, its peak working set (7b: 182 MiB for the speech labeller);
      * 'igpu': system RAM too, its peak working set plus the shared GPU memory the integrated GPU
        took from RAM (7b: 280 + 129 MiB);
      * any other mode: NVIDIA memory, its dedicated GPU memory, the whole process (the 160 MiB the
        labeller's budget states).
    None when it cannot be read here (off Windows only the 'cpu' figure is read): nothing guessed."""
    working_set = _peak_working_set_bytes(pid)
    if mode == 'cpu':
        return None if working_set is None else working_set / (1024 ** 3)
    gpu = _gpu_process_memory_bytes(pid)
    if gpu is None:
        return None
    dedicated, shared = gpu
    if mode == 'igpu':
        return None if working_set is None else (working_set + shared) / (1024 ** 3)
    return dedicated / (1024 ** 3)


def _nvidia_driver_supports_cuda12(driver_version: Optional[str]) -> bool:
    """True when an nvidia-smi driver_version is new enough for CUDA 12.

    Unparseable / None -> True (fail-safe: never demote a GPU we can't measure).
    """
    if not driver_version:
        return True
    try:
        parts = str(driver_version).strip().split(".")
        num = float(f"{parts[0]}.{parts[1]}") if len(parts) >= 2 else float(parts[0])
    except (ValueError, IndexError):
        return True
    floor = _CUDA12_MIN_DRIVER_WIN if sys.platform == "win32" else _CUDA12_MIN_DRIVER_LINUX
    return num >= floor


_CUDA_VERSION_RE = re.compile(r"CUDA Version:\s*([0-9]+\.[0-9]+)")


def nvidia_smi_cuda_version(text: Optional[str]) -> Optional[str]:
    """The "CUDA Version: X.Y" the plain nvidia-smi header prints (the
    highest CUDA version the driver runs), as 'X.Y', or None when the text
    has no such line.  The one parser of that line: driver_cuda_level below
    and Nunba's desktop/ai_installer.py (_nvidia_cuda_readiness) read it
    here."""
    m = _CUDA_VERSION_RE.search(text or "")
    return m.group(1) if m else None


# driver_cuda_level's answers by driver version ('591.44' -> '13.1').  The
# level changes only with the driver.
_DRIVER_CUDA_LEVELS: Dict[str, Optional[str]] = {}


def driver_cuda_level() -> Optional[str]:
    """The highest CUDA version the NVIDIA driver runs ('13.1'), or None when
    no NVIDIA driver version is known (detect_gpu) or the level cannot be
    read.

    Not part of detect_gpu(): ``--query-gpu`` has no field for it, so it
    costs a second nvidia-smi run, and only an install asks for it (Nunba's
    choice of a torch build, tts.package_installer.gpu_torch_builds).  Read
    once per driver version; a run that fails or times out is not
    remembered, so the next ask tries again.
    """
    driver = (vram_manager.detect_gpu() or {}).get("driver_version")
    if not driver:
        return None
    if driver in _DRIVER_CUDA_LEVELS:
        return _DRIVER_CUDA_LEVELS[driver]
    from core.subprocess_safe import run_bounded
    try:
        result = run_bounded([_resolve_nvidia_smi()], timeout=_nvidia_smi_timeout())
    except Exception as e:
        logger.debug(f"nvidia-smi CUDA level not read: {e}")
        return None
    if result.returncode != 0:
        return None
    level = nvidia_smi_cuda_version(result.stdout)
    _DRIVER_CUDA_LEVELS[driver] = level
    return level


def _nvidia_smi_timeout() -> float:
    """Seconds an nvidia-smi run may take (HEVOLVE_NVIDIA_SMI_TIMEOUT, 15 by
    default); see detect_gpu for why it is this long."""
    return float(os.environ.get('HEVOLVE_NVIDIA_SMI_TIMEOUT', '15'))


_NVIDIA_SMI_PATH: Optional[str] = None


def _resolve_nvidia_smi() -> str:
    """Return the nvidia-smi executable to run: PATH first, then (Windows) the
    DriverStore + the classic NVSMI folder.

    Some driver installs (seen on a 940MX) ship nvidia-smi ONLY inside the
    DriverStore, NOT on PATH — without this fallback detect_gpu hits
    FileNotFoundError and reports "no GPU", so the card is invisible and the UI
    cannot surface a "driver too old — update it" suggestion.  Cached (module
    global) so the DriverStore glob runs at most once.  Falls back to the bare
    name so the FileNotFoundError branch still works when there is genuinely no
    NVIDIA GPU.
    """
    global _NVIDIA_SMI_PATH
    if _NVIDIA_SMI_PATH is not None:
        return _NVIDIA_SMI_PATH
    import shutil
    found = shutil.which("nvidia-smi")
    if not found and sys.platform == "win32":
        import glob
        for pattern in (
            r"C:\Windows\System32\nvidia-smi.exe",
            r"C:\Windows\System32\DriverStore\FileRepository\nv*\nvidia-smi.exe",
            r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
        ):
            hits = glob.glob(pattern)
            if hits:
                found = hits[0]
                break
    _NVIDIA_SMI_PATH = found or "nvidia-smi"
    return _NVIDIA_SMI_PATH


def _win_gpu_vram_gb_from_registry() -> float:
    """Best-effort TRUE VRAM (GB) for the largest display adapter, read from the
    Windows registry ``HardwareInformation.qwMemorySize``.

    This exists because WMI's ``Win32_VideoController.AdapterRAM`` is a 32-bit
    value that WRAPS at 4 GB, so an 8 GB card can report ~0. The registry value
    is 64-bit and does not wrap, so it is used as a FLOOR under the WMI reading
    below. Without it the WMI path silently under-reports every card >= 4 GB and
    recommend_for_hardware() then picks a model smaller than the box can run.

    Ported from Nunba's desktop/ai_installer.py so there is ONE implementation.
    HARTOS cannot import Nunba (the dependency runs the other way: Nunba bundles
    core/, integrations/ and security/), so the canonical home is here and
    ai_installer delegates to it.

    Returns the largest adapter memory found, or 0.0 when unavailable. Pure
    read, never raises.
    """
    if sys.platform != "win32":
        return 0.0
    try:
        import winreg
    except Exception:
        return 0.0
    best_bytes = 0
    roots = (
        r"SYSTEM\CurrentControlSet\Control\Video",
        r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}",
    )
    for root in roots:
        try:
            base = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, root)
        except OSError:
            continue
        try:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(base, i)
                except OSError:
                    break
                i += 1
                for leaf in (sub + r"\0000", sub):
                    try:
                        k = winreg.OpenKey(base, leaf)
                    except OSError:
                        continue
                    try:
                        for val_name in ("HardwareInformation.qwMemorySize",
                                         "HardwareInformation.MemorySize"):
                            try:
                                v, _t = winreg.QueryValueEx(k, val_name)
                            except OSError:
                                continue
                            if isinstance(v, bytes):
                                v = int.from_bytes(v, "little") if v else 0
                            try:
                                v = int(v)
                            except (TypeError, ValueError):
                                v = 0
                            if v > best_bytes:
                                best_bytes = v
                    finally:
                        k.Close()
        finally:
            base.Close()
    return round(best_bytes / (1024 ** 3), 1) if best_bytes else 0.0


# The ledger row the chat model's server books once it is up (Nunba's
# llama_config.book_llm_vram, ModelOrchestrator.LLM_VRAM_KEY), and the
# budget row that sizes it before then.
LLM_LEDGER_KEY = 'llm'
LLM_BUDGET_KEY = 'llm_main'


def _ledger_key(tool_name: str) -> str:
    """The ledger row ``tool_name`` books its GPU room under: the chat model's budget row books
    as LLM_LEDGER_KEY (llm_reserve_gb and free_vram_for read the same pair); any other tool under
    its own name."""
    return LLM_LEDGER_KEY if tool_name == LLM_BUDGET_KEY else tool_name

# Where the chat model is.  UNKNOWN: nobody has said (a node with a remote
# chat model, central, a test).  PENDING_GPU: a start that lands on the GPU
# is under way and its server is not up yet, the only state that holds room
# back.  ON_GPU: its server is up there, and measured free VRAM shows it.
# NOT_ON_GPU: it runs on the CPU or elsewhere.
LLM_PLACEMENT_UNKNOWN = 'unknown'
LLM_PLACEMENT_PENDING_GPU = 'pending_gpu'
LLM_PLACEMENT_ON_GPU = 'on_gpu'
LLM_PLACEMENT_NOT_ON_GPU = 'not_on_gpu'


class _AllocationLedger(dict):
    """tool -> GB reserved, plus a revision that moves on every real change.

    A load or unload is the state transition that makes a cached GPU
    reading wrong (see refresh_gpu_info for the measured spawn case, and
    detect_gpu for the load case), and this dict is the manager's own
    record of those transitions.  Its writers do not all go through
    allocate()/release(): ModelOrchestrator._release_vram pops rows, and
    Nunba's llama_config writes/pops the 'llm' row directly.  So the
    revision is kept in the dict itself, where every writer lands.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.changed_seq: int = 0

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.changed_seq += 1

    def __delitem__(self, key):
        super().__delitem__(key)
        self.changed_seq += 1

    def pop(self, key, *default):
        present = key in self
        value = super().pop(key, *default)
        if present:
            self.changed_seq += 1
        return value

    def popitem(self):
        item = super().popitem()
        self.changed_seq += 1
        return item

    def clear(self):
        if self:
            self.changed_seq += 1
        super().clear()

    def update(self, *args, **kwargs):
        super().update(*args, **kwargs)
        self.changed_seq += 1

    def setdefault(self, key, default=None):
        if key not in self:
            self.changed_seq += 1
        return super().setdefault(key, default)


class VRAMManager:
    """GPU memory tracking and allocation decisions."""

    def __init__(self):
        self._allocations: Dict[str, float] = _AllocationLedger()  # tool → GB reserved
        self._gpu_info: Optional[Dict] = None
        self._gpu_info_ts: float = 0.0  # timestamp of last nvidia-smi call
        self._gpu_info_seq: int = 0     # ledger revision the memo was read at
        # None = not yet checked; True = neither nvidia-smi nor rocm-smi is on PATH,
        # so the vendor probes are skipped PERMANENTLY (see detect_gpu). Survives the
        # `refresh_gpu_info` TTL reset on purpose — that reset is what let the
        # fork/exec storm restart every cycle on accelerator-less hosts.
        self._vendor_tools_absent: Optional[bool] = None
        # True once no Vulkan loader was found (vulkan_present): latched for the process, as
        # the vendor tools' absence is.
        self._vulkan_absent: bool = False
        # Bundled mode: GPU state is stable (one model loaded at startup).
        # Poll every 120s not 30s to reduce subprocess overhead.
        _bundled = os.environ.get('NUNBA_BUNDLED') == '1'
        self._refresh_ttl: float = 120.0 if _bundled else 30.0
        # Serializes allocate() + can_fit() so two concurrent model loads
        # can't both pass can_fit() and overcommit the GPU.  Previously
        # an atomic-less read-modify-write across _allocations on hot
        # path (TOCTOU: read free → read budget → mutate dict).  Under
        # a cold startup with parallel LLM + TTS + VLM spawns, both
        # could see 5GB free, both think 4GB fits, both allocate → 8GB
        # claimed on a 5GB device → CUDA OOM.
        import threading as _threading  # noqa: E402  (runtime deferred)
        self._alloc_lock = _threading.RLock()

        # The starts under way, by ledger key: one entry per start, the
        # MODE_LADDER mode it said (None: it said none).  The one record of "a
        # start of this row is under way" for the chat model (llm_start_began ..
        # llm_start_ended, its key LLM_LEDGER_KEY) and every other row
        # (start_began .. start_ended, #305): each other row holds its whole
        # booking in llm_reserve_gb until its last start has ended (#324).
        self._starts_under_way: Dict[str, List[Optional[str]]] = {}
        # The MODE_LADDER['llm_main'] mode of the last start of the chat model that served
        # (llm_mode); where it goes follows from it and the starts under way (llm_placement).
        # None: no start in this process has served.
        self._llm_mode: Optional[str] = None
        # The free VRAM the chat model's server was spawned onto (its own fresh read) and the
        # other ledger rows then (llm_spawn_began).  None: no spawn said, the whole room is held.
        self._llm_spawn_free: Optional[float] = None
        self._llm_spawn_rows: Dict[str, float] = {}

        # Measured VRAM usage telemetry: tool → actual model_size_gb seen
        # after a successful load.  Populated via record_actual_usage() —
        # worker subprocesses self-report post-load GPU usage, parent
        # stores the value and uses it in preference to the VRAM_BUDGETS
        # estimate the next time the tool is considered.  Enables
        # conservative stub budgets (e.g. new OmniVoice at 3.0 GB) to
        # auto-tighten after the first real load without a code change.
        self._measured: Dict[str, float] = {}
        # The VRAM_BUDGETS row each post-load reading was taken under (_load_reading).
        self._measured_declared: Dict[str, Optional[List[float]]] = {}
        # Per-(model, mode) measurements: "tool@mode" -> {'peak_gb': max seen, 'rtf': last N}.
        self._modes: Dict[str, Dict[str, Any]] = {}
        self._measured_path = self._resolve_measured_path()
        self._load_measured()

    # ── Measured-usage telemetry ─────────────────────────────────

    @staticmethod
    def _resolve_measured_path():
        from pathlib import Path
        # Prefer the project agent_data dir, fall back to ~/.hevolve
        cwd_path = Path.cwd() / 'agent_data' / 'vram_measured.json'
        try:
            cwd_path.parent.mkdir(parents=True, exist_ok=True)
            return cwd_path
        except Exception:
            fallback = Path.home() / '.hevolve' / 'vram_measured.json'
            fallback.parent.mkdir(parents=True, exist_ok=True)
            return fallback

    def _load_measured(self) -> None:
        import json
        try:
            if self._measured_path.exists():
                data = json.loads(
                    self._measured_path.read_text(encoding='utf-8')
                )
                self._measured = {
                    str(k): float(v)
                    for k, v in data.items()
                    if isinstance(v, (int, float)) and v > 0
                }
                declared_by = data.get(_MEASURED_DECLARED_KEY)
                self._measured_declared = {
                    str(k): [float(x) for x in v]
                    for k, v in (declared_by.items() if isinstance(declared_by, dict) else ())
                    if isinstance(v, list)}
                modes = data.get(_MODES_KEY)
                if isinstance(modes, dict):
                    # Row by row: one malformed row is skipped, never the whole file (review
                    # rv_lowvram D: a bad row emptied every model's measurement, and the next
                    # persist wrote that loss back).
                    self._modes = {}
                    for k, v in modes.items():
                        try:
                            rtf = v.get('rtf') or []
                            declared = v.get('declared')
                            row = {
                                'peak_gb': float(v.get('peak_gb') or 0.0),
                                'rtf': [float(x) for x in rtf
                                        if isinstance(x, (int, float)) and x > 0][-RTF_SAMPLES:],
                                # The load these were measured under (_mode_row); None for a
                                # row written before rows carried it.
                                'declared': ([float(x) for x in declared]
                                             if isinstance(declared, list) else None)}
                            # A start found no device of this mode's kind under this Vulkan
                            # loader (_mode_absent).  Kept, or every restart of the app would
                            # cost one more refused start (hartos-91, d10 placement Rev 3).
                            absent = v.get('absent')
                            if isinstance(absent, list):
                                row['absent'] = [int(x) for x in absent]
                            # The part of the model's 'gpu' need this mode leaves off the GPU
                            # (record_mode_measurement share_gb).
                            share = v.get('share_gb')
                            if isinstance(share, (int, float)) and share > 0:
                                row['share_gb'] = float(share)
                            self._modes[str(k)] = row
                        except (AttributeError, TypeError, ValueError) as e:
                            logger.debug(f"VRAM measured: mode row {k!r} skipped: {e}")
        except Exception as e:
            logger.debug(f"VRAM measured load failed (ignoring): {e}")
            self._measured = {}

    def _persist_measured(self) -> None:
        """Atomic JSON write — tmp-then-rename so we can't half-write."""
        import json
        try:
            tmp = self._measured_path.with_suffix('.json.tmp')
            tmp.write_text(
                json.dumps({**self._measured, _MODES_KEY: self._modes,
                            _MEASURED_DECLARED_KEY: self._measured_declared}, indent=2),
                encoding='utf-8',
            )
            tmp.replace(self._measured_path)
        except Exception as e:
            logger.debug(f"VRAM measured persist failed: {e}")

    def record_actual_usage(self, tool_name: str, measured_gb: float) -> None:
        """Worker-reported post-load GPU usage.

        Called from ToolWorker._wait_ready after parsing the worker's
        '__WORKER_VRAM_GB__ <n>' marker.  Values are persisted so the
        measurement survives restarts and tightens the budget used by
        can_fit() / allocate() on subsequent loads.

        Safety rails:
          - Ignore non-positive values (worker emits 0.0 when it can't
            measure — e.g. CPU-only, Metal, broken nvidia-smi).
          - Clamp to [0.1, 64.0] GB — protects against obviously bad
            telemetry (negative deltas from concurrent workers, runaway
            leaks).
          - Compare vs VRAM_BUDGETS declared size — log a prominent
            warning if measured > declared * 1.5 (the declared budget
            is wrong and won't fit on the target GPU class).
        """
        with self._alloc_lock:
            if not tool_name or measured_gb is None:
                return
            try:
                gb = float(measured_gb)
            except (TypeError, ValueError):
                return
            if gb <= 0 or gb > 64.0:
                logger.debug(
                    f"VRAM measurement for {tool_name} out of range ({gb}) — ignored"
                )
                return
            prev = self._measured.get(tool_name)
            self._measured[tool_name] = round(gb, 2)
            self._measured_declared[tool_name] = _declaration(tool_name)
            self._persist_measured()

            declared = VRAM_BUDGETS.get(tool_name)
            if declared and gb > declared[1] * 1.5:
                logger.warning(
                    f"{tool_name} measured {gb:.1f} GB — 50%+ over declared "
                    f"{declared[1]:.1f} GB.  Consider raising VRAM_BUDGETS.  "
                    f"can_fit() books this reading until {tool_name}'s VRAM_BUDGETS "
                    f"row changes; a changed row is booked as declared until its next load."
                )
            elif prev is None:
                logger.info(
                    f"{tool_name}: first measured VRAM = {gb:.2f} GB "
                    f"(budget was {declared[1] if declared else '—'} GB)"
                )

    def get_effective_budget(
        self,
        tool_name: str,
    ) -> Optional[Tuple[float, float]]:
        """Return (min_vram_gb, model_size_gb) using measured value if any.

        Measurement is tighter than the declared budget in the common case
        (stub budget is conservative), so we swap in the measured
        model_size.  When the measurement exceeds the declared model_size
        we honor the measurement — the tool really does need that much.

        min_vram (headroom) is never lowered below the declared minimum,
        because overhead like activation buffers is not captured in the
        static post-load measurement.
        """
        declared = VRAM_BUDGETS.get(tool_name)
        if not declared:
            return None
        measured_size = self._load_reading(tool_name)
        # A request's peak (the 'gpu' mode's, record_mode_measurement) counts when it is larger
        # than what is booked now: the post-load reading misses a clip's activations.  Live
        # 2026-11-30 the phonetic worker read 1.18 GB at load and held 1663 MiB after clips, and
        # booked at the load reading it filled the card beside the chat model.  A peak only ever
        # raises a booking: the face's 0.535 GB peak is torch's allocator without the CUDA
        # context, under both its declared size and its post-load reading.
        peak, _rtf = self.mode_measurement(tool_name, 'gpu')
        if peak is not None and peak > (declared[1] if measured_size is None else measured_size):
            measured_size = peak
        if measured_size is None:
            return declared
        min_vram, _declared_size = declared
        # Require at least measured_size + 0.3 GB overhead headroom
        effective_min = max(min_vram, measured_size + 0.3)
        return (effective_min, measured_size)

    def get_measured_usage(self) -> Dict[str, float]:
        """Return a copy of current measured-usage telemetry (tool → GB)."""
        return dict(self._measured)

    def record_mode_measurement(self, tool_name: str, mode: str,
                                peak_gb: Optional[float] = None,
                                rtf: Optional[float] = None,
                                absent: bool = False,
                                share_gb: Optional[float] = None) -> None:
        """A run of ``tool_name`` in ``mode`` on this machine: its peak (the MAX seen is kept; CUDA
        memory for a CUDA mode, system RAM for 'igpu' and 'cpu': mode_footprint_gb) and its
        real-time factor (the last RTF_SAMPLES are kept; for a live face the minimum decides an
        offload mode, the second-best run (_live_enough) the 'gpu' and 'igpu' modes).
        Out-of-range values are ignored, as record_actual_usage ignores them.

        ``absent``: a start in ``mode`` found no device of its kind here (an 'igpu' start whose
        Vulkan device list holds no integrated GPU).  The row keeps the Vulkan loader's stamp
        (vulkan_present), and the ladder passes the mode over while the stamp is unchanged
        (_mode_absent): a driver install or update changes it, and the mode is tried again.  A
        run in the mode clears the mark.  Kept with the speeds and peaks, in the same store.

        ``share_gb``: the part of the model's 'gpu' need that ``mode`` leaves off the GPU, read on
        this machine (the latest reading is kept, as the file it is read from can be replaced).  For
        the chat model's 'cpu_projector': its projector file plus the projector compute buffer its
        server logged at a GPU start, recorded by Nunba's spawn.  mode_need_gb reads it."""
        if not tool_name or not mode:
            return
        stamp = self.vulkan_present() if absent else None
        with self._alloc_lock:
            entry = self._mode_row(tool_name, mode)
            if entry is None:
                # First run of this load (for 'gpu': a new declaration, or a row written
                # before rows carried one): its readings start over (_mode_row).
                entry = self._modes[f"{tool_name}@{mode}"] = {'peak_gb': 0.0, 'rtf': []}
                if mode == 'gpu':
                    entry['declared'] = _declaration(tool_name)
            ran = False
            if isinstance(peak_gb, (int, float)) and 0 < peak_gb <= 64.0:
                entry['peak_gb'] = round(max(entry['peak_gb'], float(peak_gb)), 3)
                ran = True
            if isinstance(rtf, (int, float)) and 0 < rtf <= 100.0:
                entry['rtf'] = (entry['rtf'] + [round(float(rtf), 3)])[-RTF_SAMPLES:]
                ran = True
            if absent and stamp:
                entry['absent'] = [int(x) for x in stamp]
            elif ran:
                entry.pop('absent', None)
            if isinstance(share_gb, (int, float)) and 0 < share_gb <= 64.0:
                entry['share_gb'] = round(float(share_gb), 6)
            self._persist_measured()

    def _load_reading(self, tool_name: str) -> Optional[float]:
        """``tool_name``'s post-load reading (record_actual_usage), or None when it was taken
        under another VRAM_BUDGETS row or before readings carried one: the same rule as a 'gpu'
        mode row (_mode_row), for the same reason.  An fp32-era 1.18 GB reading booked under
        phonetic's fp16 row (1.2, 0.65) asked for 1.48 GB free, so in the tight 7 GB regime the
        first fp16 start was refused and no fp16 reading ever replaced it (review of 64aefb15f,
        F1).  Until the new load is read, the tool is booked by its declaration."""
        if not _same_load(self._measured_declared.get(tool_name), tool_name):
            return None
        return self._measured.get(tool_name)

    def _mode_row(self, tool_name: str, mode: str) -> Optional[Dict[str, Any]]:
        """The kept readings of ``tool_name`` in ``mode``, or None when there are none for the
        load the code declares today.

        A 'gpu' row belongs to the GPU load it was measured under, and the tool's VRAM_BUDGETS
        declaration is the code's own statement of that load: whoever changes how a model loads
        on the GPU changes it (aa81bfb4f: phonetic fp32 -> fp16, (2.0, 1.3) -> (1.2, 0.65)).  A
        'gpu' row measured under another declaration, or written before rows carried one, is
        another load's: its MAX-kept peak would keep booking the old load forever (review of
        aa81bfb4f), so it is not read, and the next run measures again.  Other modes' rows are
        not scoped: the declaration states the GPU load and says nothing about CPU speed (for
        phonetic the CPU stays fp32), and dropping a CPU speed would let an unmeasured CPU take
        live turns (cpu_keeps_up) against the owner's 11-30 rule (hartos-91, 12-01).

        LIMIT: the declaration is a proxy for "the GPU load changed".  A load change made
        without editing VRAM_BUDGETS (a weight or quant swap, a driver change) keeps the old
        peak; VRAM_BUDGETS' own comment asks for the edit."""
        entry = self._modes.get(f"{tool_name}@{mode}")
        if not entry:
            return None
        if mode == 'gpu' and not _same_load(entry.get('declared'), tool_name):
            return None
        return entry

    def mode_measurement(self, tool_name: str, mode: str
                         ) -> Tuple[Optional[float], Optional[float]]:
        """(peak_gb, rtf) measured for ``tool_name`` in ``mode`` here, or None for each one not
        measured yet.  rtf is the minimum of the kept runs."""
        entry = self._mode_row(tool_name, mode) or {}
        peak = entry.get('peak_gb') or None
        runs = entry.get('rtf') or []
        return peak, (min(runs) if runs else None)

    def cpu_keeps_up(self, tool_name: str) -> bool:
        """True when ``tool_name`` hears at real time or better on this machine's CPU: its typical
        'cpu' speed (typical_rtf, the median once MIN_RUNS_FOR_SPEED runs are kept) is at least
        LIVE_RTF; or it is not measured enough yet, so its own runs there measure it; or the hourly
        retry is open (_speed_probe_open), so a reading taken while the CPU was busy is not kept
        for good.  Read by the catalog's fit for a row tagged 'cpu-when-live', which puts it on
        the CPU while the CPU keeps up (ModelEntry.matches_compute).  Owner 2026-11-30: "any AI
        inference in CPU which is not realtime shd not be used for a realtime task"."""
        rtf = self.typical_rtf(tool_name, 'cpu')
        if rtf is None or rtf >= LIVE_RTF:
            return True
        return self._speed_probe_open(tool_name, 'cpu')

    def _speed_probe_open(self, tool_name: str, mode: str = 'gpu', stamp: bool = True) -> bool:
        """The 'gpu' mode fits but its typical speed is under real time: try it once per
        SPEED_PROBE_EVERY_S anyway, for SPEED_PROBE_WINDOW_S (long enough for the setup's own
        second look), so new runs can replace old readings.  Without a way back, a machine whose
        readings turned slow while it was busy stayed "heard" for good, since the face was never
        run again to measure it (review of the typical-speed gate, 29 Nov).  A reply on a face
        that cannot keep up is still heard by the page's own buffer rule.  In memory only: a
        restart opens it again.  Keyed by (tool, mode): the face retries only its 'gpu' and the
        phonetic model only its 'cpu' (cpu_keeps_up), so their windows are as they were, and the
        speech labeller retries up to three modes, each in a window of its own (hartos-84,
        d10 placement Rev 3)."""
        import time
        now = time.time()
        probe = getattr(self, '_speed_probes', None)
        if probe is None:
            probe = self._speed_probes = {}
        key = (tool_name, mode)
        opened = probe.get(key)
        if opened is not None and now - opened < SPEED_PROBE_WINDOW_S:
            return True
        if opened is None or now - opened >= SPEED_PROBE_EVERY_S:
            if not stamp:
                return True
            probe[key] = now
            logger.info(f"{tool_name}: its {mode} mode measured under real time here; trying it "
                        f"once more to measure it again")
            return True
        return False

    def typical_rtf(self, tool_name: str, mode: str) -> Optional[float]:
        """The speed ``tool_name`` usually runs at in ``mode`` here: the median of the kept runs,
        once at least MIN_RUNS_FOR_SPEED are kept; None before that (unmeasured).

        For the CPU rule (cpu_keeps_up); the live 'gpu' gate asks _live_enough.  The minimum let
        one slow run decide:
        a face made while the chat model wrote the next message, or the first run of a cold model
        (the warm session after setup), measured under real time, the gpu mode was then skipped,
        nothing else qualified, the face was never set up again, and no new run could replace the
        reading: every video turn on that machine was heard for good (critic review, 29 Nov).  A
        machine that really runs under real time still measures so in most of its runs."""
        runs = sorted((self._mode_row(tool_name, mode) or {}).get('rtf') or [])
        if len(runs) < MIN_RUNS_FOR_SPEED:
            return None
        mid = len(runs) // 2
        return runs[mid] if len(runs) % 2 else (runs[mid - 1] + runs[mid]) / 2

    def _live_enough(self, tool_name: str, mode: str, stamp: bool = True) -> bool:
        """``mode`` may take a live turn: two of its kept runs reached real time (the second-best
        run); or it is not measured enough yet (MIN_RUNS_FOR_SPEED), so its first runs measure it;
        or its hourly retry is open (_speed_probe_open).  The 'gpu' mode's rule, for any mode that
        is judged the same way (the integrated GPU), so the rule is not copied.

        Not the median (typical_rtf): a run shares the card with whatever else runs then, and
        sharing only ever makes it slower, so the fast runs are what the card can do.  On the
        desktop, 17 Dec 2026, the face made 37.4 fps while the chat model was quiet and 17.1 fps
        while it wrote (it needs 25); three slow runs of five refused it with memory free (#316).
        Two runs, not one: one reading covers a few seconds of one reply.  A reply made while the
        card is shared can still lag its voice; that is the cost.  The CPU rule (cpu_keeps_up,
        owner 30 Nov) still reads the typical run."""
        runs = sorted((self._mode_row(tool_name, mode) or {}).get('rtf') or [])
        if len(runs) < MIN_RUNS_FOR_SPEED or runs[-2] >= LIVE_RTF:
            return True
        return self._speed_probe_open(tool_name, mode, stamp=stamp)

    def _mode_keeps_live(self, tool_name: str, mode: str, stamp: bool = True) -> bool:
        """The speed half of a live ask of ``mode``: 'gpu' and 'igpu' by _live_enough, 'cpu' by
        the CPU rule (cpu_keeps_up), any other mode (a CUDA offload) by the minimum of its kept
        runs at real time or better, never guessed.  ``stamp`` False ('gpu' and 'igpu' only; the
        CPU rule always stamps): an hourly retry that is due answers True without being opened,
        for a caller that only asks (live_turn_can_use_gpu_room, which never asks 'cpu')."""
        if mode in ('gpu', 'igpu'):
            return self._live_enough(tool_name, mode, stamp=stamp)
        if mode == 'cpu':
            return self.cpu_keeps_up(tool_name)
        _peak, rtf = self.mode_measurement(tool_name, mode)
        return rtf is not None and rtf >= LIVE_RTF

    def live_turn_can_use_gpu_room(self, tool_name: str) -> bool:
        """True when a live turn of ``tool_name`` could run in GPU room made for it: one of its
        CUDA modes (MODE_LADDER, not 'igpu' or 'cpu') keeps real time by the speed half the start
        asks (_mode_keeps_live).  A tool with no ladder is not judged here (True).  Asked before
        room is made, so a start the speed rule will refuse moves no other model (#319: 17 Dec
        the chat model was restarted twice, 36 s and 27 s, for a face refused at its start).
        Opens no hourly retry: the start does, within its window."""
        modes = MODE_LADDER.get(tool_name)
        if not modes:
            return True
        return any(self._mode_keeps_live(tool_name, m, stamp=False)
                   for m in modes if m not in ('igpu', 'cpu'))

    def vulkan_present(self) -> Optional[Tuple[int, int]]:
        """The Vulkan loader's (size, mtime_ns) when a GPU driver installed one here, else None.

        A plain file check (_vulkan_loader_paths): no native code is loaded.  A negative is
        latched for the process, as the vendor tools' absence is (_probe_gpu).  The stamp is what
        an absent mark keeps (record_mode_measurement): a driver install or update changes it.

        A loader is a driver, not a device: every NVIDIA desktop has vulkan-1.dll and no
        integrated GPU.  Only the worker can see a device's kind, so the worker decides and
        records a miss.  Nunba has two detectors that are not reused here, for that reason and
        for layering (HARTOS does not import Nunba, see get_allocations_display):
        desktop/ai_installer.py (~183-321, NVIDIA to cuda, AMD or Intel to vulkan) and
        llama/llama_installer.py (~541-617).  Both detect a vendor or a driver, not a device of
        kind IGPU."""
        if self._vulkan_absent:
            return None
        for path in _vulkan_loader_paths():
            try:
                found = os.stat(path)
            except OSError:
                continue
            return int(found.st_size), int(found.st_mtime_ns)
        self._vulkan_absent = True
        logger.info("no Vulkan loader on this system; integrated-GPU modes are passed over "
                    "for the life of this process")
        return None

    def _mode_absent(self, tool_name: str, mode: str, stamp: Tuple[int, int]) -> bool:
        """A start in ``mode`` found no device of its kind under the Vulkan loader whose stamp is
        ``stamp`` (record_mode_measurement(absent=True)); a changed loader is tried again."""
        entry = self._mode_row(tool_name, mode) or {}
        return entry.get('absent') == [int(x) for x in stamp]

    def _ram_covers(self, tool_name: str, mode: str, free_ram_gb: Optional[float]) -> bool:
        """The system RAM free now covers ``mode``'s footprint: its measured peak
        (record_mode_measurement; for 'igpu' the working set plus the shared GPU memory, both
        system RAM: mode_footprint_gb), else the model's declared RAM (its catalog row's ram_gb:
        nothing guessed), plus MODE_HEADROOM_GB.  Owner 12-02 09:14: "understanding what's the
        usage for the running system and ... the new model's memory footprint".

        A mode that moves a share of the model off the GPU (record_mode_measurement share_gb: the
        chat model's 'cpu_projector') takes that share in RAM, so the share is its footprint
        (projector_offload.md D5: the first CPU encode failed, "failed to allocate CPU buffer of
        size 672405504", while RAM was short)."""
        if free_ram_gb is None:
            return False
        share = (self._mode_row(tool_name, mode) or {}).get('share_gb')
        if share:
            return free_ram_gb >= share + MODE_HEADROOM_GB
        peak, _rtf = self.mode_measurement(tool_name, mode)
        if peak is None:
            peak = _declared_ram_gb(tool_name)
            if peak is None:
                return False
        return free_ram_gb >= peak + MODE_HEADROOM_GB

    # ── GPU Detection ────────────────────────────────────────────

    def _memo_is_current(self) -> bool:
        """The cached reading is usable only if nothing was loaded or
        unloaded since it was taken.  MEASURED 2026-09-16 (live app, PID
        26452): llama-server booked ``_allocations['llm'] = 2.84`` after
        its health check, and a pre-load reading of 7.5 GB free, 40 s old
        and inside the 120 s TTL, was what the next STT/TTS selection saw.
        The ledger revision is the record of that transition."""
        return (self._gpu_info is not None
                and self._gpu_info_seq == self._allocations.changed_seq)

    def detect_gpu(self) -> Dict:
        """Detect GPU and return info dict.

        Priority: nvidia-smi (no deps) → PyTorch (if already loaded) → macOS Metal.
        Returns: {name, total_gb, free_gb, cuda_available}

        Memoised: the probe re-runs only when the memo predates the last
        allocation change (_memo_is_current); refresh_gpu_info adds the
        TTL on top.  The revision is read BEFORE the probe so a change
        that lands while nvidia-smi runs still invalidates the result.
        """
        if self._memo_is_current():
            return self._gpu_info
        seq = self._allocations.changed_seq
        info = self._probe_gpu()
        self._gpu_info_seq = seq
        return info

    def _probe_gpu(self) -> Dict:
        """Run the vendor probes and store the result in the memo."""
        # ── ABSENT VENDOR TOOLS ARE A PERMANENT FACT — never re-probe them ──────
        # (2026-08-12 real-HW finding on an Intel-only laptop.) `refresh_gpu_info`
        # nulls `_gpu_info` every TTL, so WITHOUT this guard the full probe re-ran
        # forever: three resident services (hart-backend, hart-liquid-ui,
        # hart-agent-daemon) each fork/exec'd `nvidia-smi` AND `rocm-smi`, both
        # raised FileNotFoundError, both were swallowed to a WARNING with a full
        # traceback, and it repeated every refresh — MEASURED at 160 swallowed
        # FileNotFoundErrors in 10 minutes on one box. That is a fork/exec storm and
        # a journal flood on a machine that is already thermally throttled (every
        # avoidable wakeup is heat), and it buries real errors in noise.
        #
        # A binary that is not on PATH does not appear at runtime, so the negative is
        # cached PERMANENTLY here (not TTL'd) and the probes are skipped outright.
        # `shutil.which` is a pure PATH stat — no subprocess, no timeout, no zombie.
        # Logged ONCE per process at INFO (never swallowed silently): the operator
        # sees exactly which accelerators are absent and that we stopped looking.
        if self._vendor_tools_absent is None:
            import shutil
            missing = [t for t in ("nvidia-smi", "rocm-smi") if shutil.which(t) is None]
            self._vendor_tools_absent = (len(missing) == 2)
            if self._vendor_tools_absent:
                logger.info(
                    "detect_gpu: no vendor GPU tools on PATH (%s) — this host has no "
                    "NVIDIA/AMD accelerator; caching that verdict and SKIPPING the "
                    "probes from now on (they were re-running every refresh)",
                    ", ".join(missing),
                )

        info = {
            "name": None,
            "total_gb": 0.0,
            "free_gb": 0.0,
            "cuda_available": False,
        }

        if self._vendor_tools_absent:
            # Latch the negative so even a TTL refresh cannot restart the storm.
            self._gpu_info = info
            return info

        # run_bounded wraps Popen + explicit pipe close on timeout so the
        # child's _readerthread can't orphan — see core/subprocess_safe.py
        # for the failure mode (2026-04-15 wmic 27-min hang, same class).
        from core.subprocess_safe import run_bounded

        # nvidia-smi can be slow when the GPU is under heavy compute load
        # (driver call queues serialize behind kernel launches, NVML init
        # contends with active CUDA contexts).  5s was too tight on
        # 8GB systems running concurrent VLM benchmarks - hit the
        # subprocess_safe kill-pipes path every cycle and flooded the
        # log.  15s gives slow systems breathing room without leaving
        # zombie nvidia-smi processes around.  Override via env for
        # truly degraded systems.
        _nvsmi_timeout = _nvidia_smi_timeout()

        # 1) nvidia-smi — zero-dependency, works on any NVIDIA GPU system.
        # Resolve the binary (PATH, else DriverStore) so a card whose driver
        # put nvidia-smi only in the DriverStore is still detected + its driver
        # version read — which is what lets the UI say "update your driver".
        try:
            result = run_bounded(
                [_resolve_nvidia_smi(),
                 "--query-gpu=name,memory.total,memory.free,driver_version",
                 "--format=csv,noheader,nounits"],
                timeout=_nvsmi_timeout,
            )
            if result.returncode == 0 and result.stdout.strip():
                line = result.stdout.strip().split("\n")[0]
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 3:
                    total_mb = float(parts[1])
                    free_mb = float(parts[2])
                    # A real NVIDIA GPU on a driver too old for the CUDA-12
                    # runtime (llama.cpp cu12 + torch cu12 TTS/STT) can't load
                    # ANY CUDA build — report it CPU-only so LLM/TTS/STT never
                    # pick a GPU engine that will fail to load (940MX / 2018
                    # driver).  Keep name/total/free for display + guidance.
                    driver_str = parts[3] if len(parts) >= 4 else None
                    driver_ok = _nvidia_driver_supports_cuda12(driver_str)
                    info.update({
                        "name": parts[0],
                        "total_gb": round(total_mb / 1024, 2),
                        "free_gb": round(free_mb / 1024, 2),
                        "cuda_available": driver_ok,
                        "driver_version": driver_str,
                        "driver_cuda_ok": driver_ok,
                    })
                    if driver_ok:
                        logger.info(
                            f"GPU (nvidia-smi): {info['name']} — "
                            f"{info['total_gb']} GB total, {info['free_gb']} GB free"
                        )
                    else:
                        logger.warning(
                            f"GPU {info['name']} present (driver {driver_str}) but "
                            f"too old for the CUDA-12 runtime — inference stays on "
                            f"CPU. Update the NVIDIA driver to enable GPU."
                        )
                    self._gpu_info = info
                    return info
        except FileNotFoundError:
            logger.warning("detect_gpu: swallowed FileNotFoundError", exc_info=True)  # nvidia-smi not on PATH — no NVIDIA GPU or drivers
        except Exception as e:
            logger.debug(f"nvidia-smi failed: {e}")

        # 1b) rocm-smi — AMD GPUs via ROCm.  Same loaded-GPU rationale
        # as nvidia-smi above; honour the same env override.
        try:
            result = run_bounded(
                ["rocm-smi", "--showmeminfo", "vram", "--csv"],
                timeout=_nvsmi_timeout,
            )
            if result.returncode == 0 and result.stdout.strip():
                # Parse CSV output: header line then data lines
                lines = [l.strip() for l in result.stdout.strip().split("\n") if l.strip()]
                for line in lines[1:]:  # skip header
                    parts = [p.strip() for p in line.split(",")]
                    if len(parts) >= 3:
                        try:
                            total_bytes = float(parts[1])
                            used_bytes = float(parts[2])
                            total_gb = round(total_bytes / (1024 ** 3), 2)
                            free_gb = round((total_bytes - used_bytes) / (1024 ** 3), 2)
                            info.update({
                                "name": f"AMD GPU (ROCm)",
                                "total_gb": total_gb,
                                "free_gb": free_gb,
                                "cuda_available": False,
                                "rocm_available": True,
                            })
                            logger.info(
                                f"GPU (rocm-smi): {info['name']} — "
                                f"{info['total_gb']} GB total, {info['free_gb']} GB free"
                            )
                            self._gpu_info = info
                            return info
                        except (ValueError, IndexError):
                            continue
        except FileNotFoundError:
            logger.warning("detect_gpu: swallowed FileNotFoundError", exc_info=True)  # rocm-smi not on PATH — no AMD GPU or ROCm drivers
        except Exception as e:
            logger.debug(f"rocm-smi failed: {e}")

        # 2) PyTorch.  Reached only when a vendor tool is on this machine and
        # its probe above gave nothing (nvidia-smi timing out under load, a
        # driver without nvml.dll): machines with no vendor tool returned
        # earlier.  Until 2026-11-28 torch was always loaded by the time this
        # ran, as a side effect of core's import guard; that side effect is
        # gone (5d5c17dda), so this degraded branch imports torch itself when
        # it is installed.  The cost (about 1.1 GB committed) is paid only
        # here, where the other answer is "no GPU" on a machine that has one.
        _torch_here = "torch" in sys.modules
        if not _torch_here:
            try:
                import importlib.util as _ilu
                _torch_here = _ilu.find_spec("torch") is not None
            except Exception:
                _torch_here = False
        if _torch_here:
            try:
                import torch
                # Detect frozen build torch stub (version 0.0.0, _is_stub=True).
                # Replace with real torch so CUDA detection works across all
                # deployments (Nunba frozen, HART OS standalone, cloud).
                if getattr(torch, '_is_stub', False):
                    import importlib
                    _stale = [k for k in sys.modules if k == 'torch' or k.startswith('torch.')]
                    for _k in _stale:
                        del sys.modules[_k]
                    torch = importlib.import_module('torch')
                    logger.info(f"Replaced torch stub with real torch {torch.__version__}")
                if torch.cuda.is_available():
                    props = torch.cuda.get_device_properties(0)
                    total = props.total_memory / (1024 ** 3)
                    # Free memory on the DEVICE, as the vendor tool reports
                    # it.  memory_allocated() counts this process's tensors
                    # only: with the chat model, the caption model and a face
                    # model in other processes it read "all free" on a full
                    # card, and the next model was booked onto memory that
                    # was not there (review of 4294a58eb).  Where the driver
                    # cannot be asked, free memory is not known, and is
                    # reported as none: the old sum succeeds exactly when
                    # this call fails, so keeping it as the fallback would
                    # bring the over-report back (review of 0e860e667).
                    # get_device_properties above already opened this
                    # process's CUDA context; this call adds none.
                    try:
                        free = torch.cuda.mem_get_info(0)[0] / (1024 ** 3)
                    except Exception:
                        free = 0.0
                    info.update({
                        "name": torch.cuda.get_device_name(0),
                        "total_gb": round(total, 2),
                        "free_gb": round(free, 2),
                        "cuda_available": True,
                    })
                    logger.info(
                        f"GPU (PyTorch): {info['name']} — "
                        f"{info['total_gb']} GB total, {info['free_gb']} GB free"
                    )
                    self._gpu_info = info
                    return info
            except Exception as e:
                logger.debug(f"PyTorch GPU detection failed: {e}")

        # 2b) Windows WMI — last-resort NVIDIA detection. nvidia-smi needs
        # nvml.dll, which is MISSING on partial/old driver installs (seen on a
        # 940MX: nvidia-smi in the DriverStore but nvml.dll absent), so all the
        # probes above fail even though the card is physically present. WMI
        # (Get-CimInstance, via run_bounded — NOT wmic, which can hang for 27min)
        # still reports the adapter name + driver version — enough to say "GPU
        # present but its driver is too old, update it" instead of "no GPU".
        if sys.platform == "win32" and not info.get("name"):
            try:
                result = run_bounded(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                     "$g = Get-CimInstance Win32_VideoController | "
                     "Where-Object { $_.Name -match 'NVIDIA' } | Select-Object -First 1; "
                     "if ($g) { \"$($g.Name)|$($g.DriverVersion)|$($g.AdapterRAM)\" }"],
                    timeout=_nvsmi_timeout,
                )
                if result.returncode == 0 and result.stdout.strip():
                    parts = [p.strip() for p in result.stdout.strip().split("|")]
                    if len(parts) >= 2 and parts[0]:
                        driver_str = parts[1] or None
                        driver_ok = _nvidia_driver_supports_cuda12(driver_str)
                        total_gb = 0.0
                        try:
                            if len(parts) >= 3 and parts[2]:
                                total_gb = round(float(parts[2]) / (1024 ** 3), 2)
                        except (ValueError, TypeError):
                            pass
                        # AdapterRAM is 32-bit and WRAPS at 4 GB, so an 8 GB
                        # card can arrive here as ~0. The registry's 64-bit
                        # qwMemorySize does not wrap; take it as a floor.
                        _reg_gb = _win_gpu_vram_gb_from_registry()
                        if _reg_gb > total_gb:
                            logger.debug(
                                "WMI AdapterRAM reported %.2fGB; registry says "
                                "%.1fGB (AdapterRAM wraps at 4GB) — using registry",
                                total_gb, _reg_gb,
                            )
                            total_gb = _reg_gb
                        info.update({
                            "name": parts[0],
                            "total_gb": total_gb,
                            "free_gb": 0.0,  # WMI can't report free VRAM
                            "cuda_available": driver_ok,
                            "driver_version": driver_str,
                            "driver_cuda_ok": driver_ok,
                            "detected_via": "wmi",
                        })
                        if not driver_ok:
                            logger.warning(
                                f"GPU {info['name']} present (driver {driver_str}, "
                                f"via WMI) but too old for the CUDA-12 runtime — "
                                f"inference stays on CPU. Update the NVIDIA driver "
                                f"to enable GPU."
                            )
                        self._gpu_info = info
                        return info
            except FileNotFoundError:
                logger.debug("WMI GPU detection: powershell not on PATH")
            except Exception as e:
                logger.debug(f"WMI GPU detection failed: {e}")

        # 3) macOS Metal — unified memory architecture, so there's no
        # separate VRAM pool to query the way nvidia-smi/rocm-smi do.
        # System RAM headroom (psutil) is the correct proxy: Metal draws
        # from the same physical pool the CPU uses.  Previously hardcoded
        # total_gb/free_gb to 0.0 ("hard to measure"), which made every
        # downstream can_fit()/get_free_vram()/suggest_offload_mode() check
        # reject EVERY GPU-gated model load on every Mac unconditionally,
        # regardless of how much memory was actually free — surfaced as
        # STT/TTS/LLM catalog entries all failing with "insufficient
        # resources" even on machines with plenty of free RAM.
        if sys.platform == "darwin":
            try:
                import platform

                import psutil
                vm = psutil.virtual_memory()
                info.update({
                    "name": f"Apple Metal ({'Apple Silicon' if platform.machine() == 'arm64' else 'Intel'})",
                    "total_gb": round(vm.total / (1024 ** 3), 2),
                    "free_gb": round(vm.available / (1024 ** 3), 2),
                    "cuda_available": False,
                    "metal_available": True,
                })
            except Exception:
                logger.exception("detect_gpu: swallowed Exception")

        if not info["cuda_available"] and not info.get("metal_available"):
            logger.info("No NVIDIA GPU detected (nvidia-smi not found or no CUDA device)")

        self._gpu_info = info
        return info

    def refresh_gpu_info(self, force: bool = False) -> Dict:
        """Re-detect GPU with TTL cache (avoids nvidia-smi spam from multiple threads).

        ``force=True`` skips the TTL.  A caller that is about to size a model
        against free VRAM, right after another GPU process went away, cannot
        use a cached reading at all -- and the TTL alone will not save it.
        MEASURED 2026-09-10 on the installed build:

            16:19:58,967  GPU (nvidia-smi): 8.0 GB total, 2.98 GB free
            16:20:16      llama-server on :8080 died
            16:21:55,203  Dynamic context size: 4096 (VRAM free=3.0GB, ...)
            16:21:59,261  GPU (nvidia-smi): 8.0 GB total, 7.56 GB free

        The 16:21:55 decision read a 117-second-old sample taken while the
        outgoing server still held 4.5 GB, so 4.76 GB of headroom was seen as
        0.1 GB and the smallest context tier was chosen for the whole process
        lifetime.  117 s is INSIDE the 120 s bundled TTL, so an unforced call
        returns exactly the same stale number: only an explicit force fixes it.
        """
        import time as _t
        now = _t.monotonic()
        if (not force and self._memo_is_current()
                and (now - self._gpu_info_ts) < self._refresh_ttl):
            return self._gpu_info  # recent enough — skip subprocess
        self._gpu_info = None
        result = self.detect_gpu()
        self._gpu_info_ts = _t.monotonic()
        return result

    # ── VRAM queries ─────────────────────────────────────────────

    def get_free_vram(self) -> float:
        """Return free VRAM in GB.

        NVIDIA: nvidia-smi already reports real free VRAM (total - all
        processes) — do NOT subtract our allocations, that double-counts
        and reports 0GB when there's actually GB free, causing false OOM
        decisions.  macOS Metal: free_gb is real available system RAM
        (psutil, see detect_gpu) since it's a unified memory pool — same
        non-double-counting rule applies.
        """
        info = self.detect_gpu()
        if not (info["cuda_available"] or info.get("metal_available")):
            return 0.0
        return info["free_gb"]

    def get_total_vram(self) -> float:
        """Return total VRAM in GB."""
        return self.detect_gpu().get("total_gb", 0.0)

    # ── The chat model's room ───────────────────────────────────

    def llm_start_began(self, mode: str) -> None:
        """Say a start of the chat model is under way, in ``mode``: the
        MODE_LADDER['llm_main'] mode it starts in.  A mode on the GPU (every
        mode but 'cpu_only', HARTOS's word for off the GPU) holds that mode's
        need in llm_reserve_gb while the start is under way, and llm_mode
        answers the mode once the start has served (projector_offload.md B2:
        a restart into 'cpu_projector' holds 'cpu_projector''s room, not the
        whole 4B's).  Called at the decision, before anything else is started
        beside it, so a voice or a face that asks first is told the room is
        spoken for.  Live 28 Nov 2026 19:51 IST (8 GB card): a 3.8 GB voice
        was placed "fit=gpu" at :25.4 with 7.83 GB free, the two
        llama-servers started at :31 on top of it, and the card ran at 7.7
        of 8 GB with audio stuttering.

        Every began has one llm_start_ended, which says the same mode.
        Starts may overlap (boot says one, then each start says one; Nunba
        says it before its start lock): each keeps its own mode, and room is
        held while any GPU one is under way, as much as the largest need
        among them (#324: a 'gpu' spawn still filling the card is not let go
        by a later 'cpu_only' start)."""
        with self._alloc_lock:
            self._starts_under_way.setdefault(LLM_LEDGER_KEY, []).append(mode)

    def llm_start_ended(self, started: bool, mode: Optional[str] = None) -> None:
        """Close one llm_start_began: the start that said ``mode``.
        ``started``: a server is serving, in that mode; llm_mode answers it
        from here.  An end that says no mode, or one no start under way
        said (a last-resort close that cannot know it), ends the start
        lowest on the ladder, so a GPU start's hold is never ended early.
        When the last start under way has ended the hold ends with it,
        whatever the ledger row says (review of 0157e7492: a model switch
        books the row as 0.0, and a hold read off the row alone stayed on
        all session)."""
        with self._alloc_lock:
            starts = self._starts_under_way.get(LLM_LEDGER_KEY)
            if starts:
                ladder = MODE_LADDER.get(LLM_BUDGET_KEY, ())
                ended = mode if mode in starts else max(
                    starts, key=lambda m: ladder.index(m) if m in ladder else len(ladder))
                starts.remove(ended)
                mode = mode or ended
            if started and mode is not None:
                self._llm_mode = mode
            if not starts:
                self._starts_under_way.pop(LLM_LEDGER_KEY, None)
                self._llm_spawn_free = None
                self._llm_spawn_rows = {}

    def start_began(self, tool_name: str) -> bool:
        """Say a start of ``tool_name``'s model is under way: from here until
        start_ended (or release) its whole booking is held in llm_reserve_gb,
        the one figure free_vram_for and ModelOrchestrator.select_best
        subtract, so a placement asked meanwhile does not take the room the
        model is about to fill (#305, installed #52 15 Dec: a face booked
        1.0 GB at 11:49:05 and was loading; Kokoro's next line read 2.25 GB
        free, started on the GPU and grew to 1439 MB beside it).  Starts of
        one row may overlap: it is held until the last has ended.  The chat
        model's starts are said by llm_start_began / llm_start_ended, in the
        same record, so its keys answer False here.
        Returns True when the start was marked, for the caller's
        ``finally: if said: start_ended(...)``.  Call it right before the
        start, after any gate that may return early."""
        key = _ledger_key(tool_name)
        if key == LLM_LEDGER_KEY:
            return False
        with self._alloc_lock:
            self._starts_under_way.setdefault(key, []).append(None)
        return True

    def start_ended(self, tool_name: str) -> None:
        """Close start_began for ``tool_name``: its model is up, or the start
        failed.  Ending a mark moves the ledger revision, the ledger's own
        rule for a model landing on the card, so the next reading is a fresh
        probe that shows it, never the one taken while it loaded (rv_305h F1:
        that reading told Kokoro "gpu" with 1.25 GB really free against its
        1.74 GB need).  Safe to call more than once: an end with no start
        under way moves nothing (the face's start is ended from up to five
        places).  The chat model's starts are ended by llm_start_ended."""
        with self._alloc_lock:
            key = _ledger_key(tool_name)
            if key == LLM_LEDGER_KEY:
                return
            starts = self._starts_under_way.get(key)
            if starts:
                starts.pop()
                if not starts:
                    del self._starts_under_way[key]
                self._allocations.changed_seq += 1

    def start_under_way(self, tool_name: str) -> bool:
        """start_began has marked ``tool_name`` and nothing has ended it: its
        start is on its way.  The one record a caller asks "is it still
        starting" (the face's setup gate, rv_jvface F1), never a second one.
        Read without _alloc_lock, as get_allocations reads its dict: one
        C-level read under the GIL, never behind a slow allocate()
        (rv_305h m1).  The chat model's keys answer its llm_start_began."""
        return bool(self._starts_under_way.get(_ledger_key(tool_name)))

    def _starting_rows(self) -> set:
        """The ledger keys other than the chat model's whose start is under
        way, read from a copy (one C-level copy, without _alloc_lock, as
        start_under_way).  The chat model's room is held by
        llm_whole_room_gb and its spawn baseline, never again as a row."""
        return {k for k, starts in list(self._starts_under_way.items())
                if starts and k != LLM_LEDGER_KEY}

    def _llm_gpu_starts(self) -> List[str]:
        """The modes on the GPU said by the chat model's starts under way
        (every mode but 'cpu_only'), read from a copy without _alloc_lock."""
        return [m for m in list(self._starts_under_way.get(LLM_LEDGER_KEY) or ())
                if m != 'cpu_only']

    def llm_placement(self) -> str:
        """Where the chat model goes, read from the one record: on its way to
        the GPU while a start under way said a mode on it; off it while every
        start under way said 'cpu_only'; else where the last start that
        served left it (llm_mode), unknown when none has."""
        if self._llm_gpu_starts():
            return LLM_PLACEMENT_PENDING_GPU
        if self._starts_under_way.get(LLM_LEDGER_KEY):     # every start under way: 'cpu_only'
            return LLM_PLACEMENT_NOT_ON_GPU
        if self._llm_mode is None:
            return LLM_PLACEMENT_UNKNOWN
        return LLM_PLACEMENT_NOT_ON_GPU if self._llm_mode == 'cpu_only' else LLM_PLACEMENT_ON_GPU

    def llm_mode(self) -> Optional[str]:
        """The MODE_LADDER['llm_main'] mode of the last start of the chat
        model that served, as its end said (llm_start_ended); kept across a
        start that failed; None when no start in this process has served (a
        server started elsewhere and adopted)."""
        return self._llm_mode

    def llm_spawn_began(self, free_before_gb: float) -> None:
        """The chat model's server is being spawned onto the GPU, with
        ``free_before_gb`` free: the spawn's own fresh reading, taken the
        instant before it (Nunba llama_config).  From here llm_reserve_gb
        counts what the server has already put on the card once.  A respawn
        says it again and measures from its own reading; the last
        llm_start_ended forgets it."""
        with self._alloc_lock:
            self._llm_spawn_free = float(free_before_gb)
            self._llm_spawn_rows = {
                k: v for k, v in self.get_allocations().items()
                if k not in (LLM_LEDGER_KEY, LLM_BUDGET_KEY)}

    def llm_whole_room_gb(self) -> float:
        """The whole room of a chat model that is on its way to the GPU: the
        largest need among the modes its starts under way said on the GPU
        (mode_need_gb; the llm_main budget's min_vram where a mode has none,
        as before modes); zero when llm_reserve_gb's two rules say nothing
        is held.  For a reader that asks what the card can ever give beside
        it (Nunba's voice gate, _a_swap_could_make_room), not what measured
        free does not show yet (llm_reserve_gb)."""
        modes = self._llm_gpu_starts()
        if not modes:
            return 0.0
        if (self._allocations.get(LLM_LEDGER_KEY) or 0.0) > 0:
            return 0.0
        ladder = MODE_LADDER.get(LLM_BUDGET_KEY, ())
        needs = [self.mode_need_gb(LLM_BUDGET_KEY, m) if m in ladder else None for m in set(modes)]
        if all(n is not None for n in needs):
            return float(max(needs))
        effective = self.get_effective_budget(LLM_BUDGET_KEY)
        floor = float(effective[0]) if effective else 0.0
        return max([floor] + [float(n) for n in needs if n is not None])

    def llm_reserve_gb(self) -> float:
        """GB held back for models on their way to the GPU: what measured free
        VRAM does not show of them yet.  Two parts.  Every ledger row whose
        start is under way (start_began .. start_ended / release) holds its
        whole booking (#305), never counted twice beside the chat model's
        spawn; free_vram_for takes the asker's own row back out.  The chat
        model on its way holds what follows.  Its whole room
        (llm_whole_room_gb) until its spawn has said its baseline
        (llm_spawn_began); from then, less what the spawn has put on the card
        since: the spawn's free, less free now, less what other rows booked
        or grew by since (#215; hevolve-66e6's #333, verdict R1-R3).  Live
        5 Dec 12:06 IST, 8 GB card: 2.84 GB of the 4B was on the card, the
        whole 4.3 GB was still held, 4.99 - 4.3 = 0.69 GB was under
        whisper_small's 1.0 and speech went to the CPU for the session;
        counted once it is 3.36 GB.  While the 4B loads the figure is the
        spawn's free less the new bookings less the need, so it is only as
        right as the need; memory taken in the window by anything that books
        nothing (the 0.8B books 0.0, another app) is counted as the 4B's.

        The one reader for can_fit and ModelOrchestrator.select_best.  Zero
        unless the placement is PENDING_GPU and the server has not booked
        its row: once it has, measured free VRAM already excludes it and
        subtracting again is a double count (measured 2026-09-16: free 3.11
        GB with the server holding 4.83 GB gave every selection 0.00)."""
        allocations = self.get_allocations()
        starting = self._starting_rows()
        # Every other row still starting holds its whole booking (#305), once:
        # it is left out of 'added' below, so a row booked after the chat
        # model's spawn baseline is not held twice (rv_d305d G7).
        rows_held = sum(allocations.get(k, 0.0) for k in starting)
        whole = self.llm_whole_room_gb()
        spawn_free, spawn_rows = self._llm_spawn_free, self._llm_spawn_rows
        if not whole or spawn_free is None:
            return whole + rows_held
        added = sum(max(0.0, gb - spawn_rows.get(k, 0.0))
                    for k, gb in allocations.items()
                    if k not in (LLM_LEDGER_KEY, LLM_BUDGET_KEY) and k not in starting)
        loaded = max(0.0, spawn_free - self.get_free_vram() - added)
        return max(0.0, whole - loaded) + rows_held

    def free_vram_for(self, tool_name: str) -> float:
        """Free VRAM ``tool_name`` may count on: what is measured free, less
        the room held for models on their way (llm_reserve_gb: the chat model,
        never held against its own keys; every row still starting, never
        held against itself).  The one figure for can_fit and the offload
        suggestions, so a tool is not told "gpu" by one and refused by the
        other."""
        if tool_name in (LLM_LEDGER_KEY, LLM_BUDGET_KEY):
            held = 0.0
        else:
            held = self.llm_reserve_gb()
            # Never the asker's own room: a starting row asking for itself
            # (the face's own mode pick during its own start) is not told its
            # booking is taken (rv_d305d G1).
            key = _ledger_key(tool_name)
            if key in self._starting_rows():
                held = max(0.0, held - self.get_allocations().get(key, 0.0))
        return self.get_free_vram() - held

    # ── Allocation ───────────────────────────────────────────────

    def can_fit(self, tool_name: str) -> bool:
        """Check if a tool can fit in remaining VRAM.

        Uses the measured budget (post first successful load) if present,
        otherwise falls back to the VRAM_BUDGETS declared value.

        This is the FULL-RESIDENCY test (free >= min_vram).  It is the
        wrong question for a tool that has been told to offload, so
        _start_sidecar applies it only to offload_mode == 'gpu'; see the
        comment there for the measurement.
        """
        if tool_name in self._allocations:
            return True  # already allocated
        effective = self.get_effective_budget(tool_name)
        if not effective:
            return True  # unknown tool — assume it fits
        min_vram, _model_size = effective
        gpu = self.detect_gpu()
        if not (gpu["cuda_available"] or gpu.get("metal_available")):
            return False  # no GPU at all
        return self.free_vram_for(tool_name) >= min_vram

    def allocate(self, tool_name: str) -> bool:
        """Reserve VRAM for a tool. Returns False if it won't fit.

        Lock-serialized: check-then-mutate must be atomic so two
        parallel allocations can't both win can_fit().  can_fit reads
        measured free VRAM, which does not count a row booked for a model
        that has not loaded yet; the models known ahead of their load (the
        chat model, and every row whose start_began is open) are held back
        by llm_reserve_gb.
        """
        with self._alloc_lock:
            if tool_name in self._allocations:
                return True
            if not self.can_fit(tool_name):
                held = self.get_free_vram() - self.free_vram_for(tool_name)
                # Name who holds it (llm_reserve_gb's two parts), never the asker.
                holders = [k for k in self._starting_rows()
                           if k != _ledger_key(tool_name)
                           and self._allocations.get(k)]  # a 0 GB start holds nothing (rv_305h m2)
                if self.llm_whole_room_gb():
                    holders.insert(0, 'the chat model')
                logger.warning(
                    f"VRAM rejected: {tool_name} won't fit "
                    f"(free={self.get_free_vram():.1f}GB"
                    + (f", {held:.1f}GB of it held for {', '.join(holders)} "
                       f"still starting" if held else "") + ")")
                return False
            effective = self.get_effective_budget(tool_name)
            model_gb = effective[1] if effective else 0.0
            self._allocations[tool_name] = model_gb
            logger.info(f"Allocated {model_gb} GB VRAM for {tool_name}")
            return True

    def release(self, tool_name: str) -> None:
        """Release VRAM reservation for a tool."""
        with self._alloc_lock:
            freed = self._allocations.pop(tool_name, 0.0)
            key = _ledger_key(tool_name)
            if key != LLM_LEDGER_KEY:      # llm_start_ended ends the chat model's starts
                self._starts_under_way.pop(key, None)
            if freed:
                logger.info(f"Released {freed} GB VRAM from {tool_name}")

    def get_allocations(self) -> Dict[str, float]:
        """Return current VRAM allocations {tool → GB}."""
        return dict(self._allocations)

    def get_allocations_display(self) -> Dict[str, Any]:
        """Return VRAM allocations with rich model details for UI display.

        Each value is either a float (GB) for unknown models, or a dict with
        name, gb, device, and extra details (quant, context, mmproj) for known models.
        The frontend VRAMBar can render either format.
        """
        import re as _re
        raw = dict(self._allocations)
        try:
            from integrations.service_tools.model_catalog import get_catalog
            catalog = get_catalog()
            enriched = {}
            for key, gb in raw.items():
                display_key = key
                detail = {'gb': gb}
                for mid, entry in catalog._models.items():
                    if entry.loaded and (
                        mid == key or
                        entry.model_type == key or
                        mid.startswith(f'{key}-')
                    ):
                        display_key = entry.name
                        detail = {
                            'gb': gb,
                            'device': entry.device or 'gpu',
                            'backend': entry.backend,
                            'model_id': mid,
                        }
                        # Extract quant from filename (e.g. Q4_K_XL from Qwen3.5-4B-UD-Q4_K_XL.gguf)
                        fname = entry.files.get('model', '') or entry.files.get('file_name', '')
                        if not fname and entry.repo_id:
                            fname = entry.repo_id.split('/')[-1] if '/' in entry.repo_id else ''
                        quant_match = _re.search(r'(Q\d+_K(?:_[A-Z]+)?|F16|F32|INT[48]|GPTQ|AWQ)', fname, _re.I)
                        if quant_match:
                            detail['quant'] = quant_match.group(1)
                        # Context length from capabilities or tags
                        ctx = entry.capabilities.get('context_length') or entry.capabilities.get('n_ctx')
                        if ctx:
                            detail['context'] = ctx
                        # mmproj for vision models
                        if entry.capabilities.get('vision') or 'vision' in (entry.tags if hasattr(entry, 'tags') else []):
                            detail['vision'] = True
                        break
                enriched[display_key] = detail
            # NOTE: LLM quant/context/mmproj enrichment is handled by
            # Nunba's orchestrator shim (models/orchestrator.py), not here.
            # HARTOS must not import from Nunba (upward dependency).
            return enriched
        except Exception:
            return raw

    # ── Offload strategy ─────────────────────────────────────────

    def suggest_offload_mode(self, tool_name: str, need: Optional[str] = None,
                             running: bool = False, below: Optional[str] = None,
                             leave_gb: float = 0.0) -> str:
        """Suggest the best offload mode for a tool.

        Returns: 'gpu' | 'cpu_offload' | 'cpu_only'; for a MODE_LADDER model asked with a
        ``need`` ('live': a person watches; 'async': made to be played later), one of its
        modes or 'cpu_only'.  ``need=None`` answers exactly as before for every model.

        ``running``: the caller's own process for this tool is alive now, so the free VRAM
        measured already lacks its own booking, and that booking counts back
        (_suggest_measured_mode).  A caller whose process is not running passes nothing: a
        booking it still holds then is a dead process's, and counting it would count the same
        memory twice (the face asks only when it has no port; avatar-lowvram, d10 Rev 3).

        ``below`` and ``leave_gb`` (a MODE_LADDER model only): the swap's step down asks which
        mode below the one the model runs in now fits once ``leave_gb`` is left free beside it for
        the model that asked for room (projector_offload.md D4 rev 3, hartos-91's B1).
        """
        if need is not None and tool_name in MODE_LADDER:
            return self._suggest_measured_mode(tool_name, need, running, below, leave_gb)
        gpu = self.detect_gpu()
        if not (gpu["cuda_available"] or gpu.get("metal_available")):
            return "cpu_only"

        budget = VRAM_BUDGETS.get(tool_name)
        if not budget:
            return "gpu"  # unknown tool, try GPU

        min_vram, model_size = budget
        free = self.free_vram_for(tool_name)

        if free >= model_size:
            return "gpu"
        elif offload_fits(free, model_size):
            return "cpu_offload"
        else:
            return "cpu_only"

    def mode_need_gb(self, tool_name: str, mode: str) -> Optional[float]:
        """The free VRAM ``mode`` of a MODE_LADDER model needs to start here: its measured peak
        + MODE_HEADROOM_GB; an unmeasured 'gpu' its budget's model size; an unmeasured offload
        mode None (never guessed).  'gpu' also needs at least the budget's min_vram: that is
        can_fit's floor, which _start_sidecar gates a 'gpu' start on, and the CUDA peak leaves the
        CUDA context out (critic review, 29 Nov: 0.835-1.0 GB free picked 'gpu', the start said
        "won't fit", and the setup counted as failed for 10 min).  The one rule the ladder and
        the face's room report both read.

        ONE EXCEPTION to "never guessed" (projector_offload.md D1, allowed by hartos-91 for this
        reason only): an unmeasured offload mode whose share of the model this machine has read
        (record_mode_measurement share_gb) needs the 'gpu' need less that share.  Both numbers are
        this machine's own, never a constant: for the chat model's 'cpu_projector', its projector
        file on disk plus the projector compute buffer its server logged at its last GPU start."""
        min_vram, model_size = self.get_effective_budget(tool_name) or (0.0, 0.0)
        peak, _rtf = self.mode_measurement(tool_name, mode)
        if peak is None:
            if mode != 'gpu':
                share = (self._mode_row(tool_name, mode) or {}).get('share_gb')
                if not share:
                    return None
                return max(0.0, self.mode_need_gb(tool_name, 'gpu') - share)
            needed = model_size
        else:
            needed = peak + MODE_HEADROOM_GB
        if mode == 'gpu':
            needed = max(needed, min_vram)
        return needed

    def _suggest_measured_mode(self, tool_name: str, need: str, running: bool = False,
                               below: Optional[str] = None, leave_gb: float = 0.0) -> str:
        """The best of the model's modes that can run here now and meets ``need``.

        Each mode is checked on its own device first (d10_placement_v3.md, part 2):
          * 'igpu', an integrated GPU through Vulkan: a Vulkan loader is installed
            (vulkan_present), no start found that loader without a device of the kind
            (_mode_absent), the system's free RAM covers its footprint (_ram_covers: its memory
            is the system's), and for 'live' its speed (_live_enough);
          * 'cpu': the free RAM covers it, and for 'live' the CPU keeps real time (cpu_keeps_up,
            owner 11-30);
          * every other mode needs CUDA, as it always did (Metal never qualifies).  It fits when
            the free VRAM covers its measured peak + MODE_HEADROOM_GB, and 'gpu' also needs the
            budget's min_vram (can_fit's floor, which _start_sidecar gates a 'gpu' start on); an
            unmeasured mode is tried only if it is 'gpu' (by the model's budget) -- an offload
            mode is never guessed small or fast enough.  'live' also needs the measured speed >=
            LIVE_RTF (_live_enough for 'gpu', so an unmeasured 'gpu' passes and its first run
            measures it; the minimum of the kept runs for an offload mode).
        ``running``: the free VRAM counts the tool's own booking back (suggest_offload_mode), so
        a worker already on 'gpu' is not moved off it by its own memory.  The booking is read under
        the tool's ledger row (_ledger_key: the chat model books as 'llm').  Reads only the memo
        (detect_gpu / get_free_vram) and, for a RAM mode, the free RAM once: no new GPU read.
        ``below``: only the modes after this one are asked (a step down never answers the mode the
        model is in); ``leave_gb``: room left free beside it for the model that asked (hartos-91's
        B1: free + _allocations['llm'] - the face's need on the 10:47 card is 4.45 GB, so the 4B's
        'cpu_projector' fits where, without its own room counted, only 'cpu_only' did).
        Nothing fits: 'cpu_only' (the face's turn is heard; the speech labeller labels nothing).
        """
        cuda = self.detect_gpu().get("cuda_available")
        free = None
        free_ram = []          # read once per ask, when a RAM mode is reached

        def _ram() -> Optional[float]:
            if not free_ram:
                free_ram.append(_free_ram_gb())
            return free_ram[0]
        modes = MODE_LADDER[tool_name]
        if below is not None:
            modes = modes[modes.index(below) + 1:] if below in modes else ()
        for mode in modes:
            if mode == 'igpu':
                stamp = self.vulkan_present()
                if stamp is None or self._mode_absent(tool_name, mode, stamp):
                    continue
                if not self._ram_covers(tool_name, mode, _ram()):
                    continue
                if need == 'live' and not self._mode_keeps_live(tool_name, mode):
                    continue
                return mode
            if mode == 'cpu':
                if not self._ram_covers(tool_name, mode, _ram()):
                    continue
                if need == 'live' and not self._mode_keeps_live(tool_name, mode):
                    continue
                return mode
            if not cuda:
                continue
            if free is None:
                free = self.free_vram_for(tool_name)
                if running:
                    free += self._allocations.get(_ledger_key(tool_name), 0.0)
                free -= leave_gb
            needed = self.mode_need_gb(tool_name, mode)
            if needed is None or free < needed:
                continue
            # A mode that moves a share of the model to RAM needs that RAM free too: the same
            # RAM check the 'igpu' and 'cpu' modes ask (_ram_covers reads the share).
            if ((self._mode_row(tool_name, mode) or {}).get('share_gb')
                    and not self._ram_covers(tool_name, mode, _ram())):
                continue
            if need == 'live' and not self._mode_keeps_live(tool_name, mode):
                continue
            return mode
        return "cpu_only"

    # ── Pressure detection ────────────────────────────────────────

    def get_actual_free_vram(self) -> float:
        """Return ACTUAL free VRAM by refreshing nvidia-smi (not cached advisory).

        Unlike get_free_vram(), this re-reads hardware state every call.
        Used by ModelLifecycleManager for real-time pressure detection.
        """
        self.refresh_gpu_info()
        info = self._gpu_info or {}
        return info.get('free_gb', 0.0)

    def get_vram_usage_pct(self) -> float:
        """Return current VRAM usage as percentage (0-100).

        Refreshes GPU info first for accuracy.
        """
        self.refresh_gpu_info()
        info = self._gpu_info or {}
        total = info.get('total_gb', 0)
        free = info.get('free_gb', 0)
        if total <= 0:
            return 0.0
        return ((total - free) / total) * 100

    # ── CUDA Cache Clearing ─────────────────────────────────────

    @staticmethod
    def clear_cuda_cache() -> bool:
        """Clear GPU cache (CUDA or MPS) if torch is loaded. Returns True if cleared."""
        if 'torch' in sys.modules:
            try:
                import torch
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                    return True
                elif hasattr(torch.backends, 'mps') and torch.backends.mps.is_available():
                    torch.mps.empty_cache()
                    return True
            except Exception:
                logger.exception("clear_cuda_cache: swallowed Exception")
        return False

    # ── Allocation drift detection ───────────────────────────────

    def detect_allocation_drift(self) -> Dict:
        """Compare advisory allocations vs actual VRAM usage.

        Returns drift info — positive drift means something is using
        more VRAM than we budgeted (possible leak or untracked process).
        """
        self.refresh_gpu_info()
        info = self._gpu_info or {}
        total = info.get('total_gb', 0)
        actual_free = info.get('free_gb', 0)
        actual_used = total - actual_free if total > 0 else 0

        advisory_used = sum(self._allocations.values())
        # Some baseline VRAM is always used by OS/drivers (~0.5-1.5GB typically)
        os_baseline = min(1.5, total * 0.1) if total > 0 else 0

        drift_gb = actual_used - advisory_used - os_baseline

        return {
            'actual_used_gb': round(actual_used, 2),
            'advisory_used_gb': round(advisory_used, 2),
            'os_baseline_gb': round(os_baseline, 2),
            'drift_gb': round(drift_gb, 2),
            'drift_pct': round((drift_gb / total * 100) if total > 0 else 0, 1),
            'untracked_process': drift_gb > 1.0,  # >1GB unaccounted = suspicious
        }

    # ── Dashboard ────────────────────────────────────────────────

    def get_status(self) -> Dict:
        """Full VRAM status for dashboard."""
        gpu = self.detect_gpu()
        drift = self.detect_allocation_drift()
        return {
            "gpu": gpu,
            "allocations": self.get_allocations_display(),
            "total_allocated_gb": round(sum(self._allocations.values()), 2),
            "effective_free_gb": round(self.get_free_vram(), 2),
            "drift": drift,
        }


# Global singleton
vram_manager = VRAMManager()


# ── Module-level convenience functions ──────────────────────────
# Allow: from integrations.service_tools.vram_manager import detect_gpu, clear_cuda_cache

def detect_gpu() -> Dict:
    """Detect GPU via the singleton VRAMManager. See VRAMManager.detect_gpu."""
    return vram_manager.detect_gpu()


def current_gpu_tier():
    """The GPU tier of this box: the VRAMManager's reading through the one
    classifier (core.gpu_tier.classify).  The draft-first gate reads it: under
    10 GB with the main model as the draft, no draft call is made.

    A GPU here is CUDA or Apple Metal (``cuda_available or
    metal_available``), as can_fit, get_free_vram and suggest_offload_mode
    test it.  On a Mac detect_gpu reports Metal with the unified memory as
    total_gb and cuda_available False (with HARTOS #178; before it the
    vendor-tools latch returned the all-zero reading first); passing CUDA
    alone put every Mac in NONE, so no Mac would make the draft call
    (review of HARTOS #165).
    Nunba's /backend/health still classifies on CUDA alone; that is not
    changed here."""
    from core.gpu_tier import classify
    gpu = vram_manager.detect_gpu() or {}
    return classify(float(gpu.get('total_gb') or 0.0),
                    bool(gpu.get('cuda_available') or gpu.get('metal_available')))


def clear_cuda_cache() -> bool:
    """Clear GPU cache via the singleton VRAMManager. See VRAMManager.clear_cuda_cache."""
    return VRAMManager.clear_cuda_cache()


def get_vram_manager() -> VRAMManager:
    """Return the global VRAMManager singleton."""
    return vram_manager
