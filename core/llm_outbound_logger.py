"""Global httpx hook — logs every chat-completion POST to llama-server
:8082 with the full request body, and injects the HARTOS thread-local
``request_id`` as the OpenAI ``user`` field so the same correlation
key is visible to anything downstream that DOES log it.

Why this lives at the httpx layer, not autogen / langchain individually
-----------------------------------------------------------------------
The 2026-05-12 IPL-scores ctx-overflow incident exposed two gaps:

  * llama-server logs every request it processes but never the prompt
    content — only token counts (verified by Explore audit + grep of
    a 190 MB llama_server_8082.log: zero ``"user":`` matches, no
    request bodies, no timestamps until we add ``--log-timestamps``).
  * The autogen-side ``runtime_logging`` we briefly tried catches only
    the ~40 % of calls that flow through autogen.  Calls from
    langchain (``agentic_router.find_matching_agent``), the
    speculative dispatcher's raw ``requests.post`` draft path, and
    direct ``openai`` SDK use all bypass it.

Both autogen and langchain ultimately funnel HTTP through ``httpx``
(``openai`` SDK uses it internally).  Patching ``httpx.Client.send``
once at boot catches every Python-originated POST to llama-server
uniformly — single module, single log file, single grep.

Scope (intentionally narrow)
----------------------------
Only ``POST :8082/v1/chat/completions`` is touched.  Draft model on
:8081, embedding endpoints, vision frame uploads, and any non-LLM
httpx traffic pass through ``_orig_send`` unmodified.  Direct curl
probes outside the Python process aren't caught — that's a real
limitation; for those, llama-server's own log (with timestamps from
``--log-timestamps``) is the only source.

Body retention policy
---------------------
Full request body is logged by default (``HEVOLVE_LLM_OUTBOUND_BODY``
unset or ``full``).  Set to ``trim`` to keep first 2 + last 1 messages
and collapse the middle.  Set to ``off`` to keep only header fields
(model, n_messages, n_tools).  Errors during logging are swallowed —
the HTTP call must never fail because we couldn't write to disk.

Output
------
JSONL appended to ``~/Documents/Nunba/logs/llm_outbound.jsonl``.
Each line: ``{ts, request_id, source, body, response_status,
latency_ms}``.
"""
from __future__ import annotations

import copy as _copy
import json
import logging
import os
import threading
import time
from typing import Any, Optional

from core.session_cache import TTLCache

logger = logging.getLogger('llm_outbound')

# 8082 is the LEGACY default this hook shipped with.  The MAIN model the
# autogen / langchain / chat path actually calls resolves via
# get_local_llm_url() (now :8080 by registry default).  Watching only 8082 made
# every main-model call invisible to this log AND silently skipped the n_ctx
# trim + the background-yield routing for it once the server moved to 8080.
# _target_ports() resolves the live endpoint port so the hook never drifts from
# the real server again.  See task #86.
_TARGET_PORT = 8082
_TARGET_PATH = '/v1/chat/completions'
_LOG_FILENAME = 'llm_outbound.jsonl'
# (ports, resolved_at) — re-resolved on a short TTL, NOT cached for the process
# lifetime.  The llama-server port is NOT fixed: Nunba assigns it dynamically
# (records it in ~/.nunba/llama_config.json server_port) and REASSIGNS on port
# conflict / restart; get_local_llm_url() follows that via its own probe-TTL.
# A permanent cache here froze the watched port at first resolution — e.g. a
# cold-boot placeholder before llama-server spawns — and silently re-blinded
# the hook the moment the server landed on a different port (the exact drift
# #86 set out to kill).  So mirror the resolver's TTL and re-resolve.
_target_ports_cache = None  # type: Optional[tuple]
_TARGET_PORTS_TTL = 30.0  # seconds — match get_local_llm_url's cache TTL

_installed = False
_install_lock = threading.Lock()
_file_handle = None  # type: Optional[Any]
_file_lock = threading.Lock()


def _get_request_id() -> str:
    """Best-effort request_id pull for the outbound correlation key AND the
    daemon-vs-user discriminator.  Empty string when neither source carries one.

    Two sources, in priority order:

      1. The thread-local ``ThreadLocalData.get_request_id()`` — set
         authoritatively by the /chat handler on the request thread
         (hart_intelligence_entry.py:6898 / 7962).  Kept FIRST so a genuine
         user turn's id is never shadowed.  (A previous ``getattr(_tl,
         'request_id')`` read the INSTANCE attribute, which is never set, so the
         header + JSONL key were always empty; the canonical accessor fixed it.)
      2. The ``_request_id_var`` contextvar fallback — the daemon path enters
         via ``hevolve_chat`` (routes.hartos_backend_adapter.chat) ->
         ``recipe`` / ``chat_agent`` on a worker thread/context the handler's
         thread-local never reached (``threadlocal`` uses ``threading.local()``,
         which does not cross the autogen worker boundary).
         ``with_llm_context`` binds the id there, and — exactly like the
         ``source`` contextvar — it DOES survive into the httpx send.  Without
         this fallback ~94% of daemon autogen calls logged request_id='' and so
         bypassed the foreground yield/abort entirely (llm_outbound.jsonl,
         2026-06-14): is_genuine_user_request('') is True, so the call was never
         routed to the closable background client and never released the single
         llama slot to a live user turn."""
    try:
        from hartos.threadlocal import thread_local_data as _tl
        rid = _tl.get_request_id()
        if rid:
            return str(rid)
    except Exception:
        pass
    try:
        rid = _request_id_var.get()
        if rid:
            return str(rid)
    except Exception:
        pass
    return ''


# ─── Origin-source tagging ────────────────────────────────────────────
# Callers set the source label via ``set_source('autogen.create')``
# before triggering an LLM call.  The httpx hook reads it and (a)
# stamps it into the JSONL record's ``source`` field, (b) adds an
# ``X-HARTOS-Source`` HTTP header so any proxy / future log scrape
# can recover the call's origin even without our JSONL.  llama.cpp
# silently ignores unknown headers — confirmed by Explore audit; no
# binary changes required.
import contextlib
import contextvars

_source_var: 'contextvars.ContextVar[str]' = contextvars.ContextVar(
    'llm_outbound_source', default='')

# Request-id contextvar — the propagation twin of ``_source_var`` above.  The
# daemon stamps 'daemon_<goal>' on its dispatch thread, but autogen issues its
# httpx send on a worker thread/context that a ``threading.local()`` cannot
# reach, so the tag was lost for ~94% of autogen calls and the foreground
# preempt could not see them as background.  A contextvar survives that boundary
# exactly the way the source label already does.  ``with_llm_context`` binds it;
# ``_get_request_id`` reads it as the fallback after the thread-local.
_request_id_var: 'contextvars.ContextVar[str]' = contextvars.ContextVar(
    'llm_outbound_request_id', default='')


# The user an LLM call acts for, bound by ``with_llm_context`` from the
# decorated entry point's ``user_id`` argument.  Read by _elision_scope only.
_user_id_var: 'contextvars.ContextVar[str]' = contextvars.ContextVar(
    'llm_outbound_user_id', default='')


# ─── Lanes (owner policy 2026-10-12) ──────────────────────────────────────
# Every LLM call runs on ONE of three lanes, and the lane travels on the wire
# as ``X-HARTOS-Lane`` beside the request id and source:
#
#   revenue  a conversation that is paying for itself: a McGroce commerce
#            session (JWT tenant claim) or a paying API tier.  May use the
#            expert model; never throttled, never budget-blocked.
#   user     a person's ordinary turn.  Runs on the free model.
#   daemon   autonomous background work (request id ``daemon_*`` or absent,
#            the rule is dispatch.is_genuine_user_request).  Free model,
#            capped first when money is tight.
#
# /chat decides revenue-or-user where the request's auth is in hand
# (core.request_lane) and REGISTERS it by request id here, because the
# autogen entry points run on worker threads that neither the Flask ``g``
# nor a thread-local reaches.  The lane needs no hop of its own across that
# boundary: ``with_llm_context`` binds the request id, and ``current_lane``
# reads the registry by it; ``current_lane`` is the one reader the wire
# header, the budget gate and the expert selector all consult.
LANE_REVENUE = 'revenue'
LANE_USER = 'user'
LANE_DAEMON = 'daemon'
LANES = (LANE_REVENUE, LANE_USER, LANE_DAEMON)

_lane_var: 'contextvars.ContextVar[str]' = contextvars.ContextVar(
    'llm_outbound_lane', default='')

# request_id -> lane, insertion-ordered, bounded.  A turn's lane is read a
# handful of times within seconds of registration; the cap only stops a
# long-lived process from growing without end.
_REQUEST_LANE_CAP = 4096
_request_lanes = {}  # type: dict
_request_lanes_lock = threading.Lock()


def register_request_lane(request_id, lane) -> None:
    """Record which lane the turn ``request_id`` runs on, replacing any earlier
    answer for that id.  Unknown lanes and empty ids are ignored: a lane is
    one of LANES or it is nothing.  Who may register what is decided by the
    callers (core.request_lane.register_chat_lane for /chat, dispatch_goal for
    a goal that earns), not here."""
    rid = str(request_id or '')
    if not rid or lane not in LANES:
        return
    with _request_lanes_lock:
        _request_lanes.pop(rid, None)
        _request_lanes[rid] = lane
        while len(_request_lanes) > _REQUEST_LANE_CAP:
            _request_lanes.pop(next(iter(_request_lanes)))


def lane_for_request(request_id) -> str:
    """The registered lane of ``request_id``, or '' when none was registered."""
    rid = str(request_id or '')
    if not rid:
        return ''
    with _request_lanes_lock:
        return _request_lanes.get(rid, '')


@contextlib.contextmanager
def lane_context(lane: str):
    """Bind the lane for LLM calls issued from this context; restored on exit."""
    token = _lane_var.set(lane if lane in LANES else '')
    try:
        yield
    finally:
        _lane_var.reset(token)


def current_lane() -> str:
    """The lane of the LLM call being made right now.

    An explicitly bound lane first (``lane_context``, a test and tooling
    seam), then the registry by the current request id (the one
    with_llm_context binds for the worker thread), then the request-id rule
    every other caller already uses: a ``daemon_`` or absent id is background,
    anything else is a person.
    """
    lane = _lane_var.get() or ''
    if lane in LANES:
        return lane
    rid = _get_request_id()
    lane = lane_for_request(rid)
    if lane in LANES:
        return lane
    try:
        from integrations.agent_engine.dispatch import is_genuine_user_request
        return LANE_USER if is_genuine_user_request(rid) else LANE_DAEMON
    except Exception:
        return LANE_DAEMON if (not rid or str(rid).startswith('daemon_')) else LANE_USER


def set_source(name: str) -> 'contextvars.Token':
    """Set the origin label for LLM calls issued from this context.
    Returns a Token; pass to ``reset_source`` to restore the prior
    value.  Prefer the ``source_context`` ctxmgr below for safety."""
    return _source_var.set(name)


def reset_source(token: 'contextvars.Token') -> None:
    _source_var.reset(token)


@contextlib.contextmanager
def source_context(name: str):
    """``with source_context('langchain.main'): llm.invoke(prompt)``
    — automatically restores prior value on exit, even on exception."""
    token = _source_var.set(name)
    try:
        yield
    finally:
        _source_var.reset(token)


def with_source(name: str):
    """Decorator that wraps a function body in ``source_context(name)``.
    Every LLM call issued from the decorated function (or anything it
    calls transitively, modulo nested ``source_context`` overrides)
    gets ``source=name`` in the outbound log.  One-liner alternative
    to wrapping the whole function body with ``with``.

    Usage::

        from core.llm_outbound_logger import with_source

        @with_source('autogen.create')
        def recipe(user_id, text, prompt_id, file_id, request_id):
            ...
    """
    import functools

    def _deco(fn):
        @functools.wraps(fn)
        def _wrapper(*args, **kwargs):
            with source_context(name):
                return fn(*args, **kwargs)
        return _wrapper
    return _deco


#: The finish_reason of each chat completion this context's calls got back,
#: while a caller holds capture_finish_reasons(); None outside one.
_finish_reasons_var: 'contextvars.ContextVar[Optional[list]]' = \
    contextvars.ContextVar('llm_outbound_finish_reasons', default=None)

#: The contents of the turns this context's requests may not drop, while a
#: caller holds protect_turns(); () outside one.  Read by protected_messages.
_protected_turns_var: 'contextvars.ContextVar[tuple]' = \
    contextvars.ContextVar('llm_outbound_protected_turns', default=())


@contextlib.contextmanager
def capture_finish_reasons():
    """Yield a list that receives the ``finish_reason`` of every chat
    completion the calls made in this context get back while the block
    runs, in call order (None for a reply that carries none or could not be
    read).  'length' means the model stopped at max_tokens: the reply is cut.

    Per call by construction: the list belongs to this block, and the
    contextvar reaches the httpx send the way the request id does
    (with_llm_context).  Two turns whose writers run at once each read their
    own call's reason; one module-level "last reason" gave a turn the other
    turn's.  Nothing outlives the block, so a reused request id never reads
    an earlier call's.  Reads the hook's already-buffered response only
    (_buffered_text), never a stream."""
    reasons = []
    token = _finish_reasons_var.set(reasons)
    try:
        yield reasons
    finally:
        _finish_reasons_var.reset(token)


@contextlib.contextmanager
def protect_turns(contents):
    """Within the block, the wire trim and the seats' limiters keep the
    newest message whose content is each of ``contents`` among the ones
    they never drop (protected_messages).  A caller that knows which of its
    turns a request cannot do without names them by text, because the trim
    reads the body re-parsed from its JSON.  The plan writer names its task
    and its latest plan (hartos.gather_agentdetails.get_agent_response)."""
    token = _protected_turns_var.set(
        tuple(c for c in contents if isinstance(c, str) and c))
    try:
        yield
    finally:
        _protected_turns_var.reset(token)


def _note_finish_reason(response) -> None:
    """Add ``response``'s finish_reason to the running capture_finish_reasons
    list, if there is one.  A logging hook may never fail an LLM call, so
    this never raises."""
    reasons = _finish_reasons_var.get()
    if reasons is None:
        return
    reason = None
    try:
        text = _buffered_text(response)
        data = json.loads(text) if text else None
        choices = data.get('choices') if isinstance(data, dict) else None
        if choices and isinstance(choices[0], dict):
            reason = choices[0].get('finish_reason')
    except Exception as e:
        logger.debug("finish_reason not read: %s", e)
    reasons.append(reason)


@contextlib.contextmanager
def request_id_context(request_id: str):
    """Bind the request_id for LLM calls issued from this context — the
    contextvar twin of ``source_context``.  Restores the prior value on exit
    (even on exception) so a reused worker thread never leaks one request's id
    into the next.  ``_get_request_id`` reads it as a fallback after the
    thread-local."""
    token = _request_id_var.set(str(request_id or ''))
    try:
        yield
    finally:
        _request_id_var.reset(token)


def turn_request_id(unbound: Optional[str] = '') -> Optional[str]:
    """The id of the turn this code runs in: what ``with_llm_context`` bound
    for the running ``chat_agent`` / ``recipe()`` turn, '' outside any such
    turn (a scheduled run, an agent-to-agent relay, a worker thread).

    ``unbound`` is what a caller gets when no turn is bound at all.  A turn
    bound with an empty id still reads '', so a caller that must tell the two
    apart passes ``unbound=None`` (reuse_recipe._reuse_turn_request_id).

    Reads the contextvar only.  ``_get_request_id`` prefers the thread-local,
    which names the request a thread last served and, read from later work on
    that thread, names the wrong one (review of efd223acf, finding 5)."""
    return _request_id_var.get(unbound)


def with_llm_context(source_name: str, request_id_arg: str = 'request_id'):
    """Decorator for the autogen entry points (``create_recipe.recipe`` /
    ``reuse_recipe.chat_agent``): set the outbound ``source`` label AND
    propagate the decorated function's ``request_id`` argument into
    ``_request_id_var`` so the daemon-vs-user discriminator survives the autogen
    worker-thread boundary the thread-local cannot cross.

    Why here and not ``set_request_id`` upstream: the daemon enters via
    ``hevolve_chat`` (routes.hartos_backend_adapter.chat), which bypasses the
    /chat handler that sets the thread-local — and even on the user path
    ``recipe`` runs on a worker thread.  This is the one place that (a) has the
    real ``request_id`` in hand and (b) wraps the whole autogen call, so the
    contextvar reaches the httpx send exactly like ``source``.

    Binds the id BY NAME via the signature, so it is robust to positional or
    keyword call sites.  Supersedes a bare ``with_source`` on those two
    functions; every other caller keeps using ``source_context`` /
    ``with_source`` unchanged."""
    import functools
    import inspect

    def _deco(fn):
        try:
            _sig = inspect.signature(fn)
        except (ValueError, TypeError):
            _sig = None

        @functools.wraps(fn)
        def _wrapper(*args, **kwargs):
            rid = ''
            if _sig is not None:
                try:
                    bound = _sig.bind_partial(*args, **kwargs)
                    rid = bound.arguments.get(request_id_arg) or ''
                except (TypeError, KeyError):
                    rid = ''
            if not rid:
                # #162 diagnostic — an LLM entry point (recipe / chat_agent) bound
                # with NO request_id means every autogen call it issues will log
                # request_id='' and (pre-385504a) bypass the foreground abort. Log
                # WHO + whether the thread-local still has it, so the next build's
                # frozen_debug disambiguates the loss point that static analysis
                # cannot: a present thread_local_rid ⇒ the *caller* didn't thread
                # the arg (fix upstream at the recipe()/chat_agent call site); an
                # absent one ⇒ the daemon_/user tag was already gone before this
                # frame (fix at /chat handler ↔ payload). Low-frequency (once per
                # goal/turn, not per token), so INFO is safe.
                _tl_rid = ''
                try:
                    import threading as _t
                    from hartos.threadlocal import thread_local_data as _tl
                    _tl_rid = _tl.get_request_id() or ''
                    logger.info(
                        "LLM-CONTEXT empty request_id at %s (source=%s, thread=%s, "
                        "thread_local_rid=%r) — rid not threaded to this frame (#162)",
                        getattr(fn, '__name__', '?'), source_name,
                        _t.current_thread().name, _tl_rid)
                except Exception:
                    pass
                # #162 fix: the decorated arg didn't carry a rid, but DON'T
                # clobber an inherited one with ''.  The worker thread may hold
                # the originating rid in the thread-local (re-bound at the
                # speculative dispatcher's expert-task entry) or in a
                # propagated contextvar.  Binding that keeps the user's own
                # autogen turn FOREGROUND instead of background-and-preempted.
                if not rid:
                    try:
                        rid = _tl_rid or _request_id_var.get() or ''
                    except Exception:
                        rid = _tl_rid or ''
            uid = ''
            if _sig is not None:
                try:
                    uid = str(_sig.bind_partial(*args, **kwargs)
                              .arguments.get('user_id') or '')
                except (TypeError, KeyError):
                    uid = ''
            # The user the elided-text store scopes a pointer to (see
            # _elision_scope): the same contextvar hop as the request id.
            _uid_token = _user_id_var.set(uid) if uid else None
            # The lane needs no hop of its own: current_lane() reads the
            # registry by the request id this context binds.  The token
            # counts the turn takes go with it too (counted_once): the
            # seats and the wire count the turn's history on every call,
            # and each text is encoded once per turn.  Bound to the turn,
            # not kept by its id: a goal's turns all carry daemon_<goal id>
            # (core.chat_client.daemon_request_id), as capture_finish_reasons
            # notes for its own list.
            from core.token_utils import counted_once
            try:
                with source_context(source_name), request_id_context(rid):
                    with counted_once():
                        return fn(*args, **kwargs)
            finally:
                if _uid_token is not None:
                    _user_id_var.reset(_uid_token)
        return _wrapper

    return _deco


def _get_source() -> str:
    """Read the current thread/task's origin label.  Empty string is
    legal — means the caller didn't tag (still gets logged, just with
    ``source=''``)."""
    try:
        return _source_var.get() or ''
    except Exception:
        return ''


def _get_log_path() -> str:
    from core.platform_paths import get_log_dir
    return os.path.join(get_log_dir(), _LOG_FILENAME)


# PERF-2 (audit): this writer reached ~196MB — unbounded append + buffering=1
# (a flush syscall per line).  Bound it through ONE canonical rotation point
# (no parallel rotation path).  We deliberately KEEP the full request body — the
# forensic value the live diagnosis flow relies on — and only (a) cap the file
# and (b) drop the per-line flush.  Recent forensics survive in the live file +
# one .old backup (~2x cap).  Override the cap with HEVOLVE_LLM_OUTBOUND_MAX_MB.
def _max_outbound_log_bytes() -> int:
    try:
        mb = int(os.environ.get('HEVOLVE_LLM_OUTBOUND_MAX_MB', '') or 20)
    except ValueError:
        mb = 20
    return max(1, mb) * 1024 * 1024


def _rotate_if_oversized(path: str, max_bytes: int | None = None) -> bool:
    """Rename ``path`` → ``path + '.old'`` when it exceeds ``max_bytes``.

    Best-effort, never raises; one backup generation (prior .old overwritten).
    Returns True iff a rotation happened.  SOLE rotation impl for this writer —
    callers must not re-implement it (DRY / no parallel path)."""
    if max_bytes is None:
        max_bytes = _max_outbound_log_bytes()
    try:
        if os.path.getsize(path) <= max_bytes:
            return False
    except OSError:
        return False  # missing / unstatable → nothing to rotate
    try:
        os.replace(path, path + '.old')
        return True
    except OSError:
        return False


def _close_handle() -> None:
    """Close + drop the cached handle so the next ``_open_log_handle`` reopens
    (and rotates via ``_rotate_if_oversized`` there if oversized)."""
    global _file_handle
    try:
        if _file_handle is not None and not getattr(_file_handle, 'closed', True):
            _file_handle.close()
    except OSError:
        pass
    _file_handle = None


def _open_log_handle():
    global _file_handle
    if _file_handle is None or getattr(_file_handle, 'closed', True):
        path = _get_log_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _rotate_if_oversized(path)  # PERF-2: bound before (re)open
        # Default buffering (was buffering=1 → flush per line).  A post-hoc
        # forensic log has no live readers, so per-line durability is wasted
        # syscalls; the process-exit close + OS flush preserve the tail.
        _file_handle = open(path, 'a', encoding='utf-8')
    return _file_handle


def _target_ports() -> set:
    """Local llama-server port(s) whose chat-completions we capture.

    Resolves the live MAIN and DRAFT model ports the SAME way the chat path
    does — from ``get_local_llm_url()`` / ``get_local_draft_url()`` (with
    ``get_port('llm')`` and the legacy 8082 as backstops).  Re-resolved every
    ``_TARGET_PORTS_TTL`` seconds rather than cached for the process lifetime,
    so the hook FOLLOWS the server when Nunba reassigns its port (cold-boot
    placeholder -> real port, port-conflict reassignment, server restart)
    instead of freezing — and re-blinding — on the first value.

    The underlying resolvers carry their own 30s probe-cache, so the per-TTL
    re-resolve is cheap and never re-probes a dead candidate on the hot path."""
    global _target_ports_cache
    now = time.time()
    if _target_ports_cache is not None:
        cached_ports, resolved_at = _target_ports_cache
        if (now - resolved_at) < _TARGET_PORTS_TTL:
            return cached_ports
    ports = {_TARGET_PORT}
    try:
        import re as _re
        import core.port_registry as _pr
        for _resolver in ('get_local_llm_url', 'get_local_draft_url'):
            try:
                m = _re.search(r':(\d+)', getattr(_pr, _resolver)() or '')
                if m:
                    ports.add(int(m.group(1)))
            except Exception:
                pass
        ports.add(int(_pr.get_port('llm')))
    except Exception:
        ports.add(8080)
    _target_ports_cache = (ports, now)
    return ports


def _is_target_request(url, method: str) -> bool:
    if method != 'POST':
        return False
    try:
        return (
            getattr(url, 'port', None) in _target_ports()
            and getattr(url, 'path', '') == _TARGET_PATH
        )
    except Exception:
        return False


def endpoint_is_local_target(base_url) -> bool:
    """Is a chat/completions call to ``base_url`` (an OpenAI-compatible base,
    as an autogen config_list entry names it) one this hook trims?

    :func:`_is_target_request` on the URL an openai client posts to from
    that base, so the selection path (core.agent_tool_menu.fit_schema_to_ctx)
    asks the wire's own rule which agents the local llama-server's window
    applies to, rather than keeping a second "is local" rule.  False for an
    empty or unparseable base."""
    if not base_url:
        return False
    try:
        from urllib.parse import urlsplit
        url = urlsplit(str(base_url).rstrip('/') + '/chat/completions')
    except Exception:
        return False
    return _is_target_request(url, 'POST')


def _is_chat_completions_post(request) -> bool:
    """A POST to any /chat/completions endpoint, on ANY host — the LLM calls
    that attest provider standing (#106b b).  Broader than _is_target_request
    (which is the LOCAL llama-server only): a HOSTED provider on :443 is the
    402/401 source and must reach the breaker feed too.  Ends-with catches
    both /v1/chat/completions and Azure-style
    /openai/deployments/<d>/chat/completions."""
    try:
        if getattr(request, 'method', '') != 'POST':
            return False
        return str(getattr(request.url, 'path', '') or '').endswith('/chat/completions')
    except Exception:
        return False


def _feed_provider_breaker(url, status, response=None) -> None:
    """Record LLM provider standing per host from a chat/completions response
    (#106b b).  401/402/403 = account refusal (a failure); 2xx = success
    (clears/half-open-closes).  A 429 is a rate limit, not a standing
    refusal, and is ignored, except when its body says the provider's quota
    is spent until a reset more than QUOTA_WINDOW_MIN_S away
    (_quota_spent_until): that refuses every call until then, exactly like
    a 402.  A window that reopens within that time (a per-minute limit) is
    an ordinary rate limit and stays ignored: counted, a 45 s window held
    every goal on the host for 585 s, the breaker's whole cooldown (review
    of 0516f3981, A-2).  The cost, named: in the last QUOTA_WINDOW_MIN_S
    before a daily reset a refused call no longer reopens the breaker, so a
    goal turn there can fail and take a strike, at most 2 at one turn a
    minute (the 600 s floor it replaced cost 4 and an early pause, review of
    5c6b899a5).  And after a reset the breaker stays open for the rest of
    its cooldown, so a goal's first turn can start up to 600 s late.  Every
    other status and all exceptions are ignored: a transport error says
    nothing about the account.  This is the SOLE consumer that
    resolves the breaker's half-open probe, so it must run on the real wire
    response, never at an upstream pre-flight check."""
    try:
        if status is None:
            return
        from core.circuit_breaker import llm_provider_breaker, provider_host
        host = provider_host(str(url))
        if not host:
            return
        if status in (401, 402, 403):
            llm_provider_breaker.record_failure(host)
        elif status == 429 and response is not None:
            until = _quota_spent_until(response)
            if until is not None and until - time.time() > QUOTA_WINDOW_MIN_S:
                llm_provider_breaker.record_failure(host)
        elif 200 <= status < 300:
            llm_provider_breaker.record_success(host)
    except Exception:
        pass


#: A spent request quota holds its provider's host (_feed_provider_breaker)
#: only when it resets more than this many seconds away: a per-minute window
#: reopens sooner than any goal turn would wait for it.
QUOTA_WINDOW_MIN_S = 120


def _quota_spent_until(response) -> Optional[float]:
    """When a provider's spent request quota resets (epoch seconds), read
    from a 429's ALREADY-BUFFERED body, or None.

    Measured on central 2026-11-11: once its 50 free calls of the day were
    used, openrouter answered every call with 429 "Rate limit exceeded:
    free-models-per-day" and ``error.metadata.headers`` X-RateLimit-Remaining
    '0', X-RateLimit-Reset (milliseconds) = the next 00:00 UTC.  Read as a
    passing rate limit, every goal turn kept dispatching into it, failed and
    counted toward the 5-strike auto-pause: 19 of the 24 goals resumed on
    11-10 paused themselves that way.  None for anything else, so an
    ordinary 429 stays ignored."""
    text = _buffered_text(response)
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    err = data.get('error') if isinstance(data, dict) else None
    meta = err.get('metadata') if isinstance(err, dict) else None
    headers = meta.get('headers') if isinstance(meta, dict) else None
    if not isinstance(headers, dict):
        return None
    # Header names are case-insensitive on the wire; read them that way.
    headers = {str(k).lower(): v for k, v in headers.items()}
    if str(headers.get('x-ratelimit-remaining', '')).strip() != '0':
        return None
    try:
        reset = float(headers.get('x-ratelimit-reset'))
    except (TypeError, ValueError):
        return None
    return reset / 1000.0 if reset > 1e11 else reset


