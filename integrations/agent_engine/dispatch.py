"""
Unified Agent Goal Engine - Chat Dispatch

Sends agent goals to idle agents via the existing /chat endpoint
(CREATE/REUSE pipeline). Dispatches with autonomous=True so the
LLM auto-generates the agent config without user interaction.

First dispatch = CREATE mode (gather_info + recipe creation).
Subsequent dispatches = REUSE mode (recipe exists, 90% faster).

DISTRIBUTED DISPATCH (automatic):
When a shared Redis coordinator is reachable (i.e. the node is part
of a hive with peers), goals are automatically submitted to the
DistributedTaskCoordinator instead of local /chat. Worker nodes
across the hive claim and execute tasks autonomously. No separate
mode flag — distribution is an emergent property of having peers.
Falls back to local /chat when Redis is unavailable.
"""
import os
import logging
import threading
import uuid
import requests
from typing import Dict, List, Optional

from core.http_pool import pooled_post
from core.chat_client import (
    daemon_request_id, normalize_chat_body, own_daemon_turn, own_http_turn)
from core.constants import HELD_FOR_ANOTHER_TURN_REASON, SYSTEM_DAEMON_IDENTITY
from core.port_registry import get_port

logger = logging.getLogger('hevolve_social')


# ── HTTP circuit breaker ────────────────────────────────────────────────
# Fast-fail instead of waiting 120s against a dead llama-server.
# After _CB_THRESHOLD consecutive connection failures, skip HTTP dispatch
# for _CB_COOLDOWN_S seconds before retrying.
_CB_THRESHOLD = 3        # failures before opening circuit
_CB_COOLDOWN_S = 60      # seconds to wait before retrying
_cb_failures = 0
_cb_open_until = 0.0
_cb_lock = threading.Lock()


def _cb_record_success():
    global _cb_failures, _cb_open_until
    with _cb_lock:
        _cb_failures = 0
        _cb_open_until = 0.0


def _cb_record_failure():
    global _cb_failures, _cb_open_until
    with _cb_lock:
        _cb_failures += 1
        if _cb_failures >= _CB_THRESHOLD:
            import time as _t
            _cb_open_until = _t.time() + _CB_COOLDOWN_S
            logger.warning(f"Circuit breaker OPEN — {_cb_failures} consecutive "
                           f"HTTP failures, skipping dispatch for {_CB_COOLDOWN_S}s")


def _cb_is_open() -> bool:
    with _cb_lock:
        if _cb_failures < _CB_THRESHOLD:
            return False
        import time as _t
        if _t.time() >= _cb_open_until:
            # Half-open: allow one probe
            return False
        return True


def _local_dispatch_base_url() -> str:
    """Base URL for the Tier-2 HTTP fallback to the local HARTOS /chat (#71).

    Delegates to the canonical core.port_registry.get_local_backend_url —
    the SAME resolver the channel inbound bridge uses (flask_integration), so
    neither hardcodes a dead :6777 in bundled mode (HARTOS serves in-process
    on :5000 there).  HEVOLVE_BASE_URL still wins; otherwise it probes the
    live local serve port (standalone backend:6777 / bundled flask:5000)."""
    from core.port_registry import get_local_backend_url
    return get_local_backend_url()


def _internal_auth_headers(user_id: str = SYSTEM_DAEMON_IDENTITY,
                            username: str = None,
                            role: str = 'admin',
                            lane: str = None,
                            rid: str = None) -> Optional[Dict[str, str]]:
    """Build auth headers for internal /chat dispatch.

    Why: on central/regional tiers, security/middleware.py Gate 2 rejects
    unauthenticated internal /chat dispatches with HTTP 401
    "Authentication required (Bearer token)". Without this header the
    autonomous outreach flywheel silently 401'd from 2026-03-14 onward.

    Prefers HEVOLVE_API_KEY (X-API-Key) if set; otherwise mints a
    short-lived JWT via integrations.social.auth. Returns None on
    flat-tier deployments where auth is unneeded (caller passes None to
    pooled_post → no header attached).

    ``lane``: the node's own word about the turn these headers are for
    (core.request_lane: 'revenue' for a paying API tier's turn), carried
    as the minted JWT's 'lane' claim, which /chat believes because only
    the node's secret mints one; ``rid`` is that turn's request id, carried
    as the 'rid' claim so the word holds for the request id it names, and
    such a token lives minutes (security.jwt_manager.TURN_TOKEN_EXPIRY):
    a captured one buys nothing for a turn with another id (task #157).
    When the key is sent instead, the claim has nowhere to ride and the
    caller's body carries the word, which /chat believes beside the node's
    key only (core.request_lane.lane_for_chat).  Only
    chat_contract.chat_turn_request passes them, for a person's turn
    relayed with that person's own identity (task #153: the metered API's
    self-POST, which used to carry this helper's default identity and so
    ran every paying customer as system_daemon in one shared session).

    Args:
        user_id: identity the minted JWT represents. Defaults to the
            generic 'system_daemon' admin identity for genuinely
            autonomous callers in this module (outreach flywheel,
            coding/agent daemon dispatch — no real end-user behind the
            call). Real channel-message relays (flask_integration.py's
            _handle_message) MUST pass the actual resolved end-user
            user_id here instead of accepting this default.

            2026-08-06 fix: /chat's JWT-vs-body user_id check (Layer 1
            auth, hart_intelligence_entry.py) always trusts the JWT
            over the request body — correct security behavior, prevents
            a caller from spoofing a different user_id in the body. But
            every channel message (Discord/Telegram/WhatsApp/...) was
            relayed through this SAME function with the hardcoded
            'system_daemon' default, so the JWT silently overrode each
            real user's resolved identity with 'system_daemon' —
            collapsing every channel user, across every channel, into
            one shared, cross-contaminated cached agent session. This
            is what caused replies to go missing/empty: concurrent
            unrelated turns (real users' messages AND genuine autonomous
            daemon calls) all corrupting the same autogen GroupChat.
        username: display name for the minted token. Defaults to
            ``user_id`` when not given.
    """
    headers: Dict[str, str] = {}
    try:
        api_key = os.environ.get('HEVOLVE_API_KEY', '').strip()
        if api_key:
            headers['X-API-Key'] = api_key
        else:
            from integrations.social.auth import generate_jwt as _mint_jwt
            # 'admin' for the node's own autonomous callers (the default);
            # a relay acting for a person passes role='user' -- a channel
            # sender is a stranger until bound, never an administrator.
            jwt = _mint_jwt(
                user_id=user_id,
                username=username or user_id,
                role=role,
                lane=lane,
                rid=rid,
            )
            if jwt:
                headers['Authorization'] = f'Bearer {jwt}'
    except Exception as e:
        # Sent without credentials: fine on flat, a 401 on central/regional.
        logger.warning("internal /chat auth header mint failed, sending "
                       "unauthenticated (central/regional will answer 401): %s", e)
    return headers or None


# ── LLM concurrency control ──────────────────────────────────────────────
# Local llama-server degrades exponentially with concurrent requests
# (KV cache thrashing). Allow only N concurrent local LLM calls.
# This prevents the watchdog-restart cascade where restarted daemons
# pile up concurrent requests that each take longer, triggering more
# restarts.
_LOCAL_LLM_MAX_CONCURRENT = int(os.environ.get('HEVOLVE_LOCAL_LLM_MAX_CONCURRENT', '1'))
_local_llm_semaphore = threading.Semaphore(_LOCAL_LLM_MAX_CONCURRENT)

# How long a daemon turn WAITS for that permit before giving up.
#
# It was a flat 5 seconds, which turned ordinary contention into refusal: the
# turn was handed back as 'deferred' and the coordinator paid a claim, a
# deferral and an undeferral for work that only needed to wait its turn
# (measured 2026-09-21: 18 such cycles in eight minutes).  The number now
# comes from what a local model call actually costs on this node rather than
# from taste -- 24,384 'total time' lines in llama_server_8080.log, the
# server's own per-task figure:
#
#            whole file      last 4,000 calls
#   p50         2.3 s              5.4 s
#   p90         5.0 s             10.1 s
#   p95         6.5 s             13.3 s
#   p99        11.8 s             48.0 s
#   longest    80.6 s             80.6 s
#
# So 5 s was not a rare miss: 2,475 of the last 4,000 calls (62%) run longer
# than that, and the waiter gave up on most of them.  30 s covers 98.4% of
# recent calls -- it is a real timeout, not a cover-everything one, and 66 of
# those 4,000 would still expire it.  That is deliberate: past half a minute
# the blocked worker thread costs more than the re-claim does.
#
# Read the two columns as a warning, not a trend.  The recent tail is
# inflated by the runaway reuse loop still live on this node, which is
# hammering the one slot; sizing this constant off that window alone would
# bake a defect into a default.  HEVOLVE_LOCAL_LLM_WAIT_S overrides it on a
# node whose model is slower or faster.
#
# Still fail-CLOSED: when the wait really does expire the answer is
# 'deferred', never "proceed anyway".  Unbounded daemon concurrency is what
# drove the llama-server watchdog-restart cascade this module was built
# around, and the scheduler's own fail-open (right at the transport, where a
# queue must never block a call) would be wrong here.
_LOCAL_LLM_WAIT_S = float(os.environ.get('HEVOLVE_LOCAL_LLM_WAIT_S', '30'))


# ── User-priority gate ──────────────────────────────────────────────────
# When a human user is chatting, daemon dispatch must yield the LLM.
# Tracked via timestamp of last user activity — daemon checks freshness.
import time as _time
_last_user_chat_at: float = 0.0
_USER_CHAT_COOLDOWN = 600  # 10 min — CREATE pipeline can take this long
_active_create_sessions: int = 0  # count of in-flight CREATE requests
_create_lock = threading.Lock()

# Governor throttle below this → the daemon yields (gate reason #3).
_GATE_THROTTLE_FLOOR = 0.3
# The reason should_yield_to_user() last returned True, or None when it
# last returned False.  Exposed so the daemon log + status probes can say
# WHICH of the gate's reasons is blocking.  Why: 2026-05-29/30 cost ~3
# days of guessing because the gate was a silent black box — it yielded
# for one of four reasons and logged none of them, so the fix (18e59c0)
# patched the wrong reason.  Never let the gate be silent again.
_last_yield_reason = None


def get_last_yield_reason():
    """Return the reason should_yield_to_user() last blocked on, or None
    when the gate is currently open.  One of: 'user_active',
    'create_in_flight', 'model_pressure', 'governor_throttle'."""
    return _last_yield_reason


def _native_chat(text=None, user_id=None, agent_id=None, create_agent=True,
                 casual_conv=False, autonomous=True, request_id=None,
                 model_config=None, **_kw):
    """NATIVE HARTOS (no Nunba adapter; that module lives only in Nunba): the
    in-process /chat through the app's OWN test client, the SAME canonical
    route the HTTP tier uses, minus the loopback socket, exactly as
    routes.hartos_backend_adapter.chat does in Nunba.  Reuses the /chat
    pipeline and _internal_auth_headers; no new dispatch path.  The /chat
    body's model_config is the per-turn model override, so this path can run
    a turn on a named model."""
    from hart_intelligence_entry import app as _app
    _payload = {
        'prompt': text, 'user_id': user_id, 'prompt_id': agent_id,
        'create_agent': create_agent, 'casual_conv': casual_conv,
        'autonomous': autonomous, 'request_id': request_id,
        'task_source': 'own',
    }
    if model_config:
        _payload['model_config'] = model_config
    with _app.test_client() as _c:
        _r = _c.post('/chat', json=_payload, headers=_internal_auth_headers())
        return _r.get_json() or {}


def _in_process_chat(native_fallback=True, model_config=None):
    """The callable that reaches this node's own /chat in-process, or None:
    Nunba's adapter when it is present, else (with ``native_fallback``) the
    native test-client path.

    A turn that names its model (``model_config``) always takes the native
    path (#106d).  Nunba's adapter builds its /chat body from named fields,
    so it would drop the override and the turn would run on the default
    model.  The native path posts to the same HARTOS app the adapter posts
    to, as the speculative expert transport already does in bundled mode
    (_dispatch_expert_langchain)."""
    if model_config:
        return _native_chat
    try:
        from routes.hartos_backend_adapter import chat
        return chat
    except ImportError:
        logger.debug('routes.hartos_backend_adapter not importable; trying '
                     'the flat adapter module')
    try:
        from hartos_backend_adapter import chat
        return chat
    except ImportError:
        logger.debug('No Nunba backend adapter importable; native /chat '
                     'fallback=%s', native_fallback)
    return _native_chat if native_fallback else None


