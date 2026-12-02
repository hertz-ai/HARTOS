"""A prose action is done by the Assistant's written answer, in a group log as
autogen really writes it.

LIVE, installed desktop on the 4B, 2026-10-06 01:26 -- REUSE of agent 54
("Personalised Learning"), whose one action is "Teach exactly one next step of
the topic the learner chose ... Write the lesson as your reply to the learner."
The Assistant wrote the lesson (an analogy, an overview, a check question), the
StatusVerifier said "completed", and the turn logged

    [REUSE-VERIFY] action 1 passed the fabrication gate but has no canonical
    receipt in its dispatch window; recording GAVE_UP for retry

after which the synthesis round, told that the action "gave up without a
verified result", apologised to the learner instead of giving them the lesson
it had just written.

The cause is a role.  The written-answer receipt was accepted only from a
message with role='assistant', and the group log holds a plain Assistant reply
as role='user': autogen's manager stores what it RECEIVED from a speaker as
'user'.  state_transition's own line "Last message role: ..., name: Assistant"
read user 15 times in that log (plain replies) and assistant 26 times (the
messages that carry tool_calls).  role='assistant' is also what a log rebuilt
from the manager's buffer holds (the #725 sync), and that was the only shape
the tests ever used -- which is how the gate passed them and failed the agent.

Everything below runs on a REAL autogen group chat (scripted seats, no model),
so the shape under test is autogen's, not this file's guess about it.
"""
import json
import os
import sys
import unittest
from types import SimpleNamespace

import autogen

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from hartos import lifecycle_hooks as lh  # noqa: E402
from hartos import reuse_recipe as rr  # noqa: E402
from tests.unit.test_completion_needs_real_work import (  # noqa: E402
    _Harness, _Ledger)

S = lh.ActionState
NL = chr(10)

# Verbatim from agent 54's banked action 1 and the 01:26 dump.
_ACTION = ('Teach exactly one next step of the topic the learner chose, simply '
           '(when the topic is new, open with one everyday analogy and a two '
           'sentence overview), then end with one check question. Write the '
           'lesson as your reply to the learner.')
_WORDS = 'Teach me about photosynthesis.'
_LESSON = (
    "Sawubona! I'm genuinely excited to help you explore photosynthesis with "
    "me." + NL + NL +
    "Imagine photosynthesis like a **solar kitchen** in a plant's leaves! Just "
    "as a kitchen uses sunlight to cook food from raw ingredients, plants use "
    "sunlight to transform carbon dioxide and water into sugar (food) and "
    "oxygen." + NL + NL +
    "**Check question:** Can you think of another everyday example of "
    "something that captures energy from the environment to power a process?")
_VERDICT = ('{"status": "completed","action": "Teach exactly one next step of '
            'the topic the learner chose","action_id": 1,"message": "The '
            'action has been completed successfully."}')
_HANDOFF = '@StatusVerifier Please verify the completion of Action 1.'
_CREATE_DISPATCH = 'Execute Action 1: ' + _ACTION + ' ,Latest User message: ' + _WORDS


def _seat(name, reply):
    """A real autogen agent that answers whatever it is asked with ``reply``."""
    seat = autogen.ConversableAgent(name, llm_config=False,
                                    human_input_mode='NEVER')
    seat.register_reply([autogen.Agent, None],
                        lambda recipient, messages, sender, config: (True, reply),
                        position=0)
    return seat


def real_group_log(dispatch, speakers, initiator='User'):
    """Run a real autogen group chat and return its GroupChat.

    ``initiator`` posts ``dispatch``; each ``(seat name, reply)`` of
    ``speakers`` then speaks once, in order.  What comes back is what autogen
    appended, untouched.
    """
    starter = _seat(initiator, 'TERMINATE')
    seats = [_seat(name, reply) for name, reply in speakers]
    turns = iter(seats)
    group = autogen.GroupChat(
        agents=[starter, *seats], messages=[], max_round=len(seats) + 1,
        speaker_selection_method=lambda last, chat: next(turns))
    manager = autogen.GroupChatManager(groupchat=group, llm_config=False)
    starter.initiate_chat(manager, message=dispatch, clear_history=True,
                          silent=True)
    return group


def _lesson_log(dispatch, **kw):
    return real_group_log(dispatch, [('Assistant', _LESSON),
                                     ('StatusVerifier', _VERDICT)], **kw)


class TestTheShapeUnderTest(unittest.TestCase):
    """What the log really holds, so the tests below mean something.  If a
    new autogen writes it differently these fail first and say so."""

    def test_a_plain_assistant_reply_is_role_user_in_a_native_log(self):
        log = _lesson_log(_CREATE_DISPATCH, initiator='ChatInstructor').messages
        self.assertEqual([(m['name'], m['role']) for m in log[1:]],
                         [('Assistant', 'user'), ('StatusVerifier', 'user')])
        self.assertEqual(log[1]['content'], _LESSON)

    def test_a_message_carrying_tool_calls_is_role_assistant(self):
        call = {'content': 'Let me look that up.', 'tool_calls': [{
            'id': 'c1', 'type': 'function',
            'function': {'name': 'google_search', 'arguments': '{}'}}]}
        log = real_group_log(_CREATE_DISPATCH, [('Assistant', call)],
                             initiator='ChatInstructor').messages
        self.assertEqual((log[1]['name'], log[1]['role']),
                         ('Assistant', 'assistant'))


class TestCreateFindsTheLessonInARealLog(_Harness):
    def setUp(self):
        super().setUp()
        self.ledger = _Ledger(_ACTION)
        self.gc = _lesson_log(_CREATE_DISPATCH, initiator='ChatInstructor')

    def _complete(self, evidence):
        self._state(S.IN_PROGRESS, S.STATUS_VERIFICATION_REQUESTED)
        return lh.commit_verified_action_completion(self.UP, 1, evidence)

    def test_the_pipeline_finds_the_lesson_as_the_receipt(self):
        self.assertEqual(lh.derive_completion_evidence(self.UP, 1),
                         {'message_index': 1, 'kind': 'user_visible_result'})

    def test_a_verdict_that_cites_the_lesson_is_accepted(self):
        self.assertTrue(lh._verifier_completion_has_conversation_evidence(
            self.UP, 1, {'evidence': {'message_index': 1,
                                      'kind': 'user_visible_result'}}))

    def test_the_action_completes_on_the_lesson(self):
        self.assertTrue(self._complete(lh.derive_completion_evidence(self.UP, 1)))
        self.assertEqual(lh.get_action_state(self.UP, 1), S.COMPLETED)

    def test_the_verdict_alone_completes_nothing(self):
        """The control: the verdict is index 2 and is the verifier's own."""
        self.assertFalse(self._complete({'message_index': 2,
                                         'kind': 'user_visible_result'}))
        self.assertNotEqual(lh.get_action_state(self.UP, 1), S.COMPLETED)