def _response_usage(response):
    """``(prompt_tokens, completion_tokens, cache_written, cache_read)`` from
    an ALREADY-BUFFERED chat/completions response, or None.  The last two are
    how many of the prompt tokens were written to and read from Claude's
    prompt cache (core.claude_native puts them in the usage block; any other
    provider's reply reads as 0, 0).  Same read discipline as
    _response_tool_calls: only ``_content``, never ``.content`` (which would
    consume a stream the real caller is waiting for)."""
    try:
        raw = getattr(response, '_content', None)
        if not raw:
            return None
        data = json.loads(bytes(raw).decode('utf-8', 'replace'))
        usage = data.get('usage') if isinstance(data, dict) else None
        if not isinstance(usage, dict):
            return None
        tin = int(usage.get('prompt_tokens') or 0)
        tout = int(usage.get('completion_tokens') or 0)
        if tin <= 0 and tout <= 0:
            return None
        return (tin, tout, int(usage.get('cache_creation_input_tokens') or 0),
                int(usage.get('cache_read_input_tokens') or 0))
    except Exception:
        return None


def _meter_response(body, response, status) -> None:
    """Meter this node's own completed LLM call in dollars from the provider's
    usage block (owner policy 2026-10-12: the Claude day cap needs a ledger).

    Topology agnostic: no tier branch.  Pricing and the row belong to
    budget_gate.meter_llm_call (the ONE meter): a local or free-family model
    prices at zero and writes no row, so a desktop on its own llama-server
    meters nothing and a node on a paid API meters what it spends.  Only a
    2xx with a usage block is a completed call.  Never raises and never
    touches the response stream."""
    try:
        if not (isinstance(status, int) and 200 <= status < 300):
            return
        usage = _response_usage(response)
        if usage is None:
            return
        tokens_in, tokens_out, written, read = usage
        # Cached prompt tokens cost a different price (budget_gate prices
        # them); a call that used no cache is metered exactly as before.
        cached = ({'cache_write_tokens': written, 'cache_read_tokens': read}
                  if written or read else {})
        from integrations.agent_engine.budget_gate import meter_llm_call
        meter_llm_call(model=(body or {}).get('model') if isinstance(body, dict) else None,
                       tokens_in=tokens_in, tokens_out=tokens_out, task_source='own',
                       **cached)
    except Exception as e:
        logger.debug("[outbound] metering skipped: %s", e)


def _day_cap_refusal(httpx_module, request, body):
    """HARTOS's own answer in place of a call the Claude day cap no longer
    allows, or None when the call may go out.

    The cap was read only where the expert is OFFERED (ModelRegistry._offered),
    so a turn that already held the expert kept calling it: live on central
    2026-10-25, request daemon_fbcaabe0-2910-4e3c-a7ef-06d244992ebb went on
    calling api.anthropic.com after the selector had logged "claude day budget
    spent: $3.62 of $3.30", and the day closed at $4.39.  Every call that holds
    the configured expert (_holds_the_expert) now asks the same gate
    (budget_gate.expert_budget_allows) before it leaves; only the capped family
    is ever refused.  A call to the node's own model is never refused, even
    when that model is a Claude model: the cap governs the expert, and
    refusing the node's own model would block the turn instead of
    withholding anything.

    The refusal is a 429 with ``x-should-retry: false`` (Kong's Claude fuse
    answers 429 too): the openai SDK raises it without retrying, autogen moves
    to the next entry of the turn's config_list, and with_local_fallback ends
    every expert override with the node's own model.  So the turn goes on, on
    the node's own model, as when the expert is not offered.  The refusal
    never reaches the provider, the meter or the breaker.  Calls already past
    this check when the ledger crosses still complete: the day can close above
    the cap by what was in flight, never by more.

    A gate that cannot run lets the call go, logged: _offered withholds the
    expert from every new turn when the gate fails, so this only decides the
    turns already holding it.
    """
    if not _holds_the_expert(request, body):
        return None
    model = body.get('model')
    try:
        from integrations.agent_engine.budget_gate import expert_budget_allows
        allowed, why = expert_budget_allows(model)
    except Exception as e:
        logger.warning("[outbound] day cap not checked for %s: %s", model, e)
        return None
    if allowed:
        return None
    logger.warning("[outbound] %s call refused before it left: %s", model, why)
    return httpx_module.Response(
        429, request=request,
        headers={'x-should-retry': 'false'},
        json={'error': {'type': 'rate_limit_error', 'code': 'hartos_day_budget',
                        'message': why}})


#: The ``code`` of HARTOS's own answer that no completion came
#: (_no_completion_answer): its 502 for a 2xx reply with no completion, and
#: its 503 for the node's own model still loading when the wait for it ran
#: out (wait_while_loading, #291E).  A reader that retries 5xx replies reads
#: it through is_no_completion_answer: the provider sent nothing, and asking
#: again only spends another call, or waits the same bound again (review of
#: f8af9b3af: agent_lightning's re-sample loop made 3 calls, then returned a
#: fallback sentence as the Assistant's answer).
NO_COMPLETION_CODE = 'hartos_no_completion'


def is_no_completion_answer(exc) -> bool:
    """Is ``exc`` the openai SDK's exception for _no_completion_answer's
    502 or 503?  Read from the error object the SDK keeps (``code``, else
    ``body['code']``), never from the message text."""
    code = getattr(exc, 'code', None)
    if code is None:
        body = getattr(exc, 'body', None)
        if isinstance(body, dict):
            code = body.get('code')
    return code == NO_COMPLETION_CODE


def _not_a_completion(response, status) -> Optional[str]:
    """Why a 2xx chat/completions reply carries no completion, in plain words,
    or None when it carries one, is not a 2xx, or was never buffered.

    A completion is a JSON object whose ``choices`` is a non-empty list of
    objects that each carry a ``message`` object: what autogen's
    ``message_retrieval`` (and langchain, and every other reader of a chat
    completion) iterates and indexes into.  The words say which part was
    missing and quote the provider's own ``error`` object when it sent one,
    or the body itself when it is not JSON (the provider's words either
    way), capped at _RESP_ERROR_CAP; no other field of the reply is copied.

    The bytes are parsed as httpx's Response.json parses them (json.loads on
    bytes detects the encoding, a UTF byte order mark included): decoding
    them as text first made a real completion that starts with a BOM 'not a
    JSON object' (review of f8af9b3af).

    Same read discipline as _response_error: only ``_content``, which httpx
    sets when a non-streaming send has already buffered the body.  A stream
    is never read here, and neither is anything that is not the bytes httpx
    buffers (a stand-in's invented attribute is not a body).
    """
    try:
        if not (isinstance(status, int) and 200 <= status < 300):
            return None
        raw = getattr(response, '_content', None)
        if not isinstance(raw, (bytes, bytearray)):
            return None
        raw = bytes(raw)
        if not raw.strip():
            return 'an empty body'
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            said = 'not a JSON object: ' + raw.decode('utf-8', 'replace').strip()
        else:
            choices = data.get('choices')
            if isinstance(choices, list) and choices and all(
                    isinstance(c, dict) and isinstance(c.get('message'), dict)
                    for c in choices):
                return None
            if 'choices' not in data:
                said = 'no choices field'
            elif not isinstance(choices, list):
                said = 'choices was %s' % json.dumps(choices, default=str)[:40]
            elif not choices:
                said = 'choices was empty'
            else:
                said = 'a choice carried no message'
            err = data.get('error')
            if err:
                said += '; its error: ' + (
                    err if isinstance(err, str)
                    else json.dumps(err, ensure_ascii=False, default=str))
        if len(said) > _RESP_ERROR_CAP:
            said = said[:_RESP_ERROR_CAP] + '...[cut]'
        return said
    except Exception:
        # A hook that cannot read the reply returns it as it came.  Every
        # expected miss returned above, so this one is unexpected: say why.
        logger.warning("a 2xx reply could not be read for its completion; "
                       "it goes on as it came", exc_info=True)
        return None


def _no_completion_answer(httpx_module, request, response, status,
                          still_loading_s=None):
    """HARTOS's own answer in place of a 2xx reply that carries no
    completion (or, given ``still_loading_s``, of a model's last "Loading
    model" 503), or None to return the reply as it came.

    Measured on central 2026-11-03 (read-only, 72 h of docker logs): 433 of
    2,236 OpenRouter calls answered 200, and 418 times in the same window
    autogen raised ``TypeError: 'NoneType' object is not iterable`` in
    ``OpenAIClient.message_retrieval``, each time after an OpenRouter 200
    (the ``choices`` it iterated was None).  ``OpenAIWrapper.create`` moves to the next
    config entry only when the client raises ``APIError``; a 200 raises
    nothing, so the empty reply was returned as a completion, the turn died
    on the snag reply when it was read, and the next entry (the node's own
    model, which with_local_fallback puts last in every override) was never
    tried.

    The answer is a 502 of type ``server_error`` with ``x-should-retry:
    false``, the same mechanism as _day_cap_refusal's 429: the openai SDK
    raises InternalServerError once without retrying (a retry would spend
    another call, against a free tier's daily cap, on a provider that just
    sent no completion), and autogen moves to the next entry.  With no entry
    left the turn fails as before: ``server_error`` is one of
    core.agent_tools._INTERNAL_ERROR_MARKERS, so the person still reads the
    snag reply.  The provider's words are logged here, since the hosted path
    writes no record of the reply.

    The caller has already fed the breaker and the meter from the real reply:
    a 200 says the account is in good standing, and a reply the provider
    billed was paid for whether or not it held a completion.

    ``still_loading_s``: the node's own model was still answering "Loading
    model" after the hook waited that many seconds for it
    (wait_while_loading, #291E W1c).  The answer is then a 503 in place of
    the engine's last one, by the same mechanism: no completion came, and
    asking again only waits the same bound again.  Its words keep the
    engine's "Loading model", so says_loading still reads it as a load
    (core.agent_tools.user_facing_error gives the person LLM_LOADING_REPLY).
    """
    if still_loading_s is None:
        why = _not_a_completion(response, status)
        if why is None:
            return None
        answer_status = 502
        message = 'the provider answered %s with no completion: %s' % (status, why)
    else:
        why = 'still loading after %.0f s' % still_loading_s
        answer_status = 503
        message = 'Loading model: the local model was %s' % why
    host = str(getattr(getattr(request, 'url', None), 'host', '') or '')
    try:
        answer = httpx_module.Response(
            answer_status, request=request,
            headers={'x-should-retry': 'false'},
            json={'error': {'type': 'server_error', 'code': NO_COMPLETION_CODE,
                            'message': message}})
    except Exception as e:
        # A hook may never fail an LLM call: the reply goes back as it came.
        logger.warning("[outbound] %s answered %s with no completion (%s); "
                       "could not answer in its place: %s", host, status, why, e)
        return None
    logger.warning("[outbound] %s answered %s with no completion (%s); "
                   "counted as a failed call", host, status, why)
    return answer


def _hosted_body(request):
    """The JSON body of a hosted chat/completions request, read without
    mutation, or None.  Only for header stamping and metering: the hosted
    path never trims (the n_ctx trim is the local llama-server's)."""
    try:
        raw = bytes(request.content or b'')
        body = json.loads(raw.decode('utf-8')) if raw else None
        return body if isinstance(body, dict) else None
    except Exception:
        return None


_native_skips_reported = set()


def _claude_native_request(httpx_module, request, body):
    """The Messages API request that replaces a configured endpoint's call to
    Anthropic's OpenAI compatibility layer, so the prompt can be cached
    (core.claude_native), or None to send the request as it came.

    None for any other host, and for a request core.claude_native does not
    map one to one (it goes to the compatibility layer unchanged).  A request
    that cannot be built is sent as it came too: a hook may never fail an LLM
    call.  Each reason is logged once."""
    try:
        from core import claude_native
        if not claude_native.is_compat_call(request.url):
            return None
        return claude_native.native_request(
            httpx_module, request, claude_native.messages_body(body))
    except Exception as e:
        why = '%s: %s' % (type(e).__name__, e)
        if why not in _native_skips_reported:
            _native_skips_reported.add(why)
            logger.warning("[outbound] Claude call sent without prompt caching "
                           "(compatibility layer, as it came): %s", why)
        return None


def _log_claude_cache_use(body, response) -> None:
    """One INFO line per Claude call sent natively: its prompt tokens and how
    many were written to and read from the prompt cache, so the cache hit
    rate can be read from the node's log after a deploy (review of
    2fc216a38, MF-4: nothing recorded the cache counts).  Never raises."""
    try:
        usage = _response_usage(response)
        if usage is None:
            return
        tokens_in, tokens_out, written, read = usage
        logger.info("[claude-native] model=%s request_id=%s prompt=%d output=%d "
                    "cache_write=%d cache_read=%d",
                    (body or {}).get('model') if isinstance(body, dict) else None,
                    _get_request_id(), tokens_in, tokens_out, written, read)
    except Exception as e:
        logger.debug("[claude-native] usage line skipped: %s", e)


def _send_claude_native(httpx_module, orig_send, client, request, native, kwargs):
    """Send the Messages API request ``native`` on the caller's own client
    and return its reply as the chat/completions response the caller reads,
    bound to the caller's ``request``."""
    from core import claude_native
    reply = orig_send(client, native, **kwargs)
    try:
        reply.read()
    finally:
        reply.close()
    response = claude_native.chat_response(httpx_module, request, reply)
    _log_claude_cache_use(_hosted_body(request), response)
    return response


async def _asend_claude_native(httpx_module, orig_send, client, request, native, kwargs):
    """The AsyncClient twin of _send_claude_native."""
    from core import claude_native
    reply = await orig_send(client, native, **kwargs)
    try:
        await reply.aread()
    finally:
        await reply.aclose()
    response = claude_native.chat_response(httpx_module, request, reply)
    _log_claude_cache_use(_hosted_body(request), response)
    return response


_CONFIGURED_ENDPOINTS_TTL = 30.0
_configured_endpoints_cache = (0.0, frozenset())


def _host_port(url_text):
    """(host, port) of a URL string, the port defaulted by scheme; None when
    there is no host."""
    try:
        from urllib.parse import urlsplit
        parts = urlsplit(str(url_text or ''))
        host = (parts.hostname or '').lower()
        if not host:
            return None
        port = parts.port
        if port is None:
            port = 443 if parts.scheme == 'https' else 80 if parts.scheme == 'http' else None
        return (host, port)
    except Exception:
        return None


def _configured_endpoints() -> frozenset:
    """(host, port) of every LLM endpoint this node is CONFIGURED to call:
    the main backend (core.autogen_config.resolve_llm_backend), the expert
    trio (resolve_expert_backend) and OPENAI_BASE_URL (the langchain path's
    base).  Re-read every _CONFIGURED_ENDPOINTS_TTL seconds."""
    global _configured_endpoints_cache
    now = time.time()
    if now - _configured_endpoints_cache[0] < _CONFIGURED_ENDPOINTS_TTL:
        return _configured_endpoints_cache[1]
    found = set()
    try:
        from core.autogen_config import resolve_expert_backend, resolve_llm_backend
        for resolver in (lambda: (resolve_llm_backend() or (None, None))[1],
                         resolve_expert_backend):
            try:
                entry = resolver()
                hp = _host_port((entry or {}).get('base_url')) if isinstance(entry, dict) else None
                if hp:
                    found.add(hp)
            except Exception:
                continue
    except Exception as e:
        logger.debug("configured LLM backends not read: %s", e)
    # The three keys the deploy check names (HEVOLVE_LLM_ENDPOINT_URL,
    # OPENAI_BASE_URL, HEVOLVE_LOCAL_LLM_URL) are read directly too: a node
    # that names an endpoint has configured it, whatever its tier resolves to.
    for var in ('HEVOLVE_LLM_ENDPOINT_URL', 'OPENAI_BASE_URL', 'HEVOLVE_LOCAL_LLM_URL'):
        hp = _host_port(os.environ.get(var, ''))
        if hp:
            found.add(hp)
    _configured_endpoints_cache = (now, frozenset(found))
    return _configured_endpoints_cache[1]


def _url_host_port(url):
    """(host, port) of a request's URL object, the port defaulted by scheme;
    None when there is no host.  The URL-object twin of _host_port."""
    host = str(getattr(url, 'host', '') or '').lower()
    if not host:
        return None
    port = getattr(url, 'port', None)
    if port is None:
        scheme = str(getattr(url, 'scheme', '') or '')
        port = 443 if scheme == 'https' else 80 if scheme == 'http' else None
    return (host, port)


def _is_configured_endpoint(url) -> bool:
    """Is this hosted URL one of the node's configured LLM endpoints (the
    gateway, or a provider the owner pointed a trio at)?  Only those calls
    carry HARTOS's lane and model headers and feed the dollar meter; a call
    to any other host (a person's own cloud key through some other path) is
    left byte-for-byte and header-for-header as it was (owner rule
    2026-10-06: the cloud request stays unchanged where the routing does not
    apply; review of 8947e2753, M3)."""
    try:
        hp = _url_host_port(url)
        return hp is not None and hp in _configured_endpoints()
    except Exception:
        return False


def _holds_the_expert(request, body) -> bool:
    """Is this hosted call the configured expert's: the expert trio's model
    (core.autogen_config.resolve_expert_backend) at its endpoint's host, port
    and base path?  The Claude day cap governs the expert alone (budget_gate:
    the cap only has anything to cap where an expert trio is configured), so
    the node's own model, even a Claude model on the same gateway, is never
    refused by it.  An expert trio that names the node's own model at its own
    endpoint is no expert: the model registry never offers it
    (ensure_configured_expert_registered, the same llm_target rule), so a
    call to it is the node's own call."""
    try:
        from core.autogen_config import names_own_llm, resolve_expert_backend
        expert = resolve_expert_backend()
        if not expert or not isinstance(body, dict):
            return False
        if names_own_llm(expert):
            return False
        if str(body.get('model') or '').strip() != str(expert.get('model') or '').strip():
            return False
        base = str(expert.get('base_url') or '')
        if _host_port(base) != _url_host_port(request.url):
            return False
        from urllib.parse import urlsplit
        prefix = urlsplit(base).path.rstrip('/')
        path = str(getattr(request.url, 'path', '') or '')
        return path == prefix or path.startswith(prefix + '/')
    except Exception as e:
        logger.warning("[outbound] could not tell whether a call holds the expert: %s", e)
        return False


def _send_and_feed(httpx_module, orig_send, client, request, kwargs):
    """Run a HOSTED (non-target) chat/completions send and feed the provider
    breaker with its real status.  Body bytes are never touched; the response
    object is returned as-is and an exception is re-raised bare (exceptions do
    not feed the breaker).

    When the host is one of the node's CONFIGURED endpoints, the lane and
    model headers are stamped and the completed call is metered here too
    (review of 065cef8bb, C1): the configured endpoint on central is Kong at
    /llm/v1/..., whose path is not the local target's, so every Claude call
    took this branch unlabelled and unmetered, the day cap never saw a dollar
    and Kong routed the calls to its default lane.  Of the calls it meters,
    those that hold the configured expert are the ones the day cap can refuse
    (_day_cap_refusal), and a 2xx reply that carries no completion is
    answered as a failed call (_no_completion_answer).  A Claude call to
    Anthropic's compatibility layer goes to the Messages API instead, with
    its prompt cached (_claude_native_request), and its reply comes back as
    the chat completion the caller reads.  Any other host is left exactly as
    it was (_is_configured_endpoint)."""
    gateway = _is_configured_endpoint(request.url)
    body = _hosted_body(request) if gateway else None
    native = None
    if gateway:
        _annotate_request(request, body)
        refusal = _day_cap_refusal(httpx_module, request, body)
        if refusal is not None:
            return refusal
        native = _claude_native_request(httpx_module, request, body)
    if native is not None:
        response = _send_claude_native(httpx_module, orig_send, client, request,
                                       native, kwargs)
    else:
        response = orig_send(client, request, **kwargs)
    _status = getattr(response, 'status_code', None)
    _feed_provider_breaker(request.url, _status, response)
    _note_finish_reason(response)
    if gateway:
        _meter_response(body, response, _status)
        answer = _no_completion_answer(httpx_module, request, response, _status)
        if answer is not None:
            return answer
    return response


# ─── Hard trim to fit n_ctx (zero-tolerance context overflow) ───
# Architecture note (2026-05-23): autogen and langchain both build
# their own OpenAI clients from config; we cannot route them through a
# caller-side ``llm_client.llm_call`` because their internal call sites
# live inside third-party code.  The httpx wire layer is the ONLY
# place every framework's traffic converges (autogen → openai SDK →
# httpx; langchain → openai/langchain-openai → httpx; raw requests.post
# in the dispatcher draft path bypasses httpx but is the 5 % minority).
# So the trim has to happen here too — it cannot live exclusively at
# the caller-side interface.  When we later add ``llm_client.llm_call``
# for our own code, the trim is idempotent (no-ops on already-fit
# bodies) so applying it at both layers is safe.
#
# Production evidence motivating this fix (2026-05-20 22:22-22:28):
# autogen's recipe-request retry path on ``initiate_chat`` with
# ``clear_history=False`` accumulated chat_instructor history past
# the 12288 / N_slots per-slot budget → llama-server 500 'Context
# size has been exceeded' → cascading json_repair/ast.literal_eval
# log spam + invalid FSM transitions.  Soft autogen-level token
# limiters didn't help — they cap per-message, not aggregate.
#
# Reuses canonical primitives (zero parallel paths):
#   * Token counting:   core.token_utils.count_tokens_for_messages
#                       (single tiktoken-with-fallback impl shared with
#                       budget_gate)
#   * Constants:        core.constants.LLAMA_CTX_SIZE_DEFAULT,
#                       LLAMA_SLOTS_DEFAULT,
#                       WIRE_TRIM_SAFETY_MARGIN_TOKENS,
#                       WIRE_TRIM_MARKER
#   * Multimodal text:  core.token_utils._content_to_text


def _live_ctx_geometry():
    """``(n_ctx, total_slots)`` as the RUNNING llama-server reports them.

    Returns None when the server cannot be read — caller falls back to the
    constant, i.e. exactly the pre-2026-09-11 behaviour.

    ``/props`` carries ``default_generation_settings.n_ctx`` and a top-level
    ``total_slots``.  The n_ctx there is the PER-SLOT ceiling: llama-server
    quotes the same number when it refuses an over-length body
    (``'n_ctx': 8192, 'n_prompt_tokens': 11817``), so it is what one request
    may spend, already partitioned.  Do not divide it again.

    Deliberately NOT memoised.  #818/D53 sized this from a 117-second-old
    VRAM memo read across a llama-server teardown, pinned 4096 for a whole
    session and that is why CREATE was dead; a TTL does not help because the
    stale read happens INSIDE the window.  llama-server respawns on VRAM-tier
    changes, model switches and watchdog restarts, and the budget has to
    follow it within the same process.  The cost is one loopback GET with a
    1.5s cap on a path that is already making a multi-second LLM call.
    """
    try:
        from core.port_registry import get_local_llm_url
        from core.http_pool import pooled_get
        base = get_local_llm_url().rstrip('/')
        if base.endswith('/v1'):
            base = base[:-3]
        resp = pooled_get(base.rstrip('/') + '/props', timeout=1.5)
        if getattr(resp, 'status_code', 0) != 200:
            return None
        props = resp.json()
        n_ctx = int((props.get('default_generation_settings') or {}).get('n_ctx') or 0)
        slots = max(1, int(props.get('total_slots') or 1))
        return (n_ctx, slots) if n_ctx > 0 else None
    except Exception:
        return None


def _server_prompt_tokens(body: dict):
    """The prompt tokens the RUNNING llama-server would bill for ``body``:
    its own chat template rendered around the messages and the tool block,
    tokenized with the model's own vocabulary.  None when the server cannot
    say (not llama-server, down, an older build without the endpoints).

    MEASURED 2026-11-28 on the owner's desktop (Qwen3.5-4B, --jinja,
    --reasoning-format deepseek, one slot; two tool-carrying agent bodies of
    9,508 and 8,310 tokens): /apply-template + /tokenize equals the chat
    path's own ``prompt_n`` exactly (difference 0), answers in 60-85 ms, and
    is not held up by a decode running on the slot (58-78 ms during a
    256-token generation).

    Not memoised, for the reason _live_ctx_geometry is not: the answer
    belongs to this body and this server.  Two loopback POSTs, asked only
    for a body the wire is about to cut (see ContextFit.trim_to_budget).

    A server that did not answer is left alone for ten times as long as the
    failed ask took (review of de6bd1030: a hung server added up to 6 s to
    every request about to be cut, most agent turns).  So a server that
    hangs for 3 s is asked again after 30 s, one that refuses at once is
    asked again at once, and asking never costs more than a tenth of the
    time.  An answer of any kind ends the quiet spell.
    """
    global _server_count_quiet_until
    started = time.monotonic()
    if started < _server_count_quiet_until:
        return None
    try:
        from core.port_registry import get_local_llm_url
        from core.http_pool import get_http_session
        base = get_local_llm_url().rstrip('/')
        if base.endswith('/v1'):
            base = base[:-3]
        base = base.rstrip('/')
        session = get_http_session()
        asked = {'messages': body.get('messages') or []}
        if body.get('tools'):
            asked['tools'] = body['tools']
        rendered = session.post(base + '/apply-template', json=asked, timeout=3)
        if getattr(rendered, 'status_code', 0) != 200:
            return None
        prompt = rendered.json().get('prompt')
        if not isinstance(prompt, str) or not prompt:
            return None
        counted = session.post(base + '/tokenize', json={'content': prompt},
                               timeout=3)
        if getattr(counted, 'status_code', 0) != 200:
            return None
        tokens = counted.json().get('tokens')
        return len(tokens) if isinstance(tokens, list) and tokens else None
    except Exception:
        now = time.monotonic()
        _server_count_quiet_until = now + 10 * (now - started)
        return None


# Until when _server_prompt_tokens does not ask (time.monotonic seconds).
_server_count_quiet_until = 0.0


def _get_budget_per_slot() -> int:
    """Per-slot input token budget — MEASURED from the server, not declared.

    Order:
      * ``HEVOLVE_LLAMA_CTX_SIZE`` — explicit operator override, still wins.
        (Divided by ``HEVOLVE_LLAMA_SLOTS`` because that constant is a TOTAL.)
      * the running llama-server's ``/props`` — the truth.
      * ``core.constants.LLAMA_CTX_SIZE_DEFAULT`` — last resort, server down.

    WHY THE PROBE EXISTS (live 2026-09-11, installed build).  This returned
    12288 while llama-server ran 8192, so every body was over-budgeted by
    4,096 tokens; the "zero-tolerance overflow" guard passed requests the
    server then refused with ``exceed_context_size_error``, and reuse logged
    ``robust completion-advance FAILED ... the pipeline did not advance`` for
    sessions ..._18163818525 and ..._1923323102 — the agents never reached
    their goals.

    WHY THE OVERRIDE DID NOT SAVE US — CORRECTED 2026-09-11, and the earlier
    claim in ba1daf05e's message ("nothing ever sets it") is WITHDRAWN as
    measurably wrong.  Nunba's ``llama/llama_config.py:1970`` DOES set
    ``HEVOLVE_LLAMA_CTX_SIZE`` (and ``HEVOLVE_LLAMA_SLOTS``), on the line
    immediately above the ``--ctx-size`` / ``--parallel`` flags it hands the
    server, so on the SPAWN path the env is authoritative by construction and
    this probe never runs.

    The hole is the OTHER path.  Nunba adopts an already-running llama-server
    on :8080 without a geometry identity check (#756), and that path never
    reaches the spawn code, so the env stays unwritten and
    ``LLAMA_CTX_SIZE_DEFAULT`` (12288) wins against whatever the adopted
    server is actually running.  That is the measured split in the historical
    logs — 226 wire-trim lines reporting n_ctx 8192 (spawned, env written)
    against 26 reporting 12288 (adopted, constant) — and it is exactly the
    shape of memory/feedback_declaration_is_not_a_guard.md: constants.py:71
    declares the env "must match the --ctx-size cmdline" with nothing
    enforcing it on every path.  Asking the server turns that declaration into
    a measurement on BOTH paths.
    """
    from core.constants import LLAMA_CTX_SIZE_DEFAULT, LLAMA_SLOTS_DEFAULT
    try:
        _override = os.environ.get('HEVOLVE_LLAMA_CTX_SIZE')
        if _override:
            slots = max(1, int(os.environ.get('HEVOLVE_LLAMA_SLOTS',
                                               str(LLAMA_SLOTS_DEFAULT))))
            return int(_override) // slots
        live = _live_ctx_geometry()
        if live:
            return live[0]
        slots = max(1, int(os.environ.get('HEVOLVE_LLAMA_SLOTS',
                                           str(LLAMA_SLOTS_DEFAULT))))
        return LLAMA_CTX_SIZE_DEFAULT // slots
    except Exception:
        return LLAMA_CTX_SIZE_DEFAULT


