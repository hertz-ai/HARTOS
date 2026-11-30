"""A send whose text the person already got in this request is a delivery.

REUSE's send_message_to_user1 answers a second send of the same text in the
same request "Message already sent successfully to user with request_id: ..."
and publishes nothing: the person has those words.  The one delivery rule,
lifecycle_hooks.send_delivered, took only "Message sent successfully ...", so
such a step had no receipt and GAVE_UP.

LIVE, installed desktop #16, 2026-11-30 04:25 IST: agent 351 (Speech Therapy
Flow 6), request 9bdfcf0c.  The child answered "water".  Actions 3 and 4 both
sent "What do we drink when we are thirsty? Water."; action 4's send was
answered "Message already sent successfully ...".  server.log 04:25:37:

    [REUSE-VERIFY] action 4 passed the fabrication gate but has no canonical
    receipt in its dispatch window; recording GAVE_UP for retry
    [SYNTHESIS] reply would be raw control JSON - asking for the user-facing
    answer (... unfinished=['action 4 gave up without a verified result', ...])

and the child's last message was the model's report about the turn: "I've
successfully sent the celebration message to <child> ... request_id
9bdfcf0c-... Action 4 attempted to send another echo of the question but the
system indicated the message was already sent ...".

    python -m pytest tests/unit/test_a_send_the_person_already_has_is_delivered.py -q
"""
import os
import sys
import time
from unittest.mock import MagicMock, patch

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from hartos import lifecycle_hooks as lh  # noqa: E402
from hartos import reuse_recipe as rr  # noqa: E402
from tests.unit.test_only_a_delivered_send_is_output import _send  # noqa: E402
from tests.unit.test_prose_step_receipt_is_its_send import (  # noqa: E402
    _BothProjectors, _dispatch)

_TEXT = 'What do we drink when we are thirsty? Water.'
_NAMED = "send_message_to_user: if reply is echo of question, ask 'water' again"


def _reuse_send_twice(user_id='10202', prompt_id='351', request_id='9bdfcf0c'):
    """The REUSE send tool's two replies to the same text in one request, on
    the desktop path, its publish and scheduler faked."""
    up = f'{user_id}_{prompt_id}'
    rr.request_id_list[up] = request_id
    try:
        with patch.object(rr, 'is_bundled', return_value=True), \
                patch.object(rr, 'scheduler', MagicMock(get_job=lambda *_: None)), \
                patch('core.peer_link.crossbar_publish.publish_agent_message',
                      return_value=True) as publish, \
                patch('hartos.helper.media_items_for', return_value=[]):
            first = rr.send_message_to_user1(user_id, _TEXT, '', prompt_id)
            second = rr.send_message_to_user1(user_id, _TEXT, '', prompt_id)
        return first, second, publish.call_count
    finally:
        rr.request_id_list.pop(up, None)
        rr.request_id_list_sent_intermediate.pop(up, None)


class TestTheRepeatReplyIsADelivery(_BothProjectors):
    def test_the_repeat_publishes_nothing_and_reads_as_delivered(self):
        first, second, published = _reuse_send_twice()
        self.assertEqual(published, 1, 'the repeat must not publish again')
        self.assertNotEqual(first, second, 'the repeat has its own reply')
        self.assertTrue(lh.send_delivered(first))
        self.assertTrue(lh.send_delivered(second), (
            f'{second!r}: the person already has these words, so the send '
            f'tool delivered them'))

    def test_a_step_whose_send_was_a_repeat_has_its_receipt(self):
        """THE LIVE FAILURE: action 4 named the send, its send was the repeat,
        and REUSE found no receipt.  Both projectors read one rule."""
        _first, repeat, _n = _reuse_send_twice()
        for words in (_NAMED, "Ask the child again what we drink."):
            with self.subTest(step=words):
                self._flow(words)
                self._set_log(_dispatch(1, words), *_send(reply=repeat, text=_TEXT))
                self._assert_both({'message_index': 2, 'kind': 'tool_receipt'})

    def test_the_turns_reply_is_the_repeated_text(self):
        """The finaliser's newest delivered send counts the repeat too, so the
        turn's reply is the words, not the group's report about them."""
        _first, repeat, _n = _reuse_send_twice()
        log = [{'role': 'user', 'name': 'User', 'content': 'water'},
               _dispatch(1, _NAMED), *_send(reply=repeat, text=_TEXT)]
        with patch.object(rr, '_reuse_turn_seed_index', return_value=0):
            self.assertEqual(rr._reuse_turn_delivered_send(self.UP, log), _TEXT)

    def test_a_send_that_reached_nobody_is_still_no_delivery(self):
        for reply in ('Failed to send message to user with request_id: r1',
                      'Message directed to @statusverifier agent, not sending to user',
                      lh.SEND_UNCONFIRMED_REPLY):
            with self.subTest(reply=reply):
                self.assertFalse(lh.send_delivered(reply))