class TestWhatIsNotTheAssistantsAnswerInARealLog(_Harness):
    def _derived(self, speakers, dispatch=_CREATE_DISPATCH):
        self.ledger = _Ledger(_ACTION)
        self.gc = real_group_log(dispatch, speakers, initiator='ChatInstructor')
        return lh.derive_completion_evidence(self.UP, 1)

    def test_a_handoff_to_another_agent_is_not_an_answer(self):
        self.assertIsNone(self._derived([('Assistant', _HANDOFF)]))

    def test_a_message_that_tags_an_agent_is_routing_whatever_else_it_says(self):
        """The scripted create loop's shape (test_create_loop_end_to_end,
        'a note to self'): the Assistant reports on a step and tags the next
        agent.  The pipeline appends its memory-skeleton line to such messages
        and REUSE reads any tag as 'addressed to an agent', so a lesson that
        also tags the verifier is routing too: the lesson goes in a message of
        its own, as the live ones do."""
        for note in ('Step 1 done. @StatusVerifier please verify.',
                     'Working on step 1. @Helper please save step 1.',
                     _LESSON + NL + NL + _HANDOFF):
            self.assertIsNone(self._derived([('Assistant', note)]), note)

    def test_the_assistants_own_status_json_is_not_an_answer(self):
        self.assertIsNone(self._derived([('Assistant', _VERDICT)]))

    def test_a_status_claim_in_any_dress_is_not_an_answer(self):
        """The Assistant's own {"status": "completed"} report, fenced,
        single-quoted, or after a line of prose.  REUSE refuses all three
        (retrieve_json, then 'status' in the parsed dict); CREATE judged only
        a message that STARTS with '{' and holds "status" in double quotes,
        so the pipeline derived the claim as the receipt and completed a
        prose action on text the model composed (reviewer finding B2 of
        afd7c5a87, still at ab201d515; the #125 class)."""
        claims = {
            'fenced': '```json' + NL + _VERDICT + NL + '```',
            'single-quoted': _VERDICT.replace('"', "'"),
            'after prose': 'All done, here is my report: ' + _VERDICT,
        }
        cited = {'evidence': {'message_index': 1, 'kind': 'user_visible_result'}}
        for dress, claim in claims.items():
            with self.subTest(dress=dress):
                self.assertIsNone(self._derived([('Assistant', claim)]))
                self.assertFalse(lh._verifier_completion_has_conversation_evidence(
                    self.UP, 1, cited))
                self._state(S.IN_PROGRESS, S.STATUS_VERIFICATION_REQUESTED)
                self.assertFalse(lh.commit_verified_action_completion(
                    self.UP, 1, cited['evidence']))
                self.assertNotEqual(lh.get_action_state(self.UP, 1), S.COMPLETED)
                lh.action_states.pop(self.UP, None)

    def test_a_tool_call_in_the_models_own_syntax_is_not_an_answer(self):
        """Markup, not a sentence: an unexecuted call (REUSE refuses it)."""
        call = ('<tool_call>' + NL + '<function=execute_windows_or_android_command>'
                + NL + '<parameter=instructions>' + NL + 'dir' + NL
                + '</parameter>' + NL + '</function>' + NL + '</tool_call>')
        self.assertIsNone(self._derived([('Assistant', call)]))

    def test_a_note_to_the_loops_own_seats_is_routing_not_an_answer(self):
        """@ChatInstructor and @UserProxy are seats the CREATE loop routes to
        and REUSE's mention list does not name; 4b049241d's move onto that
        list let a note to either complete a prose action again (reviewer
        finding D1)."""
        for note in ('@ChatInstructor Action 1 is done, please move on to the '
                     'next action.',
                     '@UserProxy please confirm the topic before I continue.'):
            with self.subTest(note=note[:20]):
                self.assertIsNone(self._derived([('Assistant', note)]))

    def test_the_steers_unfilled_answer_template_is_not_an_answer(self):
        """The synthesis steer's own template sent back as it stands (REUSE
        has refused it since 09-09; reviewer finding C2 of 92e5a9560, still at
        ab201d515: CREATE derived it and completed on it)."""
        templates = {
            'placeholder': '{"message2userfinal": "<your answer here>"}',
            'to the person': '@user {"message2userfinal": "<your answer here>"}',
            'empty': '{"message2userfinal": ""}',
            'the other key': '{"message2": "<answer>"}',
        }
        cited = {'evidence': {'message_index': 1, 'kind': 'user_visible_result'}}
        for shape, template in templates.items():
            with self.subTest(shape=shape):
                self.assertIsNone(self._derived([('Assistant', template)]))
                self.assertFalse(lh._verifier_completion_has_conversation_evidence(
                    self.UP, 1, cited))

    def test_an_answer_key_holding_real_text_is_an_answer(self):
        """The control: the envelope is how the Assistant may address the
        person, so a filled one is the lesson."""
        filled = ('{"message2userfinal": "' + _LESSON.replace(NL, ' ') + '"}')
        self.assertEqual(self._derived([('Assistant', filled)]),
                         {'message_index': 1, 'kind': 'user_visible_result'})

    def test_a_status_object_that_also_carries_the_answer_is_the_answer(self):
        """REUSE's filter reads the answer key first, so a status object that
        carries a real message2userfinal is the answer there.  The first cut
        of _is_control_message read status first and, in REUSE, turned that
        shape's receipt into GAVE_UP and the apology (reviewer of c3f7b0a7e,
        confirmed by probe; not seen live)."""
        body = ('{"status": "completed", "action_id": 1, "message2userfinal": "'
                + _LESSON.replace(NL, ' ') + '"}')
        for dress, text in {'plain': body,
                            'fenced': '```json' + NL + body + NL + '```'}.items():
            with self.subTest(dress=dress):
                self.assertEqual(self._derived([('Assistant', text)]),
                                 {'message_index': 1,
                                  'kind': 'user_visible_result'})

    def test_a_status_object_with_an_unfilled_answer_key_is_not_an_answer(self):
        body = ('{"status": "completed", "action_id": 1, '
                '"message2userfinal": "<your answer here>"}')
        self.assertIsNone(self._derived([('Assistant', body)]))

    def test_the_example_values_the_create_prompts_teach_are_not_an_answer(self):
        """CREATE's own prompts show '@user {"message2user": "Your message
        here"}' (create_recipe.py:3510/3536/3559, "message here" at 3274/3439,
        "Your clear and useful message here" at 740); a model that sends the
        example back has sent nothing."""
        for value in ('Your message here', 'message here',
                      'Your clear and useful message here',
                      'Your message here.', '<your answer here>'):
            with self.subTest(value=value):
                text = '@user {"message2user": "' + value + '"}'
                self.assertIsNone(self._derived([('Assistant', text)]))

    def test_a_status_object_that_carries_a_message_to_the_person_is_the_answer(self):
        """message2user is the key CREATE's prompts teach for a message to the
        person.  A status object carrying a real one is the answer in REUSE's
        reply filter.  At ab201d515 the @user and fenced dresses were answers
        and the plain one was not (it opened with '{' and held "status");
        11ffd699f^ read status first and made all three control (#174)."""
        body = ('{"status": "in progress", "action_id": 1, "message2user": "'
                + _LESSON.replace(NL, ' ') + '"}')
        for dress, text in {'plain': body, 'to the person': '@user ' + body,
                            'fenced': '```json' + NL + body + NL + '```'}.items():
            with self.subTest(dress=dress):
                self.assertEqual(self._derived([('Assistant', text)]),
                                 {'message_index': 1,
                                  'kind': 'user_visible_result'})

    def test_a_prompt_example_is_no_answer_under_any_answer_key(self):
        """The example values are refused whichever key carries them (CREATE's
        prompts show them under message2user and REUSE's under
        message2userfinal), with or without a status beside them, and
        however it is spaced, quoted or punctuated at its ends."""
        for key in ('message2userfinal', 'message2', 'message2user'):
            for value in ('Your clear and useful message here', 'Your message here',
                          'Your message here?', 'message here!',
                          'Your message here .', 'Your  message   here',
                          'Your message here,', 'Your message here…',
                          "'Your message here'"):
                for status in ('', '"status": "completed", '):
                    with self.subTest(key=key, value=value, status=bool(status)):
                        text = '{' + status + '"' + key + '": "' + value + '"}'
                        self.assertIsNone(self._derived([('Assistant', text)]))

    def test_the_answer_keys_are_read_in_reuses_order(self):
        """message2userfinal is read before message2user, as REUSE's reply
        filter reads it: an unfilled message2userfinal beside a real
        message2user is the steer's template sent back, not an answer."""
        text = ('{"message2userfinal": "<your answer here>", "message2user": "'
                + _LESSON.replace(NL, ' ') + '"}')
        self.assertIsNone(self._derived([('Assistant', text)]))

    def test_prose_without_a_brace_is_not_parsed_at_all(self):
        """A verdict or an answer key is an object, so text with no brace
        cannot be control: it is not handed to the parser, which logs two
        INFO lines per call on prose (102 lines for one derivation over a
        40-message log; reviewer of c3f7b0a7e)."""
        import hartos.helper as helper
        calls = []
        self.patch(helper, 'retrieve_json',
                   lambda text: calls.append(text) or None)
        lesson = {'role': 'user', 'name': 'Assistant', 'content': _LESSON}
        self.assertTrue(lh.is_written_answer(lesson))
        self.assertEqual(calls, [])
        with_brace = dict(lesson, content=_LESSON + ' {1, 2}')
        lh.is_written_answer(with_brace)
        self.assertEqual(len(calls), 1)

    def test_a_text_the_parser_cannot_read_is_not_an_answer(self):
        """Fails closed, as REUSE's filter does: a message this cannot judge is
        not an answer, so a parser fault never completes an action."""
        import hartos.helper as helper
        message = {'role': 'user', 'name': 'Assistant',
                   'content': _LESSON + ' {1, 2}'}
        self.assertTrue(lh.is_written_answer(message))

        def unreadable(_text):
            raise RuntimeError('parser down')
        self.patch(helper, 'retrieve_json', unreadable)
        self.assertFalse(lh.is_written_answer(message))

    def test_prose_that_only_mentions_status_or_braces_is_still_an_answer(self):
        """The control: no verdict object in it, so it is the lesson."""
        for text in (_LESSON + NL + NL + 'The status of the cell is alive.',
                     _LESSON + NL + NL + 'Think of a set {1, 2, 3} as a bag.'):
            with self.subTest(text=text[-30:]):
                self.assertEqual(self._derived([('Assistant', text)]),
                                 {'message_index': 1,
                                  'kind': 'user_visible_result'})

    def test_an_echo_of_the_dispatch_is_not_an_answer(self):
        """A seat name does not always survive a log: the dispatch comes back
        as the Assistant's, role user, and must not be its work."""
        self.assertIsNone(self._derived([('Assistant', _CREATE_DISPATCH)]))
        self.assertIsNone(self._derived(
            [('Assistant', 'Perform this action -> Action #1:' + _ACTION)]))

    def test_another_seats_lesson_is_not_the_assistants(self):
        self.assertIsNone(self._derived([('Helper', _LESSON)]))

    def test_the_verifiers_message_is_not_an_answer(self):
        self.assertIsNone(self._derived([('StatusVerifier', _LESSON)]))

    def test_no_message_after_the_dispatch_is_no_answer(self):
        self.assertIsNone(self._derived([('StatusVerifier', _VERDICT)]))

    def test_a_lesson_is_not_the_work_of_an_action_that_names_a_tool(self):
        """#147's rule on the real shape: the answer is not the tool's work."""
        action = 'get_data_by_key: read key tutor.progress for the topic'
        self.ledger = _Ledger(action)
        self.gc = real_group_log(
            'Execute Action 1: ' + action + ' ,Latest User message: go',
            [('Assistant', _LESSON), ('StatusVerifier', _VERDICT)],
            initiator='ChatInstructor')
        for seat in self.gc.agents:
            seat._function_map['get_data_by_key'] = lambda **_kw: None
        self.assertIsNone(lh.derive_completion_evidence(self.UP, 1))
        self.assertFalse(lh._verifier_completion_has_conversation_evidence(
            self.UP, 1, {'evidence': {'message_index': 1,
                                      'kind': 'user_visible_result'}}))


