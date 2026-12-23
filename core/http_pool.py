"""
Connection-pooled HTTP session.

Replaces 81+ bare `requests.post()` / `requests.get()` calls across the codebase
with a shared session that reuses TCP connections via keep-alive.

Before: Each HTTP call opens a new TCP connection + TLS handshake.
After:  Connections are pooled and reused (10 pool connections, 20 max per host).

Typical improvement: 40-60% latency reduction on repeated calls to same host.

Retry policy:
  - localhost: 0 retries (dead local services should fail instantly, not block 15s)
  - remote:    2 retries with 0.5s backoff (network can be flaky)
  - pooled_post_once: 0 retries anywhere, for a POST whose effect must not
    happen twice (an agent's message to a person)
"""

import contextlib
import logging
import threading
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger('hevolve_core')

# urllib3.connectionpool emits a WARNING per retry attempt
# ("Retrying ... after connection broken by 'NameResolutionError'")
# which floods the log when central.hevolve.ai is unreachable
# (offline laptop, DNS down, captive portal).  Real connection
# failures still surface via caller try/except handlers (see
# core.superadmin_report._post_report's logger.debug, peer_discovery's
# PeerBackoff exponential backoff, etc.) - urllib3's per-retry
# WARNING is pure noise on top of those.
#
# Downgrading to ERROR keeps genuine connection-pool issues visible
# while silencing the per-retry retry chatter.
logging.getLogger('urllib3.connectionpool').setLevel(logging.ERROR)

# autobahn.asyncio.component emits a WARNING per connect-retry when a
# Crossbar WAMP router isn't running ("Connection failed with OS
# error: ConnectionRefusedError" + "trying transport 0 ws://localhost
# :8088/ws using connect delay 300").  The component's own retry loop
# already implements exponential backoff up to 300s; the per-attempt
# WARNING is informational noise on flat-mode installs that don't run
# Crossbar.  Real session failures still surface via core/platform/
# events.py:_run's "WAMP component exited: %s" warning, which carries
# context (which url, which realm) the autobahn line lacks.  Bumping
# the autobahn logger to ERROR keeps genuine connect-attempt errors
# (e.g. ssl handshake failure on a real Crossbar URL) visible.
logging.getLogger('autobahn.asyncio.component').setLevel(logging.ERROR)
# autobahn.wamp.component (parent module) ALSO emits the connect-error
# traceback at handle_connect_error - separate logger from the
# .asyncio.component child.  Plus txaio.aio formats the traceback at
# its own level.  Without silencing both, the traceback still surfaces
# even when .asyncio.component is at ERROR (the traceback reaches the
# root logger via stderr emit).  Bumping all three keeps the log clean
# on flat installs without Crossbar.
logging.getLogger('autobahn.wamp.component').setLevel(logging.ERROR)
logging.getLogger('autobahn').setLevel(logging.ERROR)
logging.getLogger('txaio').setLevel(logging.ERROR)
# Same logic for asyncio's "socket.send() raised exception" pairs that
# fire alongside the failed Crossbar connect attempts - the underlying
# transport-failure event is already covered by the autobahn warning
# we just silenced; asyncio's transport-level chatter is redundant.
logging.getLogger('asyncio').setLevel(logging.ERROR)

_session = None
_session_lock = threading.Lock()

# Default timeout for all requests (connect, read) in seconds
DEFAULT_TIMEOUT = (3, 15)

