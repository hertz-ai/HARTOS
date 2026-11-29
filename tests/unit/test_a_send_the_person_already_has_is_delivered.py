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
                      'Message handed to the sender; its delivery was not confirmed'):
            with self.subTest(reply=reply):
                self.assertFalse(lh.send_delivered(reply))