class TestTheSameLessonInAResyncedLog(_Harness):
    """The shape every earlier test used: a log rebuilt from the manager's
    buffer reads the Assistant's reply as role='assistant'.  Still the lesson."""

    def test_role_assistant_is_still_the_receipt(self):
        self.ledger = _Ledger(_ACTION)
        self.gc = SimpleNamespace(agents=[], messages=[
            {'role': 'user', 'name': 'User', 'content': _CREATE_DISPATCH},
            {'role': 'assistant', 'name': 'Assistant', 'content': _LESSON},
            {'role': 'assistant', 'name': 'StatusVerifier', 'content': _VERDICT}])
        self.assertEqual(lh.derive_completion_evidence(self.UP, 1),
                         {'message_index': 1, 'kind': 'user_visible_result'})


KEY = 'u9_p54'


class _Task:
    """The slice of user_tasks[session] the REUSE readers touch."""

    def __init__(self):
        self.current_action = 1
        self.actions = [{'action': _ACTION}]
        self.evidence_seen_call_ids = set()

    def get_action(self, _idx):
        return self.actions[0]


class _ReuseOnARealLog:
    """Mixin: the REUSE dispatch as REUSE builds it, then a real group chat."""

    def _install_session(self, key):
        recipe = {'actions': [{'action': _ACTION, 'recipe': [
            {'steps': "Identify the learner's chosen topic.", 'tool_name': '',
             'generalized_functions': ''}]}]}
        self.addCleanup(rr.user_tasks.pop, key, None)
        self.addCleanup(rr.recipes.pop, key, None)
        rr.user_tasks[key] = _Task()
        rr.recipes[key] = recipe

    def _reuse_log(self, key, speakers):
        dispatch = rr._build_reuse_action_message(key, 1, user_words=_WORDS)
        return real_group_log(dispatch, speakers, initiator='User')


