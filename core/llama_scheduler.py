"""Slot-aware priority admission controller for the single local llama-server.

THE PROBLEM (#162): the local llama-server serves only ``n_slots`` concurrent
requests (the ``--parallel`` value — 2 on the reference box).  A user "hi" and
the autonomous daemon both POST chat-completions to it, on multiple transports
(httpx via autogen/openai, raw ``requests`` via the draft/casual ``pooled_post``
path).  The server has NO notion of priority — it serves FIFO across its slots —
so a user turn arriving while both slots are busy just queues behind daemon work
and times out.  The old foreground-preempt fixed only the httpx path and only as
a blunt "abort ALL background calls" edge; it was neither slot-aware nor a real
queue.

THE CONTRACT this enforces, for EVERY llama call regardless of transport:

  * VISIBLE in-flight registry — each granted request is recorded with its
    ``request_id`` + ``kind`` ('user' | 'daemon'); ``inflight()`` lets any new
    arrival see exactly what holds the slots.
  * SLOT-AWARE — at most ``n_slots`` requests are in flight at once (the real
    server concurrency; settable via ``set_slots`` / ``HEVOLVE_LLAMA_SLOTS``).
  * PRIORITY BLOCKING QUEUE — a 'user' request outranks every 'daemon' request;
    callers BLOCK in ``acquire`` until a slot is granted (or timeout).
  * PREEMPTION — a 'user' arriving to a full server whose slots include a
    'daemon' CANCELS that daemon's in-flight call (its registered ``cancel_fn``
    — the closable bg httpx client / requests session) and takes the freed slot
    IMMEDIATELY, ahead of anything queued (highest precedence).  Another 'user'
    is never preempted; users are FIFO among themselves ("unless another user's
    request overrides it" → the earlier user already holds it).
  * FAIL-OPEN — any internal error degrades to "granted immediately"; a bug
    here can never deadlock the chat hot path.
  * A MOVE OF THE SERVER HOLDS THE QUEUE (#322) — the chat model's restart into
    another mode stops the server, so ``close_if_idle`` closes the queue in the
    same lock as its look at the gap, and ``reopen`` opens it once the new
    server serves; a call arriving meanwhile waits for its slot as on a full
    server (its own timeout and cancel unchanged).

Scope: this owns SLOT admission + preemption only.  Re-dispatching a PREEMPTED
daemon GOAL (retry it later, no backoff) is the daemon loop's job
(agent_daemon) — the scheduler just aborts the in-flight call and frees the
slot.  Token-keyed (not rid-keyed) so colliding/empty rids never alias a slot.
"""
from __future__ import annotations

import contextlib
import heapq
import itertools
import logging
import os
import threading

logger = logging.getLogger(__name__)

_PRI = {'user': 0, 'daemon': 1}


class TurnCancelled(RuntimeError):
    """Raised at admission for a request id whose turn was cancelled
    (bind_cancel).  Deliberately NOT swallowed by the fail-open paths: the
    turn's caller stopped waiting, so its next LLM call must not run."""
_DEFAULT_SLOTS = 2


def _resolve_slots(n) -> int:
    if n:
        try:
            return max(1, int(n))
        except Exception:
            pass
    try:
        env = os.environ.get('HEVOLVE_LLAMA_SLOTS')
        if env:
            return max(1, int(env))
    except Exception:
        pass
    return _DEFAULT_SLOTS


def _read_config_slots():
    """Explicit slot count from ~/.nunba/llama_config.json — the SAME file the
    port is saved in (server_port).  Honoured first so if the server launcher
    starts recording its --parallel there (n_parallel/server_slots/total_slots),
    the scheduler picks it up with zero further wiring.  None if absent."""
    try:
        import json
        path = os.path.join(os.path.expanduser('~'), '.nunba', 'llama_config.json')
        if os.path.isfile(path):
            with open(path) as f:
                cfg = json.load(f)
            for key in ('n_parallel', 'server_slots', 'total_slots', 'parallel'):
                val = cfg.get(key)
                if val:
                    return max(1, int(val))
    except Exception:
        pass
    return None


def _read_server_slots():
    """The llama-server's authoritative slot count: GET /props -> total_slots —
    i.e. exactly the ``--parallel`` it was started with.  Works no matter WHO
    launched it (Nunba bundle, trueflow, manual).  None on any failure."""
    try:
        import requests
        from core.port_registry import get_local_llm_url
        base = get_local_llm_url().rstrip('/')
        if base.endswith('/v1'):
            base = base[:-3]
        resp = requests.get(base + '/props', timeout=2.0)
        if resp.status_code == 200:
            n = resp.json().get('total_slots')
            if n:
                return max(1, int(n))
    except Exception:
        pass
    return None


