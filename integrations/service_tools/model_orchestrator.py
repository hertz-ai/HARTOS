"""
ModelOrchestrator — compute-aware model loading for ANY model type.

Lives in HARTOS so all deployment targets (Nunba desktop, embedded, cloud)
share the same orchestration logic. Application-specific loaders (LLM, TTS,
STT, VLM) are registered as plugins at startup via register_loader().

Bridges:
  - ModelCatalog     (what models exist)
  - VRAMManager      (how much GPU is free)
  - ModelLifecycle   (idle eviction, pressure response)
  - Pluggable loaders (registered by the application)

Usage:
    from integrations.service_tools.model_orchestrator import get_orchestrator

    orch = get_orchestrator()

    # Register application-specific loaders (typically at app startup)
    orch.register_loader('llm', my_llm_loader)
    orch.register_loader('tts', my_tts_loader)

    # Auto-select and load the best LLM for current hardware
    entry = orch.auto_load('llm')

    # Load a specific model by ID
    entry = orch.load('tts-chatterbox-turbo')
"""

import logging
import subprocess
import sys
import threading
import time
from typing import Optional, Dict, Any, List, Callable

from integrations.service_tools.model_catalog import (
    ModelCatalog, ModelEntry, get_catalog,
)

logger = logging.getLogger('ModelOrchestrator')


class ModelLoader:
    """Interface for subsystem-specific model loaders.

    Applications implement this to teach the orchestrator how to load/unload
    models of a specific type. Each method receives the catalog entry and
    should return True/False for success.
    """

    def load(self, entry: ModelEntry, run_mode: str) -> bool:
        """Load the model. run_mode is 'gpu', 'cpu', or 'cpu_offload'."""
        raise NotImplementedError

    def unload(self, entry: ModelEntry) -> Optional[bool]:
        """Unload/release the model.

        Return False when the model's process could not be stopped and is still
        running (e.g. a stop by port where the socket table cannot be read):
        ModelOrchestrator.unload then keeps the row loaded with its VRAM booked
        and answers False.  None (no answer, as every loader before 2026-11-29)
        or True: stopped.  Do not raise to report a failed stop: an exception is
        logged and taken as stopped (review rv_capro of 1e14d8139)."""
        pass

    def unload_stops_only_this_row(self, entry: ModelEntry) -> bool:
        """True when unload(entry) stops exactly this row's process and nothing else.

        The lifecycle (model_lifecycle._do_unload) unloads a row through its loader only then, or
        when the loader is one HARTOS owns (HARTOS_LOADERS); every other row goes to
        runtime_tool_manager.stop_tool.  Default False: Nunba's STT loader stops all of Whisper
        (review of 5ecf725e8).  Nunba's VLMLoader answers True for the caption server's row, whose
        unload stops that server on its port, so a swap of that row frees its VRAM (design 1125 M5)."""
        return False

    def download(self, entry: ModelEntry) -> bool:
        """Download model files. Return True if successful."""
        return False

    def is_downloaded(self, entry: ModelEntry) -> bool:
        """Check if model files are on disk."""
        return False

    def is_loaded(self, entry: ModelEntry) -> bool:
        """Live probe — is the model actually running right now?

        Default reads `entry.loaded` (the catalog flag). Subclasses that
        have a real liveness signal (a running subprocess, an HTTP
        health endpoint, etc.) SHOULD override this. Catalog state alone
        can drift from reality after idle auto-stop, crashes, or
        external process kills.
        """
        return bool(getattr(entry, 'loaded', False))

    def validate(self, entry: ModelEntry) -> tuple:
        """Post-load capability probe.

        Called by the install pipeline after a successful ``load()`` to
        prove the loaded model actually answers for its declared
        capability — not merely "bytes on disk + subprocess alive".

        Modality-specific subclasses (VLMLoader, TTSLoader, STTLoader,
        LlamaLoader) SHOULD override this with a canned, deterministic
        round-trip (e.g. VLM: describe a 32×32 JPEG; TTS: synthesize a
        fixed phrase; STT: transcribe the TTS output; LLM: complete a
        canned prompt).

        Default returns ``(True, 'no capability probe defined')`` so
        loaders without an override don't gate installs.  Any override
        must be deterministic (fixed input) and fast (<5s wall clock)
        so the install-probe doesn't hang.

        Returns:
            (ok: bool, reason: str) — ``ok=True`` on pass; ``reason``
            is a one-line human-readable diagnostic used by the
            install-progress UI and the dispatcher's fallback logging.
        """
        return (True, 'no capability probe defined')