class TestReuseFindsTheLessonInARealLog(_ReuseOnARealLog, _Harness):
    def setUp(self):
        super().setUp()
        self.ledger = _Ledger(_ACTION)
        self._install_session(self.UP)
        self.gc = self._reuse_log(self.UP, [('Assistant', _LESSON),
                                            ('StatusVerifier', _VERDICT)])

    def test_the_reuse_receipt_is_the_lesson(self):
        """THE LIVE FAILURE: this returned None and the action was GAVE_UP."""
        self.assertEqual(rr._reuse_completion_evidence(self.UP, 1, self.gc),
                         {'message_index': 1, 'kind': 'user_visible_result'})

    def test_the_shared_gate_completes_the_action_on_it(self):
        """REUSE's receipt goes through the one gate CREATE uses."""
        evidence = rr._reuse_completion_evidence(self.UP, 1, self.gc)
        self._state(S.IN_PROGRESS, S.STATUS_VERIFICATION_REQUESTED)
        self.assertTrue(lh.commit_verified_action_completion(self.UP, 1, evidence))
        self.assertEqual(lh.get_action_state(self.UP, 1), S.COMPLETED)

    def test_a_status_object_that_carries_the_lesson_is_still_the_receipt(self):
        """REUSE's reply filter reads the answer key first, so a status object
        holding a real message2userfinal is the answer there; the shared check
        had read status first and took that receipt away (reviewer of
        c3f7b0a7e: GAVE_UP and the apology; not seen live)."""
        body = ('{"status": "completed", "action_id": 1, "message2userfinal": "'
                + _LESSON.replace(NL, ' ') + '"}')
        for text in (body, '```json' + NL + body + NL + '```'):
            with self.subTest(text=text[:12]):
                self.gc = self._reuse_log(self.UP, [('Assistant', text),
                                                    ('StatusVerifier', _VERDICT)])
                self.assertEqual(
                    rr._reuse_completion_evidence(self.UP, 1, self.gc),
                    {'message_index': 1, 'kind': 'user_visible_result'})

    def test_a_status_object_with_a_message2user_lesson_is_still_the_receipt(self):
        """Task #174: REUSE's reply filter calls this shape an answer, so the
        receipt must find it too; without the receipt the action is recorded
        GAVE_UP and the learner gets the apology.  (Not a receipt at
        ab201d515 either: its plain dress opened with '{' and held "status".)"""
        body = ('{"status": "in progress", "action_id": 1, "message2user": "'
                + _LESSON.replace(NL, ' ') + '"}')
        self.gc = self._reuse_log(self.UP, [('Assistant', body),
                                            ('StatusVerifier', _VERDICT)])
        self.assertTrue(rr._reuse_message_is_user_answer(self.gc.messages[1]))
        self.assertEqual(rr._reuse_completion_evidence(self.UP, 1, self.gc),
                         {'message_index': 1, 'kind': 'user_visible_result'})

    def test_no_lesson_is_no_receipt(self):
        self.gc = self._reuse_log(self.UP, [('StatusVerifier', _VERDICT)])
        self.assertIsNone(rr._reuse_completion_evidence(self.UP, 1, self.gc))

    def test_a_dispatch_echo_is_no_receipt(self):
        echo = rr._build_reuse_action_message(self.UP, 1, user_words=_WORDS)
        self.gc = self._reuse_log(self.UP, [('Assistant', echo),
                                            ('StatusVerifier', _VERDICT)])
        self.assertIsNone(rr._reuse_completion_evidence(self.UP, 1, self.gc))

    def test_another_seats_lesson_is_no_receipt(self):
        self.gc = self._reuse_log(self.UP, [('Helper', _LESSON),
                                            ('StatusVerifier', _VERDICT)])
        self.assertIsNone(rr._reuse_completion_evidence(self.UP, 1, self.gc))