# LLM *completion* calls need their own budget.  A 15s read timeout is right
# for health checks and ordinary JSON APIs but is SHORTER THAN A LOCAL 4B
# GENERATION, so any completion inheriting DEFAULT_TIMEOUT cannot succeed —
# it times out, the caller falls into an except branch, and the same work is
# re-issued.  Measured 2026-08-03: every chat turn logged
#   "In except the exception is HTTPConnectionPool(host='127.0.0.1',
#    port=8080): Read timed out. (read timeout=15)"
# exactly 30s (2 x 15s) after "casual conv first call", then a third call
# finally answered — ~110s wall for a one-word reply.
#
# 120s matches what every other LLM-completion call site already hardcodes:
# integrations/agentic_router.py:391, integrations/channels/self_chat.py:149,
# integrations/distributed_agent/worker_loop.py:257,
# integrations/mcp/mcp_server.py:191.  This is the canonical home for that
# number; those four should migrate to it (tracked, not swept into this fix).
# Short timeouts elsewhere (5s federated delta, 10s ComfyUI enqueue) are NOT
# completions and must stay short.
LLM_COMPLETION_TIMEOUT = (3, 120)

# Shared httpx.Client for the autogen/openai LLM path.  Separate from the
# requests Session above (openai uses httpx, not requests).
_llm_httpx_client = None
_llm_httpx_lock = threading.Lock()


def _shared_llm_http_client_class():
    """Build the shared-client class lazily (httpx imported on first use).

    autogen/openai DEEPCOPIES the llm_config — ``ConversableAgent`` copies its
    ``config_list`` per agent, and the REUSE path copies the config when
    rebuilding trained agents.  A plain ``httpx.Client`` is not deep-copyable, so
    once we put the shared client into the config (the GIL fix below) every such
    copy raised:

        Some ERROR IN REUSE RECIPE Please implement __deepcopy__ method for each
        value class in llm_config to support deepcopy

    which crashed REUSE → fell back to (expensive) CREATE → defeated the
    flywheel.  The client is a PROCESS-WIDE SINGLETON (one SSL context + one
    connection pool — the whole point of the fix, and httpx.Client is documented
    thread-safe), so the correct copy semantics are to return the SAME instance,
    never duplicate the pool.  This is the autogen-recommended remedy named in
    the error message itself.
    """
    import httpx

    class _SharedLLMHttpClient(httpx.Client):
        def __deepcopy__(self, memo):
            return self

        def __copy__(self):
            return self

    return _SharedLLMHttpClient


def get_llm_http_client():
    """Return a process-wide shared ``httpx.Client`` for the autogen/openai LLM
    path.  Thread-safe singleton; never closed (lives for the process).

    WHY THIS EXISTS (py-spy diagnosis 2026-06-01): autogen rebuilds the OpenAI
    client on EVERY ``register_for_llm`` (i.e. once per tool registration, via
    ``ConversableAgent.update_tool_signature``).  Each fresh ``openai.OpenAI`` →
    ``httpx.Client`` calls ``httpx.create_ssl_context`` → ``ssl.create_default_
    context(cafile=certifi.where())``, which re-reads + re-parses the entire
    system CA bundle (~150 root certs).  With ~40 core tools per agent and the
    flywheel/coding agents spinning up agents continuously, that CA-bundle reload
    storm was the #1 GIL hog — 56% of GIL-active samples, main process pinned at
    >1 core, and a bare ``hi`` taking ~2m27s before the chat thread could win the
    GIL.  (The LLM endpoint is the LOCAL llama-server over plain HTTP, so the TLS
    setup is pure waste.)

    Passing this ONE client as ``http_client`` in the autogen config_list (see
    ``core.autogen_config.get_autogen_config_list``) makes openai reuse it, so
    the SSL context is built exactly ONCE for the whole process.  ``httpx.Client``
    is safe for concurrent use across the agent worker threads, and a shared
    transport works across different ``base_url``s (openai applies base_url at
    request-build time, not on the client).
    """
    global _llm_httpx_client
    if _llm_httpx_client is not None:
        return _llm_httpx_client
    with _llm_httpx_lock:
        if _llm_httpx_client is not None:
            return _llm_httpx_client
        import httpx
        # Generous transport timeout: openai sets its own per-request timeout on
        # top of this, so it is only a fallback — it must never be tighter than a
        # long local generation, or it would cut streams off.
        # Deepcopy-safe subclass so the config it lives in stays copyable (see
        # _shared_llm_http_client_class for why REUSE deepcopies the config).
        _llm_httpx_client = _shared_llm_http_client_class()(
            timeout=httpx.Timeout(600.0, connect=10.0))
        logger.info(
            "Shared LLM httpx.Client initialized — SSL context built once, "
            "reused across all autogen client rebuilds")
        return _llm_httpx_client