class ModelOrchestrator:
    """Compute-aware model loader that works for ANY model type.

    Subsystem-specific loaders are registered as plugins. The orchestrator
    handles compute state, VRAM tracking, lifecycle, and swap — the loaders
    only handle the actual load/unload/download mechanics.
    """

    def __init__(self, catalog: Optional[ModelCatalog] = None):
        self._catalog = catalog or get_catalog()
        self._lock = threading.Lock()
        self._loaders: Dict[str, ModelLoader] = {}
        self._scan_downloaded()

    # ── Loader registration ───────────────────────────────────────

    def register_loader(self, model_type: str, loader: ModelLoader) -> None:
        """Register a subsystem-specific loader for a model type.

        Example:
            orch.register_loader('llm', LlamaLoader())
            orch.register_loader('tts', TTSLoader())
        """
        self._loaders[model_type] = loader
        logger.info(f"Registered loader for model_type={model_type}: "
                    f"{loader.__class__.__name__}")
        # The loader is the one answer to "is this row on disk" (owner
        # 2026-11-24, single source of truth).  The scan in __init__ ran
        # before any loader existed, so its rows are filled now.
        self._scan_downloaded(model_type)

    # ── Compute state ─────────────────────────────────────────────

    def _get_compute_state(self) -> dict:
        """Get current compute availability from VRAMManager singleton."""
        state = {
            'gpu_available': False,
            'gpu_type': 'none',
            'vram_total_gb': 0.0,
            'vram_free_gb': 0.0,
            'ram_free_gb': 4.0,
            # A Mac's Metal reading: the GPU's free memory IS free system
            # RAM (vram_manager._metal_reading), one pool that the fit
            # check counts once (model_catalog.gguf_fits_gpu).
            'unified_memory': False,
            'allocations': {},
        }
        try:
            from integrations.service_tools.vram_manager import vram_manager
            gpu = vram_manager.detect_gpu()
            state['gpu_available'] = gpu.get('cuda_available', False) or gpu.get('metal_available', False)
            state['gpu_type'] = 'cuda' if gpu.get('cuda_available') else (
                'metal' if gpu.get('metal_available') else 'none')
            state['unified_memory'] = state['gpu_type'] == 'metal'
            state['vram_total_gb'] = gpu.get('total_gb', 0.0)
            state['vram_free_gb'] = vram_manager.get_free_vram()
            state['allocations'] = vram_manager.get_allocations_display()
        except ImportError:
            logger.debug("_get_compute_state: swallowed ImportError")
        try:
            import psutil
            state['ram_free_gb'] = round(psutil.virtual_memory().available / (1024**3), 2)
        except Exception:
            logger.exception("_get_compute_state: swallowed Exception")
        return state

    # ── Auto-selection ────────────────────────────────────────────

    def select_best(self, model_type: str, language: Optional[str] = None,
                    require_capability: Optional[Dict[str, Any]] = None,
                    exclude: Optional[List[str]] = None,
                    ) -> Optional[ModelEntry]:
        """Select the best model for a type given current compute state.

        ``exclude`` — pass IDs the caller already tried + failed so the
        next-best engine surfaces.  Threaded through to
        ``ModelCatalog.select_best``; fallback ladders in TTS/STT/VLM
        use this to walk the language preference order without
        re-implementing the loop.
        """
        cs = self._get_compute_state()
        budget_vram_gb = cs['vram_free_gb']
        if model_type != 'llm':
            # Room for models on their way to the GPU and not up yet
            # (vram_manager.llm_reserve_gb, the same figure can_fit holds
            # back): a chat model starting, zero once its server has booked
            # its row; and every booked row whose start is under way (#305).  See the
            # "llm_main" row in vram_manager.VRAM_BUDGETS for the
            # 2026-08-18 incident that boot order caused without it.
            try:
                from integrations.service_tools.vram_manager import vram_manager
                budget_vram_gb = max(
                    0.0, budget_vram_gb - vram_manager.llm_reserve_gb())
            except Exception:
                logger.exception('select_best: llm reserve not read')
        return self._catalog.select_best(
            model_type=model_type,
            budget_vram_gb=budget_vram_gb,
            budget_ram_gb=cs['ram_free_gb'],
            gpu_available=cs['gpu_available'],
            unified_memory=cs.get('unified_memory', False),
            language=language,
            require_capability=require_capability,
            exclude=exclude,
        )

    # ── Load / Unload ─────────────────────────────────────────────

    def auto_load(self, model_type: str, language: Optional[str] = None,
                  **kwargs) -> Optional[ModelEntry]:
        """Select the best model for a type and load it."""
        entry = self.select_best(model_type, language=language, **kwargs)
        if not entry:
            logger.warning(f"No {model_type} model fits current compute")
            return None
        return self.load(entry.id)

    def ensure_loaded_async(self, model_type: str,
                            language: Optional[str] = None,
                            caller: str = 'unknown',
                            **kwargs) -> None:
        """Fire-and-forget wrapper around auto_load().

        THE single "bring me a model that can do X" entry point for
        every caller (chat fallback on cold LLM, TTS synth on cold
        engine, VLM request on cold vision, etc.). Replaces the old
        pattern where each model type had its own starter helper
        (LlamaConfig.ensure_running_async, tts_engine._switch_backend,
        …) — all of them did select_best → load under different names.

        Capability/task hints flow through **kwargs to select_best so
        language routing, voice_clone, emotion_tags, narration etc.
        all funnel into the same selection logic the catalog already
        indexes. No parallel path.

        Runs in a daemon thread so the caller returns immediately.
        Exceptions never escape — the caller already sent its
        response and this runs in the background.
        """
        import threading

        def _worker():
            try:
                entry = self.auto_load(model_type, language=language, **kwargs)
                if entry:
                    logger.info(
                        f'ensure_loaded_async: loaded {entry.id} '
                        f'on {entry.device} (type={model_type}, caller={caller})'
                    )
                else:
                    # Nothing fitted, or the row that fitted did not load: auto_load
                    # answers None for both, and the line before this one says which
                    # (and, for a worker whose start failed, what kind of failure).
                    # It used to say "no fit" for a model that fitted and died.
                    logger.warning(
                        f'ensure_loaded_async: {model_type} is not loaded: nothing '
                        f'fitted, or its load failed (caller={caller})'
                    )
            except Exception as e:
                logger.error(f'ensure_loaded_async: worker crashed: {e}')

        # As this thread's request (hartos.threadlocal.carry, the one way to hand work to a
        # worker): a load a turn asks for knows whose turn it is, so a notice it sends (the
        # "Rerouting compute" card) reaches that person (review rv_face5 of design_d9 finding 6).
        try:
            from hartos.threadlocal import thread_local_data
            _target = thread_local_data.carry(_worker)
        except Exception:
            _target = _worker
        threading.Thread(
            target=_target, daemon=True,
            name=f'ensure_loaded_{model_type}',
        ).start()

    def load(self, model_id: str) -> Optional[ModelEntry]:
        """Load a specific model by ID. Downloads if needed."""
        entry = self._catalog.get(model_id)
        if not entry:
            logger.error(f"Model not found in catalog: {model_id}")
            return None

        if entry.loaded:
            # Reconcile against the loader's live probe — entry.loaded
            # is a CACHE that drifts when the underlying process dies
            # externally (CUDA hang, OOM, manual kill, idle auto-stop
            # outside our lifecycle).  Without this probe, the load()
            # short-circuits with "Model already loaded" and the user
            # sees a dead service ("Draft boot decision" loop on
            # 2026-05-04 — task #80).  Loaders that override is_loaded()
            # (LlamaLoader, TTSLoader, STTLoader, VLMLoader) return the
            # actual liveness; the base class falls back to entry.loaded
            # so loaders without an override preserve current behavior.
            loader = self._loaders.get(entry.model_type)
            try:
                actually_loaded = (
                    loader.is_loaded(entry) if loader else True
                )
            except Exception as _probe_err:
                logger.warning(
                    f"is_loaded probe failed for {model_id}: "
                    f"{type(_probe_err).__name__}: {_probe_err} — "
                    f"trusting cache flag"
                )
                actually_loaded = True
            if actually_loaded:
                logger.info(f"Model already loaded: {model_id} ({entry.device})")
                return entry
            # Cache lies — process is dead.  Reconcile state: release
            # VRAM, clear the catalog flag, fall through to a fresh load.
            logger.warning(
                f"Stale cache for {model_id}: catalog says loaded but "
                f"is_loaded() probe says dead — reconciling and "
                f"respawning"
            )
            try:
                self._release_vram(entry)
            except Exception:
                logger.exception("load: swallowed Exception")
            try:
                self._catalog.mark_unloaded(model_id)
            except Exception:
                logger.exception("load: swallowed Exception")

        # A row that wants the GPU is fitted by a reading taken now, the same forced read
        # _attempt_swap takes after a swap.  The saved reading is read again only when the
        # bookings change, and a process that takes GPU memory without a booking leaves it high:
        # live 12-04 09:02 (msg_1796355120657_ydt6ng) the face was fitted 'gpu' by a 1.23 GB
        # reading taken just before mms_tts spawned, with 0.87 GB free, so the step down that
        # makes its room never ran and its start was refused.
        if entry.supports_gpu and entry.vram_gb > 0:
            try:
                from integrations.service_tools.vram_manager import vram_manager
                vram_manager.refresh_gpu_info(force=True)
            except Exception:
                logger.exception("load: swallowed Exception")
        cs = self._get_compute_state()
        fit = entry.matches_compute(
            cs['vram_free_gb'], cs['ram_free_gb'], cs['gpu_available'],
            cs.get('unified_memory', False))
        # A row that cannot use the GPU runs on the CPU here, as the "runs on the CPU here" turn
        # below records it (#102 B1).  Only the load is corrected: matches_compute's answer still
        # ranks the rows in select_best (review rv_102b1 F1).  12 Dec 2026 the CPU-only speaker
        # voiceprint was recorded 'gpu', so the face's swap evicted it three times, freeing nothing.
        if fit == 'gpu' and not entry.supports_gpu:
            fit = 'cpu'
        # Any swap made for this load (Step 1 just below, the yield, or the generic one further
        # down) is given back on every exit where the load does not end on the GPU (review
        # rv_face5 G1).
        undo_owed = False
        # #319: a live tool (TOOL_CONFIGS offload_need 'live', the face) whose start the speed rule
        # will refuse gets no room: no step, no swap.  17 Dec the chat model was restarted twice
        # (36 s, 27 s) for a face refused at its start.  The rule is the start's own
        # (vram_manager.live_turn_can_use_gpu_room); a row that takes no live turns is not asked.
        room_helps = True
        tool = self._runtime_tool_name(entry)
        if tool and entry.supports_gpu and entry.vram_gb > 0:
            from integrations.service_tools.runtime_manager import TOOL_CONFIGS
            from integrations.service_tools.vram_manager import vram_manager
            if (TOOL_CONFIGS.get(tool) or {}).get('offload_need') == 'live':
                room_helps = vram_manager.live_turn_can_use_gpu_room(self._vram_key(entry))
                if not room_helps:
                    logger.info(f"No room made for {model_id}: none of its GPU modes keeps real "
                                f"time here yet (its live start would be refused)")
        # #181: a row with no CPU arm (the face, media_agent.py) that fits the card but would leave
        # it over the lifecycle's pressure line is unloaded by pressure once idle (live 12-08:
        # replies heard, not seen).  Its load asks Step 1 first (the 4B's projector to the CPU,
        # owner 12-02 "projector first"); a row with a CPU arm loads as before.
        if (room_helps and fit == 'gpu' and entry.supports_gpu and entry.vram_gb > 0
                and entry.model_type != 'llm' and not entry.pinned
                and not (entry.supports_cpu or entry.supports_cpu_offload)):
            from integrations.service_tools.model_lifecycle import get_model_lifecycle_manager
            if (get_model_lifecycle_manager().load_crosses_vram_line(
                    self._lifecycle_name(entry), entry.vram_gb)
                    and self._step_chat_model_down(entry)):
                undo_owed = True
        # A row gives the GPU up to the model types it lists (ModelEntry.gpu_yields_to, data on the
        # rows) only when the two do not fit on it together: with room, both run (owner 2026-11-29:
        # "AVATAR FORCING OR VIDEO FACE OFF WHEN PHONETIC MODEL LOADED" ... "BUT WITH MORE VRAM WE
        # COULD BRING THEM UP SIMULTANEOUSLY").  Short of room, the row it yields to takes the GPU
        # from it, before any other swap and only if that makes the GPU fit (a row that can also
        # run on the CPU is answered 'cpu', not 'impossible', when the GPU is short); and such a
        # row never takes the GPU from the row it yields to.  The taking is the lifecycle's own
        # swap (request_swap with that row as the target), so the row comes back when the model
        # that took its room idles (owner: "rerouting compute ... temporarily all using existing
        # mechanisms"); never from a row a running reply holds (request_swap refuses it: a face
        # mid-reply is not cut, review rv_face2); given straight back when the GPU still does not
        # fit or the load fails (undo_swap); and the person is told once the load is on the GPU
        # (review rv_face5 M1: never before the outcome).
        moved = []
        if fit != 'gpu' and cs['gpu_available'] and entry.supports_gpu and entry.vram_gb > 0:
            yielders = self.rows_yielding_to(entry)
            freed = sum(o.vram_gb or 0.0 for o in yielders)
            if yielders and entry.matches_compute(
                    cs['vram_free_gb'] + freed, cs['ram_free_gb'], True,
                    cs.get('unified_memory', False)) == 'gpu':
                moved = [o for o in yielders if self._attempt_swap(entry, cs, evict_target=o)]
                if len(moved) < len(yielders):
                    logger.info(f"The GPU was not taken from "
                                f"{', '.join(o.id for o in yielders if o not in moved)} for "
                                f"{model_id}; {model_id} loads where it fits now")
                if moved:
                    undo_owed = True
                    cs = self._get_compute_state()
                    fit = entry.matches_compute(
                        cs['vram_free_gb'], cs['ram_free_gb'], cs['gpu_available'],
                        cs.get('unified_memory', False))
                    if fit != 'gpu':
                        self._undo_swap(entry, f'the GPU still does not fit it ({fit})')
                        undo_owed, moved = False, []
        if fit == 'impossible':
            holder = self.gpu_yielded_to(entry)
            if holder is not None:
                logger.info(f"Not loading {model_id}: no room for it beside {holder.id} "
                            f"({holder.model_type}) on the GPU, which it gives the GPU up to")
                self._catalog.mark_error(model_id, f'No GPU room beside {holder.id}')
                return None
        if fit == 'impossible':
            if room_helps and cs['gpu_available'] and entry.vram_gb > 0:
                swapped = self._attempt_swap(entry, cs)
                if swapped:
                    undo_owed = True
                # Read the card again whatever the swap answered: its first step (the chat
                # model's step down) can free the room and still answer False (#291, build #49,
                # 14 Dec 08:47: 0.76 -> 1.69 GB free, the face refused on the 0.76 reading).
                cs = self._get_compute_state()
                fit = entry.matches_compute(
                    cs['vram_free_gb'], cs['ram_free_gb'], cs['gpu_available'],
                    cs.get('unified_memory', False))

            if fit == 'impossible':
                why = ('Insufficient compute' if room_helps else
                       'No GPU mode of it keeps real time here yet')
                logger.error(f"Cannot load {model_id}: {why.lower()}"
                             + (f" (need {entry.vram_gb}GB VRAM or {entry.ram_gb}GB RAM)"
                                if room_helps else ""))
                if undo_owed:
                    self._undo_swap(entry, 'it still does not fit')
                self._catalog.mark_error(model_id, why)
                return None

        logger.info(f"Loading {model_id} ({entry.model_type}) in {fit} mode...")

        # Allocate VRAM BEFORE load so other models see the reservation.
        # Rolled back on failure.  A booking that stood before this load (a worker the loader
        # stops and respawns, as Nunba's STT loader does, releasing it) is not this load's to
        # judge "ran on the CPU" by (review rv_face5 follow-up).
        pre_booked = self._still_booked(entry)
        if not self._register_vram(entry, fit):
            logger.warning(f"Skipping {model_id}: VRAM full")
            if undo_owed:
                self._undo_swap(entry, 'its VRAM could not be booked')
            return None
        try:
            success = self._dispatch_load(entry, fit)
            if success:
                if (fit == 'gpu' and entry.vram_gb > 0 and not pre_booked
                        and not self._still_booked(entry)):
                    # The loader ran it on the CPU and gave its GPU booking back (the phonetic
                    # loader does when this torch has no CUDA): record what it runs on, give back
                    # any swap made for it, and tell no one the GPU was rerouted (review rv_face5
                    # R9: the face was cut and the notice said phonetic used the GPU).
                    logger.info(f"{model_id} runs on the CPU here: its loader gave its GPU "
                                f"booking back")
                    fit = 'cpu'
                    if undo_owed:
                        self._undo_swap(entry, 'it runs on the CPU here')
                    undo_owed, moved = False, []
                self._catalog.mark_loaded(model_id, device=fit)
                self._register_lifecycle(entry)
                self._register_service_tool(entry)
                logger.info(f"Loaded {model_id} on {fit}")
                if moved:
                    self._tell_rerouted(entry, moved)
                return entry
            else:
                if undo_owed:
                    self._undo_swap(entry, 'its load failed')
                self._release_vram(entry)
                # A loader that recorded a failed setup on the row
                # (mark_setup_failed) has said why; mark_error would wipe
                # that record from memory and select_best would hand the
                # same row back for the rest of this run.
                if not entry.setup_failure_current():
                    self._catalog.mark_error(model_id, 'Loader returned failure')
                return None
        except Exception as e:
            if undo_owed:
                self._undo_swap(entry, 'its load failed')
            self._release_vram(entry)
            logger.error(f"Failed to load {model_id}: {e}")
            self._catalog.mark_error(model_id, str(e))
            return None

    def _still_booked(self, entry: ModelEntry) -> bool:
        """True while ``entry``'s GPU booking (_register_vram) stands; a loader that ran it on the
        CPU gives it back.  True when the ledger cannot be read."""
        try:
            from integrations.service_tools.vram_manager import vram_manager
            return self._vram_key(entry) in vram_manager.get_allocations()
        except Exception:
            return True

    def _undo_swap(self, entry: ModelEntry, why: str) -> None:
        """Give back what any swap evicted for ``entry`` (ModelLifecycleManager.undo_swap)."""
        try:
            from integrations.service_tools.model_lifecycle import get_model_lifecycle_manager
            back = get_model_lifecycle_manager().undo_swap(entry.id)
            logger.info(f"Swap for {entry.id} undone ({why}); restarted: {back or 'none'}")
        except Exception:
            logger.exception(f"undo of the swap for {entry.id} failed")

    @staticmethod
    def _tell_rerouted(entry: Optional[ModelEntry], moved: List[ModelEntry],
                       message: Optional[str] = None) -> None:
        """Tell the person the GPU was rerouted, once it was (owner 11-29: "informing the user
        saying rerouting compute from this to whatever"), through the in-process agent-UI push
        (liquid_ui_service.push_agent_ui; review rv_face5 M3).  ``message``: the words, when the
        rerouting was not a pause (the chat model's step down or up, model_lifecycle
        step_chat_model_down).  Never raises."""
        for other in moved:
            logger.info(f"Swapped {other.id} out for {entry.id} ({entry.model_type}): it fits the "
                        f"GPU only without it, and it gives the GPU up to that type; it comes "
                        f"back when {entry.id} has been idle")
        try:
            from integrations.agent_engine.liquid_ui_service import push_agent_ui
            # The person whose turn made the load, when it runs as a turn: with no user_id the card
            # goes to the node's single owner, which is nobody on a node with more than one person
            # (liquid_ui_service.agent_ui_update; review hartos-91 design_d9 finding 6).
            # Only inside a request: nothing clears a pooled thread's user, but the request
            # teardown clears its request id (review rv_face5: a later admin load on a thread that
            # served u1 sent u1 the card).
            try:
                from hartos.threadlocal import thread_local_data
                uid = (thread_local_data.get_user_id()
                       if thread_local_data.get_request_id() else None)
            except Exception:
                uid = None
            if message is None:
                names = ', '.join(o.name or o.id for o in moved)
                message = (f'{names} is paused so {entry.name or entry.id} can use the GPU. '
                           f'It comes back once that has been idle for a while.')
            push_agent_ui('system', {
                'type': 'notification',
                'title': 'Rerouting compute',
                'message': message,
                'severity': 'info',
            }, user_id=str(uid) if uid else None)
        except Exception:
            logger.exception(f"the rerouting notice for "
                             f"{entry.id if entry is not None else 'the chat model'} was not shown")

    #: Where a loaded row holds GPU memory (ModelEntry.device).
    _ON_GPU = ('gpu', 'cpu_offload')

    def rows_yielding_to(self, entry: ModelEntry) -> List[ModelEntry]:
        """The rows on the GPU that give it up to ``entry``'s model type (their gpu_yields_to)."""
        return [o for o in self._catalog.list_all()
                if o.loaded and o.device in self._ON_GPU and o.id != entry.id
                and str(entry.model_type) in [str(t) for t in (o.gpu_yields_to or [])]]

    def gpu_yielded_to(self, entry: ModelEntry) -> Optional[ModelEntry]:
        """The row on the GPU whose model type ``entry`` gives the GPU up to (its gpu_yields_to),
        or None.  Short of room, ``entry`` never takes the GPU from that row (load(), and a caller
        that starts the model itself: the face's reply path).  A row that runs on the CPU holds
        no GPU memory, so it is never in the way."""
        yields = [str(t) for t in (getattr(entry, 'gpu_yields_to', None) or [])]
        if not yields:
            return None
        for other in self._catalog.list_all():
            if (other.loaded and other.device in self._ON_GPU and other.id != entry.id
                    and str(other.model_type) in yields):
                return other
        return None

    def unload(self, model_id: str) -> bool:
        """Unload a model and release its resources."""
        entry = self._catalog.get(model_id)
        if not entry or not entry.loaded:
            return False

        try:
            stopped = self._dispatch_unload(entry)
        except Exception as e:
            logger.warning(f"Unload dispatch failed for {model_id}: {e}")
            stopped = None
        if stopped is False:
            # The loader says its process is still up (a stop that could not act:
            # e.g. the caption server's port stop where the socket table cannot be
            # read).  The row stays loaded and its VRAM booked, so nothing reads a
            # running server as gone (review rv_capro F1).  A loader that returns
            # nothing (every loader before this) is taken as stopped, as before.
            logger.warning(f"Unload of {model_id}: its loader could not stop it; "
                           f"still loaded")
            return False

        self._release_vram(entry)
        self._deregister_service_tool(entry)
        self._catalog.mark_unloaded(model_id)
        logger.info(f"Unloaded {model_id}")
        return True

    def download(self, model_id: str) -> bool:
        """Download a model without loading it."""
        entry = self._catalog.get(model_id)
        if not entry:
            return False
        if entry.downloaded:
            return True
        try:
            success = self._dispatch_download(entry)
            if success:
                self._catalog.mark_downloaded(model_id)
            return success
        except Exception as e:
            logger.error(f"Download failed for {model_id}: {e}")
            self._catalog.mark_error(model_id, str(e))
            return False

    # ── Capability introspection ────────────────────────────────────

    def available_capabilities(self) -> Dict[str, Any]:
        """What this node can do right now — universal, any model type.

        Merges THREE sources into one capability map:
          1. ModelCatalog — static entries (LLM, TTS, STT, VLM, video_gen, audio_gen, etc.)
          2. ServiceToolRegistry — dynamic sidecars (ACE Step, DiffRhythm, txt2img, etc.)
          3. RuntimeToolManager — running services with health status

        Returns dict keyed by category (model_type OR service tag), each with:
          - available: bool
          - loaded: list of loaded model/service IDs
          - can_load: list that fit current compute but aren't loaded
          - capabilities: merged capability set across all entries
          - services: list of running dynamic services in this category

        New categories from dynamic services appear automatically —
        no code changes needed when a new service type registers.
        """
        cs = self._get_compute_state()
        result = {}

        # 1. Catalog models (static + dynamically registered)
        for mt in self._catalog.list_types():
            entries = self._catalog.list_by_type(mt)
            loaded = [e.id for e in entries if e.loaded]
            can_load = [
                e.id for e in entries
                if not e.loaded and e.enabled
                and e.matches_compute(
                    cs['vram_free_gb'], cs['ram_free_gb'],
                    cs['gpu_available'], cs.get('unified_memory', False)) != 'impossible'
            ]
            # Merge capabilities from all available models
            merged_caps = {}
            for e in entries:
                if e.loaded or (e.enabled and e.matches_compute(
                        cs['vram_free_gb'], cs['ram_free_gb'],
                        cs['gpu_available'], cs.get('unified_memory', False)) != 'impossible'):
                    for k, v in e.capabilities.items():
                        if v:
                            merged_caps[k] = True
            result[mt] = {
                'available': bool(loaded or can_load),
                'loaded': loaded,
                'can_load': can_load,
                'capabilities': merged_caps,
                'services': [],
            }

        # 2. Dynamic services (ServiceToolRegistry) — may introduce NEW categories
        try:
            from integrations.service_tools.registry import service_tool_registry
            for name, tool_info in service_tool_registry._tools.items():
                tags = getattr(tool_info, 'tags', []) or []
                # Each tag can map to a category
                categories = set()
                for tag in tags:
                    if tag in result:
                        categories.add(tag)
                # If no existing category matches, use the tool name as category
                if not categories:
                    cat = tags[0] if tags else name
                    categories.add(cat)

                for cat in categories:
                    if cat not in result:
                        result[cat] = {
                            'available': True,
                            'loaded': [],
                            'can_load': [],
                            'capabilities': {},
                            'services': [],
                        }
                    result[cat]['available'] = True
                    result[cat]['services'].append(name)
        except Exception:
            logger.exception("available_capabilities: swallowed Exception")

        # No step that asks RuntimeToolManager which services run: it could only
        # set available=True on a category that lists the service, and step 2
        # already sets that where it lists it.  It used to call the dashboard
        # get_all_status(), which also sizes the whole models folder (a stat of
        # every file: 4.3-5.6 s measured live on build #8, 28 Nov) - paid on
        # the speech thread of every sung part (4.2 s vs 0.06-0.43 s for a
        # plain line) and by every media request that asks can_do().
        return result

    def can_do(self, model_type: str, capability: str = None) -> bool:
        """Quick check: can this node handle a task right now?

        Works for ANY model type or service category — including ones
        that only exist as dynamic services (not in the catalog).

        Usage:
            orchestrator.can_do('tts')                    # any TTS?
            orchestrator.can_do('audio_gen', 'music_gen') # music specifically?
            orchestrator.can_do('video_gen', 'txt2vid')   # text-to-video?
            orchestrator.can_do('robot_locomotion')        # new category from service?
        """
        caps = self.available_capabilities()
        type_info = caps.get(model_type, {})
        if not type_info.get('available'):
            return False
        if not capability:
            return True
        # Check merged capabilities from models + services
        if type_info.get('capabilities', {}).get(capability):
            return True
        # Deeper check: individual model entries
        all_ids = type_info.get('loaded', []) + type_info.get('can_load', [])
        for mid in all_ids:
            entry = self._catalog.get(mid)
            if entry and entry.capabilities.get(capability):
                return True
        return False

    def capability_prompt(self) -> str:
        """Auto-generate a compact capability summary for LLM prompt injection.

        Dynamically built from live state — new services appear automatically,
        offline services disappear. No hardcoding needed.

        Returns empty string if nothing special is available (no prompt bloat).
        Format designed for small LLMs: one line per capability, action-oriented.
        """
        caps = self.available_capabilities()
        lines = []

        for cat, info in caps.items():
            if not info.get('available'):
                continue
            # Skip LLM (the agent IS the LLM) and embedding (internal)
            if cat in ('llm', 'embedding'):
                continue

            cap_list = sorted(info.get('capabilities', {}).keys())
            loaded = info.get('loaded', [])
            services = info.get('services', [])

            # Build human-readable one-liner
            status_parts = []
            if loaded:
                status_parts.append(f"ready: {', '.join(loaded[:3])}")
            elif services:
                status_parts.append(f"via: {', '.join(services[:3])}")
            elif info.get('can_load'):
                status_parts.append(f"available: {', '.join(info['can_load'][:2])}")
            cap_str = f" — {', '.join(cap_list[:5])}" if cap_list else ''

            label = cat.replace('_', ' ')
            status = f" ({'; '.join(status_parts)})" if status_parts else ''
            lines.append(f"- {label}{cap_str}{status}")

        if not lines:
            return ''

        return (
            'Available capabilities on this node (use via tools — '
            'call generate_media or synthesize_multilingual_audio):\n'
            + '\n'.join(lines)
        )

    # ── Loader dispatch ───────────────────────────────────────────

    def _dispatch_load(self, entry: ModelEntry, run_mode: str) -> bool:
        """Route loading to the registered loader for this model type."""
        loader = self._loaders.get(entry.model_type)
        if loader:
            return loader.load(entry, run_mode)
        # Fallback: try RuntimeToolManager for sidecar-based tools
        return self._load_generic(entry, run_mode)

    def _dispatch_unload(self, entry: ModelEntry) -> Optional[bool]:
        """Route unloading to the registered loader; a row with none was started by _load_generic
        (RuntimeToolManager.setup_tool), so it is stopped the same way: _unload_generic.

        Without the second half an unload of such a row freed only the VRAM ledger and the catalog
        flag and left its sidecar process up: build #6, 2026-11-27 02:36, POST
        /api/admin/models/video_gen-avatarforcing/unload said success while the face kept 4.8 GB of
        commit until its process tree was killed by hand."""
        loader = self._loaders.get(entry.model_type)
        if loader:
            # False: the loader could not stop it (unload() keeps the row loaded).
            # None (no answer, every loader before 11-29): stopped, as before.
            return loader.unload(entry)
        self._unload_generic(entry)
        return None

    @staticmethod
    def _runtime_tool_name(entry: ModelEntry) -> Optional[str]:
        """The RuntimeToolManager tool a row with no loader names: its id minus '<model_type>-',
        when that is one of the manager's tools (TOOL_CONFIGS), else None.  The one rule the
        generic load, the generic unload and the downloaded scan read (review rv_f8e0).  Not
        TOOL_CONFIGS[...]['catalog_id']: that differs on vlm-minicpm-v2 and would let a node with no
        Nunba start its multi-GB download unasked (an owner decision, not this rule's)."""
        from integrations.service_tools.runtime_manager import TOOL_CONFIGS
        tool_name = entry.id.replace(f'{entry.model_type}-', '')
        return tool_name if tool_name in TOOL_CONFIGS else None

    def _unload_generic(self, entry: ModelEntry) -> None:
        """The mirror of _load_generic: stop the RuntimeToolManager sidecar the row names
        (_runtime_tool_name), only when it is one of that manager's tools."""
        try:
            from integrations.service_tools.runtime_manager import runtime_tool_manager
            tool_name = self._runtime_tool_name(entry)
            if tool_name:
                runtime_tool_manager.stop_tool(tool_name)
        except Exception as e:
            logger.warning(f"Generic unload failed for {entry.id}: {e}")

    def _dispatch_download(self, entry: ModelEntry) -> bool:
        """Route downloading to the registered loader or generic fallback."""
        loader = self._loaders.get(entry.model_type)
        if loader:
            return loader.download(entry)
        if entry.source == 'pip':
            return self._install_pip(entry)
        return False

    def _load_generic(self, entry: ModelEntry, run_mode: str) -> bool:
        """Fallback: try RuntimeToolManager for sidecar-based tools."""
        try:
            from integrations.service_tools.runtime_manager import runtime_tool_manager
            tool_name = self._runtime_tool_name(entry)
            if not tool_name:
                return False
            # Through the per-tool Future (setup_tool_async), so a setup already running for
            # this tool (POST /api/tools/<name>/setup, another load) is joined, not raced: a
            # plain setup_tool beside one spawned a second sidecar that RTM never tracked
            # (rv_36c0 on 383d1afd1: a face reply + the setup route = 2 face servers).
            result = runtime_tool_manager.setup_tool_async(tool_name).result()
            return result.get('running', False)
        except Exception as e:
            logger.warning(f"Generic load failed for {entry.id}: {e}")
            return False

    def _install_pip(self, entry: ModelEntry) -> bool:
        """Install a pip package for a model backend."""
        pkg = entry.files.get('package') or entry.repo_id
        if not pkg:
            return False
        try:
            _kw = dict(capture_output=True, text=True, timeout=300)
            if sys.platform == 'win32':
                _kw['creationflags'] = subprocess.CREATE_NO_WINDOW
            result = subprocess.run(
                [sys.executable, '-m', 'pip', 'install', pkg, '--quiet'],
                **_kw)
            return result.returncode == 0
        except Exception as e:
            logger.error(f"pip install failed for {pkg}: {e}")
            return False

    # ── VRAM integration ──────────────────────────────────────────
    #
    # KEY ALIGNMENT: VRAMManager._allocations and VRAM_BUDGETS use raw tool
    # names ("whisper", "tts_chatterbox_turbo"). RuntimeToolManager (RTM) also
    # uses these raw names. We use the SAME key convention to avoid
    # double-counting when both RTM and the Orchestrator register the same model.

    _CATALOG_TO_VRAM_KEY = {
        # STT — faster-whisper (primary engine)
        'stt-faster-whisper-tiny':   'whisper_tiny',
        'stt-faster-whisper-base':   'whisper_base',
        'stt-faster-whisper-small':  'whisper_small',
        'stt-faster-whisper-medium': 'whisper_medium',
        'stt-faster-whisper-turbo':  'whisper_large_turbo',
        'stt-faster-whisper-large':  'whisper_large',
        # STT — sherpa-onnx (CPU-only ONNX, no GPU VRAM)
        'stt-sherpa-moonshine-tiny':  'sherpa_moonshine_tiny',
        'stt-sherpa-moonshine-base':  'sherpa_moonshine_base',
        'stt-sherpa-whisper-tiny':    'sherpa_whisper_tiny',
        'stt-sherpa-whisper-base':    'sherpa_whisper_base',
        'stt-sherpa-whisper-small':   'sherpa_whisper_small',
        'stt-sherpa-whisper-medium':  'sherpa_whisper_medium',
        # STT — legacy fallback IDs (used by old catalog entries)
        'stt-whisper-base':   'whisper_base',
        'stt-whisper-medium': 'whisper_medium',
        'stt-whisper-large':  'whisper_large',
        # TTS
        'tts-chatterbox-turbo': 'tts_chatterbox_turbo',
        'tts-f5-tts':           'tts_f5',
        'tts-indic-parler':     'tts_indic_parler',
        'tts-cosyvoice3':       'tts_cosyvoice3',
        'tts-chatterbox-ml':    'tts_chatterbox_ml',
        'tts-kokoro':           'tts_kokoro',
        # VLM
        'vlm-minicpm-v2': 'minicpm',
        'vlm-qwen3vl':    'qwen3vl',
        # VLM — CPU-only backends (no GPU VRAM tracking needed, included for completeness)
        'vlm-mobilevlm': 'mobilevlm',
        'vlm-clip':       'clip',
        # Video gen
        'video_gen-wan2gp': 'wan2gp',
        'video_gen-ltx2':   'ltx2',
        'video_gen-avatarforcing': 'avatarforcing',
    }

    # The one row the main LLM books in VRAMManager._allocations.  Nunba's
    # llama_config writes the same literal directly (after llama-server's
    # health check) and pops it on stop; this side books it via
    # notify_loaded and pops it via notify_unloaded / the lifecycle's
    # dead-process handler.  select_best reads it as "is the LLM resident".
    LLM_VRAM_KEY = 'llm'

    def _vram_key(self, entry: ModelEntry) -> str:
        """Get the VRAMManager allocation key for a catalog entry.

        For LLMs, always uses LLM_VRAM_KEY — there's only one LLM loaded at
        a time (llama-server is single-model). This makes registration
        idempotent regardless of whether LlamaConfig or the Orchestrator
        registers first.
        """
        if entry.model_type == 'llm':
            return self.LLM_VRAM_KEY
        key = self._CATALOG_TO_VRAM_KEY.get(entry.id)
        if key:
            return key
        if entry.model_type == 'tts':
            # A voice row the map does not list books under the key its
            # engine's spec declares, the key the voice worker and Nunba book
            # ('tts_neutts' for tts-neutts-air).  The catalog id has no
            # budget, so NeuTTS, MeloTTS, XTTS, MMS and OmniVoice were booked
            # at 0.0 GB beside the worker's real row.
            from integrations.channels.media.tts_router import (
                ENGINE_REGISTRY, catalog_id_to_engine_id)
            spec = ENGINE_REGISTRY.get(catalog_id_to_engine_id(entry.id))
            if spec is not None and spec.vram_key:
                return spec.vram_key
        return entry.id

    def _register_vram(self, entry: ModelEntry, run_mode: str) -> bool:
        """Register VRAM allocation. Returns False if GPU is full."""
        if run_mode != 'gpu' or entry.vram_gb <= 0:
            return True
        try:
            from integrations.service_tools.vram_manager import vram_manager
            return vram_manager.allocate(self._vram_key(entry))
        except ImportError:
            return True

    def _release_vram(self, entry: ModelEntry) -> None:
        """Release VRAM allocation."""
        try:
            from integrations.service_tools.vram_manager import vram_manager
            tool_key = self._vram_key(entry)
            freed = vram_manager._allocations.pop(tool_key, 0)
            if freed:
                logger.info(f"VRAM released: {tool_key} = {freed}GB")
        except ImportError:
            logger.debug("_release_vram: swallowed ImportError")

    # ── Lifecycle integration ─────────────────────────────────────

    def _register_lifecycle(self, entry: ModelEntry) -> None:
        """Register model with ModelLifecycleManager — central tracker for ALL GPU models.

        Every model that loads on GPU MUST register here so the lifecycle
        manager can evict/offload/restore models when VRAM is needed.

        Two LLM-specific eviction policies are applied here based on the
        catalog entry id:

          * **Draft 0.8B classifier** (``llm-qwen3.5-0.8b*``) →
            ``pinned=True``. The 0.8B is first-contact for EVERY chat
            message (speculative_dispatcher.dispatch_draft_first) so
            evicting it on idle means every message cold-starts the
            classifier → full LangChain pipeline fallthrough. Pinning
            costs ~550 MB + mmproj permanently, which is cheaper than
            paying cold-start cost per request.

          * **Main+VLM LLMs** (``llm-qwen*-vl*``, or ``purposes``
            containing any of ``vision`` / ``caption`` / ``grounding``)
            → ``pinned=True``. The same llama-server serves both
            chat AND the VLM agentic loop; losing it kills both
            surfaces and any in-flight agentic loop has no recovery
            context.  See 2026-05-03 incident: the 4B-VL died
            silently between 16:05 and 16:59, no event in any log
            (Nunba uses ``subprocess.PIPE`` for the main server's
            stdout and only drains it during startup, so any final
            output was lost), VRAM freed back to 7.83 GB / 8 GB
            despite the prior ``pressure_evict_only`` policy.  Pin
            forces the model to survive every code path including
            phase-3 pressure eviction.

          * **Chat-only main LLMs** (``llm-qwen*-2b*`` /
            ``llm-qwen*-4b*`` without VL) → ``pressure_evict_only=
            True``.  Survive passive idle sweep (phase 7).  No
            pressure path unloads them either: the lifecycle never
            unloads a language-model record (llama-server owns that
            memory; ModelState.is_language_model), so the flag
            only caps the record's priority at IDLE.
            Before this distinction, the 2026-04-11 incident showed
            the 4B being killed every 5 minutes mid-session because
            its 340s idle exceeded the 300s timeout, even though
            nothing else needed the VRAM.

          * All other models (STT, TTS, standalone vision sidecars)
            keep the default passive idle eviction — their cold
            start is cheap and the VRAM is better spent on the
            model the user's about to use next.
        """
        try:
            from integrations.service_tools.model_lifecycle import (
                get_model_lifecycle_manager, ModelState, ModelDevice, ModelPriority)
            mlm = get_model_lifecycle_manager()
            device = (ModelDevice.GPU if entry.device == 'gpu'
                      else ModelDevice.CPU if entry.device in ('cpu', 'cpu_offload')
                      else ModelDevice.CPU)
            offload_name = self._lifecycle_name(entry)

            # Eviction-policy flags. See the ModelState docstring for the
            # full rationale and the 2026-04-12 incident context.
            # The row's own pin (ModelEntry.pinned) holds for every model type: it was read
            # nowhere, so a pinned row was idle-swept like any other.  vlm-qwen08b carries it
            # (populate_vlm_catalog): the 0.8B caption server stays up from boot (owner 11-29),
            # and only an explicit swap target (request_swap's evict_target) takes it out.
            _pinned = bool(getattr(entry, 'pinned', False))
            _pressure_evict_only = False
            if entry.model_type == 'llm':
                # Use catalog purpose assignment (admin-configurable).
                # Fallback: pattern match on ID for backward compat.
                _purposes = getattr(entry, 'purposes', []) or []
                _id_lower = entry.id.lower()
                _is_draft = 'draft' in _purposes or (
                    not _purposes and any(
                        t in _id_lower for t in ('0.8b', 'draft', 'caption')
                    )
                )
                # Main LLM that ALSO serves VLM (one llama-server with
                # mmproj loaded — chat + agentic-loop on the same model)
                # gets pinned.  See the docstring above for the 2026-05-03
                # silent-death incident.
                _is_vlm_main = (
                    not _is_draft and (
                        any(p in _purposes for p in ('vision', 'caption', 'grounding'))
                        or (not _purposes and any(
                            t in _id_lower for t in ('-vl-', '-vlm-', 'mmproj')
                        ))
                    )
                )
                if _is_draft or _is_vlm_main:
                    _pinned = True
                else:
                    # Chat-only main tier — survive idle sweeps; no
                    # eviction path unloads a language-model record.
                    _pressure_evict_only = True

            _priority = ModelPriority.ACTIVE if entry.model_type == 'llm' else ModelPriority.WARM
            with mlm._lock:
                # A re-register (a voice is re-registered on each synth)
                # keeps the pin the model holds (J214: the active voice),
                # and takes one staged before it was tracked.  It used to
                # reset both to default_idle_evict, so the idle sweep
                # evicted the pinned voice (walk 2026-11-23, tts-mms-tts).
                _was = mlm._models.get(offload_name)
                if _was is not None:
                    # A temporary pin (set_pinned, #220) is carried as one, below.
                    _pinned = _pinned or (_was.pinned and not _was.pin_temporary)
                    _pressure_evict_only = (_pressure_evict_only
                                            or _was.pressure_evict_only)
                _staged = mlm._persisted_hints.get(offload_name) or {}
                if 'pressure_evict_only' in _staged:
                    _pressure_evict_only = (_pressure_evict_only
                                            or bool(_staged.pop('pressure_evict_only')))
                mlm._models[offload_name] = ModelState(
                    name=offload_name,
                    model_type=str(entry.model_type),
                    device=device,
                    priority=_priority,
                    pinned=_pinned,
                    pressure_evict_only=_pressure_evict_only,
                )
                # The row's own idle timeout (0: no idle sweep).  Every record
                # got a flat 300 s, whatever its row said (review of
                # 5ecf725e8).  A row that names none keeps the default.
                # A (re)start is not recovery: the crash record stays (review rv_58b).
                mlm._models[offload_name].carry_crash_state_from(_was)
                # Nor does it end a use: the in-use mark (inference_guard) stays,
                # and one taken before the model was tracked is applied.
                mlm._models[offload_name].carry_in_use_from(_was, _staged)
                # Nor a temporary pin: the keep's end still clears it (#220).
                mlm._models[offload_name].carry_temporary_pin_from(_was, _staged)
                _pin_temporary = mlm._models[offload_name].pin_temporary
                if not _staged:
                    mlm._persisted_hints.pop(offload_name, None)
                _idle_s = getattr(entry, 'idle_timeout_s', None)
                if _idle_s is not None:
                    mlm._models[offload_name].idle_timeout_s = float(_idle_s)
            if hasattr(mlm, 'notify_access'):
                mlm.notify_access(offload_name, proves_health=False)
            _policy = ('pinned' if _pinned
                       else 'pinned (temporary)' if _pin_temporary
                       else 'pressure_evict_only' if _pressure_evict_only
                       else 'default_idle_evict')
            logger.info(
                f"Lifecycle: registered {offload_name} "
                f"(device={device}, policy={_policy})"
            )
        except ImportError:
            logger.debug("_register_lifecycle: swallowed ImportError")
        except Exception as e:
            logger.debug(f"Lifecycle registration failed for {entry.id}: {e}")

    # ── Service tool registration ────────────────────────────────────
    # When a model loads, register its corresponding service tool so
    # the LLM sees the capability via get_tools() → {{tools}}.
    # Each tool class (AceStepTool, CosyVoiceTool, etc.) self-registers
    # with service_tool_registry — we just trigger the registration.

    # Maps catalog model_type or id-prefix to the tool module + class
    _SERVICE_TOOL_MAP = {
        'audio_gen-acestep': ('integrations.service_tools.acestep_tool', 'AceStepTool'),
        'stt-whisper': ('integrations.service_tools.whisper_tool', 'WhisperTool'),
        'tts-cosyvoice3': ('integrations.service_tools.cosyvoice_tool', 'CosyVoiceTool'),
        'tts-f5': ('integrations.service_tools.f5_tts_tool', 'F5TTSTool'),
        'tts-indic-parler': ('integrations.service_tools.indic_parler_tool', 'IndicParlerTool'),
        'tts-pocket': ('integrations.service_tools.pocket_tts_tool', 'PocketTTSTool'),
    }

    def _register_service_tool(self, entry: ModelEntry) -> None:
        """Register loaded model with service_tool_registry."""
        for prefix, (mod_path, cls_name) in self._SERVICE_TOOL_MAP.items():
            if entry.id.startswith(prefix):
                try:
                    import importlib
                    mod = importlib.import_module(mod_path)
                    tool_cls = getattr(mod, cls_name, None)
                    if tool_cls:
                        reg = getattr(tool_cls, 'register', None) or \
                              getattr(tool_cls, 'register_functions', None)
                        if reg:
                            reg()
                            logger.info(f"Service tool registered: {cls_name}")
                except Exception as e:
                    logger.debug(f"Service tool registration skipped for {entry.id}: {e}")
                return

    def _deregister_service_tool(self, entry: ModelEntry) -> None:
        """Remove tool from service_tool_registry on unload."""
        for prefix, (mod_path, cls_name) in self._SERVICE_TOOL_MAP.items():
            if entry.id.startswith(prefix):
                try:
                    from integrations.service_tools.registry import service_tool_registry
                    # Extract tool name from class convention (AceStepTool → acestep)
                    tool_name = prefix.split('-', 1)[-1] if '-' in prefix else prefix
                    if tool_name in service_tool_registry._tools:
                        service_tool_registry._tools[tool_name].is_healthy = False
                        logger.info(f"Service tool deregistered: {tool_name}")
                except Exception:
                    logger.exception("_deregister_service_tool: swallowed Exception")
                return

    # ── Model swapping ──────────────────────────────────────────────

    @staticmethod
    def _lifecycle_name(entry: ModelEntry) -> str:
        """The name ModelLifecycleManager tracks this row under: its offload-table key when it
        has one (e.g., 'stt-whisper-large' → 'whisper', 'video_gen-avatarforcing' →
        'avatarforcing'), else its catalog id.

        A faster-whisper row's second word is its engine ('stt-faster-whisper-small' gives
        'faster'), so it read as its catalog id while its worker marks its use, its hold and its
        open mic under 'whisper' (whisper_tool._stt_tool).  A swap made for it then named a holder
        the lifecycle never finds, which reads as still holding, and the chat model's step down
        would never be given back (#393).  Such a row is named by the first word of its budget
        key instead ('whisper_small' gives 'whisper'), read from the orchestrator's own map: of
        the rows it lists, only the faster-whisper ones get another name by this."""
        from integrations.service_tools.model_lifecycle import CPU_OFFLOAD_TABLE
        name = entry.id.split('-')[1] if '-' in entry.id else entry.id
        if name not in CPU_OFFLOAD_TABLE:
            name = ModelOrchestrator._CATALOG_TO_VRAM_KEY.get(entry.id, '').split('_')[0]
        return name if name in CPU_OFFLOAD_TABLE else entry.id

    def make_gpu_room(self, model_id: str, fits_now: Callable[[], bool]) -> bool:
        """Step 1 of the swap and nothing after it (_step_chat_model_down), for a model that
        already runs off the GPU and whose start does not come through load(): the STT worker,
        which starts on the CPU at once when the card is short and moves to the GPU by itself
        when room is there (whisper_tool._stt_call, #333).  Build #40 (10 Dec 15:51 IST) it came
        back from its idle stop on the CPU with 0.87 GB free and decoded at p90 26.8 s, because
        nothing asked for room on its behalf (#393).

        Only that step, never the swap's eviction (request_swap), which closes whichever other
        model its own order picks.  Owner, 10 Dec: which model gives way "depends on what the
        primary functionality or task is", "ideally no sensory loss", and it is the model's
        choice from context, not a fixed order.  The chat model's step closes nothing: it keeps
        answering, and reads pictures more slowly.  When the step cannot be made, no room is
        made here and the worker stays on the CPU.

        ``fits_now``: the caller's own placement question, asked after the step.  When it still
        says no, the step is given back at once (_undo_swap), as load() gives back a swap whose
        load does not fit.  True when room was made and it fits.

        The step waits for the chat model's gap and restarts it, so the caller asks from a
        thread of its own, never inside a request.  As in load(), nothing is asked on a box with
        no GPU or for a row that needs none."""
        entry = self._catalog.get(model_id)
        if not entry:
            return False
        cs = self._get_compute_state()
        if not (cs['gpu_available'] and entry.vram_gb > 0):
            return False
        if not self._step_chat_model_down(entry):
            return False
        if fits_now():
            return True
        self._undo_swap(entry, 'it still does not fit')
        return False

    def _attempt_swap(self, needed: ModelEntry, cs: dict,
                      evict_target: Optional[ModelEntry] = None) -> bool:
        """Try to free GPU VRAM by evicting a lower-priority model, or ``evict_target`` (a row
        that gives the GPU up to ``needed``'s type).  Either way the evicted model is queued
        for restoration when ``needed`` idles (ModelLifecycleManager.request_swap).

        Step 1, before anything is evicted (projector_offload.md D4 rev 3; owner 12-02 ~11:00
        IST: "The face's swap moves the 4B projector to the CPU at 1024 px first"): the chat
        model, the one ACTIVE MODE_LADDER model, steps down one mode when that frees enough
        (_step_chat_model_down); then the load goes on.  Live 12-02 10:47 the face's swap found
        "no evictable GPU model" beside a 4B holding 4,785 MiB and the turn was heard, not seen.
        A named ``evict_target`` is the owner's own give-way rule (gpu_yields_to) and goes as
        named."""
        if evict_target is None and self._step_chat_model_down(needed):
            return True
        try:
            from integrations.service_tools.model_lifecycle import (
                get_model_lifecycle_manager)
            mlm = get_model_lifecycle_manager()
            swapped = mlm.request_swap(
                needed_model=needed.id,
                needed_type='gpu',
                evict_target=self._lifecycle_name(evict_target) if evict_target else None,
            )
            if swapped:
                logger.info(f"Swap initiated to make room for {needed.id}")
                time.sleep(1.0)
                try:
                    # Forced: a row in an offload mode booked no VRAM, so its unload leaves the
                    # cached reading "current" for up to its TTL (review rv4).
                    from integrations.service_tools.vram_manager import vram_manager
                    vram_manager.refresh_gpu_info(force=True)
                except Exception:
                    logger.exception("_attempt_swap: swallowed Exception")
                return True
        except ImportError:
            logger.debug("_attempt_swap: swallowed ImportError")
        return False

    def _step_chat_model_down(self, needed: ModelEntry) -> bool:
        """Step 1 of the swap for ``needed``: ask the lifecycle to step the chat model down one
        mode, leaving what ``needed`` needs on the GPU: its measured mode row for a MODE_LADDER
        model (mode_need_gb 'gpu', the face's), else its booking floor (can_fit's min_vram), and
        never less than its row's vram_gb (the fit load() checks again)."""
        try:
            from integrations.service_tools.model_lifecycle import get_model_lifecycle_manager
            from integrations.service_tools.vram_manager import MODE_LADDER, vram_manager
            key = self._vram_key(needed)
            if key in MODE_LADDER:
                need = vram_manager.mode_need_gb(key, 'gpu')
            else:
                need = (vram_manager.get_effective_budget(key) or (0.0, 0.0))[0]
            need = max(float(need or 0.0), float(needed.vram_gb or 0.0))
            return get_model_lifecycle_manager().step_chat_model_down(
                for_id=needed.id, for_names=(self._lifecycle_name(needed), key),
                for_label=needed.name or needed.id, need_gb=need)
        except Exception:
            logger.exception(f"the chat model's step down for {needed.id} was not asked")
            return False

    # ── External sync — for bypass paths that load outside orchestrator ──

    def notify_loaded(self, model_type: str, model_name: str,
                      device: str = 'gpu', vram_gb: float = 0) -> None:
        """Called by subsystems that loaded a model outside the orchestrator.

        ``device`` may be torch's word, as a voice's reply names it ('cuda',
        'cuda:0': gpu_worker, Nunba's read-aloud route), or the GPU build
        audio.cpp's server runs on ('vulkan', 'metal': kokoro_tool, whose
        worker books its GPU room as for 'cuda').  It is read here, once, as
        'gpu', the word the catalog row, the VRAM book and the lifecycle
        record each read."""
        if isinstance(device, str) and (device.startswith('cuda')
                                        or device in ('vulkan', 'metal')):
            device = 'gpu'
        entry = self._find_entry_by_name(model_type, model_name)
        if not entry:
            return
        self._catalog.mark_loaded(entry.id, device=device)
        if not entry.downloaded:
            self._catalog.mark_downloaded(entry.id)
        self._register_vram(entry, device)
        self._register_lifecycle(entry)
        logger.info(f"Catalog synced: {entry.id} loaded on {device} (external)")
        # Push capability notification to frontend via SSE + Liquid UI
        _cap_event = {
            'capability': model_type,
            'status': 'ready',
            'name': model_name,
        }
        from core.platform.events import broadcast_sse_safe
        broadcast_sse_safe('capability_update', _cap_event)
        try:
            from core.platform.registry import get_registry
            _lui = get_registry().get_or_none('LiquidUIService')
            if _lui:
                _lui.agent_ui_update('system', {
                    'type': 'notification',
                    'title': 'Capability Ready',
                    'message': f'{model_name} is ready',
                    'severity': 'success',
                })
        except Exception:
            logger.exception("notify_loaded: swallowed Exception")

    def notify_unloaded(self, model_type: str, model_name: str) -> None:
        """Called by subsystems that unloaded a model outside the orchestrator."""
        entry = self._find_entry_by_name(model_type, model_name)
        if not entry:
            return
        self._release_vram(entry)
        self._catalog.mark_unloaded(entry.id)
        logger.info(f"Catalog synced: {entry.id} unloaded (external)")

    def notify_downloaded(self, model_type: str, model_name: str) -> None:
        """Called when a model is downloaded outside the orchestrator."""
        entry = self._find_entry_by_name(model_type, model_name)
        # A row already downloaded may still hold a failed setup
        # (mark_setup_failed); a successful install outside the orchestrator
        # clears it, as one through it does.
        if entry and (not entry.downloaded or entry.error_build):
            self._catalog.mark_downloaded(entry.id)
            logger.info(f"Catalog synced: {entry.id} downloaded (external)")

    def _find_entry_by_name(self, model_type: str, model_name: str) -> Optional[ModelEntry]:
        """Find a catalog entry by type + display name, partial name, or file name.

        A voice engine's registry id names its row exactly ('neutts_air' is
        tts-neutts-air): its words are joined by '_' in the id and '-' in the
        row, so the partial matches below never found it (rv_b9, 2026-11-18)."""
        if model_type == 'tts':
            from integrations.channels.media.tts_router import catalog_id_to_engine_id
            for entry in self._catalog.list_by_type(model_type):
                if catalog_id_to_engine_id(entry.id) == model_name:
                    return entry
        name_lower = model_name.lower()
        for entry in self._catalog.list_by_type(model_type):
            if entry.name == model_name or model_name in entry.id:
                return entry
            if name_lower in entry.name.lower() or name_lower in entry.id:
                return entry
            if entry.files.get('model') and model_name in entry.files['model']:
                return entry
        return None

    # ── Scan downloaded state ─────────────────────────────────────

    def _scan_downloaded(self, model_type: Optional[str] = None) -> None:
        """Check which catalog entries have their files on disk: every
        entry, or only ``model_type``'s when a loader for it registers."""
        entries = (self._catalog.list_all() if model_type is None
                   else self._catalog.list_by_type(model_type))
        for entry in entries:
            if entry.source == 'api':
                entry.downloaded = True
                continue
            # Delegate to registered loader if available
            loader = self._loaders.get(entry.model_type)
            if loader:
                try:
                    entry.downloaded = loader.is_downloaded(entry)
                except Exception:
                    logger.exception("_scan_downloaded: swallowed Exception")
            elif entry.source == 'pip':
                pkg = entry.files.get('package') or entry.repo_id
                if pkg:
                    import importlib.util
                    entry.downloaded = importlib.util.find_spec(
                        pkg.replace('-', '_')) is not None
            else:
                # A row no loader owns but RuntimeToolManager runs (the name rule of
                # _load_generic / _unload_generic): its tool's download, the check
                # start_tool and setup_tool gate on.  Nothing set this before, so every
                # audio_gen row read not downloaded and no agent could sing (#30).
                self._scan_runtime_tool_download(entry)

    @staticmethod
    def _scan_runtime_tool_download(entry: ModelEntry) -> None:
        """Set ``entry.downloaded`` from model_storage when the row names one of
        RuntimeToolManager's tools (the same name rule as _load_generic); leave any
        other row as it is.  A download with a receipt counts only while its bytes
        are all there (hf_download_is_complete): LTX2 here held 5.15 of 26.45 GB,
        and "any file" called it installed, so a video request answered "installed
        but cannot run right now" and the setup that would repair it was never
        offered (hevolve-66e6, 12-04).  Asked the way setup_tool's step 1 asks: a Hugging
        Face download under the tool's own hf_allow_patterns (the filter its
        receipt records); a git or other download, and one placed by another path
        with no receipt (AvatarForcing here), by its files (is_downloaded), so a
        git checkout's tree is never sized at boot (review ad12b914)."""
        try:
            from integrations.service_tools.model_storage import model_storage
            from integrations.service_tools.runtime_manager import TOOL_CONFIGS
            tool_name = ModelOrchestrator._runtime_tool_name(entry)
            if tool_name:
                cfg = TOOL_CONFIGS[tool_name]
                receipt = (model_storage.get_manifest() or {}).get('tools', {}).get(tool_name)
                entry.downloaded = bool(
                    model_storage.hf_download_is_complete(tool_name, cfg.get('hf_allow_patterns'))
                    if receipt and cfg.get('download_type') == 'hf'
                    else model_storage.is_downloaded(tool_name))
        except Exception:
            logger.exception("_scan_runtime_tool_download: swallowed Exception")

    # ── Dashboard ─────────────────────────────────────────────────

    def reconcile_live_state(self) -> int:
        """Sync catalog flags with the actual runtime state of each loader.

        For every catalog entry, ask the matching loader "is this
        actually loaded right now?" and update the catalog if the
        answer differs from the stored flag. This catches:

        - Workers that idle-auto-stopped (catalog says loaded, worker dead)
        - Workers that crashed (same)
        - Workers started outside the orchestrator (loaded but catalog False)

        Returns the number of entries whose state changed.
        """
        changed = 0
        for entry in self._catalog.list_all():
            loader = self._loaders.get(entry.model_type)
            if loader is None:
                continue
            try:
                live = bool(loader.is_loaded(entry))
            except Exception as e:
                logger.debug(f"is_loaded probe failed for {entry.id}: {e}")
                continue
            if live != bool(entry.loaded):
                if live:
                    self._catalog.mark_loaded(
                        entry.id, device=entry.device or 'unknown',
                    )
                else:
                    self._catalog.mark_unloaded(entry.id)
                    self._release_vram(entry)
                changed += 1
                logger.info(
                    f"reconcile: {entry.id} catalog={entry.loaded} → live={live}"
                )
        return changed

    def get_status(self) -> dict:
        """Full system state for admin dashboard.

        Reconciles catalog flags with live loader state before returning,
        so the UI always sees reality (not a stale snapshot).  Also tags
        each entry with stale-state diagnostics (loader probe outcome,
        worker health), so the UI can render warning pills.
        """
        reconcile_changed = self.reconcile_live_state()

        cs = self._get_compute_state()
        entries = self._catalog.to_json()

        # Per-entry stale-state annotation.  Four axes of suspicion:
        #   1. loader_missing   — catalog claims a model_type with no loader
        #   2. probe_failed     — is_loaded() raised (worker likely gone)
        #   3. has_error        — entry.error is set (last load failed)
        #   4. download_missing — entry marked downloaded but path absent
        # The UI reads `stale` (truthy) + `stale_reasons` (user-facing list).
        stale_total = 0
        for e in entries:
            reasons = []
            mtype = e.get('model_type')
            loader = self._loaders.get(mtype)
            if loader is None:
                reasons.append(f"no loader for type '{mtype}'")
            else:
                try:
                    live = bool(loader.is_loaded(self._catalog.get(e['id'])))
                    if live != bool(e.get('loaded')):
                        reasons.append('catalog/loader state drift')
                except Exception as ex:
                    reasons.append(f'probe failed: {ex}')
            if e.get('error'):
                reasons.append(f"last error: {e['error']}")
            e['stale'] = bool(reasons)
            e['stale_reasons'] = reasons
            if reasons:
                stale_total += 1

        by_type = {}
        for e in entries:
            t = e.get('model_type', 'unknown')
            by_type.setdefault(t, []).append(e)

        loaded = [e for e in entries if e.get('loaded')]
        downloaded = [e for e in entries if e.get('downloaded')]

        return {
            'compute': cs,
            'total_models': len(entries),
            'loaded_count': len(loaded),
            'downloaded_count': len(downloaded),
            'stale_count': stale_total,
            'reconcile_changed': reconcile_changed,
            'models_by_type': by_type,
            'loaded_models': loaded,
            'all_models': entries,
        }


