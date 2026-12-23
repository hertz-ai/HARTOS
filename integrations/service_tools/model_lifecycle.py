"""
Model Lifecycle Manager — intelligent load/unload/offload for ML models.

Daemon-driven (like AgentDaemon), tick-based loop that:
  1. Tracks per-model access patterns (last_access, count, device)
  2. Detects VRAM/RAM pressure via real-time nvidia-smi refresh
  3. Evicts idle models (LRU, configurable timeout per model)
  4. Offloads GPU models to CPU when VRAM pressure detected
  5. Reports usage deltas to FederatedAggregator for hive learning
  6. Applies hive-learned placement hints (pre-cache popular models)
  7. Continuous process health monitoring with dead-process recovery
  8. OOM crash detection + auto-restart with resource downgrade
  9. Model swap queue for sequential multi-model workloads
  10. Pressure alerts emitted to EventBus for frontend display

Integration:
  - Extends RuntimeToolManager via lifecycle hooks (composition, not inheritance)
  - Uses VRAMManager for GPU tracking (adds refresh_gpu_info calls)
  - Monitored by NodeWatchdog
  - Reports to FederatedAggregator
  - Exposed via /api/tools/lifecycle endpoint

Terminology: Uses NodeTierLevel CAPABILITY tiers (embedded/lite/standard/full/compute_host),
NOT topology modes (flat/regional/central) or model tiers (fast/balanced/expert).
"""
import collections
import json
import logging
import os
import shutil
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .model_catalog import ModelType

logger = logging.getLogger(__name__)

LIFECYCLE_STATE_FILE = Path.home() / '.hevolve' / 'lifecycle_state.json'

# Hints older than this are discarded on reload.  A 24h cutoff keeps
# "this user spoke Tamil yesterday" relevant while throwing away
# "this user spoke Tamil in January" (long-stale entries would pin
# models that the user actually doesn't use anymore).
LIFECYCLE_STALENESS_S: float = 24 * 3600.0

#: How often the wait for the chat model's gap between requests looks again: the slice the
#: request scheduler waits in itself (core.llama_scheduler.LlamaScheduler.acquire).
CHAT_MODEL_GAP_POLL_S: float = 0.25


# ═══════════════════════════════════════════════════════════════
# Enums and State
# ═══════════════════════════════════════════════════════════════

class ModelDevice(Enum):
    UNLOADED = "unloaded"
    GPU = "gpu"
    CPU = "cpu"
    CPU_OFFLOAD = "cpu_offload"


class ModelPriority(Enum):
    ACTIVE = "active"
    WARM = "warm"
    IDLE = "idle"
    EVICTABLE = "evictable"


# Priority sort order: ACTIVE (never touch) → WARM → IDLE → EVICTABLE (first to go)
_PRIORITY_RANK = {
    ModelPriority.ACTIVE: 0,
    ModelPriority.WARM: 1,
    ModelPriority.IDLE: 2,
    ModelPriority.EVICTABLE: 3,
}


def _eviction_order(states):
    """The one order models are freed in: the most evictable class first
    (unknown priorities before EVICTABLE), and inside a class the model idle
    longest first.  request_swap and the VRAM- and RAM-pressure responses
    all walk this list from the front, so they can never disagree again."""
    return sorted(states, key=lambda s: (-_PRIORITY_RANK.get(s.priority, 99),
                                         s.last_access_time))


@dataclass
class ModelState:
    """Per-model lifecycle state."""
    name: str
    # What kind of model this is ('llm', 'stt', 'tts', 'vlm', ...: the
    # catalog's ModelType values).  Required, like name: request_swap reads
    # it to keep language models out of a swap, and it was read for months
    # without ever being a field, so every swap that reached a non-'llm-*'
    # GPU record raised AttributeError (owner 2026-11-24: "make the model
    # record all fiels required").
    model_type: str
    device: ModelDevice = ModelDevice.UNLOADED
    priority: ModelPriority = ModelPriority.IDLE

    # Access tracking
    last_access_time: float = 0.0
    load_time: float = 0.0
    access_count: int = 0
    access_count_session: int = 0

    # Resource tracking
    vram_gb: float = 0.0
    ram_gb: float = 0.0

    # Configuration
    idle_timeout_s: float = 300.0
    is_sidecar: bool = False
    supports_cpu_offload: bool = False

    # Hive hints
    hive_popularity: float = 0.0
    hive_boost: bool = False

    # Inference guard
    active_inference_count: int = 0

    # ─── Eviction policy flags ────────────────────────────────────
    # These are the 2026-04-12 fix for the "llama-server kept dying
    # every 5 minutes" incident. The default idle eviction loop
    # (_evict_idle_models → _update_priorities) used to demote ANY
    # idle model to EVICTABLE after its timeout, unconditionally,
    # which killed the 4B main LLM mid-session even though nobody
    # was competing for VRAM.

    #: True ⇒ the model is NEVER evicted, regardless of idle time,
    #: VRAM pressure, or RAM pressure. Reserved for the draft 0.8B
    #: classifier which is the first-contact path for EVERY chat
    #: message. Killing the draft means every reply cold-starts a
    #: 500 MB model + mmproj, so pinning it is always the right call.
    #: Use sparingly — pinned models consume their VRAM budget
    #: forever, so this must only tag models where the eviction
    #: cost always outweighs the freed VRAM.
    pinned: bool = False

    #: True ⇒ ``pinned`` is a temporary pin, set at run time for a model in use and cleared when
    #: that use ends (set_pinned; owner 12-08: "a video agent in use pins the face; every model
    #: start/swap sets its priority and a temporary or permanent pin via the lifecycle").  It is
    #: not saved, so a restart ends it; clearing it never clears a permanent pin.
    pin_temporary: bool = False

    #: True ⇒ the model is evicted ONLY under memory pressure
    #: (phases 3-4 of _tick), never by passive idle timeout (phase 7).
    #: Used for the active voice (J214, TTSEngine.set_language).  It is
    #: also set on main-tier chat LLMs (2B / 4B), but no eviction path
    #: unloads a language-model record at all (is_language_model():
    #: llama-server owns that memory), so for them it only caps the
    #: priority at IDLE.  Passive idle eviction is intended for STT /
    #: TTS / VLM one-shot models where a cold start is cheap and the
    #: VRAM is better spent on the model you're about to use next.
    pressure_evict_only: bool = False

    # Crash recovery tracking
    crash_count: int = 0              # Consecutive crashes (resets on successful access)
    last_crash_time: float = 0.0      # Timestamp of last crash
    last_exit_code: Optional[int] = None  # Last process exit code (137/9=OOM kill)
    restart_backoff_s: float = 0.0    # Current backoff delay (exponential)
    downgraded: bool = False          # True if restarted on lower resource tier

    # ── What this record answers about itself.  Every path that loads, ranks
    # or stops models asks the record; none keeps a copy of these rules. ──

    def is_language_model(self) -> bool:
        """llama-server owns this model's memory, so unloading the record frees
        nothing and only marks the main model unloaded.  Every eviction path
        (swap, VRAM, RAM and CPU pressure, the idle sweep) skips it, whatever
        its pinned / pressure_evict_only flags say."""
        return self.name.startswith('llm-') or self.model_type == ModelType.LLM

    def kept_through_idle(self) -> bool:
        """Idle time alone never unloads this record: it is ``pressure_evict_only``
        (J214 set it on the active voice until #242 pinned it instead), or a voice on the CPU.  A voice on the CPU
        holds no VRAM, so unloading it frees nothing on the GPU and its next
        reply pays a cold start (live 2026-12-04 08:43: the next reply's first
        sentence took 19.5 s).  RAM pressure (phase 4) still takes it.  Where a
        voice sits is this record's device, which its worker tells from its
        first reply (gpu_worker.ToolWorker._note_device).  The passive sweep
        (_update_priorities) and a worker's own idle timer (holds) both read
        this, so the two give one answer."""
        return self.pressure_evict_only or (
            self.model_type == ModelType.TTS and self.device == ModelDevice.CPU)

    def in_use(self) -> bool:
        """A holder is inside inference_guard for this record (a stream, a
        streamed reply), so nothing stops it from under them, whoever asks:
        _do_unload and _do_offload_to_cpu refuse it at the moment they act."""
        return self.active_inference_count > 0

    def pinned_or_in_use(self) -> bool:
        """No path that picks a model by itself takes this record: request_swap's
        own pick, the VRAM, RAM and CPU pressure responses, the idle sweep,
        _update_priorities (ACTIVE) and gpu_worker.try_free_vram (through the
        manager's pinned_or_in_use).  A record only kept_through_idle is not
        covered: a pressure or make-room path may still take it.  A caller that
        names the model (request_swap's evict_target) is refused only while it
        is in_use."""
        return self.pinned or self.in_use()

    # ── What a rebuilt record (a (re)start, a re-register) takes over from the
    # one it replaces.  Both builders (_on_tool_started, the orchestrator's
    # _register_lifecycle) call these, under the manager's lock. ──

    def carry_crash_state_from(self, previous: Optional['ModelState']) -> None:
        """Keep ``previous``'s crash record (CRASH_STATE_FIELDS); nothing when there is none."""
        if previous is None:
            return
        for field_name in CRASH_STATE_FIELDS:
            setattr(self, field_name, getattr(previous, field_name))

    def carry_in_use_from(self, standing: Optional['ModelState'], staged: dict) -> None:
        """A (re)start does not end a use: keep the in-use count of the record
        ``standing`` now (holders still inside inference_guard), plus a mark
        taken before the model was tracked, popped from ``staged`` (its
        persisted hint).  ``standing`` is read under the manager's lock, not a
        copy from before it: a holder may have left or stayed in between
        (review of fbcdcb882; a stale copy held a model forever or dropped a
        live hold)."""
        self.active_inference_count = (
            (standing.active_inference_count if standing is not None else 0)
            + int(staged.pop('active_inference_count', 0) or 0))

    def carry_temporary_pin_from(self, standing: Optional['ModelState'], staged: dict) -> None:
        """Nor does a (re)start end a temporary pin (set_pinned: a video agent in use, #220):
        keep the one the record ``standing`` now holds, or take one staged before the model was
        tracked, popped from ``staged``.  Never over a permanent pin this record already has: that
        one stays permanent, so the keep's end cannot clear it."""
        temporary = bool(staged.pop('pin_temporary', False)) or (
            standing is not None and standing.pin_temporary)
        if temporary and not self.pinned:
            self.pinned = self.pin_temporary = True

    def to_dict(self) -> dict:
        now = time.time()
        return {
            'name': self.name,
            'device': self.device.value,
            'priority': self.priority.value,
            'last_access_time': self.last_access_time,
            'load_time': self.load_time,
            'access_count': self.access_count,
            'idle_seconds': round(now - self.last_access_time, 1) if self.last_access_time else 0,
            'vram_gb': self.vram_gb,
            'ram_gb': self.ram_gb,
            'idle_timeout_s': self.idle_timeout_s,
            'hive_popularity': self.hive_popularity,
            'hive_boost': self.hive_boost,
            'active_inference_count': self.active_inference_count,
            'crash_count': self.crash_count,
            'last_exit_code': self.last_exit_code,
            'downgraded': self.downgraded,
            'healthy': self.device == ModelDevice.UNLOADED or self.crash_count == 0,
        }


#: A model's crash record: kept when its record is rebuilt on a (re)start, cleared only by a
#: real use (notify_access).  Every start used to build a fresh record with crash_count 0, so
#: max_crash_restarts never tripped and a sidecar that opens its port and then dies (the face
#: does, its port before its model load) restarted forever (review rv_58b of a21ac349a).
CRASH_STATE_FIELDS = ('crash_count', 'last_crash_time', 'last_exit_code', 'restart_backoff_s',
                      'downgraded')


# ═══════════════════════════════════════════════════════════════
# Configuration Tables
# ═══════════════════════════════════════════════════════════════

# Default idle timeouts per model (seconds). Expensive-to-reload = longer.
DEFAULT_IDLE_TIMEOUTS: Dict[str, float] = {
    'whisper':          300.0,
    'tts_audio_suite':  600.0,
    'minicpm':          900.0,
    'wan2gp':           600.0,
    'ltx2':             600.0,
    'avatarforcing':    600.0,   # each live reply marks access (avatarforcing_tool.live_session)
    'acestep':          600.0,
    'omniparser':       300.0,
    'clip':             180.0,
    'sentence_transformers': 180.0,
    'mobilevlm':        300.0,
}

# CPU offload capability: (can_offload, cpu_ram_gb, method)
# method: 'torch_to_cpu' | 'restart_cpu' | 'none'
CPU_OFFLOAD_TABLE: Dict[str, Tuple[bool, float, str]] = {
    'whisper':          (True,  0.5,  'torch_to_cpu'),
    'tts_audio_suite':  (True,  2.0,  'restart_cpu'),
    'minicpm':          (False, 0.0,  'none'),
    'wan2gp':           (False, 0.0,  'none'),
    'ltx2':             (True,  4.0,  'restart_cpu'),
    'avatarforcing':    (False, 0.0,  'none'),   # CUDA-only engine
    'acestep':          (False, 0.0,  'none'),
    'omniparser':       (True,  2.0,  'torch_to_cpu'),
    'clip':             (True,  0.5,  'torch_to_cpu'),
    'sentence_transformers': (True, 0.3, 'torch_to_cpu'),
    'mobilevlm':        (True,  1.0,  'torch_to_cpu'),
}

# Capability tier requirements per model (uses NodeTierLevel, NOT topology)
# Imported lazily to avoid circular deps
MODEL_MIN_TIER: Dict[str, str] = {
    'whisper':          'standard',
    'tts_audio_suite':  'standard',
    'minicpm':          'full',
    'wan2gp':           'full',
    'ltx2':             'full',
    'acestep':          'full',
    'omniparser':       'full',
    'clip':             'standard',
    'sentence_transformers': 'standard',
    'mobilevlm':        'standard',
}


def _tool_model_type(tool_name: str) -> str:
    """What kind of model a runtime tool runs, for its ModelState.

    The tool's catalog row says it when the tool has one (the catalog is the
    one answer); a tool with no catalog row declares ``model_type`` in its
    TOOL_CONFIGS entry.  A tool that does neither is a gap in the tables,
    raised here, never guessed.
    """
    from .runtime_manager import TOOL_CONFIGS
    cfg = TOOL_CONFIGS.get(tool_name) or {}
    cid = cfg.get('catalog_id')
    if cid:
        from .model_catalog import get_catalog
        entry = get_catalog().get(cid)
        if entry is not None:
            return str(entry.model_type)
    declared = cfg.get('model_type')
    if not declared:
        raise ValueError(
            f"runtime tool {tool_name!r} has no catalog row and declares no "
            f"model_type in TOOL_CONFIGS")
    return str(declared)


# ═══════════════════════════════════════════════════════════════
# ModelLifecycleManager
# ═══════════════════════════════════════════════════════════════