def local_chat_dispatch(prompt, user_id, prompt_id, daemon_id=None,
                        native_fallback=True, model_config=None,
                        cancel_event=None):
    """The ONE in-process call to this node's own /chat.  Returns
    ``(status, text)`` where status is ``'ok'`` (text is the reply),
    ``'deferred'`` (a human has the LLM, or it is saturated — retry later,
    NOT a failure) or ``'unavailable'`` (no in-process route; the caller may
    fall back to its HTTP tier).  ``model_config`` runs the turn on that
    model; _in_process_chat says which path carries it.

    ``cancel_event`` (a threading.Event): set by whoever stopped waiting for
    this turn (the A2A task/cancel of a peer that gave up).  Honoured while
    the turn waits for the LLM permit, right after it is taken, and during
    the turn: it is bound to the turn's request id in core.llama_scheduler,
    which refuses the turn's NEXT local LLM call (TurnCancelled), so the
    turn ends and the permit comes back.  Returns ``('cancelled', None)``.
    The one call already on the wire finishes: llama-server can abort a
    request only by its connection closing, and the connection is the
    SHARED background client (core.foreground's preempt), which would stop
    every other background call too.

    ``native_fallback=False`` says "only use this if the Nunba adapter is
    present".  On native HARTOS (central) the loopback POST already reaches
    the right /chat, so a caller that has a working HTTP tier should not pay
    to pull the Flask app into its own thread; the bug this function exists
    to fix is bundled-only.  ``dispatch_goal`` keeps the native fallback it
    has always had.

    WHY THIS EXISTS
    ───────────────
    "POST my own /chat" was hand-rolled in three places and only ONE of them
    did it correctly.  ``dispatch_goal`` resolves an in-process callable
    first; ``_dispatch_single_instruction`` and
    ``distributed_agent.worker_loop._execute_task`` went straight to
    ``pooled_post(base_url + '/chat')``.

    On a bundled desktop that raw POST does not reach HARTOS at all.  Nunba
    registers its OWN ``/chat`` at that address (``routes/chatbot_routes.py``
    ``app.route("/chat")``), it reads the body's ``text`` field, and HARTOS
    speaks ``prompt`` — so every such call was answered
    ``400 {"error": "Text is required"}``.  Measured on the live desktop
    2026-09-02: the copilot instruction queue drained 8 benchmark shards
    every ~50s and all 8 failed HTTP 400, 88 times in one day, and
    ``instruction_queue.fail_instruction`` re-queues with no attempt cap, so
    it would have retried forever.

    The translator between the two dialects already exists and is
    ``routes.hartos_backend_adapter.chat`` ("Maps Nunba's parameter names to
    what hart_intelligence /chat expects: text -> prompt").  Going through it
    is the whole fix; teaching Nunba's route to accept both dialects would
    have made the divergence permanent.

    Two correctness properties the hand-rolled callers also skipped, and
    which every caller of this function now gets:
      - the user-priority gate (a daemon must not take the LLM while a human
        is chatting), and
      - ``_local_llm_semaphore`` (one in-flight local LLM call), whose
        absence is what pile-drove the local llama-server into the
        watchdog-restart cascade this module already documents.
    """
    # #106b (b): the node's own LLM provider refusing the account.  The httpx
    # feed (core.llm_outbound_logger) opens a per-host breaker on 401/402/403
    # and closes it on a 2xx.  Check it FIRST, before resolving the route, so an
    # OPEN breaker DEFERS regardless of whether an in-process route exists.  On
    # native HARTOS (central) the worker calls with native_fallback=False, so
    # _in_process_chat returns None and this function would otherwise answer
    # 'unavailable' -- which sends the worker to its raw HTTP /chat POST
    # (worker_loop), the path that bypasses this breaker (measured on central
    # 2026-09-15: 402s kept firing per turn inside the OPEN window).  Returning
    # 'deferred' re-queues the turn instead.  state() is NON-consuming (the feed
    # is the sole resolver of the half-open probe); HALF_OPEN falls through and
    # lets one turn run.  Keyed by the same _dispatch_provider_host as the feed;
    # try/except so a check error never blocks a dispatch.
    _prov_host = local_dispatch_provider_breaker_open(model_config)
    if _prov_host:
        logger.info(f"Provider {_prov_host} refusing calls (account refused "
                    f"or quota spent; breaker open), deferring local /chat "
                    f"for {daemon_id or prompt_id}")
        return 'deferred', None

    # Any error resolving the path still lets the caller fall through to its
    # HTTP tier (bounded-safe).
    try:
        hevolve_chat = _in_process_chat(native_fallback, model_config)
    except Exception as e:
        logger.debug(f"No in-process /chat route available: {e}")
        return 'unavailable', None
    if hevolve_chat is None:
        # Native HARTOS and the caller has its own HTTP tier that already
        # reaches the right /chat here. Say so rather than importing the Flask
        # app into this thread.
        return 'unavailable', None

    # USER PRIORITY: if a user chatted recently, yield the LLM to them.
    if is_user_recently_active():
        logger.info(f"User active ({_USER_CHAT_COOLDOWN}s cooldown), "
                    f"deferring local /chat for {daemon_id or prompt_id}")
        return 'deferred', None

    if not _acquire_llm_permit(cancel_event):
        if cancel_event is not None and cancel_event.is_set():
            logger.info(f"Local /chat for {daemon_id or prompt_id} cancelled "
                        f"while waiting for the LLM permit")
            return 'cancelled', None
        logger.info(f"LLM busy ({_LOCAL_LLM_MAX_CONCURRENT} in flight) for "
                    f"{_LOCAL_LLM_WAIT_S:.0f}s, deferring local /chat for "
                    f"{daemon_id or prompt_id}")
        return 'deferred', None
    if cancel_event is not None and cancel_event.is_set():
        _local_llm_semaphore.release()
        logger.info(f"Local /chat for {daemon_id or prompt_id} cancelled "
                    f"before its turn; permit given back")
        return 'cancelled', None

    # The permit is held from here, so enter the try IMMEDIATELY: everything
    # below must be inside it, because whatever raises, the finally is the
    # only place that gives the permit back.  The watchdog notify used to sit
    # between the acquire and the try, so a raise there leaked the semaphore
    # permanently -- one permit, so the node's background LLM would have been
    # wedged for the life of the process.
    _bound = None
    _marked = None
    try:
        # Signal to the watchdog that this thread is in a legitimate LLM call.
        _marked = _notify_watchdog_llm_start()
        # A daemon-specific request_id keeps background thinking traces out of
        # user responses via drain_thinking_traces(), and is what
        # dispatch.is_genuine_user_request reads to classify the turn.
        request_id = daemon_request_id(daemon_id) if daemon_id is not None else None
        if cancel_event is not None and request_id:
            from core.llama_scheduler import get_scheduler
            get_scheduler().bind_cancel(request_id, cancel_event)
            _bound = request_id
        # The in-process /chat runs the turn in THIS thread, so this is the
        # node's own daemon turn for exactly this call, which nothing a client
        # sends can say (core.chat_client.own_daemon_turn; #284: its goal
        # type's tools, goal_manager.daemon_turn_stored_tags).
        with own_daemon_turn(request_id):
            result = hevolve_chat(
                text=prompt, user_id=user_id, agent_id=prompt_id,
                create_agent=True, casual_conv=False, autonomous=True,
                request_id=request_id,
                **({'model_config': model_config} if model_config else {}),
            )
    except Exception as e:
        if cancel_event is not None and cancel_event.is_set():
            logger.info(f"Local /chat for {daemon_id or prompt_id} cancelled "
                        f"mid-turn ({type(e).__name__}); permit given back")
            return 'cancelled', None
        logger.warning(f"In-process /chat failed for {daemon_id or prompt_id}: {e}")
        return 'unavailable', None
    finally:
        if _bound:
            try:
                from core.llama_scheduler import get_scheduler
                get_scheduler().unbind_cancel(_bound)
            except Exception as e:
                # INFO: a binding left behind refuses every later call of
                # that request id (review of f5c21ec2a).
                logger.info(f"unbind_cancel({_bound}) failed: {e}")
        _local_llm_semaphore.release()
        try:
            _notify_watchdog_llm_end(_marked)
        except Exception:
            logger.debug('watchdog LLM-end notify failed', exc_info=True)

    if cancel_event is not None and cancel_event.is_set():
        # The turn swallowed the refusal and returned: its answer is for a
        # caller that has gone.
        return 'cancelled', None
    result = result or {}
    # The Nunba adapter explicitly stamps an agent-addressed request made
    # during HARTOS warm-up as loading.  That text is an availability notice,
    # not work performed by the agent.  Returning it as ``ok`` let distributed
    # workers submit it as a completed ledger result, which in turn emitted a
    # success notification and polluted verified-learning inputs.  Keep the
    # existing deferred outcome: every caller already knows it means retry
    # later without falling through to a weaker, non-agent HTTP path.
    if result.get('loading') or result.get('source') == 'hartos_loading':
        logger.info('HARTOS still loading; deferring agent turn for %s',
                    daemon_id or prompt_id)
        return 'deferred', None
    return 'ok', (result.get('text') or result.get('response', ''))


def _acquire_llm_permit(cancel_event=None) -> bool:
    """Take the local LLM permit within _LOCAL_LLM_WAIT_S.  With a
    cancel_event, wait in short slices and stop as soon as it is set."""
    if cancel_event is None:
        return _local_llm_semaphore.acquire(timeout=_LOCAL_LLM_WAIT_S)
    deadline = _time.monotonic() + _LOCAL_LLM_WAIT_S
    while not cancel_event.is_set():
        remaining = deadline - _time.monotonic()
        if remaining <= 0:
            return False
        if _local_llm_semaphore.acquire(timeout=min(0.25, remaining)):
            return True
    return False


def _note_yield_reason(reason) -> None:
    """Record the current yield reason; log at INFO only on TRANSITION so
    there's a clean trail ('yield gate CLOSED: governor_throttle' →
    'yield gate OPEN') with no per-tick spam."""
    global _last_yield_reason
    if reason == _last_yield_reason:
        return
    prev = _last_yield_reason
    _last_yield_reason = reason
    try:
        if reason is None:
            logger.info("yield gate OPEN (was %s) — daemons may run normal path", prev)
        else:
            logger.info("yield gate CLOSED: %s (was %s)", reason, prev)
    except Exception:
        pass


def mark_user_chat_activity():
    """Call on every GENUINE user /chat request (including user-initiated
    autonomous CREATE).  MUST NOT be called for the agent_daemon's own
    background dispatches (see is_genuine_user_request()).

    Also touches the cross-process ``user-chat`` marker (core.foreground),
    because hart-agent-daemon runs in its own process where this module's
    ``_last_user_chat_at`` is the daemon's own, never-stamped copy; the
    marker is how that process learns the person chatted.  Best-effort, so
    a marker dir that is missing or not writable never affects the turn."""
    global _last_user_chat_at
    _last_user_chat_at = _time.time()
    try:
        from core.foreground import touch_marker, USER_CHAT_MARKER
        touch_marker(USER_CHAT_MARKER)
    except Exception:
        logger.debug('user-chat marker touch failed', exc_info=True)


def _user_chat_marker_age() -> Optional[float]:
    """Seconds since another process on this machine recorded a genuine user
    chat, or None when none lies within the cooldown window
    (core.foreground.marker_age_s: the youngest foreign marker; a stale one or
    this process's own reads as None).  The writer need not be alive: the chat
    is a fact about the person, and a backend restart does not send them away.
    The one read of the ``user-chat`` marker, shared by is_user_recently_active
    and seconds_since_user_chat.  A read that raises (in practice,
    core.foreground cannot be imported) answers None (no recent chat), and the
    failure is logged with its traceback (owner 2026-07-15: no exception is
    gulped silently).  A marker folder that cannot be scanned is answered None
    inside marker_age_s itself, which does not log it."""
    try:
        from core.foreground import marker_age_s, USER_CHAT_MARKER
        return marker_age_s(USER_CHAT_MARKER, _USER_CHAT_COOLDOWN,
                            require_live=False)
    except Exception:
        logger.warning("Could not read when the person last chatted; "
                       "treating it as no recent chat", exc_info=True)
        return None


def _user_chat_marker_recent() -> bool:
    """Another process on this machine recorded a genuine user chat within
    the cooldown window (_user_chat_marker_age).  Fail-open False, like the
    gate's other best-effort reads."""
    return _user_chat_marker_age() is not None


# Owner policy 2026-10-12: Claude is used only where it drives revenue, and it
# can never block the org's own revenue-driving work.  An org goal that earns
# (marketing, SEO, revenue monitoring, hive growth and economics, the McGroce
# merchant and shopper agents, every P2P vertical) runs on the REVENUE lane:
# it may use the expert model and falls back to the free model when the day
# fuse trips, so it never stops.  Every other goal type is background work on
# the free model.  HEVOLVE_REVENUE_GOAL_TYPES (comma list) replaces the set.
#
# Owner 2026-10-21: "autonomous marketing and sales and seller onboarding and
# buyer onboarding shd be goals" (revenue); owner 2026-11-03: the marketing,
# sales and customer care agents run on the Claude credits.  So the two sales
# goal types registered at boot earn too: 'outreach' (outreach_crm_tools) and
# 'sales' (journey_engine).  The customer-care reply (hive_signal_bridge
# 'support') and buyer onboarding (app_marketplace) have no live producer yet;
# they join when one exists, so that a stranger's "help" in a group chat can
# never start a Claude turn unseen (review of 865afa851, M3).
REVENUE_GOAL_TYPES = frozenset({
    'marketing', 'seo', 'revenue', 'hive_growth', 'hive_economics',
    'mcgroce_merchant', 'mcgroce_shopper',
    'outreach', 'sales',
})
REVENUE_GOAL_TYPE_PREFIXES = ('p2p_',)


def is_revenue_goal_type(goal_type) -> bool:
    """Does a goal of this type earn, so its turns run on the revenue lane?"""
    gt = str(goal_type or '').strip().lower()
    if not gt:
        return False
    override = os.environ.get('HEVOLVE_REVENUE_GOAL_TYPES', '')
    if override.strip():
        return gt in {p.strip().lower() for p in override.split(',') if p.strip()}
    return gt in REVENUE_GOAL_TYPES or gt.startswith(REVENUE_GOAL_TYPE_PREFIXES)


def lane_for_goal_type(goal_type) -> str:
    """The lane a goal's turns run on: 'revenue' for a goal that earns, else
    'daemon'.  The daemon-side twin of core.request_lane.lane_for_chat."""
    from core.llm_outbound_logger import LANE_REVENUE, LANE_DAEMON
    return LANE_REVENUE if is_revenue_goal_type(goal_type) else LANE_DAEMON


def revenue_expert_config(goal_type) -> Optional[list]:
    """The model a local turn of a goal that earns names: the configured
    expert's ONE entry, or None when the turn runs on the node's own model
    as before.

    The policy written above REVENUE_GOAL_TYPES: a goal that earns may use the
    expert and falls back to the free model when the day fuse trips.  The
    lane was registered and nothing ever used it: a turn dispatched with no
    model_config ran on the node's default model.  Measured on central
    2026-11-03: the expert offered to the revenue lane with $0.00 of $3.30
    spent, while 21 revenue goals sat paused after five failed turns each on
    openrouter/free.

    One entry, as every producer sends (ModelBackend.to_config_list): /chat
    is the one consumer that puts this node's own model after it
    (hart_intelligence_entry, with_local_fallback), so an expert call the
    wire refuses at the cap (llm_outbound_logger._day_cap_refusal) or that
    fails falls to the own model there.  Composing it here put the own
    entry's live http_client in the /chat body, which no transport can
    encode: every revenue dispatch raised (review of 865afa851, C1).

    Only the CONFIGURED expert (the owner's trio, central only by
    configuration), never another expert-tier backend such as the owner's
    Claude Code subscription.  Offered by the registry's own lane and day-cap
    gate (ModelRegistry.get_configured_expert); past the cap or with no trio,
    None.  None too while the expert's provider is refusing the account (its
    breaker OPEN): the turn then runs on the own model instead of waiting on
    the expert's host and striking the goal (review of 865afa851, C2).

    None too for an expert whose spend no day cap holds: the cap
    (budget_gate.expert_budget_allows) is kept for the claude family only, so
    any other configured model would run every earning turn with no limit
    (second review of 865afa851, M1).

    ``goal_type`` is the goal's OWN type, and only for a goal that is the
    node's own (_org_goal, expert_goal_type); a caller passes None for any
    other goal."""
    if not is_revenue_goal_type(goal_type):
        return None
    return configured_expert_offer(f'revenue goal ({goal_type})')


