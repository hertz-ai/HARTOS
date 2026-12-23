"""
VisionService — manages the MiniCPM sidecar, WebSocket frame receiver,
and periodic description loop with intelligent adaptive sampling.

Architecture:
    VisionService.start()
        +-> MiniCPM subprocess (port 9891)       [sidecar]
        +-> WebSocket server (port 5460)          [receives camera/screen frames]
        +-> Description loop (adaptive interval)  [sends frame to MiniCPM only when scene changes]
        +-> FrameStore                            [in-process, replaces Redis]
        +-> Visual trigger evaluation             [fires callbacks on description match]
"""
import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
import time
import weakref
from typing import Callable, Dict, List, Optional

import numpy as np
import requests
from core.failure_log_pace import failure_cleared, log_repeated_failure
from core.http_pool import pooled_get, pooled_post

from .frame_store import FrameStore, compute_frame_difference, decode_jpeg
from .minicpm_installer import MiniCPMInstaller
from .lightweight_backend import get_vision_backend, VisionBackend

logger = logging.getLogger('hevolve_vision')

#: Every VisionService constructed in this process.  Weak: an instance its
#: owner dropped is not kept alive here.
_LIVE = weakref.WeakSet()
_LIVE_LOCK = threading.Lock()

#: A page socket asks core.agent_tools.camera_wanted at most this often: the
#: answer is needed on every camera frame (up to 5 a second), and a need that
#: appears is acted on at the page's next "video_paused" (every 5 s) anyway.
CAMERA_WANTED_RECHECK_S = 2.0


def running_vision_services() -> List['VisionService']:
    """Every VisionService running in this process, whichever of its owners
    made it (Nunba's boot instance, hart_intelligence_entry's standalone one,
    the integrations.vision singleton).  Never constructs one."""
    with _LIVE_LOCK:
        live = list(_LIVE)
    return [vs for vs in live if vs.is_running()]


def stop_running_vision_services(why: str) -> int:
    """Stop every running VisionService, whoever owns it; how many stopped.
    The one stop for every cut: the eye button (core.ai_sensing) and the
    owner's No (admin._apply_embodied_toggle).  A service that fails to stop
    is logged and the rest still stop."""
    stopped = 0
    for vs in running_vision_services():
        try:
            vs.stop()
            stopped += 1
        except Exception:
            logger.warning("VisionService did not stop (%s)", why,
                           exc_info=True)
    return stopped


def restore_feed_answers() -> None:
    """Load the saved camera/screen answers into the capture gate
    (core.ai_sensing), before any frame can reach a store.

    The gate is process memory and started open on every boot, so after a
    restart camera frames were accepted until the owner answered again.
    Now the gate starts where the last answer left it, read by the rule the
    running process applies: every camera/screen answer, from any surface
    and signed in as anyone, sets the one node-wide gate, and the latest one
    stands (ConsentService.feed_said_no).  So it does not matter which user
    id the answer was filed under -- the admin toggle files it under the
    signed-in user, the privacy page under the JWT user, /api/agent/approval
    under HEVOLVE_OWNER_USER_ID -- and no owner has to be configured.  No
    answer on file leaves the feed open, as before; so does a database with
    no consent table yet (first boot, before init_db).  If the consent cannot
    be read, both feeds close: the last answer may have been No.  An answer
    this process already holds is kept (restore_withheld)."""
    from core import ai_sensing
    feeds = ('camera', 'screen')
    try:
        from integrations.social.models import db_session
        from integrations.social.consent_service import (
            ConsentService, consent_type_for_action)
        answers = {}
        with db_session(commit=False) as db:
            for feed in feeds:
                answers[feed] = ConsentService.feed_said_no(
                    db, consent_type_for_action(feed))
    except Exception:
        logger.warning("Feed answers could not be read: camera and screen "
                       "stay closed until the owner answers", exc_info=True)
        answers = {feed: True for feed in feeds}
    for feed, said_no in answers.items():
        if ai_sensing.restore_withheld(feed, said_no):
            logger.info("Feed %s restored from saved consent: %s",
                        feed, 'No' if said_no else 'open')


def run_screen_capture_loop(consent_ok, grab, put, yielding, sleep, stop):
    """Feed the local desktop's screen into the frame store (#701).

    The screen channel's server side has always been complete -- WS
    ingest, _description_loop (both channels), triggers, world-model
    record -- but NO producer ever existed: useCameraFrameStream.js
    carries the 'screen_start' handshake yet only captures getUserMedia
    (camera), and nothing mounts channel='screen'.  This loop is the
    missing producer, running where the screen actually lives.

    Ordering is consent -> yield -> grab: consent_ok() is the canonical
    ConsentService gate (a denied tick files the pending ask the
    UserConsent UI surfaces -- daemons ask, #698); yielding() skips the
    tick while the user is mid-chat so fresh frames never pull the
    describe backend onto the shared GPU during a turn (#687 lesson --
    an unchanged stored frame fails _should_describe's change check, so
    pausing capture pauses VLM load).  Injected callbacks, the same
    testable shape as the supervisor's poller loops.

    Failure semantics: any raising callback abandons the tick; the
    next tick starts clean.  The first failure is logged with its
    traceback, then one summary line every REPEATED_FAILURE_SUMMARY_S
    while ticks keep failing (core.failure_log_pace.log_repeated_failure);
    a tick that completes makes the next failure a first one again.
    """
    while not stop():
        try:
            if consent_ok() and not yielding():
                frame = grab()
                if frame:
                    put(frame)
            failure_cleared(('screen_capture',))
        except Exception as e:
            log_repeated_failure(logger, ('screen_capture',), e,
                                 "Screen capture failed",
                                 "the tick is skipped and the next one tries again")
        sleep()