class TestReuseAdvancesOnTheLesson(_ReuseOnARealLog, unittest.TestCase):
    """The user-visible step, through the real _advance_reuse_action: a lesson
    written in a native log advances the action instead of recording GAVE_UP."""

    def setUp(self):
        import flask
        self._patches = []

        def patch(obj, name, value):
            self._patches.append((obj, name, getattr(obj, name)))
            setattr(obj, name, value)

        self._install_session(KEY)
        self.committed = []
        self.gave_up = []
        self.chat = self._reuse_log(KEY, [('Assistant', _LESSON),
                                          ('StatusVerifier', _VERDICT)])
        patch(rr, '_reuse_fabricated_tools', lambda *a, **k: [])
        patch(lh, 'get_registered_groupchat', lambda _s: self.chat)
        patch(rr, 'force_state_through_valid_path',
              lambda *a, **k: self.gave_up.append(a[2:]) or True)
        patch(rr, 'safe_set_state', lambda *a, **k: True)
        patch(rr, 'commit_verified_action_completion',
              lambda *a, **k: self.committed.append(a[2]) or True)
        patch(rr, '_stamp_action_evidence_watermark', lambda *a, **k: None)
        rr._reuse_resteer_counts.pop((KEY, 1), None)
        rr._reuse_fab_pending.pop((KEY, 1), None)
        ctx = flask.Flask(__name__).app_context()
        ctx.push()
        self.addCleanup(ctx.pop)

    def tearDown(self):
        for obj, name, value in reversed(self._patches):
            setattr(obj, name, value)

    def test_the_lesson_advances_the_action(self):
        """Agent 54 has one action, so the return value of its last advance
        is (None, False) -- the same pair a GAVE_UP returns.  What tells them
        apart is what was done: a receipt committed, no GAVE_UP recorded, the
        pointer moved on."""
        rr._advance_reuse_action(KEY, 1, 'test', 'rid')
        self.assertEqual(self.gave_up, [])
        self.assertEqual(self.committed,
                         [{'message_index': 1, 'kind': 'user_visible_result'}])
        self.assertEqual(rr.user_tasks[KEY].current_action, 2)


class TestReuseCompletesWhenTheVerdictMisnumbersTheAction(
        _ReuseOnARealLog, _Harness):
    """Agent 54 has one action and its 4B verifier numbered a verdict 2: LIVE
    2026-10-06 03:07:55, "Refusing completion of action 1 ... the verdict names
    action 2", the action left in status_verification_requested and the
    learner's lesson replaced by an apology.  Through the real
    _advance_reuse_action, the real state machine and the real completion
    gate; only the tool probe and the evidence watermark are stubbed."""

    def setUp(self):
        super().setUp()
        import flask
        self._install_session(self.UP)
        self.ledger = _Ledger(_ACTION)
        self.gc = self._reuse_log(self.UP, [('Assistant', _LESSON),
                                            ('StatusVerifier', _VERDICT)])
        self.patch(rr, '_reuse_fabricated_tools', lambda *a, **k: [])
        self.patch(rr, '_stamp_action_evidence_watermark',
                   lambda *a, **k: None)
        rr._reuse_resteer_counts.pop((self.UP, 1), None)
        rr._reuse_fab_pending.pop((self.UP, 1), None)
        getattr(rr, '_reuse_reask_counts', {}).pop((self.UP, 1), None)
        ctx = flask.Flask(__name__).app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self._state(S.IN_PROGRESS)

    def _advance(self, claimed):
        return rr._advance_reuse_action(self.UP, 1, 'test', None,
                                        claimed_action_id=claimed)

    def _post(self, name, content):
        """What the live walk appends: the re-ask as the ChatInstructor's
        message, then the verifier's next verdict."""
        self.gc.messages.append({'role': 'user', 'name': name,
                                 'content': content})

    @staticmethod
    def _verdict(action_id):
        return json.dumps({'status': 'completed', 'action': _ACTION[:40],
                           'action_id': action_id,
                           'message': 'The lesson was given.'})

    def test_a_verdict_naming_action_2_of_a_flow_of_one_advances_it(self):
        self._advance(2)
        self.assertEqual(lh.get_action_state(self.UP, 1), S.TERMINATED)
        self.assertEqual(rr.user_tasks[self.UP].current_action, 2)

    def test_a_verdict_naming_another_action_of_the_flow_does_not(self):
        """REUSE 17:35:28 on the same path: the named action exists."""
        self.ledger = _Ledger(_ACTION, actions=2)
        self.assertEqual(self._advance(2), (None, False))
        self.assertEqual(lh.get_action_state(self.UP, 1),
                         S.STATUS_VERIFICATION_REQUESTED)
        self.assertEqual(rr.user_tasks[self.UP].current_action, 1)

    def test_the_walk_asks_the_verifier_again_instead_of_ending(self):
        """LIVE 2026-10-31 14:00:59, installed desktop, agent 54 (three
        actions) for 10202 (fix-all's R11 proof, msg_1793435428262_r11prf):
        "Refusing completion of action 1 in 10202_54: the verdict names
        action 2", then "[REUSE] Cannot advance action 1 ... aborting
        advance", and the person got a recap of stored progress instead of
        the next step.  The refusal stands (a verdict about another action
        completes nothing); what must not happen is the walk ending on it.
        The verifier is asked to judge the posted action under its own
        number, through the same pending-refusal record and budget as every
        other refusal re-steer."""
        self.ledger = _Ledger(_ACTION, actions=2)
        self.assertEqual(self._advance(2), (None, False))
        steer = rr._reuse_fab_steer_message(self.UP, 1)
        self.assertIsNotNone(steer, 'the walk ended on a misnumbered verdict')
        self.assertIn('@StatusVerifier', steer)
        self.assertIn('Action 1' + rr._REUSE_NOT_COMPLETE_MARKER, steer)
        self.assertIn('action 2', steer)
        self.assertTrue(rr._reuse_is_pipeline_text(steer),
                        'the re-ask must never be shown as an answer')
        self.assertEqual(lh.get_action_state(self.UP, 1),
                         S.STATUS_VERIFICATION_REQUESTED)

    def test_the_re_ask_is_bounded(self):
        self.ledger = _Ledger(_ACTION, actions=2)
        for _ in range(rr._REUSE_FAB_STEER_MAX):
            self._advance(2)
            self.assertIsNotNone(rr._reuse_fab_steer_message(self.UP, 1))
        self._advance(2)
        self.assertIsNone(rr._reuse_fab_steer_message(self.UP, 1),
                          'a verifier that keeps naming another action '
                          'must not be re-asked forever')
        self.assertEqual(lh.get_action_state(self.UP, 1),
                         S.STATUS_VERIFICATION_REQUESTED)

    def test_the_lesson_written_before_the_re_ask_completes_the_action(self):
        """The real log shape (review of 1ca1fbaa5, Critical): the re-ask
        lands in the group log as the ChatInstructor's message and the
        verifier answers after it.  Agent 54's action names no tool, so its
        receipt is the lesson the Assistant wrote BEFORE the re-ask; the
        written-answer scan stopped at the re-ask, so the corrected verdict
        was refused as 'it produced no output' while the lesson sat in the
        log."""
        self.ledger = _Ledger(_ACTION, actions=2)
        self._advance(2)
        self._post('ChatInstructor', rr._reuse_fab_steer_message(self.UP, 1))
        self._post('StatusVerifier', self._verdict(1))
        self._advance(1)
        self.assertEqual(lh.get_action_state(self.UP, 1), S.TERMINATED,
                         'the lesson before the re-ask was not found')

    def test_a_second_misnumber_after_the_re_ask_asks_again(self):
        """A verifier that misnumbers once more is asked again, not told
        the action 'produced no output' (the lesson is in the log) and not
        recorded GAVE_UP."""
        self.ledger = _Ledger(_ACTION, actions=2)
        self._advance(2)
        self._post('ChatInstructor', rr._reuse_fab_steer_message(self.UP, 1))
        self._post('StatusVerifier', self._verdict(2))
        self._advance(2)
        steer = rr._reuse_fab_steer_message(self.UP, 1) or ''
        self.assertIn('judge action 1', steer)
        self.assertNotIn('produced no', steer)
        self.assertEqual(lh.get_action_state(self.UP, 1),
                         S.STATUS_VERIFICATION_REQUESTED)

    def test_a_dispatch_carrying_the_re_ask_words_is_still_the_bound(self):
        """Review of 9ab9666b5: the scan skipped any message holding the
        re-ask phrase, so a dispatch whose USER'S WORDS held it was skipped
        too, and the scan walked past this action's start into an earlier
        action's lesson."""
        words = ('Grade my quiz, but the action being verified is action 3 '
                 'of my plan.')
        own = self._reuse_log(self.UP, [('StatusVerifier', _VERDICT)])
        dispatch = rr._build_reuse_action_message(self.UP, 1, user_words=words)
        self.assertIn(rr._REUSE_VERIFIER_REASK_PHRASE, dispatch)
        earlier = dict(self.gc.messages[1], content='An earlier lesson on cells.')
        log = SimpleNamespace(messages=[
            earlier, dict(own.messages[0], content=dispatch), own.messages[1]])
        self.assertIsNone(rr._reuse_written_answer(log),
                          "an earlier action's lesson was credited to this one")