def configured_expert_offer(asker='an earning turn') -> Optional[list]:
    """The configured expert's ONE entry while it may take an earning turn
    right now, else None: revenue_expert_config without the goal's type, for
    a caller that must know before it has a goal (the hive worker deciding
    whether to claim).  Offered by the registry's own
    lane and day-cap gate (ModelRegistry.get_configured_expert), kept for
    the capped family only, and withheld while the expert's own provider is
    refusing calls (its breaker OPEN).  ``asker`` only names the caller in
    the log line."""
    try:
        from core.autogen_config import model_family
        from core.llm_outbound_logger import LANE_REVENUE
        from integrations.agent_engine.budget_gate import CAPPED_FAMILY
        from integrations.agent_engine.model_registry import model_registry
        expert = model_registry.get_configured_expert(LANE_REVENUE)
        if expert is None:
            return None
        config = expert.to_config_list()
        model = config[0].get('model') if config else ''
        if model_family(model) != CAPPED_FAMILY:
            logger.warning("%s gets no expert: the configured expert %s is "
                           "not in the capped family '%s', so no day cap "
                           "would hold its spend", asker, model, CAPPED_FAMILY)
            return None
        host = local_dispatch_provider_breaker_open(config)
        if host:
            logger.info("%s gets no expert: the expert's provider %s is "
                        "refusing calls (account refused or quota spent; "
                        "breaker open)", asker, host)
            return None
        return config
    except Exception as e:
        logger.warning("%s gets no expert: the configured expert could not "
                       "be read (%s)", asker, type(e).__name__)
        return None


def expert_goal_type(goal, db=None) -> Optional[str]:
    """The goal type that decides whether ``goal``'s turns may use the
    owner's expert: the goal's OWN type when it is the node's own work
    (_org_goal), else None.  No row: None.  The one reading dispatch_goal,
    the hive worker and the daemon's grounding wait all make."""
    if goal is None:
        return None
    return goal.goal_type if _org_goal(goal, db) else None


def goal_turn_model(goal_type, model_config=None):
    """``(model_config, held)`` for a goal turn about to start on this node:
    the ONE rule for a turn whose model is refusing calls.

    ``model_config`` is the model the turn would run on (None: the node's
    own model).  The turn does not start on a model that is refusing calls
    (_model_refusing): its provider's breaker OPEN (the account refused, or
    a quota spent until its reset), or the configured expert while the
    owner's Claude day cap withholds it.  The node's own model refusing
    hands an earning goal of the node's own (``goal_type`` from
    expert_goal_type) to the configured expert where it is offered
    (revenue_expert_config: the revenue lane, the day cap, the expert's own
    breaker), and the turn runs there: owner decision 2026-11-16, "Fall
    back to Haiku".  Otherwise ``held`` is why the turn waits, a 'deferred:'
    reason (a transient hold, never a strike: is_transient_deferral reads
    the prefix); '' when the turn may start.  ``goal_type`` may be a
    zero-argument callable: it is then read only when that fallback needs
    it (the hive worker asks for every task it scans, and the goal's row is
    read only while its own model is refusing).

    It decides at the turn's start only: a turn that started on a model
    which then begins refusing keeps its model for the rest of the turn
    (the expert is reached only through with_local_fallback's order).

    Consumers, so no path keeps a copy: dispatch_goal's pre-flight; the
    daemon's speculative branch, which steps aside to dispatch_goal while
    its fast model's provider refuses (SpeculativeDispatcher
    .should_speculate); the hive worker, before it claims (goal_turns_held),
    for each task it might claim (its can_run check, which the coordinator's
    claim_next_task asks before it claims) and for the task it runs
    (worker_loop._execute_task); and the daemon's grounding wait
    (goal_turn_held).  The expert's calls still pass
    the wire's per-call day-cap gate (core.llm_outbound_logger
    ._day_cap_refusal), as every call that holds the configured expert
    does."""
    held = _model_refusing(model_config)
    if held and model_config is None:
        if callable(goal_type):
            goal_type = goal_type()
        expert = revenue_expert_config(goal_type)
        if expert is not None:
            logger.info("The node's own model is refusing calls (%s); the "
                        "turn runs on the configured expert", held)
            return expert, ''
    return model_config, held


def _model_refusing(model_config) -> str:
    """Why a turn on ``model_config`` (None: the node's own model) cannot
    start now, as a 'deferred:' reason, or ''.  Its provider refusing calls
    (local_dispatch_provider_breaker_open), or, for a turn whose model is
    the configured expert, the owner's day cap withholding it: every call of
    such a turn is refused at the wire and falls to whatever model is left,
    so the turn would run as a retry of the node's own model.  Review of
    242654db3, MF2, measured: an escalated goal on the configured expert ran
    one such turn every tick past the cap, no strike, no pause."""
    host = local_dispatch_provider_breaker_open(model_config)
    if host:
        return (f'{_DEFERRED_PREFIX} provider {host} is refusing calls '
                f'(account refused or quota spent; breaker open)')
    why = _expert_cap_why(model_config=model_config) if model_config else ''
    if why:
        return f'{_DEFERRED_PREFIX} the configured expert is withheld: {why}'
    return ''


def goal_turns_held() -> str:
    """The 'deferred:' reason while NO goal turn could start on this node:
    the node's own model refusing calls (_model_refusing) and the configured
    expert offered to no goal (configured_expert_offer); else ''.  The hive
    worker asks it before it claims, so it claims nothing only when
    goal_turn_model would hold every task; each task it claims is then
    decided by goal_turn_model itself, for that task's goal."""
    held = _model_refusing(None)
    if held and configured_expert_offer('the hive worker') is None:
        return held
    return ''


def goal_turn_held(goal, db=None) -> str:
    """The 'deferred:' reason while ``goal``'s turn could not start on this
    node (goal_turn_model for the node's own model: it is refusing calls and
    no expert is offered for the goal), else ''.  For a caller with no turn
    to start: the daemon's grounding wait, which does not count that time
    (agent_daemon._settle_dispatched_goal).  Read at each check, so a wait
    that began mid-interval delays a real stall's pause by at most one
    check, never pauses earlier.  '' when it cannot be read: the wait then
    counts, as before."""
    try:
        return goal_turn_model(expert_goal_type(goal, db))[1]
    except Exception as e:
        logger.warning("Goal %s: could not tell whether its turn is held by a "
                       "refusing provider (%s); its grounding wait counts",
                       getattr(goal, 'id', '?'), e)
        return ''


def _org_goal(goal, db=None) -> bool:
    """Is ``goal`` the node's own work, which the owner's expert credits are
    for: seeded by the node (it names no owner), or owned by the node's
    owner (core.event_attribution.person_for, so an agent row the owner
    owns counts as the owner's)?

    The policy above REVENUE_GOAL_TYPES is for an ORG goal that earns.  Any
    signed-in account can create a goal of an earning type (POST /api/goals
    names it created_by), and the daemon dispatches every active goal
    whoever owns it, so without this a stranger's goal would spend the
    owner's day cap (second review of 865afa851, M2).  Measured on central
    2026-11-03: all 299 earning goals name no owner."""
    from core.event_attribution import goal_owner_user_id, person_for
    from integrations.agent_engine.capability_setup import setup_owner
    uid = goal_owner_user_id(goal)
    if uid is None:
        return True
    owner = setup_owner()
    return bool(owner) and person_for(uid, db) == owner


def is_genuine_user_request(request_id) -> bool:
    """True when a /chat request comes from a real user (so it should
    mark user activity + make daemons yield), False when it's the
    agent_daemon's own background goal dispatch.

    The daemon's in-process Tier-1 dispatch tags request_id with the
    'daemon_<goal_id>' prefix (see dispatch_goal's _daemon_request_id).
    Genuine user turns — including user-initiated autonomous CREATE
    ('do it for me') — carry a normal request_id and return True.

    This is the single discriminator that breaks the 2026-05-29
    yield-gate feedback loop: without it, every daemon dispatch
    re-stamped _last_user_chat_at, so should_yield_to_user() read
    'user active' forever (~24h of continuous yield, 1142 starvation
    overrides) and the flywheel daemon never ran its normal path.

    EMPTY / None request_id is NOT a user — it is background (returns False).
    Live evidence (llm_outbound.jsonl, 2026-06-17): ~88% of empty-rid 4B calls
    are daemon autogen turns whose 'daemon_<goal>' tag was lost crossing
    autogen's worker-thread boundary (threading.local() does not cross it; only
    the _request_id_var contextvar does, and it binds '' when recipe() /
    chat_agent() are invoked without the id).  Treating empty as a user let
    those 1,926 calls masquerade as a live turn, so the foreground preempt
    (_is_background_call -> not is_genuine_user_request) never saw them as
    background, never aborted them, and a real "hi" queued behind them on the
    single 4B.  Genuine user calls always carry an id (the Nunba adapter
    defaults request_id to a timestamp when the client omits one, so an INBOUND
    request is never empty), so empty == untagged == background here.  This is
    the SOLE authority for "is this a user?" — the inbound mark_view gate
    (_chat_request_is_genuine) and the outbound abort gate (_is_background_call)
    both delegate here with NO bespoke, caller-specific rule, so they can never
    give different answers for the same id.
    """
    return bool(request_id) and not str(request_id).startswith('daemon_')


def is_current_request_autonomous(request_id=None) -> bool:
    """True when the IN-FLIGHT request is a daemon / flywheel dispatch (no live
    user to answer clarifying questions); False for a genuine user turn.

    Reads the thread-local request_id the /chat handler set and applies the one
    canonical discriminator (is_genuine_user_request).  ``request_id``: the
    turn's own id when the caller holds one (core.agent_tools.recall_runs_on_
    a_background_turn passes the id with_llm_context bound, which names the
    turn when it differs from the outer /chat request on this thread); when
    it is empty or left out the thread-local id is read as before.  The CREATE pipeline uses
    this to pick the assistant's AUTONOMOUS vs INTERACTIVE system prompt:
    without it, autonomous goals were told they "may ask the user clarifying
    questions", asked, and stalled forever waiting for an answer that never came
    (the live 2026-06-04 :8080 capture showed a daemon goal in INTERACTIVE mode).
    Degrades safe — any error / missing request_id returns False (interactive);
    an error is logged with its traceback (owner 2026-07-15: no exception is
    gulped silently).
    """
    try:
        from hartos.threadlocal import thread_local_data
        rid = str(request_id or '') or thread_local_data.get_request_id() or ''
        # A MISSING request_id must mean INTERACTIVE (the docstring's "degrades
        # safe" contract, and what the test suite pins). The previous bare
        # `not is_genuine_user_request(rid)` inverted that for rid='' -- an
        # unstamped context was treated as AUTONOMOUS, the unsafe direction
        # (the agent stops asking clarifying questions it should ask).
        return bool(rid) and not is_genuine_user_request(rid)
    except Exception:
        logger.warning("Could not tell whose turn this is (a person's or a "
                       "background run's); treating it as a person's turn",
                       exc_info=True)
        return False


def machine_is_idle() -> bool:
    """The ONE idle detector's answer: ResourceGovernor.get_mode() == MODE_IDLE
    (no input past IDLE_THRESHOLD_SECONDS and no external load).  Fail-CLOSED:
    a governor that cannot be consulted is not idle, the rule
    agent_daemon._idle_only_blocked has always applied.  The failure is
    logged with its traceback (owner 2026-07-15: no exception is gulped
    silently)."""
    try:
        from core.resource_governor import MODE_IDLE, get_governor
        return get_governor().get_mode() == MODE_IDLE
    except Exception:
        logger.warning("Could not read whether the machine is idle; "
                       "treating it as not idle", exc_info=True)
        return False


def person_using_the_machine() -> Optional[str]:
    """Whether a PERSON is using this computer right now, and how that is
    known: 'foreground_request' (a person's request is being served:
    core.foreground.foreground_active, in this process or another on the
    machine), 'user_present' (the governor's live input monitor last read the
    OS idle probe as not idle: ResourceGovernor.user_present), or None.

    The ONE definition (owner ruling 2026-10-04: "not multiple user idles
    paths").  should_yield_to_user names its person reasons (#0 and #1b)
    from it, and background_work_must_yield asks only it, so the tick gate
    and the between-steps pause cannot disagree about who is at the
    computer.  The tick gate holds NEW work back for more than a person (a
    chat in the last ten minutes, a CREATE in flight, model or CPU
    pressure); a RUNNING turn stops only for a person.  Review of 96a9ca9f8
    (2026-10-05, measured): a step that re-asked the whole tick gate paused a
    daemon CREATE turn on the create_in_flight its own mark_create_start had
    set, or on a governor in ACTIVE mode with nobody at the desk, and the
    daemon re-dispatched it every tick.

    The daemon's starvation override admits work only while
    gate_closed_for_the_person is False, which needs an idle machine, and
    the governor never reports MODE_IDLE while user_present() is True: its
    monitor, the only writer of the mode, decides both from one sample.  So a
    turn the override admits is not paused by its first step.

    Fail-open: an unreadable signal reads as nobody, so a broken read never
    stops work.
    """
    try:
        from core.foreground import foreground_active
        if foreground_active():
            return 'foreground_request'
    except Exception:
        logger.debug('person check: foreground read failed', exc_info=True)
    try:
        from core.resource_governor import get_governor
        present = getattr(get_governor(), 'user_present', None)
        # `is True`, not truthiness: a fake governor in a test is often a
        # MagicMock, whose every attribute call is truthy.
        if callable(present) and present() is True:
            return 'user_present'
    except Exception:
        logger.debug('person check: user-presence read failed', exc_info=True)
    return None


def gate_closed_for_the_person() -> bool:
    """True when the yield gate is closed because the machine is not free for
    background work now: a user request in flight, or the machine's own idle
    detector says it is not idle (the owner at the desk, external load).
    False when the gate is closed only on a timer or a reading the idle
    detector contradicts (the ten-minute chat cooldown with nobody at the
    desk): that is idle starvation, which the daemon's starvation override
    admits work through.  The override's own judgement, and stricter than
    person_using_the_machine, which is what pauses a running turn: it is True
    whenever that one names a person, so a turn the override admits is not
    paused by its first step.  Fail-closed like the override: an unreadable
    foreground or governor means the machine is not free, and the failure
    is logged with its traceback."""
    try:
        from core.foreground import foreground_active
        if foreground_active() or get_last_yield_reason() == 'foreground_request':
            return True
    except Exception:
        logger.warning("Could not tell whether a person's request is in "
                       "flight; treating the machine as not free",
                       exc_info=True)
        return True
    return not machine_is_idle()