def _min_message_budget(per_slot: int) -> int:
    """Tokens the MESSAGES must always be left, whatever the schema costs.

    The floor of both halves of the slot's one split: :func:`_schema_room`
    leaves it beside every schema the selection path keeps
    (``core.agent_tools.fit_schema_to_ctx``), and :func:`_message_budget`
    never trims a request that carries a schema below it -- so the wire's
    floor and the selection path's ceiling are the same number by
    construction.
    """
    return max(512, int(per_slot) // 4)


#: What llama-server bills beyond the wire's own count of a request.  The wire
#: counts with tiktoken (core.token_utils); the server tokenizes with the
#: model's own vocabulary and renders the chat template around every message
#: and the tool block.  MEASURED 2026-10-20 on the owner's desktop (Qwen3.5-4B,
#: n_ctx_slot 12288, one slot), the 377 autogen bodies of 16:08-17:38 that
#: pair with their llama-server task: the server counted at most 407 tokens
#: more than count_tokens_for_messages + _schema_tokens (5.7% of a 7,065-token
#: body, 3.4% or less above 8,192), and the HTTP 400 of 17:07:35 was billed
#: 14,798 against the wire's 14,476 (+322).  Mostly template, so it does not
#: shrink with the slot: one flat reserve, with headroom over the most
#: measured.  WIRE_TRIM_SAFETY_MARGIN_TOKENS covers it whenever the slot also
#: holds max_tokens; this is the part that holds when it does not.
_PROMPT_OVERHEAD_TOKENS = 512


def _schema_room(per_slot: int) -> int:
    """Tokens a tool schema may cost in a slot of ``per_slot`` tokens: the
    slot less the messages' floor and what the server adds to the wire's
    count.

    The schema half of the slot's one split; :func:`_message_budget` is the
    message half.  A schema this size or smaller, with the messages trimmed
    to their floor, is a request llama-server takes.  Past it the trim can
    only report the schema: it never cuts one.
    """
    per_slot = int(per_slot)
    return per_slot - _min_message_budget(per_slot) - _PROMPT_OVERHEAD_TOKENS


def _message_budget(per_slot: int, max_tokens: int, tools_tokens: int,
                    margin: int | None = None) -> int:
    """Tokens the MESSAGES of one request may spend: the wire trim's budget,
    the message half of the slot's one split (:func:`_schema_room` is the
    schema half).

    The slot less ``max_tokens``, ``WIRE_TRIM_SAFETY_MARGIN_TOKENS`` and the
    tool schema -- but a schema never takes the messages below
    :func:`_min_message_budget`, the floor :func:`_schema_room` leaves beside
    every schema the selection path keeps; the generation reserve and the
    margin give way first.  Without a schema the reserves alone decide, and
    the floor holds only when they leave nothing, as before.

    WHY THE FLOOR FOR A SCHEMA.  The fit admits a schema on the floor's
    promise, and the trim broke it: 7424 - schema at n_ctx 12288, under the
    floor for every schema from 4353 to 7423.  Measured 2026-10-20
    (16:08-17:38): 31 Helper bodies were trimmed to message budgets of 316
    to 2,730 tokens beside schemas the fit had kept.
    """
    from core.constants import WIRE_TRIM_SAFETY_MARGIN_TOKENS
    # ``margin`` is what the server bills beyond the wire's own count.  The
    # constant is a guess made for every body; a caller that asked the server
    # about ITS body passes what was measured (_measured_margin).
    if margin is None:
        margin = WIRE_TRIM_SAFETY_MARGIN_TOKENS
    budget = (int(per_slot) - int(max_tokens)
              - int(margin) - int(tools_tokens))
    if tools_tokens or budget <= 0:
        budget = max(budget, _min_message_budget(per_slot))
    return budget


def _measured_margin(body: dict, wire_tokens: int):
    """What the running server bills for ``body`` beyond the wire's count of
    it (messages + tool schema), plus _PROMPT_OVERHEAD_TOKENS; None when the
    server cannot be asked.

    WHY.  WIRE_TRIM_SAFETY_MARGIN_TOKENS (2,816) is held back from every
    body in case the server counts more than the wire does.  Measured on the
    owner's desktop 2026-11-28, 61% of live agent turns were cut by the wire
    with a median 25,280 characters of system prompt removed, while the
    server's own records over 7,895 requests never passed 9,925 of 12,288
    tokens: the reserve was holding back room the request could have used.
    The server answers the question exactly in 60-85 ms
    (_server_prompt_tokens), so a body about to be cut is measured instead
    of guessed.

    The measured difference is taken on the body BEFORE the cut.  What is
    left after a cut is a different mix of text, so the flat overhead
    reserve (headroom over the most the wire was ever seen to under-count,
    407) is kept on top of it.  Never larger than the constant it replaces:
    a body the server counts far above the wire keeps today's margin.
    """
    from core.constants import WIRE_TRIM_SAFETY_MARGIN_TOKENS
    exact = _server_prompt_tokens(body)
    if exact is None:
        return None
    over = max(0, int(exact) - int(wire_tokens))
    return min(WIRE_TRIM_SAFETY_MARGIN_TOKENS, over + _PROMPT_OVERHEAD_TOKENS)


#: The least a request that names no max_tokens is given to write: the 2048
#: every such request was pinned to before output_token_budget (#734).  A
#: prompt too long for its slot keeps the room and the output it had then.
OUTPUT_TOKEN_FLOOR = 2048
#: The most such a request is given, however much its slot leaves: the plan
#: writer's largest measured plan (the merged speech agent, 10 flows and 51
#: steps, about 2,300 tokens) fits with room, and a reply that never stops
#: is still bounded (#734).
OUTPUT_TOKEN_CEILING = 4096
#: The least such a request keeps for its reply when its newest tool result
#: would otherwise be cut (ContextFit.trim_to_budget).  Of 318 such calls in
#: about 25 hours on the desktop, the longest reply was 570 tokens
#: (2026-12-22, #319).
OUTPUT_TOKEN_FLOOR_BESIDE_RESULT = OUTPUT_TOKEN_FLOOR // 2


def output_token_budget(per_slot: int, prompt_tokens: int,
                        floor: int = OUTPUT_TOKEN_FLOOR) -> int:
    """The max_tokens of a request that names none: what its prompt (the
    messages and the tool schema) leaves of a slot of ``per_slot`` tokens
    beside ``WIRE_TRIM_SAFETY_MARGIN_TOKENS``, never below ``floor``
    (OUTPUT_TOKEN_FLOOR, or less when the reply gave room to a tool result)
    nor above OUTPUT_TOKEN_CEILING.

    The output half of the split :func:`_message_budget` sizes the trim by,
    so the two never disagree: when the prompt leaves at least the floor,
    max_tokens + the prompt + the margin is the slot, and the prompt is the
    trim's whole budget; when it leaves less, the output gets the floor and
    the trim shortens the prompt to what the floor leaves.

    Measured 2026-11-24 (the merged speech agent on the desktop's 12288
    slot): the writer named no max_tokens, so the wire pinned 2048, and its
    10-flow plan of about 2,300 tokens stopped at 2048 ('length') after a
    5,700-token first call that left 3,772.  12288 -> 3772 for that call.

    For the node's own llama-server only, the one server whose calls the
    wire trims: its output is bounded by the slot, which is this split.  A
    hosted model's call is never trimmed here, and its provider's own cap
    applies on that path (core.claude_native.MAX_TOKENS_WHEN_UNSET), so no
    provider table is read in core (review of 72b5db708)."""
    from core.constants import WIRE_TRIM_SAFETY_MARGIN_TOKENS
    left = int(per_slot) - int(prompt_tokens) - WIRE_TRIM_SAFETY_MARGIN_TOKENS
    return min(max(left, floor), OUTPUT_TOKEN_CEILING)


def prompt_token_room(max_tokens: int) -> int:
    """Tokens one message-only request may spend on the node's own
    llama-server beside ``max_tokens``: :func:`_message_budget` of the LIVE
    per-slot n_ctx (:func:`_get_budget_per_slot`).  For a caller whose
    request the wire never sizes (one sent with requests, not httpx), so it
    can fit its own prompt by the same split."""
    return _message_budget(_get_budget_per_slot(), max_tokens, 0)


def schema_token_room() -> int:
    """Tokens a request's tool schema may spend against the LIVE n_ctx.

    :func:`_schema_room` of ``_get_budget_per_slot()``.  Public because the
    SELECTION path (core.agent_tools) has to ask it before it offers a tool
    set; everything about the answer — the live ``/props`` probe, the
    ``HEVOLVE_LLAMA_CTX_SIZE`` override, the constant backstop, and the split
    the trim spends the same slot by — stays here.

    PROMPT-SIDE ONLY, and deliberately so.  ``max_tokens`` and
    ``WIRE_TRIM_SAFETY_MARGIN_TOKENS`` are NOT subtracted: llama-server's 400
    is ``n_prompt_tokens >= n_ctx``, and reserving the 2,048-token generation
    budget as well would put the room at 4096-2048-2816-1024 = -1792 and prune
    the 23-tool set that measurably works.  Measured 2026-09-22 against both
    populations at n_ctx 4096 (room then 3072, now 2560):

        23 tools = 2489 tok -> fits    (516 such bodies returned 200)
        50 tools = 5782 tok -> prune   ( 20 such bodies returned 400)
        60 tools = 7712 tok -> prune   ( 16 such bodies returned 400)

    What llama-server adds to the wire's count (_PROMPT_OVERHEAD_TOKENS) IS
    subtracted, because it is prompt-side too.  Without it a schema at the
    room, its messages at the floor, was n_ctx by the wire's count and over
    it by the server's.  Measured 2026-10-20 17:07:35: a Helper body of 3,038
    message + 11,438 schema tokens was billed 14,798 against n_ctx 12,288 and
    refused; the room was 9,216 and is 8,704.

    Generation overrun is the OTHER failure; the trim reserves for it
    whenever the slot holds it beside the floor.
    """
    return _schema_room(_get_budget_per_slot())


def hosted_models(config_list):
    """The model names in ``config_list`` when no entry of it calls the local
    llama-server, else None: the rule for which turns the llama-server's
    window governs.

    Each entry's base_url is judged by the wire's own rule
    (:func:`endpoint_is_local_target`, built on the _is_target_request that
    decides which calls the trim touches), so every reader agrees with the
    trim on it.  None, which keeps the llama-server's bound, when ANY entry
    calls the llama-server: with_local_fallback ends a turn's list at the
    node's own backend and autogen hands every entry the same request, which
    the wire can never cut.  None too when an entry names no base_url or
    there is no list to read.  Moved here from
    core.agent_tool_menu._hosted_turn_models (the schema fit), which reads it
    for an agent, so the message caps (:func:`turn_message_room`) read the
    same rule for a config list."""
    if not isinstance(config_list, list) or not config_list:
        return None
    models = []
    for entry in config_list:
        base = entry.get('base_url') if isinstance(entry, dict) else None
        if not base or endpoint_is_local_target(base):
            return None
        models.append(str(entry.get('model') or '?'))
    return models


def wire_fits(config_list) -> bool:
    """True when EVERY entry of ``config_list`` calls the node's own
    llama-server (:func:`endpoint_is_local_target`), so the wire fits every
    request of the turn to the served window and is the one dropper (D6
    round 2, ContextFit.seat_window).  False for any hosted entry --
    [expert, local] included: autogen sends the hosted entry first and the
    wire never trims it -- and for anything that is not a non-empty list.
    :func:`hosted_models` asks "is ANY entry local" (the window governs);
    this asks "is EVERY entry local" (nothing else sees the body).  Public:
    REUSE's forced tool call reads it too (#444,
    hartos.reuse_recipe._reuse_tool_to_force)."""
    if not isinstance(config_list, list) or not config_list:
        return False
    return all(isinstance(e, dict) and endpoint_is_local_target(e.get('base_url'))
               for e in config_list)


def turn_message_room(config_list):
    """Tokens one message of a turn on ``config_list`` may hold whole, or
    None when the turn's model is hosted (:func:`hosted_models`).

    The messages' floor (:func:`_min_message_budget`) of the LIVE per-slot
    n_ctx (:func:`_get_budget_per_slot`: the override, the server's /props,
    the constant backstop): what the wire always leaves the messages beside
    any schema the selection path keeps.  A message this size is one the
    trim's floor can carry, so it is what the seats' token limiter may keep
    of one message (ContextFit.seat_window's turn window, on a turn with a
    hosted entry) and what
    a goal prompt is fitted to (goal_manager.GoalManager.build_prompt).
    12,288 -> 3,072, 8,192 -> 2,048, 4,096 -> 1,024.

    A hosted model's window is not read anywhere on this node and its calls
    are never trimmed (core.agent_tool_menu.fit_schema_to_ctx leaves its
    schema alone for the same reason), so it gets None and each reader keeps
    what it had.  Owner 2026-11-21: "make the agent harness context window
    aware of the model being served".

    Read once per turn (_turn_window, keyed by turn_request_id): every seat
    reply asks this, and with HEVOLVE_LLAMA_CTX_SIZE unset each read is a
    /props call, 1.5 s when the port is closed (review of ac3aa427e: 20
    replies, 20 probes, 1,510 ms each).  A new turn reads the live server
    again, so a respawn between turns is followed; outside a turn (a goal
    prompt built by a daemon) every call reads it."""
    if hosted_models(config_list) is not None:
        return None
    return _min_message_budget(_turn_slot())


def _turn_slot() -> int:
    """The per-slot window this turn reads (:func:`_get_budget_per_slot`),
    read once per turn (keyed by turn_request_id) and every call outside
    one."""
    turn = turn_request_id()
    per_slot = _turn_window.get(turn) if turn else None
    if per_slot is None:
        per_slot = _get_budget_per_slot()
        if turn:
            _turn_window[turn] = per_slot
    return per_slot


def request_message_room(config_list, system_text, tools=None, max_tokens=None,
                         model=None):
    """Tokens the non-system messages of one request may spend beside
    ``system_text`` and ``tools`` on ``config_list``'s model, or None when
    that model is hosted (:func:`hosted_models`, whose calls are never
    trimmed here).

    The wire trim's own budget for such a request (:func:`ContextFit.trim_to_budget`:
    :func:`_message_budget` of the live slot, the request's max_tokens or
    the output budget it would be given, the margin and the tool schema's
    tokens) less what the system message costs, never below 0.  So a
    builder that sizes a message by it adds only what the trim would keep
    without cutting the system prompt: the one sizing rule, asked before
    the request is sent (hartos.helper_ledger.order_with_results sizes an
    order's receipts by it).  0 when the system prompt and tools already
    fill the slot."""
    if hosted_models(config_list) is not None:
        return None
    from core.token_utils import count_tokens_for_messages
    per_slot = _turn_slot()
    tools_tokens = _schema_tokens({'tools': tools}, model) if tools else 0
    system_tokens = (count_tokens_for_messages(
        [{'role': 'system', 'content': str(system_text)}], model)
        if system_text else 0)
    if not max_tokens:
        max_tokens = output_token_budget(per_slot, system_tokens + tools_tokens)
    budget = _message_budget(per_slot, int(max_tokens), tools_tokens)
    return max(0, budget - system_tokens)


#: The per-slot window each turn read (turn_message_room), by turn id.
_turn_window = TTLCache(ttl_seconds=3600, max_size=256, name='turn_window')


def _schema_tokens(body: dict, model=None) -> int:
    """Prompt-token cost of EVERY schema block on the request.

    llama-server bills the serialised schema exactly like message content.
    autogen sends BOTH ``functions`` (legacy OpenAI) and ``tools``; only
    ``tools`` was ever charged, so ``functions`` was free budget that did not
    exist.  Measured on the 2026-08-29 400: functions = 5 entries / 2,918
    chars (~729 tok) alongside tools = 70 entries (~10,181 tok).

    ONE canonical accessor so the budget maths and the post-trim acceptance
    test cannot drift apart — they are the same number by construction.
    """
    from core.token_utils import count_tokens_for_text
    total = 0
    for key in ('tools', 'functions'):
        block = body.get(key)
        if not block:
            continue
        try:
            total += count_tokens_for_text(
                json.dumps(block, ensure_ascii=False), model)
        except (TypeError, ValueError):
            # A non-serialisable block is not ours to fix, but pretending it
            # costs zero is how this bug shipped. Charge from its repr.
            logger.warning(
                "wire-trim: %s block is not JSON-serialisable; charging an "
                "approximate cost so the budget is not silently overstated",
                key)
            total += count_tokens_for_text(repr(block), model)
    return total


# ─── Pointers to what the trim elides ───────────────────────────────────
# Owner direction (2026-09-27): "tool results shd be saved with pointers and
# whatever is trimmed needs pointers to memory"; "the pointer design shd be
# explicitly understood by the LLM ... and a pointer shd not influence the
# context".  Whatever the trim cuts out of a message, or drops as a tool
# result, is saved whole in the agent-data store under the ``elided``
# namespace (core.cache_loaders: the store behind get_data_by_key), and the
# wire carries ``[elided:<id> <n> chars of <kind>]`` in its place.  The id is
# the first 12 hex digits of the text's sha256, so the pointer stays well
# inside the trim's 64-token floor.  ``get_data_by_key(key="elided:<id>")``
# reads the original back a page at a time.  A pointer is metadata only: no
# instruction, no summary.  What it is and how to expand it is said once, in
# a note where the trim first changed a body that carries one
# (ELIDED_POINTER_EXPLANATION, ContextFit._pointer_note).
ELIDED_NAMESPACE = 'elided'
# The store-id prefix every elided item carries (_elided_item), the one the
# eviction sweep matches and core.agent_tools.person_store_id keeps clear of.
ELIDED_ITEM_PREFIX = ELIDED_NAMESPACE + '_'
ELIDED_KEY_PREFIX = 'elided:'
_ELIDED_POINTER_RE = None  # compiled on first use
_ELIDED_MAX_ITEMS = 5000        # items kept on disk; the oldest go first
_ELIDED_MAX_BYTES = 64 * 1024 * 1024  # and bytes kept; the oldest go first
_ELIDED_TTL_S = 24 * 3600       # a REUSE replay reads it within the day
_ELIDED_EVICT_EVERY = 50        # writes between eviction sweeps
_elided_writes = 0
_elided_evict_lock = threading.Lock()
# The end of an agent-data file's name (core.cache_loaders.save_agent_data
# writes <store id>_agent_data.json): what the sweep matches and what
# _keep_elided finds an item's file by.
_AGENT_DATA_SUFFIX = '_agent_data.json'
# The elided items this process wrote: file path -> (sha256 of the text, its
# kind, the data key's fingerprint, the file's size and mtime_ns).
# _keep_elided touches such a file instead of writing it again while it is
# still that write under that key; each sweep keeps only the files it left
# on disk (_evict_elided).
_elided_on_disk = {}
_ELIDED_KINDS = {'tool': 'a tool result', 'user': 'a user turn',
                 'assistant': 'an assistant turn', 'system': 'the system prompt'}
_ELIDED_LISTED_DROPS = 5        # dropped tool results named in the explanation
# Pointers are sent only when the budget is at least this many times what
# the explanation costs (~400 tokens today); below it the explanation
# would crowd out the very text it points at, so plain markers go instead.
_ELIDED_MIN_BUDGET_MULTIPLE = 4

ELIDED_POINTER_EXPLANATION = (
    "\n\nSome messages below were shortened to fit. A mark like "
    "[elided:ID N chars of KIND] stands where text was removed: the mark is "
    "not the content and is not a result. Judge only what is shown. If you "
    "need the removed text and can call tools, call get_data_by_key with "
    "key=\"elided:ID\"; it returns the text a page at a time, and each page "
    "names the offset of the next.")


def elided_pointer(pointer_id: str, n_chars: int, kind: str) -> str:
    """The ONE pointer format: ``[elided:<id> <n> chars of <kind>]``."""
    return f'[{ELIDED_KEY_PREFIX}{pointer_id} {int(n_chars)} chars of {kind}]'


def parse_elided_pointers(text: str) -> list:
    """``[(pointer_id, n_chars, kind), ...]`` for every pointer in ``text`` --
    the parser of :func:`elided_pointer`'s format, defined beside it."""
    global _ELIDED_POINTER_RE
    if _ELIDED_POINTER_RE is None:
        import re as _re
        _ELIDED_POINTER_RE = _re.compile(
            r'\[' + _re.escape(ELIDED_KEY_PREFIX)
            + r'([0-9a-f]{12}) (\d+) chars of ([a-z ]+)\]')
    return [(m.group(1), int(m.group(2)), m.group(3))
            for m in _ELIDED_POINTER_RE.finditer(str(text or ''))]


def strip_elided_pointers(text, marker_line=False):
    """``text`` with every pointer removed, and the space it leaves closed.

    THE text-for-the-user step: every send of a model's text to a person
    calls it -- both branches of CREATE's and REUSE's send_message_to_user1,
    publish_agent_message, the /chat reply (_chat_reply), the hive expert's
    publish and the channel router (tests/unit/
    test_elided_pointer_never_reaches_the_user.py guards the list).  A model
    can copy a pointer from its context into its answer, and a pointer is
    never an answer (owner ruling, 2026-09-27).  Non-text is returned as it
    is.

    ``marker_line``: the wire's own use, where each pointer follows
    WIRE_TRIM_MARKER on a line of its own; the line's newline goes with it,
    so what is left is exactly the plain marker."""
    if not isinstance(text, str) or ELIDED_KEY_PREFIX not in text:
        return text
    import re as _re
    pat = _re.compile(r'[ \t]*\[' + _re.escape(ELIDED_KEY_PREFIX)
                      + r'[0-9a-f]{12} \d+ chars of [a-z ]+\]'
                      + ('\n?' if marker_line else ''))
    return pat.sub('', text)


def _elided_digest(text: str) -> str:
    """The sha256 of ``text``: a pointer's id is its first 12 characters
    (_elided_id); _keep_elided tells an unchanged item by all of it."""
    import hashlib
    return hashlib.sha256(text.encode('utf-8', 'surrogatepass')).hexdigest()


def _elided_id(text: str) -> str:
    return _elided_digest(text)[:12]


def elision_scope(user_id=None, request_id=None) -> str:
    """Whose elided text a pointer may read: a digest of the user the LLM
    call acted for, else of its request id, else 'anon'.

    A pointer resolves only in the scope that wrote it, so one user's
    elided text is never readable through another user's get_data_by_key
    (review of f97b6bed8: the one shared store let anyone with an id read
    it).  With no argument, the scope of the current LLM call: the user id
    ``with_llm_context`` bound, else the thread-local one, else the request
    id."""
    import hashlib
    if user_id is None and request_id is None:
        user_id = _user_id_var.get() or ''
        if not user_id:
            try:
                from hartos.threadlocal import thread_local_data as _tl
                user_id = _tl.get_user_id() or ''
            except Exception:
                user_id = ''
        request_id = '' if user_id else _get_request_id()
    if user_id:
        return 'u' + hashlib.sha256(str(user_id).encode()).hexdigest()[:12]
    if request_id:
        return 'r' + hashlib.sha256(str(request_id).encode()).hexdigest()[:12]
    return 'anon'


def _elided_item(scope: str, pointer_id: str) -> str:
    """The agent-data namespace of ONE elided item: ``elided_<scope>_<id>``."""
    return f'{ELIDED_ITEM_PREFIX}{scope}_{pointer_id}'


def _evict_elided() -> None:
    """Remove elided items older than _ELIDED_TTL_S and, past
    _ELIDED_MAX_ITEMS items or _ELIDED_MAX_BYTES on disk, the oldest.  One
    sweep at a time; never raises."""
    if not _elided_evict_lock.acquire(blocking=False):
        return
    try:
        from core.cache_loaders import AGENT_DATA_DIR
        prefix, suffix = ELIDED_ITEM_PREFIX, _AGENT_DATA_SUFFIX
        items = []
        for entry in os.scandir(AGENT_DATA_DIR):
            if entry.name.startswith(prefix) and entry.name.endswith(suffix):
                try:
                    st = entry.stat()
                    items.append((st.st_mtime, st.st_size, entry.path))
                except OSError as e:
                    logger.debug("wire-trim: elided item unreadable: %s", e)
        items.sort()
        now = time.time()
        excess = max(0, len(items) - _ELIDED_MAX_ITEMS)
        total = sum(size for _, size, _ in items)
        left = set()
        for n, (mtime, size, path) in enumerate(items):
            if (n < excess or total > _ELIDED_MAX_BYTES
                    or now - mtime > _ELIDED_TTL_S):
                try:
                    os.remove(path)
                    total -= size
                    continue
                except OSError as e:
                    logger.debug("wire-trim: elided item not evicted: %s", e)
            left.add(path)
        for path in list(_elided_on_disk):
            if path not in left:
                _elided_on_disk.pop(path, None)
    except Exception as e:
        logger.debug("wire-trim: elided eviction skipped: %s", e)
    finally:
        _elided_evict_lock.release()


def _keep_elided(item: str, record: dict) -> bool:
    """Write ``record`` as ``item`` (core.cache_loaders.save_agent_data) --
    unless this process wrote the same text and kind there, under the data
    key configured now, and the file is still that write (its size and
    mtime): then the file is touched, its mtime being what the sweep orders
    by (_evict_elided).  True when the item is on disk.

    Every call of a session elides the same old results again: at 526
    messages that was 54 atomic writes per call, 81 ms (rv_d6b2 p3_cost).
    A touched file keeps the 'at', 'request_id' and 'saved_at' of its first
    write; read_elided, the store's one reader, reads only 'text'.  A file
    written under another HEVOLVE_DATA_KEY (or none) is written again:
    touched, it stayed unreadable under the new key, or plaintext after a
    key was set.  The key is known here by its fingerprint only
    (security.crypto.data_key_fingerprint), which is never logged.  When the
    fingerprint cannot be imported (security.crypto is HARTOS's own module,
    so that is a broken install or a core file newer than its security
    folder), that is a warning with its traceback, paced
    (core.failure_log_pace): every elided item of every call asks."""
    from core.cache_loaders import AGENT_DATA_DIR, save_agent_data
    from core.failure_log_pace import failure_cleared, log_repeated_failure
    pace = ('wire-trim', 'data_key_fingerprint')
    try:
        from security.crypto import data_key_fingerprint
        key_state = data_key_fingerprint()
    except ImportError as e:
        log_repeated_failure(
            logger, pace, e,
            'wire-trim: security.crypto.data_key_fingerprint could not be '
            'imported',
            'elided items are remembered as written under no data key, so an '
            'item already on disk is not written again when HEVOLVE_DATA_KEY '
            'changes')
        key_state = ''   # save_agent_data writes plaintext then too
    else:
        failure_cleared(pace)
    path = os.path.join(AGENT_DATA_DIR, item + _AGENT_DATA_SUFFIX)
    text = record.get('text')
    what = ((_elided_digest(text), record.get('kind'), key_state)
            if isinstance(text, str) else None)
    was = _elided_on_disk.get(path)
    if what is not None and was is not None and was[:3] == what:
        try:
            st = os.stat(path)
            if (st.st_size, st.st_mtime_ns) == was[3:]:
                os.utime(path)
                st = os.stat(path)
                _elided_on_disk[path] = what + (st.st_size, st.st_mtime_ns)
                return True
        except OSError as e:
            logger.debug("wire-trim: elided item %s not touched, written: %s", item, e)
    _elided_on_disk.pop(path, None)
    if not save_agent_data(item, record):
        return False
    if what is not None:
        try:
            st = os.stat(path)
            _elided_on_disk[path] = what + (st.st_size, st.st_mtime_ns)
        except OSError as e:
            logger.debug("wire-trim: elided item %s written, not found after: %s",
                         item, e)
    return True


def _save_elided(records: dict, scope=None) -> bool:
    """Write each record as its own item in ``scope`` (default: the current
    elision_scope) -- one small atomic file per item, no shared file
    rewritten, no global lock on the hot path, an item already on disk
    touched instead (_keep_elided) -- and sweep old items every
    _ELIDED_EVICT_EVERY writes.  Never raises; False when any item could not
    be written (the caller then sends plain markers, never a pointer to
    nothing)."""
    global _elided_writes
    if not records:
        return True
    try:
        scope = scope or elision_scope()
        ok = all(_keep_elided(_elided_item(scope, pid), rec)
                 for pid, rec in records.items())
        _elided_writes += len(records)
        if _elided_writes >= _ELIDED_EVICT_EVERY:
            _elided_writes = 0
            _evict_elided()
        return ok
    except Exception as e:
        logger.warning("wire-trim: could not save elided text: %s", e)
        return False


def elide(text: str, kind: str, user_id=None):
    """Keep ``text`` whole in the elision store and return its pointer
    (:func:`elided_pointer`), which get_data_by_key reads back in
    ``user_id``'s scope (default: the current call's); None when it could not
    be saved, so the caller writes a plain cut mark, never a pointer to
    nothing.  For a builder that cuts text before it reaches the wire (the
    order's receipts, hartos.helper_ledger.order_results) with the trim's own
    store and pointer format."""
    pid = _elided_id(text)
    record = {pid: {'text': text, 'kind': kind, 'at': time.time(),
                    'request_id': _get_request_id()}}
    scope = elision_scope(user_id=user_id) if user_id else None
    return elided_pointer(pid, len(text), kind) if _save_elided(record, scope) else None


def read_elided(pointer_id: str, scope=None):
    """The original text a pointer names in ``scope`` (default: the current
    call's elision_scope), or None when that scope holds no such item."""
    try:
        from core.cache_loaders import load_agent_data
        pid = str(pointer_id).strip()
        if not pid.isalnum():
            return None
        entry = load_agent_data(_elided_item(scope or elision_scope(), pid))
        return entry.get('text') if isinstance(entry, dict) else None
    except Exception:
        return None


_user_seed_count = 0
_user_seed_lock = threading.Lock()


def record_user_seed(why: str, roles: list) -> int:
    """Count one WIRE_USER_SEED_TEXT turn the wire added and warn with
    ``why`` and the body's first roles; returns the count.  The one rule for
    every such turn: ContextFit.ensure_user_turn's and core.claude_native's, after a
    conversation that ended on the model's own turn (review of 70112e366)."""
    global _user_seed_count
    with _user_seed_lock:
        _user_seed_count += 1
        n = _user_seed_count
    logger.warning("%s (seed #%d this process); roles=%s", why, n, list(roles)[:12])
    return n


def user_seed_count() -> int:
    """How many user turns the wire had to seed in this process
    (record_user_seed)."""
    return _user_seed_count


#: Which seats each user turn the ROLE-ORDER-GUARD merged came from, keyed by
#: the merged text (note_merged_seats; hartos.helper ToolMessageHandler.
#: validate_messages writes it).  Out of band, never a wire field: the merged
#: turn keeps its first part's name, so a verifier verdict with the person's
#: reply merged after it is never sent, or read back, under the person's seat.
#: Keyed by text because the wire trim reads the request body re-parsed from
#: its JSON, where no object identity survives.
_merged_seats = TTLCache(ttl_seconds=7200, max_size=500, name='merged_turn_seats')


def _merged_seats_key(content) -> Optional[str]:
    if not isinstance(content, str) or not content:
        return None
    import hashlib
    return hashlib.blake2b(content.encode('utf-8', 'replace'),
                           digest_size=16).hexdigest()


def note_merged_seats(content, seats) -> None:
    """Record that the user turn whose text is ``content`` was merged from
    turns posted by ``seats``.  Read by _task_turn only."""
    key = _merged_seats_key(content)
    if key:
        _merged_seats[key] = frozenset(str(s) for s in (seats or ()) if s)


def _turn_has_person_seat(message, seats) -> bool:
    """``message`` was posted from one of ``seats``, or was merged from a
    turn that was (note_merged_seats)."""
    if str(message.get('name') or '') in seats:
        return True
    key = _merged_seats_key(message.get('content'))
    return bool(key) and bool(seats & (_merged_seats.get(key) or frozenset()))


def _task_turn(messages: list):
    """The newest turn that carries the person's words: a role='user' turn
    posted from a person seat (core.constants.PERSON_SEATS), or merged from
    one (note_merged_seats).  Without one, the newest turn of the speaker who
    opened the conversation's user side.

    The person's seat first.  Live 2026-11-21 12:46:45 IST (speech agent
    1794540972213, action 4's request): the seats' limiter had already cut the
    history's head, so the opener was a StatusVerifier verdict, and the
    person's reply ("I am the child") had been merged into the verdict before
    it.  The task turn was the newest verdict, the reply was unprotected, and
    "[TRIM] trimmed 20 msg(s)" sent action 4 a body without it.

    ``None`` when no turn has a person seat and the first role='user' message
    carries no ``name`` -- a body whose speakers cannot be told apart has no
    task turn separate from the newest user turn.  NEWEST of that speaker,
    not its first message: a carried-over history can open with an earlier
    request from the same user, and that one is stale.
    """
    from core.constants import PERSON_SEATS
    person = next((m for m in reversed(messages)
                   if isinstance(m, dict) and m.get('role') == 'user'
                   and _turn_has_person_seat(m, PERSON_SEATS)), None)
    if person is not None:
        return person
    opener = next((m for m in messages
                   if isinstance(m, dict) and m.get('role') == 'user'), None)
    speaker = opener.get('name') if opener is not None else None
    if not speaker:
        return None
    return next((m for m in reversed(messages)
                 if isinstance(m, dict) and m.get('role') == 'user'
                 and m.get('name') == speaker), None)


def _current_order(messages: list):
    """The newest order: the dispatch turn for the step the pipeline is on.

    ``None`` when the conversation holds none.  A REUSE or CREATE walk posts
    its first order as the opener (User, with the person's words) and every
    later one from ChatInstructor, so the task turn kept the FIRST order and
    the current one stayed only while it was the newest user turn.  Live
    2026-11-01, goal 'TTS Engine Venv Provisioning': step 7's order reached
    the model for 45 s, then the 2,500-token window left it out of every
    call (743 of them, 08:31-10:13) while step 6's opener stayed; the
    Assistant worked step 6 and the StatusVerifier answered action_id 6
    while the pipeline held 7 (tests/unit/test_limiters_keep_the_current_order.py).

    An order is hartos.lifecycle_hooks.latest_dispatch's answer -- the one
    walk latest_dispatch_before reads too: a dispatch marker that leads its
    turn, or opens a turn the ROLE-ORDER-GUARD joined behind another (the wire
    trim reads joined bodies), on a role='user' turn (how every seat receives
    it), and not a turn seeded from an earlier run (``_from_shared``).
    """
    try:
        from hartos.lifecycle_hooks import latest_dispatch
    except ImportError:
        # A process without HARTOS, or a hartos older than this core (a core
        # file hot-swapped over an install whose lifecycle_hooks has no
        # latest_dispatch: claude-autostart-71, 2026-11-01).  Either way the
        # set is what it was before, which brings back the dropped order this
        # function exists to stop, so it is said as an error, once.
        global _order_walk_missing_logged
        if not _order_walk_missing_logged:
            _order_walk_missing_logged = True
            logger.error("protected_messages: hartos.lifecycle_hooks.latest_dispatch "
                         "is not importable; the current order is NOT protected "
                         "and a trimmed seat can lose its step's order",
                         exc_info=True)
        return None
    return latest_dispatch(messages, user_turns_only=True, joined=True)


_order_walk_missing_logged = False


def protected_messages(messages: list) -> list:
    """The messages no trimming may remove, newest-user first, deduplicated.

    THE one protected set, read by both places that shorten a conversation:
    the wire trim (``ContextFit.trim_to_budget``) and the seats' context window
    (``ContextFit.seat_window``, and its bound on an all-local turn,
    ``ContextFit.fit_seat_history``).  The limiters used
    to keep only the newest message, and dropped the user's task turn
    BEFORE the wire saw the body: live 2026-09-27, REUSE probe
    liveprobe_reuse_1, 99 of 113 ToolMessageHandler inputs held no message
    from User.  One set means the two can never disagree about what must
    survive.

      * the newest role='user' message: llama.cpp's Qwen3.5 template raises
        "No user query found in messages." without one (measured 3x on
        2026-08-30, source autogen.reuse);
      * the task turn (:func:`_task_turn`): in an autogen group chat every
        other agent's message reaches a seat as role='user', so the newest
        user turn is often the StatusVerifier's verdict and the user's own
        text is the oldest message (measured 2026-09-25 21:17:36);
      * the newest role='tool' message: what the current step produced, the
        thing the Assistant must use and the StatusVerifier must check (owner
        decision, delegated 2026-09-26);
      * the current order (:func:`_current_order`): the step the pipeline is
        on.  The task turn keeps the person's words, which only the opening
        order carries; this keeps the step a later order moved the walk to.
      * the turns the caller named (:func:`protect_turns`), the newest
        message with each text: the plan writer's task, the first message of
        its conversation, which _task_turn does not keep (it keeps the
        NEWEST turn of the opener's seat), and its latest plan.  Measured
        2026-11-24 (the merged speech agent's interview): the task was the
        first message the trim dropped.
    """
    anchor = next((m for m in reversed(messages)
                   if isinstance(m, dict) and m.get('role') == 'user'), None)
    newest_result = next((m for m in reversed(messages)
                          if isinstance(m, dict) and m.get('role') == 'tool'),
                         None)
    named = [next((m for m in reversed(messages)
                   if isinstance(m, dict) and m.get('content') == text), None)
             for text in _protected_turns_var.get()]
    out = []
    for m in (anchor, _task_turn(messages), newest_result,
              _current_order(messages), *named):
        if m is not None and not any(m is o for o in out):
            out.append(m)
    return out


def _fixed_margin() -> int:
    from core.constants import WIRE_TRIM_SAFETY_MARGIN_TOKENS
    return WIRE_TRIM_SAFETY_MARGIN_TOKENS


def _counting_once(fn):
    """``fn`` run in a core.token_utils.counted_once block: each text it
    counts is counted once, with the turn's counts inside a turn
    (with_llm_context)."""
    import functools

    @functools.wraps(fn)
    def _wrapper(*args, **kwargs):
        from core.token_utils import counted_once
        with counted_once():
            return fn(*args, **kwargs)
    return _wrapper


class ContextFit:
    """Every fit of one LLM request to the served context window, in one
    class (owner 2026-12-01 D6: "all trimming shd be via one framework vs
    bespoke at multiple places"; 2026-12-02: "the trims in a single class
    within a file atleast").

    It holds the wire trim (trim_to_budget: the drop, the cuts, the
    system-prompt last resort, the pointer note, the schema compaction, the
    max_tokens pin, the user seed, the named-tool narrowing), the
    per-message cut rules the seats' token limiter shares with it
    (must_keep_head, must_keep_tail, keep_head_cut,
    middle_cut, truncate_msg_content), and the per-message cap the
    transformer gives a tool result or a verdict (cap_texts).  autogen's
    TransformMessages cannot hold these: it is handed the conversation
    without the system message or the tools (autogen 0.2.37,
    conversable_agent.py:1437), so the wire, where every framework's body
    converges, is their home.

    It also builds the seats' context window (seat_window: autogen's two
    limiters minus their newest-message pop).  On a turn the local
    llama-server alone serves, that window removes only what the wire's
    drop would remove anyway (fit_seat_history), so the wire is the one
    dropper; on any other turn it is the configured window.

    The budget is not decided here: the readers (_get_budget_per_slot,
    _message_budget, turn_message_room, request_message_room,
    schema_token_room, prompt_token_room) stay module functions beside it,
    the one budget authority every builder asks.

    Listed as not moved (b3_design REVISION 1): the tool-menu fit
    (core.agent_tool_menu.fit_schema_to_ctx, an import cycle), the goal
    prompt fit (goal_manager._fit_to_served_window) and the order receipts
    (hartos.helper_ledger.order_with_results), which would import upward
    from core; the system-prompt builders P1-P9; the history windows H1-H3;
    the tool-result bounds R1-R14.
    """

    _REPORT_RE = None  # compiled on first use (reports_in)

    @staticmethod
    def cap_texts(texts, budget=None) -> list:
        """``texts`` cut so that together they fit ``budget`` tokens, by
        default one message's cap (AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE): the
        transformer's cap on text it puts into a message after autogen's
        own window has run.  The seats' token limiter gives the results of
        one bundled tool reply that message's allowance
        (the seats' token limiter's _bound_tool_responses, seat_window); a result read
        from a peer seat and a verdict's committed words are each one
        message (hartos.helper ToolMessageHandler).  The cut is
        core.token_utils.fit_texts_to_token_budget."""
        from core.constants import AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE
        from core.token_utils import fit_texts_to_token_budget
        if budget is None:
            budget = AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE
        return fit_texts_to_token_budget(texts, budget)

    @staticmethod
    def _pointer_note(listed) -> dict:
        """The message that says what a pointer is and how to read one back
        (ELIDED_POINTER_EXPLANATION), naming the dropped results ``listed``.

        A user turn, placed by trim_to_budget where it first changed the
        body.  Not the system message: its bytes stay the caller's, so the
        server's prompt cache keeps them.  Not a system message of its own:
        the served chat template refuses one anywhere but first (Qwen3.5-4B
        /apply-template answered 500 "System message must be at the
        beginning", measured 2026-12-03)."""
        text = ELIDED_POINTER_EXPLANATION
        if listed:
            text += ' Removed earlier: ' + ' '.join(listed) + '.'
        return {'role': 'user', 'content': text.strip()}

    @staticmethod
    def compact_tool_schema(body: dict, model=None) -> tuple:
        """Strip serialisation boilerplate from ``tools`` — same tools, fewer tokens.

        Returns ``(body_or_new_body, tokens_saved)``; ``(body, 0)`` when there is
        nothing to gain, so the caller's identity check still detects "unchanged".

        WHY.  Measured 2026-09-11 on the 70-tool wire body that killed agent
        18163818525 (llm_outbound.jsonl 22:34:31, source autogen.reuse): the schema
        was 8,482 tokens against an n_ctx of 8,192, so the request could not fit
        even with ZERO message content.  Anatomy of those tokens:

            parameters    5090 (60.0%)   descriptions  1519 (17.9%)
            JSON overhead 1623 (19.1%)   names          250 ( 2.9%)

        The fat is not the prose.  It is what pydantic emits for every
        ``Optional[X] = None`` argument::

            "repo": {"anyOf": [{"type": "string"}, {"type": "null"}],
                     "default": null, "description": "repo"}

        Three redundancies in one property, removed here:

          * ``anyOf: [{type: X}, {type: null}]`` -> ``{type: X}``.  Optionality is
            ALREADY carried by the property's absence from ``required``; the null
            branch also widens llama.cpp's GBNF grammar for no gain.  Applied ONLY
            to non-required properties — where the argument IS required the caller
            must pass something and null may be that something, so collapsing
            there would narrow the contract rather than normalise its spelling.
          * ``"default": null`` -> dropped.  Redundant with not-required, and
            llama-server does not act on defaults.  A NON-null default is kept:
            recall_memory's ``mode: 'hybrid'`` is the only thing telling the model
            what happens if it omits the argument.
          * ``"description": "repo"`` -> dropped.  A description equal to its own
            key is zero information; these are an artefact of #542's signature
            synthesis, which fills the description from the parameter name when the
            source function carried no per-argument docstring.  A real description
            is never touched — #787 measured 53% of tool calls emitted with empty
            arguments, and per-argument prose is what fixes that.

        Measured recovery on that exact block: -427 / -185 / -237 = **-842 tok**
        (8482 -> 7640) with tools 70 -> 70, properties 131 -> 131 and required
        args 62 -> 62.  Lossless by construction: only the SPELLING of the schema
        changes, never which tools exist, which arguments they take, or which are
        mandatory.

        HONEST SCOPE.  842 tokens does not by itself make that body fit
        (7640 + 1868 messages = 9508 > 8192).  This is the lossless half; bounding
        the tool COUNT is a separate concern.  Do not read this function as
        "the oversized body now fits".

        WHY HERE.  The schema is generated by autogen/pydantic from Python
        signatures inside third-party code, so there is no producer-side seam.  The
        wire is where every framework's body converges and where ``_schema_tokens``
        already charges the schema, so compaction and budget arithmetic are the
        same number by construction and cannot drift apart.
        """
        block = body.get('tools')
        if not isinstance(block, list) or not block:
            return body, 0
        from core.token_utils import count_tokens_for_text

        def _tok(obj):
            try:
                return count_tokens_for_text(json.dumps(obj, ensure_ascii=False),
                                             model)
            except (TypeError, ValueError):
                return 0

        before = _tok(block)
        if not before:
            return body, 0
        try:
            new_block = _copy.deepcopy(block)
        except Exception:
            # Never fail an LLM call for a token optimisation.
            return body, 0

        changed = False
        for entry in new_block:
            if not isinstance(entry, dict):
                continue
            fn = entry.get('function')
            if not isinstance(fn, dict):
                continue
            params = fn.get('parameters')
            if not isinstance(params, dict):
                continue
            props = params.get('properties')
            if not isinstance(props, dict):
                continue
            req = params.get('required')
            required = set(req) if isinstance(req, list) else set()
            for pname, spec in props.items():
                if not isinstance(spec, dict):
                    continue
                if pname not in required:
                    branches = spec.get('anyOf')
                    if isinstance(branches, list):
                        non_null = [b for b in branches
                                    if isinstance(b, dict) and b.get('type') != 'null']
                        has_null = any(isinstance(b, dict) and b.get('type') == 'null'
                                       for b in branches)
                        if has_null and len(non_null) == 1:
                            spec.pop('anyOf', None)
                            spec.update(non_null[0])
                            changed = True
                    if 'default' in spec and spec.get('default') is None:
                        spec.pop('default', None)
                        changed = True
                desc = spec.get('description')
                if (isinstance(desc, str)
                        and desc.strip().strip('.').lower().replace(' ', '_')
                        == str(pname).lower()):
                    spec.pop('description', None)
                    changed = True

        if not changed:
            return body, 0
        saved = before - _tok(new_block)
        if saved <= 0:
            return body, 0
        new_body = dict(body)
        new_body['tools'] = new_block
        return new_body, saved

    @staticmethod
    def narrow_to_named_tool(body: dict) -> tuple:
        """Offer the server only the tool a named ``tool_choice`` names.

        Returns ``(new_body, name)`` when ``tool_choice`` is
        ``{'type': 'function', 'function': {'name': N}}``, ``tools`` holds
        more than one entry and one of them is named N: the new body's
        ``tools`` is that entry alone (the first, if several share the name)
        and its ``tool_choice`` is unchanged.  Every other body comes back as
        ``(body, None)``, the same object: no tool_choice, 'auto', 'none',
        'required', a name no entry has, one tool already, any other shape.

        The one wire step that changes WHICH tools are sent (compaction
        changes only how they are spelled).

        WHY.  Our llama-server (build 12858, Qwen 'peg-native') does not
        filter the tools by a named choice: it binds the model to call A
        tool, any offered one.  Measured 19 Dec 2026 on :8081 at temperature
        0: [get_weather, send] with send named called get_weather; [send]
        alone called send.  Live the same day, 1 of 6 forced calls called
        another tool (llm_outbound.jsonl 11:38:48 IST: send named, 4 tools
        offered, get_data_by_key called twice).  Narrowed, the model can
        call no other tool; a call is still not certain (a named choice can
        run to max_tokens with no call, as before this step).

        Its one sender is the REUSE Helper's forced call
        (hartos/reuse_recipe.py _reuse_forced_tool_reply, #444).  It cannot
        narrow there: autogen 0.2.37's OpenAIWrapper.create merges every
        config-list entry over the call's own arguments (oai/client.py
        ``full_config = {**config, **self._config_list[i]}``), and
        llm_config['tools'] sits in every entry, so a per-call ``tools=``
        never reaches the body.  The wire is also the module that adapts
        bodies to this server (ensure_user_turn, compact_tool_schema, the
        max_tokens pin), and only the node's own llama-server reaches it;
        hosted providers honour a named choice themselves.

        COST.  Qwen's template puts the tools first, so a narrowed body
        shares no cached prefix: one fresh prefill per forced call.  Once
        llama-server filters a named choice itself, this step buys nothing
        and costs that prefill: delete it with that llama.cpp upgrade.
        """
        choice = body.get('tool_choice')
        block = body.get('tools')
        if not (isinstance(choice, dict) and isinstance(block, list) and len(block) > 1):
            return body, None
        fn = choice.get('function')
        name = fn.get('name') if isinstance(fn, dict) else None
        if not name:
            return body, None
        for entry in block:
            entry_fn = entry.get('function') if isinstance(entry, dict) else None
            if isinstance(entry_fn, dict) and entry_fn.get('name') == name:
                new_body = dict(body)
                new_body['tools'] = [entry]
                return new_body, name
        return body, None

    @staticmethod
    def truncate_msg_content(msg: dict, target_chars: int, marker: str,
                              content_to_text) -> tuple:
        """Cut the MIDDLE of one message's content: keep its head and its tail,
        ``target_chars`` together, with ``marker`` where the middle was.

        Never the head.  Live 2026-09-27 (installed build, REUSE probe
        liveprobe_reuse_1): a dispatch turn reads "Perform this action -> Action
        #1:... <the user's words> follow these steps: [...]", and the head cut
        this used to make removed the marker and the words and kept the steps
        (6 of 77 calls); the reply was off-topic.  A tool result's head is where
        its status and failure text sit, and a system message's head is the
        persona, so every kind of message keeps both ends.  The head gets the
        larger half -- and never less than :func:`ContextFit.must_keep_head`: a REUSE
        dispatch turn keeps its marker and the user's words whole, and only the
        steps after ``ACTION_STEPS_SEPARATOR`` are elided (review of 111c458b0,
        probed: a fixed half/half split cut the words to 250 chars).  A turn the
        open microphone heard also keeps its app line (ContextFit.must_keep_tail).
        When the words and the line alone are over ``target_chars`` the result is
        longer than asked, by up to the line and any room sound kept after it
        (about 110 tokens for what was seen live; at most twice the line's
        characters, more tokens in other scripts), and trim_to_budget takes
        that from the other messages or the system prompt.

        Returns ``(new_msg, n_cut_chars)`` — ``(msg, 0)`` when it already fits.
        Multimodal-aware: the text parts are replaced by ONE part holding the cut
        text (they were joined to measure it; keeping the later ones as well
        would send their text twice), image parts are kept.
        The ONE truncation implementation; ``ContextFit.trim_to_budget`` calls it for both
        of its cuts: the pass over the messages the drop could not remove, and
        the system-message last resort.
        """
        text = content_to_text(msg.get('content'))
        if len(text) <= target_chars:
            return msg, 0
        new_msg = dict(msg)
        target_chars = max(0, target_chars)
        tail_chars = target_chars // 2
        head_chars = target_chars - tail_chars
        keep = ContextFit.must_keep_head(text, msg.get('role'))
        lead = ContextFit.report_lead(text, msg.get('role')) if keep else 0
        if lead:
            # "<verdict>\n\n<order>": the order's marker and the user's words
            # stay whole, the verdict ahead of them is cut like any other text.
            if callable(marker):
                marker = marker(text)
            new_text = ContextFit._report_led_cut(text, lead, keep, target_chars, marker)
            if len(new_text) >= len(text):
                return msg, 0
            return (ContextFit._msg_with_text(msg, new_text),
                    len(text) - len(new_text) + len(marker))
        if keep > head_chars:
            # The words stay whole even past target_chars: a request over its
            # budget is reported by the caller; a request without the user's
            # words is off-topic (liveprobe_reuse_1).
            head_chars = keep
            tail_chars = max(0, target_chars - head_chars)
        elif keep and ContextFit.reports_in(text[keep:]):
            # A turn that carries a finished action's report (ContextFit.reports_in): the
            # head keeps the marker and the words and no more, and the rest of
            # the room goes to the turn's end, where the reports and the newest
            # order are.  What follows the head is the oldest text in the turn,
            # the first action's steps: with half the room it was kept while
            # the report after it was cut (live 2026-11-29 01:59, request
            # 1795897741 row 9).  "Oldest shd be trimmed not latest appended"
            # (owner, 2026-10-28).  The seats' limiter already cuts a dispatch
            # turn this way (hartos.helper _truncate_tokens).
            tail_chars += head_chars - keep
            head_chars = keep
        line = ContextFit.must_keep_tail(text, msg.get('role'))
        if line > tail_chars:
            # The open-mic line comes out of the head's spare share first; the
            # order and the words (keep) are never what pays for it.
            tail_chars = line
            head_chars = max(keep, target_chars - line)
        if head_chars + tail_chars >= len(text):
            return msg, 0  # nothing left to elide without cutting the head
        if callable(marker):
            marker = marker(text)  # a pointer to this text (see elided_pointer)
        # A dispatch turn is cut by the limiter's cut too, which also keeps the
        # newest order a merged turn carries (ContextFit.keep_head_cut).
        new_text = (ContextFit.keep_head_cut(text, head_chars, tail_chars, marker) if keep
                    else ContextFit.middle_cut(text, head_chars, tail_chars, marker))
        return ContextFit._msg_with_text(msg, new_text), len(text) - len(new_text) + len(marker)

    @staticmethod
    def _msg_with_text(msg: dict, new_text: str) -> dict:
        """``msg`` with its text replaced by ``new_text``.  Multimodal-aware:
        the text parts become ONE part holding the new text (they were joined
        to measure it; keeping the later ones too would send their text twice),
        image parts are kept."""
        new_msg = dict(msg)
        if isinstance(new_msg.get('content'), list):
            new_parts = []
            replaced = False
            for p in new_msg['content']:
                if isinstance(p, dict) and p.get('type') == 'text':
                    if not replaced:
                        new_parts.append({**p, 'text': new_text})
                        replaced = True
                else:
                    new_parts.append(p)
            if not replaced:
                new_parts.insert(0, {'type': 'text', 'text': new_text})
            new_msg['content'] = new_parts
        else:
            new_msg['content'] = new_text
        return new_msg

    @staticmethod
    def middle_cut(text: str, head_chars: int, tail_chars: int,
                    marker: str) -> str:
        """``text``'s first ``head_chars`` and last ``tail_chars`` characters with
        ``marker`` between.  A cut never leaves half of a surrogate pair at
        either edge: json.dumps would send it as a lone surrogate escape, which
        llama.cpp refuses with a 500 (review of bb809af28)."""
        head = text[:head_chars]
        if head and 0xD800 <= ord(head[-1]) <= 0xDBFF:
            head = head[:-1]
        tail = text[-tail_chars:] if tail_chars else ''
        if tail and 0xDC00 <= ord(tail[0]) <= 0xDFFF:
            tail = tail[1:]
        return head + marker + tail

    @staticmethod
    def _truncate_tool_call_arguments(msg: dict, room_tokens: int, marker,
                                      model=None) -> tuple:
        """Cut the arguments of the tool calls ``msg`` carries so they cost about
        ``room_tokens`` together AS SENT; ``(new_msg, n_cut_chars)``.

        Arguments stay one strict JSON object -- llama.cpp answers 500 "Failed
        to parse tool call arguments as JSON" to anything else -- so a cut call's
        arguments become ``{"trimmed_arguments": <head> marker <tail>}``.  Each
        call gets an equal share of the room; one under its share is left as it
        is.  Review of be96f2510: a call with 40k-char arguments kept whole with
        its protected result sent 20,243 tokens against a 7,424 budget.

        Sized on the ESCAPED result, not the raw text: json.dumps writes a quote
        or a backslash as two characters and an emoji as a 12-character
        surrogate escape, so a cut sized on the raw text stayed 10k-19k tokens
        against 7,424 (review of f97b6bed8).  The cut shrinks until the sent
        arguments fit, a few rounds at most.  ``marker`` is a string, or a
        callable given the original arguments (it names the pointer)."""
        from core.token_utils import count_tokens_for_text
        calls = msg.get('tool_calls')
        if not isinstance(calls, list) or not calls:
            return msg, 0
        share = max(1, int(room_tokens) // len(calls))
        new_calls, n_cut = [], 0
        for tc in calls:
            fn = tc.get('function') if isinstance(tc, dict) else None
            args = fn.get('arguments') if isinstance(fn, dict) else None
            if (not isinstance(args, str)
                    or count_tokens_for_text(json.dumps(args), model) <= share):
                new_calls.append(tc)
                continue
            mark = marker(args) if callable(marker) else marker
            chars = ContextFit.chars_for_tokens(args, share, model)
            for _ in range(8):
                tail_chars = chars // 2
                cut = ContextFit.middle_cut(args, chars - tail_chars, tail_chars, mark)
                sent = json.dumps({'trimmed_arguments': cut})
                # As the body is counted and sent: the arguments are a JSON
                # string INSIDE the tool_calls JSON, so escaped once more.
                cost = count_tokens_for_text(json.dumps(sent), model)
                if cost <= share or chars <= 0:
                    break
                chars = int(chars * share / cost * 0.9)
            new_calls.append({**tc, 'function': {**fn, 'arguments': sent}})
            n_cut += len(args) - len(cut) + len(mark)
        if not n_cut:
            return msg, 0
        return {**msg, 'tool_calls': new_calls}, n_cut

    @staticmethod
    def chars_for_tokens(text: str, tokens: int, model=None) -> int:
        """How many characters of ``text`` hold about ``tokens`` tokens, at the
        text's OWN chars/token -- dense JSON runs ~2.5, prose ~4, so one fixed
        ratio either over- or under-cuts.  Falls back to 3.5 for empty text."""
        from core.token_utils import count_tokens_for_text
        n = count_tokens_for_text(text, model) if text else 0
        ratio = (len(text) / n) if n else 3.5
        # 10% under: a cut's two ends tokenize a little worse than the average
        # (measured: 2-17 tokens over a 700-token room without it).
        return int(max(0, tokens) * ratio * 0.9)

    @staticmethod
    def must_keep_head(text: str, role='user') -> int:
        """How many leading characters of ``text`` no cut may take: a REUSE
        dispatch turn's marker and the user's words, up to and including
        ``ACTION_STEPS_SEPARATOR``.  0 for any other message.

        The ONE rule for both places that shorten a turn: the wire trim (which
        passes the message's role) and the seats' token limiter (whose messages
        are conversation turns only: autogen adds the system prompt after the
        transforms).  Only a user turn is a dispatch turn: a system prompt that
        happens to contain the separator is cut like any other (review of
        f97b6bed8).  The cut both places make, ContextFit.keep_head_cut, also keeps the
        newest order of a turn merged from several (ContextFit.newest_order_head)."""
        if role != 'user' or not isinstance(text, str):
            return 0
        from core.constants import ACTION_STEPS_SEPARATOR
        at = text.find(ACTION_STEPS_SEPARATOR)
        return at + len(ACTION_STEPS_SEPARATOR) if at >= 0 else 0

    @staticmethod
    def must_keep_tail(text: str, role='user') -> int:
        """How many trailing characters of ``text`` no cut may take: a dispatch
        turn's open-mic line (``OPEN_MIC_LINE_LEAD``) to the end of the turn.
        0 for any other message.

        must_keep_head's other end.  The line says when stay_silent fits, and a
        seat offered the tool without it answers room sound: 19-21 Dec 2026
        (build #60) 1,084 requests offered the tool, 107 held the line, one
        called it.  A turn whose kept head filled its room had a tail of one
        character (#407b).  The words still come first: the head is kept whole
        whatever this returns.

        The ROLE-ORDER-GUARD can join more room sound after the line; it is
        kept with the line.  Text after it longer than the line itself is not:
        0, and the turn is cut as if it had no line.  Every newer order seen
        live is longer; a shorter one would be kept too, and keep_head_cut
        still keeps that order's marker whole."""
        keep = ContextFit.must_keep_head(text, role)
        if not keep:
            return 0
        from core.constants import OPEN_MIC_LINE_LEAD
        at = text.rfind(OPEN_MIC_LINE_LEAD, keep)
        if at < 0:
            return 0
        line, _, after = text[at:].partition('\n\n')
        return len(text) - at if len(after) <= len(line) else 0

    @staticmethod
    def newest_order_head(text: str):
        """``(start, end)`` of the NEWEST order a dispatch turn carries -- its
        ``ACTION_DISPATCH_PREFIX`` marker through its ``ACTION_STEPS_SEPARATOR``
        -- or None when the text holds no complete order.

        A user turn can carry several orders: the ROLE-ORDER-GUARD (hartos.helper
        ToolMessageHandler) joins consecutive user turns, so action 3's order can
        sit after action 1's in one message.  Ask it only of a dispatch turn
        (ContextFit.must_keep_head > 0): a system prompt can hold both strings."""
        from core.constants import ACTION_DISPATCH_PREFIX, ACTION_STEPS_SEPARATOR
        if not isinstance(text, str):
            return None
        at = text.rfind(ACTION_STEPS_SEPARATOR)
        if at < 0:
            return None
        start = text.rfind(ACTION_DISPATCH_PREFIX, 0, at)
        if start < 0:
            return None
        return start, at + len(ACTION_STEPS_SEPARATOR)

    @staticmethod
    def reports_in(text) -> list:
        """``[(start, end), ...]`` of the reports a dispatch turn carries: the
        verdict ``{"status": "completed", ...}`` that the next order was sent
        right after (reuse sends "<verdict>\\n\\n<order>" as one turn).

        That verdict is where a finished action's result lives on: "Top 3
        headlines: 1. ... | <link>".  The steps after it read it, not the raw
        tool result.  Live 2026-11-29 01:59 (News Channel, request 1795897741,
        row 9): the combine step's request had lost action 1's report to the
        cut, held 902 of 3,452 characters of action 2's raw result, and the
        model wrote three stories that were in neither feed.

        Only a verdict directly before an order counts; one followed by other
        text is not read as a report."""
        if not isinstance(text, str):
            return []
        if ContextFit._REPORT_RE is None:
            import re
            from core.constants import ACTION_DISPATCH_PREFIX
            order = re.escape(ACTION_DISPATCH_PREFIX)
            ContextFit._REPORT_RE = re.compile(
                r'\{\s*"status"\s*:\s*"completed"(?:(?!' + order + r').)*?\}'
                r'(?=\s*' + order + r')', re.S)
        return [m.span() for m in ContextFit._REPORT_RE.finditer(text)]

    @staticmethod
    def report_lead(text, role='user') -> int:
        """How many leading characters of a dispatch turn are a finished
        action's report sent ahead of the next order (reuse sends
        "<verdict>\\n\\n<order>" as one turn): the index where that order
        starts, or 0 when the turn does not open with a report.

        ContextFit.must_keep_head keeps a turn whole up to its order's step list, which
        for such a turn put the whole verdict inside the part no cut may take.
        Review of e1af4b8f0 (rv_br5, probe_trim4, build #12's shape): a
        2,747-character verdict stayed whole at 700 and 1,000 tokens of room,
        the request ended at 1,551 tokens against budgets of 905 and 1,205,
        and the system prompt was cut from 880 to 278 characters to pay for
        it.  The order's marker and the user's words are what a turn cannot
        lose; a report is text, and is cut from its end."""
        if role != 'user' or not isinstance(text, str):
            return 0
        spans = ContextFit.reports_in(text)
        if not spans or text[:spans[0][0]].strip():
            return 0
        from core.constants import ACTION_DISPATCH_PREFIX
        at = text.find(ACTION_DISPATCH_PREFIX, spans[0][1])
        return at if at > 0 and not text[spans[0][1]:at].strip() else 0

    @staticmethod
    def _report_led_cut(text: str, lead: int, keep: int, target_chars: int,
                        marker: str) -> str:
        """Cut a turn that opens with a report (ContextFit.report_lead): the order's
        marker and words (``text[lead:keep]``) whole, and the room that is left
        shared between the report ahead of them, kept from its start where its
        first items are, and what follows the order (ContextFit.keep_head_cut).  A share
        one side does not need goes to the other."""
        report, body = text[:lead], text[lead:]
        body_keep = keep - lead
        room = max(0, target_chars - body_keep)
        tail_want = len(body) - body_keep
        report_room = min(len(report), max(room // 2, room - tail_want),
                          max(0, room - ContextFit.must_keep_tail(body)))
        tail_room = min(tail_want, room - report_room)
        new_report = (report if report_room >= len(report)
                      else ContextFit.middle_cut(report, report_room, 0, marker))
        new_body = (body if tail_room >= tail_want
                    else ContextFit.keep_head_cut(body, body_keep, tail_room, marker))
        return new_report + new_body

    @staticmethod
    def report_message_chars(report: str) -> int:
        """How many characters of result a report (ContextFit.reports_in) carries: the
        length of its ``message`` value.  Its status, action title and id say
        nothing a later step can use; a report that cannot be read carries 0."""
        try:
            return len(str(json.loads(report).get('message') or ''))
        except Exception as e:
            logger.debug("report is not strict JSON, reading it with json_repair: %s", e)
        # A verdict that carries headlines often holds a quote that is not
        # escaped ('... says "no deal" ...'): strict JSON refuses it, and the
        # report then counted for nothing while the pipeline read it whole
        # (hartos.helper.retrieve_json starts with json_repair; review of
        # 77728045f, rv_br5: 0 here, 324 characters there).
        try:
            from json_repair import repair_json
            read = json.loads(repair_json(report))
            return len(str(read.get('message') or '')) if isinstance(read, dict) else 0
        except Exception:
            return 0

    @staticmethod
    def keep_head_cut(text: str, keep: int, tail_chars: int, marker: str) -> str:
        """``text``'s first ``keep`` characters whole, then ``marker``, then its
        last ``tail_chars``: the cut both the trim and the limiter make of a
        dispatch turn (ContextFit.must_keep_head).

        When the turn carries a newer order than the one its head keeps
        (ContextFit.newest_order_head), that order's marker is kept whole as well, out of
        the tail's share, and the older text between the two is what goes: the
        oldest text is cut first, never the latest order appended (owner,
        2026-10-28).  Live 2026-10-28 21:32, agent 54 (llm_outbound rows 85-106):
        seven of the nine requests the tool seats made during action 3 carried
        its order only in a turn merged after action 1's; the cut kept action
        1's head and elided action 3's, and the model repeated action 1's calls
        until the fabrication gate gave the action up.

        The open-mic line a turn ends with is kept whole too
        (ContextFit.must_keep_tail), past ``tail_chars`` when that is less."""
        from core.constants import WIRE_TRIM_MARKER
        line = ContextFit.must_keep_tail(text)
        tail_chars = max(line, tail_chars)
        span = ContextFit.newest_order_head(text)
        if span is None or span[1] <= keep or span[0] >= len(text) - tail_chars:
            # The newest order is the one the head keeps, or the tail holds it.
            return ContextFit.middle_cut(text, keep, tail_chars, marker)
        start, end = span
        if start <= keep:
            # It runs on from the head: one cut, after it.
            return ContextFit.middle_cut(text, end, max(line, tail_chars - (end - keep)), marker)
        room = tail_chars - (end - start)
        if room >= len(text) - end:
            # Everything after it fits: one cut, before it.
            return ContextFit.middle_cut(text, keep, len(text) - start, marker)
        room -= len(WIRE_TRIM_MARKER)
        return (ContextFit.middle_cut(text[:end], keep, end - start, marker)
                + ContextFit.middle_cut(text[end:], 0, max(line, room), WIRE_TRIM_MARKER))

    @staticmethod
    def ensure_user_turn(messages: list) -> bool:
        """Give ``messages`` one role='user' turn if it has none; True when added.

        Both model servers refuse a conversation without a user turn, and a
        role='tool' result does not count: llama-server's Qwen3 chat template
        raises a hard 500 "No user query found in messages." (measured
        2026-09-03), and central's hosted Qwen endpoint answers a bare 400
        "invalid request" (measured 2026-09-13, task #89).  The turn carries
        WIRE_USER_SEED_TEXT and goes right after a leading system message.
        Mutates ``messages`` in place; a no-op when any user turn exists.

        One rule, two callers: the wire trim below applies it to the bodies it
        intercepts (local llama-server ports only), and
        ToolMessageHandler.validate_messages applies it on the agent path, the
        only one of the two that sees a hosted endpoint's traffic.
        """
        from core.constants import WIRE_USER_SEED_TEXT
        if not messages or any(isinstance(m, dict) and (m.get('role') or '') == 'user'
                               for m in messages):
            return False
        idx = 1 if (isinstance(messages[0], dict)
                    and messages[0].get('role') == 'system') else 0
        messages.insert(idx, {'role': 'user', 'name': 'User',
                              'content': WIRE_USER_SEED_TEXT})
        # A last-resort guard, not a path: since the seats' limiters put the
        # task turn back (protected_messages), a body without a user turn means
        # it was lost upstream.  Loud and counted, so it is seen, not absorbed.
        record_user_seed(
            "wire-trim: seeded a user turn (WIRE_USER_SEED_TEXT) into a body with "
            "none -- the real task turn was lost before the wire",
            [m.get('role') for m in messages if isinstance(m, dict)])
        return True

    @staticmethod
    def _guard_text(msg):
        """``msg``'s content as the ROLE-ORDER-GUARD reads it: a content of
        None reads as '' (validate_messages sets it so before the guard), a
        missing content as None."""
        content = msg.get('content')
        return '' if content is None and 'content' in msg else content

    @staticmethod
    def role_order_runs(messages: list) -> tuple:
        """The ROLE-ORDER-GUARD's plan for ``messages``: ``(runs, dropped)``.

        ``runs``: lists of indices, in order.  A run is a turn the guard keeps
        followed by the turns it joins into it (role_order_join): the same
        role, not 'tool', neither side carrying tool_calls / function_call,
        both contents strings.  ``dropped``: ``(index, why)`` for each message
        the guard removes, ``why`` one of 'assistant', 'user' and
        'terminate'.  Every message is in exactly one of the two.

        One rule, two callers (the shape of ensure_user_turn): hartos.helper
        ToolMessageHandler.validate_messages applies it to an agent's turns,
        and fit_seat_history judges the turns it makes, so the seats' bound
        sees the turns the wire reads.  Review rv_d6b2 F1: reuse posts a
        verdict and the next order as two turns (555 of 555 in the live seat
        dumps), and only the joined turn is a report (reports_in).  Pure: it
        reads ``messages`` and changes nothing.
        """
        from core.constants import TERMINATE_TOKEN

        def has_calls(msg):
            return bool(msg.get('tool_calls') or msg.get('function_call'))

        runs, dropped = [], []
        last = len(messages) - 1
        for i, msg in enumerate(messages):
            role = (msg.get('role') or '').lower()
            content = ContextFit._guard_text(msg)
            calls = has_calls(msg)
            empty = content is None or (isinstance(content, str) and content.strip() == '')
            # An empty assistant message with no calls is an autogen
            # placeholder, not a reply: llama-server's OpenAI endpoint answers
            # 400 "Cannot have 2 or more assistant messages at the end of the
            # list" (live 2026-05-08: Message[7]=Assistant,
            # Message[8]={"content":"","role":"assistant"}, Message[10]=
            # Assistant).  An empty USER message is the same placeholder seen
            # from the other side: in a group chat another agent's turn reaches
            # the speaker as role=user, so an agent that said nothing arrives as
            # {"role": "user", "content": ""}.  The hosted Qwen endpoint answers
            # any request holding one with a bare 400 "invalid request".
            # Measured on central 2026-09-13: a recipe request opening with
            # Message[0] user/Assistant "" failed, and the same conversation
            # passed once that message had text or was removed, with or without
            # its name field.
            if role in ('assistant', 'user') and not calls and empty:
                dropped.append((i, role))
                continue
            # A CONSUMED bare TERMINATE: the same class of artifact, a control
            # token already acted on, carrying no content for the turn being
            # built.  It matters because the join below CONCATENATES contents.
            # A stale token joined into a later message makes
            # hartos.helper._is_terminate_msg (a substring match, by design)
            # fire on that message, and autogen applies the transform BEFORE any
            # reply function (conversable_agent.py:2059) -- so
            # check_termination_and_human_reply returns (True, None),
            # generate_reply returns None, and run_chat breaks
            # (groupchat.py:1190) without ever calling the model.  Measured
            # live 2026-09-05, agent 88601674818 action 3: three attempts in
            # 137 ms, llama-server /slots byte-identical across the turn, retry
            # budget spent, HITL question repeating forever.
            #
            # Only a token that is NOT the last message qualifies.  A live
            # TERMINATE still terminates; dropping that would loop the group
            # chat forever, the opposite failure.  role='tool' is excluded for
            # the same reason it is excluded from the join: a tool message is
            # an answer slot keyed by tool_call_id, so dropping one always
            # orphans its call and mints a placeholder over the real output.  A
            # result that happens to read TERMINATE is a RESULT, never a control
            # token.  Unlike the join case this one has not been observed in
            # production; it is the same invariant applied at the sibling site,
            # pinned by test.
            if (not calls and i < last and role != 'tool' and isinstance(content, str)
                    and content.strip() == TERMINATE_TOKEN):
                dropped.append((i, 'terminate'))
                continue
            # Consecutive same-role turns join (the alternation rule behind the
            # 400 above).  A message that carries tool_calls would lose its
            # calls, so it never joins.  Nor does role='tool': a tool message is
            # an ANSWER SLOT addressed by tool_call_id, not prose.  Joining two
            # keeps only the first id, so every other call is left unanswered
            # and ToolMessageHandler stamps HISTORICAL_TOOL_PLACEHOLDER over
            # output that really was produced.  Measured live 2026-09-07 on the
            # installed build: 104 occurrences across two log rotations, e.g.
            # 03:47:27 merged indices 10..16 -- seven results into one message,
            # six answers destroyed in a single call.  Nothing is lost by
            # excluding them: consecutive tool messages are REQUIRED by the same
            # API, one per tool_call in a parallel-call assistant message.
            if runs:
                first = messages[runs[-1][0]]
                if ((first.get('role') or '').lower() == role and role != 'tool'
                        and not has_calls(first) and not calls
                        and isinstance(ContextFit._guard_text(first), str)
                        and isinstance(content, str)):
                    runs[-1].append(i)
                    continue
            runs.append([i])
        return runs, dropped

    @staticmethod
    def role_order_join(messages: list, run: list) -> str:
        """The text the turn ``run`` (two or more indices, role_order_runs)
        gets from the ROLE-ORDER-GUARD: its parts joined by a blank line, an
        empty part adding nothing.

        The joined turn keeps its first part's name.  So when a person's seat
        (core.constants.PERSON_SEATS) posted any part, the seats are recorded
        out of band (note_merged_seats), the record _task_turn reads: live
        2026-11-21 12:46:45, the reply "I am the child", joined after a
        verifier verdict, left no person seat on the wire and was trimmed from
        the next step's request.  Renaming the turn would put the verdict
        under the person's name.  The one join both role_order_runs callers
        make."""
        from core.constants import PERSON_SEATS
        parts = [messages[i] for i in run]
        text = ContextFit._guard_text(parts[0])
        for m in parts[1:]:
            content = ContextFit._guard_text(m)
            if content.strip():
                text = text + '\n\n' + content if text.strip() else content
        seats = {str(m.get('name') or '') for m in parts}
        if len(parts) > 1 and seats & PERSON_SEATS:
            note_merged_seats(text, seats)
        return text

    @staticmethod
    def _drop_units(messages: list) -> dict:
        """``id(message) -> the messages the drop must remove along with it``.

        An assistant message that carries ``tool_calls`` and the role='tool'
        messages answering it are one unit: removing the call and keeping a
        result leaves an answer to a call the model never sees.  Measured on the
        live llama-server (b10330, Qwen3.5-4B template, 2026-09-26): such a body
        is accepted with 200 and renders the result as a bare ``<tool_response>``
        user turn, no ``<tool_call>`` before it.  A result pairs with the NEAREST
        earlier message announcing its ``tool_call_id``, since a model may reuse
        ids across turns: a split result by its top-level ``tool_call_id``;
        autogen's bundled reply, which the seats see before ToolMessageHandler
        splits it into one message per call (fit_seat_history), by its
        ``tool_responses`` ids.  The wire sees split results only (0 of 1,111
        logged wire bodies carried a bundle, 2026-09-26), so its units are
        unchanged by the second.  A message outside any unit is absent from
        the map and drops alone.
        """
        units = {}
        announcer = {}  # call id -> the nearest earlier message announcing it
        for m in messages:
            if not isinstance(m, dict):
                continue
            if m.get('role') == 'assistant' and isinstance(m.get('tool_calls'), list):
                for tc in m['tool_calls']:
                    if isinstance(tc, dict) and isinstance(tc.get('id'), str):
                        announcer[tc['id']] = m
            elif m.get('role') == 'tool':
                responses = m.get('tool_responses')
                ids = ([m['tool_call_id']] if isinstance(m.get('tool_call_id'), str)
                       else []) + [
                    r['tool_call_id']
                    for r in (responses if isinstance(responses, list) else [])
                    if isinstance(r, dict) and isinstance(r.get('tool_call_id'), str)]
                parent = next((announcer[c] for c in ids if c in announcer), None)
                if parent is not None:
                    unit = units.setdefault(id(parent), [parent])
                    unit.append(m)
                    units[id(m)] = unit
        return units

    @staticmethod
    def _smallest_tokens(m, model, pointer_tokens, whole=None) -> int:
        """The fewest tokens the wire's cut can leave of ``m``: its kept head
        (must_keep_head, from report_lead) and open-mic line (must_keep_tail),
        the cut's 64-token floor, its pointer and the marker -- or ``m`` whole
        (``whole``, else its own count) when that is less.  What
        trim_to_budget's report-turn rule sizes a turn by."""
        from core.constants import WIRE_TRIM_MARKER
        from core.token_utils import (
            count_tokens_for_messages, count_tokens_for_text, _content_to_text)
        text = _content_to_text(m.get('content'))
        keep = ContextFit.must_keep_head(text, m.get('role'))
        head = text[ContextFit.report_lead(text, m.get('role')):keep] if keep else ''
        line = ContextFit.must_keep_tail(text, m.get('role'))
        head += text[-line:] if line else ''
        # The cut leaves the head, its 64-token floor and its own mark.
        return min(count_tokens_for_messages([m], model) if whole is None else whole,
                   count_tokens_for_messages(
                       [{'role': m.get('role') or 'user', 'content': head}],
                       model) + 64 + pointer_tokens
                   + count_tokens_for_text(WIRE_TRIM_MARKER, model))

    @staticmethod
    def _kept_carriers(messages, start, base, room, model, pointer_tokens,
                       whole=None) -> list:
        """The report turns of ``messages[start:]`` the drop keeps
        (trim_to_budget, "A TURN THAT CARRIES A REPORT IS NOT DROPPED"):
        newest first, each while its smallest form (_smallest_tokens) still
        fits ``room``, skipping a turn of ``base`` (kept anyway) and a bare
        "done"; the first that does not fit gives way with every older one.
        ``whole``: ``id(turn) -> count_tokens_for_messages([turn])`` for the
        turns the caller has counted, so none is counted again."""
        from core.token_utils import _content_to_text
        carriers = [m for m in messages[start:]
                    if not m.get('tool_calls') and (m.get('role') or '') != 'tool'
                    and ContextFit.reports_in(_content_to_text(m.get('content')))]
        kept = []
        for m in reversed(carriers):
            if any(m is b for b in base):
                continue
            text = _content_to_text(m.get('content'))
            if not any(ContextFit.report_message_chars(text[s:e])
                       for s, e in ContextFit.reports_in(text)):
                continue   # a bare "done": nothing a later step reads
            cost = ContextFit._smallest_tokens(m, model, pointer_tokens,
                                               whole=(whole or {}).get(id(m)))
            if cost > room:
                break      # this one and every older one give way
            kept.append(m)
            room -= cost
        return kept

    @staticmethod
    def _drop_to_fit(messages, start, must_stay, kept_for_now, units, costs,
                     need) -> list:
        """The units of ``messages[start:]`` to remove, leftmost first, until
        they save ``need`` tokens (``costs[i]`` is ``messages[i]``'s): the
        wire's drop (trim_to_budget) and the seats' bound (fit_seat_history)
        share it.  A unit (_drop_units) holding a message of ``must_stay`` is
        never removed and frees nothing.  A unit holding one of
        ``kept_for_now`` is not removed either, but counts as freed: the
        seats' bound keeps it because the most generous wire keeps it, and
        a wire with less room that drops it frees that much, so no later
        unit goes on its account.  Each message is counted once, so the
        walk is O(n)."""
        stay = {id(m) for m in must_stay}
        later = {id(m) for m in kept_for_now if m is not None}
        at = {}
        for i, m in enumerate(messages):
            at.setdefault(id(m), []).append(i)
        seen, saved, out = set(), 0, []
        for i in range(start, len(messages)):
            m = messages[i]
            if id(m) in seen:
                continue
            unit = units.get(id(m), [m])
            ids = {id(u) for u in unit}
            seen |= ids
            if ids & stay:
                continue
            cost = sum(costs[p] for u in ids for p in at.get(u, ()))
            if not ids & later:
                if saved >= need:
                    break
                out.append(unit)
            saved += cost
        return out

    @staticmethod
    def _keep_runs_apart(messages, runs, units, drops) -> list:
        """``drops`` (units of ``messages`` from _drop_to_fit) less the units
        that must stay so that the ROLE-ORDER-GUARD, run on what is left,
        joins no two of ``runs`` (role_order_runs of ``messages``).

        Removing every turn between two of one role puts them side by side,
        and the guard, which runs after the seats, joins them.  A turn the
        wire may drop is then welded onto one it never drops (the person's
        task turn, a report turn), and the wire, which never saw that join,
        drops a newer turn in its place.  So for each such pair the newest
        removed turn between them stays.  The wire drops it anyway, and it
        joins neither side: it was the run next to the later one."""
        run_of = {id(messages[i]): r for r, run in enumerate(runs) for i in run}
        at = {id(m): i for i, m in enumerate(messages)}
        gone = {id(d) for unit in drops for d in unit}
        for _ in range(len(runs)):
            kept = [m for m in messages if id(m) not in gone]
            back = []
            for run in ContextFit.role_order_runs(kept)[0]:
                for prev, i in zip(run, run[1:]):
                    if run_of[id(kept[prev])] == run_of[id(kept[i])]:
                        continue
                    j = next((j for j in range(at[id(kept[i])] - 1, -1, -1)
                              if id(messages[j]) in gone and id(messages[j]) in run_of),
                             None)
                    if j is not None:
                        back.append(messages[j])
            if not back:
                break
            for m in back:
                gone -= {id(u) for u in units.get(id(m), [m])}
        return [unit for unit in drops if all(id(u) in gone for u in unit)]

    @staticmethod
    def _autogen_sends(msg) -> list:
        """What autogen 0.2.37 sends of ``msg``
        (ConversableAgent._generate_oai_reply_from_client): a reply carrying
        tool_responses goes out as those responses, plus the message itself
        unless it is the role='tool' parent, whose content is not sent."""
        responses = msg.get('tool_responses') if isinstance(msg, dict) else None
        if not responses:
            return [msg]
        if msg.get('role') == 'tool':
            return list(responses)
        return list(responses) + [{k: v for k, v in msg.items() if k != 'tool_responses'}]

    @staticmethod
    def fit_seat_history(messages, room, model=None) -> list:
        """The seats' bound on a turn the node's llama-server alone serves
        (seat_window): ``messages`` whole when what autogen sends of them
        (_autogen_sends) fits ``room`` (one slot, _turn_slot), else without
        their oldest turns, and only turns the wire would drop anyway (owner
        2026-12-05: "in the name of kv cache reuse we shd not compromise on
        conversation quality as well").

        It judges the turns the wire reads.  ToolMessageHandler runs after
        the seats, and its ROLE-ORDER-GUARD joins consecutive same-role turns
        (role_order_runs), so a StatusVerifier verdict and ChatInstructor's
        next order reach the wire as ONE report turn, and a verdict followed
        by the person's request as the task turn (review rv_d6b2 F1).  Each
        run the guard joins is one turn here: judged on its joined text
        (role_order_join), counted at its joined size, and removed whole or
        not at all.  A message the guard drops counts nothing.

        The wire's protected set and the newest turn stay; so do the opener
        (the first role='user' turn, whose speaker _task_turn reads), the
        newest message and every report turn a wire with this much room keeps
        (_kept_carriers).  A wire with less room keeps fewer of those, so the
        bound counts them as freed: it removes a turn only when every wire up
        to one slot removes it too (_drop_to_fit).  Where removing the turns
        between two kept ones of one role would let the guard join them, the
        newest of those turns stays (_keep_runs_apart).  The price: the
        history it hands on can pass one slot by those turns' size.  No
        message is cut here: the wire's cut keeps head and tail and points at
        the rest."""
        from core.token_utils import count_tokens_for_messages, count_tokens_for_text
        sends = [count_tokens_for_messages(ContextFit._autogen_sends(m), model)
                 for m in messages]
        if sum(sends) <= int(room):
            return messages
        runs = ContextFit.role_order_runs(messages)[0]
        units = ContextFit._drop_units(messages)
        costs = [0] * len(messages)   # what the guard hands on, by its first part
        turns, parts_of = [], {}
        for run in runs:
            parts = [messages[i] for i in run]
            if len(parts) == 1:
                turn, costs[run[0]] = parts[0], sends[run[0]]
            else:
                turn = dict(parts[0], content=ContextFit.role_order_join(messages, run))
                costs[run[0]] = count_tokens_for_messages(
                    ContextFit._autogen_sends(turn), model)
                for m in parts:
                    units[id(m)] = parts
            turns.append(turn)
            parts_of[id(turn)] = parts
        need = sum(costs) - int(room)
        if need <= 0:
            return messages
        cost_of = {id(t): costs[run[0]] for t, run in zip(turns, runs)}

        def members(kept):
            return [m for t in kept if t is not None for m in parts_of[id(t)]]

        base = []
        for t in protected_messages(turns) + turns[-1:]:
            if not any(t is b for b in base):
                base.append(t)
        pointer_tokens = count_tokens_for_text(
            elided_pointer('0' * 12, 10 ** 6, 'an assistant turn') + '\n', model)
        carriers = ContextFit._kept_carriers(
            turns, 0, base,
            int(room) - sum(ContextFit._smallest_tokens(t, model, pointer_tokens,
                                                        whole=cost_of[id(t)])
                            for t in base),
            model, pointer_tokens,
            # A turn's count is its own message's where autogen sends it as is.
            {id(t): cost_of[id(t)] for t in turns if not t.get('tool_responses')})
        opener = next((t for t in turns
                       if isinstance(t, dict) and t.get('role') == 'user'), None)
        drops = ContextFit._keep_runs_apart(messages, runs, units, ContextFit._drop_to_fit(
            messages, 0, members(base), members(carriers + [opener]) + messages[-1:],
            units, costs, need))
        if not drops:
            return messages
        gone = {id(d) for unit in drops for d in unit}
        logger.info("[SEAT-BOUND] %d of %d message(s) over one slot (%d tokens) "
                    "removed here: each one the wire's drop would remove anyway",
                    len(gone), len(messages), int(room))
        return [m for m in messages if id(m) not in gone]

    @staticmethod
    def seat_window(max_messages, max_tokens, max_tokens_per_message, min_tokens=0,
                    *, keep_first_message=False, turn_window=False, config_list=None):
        """The seats' two context transforms, ``(history, tokens)``: autogen's
        MessageHistoryLimiter and MessageTokenLimiter minus their
        newest-message pop, with the protected set put back
        (_seat_limiter_classes).

        ``config_list``: a callable returning the turn's model list (the
        registering module's get_llm_config()['config_list']).  When every
        entry is the local llama-server (wire_fits) the history transform
        passes everything and the token transform caps bundled results (T4)
        and bounds the history to one slot (fit_seat_history): the wire is
        the one dropper.  Otherwise, and always without a reader (the
        speaker-selection views), the configured window as before; with
        ``turn_window`` the task turn keeps the served window's message room
        on a [hosted, local] turn (turn_message_room)."""
        history_cls, token_cls = _seat_limiter_classes()
        history = history_cls(max_messages=max_messages,
                              keep_first_message=keep_first_message)
        tokens = token_cls(max_tokens=max_tokens,
                           max_tokens_per_message=max_tokens_per_message,
                           min_tokens=min_tokens)
        history._config_list = tokens._config_list = config_list
        tokens._turn_window = bool(turn_window)
        return history, tokens

    @staticmethod
    def strip_pointers(msg: dict) -> dict:
        """``msg`` with every pointer removed (the plain WIRE_TRIM_MARKER stays),
        for a body whose elided text could not be saved."""
        # The one pointer format, removed by the one stripper.
        def sub(text):
            return strip_elided_pointers(text, marker_line=True)
        out = dict(msg)
        if isinstance(out.get('content'), str):
            out['content'] = sub(out['content'])
        elif isinstance(out.get('content'), list):
            out['content'] = [{**p, 'text': sub(p['text'])}
                              if isinstance(p, dict) and isinstance(p.get('text'), str)
                              else p for p in out['content']]
        if out.get('tool_calls'):
            calls = []
            for tc in out['tool_calls']:
                fn = tc.get('function') if isinstance(tc, dict) else None
                if isinstance(fn, dict) and isinstance(fn.get('arguments'), str):
                    try:
                        obj = json.loads(fn['arguments'])
                        if isinstance(obj, dict) and isinstance(
                                obj.get('trimmed_arguments'), str):
                            obj['trimmed_arguments'] = sub(
                                obj['trimmed_arguments'])
                            tc = {**tc, 'function': {**fn, 'arguments': json.dumps(obj)}}
                    except ValueError as e:
                        # Arguments that are not JSON carry no pointer to strip.
                        logger.debug("wire-trim: call arguments not JSON: %s", e)
                calls.append(tc)
            out['tool_calls'] = calls
        return out

    @staticmethod
    @_counting_once
    def trim_to_budget(body: dict, _reserve: int = 0,
                        _margin: int | None = None, _asked: bool = False,
                        _costs: list | None = None,
                        _reply: int | None = None) -> tuple:
        """Return ``(trimmed_body, n_dropped, n_truncated_chars, est_before,
        est_after, budget)``.

        Trim policy (best-effort, idempotent):
          1. budget = :func:`_message_budget`: per_slot - max_tokens - safety -
             the tool schema's tokens, never below the messages' floor when a
             schema is what takes it there (the floor the fit leaves beside it)
          2. If under budget → return unchanged.
          3. Left-drop non-system messages (preserve index 0 if role=system)
             until the remaining set fits.  Never dropped: the system message,
             the most-recent message, the newest role='user' message, the
             task turn (:func:`_task_turn`, the initiator's newest turn), the
             newest role='tool' message and the current order
             (:func:`_current_order`).  An assistant message carrying tool_calls drops together with the
             results answering it (:func:`ContextFit._drop_units`), and is kept with them
             when one of them is never dropped.
          4. If still over, cut the middle of the messages step 3 could not drop,
             one at a time, until the set fits: the most-recent message first
             when nothing protects it, then the protected ones, largest first.
             Each is cut only as far as the others at their current size
             require, never below 64 tokens nor below a dispatch turn's marker
             and words (:func:`ContextFit.must_keep_head`) and its open-mic line
             (:func:`ContextFit.must_keep_tail`), with ``WIRE_TRIM_MARKER`` where
             its middle was so the LLM sees the truncation.
          5. If STILL over, cut the middle of the system message the same way.
             What step 4 keeps whole (words, open-mic line) is paid for here,
             and so is a tool result whose cut saved no more than its note costs.
          6. If step 4 cut the newest tool result (its report, when one is in
             view) and the caller named no max_tokens, the reply's reserve
             gives up what the cut took,
             never below OUTPUT_TOKEN_FLOOR_BESIDE_RESULT, and the trim runs
             again from the whole body (``_reply``).
          A cut keeps each message's head and tail (ContextFit.truncate_msg_content).
          A body that is still over after step 5 is sent as is and logged as
          an error.

        Idempotent: calling on an already-trimmed body returns it unchanged.
        Multimodal-aware: rebuilds list-shaped content preserving image
        parts.

        Reuses ``core.token_utils`` for token counting (single source) and
        ``core.constants`` for the safety margin + marker (single source).
        """
        from core.constants import WIRE_TRIM_MARKER
        from core.token_utils import (
            count_tokens_for_messages, count_tokens_for_text, _content_to_text,
        )

        messages = list(body.get('messages') or [])
        if not messages:
            return body, 0, 0, 0, 0, 0

        # ─── Guarantee at least one role='user' turn (before any budget math) ───
        # llama-server's Qwen3 chat template raises a hard 500 "No user query
        # found in messages." whenever the body reaches it with no user turn — a
        # role='tool' result does NOT satisfy it.  Measured live 2026-09-03
        # 03:40:07 (source autogen.reuse, roles [system, assistant, tool,
        # assistant]): a reuse group-chat reply view lost its user anchor and the
        # turn died with that 500.  The anchor logic further down only PRESERVES
        # an existing user turn during trimming, and the whole trim path is
        # skipped for under-budget bodies (this one was 4 short messages ~ far
        # under budget), so a user-less small body sailed straight through the
        # `est_before <= budget` early-return untouched.  The wire is the single
        # chokepoint EVERY outbound body crosses (autogen + langchain + raw SDK),
        # which is why the guard belongs here and not in a per-agent transform:
        # ToolMessageHandler.validate_messages is registered per agent and was
        # bypassed on this reply path (no seed line logged, body still user-less).
        # Idempotent — strict no-op when a user turn already exists.
        if ContextFit.ensure_user_turn(messages):
            # Rebuild body so BOTH the under-budget early-return and the trim
            # path carry the seed (the early-return returns `body` as-is; a fresh
            # dict also makes `_apply_trim_to_request`'s `trimmed is body` check
            # re-serialize the wire bytes, exactly like the max_tokens pin below).
            body = dict(body)
            body['messages'] = messages
            logger.info(
                "wire-trim: seeded one user turn (body had no role='user' — would "
                "trip llama-server's Qwen3 'No user query found in messages' 500).")
        # A named tool_choice reaches the server with that tool alone
        # (ContextFit.narrow_to_named_tool, #444b).  Before _entry_body, so the
        # re-run with a reserve, the measured-margin ask, the compaction and
        # the schema charge below all see the list that is sent, and it is
        # narrowed and logged once.
        _offered = body.get('tools')
        body, _named = ContextFit.narrow_to_named_tool(body)
        if _named:
            logger.info(
                "wire-trim: tool_choice names %s; tools narrowed %d -> 1 "
                "(llama-server does not filter a named choice)", _named, len(_offered))
        # For the re-runs (see the end; at most three): its own copy of the
        # list, which the drop and the cut below change in place.
        _entry_body = dict(body, messages=list(messages))

        model = body.get('model') or None
        _named_max = body.get('max_tokens') or body.get('max_completion_tokens')
        # The budget below RESERVES max_tokens out of the slot, but when the
        # producer omits the field llama-server generates unbounded and the
        # reservation is a lie.  Measured 2026-08-30 (llama rel 11.36-11.40,
        # installed build): an autogen.reuse call with no max_tokens reached
        # n_decoded=3,975, hit its 6,144-token slot ceiling AND exhausted the
        # shared batch memory, collateral-failing a concurrent request whose
        # 3,039 real tokens fit comfortably (#734).  So the wire pins the SAME
        # value the budget math uses (below, once the prompt is counted).
        _pin_max = 'max_tokens' not in body and 'max_completion_tokens' not in body

        # ─── The tool schema occupies n_ctx too — count it or the budget is a lie ───
        # llama-server bills prompt tokens for the SERIALISED TOOL SCHEMA exactly like
        # message content, but this function only ever walked body['messages'], so the
        # single largest consumer was invisible to the "zero-tolerance context overflow"
        # guard. Measured 2026-08-07 over 1,407 real requests: the 29 that carried a
        # tools block carried 67 tools ≈ 10,713 tokens — 2.6x an entire 4096 window and
        # 87% of a 12288 one — and ALL 29 overflowed. The guard reported them as fitting.
        #
        # CLAUDE.md records why nothing upstream caught it either: autogen attaches
        # system_message + tools AFTER transform_messages runs, so the frozen_debug
        # "FULL INPUT MESSAGES DEBUG" dump is a messages-only view. The wire layer is the
        # ONLY place the tools block is observable before it hits the socket, which makes
        # counting it here not an optimisation but the whole point of the layer.
        # Drop pydantic's Optional-boilerplate BEFORE charging the schema, so the
        # budget reflects the bytes that actually reach the socket.  Compacting
        # after this line would leave the budget pessimistic by exactly the saving
        # and still fire the degrade branch below — the drift this layer exists to
        # prevent.  Lossless (see ContextFit.compact_tool_schema): same tools, same
        # arguments, same required set.
        body, _schema_saved = ContextFit.compact_tool_schema(body, model)
        if _schema_saved:
            logger.debug("wire-trim: tool schema compacted, -%d tok", _schema_saved)

        tools_tokens = _schema_tokens(body, model)

        # The slot's ONE split, the one the selection path fits schemas by
        # (schema_token_room -> core.agent_tools.fit_schema_to_ctx): the messages
        # get _message_budget, and a schema past _schema_room cannot fit beside
        # their floor.  A request that names no max_tokens is given the output
        # half of the same split, output_token_budget, and pinned to it.  Its
        # old pin, 2048 whatever the prompt left, cut the plan writer's 10-flow
        # plan at 2048 with 3,772 tokens of the slot unused (2026-11-24).
        per_slot = _get_budget_per_slot()
        # EACH MESSAGE IS COUNTED ONCE, here, and its count kept beside it in
        # ``costs``.  count_tokens_for_messages is a sum over messages, so the
        # body's count is the sum of these; the drop, the cut and the room
        # given back below keep that sum by recounting only the message they
        # change.  They recounted the whole body for every candidate and
        # every room given back: rv_d6b2's p3_cost, 1,786 ms per call on what
        # the seats hand on of a 526-message session, 2,358 ms of a 900.  The
        # re-runs (the reply's room, a reserve; see the end) start from the same
        # messages (_entry_body) and are handed these counts (``_costs``).
        costs = (list(_costs) if _costs is not None
                 else [count_tokens_for_messages([m], model) for m in messages])
        _entry_costs = list(costs)
        est_before = sum(costs)
        max_tokens = (int(_named_max) if _named_max else
                      _reply or output_token_budget(per_slot, est_before + tools_tokens))
        if _pin_max:
            body = dict(body)
            body['max_tokens'] = max_tokens
        budget = _message_budget(per_slot, max_tokens, tools_tokens)
        if tools_tokens > _schema_room(per_slot):
            # Say so LOUDLY: trimming messages cannot recover a schema that does
            # not fit, so a quiet send here goes out over-length and llama-server
            # rejects it anyway.  The fix is to prune the tool list for the
            # persona, and an operator can only know that if this line names the
            # cost.  It is never a schema the fit kept.
            logger.error(
                "wire-trim: the TOOL SCHEMA alone is %d tokens against an n_ctx of "
                "%d (%d tool(s)), over the %d a schema may take beside the "
                "messages' floor and the server's own overhead. Prune the tool "
                "list for this agent; the request will very likely be rejected as "
                "over-length.",
                tools_tokens, per_slot, len(body.get('tools') or []),
                _schema_room(per_slot))

        if est_before <= budget:
            return body, 0, 0, est_before, est_before, budget

        # About to cut.  The budget above holds back a flat guess of what the
        # server bills beyond the wire's count; ask the server about THIS body
        # and hold back what it says instead (_measured_margin).  Only here, so
        # a body that fits pays nothing and behaves exactly as before.  The
        # re-runs below are handed the answer and do not ask again.
        if not _asked:
            _asked = True
            _margin = _measured_margin(body, est_before + tools_tokens)
            if _margin is not None:
                logger.info(
                    "wire-trim: asked the server about this body (the wire "
                    "counts %d tok); holding back %d instead of the fixed %d",
                    est_before + tools_tokens, _margin, _fixed_margin())
        if _margin is not None:
            budget = max(budget, _message_budget(
                per_slot, max_tokens, tools_tokens, margin=_margin))
            if est_before <= budget:
                return body, 0, 0, est_before, est_before, budget

        # What a trim that elides adds -- the note that explains the pointers
        # and names the dropped results (_pointer_note) -- is only known once the
        # trim has run.  So the trim runs aiming at the full budget and, when
        # those additions then push it over, once more with exactly that much
        # reserved (``_reserve``; see the end of this function).  A cut's own
        # pointer is reserved in ``marker_tokens`` below.  The budget RETURNED
        # is always the full one.
        _sample_pointer = elided_pointer('0' * 12, 10 ** 6, 'an assistant turn')
        _pointer_tokens = count_tokens_for_text(_sample_pointer + '\n', model)
        full_budget = budget
        budget = max(1, budget - int(_reserve))
        elided = {}          # pointer_id -> record, saved once at the end
        dropped_pointers = []
        # Where each drop began, in the list as it stands then.  Later drops
        # never remove a message before the first one, so the smallest is
        # still the first dropped message's place in the final list.
        dropped_at = []

        def _remember(text, kind):
            pid = _elided_id(text)
            elided[pid] = {'text': text, 'kind': kind, 'at': time.time(),
                           'request_id': _get_request_id()}
            return elided_pointer(pid, len(text), kind)

        def _marker_for(msg):
            kind = _ELIDED_KINDS.get(msg.get('role'), 'a message')
            return lambda text: (WIRE_TRIM_MARKER + _remember(text, kind) + '\n')

        has_system = bool(messages and isinstance(messages[0], dict)
                          and messages[0].get('role') == 'system')
        # Never dropped: the newest user message, the task turn, the newest
        # tool result and the current order -- protected_messages, the one set the seats' context
        # limiters keep too.  Each was added after a measured failure; the
        # reasons live on that function.
        protected = protected_messages(messages)
        start = 1 if has_system else 0
        n_dropped = 0
        # A tool call and its results leave together or not at all (see
        # ContextFit._drop_units): review of 9ddc8b92d, probed, [system, User task,
        # assistant tool_calls, StatusVerifier, tool] trimmed to [system, user,
        # user, tool] -- the result kept, the call it answers dropped.
        units = ContextFit._drop_units(messages)
        # A TURN THAT CARRIES A REPORT IS NOT DROPPED.  A finished action's
        # verdict is the only record of its result once its raw result is gone
        # (ContextFit.reports_in).  Merged into the protected task turn it stayed; sent as
        # a turn of its own it was dropped whole with the oldest messages.
        # Live 2026-11-29 07:36 IST (build #12, News Channel, request
        # 1795917913): action 1's verdict held 12 BBC headlines with links,
        # the combine step's request had lost that turn, and the reply was
        # three Verge stories.  Such a turn is cut like any other message the
        # drop keeps (it joins the candidates below).
        #
        # NEWEST FIRST, AS MANY AS FIT, AND ONLY THOSE THAT SAY SOMETHING.
        # Keeping every such turn (e1af4b8f0) sent long runs over the budget:
        # review by rv_br5 (probe_trim4), 6 actions with 600-character verdicts
        # ended at 2,310 tokens against 805 and 1,405, 20 actions at 7,209,
        # where the parent fitted 12 runs of 12; a bare "done" verdict was
        # kept too.  So a report turn stays while its smallest form (its
        # order's marker and words, and the cut's floor of its report) still
        # fits beside the smallest form of what must stay anyway; the system
        # prompt counts whole, it is never cut to make room for a report
        # (ContextFit._kept_carriers, sized by ContextFit._smallest_tokens).
        base = []
        for m in protected + messages[-1:]:
            if not any(m is b for b in base):
                base.append(m)
        cost_of = {id(m): c for m, c in zip(messages, costs)}
        carrier_room = budget - sum(
            ContextFit._smallest_tokens(m, model, _pointer_tokens, whole=cost_of[id(m)])
            for m in base) - (costs[0] if has_system else 0)
        kept_carriers = ContextFit._kept_carriers(messages, start, base, carrier_room,
                                                  model, _pointer_tokens, cost_of)
        must_stay = protected + messages[-1:] + kept_carriers
        # The leftmost units that may go -- not the system prompt, not
        # protected, not the newest message, each taken with the rest of its
        # unit; a unit holding a message that must stay (a call whose result
        # is the newest message) stays whole -- until the body fits, and not
        # one more (owner 2026-12-05: "in the name of kv cache reuse we shd
        # not compromise on conversation quality as well").  What a drop
        # saves is its messages' own counts (``costs``, above).  Recounting
        # the body after every drop was O(n^2): 176,623 message counts for a
        # 603-message body (tests/unit/test_one_dropper_keeps_the_prompt_start.py).
        drops = ContextFit._drop_to_fit(messages, start, must_stay, (), units, costs,
                                        sum(costs) - budget)
        if drops:
            gone = {id(d) for unit in drops for d in unit}
            dropped_at.append(next(i for i, m in enumerate(messages) if id(m) in gone))
            costs[:] = [c for m, c in zip(messages, costs) if id(m) not in gone]
            messages[:] = [m for m in messages if id(m) not in gone]
            for unit in drops:
                n_dropped += len(unit)
                for d in unit:
                    if isinstance(d, dict) and d.get('role') == 'tool':
                        d_text = _content_to_text(d.get('content'))
                        if d_text:
                            dropped_pointers.append(_remember(d_text, 'a tool result'))

        # Each cut below sizes a message against everything else in the set plus
        # two reserves: the envelope overhead of the message being cut, and the
        # truncation marker prepended to it.  Previous bug: the marker was not
        # reserved, so the cut message exceeded budget by the marker length
        # (~7 tokens) and the wire request still tickled n_ctx.
        _TOKENS_PER_MSG = 4  # OpenAI envelope overhead per message
        marker_tokens = (count_tokens_for_text(WIRE_TRIM_MARKER, model)
                         + _pointer_tokens)

        n_truncated_chars = 0
        total = sum(costs)   # the body's count, kept as each cut changes it

        def _put(i, msg, cost=None):
            # ``msg`` takes ``messages[i]``'s place, and ``costs`` and the
            # body's count follow it.
            nonlocal total
            cost = count_tokens_for_messages([msg], model) if cost is None else cost
            total += cost - costs[i]
            costs[i] = cost
            messages[i] = msg

        # The drop above never removes a protected message or the newest one (nor
        # a tool call whose result is the newest; that call is not cut), so
        # when one of those is the oversized component, cutting its content is
        # the only way to fit.  The cut once reached only messages[-1], and in the
        # autogen.reuse conversations the anchor sits mid-list behind
        # assistant/tool replies.  Measured 2026-08-30 19:35-19:46 on the
        # installed build: system+anchor ~5597 tok against budget 3840 -- every
        # trim ended in the STILL-over error below and llama-server rejected the
        # turn, 95x in 11 minutes.  So the cut covers every message the drop
        # kept: protecting a message from the drop must never make the trim
        # unable to fit it.
        #
        # LARGEST FIRST.  Each message's room is computed with the others at their
        # current size, so the order decides who is cut.  Anchor-first (the first
        # cut) sized the anchor against a still-full task, floored it at 64
        # tokens, then cut the task anyway and left budget unused: measured in the
        # StatusVerifier seat (review of bac8f91c4), the Assistant's 2.7k-char
        # result -- the thing the verifier must check -- went to ~224 chars while
        # the user's 15k-char input was what needed cutting.  Shrinking the larger
        # message first means the smaller one is only cut when the larger alone
        # cannot make room.
        #
        # The NEWEST message is in the same pass.  It used to be cut first, in a
        # separate step sized against the others at full size; in the
        # StatusVerifier seat the anchor (the Assistant's result) IS the newest
        # message, so it was floored while the 15k-char task was what needed
        # cutting (review of 520c95e28, probed: anchor 2822 -> 247 chars, task
        # cut anyway, est 569 of budget 740).  Deduplicated by identity: the
        # newest message is often the anchor itself.  Room converts to chars at
        # the message's own measured chars/token (ContextFit.chars_for_tokens): a fixed 3.5
        # over-counted dense text (JSON steps run ~2.5), so the cut left the
        # message over its room.
        #
        # UNPROTECTED BEFORE PROTECTED.  When the newest message is protected by
        # nothing (an assistant reply), it is cut before any protected message,
        # whatever the sizes.  Largest-first decides only among the protected.
        # The newest tool result used to be that unprotected message, and was
        # floored at 64 tokens ahead of a whole task (review of 9ddc8b92d); it is
        # protected now, so a 15k task and a 10.5k result share the cut, the
        # larger first -- which can cut the middle of the task, the price of the result
        # keeping real content (owner decision above).
        #
        # AND THE UNITS THEY PIN.  A protected tool result keeps its whole unit
        # (ContextFit._drop_units): the tool_calls message and every sibling result.  Those
        # can be neither dropped nor, until the review of be96f2510, cut: a call
        # with 40k-char arguments sent 20,243 tokens and three parallel ~16k
        # results 8,307, each against a budget of 7,424.  They are unprotected
        # candidates, so they are cut first, largest first; a call is cut in its
        # arguments (ContextFit._truncate_tool_call_arguments), a sibling in its content.
        pinned = [m for m in messages
                  if any(m is k for u in (units.get(id(s), [s]) for s in must_stay)
                         for k in u)]
        candidates = []
        for m in protected + messages[-1:] + pinned:
            if not any(m is c for c in candidates):
                candidates.append(m)

        def _reported(m):
            """The message whose report covers this tool result, or None
            (ContextFit.reports_in): the
            next order was sent after a verdict whose message carries more text
            than the 64-token floor would leave of this result
            (ContextFit.report_message_chars: the message alone, not the verdict's title;
            review of 060215388, a 228-character verdict whose message named
            no item took a feed from 5 items to 1).  A bare "done" verdict
            covers nothing.  Looked for up to the next call: a report after
            that belongs to a later result."""
            if (m.get('role') or '') != 'tool':
                return None
            text = _content_to_text(m.get('content'))
            floor_chars = ContextFit.chars_for_tokens(text, 64, model)
            at = next(i for i, x in enumerate(messages) if x is m)
            for later in messages[at + 1:]:
                if later.get('tool_calls'):
                    return None
                later_text = _content_to_text(later.get('content'))
                if any(ContextFit.report_message_chars(later_text[s:e]) > floor_chars
                       for s, e in ContextFit.reports_in(later_text)):
                    return later
            return None

        # REPORTED RAW RESULTS BEFORE THE REST.  Among the protected, a tool
        # result whose action has since reported (_reported) is cut before the
        # others, whatever the sizes.  Largest-first cut the turn that carried
        # the earlier actions' reports down to its orders and left the raw
        # result of an action that had already been summed up (live 2026-11-29
        # 01:59, request 1795897741 row 9: 4,352 characters of reports and
        # steps gone, 902 of a 3,452-character feed kept, and the combine step
        # invented its stories).  The result is still read back by its pointer.
        #
        # A REPORT TURN THE DROP KEPT IS CUT WITH THE PROTECTED, NOT BEFORE
        # THEM.  As an unprotected candidate it went to its floor first, while
        # the first action's saved steps and the raw results stood whole, and
        # the report it was kept for was gone (measured on build #12's shape
        # after the review of e1af4b8f0).
        def _cut_order(m):
            held = (any(m is p for p in protected)
                    or any(m is c for c in kept_carriers))
            # The newest message last among them: it holds the newest report
            # and the order now running, and at equal size the older report
            # turns give way first (the candidates stand oldest first).
            return (held, held and not _reported(m), m is messages[-1],
                    -cost_of[id(m)])

        # The newest tool result, and the report that carries it on when there
        # is one: what the reply may give room to (below).  Read before the
        # cuts, which put new messages in the list.
        newest_result = next((m for m in reversed(messages)
                              if m.get('role') == 'tool'), None)
        its_report = _reported(newest_result) if newest_result else None

        cut_log = []  # (index, the message before its cut, characters cut)
        for p in sorted(candidates, key=_cut_order):
            if total <= budget:
                break
            # Always found: the drop skips every candidate (protected or newest).
            p_idx = next(i for i, m in enumerate(messages) if m is p)
            # The others' count: the body's less this message's.
            overhead_tokens = (total - costs[p_idx]
                               + _TOKENS_PER_MSG
                               + marker_tokens)
            p_text = _content_to_text(p.get('content'))
            # A dispatch turn keeps its marker and words whatever its room
            # (ContextFit.truncate_msg_content / ContextFit.must_keep_head): sized against a
            # full-size tool result it went to the 64-token floor and lost them
            # (review of 111c458b0).  The candidates after it are sized against
            # what it kept.
            room_for_p = max(64, budget - overhead_tokens)
            new_p, n_cut = p, 0
            if p.get('tool_calls'):
                # A call is cut in its arguments AND its text, each in proportion
                # to what it costs (review of f97b6bed8: a call carrying "Writing
                # the file." was cut in neither, 20,416 tokens against 7,424).
                args_tokens = count_tokens_for_text(
                    json.dumps(p['tool_calls'], ensure_ascii=False), model)
                text_tokens = (count_tokens_for_text(p_text, model)
                               if p_text.strip() else 0)
                args_room = max(1, room_for_p * args_tokens
                                // max(1, args_tokens + text_tokens))
                new_p, n_cut = ContextFit._truncate_tool_call_arguments(
                    p, args_room,
                    lambda t: (WIRE_TRIM_MARKER
                               + _remember(t, 'tool call arguments') + '\n'),
                    model)
                room_for_p = max(64, room_for_p - args_room)
            if p_text.strip():
                target_chars = ContextFit.chars_for_tokens(p_text, room_for_p, model)
                new_p, n_text = ContextFit.truncate_msg_content(
                    new_p, target_chars, _marker_for(p), _content_to_text)
                n_cut += n_text
            if n_cut:
                n_truncated_chars += n_cut
                _put(p_idx, new_p)
                cut_log.append((p_idx, p, n_cut))

        # ROOM GIVEN BACK.  A candidate is sized against the others as they
        # stood when its turn came, so the first one cut goes to its floor
        # whenever the ones after it are still whole, and once those are cut
        # too the request can end well under its budget with the first still
        # at its floor.  Measured 2026-11-29 on row 9's shape (rv_br5): a
        # 3,452-character feed sent as 236 characters while about 200 tokens
        # of the budget went unused.  Each cut message is sized again from its
        # own whole text against what the others ended as, in the order they
        # were cut, and the larger piece is taken only when the request still
        # fits.  A call's arguments are left as cut.  The note that explains
        # the pointers is added after this and is paid for first: room taken
        # here that it needed sent the whole trim round again with less, and
        # that round cut a report (measured on the same fixture).
        refill_budget = budget
        if cut_log and not _reserve:
            listed = dropped_pointers[-_ELIDED_LISTED_DROPS:]
            note_cost = count_tokens_for_messages(
                [ContextFit._pointer_note(listed)], model)
            if note_cost * _ELIDED_MIN_BUDGET_MULTIPLE > full_budget:
                # No note will go (plain markers, below).  The pass keeps the
                # reserve it had before the note became a message of its own,
                # the explanation's text, so such a body is cut exactly as
                # before (D6 round 1 moves the trim without changing it).
                note_cost = count_tokens_for_text(
                    ELIDED_POINTER_EXPLANATION + ' Removed earlier: '
                    + ' '.join(listed) + '.', model)
            refill_budget -= note_cost
        for p_idx, original, old_cut in cut_log:
            if total >= refill_budget:
                break
            if original.get('tool_calls'):
                continue
            o_text = _content_to_text(original.get('content'))
            if not o_text.strip():
                continue
            room = refill_budget - (total - costs[p_idx]
                                    + _TOKENS_PER_MSG + marker_tokens)
            if room <= costs[p_idx]:
                continue
            again, new_cut = ContextFit.truncate_msg_content(
                original, ContextFit.chars_for_tokens(o_text, room, model),
                _marker_for(original), _content_to_text)
            if new_cut >= old_cut:
                continue
            again_cost = count_tokens_for_messages([again], model)
            if total - costs[p_idx] + again_cost > refill_budget:
                continue
            _put(p_idx, again, again_cost)
            n_truncated_chars += new_cut - old_cut

        # THE REPLY GIVES ROOM WHEN THE NEWEST TOOL RESULT WAS CUT, or the report
        # of it when there is one.  Live 2026-12-22 (#319): a news agent's report
        # of its feed was sent as 304 of 1,067 tokens beside 2,048 held for the
        # reply.  What the cut took is given, since every message it reached
        # shares the room, less a raw result its report covers; the note's
        # cost too when something stays elided.  Only a reserve the wire
        # itself chose gives.
        lost = 0
        if (_pin_max and _reply is None and newest_result is not None
                and any(m is (its_report or newest_result) for _i, m, _cut in cut_log)):
            lost = sum(cost_of[id(m)] - costs[i] for i, m, _cut in cut_log
                       if not (its_report and m is newest_result))
        if lost > 0:
            if dropped_pointers or its_report:
                lost += count_tokens_for_messages([ContextFit._pointer_note(
                    dropped_pointers[-_ELIDED_LISTED_DROPS:])], model)
            reply = max(OUTPUT_TOKEN_FLOOR_BESIDE_RESULT, max_tokens - lost)
            # A shorter reply is not always more room: a budget at its floor
            # stays there, or falls to the little the reserves leave
            # (_message_budget; a 4,096 window the server gave no count for).
            if (reply < max_tokens
                    and _message_budget(per_slot, reply, tools_tokens,
                                        margin=_margin) > full_budget):
                logger.info(
                    "wire-trim: reply reserve %d -> %d tok, for what the cut "
                    "took", max_tokens, reply)
                return ContextFit.trim_to_budget(
                    _entry_body, _margin=_margin, _asked=True,
                    _costs=_entry_costs, _reply=reply)

        # LAST resort: the SYSTEM message itself.  autogen.reuse builds its
        # system prompt as persona boilerplate + the whole serialized recipe —
        # measured 2026-08-30 20:06-20:20 on the installed build: 86 of 100
        # STILL-over failures were this shape (sample: [system 28,154 chars,
        # assistant 247]), each sent doomed and rejected by llama-server.  When
        # the drop and the cut pass have both run and the set is STILL over, the
        # system message is the only mass left; cutting its middle keeps the
        # persona head and the actionable recipe tail.  Only reached
        # when the alternative is a guaranteed reject.
        if (total > budget
                and has_system and len(messages) >= 1):
            # The system message is cut anyway, so it also pays for each tool
            # result whose cut saved no more than the note about it costs: that
            # result goes back whole while the system message, down to its
            # 64-token floor, can give the difference.  Live 2026-12-21 to 23
            # (#319): 94 of 132 answers people gave to ask_person were cut, the
            # median one of 90 tokens for a saving of 3, beside a note of 93.
            note_tokens = count_tokens_for_messages(
                [ContextFit._pointer_note([])], model)
            for entry in list(cut_log):
                p_idx, original, n_cut = entry
                saved = cost_of[id(original)] - costs[p_idx]
                if (original.get('role') == 'tool' and saved <= note_tokens
                        and total - budget + saved <= (
                            costs[0] - 64 - _TOKENS_PER_MSG - marker_tokens)):
                    _put(p_idx, original, cost_of[id(original)])
                    n_truncated_chars -= n_cut
                    cut_log.remove(entry)
            overhead_tokens = (total - costs[0]
                               + _TOKENS_PER_MSG + marker_tokens)
            room_for_system = max(64, budget - overhead_tokens)
            target_chars = ContextFit.chars_for_tokens(
                _content_to_text(messages[0].get('content')), room_for_system,
                model)
            new_sys, n_cut = ContextFit.truncate_msg_content(
                messages[0], target_chars, _marker_for(messages[0]),
                _content_to_text)
            if n_cut:
                n_truncated_chars += n_cut
                _put(0, new_sys)

        # ─── Pointers: save what was elided, then explain them -- or, when the
        # store cannot be written, send plain markers (never a pointer to
        # nothing).  A pointer that ended up cut out of a message is not saved.
        budget = full_budget
        sent = '\n'.join(_content_to_text(m.get('content')) + json.dumps(
            m.get('tool_calls') or '', ensure_ascii=False) for m in messages)
        listed = dropped_pointers[-_ELIDED_LISTED_DROPS:]
        note = ContextFit._pointer_note(listed)
        # The note is a message of its own: its cost is its text and its
        # message envelope (count_tokens_for_messages), all reserved.
        _added = count_tokens_for_messages([note], model)
        # THE RE-RUN'S NOTE NAMES ONLY THE POINTERS ITS RESERVE PAYS FOR.  A
        # re-run reserved the size of the note the run before it built.  When
        # it then drops one more tool result, its own note would name one more
        # pointer and cost more than that (live 2026-12-10 13:13:57 IST: 174
        # reserved, the note cost 191, the body went out one token over).
        # No second reserve is taken to pay for the difference: such a
        # run, with nothing old left to drop, cut the person's own turn (review
        # rv_five F1, probed: 911 tokens sent as 810 to pay for 19 of a
        # pointer).  So the oldest pointers leave the note until it costs no
        # more than was reserved or the body fits with it.  A result dropped
        # in the re-run may then go without a read-back pointer, because the
        # person's words come first.
        while (_reserve and listed and _added > _reserve
               and total + _added > full_budget):
            listed = listed[1:]
            note = ContextFit._pointer_note(listed)
            _added = count_tokens_for_messages([note], model)
        live = {pid: rec for pid, rec in elided.items()
                if pid in sent or any(pid in lp for lp in listed)}
        if not live:
            _added = 0
        elif _added * _ELIDED_MIN_BUDGET_MULTIPLE > full_budget:
            # A budget this small cannot spare the explanation for the text it
            # needs: plain markers, as before pointers existed.
            live = {}
        if live and not _reserve:
            if total + _added > full_budget:
                return ContextFit.trim_to_budget(_entry_body, _reserve=_added,
                                                 _margin=_margin, _asked=True,
                                                 _costs=_entry_costs, _reply=_reply)
        if not live and elided:
            messages[:] = [ContextFit.strip_pointers(m) for m in messages]
            total = count_tokens_for_messages(messages, model)
        elif live and _save_elided(live):
            # The note stands where the trim first changed the body: the
            # first dropped message's place, or the first cut message's when
            # that is earlier, taken back to the first message of its unit
            # (ContextFit._drop_units): a cut tool result's note stands above
            # the call it answers, never between the two (review rv_d6 F1:
            # 6 of 119 logged eliding bodies would have been split, 2 of
            # them a person's chat turns).  Never before the system message,
            # which keeps the caller's bytes (a cut of it, the last resort
            # above, carries its own pointer).  Everything before the note
            # is the body as its caller built it, so the bytes a server's
            # prompt cache can reuse end at the trim's own first change (or
            # at the call above it), and "below" in the note is true of
            # every pointer it explains except one in a cut system prompt.
            # Before 2026-12-03 the note was appended to the system message,
            # which changed the prompt's first bytes on every trim that
            # elided (owner D6, "respect KV cache reuse").
            first_change = max(start, min(
                dropped_at + [i for i, _m, _c in cut_log], default=start))
            unit = (ContextFit._drop_units(messages).get(id(messages[first_change]))
                    if first_change < len(messages) else None)
            if unit:
                first_change = min(i for i, m in enumerate(messages)
                                   if any(m is u for u in unit))
            messages.insert(first_change, note)
            total += _added
        elif live:
            messages[:] = [ContextFit.strip_pointers(m) for m in messages]
            total = count_tokens_for_messages(messages, model)

        # ─── Post-trim acceptance test — the trim is best-effort, so CHECK it ───
        # Trimming can be structurally unable to reach the budget: every message
        # it cuts keeps at least 64 tokens, and a tool call kept because its
        # result is the newest message is not cut at all.  On 2026-08-29, when the trim could
        # not yet cut the system message, that produced est 795 against a budget
        # of 351 — over by 2.3x — and the request was sent anyway because `we
        # truncated something` was treated as success.  llama-server then
        # rejected it (11,236 > n_ctx 8192).  Say so here: a silent doomed
        # request costs a full round trip and surfaces to the user as an
        # unexplained failure (see #591 for the caller side).
        _est_after = total
        _wire_total = _est_after + tools_tokens
        _per_slot = _get_budget_per_slot()
        if _est_after > budget or _wire_total > _per_slot:
            logger.error(
                "[TRIM] trim could not reach budget — request is STILL over and "
                "will very likely be rejected: messages %d tok + schema %d tok = "
                "%d tok against n_ctx %d (budget was %d, %d msg(s) dropped, %d "
                "char(s) truncated). Every message the trim may cut keeps at "
                "least 64 tokens; the oversized component is %s.",
                _est_after, tools_tokens, _wire_total, _per_slot, budget,
                n_dropped, n_truncated_chars,
                'the tool/function schema' if tools_tokens > _est_after
                else 'the message content')

        new_body = dict(body)
        new_body['messages'] = messages
        if _pin_max:
            # The prompt the trim kept leaves at least what was reserved for the
            # reply, and the reply is given it: the plan writer's request, its
            # middle turns dropped, writes its plan in what they left.
            new_body['max_tokens'] = max(
                max_tokens, output_token_budget(
                    per_slot, _est_after + tools_tokens,
                    floor=min(max_tokens, OUTPUT_TOKEN_FLOOR)))
        return (new_body, n_dropped, n_truncated_chars,
                est_before, _est_after, budget)

    @staticmethod
    def fit_for_url(url, body: dict) -> dict:
        """``body`` fitted to the served window (trim_to_budget) when ``url``
        is the node's own llama-server by the rule the httpx hooks trim by
        (_is_target_request; the urllib hook asks the same rule and logs, but
        does not trim); otherwise ``body`` itself, unchanged.

        For a caller that posts outside httpx, so no hook fits its body: the
        LangChain wrappers' requests path (hart_intelligence_entry
        _pooled_post_with_refusal_check).  It fitted every body, so a call
        to a hosted GPT_API was cut to the local slot, a window that is not
        the hosted model's (D6 round 2, W10).  A URL urlsplit cannot parse
        raises its ValueError."""
        from urllib.parse import urlsplit
        if not _is_target_request(urlsplit(str(url or '')), 'POST'):
            return body
        return ContextFit.trim_to_budget(body)[0]


# ─── The seats' context window (ContextFit.seat_window) ──────────────────
# Moved from hartos.helper (D6 round 2), so the seats' window and the wire's
# drop live in one file and share one drop (ContextFit._drop_to_fit).
#
# autogen 0.2.37's MessageHistoryLimiter and MessageTokenLimiter both end the
# same way (transforms.py:105-106 and :235-236):
#
#     if not transforms_util.is_tool_call_valid(truncated_messages):
#         truncated_messages.pop()
#
# is_tool_call_valid() looks only at the FIRST message (role == 'tool',
# transforms_util.py:117-118), and pop() removes the LAST.  So whenever the
# window opens on a tool result, the limiter keeps that orphan and throws away
# the newest message -- usually the instruction the agent is being asked to
# answer.
#
# Live 2026-09-13 11:27:21, CREATE 87400889007 flow 1 action 3: the newest
# message was ChatInstructor's recipe request.  The StatusVerifier's window
# opened on two tool results, and the verifier got everything except the
# request.  09:15-12:35 the same day, 255 of 1,549 ToolMessageHandler inputs
# opened on a tool result; its own pre-steps explain at most 11 of them.
#
# The orphan is not handled here.  ToolMessageHandler comes next in every
# chain that reaches a model and already converts or drops a leading tool
# message (and any other orphan).  So the one correction is to put the newest
# message back; the window is otherwise autogen's own.
#
# On a turn the local llama-server alone serves (wire_fits of the seat's
# model list) neither window applies: the wire fits every request of that
# turn to the served window, so the history transform passes everything and
# the token transform only caps bundled results and bounds the history to one
# slot by what the wire would drop anyway (ContextFit.fit_seat_history).
# Owner 2026-12-05: "in the name of kv cache reuse we shd not compromise on
# conversation quality as well."
_SEAT_LIMITER_CLASSES = None

#: The name autogen's own counts are kept under in a counted_once block
#: (core.token_utils.count_once, TokenLimiter.get_logs).
#: transforms_util.count_text_tokens counts with its own model and its own
#: rule for special tokens, so its numbers never answer for ours.
_AUTOGEN_TEXT_COUNTER = 'autogen transforms_util.count_text_tokens'


def _seat_fits_wire(reader) -> bool:
    """The seat's turn is served only by the local llama-server
    (:func:`wire_fits` of ``reader()``).  No reader (a speaker-selection
    view) or an unreadable list: False, the configured window, said as a
    warning."""
    if reader is None:
        return False
    try:
        return wire_fits(reader())
    except Exception as e:
        logger.warning("[SEAT-WINDOW] model list unreadable, configured window "
                       "kept: %s", e)
        return False


def _seat_limiter_classes():
    """autogen's two limiters with the newest message kept (see above), and
    the all-local bound in place of their window (ContextFit.seat_window).

    Built on first use, not at module level, so importing this module does
    not import autogen (tests/unit/test_lazy_autogen_import.py).
    """
    global _SEAT_LIMITER_CLASSES
    if _SEAT_LIMITER_CLASSES is not None:
        return _SEAT_LIMITER_CLASSES
    from autogen.agentchat.contrib.capabilities import transforms

    def dropped_newest(messages, kept):
        # autogen pops only when the window's first message is a tool result,
        # and after the pop that message is still first -- or nothing is left.
        return (kept is not messages and bool(messages)
                and (not kept or kept[0].get('role') == 'tool'))

    def note(which, newest):
        logger.info(
            f"[NEWEST-KEPT] autogen {which} opened its window on a tool "
            f"result and would have dropped the newest message "
            f"(role={newest.get('role')}, name={newest.get('name')}); kept it")

    def same_message(kept_msg, original):
        # The history limiter keeps the caller's dicts; the token limiter
        # keeps deep copies whose content it may have cut from the tail
        # (autogen's cut keeps the head).  So: the same dict, or the same
        # speaker and call id with the kept content a head of the original.
        if kept_msg is original:
            return True
        if not isinstance(kept_msg, dict) or not isinstance(original, dict):
            return False
        if any(kept_msg.get(k) != original.get(k)
               for k in ('role', 'name', 'tool_call_id')):
            return False
        a, b = kept_msg.get('content'), original.get('content')
        if isinstance(a, str) and isinstance(b, str):
            return b.startswith(a[:200])
        return a == b

    def restore_protected(which, messages, kept, bound=None):
        # Put back every message of the ONE protected set
        # (protected_messages, which the wire trim never drops either) that
        # autogen's window left out.  Live 2026-09-27, REUSE probe
        # liveprobe_reuse_1: 99 of 113 ToolMessageHandler inputs held no
        # message from User -- the token limiter keeps the newest ~2500
        # tokens and the task turn is the oldest message -- so the user's
        # words reached 4 of 77 LLM calls.  Each goes back in its place
        # (before the first kept message that is newer), cut by ``bound``
        # like any other message.
        if kept is messages:
            return kept
        missing = [p for p in protected_messages(messages)
                   if not any(same_message(k, p) for k in kept)]
        if not missing:
            return kept
        kept = list(kept)

        def original_index(k):
            return next((i for i in range(len(messages) - 1, -1, -1)
                         if same_message(k, messages[i])), len(messages))

        for p in sorted(missing, key=lambda m: next(
                i for i, x in enumerate(messages) if x is m)):
            p_idx = next(i for i, x in enumerate(messages) if x is p)
            at = next((j for j, k in enumerate(kept)
                       if original_index(k) > p_idx), len(kept))
            kept.insert(at, bound(p) if bound else p)
            logger.info(
                f"[PROTECTED-KEPT] autogen {which} dropped a protected "
                f"message (role={p.get('role')}, name={p.get('name')}); "
                f"put it back at {at}")
        return kept

    class HistoryLimiter(transforms.MessageHistoryLimiter):
        #: Set by ContextFit.seat_window: a callable returning the turn's
        #: model list, or None (a speaker-selection view: the window).
        _config_list = None

        def apply_transform(self, messages):
            if _seat_fits_wire(self._config_list):
                # The wire fits this turn; the token transform bounds it.
                return messages
            kept = super().apply_transform(messages)
            newest = messages[-1] if messages else None
            if dropped_newest(messages, kept) and all(m is not newest for m in kept):
                # The window holds the caller's own dicts, and with room for
                # two or more messages the newest is the last one autogen put
                # in -- so the message it popped is exactly this one.
                kept.append(newest)
                note('MessageHistoryLimiter', newest)
            return restore_protected('MessageHistoryLimiter', messages, kept)

    class TokenLimiter(transforms.MessageTokenLimiter):
        #: Set by ContextFit.seat_window, as HistoryLimiter._config_list.
        _config_list = None
        #: Set by seat_window(turn_window=True): the task turn gets the
        #: served window's message room (_turn_room), see _widen_turns.
        #: False: the configured caps only, as autogen's.
        _turn_window = False

        def apply_transform(self, messages):
            if _seat_fits_wire(self._config_list):
                # The wire fits this turn: only the bundled results are
                # capped (T4, the split would undo any other cut) and the
                # history is bounded to one slot by what the wire would
                # drop anyway.  Each text is counted once (counted_once):
                # in this call, and across the calls of a turn, which
                # share the turn's counts (with_llm_context).
                from core.token_utils import counted_once
                with counted_once():
                    return ContextFit.fit_seat_history(
                        [self._bound_tool_responses(m) for m in messages],
                        _turn_slot())
            # autogen's per-message cut (_truncate_tokens below) is handed
            # the text alone, never the role.  The texts of user turns --
            # the only turns that keep their head (must_keep_head) -- are
            # noted here so the cut can tell them apart.  Review of
            # e1a1aa233: an assistant or tool message holding the separator
            # kept its head too (~6,000 tokens against 2,500).
            self._user_texts = {
                m['content'] for m in messages
                if isinstance(m, dict) and m.get('role') == 'user'
                and isinstance(m.get('content'), str)}
            self._room = self._turn_room()
            kept = super().apply_transform(messages)
            if dropped_newest(messages, kept):
                # autogen cuts the newest message first, with nothing yet
                # counted against the budget: to max_tokens_per_message, or to
                # max_tokens when that is smaller.  Give it the same cut.
                newest = self._bound_message(messages[-1])
                kept.append(newest)
                note('MessageTokenLimiter', newest)
            kept = restore_protected('MessageTokenLimiter', messages, kept,
                                     bound=self._bound_message)
            kept = self._widen_turns(messages, kept)
            return [self._bound_tool_responses(m) for m in kept]

        def get_logs(self, pre_transform_messages, post_transform_messages):
            # autogen's MessageTokenLimiter.get_logs (0.2.37): its line and
            # its flag, from its count (transforms_util.count_text_tokens) of
            # each message's 'content'.  Each text is counted once: the
            # messages this transform hands on hold the texts it was handed,
            # and autogen counted both lists whole, 83 ms of the chain's 303
            # per call at 526 messages (rv_d6b2 p3_cost).  A text is counted
            # once per turn too (count_once, under autogen's own name, so its
            # numbers never stand in for core.token_utils' and the line stays
            # autogen's); any other content once per call, known by the
            # object itself, which both lists hold for the length of it.
            from core.token_utils import count_once, counted_once
            util = transforms.transforms_util
            seen = {}

            def count(content):
                if isinstance(content, str):
                    return count_once(content, _AUTOGEN_TEXT_COUNTER,
                                      util.count_text_tokens)
                if id(content) not in seen:
                    seen[id(content)] = util.count_text_tokens(content)
                return seen[id(content)]

            with counted_once():
                pre = sum(count(m['content']) for m in pre_transform_messages
                          if 'content' in m)
                post = sum(count(m['content']) for m in post_transform_messages
                           if 'content' in m)
            if post < pre:
                return (f"Truncated {pre - post} tokens. "
                        f"Number of tokens reduced from {pre} to {post}", True)
            return "No tokens were truncated.", False

        def _turn_room(self):
            # The tokens one message of THIS turn's model may hold
            # (turn_message_room, the wire's message floor of the live
            # window; None for a hosted model), read per call: a session
            # keeps its agents across turns and models
            # (bind_agents_to_turn_model) and llama-server respawns on a tier
            # change.  The turn's model list is the seat's reader's
            # (seat_window's config_list: the registering module's
            # get_llm_config, the list every seat is bound to).  None, the
            # configured caps, when this limiter is not in turn-window mode,
            # has no reader, or the room cannot be read.
            if not self._turn_window or self._config_list is None:
                return None
            try:
                room = turn_message_room(self._config_list())
            except Exception as e:
                logger.warning(f"[TURN-WINDOW] message room unreadable, "
                               f"configured caps kept: {e}")
                return None
            return room if room and room > self._max_tokens_per_message else None

        def _widen_turns(self, messages, kept):
            # The task turn (_task_turn, one of the protected messages: the
            # newest turn from a person's seat) carries the first step and
            # the goal's or the person's words; it keeps up to the turn
            # window's room instead of the per-message cap.  Only that one:
            # autogen's loop above counted it at the configured cap, so the
            # history it keeps is unchanged, and the wire trim is still the
            # last bound.  Live 2026-11-21 (c461aaacc's measure): a CREATE
            # step carried the coding goal's prompt cut to its first 1,000
            # tokens, which ends inside workflow step 5, so steps 6-11 never
            # reached a step.
            if not self._room:
                return kept
            task = _task_turn(messages)
            if task is None or not isinstance(task.get('content'), str):
                return kept
            kept = list(kept)
            for j, k in enumerate(kept):
                if not same_message(k, task) or k.get('content') == task['content']:
                    continue
                wide = self._truncate_str_to_tokens(task['content'], self._room)
                if len(wide) > len(k.get('content') or ''):
                    kept[j] = {**k, 'content': wide}
            return kept

        def _truncate_tokens(self, text, n_tokens):
            # autogen keeps a message's first n tokens.  A REUSE dispatch
            # turn keeps its marker and the user's words whole instead and
            # loses only steps -- the rule the wire trim applies
            # (ContextFit.must_keep_head).  Review of f97b6bed8: words over
            # the 1,000-token per-message cap were cut here first, the
            # "follow these steps:" boundary with them.
            from core.constants import WIRE_TRIM_MARKER
            role = ('user' if text in getattr(self, '_user_texts', ())
                    else None)
            keep = ContextFit.must_keep_head(text, role)
            if not keep:
                return super()._truncate_tokens(text, n_tokens)
            util = transforms.transforms_util
            if util.count_text_tokens(text) <= n_tokens:
                return text
            room = (n_tokens - util.count_text_tokens(text[:keep])
                    - util.count_text_tokens(WIRE_TRIM_MARKER))
            rest = text[keep:]
            tail = ''
            if room > 0 and rest:
                tail = rest[-max(1, int(len(rest) * room
                                        / max(1, util.count_text_tokens(rest))
                                        * 0.9)):]
            return ContextFit.keep_head_cut(text, keep, len(tail), WIRE_TRIM_MARKER)

        def _bound_message(self, msg):
            # The per-message cut autogen gives every message it keeps (head
            # kept), for a message put back by restore_protected.  A copy:
            # the original is the group chat's own.
            msg = dict(msg)
            util = transforms.transforms_util
            if (util.is_content_right_type(msg.get('content'))
                    and util.should_transform_message(
                        msg, self._filter_dict, self._exclude_filter)):
                msg['content'] = self._truncate_str_to_tokens(
                    msg['content'],
                    min(self._max_tokens, self._max_tokens_per_message))
            return msg

        def _bound_tool_responses(self, msg):
            # autogen cuts a message's 'content' and never reads
            # 'tool_responses'. A bundled tool reply carries every call's
            # result there too, and ToolMessageHandler's split (#89) rebuilds
            # one tool message per call from that list, so each cut above was
            # undone before the request left. Live 2026-09-14 (#104),
            # Guardian Convergence action 9: two search_long_term_memory
            # results, 3,386,616 chars together, passed a 1000-token limit and
            # every call to the hosted model was a bare 400. The bundle is one
            # message, so its calls share that message's allowance, and only
            # when they do not fit (ContextFit.cap_texts). New dicts only:
            # the list may be the group chat's own.
            responses = msg.get('tool_responses') if isinstance(msg, dict) else None
            if not isinstance(responses, list) or not responses:
                return msg
            slots = [i for i, r in enumerate(responses)
                     if isinstance(r, dict) and isinstance(r.get('content'), str)]
            if not slots:
                return msg
            fitted = ContextFit.cap_texts(
                [responses[i]['content'] for i in slots],
                min(self._max_tokens, self._max_tokens_per_message))
            bounded, cut = list(responses), False
            for i, text in zip(slots, fitted):
                if text != responses[i]['content']:
                    bounded[i] = {**responses[i], 'content': text}
                    cut = True
            return {**msg, 'tool_responses': bounded} if cut else msg

    _SEAT_LIMITER_CLASSES = (HistoryLimiter, TokenLimiter)
    return _SEAT_LIMITER_CLASSES


def _apply_trim_to_request(httpx_module, request, body: dict) -> tuple:
    """Trim ``body`` if over budget and mutate ``request`` so the wire
    bytes match.  Returns ``(maybe_new_body, was_trimmed)``.

    We mutate in-place (``_content`` + ``stream`` + ``content-length``)
    rather than rebuilding the Request — rebuilding would lose auth /
    cookies / extensions state that the caller has already attached.
    The 2026-05-12 ``LocalProtocolError`` incident (mentioned in the
    ``_annotate_request`` docstring) was caused by mutating ONLY
    ``_content`` and leaving ``stream`` pointing at the old buffer; we
    update both here.
    """
    trimmed, n_dropped, n_truncated, est_before, est_after, budget = \
        ContextFit.trim_to_budget(body)
    # `trimmed is body` iff NOTHING changed — ContextFit.trim_to_budget returns the
    # original object untouched only when the body already fit AND already
    # carried max_tokens.  Gating on the drop/truncate counts alone threw
    # away the max_tokens pin on the under-budget path (small prompts — the
    # exact runaway case): measured live 21:23-21:53, 96 reuse bodies went
    # out pinned at 2048 while 87 same-source bodies went out unpinned.
    if n_dropped == 0 and n_truncated == 0 and trimmed is body:
        return body, False

    try:
        new_bytes = json.dumps(trimmed).encode('utf-8')
        request._content = new_bytes
        try:
            request.stream = httpx_module.ByteStream(new_bytes)
        except Exception:
            # Older httpx may not expose ByteStream at top level; fall back
            # to the stream module path.  Either path covers httpx >=0.20.
            from httpx._content import ByteStream as _BS  # type: ignore
            request.stream = _BS(new_bytes)
        try:
            request.headers['content-length'] = str(len(new_bytes))
        except Exception:
            pass
        if n_dropped or n_truncated:
            logger.warning(
                "[TRIM] trimmed %d msg(s) + %d char(s) — est tokens "
                "%d→%d, budget %d (n_ctx/%s slots, max_tokens=%s)",
                n_dropped, n_truncated, est_before, est_after, budget,
                os.environ.get('HEVOLVE_LLAMA_SLOTS', '1'),
                trimmed.get('max_tokens') or trimmed.get('max_completion_tokens'),
            )
        return trimmed, True
    except Exception as e:
        logger.warning("[TRIM] failed to apply trim, sending original: %s", e)
        return body, False


def _shape_body_for_log(body: dict) -> dict:
    """Apply the ``HEVOLVE_LLM_OUTBOUND_BODY`` policy."""
    mode = (os.environ.get('HEVOLVE_LLM_OUTBOUND_BODY', 'full')
            .lower())
    if mode == 'off':
        return {
            'model': body.get('model'),
            'n_messages': len(body.get('messages') or []),
            'n_tools': len(body.get('tools') or []),
        }
    if mode == 'trim':
        out = dict(body)
        msgs = out.get('messages') or []
        if len(msgs) > 4:
            out['messages'] = [
                msgs[0], msgs[1],
                {'role': 'collapsed',
                 'content': f'<{len(msgs) - 3} messages omitted>'},
                msgs[-1],
            ]
        return out
    return body  # 'full' (default)


def _ts() -> str:
    """ISO-ish timestamp with ms — matches frozen_debug column 0
    format so grep / log-correlation tools work without translation."""
    t = time.time()
    return (time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t))
            + f',{int((t % 1)*1000):03d}')


# Per-argument-string cap.  Long enough to carry a real tool call whole
# (the longest observed live was ~380 chars), short enough that one
# runaway blob cannot eat the file's size budget (PERF-2).
_RESP_ARG_CAP = 600

# Per-error-string cap.  Long enough for llama-server's whole overflow
# sentence (~130 chars) and a hosted provider's JSON error object, short
# enough that an HTML error page cannot eat the file's size budget (PERF-2).
_RESP_ERROR_CAP = 1200


def _buffered_text(response) -> Optional[str]:
    """A response body as text, only when httpx has ALREADY buffered it
    (``_content``), else None.  The one read rule for the error readers
    here: touching ``.content`` would raise on an unread response and drain
    the bytes the real caller is waiting for."""
    try:
        raw = getattr(response, '_content', None)
        if raw is None:
            return None
        return bytes(raw).decode('utf-8', 'replace').strip()
    except Exception:
        return None


def _response_error(response, status) -> Optional[str]:
    """What the server SAID on a non-2xx, from an ALREADY-BUFFERED body.

    ``None`` when there is nothing to report — a 2xx, or a body that was never
    buffered.  Absent stays visibly different from empty, for the reason
    :func:`_response_tool_calls` keeps that distinction.

    WHY THIS EXISTS (measured 2026-09-22, this box).  Across 1,184 records in
    ``llm_outbound.jsonl`` + its ``.old`` rotation, 60 carry
    ``response_status: 400`` and every one of them stores only the status code.
    The cause — ``request (6249 tokens) exceeds the available context size
    (4096 tokens)`` — existed only in ``logs/llama_server_8080.log``, so
    attributing those 400s to the tool schema was a CORRELATION between tool
    counts (23 passing vs 50-65 failing) rather than a quotation.  This file is
    the one place that sees every framework's response; recording the refusal
    here is what makes that inference unnecessary next time.

    Same read discipline as the tool-call extractor: only ``_content``, which
    httpx sets when a non-streaming ``send`` has already buffered the body.
    Touching ``.content`` would raise on an unread response and drain the bytes
    the real caller is waiting for.

    Prefers the provider's own ``error`` object (llama-server, OpenAI and Azure
    all use it) and falls back to the raw text, so a proxy's HTML 502 is still
    an answer rather than "unparseable, therefore nothing happened".
    """
    try:
        if isinstance(status, int) and 200 <= status < 300:
            return None
        text = _buffered_text(response)
        if not text:
            return None
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            err = data.get('error', data)
            text = (json.dumps(err, ensure_ascii=False, default=str)
                    if not isinstance(err, str) else err)
        if len(text) > _RESP_ERROR_CAP:
            text = text[:_RESP_ERROR_CAP] + '...[cut]'
        return text
    except Exception:
        # A logging hook may never fail an LLM call.
        return None


def _response_tool_calls(response) -> Optional[list]:
    """Tool-call names + RAW ``arguments`` strings from an ALREADY-BUFFERED
    response body.  ``None`` when there is nothing safely readable.

    Why the response and not just the request (#787).  The ``tool_calls``
    that appear in a later request body are autogen's re-serialisation of an
    earlier completion, so a ``{}`` there could equally mean the model
    generated ``{}`` or that the arguments were dropped in between.  Those
    have opposite fixes.  Recording the completion as it arrived is the only
    way to tell them apart, and this function is already on every LLM
    response, so it is the one place that can.

    Never consumes a stream.  Only ``_content`` is read — httpx sets it when
    a non-streaming ``send`` has already buffered the body, and leaves it
    absent for ``stream=True``.  Touching ``.content`` instead would raise on
    an unread response and, worse, drain the bytes the real caller is waiting
    for.  urllib's ``HTTPResponse`` has no ``_content`` at all, so that
    transport simply reports nothing rather than being read behind the
    caller's back.

    Returns ``[]`` for a readable completion that made no tool call — a
    distinct fact from ``None`` ("could not read"), and collapsing the two
    would turn an absent measurement into a false zero.
    """
    try:
        raw = getattr(response, '_content', None)
        if raw is None:
            return None
        data = json.loads(bytes(raw).decode('utf-8', 'replace'))
        if not isinstance(data, dict):
            return None
        out = []
        for choice in (data.get('choices') or []):
            if not isinstance(choice, dict):
                continue
            msg = choice.get('message') or choice.get('delta') or {}
            for tc in (msg.get('tool_calls') or []):
                fn = (tc or {}).get('function') or {}
                args = fn.get('arguments')
                args = args if isinstance(args, str) else json.dumps(
                    args, default=str)
                if len(args) > _RESP_ARG_CAP:
                    args = args[:_RESP_ARG_CAP] + '...[cut]'
                # `id` is the join key back to the same call's replays in later
                # request bodies.  Without it, "these arguments went missing"
                # is a name-level inference; with it, the two mechanisms
                # separate — same id with '{}' means the call object was
                # rebuilt, a different id means it is simply another call
                # instance whose generation was never captured.
                out.append({'id': tc.get('id'),
                            'name': fn.get('name'),
                            'arguments': args,
                            'finish_reason': choice.get('finish_reason')})
        return out
    except Exception:
        # A logging hook may never fail an LLM call, and an unparseable body
        # is itself a legitimate outcome (an HTML error page, a 500).
        return None


def _audit_llm_call(body, record: dict) -> None:
    """One audit-trail line per logged LLM call (owner 2026-11-20,
    security.audit_trail): which model, for which request, how it went, and
    the sha256 of the exact request body, which the trail's writer computes.
    The body itself stays in this log (rotated at its cap), never copied."""
    try:
        from security.audit_trail import record as audit
        model = body.get('model') if isinstance(body, dict) else None
        messages = body.get('messages') if isinstance(body, dict) else None
        tools = record.get('response_tool_calls')
        audit('llm_call', direction='out', model=model,
              request_id=record.get('request_id') or None, digest_of=body,
              source=record.get('source') or None,
              status=record.get('response_status'),
              latency_ms=record.get('latency_ms'),
              messages=len(messages) if isinstance(messages, list) else None,
              tool_calls=[t.get('name') if isinstance(t, dict) else t
                          for t in tools] if isinstance(tools, list) else None,
              error=record.get('response_error'))
    except Exception:
        logger.warning('an LLM call was not put on the audit trail', exc_info=True)


def log_outbound(body: dict, *,
                 response_status: Any = None,
                 latency_ms: Optional[float] = None,
                 source: Optional[str] = None,
                 response_tools: Optional[list] = None,
                 response_error: Optional[str] = None) -> None:
    """Public hook for non-httpx callers (dispatcher's raw
    ``requests.post`` draft path).  Writes one JSONL record; never
    raises.

    ``source`` overrides whatever ``set_source`` / ``source_context``
    set on the thread-local context; pass it when the caller wants to
    label the call explicitly (e.g. ``dispatcher.draft``).

    ``response_tools`` is ``_response_tool_calls``' output; the key is
    omitted entirely when it is ``None`` so "not readable" stays visibly
    different from "read it, no tool calls" (``[]``).

    ``response_error`` is ``_response_error``' output — what the server said
    when it refused.  Same omit-when-None rule, and never written on a 2xx, so
    grepping the field finds exactly the failures."""
    try:
        record = {
            'ts': _ts(),
            'request_id': _get_request_id(),
            'source': source if source is not None else _get_source(),
            'body': _shape_body_for_log(body),
            'response_status': response_status,
            'latency_ms': latency_ms,
        }
        if response_tools is not None:
            record['response_tool_calls'] = response_tools
        if response_error is not None:
            record['response_error'] = response_error
        _audit_llm_call(body, record)
        line = json.dumps(record, default=str, ensure_ascii=False) + '\n'
        with _file_lock:
            fh = _open_log_handle()
            fh.write(line)
            # PERF-2: bound WITHIN a long session too (handle is opened once and
            # reused, so a pre-open-only guard wouldn't help a multi-hour desktop
            # run).  tell() is the cheap in-stream position (no extra stat).  At
            # the cap, close so the NEXT call rotates + reopens — reusing the one
            # _rotate_if_oversized in _open_log_handle (no parallel rotation).
            try:
                if fh.tell() >= _max_outbound_log_bytes():
                    _close_handle()
            except OSError:
                pass
    except Exception as e:
        logger.debug("log_outbound failed: %s", e)


def _annotate_request(request, body):
    """Stamp ``X-HARTOS-Source`` + ``X-HARTOS-Request-ID`` headers on
    the outgoing request so a future proxy / log scrape can recover
    origin without our JSONL.  llama.cpp ignores unknown headers —
    confirmed by Explore audit.

    We do NOT mutate the request body.  Earlier this function injected
    a ``user`` field into the JSON body, but in httpx the body lives
    in ``request.stream`` (an iterator) in addition to
    ``request._content`` (a buffer).  Rewriting only ``_content`` left
    ``stream`` pointing at the old bytes, the Content-Length stopped
    matching, and httpx raised ``LocalProtocolError`` on send.  Live
    evidence 2026-05-12 16:48: 96/98 outbound chat-completion calls
    failed this way until the body-rewrite was removed.  The
    request_id + source still flow through (a) the headers stamped
    below, and (b) the JSONL record written by ``log_outbound`` — so
    traceability is preserved with zero risk to the wire request.
    Header stamping is wrapped in try/except so a future httpx that
    makes ``request.headers`` read-only at send-time degrades to
    log-only instead of breaking the call."""
    rid = _get_request_id()
    src = _get_source()
    try:
        if rid:
            request.headers['X-HARTOS-Request-ID'] = rid
        if src:
            request.headers['X-HARTOS-Source'] = src
        # The lane and the model, so a gateway in front of the provider can
        # cap requests per lane and per model without parsing bodies (owner
        # policy 2026-10-12: revenue never throttled, Claude capped per day).
        request.headers['X-HARTOS-Lane'] = current_lane()
        model = body.get('model') if isinstance(body, dict) else None
        if model:
            request.headers['X-HARTOS-Model'] = str(model)
            # The family ('claude' or 'other') by the ONE rule the dollar
            # meter prices with, so Kong's Claude fuse matches a header value
            # instead of keeping its own list of model names.
            from core.autogen_config import model_family
            request.headers['X-HARTOS-Model-Family'] = model_family(model)
    except Exception as e:
        logger.debug("[outbound] header-stamp failed: %s", e)


# ─── Foreground preemption of autonomous-background LLM calls ─────────
# Every :8082 chat-completion already carries its caller identity in the
# X-HARTOS-Request-ID header (stamped by _annotate_request).  Autonomous daemon
# goal dispatches use request_id 'daemon_<goal_id>' (dispatch.py:_daemon_request
# _id); genuine user turns do not.  We reuse the CANONICAL discriminator
# (dispatch.is_genuine_user_request) so a daemon call (a) yields the local model
# to a live user turn before contending and (b) runs on the closable background
# client so it can be aborted mid-flight when the user hits enter.  The user's
# own turn is never reclassified, never delayed, never cancelled.


def _bg_yield_wait_s() -> float:
    """Max seconds a background LLM call waits for a live user turn to finish
    before proceeding (it can still be aborted mid-flight afterwards).  Tunable
    via ``HEVOLVE_BG_YIELD_WAIT_S``; default 20s — covers a typical chat turn,
    short enough that background work isn't starved if a session stays open."""
    try:
        return max(0.0, float(os.environ.get('HEVOLVE_BG_YIELD_WAIT_S', '20')))
    except Exception:
        return 20.0


def _is_background_call(request) -> bool:
    """True iff this llama call is autonomous background daemon work (request_id
    ``daemon_*`` — or, per the accepted contract, ABSENT) rather than a genuine
    user turn.

    Reads request_id from the ``X-HARTOS-Request-ID`` header stamped by
    ``_annotate_request`` (so it travels with the request across the autogen
    worker-thread boundary), with a thread-local fallback, then DELEGATES the
    decision ENTIRELY to the one canonical ``dispatch.is_genuine_user_request``
    — the SAME rule the inbound foreground gate (``_chat_request_is_genuine``)
    applies, so the two can never diverge.  No bespoke, per-caller "is user"
    logic here.

    Empty / missing rid → ``is_genuine_user_request`` returns False → background
    (abortable).  A real /chat always carries an id (the frontend sends one; the
    adapter defaults a timestamp), so an UNtagged llama call is daemon work whose
    ``daemon_`` tag was lost crossing into the autogen worker thread.  The prior
    bespoke ``if not rid: return False`` here classified those as FOREGROUND,
    which is exactly what left the daemon's empty-rid 4B calls on the
    non-closable client so a user's "hi" could never preempt them (#162); it also
    silently contradicted ``is_genuine_user_request``'s empty→background rule."""
    try:
        rid = None
        try:
            rid = request.headers.get('X-HARTOS-Request-ID')
        except Exception:
            rid = None
        if not rid:
            rid = _get_request_id()
        from integrations.agent_engine.dispatch import is_genuine_user_request
        return not is_genuine_user_request(rid)
    except Exception:
        return False


def _select_send_client(self, request):
    """Choose which httpx client executes this send.

    Autonomous daemon calls get the CLOSABLE background client so the scheduler's
    preempt (``close_bg_llm_http_client``) can abort them; everything else gets
    the caller's own client, unchanged.  The yield / priority / preempt is now
    owned by ``core.llama_scheduler`` (acquired in ``_patched_send``) — the SAME
    queue the requests/pooled_post path uses — NOT here; this only picks the
    abortable transport for a daemon call.  Fully fenced — any failure falls back
    to the original client, so the foreground path can never break."""
    try:
        if not _is_background_call(request):
            return self
        from core.http_pool import get_bg_llm_http_client
        return get_bg_llm_http_client() or self
    except Exception:
        return self


# ─── A local model still loading (#291E) ──────────────────────────────
# llama-server answers HTTP 503 {"error": {"message": "Loading model", ...}}
# while its weights load (server.log 14 Dec 2026: 24 s).  A call to the
# node's own model (_is_target_request) that meets it is sent again until the
# model serves, for at most core.constants.LLM_LOAD_WAIT_S or the call's own
# read timeout: the server tries the person's words again itself instead of
# handing them a failure (owner ruling 2026-12-02).  Two transports call the
# wait, both through this module at call time: the httpx hook below and
# core.http_pool.pooled_post.

#: The first pause between sends while the model loads, its growth per send
#: and the most it grows to: the steps llamacpp_manager._wait_for_health
#: polls a loading server with (integrations/service_tools/llamacpp_manager
#: .py _HEALTH_POLL_INTERVAL, _HEALTH_POLL_MAX_INTERVAL), which core cannot
#: import.
_LOAD_WAIT_FIRST_S = 0.5
_LOAD_WAIT_GROWTH = 1.5
_LOAD_WAIT_MAX_S = 2.0


def says_loading(text) -> bool:
    """Does ``text`` say the model is still loading?  True when it holds any
    of core.constants.LLM_TRANSIENT_LOADING_MARKERS, case ignored.  No I/O.

    The ONE such check (#291E W1a): the wait below (is_loading_answer),
    core.agent_tools.user_facing_error and hart_intelligence_entry's mapping
    of an error body all ask it."""
    from core.constants import LLM_TRANSIENT_LOADING_MARKERS
    low = str(text or '').lower()
    return any(m in low for m in LLM_TRANSIENT_LOADING_MARKERS)


def is_loading_answer(status, text) -> bool:
    """Is a reply with HTTP ``status`` and words ``text`` a model still
    loading (a 503 that says_loading)?"""
    return status == 503 and says_loading(text)


def load_wait_deadline(read_timeout=None) -> float:
    """When a call that meets a loading model stops waiting, on
    ``time.monotonic()``: now plus core.constants.LLM_LOAD_WAIT_S, or plus
    the call's own ``read_timeout`` when that is shorter (#291E W1d).  No
    read timeout leaves LLM_LOAD_WAIT_S."""
    from core.constants import LLM_LOAD_WAIT_S
    bound = float(LLM_LOAD_WAIT_S)
    if read_timeout is not None:
        try:
            bound = min(bound, float(read_timeout))
        except (TypeError, ValueError):
            logger.debug("read timeout %r is not a number; a load is waited "
                         "on for %.0f s", read_timeout, bound)
    return time.monotonic() + bound


def wait_while_loading(send_once, read_text, deadline, sleep=time.sleep):
    """``send_once()``'s reply, sent again while it says the model is still
    loading (#291E W1b).

    ``send_once()`` makes ONE send and returns its response (httpx and
    requests responses both carry ``status_code`` and ``close()``); each
    send takes its own scheduler slot there, so no slot is held while this
    sleeps.  ``read_text(resp)`` gives a reply's words and is called only on
    a 503, so no 2xx body or stream is read here.  Between sends it sleeps
    0.5 s growing to 2 s, never past ``deadline`` (``time.monotonic()``),
    and closes the loading reply that another send replaces.

    Returns the first reply that is not a loading answer, or the last
    loading answer once the deadline has passed; the caller decides what
    that becomes (the hook answers in its place, _no_completion_answer;
    pooled_post returns it as it came).  Nothing is caught: TurnCancelled
    from ``send_once``'s slot ends the wait at once.

    No shared state: the wait holds only the calling thread."""
    delay, sends, started = _LOAD_WAIT_FIRST_S, 0, time.monotonic()
    while True:
        resp = send_once()
        sends += 1
        status = getattr(resp, 'status_code', None)
        if status != 503 or not is_loading_answer(status, read_text(resp)):
            if sends > 1:
                logger.info("[outbound] the model served after %d sends in %.1f s "
                            "of loading", sends, time.monotonic() - started)
            return resp
        left = deadline - time.monotonic()
        if left <= 0:
            logger.warning("[outbound] the model was still loading after %d sends "
                           "in %.1f s; the wait ends", sends, time.monotonic() - started)
            return resp
        if sends == 1:
            logger.info("[outbound] the model is still loading; sending again for "
                        "up to %.0f s", left)
        resp.close()
        sleep(min(delay, left))
        delay = min(delay * _LOAD_WAIT_GROWTH, _LOAD_WAIT_MAX_S)


def _loading_text(response) -> str:
    """The words of a 503 from the node's own model, for wait_while_loading
    (the httpx hook's ``read_text``).  A streamed reply is read first:
    _response_error reads only a buffered body, and a 503 is the error,
    never the stream the caller is waiting for."""
    response.read()
    return _response_error(response, getattr(response, 'status_code', None)) or ''


def _install_sync_patch(httpx_module) -> None:
    _orig_send = httpx_module.Client.send

    def _patched_send(self, request, **kwargs):
        if not _is_target_request(request.url, request.method):
            # A HOSTED provider's chat/completions call still feeds the
            # provider breaker (#106b b); every other request is an unchanged
            # passthrough.
            if _is_chat_completions_post(request):
                return _send_and_feed(httpx_module, _orig_send, self, request, kwargs)
            return _orig_send(self, request, **kwargs)
        try:
            body_bytes = bytes(request.content or b'')
            body = json.loads(body_bytes.decode('utf-8')) if body_bytes else None
        except Exception:
            body = None
        if isinstance(body, dict):
            # Trim BEFORE annotating headers so content-length matches.
            body, _ = _apply_trim_to_request(httpx_module, request, body)
            _annotate_request(request, body)

        def _send_once():
            # ONE send.  Its client and its slot are chosen afresh for each
            # send while a model loads (#291E): the slot is single-use, and a
            # daemon's background client is closed on every foreground edge.
            # Route autonomous-daemon calls through the closable background
            # client (after yielding to any live user turn); user turns stay
            # on `self`.  _annotate_request ran above, so the
            # X-HARTOS-Request-ID header the discriminator reads is set.
            send_client = _select_send_client(self, request)
            # Admit through the slot-aware priority scheduler — the SAME queue
            # the requests/pooled_post path uses — so this httpx
            # (autogen/langchain/openai) call is slot-aware: a user turn
            # arriving to a full server preempts an in-flight daemon; a daemon
            # yields for a slot.  Fail-open to a no-op context if the
            # scheduler is unavailable, so the send can never be blocked on a
            # scheduler import error.
            try:
                from core.http_pool import close_bg_llm_http_client
                from core.llama_scheduler import get_scheduler
                _kind = 'daemon' if _is_background_call(request) else 'user'
                _slot_cm = get_scheduler().slot(_get_request_id(), _kind,
                                                cancel_fn=close_bg_llm_http_client,
                                                timeout=120.0)
            except Exception:
                _slot_cm = contextlib.nullcontext()
            start = time.time()
            try:
                with _slot_cm:
                    response = _orig_send(send_client, request, **kwargs)
                # Local llama-server is a provider too (host 127.0.0.1); feed
                # the breaker the real status (#106b b) before logging.
                _status = getattr(response, 'status_code', None)
                _feed_provider_breaker(request.url, _status, response)
                _note_finish_reason(response)
                _meter_response(body, response, _status)
                elapsed = (time.time() - start) * 1000
                log_outbound(body or {},
                             response_status=_status,
                             latency_ms=round(elapsed, 1),
                             response_tools=_response_tool_calls(response),
                             response_error=_response_error(response, _status))
                return response
            except Exception as e:
                elapsed = (time.time() - start) * 1000
                log_outbound(body or {}, source=(_get_source() or 'httpx-exc'),
                             response_status=type(e).__name__,
                             latency_ms=round(elapsed, 1))
                raise

        # A model still loading is sent again until it serves (#291E W1), at
        # most LLM_LOAD_WAIT_S or this call's read timeout; then the turn gets
        # HARTOS's own answer that no completion came (W1c).
        _timeout = (getattr(request, 'extensions', None) or {}).get('timeout')
        _waited_from = time.monotonic()
        response = wait_while_loading(
            _send_once, _loading_text, load_wait_deadline(
                _timeout.get('read') if isinstance(_timeout, dict) else None))
        _status = getattr(response, 'status_code', None)
        if _status == 503 and is_loading_answer(_status, _loading_text(response)):
            answer = _no_completion_answer(
                httpx_module, request, response, _status,
                still_loading_s=time.monotonic() - _waited_from)
            if answer is not None:
                response.close()
                return answer
        return response

    httpx_module.Client.send = _patched_send


def _install_async_patch(httpx_module) -> None:
    """Async path — openai's AsyncOpenAI / langchain's async invokes
    go through ``AsyncClient.send``.  Mirrors the sync patch."""
    if not hasattr(httpx_module, 'AsyncClient'):
        return
    _orig = httpx_module.AsyncClient.send

    async def _patched(self, request, **kwargs):
        if not _is_target_request(request.url, request.method):
            # Hosted chat/completions: lane and model headers, the day cap,
            # the provider breaker (#106b b), the dollar meter and the
            # no-completion answer, as in _send_and_feed.
            if _is_chat_completions_post(request):
                _gateway = _is_configured_endpoint(request.url)
                _hbody = _hosted_body(request) if _gateway else None
                _native = None
                if _gateway:
                    _annotate_request(request, _hbody)
                    _refusal = _day_cap_refusal(httpx_module, request, _hbody)
                    if _refusal is not None:
                        return _refusal
                    _native = _claude_native_request(httpx_module, request, _hbody)
                if _native is not None:
                    _resp = await _asend_claude_native(httpx_module, _orig, self, request,
                                                       _native, kwargs)
                else:
                    _resp = await _orig(self, request, **kwargs)
                _hstatus = getattr(_resp, 'status_code', None)
                _feed_provider_breaker(request.url, _hstatus, _resp)
                _note_finish_reason(_resp)
                if _gateway:
                    _meter_response(_hbody, _resp, _hstatus)
                    _answer = _no_completion_answer(httpx_module, request, _resp, _hstatus)
                    if _answer is not None:
                        return _answer
                return _resp
            return await _orig(self, request, **kwargs)
        try:
            body_bytes = bytes(request.content or b'')
            body = json.loads(body_bytes.decode('utf-8')) if body_bytes else None
        except Exception:
            body = None
        if isinstance(body, dict):
            # Trim BEFORE annotating headers so content-length matches.
            body, _ = _apply_trim_to_request(httpx_module, request, body)
            _annotate_request(request, body)
        start = time.time()
        try:
            response = await _orig(self, request, **kwargs)
            _status = getattr(response, 'status_code', None)
            _feed_provider_breaker(request.url, _status, response)
            _note_finish_reason(response)
            _meter_response(body, response, _status)
            elapsed = (time.time() - start) * 1000
            log_outbound(body or {},
                         response_status=_status,
                         latency_ms=round(elapsed, 1),
                         response_tools=_response_tool_calls(response),
                         response_error=_response_error(response, _status))
            return response
        except Exception as e:
            elapsed = (time.time() - start) * 1000
            log_outbound(body or {}, source=(_get_source() or 'httpx-async-exc'),
                         response_status=type(e).__name__,
                         latency_ms=round(elapsed, 1))
            raise

    httpx_module.AsyncClient.send = _patched


def _install_urllib_patch(urllib_request_module) -> None:
    """Patch ``urllib.request.urlopen`` — the THIRD transport that reaches
    llama-server, and the one that was escaping the gate entirely.

    Why this exists (measured live 2026-08-11): hevolveai's distillation engine
    calls llama-server from
    ``hevolveai/embodied_ai/models/qwen_llamacpp_wrapper.py:301`` via
    ``urllib.request.urlopen``.  That is neither httpx nor requests, so its
    traffic was BOTH invisible to ``llm_outbound.jsonl`` and unscheduled:
    1,166 records carried only ``autogen.create`` / ``dispatcher.draft`` /
    ``autogen.gather`` while 191 synthetic distillation queries had been
    generated and served.  Unscheduled calls consume real llama-server slots
    OUTSIDE ``core.llama_scheduler``'s accounting, so "in-flight <= --parallel"
    was unenforceable no matter how correct the scheduler itself is
    (``/props`` reported ``total_slots = 2``).

    The interception CRITERION is shared, not duplicated: ``_is_target_request``
    is duck-typed on ``.port``/``.path`` and ``urllib.parse.urlsplit`` satisfies
    both, so there is exactly ONE notion of "is this an LLM call".
    Classification likewise reuses ``_is_background_call`` — it already falls
    back to the request-id contextvar when the object has no ``.headers``, so no
    per-transport "is user" rule is introduced.

    Two deliberate scope limits, both pinned in
    ``tests/unit/test_urllib_outbound_gating.py``:

    * **No left-trim.**  ``_apply_trim_to_request`` drives httpx internals and
      is not reusable for a urllib ``Request``.
    * **No cancel_fn.**  ``close_bg_llm_http_client`` closes the httpx
      background client; handing it to a urllib admission would preempt an
      UNRELATED call while leaving this socket running.  urllib daemon calls are
      therefore slot-bounded and yielding, but not mid-flight cancellable.
    """
    _orig_urlopen = urllib_request_module.urlopen

    def _patched_urlopen(url, data=None, *args, **kwargs):
        # Resolve target-ness defensively: ``url`` is either a str or a
        # Request, and ANY failure here must fall through to the untouched
        # call — a logging hook may never break an LLM request.
        try:
            from urllib.parse import urlsplit
            _is_req = hasattr(url, 'full_url')
            full_url = url.full_url if _is_req else url
            payload = url.data if _is_req else data
            try:
                method = url.get_method() if _is_req else None
            except Exception:
                method = None
            if not method:
                method = 'POST' if payload is not None else 'GET'
            target = _is_target_request(urlsplit(str(full_url)), method)
        except Exception:
            target = False
        if not target:
            return _orig_urlopen(url, data, *args, **kwargs)

        body = None
        try:
            if payload:
                body = json.loads(bytes(payload).decode('utf-8'))
        except Exception:
            body = None
        # Stamp X-HARTOS-* before classifying, mirroring the httpx path's order
        # so the discriminator reads the same header there and here.  A urllib
        # Request.headers is a plain dict, the same mutation _annotate_request
        # performs on an httpx request.
        if _is_req:
            _annotate_request(url, body)
        try:
            from core.llama_scheduler import get_scheduler
            _kind = 'daemon' if _is_background_call(url) else 'user'
            _slot_cm = get_scheduler().slot(_get_request_id(), _kind,
                                            cancel_fn=None, timeout=120.0)
        except Exception:
            _slot_cm = contextlib.nullcontext()
        start = time.time()
        try:
            with _slot_cm:
                response = _orig_urlopen(url, data, *args, **kwargs)
            elapsed = (time.time() - start) * 1000
            # Same extractor as the httpx sites — one notion of "what did the
            # response say", not a per-transport reimplementation.  A urllib
            # HTTPResponse carries no buffered `_content`, so it reports None
            # and the key is omitted; the alternative (read it here) would
            # drain the body the caller has not read yet.
            _status = getattr(response, 'status', None)
            log_outbound(body or {},
                         source=(_get_source() or 'urllib'),
                         response_status=_status,
                         latency_ms=round(elapsed, 1),
                         response_tools=_response_tool_calls(response),
                         response_error=_response_error(response, _status))
            return response
        except Exception as e:
            elapsed = (time.time() - start) * 1000
            log_outbound(body or {}, source=(_get_source() or 'urllib-exc'),
                         response_status=type(e).__name__,
                         latency_ms=round(elapsed, 1))
            raise

    urllib_request_module.urlopen = _patched_urlopen


def install() -> bool:
    """Idempotently install the httpx Client + AsyncClient + urllib patches.
    Returns True on first install, False otherwise.

    Kill switch: set ``HEVOLVE_LLM_OUTBOUND_DISABLE=1`` (or any
    non-empty / non-'0' value) to skip installation entirely.
    Added 2026-05-12 after the body-rewrite regression that broke
    96/98 autogen calls — a deployed bundle should always have an
    env-var rollback, not require a rebuild to mitigate a bad patch.
    """
    global _installed
    _disable = os.environ.get('HEVOLVE_LLM_OUTBOUND_DISABLE', '0').strip().lower()
    if _disable and _disable != '0' and _disable != 'false':
        logger.info(
            "[outbound-hook] disabled via HEVOLVE_LLM_OUTBOUND_DISABLE=%r",
            _disable)
        return False
    with _install_lock:
        if _installed:
            return False
        try:
            import httpx
        except ImportError:
            # NOT a bail-out any more.  urllib is stdlib and is the transport
            # hevolveai's distillation engine uses, so a missing httpx must
            # never leave the gate fully open (it previously returned False and
            # patched nothing at all).
            httpx = None
            logger.debug("httpx not importable — patching urllib only")
        patched = []
        try:
            if httpx is not None:
                _install_sync_patch(httpx)
                _install_async_patch(httpx)
                patched.append('httpx (sync+async)')
            import urllib.request as _urllib_request
            _install_urllib_patch(_urllib_request)
            patched.append('urllib.request')
        except Exception as e:
            logger.warning("[outbound-hook] install failed: %s", e)
            return False
        _installed = True
        logger.info(
            "[outbound-hook] %s patched — every POST to ports %s path %s is "
            "logged to %s and admitted through the llama slot scheduler",
            ' + '.join(patched),
            sorted(_target_ports()), _TARGET_PATH, _get_log_path(),
        )
        return True


def is_installed() -> bool:
    return _installed