# ── Singleton ─────────────────────────────────────────────────────
_orchestrator_instance: Optional[ModelOrchestrator] = None
_orchestrator_lock = threading.Lock()


#: The loaders HARTOS owns, by model type: (module, class).  They call only
#: HARTOS code and stamp their own use on their lifecycle record
#: (voiceprint.hear, phonetic_tool.phones), so the lifecycle unloads their rows
#: through them (model_lifecycle._do_unload).  Every other loader's row still
#: goes to stop_tool: Nunba's STT loader would stop Whisper (review of
#: 5ecf725e8).
HARTOS_LOADERS = {
    'speaker': ('integrations.audio.voiceprint', 'SpeakerLoader'),
    'phonetic': ('integrations.service_tools.phonetic_tool', 'PhoneticLoader'),
    'speaker_turns': ('integrations.audio.speaker_turns', 'SpeakerTurnsLoader'),
    'bg_remove': ('integrations.vision.bg_remove', 'BgRemoveLoader'),
}


def register_hartos_loaders(orch: ModelOrchestrator) -> None:
    """Register the loaders HARTOS owns (HARTOS_LOADERS) on ``orch`` (the
    other four types are Nunba's).  Every get_orchestrator that builds the
    singleton calls this, this module's and Nunba's models/orchestrator.py, so
    the app process has them too (design 1125 H3).  An application that
    registers its own loader for one of these types later replaces it
    (register_loader keeps the last)."""
    import importlib
    for model_type, (module, name) in HARTOS_LOADERS.items():
        try:
            orch.register_loader(model_type, getattr(importlib.import_module(module), name)())
        except Exception:
            logger.warning('%s loader not registered', model_type, exc_info=True)


def get_orchestrator() -> ModelOrchestrator:
    """Get or create the global ModelOrchestrator singleton."""
    global _orchestrator_instance
    if _orchestrator_instance is None:
        with _orchestrator_lock:
            if _orchestrator_instance is None:
                _orchestrator_instance = ModelOrchestrator()
                register_hartos_loaders(_orchestrator_instance)
    return _orchestrator_instance