# ── Background-only LLM client (autonomous daemon calls, request_id 'daemon_*')
# ──────────────────────────────────────────────────────────────────────────
# A SEPARATE httpx.Client from the foreground shared client above, used only for
# autonomous background-agent LLM calls.  Its whole reason to exist: it can be
# closed mid-flight — dropping every in-flight background connection — the
# instant a user chat arrives, so llama-server sees the client disconnect, aborts
# those generations, and frees the single local model slot for the user.  The
# foreground shared client is NEVER touched, so a live user turn is byte-for-byte
# unchanged (the GIL fix above stays intact).
#
# verify=False: the only endpoint is the local plain-HTTP llama-server, so there
# is no TLS — and it also skips ssl.create_default_context's CA-bundle parse, the
# very GIL hog get_llm_http_client exists to avoid.  Built lazily, rebuilt fresh
# after each close (the next background call gets a usable client again).
_bg_llm_httpx_client = None
_bg_llm_httpx_lock = threading.Lock()
_bg_cancel_registered = False


def get_bg_llm_http_client():
    """Return the process-wide background-only ``httpx.Client`` for autonomous
    daemon LLM calls.  Closable mid-flight via ``close_bg_llm_http_client`` (wired
    to ``core.foreground``'s cancel registry, fired when a user chat starts).
    Thread-safe; rebuilds a fresh client if the previous one was closed."""
    global _bg_llm_httpx_client, _bg_cancel_registered
    with _bg_llm_httpx_lock:
        if not _bg_cancel_registered:
            # Register the closer ONCE so the 0->1 foreground edge aborts any
            # in-flight background call.  Idempotent + harmless if no client is
            # open, so it never needs unregistering.
            try:
                from core.foreground import register_cancellable
                register_cancellable(close_bg_llm_http_client)
                _bg_cancel_registered = True
            except Exception:
                pass
        if _bg_llm_httpx_client is not None and not _bg_llm_httpx_client.is_closed:
            return _bg_llm_httpx_client
        import httpx
        _bg_llm_httpx_client = _shared_llm_http_client_class()(
            timeout=httpx.Timeout(600.0, connect=10.0), verify=False)
        logger.info("Background LLM httpx.Client initialized (closable for "
                    "foreground preemption)")
        return _bg_llm_httpx_client


def close_bg_llm_http_client() -> None:
    """Close the background LLM client, dropping all its in-flight connections so
    llama-server aborts those generations and frees the slot for the user.

    Idempotent + best-effort: a closed/absent client is a no-op.  Clears the
    singleton so the next background call rebuilds a fresh client (which only
    happens AFTER the foreground turn clears — see the wrapper's yield gate)."""
    global _bg_llm_httpx_client
    with _bg_llm_httpx_lock:
        c = _bg_llm_httpx_client
        _bg_llm_httpx_client = None
    if c is not None:
        try:
            c.close()
        except Exception:
            pass


def get_http_session() -> requests.Session:
    """
    Get or create a connection-pooled requests.Session.
    Thread-safe singleton.
    """
    global _session
    if _session is not None:
        return _session

    with _session_lock:
        if _session is not None:
            return _session

        session = requests.Session()

        # Localhost: zero retries — dead local services should fail instantly.
        # This prevents the retry storm (36 failed TCP connects/min) that kills
        # the system when optional sidecars (MiniCPM:9891, etc.) aren't running.
        local_adapter = HTTPAdapter(
            pool_connections=10,
            pool_maxsize=20,
            max_retries=Retry(total=0),
        )

        # Remote: modest retries with backoff (network can be flaky)
        remote_retry = Retry(
            total=2,
            backoff_factor=0.5,
            status_forcelist=[502, 503, 504],
            allowed_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        )
        remote_adapter = HTTPAdapter(
            pool_connections=10,
            pool_maxsize=20,
            max_retries=remote_retry,
        )

        session.mount('http://localhost', local_adapter)
        session.mount('http://127.0.0.1', local_adapter)
        session.mount('http://', remote_adapter)
        session.mount('https://', remote_adapter)

        # Default headers
        session.headers.update({
            'Content-Type': 'application/json',
        })

        _session = session
        logger.info("HTTP pool initialized (localhost=0 retries, remote=2 retries)")
        return _session