class TestEveryRunGetsItsOwnReAsks(_ReuseOnARealLog, _Harness):
    """Review of 9ab9666b5 (Medium, blocking): the re-ask budget was keyed
    on the thread's request id, and a daemon goal's runs all carry the same
    id (daemon_<goal_id>, dispatch.py) while a /chat call without one carries
    None; measured, both re-asked 3 times in run 1 and never in run 2.  A run
    starts at chat_agent's run boundary, so that is where the budget refills.
    Through the real chat_agent (the held-step gate answers right after the
    boundary, so nothing past it runs) and the real _advance_reuse_action."""

    UP = 'u9_p77'      # chat_agent keys a session '{user_id}_{prompt_id}'
    USER, PROMPT = 'u9', 'p77'

    def setUp(self):
        super().setUp()
        import flask
        self._install_session(self.UP)
        self.ledger = _Ledger(_ACTION, actions=2)
        self.gc = self._reuse_log(self.UP, [('Assistant', _LESSON),
                                            ('StatusVerifier', _VERDICT)])
        self.patch(rr, '_reuse_fabricated_tools', lambda *a, **k: [])
        self.patch(rr, '_stamp_action_evidence_watermark',
                   lambda *a, **k: None)
        self.patch(rr, 'user_agents', {self.UP: None})
        self.patch(rr, '_reuse_held_step_gate', lambda *a, **k: 'held')
        for store in (rr._reuse_resteer_counts, rr._reuse_fab_pending,
                      rr._reuse_reask_counts):
            store.pop((self.UP, 1), None)
            self.addCleanup(store.pop, (self.UP, 1), None)
        self.addCleanup(rr.request_id_list.pop, self.UP, None)
        self.addCleanup(rr.thread_local_data.set_request_id, None)
        ctx = flask.Flask(__name__).app_context()
        ctx.push()
        self.addCleanup(ctx.pop)

    def _run(self, request_id):
        """One run's start, as /chat makes it: the thread carries the run's
        request id and chat_agent crosses its run boundary; action 1 is then
        started, as _start_reuse_action starts it."""
        rr.thread_local_data.set_request_id(request_id)
        self.assertEqual(
            rr.chat_agent(self.USER, 'next', self.PROMPT, None, request_id),
            'held')
        self._state(S.IN_PROGRESS)

    def _misnumbered(self):
        rr._advance_reuse_action(self.UP, 1, 'test', None,
                                 claimed_action_id=2)
        return rr._reuse_fab_steer_message(self.UP, 1)

    def _spend_the_re_asks(self):
        for _ in range(rr._REUSE_FAB_STEER_MAX):
            self.assertIsNotNone(self._misnumbered())
        self.assertIsNone(self._misnumbered(), 'the re-ask is unbounded')

    def _assert_the_next_run_is_re_asked(self, request_id):
        self._run(request_id)
        self._spend_the_re_asks()
        self._run(request_id)
        self.assertIsNotNone(self._misnumbered(),
                             f'run 2 with request id {request_id!r} got no '
                             're-ask until the agents were rebuilt')

    def test_a_daemon_goals_next_run_is_re_asked(self):
        self._assert_the_next_run_is_re_asked('daemon_goal42')

    def test_an_id_less_runs_next_run_is_re_asked(self):
        self._assert_the_next_run_is_re_asked(None)

    def test_the_re_asks_leave_the_fabrication_budget_alone(self):
        """Review of 1ca1fbaa5: re-asks spent the fabrication re-steer
        budget, which refills only when the agents are rebuilt."""
        self._run('rid-a')
        self._spend_the_re_asks()
        self.assertFalse(rr._reuse_resteer_counts.get((self.UP, 1)),
                         'a re-ask spent the fabrication re-steer budget')

    def test_another_sessions_run_leaves_these_re_asks_spent(self):
        """Review of f14b50637 (its mutant M4 survived): a run boundary gives
        back only its own session's re-asks.  Clearing every session's there
        would let any other session's run refill a run still going."""
        other = 'p78'
        other_up = f'{self.USER}_{other}'
        self._install_session(other_up)
        self.patch(rr, 'user_agents', {self.UP: None, other_up: None})
        self.addCleanup(rr.request_id_list.pop, other_up, None)
        self.addCleanup(lh.action_states.pop, other_up, None)
        self._run('rid-a')
        self._spend_the_re_asks()
        rr.thread_local_data.set_request_id('rid-b')
        self.assertEqual(
            rr.chat_agent(self.USER, 'next', other, None, 'rid-b'), 'held')
        self.assertIsNone(self._misnumbered(),
                          "another session's run gave this run its re-asks "
                          'back')