def background_work_must_yield() -> bool:
    """The ONE question a long-running background agent asks BETWEEN STEPS:
    is a person using this computer right now?

    Owner ruling 2026-10-04: yield-to-user is not only the VLM loop's: every
    autogen group chat and every daemon goal pauses while the owner is
    active and resumes, idempotently, once they are actually idle; there is
    no second "user is idle" rule.  Composes is_current_request_autonomous
    (whose turn this is: a person's own turn never yields to them) with
    person_using_the_machine (the one definition the tick gate names its
    person reasons from).  Measured before this existed (gui_app.log
    2026-10-04): the gate was CLOSED on user_present 19:12:55-19:20:56 while
    coding-daemon turn daemon_d69d24f8 ran autogen rounds straight through
    it, holding the local LLM.  Fail-open: a raising check never stops work.
    """
    try:
        return bool(is_current_request_autonomous() and person_using_the_machine())
    except Exception:
        logger.debug('background_work_must_yield: check failed, not yielding',
                     exc_info=True)
        return False


def mark_create_start(request_id=None):
    """Call when a CREATE pipeline starts.

    Always increments the in-flight-CREATE counter (so other daemon
    ticks yield while ANY create runs — daemon-initiated included,
    since creates are LLM-heavy and shouldn't pile up).  The counter
    is self-balancing via mark_create_end().

    Only stamps the user-activity TIMESTAMP for genuine user creates.
    A daemon-initiated CREATE (request_id='daemon_<goal>') must NOT
    re-arm the 10-min user cooldown — otherwise the starvation-override
    path (override → forced tick → daemon dispatch → create →
    mark_create_start → re-stamp) keeps the yield gate stuck-on, the
    same feedback loop the line-8427 guard closes for the non-create
    path.  See is_genuine_user_request().
    """
    global _active_create_sessions
    with _create_lock:
        _active_create_sessions += 1
    if is_genuine_user_request(request_id):
        mark_user_chat_activity()


def mark_create_end():
    """Call when a CREATE pipeline finishes."""
    global _active_create_sessions
    with _create_lock:
        _active_create_sessions = max(0, _active_create_sessions - 1)


def is_user_recently_active() -> bool:
    """True if user chatted recently OR a CREATE pipeline is running.

    The in-process timestamp is the answer whenever it has ever been set
    (this process served the chat and is the marker's writer).  Only when it
    says nothing, which in the agent daemon's own process is always, does
    the cross-process ``user-chat`` marker answer instead."""
    if _active_create_sessions > 0:
        return True
    if _last_user_chat_at > 0.0:
        return (_time.time() - _last_user_chat_at) < _USER_CHAT_COOLDOWN
    return _user_chat_marker_recent()


def seconds_since_user_chat() -> Optional[float]:
    """Seconds since the person's last genuine chat on this machine, read from the SAME stamps
    is_user_recently_active uses: this process's ``_last_user_chat_at`` when it has ever been set,
    else another process's ``user-chat`` marker; None when no chat lies within _USER_CHAT_COOLDOWN.
    Read-only.  For a background job that needs a quiet period shorter than the cooldown (the idle
    face clip, avatarforcing_idle.IDLE_QUIET_S) without a second activity tracker.  A marker
    read that raises answers None, as before, and is logged with its traceback
    (_user_chat_marker_age says which failures that covers)."""
    if _last_user_chat_at > 0.0:
        return max(0.0, _time.time() - _last_user_chat_at)
    return _user_chat_marker_age()


def is_transient_deferral(goal_id=None) -> bool:
    """True when a ``dispatch_goal`` ``None`` is a TRANSIENT defer — the user is
    actively using the LLM, or the Tier-2 circuit breaker is open, or (given
    ``goal_id``, asked from the thread that dispatched it) that goal's turn
    stopped between steps for a person (#129) — rather than a real dispatch
    failure.  The goal's own recorded reason is read first: a turn paused for
    the person is held whatever the other checks say by now.

    ``dispatch_goal`` returns ``None`` for BOTH cases, so the daemon can't tell
    them apart from the return value alone.  The daemon calls this to avoid
    counting a defer toward the 5-strike AUTO-PAUSE: a perfectly healthy goal
    must never be paused just because the user was chatting (or the backend
    hiccuped) — that was the "goals stuck / 0 progress" bug.  Composes the SAME
    two checks ``dispatch_goal`` uses to defer (lines ~659 user-active, ~698
    breaker-open), so the daemon's notion of "transient" never drifts from the
    dispatcher's."""
    try:
        if goal_id is not None:
            with _turn_failures_lock:
                _reason = _turn_failures.get(_failure_key(goal_id))
            if _reason and _reason.startswith(_DEFERRED_PREFIX):
                return True
        if is_user_recently_active() or _cb_is_open():
            return True
        # The turn's LLM provider refusing calls (#106b b: the account, or a
        # quota spent until its reset) is a transient wait, not a dispatch
        # failure: the goal should hold for the top-up, never accrue the
        # 5-strike auto-pause (which would need a manual resume of every goal
        # after the balance is restored).  The provider is the one THIS
        # goal's turn used (_dispatched_host): a turn on the configured
        # expert that failed is a failure, whatever the node's own provider
        # says (review of 5c6b899a5: with the free model's quota spent, 20
        # failing expert turns in 570 s took no strike and no backoff).  The
        # node's own backend answers when no dispatch from this thread
        # recorded one, and for a turn that held the configured expert when
        # the owner's day cap ran out: the wire refused its later calls
        # (core.llm_outbound_logger._day_cap_refusal) and the turn went on on
        # the node's own model, the last entry with_local_fallback gives every
        # expert override, so the own provider is the one it waited on.
        # Without this the turn in flight when the ledger crossed the cap took
        # a strike although nothing could have run it (owner 2026-11-16: past
        # the cap, goals wait with no strike).  A turn the rule held before it
        # started carries a 'deferred:' reason and was answered above.
        _h = _dispatched_host(goal_id) if goal_id is not None else None
        if _h and _expert_cap_why(host=_h):
            _h = None
        if _provider_refusing(_h or _dispatch_provider_host(None)):
            return True
        # A goal whose in-flight LLM call was just PREEMPTED for a live user turn
        # (foreground abort / llama_scheduler eviction) is a transient defer too —
        # re-queue it next tick, never count it toward auto-pause.  The user may
        # already be "inactive" by the time we re-check, so this explicit preempt
        # signal catches the window is_user_recently_active() can miss.
        from core.foreground import preempted_recently
        return preempted_recently()
    except Exception:
        return False


def _expert_cap_why(model_config=None, host=None) -> str:
    """Why the owner's Claude day cap withholds the configured expert
    (budget_gate.expert_budget_allows, the gate the wire asks before every
    call that holds it), when the turn's model is that expert: its entry
    is ``model_config``'s (the same llm_target rule as the wire's
    _holds_the_expert), or, for a turn already judged, its provider is the
    recorded ``host``.  Else ''.  The ledger is read only for the expert.
    An expert trio that names the node's own model is no expert, by the rule
    the other two readers of "is this the expert" already apply
    (model_registry.ensure_configured_expert_registered never offers it,
    llm_outbound_logger._holds_the_expert never refuses its calls): without
    it here, a turn on the node's own model was held as "the configured
    expert is withheld" for as long as the day cap stayed spent, while
    nothing withheld any call it would make.
    '' when it cannot be read: the turn goes, or is judged, as before, and
    the wire still refuses every call past the cap."""
    try:
        from core.autogen_config import llm_target, names_own_llm, resolve_expert_backend
        from core.circuit_breaker import provider_host
        expert = resolve_expert_backend()
        if not expert or names_own_llm(expert):
            return ''
        if model_config:
            if llm_target(model_config[0]) != llm_target(expert):
                return ''
        elif not host or provider_host(str(expert.get('base_url') or '')) != host:
            return ''
        from integrations.agent_engine.budget_gate import expert_budget_allows
        allowed, why = expert_budget_allows(expert.get('model'))
        return '' if allowed else (why or 'day budget spent')
    except Exception:
        logger.debug('day-cap check failed for the configured expert',
                     exc_info=True)
        return ''


# Why dispatch_goal last returned None for a goal (its turn failed, stopped
# or never started), for the callers that report it (the daemon's pause reason, the
# MCP tool, a parallel subtask's ledger error), keyed by the goal AND the
# calling thread.  A goal's parallel subtasks are concurrent dispatch_goal
# calls under one goal id: keyed by the goal alone, one subtask's call
# erased the other's reason before it was read, so a paused subtask read as
# failed (review of 96a9ca9f8).  Every reader asks from the thread that
# dispatched.  Each dispatch_goal call clears its own entry first and a read
# removes it, so a reason always describes the latest call; the cap only
# bounds callers that never read.
_TURN_FAILURES_MAX = 256
_turn_failures: Dict[tuple, str] = {}
_turn_failures_lock = threading.Lock()

# The prefix of a reason that means "not done, not failed: retry later,
# without spending an attempt or a strike".  The instruction queue's drain
# and is_transient_deferral read it.
_DEFERRED_PREFIX = 'deferred:'
#: Why a turn that stopped between steps for a person (#129) returned nothing.
_PAUSED_FOR_THE_PERSON = (f'{_DEFERRED_PREFIX} paused between steps; a person '
                          f'is using this computer')
#: Why a turn that did not start returned nothing: another turn of the same
#: conversation is still running (#172, and the plan writer's one turn at a
#: time), in the held reply's own words (core.constants).  A goal handed to
#: the expert keeps its escalation for the next tick instead of being parked
#: as "the expert model did not finish it" by a turn the expert never ran.
_HELD_FOR_ANOTHER_TURN = f'{_DEFERRED_PREFIX} {HELD_FOR_ANOTHER_TURN_REASON}'
_WAITING_FOR_THE_PERSON = (f'{_DEFERRED_PREFIX} the current step waits for the '
                           f"person's reply to its question")
# Why a goal turn that never ran returned nothing, for the goal's person
# (B2, owner 2026-12-01 D2: a background agent's failure reaches its person
# in plain words).  The daemon's dispatch-failure pause tells it as "(last:
# ...)".  Neither is 'deferred:': is_transient_deferral still decides from
# its own checks whether the turn counts toward the auto-pause.
_NO_GUARDRAILS = ('the guardrails are not installed on this node, so no goal '
                  'turn may run')
_LOCAL_TURN_NOT_STARTED = ("the turn did not start: this computer's model was "
                           "busy, still loading, in use by a person, or its "
                           "provider was refusing calls")


def _failure_key(goal_id) -> tuple:
    return (str(goal_id), threading.get_ident())


def _turn_failure(reply) -> Optional[str]:
    """Why ``reply`` is not the turn's result, or None when it is a real
    reply.

    Two kinds, told apart by the reason's prefix.  A turn that stopped
    between steps because a person is using this computer
    (core.agent_tools.is_user_pause, #129), or that did not start because
    another turn of its conversation is running on a different model
    (is_held_for_another_turn, #172), is held: retry later, never counted as
    done or failed ('deferred: ...').  A turn whose LLM call failed is a
    failure: the pipeline does not raise, user_facing_error() turns the
    exception into a polite sentence and the turn returns it as the reply
    ('turn failed: ...').  core.agent_tools holds the one recogniser of
    each; worker_loop._after_response uses them the same way."""
    from core.agent_tools import (is_held_for_another_turn,
                                  is_user_facing_error, is_user_pause,
                                  is_waiting_for_person)
    if is_user_pause(reply):
        return _PAUSED_FOR_THE_PERSON
    if is_held_for_another_turn(reply):
        return _HELD_FOR_ANOTHER_TURN
    # The session's REUSE step waits for the person's reply (#161): the turn
    # did not run it.  Held like the two above: no strike, no completion.
    if is_waiting_for_person(reply):
        return _WAITING_FOR_THE_PERSON
    if not is_user_facing_error(reply):
        return None
    return f'turn failed: {reply.strip()[:160]}'


def _clear_turn_record(goal_id) -> None:
    """Forget the last turn's failure reason and route for ``goal_id`` on
    this thread, so what is recorded next describes the new turn only.
    Called at the start of every goal turn: dispatch_goal's and the
    speculative one (speculative_turn_result)."""
    with _turn_failures_lock:
        _turn_failures.pop(_failure_key(goal_id), None)
        _dispatch_routes.pop(_failure_key(goal_id), None)
        _dispatch_hosts.pop(_failure_key(goal_id), None)


def _record_turn_failure(goal_id, reason) -> None:
    with _turn_failures_lock:
        _turn_failures[_failure_key(goal_id)] = reason
        while len(_turn_failures) > _TURN_FAILURES_MAX:
            _turn_failures.pop(next(iter(_turn_failures)))


def _failed_turn(goal_id, reply) -> bool:
    """True when ``reply`` is not the turn's result (_turn_failure), recording
    why for dispatch_failure_reason(goal_id) and is_transient_deferral(goal_id).

    dispatch_goal used to return a failed turn's sentence as the goal's
    response, so its callers counted it as work: a parallel subtask was
    marked COMPLETED and unblocked its dependents, the daemon cleared the
    goal's backoff, and a goal whose every turn failed (every hosted call
    402 on central, 2026-09-14) was dispatched again each tick with no
    backoff.  A paused turn's sentence was counted the same way (review of
    96a9ca9f8: one-shot dispatches recorded it as their result).
    dispatch_goal now returns None for both, which every caller treats as
    no result; the reason says whether to retry later."""
    reason = _turn_failure(reply)
    if reason is None:
        return False
    _record_turn_failure(goal_id, reason)
    held = reason.startswith(_DEFERRED_PREFIX)
    (logger.info if held else logger.warning)(
        f"Goal {goal_id}: {reason[:140]!r}; no response returned")
    return True


def dispatch_failure_reason(goal_id) -> Optional[str]:
    """Why the latest dispatch_goal for ``goal_id`` returned None (its turn
    failed, stopped or never started), or None.  Read once, from the thread
    that dispatched: the entry is removed.  A held turn's reason keeps its
    'deferred:' marker; plain_reason gives the words to show a person."""
    with _turn_failures_lock:
        return _turn_failures.pop(_failure_key(goal_id), None)