class _Scheduler:
    """APScheduler's 'date' jobs as the send uses them: one job per id (a
    second add under a pending id is skipped by the get_job check), and each
    job runs once, when its time comes (``fire``)."""

    def __init__(self):
        self.jobs = {}

    def get_job(self, job_id):
        return self.jobs.get(job_id)

    def add_job(self, func, trigger, run_date=None, id=None, args=None,
                replace_existing=False, misfire_grace_time=1):
        self.jobs[id] = (func, args or [])

    def fire(self):
        due, self.jobs = self.jobs, {}
        for func, args in due.values():
            func(*args)


def _sends(publish=None, post=None, bundled=True, user_id='10202',
           prompt_id='351', request_id='9bdfcf0c'):
    """REUSE's send tool with its publisher (desktop) or POST (central)
    faked; returns ``send()`` and a cleanup."""
    up = f'{user_id}_{prompt_id}'
    rr.request_id_list[up] = request_id
    sched = _Scheduler()
    patches = [patch.object(rr, 'is_bundled', return_value=bundled),
               patch.object(rr, 'scheduler', sched),
               patch('hartos.helper.media_items_for', return_value=[])]
    if publish is not None:
        patches.append(patch('core.peer_link.crossbar_publish.publish_agent_message',
                             side_effect=publish))
    if post is not None:
        patches.append(patch('hartos.helper.post_agent_message', side_effect=post))
    for p in patches:
        p.start()

    def cleanup():
        for p in reversed(patches):
            p.stop()
        rr.request_id_list.pop(up, None)
        rr.request_id_list_sent_intermediate.pop(up, None)

    def send(text=_TEXT):
        return rr.send_message_to_user1(user_id, text, '', prompt_id)

    # The 50 s pass: every clear scheduled so far runs, once.
    send.fire_timed_clear = sched.fire
    return send, cleanup


class TestARepeatIsADeliveryOnlyOnceTheFirstArrived(_BothProjectors):
    """rv_c96a's review of c96aec1b0, finding 1: the mark was set before the
    send ran, so a repeat while the first was under way, after it failed, or
    after it raised read as delivered with nothing delivered."""

    def test_a_repeat_while_the_first_is_under_way_is_not_a_delivery(self):
        replies = []

        def publish(**_kw):
            replies.append(send())      # the repeat, while the first is out
            return False                # ... and the first then fails
        send, cleanup = _sends(publish=publish)
        self.addCleanup(cleanup)
        first = send()
        self.assertFalse(lh.send_delivered(first))
        self.assertFalse(lh.send_delivered(replies[0]), (
            f'{replies[0]!r}: the first send had not arrived'))

    def test_after_a_failed_send_the_words_go_out_again(self):
        calls = []

        def publish(**_kw):
            calls.append(1)
            return len(calls) > 1
        send, cleanup = _sends(publish=publish)
        self.addCleanup(cleanup)
        self.assertFalse(lh.send_delivered(send()))
        self.assertTrue(lh.send_delivered(send()))
        self.assertEqual(len(calls), 2, 'the resend must publish')

    def test_a_send_that_raised_leaves_no_mark(self):
        calls = []

        def publish(**_kw):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError('publisher down')
            return True
        send, cleanup = _sends(publish=publish)
        self.addCleanup(cleanup)
        with self.assertRaises(RuntimeError):
            send()
        self.assertTrue(lh.send_delivered(send()))
        self.assertEqual(len(calls), 2, 'the words were never sent; send them')

    def test_central_no_answer_is_neither_resent_nor_called_delivered(self):
        posts = []

        def post(payload):
            posts.append(payload)
            return None, 'no answer in time'
        send, cleanup = _sends(post=post, bundled=False)
        self.addCleanup(cleanup)
        self.assertFalse(lh.send_delivered(send()))
        repeat = send()
        self.assertEqual(len(posts), 1, 'it may have arrived: never resent')
        self.assertFalse(lh.send_delivered(repeat), (
            f'{repeat!r}: whether it arrived is not known'))
        self.assertIn('do not send', repeat.lower(), (
            'a refused repeat says how to proceed (owner: every refusal hints '
            'the fix; rv_7116 nit 3)'))