def pooled_get(url: str, timeout=DEFAULT_TIMEOUT, **kwargs) -> requests.Response:
    """Connection-pooled GET request."""
    return get_http_session().get(url, timeout=timeout, **kwargs)


# ── Closable background requests.Session for daemon llama calls ───────────────
# requests/urllib3 calls BYPASS the httpx.Client.send foreground-preempt patch
# (core.llm_outbound_logger), so the MANY pooled_post() llama calls — the draft
# classifier, the casual/main direct calls (hart_intelligence_entry:5531/5550),
# helper._local_llm_complete — were invisible to yield/cancel/abort: a daemon
# call could hold the single llama slot and a user "hi" on the same requests
# path could never preempt it (#162).  This mirrors the bg httpx client: a
# daemon (background-rid) llama POST yields to any live user turn and runs on a
# CLOSABLE session a foreground turn aborts via core.foreground's cancel
# registry; a genuine user turn uses the shared session and — because
# enter_foreground already fired the registry — gets the freed slot.
_bg_llm_requests_session = None
_bg_llm_requests_lock = threading.Lock()
_bg_requests_cancel_registered = False


_main_llama_port_cache = None


def _main_llama_port() -> str:
    """The MAIN llama-server's port, resolved once per process ('' if unknown).

    The scheduler (core.llama_scheduler) governs the single MAIN server's
    slots. A chat-completion POST to any OTHER local llama-server — the
    draft server runs on its own port with its own slots — must NOT contend
    for main slots (serializing sub-second draft-classifier calls behind
    main-model generations would defeat the draft's purpose). Resolution
    failure returns '' and `_is_llama_completion_url` fails OPEN: every
    local llama call is treated as main — never accidentally unscheduled.
    """
    global _main_llama_port_cache
    if _main_llama_port_cache is None:
        try:
            import re as _re
            from core.port_registry import get_local_llm_url
            m = _re.search(r':(\d+)', str(get_local_llm_url() or ''))
            _main_llama_port_cache = m.group(1) if m else ''
        except Exception:
            _main_llama_port_cache = ''
    return _main_llama_port_cache


def _is_llama_completion_url(url) -> bool:
    """True for a chat-completion POST to the LOCAL MAIN llama-server — the
    only calls that contend for its slots and so need foreground priority.

    Port-scoped (task #10): a localhost llama URL on a DIFFERENT port (the
    draft server) is NOT the main server and returns False, so pooled_post
    is safe as the ONE transport for every local llama call — main-port
    calls are scheduled, draft-port calls pass straight through."""
    try:
        u = str(url)
        if not ('/chat/completions' in u and ('127.0.0.1' in u or 'localhost' in u)):
            return False
        main_port = _main_llama_port()
        if main_port:
            import re as _re
            m = _re.search(r':(\d+)/', u)
            if m and m.group(1) != main_port:
                return False
        return True
    except Exception:
        return False