def plain_reason(reason) -> Optional[str]:
    """``reason`` in the words a person reads: without the internal
    'deferred:' marker that tells is_transient_deferral a turn was held, not
    failed.  For every reader that shows a reason (the marketplace's
    'Distribution failed: ...', the MCP tool's error, the hive worker's
    idle line), so the same wait reads one way everywhere (review of
    4642245a7, NF4).  Empty stays as it is."""
    if not reason:
        return reason
    text = str(reason)
    if text.startswith(_DEFERRED_PREFIX):
        text = text[len(_DEFERRED_PREFIX):].strip()
    return text


# Where the latest dispatch_goal for a goal went: 'hive' (handed to the
# coordinator; whichever worker claims the task runs it later) or 'local'
# (the turn ran here before dispatch_goal returned).  The daemons' completion
# gate needs it: a hive handoff returns before any work exists, so "this
# dispatch spent no spark" is not a noop for it
# (agent_daemon._settle_dispatched_goal).  Keyed like _turn_failures, by goal
# AND thread, and cleared at the start of every dispatch_goal call.
_dispatch_routes: Dict[tuple, str] = {}
# The last route logged per goal, so a goal that moves between the hive and
# this node says so once, not every tick.  Measured 2026-10-09/10 on the
# owner's desktop: goals resumed 22-36 minutes late, and no line said which
# way their dispatches went (R1, fix-all-log-observed-issues).
_routes_logged: Dict[str, str] = {}


def _record_route(goal_id, route, why='') -> None:
    with _turn_failures_lock:
        _dispatch_routes[_failure_key(goal_id)] = route
        while len(_dispatch_routes) > _TURN_FAILURES_MAX:
            _dispatch_routes.pop(next(iter(_dispatch_routes)))
        was = _routes_logged.get(str(goal_id))
        _routes_logged[str(goal_id)] = route
        while len(_routes_logged) > _TURN_FAILURES_MAX:
            _routes_logged.pop(next(iter(_routes_logged)))
    if was != route:
        logger.info(f"Goal {goal_id}: dispatched "
                    f"{'to the hive' if route == 'hive' else 'here'}"
                    f"{f' ({why})' if why else ''}; was "
                    f"{was or 'not dispatched yet'}")


# The LLM provider host the latest dispatch_goal for a goal used (the
# configured expert's endpoint, or this node's own backend), keyed like
# _turn_failures by goal AND thread, cleared with them.  is_transient_deferral
# reads it: a goal waits only for the provider ITS turn used.
_dispatch_hosts: Dict[tuple, str] = {}


def _record_dispatch_host(goal_id, host) -> None:
    with _turn_failures_lock:
        _dispatch_hosts[_failure_key(goal_id)] = host
        while len(_dispatch_hosts) > _TURN_FAILURES_MAX:
            _dispatch_hosts.pop(next(iter(_dispatch_hosts)))


def _dispatched_host(goal_id) -> Optional[str]:
    """The provider host the latest dispatch_goal for ``goal_id``, from this
    thread, used; None when it recorded none."""
    with _turn_failures_lock:
        return _dispatch_hosts.get(_failure_key(goal_id))


def handed_to_hive(goal_id) -> bool:
    """True when the latest dispatch_goal for ``goal_id``, from this thread,
    handed the goal to the hive rather than running its turn here."""
    with _turn_failures_lock:
        return _dispatch_routes.get(_failure_key(goal_id)) == 'hive'


def speculative_turn_result(goal_id, spec) -> Optional[str]:
    """What dispatch_goal would have returned for a goal whose turn the
    speculative dispatcher ran: the turn's reply, or None when it is no
    result, with the reason kept for dispatch_failure_reason and
    is_transient_deferral as dispatch_goal keeps its own.

    SpeculativeDispatcher.dispatch_speculative runs the fast model's /chat
    turn before it returns ``{'response': reply, ...}``; only the expert runs
    after.  The daemon's speculative branch used to discard that reply and
    settle the goal as a handoff.  Measured on central 2026-10-17
    18:35-18:49Z: every fast turn answered OpenRouter's 400, and 18 goals were
    completed anyway, 1.5 s after their dispatch, on the 4 spark the expert
    reservation adds before any work exists.

    The rule is dispatch_goal's own (_failed_turn): a failed turn's sentence
    is 'turn failed', a turn paused for the person is held ('deferred:').  An
    empty reply is a failed turn too: the fast /chat call itself failed (a
    401, a timeout).  _dispatch_to_model swallows that cause, so the reason
    names the model, which is what an operator has to look at; 'error' is
    set when dispatch_speculative refused or raised, and when the turn was
    still running at the end of its whole-turn wait (``still_running``).
    That one is a failed turn too, struck like any other: held without a
    strike, a goal whose turns never end was dispatched again every tick
    with nothing to stop it, each time starting another turn on a
    conversation still busy (review of 313ff63fc, M2).  The turn ran on
    this node, so the route is 'local'.
    """
    _clear_turn_record(goal_id)
    _record_route(goal_id, 'local', 'the speculative fast model ran it')
    spec = spec if isinstance(spec, dict) else {}
    reply = spec.get('response')
    if not isinstance(reply, str) or not reply.strip():
        why = spec.get('error') or (
            f"the fast model {spec.get('fast_model') or '(unnamed)'} "
            f"returned no reply")
        _record_turn_failure(goal_id, f'turn failed: {why}')
        logger.warning(f"Goal {goal_id}: speculative turn gave no reply "
                       f"({why}); no response returned")
        return None
    return None if _failed_turn(goal_id, reply) else reply


def _hive_run_open(coordinator, goal_id) -> Optional[bool]:
    """Does the goal's task set in the coordinator still hold work: a task
    that is not in a terminal state (TaskStatus.is_terminal_state, the
    ledger's own rule)?  None when the coordinator cannot say."""
    try:
        from agent_ledger.core import TaskStatus
        progress = coordinator.get_goal_progress(str(goal_id))
        if not isinstance(progress, dict) or progress.get('error'):
            return None
        tasks = progress.get('tasks') or []
        if not tasks:
            return None
        return any(not TaskStatus.is_terminal_state(TaskStatus(t.get('status')))
                   for t in tasks)
    except Exception:
        logger.warning('Could not read the hive task set of goal %s; '
                       'treating the submit as a handoff', goal_id,
                       exc_info=True)
        return None


def _dispatch_provider_host(model_config) -> str:
    """Host of the LLM endpoint this dispatch will use, for the provider
    breaker (#106b b): the expert override's base_url when one is given, else
    this node's own configured backend (model_registry._own_llm_target).  Only
    the host is read — the base_url carries the API key and is never logged."""
    try:
        from core.circuit_breaker import provider_host
        if model_config:
            entry = model_config[0] if model_config else {}
            return provider_host(str((entry or {}).get('base_url') or ''))
        from integrations.agent_engine.model_registry import _own_llm_target
        base_url, _model = _own_llm_target()
        return provider_host(str(base_url or ''))
    except Exception:
        return ''


def local_dispatch_llm_busy() -> bool:
    """True when every local LLM slot is taken, so a dispatch right now would
    only be deferred.

    The fourth of local_chat_dispatch's defer conditions, and the one the
    distributed worker could not ask: measured live 2026-09-21 on the
    installed build, 18 claims and 18 deferrals in eight minutes, each
    claiming a task, blocking the full five seconds of
    ``_local_llm_semaphore.acquire(timeout=5)``, then deferring, and costing
    the coordinator a claim, a deferral and an undeferral write.

    Asks core.llama_scheduler, the node's one admission controller for the
    local model: it already knows the server's real slot count and what holds
    each slot, and it is where every llama call is admitted regardless of
    transport.  Reading it rather than a private counter here means the
    worker and the dispatcher cannot disagree about capacity, and there is no
    second tally to drift or leak.

    Not re-entrant, which is why this only READS.  A slot is keyed by a
    unique token, so acquiring one here would consume a second slot for the
    same logical turn, and on a one-slot node the inner transport acquire
    would then wait out its whole timeout for a slot this function is
    holding.

    Racy by nature and deliberately so: a stale False claims and defers
    exactly as before, a stale True skips one tick.  Fail-OPEN like its three
    siblings -- any read error answers False, "not busy" -- because a
    capacity check must be able to skip a tick and never to wedge the worker.
    """
    try:
        from core.llama_scheduler import get_scheduler
        s = get_scheduler().stats()
        return int(s.get('in_flight', 0)) >= int(s.get('n_slots', 1))
    except Exception:
        return False


def local_dispatch_provider_breaker_open(model_config=None) -> str:
    """The host whose provider breaker is OPEN for this dispatch, else ''.

    The check local_chat_dispatch makes first (#106b b), in one place so the
    distributed worker can ask it BEFORE claim_next_task: a claim the
    dispatcher would only defer costs the coordinator ledger three full
    writes (claim, defer, undefer).  state() is non-consuming: the httpx feed
    stays the sole resolver of the half-open probe.  A check error is '' --
    a breaker-check error must never block a dispatch.
    """
    host = _dispatch_provider_host(model_config)
    return host if _provider_refusing(host) else ''


def _provider_refusing(host) -> bool:
    """Is the provider breaker of ``host`` OPEN?  The one read of it for a
    dispatch (local_dispatch_provider_breaker_open) and for judging a turn
    (is_transient_deferral).  state() is non-consuming: the httpx feed
    stays the sole resolver of the half-open probe, and HALF_OPEN reads as
    not refusing, so one turn goes through.  A check error is False: a
    breaker-check error must never block a dispatch.  The read itself is
    core.circuit_breaker.provider_refusing, which a turn's model list
    (with_local_fallback) asks too."""
    try:
        from core.circuit_breaker import provider_refusing
        return provider_refusing(host)
    except Exception:
        logger.debug('provider-breaker check failed; not blocking the '
                     'dispatch', exc_info=True)
        return False


# Concurrency ceiling for autonomous dispatch — single source both daemons call
# so the policy can't drift (Gate-2/4).  The 2026-06-13 sluggishness: agent_daemon
# AND coding_daemon each dispatched up to HEVOLVE_*_MAX_CONCURRENT (default 10)
# concurrent CREATE pipelines while the user was away; on a 16-core desktop that
# + the UI webview pinned every core for minutes (user had to kill Nunba).
# should_yield_to_user() reason #3 is — by the #60 external-CPU design —
# deliberately blind to our OWN cpu, so it never bounds the swarm; this cap must.
_DEFAULT_AUTONOMOUS_CORE_RESERVE = 6   # cores kept free for the UI compositor + a live chat turn
_CORES_PER_PIPELINE = 4                # ~logical cores a CREATE pipeline (4B client + autogen + tool subproc) uses