class ModelLifecycleManager:
    """Daemon-driven model lifecycle: load, track, offload, evict, report.

    Follows AgentDaemon pattern: tick-based loop, heartbeat to watchdog,
    never blocks user requests.

    Singleton via get_model_lifecycle_manager().
    """

    def __init__(self):
        self._models: Dict[str, ModelState] = {}
        self._lock = threading.Lock()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        # Flat/bundled mode: models load once at startup, no dynamic swapping.
        # Poll every 120s (just health check), not 15s (active management).
        _bundled = os.environ.get('NUNBA_BUNDLED') == '1'
        _default_interval = '120' if _bundled else '15'
        self._interval = int(os.environ.get('HEVOLVE_LIFECYCLE_INTERVAL', _default_interval))
        self._tick_count = 0

        # Pressure thresholds (configurable via env)
        self._vram_pressure_pct = float(
            os.environ.get('HEVOLVE_VRAM_PRESSURE_PCT', '85'))
        self._ram_pressure_pct = float(
            os.environ.get('HEVOLVE_RAM_PRESSURE_PCT', '90'))
        self._cpu_pressure_pct = float(
            os.environ.get('HEVOLVE_CPU_PRESSURE_PCT', '80'))
        self._disk_free_min_gb = float(
            os.environ.get('HEVOLVE_DISK_FREE_MIN_GB', '2.0'))

        # Throttle flags (read by AgentDaemon to reduce dispatch rate)
        self._cpu_throttle_active = False
        self._disk_throttle_active = False
        # When phase 6 last kept the replies' stored voices and faces within their share of the
        # disk (core.spoken_media.prune_spoken_media); time.time() seconds, 0 = never.
        self._spoken_media_pruned_at = 0.0

        # Hive placement hints from FederatedAggregator
        self._hive_hints: Dict[str, float] = {}

        # Cached node tier
        self._node_tier = None

        # ── Crash recovery ────────────────────────────────────────
        self._max_crash_restarts = int(
            os.environ.get('HEVOLVE_MAX_CRASH_RESTARTS', '3'))
        self._base_backoff_s = 5.0      # First retry after 5s
        self._max_backoff_s = 300.0     # Cap at 5 min
        self._restart_pending: Dict[str, float] = {}  # name → retry_after timestamp

        # ── Swap queue ────────────────────────────────────────────
        # When model B is needed but A occupies the GPU, A gets evicted
        # and B loads. A is queued for restore when B finishes/idles.
        self._swap_queue: collections.deque = collections.deque(maxlen=8)
        # Each entry: {'name': str, 'device': str, 'evicted_for': str, 'timestamp': float}

        # ── The chat model's mode, the swap's first lever (step_chat_model_down) ──
        # One move of the chat model at a time.  A step down is given back through the swap
        # queue above, as an entry named 'llm' (_restore_swapped).
        self._chat_mode_lock = threading.Lock()
        # Set when a model leaves the GPU (_on_tool_stopped, _handle_dead_process): room may have
        # returned, so the loop's sleep ends and the next tick runs now (_wd_sleep).
        self._wake = threading.Event()

        # ── Pressure alert state (debounce) ───────────────────────
        self._last_pressure_alert: Dict[str, float] = {}  # type → timestamp
        self._pressure_alert_cooldown = 60.0  # seconds between alerts of same type

        # ── G3: Direct llama-server supervision ───────────────────
        # When Nunba's LlamaConfig is unavailable (standalone, Docker,
        # or bundled mode where Nunba's supervisor failed) we launch
        # llama-server ourselves via _launch_llama_server_direct.  We
        # must also supervise it — otherwise a dead server is invisible
        # to _check_llm_health and never gets restarted.
        self._direct_llama_proc = None          # subprocess.Popen
        self._direct_llama_port: Optional[int] = None
        self._direct_llama_mode: Optional[str] = None  # 'gpu' | 'cpu'
        self._direct_llama_log_fh = None
        self._direct_llama_last_restart: float = 0.0
        self._direct_llama_restart_cooldown_s: float = 10.0

        # ── Cross-restart persistence ─────────────────────────────
        # Load any persisted per-model access hints from the previous
        # Nunba boot.  Entries older than LIFECYCLE_STALENESS_S are
        # dropped — last_access from a week ago is worse than no hint.
        self._last_persist_time: float = 0.0
        self._persist_interval_s: float = 60.0  # throttle disk writes
        self._persisted_hints: Dict[str, dict] = {}
        try:
            self._persisted_hints = self._load_persisted_state()
        except Exception as e:
            logger.debug(f"Lifecycle: persisted state load skipped: {e}")

    # ── Daemon lifecycle ──────────────────────────────────────

    def start(self):
        """Start the lifecycle daemon and register hooks."""
        with self._lock:
            if self._running:
                return
            self._running = True

        # Register hooks with RuntimeToolManager
        try:
            from .runtime_manager import runtime_tool_manager
            runtime_tool_manager.register_lifecycle_hook(
                'on_tool_started', self._on_tool_started)
            runtime_tool_manager.register_lifecycle_hook(
                'on_tool_stopped', self._on_tool_stopped)
        except Exception as e:
            logger.debug(f"Lifecycle hook registration skipped: {e}")

        # Sync from current RTM state
        self._sync_from_rtm()

        # Detect node tier
        self._detect_tier()

        # VRAM budget check: warn if total GPU VRAM is insufficient for
        # pinned models. On 4GB GPUs, 0.8B (1.5GB) + 4B (3.5GB) = 5GB
        # exceeds the budget — the pressure system will handle it, but
        # the user should know the main model may be CPU-offloaded.
        try:
            from .vram_manager import get_vram_manager
            vm = get_vram_manager()
            # get_total_vram() is a METHOD (vram_manager.py:617) — there is no
            # `total_vram_gb` attribute, so the old access raised AttributeError
            # and killed ModelLifecycleManager.start() on every boot
            # (frozen_debug.log 2026-08-02 22:13:28). The manager then started
            # anyway via the outer handler, so the VRAM-pressure warning this
            # block exists to emit was silently never computed.
            total_vram = vm.get_total_vram() if vm else 0
            pinned_vram = sum(
                s.vram_gb for s in self._models.values()
                if s.pinned and s.vram_gb > 0
            )
            all_model_vram = sum(
                s.vram_gb for s in self._models.values()
                if s.vram_gb > 0
            )
            if total_vram > 0 and all_model_vram > total_vram:
                logger.warning(
                    f"VRAM budget exceeded: models need {all_model_vram:.1f}GB "
                    f"but GPU has {total_vram:.1f}GB. "
                    f"Pressure eviction will offload non-pinned models to CPU. "
                    f"Pinned models ({pinned_vram:.1f}GB) are protected."
                )
                if pinned_vram > total_vram:
                    logger.error(
                        f"CRITICAL: Pinned models alone need {pinned_vram:.1f}GB "
                        f"but GPU only has {total_vram:.1f}GB. "
                        f"Consider reducing pinned model count or using CPU inference."
                    )
        except Exception:
            logger.exception("start: swallowed Exception")  # VRAM check is advisory, not blocking

        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        logger.info(f"Model lifecycle manager started (interval={self._interval}s)")

    def stop(self):
        with self._lock:
            self._running = False
        if self._thread:
            self._thread.join(timeout=10)

    def _loop(self):
        while self._running:
            self._wd_sleep(self._interval)
            if not self._running:
                break
            self._wd_heartbeat()
            try:
                self._tick()
            except Exception as e:
                # WARNING with the traceback: an error in phases 1-9 ends the tick before the
                # process health check (phase 10) and the restart queue, so a crashed sidecar would
                # go unseen; at debug it left no line in any log.
                logger.warning(f"Model lifecycle tick error: {e}", exc_info=True)

    def _wd_heartbeat(self):
        """Send heartbeat to watchdog between potentially blocking phases."""
        try:
            from security.node_watchdog import get_watchdog
            wd = get_watchdog()
            if wd:
                wd.heartbeat('model_lifecycle')
        except Exception:
            logger.exception("_wd_heartbeat: swallowed Exception")

    def _wd_sleep(self, seconds: float) -> None:
        """Sleep while keeping the model_lifecycle heartbeat fresh.

        Delegates to ``NodeWatchdog.sleep_with_heartbeat``. The
        2026-04-11 incident showed model_lifecycle frozen for 3606s
        (exactly one hour) — the investigation points at
        _report_to_federation or a nvidia-smi subprocess hang inside
        one of the 13 tick phases, but the sleep path is also a
        candidate whenever HEVOLVE_MODEL_LIFECYCLE_INTERVAL is set
        above the 300s frozen threshold. Using this helper collapses
        both problem classes to one primitive.

        A wake (self._wake: a model left the GPU, so room may have returned) ends the sleep at
        once, through the helper's own ``wait`` seam, and the tick runs now: the owner's "Both
        revert the moment room returns" (12-02) gives a stepped-down chat model its room back
        without the 120 s tick interval (rv_proj verdict_fwd).  The wake is used up by the sleep
        it ends, so a sleep inside a tick (_wait_for_due_llm_restart) does not spin on one; phase
        12 of that same tick answers it.
        """
        try:
            from security.node_watchdog import sleep_with_heartbeat
        except Exception as e:
            logger.warning("model_lifecycle: heartbeat sleep unavailable, falling "
                           "back to a plain sleep (no heartbeats, the "
                           "watchdog may restart this thread): %s", e, exc_info=True)
            time.sleep(seconds)
            return

        def _woken(timeout: float) -> bool:
            if self._wake.wait(timeout):
                self._wake.clear()
                return True
            return False
        sleep_with_heartbeat('model_lifecycle', seconds,
                             stop_check=lambda: not self._running, wait=_woken)

    def _tick(self):
        """Single lifecycle pass with heartbeat checkpoints between phases."""
        self._tick_count += 1
        # This tick answers every wake set before it; one set from here on runs the next.
        self._wake.clear()

        # Guardrail: circuit breaker
        try:
            from security.hive_guardrails import HiveCircuitBreaker
            if HiveCircuitBreaker.is_halted():
                return
        except (ImportError, AttributeError):
            logger.warning("_tick: swallowed ImportError, AttributeError", exc_info=True)

        # Phase 1: Refresh real GPU state (may call nvidia-smi subprocess)
        self._refresh_memory_state()
        self._wd_heartbeat()

        # Phase 2: Update priorities
        self._update_priorities()

        # Phase 3: VRAM pressure response
        if self._detect_vram_pressure():
            self._respond_to_vram_pressure()
        self._wd_heartbeat()

        # Phase 4: RAM pressure response
        if self._detect_ram_pressure():
            self._respond_to_ram_pressure()

        # Phase 5: CPU pressure response
        cpu_pressure = self._detect_cpu_pressure()
        self._cpu_throttle_active = cpu_pressure
        if cpu_pressure:
            self._respond_to_cpu_pressure()

        # Phase 6: Disk pressure response
        disk_pressure = self._detect_disk_pressure()
        self._disk_throttle_active = disk_pressure
        self._maybe_prune_spoken_media(disk_pressure)
        self._wd_heartbeat()

        # Phase 7: Background idle eviction
        self._evict_idle_models()
        self._wd_heartbeat()

        # Phase 8: Apply hive hints (every 4th tick, ~60s)
        if self._tick_count % 4 == 0:
            self._apply_hive_hints()
            self._wd_heartbeat()

        # Phase 9: Report to federation (every 6th tick, ~90s).
        # Investigation found this the most likely culprit for the
        # 1-hour model_lifecycle freeze in the 2026-04-11 incident —
        # the federation HTTP call had no explicit timeout and could
        # hang indefinitely on a dead remote. Heartbeat immediately
        # afterwards so a slow (but not infinite) call doesn't bleed
        # into phases 10-13.
        if self._tick_count % 6 == 0:
            self._report_to_federation()
        self._wd_heartbeat()

        # Phase 10: Process health check + crash recovery
        self._check_process_health()
        self._wd_heartbeat()

        # Phase 11: Process pending crash restarts (with backoff).  Not once
        # stop() has run: the wait above sleeps whole chunks, so it can end
        # after stop() with a restart due.
        self._wait_for_due_llm_restart()
        if self._running:
            self._process_restart_queue()
        self._wd_heartbeat()

        # Phase 12: Swap queue — restore evicted models when space frees up
        self._process_swap_queue()
        self._wd_heartbeat()

        # Phase 13: Pressure alerts to frontend (debounced)
        self._emit_pressure_alerts()

        # Phase 14: Persist access hints (throttled — J211).
        # Cheap I/O (single JSON file, atomic rename) so the rate limit
        # lives in _persist_state_to_disk itself rather than here.
        try:
            self._persist_state_to_disk()
        except Exception:
            logger.exception("_tick: swallowed Exception")

    # ── Hook callbacks (from RuntimeToolManager) ──────────────

    def _on_tool_started(self, tool_name: str, **kwargs):
        """Called when RTM starts a tool."""
        device_str = kwargs.get('device', 'gpu')
        offload_mode = kwargs.get('offload_mode', 'gpu')
        is_inprocess = kwargs.get('inprocess', False)

        if offload_mode == 'cpu_only':
            device = ModelDevice.CPU
        elif offload_mode == 'cpu_offload':
            device = ModelDevice.CPU_OFFLOAD
        else:
            device = ModelDevice.GPU

        offload_info = CPU_OFFLOAD_TABLE.get(tool_name, (False, 0.0, 'none'))
        timeout = DEFAULT_IDLE_TIMEOUTS.get(tool_name, 300.0)
        with self._lock:
            previous = self._models.get(tool_name)

        # Override timeout from env
        env_timeout = os.environ.get(
            f'HEVOLVE_{tool_name.upper()}_IDLE_TIMEOUT')
        if env_timeout:
            try:
                timeout = float(env_timeout)
            except ValueError:
                logger.debug("_on_tool_started: swallowed ValueError", exc_info=True)

        from .vram_manager import VRAM_BUDGETS
        budget = VRAM_BUDGETS.get(tool_name, (0, 0))
        vram_gb = budget[1] if device == ModelDevice.GPU else 0.0
        ram_gb = offload_info[1] if device == ModelDevice.CPU else 0.0

        now = time.time()
        # A caller that knows what kind of model it started says so; a
        # runtime tool is looked up in the catalog / its TOOL_CONFIGS entry.
        try:
            model_type = kwargs.get('model_type') or _tool_model_type(tool_name)
        except ValueError as e:
            # Not tracked, and said so where an operator looks: the runtime
            # manager logs a hook's exception at debug level only, and the
            # startup sync would stop at this tool and miss the live ones
            # after it.
            logger.warning(
                "Lifecycle: %r is running but not tracked (no idle eviction, "
                "no model.loaded event): %s. Fix: give it a catalog_id with a "
                "catalog row, or a model_type, in runtime_manager.TOOL_CONFIGS.",
                tool_name, e)
            return
        with self._lock:
            state = ModelState(
                name=tool_name,
                model_type=model_type,
                device=device,
                priority=ModelPriority.WARM,
                last_access_time=now,
                load_time=now,
                idle_timeout_s=timeout,
                is_sidecar=not is_inprocess,
                supports_cpu_offload=offload_info[0],
                vram_gb=vram_gb,
                ram_gb=ram_gb,
            )
            state.carry_crash_state_from(previous)
            # Apply persisted-from-previous-boot hints so warm-start
            # preference survives restart.  This is the J211 fix for
            # the cold-load penalty after Nunba is killed + relaunched.
            hint = self._persisted_hints.pop(tool_name, None)
            # From the record standing now, not `previous`: the orchestrator may
            # have rebuilt it between the two lock blocks.
            state.carry_in_use_from(self._models.get(tool_name), hint or {})
            if hint:
                try:
                    state.access_count = int(hint.get('access_count', 0) or 0)
                    # prior last_access_time preserved as a hint; the
                    # current boot's load time overrides so idle math
                    # starts fresh.  The prior timestamp is only used to
                    # reason about popularity (see _apply_hive_hints).
                    prior_access = float(hint.get('last_access_time', 0.0) or 0.0)
                    if prior_access and (now - prior_access) < LIFECYCLE_STALENESS_S:
                        # Boost priority for recently-used models so the
                        # first request after restart doesn't get stuck
                        # behind a cold-load.
                        state.priority = ModelPriority.WARM
                        state.hive_boost = True
                    if hint.get('pinned'):
                        state.pinned = True
                    # J214: a pending pressure_evict_only staged via
                    # set_pressure_evict_only() applies at start-time
                    # so the TTS backend the user just picked never
                    # enters the idle-sweep phase on its first load.
                    if 'pressure_evict_only' in hint:
                        state.pressure_evict_only = bool(
                            hint['pressure_evict_only'])
                except Exception:
                    logger.exception("_on_tool_started: swallowed Exception")
            # The orchestrator's registration may have taken the staged pin before this rebuild.
            state.carry_temporary_pin_from(self._models.get(tool_name), hint or {})
            self._models[tool_name] = state

        # Notify UI: model loaded — include capabilities from catalog
        # so UI knows what features are now available
        self._emit_event('model.loaded', {
            'model': tool_name,
            'device': device_str,
            'vram_gb': vram_gb,
            'capabilities': self._get_model_capabilities(tool_name),
        })

    def _on_tool_stopped(self, tool_name: str, **kwargs):
        """Called when RTM stops a tool."""
        with self._lock:
            state = self._models.get(tool_name)
            if state:
                state.device = ModelDevice.UNLOADED
                state.priority = ModelPriority.IDLE
                state.vram_gb = 0.0
                state.ram_gb = 0.0
                # The in-use mark stays: its holder releases it in its own
                # finally (an open mic, when it closes), not the tool's stop.

        # Persist the release — even if we crash immediately after,
        # the next boot has a fresh snapshot of which models were in use.
        try:
            self._persist_state_to_disk(force=True)
        except Exception:
            logger.exception("_on_tool_stopped: swallowed Exception")

        # Notify UI: model unloaded — these capabilities are now unavailable
        self._emit_event('model.unloaded', {
            'model': tool_name,
            'capabilities': self._get_model_capabilities(tool_name),
        })
        # Room may have returned: the loop ticks now, never this caller (_wd_sleep).
        self._wake.set()

    # ── Cross-restart persistence (J211) ──────────────────────
    #
    # The lifecycle state file was declared as LIFECYCLE_STATE_FILE at
    # module top but never written until the 2026-04-18 live audit
    # flagged the gap.  We persist a compact, user-scoped JSON doc:
    #
    #   {
    #     "version": 1,
    #     "saved_at": 1713456789.12,
    #     "models": {
    #        "indic_parler": {
    #          "last_access_time": 1713450000.0,
    #          "access_count": 17,
    #          "pinned": false
    #        },
    #        ...
    #     }
    #   }
    #
    # Reload happens ONCE in __init__.  Save happens throttled inside
    # _tick (every _persist_interval_s) and on every model stop event.
    # Stale entries (older than LIFECYCLE_STALENESS_S) are discarded at
    # load-time so a 6-month-old hint doesn't distort today's boot.
    # No secrets / credentials / PII are persisted — only tool names
    # and access counters.

    def _load_persisted_state(self) -> Dict[str, dict]:
        """Read the on-disk hint doc and return the map of models.

        Returns an empty dict if the file is missing, malformed, or
        older than LIFECYCLE_STALENESS_S (entries are filtered on
        that threshold to avoid pinning stale models).
        """
        try:
            if not LIFECYCLE_STATE_FILE.exists():
                return {}
            with open(LIFECYCLE_STATE_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            return {}

        models = data.get('models') if isinstance(data, dict) else None
        if not isinstance(models, dict):
            return {}

        now = time.time()
        fresh: Dict[str, dict] = {}
        for name, hint in models.items():
            if not isinstance(hint, dict):
                continue
            last = float(hint.get('last_access_time', 0.0) or 0.0)
            # Stale entries get dropped — a week-old hint is worse than
            # no hint (it would keep a model the user no longer uses).
            if last and (now - last) > LIFECYCLE_STALENESS_S:
                continue
            fresh[name] = hint
        if fresh:
            logger.info(
                f"Lifecycle: loaded {len(fresh)} persisted hint(s) "
                f"from {LIFECYCLE_STATE_FILE}"
            )
        return fresh

    def _persist_state_to_disk(self, force: bool = False) -> None:
        """Write current access hints to disk.

        Throttled to at most one write per _persist_interval_s unless
        ``force=True`` (used from _on_tool_stopped so a user-visible
        release is recorded immediately).  Writes are atomic via
        rename-tmpfile-to-target so a crash mid-write can't leave a
        half-written JSON blob behind.
        """
        now = time.time()
        if not force and (now - self._last_persist_time) < self._persist_interval_s:
            return

        with self._lock:
            payload = {
                'version': 1,
                'saved_at': now,
                'models': {
                    name: {
                        'last_access_time': s.last_access_time,
                        'access_count': s.access_count,
                        # A temporary pin (set_pinned) ends with a restart: saved, it came
                        # back as a permanent one at the next boot.
                        'pinned': bool(s.pinned and not s.pin_temporary),
                    }
                    for name, s in self._models.items()
                    if s.last_access_time > 0
                },
            }

        try:
            LIFECYCLE_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = LIFECYCLE_STATE_FILE.with_suffix('.json.tmp')
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            # Atomic rename — survives a crash mid-write.  On Windows,
            # os.replace handles "target exists" correctly.
            os.replace(tmp, LIFECYCLE_STATE_FILE)
            self._last_persist_time = now
        except Exception as e:
            logger.debug(f"Lifecycle: persist skipped ({e})")

    # ── Access tracking (called by tool wrappers) ─────────────

    @contextmanager
    def inference_guard(self, tool_name: str, counts_as_use: bool = True):
        """Context manager — prevents eviction during active inference.

        ``counts_as_use`` False holds the model without stamping it used: work a model does for
        itself (avatarforcing_idle's idle clip) is never evicted from under it while it runs, and
        leaves the idle timer where the last real use put it, so that work never keeps the model
        loaded on its own account (review of #170, 2026-12-07).

        A model not tracked yet still counts: the mark is staged in its hint, as
        set_pressure_evict_only stages a pin, and the record built for it later takes
        it (_on_tool_started; the orchestrator's _register_lifecycle).  The desktop mic
        opens at boot, before the STT worker's first start, and holds Whisper for as
        long as it is open (owner 12-07).  A staged mark is never written to disk."""
        with self._lock:
            state = self._models.get(tool_name)
            if state:
                state.active_inference_count += 1
                if counts_as_use:
                    state.last_access_time = time.time()
                    state.access_count += 1
                    state.access_count_session += 1
            else:
                staged = self._persisted_hints.setdefault(tool_name, {})
                staged['active_inference_count'] = int(
                    staged.get('active_inference_count', 0) or 0) + 1
        try:
            yield
        finally:
            with self._lock:
                state = self._models.get(tool_name)
                if state:
                    state.active_inference_count = max(
                        0, state.active_inference_count - 1)
                else:
                    staged = self._persisted_hints.get(tool_name)
                    if staged is not None:
                        left = int(staged.pop('active_inference_count', 0) or 0) - 1
                        if left > 0:
                            staged['active_inference_count'] = left
                        elif not staged:
                            self._persisted_hints.pop(tool_name, None)

    def notify_access(self, tool_name: str, proves_health: bool = True):
        """Lightweight access notification. Updates timestamps + counters.

        Also resets crash count on successful access — confirms recovery.
        ``proves_health`` False for a mark that is not a use (the orchestrator's
        registration right after a start): a start is not recovery, or a
        sidecar that opens its port and then dies would restart forever
        (review rv_58b)."""
        with self._lock:
            state = self._models.get(tool_name)
            if state:
                state.last_access_time = time.time()
                state.access_count += 1
                state.access_count_session += 1
                # Successful access = process is healthy, reset crash state
                if proves_health and state.crash_count > 0:
                    logger.info(f"Model {tool_name} recovered after "
                                f"{state.crash_count} crash(es)")
                    state.crash_count = 0
                    state.restart_backoff_s = 0.0
                    state.downgraded = False

    # ── Tick phases ───────────────────────────────────────────

    def _refresh_memory_state(self):
        """Re-read actual GPU state and sync with RTM running state."""
        try:
            from .vram_manager import vram_manager
            vram_manager.refresh_gpu_info()
        except Exception:
            logger.exception("_refresh_memory_state: swallowed Exception")

        # Sync with RTM's actual process state.  A sidecar whose process has EXITED is left to the
        # process health check (phase 10), which reports it, classifies the exit, releases its
        # VRAM and catalog row and queues its restart.  Marking it unloaded here first made phase
        # 10 skip it, with no line in any log (build #14: the face, ended with exit code 1, was
        # never reported and its row stayed loaded, #58; review rv_58).  A process that is up but
        # not serving its port is still recorded as unloaded here, now with a line.  Each tool on
        # its own: one tool's error no longer ends the sync for the tools after it.
        try:
            from .runtime_manager import runtime_tool_manager, TOOL_CONFIGS
        except Exception:
            logger.exception("_refresh_memory_state: RTM state unavailable")
            TOOL_CONFIGS = {}
        for tool_name in list(TOOL_CONFIGS):
            try:
                proc = runtime_tool_manager._processes.get(tool_name)
                if proc is not None and proc.poll() is not None:
                    continue  # exited: phase 10 reports and handles it
                is_alive = runtime_tool_manager._is_server_alive(tool_name)
                with self._lock:
                    state = self._models.get(tool_name)
                    if state and not is_alive and state.device != ModelDevice.UNLOADED:
                        state.device = ModelDevice.UNLOADED
                        state.priority = ModelPriority.IDLE
                        state.vram_gb = 0.0
                        state.ram_gb = 0.0
                        logger.info(f"Lifecycle: '{tool_name}' is not serving; recorded as unloaded")
            except Exception:
                logger.exception(f"_refresh_memory_state: '{tool_name}' not synced")

    def _update_priorities(self):
        """Recalculate priority for every tracked model.

        Respects two eviction-policy flags on each ModelState:

          * ``pinned`` — the model is always ACTIVE; no matter how
            long it idles, it is never demoted to EVICTABLE. Applied
            to the draft 0.8B classifier which every chat message
            hits first.

          * ``pressure_evict_only`` — the model never enters the
            EVICTABLE priority through the passive idle path, so the
            idle sweep never takes it; it stays a candidate for the
            VRAM / RAM / CPU pressure responses at IDLE.  The active
            voice (J214) carries it.  Main-tier chat LLMs carry it
            too, but no eviction path unloads a language-model record
            (``ModelState.is_language_model``), so for them it only caps
            the priority.  A voice on the CPU is kept the same way
            (``ModelState.kept_through_idle``).
        """
        now = time.time()
        with self._lock:
            for state in self._models.values():
                if state.device == ModelDevice.UNLOADED:
                    continue

                # Pinned or in use: ACTIVE, the class no picker takes.
                if state.pinned_or_in_use():
                    state.priority = ModelPriority.ACTIVE
                    continue

                # No idle timeout (0): its row asks for no idle sweep, so
                # idleness never lowers it (pressure still may take it).  0
                # used to read as past the timeout at once.
                if state.idle_timeout_s <= 0:
                    state.priority = ModelPriority.WARM
                    continue

                idle_s = (now - state.last_access_time
                          if state.last_access_time else float('inf'))

                if idle_s < state.idle_timeout_s * 0.5:
                    state.priority = ModelPriority.WARM
                elif idle_s < state.idle_timeout_s:
                    # Hive boost extends warm period
                    if state.hive_boost:
                        state.priority = ModelPriority.WARM
                    else:
                        state.priority = ModelPriority.IDLE
                else:
                    # Past the idle timeout. A normal model becomes
                    # EVICTABLE and is swept up by _evict_idle_models
                    # in phase 7. A pressure_evict_only model, or a
                    # voice on the CPU, is capped at IDLE so it survives
                    # the passive sweep and only gets unloaded when
                    # memory pressure forces the hand (phases 3 and 4).
                    if state.kept_through_idle():
                        state.priority = ModelPriority.IDLE
                    else:
                        state.priority = ModelPriority.EVICTABLE

    def _detect_vram_pressure(self) -> bool:
        """True if current VRAM usage exceeds threshold."""
        try:
            from .vram_manager import vram_manager
            pct = vram_manager.get_vram_usage_pct()
            return pct >= self._vram_pressure_pct
        except Exception:
            return False

    def load_crosses_vram_line(self, name: str, need_gb: float) -> bool:
        """True when a load of ``need_gb`` now would leave the card at or over the pressure line
        (_detect_vram_pressure's), for a model pressure could take (not pinned, not in use).
        False for an unknown card, as before (#181, hartos-c9 verdict 12-08)."""
        if self.pinned_or_in_use(name):
            return False
        try:
            from .vram_manager import vram_manager
        except ImportError:
            logger.debug("load_crosses_vram_line: card not read for %s", name, exc_info=True)
            return False
        # The total first: a card with no total is an unknown card, answered before its free
        # VRAM is read (hartos-c9 verdict F3; slot 1208c: free read first failed a face start).
        total = vram_manager.get_total_vram()
        if total <= 0:
            return False
        free = vram_manager.get_free_vram()
        return (total - (free - need_gb)) / total * 100 >= self._vram_pressure_pct

    def _detect_ram_pressure(self) -> bool:
        """True if system RAM usage exceeds threshold."""
        try:
            import psutil
            return psutil.virtual_memory().percent >= self._ram_pressure_pct
        except ImportError:
            return False

    def _detect_cpu_pressure(self) -> bool:
        """True if CPU usage exceeds threshold."""
        try:
            import psutil
            pct = psutil.cpu_percent(interval=None)
            return pct >= self._cpu_pressure_pct
        except ImportError:
            return False

    #: How often phase 6 keeps the stored voices and faces within their share of the disk, and how
    #: often under disk pressure.  The share, the folders and the order (oldest first) are
    #: core.spoken_media's; nothing here names a folder (review hartos-17, stored face MUST 3).
    SPOKEN_MEDIA_PRUNE_S = 600.0
    SPOKEN_MEDIA_PRUNE_UNDER_PRESSURE_S = 60.0

    def _maybe_prune_spoken_media(self, disk_pressure: bool) -> bool:
        """Keep the replies' stored voices and faces within their share of the free disk: every
        SPOKEN_MEDIA_PRUNE_S, or every SPOKEN_MEDIA_PRUNE_UNDER_PRESSURE_S while the disk is short.
        True when it ran.  A failure is logged and never breaks the tick.  Safe on central and
        regional nodes: the folders are home- and models-root-relative and missing ones are skipped.
        The wall clock, as the rest of this module: a clock change only moves the next prune."""
        now = time.time()
        every = (self.SPOKEN_MEDIA_PRUNE_UNDER_PRESSURE_S if disk_pressure
                 else self.SPOKEN_MEDIA_PRUNE_S)
        if self._spoken_media_pruned_at and now - self._spoken_media_pruned_at < every:
            return False
        self._spoken_media_pruned_at = now
        try:  # every finished face goes on the audit trail before anything is pruned (MUST 4)
            from integrations.service_tools.avatarforcing_tool import settle_faces
            settle_faces()
        except Exception:
            logger.warning("spoken media: faces not settled", exc_info=True)
        try:
            from core.spoken_media import prune_spoken_media
            prune_spoken_media()
        except Exception:
            logger.warning("spoken media: prune failed; the next try is in %.0f s", every,
                           exc_info=True)
        return True

    def _detect_disk_pressure(self) -> bool:
        """True if free disk space is below minimum threshold."""
        try:
            code_root = os.environ.get(
                'HEVOLVE_CODE_ROOT',
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            usage = shutil.disk_usage(code_root)
            free_gb = usage.free / (1024 ** 3)
            return free_gb < self._disk_free_min_gb
        except Exception:
            return False

    def _respond_to_vram_pressure(self):
        """Evict or offload GPU models to relieve VRAM pressure.

        Walks _eviction_order (unknown priorities, then EVICTABLE, IDLE,
        WARM; idle longest first in each) until pressure clears: EVICTABLE
        is unloaded; any other model that can offload is offloaded to CPU;
        an IDLE model that cannot offload is unloaded; WARM and unknown ones
        that cannot offload are left.  Never touches ACTIVE models or
        language-model records (llama-server owns that memory), nor a
        model pinned or in use (ModelState.pinned_or_in_use), read from the
        record now: ACTIVE is refreshed once per tick, so a hold taken since
        the last tick was unloaded here.
        """
        with self._lock:
            candidates = _eviction_order(
                [s for s in self._models.values()
                 if s.device in (ModelDevice.GPU, ModelDevice.CPU_OFFLOAD)
                 and s.priority != ModelPriority.ACTIVE
                 and not s.pinned_or_in_use()
                 and not s.is_language_model()])
            # Work on a copy of names to avoid modifying dict during iteration
            candidate_names = [(s.name, s.priority, s.supports_cpu_offload)
                               for s in candidates]

        for name, priority, can_offload in candidate_names:
            if not self._detect_vram_pressure():
                break  # Pressure relieved

            # Named like the CPU-pressure and idle paths: unnamed, the face this took on #37
            # (8 Dec 22:26:48 IST) read as a crash with no error (#220).
            if priority == ModelPriority.EVICTABLE:
                logger.info(f"Lifecycle: evicting '{name}' due to VRAM pressure")
                self._do_unload(name)
            elif can_offload:
                logger.info(f"Lifecycle: offloading '{name}' to the CPU due to VRAM pressure")
                self._do_offload_to_cpu(name)
            elif priority in (ModelPriority.IDLE, ModelPriority.EVICTABLE):
                logger.info(f"Lifecycle: evicting '{name}' due to VRAM pressure")
                self._do_unload(name)

    def _respond_to_ram_pressure(self):
        """Unload CPU models under RAM pressure, in _eviction_order (the
        most evictable class first, idle longest first in each).

        A model pinned or in use is never taken (ModelState.pinned_or_in_use,
        read from the record now, not through the once-per-tick ACTIVE), so
        a draft classifier offloaded to CPU for any reason still survives RAM
        pressure.  Language-model records are skipped: llama-server owns that
        memory.
        """
        with self._lock:
            candidates = _eviction_order(
                [s for s in self._models.values()
                 if s.device == ModelDevice.CPU
                 and s.priority != ModelPriority.ACTIVE
                 and not s.pinned_or_in_use()
                 and not s.is_language_model()])
            names = [s.name for s in candidates]

        for name in names:
            if not self._detect_ram_pressure():
                break
            self._do_unload(name)

    def _respond_to_cpu_pressure(self):
        """Reduce system load by evicting non-essential models.

        Under CPU pressure, background model processes consume cycles.
        Evict EVICTABLE and IDLE models to free CPU for user-facing
        work. Pinned models are exempt as a second safety net, and so are
        language-model records: llama-server owns that process, so the
        unload frees nothing and only marks the main model unloaded.
        """
        with self._lock:
            evictable = [
                s.name for s in self._models.values()
                if s.priority in (ModelPriority.EVICTABLE, ModelPriority.IDLE)
                and s.device != ModelDevice.UNLOADED
                and not s.pinned_or_in_use()
                and not s.is_language_model()
            ]
        for name in evictable:
            logger.info(f"Lifecycle: evicting '{name}' due to CPU pressure")
            self._do_unload(name)

    def _evict_idle_models(self):
        """Background GC: unload models past their idle timeout.

        Belt-and-suspenders: the ``pinned`` and ``pressure_evict_only``
        guards live in :meth:`_update_priorities` which never demotes
        those models to EVICTABLE, so they don't appear in the
        candidate list below.  The record is asked again here
        (ModelState.pinned_or_in_use), when the list is built and again
        before each unload: a direct EVICTABLE (e.g. manual admin
        eviction), a pin, or a hold taken while an earlier candidate was
        unloading still keeps the model.  A language-model record is
        skipped even then (ModelState.is_language_model): llama-server
        owns that memory.
        """
        now = time.time()
        with self._lock:
            evictable = [
                s.name for s in self._models.values()
                if s.priority == ModelPriority.EVICTABLE
                and s.device != ModelDevice.UNLOADED
                and not s.pinned_or_in_use()
                and not s.is_language_model()
                and s.idle_timeout_s > 0     # 0: no idle sweep
            ]

        for name in evictable:
            with self._lock:
                state = self._models.get(name)
                kept = state is None or state.pinned_or_in_use()
            if kept:
                continue
            idle_s = now - state.last_access_time if state.last_access_time else float('inf')
            if idle_s > state.idle_timeout_s:
                logger.info(
                    f"Lifecycle: evicting idle model '{name}' "
                    f"(idle {idle_s:.0f}s > timeout {state.idle_timeout_s:.0f}s)")
                self._do_unload(name)

    # ── Load/Unload/Offload operations ────────────────────────

    @staticmethod
    def _loader_says_live(loader, entry) -> bool:
        """The loader's own live probe (ModelLoader.is_loaded); a probe that fails is not live."""
        try:
            return getattr(loader, 'is_loaded', lambda _e: False)(entry) is True
        except Exception as e:
            logger.debug(f"Lifecycle: is_loaded probe failed for {getattr(entry, 'id', entry)}: {e}")
            return False

    def _do_unload(self, tool_name: str) -> bool:
        """Unload a model via RuntimeToolManager, or through the orchestrator
        when it is a row of a loader HARTOS owns (model_orchestrator.
        HARTOS_LOADERS, which stamp their own use): that loader stops what it
        started, where stop_tool knows only runtime tools and, for such a
        row, stopped nothing and only marked the record unloaded (design 1125
        M1).  A loader also gets a row whose unload stops exactly that row
        (ModelLoader.unload_stops_only_this_row: the caption server's row,
        design 1125 M5).  Every other loader's row still goes to stop_tool:
        through its loader, Nunba's STT row stopped Whisper (review of 5ecf725e8).

        Returns False when nothing is stopped: the model is in use
        (ModelState.in_use, read now, so a hold taken after an eviction path
        listed it still keeps it), or such a row is still running after its
        loader's stop; its record is then left as it was, so nothing reads a
        running model as gone.  Otherwise True (before 2026-11-30 it answered
        nothing)."""
        with self._lock:
            state = self._models.get(tool_name)
            if state is not None and state.in_use():
                logger.info(f"Lifecycle: '{tool_name}' is in use; not unloaded")
                return False
        try:
            from . import model_orchestrator
            # The live orchestrator only: with none in this process no loader
            # is registered, and none is built from here.
            orch = getattr(model_orchestrator, '_orchestrator_instance', None)
            entry = orch._catalog.get(tool_name) if orch is not None else None
            loader = orch._loaders.get(entry.model_type) if entry is not None else None
            if loader is not None and (
                    entry.model_type in model_orchestrator.HARTOS_LOADERS
                    or getattr(loader, 'unload_stops_only_this_row', lambda _e: False)(entry) is True):
                # orch.unload answers False both when the loader's stop could not act (the row
                # stays loaded) and when the catalog had the row unloaded already; a server
                # started around the orchestrator may still serve then, so the loader's own
                # probe decides.  Read after the call: a concurrent unload may have stopped it.
                if not orch.unload(tool_name) and (
                        getattr(entry, 'loaded', False) or self._loader_says_live(loader, entry)):
                    logger.warning(f"Lifecycle: '{tool_name}' is still running after its "
                                   f"loader's stop; its record is left as it was")
                    return False
                self._on_tool_stopped(tool_name)
                logger.info(f"Lifecycle: unloaded '{tool_name}' through its loader")
                return True
        except Exception as e:
            logger.warning(f"Lifecycle: unloading '{tool_name}' through its loader "
                           f"failed, stopping it as a runtime tool: {e}")
        try:
            from .runtime_manager import runtime_tool_manager
            runtime_tool_manager.stop_tool(tool_name)
            # on_tool_stopped hook will update our state
            logger.info(f"Lifecycle: unloaded '{tool_name}'")
        except Exception as e:
            logger.debug(f"Lifecycle unload error for {tool_name}: {e}")
        return True

    def _do_offload_to_cpu(self, tool_name: str) -> bool:
        """Migrate a GPU model to CPU."""
        offload_info = CPU_OFFLOAD_TABLE.get(tool_name)
        if not offload_info or not offload_info[0]:
            return False

        with self._lock:
            state = self._models.get(tool_name)
            if not state or state.device == ModelDevice.CPU:
                return False
            if state.in_use():
                return False

        _, cpu_ram_gb, method = offload_info
        success = False

        if method == 'torch_to_cpu':
            success = self._offload_torch_to_cpu(tool_name)
        elif method == 'restart_cpu':
            success = self._offload_via_restart(tool_name)

        if success:
            with self._lock:
                state = self._models.get(tool_name)
                if state:
                    old_vram = state.vram_gb
                    state.device = ModelDevice.CPU
                    state.vram_gb = 0.0
                    state.ram_gb = cpu_ram_gb
            try:
                from .vram_manager import vram_manager
                vram_manager.release(tool_name)
            except Exception:
                logger.exception("_do_offload_to_cpu: swallowed Exception")
            logger.info(f"Lifecycle: offloaded '{tool_name}' to CPU")

        return success

    def _offload_torch_to_cpu(self, tool_name: str) -> bool:
        """Move in-process model to CPU / unload to free VRAM."""
        if tool_name == 'whisper':
            try:
                # faster-whisper (CTranslate2) — used by Nunba. No .cpu() method,
                # must set to None and clear cache to free VRAM.
                from .whisper_tool import unload_whisper
                unload_whisper()
                return True
            except Exception as e:
                logger.debug(f"Whisper offload failed: {e}")
        return False

    def _offload_via_restart(self, tool_name: str) -> bool:
        """Stop and restart a sidecar tool with cpu_only offload mode."""
        try:
            from .runtime_manager import runtime_tool_manager, TOOL_CONFIGS
            runtime_tool_manager.stop_tool(tool_name)
            config = TOOL_CONFIGS.get(tool_name)
            if config and not config.get('is_inprocess'):
                result = runtime_tool_manager._start_sidecar(
                    tool_name, config, 'cpu_only')
                return result.get('running', False)
        except Exception as e:
            logger.debug(f"Restart offload for {tool_name} failed: {e}")
        return False

    # ── Phase 10-13: Process Health, Crash Recovery, Swap, Alerts ──

    # Exit codes that indicate OOM kill
    _OOM_EXIT_CODES = {
        137,   # Linux SIGKILL (128 + 9) — typical OOM killer
        -9,    # Python representation of SIGKILL
        9,     # Raw SIGKILL
        3221225477,  # Windows 0xC0000005 — access violation (often OOM-related)
        3221225725,  # Windows 0xC00000FD — stack overflow
    }

    def _check_process_health(self):
        """Phase 10: Detect dead processes and classify crash vs clean exit.

        For each model we think is loaded, verify the actual process is alive.
        If dead: record exit code, classify OOM vs clean, queue restart.
        """
        dead_models = []

        # Check RTM-managed sidecar processes.  Each tool is checked on its own: one tool's error
        # used to end the scan for every tool after it, at debug level, so their deaths would go
        # unseen with no line in any log.
        try:
            from .runtime_manager import runtime_tool_manager, TOOL_CONFIGS
        except Exception as e:
            logger.warning(f"Health check RTM scan unavailable: {e}", exc_info=True)
            TOOL_CONFIGS = {}
        for tool_name in list(TOOL_CONFIGS):
            try:
                with self._lock:
                    state = self._models.get(tool_name)
                    if not state or state.device == ModelDevice.UNLOADED:
                        continue

                proc = runtime_tool_manager._processes.get(tool_name)
                config = TOOL_CONFIGS.get(tool_name, {})

                if config.get('is_inprocess'):
                    # In-process models — check module-level state
                    if not runtime_tool_manager._is_server_alive(tool_name):
                        dead_models.append((tool_name, None, 'inprocess'))
                elif proc is not None:
                    exit_code = proc.poll()
                    if exit_code is not None:
                        dead_models.append((tool_name, exit_code, 'sidecar'))
                else:
                    # No process object but state says loaded — stale state
                    dead_models.append((tool_name, None, 'orphan'))
            except Exception as e:
                logger.warning(f"Health check RTM scan error on {tool_name}: {e}", exc_info=True)

        # Check LLM (llama.cpp) process — not managed by RTM
        try:
            self._check_llm_health(dead_models)
        except Exception as e:
            # CRITICAL: previous code was `except Exception: pass` which
            # silently masked LLM watchdog failures.  The user's "main LLM
            # cannot die" rule requires every health-check failure to be
            # visible in the log.  Log + traceback so the next iteration
            # of root-cause work has signal instead of silence.
            logger.exception(
                f"[LLM-WATCHDOG] _check_llm_health raised {type(e).__name__}: "
                f"{e!s} — main LLM health is now UNKNOWN; "
                f"watchdog will retry on next tick"
            )

        # Process each dead model
        for tool_name, exit_code, proc_type in dead_models:
            logger.warning(
                f"[LLM-WATCHDOG] Dead model queued for handling: "
                f"tool={tool_name} exit_code={exit_code} proc_type={proc_type}"
            )
            self._handle_dead_process(tool_name, exit_code, proc_type)

    def _record_llm_alive(self):
        """Record that the main (external/adopted) llama-server answered an
        HTTP health probe.

        Single source for "the main engine is alive" so BOTH the
        stateless-probe branch (no ``'llm'`` state yet) and the adopted-server
        branch (a stale ``'llm'`` state stuck at UNLOADED because the server
        was spawned outside ``RuntimeToolManager``) converge on the same
        ACTIVE/GPU bookkeeping.

        Without this heal the adopted branch left ``state.device == UNLOADED``
        forever, so ``_check_llm_health`` re-logged a false
        ``state.device=UNLOADED`` warning every tick (#125) and
        ``_update_priorities`` skipped the engine entirely. The model was never
        actually unloading — only the bookkeeping was stale.

        Idempotent: a non-None, already-loaded state is left untouched.
        ``GPU`` is a best-effort default (mirrors the original stateless-probe
        registration); the engine runs GPU-loaded on this class of node.
        """
        with self._lock:
            state = self._models.get('llm')
            if state is None:
                state = ModelState(
                    name='llm',
                    model_type=ModelType.LLM.value,
                    device=ModelDevice.GPU,  # Best-effort default
                    priority=ModelPriority.ACTIVE,
                    vram_gb=0.0,
                    ram_gb=0.0,
                    last_access_time=time.time(),
                    crash_count=0,
                    pressure_evict_only=True,
                )
                self._models['llm'] = state
            elif state.device == ModelDevice.UNLOADED:
                # Adopted server is alive but state was stale (spawned outside
                # RTM -> never marked loaded). Heal in place so the next tick
                # takes the fast path and stops logging a false UNLOADED.
                state.device = ModelDevice.GPU
                state.priority = ModelPriority.ACTIVE
                state.crash_count = 0
                state.last_access_time = time.time()
            # PIN the main engine.  It is an EXTERNAL adopted llama-server the
            # lifecycle CANNOT actually unload, so any pressure eviction only
            # stamps a FALSE device=UNLOADED — which bounces the user's
            # foreground "hi" to the LangChain-local "Loading tools..." rung and
            # evicts piper TTS in the same sweep (the both-symptom ladder
            # demotion seen under daemon-driven CPU pressure).  Healing the state
            # on the next tick (#125) only papered over the churn; pinning
            # PREVENTS it — every eviction rung (VRAM/RAM/CPU/idle) guards on
            # `not s.pinned`, vram_gb=0.0 ⇒ zero pinned-budget cost, and
            # _check_llm_health still supervises a REAL death over HTTP.
            state.pinned = True

    def _check_llm_health(self, dead_models: list):
        """Check llama.cpp server health (separate from RTM sidecar tools).

        Supervises BOTH:
          1. Nunba-managed server via LlamaConfig (primary in bundled mode).
          2. Direct-launch server (self._direct_llama_proc) when Nunba's
             LlamaConfig module isn't available (G3 — standalone / Docker /
             bundled-without-supervisor).

        Either source adding to ``dead_models`` triggers _handle_dead_process,
        which queues a restart through _process_restart_queue.
        """
        with self._lock:
            state = self._models.get('llm')
        # The MAIN LLM is the system's primary engine — per the user's
        # explicit "main LLM cannot die" invariant we MUST keep checking
        # whether it is alive even when our local state thinks it is
        # UNLOADED.  An UNLOADED state can come from:
        #   (a) crash_count exceeded max → _handle_dead_process bailed out
        #   (b) eviction under VRAM pressure
        #   (c) a stale state from a prior boot where Nunba "adopted" an
        #       externally-running server (server_process=None) and never
        #       refreshed device when that adopted server died
        # In every one of those cases, the previous early-return left the
        # main engine permanently dead.  We instead log + continue, so
        # the HTTP probe below can decide.
        if not state:
            # STATELESS PROBE PATH (added 2026-05-08 after live evidence
            # showed llama-server died at 18:47 and the watchdog was blind
            # because Nunba's LlamaConfig.start_server() spawns the server
            # outside RuntimeToolManager — so RTM's `_on_tool_started('llm')`
            # callback never fires and `self._models['llm']` stays absent).
            # Even without a registered state we MUST keep the main engine
            # alive: probe llama-server via Nunba's LlamaConfig directly,
            # and if it's down, queue a restart via the existing
            # `_handle_dead_process` path (which will re-spawn via
            # `LlamaConfig.start_server`).  The fake state we synthesize
            # here lives only inside `_handle_dead_process` (it reads
            # state.crash_count etc.), so we register a minimal one
            # before queueing.
            try:
                from llama.llama_config import LlamaConfig
                _cfg = LlamaConfig()
                if not _cfg.check_server_running():
                    logger.warning(
                        f"[LLM-WATCHDOG] STATELESS-PROBE: llama-server "
                        f"unreachable on port "
                        f"{_cfg.config.get('server_port')!r} and no 'llm' "
                        f"state registered with lifecycle.  Registering a "
                        f"minimal state and queueing restart so the main "
                        f"engine cannot stay dead silently."
                    )
                    # Register a minimal state so _handle_dead_process can
                    # update crash_count + restart_backoff etc.
                    with self._lock:
                        self._models['llm'] = ModelState(
                            name='llm',
                            model_type=ModelType.LLM.value,
                            device=ModelDevice.UNLOADED,
                            priority=ModelPriority.IDLE,
                            vram_gb=0.0,
                            ram_gb=0.0,
                            last_access_time=time.time(),
                            crash_count=0,
                            pressure_evict_only=True,
                        )
                    dead_models.append(('llm', None, 'stateless_probe'))
                    return
                else:
                    # Healthy but unregistered — register state lazily so
                    # subsequent ticks take the fast path with full info.
                    logger.info(
                        f"[LLM-WATCHDOG] STATELESS-PROBE: llama-server is "
                        f"alive on port {_cfg.config.get('server_port')!r} "
                        f"but had no registered state — registering now so "
                        f"future ticks can supervise it."
                    )
                    self._record_llm_alive()
                    return
            except ImportError:
                logger.debug(
                    "[LLM-WATCHDOG] No 'llm' state and LlamaConfig not "
                    "importable (Docker / standalone mode) — relying on "
                    "G3 direct-launch supervision below."
                )
            except Exception as e:
                logger.exception(
                    f"[LLM-WATCHDOG] STATELESS-PROBE raised "
                    f"{type(e).__name__}: {e!s} — main engine health is "
                    f"now UNKNOWN; will retry on next tick"
                )
                return
        if state and state.device == ModelDevice.UNLOADED:
            logger.warning(
                f"[LLM-WATCHDOG] state.device=UNLOADED — investigating "
                f"whether the main engine should be re-loaded "
                f"(crash_count={state.crash_count}, "
                f"last_exit_code={state.last_exit_code}). "
                f"Continuing health check despite UNLOADED — "
                f"main LLM cannot stay dead."
            )

        nunba_handled = False
        try:
            from llama.llama_config import LlamaConfig
            config = LlamaConfig()
            if config.server_process is not None:
                nunba_handled = True
                exit_code = config.server_process.poll()
                if exit_code is not None:
                    logger.warning(
                        f"[LLM-WATCHDOG] Nunba-spawned llama-server died: "
                        f"PID={config.server_process.pid} "
                        f"exit_code={exit_code}"
                    )
                    dead_models.append(('llm', exit_code, 'llm_server'))
                else:
                    logger.debug(
                        f"[LLM-WATCHDOG] Nunba-spawned llama-server alive "
                        f"PID={config.server_process.pid}"
                    )
            else:
                # No Popen handle — either we adopted an external server, OR
                # state thinks it's loaded but the spawning Python process
                # already exited (handle gone with it).  Either way, an
                # HTTP probe is the only authoritative signal.  We do NOT
                # gate on `state.device != UNLOADED` here — the main LLM
                # must be probed even when state is stale (see Bug B in
                # the 2026-05-08 incident: adopt-then-die left the system
                # half-alive because the watchdog stopped probing once
                # state went UNLOADED).
                alive = config.check_server_running()
                if not alive:
                    logger.warning(
                        f"[LLM-WATCHDOG] Adopted/stateless llama-server is "
                        f"UNREACHABLE via HTTP probe — queueing restart. "
                        f"state.device={state.device.value} "
                        f"server_port={config.config.get('server_port')}"
                    )
                    dead_models.append(('llm', None, 'llm_server'))
                    nunba_handled = True
                else:
                    nunba_handled = True
                    logger.debug(
                        "[LLM-WATCHDOG] Adopted llama-server alive (HTTP 200)"
                    )
                    # Heal a stale UNLOADED bookkeeping field: the server was
                    # spawned outside RTM so its 'llm' state can be stuck at
                    # UNLOADED even though it is serving. Without this, line
                    # ~1222 re-logs a false UNLOADED every tick (#125).
                    self._record_llm_alive()
        except ImportError as e:
            # Previous code: `except ImportError: pass` — silent.  Surface
            # this as a log line so when Nunba is bundled-without-supervisor
            # we can see the LlamaConfig path is unavailable and the G3
            # direct-launch path below is being used by design.
            # LOG ONCE, then debug. A module either imports or it does not: this
            # verdict cannot change for the life of the process, so re-logging it
            # on every watchdog tick was ~240 journal lines/hour of pure noise
            # (real-HW 2026-07-19/20 journals are wallpapered with it, which is
            # exactly what makes a real fault hard to spot). Still LOGGED, never
            # silently gulped -- the first occurrence is INFO with the reason, and
            # subsequent ticks stay visible at debug level.
            if not getattr(self, '_llm_import_warned', False):
                self._llm_import_warned = True
                logger.info(
                    f"[LLM-WATCHDOG] LlamaConfig import unavailable "
                    f"({e!s}) - falling through to G3 direct-launch supervision "
                    f"(logged once; further occurrences at debug)"
                )
            else:
                logger.debug(
                    f"[LLM-WATCHDOG] LlamaConfig still unavailable ({e!s})"
                )
        except Exception as e:
            # Previous code only caught ImportError — a real LlamaConfig()
            # instantiation error (e.g. corrupted llama_config.json,
            # filesystem permission error) would propagate up and be
            # swallowed by the outer except in _check_process_health.
            # Log + re-raise so caller's CRITICAL log fires.
            logger.exception(
                f"[LLM-WATCHDOG] LlamaConfig health-check raised "
                f"{type(e).__name__}: {e!s}"
            )
            raise

        # G3: Direct-launch supervision (fires when Nunba not in charge).
        if nunba_handled:
            return
        proc = self._direct_llama_proc
        port = self._direct_llama_port
        if proc is not None:
            exit_code = proc.poll()
            if exit_code is not None:
                logger.warning(
                    f"[G3] direct llama-server died: PID={proc.pid} "
                    f"exit_code={exit_code} port={port}")
                # Clear stale handle so _handle_dead_process → restart
                # can cleanly relaunch via _launch_llama_server_direct.
                try:
                    fh = self._direct_llama_log_fh
                    if fh is not None and not fh.closed:
                        fh.close()
                except Exception:
                    logger.exception("_check_llm_health: swallowed Exception")
                self._direct_llama_proc = None
                self._direct_llama_log_fh = None
                dead_models.append(('llm', exit_code, 'llm_server_direct'))
        elif port is not None and state.device != ModelDevice.UNLOADED:
            # We once launched directly but lost the handle — verify via HTTP.
            # A missing handle + unreachable port == dead server.
            try:
                import urllib.request as _ur
                import urllib.error as _ue
                url = f'http://127.0.0.1:{port}/health'
                try:
                    with _ur.urlopen(url, timeout=2) as resp:
                        if resp.status != 200:
                            dead_models.append(
                                ('llm', None, 'llm_server_direct'))
                except (_ue.URLError, _ue.HTTPError, OSError):
                    dead_models.append(('llm', None, 'llm_server_direct'))
            except Exception as e:
                logger.debug(f"[G3] direct HTTP health check skipped: {e}")

    def _handle_dead_process(self, tool_name: str, exit_code: Optional[int],
                             proc_type: str):
        """Classify crash, update state, queue restart if appropriate."""
        is_oom = exit_code in self._OOM_EXIT_CODES if exit_code is not None else False
        crash_type = 'oom' if is_oom else ('crash' if exit_code else 'disappeared')

        logger.warning(
            f"Dead process detected: {tool_name} "
            f"(exit_code={exit_code}, type={crash_type}, proc={proc_type})")

        with self._lock:
            state = self._models.get(tool_name)
            if not state:
                return

            model_type = state.model_type
            old_device = state.device
            old_vram = state.vram_gb

            # Update state to unloaded
            state.device = ModelDevice.UNLOADED
            state.priority = ModelPriority.IDLE
            state.crash_count += 1
            state.last_crash_time = time.time()
            state.last_exit_code = exit_code
            state.vram_gb = 0.0
            state.ram_gb = 0.0
            # The in-use mark stays: its holder (an open mic) still uses the
            # model, and the restart below serves it; the holder releases it.

            # Exponential backoff: 5s, 10s, 20s, 40s... capped at 300s
            state.restart_backoff_s = min(
                self._base_backoff_s * (2 ** (state.crash_count - 1)),
                self._max_backoff_s
            )

            # MAIN LLM EXEMPTION (user invariant 2026-05-08):
            # "the LLM is the main engine, it cannot die — we observe with
            # watchdogs etc."  For every other tool we honor max_crash_restarts
            # so a permanently-broken sidecar doesn't loop forever.  For 'llm'
            # specifically, we keep retrying — but at the capped backoff
            # interval (300s) so we don't burn CPU on a hopeless box.  The
            # alternative (give up) leaves the system permanently degraded
            # and was the root cause of the 2026-05-08 11:40 → 13:56+ silent
            # outage.
            if tool_name == 'llm':
                should_restart = True
                if state.crash_count > self._max_crash_restarts:
                    # Past the configured ceiling — log loudly so on-call
                    # sees the persistent failure, but keep trying at the
                    # max backoff.  Reset crash_count to the ceiling so
                    # restart_backoff_s stays clamped at _max_backoff_s.
                    logger.error(
                        f"[LLM-WATCHDOG] LLM has crashed {state.crash_count} "
                        f"times (> max_crash_restarts={self._max_crash_restarts})"
                        f" — continuing to retry every {self._max_backoff_s}s "
                        f"because the main engine cannot stay dead. "
                        f"Investigate llama-server log for repeated crash "
                        f"cause."
                    )
            else:
                should_restart = state.crash_count <= self._max_crash_restarts

        # Release VRAM allocation
        try:
            from .vram_manager import vram_manager
            vram_manager.release(tool_name)
        except Exception:
            logger.exception("_handle_dead_process: swallowed Exception")

        # Release from RTM process table
        try:
            from .runtime_manager import runtime_tool_manager
            runtime_tool_manager._processes.pop(tool_name, None)
            runtime_tool_manager._ports.pop(tool_name, None)
        except Exception:
            logger.exception("_handle_dead_process: swallowed Exception")

        # Sync catalog state
        try:
            from integrations.service_tools.model_orchestrator import get_orchestrator
            get_orchestrator().notify_unloaded(model_type, tool_name)
        except Exception:
            logger.exception("_handle_dead_process: swallowed Exception")

        # Emit crash event
        self._emit_event('model.crash', {
            'model': tool_name,
            'crash_type': crash_type,
            'exit_code': exit_code,
            'crash_count': state.crash_count if state else 0,
            'will_restart': should_restart,
        })

        # Queue restart with backoff (if under max retries)
        if should_restart:
            # IDEMPOTENCE GUARD (2026-05-09 starvation fix):
            # If a restart is already queued or in progress, do NOT
            # overwrite it.  Re-queuing every dead-detection tick was
            # the 2026-05-09 starvation bug — retry_after kept getting
            # pushed forward by the latest tick's `now + backoff_s`,
            # so _process_restart_queue's `now >= retry_after` check
            # never succeeded.  Live evidence: 220 `Queued restart for
            # llm` lines, 0 `_restart_llm starting` lines over 7.5h.
            # Keep the original retry_after so the spawn fires.
            with self._lock:
                existing = self._restart_pending.get(tool_name)
            if existing and isinstance(existing, dict):
                if existing.get('in_progress'):
                    logger.debug(
                        f"[LIFECYCLE] {tool_name} restart IN PROGRESS — "
                        f"suppressing re-queue from dead-detection tick"
                    )
                else:
                    eta = max(0, existing.get('retry_after', 0) - time.time())
                    logger.debug(
                        f"[LIFECYCLE] {tool_name} restart already queued "
                        f"(fires in {eta:.0f}s) — keeping original schedule, "
                        f"not re-queuing"
                    )
                return
            retry_after = time.time() + state.restart_backoff_s
            downgrade = is_oom  # OOM → restart on lower resource tier
            self._restart_pending[tool_name] = {
                'retry_after': retry_after,
                'downgrade': downgrade,
                'old_device': old_device.value if old_device else 'gpu',
                'in_progress': False,
            }
            logger.info(
                f"Queued restart for {tool_name} in {state.restart_backoff_s:.0f}s"
                f" (attempt {state.crash_count}/{self._max_crash_restarts})"
                f"{' [DOWNGRADE]' if downgrade else ''}")
        else:
            logger.error(
                f"Model {tool_name} exceeded max restarts "
                f"({self._max_crash_restarts}), giving up. "
                f"Manual intervention required.")
            self._emit_event('model.restart_exhausted', {
                'model': tool_name,
                'crash_count': state.crash_count if state else 0,
            })
        # A model that died left the GPU: the loop ticks now (_wd_sleep).
        self._wake.set()

    def _wait_for_due_llm_restart(self):
        """Phase 11 prelude: run a main-LLM restart in the tick that queued it.

        Phase 10 queues the restart at now + backoff (5 s after a first
        crash), so phase 11 of the same tick found it not yet due and it
        waited a whole interval.  Live 2026-10-21: llama-server on :8080
        crashed 01:02:39, the 120 s tick queued its restart at 01:04:21.895
        ("in 5s"), and it ran at 01:06:26.500 -- 119.6 s after the backoff.

        Sleeps until the restart is due when that comes before the next tick
        and the OS socket table, read, lists nobody listening on the LLM
        port.  The restart path does not stop the old server or wait for its
        process to exit, and start_server's bind test passes over a
        SO_REUSEADDR listener, so a server that may still hold the port (a
        crashed one while its dump is written, or a hung one) is left to the
        next tick, as before.  Loops because _wd_sleep counts monotonic time
        while retry_after is wall time; ends when the manager stops.
        """
        while self._running:
            with self._lock:
                info = self._restart_pending.get('llm')
            if not isinstance(info, dict) or info.get('in_progress'):
                return
            wait_s = info.get('retry_after', 0) - time.time()
            if wait_s <= 0 or wait_s >= self._interval:
                return
            if not self._llm_port_released():
                return
            self._wd_sleep(wait_s)

    @staticmethod
    def _llm_port_released() -> bool:
        """True only when the socket table, read, lists nobody LISTENING on
        the LLM port(s).

        core.resource_governor._llm_listen_rows is the one reader of that
        table.  A row with no PID still holds the port, and a table that
        cannot be read (no psutil, net_connections raising) is "cannot
        tell", never "free".
        """
        try:
            from core.resource_governor import _llm_listen_rows
            return not _llm_listen_rows()
        except Exception:
            logger.exception("_llm_port_released: swallowed Exception")
            return False

    def _process_restart_queue(self):
        """Phase 11: Process pending crash restarts with exponential backoff."""
        now = time.time()
        ready = []
        with self._lock:
            for name, info in list(self._restart_pending.items()):
                if not isinstance(info, dict):
                    continue
                if info.get('in_progress'):
                    # Already being spawned by a prior tick — skip.  Without
                    # this check, two ticks could pull the same entry and
                    # double-spawn (race that motivated the IDEMPOTENCE
                    # GUARD in _handle_dead_process — both halves needed).
                    continue
                if now >= info.get('retry_after', 0):
                    # Mark in_progress instead of deleting.  Retain the
                    # entry so concurrent ticks see in_progress=True and
                    # skip.  We pop the entry only AFTER spawn completes
                    # (success or exception), in the finally block below.
                    info['in_progress'] = True
                    self._restart_pending[name] = info
                    ready.append((name, info))

        for name, info in ready:
            # IDEMPOTENCE: pre-spawn HTTP probe.  If the server came up
            # via an external respawn (user restarted llama-server in a
            # different terminal) between when this restart was queued
            # and now, skip the spawn — don't kill the user's process
            # via stop_server() and re-spawn our own.  Same probe also
            # protects against the race where an earlier _restart_llm
            # already succeeded but a stale queue entry survived.
            if name == 'llm':
                try:
                    from llama.llama_config import LlamaConfig
                    if LlamaConfig().check_server_running():
                        logger.info(
                            f"[LIFECYCLE] {name} already healthy on HTTP "
                            f"probe — skipping queued spawn (idempotent "
                            f"no-op; likely came up via external respawn "
                            f"or earlier _restart_llm)"
                        )
                        # Detect ACTUAL device — Nunba defaults to GPU but
                        # an externally-respawned server (or a Nunba retry
                        # after a CUDA-context loss from sleep/hibernate)
                        # may be on CPU.  Self-review caught the v1 of this
                        # code unconditionally stamping GPU, which would
                        # mislead the catalog/dispatcher.  vram_manager has
                        # an internal cache so this is sub-millisecond after
                        # first call (no nvidia-smi cost per tick).
                        try:
                            from integrations.service_tools.vram_manager import (
                                vram_manager as _vmm,
                            )
                            _gpu_info = _vmm.detect_gpu() or {}
                            _device = (ModelDevice.GPU
                                       if _gpu_info.get('cuda_available')
                                       else ModelDevice.CPU)
                        except Exception:
                            # If vram_manager can't be reached, prefer GPU
                            # since that's the default Nunba launch mode —
                            # next full _check_llm_health tick will resync
                            # if wrong.
                            _device = ModelDevice.GPU
                        with self._lock:
                            self._restart_pending.pop(name, None)
                            # Sync watchdog state so STATELESS-PROBE doesn't
                            # immediately re-detect "dead" and re-queue.
                            st = self._models.get(name)
                            if st:
                                st.device = _device
                                st.priority = ModelPriority.ACTIVE
                                st.last_access_time = time.time()
                        continue
                except Exception:
                    logger.exception("_process_restart_queue: swallowed Exception")  # Probe failed — proceed with spawn
            downgrade = info.get('downgrade', False)
            old_device = info.get('old_device', 'gpu')

            # Decide restart mode
            if downgrade and old_device == 'gpu':
                restart_mode = 'cpu_offload'  # OOM on GPU → try CPU offload
            elif downgrade and old_device == 'cpu_offload':
                restart_mode = 'cpu_only'     # OOM on offload → pure CPU
            else:
                restart_mode = old_device      # Same mode as before

            # The chat model stepped down for a model that still holds the room it made (its
            # 'llm' entry on the swap queue, _chat_room_held) comes back in the mode it runs in
            # now, never above it: 'gpu' would take that room (rv_proj MUST FIX 3).
            if name == 'llm':
                try:
                    from .vram_manager import LLM_BUDGET_KEY, MODE_LADDER, vram_manager
                    ladder = MODE_LADDER.get(LLM_BUDGET_KEY) or ()
                    held = vram_manager.llm_mode()
                    with self._lock:
                        stepped = [e for e in self._swap_queue if e.get('name') == 'llm']
                    if held in ladder and any(self._chat_room_held(e) for e in stepped) and not (
                            restart_mode in ladder
                            and ladder.index(restart_mode) > ladder.index(held)):
                        restart_mode = held
                except Exception:
                    logger.exception("the chat model's stepped mode was not read")

            # A model with measured modes (vram_manager.MODE_LADDER) is not put back on the
            # generic downgrade: an OOM-class exit restarted avatarforcing in 'cpu_offload'
            # (0.40x real time on the measuring laptop), and every live reply after it stalled
            # with its face (critic review, 29 Nov).  For such a model:
            #   * an OOM-class exit: no restart.  The measured pick right after it may be the
            #     mode that just ran out, and a successful start resets crash_count, so it would
            #     restart without end beside the LLM (review rv2).  Its next use starts it
            #     through its setup, whose back-off bounds the tries;
            #   * any other exit: the mode its own start would get now (the pick setup_tool and
            #     start_tool make); 'cpu_only' is no mode it runs in, so no restart;
            #   * a pick that cannot be read: no restart, never the old guess.
            skip = None
            ladder = False
            if name != 'llm':
                try:
                    from .vram_manager import MODE_LADDER
                    ladder = name in MODE_LADDER
                except Exception:
                    ladder = False
            if ladder:
                try:
                    from .runtime_manager import TOOL_CONFIGS, runtime_tool_manager
                    if downgrade:
                        skip = "it ran out of memory"
                    else:
                        restart_mode = runtime_tool_manager.vram.suggest_offload_mode(
                            name, need=(TOOL_CONFIGS.get(name) or {}).get('offload_need'))
                        if restart_mode == 'cpu_only':
                            skip = "no mode of it fits or runs fast enough here now"
                except Exception as e:
                    skip = f"its mode could not be chosen ({type(e).__name__}: {e})"
            if skip:
                logger.warning(f"Not restarting {name}: {skip}; its next use starts it")
                with self._lock:
                    self._restart_pending.pop(name, None)
                self._emit_event('model.restart_skipped', {'model': name, 'reason': skip})
                continue

            logger.info(f"Restarting {name} in {restart_mode} mode"
                        f" (was {old_device}, downgrade={downgrade})")

            success = False
            try:
                if name == 'llm':
                    success = self._restart_llm(restart_mode)
                else:
                    success = self._restart_rtm_tool(name, restart_mode)
            finally:
                # ALWAYS clear the in_progress entry after spawn returns.
                # If we succeeded, no further pending needed.  If we failed
                # and the LLM-EXEMPTION + dead-detection wants another
                # attempt, the next _check_process_health tick re-queues
                # via _handle_dead_process — and that path's IDEMPOTENCE
                # GUARD already prevents starvation by NOT overwriting
                # pending if one already exists.  So pop here is safe.
                # Without this pop, in_progress=True would persist and
                # the entry would be skipped forever by future ticks.
                with self._lock:
                    self._restart_pending.pop(name, None)

            if success:
                with self._lock:
                    state = self._models.get(name)
                    if state:
                        state.downgraded = downgrade
                self._emit_event('model.restarted', {
                    'model': name, 'mode': restart_mode, 'downgraded': downgrade})
            else:
                # Failure path: bump crash_count + backoff, then re-queue
                # ONLY if no entry is currently pending (other ticks may
                # have re-queued via _handle_dead_process while we were
                # spawning).  Same idempotence rule as _handle_dead_process.
                with self._lock:
                    state = self._models.get(name)
                    already_pending = name in self._restart_pending
                    if (state and not already_pending
                            and state.crash_count <= self._max_crash_restarts):
                        state.crash_count += 1
                        state.restart_backoff_s = min(
                            state.restart_backoff_s * 2, self._max_backoff_s)
                        self._restart_pending[name] = {
                            'retry_after': now + state.restart_backoff_s,
                            'downgrade': downgrade,
                            'old_device': restart_mode,
                            'in_progress': False,
                        }

    def _restart_llm(self, mode: str) -> bool:
        """Restart llama.cpp server in specified mode.

        Primary path: Nunba's LlamaConfig (reads ~/.nunba/llama_config.json).
        Fallback: direct subprocess launch (Docker/standalone without Nunba).
        """
        logger.info(
            f"[LLM-WATCHDOG] _restart_llm starting: mode={mode!r} "
            f"(primary path: Nunba LlamaConfig.start_server)"
        )
        # Primary: Nunba manages the server
        try:
            from llama.llama_config import LlamaConfig
            config = LlamaConfig()
            # The mode travels to the spawn as config['run_mode'] (projector_offload.md D3);
            # use_gpu stays a read of it.  It was reduced to use_gpu = (mode == 'gpu') here, so a
            # 'cpu_projector' restart ran the whole model on the CPU.
            config.set_run_mode(mode)
            # The chat model's room is held through the restart (hartos-91's B2).  The start is
            # said first, with its mode, and the old booking leaves before the stop: from the stop
            # until the new server books 'llm', llm_reserve_gb holds what the target mode needs,
            # so a face asking meanwhile gets the free memory less that, and the restart is never
            # starved of its own room.
            said = config.say_where_the_chat_model_goes()
            ok = False
            booked = 0.0
            try:
                from .vram_manager import LLM_LEDGER_KEY, vram_manager
                booked = vram_manager.get_allocations().get(LLM_LEDGER_KEY) or 0.0
                vram_manager.release(LLM_LEDGER_KEY)
            except Exception:
                logger.exception("_restart_llm: the old booking was not released")
            try:
                logger.info(
                    f"[LLM-WATCHDOG] Calling LlamaConfig.stop_server() to clean "
                    f"up any half-alive server state before restart"
                )
                config.stop_server()
                if config.check_server_running() is True:
                    # The stop could not act (its port's socket table unread, or what serves
                    # there is no llama-server it may stop): a start now adopts the old server
                    # in its old mode, and a restart into another mode would change nothing.
                    # Only an explicit True counts, as request_swap reads a stop's answer.
                    # The old server still holds its memory, so its booking goes back, through
                    # Nunba's one writer of the row (rv_proj MUST FIX 2: released, every later
                    # step down stopped at "holds no GPU room").
                    logger.error(
                        f"[LLM-WATCHDOG] restart into {mode!r} not made: the server on "
                        f"port {config.config.get('server_port')} still serves after the stop")
                    if booked:
                        try:
                            from llama.llama_config import book_llm_vram
                            book_llm_vram(vram_manager, booked)
                        except Exception:
                            logger.exception("_restart_llm: the booking was not put back")
                    return False
                config._save_config()
                logger.info(
                    f"[LLM-WATCHDOG] Calling LlamaConfig.start_server() "
                    f"(run_mode={mode!r}, use_gpu={config.config['use_gpu']}, "
                    f"port={config.config.get('server_port')})"
                )
                ok = config.start_server()
            finally:
                # Closed as not served, whatever the start answered: this say only held the room
                # through the stop.  start_server closes its own start, as served only when it
                # spawned the server; a start that reused one (another start's, on the port) spawned
                # nothing, and an ok from it here wrote this restart's mode over the mode that
                # serves (rv_324a M1; installed #60, 20 Dec 15:24 IST: llm_mode 'gpu' over a
                # cpu_projector server, so the give-back did nothing and the next step down
                # restarted into the mode it had).
                if said:
                    config._chat_model_start_ended(False, said)
            if ok:
                logger.info(
                    f"[LLM-WATCHDOG] Nunba LLM restart SUCCEEDED on port "
                    f"{config.config.get('server_port')}"
                )
            else:
                logger.error(
                    f"[LLM-WATCHDOG] Nunba LLM restart RETURNED FALSE "
                    f"from start_server() — caller will re-queue with "
                    f"backoff.  Check llama_server_<port>.log for the "
                    f"underlying spawn failure."
                )
            return ok
        except ImportError:
            logger.info(
                "[LLM-WATCHDOG] Nunba LlamaConfig not importable — "
                "falling through to direct llama-server launch (G3 path)"
            )
        except Exception as e:
            logger.exception(
                f"[LLM-WATCHDOG] Nunba LLM restart raised "
                f"{type(e).__name__}: {e!s} — caller will re-queue with "
                f"backoff"
            )
            return False

        # Fallback: direct launch (Docker/standalone)
        return self._launch_llama_server_direct(mode)

    def _launch_llama_server_direct(self, mode: str) -> bool:
        """Launch llama-server directly without Nunba.

        Uses model_catalog for model selection, port_registry for port,
        compute_config for parallel slots, vram_manager for GPU detection.
        """
        import subprocess as _sp

        # ADOPT, never duplicate.  This spawns on `port_registry.get_port('llm')`
        # — the SAME port an already-running main engine holds — with no check of
        # its own, so without this guard a second main llama-server gets launched
        # against the one that is already serving.  On HART OS that owner is
        # systemd (hart-llm.service): the OS builds llama.cpp and supervises it,
        # per "HART OS owns the model+VRAM stack natively" (nixos/packages/
        # nunba.nix, Gate 4).  Until 2026-08-24 this could not fire only because
        # _find_llama_server_binary() found nothing on HART OS, and the moment the
        # OS started publishing llama-server on PATH (so the captioner and
        # model_onboarding could find it) that accident stopped protecting us.
        # An accident is not a guard, so state the rule.
        #
        # Reuses what this file already does elsewhere: the canonical prober and
        # the existing "adopted server" bookkeeping (_record_llm_alive), the same
        # single source the stateless-probe and adopted-server branches of
        # _check_llm_health use.  Returning True is correct — the caller asked for
        # a live main engine, and there is one.
        try:
            from core.health_probe import probe_llm
            if (probe_llm() or {}).get('status') == 'up':
                logger.info(
                    "[G3] a main llama-server is already serving — adopting it "
                    "instead of launching a second one")
                self._record_llm_alive()
                return True
        except ImportError:
            pass          # no canonical prober here; fall through to launching
        except Exception as e:
            logger.debug(f"[G3] adopt-probe skipped: {e!r}")

        # Find llama-server binary
        server_bin = self._find_llama_server_binary()
        if not server_bin:
            logger.error("llama-server binary not found")
            return False

        # Find the model and its companion files (projector, engram)
        model_path, mmproj_path, engram_path = self._find_model_files()
        if not model_path:
            logger.error("No GGUF model file found")
            return False

        # Port from registry
        try:
            from core.port_registry import get_port
            port = get_port('llm')
        except Exception:
            port = int(os.environ.get('HEVOLVE_LLM_PORT', 8080))

        # Build command
        gpu_layers = 99 if mode == 'gpu' else 0

        # Context size: whatever the REAL derivation last published.
        #
        # This read used to name a DIFFERENT env var — HEVOLVE_LLM_..., one
        # word short of the HEVOLVE_LLAMA_... the derivation actually
        # publishes.  Nothing in either repo has ever written that spelling, so
        # this branch always took its 8192 literal: a third independent answer
        # to a question that already had one.  A declared override with no
        # producer is dead config (memory/feedback_declaration_is_not_a_guard
        # .md), and the wire trimmer — budgeting against the OTHER name — could
        # not have agreed with it.  The dead spelling is described rather than
        # quoted here on purpose: a retired name left verbatim in a comment is
        # still what the next grep finds, and
        # tests/unit/test_source_guard_one_ctx_size_authority.py fails on it.
        #
        # ctx_size_from_env is the one reader of the one name.  This spawner
        # deliberately does NOT re-derive from VRAM: it is the fallback for
        # boxes with no Nunba (Docker, standalone, HART OS), and on the desktop
        # the adopt-probe above has already returned.  Inheriting the published
        # number keeps it consistent with whatever is serving; the fallback
        # when nothing has published is core.llama_geometry.CTX_FALLBACK.
        #
        # It does NOT call publish_geometry: the command below passes no
        # --parallel, so llama.cpp picks its own slot count ("auto" = 4 on the
        # reference box) and publishing slots=1 beside it would hand the
        # trimmer a number the server does not use — worse than publishing
        # nothing, because the env branch of _get_budget_per_slot wins over the
        # live /props probe.  Staying quiet lets that probe read the truth from
        # the server this call just started.  There is no stale-env hazard:
        # this path is reached only when `from llama.llama_config import
        # LlamaConfig` raised ImportError, i.e. in a process where Nunba never
        # published either.
        from core.llama_geometry import ctx_size_from_env
        ctx_size = ctx_size_from_env()

        cmd = [
            server_bin,
            '--model', model_path,
            '--port', str(port),
            '--ctx-size', str(ctx_size),
            '--n-gpu-layers', str(gpu_layers),
            '--threads', '4',
            '--flash-attn', 'on',
        ]
        if mmproj_path:
            cmd.extend(['--mmproj', mmproj_path])
        # The engram n-gram table, found beside the model the way the
        # projector is (_find_model_files) and passed the one way every spawn
        # passes it.
        try:
            from integrations.service_tools.model_catalog import engram_args
            cmd.extend(engram_args(engram_path, server_bin))
        except Exception as e:
            logger.info("Engram probe skipped on restart (%s); launching "
                        "without it", e)

        # The THIRD spawn path, and it has to place a mixture of experts the
        # same way the other two do. The catalog admits a 35B on an 8 GB card
        # because it is sized for --cpu-moe placement; a restart that drops
        # the flag would try to put all 21 GiB on the card, so the model
        # would survive selection and die on the recovery that was meant to
        # save it. Asked of the shared helper, never decided here.
        placement: List[str] = []
        if gpu_layers:
            try:
                from integrations.service_tools.model_catalog import (
                    moe_offload_args)
                from integrations.service_tools.vram_manager import (
                    vram_manager)
                placement = moe_offload_args(
                    model_path, float(vram_manager.get_free_vram()))
                cmd.extend(placement)
            except Exception as e:
                logger.info("MoE placement probe skipped on restart (%s); "
                            "launching with unchanged flags", e)

        # Multi-token prediction: on when the model carries an MTP head and
        # the binary accepts the flag, off while the placement above put its
        # experts in system RAM.  The same call every spawn makes, so a
        # restart never silently drops what the first launch had.
        try:
            from integrations.service_tools.model_catalog import (
                experts_in_ram, mtp_spec_args)
            cmd.extend(mtp_spec_args(model_path, server_bin,
                                     experts_in_ram=experts_in_ram(placement)))
        except Exception as e:
            logger.info("MTP probe skipped on restart (%s); launching "
                        "without it", e)

        log_path = os.path.join(
            os.environ.get('TEMP', '/tmp'), f'llama_{port}.log')
        log_fh = None
        try:
            log_fh = open(log_path, 'w')
            _popen_kwargs = dict(stdout=log_fh, stderr=_sp.STDOUT)
            if os.name == 'nt':
                _popen_kwargs['creationflags'] = _sp.CREATE_NO_WINDOW
            proc = _sp.Popen(cmd, **_popen_kwargs)
            # Die with this process: an orphaned llama-server keeps its RAM
            # and CPU, and the next launch reuses it as "external".
            from core.child_lifecycle import bind_to_parent
            bind_to_parent(proc)
            # Store handle so it stays open for the child process
            self._direct_log_fh = log_fh
            log_fh = None  # Prevent close in finally
            # G3: Track the Popen so _check_llm_health can detect death
            # and _process_restart_queue can resurrect it.
            self._direct_llama_proc = proc
            self._direct_llama_port = port
            self._direct_llama_mode = mode
            self._direct_llama_log_fh = self._direct_log_fh
            self._direct_llama_last_restart = time.time()
            logger.info(f"llama-server started: PID={proc.pid} port={port} "
                        f"gpu_layers={gpu_layers} log={log_path}")
            return True
        except Exception as e:
            logger.error(f"Direct llama-server launch failed: {e}")
            return False
        finally:
            if log_fh is not None:
                log_fh.close()

    @staticmethod
    def _find_llama_server_binary() -> Optional[str]:
        """Find llama-server binary across known locations."""
        home = str(Path.home())
        for base in ['.nunba', '.trueflow']:
            for sub in ['llama.cpp/build/bin/Release', 'llama.cpp']:
                for ext in ['', '.exe']:
                    p = os.path.join(home, base, sub, f'llama-server{ext}')
                    if os.path.isfile(p):
                        return p
        # Check PATH
        binary = shutil.which('llama-server')
        if binary:
            return binary
        return None

    @staticmethod
    def _find_model_files() -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """Find a GGUF model, a projector and an engram from known locations.

        Searches ~/.nunba/models/ and ~/.trueflow/models/ for the largest
        Qwen GGUF file (prefers 4B over 0.8B for the main LLM port).

        Companion files are found by their name prefix and are never taken
        for the model: 'mmproj' (a vision projector) and 'engram' (an engram
        n-gram table, the second shard of a model like Qwen4-35B-A3B, which
        Nunba stores as engram-<model>.gguf).  Each is the first one found,
        not matched to the model chosen -- the projector has always been
        found that way here.

        Returns (model, mmproj, engram); each None when not found.
        """
        home = str(Path.home())
        model_dirs = [
            os.path.join(home, '.nunba', 'models'),
            os.path.join(home, '.trueflow', 'models'),
        ]
        best_model = None
        best_size = 0
        mmproj = engram = None

        for d in model_dirs:
            if not os.path.isdir(d):
                continue
            for f in os.listdir(d):
                fp = os.path.join(d, f)
                if not os.path.isfile(fp):
                    continue
                if f.startswith('mmproj') and f.endswith('.gguf') and not mmproj:
                    mmproj = fp
                elif f.startswith('engram') and f.endswith('.gguf'):
                    engram = engram or fp
                elif f.endswith('.gguf') and not f.startswith('mmproj'):
                    size = os.path.getsize(fp)
                    if size > best_size:
                        best_size = size
                        best_model = fp

        return best_model, mmproj, engram

    def _restart_rtm_tool(self, tool_name: str, mode: str) -> bool:
        """Restart a RuntimeToolManager-managed tool."""
        try:
            from .runtime_manager import runtime_tool_manager, TOOL_CONFIGS
            config = TOOL_CONFIGS.get(tool_name)
            if not config:
                return False
            if config.get('is_inprocess'):
                result = runtime_tool_manager._start_inprocess(tool_name, config)
            else:
                result = runtime_tool_manager._start_sidecar(
                    tool_name, config, mode)
            return result.get('running', False)
        except Exception as e:
            logger.error(f"RTM restart failed for {tool_name}: {e}")
            return False

    # ── Swap Queue ───────────────────────────────────────────────

    def request_swap(self, needed_model: str, needed_type: str = 'gpu',
                     evict_target: Optional[str] = None) -> bool:
        """Request a model swap: evict lowest-priority GPU model to make room.

        Called by orchestrator when a model can't fit alongside current loads.
        The evicted model is queued for restoration when the new model idles.

        Returns True if swap was initiated, False if nothing can be evicted or
        the model it picked was not stopped (in use by then, or still running
        after its stop).
        """
        with self._lock:
            # Find eviction candidate: lowest priority, non-ACTIVE GPU model
            if evict_target:
                target = self._models.get(evict_target)
                if target is not None and target.in_use():
                    # A running inference holds it (the face holds one for a whole streamed
                    # reply): never cut it, whoever asks (review rv_face2 F2 / rv_face5 S2).
                    logger.info(f"Swap for {needed_model} refused: '{evict_target}' is in use")
                    return False
                candidates = [evict_target]
            else:
                # LLMs are owned by llama-server (separate process); evicting
                # them from the registry doesn't free VRAM (see line 1562).
                # Skip them as swap candidates so we never burn down the
                # active LLM in exchange for a TTS that still won't fit.
                gpu_models = _eviction_order(
                    [s for s in self._models.values()
                     if s.device == ModelDevice.GPU
                     and s.priority != ModelPriority.ACTIVE
                     and not s.pinned_or_in_use()
                     and s.name != needed_model
                     and not s.is_language_model()])
                candidates = [s.name for s in gpu_models]

        if not candidates:
            logger.warning(f"Swap failed for {needed_model}: no evictable GPU model")
            return False

        evicted = candidates[0]  # Most evictable class, idle longest
        logger.info(f"Swap: evicting '{evicted}' to make room for '{needed_model}'")

        # Record in swap queue BEFORE eviction
        queued = {
            'name': evicted,
            'device': 'gpu',
            'evicted_for': needed_model,
            'timestamp': time.time(),
        }
        self._swap_queue.append(queued)

        # Evict.  A loader that could not stop it (still running) freed nothing:
        # no swap, so the caller does not load beside it (design 1125 M5).
        # Only an explicit False is a failed stop: None (an override or stub that answers nothing)
        # is taken as stopped, as before - the same reading as ModelLoader.unload's contract.
        if self._do_unload(evicted) is False:
            try:
                self._swap_queue.remove(queued)
            except ValueError:
                logger.debug(f"Swap queue: the entry for '{evicted}' was already gone")
            logger.warning(f"Swap for {needed_model} failed: '{evicted}' was not stopped "
                           f"(in use, or still running after its stop)")
            return False

        self._emit_event('model.swapped', {
            'evicted': evicted,
            'loaded': needed_model,
            'swap_queue_depth': len(self._swap_queue),
        })
        return True

    def undo_swap(self, evicted_for: str) -> List[str]:
        """Give back now what request_swap evicted for ``evicted_for`` when the load it made room
        for failed or still did not fit (review rv_face5 M1): the same restart the swap queue
        makes on restore, and the entries leave the queue.  Returns the names restarted."""
        with self._lock:
            entries = [e for e in self._swap_queue if e.get('evicted_for') == evicted_for]
            for e in entries:
                self._swap_queue.remove(e)
        restarted = []
        for e in entries:
            name = e.get('name')
            logger.info(f"Swap undone: restoring '{name}' (the load of '{evicted_for}' it made "
                        f"room for did not take the GPU)")
            if self._restore_swapped(e, wait=True):
                restarted.append(name)
            else:
                # No room yet (the failed load may still hold memory): back in the queue, to be
                # restored as soon as there is room (review rv_face5 R10: it was dropped).
                logger.info(f"Swap undo: '{name}' not restarted yet; it stays queued")
                with self._lock:
                    # Once per model and load: a load tried again evicts the same model again,
                    # and each failed undo queued one more copy (12 Dec 2026: three copies of the
                    # voiceprint, restored together every two minutes, in an 8-entry queue).
                    if not any(q.get('name') == name and q.get('evicted_for') == evicted_for
                               for q in self._swap_queue):
                        self._swap_queue.append(dict(e, undone=True))
        return restarted

    def _restore_swapped(self, entry: dict, wait: bool) -> bool:
        """Give one swap-queue entry back: a runtime tool restarts in its device
        (_restart_rtm_tool); the chat model's step down ('llm', step_chat_model_down) moves back
        up the ladder at its own gap (_restore_chat_model).  ``wait``: wait for that gap (a failed
        load's undo) or only look once (the tick, which never waits out the chat model's
        requests)."""
        if entry.get('name') == 'llm':
            return self._restore_chat_model(wait)
        return self._restart_rtm_tool(entry.get('name'), entry.get('device', 'gpu'))

    def _chat_room_held(self, entry: dict) -> bool:
        """The room the chat model's step down (``entry``, 'llm') made is still its holder's: the
        holder has not left the GPU.  Starting (no record of it yet, or one from before the step)
        and loaded, idle or not, both hold it: an idle face still holds its memory, so the swap
        queue's "displacer idle" trigger never gives this room back.  A load that failed gives it
        back through undo_swap (the entry comes back 'undone')."""
        if entry.get('undone'):
            return False
        with self._lock:
            holder = self._models.get(entry.get('holder') or entry.get('evicted_for'))
            return not (holder is not None
                        and holder.last_access_time >= entry.get('timestamp', 0)
                        and holder.device == ModelDevice.UNLOADED)

    # ── The chat model's mode: the swap's first lever ─────────────
    # projector_offload.md D4 rev 3.  Owner 12-02 ~11:00 IST: "The face's swap moves the 4B
    # projector to the CPU at 1024 px first; the 0.8B pauses (captions on the 4B) only if it still
    # doesn't fit. Both revert the moment room returns."  The chat model is the one ACTIVE
    # MODE_LADDER model (an ACTIVE model is never evicted, so its ladder is the lever); a WARM
    # ladder model is evicted by the swap as before.

    def _chat_model_gap(self, wait: bool = True) -> bool:
        """Wait for the chat model's own gap between requests: nothing in flight to it and nothing
        waiting for its slot, in core.llama_scheduler, the one admission queue every call to the
        main llama-server goes through.  Waits at most as long as a call waits for its slot
        (core.http_pool._SCHED_ACQUIRE_TIMEOUT_S); ``wait`` False looks once (the tick).  False
        when no gap came: nothing moves.  True with the queue CLOSED (close_if_idle): the look and
        the hold are one step, so no call reaches the server the move stops; the caller opens it
        again (_chat_model_queue_opens) once the move is over, made or not (#322: live 19 Dec
        02:04:54 a look that was no hold let the turn's next call in 67 ms after the restart
        began, the stop cut it, and the person got "I hit an internal snag finishing that.")."""
        try:
            from core.http_pool import _SCHED_ACQUIRE_TIMEOUT_S
            from core.llama_scheduler import get_scheduler
        except Exception:
            logger.exception("_chat_model_gap: the scheduler could not be read; no move")
            return False
        end = time.monotonic() + _SCHED_ACQUIRE_TIMEOUT_S
        while True:
            try:
                if get_scheduler().close_if_idle():
                    return True
            except Exception:
                logger.exception("_chat_model_gap: the scheduler could not be read; no move")
                return False
            if not wait or time.monotonic() >= end:
                return False
            time.sleep(CHAT_MODEL_GAP_POLL_S)

    @staticmethod
    def _chat_model_queue_opens() -> None:
        """Open the chat model's queue a move closed (_chat_model_gap): the calls that waited
        through the restart go to the server that serves now."""
        try:
            from core.llama_scheduler import get_scheduler
            get_scheduler().reopen()
        except Exception:
            logger.exception("_chat_model_queue_opens: the chat model's queue was not opened")

    def _chat_model_next_mode(self, current: str, leave_gb: float,
                              below: Optional[str]) -> Optional[str]:
        """The chat model's mode the ladder answers now (vram_manager.suggest_offload_mode, with
        the chat model's own room counted back: running=True), or None when that is no mode
        placed by its fit.  ``below``: a step down, which takes only the NEXT mode (a step never
        moves the whole 4B to the CPU for room: the 0.8B pause is the next lever); otherwise a
        step up, which takes any better mode.  'async': only the fit decides, the chat model's
        speed is the same in its modes (only image turns are slower with the projector in RAM)."""
        from .vram_manager import LLM_BUDGET_KEY, MODE_LADDER, vram_manager
        ladder = MODE_LADDER.get(LLM_BUDGET_KEY) or ()
        answer = vram_manager.suggest_offload_mode(LLM_BUDGET_KEY, need='async', running=True,
                                                   below=below, leave_gb=leave_gb)
        if answer not in ladder or vram_manager.mode_need_gb(LLM_BUDGET_KEY, answer) is None:
            return None             # the ladder's fall-through: nothing fits by its need
        if below is not None:
            nxt = ladder.index(current) + 1
            return answer if nxt < len(ladder) and answer == ladder[nxt] else None
        return answer if ladder.index(answer) < ladder.index(current) else None

    def _move_chat_model(self, mode: str, words: str) -> bool:
        """Restart the chat model in ``mode`` and, once its start says that mode, tell the person
        in words (owner 11-29: "informing the user saying rerouting compute from this to
        whatever"), through the rerouting notice the swap already uses.  The caller holds
        _chat_mode_lock and has waited for the gap.  llm_mode() is the mode the start SAID
        (llm_start_ended), so the check below cannot see an adoption of the old server: that is
        caught in _restart_llm, which refuses when the old server still serves after the stop.
        A start that said another mode moved nothing, and nothing is said."""
        from .vram_manager import vram_manager
        if not self._restart_llm(mode):
            logger.warning(f"Chat model not moved to {mode}: its restart failed")
            return False
        if vram_manager.llm_mode() != mode:
            logger.warning(f"Chat model not moved to {mode}: its start said "
                           f"{vram_manager.llm_mode()!r}")
            return False
        try:
            vram_manager.refresh_gpu_info(force=True)
        except Exception:
            logger.exception("_move_chat_model: GPU reading not refreshed")
        try:
            from .model_orchestrator import ModelOrchestrator
            ModelOrchestrator._tell_rerouted(None, [], message=words)
        except Exception:
            logger.exception("_move_chat_model: the person was not told")
        return True

    def step_chat_model_down(self, for_id: str, for_names, for_label: str,
                             need_gb: float) -> bool:
        """Step 1 of the swap for ``for_id``, before any model is evicted: the chat model steps
        down to its NEXT mode when that leaves ``need_gb`` free beside it (on the 8 GB card: its
        projector to the CPU).  The arithmetic is hartos-91's B1: free + the chat model's own
        booking - ``need_gb``, asked below its current mode.  It moves at its own gap between
        requests (the reply the face will speak is already written), and says so in words.  True
        when it moved.  The step is then an entry on the swap queue, {'name': 'llm', 'device': the
        mode it left, 'evicted_for': ``for_id``}, given back by the queue's own paths: undo_swap
        when that load fails, and the tick (_process_swap_queue) once that model has left the GPU
        (_chat_room_held).  ``for_names``: that model's lifecycle name first (the record the queue
        reads), then its ledger row."""
        try:
            from core.http_pool import _SCHED_ACQUIRE_TIMEOUT_S
            from .vram_manager import LLM_BUDGET_KEY, LLM_LEDGER_KEY, MODE_LADDER, vram_manager
        except Exception:
            logger.exception("step_chat_model_down: not asked")
            return False
        ladder = MODE_LADDER.get(LLM_BUDGET_KEY) or ()
        if not vram_manager.get_allocations().get(LLM_LEDGER_KEY):
            return False            # the chat model holds no GPU room here: nothing to step
        if not self._chat_mode_lock.acquire(timeout=_SCHED_ACQUIRE_TIMEOUT_S):
            logger.info(f"Chat model not stepped down for {for_id}: another move is under way")
            return False
        try:
            current = vram_manager.llm_mode() or ladder[0]
            if current not in ladder or self._chat_model_next_mode(
                    current, need_gb, below=current) is None:
                logger.info(f"Chat model not stepped down for {for_id}: its next mode from "
                            f"{current} does not leave {need_gb:.2f} GB free")
                return False
            if not self._chat_model_gap():
                logger.info(f"Chat model not stepped down for {for_id}: no gap between its "
                            f"requests came")
                return False
            try:            # the queue is closed from the gap until the move is over (#322)
                mode = self._chat_model_next_mode(current, need_gb, below=current)  # after the wait
                if mode is None:
                    return False
                words = (f"I'm moving my image reading to the CPU for now so {for_label} can use "
                         f"the GPU. Questions about pictures will be slower until it moves back, "
                         f"which it does as soon as there is room.")
                if not self._move_chat_model(mode, words):
                    return False
            finally:
                self._chat_model_queue_opens()
            logger.info(f"Chat model stepped down {current} -> {mode} for {for_id} "
                        f"({need_gb:.2f} GB left free for it)")
            entry = {'name': 'llm', 'device': current, 'evicted_for': for_id,
                     'holder': (list(for_names) or [for_id])[0], 'timestamp': time.time()}
            with self._lock:
                self._swap_queue.append(entry)
                # A holder that already runs (the STT worker, on the CPU) uses the room from
                # here.  With no more use after the step its record would read as from before
                # the step for ever, and the room would stay held after it stops (review
                # rv_181c F1).  A record left unloaded by an earlier life is not marked: the
                # holder is starting again, and marking it would read as "used the room and
                # stopped", so the next tick would hand the room back (review rv_five).
                holder = self._models.get(entry['holder'])
                if holder is not None and holder.device != ModelDevice.UNLOADED:
                    holder.last_access_time = entry['timestamp']
            return True
        finally:
            self._chat_mode_lock.release()

    def _restore_chat_model(self, wait: bool) -> bool:
        """The swap queue's give-back of a chat-model step down ('llm', _restore_swapped): move it
        up to the best mode that fits now, at its own gap between requests (hartos-91 withdrew the
        idle wait: the owner said "revert at the instant", 12-01, and "the moment room returns",
        12-02).  True when it is back at its best mode, so the entry leaves the queue.  The cost: a
        chat request that arrives during the 6-25 s restart waits for the server to come back."""
        if not self._chat_mode_lock.acquire(blocking=False):
            return False            # a move is under way; the next tick looks again
        try:
            from .vram_manager import LLM_BUDGET_KEY, MODE_LADDER, vram_manager
            ladder = MODE_LADDER.get(LLM_BUDGET_KEY) or ()
            current = vram_manager.llm_mode()
            if current not in ladder or ladder.index(current) == 0:
                return True         # already at its best: nothing left to give back
            if self._chat_model_next_mode(current, 0.0, below=None) is None:
                return False        # no room yet
            if not self._chat_model_gap(wait=wait):
                logger.info("Chat model not moved up yet: a request to it is under way")
                return False
            try:            # the queue is closed from the gap until the move is over (#322)
                mode = self._chat_model_next_mode(current, 0.0, below=None)   # after the gap
                if mode is None:
                    return False
                words = ("There is room on the GPU again, so my image reading is back on it." if
                         mode == ladder[0] else "There is more room on the GPU now, so more of "
                         "me runs on it again.")
                if not self._move_chat_model(mode, words):
                    return False
            finally:
                self._chat_model_queue_opens()
            logger.info(f"Chat model moved up {current} -> {mode}: room returned")
            return mode == ladder[0]
        except Exception:
            logger.exception("_restore_chat_model failed")
            return False
        finally:
            self._chat_mode_lock.release()

    def ensure_inference_headroom(self, needed_gb: float = 1.0,
                                   requester: str = 'tts') -> bool:
        """Ensure enough free VRAM for inference buffers.

        Called BEFORE synthesis/inference — not model loading.
        Offloads models to CPU even if they're ACTIVE, as long as the
        requester has higher priority (e.g., TTS > idle STT).

        Whisper STT runs continuously but is mostly filtering silence —
        safe to offload for a few seconds during TTS synthesis.

        Returns True if headroom was created (or already existed).
        """
        try:
            from .vram_manager import vram_manager
            free_gb = vram_manager.get_free_vram()
            if free_gb >= needed_gb:
                return True

            logger.info(f"Inference headroom: {free_gb:.1f}GB free, need {needed_gb}GB "
                        f"for {requester}")

            # NEVER evict the LLM — it runs as a separate process (llama-server)
            # that the lifecycle manager can't actually unload. "Evicting" it just
            # removes the registry entry while llama-server keeps all its VRAM.
            # Instead, skip headroom check — the model will use whatever is free.
            if free_gb < needed_gb:
                logger.info(f"Inference headroom: proceeding anyway — model will "
                            f"use available {free_gb:.1f}GB (llama-server owns the rest)")
                return True

            # Standard swap first (evicts IDLE/EVICTABLE models)
            if self.request_swap(needed_model=requester, needed_type='gpu'):
                return True

            # Force-offload any GPU model that isn't the requester.
            # Whisper registers itself on load (whisper_tool.py).
            with self._lock:
                gpu_models = [
                    s for s in self._models.values()
                    if s.device == ModelDevice.GPU
                    and s.name != requester
                ]
            for model in gpu_models:
                logger.info(f"Inference headroom: offloading {model.name} to CPU "
                            f"for {requester}")
                success = self._do_offload_to_cpu(model.name)
                if success:
                    self._swap_queue.append({
                        'name': model.name,
                        'device': 'gpu',
                        'evicted_for': requester,
                        'timestamp': time.time(),
                    })
                    with self._lock:
                        model.device = ModelDevice.CPU
                    return True
                else:
                    logger.warning(f"Inference headroom: offload of {model.name} failed")

            logger.warning(f"Inference headroom: no model to evict for {requester}")
            return False
        except Exception as e:
            logger.debug(f"Inference headroom check failed: {e}")
            return False

    def _process_swap_queue(self):
        """Phase 12: Restore evicted models when the model that displaced them idles.

        If model B evicted model A, and B is now IDLE/EVICTABLE, restore A if VRAM allows.
        """
        if not self._swap_queue:
            return

        restored = []
        for entry in list(self._swap_queue):
            evicted_for = entry.get('evicted_for')
            evicted_name = entry.get('name')

            if evicted_name == 'llm':
                # The chat model's step down (step_chat_model_down): its room is the holder's
                # until the holder has left the GPU, idle or not (_chat_room_held).  The fit is
                # the ladder's, asked when it moves (_restore_chat_model), not a budget row.
                if self._chat_room_held(entry):
                    continue
                logger.info("Swap queue: the chat model's room returned; moving it back up")
                if self._restore_swapped(entry, wait=False):
                    restored.append(entry)
                continue
            with self._lock:
                # Check if the model that caused the eviction has become idle
                displacer = self._models.get(evicted_for)
                if entry.get('undone'):
                    pass  # its displacer's load did not take the GPU: restore once there is room
                elif (displacer is not None
                        and displacer.last_access_time < entry.get('timestamp', 0)):
                    # A record from before the swap: the displacer is still starting (its own
                    # record is written when its load returns), so its old IDLE / UNLOADED is
                    # not "idle now" (review rv_face5 M2: the face came back mid-load).  A load
                    # that fails gives the evicted model back through undo_swap.
                    continue
                elif displacer and displacer.priority in (
                        ModelPriority.IDLE, ModelPriority.EVICTABLE):
                    pass  # Displacer is idle — consider restoring
                elif displacer and displacer.device == ModelDevice.UNLOADED:
                    pass  # Displacer already gone — restore
                else:
                    continue  # Displacer still active — skip

            # Check if VRAM has room
            try:
                from .vram_manager import vram_manager, VRAM_BUDGETS
                budget = VRAM_BUDGETS.get(evicted_name, (0, 0))
                if vram_manager.get_free_vram() < budget[1]:
                    continue  # Still no room
            except Exception:
                continue

            # Restore the evicted model
            logger.info(f"Swap queue: restoring '{evicted_name}' "
                        f"(displaced by '{evicted_for}' which is now idle)")
            success = self._restart_rtm_tool(evicted_name, entry.get('device', 'gpu'))
            if success:
                restored.append(entry)

        for entry in restored:
            try:
                self._swap_queue.remove(entry)
            except ValueError:
                logger.debug("_process_swap_queue: swallowed ValueError", exc_info=True)

    # ── Pressure Alerts ──────────────────────────────────────────

    def _emit_pressure_alerts(self):
        """Phase 13: Emit debounced pressure events to EventBus for frontend."""
        now = time.time()
        alerts = []

        if self._detect_vram_pressure():
            alerts.append(('vram', 'GPU memory is under pressure — models may be evicted'))
        if self._detect_ram_pressure():
            alerts.append(('ram', 'System memory is under pressure — performance may degrade'))
        if self._detect_cpu_pressure():
            alerts.append(('cpu', 'CPU is under heavy load — inference may be slower'))
        if self._detect_disk_pressure():
            alerts.append(('disk', 'Low disk space — downloads and caching disabled'))

        for ptype, message in alerts:
            last = self._last_pressure_alert.get(ptype, 0)
            if now - last >= self._pressure_alert_cooldown:
                self._last_pressure_alert[ptype] = now
                self._emit_event('system.pressure', {
                    'type': ptype,
                    'message': message,
                    'timestamp': now,
                    'throttle_factor': self._calculate_throttle_factor(),
                })

    # ── Event emission helper ────────────────────────────────────

    def _get_model_capabilities(self, tool_name: str) -> dict:
        """Read capabilities from model_catalog (single source of truth)."""
        try:
            from .model_catalog import get_catalog
            catalog = get_catalog()
            # Try direct lookup, then prefix search
            entry = catalog.get(tool_name)
            if not entry:
                entry = next((e for e in catalog.list_all()
                              if tool_name in e.id), None)
            if entry:
                return entry.capabilities
        except Exception:
            logger.exception("_get_model_capabilities: swallowed Exception")
        return {}

    def _emit_event(self, event_type: str, data: dict):
        """Emit an event to the EventBus (non-blocking, safe to fail)."""
        try:
            from core.platform.events import emit_event
            emit_event(event_type, data)
        except Exception:
            logger.exception("_emit_event: swallowed Exception")  # EventBus not bootstrapped — silent

    def _guess_model_type(self, tool_name: str) -> str:
        """Map tool name to model_type for catalog sync."""
        from integrations.service_tools.model_catalog import ModelType
        if tool_name == 'llm' or 'llama' in tool_name:
            return ModelType.LLM
        if 'tts' in tool_name or 'voice' in tool_name:
            return ModelType.TTS
        if 'whisper' in tool_name or 'stt' in tool_name:
            return ModelType.STT
        if 'minicpm' in tool_name or 'vlm' in tool_name or 'vision' in tool_name:
            return ModelType.VLM
        return tool_name

    # ── Hive intelligence ─────────────────────────────────────

    def _apply_hive_hints(self):
        """Apply hive-learned placement hints to local priorities."""
        try:
            from integrations.agent_engine.federated_aggregator import (
                get_federated_aggregator)
            fed = get_federated_aggregator()
            aggregated = fed.aggregate_lifecycle()
            if not aggregated:
                return

            popularity = aggregated.get('popularity', {})
            with self._lock:
                for name, score in popularity.items():
                    state = self._models.get(name)
                    if state:
                        state.hive_popularity = score
                        state.hive_boost = score > 0.6
                    else:
                        self._hive_hints[name] = score
        except Exception as e:
            logger.debug(f"Hive hints error: {e}")

    def _report_to_federation(self):
        """Send local model usage stats to FederatedAggregator."""
        try:
            from integrations.agent_engine.federated_aggregator import (
                get_federated_aggregator)

            node_id = ''
            try:
                from security.node_integrity import get_node_identity
                node_id = get_node_identity().get('node_id', '')
            except Exception:
                logger.exception("_report_to_federation: swallowed Exception")

            models_stats = {}
            with self._lock:
                for name, state in self._models.items():
                    if state.device != ModelDevice.UNLOADED:
                        rate = (state.access_count_session /
                                max(1, self._interval * 6))
                        idle_s = (time.time() - state.last_access_time
                                  if state.last_access_time else 0)
                        models_stats[name] = {
                            'device': state.device.value,
                            'access_rate': round(rate, 4),
                            'idle_s': round(idle_s, 1),
                        }
                        state.access_count_session = 0

            if models_stats:
                delta = {
                    'models': models_stats,
                    'node_id': node_id,
                    'timestamp': time.time(),
                }
                fed = get_federated_aggregator()
                fed.receive_lifecycle_delta(node_id, delta)
        except Exception as e:
            logger.debug(f"Lifecycle federation report error: {e}")

    # ── Tier awareness ────────────────────────────────────────

    def _detect_tier(self):
        """Cache node capability tier."""
        try:
            from security.system_requirements import get_tier
            self._node_tier = get_tier()
        except Exception:
            self._node_tier = None

    def _is_tier_appropriate(self, model_name: str) -> bool:
        """Check if this model is appropriate for our capability tier."""
        if self._node_tier is None:
            return True
        try:
            from security.system_requirements import NodeTierLevel, _TIER_RANK
            min_tier_str = MODEL_MIN_TIER.get(model_name, 'standard')
            min_tier = NodeTierLevel(min_tier_str)
            return _TIER_RANK[self._node_tier] >= _TIER_RANK[min_tier]
        except Exception:
            return True

    # ── Helpers ───────────────────────────────────────────────

    def _sync_from_rtm(self):
        """Initialize model states from RuntimeToolManager's current state."""
        try:
            from .runtime_manager import runtime_tool_manager, TOOL_CONFIGS
            for tool_name in TOOL_CONFIGS:
                if runtime_tool_manager._is_server_alive(tool_name):
                    self._on_tool_started(tool_name, device='gpu')
        except Exception:
            logger.exception("_sync_from_rtm: swallowed Exception")

    def manual_offload(self, model_name: str) -> dict:
        """Manual GPU→CPU offload (admin API)."""
        with self._lock:
            state = self._models.get(model_name)
        if not state:
            return {'error': f'Model {model_name} not tracked'}
        if state.device == ModelDevice.UNLOADED:
            return {'error': f'Model {model_name} is not loaded'}
        if state.device == ModelDevice.CPU:
            return {'message': f'{model_name} already on CPU'}

        success = self._do_offload_to_cpu(model_name)
        return {'success': success, 'model': model_name,
                'device': 'cpu' if success else state.device.value}

    def set_priority(self, model_name: str, priority_str: str) -> dict:
        """Manual priority override (admin API)."""
        try:
            priority = ModelPriority(priority_str)
        except ValueError:
            return {'error': f'Invalid priority: {priority_str}'}

        with self._lock:
            state = self._models.get(model_name)
            if not state:
                return {'error': f'Model {model_name} not tracked'}
            state.priority = priority
        return {'model': model_name, 'priority': priority_str}

    def set_pressure_evict_only(self, model_name: str, value: bool) -> dict:
        """Toggle the ``pressure_evict_only`` flag for a tracked model.

        When True, the model is evicted ONLY on VRAM pressure (phase 3
        of ``_tick``) and never by the idle-timeout sweep (phase 7).
        Used by ``TTSEngine.set_language`` to pin the ACTIVE TTS
        backend so a background model load can't idle-out the engine
        the user is actively speaking to.

        If the model isn't tracked yet (first call can precede the
        RTM ``on_tool_started`` hook when a language is chosen before
        the first synth), the call no-ops with ``tracked=False`` so
        the caller can decide whether to retry on next tick.  This is
        additive: the flag lands when the RTM hook fires, via the
        ``_persisted_hints`` path.

        Returns a small dict for admin-API / journey-test inspection;
        the caller typically discards it.
        """
        with self._lock:
            state = self._models.get(model_name)
            if state is None:
                # Stage the pin so it's applied the moment the tool
                # starts — treating this as a pre-start hint matches
                # the pattern we already use for persisted hints.
                self._persisted_hints.setdefault(model_name, {}).update({
                    'pressure_evict_only': bool(value),
                })
                return {
                    'model': model_name,
                    'pressure_evict_only': bool(value),
                    'tracked': False,
                    'staged_as_hint': True,
                }
            state.pressure_evict_only = bool(value)
        return {
            'model': model_name,
            'pressure_evict_only': bool(value),
            'tracked': True,
        }

    def set_pinned(self, model_name: str, value: bool) -> dict:
        """Set or clear a temporary pin on ``model_name`` (``pinned``, marked ``pin_temporary``):
        owner 12-08, "a video agent in use pins the face; every model start/swap sets its priority
        and a temporary or permanent pin via the lifecycle".  A pinned record is skipped by every
        path that picks a model by itself (ModelState.pinned_or_in_use), VRAM pressure included;
        pressure_evict_only was not, and the open mic's Whisper took the kept face that way on
        build #37, 8 Dec 22:26:48 IST (#220).

        Clearing ends only a temporary pin: a permanent one (the row's own, ModelEntry.pinned, or
        one restored from the state file) stays.  Not saved (_persist_state_to_disk), so a restart
        ends it.  A model not tracked yet gets it staged, as set_pressure_evict_only stages its
        flag; its start (_on_tool_started) or registration (_register_lifecycle) takes it."""
        with self._lock:
            state = self._models.get(model_name)
            if state is None:
                staged = self._persisted_hints.setdefault(model_name, {})
                if value:
                    staged['pin_temporary'] = True
                else:
                    staged.pop('pin_temporary', None)
                return {'model': model_name, 'pinned': bool(value), 'tracked': False,
                        'staged_as_hint': True}
            if value and not state.pinned:
                state.pinned = state.pin_temporary = True
            elif not value and state.pin_temporary:
                state.pinned = state.pin_temporary = False
            return {'model': model_name, 'pinned': state.pinned, 'tracked': True}

    def pinned_or_in_use(self, model_name: str) -> bool:
        """``model_name``'s record answers (ModelState.pinned_or_in_use), for a
        caller outside this manager that knows the model only by name.  A model
        not tracked yet is in use while a mark staged for it is held (an open
        mic holds its speech model from boot, before the worker's first start).

        gpu_worker.try_free_vram asks this: on 2026-12-08 at 10:17 IST it
        stopped the speech model under an open mic to make room for a voice,
        and every later final was decoded on the CPU.  holds() asks it first.
        A temporary pin staged before tracking (set_pinned) counts too, as on
        its record: Nunba pins its active voice at boot, before any synth
        registers it (#242), and make-room must not stop it (rv_hook23)."""
        with self._lock:
            state = self._models.get(model_name)
            if state is not None:
                return state.pinned_or_in_use()
            staged = self._persisted_hints.get(model_name) or {}
            return bool(staged.get('active_inference_count')
                        or staged.get('pin_temporary'))

    def holds(self, model_name: str) -> bool:
        """True while ``model_name`` is kept through idle time: it is
        ``pinned`` (Nunba's active voice since #242, J214), or
        ModelState.kept_through_idle (a voice on the CPU) and the memory it sits in is not under
        pressure (VRAM for a model on the GPU, RAM for one on the CPU, as
        phases 3 and 4 choose).  A pin staged before the model was tracked
        counts too: a temporary one (set_pinned) through pinned_or_in_use,
        whatever the pressure; a pressure_evict_only one until either
        pressure, as where that model sits is not known yet.  Either pressure also ends the hold of a record a lifecycle phase marked
        unloaded while its worker still runs (the unload of a voice row
        stops no worker): it says nowhere.  It read as on the CPU, so a GPU
        voice the VRAM-pressure phase had let go was kept under that
        pressure by its worker's timer.

        A model pinned or in use (pinned_or_in_use) is kept whatever the
        pressure, as the lifecycle's own eviction paths skip it.  The STT
        worker's timer stopped its model under an open, quiet mic (12-07
        16:24:59), and the next words were decoded on the CPU.

        For a loader that stops its own idle model (gpu_worker.ToolWorker's
        idle timer); the passive sweep here reads the same rule.
        """
        if self.pinned_or_in_use(model_name):
            return True
        with self._lock:
            state = self._models.get(model_name)
            if state is not None:
                if not state.kept_through_idle():
                    return False
                on_gpu = state.device in (ModelDevice.GPU, ModelDevice.CPU_OFFLOAD)
                on_cpu = state.device == ModelDevice.CPU
                if not (on_gpu or on_cpu):
                    on_gpu = on_cpu = True
            else:
                staged = self._persisted_hints.get(model_name) or {}
                if not staged.get('pressure_evict_only'):
                    return False
                on_gpu = on_cpu = True
        if on_gpu and self._detect_vram_pressure():
            return False
        if on_cpu and self._detect_ram_pressure():
            return False
        return True

    def get_system_pressure(self) -> dict:
        """Return current pressure state for dispatch throttling.

        Called by AgentDaemon to decide whether to reduce concurrency.
        Detects each pressure source once and passes to throttle calculation.
        """
        vram = self._detect_vram_pressure()
        ram = self._detect_ram_pressure()
        cpu = self._detect_cpu_pressure()
        disk = self._detect_disk_pressure()
        return {
            'vram_pressure': vram,
            'ram_pressure': ram,
            'cpu_pressure': cpu,
            'disk_pressure': disk,
            'throttle_factor': self._calculate_throttle_factor(
                cpu_on=cpu, ram_on=ram, vram_on=vram, disk_on=disk),
        }

    def _calculate_throttle_factor(self, *, cpu_on: bool = None,
                                   ram_on: bool = None, vram_on: bool = None,
                                   disk_on: bool = None) -> float:
        """Compute dispatch throttle: 0.0 = fully throttled, 1.0 = no throttling.

        Accepts pre-computed pressure booleans to avoid re-detecting.
        Falls back to live detection if not provided (standalone calls).
        """
        factor = 1.0

        # CPU pressure — use EXTERNAL cpu (total minus HARTOS's own process
        # tree, incl. llama-server resolved by port) from the ResourceGovernor
        # as the SINGLE source, NOT raw psutil.cpu_percent.  Raw total made
        # the agent daemon's own LLM ticks spike CPU >=95% → factor 0.1 →
        # throttle_factor < 0.1 → the should_yield 'model_pressure' reason
        # fired, flapping the gate so no goal ever completed a tick
        # (2026-05-31).  Falls back to total before the governor's first tick.
        try:
            import psutil
            cpu_pct = None
            try:
                from core.resource_governor import get_governor
                _gov = get_governor()
                if _gov is not None:
                    _ext = _gov.get_external_cpu_fraction()
                    if _ext is not None:
                        cpu_pct = _ext * 100.0
            except Exception:
                cpu_pct = None
            if cpu_pct is None:
                cpu_pct = psutil.cpu_percent(interval=None)
            if cpu_pct >= 95:
                factor *= 0.1
            elif cpu_pct >= 90:
                factor *= 0.3
            elif cpu_pct >= self._cpu_pressure_pct:
                factor *= 0.5
        except ImportError:
            logger.debug("_calculate_throttle_factor: swallowed ImportError")

        # RAM pressure
        if ram_on if ram_on is not None else self._detect_ram_pressure():
            factor *= 0.5

        # VRAM pressure
        if vram_on if vram_on is not None else self._detect_vram_pressure():
            factor *= 0.7

        # Disk pressure (critical — stop all heavy work)
        if disk_on if disk_on is not None else self._detect_disk_pressure():
            factor *= 0.2

        return max(0.0, min(1.0, factor))

    def get_status(self) -> dict:
        """Full lifecycle dashboard."""
        with self._lock:
            models = {name: s.to_dict() for name, s in self._models.items()}

        vram_status = {}
        try:
            from .vram_manager import vram_manager
            vram_status = vram_manager.get_status()
        except Exception:
            logger.exception("get_status: swallowed Exception")

        # Crash recovery state
        restart_queue = {}
        for name, info in self._restart_pending.items():
            if isinstance(info, dict):
                restart_queue[name] = {
                    'retry_in_s': max(0, round(info.get('retry_after', 0) - time.time(), 1)),
                    'downgrade': info.get('downgrade', False),
                }

        swap_q = [dict(e) for e in self._swap_queue]

        return {
            'running': self._running,
            'tick_count': self._tick_count,
            'interval_s': self._interval,
            'models': models,
            'vram': vram_status,
            'vram_pressure': self._detect_vram_pressure(),
            'ram_pressure': self._detect_ram_pressure(),
            'cpu_pressure': self._detect_cpu_pressure(),
            'disk_pressure': self._detect_disk_pressure(),
            'throttle_factor': self._calculate_throttle_factor(),
            'hive_hints': dict(self._hive_hints),
            'node_tier': (self._node_tier.value
                          if self._node_tier else 'unknown'),
            'restart_pending': restart_queue,
            'swap_queue': swap_q,
        }


# ═══════════════════════════════════════════════════════════════
# Singleton
# ═══════════════════════════════════════════════════════════════

_lifecycle_manager = None
_lifecycle_lock = threading.Lock()


def get_model_lifecycle_manager() -> ModelLifecycleManager:
    global _lifecycle_manager
    if _lifecycle_manager is None:
        with _lifecycle_lock:
            if _lifecycle_manager is None:
                _lifecycle_manager = ModelLifecycleManager()
    return _lifecycle_manager


# ═══════════════════════════════════════════════════════════════
# Draft eviction on user-language change
# ═══════════════════════════════════════════════════════════════
# When the user switches TO a script the 0.8B draft can't handle
# (NON_LATIN_SCRIPT_LANGS), the running draft's ~1.2GB VRAM is dead
# weight — speculative_dispatcher's language guard will never route
# to it.  Evict so Indic Parler (~2GB) can fit alongside main 4B on
# 8GB GPUs.  Subscribes to core.user_lang.on_lang_change — runs in a
# daemon thread (fired by the subscriber bus), /chat hot path not
# stalled.

def _evict_draft_on_non_latin_switch(old_lang, new_lang) -> None:
    """on_lang_change subscriber — evicts 0.8B draft when the user
    moves to a non-Latin script.  No-op otherwise."""
    try:
        from core.constants import NON_LATIN_SCRIPT_LANGS
    except ImportError:
        return
    _new_key = (new_lang or '').split('-')[0].lower()[:2]
    if not _new_key or _new_key not in NON_LATIN_SCRIPT_LANGS:
        return
    try:
        _mgr = get_model_lifecycle_manager()
        if _mgr and hasattr(_mgr, 'request_swap'):
            # Was target=/reason= -- neither is a parameter of request_swap,
            # whose signature is (needed_model, needed_type='gpu',
            # evict_target=None).  Every call raised TypeError, and the
            # except-Exception below swallowed it, so the draft was NEVER
            # evicted on a non-Latin switch.  The hasattr() guard above did
            # not catch it either: the method exists, it was the ARGUMENTS
            # that were wrong.
            # evict_target is the real "evict this one" parameter (:1889 sets
            # candidates=[evict_target]).  needed_model is descriptive when
            # evict_target is given -- it only feeds the log line (:1916),
            # 'evicted_for' in the swap queue (:1922) and the model.swapped
            # event (:1931) -- so the reason string belongs there.
            _mgr.request_swap(
                needed_model=f'language_switch_to_{_new_key}',
                evict_target='draft',
            )
    except Exception:
        logger.exception("_evict_draft_on_non_latin_switch: swallowed Exception")


try:
    from core.user_lang import on_lang_change as _on_lang_change
    _on_lang_change(_evict_draft_on_non_latin_switch)
except ImportError:
    # user_lang unavailable standalone (e.g., isolated test env);
    # callers may still invoke request_swap directly.
    logger.debug("<module>: swallowed ImportError")