def get_bg_llm_requests_session() -> requests.Session:
    """Closable requests.Session for autonomous-daemon llama calls.  Closed
    mid-flight by ``close_bg_llm_requests_session`` (wired to core.foreground's
    cancel registry, fired when a user chat starts) so an in-flight daemon
    generation releases the slot.  Thread-safe; rebuilt fresh after a close."""
    global _bg_llm_requests_session, _bg_requests_cancel_registered
    with _bg_llm_requests_lock:
        if not _bg_requests_cancel_registered:
            try:
                from core.foreground import register_cancellable
                register_cancellable(close_bg_llm_requests_session)
                _bg_requests_cancel_registered = True
            except Exception:
                pass
        s = _bg_llm_requests_session
        if s is not None:
            return s
        s = requests.Session()
        _local = HTTPAdapter(pool_connections=4, pool_maxsize=8,
                             max_retries=Retry(total=0))
        s.mount('http://localhost', _local)
        s.mount('http://127.0.0.1', _local)
        s.headers.update({'Content-Type': 'application/json'})
        _bg_llm_requests_session = s
        logger.info("Background LLM requests.Session initialized "
                    "(closable for foreground preemption)")
        return s


def close_bg_llm_requests_session() -> None:
    """Close the bg llama requests.Session, dropping its in-flight connections
    so llama-server sees the disconnect, aborts those generations, and frees
    the slot for the user.  Idempotent + best-effort; next bg call rebuilds."""
    global _bg_llm_requests_session
    with _bg_llm_requests_lock:
        s = _bg_llm_requests_session
        _bg_llm_requests_session = None
    if s is not None:
        try:
            s.close()
        except Exception:
            pass


# Max seconds a llama POST blocks for a scheduler slot before failing OPEN
# (proceeding unscheduled rather than erroring the call).  A user turn is
# granted/preempts in ~0s; a daemon may wait this long for the user to finish.
_SCHED_ACQUIRE_TIMEOUT_S = 120.0


def _classify_llama_call():
    """``(rid, kind)`` for a local-llama POST.  ``kind`` ∈ {'user','daemon'} via
    the ONE canonical discriminator ``dispatch.is_genuine_user_request`` (same
    rule as the httpx path).  Fail-open to 'user' so a classification glitch
    NEVER makes a real user turn yield or preempt itself."""
    try:
        from core.llm_outbound_logger import _get_request_id
        from integrations.agent_engine.dispatch import is_genuine_user_request
        rid = _get_request_id()
        return rid, ('user' if is_genuine_user_request(rid) else 'daemon')
    except Exception:
        return '', 'user'


def _llama_session_for(kind):
    """A daemon call runs on the CLOSABLE bg session so the scheduler's preempt
    can abort it; a user turn (and anything else) uses the shared session."""
    return get_bg_llm_requests_session() if kind == 'daemon' else get_http_session()


_send_counts = threading.local()


@contextlib.contextmanager
def counting_sends():
    """The sends pooled_post makes on this thread inside the block, as a list
    with one entry per send (pooled_post can send a local model call more
    than once: again after a send that failed, and again and again while the
    model loads; see ``resend``).  For a caller that logs its call and must
    log each send (core.llm_json, which the outbound hook does not see).  A
    pooled_post that was never reached leaves it empty."""
    sends, before = [], getattr(_send_counts, 'sends', None)
    _send_counts.sends = sends
    try:
        yield sends
    finally:
        _send_counts.sends = before


def _note_send():
    sends = getattr(_send_counts, 'sends', None)
    if sends is not None:
        sends.append(time.monotonic())


def _send_while_loading(url, timeout, resend, send_once):
    """``send_once()``'s reply; for a chat completion to the node's own
    model, sent again while that model answers "Loading model" (#291E W1e).

    Who waits is the outbound hook's own rule (_is_target_request: the main
    and draft ports, path /v1/chat/completions), one "is this the local
    engine" rule for both transports.  It is asked only for a
    '/chat/completions' URL: its port set is re-resolved every 30 s, which
    can probe the draft URL, so every other POST pays one substring test.
    ``resend=False`` never waits.  The bound is LLM_LOAD_WAIT_S or
    ``timeout``'s read part (a scalar is the read timeout), whichever is
    shorter.  The hook's functions are read from its module at call time:
    the two modules import each other only inside functions."""
    if not (resend and '/chat/completions' in str(url)):
        return send_once()
    from urllib.parse import urlsplit
    from core import llm_outbound_logger as hook
    if not hook._is_target_request(urlsplit(str(url)), 'POST'):
        return send_once()
    read = timeout[1] if isinstance(timeout, tuple) else timeout
    return hook.wait_while_loading(send_once, lambda resp: resp.text,
                                   hook.load_wait_deadline(read))