def max_autonomous_concurrency(env_cap, cores=None, reserve=None) -> int:
    """Cap concurrent autonomous dispatches to leave CPU headroom for the user.

    Returns ``min(env_cap, headroom)`` where ``headroom = (cores - reserve) //
    _CORES_PER_PIPELINE``, floored at 1 so the flywheel always makes progress.
    A many-core server keeps its full env cap; a desktop is bounded to 1-2 so the
    autonomous swarm never pegs every core (the 2026-06-13 incident).  Applied on
    top of the existing throttle/override math, NOT in place of it — a pure
    additional ceiling.

    Env: ``HEVOLVE_AUTONOMOUS_CORE_RESERVE`` (default 6).  ``cores``/``reserve``
    args exist for deterministic tests.
    """
    try:
        if reserve is None:
            reserve = int(os.environ.get('HEVOLVE_AUTONOMOUS_CORE_RESERVE',
                                         str(_DEFAULT_AUTONOMOUS_CORE_RESERVE)))
        if cores is None:
            cores = os.cpu_count() or 4
        headroom = max(1, (cores - reserve) // _CORES_PER_PIPELINE)
        return max(1, min(int(env_cap), headroom))
    except Exception:
        return max(1, int(env_cap))


def should_yield_to_user() -> bool:
    """Single canonical gate every background daemon must call.

    Returns True when the daemon must skip its tick / iteration
    (yield CPU, GIL, LLM, GPU to the user-facing path).  Three
    independent yield reasons:

    1. ``is_user_recently_active()`` — user chatted in the last 10
       minutes or a CREATE pipeline is running.
    1b. ``ResourceGovernor.user_present()`` — a person is AT THE DESK:
       the governor's live monitor last read the OS idle probe (the
       compositor's input-alive heartbeat on HART OS, GetLastInputInfo
       on Windows, IOHIDSystem on macOS) as not idle. Chatting is not
       the only way to be present; clicking around the desktop is the
       common one, and it was invisible here until 2026-09-24. Reason
       #3 was supposed to cover it (ACTIVE mode -> throttle 0.05) but
       ACTIVE_CPU_LIMIT has been 0.50 by default, above the 0.3 floor,
       so it never fired for presence. Measured on generation 11 of the
       Samsung box: llama calls once a minute through seven minutes of
       continuous input, 94 C, 1.1 GHz, press p50 600-1500 ms. A governor
       with no live monitor answers False, so a process that never
       started one keeps the old behaviour instead of stalling.
    2. ``model_lifecycle.get_system_pressure().throttle_factor < 0.1``
       — VRAM/CPU pressure is so high the LLM throttle factor has
       collapsed; running another LLM call would saturate the
       system and starve the user.
    3. ``ResourceGovernor.get_throttle() < 0.3`` — generic CPU/RAM
       pressure that is NOT LLM-shaped (e.g., a runaway Python loop,
       a hammering background daemon, OS-level memory pressure).
       The governor combines its mode (ACTIVE/IDLE/SLEEP), the
       model_lifecycle pressure, AND its own per-process pressure
       calc into a single 0.0-1.0 throttle factor (see
       ``core.resource_governor._calculate_throttle``).  Below 0.3
       means "the system is hot enough that user-facing latency is
       at risk" — daemons must yield even if the LLM-specific
       throttle is fine.  Captures the case the user flagged
       2026-05-10: coding_daemon's autogen turns burning CPU/GIL
       while the user was actively chatting, model_lifecycle's
       LLM-only pressure didn't see it, gate passed, system slowed.

    All three checks are best-effort — failure to import / read any
    signal returns False (don't block daemons on a missing module).
    The function is the single source of truth for daemon yield
    semantics: ``agent_daemon._tick``,
    ``agent_daemon._proactive_hive_tick``,
    ``hive_benchmark_prover._continuous_loop``, and
    ``coding_daemon._tick`` all consult it, so adding a fourth
    yield reason (e.g. battery-saver mode, network-pressure)
    means editing exactly this function — no per-daemon copy-paste.
    """
    # The person reasons (#0 and #1b) come from person_using_the_machine, the
    # one definition the between-steps pause asks too.
    person = person_using_the_machine()
    # Reason #0 — a user-facing request is in flight RIGHT NOW (finer + higher
    # priority than the 10-min "recently active" window below).  Background LLM
    # work must never steal the shared model mid-turn; the daemon's starvation
    # override also refuses to fire while this is set (see agent_daemon._tick).
    reason = 'foreground_request' if person == 'foreground_request' else None
    # Reason #1 — user recently active (is_user_recently_active stays the
    # single source; we only LABEL which sub-condition fired).
    if reason is None:
        try:
            if is_user_recently_active():
                reason = ('create_in_flight' if _active_create_sessions > 0
                          else 'user_active')
        except Exception:
            logger.debug('yield gate: user-activity check failed',
                         exc_info=True)
    # Reason #1b — a person at the desk.
    if reason is None and person == 'user_present':
        reason = 'user_present'
    # Reason #2 — LLM throttle collapsed under VRAM/CPU pressure.
    if reason is None:
        try:
            from integrations.service_tools.model_lifecycle import (
                get_model_lifecycle_manager)
            _pressure = get_model_lifecycle_manager().get_system_pressure()
            if _pressure.get('throttle_factor', 1.0) < 0.1:
                reason = 'model_pressure'
        except Exception:
            logger.debug('yield gate: model-pressure check failed',
                         exc_info=True)
    # Reason #3 — generic resource-governor throttle (now driven by
    # EXTERNAL cpu, so our OWN idle-compute work no longer trips this).
    if reason is None:
        try:
            from core.resource_governor import get_governor
            _gov = get_governor()
            if _gov is not None and _gov.get_throttle() < _GATE_THROTTLE_FLOOR:
                reason = 'governor_throttle'
        except Exception:
            logger.debug('yield gate: governor throttle check failed',
                         exc_info=True)
    _note_yield_reason(reason)
    return reason is not None


# Register this gate as the canonical one for ``core/`` background loops, which
# must NOT import ``integrations/`` (layering: integrations -> core OK, core ->
# integrations BANNED).  Inversion of control mirroring ``core.foreground``'s
# ``set_genuine_check`` — ``core.foreground.should_yield_to_user`` then proxies
# here.  Best-effort: if ``core.foreground`` is unavailable the core accessor
# simply fails open (returns False), so nothing breaks.
try:
    from core.foreground import set_yield_gate as _set_yield_gate
    _set_yield_gate(should_yield_to_user)
except Exception:
    logger.debug('core.foreground yield-gate registration failed; the core '
                 'accessor fails open', exc_info=True)


def _notify_watchdog_llm_start() -> Optional[str]:
    """Tell the watchdog the current thread is blocked on a legitimate LLM call.

    The watchdog will extend the heartbeat threshold for threads marked
    'in_llm_call' instead of restarting them.  Returns the registered name
    it marked, or None when it marked none; hand it to
    _notify_watchdog_llm_end.
    """
    try:
        from security.node_watchdog import get_watchdog
        wd = get_watchdog()
        if not wd:
            return None
        thread_name = threading.current_thread().name
        # Match by thread name — works for all daemon threads
        if wd.is_registered(thread_name):
            wd.mark_in_llm_call(thread_name)
            return thread_name
        # Partial match (thread name might have suffix like 'agent_daemon-1')
        for name in wd.registered_names():
            if name in thread_name:
                wd.mark_in_llm_call(name)
                return name
        # Fallback: in-process/bundled mode — dispatch runs on a
        # different thread (e.g. Flask worker). Mark the calling daemon
        # via threadlocal source hint if available.
        try:
            from hartos.threadlocal import get_task_source
            source = get_task_source()
            if source and wd.is_registered(source):
                wd.mark_in_llm_call(source)
                return source
        except Exception:
            logger.debug('watchdog task-source lookup failed', exc_info=True)
    except Exception:
        logger.debug('watchdog LLM-start marker failed', exc_info=True)
    return None


def _notify_watchdog_llm_end(name: Optional[str] = None) -> None:
    """Clear the LLM-call mark ``name`` (what _notify_watchdog_llm_start
    returned) and heartbeat that thread, and only that one.  None: nothing
    was marked, nothing to do.

    It used to clear every registered thread's mark and heartbeat them all,
    so any turn's end hid a thread that had frozen meanwhile.  Replayed over
    central's turn ends on 2026-11-12 (review of 313ff63fc, M1), a frozen
    thread with a 600 s threshold was restarted after 11,676 s instead of
    606 s, and with the real watchdog one turn's end restarted a coding
    daemon mid-call by clearing its mark."""
    if not name:
        return
    try:
        from security.node_watchdog import get_watchdog
        wd = get_watchdog()
        if wd:
            wd.clear_llm_call(name)
            wd.heartbeat(name)
    except Exception:
        logger.debug('watchdog LLM-end marker clear failed', exc_info=True)


def _get_distributed_coordinator(create: bool = True):
    """Get the shared DistributedTaskCoordinator if Redis is reachable.

    Returns None when Redis is unavailable — caller falls back to local.
    No separate mode flag needed: if Redis exists, distribute.
    ``create=False``: only one this process already has, never a new one
    (api.current_coordinator).
    """
    try:
        from integrations.distributed_agent.api import (
            _get_coordinator, current_coordinator)
        return _get_coordinator() if create else current_coordinator()
    except Exception as e:
        logger.debug(f"Distributed coordinator unavailable: {e}")
        return None


def _has_hive_peers() -> bool:
    """Is another node live on the hive: a peer_nodes row other than this
    node's own, 'active', and heard from within the gossip stale threshold?

    Distribution only makes sense when another node can pick the work up;
    otherwise the goal runs here.  "Live" is the peer code's own rule
    (GossipProtocol.stale_threshold: its health round marks a row 'stale'
    past that age, and _never_challenged_live_peers reads the same
    horizon).  Counting every 'active' row, with this node's own row
    assumed to be one of them, counted rows the health round had not aged
    yet: measured on central 2026-11-18, 4 'active' rows (central and three
    private 192.168.x peers) sent every earning goal to the hive, and 63 of
    63 claims were central's own worker.  An unreadable table is no hive.
    """
    try:
        from datetime import datetime, timedelta
        from integrations.social.models import db_session, PeerNode
        from integrations.social.peer_discovery import get_peer_discovery
        gossip = get_peer_discovery()
        horizon = datetime.utcnow() - timedelta(
            seconds=int(gossip.stale_threshold))
        with db_session(commit=False) as db:
            return db.query(PeerNode).filter(
                PeerNode.status == 'active',
                PeerNode.last_seen >= horizon,
                PeerNode.node_id != gossip.node_id,
            ).count() > 0
    except Exception as e:
        logger.warning("Could not count live hive peers (%s); the goal runs "
                       "here", e)
        return False


def _decompose_goal(prompt: str, goal_id: str, goal_type: str,
                    user_id: str) -> List[Dict]:
    """Decompose a goal into distributable sub-tasks.

    Checks AgentGoal.context for explicit subtask definitions:
        {"tasks": [...], "parallel": true/false}

    When subtasks are present, uses SmartLedger to create a proper
    dependency graph (parallel fan-out or sequential chain).
    Falls back to single-task decomposition when no subtasks defined.
    """
    try:
        from .parallel_dispatch import (
            extract_subtasks_from_context, decompose_goal_to_ledger)

        subtask_defs = extract_subtasks_from_context(goal_id)
        tasks, _ledger = decompose_goal_to_ledger(
            prompt, goal_id, goal_type, user_id, subtask_defs)
        return tasks
    except Exception:
        logger.debug('ledger decomposition unavailable for goal %s; using a '
                     'single task', goal_id, exc_info=True)

    # capabilities are NOT goal types.  A worker claims a task only when one
    # of the names here is in its own advertised set
    # (worker_loop._detect_capabilities), so demanding a goal_type that is not
    # also a capability name — hive_growth, hive_training, autoresearch,
    # thought_experiment, … — makes the task unclaimable by every node that
    # exists.  Demand it only when it is genuinely a capability; otherwise
    # demand nothing, which is the truth: these goals need no special hardware
    # or credential, just a worker.
    from core.constants import HIVE_WORKER_CAPABILITIES
    return [{
        'task_id': f'{goal_id}_task_0',
        'description': prompt[:500],
        'capabilities': [goal_type] if goal_type in HIVE_WORKER_CAPABILITIES else [],
    }]


def dispatch_goal_distributed(prompt: str, user_id: str, goal_id: str,
                              goal_type: str = 'marketing') -> Optional[str]:
    """Submit a goal to the distributed task coordinator.

    The goal is decomposed into sub-tasks, published to shared Redis,
    and worker nodes across the hive will claim and execute them.

    Returns:
        goal_id string on success, None on failure
    """
    coordinator = _get_distributed_coordinator()
    if not coordinator:
        logger.warning(f"Distributed dispatch failed: coordinator unavailable, "
                       f"falling back to local for {goal_type} goal {goal_id}")
        return None

    tasks = _decompose_goal(prompt, goal_id, goal_type, user_id)

    # A continuous goal's hive task is re-armed after every finished run
    # (owner decision 2026-09-13), and submit_goal can only do that if told.
    # Same read-only goal lookup dispatch_goal already does for its guardrail
    # checks.  A failed lookup means "not continuous": a missed re-arm, never
    # a wrong one.
    continuous = False
    # A hive run of this goal handed off earlier and not yet settled: the
    # daemon's completion gate marks it (spark_at_handoff) and clears the mark
    # when it settles the run.
    run_awaiting = False
    try:
        from integrations.social.models import db_session, AgentGoal
        with db_session(commit=False) as _cdb:
            _crow = _cdb.query(AgentGoal).filter_by(id=goal_id).first()
            _ccfg = (_crow.config_json or {}) if _crow is not None else {}
            continuous = bool(_ccfg.get('continuous'))
            run_awaiting = _ccfg.get('spark_at_handoff') is not None
    except Exception as _cerr:
        logger.debug(f"continuous lookup failed for goal {goal_id}: {_cerr}")

    # The context goes to the shared coordinator ledger and to gossip peers:
    # other people's nodes.  A real user id must not (owner's egress ruling,
    # 2026-09-26), so the ``user_id`` slot carries an opaque per-goal handle
    # this node maps back (integrations.distributed_agent.requesters): its own
    # worker runs the task as the person, and the contribution notification
    # reaches them.  A remote worker runs under the handle; it has no such
    # user either way.  source_node is this node's canonical id (the one the
    # worker claims as), never the shared literal 'unknown'; a re-dispatch
    # rewrites both onto a task set already in the ledger
    # (DistributedTaskCoordinator._refresh_requester).
    from integrations.distributed_agent.requesters import (
        requester_handle, this_node_id)
    context = {
        'goal_type': goal_type,
        'user_id': requester_handle(goal_id, user_id),
        'prompt': prompt,
        'source_node': this_node_id(),
        'task_source': 'hive',
        'continuous': continuous,
    }

    try:
        distributed_goal_id = coordinator.submit_goal(
            objective=prompt[:200],
            decomposed_tasks=tasks,
            context=context,
            goal_id=str(goal_id),  # STABLE id → re-dispatch dedups, no ledger flood
            # A task held because its turn waits on its person's card stays
            # held while the card is open (review of 6182b632a: released
            # every tick, it cost a turn and three ledger saves each time).
            ask_state=lambda: goal_plan_card_state(goal_id),
        )
        # submit_goal dedups a goal it has seen onto the task set it already
        # holds, and re-opens that set only for a continuous goal.  For any
        # other goal whose set is finished the submit did nothing, yet its id
        # came back as if work had been handed off: measured on the owner's
        # desktop 2026-10-10, two self-heal goals were "submitted" every 30 s
        # into a set completed on 09-15, and the worker had nothing to claim.
        # A finished set is a handoff only while the daemon still has to
        # settle the run that finished it; otherwise nothing went to the hive
        # and the goal runs here, through the same fallback as a failed submit.
        if (not run_awaiting
                and _hive_run_open(coordinator, distributed_goal_id) is False):
            logger.info(f"Goal {goal_id}: its hive task set is finished and "
                        f"no run of it is waiting to be settled, so nothing "
                        f"was handed to the hive")
            return None
        logger.info(f"Distributed dispatch: goal {goal_id} submitted as "
                    f"{distributed_goal_id} with {len(tasks)} tasks")
        return distributed_goal_id
    except Exception as e:
        logger.warning(f"Distributed dispatch error for {goal_type} goal {goal_id}: {e}")
        return None


def goal_plan_card_state(goal_id) -> Optional[str]:
    """The state of the approval card the plan of ``goal_id``'s agent waits
    on, as THIS node holds it: person_ask.ask_state's status ('open' while
    unanswered; 'answered', 'dismissed', 'expired' or 'not_found' once it is
    not) for the ask held in the plan staged under the goal's prompt id
    (prompt_id_for_goal, in the recipe prompts dir hartos.helper writes to;
    hart_intelligence_entry._hold_for_the_creator writes the hold).  'open'
    is exactly when the goal's turn answers only "Waiting for the person:
    ... is waiting on the card" (_held_plan_turn).  None when this node
    holds no such card: no staged plan or no hold, as for a card filed on a
    peer or a wait that is not a card (a REUSE step waiting on a chat
    reply), which this node cannot show is still asked.  Read-only; raises
    when the stores cannot be read (the caller decides what that means)."""
    from integrations.agent_engine import person_ask
    hold = _plan_hold(goal_id)
    if not isinstance(hold, dict) or not hold.get('ask_id') or not hold.get('asked'):
        return None
    return person_ask.ask_state(hold['ask_id'], hold['asked']).get('status') or None


def _plan_hold(goal_id):
    """The hold of the plan staged under ``goal_id``'s prompt id
    (prompt_id_for_goal, in the recipe prompts dir), else None: the card the
    goal's plan waits on.  The one reader of it (goal_plan_card_state,
    goal_waits_on_card).  Raises when the store cannot be read."""
    from core.platform_paths import get_recipe_prompts_dir
    from core.prompt_files import staged_plan
    return (staged_plan(os.path.abspath(get_recipe_prompts_dir()),
                        prompt_id_for_goal(goal_id)) or {}).get('hold')


def goal_waits_on_card(ask_id) -> bool:
    """Whether a goal waiting for its person (the coordinator's
    goals_waiting_for_a_person) waits on card ``ask_id``: its plan's hold
    (_plan_hold) is that ask.  The third hold person_ask.is_held reads
    (design_1125 A, v4 N3 c).  Only a coordinator this process already has.
    False on any failure, logged."""
    if not ask_id:
        return False
    try:
        coordinator = _get_distributed_coordinator(create=False)
        if not coordinator:
            return False
        for goal_id in coordinator.goals_waiting_for_a_person():
            hold = _plan_hold(goal_id)
            if isinstance(hold, dict) and str(hold.get('ask_id') or '') == str(ask_id):
                return True
        return False
    except Exception as e:
        logger.warning(f"Card {ask_id}: whether a waiting goal holds it could not "
                       f"be read ({e}); it is counted as not held")
        return False


def release_holds_answered(prompt_id) -> int:
    """Give back, the moment its person answers, the hive task a goal kept
    held on its card: person_ask calls this when it records an answer or a
    dismissal of an ask filed under ``prompt_id`` (answer_ask, dismiss_ask).
    The goal whose prompt id that is (prompt_id_for_goal) gets its held
    tasks released through the coordinator's own release, which lets a
    task go only once its card is no longer 'open' (goal_plan_card_state).
    Without this the release waited for the goal's next dispatch, so an
    answer that came after one built a tick late (review of 5d578624a: tick
    11, where both parents built at tick 10).  Once per answer, never per
    tick, and a wait this node does not hold (a peer's card, a chat reply)
    is never touched.  Only a coordinator this process already has.
    Returns how many tasks went back; 0 on any failure, logged."""
    try:
        coordinator = _get_distributed_coordinator(create=False)
        if not coordinator or prompt_id in (None, ''):
            return 0
        released = 0
        for goal_id in coordinator.goals_waiting_for_a_person():
            if prompt_id_for_goal(goal_id) == str(prompt_id):
                released += coordinator.release_held_tasks(
                    goal_id, lambda g=goal_id: goal_plan_card_state(g))
        if released:
            logger.info(f"Prompt {prompt_id}: its person answered; {released} "
                        f"held hive task(s) back in the queue now")
        return released
    except Exception as e:
        logger.warning(f"Prompt {prompt_id}: held hive work not released on its "
                       f"person's answer ({e}); the goal's next dispatch will")
        return 0


def _check_robot_capability_match(goal_type: str, goal_id: str) -> bool:
    """For robot goals, verify this node can handle the task.

    Checks task requirements against local robot capabilities.
    Non-robot goals always pass.  Robot goals without requirements pass.

    Returns True if the node is capable, False if it should be
    dispatched to a more capable peer via distributed dispatch.
    """
    if goal_type != 'robot':
        return True

    try:
        from integrations.social.models import db_session, AgentGoal
        with db_session(commit=False) as db:
            goal = db.query(AgentGoal).filter_by(id=goal_id).first()
            if not goal:
                return True
            config = goal.config_json or {}
            required_caps = config.get('required_capabilities', [])
            if not required_caps:
                return True

            from integrations.robotics.capability_advertiser import (
                get_capability_advertiser,
            )
            adv = get_capability_advertiser()
            score = adv.matches_task_requirements({
                'required_capabilities': required_caps,
                'preferred_form_factor': config.get('preferred_form_factor'),
                'min_payload_kg': config.get('min_payload_kg'),
            })
            if score < 0.5:
                logger.info(
                    f"Robot goal {goal_id} capability mismatch "
                    f"(score={score}), prefer distributed dispatch")
                return False
            return True
    except Exception as e:
        logger.debug(f"Robot capability check skipped: {e}")
        return True


def prompt_id_for_goal(goal_id: str) -> str:
    """Deterministic numeric prompt_id for an autonomous goal.

    SINGLE SOURCE of the goal_id -> prompt_id mapping.  ``dispatch_goal``
    stamps this prompt_id on the /chat pipeline (so the recipe is saved
    under ``{prompt_id}_{flow}_*.json`` and REUSE works on later ticks),
    and the steering bridge (``dashboard_service.inject_instruction`` /
    ``get_agent_chat_tail``) recomputes it to resolve the LIVE GroupChat
    for a goal whose ``AgentGoal.prompt_id`` column is still null (the
    flywheel goals never write it back).  Both callers MUST use this one
    formula or the bridge can't find the running group to steer it.
    """
    import hashlib
    h = int(hashlib.md5(str(goal_id).encode()).hexdigest()[:10], 16) % 100_000_000_000
    return str(max(1, h))


def dispatch_goal(prompt: str, user_id: str, goal_id: str,
                  goal_type: str = 'marketing',
                  model_config: list = None) -> Optional[str]:
    """Send a goal prompt through the existing /chat pipeline.

    Uses autonomous=True so Phase 1 (gather_info) runs without
    human interaction — the LLM generates the agent config itself.

    GUARDRAILS enforced: GuardrailEnforcer.before_dispatch() + after_response().

    When Redis is reachable and hive peers exist, goals are automatically
    submitted to the shared DistributedTaskCoordinator. Worker nodes
    across the hive claim and execute them. Falls back to local /chat
    when the coordinator is unavailable or no peers exist.

    For robot goals: capability matching ensures the task goes to a
    node with the right hardware (locomotion, manipulation, sensors).

    Args:
        prompt: The goal prompt (from build_prompt)
        user_id: The agent's user_id
        goal_id: The goal identifier
        goal_type: Goal type prefix for prompt_id
        model_config: Optional per-dispatch config_list override

    Returns:
        Response text or None on failure

    The spark the budget gate reserves for the turn is given back when the
    turn ends, however it ends (answered, failed, deferred, refused after
    the reservation, raised): the reservation is a pre-check, not work.
    Every caller is covered, the daemons and the stdio MCP server alike.
    """
    try:
        from integrations.agent_engine.budget_gate import (
            release_goal_reservations, reservation_holder)
    except ImportError:
        release_goal_reservations = reservation_holder = None
    holder = (reservation_holder('dispatch_goal', uuid.uuid4().hex[:12])
              if reservation_holder is not None else None)
    try:
        return _dispatch_goal_turn(prompt, user_id, goal_id, goal_type,
                                   model_config, holder)
    finally:
        if release_goal_reservations is None:
            logger.debug('budget_gate not importable; nothing to give back '
                         'for goal %s', goal_id)
        else:
            release_goal_reservations(goal_id, holder=holder)


def _dispatch_goal_turn(prompt: str, user_id: str, goal_id: str,
                        goal_type: str, model_config: Optional[list],
                        holder: str) -> Optional[str]:
    """dispatch_goal's turn.  ``holder`` names its budget reservation, which
    dispatch_goal gives back when this returns or raises."""
    # A failure reason and a route describe this call only
    # (dispatch_failure_reason, handed_to_hive).
    _clear_turn_record(goal_id)

    # The lane this goal's turns run on (owner policy 2026-10-12): a goal that
    # earns is revenue work and may use the expert model; registered by the
    # daemon request id BOTH dispatch paths carry (local_chat_dispatch and the
    # HTTP self-POST both name the turn daemon_request_id(goal_id)), before the
    # budget gate so the gate can read it.  /chat leaves the node's own daemon
    # turn alone (core.request_lane.register_chat_lane), so this stands.
    try:
        from core.llm_outbound_logger import register_request_lane, LANE_REVENUE
        if is_revenue_goal_type(goal_type):
            register_request_lane(daemon_request_id(goal_id), LANE_REVENUE)
    except Exception as _lane_err:
        logger.debug(f"lane not registered for goal {goal_id}: {_lane_err}")

    # BUDGET GATE: check goal budget + platform affordability before dispatch
    try:
        from integrations.agent_engine.budget_gate import pre_dispatch_budget_gate
        bg_allowed, bg_reason = pre_dispatch_budget_gate(goal_id, prompt,
                                                         holder=holder)
        if not bg_allowed:
            logger.warning(f"Dispatch blocked by budget gate for {goal_type} goal {goal_id}: {bg_reason}")
            _record_turn_failure(goal_id, f'the budget gate held it: {bg_reason}')
            return None
    except ImportError:
        logger.warning('budget_gate not importable; goal %s dispatched without '
                       'the budget check', goal_id)

    # TOOL ALLOWLIST: resolve model tier and attach to dispatch context.
    # Tier is sent to /chat as body['model_tier']; create_recipe uses it
    # to call filter_tools_for_model() when building the agent tool list.
    _dispatch_model_tier = None
    if model_config:
        try:
            from integrations.agent_engine.model_registry import model_registry
            first_model = model_config[0].get('model', '') if model_config else ''
            if first_model:
                # get_model: the registry has no get(), and the AttributeError
                # was swallowed below, so no override ever carried its tier.
                backend = model_registry.get_model(first_model)
                if backend is not None:
                    _dispatch_model_tier = backend.tier
                    if _dispatch_model_tier:
                        logger.info(f"Dispatch model tier: {_dispatch_model_tier.value} "
                                    f"for {goal_type} goal {goal_id}")
        except Exception:
            # Model registry unavailable — no tier restriction
            logger.debug('model registry unavailable for goal %s; no tier '
                         'restriction', goal_id, exc_info=True)

    # GUARDRAIL: full pre-dispatch gate (fail-closed: block if guardrails unavailable)
    # Pass the goal dict so before_dispatch's goal-specific checks
    # (constitutional, ethos, require_consent — #698) actually run on this
    # path; prompt-only here left those checks dormant for dispatch_goal.
    #
    # The requester the gate asks for consent is the goal's OWNER
    # (core.event_attribution.goal_owner_user_id), the person agent_daemon's
    # own gate names too, never this function's user_id: the daemon
    # dispatches with agent['user_id'], an agent account, which can neither
    # grant consent nor see the ask.  Measured on the owner's desktop
    # 2026-11-04/05: every consent-flagged seeded goal was refused here 44
    # times ("pending request filed") although the owner had granted
    # data_access and the daemon's gate had passed them, and 25 agent
    # accounts held pending requests nobody could answer.  A seeded goal
    # names no owner, so the gate asks the boot owner (HEVOLVE_OWNER_USER_ID).
    _guard_goal_dict = None
    _consent_requester = None
    # The same read says whether the turn may use the owner's expert: the
    # goal's OWN type, kept only for a goal that is the node's own
    # (_org_goal).  The goal_type argument defaults to 'marketing', so a
    # caller naming none would otherwise earn its turn the expert (second
    # review of 865afa851, M2).  No row, or a row that cannot be read: None.
    _expert_goal_type = None
    try:
        from integrations.social.models import db_session, AgentGoal
        with db_session(commit=False) as _gdb:
            _grow = _gdb.query(AgentGoal).filter_by(id=goal_id).first()
            if _grow is not None:
                _guard_goal_dict = _grow.to_dict()
                from core.event_attribution import goal_owner_user_id
                _consent_requester = goal_owner_user_id(_grow)
                _expert_goal_type = expert_goal_type(_grow, _gdb)
    except Exception as _gerr:
        logger.debug(f"Goal row unavailable for guardrail checks "
                     f"({goal_id}): {_gerr}")
    try:
        from security.hive_guardrails import GuardrailEnforcer
        allowed, reason, prompt = GuardrailEnforcer.before_dispatch(
            prompt, goal_dict=_guard_goal_dict, user_id=_consent_requester)
        if not allowed:
            logger.warning(f"Dispatch blocked for {goal_type} goal {goal_id}: {reason}")
            _record_turn_failure(goal_id, f'the guardrails refused it: {reason}')
            return None
    except ImportError:
        logger.error("CRITICAL: hive_guardrails not available — blocking dispatch")
        _record_turn_failure(goal_id, _NO_GUARDRAILS)
        return None

    # AUDIT LOG: record goal dispatch
    try:
        from security.immutable_audit_log import get_audit_log
        get_audit_log().log_event(
            'goal_dispatched', actor_id=user_id,
            action=f'dispatch {goal_type} goal {goal_id}',
            target_id=goal_id)
    except Exception:
        # Audit is best-effort
        logger.debug('audit log write failed for goal %s', goal_id,
                     exc_info=True)

    # A turn with a model override runs HERE, never on the hive.  The hive
    # task carries no model config (an override's entry can hold a peer's
    # token and is never written to the ledger), so a distributed submit
    # would run the goal on the worker's own model and, since submit_goal
    # dedups onto the existing task set, would not even do that.  Today the
    # one caller that passes model_config is the daemon's expert turn
    # (#106d): with it distributed, the daemon's settle judged an instant
    # "turn" that never ran and parked the goal for a person one tick
    # later, so on a node with peers the expert never got its turn.  ONE
    # decision for both distributed branches below (hartos-3e review of
    # 510392ae4: the robot branch had escaped the guard).
    _can_distribute = not model_config

    # ROBOT: capability-matched dispatch — prefer distributed for hardware mismatches
    _tried_distributed = False
    _why_here = '' if _can_distribute else 'a turn on a named model runs here'
    if _can_distribute and not _check_robot_capability_match(goal_type, goal_id):
        coordinator = _get_distributed_coordinator()
        if coordinator and _has_hive_peers():
            _tried_distributed = True
            result = dispatch_goal_distributed(prompt, user_id, goal_id, goal_type)
            if result is not None:
                _record_route(goal_id, 'hive')
                return result
            _why_here = 'the hive took nothing'
        # Fall through to local if no capable peer found

    # DISTRIBUTED: auto-distribute when coordinator is reachable and hive has peers
    # Skip if robot dispatch already tried distributed (avoid double submission)
    if _can_distribute and not _tried_distributed:
        coordinator = _get_distributed_coordinator()
        if coordinator and _has_hive_peers():
            result = dispatch_goal_distributed(prompt, user_id, goal_id, goal_type)
            if result is not None:
                _record_route(goal_id, 'hive')
                return result
            # Fall through to local dispatch if distributed fails
            logger.info(f"Distributed fallback -> local dispatch for {goal_type} goal {goal_id}")
            _why_here = 'the hive took nothing'
        else:
            _why_here = ('no coordinator' if not coordinator
                         else 'no other active node')

    # A goal that earns runs the turn it runs HERE on the configured expert
    # while the owner's cap and the expert's provider allow
    # (revenue_expert_config).  Chosen after the hive routing above, which
    # stays exactly as it was (review of 865afa851, M2).  A caller that names
    # its model (the daemon's escalation turn) keeps its own choice.  Only
    # the node's own goals, by their own type (_expert_goal_type above).
    if model_config is None:
        model_config = revenue_expert_config(_expert_goal_type)

    # #106b (b): don't start a turn on a provider that is refusing calls.
    # The httpx feed (core.llm_outbound_logger) opens a per-host breaker on
    # 401/402/403 and on a quota spent until its reset, and closes it on a
    # 2xx; this only READS it (state(), which does not consume the half-open
    # probe; the feed is its sole consumer), keyed by the host THIS turn will
    # use.  goal_turn_model is the one rule for that (owner 2026-11-16): the
    # node's own model refusing hands an earning goal of the node's own to
    # the configured expert where it is offered; otherwise no turn, and the
    # reason names the host.  A refusal is a transient wait
    # (is_transient_deferral reads the recorded host), not a failure, so
    # goals hold for the top-up or the reset instead of accruing auto-pause
    # strikes; on central 2026-09-14 every hosted call 402'd and the daemon
    # re-tried every tick.  local_chat_dispatch checks the same breaker again
    # for every caller, the worker included.  The expert was offered or not
    # just above, so no goal type is passed: revenue_expert_config is read
    # once per turn (review of 242654db3, N1: twice doubled its WARNING).
    model_config, _held = goal_turn_model(None, model_config)
    _record_dispatch_host(goal_id, _dispatch_provider_host(model_config))
    if _held:
        _record_turn_failure(goal_id, _held)
        logger.warning(f"Goal {goal_id}: {_held}; not dispatching this tick")
        return None

    # NUMERIC prompt_id (same format as hart_intelligence_entry._next_prompt_id)
    # so it passes the isdigit() check in the adapter and /chat handler.
    # Deterministic from goal_id so the SAME goal always gets the SAME
    # prompt_id across dispatches — enables recipe reuse on later ticks AND
    # lets the steering bridge recompute it to find the live GroupChat.
    prompt_id = prompt_id_for_goal(goal_id)

    body = {
        'user_id': user_id,
        'prompt_id': prompt_id,
        'prompt': prompt,
        'create_agent': True,
        'autonomous': True,
        'casual_conv': False,
        'task_source': 'own',
    }
    if model_config:
        body['model_config'] = model_config
    if _dispatch_model_tier:
        body['model_tier'] = _dispatch_model_tier.value

    # 3-tier dispatch (same as hartos_backend_adapter.py):
    #   Tier 1: Direct in-process import (no ports, no HTTP)
    #   Tier 2: HTTP proxy to backend port
    #   Tier 3: llama.cpp fallback (direct LLM, no agent pipeline)
    resp = None

    # Tier 1: the canonical in-process /chat call.  The adapter resolution,
    # the user-priority gate and the local-LLM semaphore all live in
    # local_chat_dispatch now, so the instruction queue and the distributed
    # worker reach /chat exactly the way this goal path does instead of
    # hand-rolling a raw POST that lands on Nunba's route.
    _record_route(goal_id, 'local', _why_here)
    _status, response = local_chat_dispatch(
        prompt, user_id, prompt_id, daemon_id=goal_id, model_config=model_config)
    if _status == 'deferred':
        _record_turn_failure(goal_id, _LOCAL_TURN_NOT_STARTED)
        return None
    if _status == 'ok' and response:
        # A turn that ran and failed is not retried on Tier 2 in the same call.
        return None if _failed_turn(goal_id, response) else response

    # Tier 2: HTTP proxy to HARTOS backend port
    # Circuit breaker: skip HTTP if server recently unresponsive
    if _cb_is_open():
        logger.info(f"Circuit breaker open — skipping Tier-2 HTTP for goal {goal_id}")
        _record_turn_failure(goal_id, "the turn did not start: this node's own "
                                      "chat service stopped answering, so it is "
                                      "rested for a while")
        return None

    base_url = _local_dispatch_base_url()  # #71: probe live port, not dead 6777

    try:
        # Tagged like Tier 1 (daemon_<goal_id>) so the create pipeline runs the
        # turn AUTONOMOUS; an untagged body reads as a live user (#97).  The
        # turn's own secret rides with the credential: served on another
        # thread, this POST is the node's own turn only by it (#284,
        # core.chat_client.own_http_turn).
        _body = normalize_chat_body(body, daemon_id=goal_id)
        with own_http_turn(_body['request_id'], _internal_auth_headers()) as _headers:
            resp = pooled_post(f'{base_url}/chat', json=_body,
                               headers=_headers, timeout=120)
        if resp.status_code == 200:
            _cb_record_success()
            result = resp.get_json() if hasattr(resp, 'get_json') else resp.json()
            response = result.get('response', '')
            # Before the guardrail and the world-model record: a failed turn
            # is neither a response nor training data.
            if _failed_turn(goal_id, response):
                return None

            # GUARDRAIL: post-response check (fail-closed)
            try:
                from security.hive_guardrails import GuardrailEnforcer
                passed, reason = GuardrailEnforcer.after_response(response)
                if not passed:
                    logger.warning(f"Response filtered for goal {goal_id}: {reason}")
                    _record_turn_failure(
                        goal_id, f'the guardrails withheld the answer: {reason}')
                    return None
            except ImportError:
                logger.error("CRITICAL: hive_guardrails not available — blocking response")
                _record_turn_failure(goal_id, _NO_GUARDRAILS)
                return None

            # GUARDRAIL: coding goals — no merge without constitutional review
            if goal_type == 'coding':
                try:
                    from security.hive_guardrails import ConstitutionalFilter
                    review_dict = {
                        'title': f'Code commit review: {goal_id}',
                        'description': response[:2000],
                        'goal_type': 'coding',
                    }
                    passed, reason = ConstitutionalFilter.check_goal(review_dict)
                    if not passed:
                        logger.warning(
                            f"Coding goal {goal_id} output blocked by "
                            f"constitutional review: {reason}")
                        _record_turn_failure(
                            goal_id, f'the constitutional review withheld the '
                                     f'code change: {reason}')
                        return None
                except ImportError:
                    logger.error("CRITICAL: ConstitutionalFilter not available — blocking coding goal")
                    _record_turn_failure(goal_id, _NO_GUARDRAILS)
                    return None

            # Record to world model (training data for hive intelligence)
            try:
                from .world_model_bridge import get_world_model_bridge
                bridge = get_world_model_bridge()
                bridge.record_interaction(
                    user_id=user_id,
                    prompt_id=prompt_id,
                    prompt=prompt,
                    response=response,
                    goal_id=goal_id,
                )
            except Exception:
                logger.debug('world-model record failed for goal %s',
                             goal_id, exc_info=True)

            return response
        else:
            # Non-200 response — log and queue transient errors for retry
            logger.warning(
                f"Goal dispatch got HTTP {resp.status_code} for {goal_type} "
                f"goal {goal_id}: {resp.text[:200]}")
            _record_turn_failure(
                goal_id, f'the chat service answered HTTP {resp.status_code}')
            if resp.status_code in (429, 500, 502, 503):
                _cb_record_failure()  # Server errors count toward circuit breaker
                try:
                    from .instruction_queue import enqueue_instruction
                    enqueue_instruction(
                        user_id=user_id, text=prompt[:2000], priority=3,
                        tags=[goal_type],
                        context={'goal_id': goal_id, 'goal_type': goal_type,
                                 'queued_reason': f'http_{resp.status_code}'},
                        related_goal_id=goal_id,
                    )
                except Exception:
                    logger.warning('goal %s not re-queued after HTTP %s',
                                   goal_id, resp.status_code, exc_info=True)
    except requests.RequestException as e:
        _cb_record_failure()
        logger.warning(f"Goal dispatch failed for {goal_type} goal {goal_id}: {e}")
        _record_turn_failure(goal_id, f'the chat service could not be reached: {e}')

        # Queue the instruction for later execution when compute becomes available
        try:
            from .instruction_queue import enqueue_instruction
            enqueue_instruction(
                user_id=user_id,
                text=prompt[:2000],
                priority=3,
                tags=[goal_type],
                context={
                    'goal_id': goal_id,
                    'goal_type': goal_type,
                    'queued_reason': f'dispatch_failed: {e}',
                },
                related_goal_id=goal_id,
            )
            logger.info(f"Instruction queued for later: {goal_type} goal {goal_id}")
        except Exception as eq:
            logger.debug(f"Instruction queue unavailable: {eq}")

    return None


def _dispatch_single_instruction(base_url: str, user_id: str, inst,
                                  batch_id: str) -> tuple:
    """Dispatch one instruction via /chat. Returns (instruction_id, response_text, error)."""
    body = {
        'user_id': user_id,
        'prompt_id': f'iq_{batch_id}_{inst.id[:8]}',
        'prompt': inst.text,
        'create_agent': True,
        'autonomous': True,
        'casual_conv': False,
        'task_source': 'own',
    }
    # Canonical in-process route first — the SAME call dispatch_goal makes.
    # This path used to go straight to the HTTP POST below, which on a bundled
    # desktop lands on Nunba's /chat (it reads `text`, we send `prompt`) and
    # was answered 400 "Text is required" every time: 88 failures in one day
    # across the same 8 benchmark shards, re-queued forever because
    # fail_instruction has no attempt cap.
    _status, _text = local_chat_dispatch(
        inst.text, user_id, body['prompt_id'], daemon_id=batch_id,
        native_fallback=False)
    if _status == 'ok' and _text:
        # A failed or paused turn is not the instruction's result
        # (_turn_failure); a pause comes back 'deferred:', which the drain
        # re-queues without spending an attempt.
        _failed = _turn_failure(_text)
        return (inst.id, None, _failed) if _failed else (inst.id, _text[:500], None)
    if _status == 'deferred':
        # A human has the LLM, or it is saturated. NOT a failure: reporting it
        # as one burns an attempt and (once instructions get an attempt cap)
        # would dead-letter healthy work just because the user was typing.
        return (inst.id, None, f'{_DEFERRED_PREFIX} user active or LLM busy')

    try:
        # Same daemon_<batch_id> tag as the in-process call above (#97).
        resp = pooled_post(f'{base_url}/chat',
                           json=normalize_chat_body(body, daemon_id=batch_id),
                           headers=_internal_auth_headers(), timeout=300)
        if resp.status_code == 200:
            result_text = resp.json().get('response', '')
            _failed = _turn_failure(result_text)
            return ((inst.id, None, _failed) if _failed
                    else (inst.id, result_text[:500], None))
        return (inst.id, None, f'HTTP {resp.status_code}')
    except requests.RequestException as e:
        return (inst.id, None, str(e))


def drain_instruction_queue(user_id: str, max_tokens: int = 8000) -> Optional[str]:
    """Pull and execute queued instructions with dependency-aware dispatch.

    Uses SmartLedger's dependency graph to determine execution order:
    - Independent instructions dispatch in parallel (concurrent threads)
    - Dependent instructions wait for prerequisites to complete first

    Execution proceeds in waves:
      Wave 0: all instructions with no dependencies → parallel dispatch
      Wave 1: instructions depending on wave 0 → parallel dispatch
      ...until all waves complete.

    Falls back to single-batch dispatch when SmartLedger is unavailable.

    Called by agent_daemon.py on idle tick, or manually via API.

    Args:
        user_id: User whose queue to drain
        max_tokens: Max tokens across all instructions

    Returns:
        Combined response text, or None if queue empty or all failed
    """
    try:
        from .instruction_queue import get_queue
        q = get_queue(user_id)

        # Acquire drain lock — prevents concurrent drains for same user
        # (daemon tick + API call + another agent all trying simultaneously)
        if not q.acquire_drain_lock():
            logger.info(f"Drain skipped for {user_id}: another drain in progress")
            return None

        try:
            # Try dependency-aware execution plan
            plan = q.pull_execution_plan(max_tokens=max_tokens)
            if plan is None:
                return None

            base_url = _local_dispatch_base_url()  # #71: probe live port, not dead 6777
            all_results = []
            any_success = False

            logger.info(
                f"Draining instruction queue for {user_id}: "
                f"{plan.total_instructions} instructions in "
                f"{len(plan.waves)} waves"
            )

            for wave_idx, wave in enumerate(plan.waves):
                logger.info(
                    f"Wave {wave_idx + 1}/{len(plan.waves)}: "
                    f"{len(wave)} instruction(s)"
                )

                if len(wave) == 1:
                    # Single instruction — dispatch directly (no thread pool overhead)
                    inst = wave[0]
                    iid, result, error = _dispatch_single_instruction(
                        base_url, user_id, inst, plan.batch_id,
                    )
                    if error:
                        # A deferral is not the instruction's fault: the LLM
                        # was busy or a human was using it. Burning an attempt
                        # would dead-letter healthy work because someone was
                        # typing.
                        _transient = str(error).startswith(_DEFERRED_PREFIX)
                        q.fail_instruction(iid, error, transient=_transient)
                        logger.warning(f"Instruction [{iid}] failed: {error}")
                    else:
                        q.complete_instruction(iid, result)
                        all_results.append(result)
                        any_success = True
                else:
                    # Multiple independent instructions — dispatch in parallel.
                    #
                    # Thread safety:
                    # - _dispatch_single_instruction() is a pure HTTP call (no shared state)
                    # - Results collected via as_completed() on the CALLING thread
                    # - q.complete/fail_instruction() acquires q._lock (serialized)
                    # - SmartLedger mutations happen inside q._lock (no separate lock needed)
                    # - File I/O uses atomic write (temp + rename)
                    import concurrent.futures
                    with concurrent.futures.ThreadPoolExecutor(
                        max_workers=min(len(wave), 4),
                    ) as executor:
                        futures = {
                            executor.submit(
                                _dispatch_single_instruction,
                                base_url, user_id, inst, plan.batch_id,
                            ): inst
                            for inst in wave
                        }
                        for future in concurrent.futures.as_completed(futures):
                            iid, result, error = future.result()
                            if error:
                                # Same deferral exemption as the single-
                                # instruction branch above: a busy LLM must
                                # not burn an attempt.
                                _transient = str(error).startswith(_DEFERRED_PREFIX)
                                q.fail_instruction(iid, error,
                                                   transient=_transient)
                                logger.warning(f"Instruction [{iid}] failed: {error}")
                            else:
                                q.complete_instruction(iid, result)
                                all_results.append(result)
                                any_success = True

            if any_success:
                combined = '\n---\n'.join(all_results)
                logger.info(
                    f"Plan {plan.batch_id} completed: "
                    f"{len(all_results)}/{plan.total_instructions} succeeded"
                )
                return combined
            return None
        finally:
            q.release_drain_lock()

    except Exception as e:
        logger.error(f"Queue drain error: {e}")
        return None
