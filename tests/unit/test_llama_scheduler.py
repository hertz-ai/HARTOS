"""Behavioural tests for the slot-aware priority admission controller
(core.llama_scheduler) — #162.

Real scheduler, real threads; verifies: slot cap, user-preempts-daemon (fires
the daemon's cancel_fn + takes the slot now), user-does-NOT-preempt-user,
priority ordering (user dequeued before an earlier-arriving daemon), the
visible in-flight registry (rid + kind), token-keying (empty rids don't
collide), and fail-open timeout.

    python -m pytest tests/unit/test_llama_scheduler.py --noconftest -q
"""
import threading
import time
import unittest
from unittest.mock import patch

from core.llama_scheduler import LlamaScheduler


class TestLlamaScheduler(unittest.TestCase):
    def test_slot_cap_blocks_until_release(self):
        s = LlamaScheduler(n_slots=1)
        t1 = s.acquire('u1', 'user')
        self.assertIsNotNone(t1)
        got = []
        th = threading.Thread(target=lambda: got.append(s.acquire('d1', 'daemon', timeout=2)))
        th.start()
        time.sleep(0.25)
        self.assertEqual(got, [])          # full → blocked
        s.release(t1)
        th.join(2)
        self.assertTrue(got and got[0] is not None)   # freed → granted

    def test_user_preempts_in_flight_daemon(self):
        s = LlamaScheduler(n_slots=1)
        canceled = []
        td = s.acquire('d1', 'daemon', cancel_fn=lambda: canceled.append('d1'))
        self.assertIsNotNone(td)
        tu = s.acquire('u1', 'user', timeout=2)
        self.assertIsNotNone(tu)                       # user granted immediately
        self.assertEqual(canceled, ['d1'])             # daemon's call aborted
        self.assertEqual(s.inflight(), [('u1', 'user')])  # user now holds the slot
        s.release(td)                                  # daemon's late release = no-op
        self.assertEqual(s.inflight(), [('u1', 'user')])

    def test_user_does_NOT_preempt_user(self):
        s = LlamaScheduler(n_slots=1)
        canceled = []
        tu1 = s.acquire('u1', 'user', cancel_fn=lambda: canceled.append('u1'))
        got = []
        th = threading.Thread(target=lambda: got.append(s.acquire('u2', 'user', timeout=1)))
        th.start()
        time.sleep(0.3)
        self.assertEqual(got, [])          # u2 waits — does not preempt u1
        self.assertEqual(canceled, [])     # u1 untouched
        s.release(tu1)
        th.join(2)
        self.assertTrue(got and got[0] is not None)

    def test_user_dequeued_before_earlier_daemon(self):
        s = LlamaScheduler(n_slots=1)
        hold = s.acquire('hold', 'user')
        order = []

        def acq(rid, kind):
            tok = s.acquire(rid, kind, timeout=4)
            order.append(rid)
            time.sleep(0.05)
            s.release(tok)

        td = threading.Thread(target=acq, args=('d1', 'daemon')); td.start()
        time.sleep(0.15)                   # daemon queues FIRST
        tu = threading.Thread(target=acq, args=('u2', 'user')); tu.start()
        time.sleep(0.15)                   # user queues SECOND
        s.release(hold)
        td.join(5); tu.join(5)
        self.assertEqual(order, ['u2', 'd1'])   # user wins despite arriving later

    def test_inflight_registry_is_visible_with_kind(self):
        s = LlamaScheduler(n_slots=2)
        s.acquire('u1', 'user')
        s.acquire('daemon_goal_9', 'daemon')
        infl = dict(s.inflight())
        self.assertEqual(infl.get('u1'), 'user')
        self.assertEqual(infl.get('daemon_goal_9'), 'daemon')
        st = s.stats()
        self.assertEqual(st['n_slots'], 2)
        self.assertEqual(st['in_flight'], 2)

    def test_empty_rid_daemons_do_not_collide(self):
        s = LlamaScheduler(n_slots=2)
        t1 = s.acquire('', 'daemon')
        t2 = s.acquire('', 'daemon')
        self.assertIsNotNone(t1)
        self.assertIsNotNone(t2)
        self.assertEqual(len(s.inflight()), 2)      # two distinct slots, same rid

    def test_timeout_returns_none_fail_open(self):
        s = LlamaScheduler(n_slots=1)
        s.acquire('u1', 'user')               # users fill the slot
        tok = s.acquire('u2', 'user', timeout=0.3)
        self.assertIsNone(tok)                # no daemon to preempt → timeout

    def test_set_slots_promotes_waiters(self):
        s = LlamaScheduler(n_slots=1)
        s.acquire('u1', 'user')
        got = []
        th = threading.Thread(target=lambda: got.append(s.acquire('u2', 'user', timeout=2)))
        th.start()
        time.sleep(0.2)
        self.assertEqual(got, [])             # blocked at n_slots=1
        s.set_slots(2)                        # grow → promote the waiter
        th.join(2)
        self.assertTrue(got and got[0] is not None)


class TestSlotAutoDetect(unittest.TestCase):
    def test_refresh_from_config_field_first(self):
        s = LlamaScheduler(n_slots=2)
        with patch('core.llama_scheduler._read_config_slots', return_value=4), \
             patch('core.llama_scheduler._read_server_slots', return_value=99):
            s.refresh_slots()
        self.assertEqual(s.n_slots, 4)          # config field wins over /props

    def test_refresh_from_server_props_when_config_absent(self):
        s = LlamaScheduler(n_slots=2)
        with patch('core.llama_scheduler._read_config_slots', return_value=None), \
             patch('core.llama_scheduler._read_server_slots', return_value=3):
            s.refresh_slots()
        self.assertEqual(s.n_slots, 3)          # falls back to live /props

    def test_refresh_keeps_current_when_both_unavailable(self):
        s = LlamaScheduler(n_slots=2)
        with patch('core.llama_scheduler._read_config_slots', return_value=None), \
             patch('core.llama_scheduler._read_server_slots', return_value=None):
            s.refresh_slots()
        self.assertEqual(s.n_slots, 2)          # fail-open: keep the default