def pooled_post(url: str, timeout=DEFAULT_TIMEOUT, resend: bool = True,
                resend_after_timeout: bool = True,
                **kwargs) -> requests.Response:
    """Connection-pooled POST request.

    A LOCAL llama chat-completion is admitted through the slot-aware PRIORITY
    scheduler (core.llama_scheduler): it stamps its request_id on the wire,
    identifies as user/daemon, blocks for one of the server's N slots, and — if
    it is a user turn arriving to a full server — PREEMPTS an in-flight daemon
    (closing the bg session aborts it) to take a slot immediately.  Any non-llama
    POST is unchanged.

    A chat completion to the node's own model that answers 503 "Loading
    model" is sent again until the model serves, each send in a slot of its
    own and no slot held between sends, for at most
    core.constants.LLM_LOAD_WAIT_S or ``timeout``'s read part; past that the
    last loading reply is returned as it came (_send_while_loading, #291E).

    ``resend=False`` means two things.  A local model call whose send failed
    is not sent a second time (the fail-open path below re-sends it once, so
    a caller's ``timeout`` could be waited twice: measured 2 sends in 2.03 s
    for a 1.0 s timeout, review of c53452437).  And a loading model is not
    waited on: one send, its reply as it came.  A scheduler that could not
    give a slot still fails open into the one send.

    ``resend_after_timeout=False``: narrower.  A send whose READ timed out is
    not sent again (the server just took the whole read budget; a second
    identical send is a second full wait), but a send that failed any other
    way is still sent again, as with the default: a connection reset, and a
    connect timeout, which cost only the connect budget and is the case a
    cheap second send can still save (review of #170).  For a
    caller whose own fallback decides what comes after a timeout: the chat
    turn (hart_intelligence_entry._pooled_post_with_refusal_check), where
    the re-send after a reset measurably saves a turn and the timeout re-send
    only doubled the wait."""
    if not _is_llama_completion_url(url):
        def send_once():
            _note_send()
            return get_http_session().post(url, timeout=timeout, **kwargs)
        return _send_while_loading(url, timeout, resend, send_once)

    rid, kind = _classify_llama_call()
    _body = kwargs.get('json')
    if rid and isinstance(_body, dict) and not _body.get('user'):
        _body['user'] = rid                       # carry the rid on the wire
    from core.llama_scheduler import TurnCancelled

    def send_once():
        # ONE send.  Its session and its slot are chosen afresh for each send
        # while a model loads: the slot is single-use, and a preempt closes a
        # daemon's background session.
        session = _llama_session_for(kind)
        sent = False
        try:
            from core.llama_scheduler import get_scheduler
            with get_scheduler().slot(rid, kind,
                                      cancel_fn=close_bg_llm_requests_session,
                                      timeout=_SCHED_ACQUIRE_TIMEOUT_S):
                sent = True
                _note_send()
                return session.post(url, timeout=timeout, **kwargs)
        except TurnCancelled:
            raise   # the turn's caller stopped waiting: never fail open into a call
        except Exception as exc:
            if sent and not resend:
                raise   # the caller asked for one send, and it was made
            if (sent and not resend_after_timeout
                    and isinstance(exc, requests.exceptions.ReadTimeout)):
                raise   # its read timed out; the caller does not want that wait twice
            # A scheduler error (not a cancel) fails OPEN: never block the
            # call on the queue.  Note this also re-sends when session.post
            # itself raised inside the slot; the retry is the historical
            # behaviour.  TurnCancelled is imported unguarded above:
            # core.llama_scheduler is part of this package, and a stand-in
            # that lacks it is a broken stand-in (review of f97b6bed8, F5).
            _note_send()
            return session.post(url, timeout=timeout, **kwargs)

    resp = _send_while_loading(url, timeout, resend, send_once)
    # Log LLM input/output for observability
    if '/chat/completions' in url:
        try:
            import json as _json
            body = kwargs.get('json', {})
            msgs = body.get('messages', [])
            prompt_preview = _prompt_text_preview(msgs[-1].get('content', '')) if msgs else ''
            rj = resp.json()
            content = rj.get('choices', [{}])[0].get('message', {}).get('content', '')
            reasoning = rj.get('choices', [{}])[0].get('message', {}).get('reasoning_content', '')
            usage = rj.get('usage', {})
            logger.info(
                f"[LLM] IN: {prompt_preview}... | "
                f"OUT({usage.get('completion_tokens',0)}tok): {content[:200]}... | "
                f"THINK: {len(reasoning)}chars")
        except Exception:
            pass
    return resp