class TestTheTimedClearLeavesAnUnsettledSendAlone(_BothProjectors):
    """rv_7116's review of 7116cd7db: the 50 s clear ran while a send was still
    out (central's POST waits up to 120 s), so its mark went."""

    def test_a_slow_central_post_is_not_posted_twice(self):
        posts = []

        def post(payload):
            posts.append(payload)
            send.fire_timed_clear()          # 50 s pass while the POST is out
            return None, 'no answer in time'
        send, cleanup = _sends(post=post, bundled=False)
        self.addCleanup(cleanup)
        send()
        repeat = send()
        self.assertEqual(len(posts), 1, 'finding 1: the resend posted a second copy')
        self.assertFalse(lh.send_delivered(repeat))

    def test_a_failed_send_never_takes_a_later_sends_mark(self):
        publishes, replies = [], []

        def publish(**_kw):
            publishes.append(1)
            if len(publishes) == 1:
                send.fire_timed_clear()      # the clear fires while A is out
                replies.append(send())       # B, same words, meanwhile
                return False                 # ... then A fails
            return True
        send, cleanup = _sends(publish=publish)
        self.addCleanup(cleanup)
        self.assertFalse(lh.send_delivered(send()))          # A
        self.assertFalse(lh.send_delivered(replies[0]))      # B: A was out
        self.assertTrue(lh.send_delivered(send()))           # C: A failed
        self.assertEqual(len(publishes), 2, (
            'finding 2: B went out, A\'s failure dropped B\'s mark, C went '
            'out again: the person got the words twice'))

    def test_a_send_confirmed_after_50s_still_clears(self):
        """rv_e120's review of e120872ff, finding 1: the clear was scheduled
        when the send started, fired while the slow POST was out (and left
        the under-way mark), and nothing cleared the mark once the POST was
        confirmed: a later re-ask was answered 'already sent' and never
        posted."""
        posts = []

        def post(payload):
            posts.append(payload)
            send.fire_timed_clear()          # 50 s pass while the POST is out
            return True, ''                  # ... then the backend confirms
        send, cleanup = _sends(post=post, bundled=False)
        self.addCleanup(cleanup)
        self.assertTrue(lh.send_delivered(send()))
        self.assertTrue(lh.send_delivered(send()), 'within its window: delivered')
        self.assertEqual(len(posts), 1)
        send.fire_timed_clear()              # 50 s after it was delivered
        self.assertTrue(lh.send_delivered(send()))
        self.assertEqual(len(posts), 2, 'the re-ask after the window must post')

    def test_two_messages_in_one_second_each_get_their_clear(self):
        """rv_e120 nit 2: the job id carried no message hash, so a second
        message sent in the same second found the first's job and got no
        clear of its own."""
        publishes = []

        def publish(**kw):
            publishes.append(kw.get('text'))
            return True
        send, cleanup = _sends(publish=publish)
        self.addCleanup(cleanup)
        other = 'Can you say water again?'
        send()
        send(other)
        send.fire_timed_clear()
        self.assertTrue(lh.send_delivered(send(other)))
        self.assertEqual(publishes, [_TEXT, other, other], (
            'the second message\'s mark was never cleared'))

    def test_a_late_clear_still_runs(self):
        """rv_0684's review of 06841619d, finding 3: APScheduler drops a job
        that runs more than misfire_grace_time (default 1 s) late, so after a
        sleep or a stall the clear never ran and a later re-ask got 'already
        sent' and was never posted.  Real scheduler; the clear is 5 s late."""
        from apscheduler.schedulers.background import BackgroundScheduler
        real = BackgroundScheduler()
        up, key_prefix = '10202_351', '9bdfcf0c_'
        rr.request_id_list[up] = '9bdfcf0c'
        self.addCleanup(rr.request_id_list.pop, up, None)
        self.addCleanup(rr.request_id_list_sent_intermediate.pop, up, None)
        with patch.object(rr, 'is_bundled', return_value=True), \
                patch.object(rr, 'scheduler', real), \
                patch('hartos.helper.media_items_for', return_value=[]), \
                patch('core.peer_link.crossbar_publish.publish_agent_message',
                      return_value=True):
            self.assertTrue(lh.send_delivered(rr.send_message_to_user1(
                '10202', _TEXT, '', '351', reset_tracking_delay=-5)))
        marks = rr.request_id_list_sent_intermediate[up]
        self.assertTrue(any(k.startswith(key_prefix) for k in marks))
        real.start()
        self.addCleanup(real.shutdown, wait=False)
        deadline = time.time() + 5
        while marks and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(marks, {}, (
            'the clear ran 5 s late and APScheduler dropped it: the mark '
            'stays and a re-ask is answered "already sent", never posted'))

    def test_a_delivered_mark_still_clears_on_time(self):
        """The clear's job is kept: once delivered, the same words may go out
        again after it fires."""
        publishes = []

        def publish(**_kw):
            publishes.append(1)
            return True
        send, cleanup = _sends(publish=publish)
        self.addCleanup(cleanup)
        send()
        send.fire_timed_clear()
        self.assertTrue(lh.send_delivered(send()))
        self.assertEqual(len(publishes), 2)