class VisionService:
    """Orchestrates the vision pipeline: sidecar + frames + descriptions.

    Intelligent sampling: only calls MiniCPM when the scene actually changes.
    Adaptive intervals: describes more often when active, backs off when static.
    Visual triggers: delegates to TriggerManager (VISUAL_MATCH / SCREEN_MATCH).
    """

    # The port the frame socket listens on now; None before the bind, after
    # it closes, after a failed bind, and for a start that binds no socket.
    # _ws_port is the port each start asks for, not always the one it got;
    # read this one through bound_ws_port().
    _bound_ws_port: Optional[int] = None

    # Counts the starts.  A loop belongs to one start and ends when a newer
    # one exists: _running alone reads True again after a quick off and on.
    _start_no = 0

    def __init__(
        self,
        minicpm_port: int = None,
        ws_port: int = None,
        description_interval: float = 4.0,
        max_description_interval: float = 30.0,
        min_scene_change: float = 0.01,
        frame_store: Optional[FrameStore] = None,
        minicpm_model_dir: Optional[str] = None,
        config_path: Optional[str] = None,
        callback_url: Optional[str] = None,
        trigger_manager=None,
    ):
        from core.port_registry import get_port
        self._minicpm_port = int(os.environ.get('HEVOLVE_MINICPM_PORT', minicpm_port or get_port('vision')))
        self._ws_port = int(os.environ.get('VISION_WS_PORT', ws_port or get_port('websocket')))
        self._description_interval = description_interval
        # What start() goes back to before settling again (_settle_interval).
        self._configured_interval = description_interval
        self._describe_times: List[float] = []
        self._max_interval = max_description_interval
        self._min_scene_change = min_scene_change
        self.store = frame_store or FrameStore()
        self._installer = MiniCPMInstaller(
            model_dir=minicpm_model_dir or MiniCPMInstaller().model_dir
        )
        self._config = self._load_config(config_path)
        # In bundled Nunba mode, use local server for action/DB callbacks
        from core.config_cache import is_bundled, get_db_url
        if not callback_url and is_bundled():
            self._callback_url = get_db_url()
        else:
            self._callback_url = callback_url or self._config.get('database_url')
        self._trigger_manager = trigger_manager  # Optional TriggerManager

        self._minicpm_process: Optional[subprocess.Popen] = None
        self._ws_thread: Optional[threading.Thread] = None
        self._desc_thread: Optional[threading.Thread] = None
        self._running = False

        # Circuit breaker for MiniCPM health
        self._consecutive_failures = 0
        self._max_failures = 5
        self._circuit_open = False

        # Lightweight vision backend (auto-selected when MiniCPM unavailable)
        self._vision_backend: Optional[VisionBackend] = None

        # Intelligent sampling state (per-user)
        self._last_described_frame: Dict[str, np.ndarray] = {}  # user_id → numpy
        self._user_intervals: Dict[str, float] = {}  # user_id → current interval
        self._last_describe_time: Dict[str, float] = {}  # user_id → timestamp
        self._frames_skipped: int = 0
        self._frames_described: int = 0

        with _LIVE_LOCK:
            _LIVE.add(self)
        # Before this service can take a frame: the owner's saved answers.
        restore_feed_answers()

    # ─── Public API ───

    def start(self, mode: str = 'auto'):
        """Start the vision pipeline (non-blocking).

        Args:
            mode: 'full' (MiniCPM+WS+desc), 'lite' (lightweight backend+WS+desc),
                  'headless' (FrameStore only), 'auto' (detect from hardware tier).
        """
        with _LIVE_LOCK:
            if self._running:
                logger.warning("VisionService already running")
                return
            self._running = True
            self._start_no += 1
            start_no = self._start_no

        # Auto-detect mode from hardware tier
        if mode == 'auto':
            mode = self._detect_mode()

        if mode == 'headless':
            logger.info("VisionService started in headless mode (FrameStore only)")
            return

        # Settled once per start (_settle_interval): a restart may run on
        # another backend, so it measures again from the configured interval.
        # Headless describes nothing, so only a describing start resets it.
        self._describe_times = []
        self._description_interval = self._configured_interval

        if mode == 'lite':
            # Use lightweight CPU backend instead of MiniCPM sidecar
            self._vision_backend = get_vision_backend()
            if self._vision_backend.name == 'none':
                logger.warning("No vision backend available — headless mode")
                return
            if not self._vision_backend.start():
                logger.warning(f"Failed to start {self._vision_backend.name} — headless mode")
                self._vision_backend = None
                return
            logger.info(f"Vision backend: {self._vision_backend.name} "
                        f"(RAM: {self._vision_backend.ram_mb}MB)")
        else:
            # T8 / vision-unification: ONE auto-start path = get_vision_backend().
            # Earlier code branched into MiniCPMInstaller.install() here,
            # which contradicted the comment below ("MiniCPM sidecar is NOT
            # auto-started") and resulted in a parallel 4GB VRAM sidecar
            # silently winning the fallback chain over the lightweight
            # Qwen 0.8B path even on 8GB cards (witnessed 2026-04-22 in
            # gui_app.log: "Vision: using minicpm backend" while catalog
            # had selected vlm-qwen08b).
            #
            # Removed the `_installer.install()` branch entirely.  Users on
            # 12+ GB COMPUTE_HOST machines who want MiniCPM still get it via
            # the admin "Models" page (explicit load + lifecycle pinning);
            # the auto-start path is now exclusively get_vision_backend(),
            # which prefers Qwen 0.8B (the pinned dual-purpose draft +
            # captioner already running on port 8081).
            self._vision_backend = get_vision_backend()
            if self._vision_backend.name != 'none':
                if hasattr(self._vision_backend, 'start'):
                    self._vision_backend.start()
                logger.info(
                    f"Vision: using {self._vision_backend.name} backend "
                    f"(requires_gpu={self._vision_backend.requires_gpu}, "
                    f"ram_mb={self._vision_backend.ram_mb})")
            else:
                logger.warning("No vision backend available — headless mode")
                self._vision_backend = None
                self._running = False
                return

        self._ws_thread = threading.Thread(
            target=self._run_ws_server, args=(start_no, self._ws_thread),
            daemon=True, name='vision-ws',
        )
        self._ws_thread.start()

        self._desc_thread = threading.Thread(
            target=self._description_loop, args=(start_no,),
            daemon=True, name='vision-desc',
        )
        self._desc_thread.start()

        # #701: only modes with a describe backend reach here, so the
        # consent ask is never filed for frames nothing could describe.
        self._start_screen_capture()

        backend_name = self._vision_backend.name if self._vision_backend else 'none'
        logger.info(f"VisionService started (backend={backend_name}, adaptive sampling)")

        # Sync with orchestrator catalog so it knows VLM is loaded.
        # Device label was inverted pre-2026-04-22: `device = 'cpu' if
        # self._vision_backend else 'gpu'` — when the MiniCPMBackend
        # wrapper IS the live backend (a GPU sidecar) we logged 'cpu',
        # and when no backend was set we logged 'gpu' (impossible: there
        # is no live model to be on a GPU).  Drive device off the
        # backend's own `requires_gpu` flag instead.
        try:
            from integrations.service_tools.model_orchestrator import get_orchestrator
            from integrations.vision.lightweight_backend import Qwen08BBackend
            if isinstance(self._vision_backend, Qwen08BBackend):
                # The 0.8B runs in its llama-server, on the GPU wherever CUDA is (-ngl 99),
                # not in this process: requires_gpu (False) said 'cpu' over orch.load's 'gpu'
                # and hid the row from the face's yield (design face_pauses_captions_on_8gb,
                # review rv_facecap item 1).  The write stays: it is also what announces
                # "I can see" to the page (capability_update).
                from integrations.service_tools.vram_manager import vram_manager
                device = ('gpu' if vram_manager.detect_gpu().get('cuda_available')
                          else 'cpu')
                model_name_for_catalog = self._vision_backend.name
            elif self._vision_backend is not None:
                device = 'gpu' if self._vision_backend.requires_gpu else 'cpu'
                model_name_for_catalog = self._vision_backend.name
            else:
                device = 'none'
                model_name_for_catalog = 'none'
            get_orchestrator().notify_loaded(
                'vlm', model_name_for_catalog, device=device,
            )
        except Exception:
            logger.warning("The model catalog could not be told that the vision "
                           "model loaded; vision runs without the catalog "
                           "knowing", exc_info=True)

    def _start_screen_capture(self, interval: Optional[float] = None):
        """#701: the desktop's own screen is the missing producer for
        the screen channel (see run_screen_capture_loop).  Idempotent,
        one thread per service lifetime; exits with self._running like
        the description loop."""
        existing = getattr(self, '_screen_capture_thread', None)
        if existing is not None and existing.is_alive():
            return
        # Central with no screen has nothing to capture or to ask for
        # (2026-10-21: its loop asked the owner every 10 seconds).
        from integrations.social.consent_service import central_lacks
        if central_lacks('screen_capture'):
            logger.info("Screen capture idle: central has no screen")
            return
        from integrations.agent_engine.capability_setup import setup_owner
        if not setup_owner():
            logger.info("Screen capture idle: no HEVOLVE_OWNER_USER_ID "
                        "identity to consent-ask or file frames under")
            return
        if interval is None:
            interval = float(os.environ.get(
                'HEVOLVE_SCREEN_CAPTURE_SECONDS', '10'))
        state = {'capture': None, 'owner': None}

        def _consent_ok() -> bool:
            # The owner's No, or the eye button's cut, first: in memory, set
            # on the answering thread, so no screenshot is taken after it
            # even before the stored row is read or the service stopped.
            from core.ai_sensing import allowed
            if not allowed('screen'):
                state['owner'] = None
                return False
            # The owner is read EVERY tick, not captured at thread start:
            # Nunba keeps HEVOLVE_OWNER_USER_ID in step with sign-in and
            # sign-out, and a captured value kept asking the boot-time guest
            # (no subscriber) after the real user signed in.  The owner who
            # consents this tick is the one its frame is filed under.
            from integrations.agent_engine.capability_setup import setup_owner
            owner = setup_owner()
            state['owner'] = owner
            if not owner:
                return False
            from integrations.social.models import db_session
            from integrations.social.consent_service import ConsentService
            with db_session(commit=True) as db:
                # A denied check files the ask; request_consent dedupes, so
                # exactly one ask reaches the UI.
                return ConsentService.check_or_request(
                    db, owner, 'screen_capture')

        def _put(jpeg):
            owner = state['owner']
            if owner:
                self.store.put_screen_frame(owner, jpeg, source='desktop-capture')

        def _grab():
            if state['capture'] is None:
                from integrations.remote_desktop.frame_capture import (
                    FrameCapture,
                )
                state['capture'] = FrameCapture()
            return state['capture'].capture_frame()

        def _yielding() -> bool:
            from integrations.agent_engine.dispatch import (
                should_yield_to_user,
            )
            return should_yield_to_user()

        def _run():
            run_screen_capture_loop(
                _consent_ok, _grab, _put,
                _yielding,
                sleep=lambda: time.sleep(interval),
                stop=lambda: not self._running)

        t = threading.Thread(target=_run, daemon=True,
                             name='vision-screen-capture')
        self._screen_capture_thread = t
        t.start()

    def _detect_mode(self) -> str:
        """Detect vision mode from hardware tier."""
        try:
            from security.system_requirements import get_capabilities
            caps = get_capabilities()
            tier = getattr(caps, 'tier_name', '').lower()
            if tier == 'embedded':
                return 'headless'
            elif tier in ('observer', 'lite'):
                return 'lite'
            else:
                return 'full'
        except Exception:
            logger.warning("The hardware tier could not be read; vision starts "
                           "in full mode", exc_info=True)
            return 'full'

    def _cleanup_subprocess(self):
        """atexit handler — ensures MiniCPM subprocess is killed on exit."""
        if self._minicpm_process and self._minicpm_process.poll() is None:
            try:
                self._minicpm_process.terminate()
                self._minicpm_process.wait(timeout=3)
            except Exception:
                try:
                    self._minicpm_process.kill()
                except Exception:
                    pass

    def stop(self):
        """Stop all vision components."""
        self._running = False
        if self._minicpm_process:
            self._minicpm_process.terminate()
            try:
                self._minicpm_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._minicpm_process.kill()
            self._minicpm_process = None
            logger.info("MiniCPM sidecar stopped")
        if self._vision_backend is not None:
            self._vision_backend.stop()
            logger.info(f"Vision backend {self._vision_backend.name} stopped")
            self._vision_backend = None

        # Sync with orchestrator catalog
        try:
            from integrations.service_tools.model_orchestrator import get_orchestrator
            get_orchestrator().notify_unloaded('vlm', 'MiniCPM-V-2')
        except Exception:
            logger.warning("The model catalog could not be told that the vision "
                           "model stopped; the catalog is not updated",
                           exc_info=True)
        logger.info(
            f"VisionService stopped (described={self._frames_described}, "
            f"skipped={self._frames_skipped})"
        )

    def get_frame(self, user_id: str) -> Optional[bytes]:
        """Get latest camera frame for a user."""
        return self.store.get_frame(user_id)

    def get_description(self, user_id: str) -> Optional[str]:
        """Get latest camera scene description for a user."""
        return self.store.get_description(user_id)

    def get_screen_description(self, user_id: str) -> Optional[str]:
        """Get latest screen description for a user."""
        return self.store.get_screen_description(user_id)

    def describe_screen_frame(self, user_id: str, frame_bytes: bytes) -> Optional[str]:
        """Describe a screen capture frame via MiniCPM and store the result.

        Uses intelligent sampling: skips if screen hasn't changed.
        """
        if self._circuit_open or not self._running:
            return None

        # Intelligent sampling: check if screen changed
        if not self._should_describe(user_id, frame_bytes, channel='screen'):
            self._frames_skipped += 1
            return None

        self.store.put_screen_frame(user_id, frame_bytes)

        desc = self._describe_frame(
            user_id, frame_bytes,
            prompt='describe what is on the computer screen in 20 words'
        )
        if desc:
            self.store.put_screen_description(user_id, desc)
            self._post_description_to_db(
                user_id, desc, label='Screen Context',
                zeroshot_label='Screen Reasoning'
            )
            self._record_to_world_model(user_id, desc, 'screen', frame_bytes)
            self._evaluate_visual_triggers(user_id, desc, 'screen')
            self._frames_described += 1
        return desc

    def ask_frame(self, frame_bytes: bytes, prompt: str) -> Optional[str]:
        """One question about one frame, put to the vision model this service
        runs: its backend's rate_frame (temperature 0, thinking off, a short
        answer; it never starts a model server, so a model that is not up
        answers None).  The answer as the model wrote it, or None when no
        backend runs here or it gave none.

        For a caller's own question about a frame it already holds (owner
        11-24: ask the vision service "a different question"; C11, identity
        design 12-03: the first voice bound by sight).  Nothing is captioned,
        stored, posted, sent to the visual triggers or kept as anyone's turn,
        and the frame is not kept.  Never raises."""
        backend = self._vision_backend
        if backend is None:
            return None
        try:
            answer = backend.rate_frame(frame_bytes, prompt)
        except Exception:
            logger.warning('A question about one frame was not answered', exc_info=True)
            return None
        logger.info('Vision: one frame asked of %s: %s', getattr(backend, 'name', backend),
                    'answered' if answer else 'no answer')
        return answer

    def register_visual_trigger(
        self,
        channel: str,
        callback: Callable[[Dict], None],
        conditions: Optional[List] = None,
        keywords: Optional[List[str]] = None,
        pattern: Optional[str] = None,
        cooldown_seconds: int = 0,
        name: Optional[str] = None,
        user_filter: Optional[List[str]] = None,
    ):
        """Register a trigger that fires when a description matches conditions.

        Delegates to TriggerManager (VISUAL_MATCH / SCREEN_MATCH types).

        Args:
            channel: 'camera' or 'screen'
            callback: fn({'user_id': str, 'description': str, 'channel': str})
            conditions: list of TriggerCondition objects (optional)
            keywords: list of keywords to match in description (optional)
            pattern: regex pattern to match description (optional)
            cooldown_seconds: minimum seconds between fires
            name: optional trigger name
            user_filter: fire only on descriptions of these user ids (str);
                None fires on every person's
        """
        if self._trigger_manager is None:
            from integrations.channels.automation.triggers import TriggerManager
            self._trigger_manager = TriggerManager()

        from integrations.channels.automation.triggers import TriggerType
        trigger_type = TriggerType.VISUAL_MATCH if channel == 'camera' else TriggerType.SCREEN_MATCH
        self._trigger_manager.register(
            trigger_type=trigger_type,
            callback=callback,
            name=name,
            conditions=conditions,
            keywords=keywords,
            pattern=pattern,
            user_filter=user_filter,
            cooldown_seconds=cooldown_seconds,
        )

    def unregister_visual_trigger(self, name: str) -> int:
        """Remove the visual triggers registered under ``name`` (as
        register_visual_trigger named them); returns how many."""
        if self._trigger_manager is None:
            return 0
        gone = 0
        for trigger in self._trigger_manager.list_triggers():
            if trigger.name == name and self._trigger_manager.unregister(trigger.id):
                gone += 1
        return gone

    def is_running(self) -> bool:
        """True when the service has been started and hasn't stopped.

        Exposed so callers (admin toggles, agent tools, approval handlers)
        can check state without reaching into `_running` directly — keeps
        the flag private to the class and gives tests a single mock target.
        """
        return bool(self._running)

    def _serves(self, start_no: int) -> bool:
        """True while the start this loop belongs to is the one running."""
        return self._running and start_no == self._start_no

    def bound_ws_port(self) -> Optional[int]:
        """The port the frame socket listens on now, or None while it does
        not listen (before the bind, after close, a failed bind, a start
        that binds no socket).  get_status()['ws_port'] is never None (the
        port the next start asks for while no socket listens), and
        get_status() also probes the MiniCPM sidecar
        when no vision backend is set.  This reads a field and asks nothing.
        For a page that must dial the socket this service actually opened
        (F-D6-8), the shape of whisper_tool's get_stt_stream_port."""
        return self._bound_ws_port

    def get_status(self) -> Dict:
        """Return service status for health dashboards."""
        backend_name = self._vision_backend.name if self._vision_backend else 'minicpm'
        minicpm_alive = (self._check_minicpm_health()
                         if self._vision_backend is None else False)
        return {
            'running': self._running,
            'backend': backend_name,
            'minicpm_alive': minicpm_alive,
            'minicpm_port': self._minicpm_port,
            'ws_port': self._bound_ws_port or self._ws_port,
            'circuit_open': self._circuit_open,
            'consecutive_failures': self._consecutive_failures,
            'frames_described': self._frames_described,
            'frames_skipped': self._frames_skipped,
            'visual_triggers': self._trigger_manager.get_stats()['total_triggers'] if self._trigger_manager else 0,
            'installer': self._installer.get_status(),
            'store': self.store.stats(),
        }

    # ─── Intelligent Sampling ───

    def _should_describe(
        self, user_id: str, frame_bytes: bytes, channel: str = 'camera'
    ) -> bool:
        """Decide whether this frame needs a new MiniCPM description.

        Returns True if scene changed significantly since last description.
        Also manages per-user adaptive intervals.
        """
        key = f"{user_id}:{channel}"
        current = decode_jpeg(frame_bytes)
        if current is None:
            return False

        last = self._last_described_frame.get(key)
        if last is None:
            # First frame for this user/channel — always describe
            self._last_described_frame[key] = current
            self._user_intervals[key] = self._description_interval
            return True

        # Check if enough time has passed (per-user adaptive interval)
        now = time.time()
        last_time = self._last_describe_time.get(key, 0)
        interval = self._user_intervals.get(key, self._description_interval)
        if now - last_time < interval:
            return False

        # Compute frame difference
        diff = compute_frame_difference(last, current)

        if diff > self._min_scene_change:
            # Scene changed — describe and reset interval to fast
            self._last_described_frame[key] = current
            self._user_intervals[key] = self._description_interval
            self._last_describe_time[key] = now
            return True
        else:
            # Static: nothing to describe, and the next look comes after the
            # SAME interval (owner 2026-11-10: sampling is deterministic for
            # a machine; the x1.5 back-off to max_description_interval made
            # "how soon is a change described" anything from 4 s to 30 s).
            # Skipping costs a decode and a difference, never a describe.
            self._user_intervals[key] = interval
            self._last_describe_time[key] = now
            return False

    #: The interval is settled once per start from this many describe times
    #: (the first is the model loading; the middle one is the machine).
    _SETTLE_AFTER = 5
    #: A describe must fit this many times into the interval.
    _SETTLE_FACTOR = 4.0

    def _settle_interval(self, describe_seconds: float) -> None:
        """Fix the description interval for this machine: after the first
        _SETTLE_AFTER describes, the interval is the larger of the configured
        one and _SETTLE_FACTOR times the middle describe time, and it stays
        there (owner 2026-11-10: the hardware does not change between
        seconds, so the sampling rate must not either).  A fast backend keeps
        the configured interval; a slow one gets a longer, fixed one, never
        past max_description_interval (review of a7d79664d: a 10 s describe
        settled at 42 s, over the 30 s the constructor promises).  Only
        describes that produced a caption are counted (the caller's rule)."""
        times = self._describe_times
        if len(times) >= self._SETTLE_AFTER:
            return
        times.append(describe_seconds)
        if len(times) < self._SETTLE_AFTER:
            return
        middle = sorted(times)[len(times) // 2]
        settled = min(self._max_interval,
                      max(self._description_interval, self._SETTLE_FACTOR * middle))
        if settled != self._description_interval:
            logger.info(
                f"Description interval settled at {settled:.1f} s "
                f"(describe takes {middle:.2f} s on this machine)")
        self._description_interval = settled
        for key in list(self._user_intervals):
            self._user_intervals[key] = settled

    # ─── Visual Triggers ───

    def _evaluate_visual_triggers(
        self, user_id: str, description: str, channel: str
    ):
        """Evaluate registered triggers against a new description.

        Delegates to TriggerManager — zero extra compute, piggybacks on
        descriptions already produced by MiniCPM.
        """
        if self._trigger_manager is None:
            return

        from integrations.channels.automation.triggers import TriggerType
        trigger_type = TriggerType.VISUAL_MATCH if channel == 'camera' else TriggerType.SCREEN_MATCH
        event_data = {
            'user_id': user_id,
            'description': description,
            'channel': channel,
            'timestamp': time.time(),
        }
        try:
            self._trigger_manager.evaluate(trigger_type, event_data)
        except Exception as e:
            logger.debug(f"Visual trigger evaluation error: {e}")

    # ─── Sidecar Management ───

    def _start_minicpm(self):
        """Launch the MiniCPM server as a subprocess."""
        model_dir = self._installer.get_model_dir()
        if not model_dir:
            logger.error("MiniCPM not installed — cannot start sidecar")
            return

        # In frozen builds (cx_Freeze), sys.executable is Nunba.exe — using it
        # with -m would launch a full GUI instance instead of the module.
        # Use the bundled python interpreter from python-embed/ instead.
        python_exe = sys.executable
        if getattr(sys, 'frozen', False):
            app_dir = os.path.dirname(sys.executable)
            embed_python = os.path.join(app_dir, 'python-embed', 'python.exe')
            if os.path.isfile(embed_python):
                python_exe = embed_python
            else:
                logger.warning("python-embed/python.exe not found — minicpm sidecar may not start correctly")

        cmd = [
            python_exe, '-m', 'integrations.vision.minicpm_server',
            '--model_dir', model_dir,
            '--port', str(self._minicpm_port),
        ]
        logger.info(f"Starting MiniCPM sidecar: {' '.join(cmd)}")

        _popen_kw = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if sys.platform == 'win32':
            _popen_kw['creationflags'] = subprocess.CREATE_NO_WINDOW
        self._minicpm_process = subprocess.Popen(cmd, **_popen_kw)
        # Die with this process (core.child_lifecycle).
        from core.child_lifecycle import bind_to_parent
        bind_to_parent(self._minicpm_process)
        self._wait_for_minicpm(timeout=120)

    def _wait_for_minicpm(self, timeout: float = 120):
        """Poll MiniCPM health endpoint until ready."""
        start = time.time()
        while time.time() - start < timeout and self._running:
            if self._check_minicpm_health():
                logger.info("MiniCPM sidecar is healthy")
                return True
            time.sleep(2)
        logger.error(f"MiniCPM sidecar not healthy after {timeout}s")
        return False

    def _check_minicpm_health(self) -> bool:
        """Check if MiniCPM sidecar is responding."""
        try:
            r = pooled_get(
                f'http://localhost:{self._minicpm_port}/status', timeout=3,
            )
            if r.status_code == 200:
                self._consecutive_failures = 0
                self._circuit_open = False
                return True
        except requests.RequestException as e:
            logger.debug('The MiniCPM sidecar on port %s did not answer: %s',
                         self._minicpm_port, e)
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._max_failures:
            self._circuit_open = True
        return False

    # ─── WebSocket Frame Receiver ───

    def _run_ws_server(self, start_no: Optional[int] = None,
                       before: Optional[threading.Thread] = None):
        """Run async WebSocket server in a new event loop.  ``before`` is the
        socket thread of the start before this one: it lets go of the port
        first, or this socket would move to another port for no reason.  One
        that does not end in time is left, and a free port is taken."""
        if before is not None:
            before.join(10)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._ws_serve(start_no))
        except Exception as e:
            logger.error(f"WebSocket server error: {e}")
        finally:
            loop.close()

    async def _ws_serve(self, start_no: Optional[int] = None):
        """Start WebSocket server and handle connections.

        Stage-C (Symptom #6, 2026-04-16) note on the WAMP rule:
        house-rule 6 mandates "ALL real-time push uses Crossbar WAMP".
        That rule applies to push-semantics messaging — chat replies,
        consent events, agent state, notifications. The consent event
        for camera / screen is now WAMP (see hart_intelligence_entry.
        agent_approval). Binary JPEG frame ingress at 5 FPS × ~11KB
        (~55 KB/s peak) is well under the 10 MB/s bandwidth ceiling,
        but Crossbar's HTTP-WAMP publish bridge does not natively
        chunk binary payloads and would require base64-encoding every
        frame + a subscriber that decodes — net loss in both latency
        and bytes-over-the-wire. Raw WebSocket on the same host is a
        local-loopback bulk-data channel (analogous to a Flask file
        upload), not a push-notification channel. Keeping it raw is
        the intended separation of concerns.

        Trade-off documented in commit message of the WAMP consent
        publish. If a future requirement forces consolidation, the
        switchpoint is websocket.serve -> crossbar_pub_async with
        chunking on the subscriber; no other code needs to change.
        """
        try:
            import websockets
        except ImportError:
            logger.error("websockets not installed — frame receiver disabled")
            return

        if start_no is None:
            start_no = self._start_no
        if not self._serves(start_no):
            return
        # Loopback on a desktop, whose SPA is the only frame source; see
        # core.port_registry.bind_host for the rule and its overrides.
        from core.port_registry import bind_host
        try:
            server = await websockets.serve(self._ws_handler, bind_host(), self._ws_port)
        except OSError as e:
            if not self._ws_port:
                raise
            # A taken port is not the end of the camera (owner 2026-12-23:
            # "the main way shd ideally not fail ever"): any free port
            # serves the page, which dials the one bound_ws_port() names.
            logger.warning(f"Frame socket port {self._ws_port} would not bind "
                           f"({e}); taking a free one")
            server = await websockets.serve(self._ws_handler, bind_host(), 0)
        # Read actual bound port (important when ws_port=0 for dynamic allocation)
        actual_port = None
        if server.sockets:
            actual_port = server.sockets[0].getsockname()[1]
            # A configured port stays: the next start asks for it again.
            if not self._ws_port:
                self._ws_port = actual_port
            self._bound_ws_port = actual_port
        logger.info("WebSocket frame receiver on port "
                    f"{self._bound_ws_port or self._ws_port}")
        try:
            while self._serves(start_no):
                await asyncio.sleep(1)
        finally:
            if self._bound_ws_port == actual_port:  # not a newer socket's
                self._bound_ws_port = None
            server.close()
            await server.wait_closed()

    async def _ws_handler(self, websocket, path=None):
        """Handle a single WebSocket connection (one per user).

        Protocol:
            1. Client sends user_id (any non-empty string — the SPA
               clients all use UUIDs, not numeric IDs)
            2. Client sends "video_start" (camera, default) or "screen_start"
            3. Client sends binary JPEG frames
            4. Client sends "video_stop" to end
            A page whose camera the person holds open (Video Mode) sends
            "video_hold", before its user_id so it is never paused first.

        The camera is used only while it is needed.  The client is told
        "video_pause" once and the page frees this desktop's camera for
        other apps (a Zoom call), while:
          - the person's phone streams its camera here
            (FrameStore.phone_camera_live): one camera per person, so the
            frames do not take turns in the captions (owner 2026-11-13);
          - the person does not hold it open and no agent needs it
            (core.agent_tools
            .camera_wanted: a visual task due or running, a visual turn or a
            camera-tool call, a live visual watcher).  Owner 2026-11-21: "if
            none of the agents background or foreground agent needs it then
            it can be stopped and started by the agent which needs captions
            or vision or always on".
        It is decided at the session start (the user id), before the first
        frame, and again on frames.  A frame that arrives means the camera is
        on, so it is kept for the captions (owner 2026-12-22: "as long as the
        light blinks it shd caption"); only the phone's own frames displace
        it.  A paused client sends "video_paused"
        every few seconds and is told "video_resume" once neither holds.
        While paused it is noted in the store (FrameStore.note_paused_page)
        at the pause, on each frame sent while paused and on each
        "video_paused": with no frames stored, that note is how a step's camera tool still finds
        the person's camera (FrameStore.camera_feed_live, #402).
        """
        import cv2

        _CONTROL_MESSAGES = {'screen_start', 'video_start', 'video_stop',
                             'video_paused', 'video_hold'}

        user_id = None
        channel = 'camera'  # default channel
        paused = False      # this client was told to free its camera
        held = False        # the person holds this camera open (Video Mode)
        wanted = False      # camera_wanted's last answer for user_id
        asked_at = None     # monotonic time it was asked

        def camera_not_used():
            nonlocal wanted, asked_at
            if self.store.phone_camera_live(user_id):
                return True
            if held:
                return False
            now = time.monotonic()
            if asked_at is None or now - asked_at >= CAMERA_WANTED_RECHECK_S:
                from core.agent_tools import camera_wanted
                try:
                    wanted = camera_wanted(user_id)
                    failure_cleared(('camera_wanted', user_id))
                except Exception as e:
                    # Toward "wanted", the camera's behaviour before this
                    # rule: raised out of here, it ended the page's socket
                    # with no word (review of 1fef56008).  The traceback is
                    # logged at the first failure, then one summary line
                    # every REPEATED_FAILURE_SUMMARY_S for the person,
                    # until an ask succeeds: one line at each failed ask was
                    # still about 1,800 lines an hour per socket (review of
                    # 2f0c28a14).
                    log_repeated_failure(
                        logger, ('camera_wanted', user_id), e,
                        "camera_wanted failed",
                        f"the camera of user {user_id} is kept as wanted")
                    wanted = True
                asked_at = now
            return not wanted

        try:
            async for message in websocket:
                if isinstance(message, bytes):
                    if user_id and channel == 'camera':
                        if camera_not_used():
                            # The page is about to send no more, so the store
                            # is told it is there: the camera tool is how an
                            # agent wakes it (FrameStore.camera_feed_live).
                            self.store.note_paused_page(user_id)
                            if not paused:
                                paused = True
                                logger.info(
                                    f"Camera of user {user_id} not used (phone "
                                    f"or no agent): this client frees it")
                                await websocket.send('video_pause')
                            if self.store.phone_camera_live(user_id):
                                continue
                        elif paused:
                            paused = False
                            await websocket.send('video_resume')
                    frame = cv2.imdecode(
                        np.frombuffer(message, np.uint8), cv2.IMREAD_COLOR,
                    )
                    if frame is not None and user_id:
                        # Kept as sent, as POST /api/vision/frame keeps it.
                        # Denoising here took about a second a frame on the
                        # socket's event loop, so frames queued up and the
                        # captions fell behind the camera.
                        jpeg_bytes = bytes(message)
                        # Who sent it: this socket, by the peer's address.
                        sender = 'ws:%s' % (
                            ':'.join(str(p) for p in (
                                getattr(websocket, 'remote_address', None) or ())[:2])
                            or 'unknown')
                        if channel == 'screen':
                            self.store.put_screen_frame(user_id, jpeg_bytes, source=sender)
                        else:
                            self.store.put_frame(user_id, jpeg_bytes, source=sender)
                elif isinstance(message, str):
                    # First string message is always the user_id, whatever
                    # its format — SPA clients (Demopage.js,
                    # useCameraFrameStream.js, AgentOverlay.jsx) send UUIDs,
                    # which `.isdigit()` used to reject outright, silently
                    # leaving user_id=None for the rest of the session and
                    # dropping every frame at the `and user_id` check above.
                    if user_id is None and message not in _CONTROL_MESSAGES:
                        user_id = message
                        logger.info(f"Frame session started for user {user_id}")
                        # Before the first frame, so a camera nobody uses
                        # is freed as the page opens it, not a frame later.
                        if camera_not_used():
                            paused = True
                            self.store.note_paused_page(user_id)
                            logger.info(
                                f"Camera of user {user_id} not used (phone or "
                                f"no agent): this client frees it")
                            await websocket.send('video_pause')
                    elif message == 'screen_start':
                        channel = 'screen'
                        logger.info(f"User {user_id} switched to screen channel")
                        if paused:
                            # The camera's rule does not govern the screen.
                            paused = False
                            await websocket.send('video_resume')
                    elif message == 'video_start':
                        channel = 'camera'
                    elif message == 'video_hold':
                        held = True
                        if paused and not camera_not_used():
                            paused = False
                            await websocket.send('video_resume')
                    elif message == 'video_paused':
                        if user_id:
                            self.store.note_paused_page(user_id)
                        if user_id and not camera_not_used():
                            paused = False
                            logger.info(
                                f"Camera of user {user_id} needed: this "
                                f"client takes its camera back")
                            await websocket.send('video_resume')
                    elif message == 'video_stop':
                        break
        except Exception as e:
            logger.debug(f"WebSocket session ended: {e}")
        finally:
            if user_id:
                logger.info(f"Frame session ended for user {user_id} ({channel})")

    # ─── Description Loop ───

    def _description_loop(self, start_no: Optional[int] = None):
        """Periodically describe frames via MiniCPM with intelligent sampling.

        Only calls MiniCPM when frame difference exceeds threshold.
        Backs off interval for static scenes (4s → 8s → ... → 30s cap).
        Evaluates visual triggers after each new description.
        Processes both camera and screen channels.
        """
        if start_no is None:
            start_no = self._start_no
        while self._serves(start_no):
            if self._circuit_open:
                time.sleep(self._description_interval * 2)
                self._check_minicpm_health()
                continue

            try:
                users = self.store.active_users()
                if not users:
                    logger.debug("Description loop: no active users")
                for user_id in users:
                    if not self._serves(start_no):
                        return

                    # Camera channel.  The frame and who sent it are read
                    # together: read after the describe, the sender was
                    # whoever had sent a frame since (review of a7d79664d).
                    got = self.store.latest(user_id, 'camera')
                    frame_bytes, cam_sender = got if got else (None, None)
                    logger.info(
                        f"Description loop tick: user={user_id} "
                        f"cam_frame={'yes' if frame_bytes else 'no'} "
                        f"described={self._frames_described} "
                        f"skipped={self._frames_skipped}"
                    )
                    if frame_bytes:
                        if self._should_describe(user_id, frame_bytes, 'camera'):
                            _t0 = time.monotonic()
                            desc = self._describe_frame(user_id, frame_bytes)
                            _elapsed_ms = int((time.monotonic() - _t0) * 1000)
                            if desc:
                                # Only a describe that captioned says how
                                # long this machine takes; a timeout does not.
                                self._settle_interval(_elapsed_ms / 1000.0)
                            logger.info(
                                f"Camera describe: {len(frame_bytes)}B → "
                                f"{len(desc or '')} chars in {_elapsed_ms} ms"
                            )
                            if desc:
                                # Kept the one way a turn's caption is kept;
                                # the world model and the triggers stay here,
                                # for a changed scene only.
                                self.record_camera_caption(user_id, desc, sender=cam_sender)
                                self._record_to_world_model(user_id, desc, 'camera', frame_bytes)
                                self._evaluate_visual_triggers(
                                    user_id, desc, 'camera'
                                )
                                self._frames_described += 1
                        else:
                            self._frames_skipped += 1

                    # Screen channel (frame and sender read together, as above)
                    got = self.store.latest(user_id, 'screen')
                    screen_bytes, screen_sender = got if got else (None, None)
                    if screen_bytes:
                        if self._should_describe(user_id, screen_bytes, 'screen'):
                            desc = self._describe_frame(
                                user_id, screen_bytes,
                                prompt='describe what is on the computer screen in 20 words',
                            )
                            if desc:
                                self.store.put_screen_description(user_id, desc)
                                self._post_description_to_db(
                                    user_id, desc,
                                    label='Screen Context',
                                    zeroshot_label='Screen Reasoning',
                                    source=self._caption_source('screen', screen_sender),
                                )
                                self._record_to_world_model(user_id, desc, 'screen', screen_bytes)
                                self._save_to_memory_graph(user_id, desc, 'screen')
                                self._emit_perception_event(user_id, desc, 'screen')
                                self._evaluate_visual_triggers(
                                    user_id, desc, 'screen'
                                )
                                self._frames_described += 1
                        else:
                            self._frames_skipped += 1
            except Exception as e:
                logger.warning(
                    f"Description loop error: {e}", exc_info=True
                )

            # Check if vision backend should unload (no frames for IDLE_TIMEOUT_S)
            if self._vision_backend and hasattr(self._vision_backend, 'check_idle'):
                self._vision_backend.check_idle()

            # Sleep the minimum user interval (so we check the fastest user on time)
            min_interval = self._description_interval
            if self._user_intervals:
                min_interval = min(
                    min_interval,
                    min(self._user_intervals.values())
                )
            time.sleep(min_interval)

    def _describe_frame(
        self, user_id: str, frame_bytes: bytes,
        # The camera wording names no person.  Measured 2026-11-29 on the
        # caption model the app runs: asked what "the user" is doing, it
        # put a person into 12 of 26 pictures that show nobody, and gave 5
        # of 9 portraits a "taking a selfie" nobody was doing; asked what it
        # sees, it invented nobody and still named the person in all 9.
        prompt: str = 'describe what you see in 20 words',
    ) -> Optional[str]:
        """Describe a frame using the active backend (MiniCPM or lightweight)."""
        if self._circuit_open:
            return None

        # Use lightweight backend if available
        if self._vision_backend is not None:
            try:
                return self._vision_backend.describe(frame_bytes, prompt)
            except Exception as e:
                logger.warning(f"Lightweight backend error: {e}", exc_info=True)
                return None

        # MiniCPM sidecar path
        try:
            r = pooled_post(
                f'http://localhost:{self._minicpm_port}/describe',
                data=frame_bytes,
                params={'prompt': prompt},
                headers={'Content-Type': 'application/octet-stream'},
                timeout=10,
            )
            if r.status_code == 200:
                return r.json().get('result')
        except requests.RequestException as e:
            logger.debug('The MiniCPM sidecar on port %s did not describe the '
                         'frame: %s', self._minicpm_port, e)
            self._consecutive_failures += 1
            if self._consecutive_failures >= self._max_failures:
                self._circuit_open = True
        return None

    def _post_description_to_db(
        self, user_id: str, description: str,
        label: str = 'Visual Context',
        zeroshot_label: str = 'Video Reasoning',
        source: Optional[str] = None,
    ):
        """POST description to main server DB (/create_action pattern).
        ``source`` (see _caption_source) rides as one extra field: a server
        that does not keep it ignores it."""
        if not self._callback_url:
            return
        row = {
            'user_id': user_id,
            'conv_id': '0',
            'action': description[:100],
            'zeroshot_label': zeroshot_label,
            'gpt3_label': label,
        }
        if source:
            row['source'] = source
        try:
            pooled_post(
                f'{self._callback_url}/create_action', json=row, timeout=5,
            )
            failure_cleared(('caption_post',))
        except requests.RequestException as e:
            log_repeated_failure(logger, ('caption_post',), e,
                                 "Posting the caption row to the database failed",
                                 "the row is not saved")

    @staticmethod
    def _caption_source(channel: str, sent_by: Optional[str]) -> str:
        """Where a caption's frame came from: '<channel>|<who sent it>', e.g.
        'camera|ws:127.0.0.1:61167' or 'screen|desktop-capture'.  Kept on the
        caption row so a reader can tell a child's camera from a screen grab
        or from a frame filed by something else (owner 2026-11-10).
        ``sent_by`` is the sender the store returned WITH the frame
        (FrameStore.latest)."""
        return f"{channel}|{sent_by if isinstance(sent_by, str) and sent_by else FrameStore.UNSTATED}"

    # ─── World Model Integration ───

    def _record_to_world_model(self, user_id: str, description: str,
                                channel: str = 'camera',
                                frame_bytes: bytes = None):
        """Feed scene descriptions AND raw frames to world model for learning.

        Two data paths to HevolveAI:
        1. Text description -> record_interaction() (language learning)
        2. Raw frame bytes -> submit_sensor_frame() (visual prediction learning)
        Both are needed: text for semantic understanding, frames for
        autoregressive visual prediction error (predict next frame -> compare).
        """
        try:
            from integrations.agent_engine.world_model_bridge import get_world_model_bridge
            bridge = get_world_model_bridge()
            model_id = self._vision_backend.name if self._vision_backend else 'minicpm-v2'

            # 1. Text description (existing path).  The prompt is the app's
            # own words, so it is never taken in as the person's utterance
            # (F-cam 12-03; the caption is still recorded).
            bridge.record_interaction(
                user_id=user_id, prompt_id=f'vision_{channel}',
                prompt=f'[{channel}] describe what you see',
                response=description, model_id=model_id,
                ingest_user_utterance=False)

            # 2. Raw frame for visual encoding + autoregressive learning
            # Only when frame bytes available and scene changed (caller already filtered)
            if frame_bytes is not None:
                # Submit async to avoid blocking description loop
                self._flush_executor_submit(
                    bridge.submit_sensor_frame,
                    user_id, frame_bytes, channel,
                    1.0 if channel == 'camera' else 0.0,
                )
            failure_cleared(('world_model_record',))
        except Exception as e:
            log_repeated_failure(logger, ('world_model_record',), e,
                                 "Recording the caption with the world model failed",
                                 "neither the caption nor its frame reaches the world model")

    # What a failed hand-off says, by caller: (failure key, what failed, what
    # is lost).  The frame forward is the default; record_camera_caption
    # passes its own.
    _FRAME_FORWARD_FAILURE = (('frame_forward',),
                              "Handing the frame to the world model failed",
                              "the frame is not sent")
    _CAMERA_CAPTION_FAILURE = (('camera_caption_keep',),
                               "Handing the camera caption to the background thread failed",
                               "its row, memory entry and perception event are not written")

    def _flush_executor_submit(self, fn, *args, failure=_FRAME_FORWARD_FAILURE):
        """Submit work to a background thread (reuse VisionService's thread pool).
        Two callers: _record_to_world_model hands the world model a frame, and
        record_camera_caption writes a caption's row, memory entry and event.
        ``failure`` is what a failed hand-off logs (see the two constants)."""
        key, what, lost = failure
        try:
            import concurrent.futures
            if not hasattr(self, '_frame_forward_executor'):
                self._frame_forward_executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix='frame_fwd')
            self._frame_forward_executor.submit(fn, *args)
            failure_cleared(key)
        except Exception as e:
            log_repeated_failure(logger, key, e, what, lost)

    def record_camera_caption(self, user_id: str, text: str, *,
                              sender: Optional[str] = None) -> None:
        """The one place a camera caption is kept, whoever made it: the
        description loop, or a camera-live turn that captioned its own frame.

        The caller pays one dict write: the caption is in the store
        (FrameStore.put_description) when this returns.  Its row, memory
        entry and perception event are written on the background thread, so
        a turn never waits on a database or the memory graph.  The world
        model and the visual triggers are not run here: the loop runs them
        for a changed scene only, and a turn captions on every camera-live
        turn, changed or not.  ``sender`` is who sent the frame
        (_caption_source); none says so on the row."""
        self.store.put_description(user_id, text)
        self._flush_executor_submit(
            self._keep_camera_caption, user_id, text,
            self._caption_source('camera', sender),
            failure=self._CAMERA_CAPTION_FAILURE)

    def _keep_camera_caption(self, user_id: str, text: str, source: str) -> None:
        """record_camera_caption's background half.  On the executor a raised
        error would sit unread in its Future, so it is logged here: the row
        writer catches only request errors."""
        try:
            self._post_description_to_db(user_id, text, source=source)
            self._save_to_memory_graph(user_id, text, 'camera')
            self._emit_perception_event(user_id, text, 'camera')
            failure_cleared(('camera_caption_written',))
        except Exception as e:
            log_repeated_failure(logger, ('camera_caption_written',), e,
                                 "Writing the camera caption's row, memory entry and event failed",
                                 "what was not yet written for this caption is lost")

    # ─── Temporal Perception ───

    def _save_to_memory_graph(self, user_id: str, description: str, channel: str):
        """Auto-save visual description to MemoryGraph for long-term recall.

        Singleton accessor for hart_intelligence — never eager-imports
        from a worker thread (vision pipeline runs in background loops
        that would deadlock on the canonical loader's import lock).
        """
        try:
            from core.safe_hartos_attr import safe_hartos_attr
            _get_or_create_graph = safe_hartos_attr('_get_or_create_graph')
            if _get_or_create_graph is None:
                logger.debug(
                    "Memory graph save skipped: HARTOS "
                    "_get_or_create_graph unresolvable — user=%s channel=%s",
                    user_id, channel,
                )
                return
            graph = _get_or_create_graph(user_id)
            if graph:
                graph.add(
                    content=description,
                    metadata={'channel': channel, 'type': 'visual_context'},
                    tags=['visual', channel],
                )
                logger.debug(
                    "Memory graph save: user=%s channel=%s desc_len=%d",
                    user_id, channel, len(description or ''),
                )
        except Exception as e:
            logger.debug(
                "Memory graph save failed: user=%s channel=%s err=%s",
                user_id, channel, e,
            )

    def _emit_perception_event(self, user_id: str, description: str, channel: str):
        """Emit present-tense perception event on EventBus."""
        try:
            from core.platform.events import emit_event
            emit_event('perception.vision.present', {
                'user_id': user_id, 'channel': channel,
                'content': description, 'timestamp': time.time(),
            })
            failure_cleared(('perception_event',))
        except Exception as e:
            log_repeated_failure(logger, ('perception_event',), e,
                                 "Announcing the caption on the event bus failed",
                                 "no perception event is sent for it")

    # ─── Config ───

    def _load_config(self, config_path: Optional[str]) -> Dict:
        """Load embodied AI config if available: the given file, else
        ~/.hevolve/embodied_ai_config.json, else none.  A file that is there
        but cannot be read is logged and the next one is tried."""
        default = os.path.join(
            os.path.expanduser('~'), '.hevolve', 'embodied_ai_config.json'
        )
        for path in (config_path, default):
            if path and os.path.isfile(path):
                try:
                    with open(path) as f:
                        return json.load(f)
                except Exception:
                    logger.warning(f"The embodied AI config {path} could not be "
                                   f"read; it is ignored", exc_info=True)
        return {}