_once_session = None
_once_session_lock = threading.Lock()


def _get_once_session() -> requests.Session:
    """A pooled session that never re-sends: Retry(total=0) on every host."""
    global _once_session
    if _once_session is not None:
        return _once_session
    with _once_session_lock:
        if _once_session is None:
            s = requests.Session()
            adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8,
                                  max_retries=Retry(total=0))
            s.mount('http://', adapter)
            s.mount('https://', adapter)
            s.headers.update({'Content-Type': 'application/json'})
            _once_session = s
        return _once_session


def pooled_post_once(url: str, timeout=DEFAULT_TIMEOUT, **kwargs) -> requests.Response:
    """POST that is sent at most once: no retry on a refused connection, a
    read timeout or a 502/503/504.

    For a request the receiver acts on, where a second copy is a second
    effect.  The shared session's remote adapter retries POST twice, so an
    agent's message to a person reached a backend slower than the read
    timeout three times (review of 983c98e14: one send, 3 POSTs of the same
    text, then "Failed" after 46 s).  The caller decides what a failure
    means; nothing here re-sends."""
    return _get_once_session().post(url, timeout=timeout, **kwargs)


def _prompt_text_preview(content, limit: int = 200) -> str:
    """Loggable preview of one chat message's content: its TEXT only.

    A multimodal message carries `content` as a LIST of parts, and slicing a
    list with ``[:200]`` keeps the whole list, so the INFO line above used to
    embed every image part verbatim -- a full base64 ``data:`` URL. One 200-DPI
    book page is ~110 KB of base64, and book pages now reach the vision model
    through this function. Text parts are kept; any other part is counted,
    never inlined.
    """
    if isinstance(content, list):
        texts, others = [], 0
        for part in content:
            if isinstance(part, dict) and part.get('type') == 'text':
                texts.append(str(part.get('text') or ''))
            else:
                others += 1
        content = ' '.join(t for t in texts if t)
        if others:
            content = f'{content} [+{others} non-text part(s)]'.strip()
    return str(content)[:limit]


def pooled_put(url: str, timeout=DEFAULT_TIMEOUT, **kwargs) -> requests.Response:
    """Connection-pooled PUT request."""
    return get_http_session().put(url, timeout=timeout, **kwargs)


def pooled_patch(url: str, timeout=DEFAULT_TIMEOUT, **kwargs) -> requests.Response:
    """Connection-pooled PATCH request."""
    return get_http_session().patch(url, timeout=timeout, **kwargs)


def pooled_delete(url: str, timeout=DEFAULT_TIMEOUT, **kwargs) -> requests.Response:
    """Connection-pooled DELETE request."""
    return get_http_session().delete(url, timeout=timeout, **kwargs)


def pooled_request(method: str, url: str, timeout=DEFAULT_TIMEOUT, **kwargs) -> requests.Response:
    """Connection-pooled generic request."""
    return get_http_session().request(method, url, timeout=timeout, **kwargs)