if __name__ == '__main__':
    unittest.main()


# ── review of f97b6bed8: a grant that lands as a waiter gives up ─────────

def _racing_cancel(s, holder):
    """An Event that, on the waiter's second check, releases the holder
    (promoting the waiter) and THEN reports cancelled: the grant and the
    cancel land in the same instant (repro: scratchpad/f97_race.py)."""
    import threading

    class Ev(threading.Event):
        n = 0

        def is_set(self):
            Ev.n += 1
            if Ev.n == 3:
                s.release(holder)
                self.set()
                return True
            return super().is_set() if Ev.n > 3 else False
    return Ev()


def test_a_cancel_racing_a_grant_does_not_leak_the_slot():
    import core.llama_scheduler as ls
    s = ls.LlamaScheduler(n_slots=1)
    holder = s.acquire('other', 'daemon')
    s.bind_cancel('daemon_a2a_x', _racing_cancel(s, holder))
    try:
        with s.slot('daemon_a2a_x', 'daemon', timeout=5):
            pass
    except ls.TurnCancelled:
        pass
    assert s.stats()['in_flight'] == 0, s.inflight()
    assert s.acquire('next', 'daemon', timeout=1.0) is not None


def test_a_timeout_racing_a_grant_does_not_leak_the_slot(monkeypatch):
    """The same window for a plain timeout: the waiter's wait returns False
    just as release() promotes it."""
    import core.llama_scheduler as ls
    s = ls.LlamaScheduler(n_slots=1)
    holder = s.acquire('other', 'daemon')
    real = ls._Req.__init__

    def init(self, *a, **k):
        real(self, *a, **k)
        ev = self.event

        class _Late:
            def wait(self_inner, timeout=None):
                s.release(holder)        # promoted during the wait...
                return False             # ...but the wait reports timeout

            def set(self_inner):
                ev.set()

            def is_set(self_inner):
                return ev.is_set()
        self.event = _Late()
    monkeypatch.setattr(ls._Req, '__init__', init)
    tok = s.acquire('late', 'daemon', timeout=0.1)
    monkeypatch.setattr(ls._Req, '__init__', real)
    assert tok is not None, 'the grant landed in time: the caller owns it'
    s.release(tok)
    assert s.stats()['in_flight'] == 0, s.inflight()
    assert s.acquire('next', 'daemon', timeout=1.0) is not None


# ── a move of the server holds the queue (#322) ─────────────────────────────────────────────────
# Live 19 Dec 02:04:54 IST: the chat model's step down looked at the gap (nothing in flight), its
# restart began, and the turn's next call was admitted 67 ms later; the stop cut it.

def test_a_busy_queue_is_not_closed():
    s = LlamaScheduler(n_slots=2)
    tok = s.acquire('turn', 'user')
    assert s.close_if_idle() is False, 'a move closed the queue over a call in flight'
    s.release(tok)
    assert s.close_if_idle() is True
    assert s.close_if_idle() is False, 'a second move closed a closed queue'
    s.reopen()


def _on_another_thread(fn):
    """``fn()`` on a thread of its own, as a turn's or a goal's call comes (never the move's)."""
    got = []
    t = threading.Thread(target=lambda: got.append(fn()))
    t.start()
    t.join(5)
    return got[0] if got else 'still waiting'


def test_a_closed_queue_admits_nothing_and_preempts_nothing():
    s = LlamaScheduler(n_slots=1)
    assert s.close_if_idle() is True
    assert _on_another_thread(lambda: s.acquire('daemon-goal', 'daemon', timeout=0.1)) is None
    assert _on_another_thread(
        lambda: s.acquire('the-turns-next-call', 'user', timeout=0.1)) is None
    assert s.stats()['in_flight'] == 0, s.inflight()
    s.reopen()
    tok = s.acquire('after', 'user', timeout=0.1)
    assert tok is not None
    s.release(tok)


def test_the_move_s_own_call_goes_through_the_hold_it_made():
    """rv_806b F1: the start of the moved server calls it on the move's own thread (Nunba's
    "Quick benchmark", through the outbound hook's slot).  That call is the move's, so the hold the
    move made does not hold it, as an RLock does not hold its owner; anyone else's call waits."""
    s = LlamaScheduler(n_slots=1)
    assert s.close_if_idle() is True
    t0 = time.monotonic()
    own = s.acquire('the-start-s-benchmark', 'user', timeout=2.0)
    assert own is not None and time.monotonic() - t0 < 1.0, (
        'the move\'s own call waited in the queue its own move closed')
    s.release(own)
    assert _on_another_thread(lambda: s.acquire('a-person', 'user', timeout=0.1)) is None, (
        'another thread\'s call went through the move\'s hold')
    s.reopen()
    assert _on_another_thread(lambda: s.acquire('after', 'user', timeout=0.1)) is not None


def test_a_call_that_waited_through_the_move_goes_first_when_it_opens():
    s = LlamaScheduler(n_slots=1)
    assert s.close_if_idle() is True
    got = []
    waiter = threading.Thread(target=lambda: got.append(s.acquire('waited', 'user', timeout=5)))
    waiter.start()
    time.sleep(0.25)
    assert got == [], 'a call went through a closed queue'
    s.reopen()
    waiter.join(5)
    assert got and got[0] is not None, 'the waiting call never got its slot'
    assert [rid for rid, _ in s.inflight()] == ['waited']
    s.release(got[0])
