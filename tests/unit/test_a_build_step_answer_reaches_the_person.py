"""A build step closed on its written answer sends that answer to the person,
once (#435).

LIVE, installed desktop build #51, 2026-12-14 21:36 IST: agent 1796842952792
(the sky agent), request msg_1797264357593_jqssci, a CREATE turn on the
owner's 'hi' with four steps.  Action 1 wrote its answer as plain group text
("Hello there, friend! Let's look up at the sky together! ... Do you see any
clouds?") with no send.  The person got it only as a "Thinking" bubble
(create_recipe.publish_agent_thought, 21:36:17.518).  The completion gate took
the text as the step's receipt ([COMPLETION-RECEIPT] ... "the action's written
answer at group log message 3 stands in", 21:36:22), the step completed, and
the turn's only message was action 2's send (21:36:46).  Owner: "why the first
message was not sent to user?"

A middle build step's words reach the person only through a send
(send_message_to_user -> send_message_to_user1); the loop's return value
carries only the group's last message (get_response_group's message2user
return).  The gate also accepts a written answer as a step's work
(lifecycle_hooks._derive_written_answer).  So the step that the
completion owner closes on a written answer
(lifecycle_hook_process_verifier_response -> 'force_fallback' in
get_response_group) now sends those words once through send_message_to_user1
(create_recipe._send_written_answer).  It sends nothing when:
  * the step is not COMPLETED: an error verdict reaches the same branch;
  * a send in the step's window already delivered its output
    (lifecycle_hooks.user_output_receipt): a lesson then its send is recorded
    as the written answer, and a send then "I have sent it to the user" is
    the model's narration of it;
  * the step was closed by its send or by the person's reply
    (committed_answer_words reads only a written answer);
  * the only written line came while the step's question was out: the gate
    never accepts it (window_asked, rv_941d F1), so the model's "I have sent
    ... to the user" after a send that asked is never the step's answer.
The last step is sent too: the loop cannot know whether its caller answers
the turn with those words (build_turn_words, Phase 2 only), and a reply that
repeats a send this turn is dropped by the #231 rule (web repeatsShownMessage,
speech turn_speech_text).  Design: D:/HART/lanes/reviews/hartos-c9/f435/
(design.md rev 2, review rv_435d GO-WITH-CHANGES).

    python -m pytest tests/unit/test_a_build_step_answer_reaches_the_person.py -q
"""
import json
import os
import sys
from types import SimpleNamespace

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import hartos.create_recipe as cr  # noqa: E402
from hartos import lifecycle_hooks as lh  # noqa: E402
# DRY (Gate 2): the gate's harness and message shapes live with its own tests.
from tests.unit.test_prose_step_receipt_is_its_send import (  # noqa: E402
    _ACTION, _BothProjectors, _LESSON, _dispatch, _send)
from tests.unit.test_create_completion_finds_its_own_receipt import (  # noqa: E402
    _assistant)
from tests.unit.test_create_loop_end_to_end import (  # noqa: E402,F401  (fixture)
    ACTIONS, PROMPT_ID, USER_ID, _MARKER, _content, _run, create_env)
import tests.unit.test_a_send_that_asks_never_completes as asks  # noqa: E402

S = lh.ActionState
_NARRATION = 'I have sent the lesson on algebra to the user.'
_ANSWER = 'basic algebra, beginner level'


class _StepAnswer(_BothProjectors):
    """The real gate, state machine and receipt readers; the send to the
    person is the only boundary faked."""

    def setUp(self):
        super().setUp()
        self.sent = []
        self.patch(cr, 'send_message_to_user1',
                   lambda *a, **k: self.sent.append(a) or (
                       'Message sent successfully to user with request_id: t'))

    def _verdict(self, cited, kind='user_visible_result', status='completed'):
        """The verifier's verdict, through CREATE's completion owner."""
        return lh.lifecycle_hook_process_verifier_response(
            self.UP, {'status': status, 'action': _ACTION[:40], 'action_id': 1,
                      'message': 'verified',
                      'evidence': {'message_index': cited, 'kind': kind}},
            SimpleNamespace(current_action=1))

    def _send_written_answer(self):
        cr._send_written_answer(USER_ID, PROMPT_ID, self.UP, 1, self.gc)

    def _texts(self):
        return [a[1] for a in self.sent]