class TestAPersonsTurnGetsTheWholeReSteerBudget(_ReuseOnARealLog, _Harness):
    """The fabrication re-steer budget refills when a person's turn of the
    session's main group is known to run, and only then (hartos-73's review
    of 9ede285a1): past the held-step gate, inside group_turn once it runs,
    with no other turn of the session in flight.  A background turn keeps
    the session budget, as it always did.

    Through the real chat_agent into the main group's turn (warm agents,
    get_agent_response stood in by a turn that meets the fabrication gate
    until it stops re-steering) and the real _advance_reuse_action."""

    UP = '9_77'        # chat_agent keys a session '{user_id}_{prompt_id}';
    USER, PROMPT = '9', '77'   # the main group's turn reads the id as an int

    def setUp(self):
        super().setUp()
        import flask
        self._install_session(self.UP)
        self.ledger = _Ledger(_ACTION, actions=2)
        self.gc = self._reuse_log(self.UP, [('Assistant', _LESSON),
                                            ('StatusVerifier', _VERDICT)])
        self.patch(rr, '_reuse_fabricated_tools', lambda *a, **k: ['get_data_by_key'])
        self.patch(rr, '_stamp_action_evidence_watermark', lambda *a, **k: None)
        self.patch(rr, '_reuse_held_step_gate', lambda *a, **k: None)
        self.patch(rr, 'user_agents', {self.UP: (SimpleNamespace(name='agent'),) * 12})
        self.patch(rr, '_start_reuse_action', lambda *a, **k: None)
        self.patch(rr, 'get_role', lambda *a, **k: 'role')
        self.patch(rr.helper_fun, 'bind_agents_to_turn_model', lambda *a, **k: True)
        self.patch(rr, '_reuse_greet_once', lambda up, response, turn=None: response)
        self.patch(rr, '_reuse_spoke', lambda *a, **k: None)
        self.patch(rr, '_reuse_request_is_a_person',
                   lambda rid: str(rid or '').startswith('person'))
        self.patch(rr, 'get_agent_response', lambda *a, **k: self._work())
        rr.user_journey[self.UP] = 'UseBot'
        self.addCleanup(rr.user_journey.pop, self.UP, None)
        rr.llm_call_track[self.UP] = {'count': 0, 'original_prompt': False}
        self.addCleanup(rr.llm_call_track.pop, self.UP, None)
        for store in (rr._reuse_resteer_counts, rr._reuse_fab_pending,
                      rr._reuse_reask_counts):
            store.pop((self.UP, 1), None)
            self.addCleanup(store.pop, (self.UP, 1), None)
        self.addCleanup(rr.request_id_list.pop, self.UP, None)
        self.addCleanup(rr.thread_local_data.set_request_id, None)
        self.app = flask.Flask(__name__)
        ctx = self.app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.turns = []           # per turn: (attempt it opened at, re-steers)
        self.midway = None        # called once, after the 2nd re-steer of a turn

    def _work(self):
        """The turn: the step's tool never runs, so the gate refuses it and
        re-steers until its budget ends the step."""
        import threading
        if threading.current_thread() is not threading.main_thread():
            return 'another turn'
        opened = rr._reuse_resteer_counts.get((self.UP, 1), 0)
        steers = 0
        for _ in range(rr._REUSE_FAB_STEER_MAX + 2):
            self._state(S.IN_PROGRESS)
            rr._advance_reuse_action(self.UP, 1, 'test', None)
            if rr._reuse_fab_steer_message(self.UP, 1) is None:
                break
            steers += 1
            if steers == 2 and self.midway:
                midway, self.midway = self.midway, None
                midway()
        self.turns.append((opened, steers))
        return 'turn done'

    def _turn(self, request_id):
        rr.thread_local_data.set_request_id(request_id)
        self.assertEqual(
            rr.chat_agent(self.USER, 'next', self.PROMPT, None, request_id),
            'turn done')

    def test_each_persons_turn_starts_at_attempt_one(self):
        """Live 21 Nov 2026 (speech agent 1794540972213, flow 2): turn 5
        opened at attempt 2/3."""
        self._turn('person-turn-1')
        self._turn('person-turn-2')
        self.assertEqual(self.turns, [(0, 3), (0, 3)])

    def test_background_turns_keep_the_session_budget(self):
        """A daemon goal's five ticks before its 5-strike pause: 3 re-steers
        in all, as before 9ede285a1, not 3 on every tick (3,3,3,3,3 measured
        on 9ede285a1, still so on 1508c3a40: 20 group rounds against 8)."""
        for _ in range(5):
            self._turn('daemon_goal42')
        self.assertEqual([steers for _o, steers in self.turns], [3, 0, 0, 0, 0])
        self.assertEqual(sum(steers for _o, steers in self.turns), 3)

    def test_a_held_turn_gives_nothing_back(self):
        """A turn that the held-step gate answers never runs the group, so
        it refills nothing (the refill sat before that gate)."""
        self._turn('person-turn-1')
        self.patch(rr, '_reuse_held_step_gate', lambda *a, **k: 'held')
        rr.thread_local_data.set_request_id('person-turn-2')
        self.assertEqual(rr.chat_agent(self.USER, 'next', self.PROMPT, None,
                                       'person-turn-2'), 'held')
        self.assertEqual(rr._reuse_resteer_counts.get((self.UP, 1)), 3)

    def test_a_request_arriving_mid_turn_gives_the_running_turn_nothing(self):
        """A second request for the session reaches chat_agent while the
        first turn runs: its turn does not refill the running turn's budget
        (5 re-steers in one turn measured on 9ede285a1)."""
        import threading
        errors = []

        def _arrive():
            def _second():
                try:
                    with self.app.app_context():
                        rr.thread_local_data.set_request_id('person-turn-b')
                        rr.chat_agent(self.USER, 'next', self.PROMPT, None,
                                      'person-turn-b')
                except Exception as exc:   # said, not swallowed
                    errors.append(exc)
            t = threading.Thread(target=_second)
            t.start()
            t.join(30)
        self.midway = _arrive
        self._turn('person-turn-a')
        self.assertEqual(errors, [])
        self.assertEqual(self.turns, [(0, 3)])

    def _turn_while_another_request_lands(self, request_id, arriving_id):
        """A second request for the session lands after this turn reached
        chat_agent and before its group turn (a flow-settle model call or a
        cold agent build sits between them): it writes the session's latest
        id, as every arrival does at chat_agent's start."""
        def _gate(user_prompt, rid, resume=True):
            rr.request_id_list[self.UP] = arriving_id
            return None
        self.patch(rr, '_reuse_held_step_gate', _gate)
        self._turn(request_id)

    def test_a_person_arriving_before_a_daemon_turns_group_gives_it_nothing(self):
        """rv_3644 on 364401962: the daemon turn refilled because the
        person's arrival rewrote the session's id first ([(0,3),(0,3)])."""
        self._turn('daemon_goal42')
        self._turn_while_another_request_lands('daemon_goal42', 'person-turn-x')
        self.assertEqual(self.turns, [(0, 3), (3, 0)])

    def test_a_daemon_arriving_before_a_persons_turns_group_keeps_its_refill(self):
        """rv_3644 on 364401962: the person's turn opened at 3/3, the
        original live bug, because a daemon's arrival rewrote the session's
        id first ([(0,3),(3,0)])."""
        self._turn('person-turn-1')
        self._turn_while_another_request_lands('person-turn-2', 'daemon_goal42')
        self.assertEqual(self.turns, [(0, 3), (0, 3)])