class _Req:
    """One admission request.  Token-keyed by ``seq`` (unique) so two daemon
    calls with the same (often empty) rid never collide on a slot."""
    __slots__ = ('rid', 'kind', 'pri', 'seq', 'cancel_fn',
                 'admitted', 'canceled', 'event')

    def __init__(self, rid, kind, seq, cancel_fn):
        self.rid = rid or ''
        self.kind = 'user' if kind == 'user' else 'daemon'
        self.pri = _PRI[self.kind]
        self.seq = seq
        self.cancel_fn = cancel_fn
        self.admitted = False
        self.canceled = False
        self.event = threading.Event()

    # heapq tiebreak when (pri, seq) compares equal is impossible (seq unique),
    # but define ordering defensively so a heap of _Req never raises.
    def __lt__(self, other):
        return self.seq < other.seq


class LlamaScheduler:
    def __init__(self, n_slots=None):
        self._n = _resolve_slots(n_slots)
        self._lock = threading.Lock()
        self._inflight: dict = {}     # seq -> _Req  (the VISIBLE registry)
        self._wait: list = []         # heap of (pri, seq, _Req)
        self._seq = itertools.count(1)
        self._cancel_events: dict = {}  # rid -> threading.Event (bind_cancel)
        self._closed = False          # a move of the server holds new calls (#322)
        self._closed_by = None        # the thread of the move that closed it (rv_806b F1)

    # ── introspection / visibility ──────────────────────────────────────────
    @property
    def n_slots(self) -> int:
        return self._n

    def set_slots(self, n) -> None:
        """Update the concurrency cap to the real server ``--parallel`` value.
        Promotes waiters if the cap grew."""
        with self._lock:
            self._n = _resolve_slots(n)
            self._promote_locked()

    def refresh_slots(self) -> None:
        """Resolve n_slots from the recorded config (~/.nunba/llama_config.json)
        else the live server ``/props`` total_slots, keeping the current value on
        any failure.  Safe to run in a background thread (set_slots is locked)."""
        n = _read_config_slots() or _read_server_slots()
        if n:
            self.set_slots(n)
            logger.info("llama_scheduler: n_slots auto-detected = %d", n)

    # ── per-turn cancel (review of a4ea04651) ──────────────────────────────
    # A turn binds a threading.Event to its request id; once it is set, every
    # later admission of that id raises TurnCancelled, and a call of that id
    # queued for a slot wakes at once.  Only that turn is affected: the
    # preempt above closes the SHARED background client and stops everyone.
    def bind_cancel(self, rid, event) -> None:
        if rid and event is not None:
            with self._lock:
                self._cancel_events[rid] = event

    def unbind_cancel(self, rid) -> None:
        with self._lock:
            self._cancel_events.pop(rid, None)

    def _is_cancelled(self, rid) -> bool:
        ev = self._cancel_events.get(rid) if rid else None
        return bool(ev is not None and ev.is_set())

    def inflight(self):
        """List of ``(rid, kind)`` currently holding a slot — what any new
        arrival can see in flight (the steward's 'a request shall identify
        itself as daemon or user' requirement)."""
        with self._lock:
            return [(r.rid, r.kind) for r in self._inflight.values()]

    def stats(self) -> dict:
        with self._lock:
            kinds = [r.kind for r in self._inflight.values()]
            return {
                'n_slots': self._n,
                'in_flight': len(self._inflight),
                'in_flight_kinds': kinds,
                'waiting': len(self._wait),
                'waiting_kinds': [r.kind for (_, _, r) in self._wait
                                  if not r.canceled],
            }

    # ── a move of the server (#322) ─────────────────────────────────────────
    # Live 19 Dec 02:04:54 IST: the chat model's step down for the face read
    # stats() (nothing in flight) and began its restart; 67 ms later the turn's
    # next call was admitted, and the stop cut it (ReadError 10054): the person
    # got "I hit an internal snag finishing that." after the real reply.  A look
    # is not a hold: the look and the closing are one step, under the lock.
    # The hold is the move's, as an RLock is its owner's (vram_manager's
    # _alloc_lock): the start of the moved server calls it on the move's own
    # thread (Nunba's "Quick benchmark", through the outbound hook's slot), and
    # held with the rest it waited 120 s in the queue its own move had closed
    # (review rv_806b F1).  Keyed on the thread, never the request id: the step
    # down runs on the person's turn, and that turn's calls are the ones held.
    def close_if_idle(self) -> bool:
        """Close the queue when nothing is in flight and nothing waits; True
        when this call closed it.  Until ``reopen``, no call is admitted but
        the closing thread's own."""
        with self._lock:
            if self._closed or self._inflight or self._wait:
                return False
            self._closed = True
            self._closed_by = threading.get_ident()
            return True

    def reopen(self) -> None:
        """Open the queue a move closed; the calls that waited go first."""
        with self._lock:
            self._closed = False
            self._closed_by = None
            self._promote_locked()

    # ── core admission ──────────────────────────────────────────────────────
    def acquire(self, rid, kind='daemon', cancel_fn=None, timeout=None):
        """Block until a slot is granted.  Returns an opaque token (pass to
        ``release``) on grant, or ``None`` on timeout.  A 'user' preempts an
        in-flight 'daemon' if the server is otherwise full."""
        try:
            req = _Req(rid, kind, next(self._seq), cancel_fn)
        except Exception:
            return None  # fail-open: caller proceeds unscheduled

        victim = None
        try:
            with self._lock:
                if self._closed and threading.get_ident() != self._closed_by:
                    pass        # a move holds new calls: wait below (#322)
                elif len(self._inflight) < self._n:
                    self._admit_locked(req)
                elif req.kind == 'user':
                    victim = self._pick_daemon_locked()
                    if victim is not None:
                        self._evict_locked(victim)   # free the daemon's slot
                        self._admit_locked(req)       # user takes it NOW
                if not req.admitted:
                    heapq.heappush(self._wait, (req.pri, req.seq, req))
            # cancel the preempted daemon OUTSIDE the lock (close() may block on
            # a socket).  Its own release() later is a no-op (already evicted).
            if victim is not None:
                if victim.cancel_fn:
                    try:
                        victim.cancel_fn()
                    except Exception:
                        pass
                # Record the preempt so the daemon (dispatch.is_transient_deferral)
                # re-queues the canceled goal instead of counting it as a failure.
                try:
                    from core.foreground import note_preempt
                    note_preempt()
                except Exception:
                    pass
                logger.info("llama_scheduler: user %s preempted daemon %s",
                            req.rid or '<empty>', victim.rid or '<empty>')
            if req.admitted:
                return req
            cancel_ev = self._cancel_events.get(rid) if rid else None
            if cancel_ev is None:
                granted = req.event.wait(timeout)
            else:
                # Wait in slices so a cancel of THIS turn wakes it at once.
                import time as _t
                end = None if timeout is None else _t.monotonic() + timeout
                granted = False
                while not cancel_ev.is_set():
                    left = 0.25 if end is None else min(0.25, end - _t.monotonic())
                    if left <= 0:
                        break
                    if req.event.wait(left):
                        granted = True
                        break
            if granted and req.admitted:
                return req
            # Timeout or cancel.  Decided under the lock, because release()
            # may have promoted this waiter between its last wait slice and
            # here: it then HOLDS a slot, and returning None left it held
            # forever (review of f97b6bed8, repro scratchpad/f97_race.py).
            # A grant that landed is returned as acquired: the caller
            # releases it, and slot() releases it at once for a cancelled
            # turn (its post-acquire TurnCancelled check).
            with self._lock:
                if req.admitted:
                    return req
                req.canceled = True
            return None
        except Exception:
            # Never let a scheduler bug break the call — admit (untracked).
            return req

    def release(self, token) -> None:
        if token is None:
            return
        try:
            with self._lock:
                self._inflight.pop(getattr(token, 'seq', None), None)
                self._promote_locked()
        except Exception:
            pass

    @contextlib.contextmanager
    def slot(self, rid, kind='daemon', cancel_fn=None, timeout=None):
        """``with get_scheduler().slot(rid, kind, cancel_fn): resp = call()``.
        Yields the token (``None`` on timeout — caller still proceeds, fail-open).
        Always releases.  A cancelled turn (bind_cancel) raises TurnCancelled
        instead of proceeding once its slot wait ends."""
        tok = self.acquire(rid, kind, cancel_fn, timeout)
        if self._is_cancelled(rid):
            self.release(tok)
            raise TurnCancelled(f'turn {rid} was cancelled')
        try:
            yield tok
        finally:
            self.release(tok)

    # ── helpers (lock held) ─────────────────────────────────────────────────
    def _admit_locked(self, req):
        req.admitted = True
        self._inflight[req.seq] = req

    def _evict_locked(self, victim):
        self._inflight.pop(victim.seq, None)
        victim.admitted = False

    def _pick_daemon_locked(self):
        # Oldest daemon first (lowest seq) — fairest victim choice.
        best = None
        for r in self._inflight.values():
            if r.kind == 'daemon' and (best is None or r.seq < best.seq):
                best = r
        return best

    def _promote_locked(self):
        while not self._closed and len(self._inflight) < self._n and self._wait:
            _, _, req = heapq.heappop(self._wait)
            if req.canceled or req.admitted:
                continue
            self._admit_locked(req)
            req.event.set()


# ── module singleton ─────────────────────────────────────────────────────────
_scheduler = None
_scheduler_lock = threading.Lock()


def get_scheduler() -> LlamaScheduler:
    global _scheduler
    if _scheduler is not None:
        return _scheduler
    with _scheduler_lock:
        if _scheduler is None:
            _scheduler = LlamaScheduler()
            # Auto-detect the real slot count OFF the hot path: the first caller
            # gets the default (2) immediately; this background probe upgrades it
            # from config / the server's /props within ~a second.
            try:
                threading.Thread(target=_scheduler.refresh_slots,
                                 name='llama-slots-detect', daemon=True).start()
            except Exception:
                pass
    return _scheduler