class TestTheWrittenAnswerIsSent(_StepAnswer):
    def test_a_step_closed_on_its_written_answer_sends_it_once(self):
        """THE LIVE DEFECT: the step completed on words the person never got."""
        self._set_log(_dispatch(), _assistant(_LESSON))
        self._state(S.IN_PROGRESS)
        self.assertEqual(self._verdict(1)['action'], 'force_fallback')
        self.assertEqual(lh.get_action_state(self.UP, 1), S.COMPLETED)
        self._send_written_answer()
        self.assertEqual(self.sent, [(USER_ID, _LESSON, '', PROMPT_ID)])

    def test_a_send_that_fails_is_logged_and_never_raised(self):
        """The verdict path goes on: the step stays COMPLETED."""
        self._set_log(_dispatch(), _assistant(_LESSON))
        self._state(S.IN_PROGRESS)
        self._verdict(1)

        def _down(*a, **k):
            raise ConnectionError('no bus')
        self.patch(cr, 'send_message_to_user1', _down)
        self._send_written_answer()
        self.assertEqual(lh.get_action_state(self.UP, 1), S.COMPLETED)


class TestNothingMoreIsSent(_StepAnswer):
    def test_a_step_closed_by_its_own_send_sends_nothing_more(self):
        self._set_log(_dispatch(), *_send())
        self._state(S.IN_PROGRESS)
        self._verdict(2, kind='tool_receipt')
        self.assertEqual(lh.get_action_state(self.UP, 1), S.COMPLETED)
        self._send_written_answer()
        self.assertEqual(self.sent, [])

    def test_a_lesson_then_its_send_is_not_sent_again(self):
        """rv_435d C1: the gate records the lesson as the written answer
        (test_a_written_answer_comes_before_the_send), and the send already
        delivered the step's output."""
        self._set_log(_dispatch(), _assistant(_LESSON), *_send())
        self._state(S.IN_PROGRESS)
        self._verdict(1)
        self.assertEqual(lh.committed_answer_words(self.UP, 1), _LESSON)
        self._send_written_answer()
        self.assertEqual(self.sent, [])

    def test_the_narration_after_a_send_is_not_sent(self):
        """rv_435d C1: "I have sent ..." after the send is the model's note
        on its act, decided by the act (the send), not by these words."""
        self._set_log(_dispatch(), *_send(), _assistant(_NARRATION))
        self._state(S.IN_PROGRESS)
        self._verdict(3)
        self.assertEqual(lh.committed_answer_words(self.UP, 1), _NARRATION)
        self._send_written_answer()
        self.assertEqual(self.sent, [])

    def test_a_step_that_did_not_complete_sends_nothing(self):
        """rv_435d C2: an error verdict reaches the same branch, and the
        evidence record is written before the COMPLETED write.  The record is
        there; the state machine says the step is not done."""
        self._set_log(_dispatch(), _assistant(_LESSON))
        self._state(S.IN_PROGRESS, S.STATUS_VERIFICATION_REQUESTED)
        self.assertTrue(lh._record_verifier_evidence(self.UP, 1, {
            'status': 'completed', 'action_id': 1,
            'evidence': {'message_index': 1, 'kind': 'user_visible_result'}}))
        self.assertEqual(lh.committed_answer_words(self.UP, 1), _LESSON)
        self._verdict(1, status='error')
        self.assertNotEqual(lh.get_action_state(self.UP, 1), S.COMPLETED)
        self._send_written_answer()
        self.assertEqual(self.sent, [])