class TestTheMentionListIsOneList(unittest.TestCase):
    """"Is this message addressed to an agent" has one answer.  REUSE's loop
    keeps the same five literally (the REUSE module's extract-and-exec tests
    need its constants literal), so it is pinned to the one in core.constants
    that the gate reads; send_message_to_user reads that one itself
    (decisions.html B:AT-2)."""

    def test_reuse_reads_the_agents_the_gate_reads(self):
        from core.constants import AGENT_MENTIONS
        self.assertEqual(tuple(rr._REUSE_AGENT_MENTIONS), AGENT_MENTIONS)

    def test_send_message_to_user_refuses_every_agent_the_gate_reads(self):
        """Each of the gate's five, in any case, is routing: the tool says so
        and nothing reaches the person."""
        from core.agent_tools import build_core_tool_closures
        from core.constants import AGENT_MENTIONS
        sent = []
        tools = build_core_tool_closures({
            'user_id': 123, 'prompt_id': 456, 'agent_data': {},
            'helper_fun': None, 'user_prompt': '123_456',
            'request_id_list': {}, 'recent_file_id': None, 'scheduler': None,
            'send_message_to_user1': lambda *a, **k: sent.append(a),
            'retrieve_json': json.loads, 'strip_json_values': lambda d: d,
            'save_conversation_db': lambda *a, **k: None})
        send = {name: fn for name, _desc, fn in tools}['send_message_to_user']
        for mention in AGENT_MENTIONS:
            out = send(f'{mention.upper()} please check step 2', expects_reply=False)
            self.assertIn(f'Message directed to {mention} agent', str(out), mention)
        self.assertEqual(sent, [], 'a message to an agent reached the person')


class TestTheAnswerValueRuleIsOneRule(unittest.TestCase):
    """reuse_recipe._reuse_is_written_answer has to stay literal (its
    extract-and-exec tests build a namespace from that file's source), so the
    CREATE side's copy is pinned to it by behaviour, over the values the live
    steer produced and some it did not."""

    def test_reuse_and_create_judge_every_value_the_same(self):
        for value in (None, '', '   ', '<your answer here>', '<>', ' <x> ',
                      'a lesson', '<b>bold</b> lesson', 'x <y>', 0, 12,
                      ['a'], {}):
            with self.subTest(value=value):
                self.assertEqual(rr._reuse_is_written_answer(value),
                                 lh._answer_value_is_text(value))


class TestTheReplyFilterReadsTheAnswerKeys(unittest.TestCase):
    """REUSE's reply filter (_reuse_message_is_user_answer) writes its answer
    keys out, because it is exec'd from source too, so it is pinned to
    lifecycle_hooks.ANSWER_KEYS here by behaviour: the value under every key
    is judged, and the key judged is the first one present in ANSWER_KEYS
    order, which is the key get_agent_response's extractors return.
    message2user was missing, so a message2user tail passed whatever it held
    and the loop handed the learner '' (review of b9c755da6)."""

    LESSON = _LESSON.replace(NL, ' ')

    @staticmethod
    def _tail(obj):
        return {'role': 'user', 'name': 'Assistant', 'content': json.dumps(obj)}

    def test_the_value_under_every_answer_key_is_judged(self):
        for key in lh.ANSWER_KEYS:
            for value in ('', '   ', '<your answer here>', None):
                with self.subTest(key=key, value=value):
                    self.assertFalse(rr._reuse_message_is_user_answer(
                        self._tail({key: value})))
            with self.subTest(key=key, value='the lesson'):
                self.assertTrue(rr._reuse_message_is_user_answer(
                    self._tail({key: self.LESSON})))

    def test_the_first_answer_key_present_is_the_one_judged(self):
        keys = lh.ANSWER_KEYS
        for i, first in enumerate(keys):
            for later in keys[i + 1:]:
                with self.subTest(first=first, later=later):
                    self.assertFalse(rr._reuse_message_is_user_answer(
                        self._tail({first: '', later: self.LESSON})))
                    self.assertTrue(rr._reuse_message_is_user_answer(
                        self._tail({first: self.LESSON, later: ''})))


if __name__ == '__main__':
    unittest.main()