class TestALineWrittenWhileTheQuestionWasOut(_StepAnswer):
    """rv_941d F1, the live shape of request jqssci's action 2: a send that
    asked (21:36:46, expects_reply=True), then the model's "I have sent the
    second action to the user ..." (21:36:52), then the person's answer.
    No line written while the step's question was out is its output
    (lifecycle_hooks.window_asked); a line written after the answer is.  So
    the narration is never the step's words and never sent."""

    _real_ledger = asks.TestAQuestionIsNeverTheReceipt._real_ledger

    def _asked_narrated_answered(self, *after):
        self._real_ledger()
        self.assertTrue(lh.record_user_answer(self.UP, 1, _ANSWER, 1))
        self._set_log(_dispatch(),
                      *asks._send(expects_reply=True, text=asks._LIVE_TEXT),
                      _assistant(_NARRATION),
                      {'role': 'user', 'name': 'UserProxy', 'content': _ANSWER},
                      *after)
        self._state(S.IN_PROGRESS)
        self.assertIsNone(lh.step_open_ask(self.UP, 1), 'the ask is answered')

    def test_a_verdict_citing_the_narration_does_not_close_the_step_on_it(self):
        self._asked_narrated_answered()
        self.assertNotEqual(self._verdict(3)['action'], 'force_fallback')
        self.assertNotEqual(lh.get_action_state(self.UP, 1), S.COMPLETED)
        self.assertIsNone(lh.committed_answer_words(self.UP, 1))
        self._send_written_answer()
        self.assertEqual(self.sent, [])

    def test_the_reply_after_the_answer_is_sent_not_the_longer_narration(self):
        """The derivation takes the longest line the gate accepts: the short
        reply written after the answer, not the narration before it."""
        self._asked_narrated_answered(_assistant('Great choice!'))
        self.assertEqual(self._verdict(0)['action'], 'force_fallback')
        self.assertEqual(lh.committed_answer_words(self.UP, 1), 'Great choice!')
        self._send_written_answer()
        self.assertEqual(self._texts(), ['Great choice!'])

    def test_the_lesson_written_after_the_answer_is_sent(self):
        self._asked_narrated_answered(_assistant(_LESSON))
        self.assertEqual(self._verdict(0)['action'], 'force_fallback')
        self._send_written_answer()
        self.assertEqual(self._texts(), [_LESSON])


# ── the real CREATE loop: where the completion owner closes the step ───────

def _lesson(n):
    return (f'Running a model on the device costs nothing per answer once it '
            f'is installed; that is the short note for step {n}.')


def _written_steps(env, written):
    """Steps in ``written`` are answered in writing: the Assistant writes the
    lesson (no tool, no send), and the verifier closes the step on it.  The
    other steps run the scripted tool as before."""
    script = env.script
    tool_assistant, tool_verifier = script.assistant, script.verifier

    def assistant(recipient, messages=None, sender=None, config=None):
        n = script.current()
        if n in written and _MARKER.search(_content(script._last())):
            return True, _lesson(n)
        return tool_assistant(recipient, messages, sender, config)

    def verifier(recipient, messages=None, sender=None, config=None):
        n = script.current()
        msgs = script._msgs()
        if n in written and _content(msgs[-1]) == _lesson(n):
            return True, json.dumps({
                'status': 'completed', 'action': ACTIONS[n - 1], 'action_id': n,
                'message': 'verified',
                'evidence': {'message_index': len(msgs) - 1,
                             'kind': 'user_visible_result'},
                'can_perform_without_user_input': 'yes',
                'persona_name': 'Researcher', 'fallback_action': 'retry once'})
        return tool_verifier(recipient, messages, sender, config)

    script.assistant, script.verifier = assistant, verifier


def test_the_build_sends_each_written_step_once_and_the_reply_repeats_the_last(
        create_env):
    """Step 1 (middle) and step 3 (last) answer in writing, step 2 runs its
    tool.  Each written answer reaches the person once, in step order; the
    tool step sends nothing; and the last step's words are the ones the
    Phase-2 reply carries (build_turn_words), so that reply repeats the send
    and the #231 rule drops it."""
    env = create_env
    _written_steps(env, {1, 3})
    replies = _run(env)
    texts = [a[1] for a in env.sent]
    assert texts == [_lesson(1), _lesson(3)], (
        f'sends {texts!r}; replies {replies!r}')
    assert all(a[0] == USER_ID and a[3] == PROMPT_ID for a in env.sent), env.sent
    assert env.cr.build_turn_words.get() == _lesson(3), (
        env.cr.build_turn_words.get())
    assert (env.prompts / f'{PROMPT_ID}_0_recipe.json').exists(), (
        f'the flow did not finish; replies {replies!r}')
    assert not env.llm_calls, env.llm_calls
